"""Read-only classification of local identity evidence for library files.

One SQL expression classifies every non-deleted file of a library from the
parts of its *current* immutable version.  Summary, filtered counts and the
item page are all derived from that one classification inside a single read
transaction; filtering, grouping and pagination are pushed into SQL so the
browser never receives a full materialised row list.  A bounded cache keeps
only the small summary and at most a few small pages, with one in-flight
query per scope (singleflight).

The evidence here is local: rows in library_files / library_parts.  Nothing
in this module contacts Telegram, and no remote identifier (message, document,
channel, account, version) leaves the server.  "complete" means the local
metadata is complete, mutually consistent and bound to one version - it does
not mean the remote document was just verified.  Callers must never use this
classification as a read permission, a deletion proof or a re-send proof.
"""
from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from sqlalchemy import and_, case, func, or_, select

from app.db.models import LibraryFile, LibraryPart
from app.utils import now, utc_iso

INVENTORY_RULES_VERSION = "identity-inventory-067"

CATEGORY_COMPLETE = "complete"
CATEGORY_INSUFFICIENT = "insufficient"
CATEGORY_CONFLICT = "conflict"
CATEGORY_LEGACY = "legacy"
CATEGORY_NOT_APPLICABLE = "not_applicable"

CATEGORY_ORDER = (
    CATEGORY_COMPLETE,
    CATEGORY_INSUFFICIENT,
    CATEGORY_CONFLICT,
    CATEGORY_LEGACY,
    CATEGORY_NOT_APPLICABLE,
)

# Stable reason codes.  They are part of the API contract: the UI filters by
# them and links to them, so they must not be renamed without a version bump.
REASON_COMPLETE = "complete_identity_evidence"
REASON_LEGACY = "legacy_material"
REASON_ZERO_BYTE = "zero_byte_file"
REASON_NOT_ARCHIVED = "not_archived_yet"
REASON_SKIPPED = "skipped_by_rule"
REASON_FAILED = "failed_candidate"
REASON_STATUS_UNKNOWN = "status_unknown"
REASON_PARTS_MISSING = "parts_missing"
REASON_CURRENT_PARTS_MISSING = "current_version_parts_missing"
REASON_PART_COUNT_UNKNOWN = "part_count_unknown"
REASON_PART_COUNT_MISMATCH = "part_count_mismatch"
REASON_LAYOUT_INVALID = "layout_invalid"
REASON_DUPLICATE_MESSAGE = "duplicate_message"
REASON_MESSAGE_INVALID = "message_id_invalid"
REASON_CHANNEL_MISMATCH = "channel_mismatch"
REASON_ACCOUNT_MISMATCH = "account_mismatch"
REASON_ACCOUNT_MISSING = "account_binding_missing"
REASON_DOC_SIZE_MISMATCH = "document_size_mismatch"
REASON_DOC_MISSING = "document_identity_missing"
REASON_SEND_MISSING = "send_identity_missing"
REASON_NOT_DELIVERED = "part_not_delivered"
REASON_SEND_UNCONFIRMED = "send_state_unconfirmed"

REASON_CATEGORY: dict[str, str] = {
    REASON_COMPLETE: CATEGORY_COMPLETE,
    REASON_LEGACY: CATEGORY_LEGACY,
    REASON_ZERO_BYTE: CATEGORY_NOT_APPLICABLE,
    REASON_NOT_ARCHIVED: CATEGORY_NOT_APPLICABLE,
    REASON_SKIPPED: CATEGORY_NOT_APPLICABLE,
    REASON_FAILED: CATEGORY_INSUFFICIENT,
    REASON_STATUS_UNKNOWN: CATEGORY_INSUFFICIENT,
    REASON_PARTS_MISSING: CATEGORY_INSUFFICIENT,
    REASON_CURRENT_PARTS_MISSING: CATEGORY_INSUFFICIENT,
    REASON_PART_COUNT_UNKNOWN: CATEGORY_INSUFFICIENT,
    REASON_PART_COUNT_MISMATCH: CATEGORY_CONFLICT,
    REASON_LAYOUT_INVALID: CATEGORY_CONFLICT,
    REASON_DUPLICATE_MESSAGE: CATEGORY_CONFLICT,
    REASON_MESSAGE_INVALID: CATEGORY_CONFLICT,
    REASON_CHANNEL_MISMATCH: CATEGORY_CONFLICT,
    REASON_ACCOUNT_MISMATCH: CATEGORY_CONFLICT,
    REASON_ACCOUNT_MISSING: CATEGORY_INSUFFICIENT,
    REASON_DOC_SIZE_MISMATCH: CATEGORY_CONFLICT,
    REASON_DOC_MISSING: CATEGORY_INSUFFICIENT,
    REASON_SEND_MISSING: CATEGORY_INSUFFICIENT,
    REASON_NOT_DELIVERED: CATEGORY_INSUFFICIENT,
    REASON_SEND_UNCONFIRMED: CATEGORY_INSUFFICIENT,
}

