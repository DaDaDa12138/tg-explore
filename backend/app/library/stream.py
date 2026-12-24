"""Read a library file out of its Telegram parts.

The file is not one Telegram document: it is a sequence of documents, each
holding a contiguous byte range. This module turns those ranges back into one
logical stream, filling the sparse chunk cache on the way. It is the only place
that knows how a `LibraryFile` maps onto `LibraryPart` rows.
"""
from __future__ import annotations

import hashlib
import json
import logging
from bisect import bisect_right
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, AsyncIterator, Mapping

from sqlalchemy import select

from app.db.models import Library, LibraryFile, LibraryPart
from app.library.cache import ChunkCache, MessageCache, MissingPart
from app.library.runtime import library_runtime
from app.library.uploader import file_version
from app.telegram.peers import PeerIdentityError, canonical_channel_id

log = logging.getLogger(__name__)

# Sender.read_range asks Telegram for at most 512 KB per GetFile request.
READ_SLICE = 512 * 1024
I64_MIN = -(2**63)
I64_MAX = 2**63 - 1


def _strict_part_int(row: dict, key: str, index: int, *, minimum: int = 0) -> int:
    if key not in row:
        raise MissingPart(f"part {index}: missing {key}")
    value = row[key]
    if type(value) is not int:
        raise MissingPart(f"part {index}: {key} must be an integer")
    if value < I64_MIN or value > I64_MAX:
        raise MissingPart(f"part {index}: {key} is outside signed 64-bit range")
    if value < minimum:
        raise MissingPart(f"part {index}: {key} is below {minimum}")
    return value


def _optional_part_int(row: dict, key: str, index: int, *, minimum: int = 0) -> int:
    if key not in row:
        return 0
    return _strict_part_int(row, key, index, minimum=minimum)


def parts_of(file_row: LibraryFile) -> list[dict]:
    """Strictly parse the legacy JSON projection.

    The child table is the authority; this projection is only a compatibility
    fallback for rows with no child rows (and for callers without a DB).  Every
    value must be an exact built-in int: bool, float, numeric strings and
    overflowing values are rejected instead of silently becoming a part.
    """
    rows = file_row.parts_json or []
    if not isinstance(rows, list):
        raise MissingPart("parts_json is not a list")
    parts: list[dict] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise MissingPart(f"part {index}: entry is not an object")
        if "message_id" not in row:
            raise MissingPart(f"part {index}: missing message_id")
        idx = _strict_part_int(row, "idx", index)
        offset = _strict_part_int(row, "offset", index)
        length = _strict_part_int(row, "length", index, minimum=1)
        message_id = _strict_part_int(row, "message_id", index, minimum=1)
        channel_id = _optional_part_int(row, "channel_id", index, minimum=I64_MIN)
        document_id = _optional_part_int(row, "document_id", index)
        document_size = _optional_part_int(row, "document_size", index)
        remote_account_id = _optional_part_int(row, "remote_account_id", index)
        parts.append(
            {
                "idx": idx,
                "offset": offset,
                "length": length,
                "message_id": message_id,
                "channel_id": channel_id,
                "document_id": document_id,
                "document_size": document_size,
                "remote_account_id": remote_account_id,
            }
        )
    parts.sort(key=lambda row: row["offset"])
    _validate_part_map(parts)
    return parts


