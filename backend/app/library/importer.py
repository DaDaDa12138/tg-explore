"""Rebuild a library index from messages that already exist in a channel.

Uploads write a ``tgcopy-library-manifest/1`` JSON document into the channel and
give every part a ``#tgcopy`` caption. A fresh deployment has an empty SQLite
database but the channel still has those messages, so this module parses either
source and recreates ``LibraryFile``/``LibraryPart`` rows without downloading
the media again.
"""
from __future__ import annotations

import json
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Iterable

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    LIB_FILE_DONE,
    LIB_FILE_FAILED,
    LIB_PART_SENT,
    LibraryDir,
    LibraryFile,
    LibraryFileVersion,
    LibraryPart,
)
from app.library import scanner
from app.utils import now

MANIFEST_FORMAT = "tgcopy-library-manifest/1"
MAX_PART_COUNT = 1_000_000
_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CAPTION_TOKEN_RE = re.compile(
    r"#tgcopy\s+k=(?P<sha>[0-9a-fA-F]{1,64})\s+p=(?P<idx>\d+)/(?P<total>\d+)\s+s=(?P<size>\d+)"
)
_CAPTION_PART_RE = re.compile(r"^part\s+(?P<idx>\d+)/(?P<total>\d+)\s+·\s+(?P<size>\d+)\s+bytes$")


class ImportError(ValueError):
    """A manifest or caption cannot be trusted."""


@dataclass(frozen=True)
class ImportPart:
    idx: int
    offset: int
    length: int
    message_id: int
    channel_id: int = 0
    document_id: int | None = None
    document_dc_id: int | None = None
    document_size: int | None = None
    remote_account_id: int | None = None


@dataclass(frozen=True)
class ImportFile:
    rel_path: str
    size: int
    sha256: str
    mime: str
    parts: tuple[ImportPart, ...]
    source_id: int = 0
    version_uuid: str = ""
    generation: int = 0
    hash_provenance: str = ""
    manifest_uuid: str = ""
    source_hash: str = ""
    parent_version_uuid: str = ""
    tombstone: bool = False


@dataclass
class ParsedImport:
    files: list[ImportFile] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    duplicate_paths: list[str] = field(default_factory=list)
    tombstones: list[str] = field(default_factory=list)
    manifest_uuid: str = ""
    generation: int = 0
    library_id: int = 0
    account_id: int = 0
    channel_id: int = 0
    source_hash: str = ""


def _clean_rel(value: Any) -> str:
    if not isinstance(value, str):
        raise ImportError("path is not a string")
    try:
        cleaned = scanner.clean_rel(value)
    except scanner.PathError as exc:
        raise ImportError(str(exc)) from exc
    if not cleaned:
        raise ImportError("empty path")
    if cleaned.startswith("../") or cleaned == ".." or "/../" in f"/{cleaned}/":
        raise ImportError("path escapes the library root")
    if len(cleaned) > 1024:
        raise ImportError("path is too long")
    return cleaned