REASON_LABELS: dict[str, str] = {
    REASON_COMPLETE: "本地证据完整",
    REASON_LEGACY: "旧材料（无版本标识）",
    REASON_ZERO_BYTE: "零字节文件",
    REASON_NOT_ARCHIVED: "尚未归档",
    REASON_SKIPPED: "规则跳过",
    REASON_FAILED: "失败候选",
    REASON_STATUS_UNKNOWN: "状态未知",
    REASON_PARTS_MISSING: "缺少分片",
    REASON_CURRENT_PARTS_MISSING: "当前版本缺分片",
    REASON_PART_COUNT_UNKNOWN: "分片数未知",
    REASON_PART_COUNT_MISMATCH: "分片数不一致",
    REASON_LAYOUT_INVALID: "布局缺口/重叠",
    REASON_DUPLICATE_MESSAGE: "重复远端消息",
    REASON_MESSAGE_INVALID: "消息标识无效",
    REASON_CHANNEL_MISMATCH: "频道不一致",
    REASON_ACCOUNT_MISMATCH: "账号不一致",
    REASON_ACCOUNT_MISSING: "缺少账号绑定",
    REASON_DOC_SIZE_MISMATCH: "文档大小不一致",
    REASON_DOC_MISSING: "缺少文档标识",
    REASON_SEND_MISSING: "缺少发送标识",
    REASON_NOT_DELIVERED: "分片未送达",
    REASON_SEND_UNCONFIRMED: "送达状态未确认",
}

CATEGORY_LABELS: dict[str, str] = {
    CATEGORY_COMPLETE: "已具备完整本地证据",
    CATEGORY_INSUFFICIENT: "证据不足",
    CATEGORY_CONFLICT: "明确冲突",
    CATEGORY_LEGACY: "旧材料",
    CATEGORY_NOT_APPLICABLE: "不适用",
}

LIB_FILE_IN_PROGRESS = ("pending", "hashing", "uploading", "verifying")
LIB_FILE_DONE = "done"
LIB_FILE_FAILED = "failed"
LIB_FILE_SKIPPED = "skipped"
LIB_PART_DELIVERED = ("sent", "verified")

# Reasons whose row has no archived material contract at all: document/size/
# material attributes are genuinely not applicable (N/A is never inferred
# from a missing value).  Everything else with zero inspected parts is
# "unknown", not N/A.
_NOT_APPLICABLE_REASONS = (
    REASON_NOT_ARCHIVED,
    REASON_SKIPPED,
    REASON_FAILED,
    REASON_ZERO_BYTE,
)

_CACHE_TTL_SECONDS = 30.0
_CACHE_MAX_AGE_SECONDS = 120.0
_SUMMARY_MAX_ENTRIES = 16
_PAGE_MAX_ENTRIES = 64
_PAGE_MAX_ROWS = 1024
_INFLIGHT_MAX_ENTRIES = 64

_CACHE_LOCK = threading.Lock()
_SUMMARY_CACHE: "OrderedDict[tuple, _SummaryEntry]" = OrderedDict()
_PAGE_CACHE: "OrderedDict[tuple, _PageEntry]" = OrderedDict()
_INFLIGHT: dict[tuple, asyncio.Event] = {}
_OUTCOMES: "OrderedDict[tuple, tuple[bool, object]]" = OrderedDict()


@dataclass(frozen=True)
class InventoryRow:
    """One classified file.  Deliberately free of remote identifiers."""

    file_id: int
    name: str
    category: str
    reason: str
    parts: int
    expected_parts: int
    other_version_parts: int
    document_id: str
    document_size: str
    material: str
    identity_state: str
    strong_evidence: bool
    verified_at: str | None

    def as_item(self) -> dict:
        return {
            "file_id": self.file_id,
            "name": self.name,
            "category": self.category,
            "reason": self.reason,
            "identity_state": self.identity_state,
            "document_id": self.document_id,
            "document_size": self.document_size,
            "material": self.material,
            "strong_evidence": self.strong_evidence,
            "parts": self.parts,
            "expected_parts": self.expected_parts,
            "other_version_parts": self.other_version_parts,
            "verified_at": self.verified_at,
        }