def _validate_part_map(parts: list[dict]) -> None:
    """Reject ambiguous topologies before any byte is requested."""
    seen: set[int] = set()
    messages: dict[int, set[int | None]] = {}
    for part in parts:
        idx = part["idx"]
        if type(idx) is not int:
            raise MissingPart(f"part {idx}: idx must be an integer")
        if idx < 0:
            raise MissingPart(f"part {idx}: idx is below 0")
        if idx in seen:
            raise MissingPart(f"duplicate part index {idx}")
        seen.add(idx)
        if part["offset"] < 0 or part["length"] <= 0 or part["message_id"] <= 0:
            raise MissingPart(f"part {idx}: invalid offset, length or message_id")
        if part.get("document_size", 0) < 0 or part.get("remote_account_id", 0) < 0:
            raise MissingPart(f"part {idx}: negative document or account metadata")
        if part["document_size"] and part["document_size"] != part["length"]:
            raise MissingPart(f"part {idx}: document size does not match its range")
        channel = int(part.get("channel_id") or 0)
        canonical: int | None = None
        if channel:
            try:
                canonical = canonical_channel_id(channel)
            except (PeerIdentityError, TypeError, ValueError) as exc:
                raise MissingPart(f"part {idx}: channel_id is not a channel peer") from exc
        part["canonical_channel_id"] = canonical
        message_id = int(part["message_id"])
        known = messages.get(message_id)
        if known is not None:
            # Unknown (channel_id=0) cannot prove it is a different peer. Two
            # unknown peers, an unknown and a known peer, or the same canonical
            # peer seen again all fail closed. Distinct known channels may
            # reuse a message id; the map keeps every canonical peer so a
            # third occurrence cannot hide behind the first one.
            if canonical is None or None in known or canonical in known:
                raise MissingPart(f"part {idx}: duplicate message identity")
            known.add(canonical)
        else:
            messages[message_id] = {canonical}
    ordered = sorted(parts, key=lambda item: item["offset"])
    for previous, current in zip(ordered, ordered[1:], strict=False):
        if previous["offset"] + previous["length"] > current["offset"]:
            raise MissingPart(
                f"parts {previous['idx']} and {current['idx']} overlap at {current['offset']}"
            )


def _validate_request_bounds(file_row: LibraryFile, start: int, length: int) -> None:
    if start < 0 or length < 0:
        raise MissingPart(f"invalid range {start}+{length}")
    size = int(getattr(file_row, "size", 0) or 0)
    if start > size or start + length > size:
        raise MissingPart(f"range {start}+{length} exceeds file size {size}")


def _validate_part_scope(library: Library, parts: list[dict]) -> None:
    """Validate account and channel scope locally, before any Telegram call."""
    account_id = int(getattr(library, "account_id", 0) or 0)
    try:
        library_channel = canonical_channel_id(int(getattr(library, "channel_id", 0) or 0))
    except (PeerIdentityError, TypeError, ValueError) as exc:
        raise MissingPart("library has an invalid channel identity") from exc
    for part in parts:
        remote_account = int(part.get("remote_account_id") or 0)
        if remote_account and remote_account != account_id:
            raise MissingPart(f"part {part['idx']} belongs to another account")
        if part.get("channel_id"):
            part_channel = part.get("canonical_channel_id")
            if part_channel is None:
                try:
                    part_channel = canonical_channel_id(int(part["channel_id"]))
                except (PeerIdentityError, TypeError, ValueError) as exc:
                    raise MissingPart(f"part {part['idx']}: channel_id is not a channel peer") from exc
                part["canonical_channel_id"] = part_channel
            if library_channel and part_channel != library_channel:
                raise MissingPart(f"part {part['idx']} belongs to another channel")


def _touched_parts(segments: list[tuple[dict, int, int]]) -> list[dict]:
    seen: set[int] = set()
    out: list[dict] = []
    for part, _local, _take in segments:
        marker = id(part)
        if marker not in seen:
            seen.add(marker)
            out.append(part)
    return out

def _segments(parts: list[dict], start: int, end: int) -> list[tuple[dict, int, int]]:
    """Map [start, end) onto parts, refusing gaps and overlaps.

    A short read must never be papered over by the next part's beginning: the
    bytes a caller receives have to sit at the offset it asked for. Every gap,
    overlap, duplicate index or missing message is an error, not a skip.
    """
    if start < 0 or end < start:
        raise MissingPart(f"invalid range {start}+{end - start}")
    if not parts:
        raise MissingPart("file has no uploaded parts")
    parts = sorted(parts, key=lambda item: item["offset"])
    offsets = [part["offset"] for part in parts]
    index = bisect_right(offsets, start) - 1
    if index < 0:
        raise MissingPart(f"range starts at {start}, before the first part at {offsets[0]}")
    if index > 0:
        previous = parts[index - 1]
        if previous["offset"] + previous["length"] > parts[index]["offset"]:
            raise MissingPart(
                f"parts {previous['idx']} and {parts[index]['idx']} overlap at "
                f"{parts[index]['offset']}"
            )
    cursor = start
    out: list[tuple[dict, int, int]] = []
    while cursor < end:
        if index >= len(parts):
            raise MissingPart(f"range {start}+{end - start} is not covered by parts")
        part = parts[index]
        part_end = part["offset"] + part["length"]
        if out and part["offset"] != cursor:
            raise MissingPart(
                f"parts are not contiguous at {cursor}: part {part['idx']} starts at {part['offset']}"
            )
        if part["offset"] > cursor:
            raise MissingPart(f"gap at {cursor} before part {part['idx']}")
        if part_end <= cursor:
            raise MissingPart(f"part {part['idx']} ends at {part_end}, before {cursor}")
        local = cursor - part["offset"]
        take = min(part["length"] - local, end - cursor)
        out.append((part, local, take))
        cursor += take
        index += 1
    return out