def _normalise_parts(parts: Iterable[ImportPart], size: int) -> tuple[ImportPart, ...]:
    ordered = sorted(parts, key=lambda part: (part.offset, part.idx))
    if not ordered:
        raise ImportError("file has no parts")
    normalised: list[ImportPart] = []
    expected = 0
    seen_messages: set[tuple[int, int]] = set()
    for index, part in enumerate(ordered):
        if part.offset != expected:
            raise ImportError("parts are not contiguous")
        if part.length <= 0 or part.message_id <= 0:
            raise ImportError("part has an invalid length or message id")
        channel_id = int(part.channel_id or 0)
        if channel_id < 0:
            raise ImportError("part channel must be a raw channel id")
        message_key = (channel_id, int(part.message_id))
        if message_key in seen_messages:
            raise ImportError("parts reference the same remote message")
        seen_messages.add(message_key)
        document_id = part.document_id
        document_size = part.document_size
        document_dc_id = part.document_dc_id
        remote_account_id = part.remote_account_id
        if document_id is None:
            if any(
                value not in (None, 0)
                for value in (document_size, document_dc_id, remote_account_id)
            ):
                raise ImportError("part has a partial remote document identity")
        else:
            document_id = int(document_id)
            if document_id <= 0:
                raise ImportError("part has an invalid remote document id")
            document_size = part.length if document_size is None else int(document_size)
            if document_size != part.length:
                raise ImportError("remote document size does not match part length")
            if document_dc_id is not None and int(document_dc_id) <= 0:
                raise ImportError("part has an invalid remote document DC")
            if remote_account_id is not None and int(remote_account_id) <= 0:
                raise ImportError("part has an invalid remote account id")
            document_dc_id = None if document_dc_id is None else int(document_dc_id)
            remote_account_id = None if remote_account_id is None else int(remote_account_id)
        normalised.append(
            ImportPart(
                index,
                part.offset,
                part.length,
                part.message_id,
                channel_id,
                document_id,
                document_dc_id,
                document_size,
                remote_account_id,
            )
        )
        expected += part.length
    if expected != size:
        raise ImportError("parts do not add up to the file size")
    return tuple(normalised)


def validate_file(file: ImportFile) -> str | None:
    try:
        if not file.rel_path or not file.size or file.size <= 0:
            return "empty path or size"
        _clean_rel(file.rel_path)
        if file.sha256 and not _SHA_RE.match(file.sha256):
            return "invalid sha256"
        _normalise_parts(file.parts, file.size)
    except (ImportError, TypeError, ValueError) as exc:
        return str(exc)
    return None


def _optional_positive_int(value: Any, label: str) -> int | None:
    # Manifests written for legacy/unknown identity use 0 as "unknown".
    if value in (None, "", 0, "0"):
        return None
    parsed = int(value)
    if parsed <= 0:
        raise ImportError(f"part has an invalid {label}")
    return parsed