@dataclass(frozen=True)
class InventorySummary:
    total: int
    categories: dict[str, int]
    reasons: list[dict]
    document_id: dict[str, int]
    document_size: dict[str, int]
    material: dict[str, int]

    def as_dict(self) -> dict:
        complete = self.categories[CATEGORY_COMPLETE]
        legacy = self.categories[CATEGORY_LEGACY]
        return {
            "total": self.total,
            "categories": dict(self.categories),
            "reasons": [dict(item) for item in self.reasons],
            "strong_evidence": complete,
            "identity": {
                "confirmed": complete,
                "legacy_unknown": legacy,
                "unknown": self.categories[CATEGORY_INSUFFICIENT]
                + self.categories[CATEGORY_CONFLICT],
                "conflict": self.categories[CATEGORY_CONFLICT],
                "insufficient": self.categories[CATEGORY_INSUFFICIENT],
                "not_applicable": self.categories[CATEGORY_NOT_APPLICABLE],
            },
            "document_id": dict(self.document_id),
            "document_size": dict(self.document_size),
            "material": dict(self.material),
        }


@dataclass(frozen=True)
class InventorySnapshot:
    summary: InventorySummary
    items: tuple[InventoryRow, ...]
    matched: int
    generated_at: str


@dataclass
class _SummaryEntry:
    summary: InventorySummary
    generated_at: str
    expires_at: float
    created_at: float


@dataclass
class _PageEntry:
    rows: tuple[InventoryRow, ...]
    matched: int
    generated_at: str
    expires_at: float
    created_at: float


def _flag(condition) -> object:
    return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)


def _files_subquery(library_id: int):
    other_version_parts = (
        select(func.count())
        .select_from(LibraryPart)
        .where(
            LibraryPart.file_id == LibraryFile.id,
            func.coalesce(LibraryPart.version_uuid, "")
            != func.coalesce(LibraryFile.version_uuid, ""),
        )
        .correlate(LibraryFile)
        .scalar_subquery()
    )
    return (
        select(
            LibraryFile.id.label("file_id"),
            LibraryFile.name.label("name"),
            LibraryFile.size.label("size"),
            LibraryFile.part_count.label("part_count"),
            func.coalesce(LibraryFile.version_uuid, "").label("version_uuid"),
            LibraryFile.status.label("status"),
            LibraryFile.verified_at.label("verified_at"),
            other_version_parts.label("other_version_parts"),
        )
        .where(
            LibraryFile.library_id == library_id,
            LibraryFile.deleted_at.is_(None),
        )
        .subquery("inv_files")
    )


def _parts_subquery(files):
    # Only the current immutable version's rows are ever inspected.  A legacy
    # row (empty version) only ever sees the empty-version projection; a
    # versioned file never borrows rows from an older or staging version.
    return (
        select(
            LibraryPart.id.label("part_id"),
            LibraryPart.file_id.label("file_id"),
            LibraryPart.idx.label("idx"),
            LibraryPart.offset.label("offset"),
            LibraryPart.length.label("length"),
            LibraryPart.message_id.label("message_id"),
            LibraryPart.channel_id.label("channel_id"),
            LibraryPart.document_id.label("document_id"),
            LibraryPart.document_size.label("document_size"),
            LibraryPart.remote_account_id.label("remote_account_id"),
            LibraryPart.send_random_id.label("send_random_id"),
            LibraryPart.status.label("status"),
            LibraryPart.send_state.label("send_state"),
            func.row_number()
            .over(
                partition_by=files.c.file_id,
                order_by=(LibraryPart.idx, LibraryPart.id),
            )
            .label("rn"),
            func.lag(LibraryPart.offset + LibraryPart.length)
            .over(
                partition_by=files.c.file_id,
                order_by=(LibraryPart.idx, LibraryPart.id),
            )
            .label("prev_end"),
        )
        .select_from(
            files.join(
                LibraryPart,
                and_(
                    LibraryPart.file_id == files.c.file_id,
                    func.coalesce(LibraryPart.version_uuid, "") == files.c.version_uuid,
                ),
            )
        )
        .subquery("inv_parts")
    )