async def load_parts(db, file_row: LibraryFile) -> list[dict]:
    """Return the authoritative part map.

    Child rows are the single source of truth whenever they exist.  The JSON
    projection is used only for legacy/synthetic rows that have no children,
    and even then it is parsed strictly.  This prevents a stale projection
    from hiding a replaced document identity or a changed layout.
    """
    if db is None:
        return parts_of(file_row)
    version_uuid = str(getattr(file_row, "version_uuid", "") or "")
    async with db.read() as session:
        parts = (
            await session.execute(
                select(LibraryPart)
                .where(
                    LibraryPart.file_id == file_row.id,
                    LibraryPart.version_uuid == version_uuid,
                )
                .order_by(LibraryPart.idx)
            )
        ).scalars().all()
        # A concrete version is an identity boundary.  Never borrow child
        # rows from the pre-version empty UUID (or the JSON projection) when
        # that exact generation has no rows: that would mix two documents.
        # Empty UUID remains the valid legacy/synthetic fallback.
    if not parts:
        if version_uuid:
            raise MissingPart(
                "file version has no part rows; refusing an empty-UUID or parts_json fallback"
            )
        return parts_of(file_row)
    out = []
    for part in parts:
        idx = getattr(part, "idx", None)
        if type(idx) is not int:
            raise MissingPart("part row idx must be an integer")
        if not part.message_id:
            raise MissingPart(f"part {idx} has no message_id")
        optional = {
            "channel_id": getattr(part, "channel_id", None),
            "document_id": getattr(part, "document_id", None),
            "document_size": getattr(part, "document_size", None),
            "remote_account_id": getattr(part, "remote_account_id", None),
        }
        raw = {
            "idx": idx,
            "offset": getattr(part, "offset", None),
            "length": getattr(part, "length", None),
            "message_id": part.message_id,
            **{key: (0 if value is None else value) for key, value in optional.items()},
        }
        parsed = {
            "idx": _strict_part_int(raw, "idx", idx),
            "offset": _strict_part_int(raw, "offset", idx),
            "length": _strict_part_int(raw, "length", idx, minimum=1),
            "message_id": _strict_part_int(raw, "message_id", idx, minimum=1),
            "channel_id": _optional_part_int(raw, "channel_id", idx, minimum=I64_MIN),
            "document_id": _optional_part_int(raw, "document_id", idx),
            "document_size": _optional_part_int(raw, "document_size", idx),
            "remote_account_id": _optional_part_int(raw, "remote_account_id", idx),
        }
        out.append(parsed)
    _validate_part_map(out)
    return out


@dataclass(frozen=True)
class ReadSegment:
    part: Mapping[str, Any]
    local_start: int
    take: int


@dataclass(frozen=True)
class ReadPlan:
    """Immutable snapshot of everything one WebDAV read needs.

    The plan binds the file version, byte range, part topology and the locked
    legacy document identities.  A caller that has a plan must not reload the
    part map or silently fall back to a second snapshot.
    """

    library_id: int
    account_id: int
    channel_id: int
    file_id: int
    file_size: int
    file_mtime_ns: int
    version_uuid: str
    version: str
    start: int
    end: int
    part_count: int
    fingerprint: str
    segments: tuple[ReadSegment, ...]
    touched_parts: tuple[Mapping[str, Any], ...]
    legacy_touched_parts: int
    identity_locked: bool