def parse_manifest(
    payload: bytes,
    *,
    source_id: int = 0,
    max_files: int = 200_000,
) -> ParsedImport:
    """Parse one manifest document. Invalid entries are reported, not raised."""
    parsed = ParsedImport()
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ImportError(f"invalid manifest JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ImportError("manifest is not an object")
    if data.get("format") != MANIFEST_FORMAT:
        raise ImportError("unsupported manifest format")
    parsed.manifest_uuid = str(data.get("manifest_uuid") or "")
    parsed.generation = int(data.get("generation") or 0)
    parsed.library_id = int(data.get("library_id") or 0)
    parsed.account_id = int(data.get("account_id") or 0)
    parsed.channel_id = int(data.get("channel_id") or 0)
    parsed.source_hash = str(data.get("source_hash") or "")
    raw_files = data.get("files")
    if not isinstance(raw_files, list):
        raise ImportError("manifest has no files list")

    seen: set[str] = set()
    for position, item in enumerate(raw_files):
        if len(parsed.files) >= max_files:
            parsed.errors.append(f"manifest has more than {max_files} files")
            break
        if not isinstance(item, dict):
            parsed.errors.append(f"file #{position}: not an object")
            continue
        try:
            rel_path = _clean_rel(item.get("rel_path"))
        except ImportError as exc:
            parsed.errors.append(f"file #{position}: {exc}")
            continue
        if rel_path in seen:
            parsed.errors.append(f"{rel_path}: duplicate path in manifest")
            if rel_path not in parsed.duplicate_paths:
                parsed.duplicate_paths.append(rel_path)
            continue
        seen.add(rel_path)
        if bool(item.get("tombstone")):
            parsed.tombstones.append(rel_path)
            continue
        try:
            size = int(item.get("size") or 0)
            raw_parts = item.get("parts")
            if not isinstance(raw_parts, list):
                raise ImportError("parts is not a list")
            if len(raw_parts) > MAX_PART_COUNT:
                raise ImportError("too many parts")
            parts: list[ImportPart] = []
            for part in raw_parts:
                if not isinstance(part, dict):
                    raise ImportError("part is not an object")
                parts.append(
                    ImportPart(
                        idx=int(part.get("idx") or 0),
                        offset=int(part.get("offset") or 0),
                        length=int(part.get("length") or 0),
                        message_id=int(part.get("message_id") or 0),
                        channel_id=int(part.get("channel_id") or 0),
                        document_id=_optional_positive_int(part.get("document_id"), "document_id"),
                        document_dc_id=_optional_positive_int(
                            part.get("document_dc_id"), "document_dc_id"
                        ),
                        document_size=_optional_positive_int(
                            part.get("document_size"), "document_size"
                        ),
                        remote_account_id=_optional_positive_int(
                            part.get("remote_account_id"), "remote_account_id"
                        ),
                    )
                )
            file = ImportFile(
                rel_path=rel_path,
                size=size,
                sha256=str(item.get("sha256") or "").lower(),
                mime=str(item.get("mime") or "")[:128],
                parts=_normalise_parts(parts, size),
                source_id=source_id,
                version_uuid=str(item.get("version_uuid") or ""),
                generation=int(item.get("generation") or parsed.generation or 0),
                hash_provenance=str(item.get("hash_provenance") or "")
                or ("import_claim_unverified" if str(item.get("sha256") or "") else "absent"),
                manifest_uuid=parsed.manifest_uuid,
                source_hash=parsed.source_hash,
                parent_version_uuid=str(item.get("parent_version_uuid") or ""),
            )
        except (ImportError, TypeError, ValueError) as exc:
            parsed.errors.append(f"{rel_path}: {exc}")
            continue
        error = validate_file(file)
        if error:
            parsed.errors.append(f"{rel_path}: {error}")
            continue
        parsed.files.append(file)
    return parsed


class CaptionCollector:
    """Incrementally collect part captions without retaining Telethon messages."""

    def __init__(self, *, max_files: int = 200_000) -> None:
        self.max_files = max_files
        self._groups: dict[str, list[tuple[int, int, int, int, int | None, int | None]]] = defaultdict(list)
        self._errors: list[str] = []

    def add(
        self,
        message_id: int,
        caption: str | None,
        document_size: int | None,
        *,
        document_id: int | None = None,
        document_dc_id: int | None = None,
    ) -> None:
        if not caption or not document_size or document_size <= 0:
            return
        lines = [line.strip() for line in caption.splitlines() if line.strip()]
        if len(lines) < 3 or lines[0].startswith("tgcopy manifest"):
            return
        match = _CAPTION_PART_RE.match(lines[1])
        token = _CAPTION_TOKEN_RE.search(caption)
        if match is None or token is None:
            return
        try:
            rel_path = _clean_rel(lines[0])
            idx = int(match.group("idx"))
            total = int(match.group("total"))
            size = int(match.group("size"))
        except (ImportError, ValueError):
            return
        if idx <= 0 or total <= 0 or idx > total or size != document_size:
            return
        if token.group("idx") != str(idx) or token.group("total") != str(total):
            return
        if int(token.group("size")) != size:
            return
        if len(self._groups) >= self.max_files and rel_path not in self._groups:
            self._errors.append(f"caption scan has more than {self.max_files} files")
            return
        document_id = int(document_id) if document_id else None
        document_dc_id = int(document_dc_id) if document_dc_id else None
        self._groups[rel_path].append(
            (idx, total, message_id, size, document_id, document_dc_id)
        )

    def finish(self) -> ParsedImport:
        parsed = ParsedImport(errors=list(self._errors))
        for rel_path, rows in self._groups.items():
            total = rows[0][1]
            if any(row[1] != total for row in rows):
                parsed.errors.append(f"{rel_path}: inconsistent part totals")
                continue
            by_idx = {row[0]: row for row in rows}
            if len(by_idx) != total:
                parsed.errors.append(f"{rel_path}: missing caption parts")
                continue
            parts: list[ImportPart] = []
            offset = 0
            for idx in range(1, total + 1):
                row = by_idx.get(idx)
                if row is None:
                    parts = []
                    break
                parts.append(
                    ImportPart(
                        idx - 1,
                        offset,
                        row[3],
                        row[2],
                        document_id=row[4],
                        document_dc_id=row[5],
                        document_size=row[3] if row[4] else None,
                    )
                )
                offset += row[3]
            if not parts:
                parsed.errors.append(f"{rel_path}: missing caption parts")
                continue
            file = ImportFile(
                rel_path=rel_path,
                size=offset,
                sha256="",
                mime="",
                parts=tuple(parts),
                source_id=max(row[2] for row in rows),
            )
            error = validate_file(file)
            if error:
                parsed.errors.append(f"{rel_path}: {error}")
                continue
            parsed.files.append(file)
        parsed.files.sort(key=lambda item: item.rel_path)
        return parsed


def parse_caption_messages(messages: Iterable[Any], *, max_files: int = 200_000) -> ParsedImport:
    collector = CaptionCollector(max_files=max_files)
    for message in messages:
        document = getattr(message, "document", None)
        collector.add(
            int(getattr(message, "id", 0) or 0),
            getattr(message, "caption", None),
            int(getattr(document, "size", 0) or 0) if document is not None else None,
            document_id=int(getattr(document, "id", 0) or 0) if document is not None else None,
            document_dc_id=(
                int(getattr(document, "dc_id", 0) or 0) if document is not None else None
            ),
        )
    return collector.finish()


def merge_files(files: Iterable[ImportFile]) -> list[ImportFile]:
    """Keep the newest manifest record for each path."""
    best: dict[str, ImportFile] = {}
    for file in files:
        old = best.get(file.rel_path)
        if old is None or file.source_id > old.source_id:
            best[file.rel_path] = file
    return sorted(best.values(), key=lambda item: item.rel_path)


async def ensure_dirs(
    session: AsyncSession,
    library_id: int,
    rel_path: str,
    *,
    include_self: bool = False,
) -> None:
    """Create missing ``LibraryDir`` rows for a path's ancestors."""
    cleaned = scanner.clean_rel(rel_path or "")
    if not cleaned:
        return
    parts = cleaned.split("/")
    count = len(parts) if include_self else len(parts) - 1
    for index in range(1, count + 1):
        current = "/".join(parts[:index])
        exists = await session.execute(
            select(LibraryDir.id).where(
                LibraryDir.library_id == library_id,
                LibraryDir.rel_path == current,
            )
        )
        if exists.scalar_one_or_none() is None:
            session.add(LibraryDir(library_id=library_id, rel_path=current))
    await session.flush()


async def replace_file_index(
    session: AsyncSession,
    *,
    library_id: int,
    job_id: int | None,
    file: ImportFile,
    error: str = "",
    channel_id: int = 0,
) -> str:
    """Insert/update one file and its parts. Returns done/skipped/failed."""
    await ensure_dirs(session, library_id, file.rel_path)
    row = (
        await session.execute(
            select(LibraryFile).where(
                LibraryFile.library_id == library_id,
                LibraryFile.rel_path == file.rel_path,
            )
        )
    ).scalar_one_or_none()

    if row is not None and row.status == LIB_FILE_DONE:
        # Never overwrite a playable record. A differing manifest is reported by
        # the caller as a skipped conflict, not silently merged.
        return "skipped"

    if row is None:
        name = PurePosixPath(file.rel_path).name
        row = LibraryFile(
            library_id=library_id,
            job_id=job_id,
            rel_path=file.rel_path,
            name=name[:255],
            ext=PurePosixPath(name).suffix.lower().lstrip(".")[:16],
            media_kind=scanner.kind_of(name),
        )
        session.add(row)
        await session.flush()
    else:
        existing_parts = (
            await session.execute(
                select(LibraryPart).where(LibraryPart.file_id == row.id).order_by(LibraryPart.idx)
            )
        ).scalars().all()
        if existing_parts:
            row.superseded_parts_json = [
                {
                    "idx": int(part.idx),
                    "offset": int(part.offset),
                    "length": int(part.length),
                    "message_id": int(part.message_id or 0),
                    "channel_id": int(part.channel_id or 0),
                    "document_id": part.document_id,
                    "document_size": part.document_size,
                    "remote_account_id": part.remote_account_id,
                    "status": part.status,
                    "send_random_id": part.send_random_id,
                }
                for part in existing_parts
            ]
            row.superseded_at = now()
        await session.execute(delete(LibraryPart).where(LibraryPart.file_id == row.id))

    row.job_id = job_id
    row.size = file.size
    row.sha256 = file.sha256
    row.hash_provenance = "import_claim_unverified" if file.sha256 else "absent"
    row.version_uuid = file.version_uuid or uuid.uuid4().hex
    row.mime = file.mime
    if error:
        row.part_count = 0
        row.message_ids = []
        row.parts_json = []
        row.status = LIB_FILE_FAILED
        row.error = error[:2000]
        row.verified_at = None
        row.uploaded_at = None
        return "failed"
    row.part_count = len(file.parts)
    row.message_ids = [part.message_id for part in file.parts]
    row.parts_json = [
        {
            "idx": part.idx,
            "offset": part.offset,
            "length": part.length,
            "message_id": part.message_id,
            "channel_id": int(part.channel_id or channel_id),
            "document_id": part.document_id,
            "document_size": part.document_size,
            "remote_account_id": part.remote_account_id,
            "status": LIB_PART_SENT,
        }
        for part in file.parts
    ]
    row.status = LIB_FILE_DONE
    row.error = ""
    # A manifest/caption rebuild proves the index shape, not that the current
    # remote bytes were re-hashed or that this deployment uploaded them.
    row.verified_at = None
    row.uploaded_at = None
    row.cleanup_state = "retained"
    row.cleanup_reason = "imported version requires independent verification"
    await session.execute(
        update(LibraryFileVersion)
        .where(
            LibraryFileVersion.file_id == row.id,
            LibraryFileVersion.state == "current",
        )
        .values(state="superseded")
    )
    session.add(
        LibraryFileVersion(
            file_id=row.id,
            version_uuid=row.version_uuid,
            job_id=int(row.job_id or 0),
            size=int(file.size),
            mtime_ns=0,
            sha256=str(file.sha256 or ""),
            hash_provenance=row.hash_provenance,
            parts_json=list(row.parts_json or []),
            state="current",
        )
    )
    for part in file.parts:
        session.add(
            LibraryPart(
                file_id=row.id,
                idx=part.idx,
                version_uuid=row.version_uuid,
                offset=part.offset,
                length=part.length,
                message_id=part.message_id,
                channel_id=int(part.channel_id or channel_id),
                document_id=part.document_id,
                document_dc_id=part.document_dc_id,
                document_size=part.document_size,
                remote_account_id=part.remote_account_id,
                status=LIB_PART_SENT,
            )
        )
    return "done"


@dataclass(frozen=True)
class ExistingFile:
    """Minimal row shape used by the restore dry-run planner."""

    rel_path: str
    size: int = 0
    sha256: str = ""
    status: str = ""
    deleted_at: object | None = None
    version_uuid: str = ""
    hash_provenance: str = ""
    versions: tuple[str, ...] = ()
    part_map: tuple[tuple[int, ...], ...] = ()


@dataclass
class RestorePlan:
    """What a manifest would add or conflict with; never writes anything."""

    added: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    deleted_markers: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, list[str]]:
        return {
            "added": sorted(self.added),
            "conflicts": sorted(self.conflicts),
            "deleted_markers": sorted(self.deleted_markers),
            "unknown": sorted(self.unknown),
            "missing": sorted(self.missing),
            "unchanged": sorted(self.unchanged),
        }