def _aggregate_subquery(files, parts, library_channel: int, library_account: int):
    bad_layout = _flag(
        or_(
            parts.c.idx != parts.c.rn - 1,
            parts.c.offset != func.coalesce(parts.c.prev_end, 0),
            parts.c.length <= 0,
        )
    )
    bad_message = _flag(or_(parts.c.message_id.is_(None), parts.c.message_id <= 0))
    bad_channel = _flag(
        or_(
            parts.c.channel_id.is_(None),
            parts.c.channel_id <= 0,
            parts.c.channel_id != int(library_channel),
        )
    )
    account_missing = _flag(
        or_(
            parts.c.remote_account_id.is_(None),
            parts.c.remote_account_id <= 0,
        )
    )
    account_wrong = _flag(
        and_(
            parts.c.remote_account_id > 0,
            parts.c.remote_account_id != int(library_account),
        )
    )
    doc_missing = _flag(or_(parts.c.document_id.is_(None), parts.c.document_id <= 0))
    doc_size_bad = _flag(
        and_(
            parts.c.document_id > 0,
            or_(
                parts.c.document_size.is_(None),
                parts.c.document_size != parts.c.length,
            ),
        )
    )
    size_missing = _flag(
        or_(parts.c.document_size.is_(None), parts.c.document_size <= 0)
    )
    random_missing = _flag(
        or_(parts.c.send_random_id.is_(None), parts.c.send_random_id == 0)
    )
    bad_status = _flag(
        or_(
            parts.c.status.is_(None),
            ~parts.c.status.in_(LIB_PART_DELIVERED),
        )
    )
    bad_send_state = _flag(
        or_(parts.c.send_state.is_(None), parts.c.send_state != "sent")
    )
    return (
        select(
            files.c.file_id,
            files.c.name,
            files.c.size,
            files.c.part_count,
            files.c.version_uuid,
            files.c.status,
            files.c.verified_at,
            files.c.other_version_parts,
            func.count(parts.c.part_id).label("parts"),
            func.count(func.distinct(parts.c.idx)).label("distinct_idx"),
            func.count(func.distinct(parts.c.message_id)).label("distinct_messages"),
            func.coalesce(func.sum(parts.c.length), 0).label("total_len"),
            bad_layout.label("bad_layout"),
            bad_message.label("bad_message"),
            bad_channel.label("bad_channel"),
            account_missing.label("account_missing"),
            account_wrong.label("account_wrong"),
            doc_missing.label("doc_missing"),
            doc_size_bad.label("doc_size_bad"),
            size_missing.label("size_missing"),
            random_missing.label("random_missing"),
            bad_status.label("bad_status"),
            bad_send_state.label("bad_send_state"),
        )
        .select_from(files.outerjoin(parts, parts.c.file_id == files.c.file_id))
        .group_by(
            files.c.file_id,
            files.c.name,
            files.c.size,
            files.c.part_count,
            files.c.version_uuid,
            files.c.status,
            files.c.verified_at,
            files.c.other_version_parts,
        )
        .subquery("inv_agg")
    )