def _plan_fingerprint(parts: list[Mapping[str, Any]]) -> str:
    rows = []
    for part in sorted(parts, key=lambda item: item["idx"]):
        rows.append(
            {
                "idx": int(part["idx"]),
                "offset": int(part["offset"]),
                "length": int(part["length"]),
                "message_id": int(part["message_id"]),
                "channel_id": part.get("canonical_channel_id"),
                "document_id": str(part.get("document_id") or ""),
                "document_size": int(part.get("document_size") or 0),
                "remote_account_id": int(part.get("remote_account_id") or 0),
            }
        )
    payload = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _freeze_plan(
    library: Library,
    file_row: LibraryFile,
    start: int,
    length: int,
    version: str,
    segments: list[tuple[dict, int, int]],
    part_count: int,
    *,
    fingerprint: str | None = None,
) -> ReadPlan:
    touched = _touched_parts(segments)
    frozen_by_idx: dict[int, Mapping[str, Any]] = {}
    frozen_parts: list[Mapping[str, Any]] = []
    for part in touched:
        frozen = MappingProxyType(dict(part))
        frozen_by_idx[part["idx"]] = frozen
        frozen_parts.append(frozen)
    frozen_segments = tuple(
        ReadSegment(frozen_by_idx[part["idx"]], local, take)
        for part, local, take in segments
    )
    legacy = sum(1 for part in touched if not part.get("document_id"))
    try:
        channel_id = canonical_channel_id(int(getattr(library, "channel_id", 0) or 0))
    except (PeerIdentityError, TypeError, ValueError):
        channel_id = 0
    return ReadPlan(
        library_id=int(getattr(library, "id", 0) or 0),
        account_id=int(getattr(library, "account_id", 0) or 0),
        channel_id=channel_id,
        file_id=int(getattr(file_row, "id", 0) or 0),
        file_size=int(getattr(file_row, "size", 0) or 0),
        file_mtime_ns=int(getattr(file_row, "mtime_ns", 0) or 0),
        version_uuid=str(getattr(file_row, "version_uuid", "") or ""),
        version=version,
        start=int(start),
        end=int(start + length),
        part_count=int(part_count),
        fingerprint=fingerprint if fingerprint is not None else _plan_fingerprint(frozen_parts),
        segments=frozen_segments,
        touched_parts=tuple(frozen_parts),
        legacy_touched_parts=legacy,
        identity_locked=legacy == 0,
    )