def _part_map_signature(parts: Iterable[ImportPart]) -> tuple[tuple[int, ...], ...]:
    return tuple(
        (
            int(part.idx),
            int(part.offset),
            int(part.length),
            int(part.message_id or 0),
            int(part.channel_id or 0),
            int(part.document_id or 0),
            int(part.document_dc_id or 0),
            int(part.document_size or 0),
            int(part.remote_account_id or 0),
        )
        for part in sorted(parts, key=lambda item: int(item.idx))
    )


def plan_restore(
    files: Iterable[ImportFile],
    existing: Iterable[ExistingFile],
    *,
    duplicate_paths: Iterable[str] = (),
    tombstones: Iterable[str] = (),
) -> RestorePlan:
    """Classify a restore manifest without changing the database.

    The manifest is ordered by nothing in particular; duplicate paths, missing
    part identities, tombstones and multiple local versions are surfaced instead
    of being silently merged.
    """
    plan = RestorePlan()
    by_path: dict[str, list[ExistingFile]] = {}
    for row in existing:
        by_path.setdefault(row.rel_path, []).append(row)
    seen: set[str] = set()
    for path in duplicate_paths:
        if path and path not in plan.conflicts:
            plan.conflicts.append(path)
        seen.add(path)
    for path in tombstones:
        if path and path not in plan.deleted_markers:
            plan.deleted_markers.append(path)
        seen.add(path)
    counts: dict[str, int] = {}
    files = list(files)
    for file in files:
        counts[file.rel_path] = counts.get(file.rel_path, 0) + 1
    for file in files:
        path = file.rel_path
        if counts.get(path, 0) > 1:
            if path not in plan.conflicts:
                plan.conflicts.append(path)
            seen.add(path)
            continue
        seen.add(path)
        if (
            not file.parts
            or int(file.size or 0) <= 0
            or any(int(part.message_id or 0) <= 0 for part in file.parts)
        ):
            plan.missing.append(path)
            continue
        if any(not part.document_id for part in file.parts):
            plan.unknown.append(path)
            continue
        rows = by_path.get(path, [])
        live = [row for row in rows if row.deleted_at is None]
        if not rows:
            plan.added.append(path)
            continue
        if not live:
            plan.deleted_markers.append(path)
            continue
        versions = {str(row.version_uuid or "") for row in live if row.version_uuid}
        if len(live) > 1 or len(versions) > 1:
            plan.conflicts.append(path)
            continue
        row = live[0]
        if (
            str(file.version_uuid or "")
            and str(row.version_uuid or "")
            and str(file.version_uuid) != str(row.version_uuid)
        ):
            plan.conflicts.append(path)
            continue
        if (
            str(file.version_uuid or "")
            and row.versions
            and str(file.version_uuid) not in row.versions
        ):
            plan.conflicts.append(path)
            continue
        if not str(file.sha256 or ""):
            plan.unknown.append(path)
            continue
        if int(row.size or 0) != int(file.size) or str(row.sha256 or "") != str(
            file.sha256 or ""
        ):
            plan.conflicts.append(path)
            continue
        manifest_map = _part_map_signature(file.parts)
        if manifest_map and not row.part_map:
            plan.unknown.append(path)
            continue
        if manifest_map and row.part_map and manifest_map != row.part_map:
            plan.conflicts.append(path)
            continue
        plan.unchanged.append(path)
    for path, rows in by_path.items():
        if path not in seen and any(row.deleted_at is not None for row in rows):
            plan.deleted_markers.append(path)
    return plan