def classified_subquery(library_id: int, library_channel: int, library_account: int):
    """One bounded classification relation shared by summary, count and page.

    Legacy rows use the same hard-conflict cascade as current rows
    (layout/message/channel/duplicate/count/account/document-size/account
    binding/document/send/status); only the final fallback differs
    (legacy_material vs complete_identity_evidence).  A legacy row with a
    document-size mismatch or an unconfirmed send state is therefore never
    silently labelled generic legacy material.
    """
    files = _files_subquery(int(library_id))
    parts = _parts_subquery(files)
    agg = _aggregate_subquery(files, parts, library_channel, library_account)
    c = agg.c

    layout_bad = or_(
        c.bad_layout > 0,
        c.distinct_idx != c.parts,
        c.total_len != c.size,
    )
    message_bad = c.bad_message > 0
    channel_bad = c.bad_channel > 0
    duplicate = c.distinct_messages != c.parts
    part_count_mismatch = and_(c.part_count > 0, c.part_count != c.parts)
    doc_size_bad = c.doc_size_bad > 0
    account_wrong = c.account_wrong > 0
    not_delivered = c.bad_status > 0
    bad_send_state = c.bad_send_state > 0

    hard_chain = (
        (layout_bad, REASON_LAYOUT_INVALID),
        (message_bad, REASON_MESSAGE_INVALID),
        (channel_bad, REASON_CHANNEL_MISMATCH),
        (duplicate, REASON_DUPLICATE_MESSAGE),
        (c.part_count == 0, REASON_PART_COUNT_UNKNOWN),
        (part_count_mismatch, REASON_PART_COUNT_MISMATCH),
        (account_wrong, REASON_ACCOUNT_MISMATCH),
        (doc_size_bad, REASON_DOC_SIZE_MISMATCH),
        (c.account_missing > 0, REASON_ACCOUNT_MISSING),
        (c.doc_missing > 0, REASON_DOC_MISSING),
        (c.random_missing > 0, REASON_SEND_MISSING),
        (not_delivered, REASON_NOT_DELIVERED),
        (bad_send_state, REASON_SEND_UNCONFIRMED),
    )
    current_reason = case(*hard_chain, else_=REASON_COMPLETE)
    legacy_reason = case(*hard_chain, else_=REASON_LEGACY)
    zero_byte = and_(
        c.status == LIB_FILE_DONE,
        c.parts == 0,
        c.part_count == 0,
        c.size == 0,
    )
    parts_missing_reason = case(
        (
            and_(c.part_count > 0, c.other_version_parts > 0),
            REASON_CURRENT_PARTS_MISSING,
        ),
        else_=REASON_PARTS_MISSING,
    )
    reason = case(
        (c.status.in_(LIB_FILE_IN_PROGRESS), REASON_NOT_ARCHIVED),
        (c.status == LIB_FILE_SKIPPED, REASON_SKIPPED),
        (c.status == LIB_FILE_FAILED, REASON_FAILED),
        (c.status != LIB_FILE_DONE, REASON_STATUS_UNKNOWN),
        (zero_byte, REASON_ZERO_BYTE),
        (c.parts == 0, parts_missing_reason),
        (c.version_uuid == "", legacy_reason),
        else_=current_reason,
    ).label("reason")

    return select(
        c.file_id.label("file_id"),
        c.name.label("name"),
        c.parts.label("parts"),
        c.part_count.label("expected_parts"),
        c.version_uuid.label("version_uuid"),
        c.size.label("size"),
        c.verified_at.label("verified_at"),
        c.other_version_parts.label("other_version_parts"),
        c.doc_missing.label("doc_missing"),
        c.size_missing.label("size_missing"),
        reason,
    ).subquery("inv_classified")


def _state_expressions(classified):
    c = classified.c
    not_applicable = c.reason.in_(_NOT_APPLICABLE_REASONS)
    doc_state = case(
        (not_applicable, "not_applicable"),
        (c.parts == 0, "unknown"),
        (c.doc_missing > 0, "unknown"),
        else_="known",
    )
    size_state = case(
        (not_applicable, "not_applicable"),
        (c.parts == 0, "unknown"),
        (c.size_missing > 0, "unknown"),
        else_="known",
    )
    material = case(
        (not_applicable, "not_applicable"),
        (c.parts == 0, "unknown"),
        (c.version_uuid == "", "legacy"),
        else_="current",
    )
    return doc_state, size_state, material


def _row_from_mapping(row) -> InventoryRow:
    reason = str(row["reason"])
    category = REASON_CATEGORY[reason]
    parts = int(row["parts"] or 0)
    expected = int(row["expected_parts"] or 0)
    if reason in _NOT_APPLICABLE_REASONS:
        # Only contract-proven "no archived material" rows are N/A.  A
        # missing part/document/size is unknown, never N/A.
        doc_state = "not_applicable"
        size_state = "not_applicable"
        material = "not_applicable"
    elif parts == 0:
        doc_state = "unknown"
        size_state = "unknown"
        material = "unknown"
    else:
        doc_state = "known" if int(row["doc_missing"] or 0) == 0 else "unknown"
        size_state = "known" if int(row["size_missing"] or 0) == 0 else "unknown"
        material = "legacy" if not row["version_uuid"] else "current"
    if category == CATEGORY_COMPLETE:
        identity_state = "confirmed"
    elif category == CATEGORY_LEGACY:
        identity_state = "legacy_unknown"
    elif category == CATEGORY_NOT_APPLICABLE:
        identity_state = "not_applicable"
    else:
        identity_state = "unknown"
    return InventoryRow(
        file_id=int(row["file_id"]),
        name=str(row["name"] or ""),
        category=category,
        reason=reason,
        parts=parts,
        expected_parts=expected,
        other_version_parts=int(row["other_version_parts"] or 0),
        document_id=doc_state,
        document_size=size_state,
        material=material,
        identity_state=identity_state,
        strong_evidence=category == CATEGORY_COMPLETE,
        verified_at=utc_iso(row["verified_at"]),
    )