class LibraryStreamer:
    def __init__(
        self,
        *,
        db,
        runtimes,
        cache: ChunkCache,
        messages: MessageCache,
        read_slice: int = READ_SLICE,
    ) -> None:
        self.db = db
        self.runtimes = runtimes
        self.cache = cache
        self.messages = messages
        self.read_slice = max(4 * 1024, int(read_slice))

    async def _resolve_read_identity(
        self,
        runtime,
        library: Library,
        parts: list[dict],
        version: str,
        *,
        observer=None,
    ) -> None:
        """Lock every part touched by this read to its observed document identity.

        The caller has already validated the global part map, request bounds,
        scope and segments.  Only legacy parts actually touched by this read
        need a metadata lookup; all of them are resolved before any byte is
        yielded, so an equal-length replacement cannot be spliced mid-read.
        """
        before_calls = observer.metadata_calls if observer is not None else 0
        try:
            for part in parts:
                remote_account = int(part.get("remote_account_id") or 0)
                if remote_account and remote_account != int(getattr(library, "account_id", 0) or 0):
                    raise MissingPart(
                        f"part {part['idx']} belongs to another account"
                    )
                effective_channel = int(
                    part.get("channel_id") or getattr(library, "channel_id", 0) or 0
                )
                if part.get("document_id"):
                    continue
                message = await self.messages.get(
                    runtime,
                    library,
                    int(part["message_id"]),
                    version=version,
                    channel_id=effective_channel,
                    document_id="",
                    document_size=int(part["length"]),
                    force=True,
                    observer=observer,
                )
                document = getattr(message, "document", None)
                document_id = str(getattr(document, "id", "") or "")
                if not document_id:
                    raise MissingPart(
                        f"part {part['idx']}: message has no document identity"
                    )
                part["document_id"] = document_id
                if not part.get("document_size"):
                    part["document_size"] = int(part["length"])
        finally:
            if observer is not None:
                observer.note_identity_lock_call(observer.metadata_calls - before_calls)

    async def _prepare_read(
        self,
        library: Library,
        file_row: LibraryFile,
        parts: list[dict],
        start: int,
        length: int,
    ) -> tuple[str, list[tuple[dict, int, int]]]:
        version = file_version(int(file_row.size), int(getattr(file_row, "mtime_ns", 0) or 0))
        _validate_part_map(parts)
        _validate_request_bounds(file_row, start, length)
        _validate_part_scope(library, parts)
        segments = _segments(parts, start, start + length)
        return version, segments

    async def plan_read(
        self,
        library: Library,
        file_row: LibraryFile,
        start: int,
        length: int,
        *,
        parts: list[dict] | None = None,
    ) -> tuple[str, list[tuple[dict, int, int]]]:
        """Plan and validate a read locally without contacting Telegram."""
        _validate_request_bounds(file_row, start, length)
        if length == 0:
            return file_version(int(file_row.size), int(getattr(file_row, "mtime_ns", 0) or 0)), []
        if parts is None:
            parts = await load_parts(self.db, file_row)
        return await self._prepare_read(library, file_row, parts, start, length)

    async def build_read_plan(
        self,
        library: Library,
        file_row: LibraryFile,
        start: int,
        length: int,
        *,
        parts: list[dict] | None = None,
    ) -> ReadPlan:
        """Build a local, immutable plan without contacting Telegram."""
        _validate_request_bounds(file_row, start, length)
        version = file_version(int(file_row.size), int(getattr(file_row, "mtime_ns", 0) or 0))
        if length == 0:
            return _freeze_plan(
                library,
                file_row,
                start,
                0,
                version,
                [],
                len(parts or []),
                fingerprint=_plan_fingerprint(parts or []),
            )
        if parts is None:
            parts = await load_parts(self.db, file_row)
        version, segments = await self._prepare_read(library, file_row, parts, start, length)
        return _freeze_plan(
            library,
            file_row,
            start,
            length,
            version,
            segments,
            len(parts),
            fingerprint=_plan_fingerprint(parts),
        )

    async def lock_read_plan(
        self,
        plan: ReadPlan,
        library: Library,
        *,
        observer=None,
    ) -> ReadPlan:
        """Lock touched legacy document identities and return a new plan."""
        if plan.library_id != int(getattr(library, "id", 0) or 0):
            raise MissingPart("read plan belongs to another library")
        if plan.account_id != int(getattr(library, "account_id", 0) or 0):
            raise MissingPart("read plan belongs to another account")
        try:
            expected_channel = canonical_channel_id(int(getattr(library, "channel_id", 0) or 0))
        except (PeerIdentityError, TypeError, ValueError) as exc:
            raise MissingPart("library has an invalid channel identity") from exc
        if plan.channel_id != expected_channel:
            raise MissingPart("read plan belongs to another channel")
        if plan.identity_locked:
            return plan
        runtime = library_runtime(self.runtimes, library.account_id)
        if runtime is None or runtime.client is None:
            raise MissingPart("account is not connected")
        working = [dict(part) for part in plan.touched_parts]
        await self._resolve_read_identity(
            runtime, library, working, plan.version, observer=observer
        )
        locked = {part["idx"]: part for part in working}
        segments = [
            (locked[segment.part["idx"]], segment.local_start, segment.take)
            for segment in plan.segments
        ]
        locked_plan = _freeze_plan(
            library,
            type(
                "PlanFile",
                (),
                {
                    "id": plan.file_id,
                    "size": plan.file_size,
                    "mtime_ns": plan.file_mtime_ns,
                    "version_uuid": plan.version_uuid,
                },
            )(),
            plan.start,
            plan.end - plan.start,
            plan.version,
            segments,
            plan.part_count,
            fingerprint=plan.fingerprint,
        )
        return locked_plan

    async def iter_range(
        self,
        library: Library,
        file_row: LibraryFile,
        start: int,
        length: int,
        *,
        observer=None,
        plan: ReadPlan | None = None,
    ) -> AsyncIterator[bytes]:
        if length < 0:
            raise MissingPart(f"invalid range {start}+{length}")
        _validate_request_bounds(file_row, start, length)
        if length == 0:
            return
        if plan is None:
            plan = await self.build_read_plan(
                library, file_row, start, length
            )
            plan = await self.lock_read_plan(plan, library, observer=observer)
        else:
            if (
                plan.file_id != int(getattr(file_row, "id", 0) or 0)
                or plan.file_size != int(getattr(file_row, "size", 0) or 0)
                or plan.file_mtime_ns != int(getattr(file_row, "mtime_ns", 0) or 0)
                or plan.version_uuid != str(getattr(file_row, "version_uuid", "") or "")
                or plan.start != start
                or plan.end != start + length
            ):
                raise MissingPart("read plan does not match the requested file snapshot")
            if plan.library_id != int(getattr(library, "id", 0) or 0):
                raise MissingPart("read plan belongs to another library")
            if plan.account_id != int(getattr(library, "account_id", 0) or 0):
                raise MissingPart("read plan belongs to another account")
            try:
                expected_channel = canonical_channel_id(int(getattr(library, "channel_id", 0) or 0))
            except (PeerIdentityError, TypeError, ValueError) as exc:
                raise MissingPart("library has an invalid channel identity") from exc
            if plan.channel_id != expected_channel:
                raise MissingPart("read plan belongs to another channel")
            if not plan.identity_locked:
                plan = await self.lock_read_plan(plan, library, observer=observer)
        runtime = library_runtime(self.runtimes, library.account_id)
        if runtime is None or runtime.client is None:
            raise MissingPart("account is not connected")
        first = True
        for segment in plan.segments:
            async for chunk in self._iter_part(
                runtime,
                library,
                file_row,
                dict(segment.part),
                segment.local_start,
                segment.local_start + segment.take,
                single_part=plan.part_count == 1,
                observer=observer,
                version=plan.version,
            ):
                if first and observer is not None:
                    observer.mark_reader_first_chunk()
                    first = False
                yield chunk

    async def _iter_part(
        self,
        runtime,
        library: Library,
        file_row: LibraryFile,
        part: dict,
        local_start: int,
        local_end: int,
        *,
        single_part: bool = False,
        observer=None,
        version: str | None = None,
    ) -> AsyncIterator[bytes]:
        chunk_size = self.cache.chunk_bytes
        version = version or file_version(int(file_row.size), int(getattr(file_row, "mtime_ns", 0) or 0))
        # A file-level tg_file_id only represents a single-part document.  For
        # a split file use a per-part id when the manifest captured one; never
        # apply part 0's document id to every part.
        document_id = str(part.get("document_id") or "")
        if not document_id and single_part:
            document_id = str(getattr(file_row, "tg_file_id", "") or "")
        effective_channel = int(
            part.get("channel_id") or getattr(library, "channel_id", 0) or 0
        )
        access_hash = int(getattr(library, "channel_access_hash", 0) or 0)
        pos = local_start
        while pos < local_end:
            chunk_idx = pos // chunk_size
            chunk_start = chunk_idx * chunk_size
            block_len = min(chunk_size, part["length"] - chunk_start)
            if block_len <= 0:
                break
            block = await self.cache.get(
                library_id=library.id,
                sha256=file_row.sha256 or "",
                part_idx=int(part["idx"]),
                chunk_idx=int(chunk_idx),
                loader=lambda chunk_start=chunk_start, block_len=block_len: self._load_block(
                    runtime,
                    library,
                    part["message_id"],
                    chunk_start,
                    block_len,
                    version=version,
                    channel_id=effective_channel,
                    document_id=document_id,
                    part_length=int(part["length"]),
                    observer=observer,
                ),
                expected=block_len,
                version=version,
                message_id=int(part["message_id"]),
                channel_id=effective_channel,
                document_id=document_id,
                offset=int(part["offset"]),
                part_length=int(part["length"]),
                account_id=int(getattr(library, "account_id", 0) or 0),
                channel_access_hash=access_hash,
                observer=observer,
            )
            take_from = max(0, pos - chunk_start)
            take_to = min(len(block), local_end - chunk_start)
            if take_to <= take_from:
                raise MissingPart(
                    f"short chunk at part {part['idx']} offset {chunk_start}: "
                    f"{len(block)} of {block_len} bytes"
                )
            lease_path = self.cache.path_for(
                library.id,
                file_row.sha256 or "",
                int(part["idx"]),
                int(chunk_idx),
                version=version,
                message_id=int(part["message_id"]),
                channel_id=effective_channel,
                document_id=document_id,
                offset=int(part["offset"]),
                part_length=int(part["length"]),
                account_id=int(getattr(library, "account_id", 0) or 0),
                channel_access_hash=access_hash,
            )
            # Hold the chunk pinned while the ASGI response yields it so a
            # concurrent eviction cannot unlink the file underneath egress.
            async with self.cache.lease_path(lease_path):
                yield block[take_from:take_to]
            pos = chunk_start + take_to

    async def _load_block(
        self,
        runtime,
        library: Library,
        message_id: int,
        offset: int,
        length: int,
        *,
        version: str,
        channel_id: int,
        document_id: str,
        part_length: int,
        observer=None,
    ) -> bytes:
        message = await self.messages.get(
            runtime,
            library,
            message_id,
            version=version,
            channel_id=channel_id,
            document_id=document_id,
            document_size=part_length,
            observer=observer,
        )
        sender = runtime.sender
        if sender is None:
            raise MissingPart("account has no sender")
        out = bytearray()
        cursor = offset
        remaining = length
        while remaining > 0:
            want = min(self.read_slice, remaining)
            data = await sender.read_range(message, cursor, want)
            if not data:
                raise MissingPart(f"Telegram returned no data at {cursor} of message {message_id}")
            if len(data) > want:
                data = data[:want]
            if observer is not None:
                observer.note_upstream(len(data))
            out.extend(data)
            cursor += len(data)
            remaining -= len(data)
        return bytes(out)

    async def read_exact(
        self,
        library: Library,
        file_row: LibraryFile,
        offset: int,
        length: int,
        *,
        force: bool = False,
        parts: list[dict] | None = None,
        observer=None,
    ) -> bytes:
        """Direct read used by verification; bypasses the disk cache on purpose."""
        if length < 0:
            raise MissingPart(f"invalid range {offset}+{length}")
        _validate_request_bounds(file_row, offset, length)
        if length == 0:
            return b""
        if parts is None:
            parts = await load_parts(self.db, file_row)
        version, segments = await self._prepare_read(library, file_row, parts, offset, length)
        runtime = library_runtime(self.runtimes, library.account_id)
        if runtime is None or runtime.client is None:
            raise MissingPart("account is not connected")
        await self._resolve_read_identity(
            runtime, library, _touched_parts(segments), version, observer=observer
        )
        out = bytearray()
        for part, local, want in segments:
            effective_channel = int(
                part.get("channel_id") or getattr(library, "channel_id", 0) or 0
            )
            message = await self.messages.get(
                runtime,
                library,
                part["message_id"],
                version=version,
                channel_id=effective_channel,
                document_id=(
                    str(part.get("document_id") or "")
                    if part.get("document_id")
                    else (
                        str(getattr(file_row, "tg_file_id", "") or "")
                        if len(parts) == 1
                        else ""
                    )
                ),
                document_size=int(part["length"]),
                force=force,
                observer=observer,
            )
            sender = runtime.sender
            if sender is None:
                raise MissingPart("account has no sender")
            got = 0
            while got < want:
                slice_len = min(self.read_slice, want - got)
                data = await sender.read_range(message, local + got, slice_len)
                if not data:
                    raise MissingPart(f"short read at {offset + len(out) + got}")
                if len(data) > slice_len:
                    data = data[:slice_len]
                if observer is not None:
                    observer.note_upstream(len(data))
                out.extend(data)
                got += len(data)
        return bytes(out)

    async def hash_range(
        self,
        library: Library,
        file_row: LibraryFile,
        offset: int,
        length: int,
        *,
        block: int = 4 * 1024 * 1024,
        force: bool = False,
        parts: list[dict] | None = None,
        observer=None,
    ) -> str:
        """SHA-256 of a remote range without holding the whole range in memory."""
        import hashlib

        if length < 0:
            raise MissingPart(f"invalid range {offset}+{length}")
        _validate_request_bounds(file_row, offset, length)
        if length == 0:
            return hashlib.sha256().hexdigest()
        if parts is None:
            parts = await load_parts(self.db, file_row)
        version, segments = await self._prepare_read(library, file_row, parts, offset, length)
        runtime = library_runtime(self.runtimes, library.account_id)
        if runtime is None or runtime.client is None:
            raise MissingPart("account is not connected")
        await self._resolve_read_identity(
            runtime, library, _touched_parts(segments), version, observer=observer
        )
        digest = hashlib.sha256()
        cursor = offset
        remaining = length
        while remaining > 0:
            want = min(block, remaining)
            digest.update(
                await self.read_exact(
                    library, file_row, cursor, want, force=force, parts=parts, observer=observer
                )
            )
            cursor += want
            remaining -= want
        return digest.hexdigest()
