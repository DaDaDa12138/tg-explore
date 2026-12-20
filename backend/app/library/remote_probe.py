"""Exact-version, metadata-only Telegram probes.

A probe is deliberately separate from content verification and archive
lifecycle state.  It observes remote message/document metadata for one exact
immutable version and records what happened; it never changes the current
pointer, jobs, parts, checks, manifests, cleanup, or reviews, and never reads
media bytes.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from types import SimpleNamespace

from sqlalchemy import select
from telethon import errors
from telethon.tl import types

from app.db.models import Library, LibraryFile, LibraryFileVersion, LibraryPart
from app.library import verification
from app.telegram.peers import (
    PeerIdentityError,
    canonical_channel_id,
    message_matches_channel,
)

MAX_PARTS = 32
TOTAL_BUDGET_SECONDS = 60.0
COOLDOWN_SECONDS = 5.0
MAX_GLOBAL_ACTIVE = 16
BATCH_MAX_TARGETS = 5
BATCH_MAX_PARTS = 64
PER_ACCOUNT_ACTIVE_LIMIT = 5
QUEUE_TTL_SECONDS = 30 * 60
ACTIVE_STATES = ("queued", "running")
CANDIDATE_STATES = frozenset({"verified", "failed"})


class ProbeTargetError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.message = message


class ProbeFailure(RuntimeError):
    def __init__(
        self,
        code: str,
        detail: str,
        *,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True)
class PartBinding:
    idx: int
    offset: int
    length: int
    message_id: int
    channel_id: int
    remote_account_id: int
    document_id: int
    document_size: int

    def canonical(self) -> list[int]:
        return [
            self.idx,
            self.offset,
            self.length,
            self.message_id,
            self.channel_id,
            self.remote_account_id,
            self.document_id,
            self.document_size,
        ]


@dataclass(frozen=True)
class TargetSnapshot:
    library_id: int
    account_id: int
    channel_id: int
    channel_access_hash: int
    file_id: int
    version_uuid: str
    target_role: str
    rel_path: str
    version_job_id: int
    version_state: str
    size: int
    sha256: str
    hash_provenance: str
    layout_hash: str
    fingerprint: str
    parts: tuple[PartBinding, ...]


def _fingerprint(library: Library, file_row: LibraryFile, version: LibraryFileVersion,
                 role: str, parts: tuple[PartBinding, ...]) -> str:
    material = {
        "library": {
            "id": int(library.id),
            "account_id": int(library.account_id or 0),
            "channel_id": int(library.channel_id or 0),
            "access_hash": int(library.channel_access_hash or 0),
        },
        "file": {
            "id": int(file_row.id),
            "library_id": int(file_row.library_id),
            "rel_path": str(file_row.rel_path or ""),
            "version_uuid": str(file_row.version_uuid or ""),
            "size": int(file_row.size or 0),
            "sha256": str(file_row.sha256 or ""),
            "hash_provenance": str(file_row.hash_provenance or ""),
            "status": str(file_row.status or ""),
        },
        "version": {
            "version_uuid": str(version.version_uuid or ""),
            "job_id": int(version.job_id or 0),
            "state": str(version.state or ""),
            "size": int(version.size or 0),
            "sha256": str(version.sha256 or ""),
            "hash_provenance": str(version.hash_provenance or ""),
            "parts_json": version.parts_json,
        },
        "target_role": role,
        "parts": [part.canonical() for part in parts],
    }
    raw = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def load_target(
    session,
    *,
    library_id: int,
    file_id: int,
    version_uuid: str,
    target_role: str,
) -> TargetSnapshot:
    """Read and validate one exact target; never resolve a legacy fallback."""
    version_uuid = str(version_uuid or "").strip()
    if not version_uuid or len(version_uuid) > 64:
        raise ProbeTargetError(422, "需要精确的非空版本 UUID")
    if target_role not in {"current", "candidate"}:
        raise ProbeTargetError(422, "target_role 必须是 current 或 candidate")
    library = await session.get(Library, int(library_id))
    if library is None:
        raise ProbeTargetError(404, "library not found")
    file_row = (
        await session.execute(
            select(LibraryFile).where(
                LibraryFile.id == int(file_id),
                LibraryFile.library_id == int(library_id),
                LibraryFile.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if file_row is None:
        raise ProbeTargetError(404, "file not found in library")
    version = (
        await session.execute(
            select(LibraryFileVersion).where(
                LibraryFileVersion.file_id == int(file_id),
                LibraryFileVersion.version_uuid == version_uuid,
            )
        )
    ).scalar_one_or_none()
    if version is None:
        raise ProbeTargetError(404, "exact version not found")

    current_uuid = str(file_row.version_uuid or "")
    if target_role == "current":
        if not current_uuid:
            raise ProbeTargetError(409, "当前索引没有精确版本标识，无法检查")
        if current_uuid != version_uuid:
            raise ProbeTargetError(409, "该版本不是当前索引，请按候选版本检查")
        if int(file_row.size or 0) != int(version.size or 0):
            raise ProbeTargetError(409, "当前索引大小与该版本记录不一致")
        if str(file_row.sha256 or "") != str(version.sha256 or ""):
            raise ProbeTargetError(409, "当前索引摘要与该版本记录不一致")
        if str(version.state or "") != "current":
            raise ProbeTargetError(409, "该版本不是当前版本记录")
    else:
        if current_uuid == version_uuid:
            raise ProbeTargetError(422, "当前索引版本不是候选版本")
        if str(version.state or "") not in CANDIDATE_STATES:
            raise ProbeTargetError(422, "只有待核查的已验证或失败候选版本可以检查")
        if current_uuid and int(file_row.size or 0) == int(version.size or 0) and str(file_row.sha256 or "") == str(version.sha256 or ""):
            # This is only an early UX guard, not an identity proof; a stale
            # exception can still have the same bytes.  It is deliberately not
            # used to reject a valid archive candidate.
            pass

    account_id = int(library.account_id or 0)
    channel_id = int(library.channel_id or 0)
    if account_id <= 0 or channel_id == 0 or library.channel_access_hash is None:
        raise ProbeTargetError(422, "媒体库缺少账号或频道访问标识")
    if int(version.size or 0) < 0:
        raise ProbeTargetError(422, "版本大小无效")
    if not isinstance(version.parts_json, list):
        raise ProbeTargetError(422, "该版本缺少分片布局缓存，不能进行精确检查")

    parts = list(
        (
            await session.execute(
                select(LibraryPart)
                .where(
                    LibraryPart.file_id == int(file_id),
                    LibraryPart.version_uuid == version_uuid,
                )
                .order_by(LibraryPart.idx)
            )
        ).scalars().all()
    )
    if not parts:
        raise ProbeTargetError(422, "该版本没有精确分片记录")
    if len(parts) > MAX_PARTS:
        raise ProbeTargetError(422, f"该版本有 {len(parts)} 个分片，单次检查最多 {MAX_PARTS} 个")

    expected_channel = canonical_channel_id(channel_id)
    bindings: list[PartBinding] = []
    for part in parts:
        idx = int(part.idx)
        message_id = int(part.message_id or 0)
        part_channel = canonical_channel_id(int(part.channel_id or 0))
        doc_id = int(part.document_id or 0)
        doc_size = int(part.document_size or 0)
        remote_account = int(part.remote_account_id or 0)
        if message_id <= 0:
            raise ProbeTargetError(422, f"第 {idx + 1} 个分片缺少远端消息标识")
        if part_channel != expected_channel:
            raise ProbeTargetError(422, f"第 {idx + 1} 个分片的频道身份不匹配")
        if remote_account != account_id:
            raise ProbeTargetError(422, f"第 {idx + 1} 个分片缺少匹配的远端账号身份")
        if doc_id <= 0 or doc_size != int(part.length or 0):
            raise ProbeTargetError(422, f"第 {idx + 1} 个分片缺少匹配的文档身份或大小")
        bindings.append(
            PartBinding(
                idx=idx,
                offset=int(part.offset),
                length=int(part.length),
                message_id=message_id,
                channel_id=part_channel,
                remote_account_id=remote_account,
                document_id=doc_id,
                document_size=doc_size,
            )
        )

    view = SimpleNamespace(
        size=int(version.size or 0),
        parts_json=version.parts_json,
        part_count=len(parts),
    )
    try:
        verification.check_layout(view, parts, library)
    except verification.VerificationError as exc:
        raise ProbeTargetError(422, f"该版本分片布局不一致：{exc}") from exc

    layout = verification.layout_hash(
        int(file_id), version_uuid, account_id, channel_id, parts
    )
    binding_tuple = tuple(bindings)
    fingerprint = _fingerprint(library, file_row, version, target_role, binding_tuple)
    return TargetSnapshot(
        library_id=int(library.id),
        account_id=account_id,
        channel_id=channel_id,
        channel_access_hash=int(library.channel_access_hash or 0),
        file_id=int(file_row.id),
        version_uuid=version_uuid,
        target_role=target_role,
        rel_path=str(file_row.rel_path or ""),
        version_job_id=int(version.job_id or 0),
        version_state=str(version.state or ""),
        size=int(version.size or 0),
        sha256=str(version.sha256 or ""),
        hash_provenance=str(version.hash_provenance or ""),
        layout_hash=layout,
        fingerprint=fingerprint,
        parts=binding_tuple,
    )


def _error_name(exc: BaseException) -> str:
    return type(exc).__name__.upper()


def _classify_remote_error(exc: BaseException) -> ProbeFailure:
    if isinstance(exc, ProbeFailure):
        return exc
    if isinstance(exc, asyncio.CancelledError):
        raise exc
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return ProbeFailure("timeout", "远端元数据检查超时，未完成")
    seconds = getattr(exc, "seconds", None)
    if isinstance(exc, errors.FloodWaitError) or "FLOOD" in _error_name(exc):
        wait = int(seconds) if seconds is not None else None
        return ProbeFailure(
            "rate_limited",
            "Telegram 限流，请稍后重新发起检查",
            retry_after_seconds=wait,
        )
    name = _error_name(exc)
    if any(token in name for token in (
        "CHANNELPRIVATE", "CHATADMINREQUIRED", "CHANNELINVALID", "USERBANNED",
        "FORBIDDEN", "AUTHKEY", "SESSIONREVOKED", "UNAUTHORIZED", "USERDEACTIVATED",
        "CHANNELPUBLIC", "USERNOTPARTICIPANT",
    )):
        return ProbeFailure("permission_denied", "当前账号没有读取该频道的权限")
    if "MESSAGEIDINVALID" in name:
        return ProbeFailure("missing", "远端消息不存在或已删除")
    if isinstance(exc, (ConnectionError, OSError)):
        return ProbeFailure("network", "网络连接失败，未完成检查")
    if isinstance(exc, errors.RPCError):
        text = str(exc).upper()
        if "FLOOD" in text:
            return ProbeFailure("rate_limited", "Telegram 限流，请稍后重新发起检查", retry_after_seconds=getattr(exc, "seconds", None))
        if "MESSAGE_ID_INVALID" in text:
            return ProbeFailure("missing", "远端消息不存在或已删除")
        if any(token in text for token in ("CHANNEL_PRIVATE", "CHANNEL_INVALID", "CHAT_ADMIN_REQUIRED", "FORBIDDEN", "AUTH_KEY")):
            return ProbeFailure("permission_denied", "当前账号没有读取该频道的权限")
    return ProbeFailure("unknown", "检查未完成，远端元数据无法确认")


def _message_document(message) -> object | None:
    return getattr(message, "document", None)


async def fetch_remote_metadata(runtime, snapshot: TargetSnapshot, part: PartBinding) -> None:
    """Read one message/document metadata only.  Never download or hash bytes."""
    client = getattr(runtime, "client", None)
    if client is None:
        raise ProbeFailure("offline", "账号未连接")
    peer = types.InputPeerChannel(int(snapshot.channel_id), int(snapshot.channel_access_hash))
    try:
        try:
            message = await client.get_messages(peer, ids=int(part.message_id))
        except Exception as exc:
            # A stale access hash is recoverable without touching any other
            # peer: refresh only this exact channel and retry once.
            if "CHANNELINVALID" in _error_name(exc):
                entity = await client.get_entity(types.PeerChannel(int(snapshot.channel_id)))
                if canonical_channel_id(int(getattr(entity, "id", 0) or 0)) != canonical_channel_id(snapshot.channel_id):
                    raise ProbeFailure("permission_denied", "当前账号没有读取该频道的权限") from exc
                fresh_peer = types.InputPeerChannel(
                    int(snapshot.channel_id), int(getattr(entity, "access_hash", 0) or 0)
                )
                message = await client.get_messages(fresh_peer, ids=int(part.message_id))
            else:
                raise
        if isinstance(message, (list, tuple)):
            message = message[0] if message else None
        if message is None:
            raise ProbeFailure("missing", "远端消息不存在或已删除")
        if int(getattr(message, "id", 0) or 0) != part.message_id:
            raise ProbeFailure("mismatch", "远端消息编号与记录不一致")
        try:
            if not message_matches_channel(message, snapshot.channel_id):
                raise ProbeFailure("mismatch", "远端消息所在频道与记录不一致")
        except (PeerIdentityError, TypeError, ValueError) as exc:
            raise ProbeFailure("mismatch", "远端消息所在频道与记录不一致") from exc
        document = _message_document(message)
        if document is None:
            raise ProbeFailure("mismatch", "远端消息不再包含预期的文档")
        doc_id = getattr(document, "id", None)
        doc_size = getattr(document, "size", None)
        if doc_id is None or int(doc_id) != part.document_id:
            raise ProbeFailure("mismatch", "远端文档身份与记录不一致")
        if doc_size is None or int(doc_size) != part.document_size:
            raise ProbeFailure("mismatch", "远端文档大小与记录不一致")
    except ProbeFailure:
        raise
    except Exception as exc:
        raise _classify_remote_error(exc) from exc



def preview_binding(
    library_id: int,
    snapshot: TargetSnapshot,
    action: str,
    active_id: int | None,
) -> str:
    """Bind a batch submission to the exact preview the operator saw."""
    material = {
        "library_id": int(library_id),
        "file_id": int(snapshot.file_id),
        "version_uuid": snapshot.version_uuid,
        "target_role": snapshot.target_role,
        "fingerprint": snapshot.fingerprint,
        "action": str(action),
        "active_id": int(active_id or 0),
    }
    raw = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def classify_applicability(
    session,
    *,
    library_id: int,
    file_id: int,
    version_uuid: str,
    target_role: str,
    target_fingerprint: str,
) -> str:
    """Return as_of/stale/unknown/invalid_target/invalid_role for a saved probe.

    This is read-only and never contacts Telegram.  A saved result is only
    current evidence when every target binding still matches.
    """
    if target_role not in {"current", "candidate"}:
        return "invalid_role"
    library = await session.get(Library, int(library_id))
    file_row = (
        await session.execute(
            select(LibraryFile).where(
                LibraryFile.id == int(file_id),
                LibraryFile.library_id == int(library_id),
            )
        )
    ).scalar_one_or_none()
    if library is None or file_row is None or getattr(file_row, "deleted_at", None) is not None:
        return "invalid_target"
    version = (
        await session.execute(
            select(LibraryFileVersion).where(
                LibraryFileVersion.file_id == int(file_id),
                LibraryFileVersion.version_uuid == str(version_uuid or ""),
            )
        )
    ).scalar_one_or_none()
    if version is None:
        return "invalid_target"
    if not str(target_fingerprint or ""):
        return "stale"
    try:
        snapshot = await load_target(
            session,
            library_id=int(library_id),
            file_id=int(file_id),
            version_uuid=str(version_uuid or ""),
            target_role=target_role,
        )
    except ProbeTargetError as exc:
        if exc.status_code == 404:
            return "invalid_target"
        if "账号或频道" in exc.message:
            return "unknown"
        return "stale"
    return "as_of" if snapshot.fingerprint == target_fingerprint else "stale"