async def query_inventory_snapshot(
    session,
    library_id: int,
    library_channel: int,
    library_account: int,
    *,
    category: str | None,
    reason: str | None,
    limit: int,
    offset: int,
) -> InventorySnapshot:
    """Run summary, filtered count and page on one connection/transaction."""
    classified = classified_subquery(library_id, library_channel, library_account)
    c = classified.c

    reason_rows = (
        await session.execute(
            select(c.reason, func.count()).select_from(classified).group_by(c.reason)
        )
    ).all()
    reasons_count: dict[str, int] = {}
    categories = {name: 0 for name in CATEGORY_ORDER}
    for code, count in reason_rows:
        code = str(code)
        count = int(count or 0)
        reasons_count[code] = count
        categories[REASON_CATEGORY[code]] += count

    doc_state, size_state, material = _state_expressions(classified)
    state_rows = (
        await session.execute(
            select(doc_state, size_state, material, func.count())
            .select_from(classified)
            .group_by(doc_state, size_state, material)
        )
    ).all()
    doc = {"known": 0, "unknown": 0, "not_applicable": 0}
    size = {"known": 0, "unknown": 0, "not_applicable": 0}
    material_counts = {
        "current": 0,
        "legacy": 0,
        "unknown": 0,
        "not_applicable": 0,
    }
    total = 0
    for doc_key, size_key, material_key, count in state_rows:
        count = int(count or 0)
        total += count
        doc[str(doc_key)] += count
        size[str(size_key)] += count
        material_counts[str(material_key)] += count

    ordered_reasons = [
        {
            "reason": code,
            "category": REASON_CATEGORY[code],
            "count": count,
        }
        for code, count in sorted(
            reasons_count.items(),
            key=lambda item: (
                CATEGORY_ORDER.index(REASON_CATEGORY[item[0]]),
                -item[1],
                item[0],
            ),
        )
    ]
    summary = InventorySummary(
        total=total,
        categories=categories,
        reasons=ordered_reasons,
        document_id=doc,
        document_size=size,
        material=material_counts,
    )

    conditions = []
    if category:
        conditions.append(
            c.reason.in_([code for code, cat in REASON_CATEGORY.items() if cat == category])
        )
    if reason:
        conditions.append(c.reason == reason)
    filtered = select(classified).where(*conditions) if conditions else select(classified)
    filtered_sub = filtered.subquery("inv_filtered")
    matched = int(
        (
            await session.execute(select(func.count()).select_from(filtered_sub))
        ).scalar_one()
    )
    page = (
        await session.execute(
            select(classified)
            .where(*conditions)
            .order_by(c.file_id)
            .limit(int(limit))
            .offset(int(offset))
        )
    ).mappings().all()
    items = tuple(_row_from_mapping(row) for row in page)
    return InventorySnapshot(
        summary=summary,
        items=items,
        matched=matched,
        generated_at=utc_iso(now()) or "",
    )


def _cache_key(session, library_id, account_id, library_channel, library_account) -> tuple:
    try:
        database_key = str(session.get_bind().url)
    except Exception:
        database_key = ""
    return (
        database_key,
        int(library_id),
        int(account_id),
        int(library_channel),
        int(library_account),
    )


def _page_key(base: tuple, category, reason, limit, offset) -> tuple:
    return base + (category or "", reason or "", int(limit), int(offset))


def _prune_cache(now_mono: float) -> None:
    for cache in (_SUMMARY_CACHE, _PAGE_CACHE):
        for key in [
            key
            for key, entry in cache.items()
            if entry.expires_at <= now_mono
            or now_mono - entry.created_at > _CACHE_MAX_AGE_SECONDS
        ]:
            cache.pop(key, None)
    while len(_SUMMARY_CACHE) > _SUMMARY_MAX_ENTRIES:
        _SUMMARY_CACHE.popitem(last=False)
    while len(_PAGE_CACHE) > _PAGE_MAX_ENTRIES:
        _PAGE_CACHE.popitem(last=False)
    total_rows = sum(len(entry.rows) for entry in _PAGE_CACHE.values())
    while _PAGE_CACHE and total_rows > _PAGE_MAX_ROWS:
        _, dropped = _PAGE_CACHE.popitem(last=False)
        total_rows -= len(dropped.rows)


def _lookup(base: tuple, page_key: tuple, now_mono: float, *, allow_stale: bool):
    with _CACHE_LOCK:
        summary_entry = _SUMMARY_CACHE.get(base)
        page_entry = _PAGE_CACHE.get(page_key)
        if (
            summary_entry is not None
            and page_entry is not None
            and summary_entry.expires_at > now_mono
            and page_entry.expires_at > now_mono
        ):
            return (
                summary_entry.summary,
                page_entry.rows,
                page_entry.matched,
                page_entry.generated_at,
                False,
            )
        if allow_stale and summary_entry is not None and page_entry is not None:
            newest_created = max(summary_entry.created_at, page_entry.created_at)
            if now_mono - newest_created <= _CACHE_MAX_AGE_SECONDS:
                return (
                    summary_entry.summary,
                    page_entry.rows,
                    page_entry.matched,
                    page_entry.generated_at,
                    True,
                )
    return None


def _invalidate_base(base: tuple) -> None:
    with _CACHE_LOCK:
        _SUMMARY_CACHE.pop(base, None)
        for key in [key for key in _PAGE_CACHE if key[: len(base)] == base]:
            _PAGE_CACHE.pop(key, None)


def _invalidate_other_pages(base: tuple, keep_page_key: tuple) -> None:
    with _CACHE_LOCK:
        for key in [
            key for key in _PAGE_CACHE if key[: len(base)] == base and key != keep_page_key
        ]:
            _PAGE_CACHE.pop(key, None)


def _store(base: tuple, page_key: tuple, snapshot: InventorySnapshot, limit: int, offset: int) -> None:
    now_mono = time.monotonic()
    expires_at = now_mono + _CACHE_TTL_SECONDS
    with _CACHE_LOCK:
        _SUMMARY_CACHE[base] = _SummaryEntry(
            summary=snapshot.summary,
            generated_at=snapshot.generated_at,
            expires_at=expires_at,
            created_at=now_mono,
        )
        _SUMMARY_CACHE.move_to_end(base)
        _PAGE_CACHE[page_key] = _PageEntry(
            rows=snapshot.items,
            matched=snapshot.matched,
            generated_at=snapshot.generated_at,
            expires_at=expires_at,
            created_at=now_mono,
        )
        _PAGE_CACHE.move_to_end(page_key)
        _prune_cache(now_mono)
    del limit, offset


async def load_inventory_page(
    session,
    library_id: int,
    account_id: int,
    library_channel: int,
    library_account: int,
    *,
    category: str | None,
    reason: str | None,
    limit: int,
    offset: int,
    refresh: bool = False,
):
    """Return (summary, rows, matched, generated_at, stale).

    The cache holds only a small summary and bounded pages.  Concurrent
    requests for the same scope coalesce behind one in-flight query
    (singleflight); a failed refresh falls back to a bounded-age stale
    summary/page when one exists, never to a full-table Python scan.
    """
    base = _cache_key(session, library_id, account_id, library_channel, library_account)
    page_key = _page_key(base, category, reason, limit, offset)
    now_mono = time.monotonic()
    stale_fallback = None
    if refresh:
        previous = _lookup(base, page_key, now_mono, allow_stale=True)
        if previous is not None:
            stale_fallback = (previous[0], previous[1], previous[2], previous[3], True)
    cached = None if refresh else _lookup(base, page_key, now_mono, allow_stale=False)
    if cached is not None:
        return cached

    # Singleflight per base scope.  The leader queries; followers wait and
    # reuse the leader's outcome (or the bounded stale entry on failure).
    event: asyncio.Event | None = None
    leader = False
    with _CACHE_LOCK:
        event = _INFLIGHT.get(base)
        if event is None:
            event = asyncio.Event()
            _INFLIGHT[base] = event
            leader = True
    if not leader:
        await event.wait()
        with _CACHE_LOCK:
            outcome = _OUTCOMES.get(base)
        if outcome is not None:
            ok, outcome_page_key, payload = outcome
            if outcome_page_key == page_key:
                if ok:
                    return payload
                stale = stale_fallback or _lookup(base, page_key, time.monotonic(), allow_stale=True)
                if stale is not None:
                    return stale
                raise payload  # type: ignore[misc]
        # Different page key (or the leader vanished): serve our own page.
        cached = _lookup(base, page_key, time.monotonic(), allow_stale=False)
        if cached is not None:
            return cached
        return await _query_and_store(
            session, base, page_key, library_id, library_channel, library_account,
            category=category, reason=reason, limit=limit, offset=offset,
        )

    try:
        result = await _query_and_store(
            session, base, page_key, library_id, library_channel, library_account,
            category=category, reason=reason, limit=limit, offset=offset,
        )
        if refresh:
            _invalidate_other_pages(base, page_key)
        with _CACHE_LOCK:
            _OUTCOMES[base] = (True, page_key, result)
            _OUTCOMES.move_to_end(base)
            while len(_OUTCOMES) > _INFLIGHT_MAX_ENTRIES:
                _OUTCOMES.popitem(last=False)
        return result
    except Exception as exc:
        stale = stale_fallback or _lookup(base, page_key, time.monotonic(), allow_stale=True)
        with _CACHE_LOCK:
            _OUTCOMES[base] = (False, page_key, exc)
            _OUTCOMES.move_to_end(base)
            while len(_OUTCOMES) > _INFLIGHT_MAX_ENTRIES:
                _OUTCOMES.popitem(last=False)
        if stale is not None:
            return stale
        raise
    finally:
        with _CACHE_LOCK:
            _INFLIGHT.pop(base, None)
        event.set()


async def _query_and_store(
    session, base, page_key, library_id, library_channel, library_account,
    *, category, reason, limit, offset,
):
    snapshot = await query_inventory_snapshot(
        session,
        library_id,
        library_channel,
        library_account,
        category=category,
        reason=reason,
        limit=limit,
        offset=offset,
    )
    _store(base, page_key, snapshot, limit, offset)
    return (
        snapshot.summary,
        snapshot.items,
        snapshot.matched,
        snapshot.generated_at,
        False,
    )


def clear_cache() -> None:
    """Drop cached classifications (tests and explicit refreshes)."""
    with _CACHE_LOCK:
        _SUMMARY_CACHE.clear()
        _PAGE_CACHE.clear()
        _OUTCOMES.clear()
        _INFLIGHT.clear()


def filter_rows(
    rows: list[InventoryRow], category: str | None, reason: str | None
) -> list[InventoryRow]:
    """Compatibility helper for small in-memory test fixtures only."""
    selected = rows
    if category:
        selected = [row for row in selected if row.category == category]
    if reason:
        selected = [row for row in selected if row.reason == reason]
    return selected


def summarize(rows: list[InventoryRow]) -> dict:
    """Compatibility helper for small in-memory test fixtures only."""
    categories = {name: 0 for name in CATEGORY_ORDER}
    reasons: dict[str, int] = {}
    doc = {"known": 0, "unknown": 0, "not_applicable": 0}
    size = {"known": 0, "unknown": 0, "not_applicable": 0}
    material = {"current": 0, "legacy": 0, "unknown": 0, "not_applicable": 0}
    for row in rows:
        categories[row.category] += 1
        reasons[row.reason] = reasons.get(row.reason, 0) + 1
        doc[row.document_id] += 1
        size[row.document_size] += 1
        material[row.material] += 1
    reason_rows = [
        {"reason": code, "category": REASON_CATEGORY[code], "count": count}
        for code, count in sorted(
            reasons.items(),
            key=lambda item: (
                CATEGORY_ORDER.index(REASON_CATEGORY[item[0]]),
                -item[1],
                item[0],
            ),
        )
    ]
    complete = categories[CATEGORY_COMPLETE]
    legacy = categories[CATEGORY_LEGACY]
    return {
        "total": len(rows),
        "categories": categories,
        "reasons": reason_rows,
        "strong_evidence": complete,
        "identity": {
            "confirmed": complete,
            "legacy_unknown": legacy,
            "unknown": categories[CATEGORY_INSUFFICIENT] + categories[CATEGORY_CONFLICT],
            "conflict": categories[CATEGORY_CONFLICT],
            "insufficient": categories[CATEGORY_INSUFFICIENT],
            "not_applicable": categories[CATEGORY_NOT_APPLICABLE],
        },
        "document_id": doc,
        "document_size": size,
        "material": material,
    }
