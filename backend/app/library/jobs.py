"""The background worker that turns a local folder into Telegram parts.

One job at a time. A job scans the selected paths, writes the file rows, uploads
each file as a sequence of independent documents, verifies what landed and
finally publishes a manifest message. Every step is checkpointed in SQLite, so a
restart resumes at the next part instead of starting the folder again.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import stat
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from telethon import errors
from telethon.tl import types

from app.db.models import (
    LIB_CHECK_FAILED,
    LIB_CHECK_OK,
    LIB_CHECK_QUEUED,
    LIB_CHECK_RUNNING,
    LIB_FILE_DONE,
    LIB_FILE_FAILED,
    LIB_FILE_HASHING,
    LIB_FILE_PENDING,
    LIB_FILE_SKIPPED,
    LIB_FILE_UPLOADING,
    LIB_FILE_VERIFYING,
    LIB_JOB_CANCELLED,
    LIB_JOB_DONE,
    LIB_JOB_FAILED,
    LIB_JOB_PAUSED,
    LIB_JOB_QUEUED,
    LIB_JOB_RUNNING,
    LIB_JOB_SCANNING,
    LIB_PART_PENDING,
    LIB_PART_SEND_PREPARED,
    LIB_PART_SEND_SENDING,
    LIB_PART_SEND_SENT,
    LIB_PART_SEND_UNKNOWN,
    LIB_PART_SENT,
    LIB_PART_UPLOADING,
    LIB_PART_VERIFIED,
    Account,
    Library,
    LibraryCleanup,
    LibraryFile,
    LibraryFileCheck,
    LibraryFileVersion,
    LibraryJob,
    LibraryManifestEvent,
    LibraryManifestGeneration,
    LibraryPart,
    LibraryQuarantineIntent,
    LibraryRemoteProbe,
    LibrarySourceCleanup,
    LibraryTraffic,
    LibraryWatchSource,
)
from app.library import importer, integrity, remote_probe, scanner, uploader, verification
from app.library.origin import parse_origin_claim, read_completion_claim_with_root
from app.library.runtime import library_runtime
from app.library.source_roles import source_category
from app.telegram.peers import canonical_channel_id, message_channel_id, message_matches_channel
from app.telegram.send_ack import SendAckUnknownError
from app.utils import human_bytes, now, utc_iso

log = logging.getLogger(__name__)

def _receipt_identity_matches(intent: LibraryQuarantineIntent, receipt) -> bool:
    """Whether a durable receipt proves this exact intent, not just its file.

    Matching file/version alone is not enough: two quarantine attempts can
    exist for one version.  The receipt must carry the intent's library and
    either an exact job/check binding or at least two independent source
    identity fields captured with the intent.
    """
    def val(name: str):
        if isinstance(receipt, dict):
            return receipt.get(name)
        return getattr(receipt, name, None)

    intent_library = int(intent.library_id or 0)
    receipt_library = int(val("library_id") or 0)
    if not intent_library or receipt_library != intent_library:
        return False
    if not int(intent.file_id or 0) or int(val("file_id") or 0) != int(intent.file_id):
        return False
    if not str(intent.version_uuid or "") or str(val("version_uuid") or "") != str(intent.version_uuid):
        return False

    strong = False
    for name in ("job_id", "check_id"):
        expected = getattr(intent, name, None)
        if expected is not None:
            if val(name) != expected:
                return False
            strong = True
    intent_generation = int(intent.manifest_generation or 0)
    receipt_generation = int(val("manifest_generation") or 0)
    if intent_generation and receipt_generation != intent_generation:
        return False

    source_proof = 0
    intent_path = str(intent.source_path or "")
    receipt_path = str(val("source_path") or "")
    if intent_path:
        if receipt_path != intent_path:
            return False
        source_proof += 1
    for name in ("source_size", "source_mtime_ns", "source_ino", "source_dev", "source_ctime_ns"):
        expected = int(getattr(intent, name, 0) or 0)
        actual = int(val(name) or 0)
        if expected and actual != expected:
            return False
        if expected and actual:
            source_proof += 1
    return strong or source_proof >= 2


SAMPLE_BYTES = 1024 * 1024
PART_ATTEMPTS = 4
VERIFY_TIMEOUT = 180.0
VERIFY_MIN_RATE = 1 * 1024 * 1024  # bytes/s floor for full-part hash timeouts
WATCH_SETTLE_SECONDS = 5.0
# Hidden directory under a watch source that holds files rejected by the
# integrity gate. Hidden names are skipped by scanner.scan_source.
QUARANTINE_DIR = ".quarantine"
ACTIVE_JOB_STATUSES = {LIB_JOB_QUEUED, LIB_JOB_SCANNING, LIB_JOB_RUNNING, LIB_JOB_PAUSED}
ACTIVE_FILE_STATUSES = {
    LIB_FILE_PENDING,
    LIB_FILE_HASHING,
    LIB_FILE_UPLOADING,
    LIB_FILE_VERIFYING,
}


CLEANUP_LAYOUT_VERSION = 2
TRUSTED_HASH_PROVENANCE = frozenset({"original_local_bound", "trusted_authenticated_backup"})
VERIFY_RANK = {"": 0, "size": 1, "sample": 2, "full": 3}
# Cleanup requires content evidence, never metadata alone.
CLEANUP_MIN_VERIFY_RANK = VERIFY_RANK["sample"]
TERMINAL_CLEANUP_STATES = frozenset(
    {"cleaned", "deleted", "external_missing", "quarantine_conflict", "unknown"}
)
UNRESOLVED_INTENT_STATES = frozenset(
    {"pending", "quarantined", "quarantine_conflict", "unknown"}
)


def _parts_for_version(row: LibraryFile, parts: list[LibraryPart]) -> list[LibraryPart]:
    """Return the exact part map for the live/current version of a file.

    ``library_parts`` rows from staging/failed candidates share the file id but
    must never leak into a manifest or a read of the current version.  Legacy
    rows without a version_uuid are only a fallback when no versioned rows exist.
    """
    version = str(getattr(row, "version_uuid", "") or "")
    selected = [
        part
        for part in parts
        if int(part.file_id) == int(row.id)
        and str(getattr(part, "version_uuid", "") or "") == version
    ]
    if not selected and version:
        selected = [
            part
            for part in parts
            if int(part.file_id) == int(row.id)
            and str(getattr(part, "version_uuid", "") or "") == ""
        ]
    return sorted(selected, key=lambda item: int(item.idx))


def _manifest_files_projection(
    rows: list[LibraryFile], parts: list[LibraryPart]
) -> list[dict]:
    """Canonical manifest file projection used for hashing and validation.

    The projection deliberately contains only immutable evidence: mutable
    send/verify status is not part of a manifest receipt.  Parts are selected
    for the row's current version, never across candidate generations.
    """
    by_file: dict[int, list[dict]] = {}
    for row in rows:
        for part in _parts_for_version(row, parts):
            by_file.setdefault(int(row.id), []).append(
                {
                    "idx": int(part.idx),
                    "offset": int(part.offset),
                    "length": int(part.length),
                    "message_id": int(part.message_id or 0),
                    "channel_id": int(part.channel_id or 0),
                    "document_id": int(getattr(part, "document_id", 0) or 0),
                    "document_dc_id": int(getattr(part, "document_dc_id", 0) or 0),
                    "document_size": int(getattr(part, "document_size", 0) or 0),
                    "remote_account_id": int(getattr(part, "remote_account_id", 0) or 0),
                }
            )
    return [
        {
            "rel_path": row.rel_path,
            "size": int(row.size),
            "sha256": row.sha256,
            "hash_provenance": str(getattr(row, "hash_provenance", "") or "legacy_unknown"),
            "version_uuid": str(getattr(row, "version_uuid", "") or ""),
            "mime": row.mime,
            "part_count": int(row.part_count),
            "parts": by_file.get(int(row.id), []),
        }
        for row in sorted(rows, key=lambda item: item.rel_path)
    ]




class DocumentIdentityMismatch(RuntimeError):
    """The remote document id differs from the immutable part identity."""


class DocumentIdentityMissing(RuntimeError):
    """A content read needed a document id but the response had none."""


def source_matches(
    path: Path,
    size: int,
    mtime_ns: int,
    *,
    ino: int = 0,
    dev: int = 0,
    ctime_ns: int = 0,
) -> bool:
    """Return True when the source still matches the uploaded file row.

    Size and mtime alone are not an identity: a replacement can preserve both.
    Compare device/inode when the row recorded them, and treat a missing path
    as already gone.  The cleanup gate still records a receipt before unlinking.
    """
    try:
        stat_result = path.stat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if (
        int(stat_result.st_size) != int(size)
        or int(stat_result.st_mtime_ns) != int(mtime_ns)
    ):
        return False
    if ino and int(stat_result.st_ino) != int(ino):
        return False
    if dev and int(stat_result.st_dev) != int(dev):
        return False
    if ctime_ns and int(stat_result.st_ctime_ns) != int(ctime_ns):
        return False
    return True


def _message_channel_id(message) -> int:
    """Return the raw channel id; reject users/groups and malformed peers."""
    try:
        return message_channel_id(message)
    except ValueError:
        return 0


@dataclass
class InspectionResult:
    """Everything one remote inspection proved, ready for an atomic CAS."""

    bytes_checked: int = 0
    observed_document_ids: list[int] = field(default_factory=list)
    identity_state: str = ""
    hash_source: str = ""
    source: verification.SourceSnapshot | None = None
    version: str = ""
    layout_hash: str = ""
    content_sha256: str = ""
    hash_provenance: str = ""


def _message_identity(message, expected_size: int) -> tuple[int, int, int] | None:
    """Return (document_id, dc_id, size) only for a well-formed document."""
    document = getattr(message, "document", None) if message is not None else None
    if document is None:
        return None
    try:
        document_id = int(getattr(document, "id", 0) or 0)
        document_size = int(getattr(document, "size", 0) or 0)
        dc_id = int(getattr(document, "dc_id", 0) or 0)
    except (TypeError, ValueError):
        return None
    if document_id <= 0 or document_size != int(expected_size):
        return None
    return document_id, dc_id, document_size


def _trusted_file_hash(row: LibraryFile) -> str:
    value = str(getattr(row, "sha256", "") or "").strip().lower()
    if len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value):
        return ""
    if str(getattr(row, "hash_provenance", "") or "") not in TRUSTED_HASH_PROVENANCE:
        return ""
    return value


def _manifest_source_hash(library: Library, rows: list[LibraryFile], parts: list[LibraryPart]) -> str:
    """Hash the exact logical files, versions and remote part map of a job."""
    return hashlib.sha256(
        json.dumps(
            {
                "library_id": int(library.id),
                "library_name": str(getattr(library, "name", "")),
                "account_id": int(getattr(library, "account_id", 0) or 0),
                "channel_id": int(getattr(library, "channel_id", 0) or 0),
                "files": _manifest_files_projection(rows, parts),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def _manifest_payload_matches(
    library: Library, job: LibraryJob, rows: list[LibraryFile], parts: list[LibraryPart]
) -> bool:
    """Validate the canonical manifest payload against the database state."""
    try:
        payload = json.loads(str(job.manifest_payload or ""))
    except (TypeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    expected_keys = {
        "format",
        "library_id",
        "library_name",
        "job_id",
        "manifest_uuid",
        "generation",
        "created_at",
        "files",
    }
    if set(payload) != expected_keys:
        return False
    if payload.get("format") != "tgcopy-library-manifest/1":
        return False
    if int(payload.get("library_id") or 0) != int(library.id):
        return False
    if str(payload.get("library_name") or "") != str(getattr(library, "name", "")):
        return False
    if int(payload.get("job_id") or 0) != int(job.id):
        return False
    if str(payload.get("manifest_uuid") or "") != str(job.manifest_uuid or ""):
        return False
    if int(payload.get("generation") or 0) != int(job.manifest_generation or 0):
        return False
    if payload.get("created_at") != utc_iso(job.manifest_created_at):
        return False
    return payload.get("files") == _manifest_files_projection(rows, parts)


def _manifest_source_hash_legacy(library: Library, rows: list[LibraryFile], parts: list[LibraryPart]) -> str:
    """Pre-054 source hash, kept so an old unknown manifest is not abandoned."""
    by_file: dict[int, list[dict]] = {}
    for part in parts:
        by_file.setdefault(int(part.file_id), []).append(
            {
                "idx": int(part.idx),
                "offset": int(part.offset),
                "length": int(part.length),
                "message_id": int(part.message_id or 0),
                "channel_id": int(part.channel_id or 0),
                "document_id": int(getattr(part, "document_id", 0) or 0),
                "document_dc_id": int(getattr(part, "document_dc_id", 0) or 0),
                "document_size": int(getattr(part, "document_size", 0) or 0),
                "remote_account_id": int(getattr(part, "remote_account_id", 0) or 0),
                "status": part.status,
            }
        )
    source_files = [
        {
            "rel_path": row.rel_path,
            "size": int(row.size),
            "sha256": row.sha256,
            "mime": row.mime,
            "part_count": int(row.part_count),
            "parts": by_file.get(int(row.id), []),
        }
        for row in rows
    ]
    return hashlib.sha256(
        json.dumps(
            {
                "library_id": int(library.id),
                "library_name": str(getattr(library, "name", "")),
                "account_id": int(getattr(library, "account_id", 0) or 0),
                "channel_id": int(getattr(library, "channel_id", 0) or 0),
                "files": source_files,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def _identity_state(parts: list[LibraryPart]) -> str:
    """Confirmed only when every part has a persisted immutable identity."""
    if not parts:
        return "legacy_unknown"
    for part in parts:
        if not int(getattr(part, "document_id", 0) or 0):
            return "legacy_unknown"
        if not part.send_random_id:
            return "legacy_unknown"
    return "confirmed"


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, length in sorted((int(a), int(b)) for a, b in intervals):
        if length <= 0:
            continue
        end = start + length
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _snapshot_parts(parts: list[LibraryPart], previous: list | None = None) -> list:
    current = [
        {
            "idx": int(part.idx),
            "offset": int(part.offset),
            "length": int(part.length),
            "message_id": int(part.message_id or 0),
            "channel_id": int(part.channel_id or 0),
            "document_id": int(getattr(part, "document_id", 0) or 0),
            "document_size": int(getattr(part, "document_size", 0) or 0),
            "remote_account_id": int(getattr(part, "remote_account_id", 0) or 0),
            "status": part.status,
        }
        for part in parts
        if part.message_id
    ]
    if not current:
        return list(previous or [])
    if previous:
        # Keep one bounded previous layout; current layout is still in parts.
        return list(previous)[-10000:] + current
    return current


def open_for_write(path: Path) -> bool:
    """Return True while any process still holds a writable descriptor.

    Size and mtime can look stable between two scans while a producer keeps the
    file open (a resumed copy, a scraper rewriting metadata, or a slow network
    writer).  /proc is host-visible even for container processes, so this is a
    cheap last gate before the only local copy is unlinked.  Permission errors
    are treated as "not open": the caller has already checked identity and the
    completion claim where one is required.
    """
    target = str(path)
    prefix = target + os.sep
    try:
        procs = list(Path("/proc").iterdir())
    except OSError:
        return False
    for proc in procs:
        if not proc.name.isdigit():
            continue
        fd_dir = proc / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                link = os.readlink(fd)
            except OSError:
                continue
            if link != target and not link.startswith(prefix):
                continue
            try:
                info = (proc / "fdinfo" / fd.name).read_text()
            except OSError:
                continue
            for line in info.splitlines():
                if line.startswith("flags:"):
                    try:
                        flags = int(line.split()[1], 8)
                    except (IndexError, ValueError):
                        break
                    if flags & (os.O_WRONLY | os.O_RDWR):
                        return True
                    break
    return False


class RetryLater(RuntimeError):
    """The account or channel is not usable right now; put the job back.

    `delay` is how long the queue must leave the job alone. A FloodWait carries the
    server's own deadline: retrying earlier only extends it.
    """

    def __init__(self, message: str, *, delay: float = 60.0) -> None:
        super().__init__(message)
        self.delay = max(1.0, float(delay))


def _verify_error_category(exc: BaseException) -> str:
    """Classify a verification failure without exposing provider details."""
    if isinstance(exc, errors.FloodError):
        return "rate_limit"
    if isinstance(exc, DocumentIdentityMismatch):
        return "integrity"
    if isinstance(exc, DocumentIdentityMissing):
        return "metadata"
    text = str(exc).lower()
    if "hash provenance" in text:
        return "provenance"
    if "local source unavailable" in text:
        return "local_source"
    if "source file changed" in text or "layout changed" in text:
        return "source_changed"
    if "binding changed" in text:
        return "binding"
    if "path escapes" in text:
        return "path"
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if "rate limit" in text or "flood" in text:
        return "rate_limit"
    if "permission" in text or "forbidden" in text or "admin" in text:
        return "permission"
    if "not connected" in text or "account is" in text:
        return "account"
    if "another channel" in text or "belongs" in text:
        return "channel"
    if "mismatch" in text or "does not match" in text:
        return "integrity"
    if any(
        token in text
        for token in (
            "not every part",
            "part index",
            "part sizes",
            "part ",
            "reuses remote",
            "unsupported verification",
        )
    ):
        return "parts"
    if "metadata" in text or "document size" in text:
        return "metadata"
    return "unknown"


def _safe_verify_error(exc: BaseException) -> str:
    """Return a stable, safe error string stored on the file row."""
    category = _verify_error_category(exc)
    messages = {
        "local_source": "本地源不存在，无法进行内容校验；可改用远端元数据检查",
        "provenance": "可信哈希来源不可用，无法进行无源内容校验",
        "source_changed": "本地源或分片布局在校验期间发生变化，已停止本次校验",
        "binding": "文件所属账号或频道已变化，无法把本次结果记为当前版本",
        "path": "库内路径无效，无法定位本地源",
        "timeout": "远端校验超时，稍后重试",
        "rate_limit": "Telegram 限流，稍后重试",
        "permission": "缺少读取该频道消息的权限",
        "account": "账号未连接，稍后重试",
        "channel": "远端消息与当前频道不匹配",
        "integrity": "内容校验不一致，远端分片可能需要修复",
        "parts": "分片索引不完整或存在冲突，无法确认远端内容",
        "metadata": "远端消息元数据无法确认",
        "unknown": "校验未完成，无法确认远端内容",
    }
    return f"verify:{category}:{messages[category]}"


class LibraryWorker:
    def __init__(self, *, settings, db, runtimes, streamer, cache) -> None:
        self.settings = settings
        self.db = db
        self.runtimes = runtimes
        self.streamer = streamer
        self.cache = cache
        self._task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._probe_task: asyncio.Task | None = None
        self._probe_event: asyncio.Event | None = None
        self._running = False
        self._last_send = 0.0
        # (watch_source_id, relative_path) -> (size, mtime_ns, first_seen_monotonic)
        self._watch_seen: dict[tuple[int, str], tuple[int, int, float]] = {}
        # (watch_source_id, relative_path) -> (size, mtime_ns, problem)
        self._integrity_seen: dict[tuple[int, str], tuple[int, int, str]] = {}

    def start(self) -> None:
        if self._task is not None:
            return
        self._running = True
        self._probe_event = asyncio.Event()
        self._task = asyncio.create_task(self._run_forever(), name="library-worker")
        self._watch_task = asyncio.create_task(self._watch_forever(), name="library-watch")
        self._probe_task = asyncio.create_task(self._probe_forever(), name="library-remote-probe")

    def notify_probe(self) -> None:
        """Wake the probe loop after a manual request; safe before start."""
        if self._probe_event is not None:
            self._probe_event.set()

    async def stop(self) -> None:
        self._running = False
        tasks = [task for task in (self._task, self._watch_task, self._probe_task) if task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._task = None
        self._watch_task = None
        self._probe_task = None
        self._probe_event = None

    async def _recover_stale_jobs(self) -> None:
        """A job cannot survive a restart, but its sent parts can.

        Put interrupted jobs back in the queue: `_process_file` skips parts that
        already have a message id, so recovery resumes instead of re-uploading.
        """
        async with self.db.write() as session:
            result = await session.execute(
                update(LibraryJob)
                .where(LibraryJob.status.in_({LIB_JOB_SCANNING, LIB_JOB_RUNNING}))
                .values(status=LIB_JOB_QUEUED, started_at=None, next_run_at=now())
            )
        if result.rowcount:
            log.info("library: requeued %s interrupted job(s)", result.rowcount)

    async def _recover_cleanups(self) -> None:
        """Finish deletes that were committed but interrupted before the index closed.

        The intent row is written before Telegram is touched; the index rows are
        removed only after every message delete succeeded. A crash in between
        therefore leaves a pending intent, never an index that points at deleted
        messages or a file that vanished without a trace.
        """
        async with self.db.read() as session:
            rows = list(
                (
                    await session.execute(
                        select(LibraryCleanup)
                        .where(
                            LibraryCleanup.state.in_({"pending", "failed"}),
                            LibraryCleanup.attempts < 5,
                        )
                        .order_by(LibraryCleanup.id)
                        .limit(20)
                    )
                ).scalars().all()
            )
        finished = 0
        for cleanup in rows:
            runtime = library_runtime(self.runtimes, cleanup.account_id)
            if runtime is None or runtime.client is None:
                continue
            peer = (
                types.InputPeerChannel(int(cleanup.channel_id), int(cleanup.channel_access_hash))
                if cleanup.channel_access_hash
                else types.PeerChannel(int(cleanup.channel_id))
            )
            messages = [int(item) for item in (cleanup.message_ids or [])]
            if messages:
                # AUD-022: re-check references at retry time. Another row may
                # have been pointed at the same Telegram message after the
                # intent was written; deleting it would make that row dangle.
                async with self.db.read() as session:
                    shared = set(
                        (
                            await session.execute(
                                select(LibraryPart.message_id).where(
                                    LibraryPart.message_id.in_(messages),
                                    LibraryPart.file_id != cleanup.file_id,
                                    LibraryPart.channel_id == int(cleanup.channel_id or 0),
                                )
                            )
                        ).scalars()
                    )
                messages = [message for message in messages if message not in shared]
            failed: list[int] = []
            for start in range(0, len(messages), 100):
                batch = messages[start : start + 100]
                try:
                    await runtime.client.delete_messages(peer, batch)
                except Exception as exc:
                    log.warning("library: cleanup %s retry failed: %s", cleanup.id, exc)
                    failed.extend(batch)
            if failed:
                async with self.db.write() as session:
                    row = await session.get(LibraryCleanup, cleanup.id)
                    if row is not None:
                        row.state = "failed"
                        row.attempts = int(row.attempts or 0) + 1
                        row.last_error = f"could not delete {len(failed)} Telegram part(s)"[:500]
                continue
            async with self.db.write() as session:
                if cleanup.file_id is not None:
                    await session.execute(
                        delete(LibraryPart).where(LibraryPart.file_id == cleanup.file_id)
                    )
                    file_row = await session.get(LibraryFile, cleanup.file_id)
                    if file_row is not None:
                        await session.delete(file_row)
                row = await session.get(LibraryCleanup, cleanup.id)
                if row is not None:
                    row.state = "done"
                    row.last_error = ""
                    row.message_ids = []
            finished += 1
        if finished:
            log.info("library: closed %s interrupted delete intent(s)", finished)

    async def _recover_remote_probes(self) -> None:
        """Never replay an in-flight network probe across a restart."""
        async with self.db.write() as session:
            result = await session.execute(
                update(LibraryRemoteProbe)
                .where(LibraryRemoteProbe.state == "running")
                .values(
                    state="interrupted",
                    result_code="interrupted",
                    detail="服务重启导致检查中断，可重新发起检查",
                    finished_at=now(),
                )
            )
        if result.rowcount:
            log.info("library: interrupted %s unfinished remote probe(s)", result.rowcount)

    async def _probe_forever(self) -> None:
        await asyncio.sleep(5)
        try:
            await self._recover_remote_probes()
        except Exception:
            log.exception("library: remote probe recovery failed")
        while self._running:
            try:
                worked = await self._process_remote_probe()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("library: remote probe loop failed")
                worked = False
            if worked:
                continue
            event = self._probe_event
            if event is None:
                return
            event.clear()
            try:
                await asyncio.wait_for(event.wait(), timeout=3.0)
            except TimeoutError:
                pass

    async def _process_remote_probe(self) -> bool:
        async with self.db.write() as session:
            current = now()
            # Expired queue entries are terminal and never touch Telegram.
            expired = await session.execute(
                update(LibraryRemoteProbe)
                .where(
                    LibraryRemoteProbe.state == "queued",
                    LibraryRemoteProbe.expires_at.is_not(None),
                    LibraryRemoteProbe.expires_at <= current,
                )
                .values(
                    state="expired",
                    result_code="expired",
                    detail="排队已超过 30 分钟，尚未开始远端检查",
                    finished_at=current,
                    updated_at=current,
                )
            )
            if expired.rowcount:
                log.info("library: expired %s queued remote probe(s)", expired.rowcount)

            # Yield to upload/scan work that is running now or immediately due.
            # Paused or future-retry jobs are not "currently uploading" and must
            # not starve a safe metadata probe window.
            blocking_job = await session.scalar(
                select(LibraryJob.id)
                .where(
                    or_(
                        LibraryJob.status.in_([LIB_JOB_SCANNING, LIB_JOB_RUNNING]),
                        and_(
                            LibraryJob.status == LIB_JOB_QUEUED,
                            or_(LibraryJob.next_run_at.is_(None), LibraryJob.next_run_at <= current),
                        ),
                    )
                )
                .order_by(LibraryJob.id)
                .limit(1)
            )
            if blocking_job is not None:
                return bool(expired.rowcount)
            running = await session.scalar(
                select(LibraryRemoteProbe.id)
                .where(LibraryRemoteProbe.state == "running")
                .limit(1)
            )
            if running is not None:
                return bool(expired.rowcount)

            queued = (
                await session.execute(
                    select(LibraryRemoteProbe)
                    .where(LibraryRemoteProbe.state == "queued")
                    .order_by(LibraryRemoteProbe.id)
                    .limit(200)
                )
            ).scalars().all()
            probe = None
            for candidate in queued:
                if candidate.expires_at is not None and candidate.expires_at <= current:
                    continue
                account_id = int(candidate.account_id or 0)
                account = await session.get(Account, account_id)
                if account is None or account.paused:
                    continue
                if account.flood_until is not None and account.flood_until > current:
                    continue
                try:
                    runtime = library_runtime(self.runtimes, account_id)
                except Exception:
                    runtime = None
                if runtime is None or getattr(runtime, "client", None) is None:
                    continue
                try:
                    if float(runtime.throttled_for()) > 0:
                        continue
                except Exception:
                    continue
                probe = candidate
                break
            if probe is None:
                return bool(expired.rowcount)

            probe.state = "running"
            probe.result_code = ""
            probe.detail = ""
            probe.checked_parts = 0
            probe.failed_part = None
            probe.retry_after_seconds = None
            probe.started_at = now()
            probe.finished_at = None
            probe.attempt_count = int(probe.attempt_count or 0) + 1
            await session.flush()
            probe_id = int(probe.id)
            expected = str(probe.target_fingerprint or "")
            library_id = int(probe.library_id)
            file_id = int(probe.file_id)
            version_uuid = str(probe.version_uuid or "")
            target_role = str(probe.target_role or "current")
            total_parts = int(probe.total_parts or 0)
            account_id = int(probe.account_id or 0)
        try:
            await self._execute_remote_probe(
                probe_id, library_id, file_id, version_uuid, target_role,
                account_id, expected, total_parts,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("library: remote probe %s execution failed", probe_id)
            await self._complete_remote_probe(
                probe_id, library_id, file_id, version_uuid, target_role,
                expected, result_code="unknown",
                detail="检查未完成，远端元数据无法确认",
                checked_parts=0, failed_part=None, retry_after_seconds=None,
            )
        return True

    async def _probe_account_paused(self, account_id: int) -> bool:
        async with self.db.read() as session:
            account = await session.get(Account, account_id)
            return account is None or bool(account.paused)

    async def _save_probe_progress(self, probe_id: int, checked: int) -> None:
        async with self.db.write() as session:
            row = await session.get(LibraryRemoteProbe, probe_id)
            if row is None or str(row.state or "") != "running":
                return
            row.checked_parts = max(0, int(checked))

    async def _execute_remote_probe(
        self, probe_id: int, library_id: int, file_id: int, version_uuid: str,
        target_role: str, account_id: int, expected: str, total_parts: int,
    ) -> None:
        checked = 0
        failed_part: int | None = None
        current_part = None
        result_code = "unknown"
        detail = "检查未完成，远端元数据无法确认"
        retry_after: int | None = None
        runtime = None
        try:
            async with self.db.read() as session:
                snapshot = await remote_probe.load_target(
                    session, library_id=library_id, file_id=file_id,
                    version_uuid=version_uuid, target_role=target_role,
                )
            if str(snapshot.fingerprint) != expected:
                result_code = "target_changed"
                detail = "目标版本或当前索引已变化，请重新发起检查"
            else:
                total_parts = len(snapshot.parts)
                if int(snapshot.account_id) != account_id:
                    result_code = "offline"
                    detail = "媒体库账号已变化或未连接"
                else:
                    try:
                        runtime = library_runtime(self.runtimes, account_id)
                    except Exception:
                        runtime = None
                    if runtime is None or getattr(runtime, "client", None) is None:
                        result_code = "offline"
                        detail = "账号未连接"
                    elif await self._probe_account_paused(account_id):
                        result_code = "offline"
                        detail = "账号已暂停"
                    else:
                        flood_left = float(runtime.throttled_for())
                        if flood_left > 0:
                            result_code = "rate_limited"
                            detail = "该账号正处于限流等待期，未继续发送元数据请求"
                            retry_after = int(flood_left) + 1
                        else:
                            async with asyncio.timeout(remote_probe.TOTAL_BUDGET_SECONDS):
                                for part in snapshot.parts:
                                    current_part = part
                                    if await self._probe_account_paused(account_id):
                                        raise remote_probe.ProbeFailure("offline", "账号已暂停")
                                    flood_left = float(runtime.throttled_for())
                                    if flood_left > 0:
                                        raise remote_probe.ProbeFailure(
                                            "rate_limited",
                                            "该账号正处于限流等待期，未继续发送元数据请求",
                                            retry_after_seconds=int(flood_left) + 1,
                                        )
                                    await remote_probe.fetch_remote_metadata(runtime, snapshot, part)
                                    checked += 1
                                    await self._save_probe_progress(probe_id, checked)
                                    current_part = None
                            result_code = "metadata_match"
                            detail = f"已核对 {checked}/{total_parts} 个分片的远端消息与文档元数据"
        except remote_probe.ProbeTargetError:
            result_code = "target_changed"
            detail = "目标版本或当前索引已变化，请重新发起检查"
            checked = 0
        except remote_probe.ProbeFailure as exc:
            result_code = exc.code
            detail = exc.detail
            retry_after = exc.retry_after_seconds
            failed_part = int(current_part.idx) if current_part is not None else None
            if exc.code == "rate_limited":
                seconds = int(exc.retry_after_seconds or 60)
                seconds = max(1, seconds)
                retry_after = seconds
                if runtime is not None:
                    try:
                        await runtime.note_flood(seconds)
                    except Exception:
                        log.exception("library: could not publish probe flood wait for account %s", account_id)
        except TimeoutError:
            result_code = "timeout"
            detail = "远端元数据检查超过 60 秒预算，未完成"
            failed_part = int(current_part.idx) if current_part is not None else None
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("library: remote probe %s fetch failed", probe_id)
            result_code = "unknown"
            detail = "检查未完成，远端元数据无法确认"
            failed_part = int(current_part.idx) if current_part is not None else None

        await self._complete_remote_probe(
            probe_id, library_id, file_id, version_uuid, target_role,
            expected, result_code=result_code, detail=detail,
            checked_parts=checked, failed_part=failed_part,
            retry_after_seconds=retry_after,
        )

    async def _complete_remote_probe(
        self, probe_id: int, library_id: int, file_id: int, version_uuid: str,
        target_role: str, expected: str, *, result_code: str, detail: str,
        checked_parts: int, failed_part: int | None, retry_after_seconds: int | None,
    ) -> None:
        async with self.db.write() as session:
            row = await session.get(LibraryRemoteProbe, probe_id)
            if row is None or str(row.state or "") != "running":
                return
            # A target change invalidates even a partial remote observation.
            still_same = False
            try:
                fresh = await remote_probe.load_target(
                    session, library_id=library_id, file_id=file_id,
                    version_uuid=version_uuid, target_role=target_role,
                )
                still_same = str(fresh.fingerprint) == expected
            except remote_probe.ProbeTargetError:
                still_same = False
            except Exception:
                log.exception("library: remote probe %s target recheck failed", probe_id)
                still_same = False
            if not still_same:
                row.state = "completed"
                row.result_code = "target_changed"
                row.detail = "目标版本或当前索引已变化，请重新发起检查"
                row.checked_parts = 0
                row.failed_part = None
                row.retry_after_seconds = None
                row.finished_at = now()
                return
            row.state = "completed"
            row.result_code = result_code
            row.detail = detail
            row.checked_parts = max(0, int(checked_parts))
            row.failed_part = failed_part
            row.retry_after_seconds = retry_after_seconds
            row.finished_at = now()

    async def _run_forever(self) -> None:
        # Account runtimes connect in the lifespan just before this worker starts;
        # a short grace period avoids claiming a job before the first client is up.
        await asyncio.sleep(5)
        await self._recover_stale_jobs()
        try:
            await self._recover_cleanups()
        except Exception:
            log.exception("library: cleanup recovery failed")
        try:
            await self._recover_quarantine_intents()
        except Exception:
            log.exception("library: quarantine intent recovery failed")
        while self._running:
            try:
                job_id = await self._claim()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("library worker could not claim a job")
                await asyncio.sleep(5)
                continue
            if job_id is None:
                await asyncio.sleep(3)
                continue
            try:
                await self._run(job_id)
            except asyncio.CancelledError:
                raise
            except RetryLater as exc:
                await self._retry(job_id, str(exc), delay=exc.delay)
            except Exception as exc:
                log.exception("library job %s failed", job_id)
                await self._fail_job(job_id, exc)

    async def _watch_forever(self) -> None:
        # The inbox watcher is independent from the one-job upload worker: it
        # only inserts queued jobs, so a long upload cannot delay discovery.
        await asyncio.sleep(5)
        interval = max(5.0, float(self.settings.library_watch_interval or 20.0))
        while self._running:
            try:
                await asyncio.sleep(interval)
                await self._watch_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("library inbox watcher failed")

    async def _watch_source_root(self, source: LibraryWatchSource) -> Path:
        roots = [path.resolve() for path in self.settings.watch_roots]
        try:
            path = Path(source.path).expanduser().resolve()
        except OSError as exc:
            raise ValueError(f"cannot resolve watch path: {exc}") from exc
        if not any(path == root or path.is_relative_to(root) for root in roots):
            raise ValueError("watch path is outside LIBRARY_WATCH_ROOTS")
        if not path.is_dir():
            raise ValueError("watch path is not a directory")
        return path

    def _watch_integrity_problem(
        self, source: LibraryWatchSource, item: scanner.ScanItem, source_root: Path
    ) -> str:
        """Return why a settled watch file must not be uploaded, or "".

        A cross-device copy exposes its final name from the first byte, so a copy
        that stalls on a full disk looks settled. The container check catches the
        resulting prefix before it reaches Telegram; the file is moved to the
        hidden ".quarantine" directory of its source so it stops being queued.
        """
        mode = getattr(self.settings, "watch_integrity", None)
        if mode is None:
            mode = str(
                getattr(self.settings, "library_watch_integrity", integrity.MODE_MP4)
                or integrity.MODE_MP4
            )
        if mode not in integrity.MODES:
            mode = integrity.MODE_MP4
        if mode == integrity.MODE_OFF or not integrity.checked_ext(item.ext):
            return ""
        key = (source.id, item.rel_path)
        cached = self._integrity_seen.get(key)
        if cached is not None and cached[0] == item.size and cached[1] == item.mtime_ns:
            return cached[2]
        reason = integrity.problem(item.abs_path, ext=item.ext, size=item.size, mode=mode)
        self._integrity_seen[key] = (item.size, item.mtime_ns, reason or "")
        if not reason:
            return ""
        # Move it out of the way instead of deleting: the operator may want the
        # bytes for a re-download. The quarantine directory is hidden so the
        # scanner never lists it again, whatever the include mode is.
        target = source_root / QUARANTINE_DIR / (item.rel_path + ".bad")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            item.abs_path.rename(target)
        except OSError as exc:
            log.warning(
                "watch file %s failed the integrity check (%s) and could not be "
                "quarantined: %s",
                item.rel_path,
                reason,
                exc,
            )
            return reason
        log.warning("watch file %s quarantined as %s: %s", item.rel_path, target, reason)
        return reason

    def _completion_claim(
        self, source_root: Path, path: Path, size: int, mtime_ns: int
    ) -> bool:
        """Whether a producer claim next to *path* describes exactly these bytes."""
        marker = path.with_name(path.name + ".tgcopy-done")
        if not marker.is_file():
            for parent in path.parents:
                candidate = parent / ".tgcopy-done"
                if candidate.is_file():
                    marker = candidate
                    break
                if parent == source_root:
                    break
        if not marker.is_file():
            return False
        try:
            claim = json.loads(marker.read_text(errors="replace"))
        except (OSError, ValueError):
            return True
        if not isinstance(claim, dict):
            return True
        # A bundle claim describes every member relative to the directory that
        # holds the marker. This is what lets one Amane task completion cover a
        # video plus its poster/NFO/subtitles without guessing from mtimes.
        members = claim.get("files")
        if isinstance(members, list):
            try:
                rel = path.relative_to(marker.parent).as_posix()
            except ValueError:
                return False
            for member in members:
                if not isinstance(member, dict):
                    continue
                if str(member.get("path") or member.get("name") or "") != rel:
                    continue
                if int(member.get("size", -1)) != size:
                    return False
                if int(member.get("mtime_ns", -1)) != mtime_ns:
                    return False
                return True
            return False
        if "size" in claim and int(claim["size"]) != size:
            return False
        if "mtime_ns" in claim and int(claim["mtime_ns"]) != mtime_ns:
            return False
        return True

    def _cleanup_consumed_missing_claim(
        self, source_root: Path, path: Path, size: int, mtime_ns: int
    ) -> bool:
        """Remove a proven marker left after the producer moved the payload.

        The normal delete path unlinks the marker together with the file.  A
        handoff producer can move the file first, leaving only the marker and
        an empty bundle directory.  That is not an unproven source: the
        marker must still match the recorded size/mtime and the directory must
        contain nothing else.  Never remove media, and never remove a marker
        for a replacement file.
        """
        marker = path.with_name(path.name + ".tgcopy-done")
        if not marker.is_file():
            for parent in path.parents:
                candidate = parent / ".tgcopy-done"
                if candidate.is_file():
                    marker = candidate
                    break
                if parent == source_root:
                    break
        if not marker.is_file():
            return False
        try:
            claim = json.loads(marker.read_text(errors="replace"))
        except (OSError, ValueError):
            return False
        if not isinstance(claim, dict):
            return False
        if not self._completion_claim(source_root, path, size, mtime_ns):
            return False
        parent = marker.parent
        if parent not in path.parents:
            return False
        if marker.name == path.name + ".tgcopy-done":
            # Single-file handoff: the marker is beside the missing payload.
            try:
                marker.unlink()
            except OSError:
                return False
        elif marker.name == ".tgcopy-done":
            # Bundle handoff: only remove the marker when nothing else remains
            # in the bundle; otherwise the remaining files still need it.
            try:
                if any(entry.name != ".tgcopy-done" for entry in parent.iterdir()):
                    return False
                marker.unlink()
            except OSError:
                return False
        else:
            return False
        current = parent
        while current != source_root and current.is_relative_to(source_root):
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent
        return True

    def _completion_origin(
        self, source_root: Path, path: Path
    ) -> dict[str, object] | None:
        """Return bounded origin metadata validated against this file.

        qB handoff markers and Amane bundle markers are both accepted, but
        Amane's nested origin is only evidence for the files it actually
        covers.  Malformed or legacy claims yield None rather than a guess.
        """
        found = read_completion_claim_with_root(source_root, path)
        if found is None:
            return None
        claim, marker_root = found
        return parse_origin_claim(claim, path, root=marker_root)

    def _completion_ready(self, source_root: Path, item: scanner.ScanItem) -> bool:
        """Return whether the producer's completion claim matches these bytes.

        A file without a claim is not ready even when its size and mtime have
        been stable for the whole settle window: stability is a guess, a claim
        is a contract. An empty claim file counts as "finished"; a JSON claim
        must carry the same size/mtime_ns the scanner saw.
        """
        return self._completion_claim(source_root, item.abs_path, item.size, item.mtime_ns)

    async def _set_source(self, source_id: int, **fields) -> None:
        async with self.db.write() as session:
            row = await session.get(LibraryWatchSource, source_id)
            if row is None:
                return
            for key, value in fields.items():
                setattr(row, key, value)

    async def _cleanup_gate(
        self,
        file_row: LibraryFile,
        library: Library | None,
        *,
        path: Path,
        source: LibraryWatchSource | None,
    ) -> tuple[bool, str, dict]:
        """Fail-closed source-cleanup gate bound to immutable receipts.

        A successful check is not enough: the exact immutable version, the
        captured cleanup authorization, the manifest generation ledger and a
        real content verification must all agree, and newer counter-evidence
        for the same version/layout blocks cleanup.
        """
        async with self.db.read() as session:
            row = await session.get(LibraryFile, file_row.id)
            lib = await session.get(Library, file_row.library_id)
            job = await session.get(LibraryJob, file_row.job_id) if file_row.job_id else None
            if row is None or lib is None or job is None:
                return False, "file, library or job is missing", {}
            if library is not None and int(lib.id) != int(library.id):
                return False, "library binding changed", {}
            if int(job.library_id or 0) != int(lib.id):
                return False, "job library binding changed", {}
            if int(row.job_id or 0) != int(job.id):
                return False, "file job binding changed", {}
            if row.deleted_at is not None:
                return False, "file is deleted", {}
            if row.source_deleted_at is not None:
                return False, "source already deleted", {}
            if str(row.cleanup_state or "") in TERMINAL_CLEANUP_STATES:
                return False, f"cleanup already terminal: {row.cleanup_state}", {}
            unresolved = await session.scalar(
                select(LibraryQuarantineIntent.id)
                .where(
                    LibraryQuarantineIntent.state.in_(tuple(UNRESOLVED_INTENT_STATES)),
                    or_(
                        and_(
                            LibraryQuarantineIntent.file_id == row.id,
                            LibraryQuarantineIntent.version_uuid == str(row.version_uuid or ""),
                        ),
                        and_(
                            LibraryQuarantineIntent.source_ino == int(row.source_ino or 0),
                            LibraryQuarantineIntent.source_dev == int(row.source_dev or 0),
                            LibraryQuarantineIntent.source_path == str(path),
                        ),
                    ),
                )
                .limit(1)
            )
            if unresolved is not None:
                return False, "unresolved quarantine intent requires review", {}
            if row.status != LIB_FILE_DONE:
                return False, "upload is not complete", {}
            if not str(row.version_uuid or ""):
                return False, "legacy version is unknown", {}
            version_row = await session.scalar(
                select(LibraryFileVersion).where(
                    LibraryFileVersion.file_id == row.id,
                    LibraryFileVersion.version_uuid == str(row.version_uuid or ""),
                )
            )
            if version_row is None:
                return False, "immutable version record is missing", {}
            if str(version_row.state or "") != "current":
                return False, "version is not current", {}
            if int(getattr(version_row, "job_id", 0) or 0) != int(job.id):
                return False, "version was not published by this job", {}
            if str(row.hash_provenance or "legacy_unknown") not in TRUSTED_HASH_PROVENANCE:
                return False, "digest provenance is not trusted", {}
            if job.status in {LIB_JOB_FAILED, LIB_JOB_CANCELLED, LIB_JOB_PAUSED}:
                return False, "job is not in a publishable state", {}
            options = dict(job.options_json or {})
            policy = options.get("cleanup_policy")
            if not isinstance(policy, dict):
                return False, "cleanup authorization was not captured", {}
            if not bool(policy.get("delete_after_upload")):
                return False, "cleanup was not authorized at upload time", {}
            captured_mode = str(policy.get("verify_mode") or "")
            if VERIFY_RANK.get(captured_mode, 0) <= 0:
                return False, "captured verification policy is unknown", {}
            if options.get("ephemeral") is not True:
                return False, "ephemeral cleanup authorization missing", {}

            fresh_source: LibraryWatchSource | None = None
            if row.watch_source_id:
                fresh_source = await session.get(LibraryWatchSource, row.watch_source_id)
                if fresh_source is None:
                    return False, "watch source no longer exists", {}
                if source is None or int(source.id) != int(fresh_source.id):
                    return False, "watch source binding changed", {}
                if not fresh_source.enabled:
                    return False, "watch source is disabled", {}
                if not fresh_source.delete_after_upload:
                    return False, "source cleanup is no longer enabled", {}
                if options.get("source") != "watch":
                    return False, "watch source was not captured as source", {}
                if int(options.get("source_id") or 0) != int(fresh_source.id):
                    return False, "captured source id changed", {}
                if int(options.get("watch_source_id") or 0) != int(fresh_source.id):
                    return False, "captured watch source id changed", {}
                snapshot = options.get("source_snapshot")
                if not isinstance(snapshot, dict):
                    return False, "source snapshot was not captured", {}
                if int(snapshot.get("id") or 0) != int(fresh_source.id):
                    return False, "source snapshot id changed", {}
                role = source_category(
                    str(fresh_source.path or ""),
                    str(fresh_source.label or ""),
                    str(fresh_source.target_prefix or ""),
                )
                if str(snapshot.get("role") or "") != role:
                    return False, "source role changed", {}
                if int(policy.get("watch_source_id") or 0) != int(fresh_source.id):
                    return False, "captured policy watch source changed", {}
                current_mode = str(fresh_source.completion_mode or "settle")
                if str(policy.get("completion_mode") or "") != current_mode:
                    return False, "completion mode changed after upload", {}
                try:
                    source_root = Path(fresh_source.path).expanduser().resolve()
                    if not uploader.ensure_under_root(source_root, path):
                        return False, "source path escapes watch root", {}
                except OSError:
                    return False, "source root is invalid", {}
            else:
                if source is not None:
                    return False, "non-watch file has a source object", {}
                if options.get("source") != "webdav":
                    return False, "ephemeral source was not captured as webdav", {}
                try:
                    if not uploader.ensure_under_root(
                        Path(lib.root).expanduser().resolve(), path
                    ):
                        return False, "source path escapes library root", {}
                except OSError:
                    return False, "library root is invalid", {}

            if job.manifest_state != "sent" or not job.manifest_message_id:
                return False, "manifest is not published", {}
            if not (
                job.manifest_payload
                and job.manifest_sha256
                and job.manifest_size
                and job.manifest_uuid
                and int(job.manifest_generation or 0) > 0
            ):
                return False, "manifest receipt is incomplete", {}
            payload_bytes = str(job.manifest_payload).encode("utf-8")
            if hashlib.sha256(payload_bytes).hexdigest() != str(job.manifest_sha256):
                return False, "manifest payload digest does not match", {}
            if len(payload_bytes) != int(job.manifest_size):
                return False, "manifest payload size does not match", {}
            ledger = await session.scalar(
                select(LibraryManifestGeneration).where(
                    LibraryManifestGeneration.job_id == job.id,
                    LibraryManifestGeneration.generation == int(job.manifest_generation),
                )
            )
            if ledger is None:
                return False, "manifest generation ledger is missing", {}
            if ledger.state != "sent" or not ledger.message_id or not ledger.document_id:
                return False, "manifest generation was not committed", {}
            if str(ledger.uuid or "") != str(job.manifest_uuid or ""):
                return False, "manifest generation uuid changed", {}
            if str(ledger.payload or "") != str(job.manifest_payload or ""):
                return False, "manifest generation payload changed", {}
            if str(ledger.sha256 or "") != str(job.manifest_sha256 or ""):
                return False, "manifest generation digest changed", {}
            if int(ledger.size or 0) != int(job.manifest_size or 0):
                return False, "manifest generation size changed", {}
            if getattr(ledger, "manifest_created_at", None) != getattr(
                job, "manifest_created_at", None
            ):
                return False, "manifest generation timestamp changed", {}
            if int(ledger.message_id or 0) != int(job.manifest_message_id or 0):
                return False, "manifest generation message changed", {}
            if int(ledger.document_id or 0) <= 0:
                return False, "manifest generation document is missing", {}
            if int(getattr(ledger, "peer_id", 0) or 0) != canonical_channel_id(
                int(lib.channel_id or 0)
            ):
                return False, "manifest generation peer is missing or changed", {}
            if int(getattr(ledger, "document_dc_id", 0) or 0) <= 0:
                return False, "manifest generation document DC is missing", {}
            if int(getattr(ledger, "document_size", 0) or 0) != int(job.manifest_size or 0):
                return False, "manifest generation document size changed", {}
            if int(getattr(ledger, "random_id", 0) or 0) != int(job.manifest_random_id or 0):
                return False, "manifest generation random id changed", {}
            if options.get("manifest_document_id") is not None and int(
                options.get("manifest_document_id") or 0
            ) != int(ledger.document_id):
                return False, "manifest document pointer changed", {}

            rows = list(
                (
                    await session.execute(
                        select(LibraryFile)
                        .where(
                            LibraryFile.job_id == job.id,
                            LibraryFile.status == LIB_FILE_DONE,
                        )
                        .order_by(LibraryFile.rel_path)
                    )
                ).scalars().all()
            )
            parts = list(
                (
                    await session.execute(
                        select(LibraryPart)
                        .where(LibraryPart.file_id.in_([r.id for r in rows]))
                        .order_by(LibraryPart.file_id, LibraryPart.idx)
                    )
                ).scalars().all()
            ) if rows else []
            if any(int(r.library_id or 0) != int(lib.id) for r in rows):
                return False, "manifest contains a file from another library", {}
            if not _manifest_payload_matches(lib, job, rows, parts):
                return False, "manifest payload does not match the current files and parts", {}
            source_hash = _manifest_source_hash(lib, rows, parts)
            if source_hash != str(job.manifest_source_hash or ""):
                return False, "manifest does not match the current file generations", {}
            if source_hash != str(ledger.source_hash or ""):
                return False, "manifest ledger source hash changed", {}
            file_parts = _parts_for_version(row, parts)
            try:
                verification.check_layout(row, file_parts, lib)
                version = uploader.file_version(int(row.size), int(row.mtime_ns))
                digest = verification.layout_hash(
                    row.id, version, int(lib.account_id), int(lib.channel_id or 0), file_parts
                )
            except Exception as exc:
                return False, f"layout is not verifiable: {exc}"[:255], {}
            expected_channel = canonical_channel_id(int(lib.channel_id or 0))
            if not expected_channel:
                return False, "library channel is missing", {}
            required_rank = max(
                VERIFY_RANK.get(str(getattr(lib, "verify_mode", "") or ""), 0),
                VERIFY_RANK.get(captured_mode, 0),
                CLEANUP_MIN_VERIFY_RANK,
            )
            if required_rank <= 0:
                return False, "library verification policy is unknown", {}
            checks = list(
                (
                    await session.execute(
                        select(LibraryFileCheck)
                        .where(LibraryFileCheck.file_id == row.id)
                        .order_by(LibraryFileCheck.id.desc())
                        .limit(500)
                    )
                ).scalars().all()
            )

            def check_order(check: LibraryFileCheck) -> tuple[float, int]:
                stamp = (
                    getattr(check, "finished_at", None)
                    or getattr(check, "started_at", None)
                    or getattr(check, "created_at", None)
                )
                try:
                    numeric = stamp.timestamp() if stamp is not None else 0.0
                except (OverflowError, ValueError):
                    numeric = 0.0
                return numeric, int(check.id or 0)

            chosen = None
            for check in checks:
                if check.result != LIB_CHECK_OK or check.finished_at is None:
                    continue
                if int(getattr(check, "layout_version", 0) or 0) != CLEANUP_LAYOUT_VERSION:
                    continue
                if str(getattr(check, "version_uuid", "") or "") != str(row.version_uuid):
                    continue
                if str(check.file_version or "") != version:
                    continue
                if str(check.layout_hash or "") != digest:
                    continue
                if int(check.account_id or 0) != int(lib.account_id):
                    continue
                if int(check.channel_id or 0) != int(expected_channel):
                    continue
                if str(check.identity_state or "") != "confirmed":
                    continue
                observed = getattr(check, "observed_document_ids", None)
                if not observed:
                    continue
                if str(getattr(check, "hash_provenance", "") or "") not in TRUSTED_HASH_PROVENANCE:
                    continue
                mode = str(check.mode or "")
                if VERIFY_RANK.get(mode, 0) < required_rank:
                    continue
                hash_source = str(check.hash_source or "")
                if hash_source not in {"local_source_vs_remote", "trusted_hash_vs_remote"}:
                    continue
                if mode == "sample" and hash_source != "local_source_vs_remote":
                    continue
                checked = int(check.bytes_checked or 0)
                if checked <= 0 or checked > int(row.size):
                    continue
                if mode == "full":
                    if checked != int(row.size):
                        continue
                    content = str(getattr(check, "content_sha256", "") or "").lower()
                    if len(content) != 64 or any(c not in "0123456789abcdef" for c in content):
                        continue
                    if str(row.sha256 or "").lower() != content:
                        continue
                if hash_source == "local_source_vs_remote":
                    if int(check.source_size or 0) != int(row.size):
                        continue
                    if int(check.source_mtime_ns or 0) != int(row.mtime_ns):
                        continue
                    if int(check.source_ino or 0) != int(row.source_ino or 0):
                        continue
                    if int(check.source_dev or 0) != int(row.source_dev or 0):
                        continue
                    if int(getattr(check, "source_ctime_ns", 0) or 0) and int(
                        row.source_ctime_ns or 0
                    ):
                        if int(check.source_ctime_ns) != int(row.source_ctime_ns):
                            continue
                    if not int(row.source_ino or 0) or not int(row.source_dev or 0):
                        continue
                chosen = check
                break
            if chosen is None:
                return False, "no matching trusted verification receipt", {}
            chosen_key = check_order(chosen)
            for check in checks:
                if int(check.id) == int(chosen.id) or check.result == LIB_CHECK_OK:
                    continue
                check_version = str(getattr(check, "version_uuid", "") or "")
                check_layout = str(check.layout_hash or "")
                check_account = int(check.account_id or 0)
                check_channel = int(check.channel_id or 0)
                if check_version and check_version != str(row.version_uuid):
                    continue
                if check_layout and check_layout != digest:
                    continue
                if check_account and check_account != int(lib.account_id):
                    continue
                if check_channel and check_channel != int(expected_channel):
                    continue
                if check.result in {LIB_CHECK_QUEUED, LIB_CHECK_RUNNING}:
                    return False, "a verification for this version is still pending", {}
                if check_order(check) > chosen_key:
                    return False, "newer verification counter-evidence blocks cleanup", {}

        try:
            stat_result = await asyncio.to_thread(path.stat)
        except FileNotFoundError:
            stat_result = None
        except OSError:
            return False, "source cannot be inspected", {}
        if stat_result is not None:
            if int(stat_result.st_size) != int(row.size) or int(
                stat_result.st_mtime_ns
            ) != int(row.mtime_ns):
                return False, "source identity changed after verification", {}
            if int(stat_result.st_ino) != int(row.source_ino or 0) or int(
                stat_result.st_dev
            ) != int(row.source_dev or 0):
                return False, "source identity changed after verification", {}
            if int(getattr(row, "source_ctime_ns", 0) or 0) and int(
                stat_result.st_ctime_ns
            ) != int(row.source_ctime_ns):
                return False, "source identity changed after verification", {}
            if not int(row.source_ino or 0) or not int(row.source_dev or 0):
                return False, "source identity is unknown", {}
        receipt = {
            "file_id": int(row.id),
            "library_id": int(lib.id),
            "job_id": int(job.id),
            "version_uuid": str(row.version_uuid),
            "file_version": version,
            "layout_hash": digest,
            "layout_version": CLEANUP_LAYOUT_VERSION,
            "check_id": int(chosen.id),
            "check_mode": str(chosen.mode or ""),
            "check_bytes_checked": int(chosen.bytes_checked or 0),
            "check_hash_source": str(chosen.hash_source or ""),
            "manifest_generation": int(job.manifest_generation or 0),
            "manifest_ledger_id": int(ledger.id),
            "manifest_uuid": str(ledger.uuid),
            "manifest_sha256": str(job.manifest_sha256),
            "manifest_size": int(job.manifest_size or 0),
            "manifest_message_id": int(job.manifest_message_id or 0),
            "manifest_document_id": int(ledger.document_id or 0),
            "manifest_random_id": int(job.manifest_random_id or 0),
            "manifest_source_hash": str(ledger.source_hash or ""),
            "source_path": str(path),
            "source_size": int(row.size),
            "source_mtime_ns": int(row.mtime_ns),
            "source_ino": int(row.source_ino or 0),
            "source_ctime_ns": int(getattr(row, "source_ctime_ns", 0) or 0),
            "source_dev": int(row.source_dev or 0),
            "source_present": stat_result is not None,
            "watch_source_id": int(row.watch_source_id or 0),
            "required_mode": str(getattr(lib, "verify_mode", "") or ""),
            "captured_verify_mode": captured_mode,
            "captured_cleanup_policy": dict(policy),
        }
        return True, "eligible", receipt

    async def _record_cleanup_receipt(
        self,
        file_row: LibraryFile,
        library: Library,
        receipt: dict,
        *,
        state: str,
        reason: str = "",
    ) -> None:
        """Persist a cleanup intent/result before and after the unlink."""
        stamp = now()
        async with self.db.write() as session:
            row = await session.get(LibraryFile, file_row.id)
            file_id = int(receipt.get("file_id", file_row.id))
            version_uuid = str(receipt.get("version_uuid", ""))
            stale = bool(
                row is not None
                and version_uuid
                and str(row.version_uuid or "") != version_uuid
            )
            if row is not None and not stale:
                row.cleanup_state = state
                row.cleanup_reason = reason[:255]
                row.cleanup_receipt = receipt
                row.cleanup_checked_at = stamp
            check_id = receipt.get("check_id")
            generation = int(receipt.get("manifest_generation", 0) or 0)
            existing = await session.scalar(
                select(LibrarySourceCleanup.id)
                .where(
                    LibrarySourceCleanup.file_id == file_id,
                    LibrarySourceCleanup.state == state,
                    LibrarySourceCleanup.reason == reason[:255],
                    LibrarySourceCleanup.version_uuid == version_uuid,
                    LibrarySourceCleanup.check_id == check_id,
                    LibrarySourceCleanup.manifest_generation == generation,
                )
                .limit(1)
            )
            if state == "deleted" and version_uuid:
                # Bind the marker to the exact attempt when the deletion path
                # supplied it.  Legacy receipts without an attempt id may only
                # settle a single identity-consistent intent.
                attempt_id = str(receipt.get("attempt_id") or "")
                candidates = list(
                    (
                        await session.execute(
                            select(LibraryQuarantineIntent).where(
                                LibraryQuarantineIntent.file_id == file_id,
                                LibraryQuarantineIntent.version_uuid == version_uuid,
                                LibraryQuarantineIntent.state == "deleted",
                                LibraryQuarantineIntent.outcome == "deleted",
                            )
                        )
                    ).scalars().all()
                )
                if attempt_id:
                    matches = [i for i in candidates if i.attempt_id == attempt_id]
                else:
                    matches = [i for i in candidates if _receipt_identity_matches(i, receipt)]
                if len(matches) == 1:
                    matches[0].outcome = "deleted_recorded"
            if existing is None:
                entry = LibrarySourceCleanup(
                    file_id=file_id,
                    library_id=int(
                        receipt.get("library_id")
                        or (library.id if library is not None else 0)
                    ),
                    job_id=receipt.get("job_id"),
                    version_uuid=version_uuid,
                    layout_hash=str(receipt.get("layout_hash", "")),
                    check_id=check_id,
                    manifest_generation=generation,
                    manifest_sha256=str(receipt.get("manifest_sha256", "")),
                    source_path=str(receipt.get("source_path", "")),
                    source_size=int(receipt.get("source_size", 0) or 0),
                    source_mtime_ns=int(receipt.get("source_mtime_ns", 0) or 0),
                    source_ino=int(receipt.get("source_ino", 0) or 0),
                    source_dev=int(receipt.get("source_dev", 0) or 0),
                    source_ctime_ns=int(receipt.get("source_ctime_ns", 0) or 0),
                    state=state,
                    reason=reason[:255],
                )
                session.add(entry)

    async def _cleanup_source(self, source: LibraryWatchSource) -> None:
        """Retry deletions of already-verified files from one source."""
        async with self.db.read() as session:
            rows = list(
                (
                    await session.execute(
                        select(LibraryFile)
                        .join(LibraryJob, LibraryJob.id == LibraryFile.job_id)
                        .where(
                            LibraryFile.watch_source_id == source.id,
                            LibraryFile.status == LIB_FILE_DONE,
                            LibraryFile.source_deleted_at.is_(None),
                            or_(
                                LibraryFile.cleanup_state.is_(None),
                                LibraryFile.cleanup_state.notin_(TERMINAL_CLEANUP_STATES),
                            ),
                            # A verified file is not enough: the job's manifest
                            # must already be on Telegram. The watch loop runs
                            # while an upload is still active and must not
                            # remove the only recovery copy before that point.
                            LibraryJob.status == LIB_JOB_DONE,
                            LibraryJob.manifest_state == "sent",
                        )
                        .limit(max(1, int(self.settings.library_watch_batch)))
                    )
                ).scalars().all()
            )
        for row in rows:
            await self._delete_watch_source(row, source)

    async def _set_cleanup_file(self, file_id: int, version_uuid: str, **fields) -> None:
        """Update cleanup fields only while this worker still owns the version."""
        async with self.db.write() as session:
            row = await session.get(LibraryFile, file_id)
            if row is None:
                return
            if version_uuid and str(row.version_uuid or "") != str(version_uuid):
                return
            for key, value in fields.items():
                setattr(row, key, value)

    async def _create_quarantine_intent(
        self,
        file_row: LibraryFile | None,
        receipt: dict | None,
        *,
        attempt_id: str,
        path: Path,
        quarantine: Path,
        expected_size: int,
        expected_mtime: int,
        expected_ino: int,
        expected_dev: int,
        expected_ctime_ns: int,
        retry_count: int = 0,
    ) -> None:
        data = receipt or {}
        library_id = data.get("library_id") or (file_row.library_id if file_row is not None else None)
        file_id = data.get("file_id") or (file_row.id if file_row is not None else None)
        job_id = data.get("job_id") or (file_row.job_id if file_row is not None else None)
        async with self.db.write() as session:
            session.add(
                LibraryQuarantineIntent(
                    attempt_id=attempt_id,
                    library_id=int(library_id) if library_id else None,
                    file_id=int(file_id) if file_id else None,
                    version_uuid=str(
                        data.get("version_uuid")
                        or (file_row.version_uuid if file_row is not None else "")
                        or ""
                    ),
                    job_id=int(job_id) if job_id else None,
                    check_id=int(data["check_id"]) if data.get("check_id") else None,
                    manifest_generation=int(data.get("manifest_generation", 0) or 0),
                    source_path=str(path),
                    quarantine_path=str(quarantine),
                    source_size=int(expected_size),
                    source_mtime_ns=int(expected_mtime),
                    source_ino=int(expected_ino),
                    source_dev=int(expected_dev),
                    source_ctime_ns=int(expected_ctime_ns or 0),
                    retry_count=int(retry_count or 0),
                    state="pending",
                )
            )

    async def _update_quarantine_intent(self, attempt_id: str, **fields) -> None:
        async with self.db.write() as session:
            await session.execute(
                update(LibraryQuarantineIntent)
                .where(LibraryQuarantineIntent.attempt_id == attempt_id)
                .values(**fields)
            )

    def _intent_receipt(self, intent: LibraryQuarantineIntent) -> dict:
        return {
            "file_id": intent.file_id,
            "library_id": intent.library_id,
            "job_id": intent.job_id,
            "version_uuid": intent.version_uuid or "",
            "check_id": intent.check_id,
            "manifest_generation": int(intent.manifest_generation or 0),
            "source_path": intent.source_path,
            "source_size": int(intent.source_size or 0),
            "source_mtime_ns": int(intent.source_mtime_ns or 0),
            "source_ino": int(intent.source_ino or 0),
            "source_dev": int(intent.source_dev or 0),
            "source_ctime_ns": int(intent.source_ctime_ns or 0),
        }

    async def _mark_quarantine_file(self, intent: LibraryQuarantineIntent, state: str, detail: str) -> None:
        if not intent.file_id:
            return
        async with self.db.read() as session:
            row = await session.get(LibraryFile, intent.file_id)
            if row is None:
                return
            if intent.version_uuid and row.version_uuid and row.version_uuid != intent.version_uuid:
                return
            session.expunge(row)
        await self._record_cleanup_receipt(
            row,
            None,
            self._intent_receipt(intent),
            state=state,
            reason=detail,
        )
        await self._set_cleanup_file(
            row.id,
            intent.version_uuid or "",
            cleanup_error=detail[:2000],
        )

    async def _recover_quarantine_intents(self) -> None:
        """Bounded, fair reconciliation; conflicts never starve fresh intents."""
        async with self.db.read() as session:
            unrecorded = list(
                (
                    await session.execute(
                        select(LibraryQuarantineIntent)
                        .where(
                            LibraryQuarantineIntent.state == "deleted",
                            LibraryQuarantineIntent.outcome == "deleted",
                        )
                        .order_by(LibraryQuarantineIntent.id)
                        .limit(100)
                    )
                ).scalars().all()
            )
            for intent in unrecorded:
                # A legacy/successful delete may have its final receipt but an
                # older intent row without the deleted_recorded marker.  Only
                # a missing receipt is a crash window.
                receipts = []
                if intent.file_id:
                    receipts = list(
                        (
                            await session.execute(
                                select(LibrarySourceCleanup).where(
                                    LibrarySourceCleanup.file_id == int(intent.file_id),
                                    LibrarySourceCleanup.version_uuid == str(intent.version_uuid or ""),
                                    LibrarySourceCleanup.state == "deleted",
                                    LibrarySourceCleanup.created_at >= intent.created_at,
                                )
                            )
                        ).scalars().all()
                    )
                matches = [r for r in receipts if _receipt_identity_matches(intent, r)]
                if len(matches) == 1:
                    await self._update_quarantine_intent(
                        intent.attempt_id, outcome="deleted_recorded"
                    )
                    continue
                await self._update_quarantine_intent(
                    intent.attempt_id,
                    state="unknown",
                    outcome="deleted_receipt_missing",
                    detail="unlink completed but the final cleanup receipt was not committed; review required",
                )
                if intent.file_id:
                    await self._set_cleanup_file(
                        int(intent.file_id), str(intent.version_uuid or ""),
                        cleanup_state="unknown",
                        cleanup_reason="deletion receipt missing after restart",
                        cleanup_error="unlink completed but the final cleanup receipt was not committed; review required",
                    )
            # v0.1.41 startup reconciliation could misclassify an already
            # receipted deletion as a missing-object conflict.  Repair only
            # when a durable deleted receipt proves the outcome, and only for
            # the exact generated conflict detail.
            false_conflicts = list(
                (
                    await session.execute(
                        select(LibraryQuarantineIntent)
                        .where(
                            LibraryQuarantineIntent.state == "quarantine_conflict",
                            LibraryQuarantineIntent.outcome == "missing",
                            LibraryQuarantineIntent.detail == "unfinished quarantine intent has no source or quarantine object; review required",
                        )
                        .order_by(LibraryQuarantineIntent.id)
                        .limit(100)
                    )
                ).scalars().all()
            )
            repairs: list[tuple[str, int, str, str, str]] = []
            for intent in false_conflicts:
                if not intent.file_id:
                    continue
                receipts = list(
                    (
                        await session.execute(
                            select(LibrarySourceCleanup).where(
                                LibrarySourceCleanup.file_id == int(intent.file_id),
                                LibrarySourceCleanup.version_uuid == str(intent.version_uuid or ""),
                                LibrarySourceCleanup.state == "deleted",
                                LibrarySourceCleanup.created_at >= intent.created_at,
                            )
                        )
                    ).scalars().all()
                )
                matches = [r for r in receipts if _receipt_identity_matches(intent, r)]
                if len(matches) != 1:
                    continue
                row = await session.get(LibraryFile, int(intent.file_id))
                if row is None or str(row.cleanup_state or "") != "quarantine_conflict":
                    continue
                if not str(row.cleanup_reason or "").startswith("unfinished quarantine intent"):
                    continue
                if intent.version_uuid and str(row.version_uuid or "") != str(intent.version_uuid):
                    continue
                repairs.append((
                    intent.attempt_id, int(intent.file_id), str(intent.version_uuid or ""),
                    "cleaned" if row.watch_source_id else "deleted",
                    str(intent.quarantine_path or ""),
                ))
            for attempt_id, file_id, version_uuid, cleanup_state, quarantine_path in repairs:
                await self._update_quarantine_intent(
                    attempt_id, state="deleted", outcome="deleted_recorded", detail=quarantine_path
                )
                await self._set_cleanup_file(
                    file_id, version_uuid,
                    cleanup_state=cleanup_state, cleanup_reason="", cleanup_error="",
                )
            urgent = list(
                (
                    await session.execute(
                        select(LibraryQuarantineIntent)
                        .where(LibraryQuarantineIntent.state.in_(("pending", "quarantined")))
                        .order_by(LibraryQuarantineIntent.id)
                        .limit(100)
                    )
                ).scalars().all()
            )
            parked = []
            remaining = max(0, 100 - len(urgent))
            if remaining:
                cursor = int(getattr(self, "_quarantine_recovery_cursor", 0) or 0)
                parked = list(
                    (
                        await session.execute(
                            select(LibraryQuarantineIntent)
                            .where(
                                LibraryQuarantineIntent.state.in_(("quarantine_conflict", "unknown")),
                                LibraryQuarantineIntent.id > cursor,
                            )
                            .order_by(LibraryQuarantineIntent.id)
                            .limit(remaining)
                        )
                    ).scalars().all()
                )
                if not parked and cursor:
                    parked = list(
                        (
                            await session.execute(
                                select(LibraryQuarantineIntent)
                                .where(
                                    LibraryQuarantineIntent.state.in_(("quarantine_conflict", "unknown")),
                                    LibraryQuarantineIntent.id <= cursor,
                                )
                                .order_by(LibraryQuarantineIntent.id)
                                .limit(remaining)
                            )
                        ).scalars().all()
                    )
                if parked:
                    self._quarantine_recovery_cursor = int(parked[-1].id)
        for intent in urgent + parked:
            await self._reconcile_quarantine_intent(intent)

    async def _reconcile_quarantine_intent(self, intent: LibraryQuarantineIntent) -> None:
        if intent.state in {"deleted", "restored", "cancelled", "external_missing"}:
            return
        path = Path(intent.source_path)
        quarantine = Path(intent.quarantine_path)
        try:
            qstat = await asyncio.to_thread(os.lstat, quarantine)
        except FileNotFoundError:
            qstat = None
        except OSError as exc:
            await self._update_quarantine_intent(
                intent.attempt_id, state="quarantine_conflict", outcome="unknown", detail=str(exc)
            )
            await self._mark_quarantine_file(intent, "quarantine_conflict", f"quarantine cannot be inspected: {exc}")
            return
        try:
            pstat = await asyncio.to_thread(os.lstat, path)
        except FileNotFoundError:
            pstat = None
        except OSError as exc:
            await self._update_quarantine_intent(
                intent.attempt_id, state="quarantine_conflict", outcome="unknown", detail=str(exc)
            )
            await self._mark_quarantine_file(intent, "quarantine_conflict", f"source path cannot be inspected: {exc}")
            return
        if qstat is not None:
            identity_ok = (
                stat.S_ISREG(qstat.st_mode)
                and int(qstat.st_size) == int(intent.source_size or 0)
                and int(qstat.st_mtime_ns) == int(intent.source_mtime_ns or 0)
                and int(qstat.st_ino) == int(intent.source_ino or 0)
                and int(qstat.st_dev) == int(intent.source_dev or 0)
            )
            if not identity_ok:
                detail = f"quarantine identity mismatch; preserved at {quarantine}"
                await self._update_quarantine_intent(
                    intent.attempt_id, state="quarantine_conflict", outcome="identity_mismatch", detail=detail
                )
                await self._mark_quarantine_file(intent, "quarantine_conflict", detail)
                return
            if pstat is not None:
                detail = f"original path is occupied; quarantine preserved at {quarantine}"
                await self._update_quarantine_intent(
                    intent.attempt_id, state="quarantine_conflict", outcome="path_occupied", detail=detail
                )
                await self._mark_quarantine_file(intent, "quarantine_conflict", detail)
                return
            restored = await asyncio.to_thread(self._restore_quarantine, quarantine, path)
            if restored:
                detail = f"unfinished quarantine intent restored from {quarantine}; cleanup needs review"
                await self._update_quarantine_intent(
                    intent.attempt_id, state="restored", outcome="restored", detail=detail
                )
                await self._mark_quarantine_file(intent, "unknown", detail)
            else:
                detail = f"quarantine restore failed; preserved at {quarantine}"
                await self._update_quarantine_intent(
                    intent.attempt_id, state="quarantine_conflict", outcome="restore_failed", detail=detail
                )
                await self._mark_quarantine_file(intent, "quarantine_conflict", detail)
            return
        if pstat is not None:
            detail = "unfinished quarantine intent has no quarantine object; source still present"
            await self._update_quarantine_intent(
                intent.attempt_id, state="restored", outcome="source_present", detail=detail
            )
            await self._mark_quarantine_file(intent, "unknown", detail)
            return
        detail = "unfinished quarantine intent has no source or quarantine object; review required"
        await self._update_quarantine_intent(
            intent.attempt_id, state="quarantine_conflict", outcome="missing", detail=detail
        )
        await self._mark_quarantine_file(intent, "quarantine_conflict", detail)

    def _restore_quarantine(self, quarantine: Path, path: Path) -> bool:
        """Restore without clobbering; partial restores stay conflicts.

        os.link is atomic and fails if the original path is occupied.  If the
        follow-up unlink fails, both names exist: that is a locatable partial
        restore, not a completed recovery, and the caller keeps the intent.
        """
        try:
            os.link(quarantine, path)
        except FileExistsError:
            return False
        except OSError:
            return False
        try:
            os.unlink(quarantine)
        except OSError:
            return False
        return True

    def _remove_owned_claim(
        self, path: Path, expected_size: int, expected_mtime: int
    ) -> None:
        """Consume a completion claim only when it still belongs to the gone file."""
        claim = path.with_name(path.name + ".tgcopy-done")
        try:
            if claim.is_symlink() or not claim.is_file():
                return
        except OSError:
            return
        moved = claim.with_name(f".tgcopy-claim-{uuid.uuid4().hex}.{claim.name}")
        try:
            os.rename(claim, moved)
        except FileNotFoundError:
            return
        except OSError:
            return
        try:
            raw = moved.read_bytes()
            matches = not raw.strip()
            if not matches:
                try:
                    obj = json.loads(raw.decode("utf-8"))
                    matches = int(obj.get("size", -1)) == int(expected_size) and int(
                        obj.get("mtime_ns", -1)
                    ) == int(expected_mtime)
                except (ValueError, TypeError, AttributeError, UnicodeError):
                    matches = False
            if not matches or path.exists():
                self._restore_quarantine(moved, claim)
                return
            moved.unlink(missing_ok=True)
        except OSError:
            self._restore_quarantine(moved, claim)

    async def _quarantine_block(
        self,
        file_row: LibraryFile | None,
        version_uuid: str,
        path: Path,
        expected_ino: int,
        expected_dev: int,
    ) -> tuple[str, str, int]:
        """Return a block outcome, detail and retry counter for this identity.

        Unresolved attempts freeze the same file/version or inode/device/path
        across generations.  A recorded failed attempt backs off instead of
        creating an unbounded stream of identical failed intents.
        """
        if not file_row or not expected_ino or not expected_dev:
            return "", "", 0
        async with self.db.read() as session:
            unresolved = await session.scalar(
                select(LibraryQuarantineIntent).where(
                    LibraryQuarantineIntent.state.in_(tuple(UNRESOLVED_INTENT_STATES)),
                    or_(
                        and_(
                            LibraryQuarantineIntent.file_id == file_row.id,
                            LibraryQuarantineIntent.version_uuid == (version_uuid or ""),
                        ),
                        and_(
                            LibraryQuarantineIntent.source_ino == int(expected_ino),
                            LibraryQuarantineIntent.source_dev == int(expected_dev),
                            LibraryQuarantineIntent.source_path == str(path),
                        ),
                    ),
                ).order_by(LibraryQuarantineIntent.id.desc()).limit(1)
            )
            if unresolved is not None:
                return (
                    "quarantine_conflict",
                    f"unresolved quarantine intent {unresolved.attempt_id} ({unresolved.state}); review required",
                    0,
                )
            previous = await session.scalar(
                select(LibraryQuarantineIntent)
                .where(
                    LibraryQuarantineIntent.state == "failed",
                    LibraryQuarantineIntent.file_id == file_row.id,
                    LibraryQuarantineIntent.version_uuid == (version_uuid or ""),
                    LibraryQuarantineIntent.source_path == str(path),
                )
                .order_by(LibraryQuarantineIntent.id.desc())
                .limit(1)
            )
        if previous is not None:
            if previous.next_retry_at is not None and previous.next_retry_at > now():
                return "busy", "previous quarantine failure is cooling down", 0
            return "", "", int(previous.retry_count or 0) + 1
        return "", "", 0

    async def _delete_quarantined(
        self,
        path: Path,
        *,
        expected_size: int,
        expected_mtime: int,
        expected_ino: int,
        expected_dev: int,
        expected_ctime_ns: int = 0,
        ext: str,
        integrity_mode: str,
        file_row: LibraryFile | None = None,
        cleanup_receipt: dict | None = None,
    ) -> tuple[str, str]:
        """Compare-and-delete through a persisted quarantine intent.

        The intent is committed before the rename.  Every later failure that
        leaves the moved object behind is recorded as a locatable quarantine
        conflict/unknown state; only an observed successful unlink is
        reported as deleted.
        """
        try:
            before = await asyncio.to_thread(os.lstat, path)
        except FileNotFoundError:
            return "external_missing", "source already missing"
        except OSError as exc:
            return "failed", str(exc)
        if not stat.S_ISREG(before.st_mode):
            return "changed", "source is not a regular file"
        if (
            int(before.st_size) != int(expected_size)
            or int(before.st_mtime_ns) != int(expected_mtime)
            or int(before.st_ino) != int(expected_ino)
            or int(before.st_dev) != int(expected_dev)
            or (expected_ctime_ns and int(before.st_ctime_ns) != int(expected_ctime_ns))
            or not expected_ino
            or not expected_dev
        ):
            return "changed", "source identity changed before cleanup"
        version_uuid = str(
            (file_row.version_uuid if file_row is not None else "")
            or (cleanup_receipt or {}).get("version_uuid", "")
            or ""
        )
        blocked, block_detail, retry_count = await self._quarantine_block(
            file_row, version_uuid, path, expected_ino, expected_dev
        )
        if blocked:
            return blocked, block_detail
        attempt_id = uuid.uuid4().hex
        quarantine = path.with_name(f".tgcopy-cleanup-{attempt_id[:16]}")
        await self._create_quarantine_intent(
            file_row,
            cleanup_receipt,
            attempt_id=attempt_id,
            path=path,
            quarantine=quarantine,
            expected_size=expected_size,
            expected_mtime=expected_mtime,
            expected_ino=expected_ino,
            expected_dev=expected_dev,
            expected_ctime_ns=expected_ctime_ns,
            retry_count=retry_count,
        )
        try:
            os.rename(path, quarantine)
        except FileNotFoundError:
            await self._update_quarantine_intent(
                attempt_id, state="external_missing", outcome="external_missing", detail="source disappeared before cleanup"
            )
            return "external_missing", "source disappeared before cleanup"
        except OSError as exc:
            await self._update_quarantine_intent(
                attempt_id,
                state="failed",
                outcome="failed",
                detail=str(exc),
                last_error=str(exc)[:2000],
                next_retry_at=now() + timedelta(seconds=min(3600, 30 * (2 ** min(7, retry_count)))),
            )
            return "failed", str(exc)
        await self._update_quarantine_intent(
            attempt_id, state="quarantined", outcome="moved", detail=str(quarantine)
        )
        try:
            moved = await asyncio.to_thread(os.lstat, quarantine)
        except OSError as exc:
            restored = await asyncio.to_thread(self._restore_quarantine, quarantine, path)
            if restored:
                await self._update_quarantine_intent(
                    attempt_id, state="restored", outcome="failed", detail=f"{exc}; restored"
                )
                return "failed", f"{exc}; restored"
            detail = f"quarantine lstat failed: {exc}; preserved at {quarantine}"
            await self._update_quarantine_intent(
                attempt_id, state="quarantine_conflict", outcome="lstat_failed", detail=detail
            )
            return "quarantine_conflict", detail
        # rename() updates the moved inode's ctime; only the immutable
        # inode/device/size/mtime identity is comparable after the move.
        if (
            not stat.S_ISREG(moved.st_mode)
            or int(moved.st_size) != int(expected_size)
            or int(moved.st_mtime_ns) != int(expected_mtime)
            or int(moved.st_ino) != int(expected_ino)
            or int(moved.st_dev) != int(expected_dev)
        ):
            restored = await asyncio.to_thread(self._restore_quarantine, quarantine, path)
            if restored:
                await self._update_quarantine_intent(
                    attempt_id, state="restored", outcome="changed", detail="source changed during cleanup; restored"
                )
                return "changed", "source changed during cleanup; moved object restored"
            detail = f"source changed during cleanup; preserved at {quarantine}"
            await self._update_quarantine_intent(
                attempt_id, state="quarantine_conflict", outcome="changed", detail=detail
            )
            return "quarantine_conflict", detail
        if await asyncio.to_thread(open_for_write, quarantine):
            restored = await asyncio.to_thread(self._restore_quarantine, quarantine, path)
            if restored:
                await self._update_quarantine_intent(
                    attempt_id, state="restored", outcome="busy", detail="source still has an open writer; source kept"
                )
                return "busy", "source still has an open writer; source kept"
            detail = f"source still has an open writer; preserved at {quarantine}"
            await self._update_quarantine_intent(
                attempt_id, state="quarantine_conflict", outcome="busy", detail=detail
            )
            return "quarantine_conflict", detail
        try:
            reason = await asyncio.to_thread(
                integrity.problem,
                quarantine,
                ext=ext,
                size=int(expected_size),
                mode=integrity_mode,
            )
        except OSError as exc:
            restored = await asyncio.to_thread(self._restore_quarantine, quarantine, path)
            if restored:
                await self._update_quarantine_intent(
                    attempt_id, state="restored", outcome="failed", detail=f"{exc}; restored"
                )
                return "failed", f"{exc}; restored"
            detail = f"integrity check failed: {exc}; preserved at {quarantine}"
            await self._update_quarantine_intent(
                attempt_id, state="quarantine_conflict", outcome="integrity_failed", detail=detail
            )
            return "quarantine_conflict", detail
        if reason:
            restored = await asyncio.to_thread(self._restore_quarantine, quarantine, path)
            if restored:
                await self._update_quarantine_intent(
                    attempt_id, state="restored", outcome="integrity", detail=f"integrity: {reason}; source kept"
                )
                return "integrity", f"integrity: {reason}; source kept"
            detail = f"integrity: {reason}; preserved at {quarantine}"
            await self._update_quarantine_intent(
                attempt_id, state="quarantine_conflict", outcome="integrity", detail=detail
            )
            return "quarantine_conflict", detail
        try:
            await asyncio.to_thread(os.unlink, quarantine)
        except FileNotFoundError:
            detail = "moved object disappeared during unlink; no deletion receipt recorded"
            await self._update_quarantine_intent(
                attempt_id, state="unknown", outcome="unknown", detail=detail
            )
            return "unknown", detail
        except OSError as exc:
            restored = await asyncio.to_thread(self._restore_quarantine, quarantine, path)
            if restored:
                await self._update_quarantine_intent(
                    attempt_id, state="restored", outcome="failed", detail=f"{exc}; restored"
                )
                return "failed", f"{exc}; restored"
            detail = f"{exc}; preserved at {quarantine}"
            await self._update_quarantine_intent(
                attempt_id, state="quarantine_conflict", outcome="unlink_failed", detail=detail
            )
            return "quarantine_conflict", detail
        await self._update_quarantine_intent(
            attempt_id, state="deleted", outcome="deleted", detail=str(quarantine)
        )
        await asyncio.to_thread(
            self._remove_owned_claim, path, int(expected_size), int(expected_mtime)
        )
        if isinstance(cleanup_receipt, dict):
            cleanup_receipt["attempt_id"] = attempt_id
        return "deleted", str(quarantine)

    async def _delete_watch_source(self, file_row: LibraryFile, source: LibraryWatchSource) -> str:
        """Delete one watch-source file through the shared fail-closed gate.

        A missing path is recorded as ``external_missing`` (terminal), never
        as a deletion performed by this application.
        """
        if not source.delete_after_upload or not file_row.source_path:
            return "skipped"
        if getattr(file_row, "source_deleted_at", None) is not None:
            return "already_missing"
        if str(getattr(file_row, "cleanup_state", "") or "") in TERMINAL_CLEANUP_STATES:
            return "already_missing"
        try:
            source_root = Path(source.path).expanduser().resolve()
            path = Path(file_row.source_path).expanduser().resolve()
        except OSError as exc:
            await self._set_file(file_row.id, cleanup_error=str(exc))
            return "failed"
        if not uploader.ensure_under_root(source_root, path):
            await self._set_file(file_row.id, cleanup_error="source path escapes watch root")
            return "failed"
        eligible, reason, receipt = await self._cleanup_gate(
            file_row, None, path=path, source=source
        )
        if not eligible:
            await self._set_file(
                file_row.id,
                cleanup_state="retained",
                cleanup_reason=reason[:255],
                cleanup_error=f"{reason}; refusing to delete",
            )
            return "changed" if "changed" in reason else "skipped"
        version_uuid = str(receipt.get("version_uuid", "") or "")
        expected_size = int(receipt.get("source_size", 0) or 0)
        expected_mtime = int(receipt.get("source_mtime_ns", 0) or 0)
        expected_ino = int(receipt.get("source_ino", 0) or 0)
        expected_dev = int(receipt.get("source_dev", 0) or 0)
        if not await asyncio.to_thread(path.exists):
            await self._record_cleanup_receipt(
                file_row,
                None,
                receipt,
                state="external_missing",
                reason="source already missing",
            )
            await asyncio.to_thread(
                self._cleanup_consumed_missing_claim,
                source_root,
                path,
                expected_size,
                expected_mtime,
            )
            return "already_missing"
        mode = str(getattr(source, "completion_mode", "") or "settle")
        if mode not in {"settle", "marker", "atomic"}:
            await self._set_file(
                file_row.id,
                cleanup_error=f"unknown completion mode {mode!r}; source kept",
            )
            return "unproven"
        if mode in {"settle", "marker"}:
            proven = await asyncio.to_thread(
                self._completion_claim, source_root, path, expected_size, expected_mtime
            )
            if not proven:
                await self._set_file(
                    file_row.id,
                    cleanup_error=(
                        "completion not proven: no matching .tgcopy-done claim; source kept"
                    ),
                )
                return "unproven"
            receipt["producer_claim"] = "verified"
        else:
            receipt["producer_claim"] = "atomic"
        await self._record_cleanup_receipt(
            file_row, None, receipt, state="deleting", reason="cleanup gate passed"
        )
        outcome, detail = await self._delete_quarantined(
            path,
            expected_size=expected_size,
            expected_mtime=expected_mtime,
            expected_ino=expected_ino,
            expected_dev=expected_dev,
            expected_ctime_ns=int(receipt.get("source_ctime_ns", 0) or 0),
            ext=str(file_row.ext or ""),
            integrity_mode=str(getattr(self.settings, "library_watch_integrity", "off") or "off"),
            file_row=file_row,
            cleanup_receipt=receipt,
        )
        if outcome == "deleted":
            await self._record_cleanup_receipt(
                file_row,
                None,
                receipt,
                state="deleted",
                reason=detail or "source removed after gate",
            )
            await self._set_cleanup_file(
                file_row.id,
                version_uuid,
                source_deleted_at=now(),
                cleanup_error="",
                cleanup_state="cleaned",
                cleanup_reason="",
            )
            parent = path.parent
            while parent != source_root and parent.is_relative_to(source_root):
                try:
                    await asyncio.to_thread(parent.rmdir)
                except OSError:
                    break
                parent = parent.parent
            return "deleted"
        if outcome == "external_missing":
            await self._record_cleanup_receipt(
                file_row, None, receipt, state="external_missing", reason=detail
            )
            await asyncio.to_thread(
                self._cleanup_consumed_missing_claim,
                source_root,
                path,
                expected_size,
                expected_mtime,
            )
            return "already_missing"
        if outcome in {"changed", "busy", "integrity"}:
            await self._record_cleanup_receipt(
                file_row, None, receipt, state=outcome, reason=detail
            )
            await self._set_cleanup_file(
                file_row.id,
                version_uuid,
                cleanup_state="retained",
                cleanup_reason=detail[:255],
                cleanup_error=f"{detail}; refusing to delete",
            )
            return outcome
        if outcome == "quarantine_conflict":
            await self._record_cleanup_receipt(
                file_row, None, receipt, state="quarantine_conflict", reason=detail
            )
            await self._set_cleanup_file(
                file_row.id,
                version_uuid,
                cleanup_state="quarantine_conflict",
                cleanup_reason=detail[:255],
                cleanup_error=detail[:2000],
            )
            return outcome
        if outcome == "unknown":
            await self._record_cleanup_receipt(
                file_row, None, receipt, state="unknown", reason=detail
            )
            await self._set_cleanup_file(
                file_row.id,
                version_uuid,
                cleanup_state="unknown",
                cleanup_reason=detail[:255],
                cleanup_error=detail[:2000],
            )
            return outcome
        await self._record_cleanup_receipt(
            file_row, None, receipt, state="failed", reason=detail
        )
        await self._set_cleanup_file(file_row.id, version_uuid, cleanup_error=detail)
        return "failed"

    def _target_rel(self, source: LibraryWatchSource, rel_path: str) -> str:
        prefix = scanner.clean_rel(source.target_prefix or "")
        rel = scanner.clean_rel(rel_path)
        return f"{prefix}/{rel}" if prefix else rel

    async def _queue_watch_items(
        self,
        library: Library,
        source: LibraryWatchSource,
        items: list[tuple[scanner.ScanItem, str]],
    ) -> list[str]:
        """Create/update file rows and return the target paths to upload."""
        paths: list[str] = []
        origins: dict[tuple[str, int], dict[str, object]] = {}
        origin_counts: dict[tuple[str, int], int] = {}
        source_root = Path(source.path).expanduser().resolve()
        stamp = now()
        async with self.db.write() as session:
            active_ids = set(
                (
                    await session.execute(
                        select(LibraryJob.id).where(
                            LibraryJob.library_id == library.id,
                            LibraryJob.status.in_(ACTIVE_JOB_STATUSES),
                        )
                    )
                ).scalars()
            )
            for item, target in items:
                row = (
                    await session.execute(
                        select(LibraryFile).where(
                            LibraryFile.library_id == library.id,
                            LibraryFile.rel_path == target,
                        )
                    )
                ).scalars().first()
                if row is not None:
                    if row.job_id in active_ids:
                        # Scanning may create rows for new paths, but an active
                        # upload's own file rows must not be re-armed or unbound.
                        continue
                    if row.watch_source_id not in (None, source.id):
                        source.last_error = f"target path is owned by another source: {target}"
                        continue
                    if row.status in ACTIVE_FILE_STATUSES:
                        # Rows created while another upload was running are
                        # intentionally left pending with no job_id.  Once the
                        # active job finishes they must be eligible for the next
                        # watch job instead of being skipped forever.
                        if not (row.status == LIB_FILE_PENDING and row.job_id is None):
                            continue
                    same_source = (
                        row.status == LIB_FILE_DONE
                        and row.size == item.size
                        and row.mtime_ns == item.mtime_ns
                        and (
                            not (row.source_ino or row.source_dev)
                            or (
                                int(row.source_ino or 0) == int(getattr(item, "ino", 0) or 0)
                                and int(row.source_dev or 0) == int(getattr(item, "dev", 0) or 0)
                            )
                        )
                        and int(getattr(row, "source_ctime_ns", 0) or 0)
                        == int(getattr(item, "ctime_ns", 0) or 0)
                    )
                    if same_source:
                        # The cleanup loop handles this row; do not upload again.
                        # A source can be re-created after the first copy was
                        # deleted (for example Amane re-copies a sidecar from
                        # qB with preserved mtime).  Re-arm cleanup only when the
                        # recorded inode/device still matches; a same-size/mtime
                        # replacement is a new candidate, not the old source.
                        unresolved = await session.scalar(
                            select(LibraryQuarantineIntent.id)
                            .where(
                                LibraryQuarantineIntent.state.in_(tuple(UNRESOLVED_INTENT_STATES)),
                                or_(
                                    and_(
                                        LibraryQuarantineIntent.file_id == row.id,
                                        LibraryQuarantineIntent.version_uuid == (row.version_uuid or ""),
                                    ),
                                    and_(
                                        LibraryQuarantineIntent.source_ino == int(getattr(item, "ino", 0) or 0),
                                        LibraryQuarantineIntent.source_dev == int(getattr(item, "dev", 0) or 0),
                                    ),
                                ),
                            )
                            .limit(1)
                        )
                        if unresolved is not None:
                            # An unresolved rename/restore keeps this identity
                            # frozen; a later watch generation must not erase it.
                            continue
                        if row.source_deleted_at is not None or str(row.cleanup_state or "") in TERMINAL_CLEANUP_STATES:
                            row.source_deleted_at = None
                            row.cleanup_state = "retained"
                            row.cleanup_reason = ""
                            row.cleanup_error = ""
                            row.cleanup_receipt = None
                            row.cleanup_checked_at = None
                        continue
                    if row.status == LIB_FILE_FAILED and row.next_attempt_at and row.next_attempt_at > stamp:
                        continue
                    has_current = bool(
                        row.status == LIB_FILE_DONE
                        and str(row.version_uuid or "")
                        and row.parts_json
                    )
                    row.job_id = None
                    row.source_deleted_at = None
                    row.cleanup_state = "retained"
                    row.cleanup_reason = "new source generation pending"
                    row.cleanup_error = ""
                    row.cleanup_receipt = None
                    row.cleanup_checked_at = None
                    row.watch_source_id = source.id
                    row.source_path = str(item.abs_path)
                    row.name = Path(target).name
                    row.ext = item.ext
                    row.media_kind = item.media_kind
                    row.error = ""
                    row.cleanup_error = ""
                    row.mime = uploader.library_file_mime(target)
                    if has_current:
                        # Keep the live current version readable.  The new
                        # source becomes a staging candidate; its size/mtime and
                        # inode are recorded on LibraryFileVersion, never by
                        # overwriting the current row before publish.
                        row.source_deleted_at = None
                        row.cleanup_state = "retained"
                        row.cleanup_reason = ""
                        row.cleanup_receipt = None
                        row.cleanup_checked_at = None
                    else:
                        row.size = item.size
                        row.mtime_ns = item.mtime_ns
                        row.source_ino = int(getattr(item, "ino", 0) or 0)
                        row.source_dev = int(getattr(item, "dev", 0) or 0)
                        row.source_ctime_ns = int(getattr(item, "ctime_ns", 0) or 0)
                        row.status = LIB_FILE_PENDING
                else:
                    row = LibraryFile(
                        library_id=library.id,
                        job_id=None,
                        rel_path=target,
                        name=Path(target).name,
                        ext=item.ext,
                        media_kind=item.media_kind,
                        size=item.size,
                        mtime_ns=item.mtime_ns,
                        source_ino=int(getattr(item, "ino", 0) or 0),
                        source_dev=int(getattr(item, "dev", 0) or 0),
                        source_ctime_ns=int(getattr(item, "ctime_ns", 0) or 0),
                        status=LIB_FILE_PENDING,
                        watch_source_id=source.id,
                        source_path=str(item.abs_path),
                        mime=uploader.library_file_mime(target),
                    )
                    session.add(row)
                paths.append(target)
                origin = self._completion_origin(source_root, item.abs_path)
                if origin is not None:
                    if origin.get("kind") == "qb-handoff":
                        key: tuple[object, ...] = ("qb", str(origin["torrent_hash"]), int(origin["added_on"]))
                    else:
                        key = (
                            "amane",
                            int(origin["amane_task_id"]),
                            int(origin["amane_source_task_id"]),
                            int(origin["amane_library_id"]),
                            int(origin["amane_task_finished_at"]),
                        )
                    origins[key] = origin
                    origin_counts[key] = origin_counts.get(key, 0) + 1
            await session.flush()

            if not paths:
                return []
            if active_ids:
                return []
            single_origin: dict[str, object] | None = None
            if len(origins) == 1:
                key, origin = next(iter(origins.items()))
                single_origin = dict(origin)
                single_origin["covered_files"] = min(len(paths), origin_counts.get(key, 0))
                single_origin["total_files"] = len(paths)
            job = LibraryJob(
                library_id=library.id,
                kind="upload",
                root=str(Path(library.root).expanduser().resolve()),
                paths_json=paths,
                options_json={
                    "source": "watch",
                    "ephemeral": True,
                    "source_id": int(source.id),
                    "watch_source_id": int(source.id),
                    "source_snapshot": {
                        "id": int(source.id),
                        "role": source_category(str(source.path or ""), str(source.label or ""), str(source.target_prefix or "")),
                    },
                    "cleanup_policy": {
                        "delete_after_upload": bool(source.delete_after_upload),
                        "completion_mode": str(source.completion_mode or "settle"),
                        "watch_source_id": int(source.id),
                        "verify_mode": str(getattr(library, "verify_mode", "") or ""),
                        "captured_at": int(stamp.timestamp()),
                    },
                    **(
                        {"origin": single_origin}
                        if single_origin is not None
                        else {"origin": {"kind": "ambiguous", "count": len(origins)}}
                        if origins
                        else {}
                    ),
                },
                status=LIB_JOB_QUEUED,
                next_run_at=stamp,
                total=len(paths),
                bytes_total=sum(
                    int(row.size)
                    for row in (
                        await session.execute(
                            select(LibraryFile).where(
                                LibraryFile.library_id == library.id,
                                LibraryFile.rel_path.in_(paths),
                            )
                        )
                    ).scalars().all()
                ),
            )
            session.add(job)
            await session.flush()
            await session.execute(
                update(LibraryFile)
                .where(
                    LibraryFile.library_id == library.id,
                    LibraryFile.rel_path.in_(paths),
                )
                .values(job_id=job.id)
            )
        return paths

    async def _watch_tick(self) -> None:
        async with self.db.read() as session:
            sources = list(
                (
                    await session.execute(
                        select(LibraryWatchSource, Library)
                        .join(Library, Library.id == LibraryWatchSource.library_id)
                        .where(
                            Library.enabled.is_(True),
                            LibraryWatchSource.enabled.is_(True),
                        )
                        .order_by(LibraryWatchSource.id)
                    )
                ).all()
            )
        if not sources:
            return
        batch = max(1, int(self.settings.library_watch_batch))
        for source, library in sources:
            # Keep scanning while an upload is running.  The queue helper still
            # refuses to create a second job, but new files must enter the
            # settle window now so they are ready as soon as the active job ends.
            await self._cleanup_source(source)
            try:
                await self._recover_quarantine_intents()
            except Exception:
                log.exception("library: quarantine recovery tick failed")
            try:
                source_root = await self._watch_source_root(source)
            except ValueError as exc:
                await self._set_source(source.id, last_error=str(exc))
                continue
            try:
                free = await asyncio.to_thread(shutil.disk_usage, source_root)
            except OSError as exc:
                await self._set_source(source.id, last_error=str(exc))
                continue
            # finish/fail are drains: the bytes already exist, and uploading them
            # is how the host recovers free space. Do not deadlock at the ingress
            # watermark while waiting for a drain that the watermark itself blocks.
            drain_roots = list(getattr(self.settings, "drain_roots", []) or [])
            is_drain = any(
                source_root == root or root in source_root.parents
                for root in drain_roots
            )
            min_free = (
                int(
                    getattr(
                        self.settings,
                        "library_watch_drain_min_free_bytes",
                        1024 * 1024 * 1024,
                    )
                )
                if is_drain
                else int(self.settings.library_watch_min_free_bytes)
            )
            if free.free < min_free:
                await self._set_source(
                    source.id,
                    last_error=(
                        "not enough free disk space for "
                        + ("drain" if is_drain else "ingress")
                    ),
                )
                continue
            try:
                items = await asyncio.to_thread(
                    lambda path=source_root, source=source: scanner.scan_source(
                        path,
                        include_mode=source.include_mode,
                        recursive=bool(source.recursive),
                        max_files=max(1, int(self.settings.library_max_scan_files)),
                    )
                )
            except OSError as exc:
                await self._set_source(source.id, last_error=str(exc))
                continue
            max_staged = int(
                getattr(self.settings, "library_watch_max_staged_bytes", 0) or 0
            )
            staged = sum(item.size for item in items)
            if max_staged > 0 and not is_drain and staged > max_staged:
                await self._set_source(
                    source.id,
                    last_error=(
                        f"staged {staged} exceeds limit {max_staged}; "
                        "waiting for uploads to drain"
                    ),
                )
                continue
            mono = time.monotonic()
            settle = max(
                0.0,
                float(
                    source.settle_seconds
                    if source.settle_seconds is not None
                    else self.settings.library_watch_settle
                ),
            )
            current = {item.rel_path for item in items}
            ready: list[tuple[scanner.ScanItem, str]] = []
            quarantined: list[str] = []
            for item in items:
                key = (source.id, item.rel_path)
                previous = self._watch_seen.get(key)
                if previous is None or previous[0] != item.size or previous[1] != item.mtime_ns:
                    self._watch_seen[key] = (item.size, item.mtime_ns, mono)
                    continue
                if mono - previous[2] < settle:
                    continue
                mode = str(getattr(source, "completion_mode", "") or "settle")
                wait_for_claim = mode in {"settle", "marker"}
                if wait_for_claim and not await asyncio.to_thread(
                    self._completion_ready, source_root, item
                ):
                    continue
                try:
                    target = self._target_rel(source, item.rel_path)
                except scanner.PathError as exc:
                    await self._set_source(source.id, last_error=str(exc))
                    continue
                if len(ready) >= batch:
                    continue
                problem = await asyncio.to_thread(
                    self._watch_integrity_problem, source, item, source_root
                )
                if problem:
                    quarantined.append(f"{item.rel_path} ({problem})")
                    continue
                ready.append((item, target))
            for key in [key for key in self._watch_seen if key[0] == source.id and key[1] not in current]:
                self._watch_seen.pop(key, None)
            for key in [key for key in self._integrity_seen if key[0] == source.id and key[1] not in current]:
                self._integrity_seen.pop(key, None)
            await self._set_source(
                source.id,
                last_scan_at=now(),
                last_error=(
                    "quarantined truncated file(s): " + "; ".join(quarantined[:3])
                    if quarantined
                    else ""
                ),
            )
            if not ready:
                continue
            paths = await self._queue_watch_items(library, source, ready)
            if paths:
                log.info("library %s queued %s watch file(s)", library.id, len(paths))

    async def _claim(self) -> int | None:
        async with self.db.write() as session:
            # A metadata probe is short and must never overlap an upload or
            # verify job; queued probes wait for existing jobs instead.
            active_probe = await session.scalar(
                select(LibraryRemoteProbe.id)
                .where(LibraryRemoteProbe.state == "running")
                .limit(1)
            )
            if active_probe is not None:
                return None
            job = (
                await session.execute(
                    select(LibraryJob)
                    .where(
                        LibraryJob.status == LIB_JOB_QUEUED,
                        or_(LibraryJob.next_run_at.is_(None), LibraryJob.next_run_at <= now()),
                    )
                    .order_by(LibraryJob.id)
                    .limit(1)
                )
            ).scalars().first()
            if job is None:
                return None
            job.status = LIB_JOB_SCANNING
            job.started_at = now()
            job.error = ""
            job.finished_at = None
            await session.flush()
            return int(job.id)

    async def _run(self, job_id: int) -> None:
        async with self.db.read() as session:
            job = await session.get(LibraryJob, job_id)
            if job is None:
                return
            library = await session.get(Library, job.library_id)
            if library is None:
                raise RuntimeError("library no longer exists")
            account = await session.get(Account, library.account_id)
        if job.status in {LIB_JOB_PAUSED, LIB_JOB_CANCELLED}:
            return
        root = Path(job.root).expanduser().resolve()
        configured = {path.resolve() for path in self.settings.library_roots}
        if root not in configured:
            raise RuntimeError(f"job root is not a configured library root: {root}")
        runtime = library_runtime(self.runtimes, library.account_id)
        if runtime is None or runtime.client is None or runtime.sender is None:
            raise RetryLater("account is not connected")
        flood_left = float(runtime.throttled_for())
        if flood_left > 0:
            # The account's window is shared by every job: do not claim work only to
            # discover the same FloodWait again. Put the job back behind the deadline.
            raise RetryLater(f"account is in FloodWait for {int(flood_left)}s", delay=flood_left + 1)
        if account is None or account.paused:
            raise RetryLater("account is paused")
        await self._set_job(job_id, status=LIB_JOB_RUNNING)
        if job.kind == "upload":
            await self._upload_job(job, library, root)
        elif job.kind == "reindex":
            await self._reindex_job(job, library, root)
        elif job.kind == "import":
            await self._import_job(job, library, root)
        elif job.kind == "verify":
            await self._verify_job(job, library, root)
        else:
            await self._cleanup_job(job, library)
        if await self._job_state(job_id) in {LIB_JOB_PAUSED, LIB_JOB_CANCELLED}:
            return
        await self._finish_job(job_id)

    async def _upload_job(self, job: LibraryJob, library: Library, root: Path) -> None:
        options = dict(job.options_json or {})
        if options.get("source") == "watch":
            await self._watch_upload_job(job, library, root)
            return
        paths = [str(item) for item in (job.paths_json or [])]
        items = await asyncio.to_thread(
            lambda: list(
                scanner.iter_media(root, paths, max_files=max(1, self.settings.library_max_scan_files))
            )
        )
        await self._set_job(
            job.id,
            total=len(items),
            bytes_total=sum(item.size for item in items),
        )
        file_ids = await self._upsert_files(job.id, library.id, items)
        ephemeral = bool(options.get("ephemeral"))
        await self._run_file_ids(job, library, root, file_ids, ephemeral=ephemeral)

    async def _watch_upload_job(self, job: LibraryJob, library: Library, root: Path) -> None:
        """Process rows the watcher already created; never rescan the source."""
        async with self.db.read() as session:
            rows = list(
                (
                    await session.execute(
                        select(LibraryFile)
                        .where(LibraryFile.job_id == job.id)
                        .order_by(LibraryFile.id)
                    )
                ).scalars().all()
            )
        await self._set_job(
            job.id,
            total=len(rows),
            bytes_total=sum(int(row.size) for row in rows),
        )
        await self._run_file_ids(
            job,
            library,
            root,
            [int(row.id) for row in rows],
            ephemeral=True,
        )

    async def _run_file_ids(
        self,
        job: LibraryJob,
        library: Library,
        root: Path,
        file_ids: list[int],
        *,
        ephemeral: bool,
    ) -> None:
        semaphore = asyncio.Semaphore(max(1, int(self.settings.library_upload_concurrency)))

        async def one(file_id: int) -> None:
            async with semaphore:
                if await self._job_state(job.id) in {LIB_JOB_PAUSED, LIB_JOB_CANCELLED}:
                    return
                result = await self._process_file(
                    file_id,
                    job.id,
                    library.id,
                    root,
                    ephemeral=ephemeral,
                    delete_source=False,
                )
                await self._bump(job.id, result)

        tasks = [asyncio.create_task(one(file_id)) for file_id in file_ids]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            # A RetryLater from one file must not leave the other uploads
            # running after the job has already been put back in the queue.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        if await self._job_state(job.id) not in {LIB_JOB_PAUSED, LIB_JOB_CANCELLED}:
            published = await self._write_manifest(job.id, library.id, root)
            if published:
                await self._delete_job_sources(job, library, root, ephemeral=ephemeral)
            elif ephemeral:
                log.error(
                    "job %s: manifest was not published, sources are retained",
                    job.id,
                )
                await self._set_job(
                    job.id,
                    error="manifest was not published; local sources were kept",
                )

    async def _delete_job_sources(
        self,
        job: LibraryJob,
        library: Library,
        root: Path,
        *,
        ephemeral: bool,
    ) -> None:
        """Remove local sources only after the job manifest is on Telegram.

        Deleting per file right after its own verification loses the recovery
        path: a crash before the manifest leaves Telegram with parts and no
        index, and the source that could rebuild it is already gone.
        """
        if not ephemeral:
            return
        async with self.db.read() as session:
            rows = list(
                (
                    await session.execute(
                        select(LibraryFile).where(
                            LibraryFile.job_id == job.id,
                            LibraryFile.status == LIB_FILE_DONE,
                        )
                    )
                ).scalars().all()
            )
            source_ids = {int(row.watch_source_id) for row in rows if row.watch_source_id}
            sources: dict[int, LibraryWatchSource] = {}
            if source_ids:
                for source in (
                    await session.execute(
                        select(LibraryWatchSource).where(LibraryWatchSource.id.in_(source_ids))
                    )
                ).scalars():
                    sources[int(source.id)] = source
        keep = Path(library.watch_dir) if library.watch_dir else None
        for row in rows:
            try:
                if row.watch_source_id:
                    source = sources.get(int(row.watch_source_id))
                    if (
                        source is not None
                        and source.delete_after_upload
                        and row.source_deleted_at is None
                    ):
                        await self._delete_watch_source(row, source)
                else:
                    await self._remove_source(
                        root, row.rel_path, keep=keep, file_row=row, library=library
                    )
            except Exception as exc:
                log.warning(
                    "library %s: could not clean up source %s: %s",
                    library.id,
                    row.rel_path,
                    exc,
                )

    async def _upsert_files(self, job_id: int, library_id: int, items: list[scanner.ScanItem]) -> list[int]:
        ids: list[int] = []
        for start in range(0, len(items), 500):
            batch = items[start : start + 500]
            async with self.db.write() as session:
                for item in batch:
                    row = (
                        await session.execute(
                            select(LibraryFile).where(
                                LibraryFile.library_id == library_id,
                                LibraryFile.rel_path == item.rel_path,
                            )
                        )
                    ).scalars().first()
                    if row is None:
                        row = LibraryFile(
                            library_id=library_id,
                            job_id=job_id,
                            rel_path=item.rel_path,
                            name=Path(item.rel_path).name,
                            ext=item.ext,
                            media_kind=item.media_kind,
                            size=item.size,
                            mtime_ns=item.mtime_ns,
                            source_ino=int(getattr(item, "ino", 0) or 0),
                            source_dev=int(getattr(item, "dev", 0) or 0),
                            source_ctime_ns=int(getattr(item, "ctime_ns", 0) or 0),
                            status=LIB_FILE_PENDING,
                            mime=uploader.library_file_mime(item.rel_path),
                        )
                        session.add(row)
                        await session.flush()
                    else:
                        has_current = bool(
                            row.status == LIB_FILE_DONE
                            and str(row.version_uuid or "")
                            and row.parts_json
                        )
                        row.job_id = job_id
                        row.media_kind = item.media_kind
                        row.mime = uploader.library_file_mime(item.rel_path)
                        if not has_current:
                            row.size = item.size
                            row.mtime_ns = item.mtime_ns
                            row.source_ino = int(getattr(item, "ino", 0) or 0)
                            row.source_dev = int(getattr(item, "dev", 0) or 0)
                            row.source_ctime_ns = int(getattr(item, "ctime_ns", 0) or 0)
                            if row.status in {LIB_FILE_FAILED, LIB_FILE_SKIPPED}:
                                row.status = LIB_FILE_PENDING
                                row.error = ""
                                row.attempts = 0
                                row.next_attempt_at = None
                        else:
                            # The live row is the current-version pointer.  A
                            # new upload becomes a staging version in
                            # _process_file; never erase the old readable map.
                            row.error = ""
                    ids.append(int(row.id))
            await asyncio.sleep(0)
        return ids

    @staticmethod
    def _is_complete_file(file_row: LibraryFile) -> bool:
        """Return True when a done row already has all verified Telegram parts."""
        if file_row.status != LIB_FILE_DONE:
            return False
        part_count = int(file_row.part_count or 0)
        if part_count <= 0 or not file_row.message_ids:
            return False
        parts = file_row.parts_json or []
        if len(parts) != part_count:
            return False
        return all(
            isinstance(part, dict)
            and bool(part.get("message_id"))
            and part.get("status") == LIB_PART_VERIFIED
            for part in parts
        )

    async def _process_file(
        self,
        file_id: int,
        job_id: int,
        library_id: int,
        root: Path,
        *,
        ephemeral: bool = False,
        delete_source: bool = True,
    ) -> dict:
        async with self.db.read() as session:
            file_row = await session.get(LibraryFile, file_id)
            library = await session.get(Library, library_id)
            account = await session.get(Account, library.account_id) if library else None
            source = (
                await session.get(LibraryWatchSource, file_row.watch_source_id)
                if file_row is not None and file_row.watch_source_id
                else None
            )
        if file_row is None or library is None or account is None:
            return {"status": "failed", "bytes": 0}
        state = await self._job_state(job_id)
        if state in {LIB_JOB_PAUSED, LIB_JOB_CANCELLED}:
            return {"status": "paused", "bytes": 0}
        if file_row.status == LIB_FILE_DONE and file_row.parts_json:
            probe = (
                Path(file_row.source_path)
                if source is not None and file_row.source_path
                else (root / file_row.rel_path)
            )
            try:
                if not probe.exists():
                    return {"status": "skipped", "bytes": 0}
            except OSError:
                pass
        runtime = library_runtime(self.runtimes, library.account_id)
        if runtime is None or runtime.client is None or runtime.sender is None or account.paused:
            raise RetryLater("account is not connected")
        if source is not None:
            if not file_row.source_path:
                await self._fail_file(file_id, "watch source path is missing")
                return {"status": "failed", "bytes": 0}
            try:
                source_root = Path(source.path).expanduser().resolve()
                path = Path(file_row.source_path).expanduser().resolve()
            except OSError as exc:
                await self._fail_file(file_id, f"watch source path is invalid: {exc}")
                return {"status": "failed", "bytes": 0}
            if not uploader.ensure_under_root(source_root, path):
                await self._fail_file(file_id, "path escapes the watch source")
                return {"status": "failed", "bytes": 0}
        else:
            path = (root / file_row.rel_path).resolve()
            if not uploader.ensure_under_root(root, path):
                await self._fail_file(file_id, "path escapes the library root")
                return {"status": "failed", "bytes": 0}
        version_uuid = ""
        has_current = bool(
            file_row.status == LIB_FILE_DONE
            and str(file_row.version_uuid or "")
            and file_row.parts_json
        )
        try:
            stat = path.stat()
        except OSError as exc:
            if has_current:
                return {"status": "skipped", "bytes": 0}
            await self._fail_file(file_id, f"local file is gone: {exc}")
            return {"status": "failed", "bytes": 0}
        same_source = (
            file_row.status == LIB_FILE_DONE
            and int(file_row.size or 0) == int(stat.st_size)
            and int(file_row.mtime_ns or 0) == int(stat.st_mtime_ns)
            and (
                not (file_row.source_ino or file_row.source_dev)
                or (
                    int(file_row.source_ino or 0) == int(stat.st_ino)
                    and int(file_row.source_dev or 0) == int(stat.st_dev)
                )
            )
            and (
                not int(getattr(file_row, "source_ctime_ns", 0) or 0)
                or int(file_row.source_ctime_ns) == int(stat.st_ctime_ns)
            )
        )
        if same_source:
            return {"status": "skipped", "bytes": 0}
        same_version = bool(
            has_current
            and self._is_complete_file(file_row)
            and int(file_row.size or 0) == int(stat.st_size)
            and int(file_row.mtime_ns or 0) == int(stat.st_mtime_ns)
            and int(file_row.source_ino or 0) == int(stat.st_ino)
            and int(file_row.source_dev or 0) == int(stat.st_dev)
            and int(getattr(file_row, "source_ctime_ns", 0) or 0) == int(stat.st_ctime_ns)
        )
        version_uuid = (
            str(file_row.version_uuid or "")
            if same_version and str(file_row.version_uuid or "")
            else uuid.uuid4().hex
        )
        await self._touch_file_version(
            file_id,
            version_uuid,
            job_id=job_id,
            state="staging",
            size=int(stat.st_size),
            mtime_ns=int(stat.st_mtime_ns),
            source_ino=int(stat.st_ino),
            source_dev=int(stat.st_dev),
            source_ctime_ns=int(stat.st_ctime_ns),
            hash_provenance="legacy_unknown",
        )
        if not has_current:
            await self._set_file(
                file_id,
                status=LIB_FILE_HASHING,
                error="",
            )
        sha = ""
        limit = int(self.settings.library_hash_max_bytes or 0)
        reusable = (
            same_version
            and bool(file_row.sha256)
            and str(file_row.version_uuid or "") == version_uuid
            and str(file_row.hash_provenance or "") in TRUSTED_HASH_PROVENANCE
        )
        if reusable:
            sha = file_row.sha256
        elif limit <= 0 or stat.st_size <= limit:
            sha = await uploader.sha256_file(str(path))
        if sha and not await asyncio.to_thread(
            source_matches,
            path,
            int(stat.st_size),
            int(stat.st_mtime_ns),
            ino=int(stat.st_ino),
            dev=int(stat.st_dev),
            ctime_ns=int(stat.st_ctime_ns),
        ):
            await self._fail_file(file_id, "source changed while hashing", version_uuid=version_uuid)
            return {"status": "failed", "bytes": 0}
        if reusable and sha:
            provenance = str(file_row.hash_provenance or "")
        elif sha:
            provenance = "original_local_bound"
        else:
            provenance = "absent"
        token = sha or hashlib.sha256(
            f"{library.id}:{file_row.rel_path}:{stat.st_size}".encode("utf-8")
        ).hexdigest()
        version = uploader.file_version(stat.st_size, stat.st_mtime_ns)

        part_bytes = uploader.choose_part_bytes(
            int(library.part_bytes or 0),
            premium=bool(account.is_premium),
            max_upload_bytes=int(account.max_upload_bytes),
        )
        count = uploader.part_count(stat.st_size, part_bytes)
        # A whole MP4/MOV can be rendered by Telegram's video player without
        # transcoding. Split parts are byte ranges, and images must keep their
        # exact bytes, so both stay documents.
        video_meta = None
        if uploader.can_send_as_video(file_row.media_kind, count, file_row.ext):
            video_meta = await asyncio.to_thread(uploader.probe_video, str(path))
        await self._ensure_parts(
            file_id, stat.st_size, part_bytes, count, version_uuid=version_uuid
        )
        await self._touch_file_version(
            file_id,
            version_uuid,
            job_id=job_id,
            state="staging",
            sha256=sha,
            hash_provenance=provenance,
        )
        if not has_current:
            await self._set_file(
                file_id,
                status=LIB_FILE_UPLOADING,
                sha256=sha,
                hash_provenance=provenance,
                part_count=count,
                attempts=int(file_row.attempts or 0) + 1,
            )
        else:
            # Candidate upload must not change the current row's hash/size or
            # upload status while the old version remains readable.
            await self._set_file(file_id, attempts=int(file_row.attempts or 0) + 1)
        try:
            peer = await self._peer(runtime, library)
            sent_messages: dict[int, types.Message] = {}
            for idx in range(count):
                if await self._job_state(job_id) in {LIB_JOB_PAUSED, LIB_JOB_CANCELLED}:
                    return {"status": "paused", "bytes": 0}
                part = await self._part(file_id, idx, version_uuid)
                if part is None:
                    raise RuntimeError(f"part {idx} disappeared")
                if part.message_id and part.status in {LIB_PART_SENT, LIB_PART_VERIFIED}:
                    continue
                if part.status == LIB_PART_UPLOADING and not part.message_id:
                    if await self._claim_part(
                        runtime,
                        peer,
                        part,
                        token,
                        count,
                        int(library.channel_id or 0),
                        file_row=file_row,
                        file_sha256=sha,
                        file_size=int(stat.st_size),
                        version=version,
                        account_id=int(library.account_id),
                    ):
                        continue
                    if part.send_state == LIB_PART_SEND_UNKNOWN:
                        raise RetryLater("part send outcome is ambiguous; awaiting reconciliation", delay=15)
                offset = idx * part_bytes
                length = min(part_bytes, stat.st_size - offset)
                if not await asyncio.to_thread(
                    source_matches,
                    path,
                    int(stat.st_size),
                    int(stat.st_mtime_ns),
                    ino=int(stat.st_ino),
                    dev=int(stat.st_dev),
                    ctime_ns=int(stat.st_ctime_ns),
                ):
                    raise RuntimeError("source file changed during upload")
                random_id = await self._prepare_part_send(
                    part.id,
                    file_id=file_row.id,
                    idx=idx,
                    count=count,
                    offset=offset,
                    length=length,
                    version=version,
                    channel_id=int(library.channel_id or 0),
                )
                handle = None
                message = None
                claimed = False
                for attempt in range(PART_ATTEMPTS):
                    try:
                        if attempt:
                            if await self._claim_part(
                                runtime,
                                peer,
                                await self._part(file_id, idx, version_uuid),
                                token,
                                count,
                                int(library.channel_id or 0),
                                file_row=file_row,
                                file_size=int(stat.st_size),
                                version=version,
                                account_id=int(library.account_id),
                            ):
                                claimed = True
                                break
                            current = await self._part(file_id, idx, version_uuid)
                            if current is not None and current.send_state == LIB_PART_SEND_UNKNOWN:
                                raise RetryLater("part send outcome is ambiguous; awaiting reconciliation", delay=15)
                        if not await asyncio.to_thread(
                            source_matches,
                            path,
                            int(stat.st_size),
                            int(stat.st_mtime_ns),
                            ino=int(stat.st_ino),
                            dev=int(stat.st_dev),
                            ctime_ns=int(stat.st_ctime_ns),
                        ):
                            raise RuntimeError("source file changed during upload")
                        await self._mark_part_sending(part.id)
                        await self._pace()
                        part_name = uploader.part_name(file_row.name, idx, count)
                        # A single-part video needs no .part001 suffix; its own
                        # filename is what the Telegram player displays.
                        send_name = file_row.name if video_meta else part_name
                        handle = await runtime.sender.upload_library_range(
                            str(path),
                            offset,
                            length,
                            name=part_name,
                        )
                        await self._pace()
                        message = await runtime.sender.send_library_document(
                            peer,
                            handle,
                            name=send_name,
                            caption=uploader.part_caption(
                                file_row.rel_path, idx, count, length, token, version
                            ),
                            mime=uploader.video_mime(file_row.ext)
                            if video_meta
                            else "application/octet-stream",
                            playable=bool(video_meta),
                            duration=video_meta.duration if video_meta else 0,
                            width=video_meta.width if video_meta else 0,
                            height=video_meta.height if video_meta else 0,
                            random_id=random_id,
                            expected_size=length,
                        )
                        break
                    except errors.RandomIdDuplicateError as exc:
                        await self._mark_part_unknown(part.id)
                        log.warning("library part %s/%s random_id duplicate; reconciling", idx + 1, count)
                        raise RetryLater("Telegram RANDOM_ID_DUPLICATE; awaiting reconciliation", delay=15) from exc
                    except SendAckUnknownError as exc:
                        # The send may have landed, but this response did not
                        # prove it.  Keep the same durable random_id and let the
                        # claim/reconcile path decide; never mint a new id here.
                        await self._mark_part_unknown(part.id)
                        log.warning("library part %s/%s send acknowledgement unknown: %s", idx + 1, count, exc)
                        raise RetryLater("part send acknowledgement unknown; awaiting reconciliation", delay=15) from exc
                    except errors.FloodError as exc:
                        # Telegram's deadline is authoritative. Sleeping here while
                        # holding the upload slot would block every other file for up
                        # to 15 minutes; instead persist the account window and put the
                        # job back so it resumes after the server says it may.
                        wait = max(1, int(getattr(exc, "seconds", 0) or 5))
                        log.warning(
                            "library %s part %s/%s flood wait %ss; job will resume after the deadline",
                            library.id,
                            idx + 1,
                            count,
                            wait,
                        )
                        await runtime.note_flood(wait)
                        raise RetryLater(f"Telegram FloodWait {wait}s", delay=wait + 1) from exc
                    except (errors.RPCError, ConnectionError, TimeoutError, OSError) as exc:
                        # The request may have reached Telegram before the error.
                        # Record unknown so the next pass reconciles before re-sending.
                        await self._mark_part_unknown(part.id)
                        if attempt + 1 >= PART_ATTEMPTS:
                            raise
                        await asyncio.sleep(min(30, 2 ** (attempt + 1)))
                        log.info("library part retry (%s)", exc)
                if claimed:
                    continue
                if message is None:
                    raise RuntimeError(f"part {idx} was not stored")
                identity = _message_identity(message, int(length))
                if identity is None:
                    raise RuntimeError(f"part {idx} send response has no document identity")
                document_id, document_dc_id, document_size = identity
                await self._save_part(
                    part.id,
                    int(message.id),
                    LIB_PART_SENT,
                    int(library.channel_id or 0),
                    document_id=document_id,
                    document_dc_id=document_dc_id,
                    document_size=document_size,
                    remote_account_id=int(library.account_id),
                )
                await self._sync_parts(file_id, version_uuid)
                sent_messages[int(message.id)] = message
            if not await asyncio.to_thread(
                source_matches,
                path,
                int(stat.st_size),
                int(stat.st_mtime_ns),
                ino=int(stat.st_ino),
                dev=int(stat.st_dev),
                ctime_ns=int(stat.st_ctime_ns),
            ):
                raise RuntimeError("source file changed during upload")
            if sha:
                post_sha = await uploader.sha256_file(str(path))
                if post_sha != sha:
                    raise RuntimeError("source file content changed during upload")
            await self._traffic(library.id, up=int(stat.st_size))
            # The upload is complete once every part is stored.  Verification
            # is an independent evidence record and must not decide whether the
            # file is DONE, nor change attempts/watch/cleanup state.
            await self._sync_parts(file_id, version_uuid)
            # The candidate is verified before it becomes current.  A failed
            # candidate, a crash or a missing manifest leaves the previous
            # current version readable and the source retained.
            async with self.db.read() as session:
                row_after_upload = await session.get(LibraryFile, file_id)
                version_after_upload = (
                    await session.execute(
                        select(LibraryFileVersion).where(
                            LibraryFileVersion.file_id == file_id,
                            LibraryFileVersion.version_uuid == version_uuid,
                        )
                    )
                ).scalars().first()
            if row_after_upload is None or version_after_upload is None:
                raise RuntimeError("candidate version row disappeared")
            await self._verify_file(
                self._version_view(row_after_upload, version_after_upload),
                library,
                path,
                job_id,
                known_messages=sent_messages,
                version_uuid=version_uuid,
            )
            async with self.db.read() as session:
                verified_check = (
                    await session.execute(
                        select(LibraryFileCheck)
                        .where(
                            LibraryFileCheck.job_id == job_id,
                            LibraryFileCheck.file_id == file_id,
                            LibraryFileCheck.version_uuid == version_uuid,
                        )
                        .order_by(LibraryFileCheck.id.desc())
                        .limit(1)
                    )
                ).scalars().first()
            if verified_check is None or verified_check.result != LIB_CHECK_OK:
                await self._fail_file(
                    file_id, "candidate verification failed", version_uuid=version_uuid
                )
                return {"status": "failed", "bytes": 0}
            await self._touch_file_version(
                file_id, version_uuid, job_id=job_id, state="verified"
            )
            await self._set_library(library.id, last_upload_at=now())
            log.info(
                "library %s stored %s (%s, %d parts)",
                library.id,
                file_row.rel_path,
                human_bytes(stat.st_size),
                count,
            )
            return {"status": "done", "bytes": int(stat.st_size)}
        except RetryLater:
            raise
        except Exception as exc:
            log.warning("library file %s failed: %s", file_row.rel_path, exc)
            await self._fail_file(file_id, str(exc), version_uuid=version_uuid)
            return {"status": "failed", "bytes": 0}

    async def _remove_source(
        self,
        root: Path,
        rel_path: str,
        *,
        keep: Path | None = None,
        file_row: LibraryFile | None = None,
        library: Library | None = None,
    ) -> str:
        """Delete a WebDAV-uploaded source through the shared cleanup gate."""
        if file_row is None or library is None:
            return "skipped"
        if getattr(file_row, "source_deleted_at", None) is not None:
            return "already_missing"
        if str(getattr(file_row, "cleanup_state", "") or "") in TERMINAL_CLEANUP_STATES:
            return "already_missing"
        try:
            path = (root / rel_path).resolve()
        except OSError:
            return "failed"
        if not uploader.ensure_under_root(root, path):
            return "failed"
        eligible, reason, receipt = await self._cleanup_gate(
            file_row, library, path=path, source=None
        )
        if not eligible:
            await self._set_file(
                file_row.id,
                cleanup_state="retained",
                cleanup_reason=reason[:255],
                cleanup_error=f"{reason}; source kept",
            )
            return "skipped"
        version_uuid = str(receipt.get("version_uuid", "") or "")
        expected_size = int(receipt.get("source_size", 0) or 0)
        expected_mtime = int(receipt.get("source_mtime_ns", 0) or 0)
        expected_ino = int(receipt.get("source_ino", 0) or 0)
        expected_dev = int(receipt.get("source_dev", 0) or 0)
        if not await asyncio.to_thread(path.exists):
            await self._record_cleanup_receipt(
                file_row,
                library,
                receipt,
                state="external_missing",
                reason="source already missing",
            )
            return "already_missing"
        await self._record_cleanup_receipt(
            file_row, library, receipt, state="deleting", reason="cleanup gate passed"
        )
        outcome, detail = await self._delete_quarantined(
            path,
            expected_size=expected_size,
            expected_mtime=expected_mtime,
            expected_ino=expected_ino,
            expected_dev=expected_dev,
            expected_ctime_ns=int(receipt.get("source_ctime_ns", 0) or 0),
            ext=str(file_row.ext or ""),
            integrity_mode=str(getattr(self.settings, "library_watch_integrity", "off") or "off"),
            file_row=file_row,
            cleanup_receipt=receipt,
        )
        if outcome == "deleted":
            await self._record_cleanup_receipt(
                file_row,
                library,
                receipt,
                state="deleted",
                reason=detail or "source removed after gate",
            )
            await self._set_cleanup_file(
                file_row.id,
                version_uuid,
                source_deleted_at=now(),
                cleanup_error="",
                cleanup_state="cleaned",
                cleanup_reason="",
            )
            try:
                keep_dir = keep.resolve() if keep is not None else None
            except OSError:
                keep_dir = keep
            parent = path.parent
            while parent != root and parent.is_relative_to(root):
                if keep_dir is not None and parent == keep_dir:
                    break
                try:
                    await asyncio.to_thread(parent.rmdir)
                except OSError:
                    break
                parent = parent.parent
            return "deleted"
        if outcome == "external_missing":
            await self._record_cleanup_receipt(
                file_row, library, receipt, state="external_missing", reason=detail
            )
            return "already_missing"
        if outcome in {"changed", "busy", "integrity"}:
            await self._record_cleanup_receipt(
                file_row, library, receipt, state=outcome, reason=detail
            )
            await self._set_cleanup_file(
                file_row.id,
                version_uuid,
                cleanup_state="retained",
                cleanup_reason=detail[:255],
                cleanup_error=f"{detail}; refusing to delete",
            )
            return outcome
        if outcome == "quarantine_conflict":
            await self._record_cleanup_receipt(
                file_row, library, receipt, state="quarantine_conflict", reason=detail
            )
            await self._set_cleanup_file(
                file_row.id,
                version_uuid,
                cleanup_state="quarantine_conflict",
                cleanup_reason=detail[:255],
                cleanup_error=detail[:2000],
            )
            return outcome
        if outcome == "unknown":
            await self._record_cleanup_receipt(
                file_row, library, receipt, state="unknown", reason=detail
            )
            await self._set_cleanup_file(
                file_row.id,
                version_uuid,
                cleanup_state="unknown",
                cleanup_reason=detail[:255],
                cleanup_error=detail[:2000],
            )
            return outcome
        await self._record_cleanup_receipt(
            file_row, library, receipt, state="failed", reason=detail
        )
        await self._set_cleanup_file(file_row.id, version_uuid, cleanup_error=detail)
        return "failed"

    async def _ensure_parts(
        self,
        file_id: int,
        size: int,
        part_bytes: int,
        count: int,
        version_uuid: str = "",
    ) -> None:
        async with self.db.write() as session:
            file_row = await session.get(LibraryFile, file_id)
            if file_row is None:
                return
            effective = str(version_uuid or file_row.version_uuid or "")
            rows = list(
                (
                    await session.execute(
                        select(LibraryPart)
                        .where(
                            LibraryPart.file_id == file_id,
                            LibraryPart.version_uuid == effective,
                        )
                        .order_by(LibraryPart.idx)
                    )
                ).scalars().all()
            )
            if not rows and effective and effective == str(file_row.version_uuid or ""):
                rows = list(
                    (
                        await session.execute(
                            select(LibraryPart)
                            .where(
                                LibraryPart.file_id == file_id,
                                LibraryPart.version_uuid == "",
                            )
                            .order_by(LibraryPart.idx)
                        )
                    ).scalars().all()
                )
            layout_ok = len(rows) == count and all(
                row.idx == index
                and int(row.offset) == index * part_bytes
                and int(row.length) == min(part_bytes, size - index * part_bytes)
                for index, row in enumerate(rows)
            )
            if not layout_ok:
                if rows and effective == str(file_row.version_uuid or ""):
                    snapshot = _snapshot_parts(rows, file_row.superseded_parts_json)
                    if snapshot:
                        file_row.superseded_parts_json = snapshot[-10000:]
                        file_row.superseded_at = now()
                await session.execute(
                    delete(LibraryPart).where(
                        LibraryPart.file_id == file_id,
                        LibraryPart.version_uuid == effective,
                    )
                )
                if effective and effective == str(file_row.version_uuid or ""):
                    # Legacy current parts may have been stored with an empty
                    # version before migration 0015; remove them only when the
                    # current layout itself is being replaced.
                    await session.execute(
                        delete(LibraryPart).where(
                            LibraryPart.file_id == file_id,
                            LibraryPart.version_uuid == "",
                        )
                    )
                for index in range(count):
                    offset = index * part_bytes
                    session.add(
                        LibraryPart(
                            file_id=file_id,
                            idx=index,
                            version_uuid=effective,
                            offset=offset,
                            length=min(part_bytes, size - offset),
                            status=LIB_PART_PENDING,
                        )
                    )
            if effective == str(file_row.version_uuid or ""):
                file_row.part_count = count

    async def _part(
        self, file_id: int, idx: int, version_uuid: str | None = None
    ) -> LibraryPart | None:
        async with self.db.read() as session:
            row = await session.get(LibraryFile, file_id)
            effective = str(
                version_uuid
                if version_uuid is not None
                else (row.version_uuid if row is not None else "")
            )
            part = (
                await session.execute(
                    select(LibraryPart).where(
                        LibraryPart.file_id == file_id,
                        LibraryPart.idx == idx,
                        LibraryPart.version_uuid == effective,
                    )
                )
            ).scalars().first()
            if (
                part is None
                and effective
                and row is not None
                and effective == str(row.version_uuid or "")
            ):
                part = (
                    await session.execute(
                        select(LibraryPart).where(
                            LibraryPart.file_id == file_id,
                            LibraryPart.idx == idx,
                            LibraryPart.version_uuid == "",
                        )
                    )
                ).scalars().first()
            return part

    async def _prepare_part_send(
        self,
        part_id: int,
        *,
        file_id: int,
        idx: int,
        count: int,
        offset: int,
        length: int,
        version: str,
        channel_id: int,
    ) -> int:
        """Persist the send intent before any network call; return random_id."""
        fingerprint = uploader.part_fingerprint(
            file_id, idx, count, offset, length, version, channel_id
        )
        async with self.db.write() as session:
            part = await session.get(LibraryPart, part_id)
            if part is None:
                raise RuntimeError(f"part {idx} disappeared")
            # random_id is the durable deduplication key.  Once persisted it
            # must never rotate because a fingerprint formula changed or a
            # response was lost.  A real layout change deletes this part row
            # and creates a new one in _ensure_parts.
            if part.send_random_id is None:
                part.send_fingerprint = fingerprint
                part.send_random_id = uploader.part_random_id(
                    file_id, idx, count, offset, length, version, channel_id
                )
                part.send_state = LIB_PART_SEND_PREPARED
            part.status = LIB_PART_UPLOADING
            part.error = ""
            return int(part.send_random_id)

    async def _mark_part_sending(self, part_id: int) -> None:
        async with self.db.write() as session:
            part = await session.get(LibraryPart, part_id)
            if part is not None:
                part.send_state = LIB_PART_SEND_SENDING
                part.status = LIB_PART_UPLOADING

    async def _mark_part_unknown(self, part_id: int) -> None:
        async with self.db.write() as session:
            part = await session.get(LibraryPart, part_id)
            if part is not None and not part.message_id:
                part.send_state = LIB_PART_SEND_UNKNOWN
                part.status = LIB_PART_UPLOADING

    async def _save_part(
        self,
        part_id: int,
        message_id: int,
        status: str,
        channel_id: int = 0,
        *,
        document_id: int | None = None,
        document_dc_id: int | None = None,
        document_size: int | None = None,
        remote_account_id: int | None = None,
    ) -> None:
        async with self.db.write() as session:
            part = await session.get(LibraryPart, part_id)
            if part is not None:
                part.message_id = int(message_id)
                part.channel_id = int(channel_id or part.channel_id or 0)
                part.status = status
                part.send_state = LIB_PART_SEND_SENT
                part.error = ""
                if document_id is not None:
                    part.document_id = int(document_id)
                if document_dc_id is not None:
                    part.document_dc_id = int(document_dc_id)
                if document_size is not None:
                    part.document_size = int(document_size)
                if remote_account_id is not None:
                    part.remote_account_id = int(remote_account_id)

    async def _sync_parts(self, file_id: int, version_uuid: str | None = None) -> None:
        async with self.db.write() as session:
            file_row = await session.get(LibraryFile, file_id)
            if file_row is None:
                return
            effective = str(
                version_uuid
                if version_uuid is not None
                else (file_row.version_uuid or "")
            )
            parts = list(
                (
                    await session.execute(
                        select(LibraryPart)
                        .where(
                            LibraryPart.file_id == file_id,
                            LibraryPart.version_uuid == effective,
                        )
                        .order_by(LibraryPart.idx)
                    )
                ).scalars().all()
            )
            if not parts and effective and effective == str(file_row.version_uuid or ""):
                parts = list(
                    (
                        await session.execute(
                            select(LibraryPart)
                            .where(
                                LibraryPart.file_id == file_id,
                                LibraryPart.version_uuid == "",
                            )
                            .order_by(LibraryPart.idx)
                        )
                    ).scalars().all()
                )
            stored = [part for part in parts if part.message_id]
            parts_json = [
                {
                    "idx": part.idx,
                    "offset": int(part.offset),
                    "length": int(part.length),
                    "message_id": int(part.message_id),
                    "channel_id": int(part.channel_id or 0),
                    "document_id": int(getattr(part, "document_id", 0) or 0),
                    "document_size": int(getattr(part, "document_size", 0) or 0),
                    "remote_account_id": int(getattr(part, "remote_account_id", 0) or 0),
                    "status": part.status,
                }
                for part in stored
            ]
            version = (
                await session.execute(
                    select(LibraryFileVersion).where(
                        LibraryFileVersion.file_id == file_id,
                        LibraryFileVersion.version_uuid == effective,
                    )
                )
            ).scalars().first()
            if version is not None:
                version.parts_json = parts_json
            if effective == str(file_row.version_uuid or ""):
                file_row.parts_json = parts_json
                file_row.message_ids = [int(part.message_id) for part in stored]
                file_row.part_count = len(parts)

    async def _claim_part(
        self,
        runtime,
        peer,
        part: LibraryPart | None,
        token: str,
        count: int,
        channel_id: int,
        *,
        file_row: LibraryFile,
        file_size: int,
        version: str,
        account_id: int = 0,
        file_sha256: str = "",
    ) -> bool:
        """Adopt a part only when message identity is exact and unambiguous."""
        if part is None or part.message_id:
            return False
        if not part.send_random_id:
            # Pre-intent rows are only safe to adopt when a content hash proves
            # the bytes; an empty hash is a path/size placeholder, not identity.
            effective_sha = str(file_sha256 or file_row.sha256 or "")
            if not effective_sha or effective_sha != token:
                return False
        expected = uploader.part_caption(
            file_row.rel_path, part.idx, count, int(part.length), token, version
        )
        legacy = uploader.part_caption(
            file_row.rel_path, part.idx, count, int(part.length), token, None
        )
        if int(part.offset) < 0 or int(part.length) <= 0:
            return False
        expected_channel = canonical_channel_id(channel_id or 0)
        if not expected_channel:
            # A historical channel_id=0 row is unknown.  Adopting a search hit
            # without a channel proof could bind the wrong message.
            return False
        if file_size and int(part.offset) + int(part.length) > int(file_size):
            return False
        search = f"#tgcopy k={token[:16]} p={part.idx + 1}/{count}"
        limit = 20
        try:
            messages = await runtime.client.get_messages(peer, search=search, limit=limit)
        except Exception as exc:
            # A failed search proves nothing about whether the earlier send
            # landed.  Sending again here would create a duplicate; defer and
            # reconcile instead.
            raise RetryLater("Telegram part search failed; cannot prove the part was not sent") from exc
        matches: dict[int, object] = {}
        for message in messages or []:
            document = getattr(message, "document", None)
            if document is None:
                continue
            try:
                remote_size = int(getattr(document, "size", 0) or 0)
            except (TypeError, ValueError):
                continue
            if remote_size != int(part.length):
                continue
            if not message_matches_channel(message, expected_channel):
                continue
            caption = str(
                getattr(message, "caption", None)
                or getattr(message, "message", None)
                or getattr(message, "text", None)
                or ""
            )
            if caption == expected:
                pass
            elif caption == legacy and part.send_random_id is None:
                pass
            else:
                continue
            matches[int(getattr(message, "id", 0) or 0)] = message
        # messages.search does not return a reliable end-of-results marker.  A
        # full page is therefore truncated evidence even when one caption looks
        # exact; adopting or resending it could duplicate the part.  Keep the
        # durable intent unknown and reconcile under the same random_id later.
        if len(messages or []) >= limit:
            await self._mark_part_unknown(part.id)
            part.send_state = LIB_PART_SEND_UNKNOWN
            log.warning(
                "library part %s/%s search returned %d results; treating as ambiguous",
                part.idx + 1,
                count,
                len(messages or []),
            )
            return False
        if len(matches) != 1:
            if len(matches) > 1:
                # Ambiguous search results are not "not sent".
                await self._mark_part_unknown(part.id)
                part.send_state = LIB_PART_SEND_UNKNOWN
                log.warning(
                    "library part %s/%s has %d matching messages; refusing ambiguous adoption",
                    part.idx + 1,
                    count,
                    len(matches),
                )
            elif not matches and part.send_state == LIB_PART_SEND_UNKNOWN:
                # The exact search completed and found nothing.  The earlier
                # response may have been lost, but this is a retry of the same
                # persistent intent (same random_id), not a second send.  Let
                # the caller resend it; Telegram's random_id still deduplicates
                # a message that arrives late.
                async with self.db.write() as session:
                    row = await session.get(LibraryPart, part.id)
                    if row is not None and not row.message_id:
                        row.send_state = LIB_PART_SEND_PREPARED
                part.send_state = LIB_PART_SEND_PREPARED
            return False
        message_id, message = next(iter(matches.items()))
        if message_id <= 0:
            return False
        identity = _message_identity(message, int(part.length))
        if identity is not None and part.document_id:
            if int(part.document_id) != int(identity[0]):
                await self._mark_part_unknown(part.id)
                part.send_state = LIB_PART_SEND_UNKNOWN
                log.warning(
                    "library part %s/%s observed document %s differs from stored %s",
                    part.idx + 1,
                    count,
                    identity[0],
                    part.document_id,
                )
                return False
        if identity is None:
            # A match without a document id is not proof of the exact remote
            # object; keep the durable intent unknown instead of recording a
            # partial identity as if it were confirmed.
            await self._mark_part_unknown(part.id)
            part.send_state = LIB_PART_SEND_UNKNOWN
            log.warning(
                "library part %s/%s has no remote document identity; refusing adoption",
                part.idx + 1,
                count,
            )
            return False
        document_id, document_dc_id, document_size = identity
        await self._save_part(
            part.id,
            message_id,
            LIB_PART_SENT,
            channel_id,
            document_id=document_id,
            document_dc_id=document_dc_id,
            document_size=document_size,
            remote_account_id=account_id or None,
        )
        await self._sync_parts(part.file_id, part.version_uuid or None)
        log.info("library adopted part %s/%s as message %s", part.idx + 1, count, message_id)
        return True

    async def _traffic(self, library_id: int, *, down: int = 0, up: int = 0) -> None:
        if down <= 0 and up <= 0:
            return
        bucket = now().replace(minute=0, second=0, microsecond=0)
        down = max(0, int(down))
        up = max(0, int(up))
        stamp = now()
        async with self.db.write() as session:
            await session.execute(
                sqlite_insert(LibraryTraffic)
                .values(
                    library_id=library_id,
                    bucket=bucket,
                    down_bytes=down,
                    up_bytes=up,
                    created_at=stamp,
                    updated_at=stamp,
                )
                .on_conflict_do_update(
                    index_elements=["library_id", "bucket"],
                    set_={
                        "down_bytes": LibraryTraffic.down_bytes + down,
                        "up_bytes": LibraryTraffic.up_bytes + up,
                        "updated_at": stamp,
                    },
                )
            )

    async def _verify_file(
        self,
        file_row: LibraryFile,
        library: Library,
        path: Path,
        job_id: int,
        *,
        known_messages: dict[int, types.Message] | None = None,
        version_uuid: str | None = None,
    ) -> None:
        """Verify a just-uploaded part set and commit its upload-side evidence.

        Explicit verification goes through ``_inspect_file`` + a check row and
        never mutates the upload lifecycle (status, attempts, watch cleanup).
        """
        # _sync_parts() wrote the completed layout in another session; reload
        # so layout checks and the evidence row bind to the stored parts, not
        # the pre-upload snapshot.
        async with self.db.read() as session:
            fresh = await session.get(LibraryFile, file_row.id)
        if fresh is not None:
            file_row = fresh
        candidate_version = None
        if version_uuid and str(file_row.version_uuid or "") != version_uuid:
            candidate_version = await self._version_row(file_row.id, version_uuid)
            if candidate_version is None or candidate_version.state not in {"staging", "verified"}:
                raise RuntimeError("candidate version is missing or not inspectable")
            file_row = self._version_view(file_row, candidate_version)
        options = await self._job_options(job_id)
        mode = str(options.get("verify_mode") or getattr(library, "verify_mode", "") or "sample")
        try:
            if mode not in {"size", "sample", "full"}:
                raise RuntimeError(f"unsupported verification mode: {mode}")
            async with self.db.read() as session:
                source = await verification.resolve_source(session, library, file_row, self.settings)
            if source is None and mode in {"sample", "full"}:
                try:
                    st = await asyncio.to_thread(path.stat)
                    source = verification.SourceSnapshot(
                        path=path,
                        root=path.parent,
                        st_size=int(st.st_size),
                        st_mtime_ns=int(st.st_mtime_ns),
                        st_ino=int(st.st_ino),
                        st_dev=int(st.st_dev),
                        st_ctime_ns=int(st.st_ctime_ns),
                    )
                except OSError:
                    source = None
            inspected = await self._inspect_file(
                file_row, library, source, job_id, mode=mode, known_messages=known_messages
            )
            version = uploader.file_version(int(file_row.size), int(file_row.mtime_ns))
            effective_version = str(file_row.version_uuid or "")
            async with self.db.read() as session:
                parts = list(
                    (
                        await session.execute(
                            select(LibraryPart)
                            .where(
                                LibraryPart.file_id == file_row.id,
                                LibraryPart.version_uuid == effective_version,
                            )
                            .order_by(LibraryPart.idx)
                        )
                    ).scalars().all()
                )
                if (
                    not parts
                    and effective_version
                    and effective_version == str(fresh.version_uuid or "")
                ):
                    parts = list(
                        (
                            await session.execute(
                                select(LibraryPart)
                                .where(
                                    LibraryPart.file_id == file_row.id,
                                    LibraryPart.version_uuid == "",
                                )
                                .order_by(LibraryPart.idx)
                            )
                        ).scalars().all()
                    )
            digest = verification.layout_hash(
                file_row.id, version, int(library.account_id), int(library.channel_id or 0), parts
            )
            async with self.db.write() as session:
                current = await session.get(LibraryFile, file_row.id)
                current_library = await session.get(Library, file_row.library_id)
                if (
                    current is None
                    or current.deleted_at is not None
                    or current_library is None
                    or int(current_library.account_id) != int(library.account_id)
                    or int(current_library.channel_id or 0) != int(library.channel_id or 0)
                ):
                    raise RuntimeError("source file changed during verification")
                if effective_version == str(current.version_uuid or ""):
                    if uploader.file_version(int(current.size), int(current.mtime_ns)) != version:
                        raise RuntimeError("source file changed during verification")
                    current_parts = list(
                        (
                            await session.execute(
                                select(LibraryPart)
                                .where(
                                    LibraryPart.file_id == file_row.id,
                                    LibraryPart.version_uuid == effective_version,
                                )
                                .order_by(LibraryPart.idx)
                            )
                        ).scalars().all()
                    )
                    if not current_parts and effective_version:
                        current_parts = list(
                            (
                                await session.execute(
                                    select(LibraryPart)
                                    .where(
                                        LibraryPart.file_id == file_row.id,
                                        LibraryPart.version_uuid == "",
                                    )
                                    .order_by(LibraryPart.idx)
                                )
                            ).scalars().all()
                        )
                    check_view = current
                else:
                    version_row = (
                        await session.execute(
                            select(LibraryFileVersion).where(
                                LibraryFileVersion.file_id == file_row.id,
                                LibraryFileVersion.version_uuid == effective_version,
                            )
                        )
                    ).scalars().first()
                    if (
                        version_row is None
                        or version_row.state not in {"staging", "verified"}
                        or int(version_row.size or 0) != int(file_row.size or 0)
                        or int(version_row.mtime_ns or 0) != int(file_row.mtime_ns or 0)
                        or str(version_row.sha256 or "") != str(getattr(file_row, "sha256", "") or "")
                        or str(version_row.hash_provenance or "legacy_unknown")
                        != str(getattr(file_row, "hash_provenance", "legacy_unknown") or "legacy_unknown")
                    ):
                        raise RuntimeError("source file changed during verification")
                    current_parts = list(
                        (
                            await session.execute(
                                select(LibraryPart)
                                .where(
                                    LibraryPart.file_id == file_row.id,
                                    LibraryPart.version_uuid == effective_version,
                                )
                                .order_by(LibraryPart.idx)
                            )
                        ).scalars().all()
                    )
                    check_view = file_row
                verification.check_layout(check_view, current_parts, current_library)
                current_digest = verification.layout_hash(
                    current.id,
                    version,
                    int(current_library.account_id),
                    int(current_library.channel_id or 0),
                    current_parts,
                )
                if current_digest != digest:
                    raise RuntimeError("layout changed during verification")
                await session.execute(
                    update(LibraryPart)
                    .where(
                        LibraryPart.file_id == file_row.id,
                        LibraryPart.version_uuid == effective_version,
                    )
                    .values(status=LIB_PART_VERIFIED)
                )
                rank = {"": 0, "size": 1, "sample": 2, "full": 3}
                if candidate_version is None and rank.get(str(current.verify_mode or ""), 0) <= rank.get(mode, 0):
                    current.verify_mode = mode
                    current.verified_at = now()
            await self._record_upload_check(job_id, file_row, library, mode, inspected)
        except errors.FloodError as exc:
            wait = max(1, int(getattr(exc, "seconds", 0) or 5))
            runtime = library_runtime(self.runtimes, library.account_id)
            if runtime is not None:
                await runtime.note_flood(wait)
            try:
                await self._record_upload_check(
                    job_id, file_row, library, mode, InspectionResult(), error=exc
                )
            except Exception:
                log.exception("could not record verification flood for file %s", file_row.id)
        except Exception as exc:
            # Automatic post-upload verification is evidence, not part of the
            # upload lifecycle.  A failed check must not mark the file FAILED,
            # bump attempts, or change watch/cleanup state.
            log.warning("library upload verification failed for file %s: %s", file_row.id, exc)
            failure = InspectionResult(
                identity_state="mismatch"
                if isinstance(exc, DocumentIdentityMismatch)
                else ""
            )
            try:
                await self._record_upload_check(
                    job_id, file_row, library, mode, failure, error=exc
                )
            except Exception:
                log.exception("could not record verification failure for file %s", file_row.id)
        return None

    async def _job_options(self, job_id: int) -> dict:
        async with self.db.read() as session:
            job = await session.get(LibraryJob, job_id)
            return dict((job.options_json if job is not None else None) or {})

    async def _load_parts(
        self, file_id: int, version_uuid: str | None = None
    ) -> list[LibraryPart]:
        async with self.db.read() as session:
            row = await session.get(LibraryFile, file_id)
            effective = str(
                version_uuid
                if version_uuid is not None
                else (row.version_uuid if row is not None else "")
            )
            parts = list(
                (
                    await session.execute(
                        select(LibraryPart)
                        .where(
                            LibraryPart.file_id == file_id,
                            LibraryPart.version_uuid == effective,
                        )
                        .order_by(LibraryPart.idx)
                    )
                ).scalars().all()
            )
            if (
                not parts
                and effective
                and row is not None
                and effective == str(row.version_uuid or "")
            ):
                parts = list(
                    (
                        await session.execute(
                            select(LibraryPart)
                            .where(
                                LibraryPart.file_id == file_id,
                                LibraryPart.version_uuid == "",
                            )
                            .order_by(LibraryPart.idx)
                        )
                    ).scalars().all()
                )
            return parts

    @staticmethod
    def _version_view(row: LibraryFile, version: LibraryFileVersion) -> SimpleNamespace:
        """A detached view of one immutable version used by verification.

        The live ``LibraryFile`` row is the current pointer and must not be
        mutated while a candidate is being inspected or published.
        """
        return SimpleNamespace(
            id=int(row.id),
            library_id=int(row.library_id),
            rel_path=str(row.rel_path or ""),
            name=str(row.name or ""),
            ext=str(row.ext or ""),
            media_kind=str(row.media_kind or ""),
            mime=str(row.mime or ""),
            size=int(version.size or 0),
            mtime_ns=int(version.mtime_ns or 0),
            sha256=str(version.sha256 or ""),
            hash_provenance=str(version.hash_provenance or "legacy_unknown"),
            version_uuid=str(version.version_uuid or ""),
            source_ino=int(getattr(version, "source_ino", 0) or 0),
            source_dev=int(getattr(version, "source_dev", 0) or 0),
            source_ctime_ns=int(getattr(version, "source_ctime_ns", 0) or 0),
            source_path=getattr(row, "source_path", None),
            watch_source_id=getattr(row, "watch_source_id", None),
            source_deleted_at=None,
            job_id=getattr(row, "job_id", None),
            status=LIB_FILE_DONE,
            verify_mode="",
            verified_at=None,
            cleanup_state="retained",
            cleanup_reason="",
            cleanup_receipt=None,
            cleanup_checked_at=None,
            cleanup_error="",
            deleted_at=getattr(row, "deleted_at", None),
            part_count=len(version.parts_json or []),
            parts_json=list(version.parts_json or []),
            message_ids=[
                int(item.get("message_id") or 0)
                for item in (version.parts_json or [])
                if isinstance(item, dict) and item.get("message_id")
            ],
        )

    async def _version_row(
        self, file_id: int, version_uuid: str
    ) -> LibraryFileVersion | None:
        async with self.db.read() as session:
            return (
                await session.execute(
                    select(LibraryFileVersion).where(
                        LibraryFileVersion.file_id == file_id,
                        LibraryFileVersion.version_uuid == version_uuid,
                    )
                )
            ).scalars().first()

    async def _inspect_file(
        self,
        file_row: LibraryFile,
        library: Library,
        source: verification.SourceSnapshot | None,
        job_id: int,
        *,
        mode: str,
        known_messages: dict[int, types.Message] | None = None,
    ) -> InspectionResult:
        """Inspect the exact part map and, when requested, content bytes.

        No LibraryFile, LibraryPart or LibraryFileCheck row is modified here.
        The returned snapshot is committed by the caller with a CAS on the
        version/layout/account/channel that this inspection actually observed.
        """
        if mode not in {"size", "sample", "full"}:
            raise RuntimeError(f"unsupported verification mode: {mode}")
        parts = await self._load_parts(file_row.id, file_row.version_uuid)
        verification.check_layout(file_row, parts, library)
        version = uploader.file_version(int(file_row.size), int(file_row.mtime_ns))
        expected_channel = canonical_channel_id(int(library.channel_id or 0))
        if not expected_channel:
            raise RuntimeError("library channel is missing")
        runtime = library_runtime(self.runtimes, library.account_id)
        if runtime is None or getattr(runtime, "client", None) is None:
            raise RetryLater("account is not connected")
        ordered = sorted(parts, key=lambda item: int(item.idx))
        log.info("library %s verify %s (%d part(s), %s)", library.id, file_row.rel_path, len(ordered), mode)

        observed: list[int] = []
        observed_by_idx: dict[int, int] = {}
        for part in ordered:
            expected_doc = int(getattr(part, "document_id", 0) or 0)
            message = (known_messages or {}).get(int(part.message_id))
            usable = False
            if message is not None:
                known_doc = getattr(message, "document", None)
                known_id = int(getattr(known_doc, "id", 0) or 0) if known_doc is not None else 0
                usable = bool(
                    known_doc is not None
                    and int(getattr(known_doc, "size", 0) or 0) == int(part.length)
                    and message_matches_channel(message, expected_channel)
                    and (not expected_doc or known_id == expected_doc)
                )
            if not usable:
                try:
                    async with asyncio.timeout(VERIFY_TIMEOUT):
                        message = await self.streamer.messages.get(
                            runtime,
                            library,
                            int(part.message_id),
                            version=version,
                            channel_id=int(part.channel_id or expected_channel),
                            document_id=str(expected_doc or ""),
                            document_size=int(part.length),
                            force=True,
                        )
                except TimeoutError as exc:
                    raise RuntimeError(f"part {part.idx} metadata timed out") from exc
            document = getattr(message, "document", None) if message is not None else None
            remote_size = getattr(document, "size", None) if document is not None else None
            if remote_size is None or int(remote_size) != int(part.length):
                raise RuntimeError(f"part {part.idx} document size does not match")
            if not message_matches_channel(message, expected_channel):
                raise RuntimeError(f"part {part.idx} message belongs to another channel")
            remote_doc_id = int(getattr(document, "id", 0) or 0) if document is not None else 0
            if expected_doc:
                if not remote_doc_id:
                    raise DocumentIdentityMissing(f"part {part.idx} response has no document identity")
                if remote_doc_id != expected_doc:
                    raise DocumentIdentityMismatch(f"part {part.idx} document identity mismatch")
            if remote_doc_id:
                observed.append(remote_doc_id)
                observed_by_idx[int(part.idx)] = remote_doc_id
            elif mode in {"sample", "full"}:
                raise DocumentIdentityMissing(f"part {part.idx} response has no document identity")

        identity_state = _identity_state(ordered)
        if identity_state == "confirmed" and any(
            int(getattr(part, "document_id", 0) or 0) not in observed for part in ordered
        ):
            identity_state = "legacy_unknown"
        hash_source = "remote_metadata"
        bytes_checked = 0
        source_snapshot = source

        def segments() -> list[tuple[int, int]]:
            size = int(file_row.size)
            if mode == "full":
                return [(int(part.offset), int(part.length)) for part in ordered]
            points: list[tuple[int, int]] = [(0, min(SAMPLE_BYTES, size))]
            if size > SAMPLE_BYTES:
                middle = max(0, size // 2 - SAMPLE_BYTES // 2)
                points.append((middle, min(SAMPLE_BYTES, size - middle)))
            if size > 2 * SAMPLE_BYTES:
                last = max(0, size - SAMPLE_BYTES)
                points.append((last, size - last))
            return points

        stream_parts = []
        for part in ordered:
            doc_id = int(getattr(part, "document_id", 0) or 0) or observed_by_idx.get(
                int(part.idx), 0
            )
            if doc_id <= 0:
                continue
            stream_parts.append(
                {
                    "idx": int(part.idx),
                    "offset": int(part.offset),
                    "length": int(part.length),
                    "message_id": int(part.message_id),
                    "channel_id": int(part.channel_id or expected_channel),
                    "document_id": doc_id,
                    "document_size": int(part.length),
                    "remote_account_id": int(
                        getattr(part, "remote_account_id", 0)
                        or getattr(library, "account_id", 0)
                        or 0
                    ),
                }
            )
        content_sha256 = ""
        if mode == "full" and source_snapshot is None:
            trusted = str(file_row.sha256 or "").strip().lower()
            if len(trusted) != 64 or any(ch not in "0123456789abcdef" for ch in trusted):
                raise RuntimeError("trusted hash unavailable for remote full verification")
            if str(getattr(file_row, "hash_provenance", "") or "") not in TRUSTED_HASH_PROVENANCE:
                raise RuntimeError("trusted hash provenance unavailable for remote full verification")
            timeout = max(VERIFY_TIMEOUT, int(file_row.size) / VERIFY_MIN_RATE + 60)
            try:
                async with asyncio.timeout(timeout):
                    remote = await self.streamer.hash_range(
                        library, file_row, 0, int(file_row.size), force=True,
                        parts=stream_parts,
                    )
            except TimeoutError as exc:
                raise RuntimeError("remote full content hash timed out") from exc
            if remote != trusted:
                raise RuntimeError("remote content hash mismatch")
            content_sha256 = remote
            bytes_checked = int(file_row.size)
            hash_source = "trusted_hash_vs_remote"
        elif mode == "full":
            if source_snapshot is None:
                raise RuntimeError("local source unavailable for content verification")
            if not source_snapshot.matches_row(file_row):
                raise RuntimeError("local source changed during verification")
            timeout = max(VERIFY_TIMEOUT, int(file_row.size) / VERIFY_MIN_RATE + 60)
            with source_snapshot.open() as handle:
                local = await asyncio.to_thread(handle.sha256_range, 0, int(file_row.size))
                try:
                    async with asyncio.timeout(timeout):
                        remote = await self.streamer.hash_range(
                            library, file_row, 0, int(file_row.size), force=True,
                            parts=stream_parts,
                        )
                except TimeoutError as exc:
                    raise RuntimeError("remote full content hash timed out") from exc
                if local != remote:
                    raise RuntimeError("content hash mismatch over full file")
                trusted = str(file_row.sha256 or "").strip().lower()
                if (
                    str(getattr(file_row, "hash_provenance", "") or "") in TRUSTED_HASH_PROVENANCE
                    and len(trusted) == 64
                    and trusted != remote
                ):
                    raise RuntimeError("remote content hash differs from trusted original")
                handle.verify_unchanged()
            content_sha256 = remote
            bytes_checked = int(file_row.size)
            hash_source = "local_source_vs_remote"
        elif mode == "sample":
            if source_snapshot is None:
                raise RuntimeError("local source unavailable for content verification")
            if not source_snapshot.matches_row(file_row):
                raise RuntimeError("local source changed during verification")
            intervals = segments()
            with source_snapshot.open() as handle:
                for offset, length in intervals:
                    local = await asyncio.to_thread(handle.sha256_range, offset, length)
                    timeout = max(VERIFY_TIMEOUT, int(length) / VERIFY_MIN_RATE + 60)
                    try:
                        async with asyncio.timeout(timeout):
                            remote = await self.streamer.hash_range(
                                library, file_row, offset, length, force=True,
                                parts=stream_parts,
                            )
                    except TimeoutError as exc:
                        raise RuntimeError(f"remote content hash timed out at {offset}") from exc
                    if local != remote:
                        raise RuntimeError(f"content hash mismatch at offset {offset}")
                handle.verify_unchanged()
            bytes_checked = sum(end - start for start, end in _merge_intervals(intervals))
            hash_source = "local_source_vs_remote"

        # CAS pre-check: the caller will repeat this inside its evidence
        # transaction.  Doing it here keeps the returned result self-contained.
        effective_version = str(file_row.version_uuid or "")
        async with self.db.read() as session:
            current = await session.get(LibraryFile, file_row.id)
            current_library = await session.get(Library, file_row.library_id)
            current_parts = []
            if current is not None:
                current_parts = list(
                    (
                        await session.execute(
                            select(LibraryPart)
                            .where(
                                LibraryPart.file_id == file_row.id,
                                LibraryPart.version_uuid == effective_version,
                            )
                            .order_by(LibraryPart.idx)
                        )
                    ).scalars().all()
                )
                if (
                    not current_parts
                    and effective_version
                    and effective_version == str(current.version_uuid or "")
                ):
                    current_parts = list(
                        (
                            await session.execute(
                                select(LibraryPart)
                                .where(
                                    LibraryPart.file_id == file_row.id,
                                    LibraryPart.version_uuid == "",
                                )
                                .order_by(LibraryPart.idx)
                            )
                        ).scalars().all()
                    )
            candidate_version = None
            if current is not None and effective_version != str(current.version_uuid or ""):
                candidate_version = (
                    await session.execute(
                        select(LibraryFileVersion).where(
                            LibraryFileVersion.file_id == file_row.id,
                            LibraryFileVersion.version_uuid == effective_version,
                        )
                    )
                ).scalars().first()
        if current is None or current.deleted_at is not None:
            raise RuntimeError("source file changed during verification")
        if effective_version == str(current.version_uuid or ""):
            if uploader.file_version(int(current.size), int(current.mtime_ns)) != version:
                raise RuntimeError("source file changed during verification")
        else:
            if (
                candidate_version is None
                or candidate_version.state not in {"staging", "verified"}
                or int(candidate_version.size or 0) != int(file_row.size or 0)
                or int(candidate_version.mtime_ns or 0) != int(file_row.mtime_ns or 0)
                or str(candidate_version.sha256 or "") != str(getattr(file_row, "sha256", "") or "")
                or str(candidate_version.hash_provenance or "legacy_unknown")
                != str(getattr(file_row, "hash_provenance", "legacy_unknown") or "legacy_unknown")
            ):
                raise RuntimeError("source file changed during verification")
        if current_library is None or int(current_library.account_id) != int(library.account_id):
            raise RuntimeError("library binding changed during verification")
        if int(current_library.channel_id or 0) != int(expected_channel):
            raise RuntimeError("library binding changed during verification")
        current_digest = verification.layout_hash(
            current.id, version, int(current_library.account_id), int(current_library.channel_id or 0), current_parts
        )
        expected_digest = verification.layout_hash(
            file_row.id, version, int(library.account_id), int(expected_channel), parts
        )
        if current_digest != expected_digest:
            raise RuntimeError("layout changed during verification")
        return InspectionResult(
            bytes_checked=bytes_checked,
            observed_document_ids=observed,
            identity_state=identity_state,
            hash_source=hash_source,
            source=source_snapshot,
            version=version,
            layout_hash=expected_digest,
            content_sha256=content_sha256,
            hash_provenance=str(getattr(file_row, "hash_provenance", "") or "legacy_unknown"),
        )

    async def _touch_file_version(
        self,
        file_id: int,
        version_uuid: str,
        *,
        job_id: int | None = None,
        state: str = "staging",
        size: int | None = None,
        mtime_ns: int | None = None,
        source_ino: int | None = None,
        source_dev: int | None = None,
        source_ctime_ns: int | None = None,
        sha256: str | None = None,
        hash_provenance: str | None = None,
        parts_json: list | None = None,
    ) -> None:
        if not version_uuid:
            return
        async with self.db.write() as session:
            row = await session.get(LibraryFile, file_id)
            if row is None:
                return
            version = (
                await session.execute(
                    select(LibraryFileVersion).where(
                        LibraryFileVersion.file_id == file_id,
                        LibraryFileVersion.version_uuid == version_uuid,
                    )
                )
            ).scalars().first()
            if version is None:
                version = LibraryFileVersion(
                    file_id=file_id,
                    version_uuid=version_uuid,
                    job_id=int(job_id if job_id is not None else (row.job_id or 0)),
                    size=int(size if size is not None else row.size),
                    mtime_ns=int(mtime_ns if mtime_ns is not None else row.mtime_ns),
                    source_ino=int(source_ino if source_ino is not None else row.source_ino),
                    source_dev=int(source_dev if source_dev is not None else row.source_dev),
                    source_ctime_ns=int(
                        source_ctime_ns if source_ctime_ns is not None else row.source_ctime_ns
                    ),
                    state=state,
                )
                session.add(version)
            if job_id is not None and int(version.job_id or 0) == 0:
                version.job_id = int(job_id)
            if version.state in {"current", "superseded"} and (
                (state and state != version.state)
                or any(
                    value is not None
                    for value in (
                        size,
                        mtime_ns,
                        source_ino,
                        source_dev,
                        source_ctime_ns,
                        sha256,
                        hash_provenance,
                        parts_json,
                    )
                )
            ):
                raise RuntimeError(f"published version {version_uuid} is immutable")
            if size is not None:
                version.size = int(size)
            if mtime_ns is not None:
                version.mtime_ns = int(mtime_ns)
            if source_ino is not None:
                version.source_ino = int(source_ino)
            if source_dev is not None:
                version.source_dev = int(source_dev)
            if source_ctime_ns is not None:
                version.source_ctime_ns = int(source_ctime_ns)
            if sha256 is not None:
                version.sha256 = str(sha256)
            if hash_provenance is not None:
                version.hash_provenance = str(hash_provenance or "legacy_unknown")
            if parts_json is not None:
                version.parts_json = parts_json
            if state:
                version.state = state
            if state == "current":
                version.published_at = now()

    async def _publish_file_version(
        self, file_id: int, version_uuid: str, *, job_id: int | None = None
    ) -> None:
        if not version_uuid:
            return
        async with self.db.write() as session:
            row = await session.get(LibraryFile, file_id)
            if row is None:
                return
            versions = list(
                (
                    await session.execute(
                        select(LibraryFileVersion).where(LibraryFileVersion.file_id == file_id)
                    )
                ).scalars().all()
            )
            current = next((v for v in versions if v.version_uuid == version_uuid), None)
            if current is not None and job_id is not None:
                if int(current.job_id or 0) not in (0, int(job_id)):
                    raise RuntimeError(f"file version {version_uuid} belongs to another job")
                if int(current.job_id or 0) == 0:
                    current.job_id = int(job_id)
            if current is None:
                raise RuntimeError(f"file version {version_uuid} is missing")
            if job_id is not None and int(row.job_id or 0) not in (0, int(job_id)):
                raise RuntimeError(f"file {file_id} belongs to another job")
            if current.state == "superseded":
                raise RuntimeError(f"file version {version_uuid} is already superseded")
            if current.state not in {"staging", "verified", "current"}:
                raise RuntimeError(f"file version {version_uuid} is not publishable")
            if current.state == "current" and str(row.version_uuid or "") == version_uuid:
                return
            parts = list(
                (
                    await session.execute(
                        select(LibraryPart)
                        .where(
                            LibraryPart.file_id == file_id,
                            LibraryPart.version_uuid == version_uuid,
                        )
                        .order_by(LibraryPart.idx)
                    )
                ).scalars().all()
            )
            if (
                not parts
                and version_uuid
                and version_uuid == str(row.version_uuid or "")
            ):
                parts = list(
                    (
                        await session.execute(
                            select(LibraryPart)
                            .where(
                                LibraryPart.file_id == file_id,
                                LibraryPart.version_uuid == "",
                            )
                            .order_by(LibraryPart.idx)
                        )
                    ).scalars().all()
                )
            stored = [part for part in parts if part.message_id]
            if (
                not parts
                or len(stored) != len(parts)
                or sum(int(part.length or 0) for part in parts) != int(current.size or 0)
            ):
                raise RuntimeError(f"file version {version_uuid} is incomplete")
            parts_json = [
                {
                    "idx": part.idx,
                    "offset": int(part.offset),
                    "length": int(part.length),
                    "message_id": int(part.message_id),
                    "channel_id": int(part.channel_id or 0),
                    "document_id": int(getattr(part, "document_id", 0) or 0),
                    "document_size": int(getattr(part, "document_size", 0) or 0),
                    "remote_account_id": int(getattr(part, "remote_account_id", 0) or 0),
                    "status": part.status,
                }
                for part in stored
            ]
            current.parts_json = parts_json
            for version in versions:
                if version.version_uuid != version_uuid and version.state == "current":
                    version.state = "superseded"
            current.state = "current"
            current.published_at = now()
            # The live row is only a pointer.  All fields that describe the
            # bytes are switched in this one transaction; readers never observe
            # a half-published candidate.
            row.size = int(current.size)
            row.mtime_ns = int(current.mtime_ns)
            row.source_ino = int(current.source_ino)
            row.source_dev = int(current.source_dev)
            row.source_ctime_ns = int(getattr(current, "source_ctime_ns", 0) or 0)
            row.sha256 = str(current.sha256 or "")
            row.hash_provenance = str(current.hash_provenance or "legacy_unknown")
            row.version_uuid = version_uuid
            row.parts_json = parts_json
            row.message_ids = [int(part.message_id) for part in stored]
            row.part_count = len(parts)
            row.status = LIB_FILE_DONE
            row.uploaded_at = now()
            row.next_attempt_at = None
            row.error = ""
            row.verified_at = None
            row.verify_mode = ""
            row.cleanup_state = "retained"
            row.cleanup_reason = ""
            row.cleanup_receipt = None
            row.cleanup_checked_at = None
            row.cleanup_error = ""
            row.source_deleted_at = None

    async def _fail_job_check(self, job_id: int, error: BaseException) -> None:
        """Close the active check row belonging to this job, if any."""
        async with self.db.read() as session:
            row = (
                await session.execute(
                    select(LibraryFileCheck)
                    .where(LibraryFileCheck.job_id == job_id)
                    .order_by(LibraryFileCheck.id.desc())
                    .limit(1)
                )
            ).scalars().first()
        if row is not None and row.result in {LIB_CHECK_QUEUED, LIB_CHECK_RUNNING}:
            await self._finish_check(row.id, result=LIB_CHECK_FAILED, error=error)

    async def _ensure_check(
        self,
        job: LibraryJob,
        file_row: LibraryFile,
        library: Library,
        mode: str,
    ) -> LibraryFileCheck:
        parts = await self._load_parts(file_row.id, file_row.version_uuid)
        version = uploader.file_version(int(file_row.size), int(file_row.mtime_ns))
        digest = ""
        try:
            verification.check_layout(file_row, parts, library)
            digest = verification.layout_hash(
                file_row.id, version, int(library.account_id), int(library.channel_id or 0), parts
            )
        except Exception:
            digest = ""
        # A queued request carries the generation it was asked to inspect.  Keep
        # that binding even if the file changed while the job waited, so its
        # failure is shown as stale instead of becoming evidence against the
        # new version.
        options = dict((job.options_json or {}) or {})
        bound_version = str(options.get("file_version") or version)
        bound_layout = str(options.get("layout_hash") or digest)
        async with self.db.write() as session:
            # Only one queued/running evidence row per file is allowed.  If an
            # older job left one behind, close it when its job is finished;
            # refuse to run concurrently while it is still active.
            foreign = (
                await session.execute(
                    select(LibraryFileCheck)
                    .where(
                        LibraryFileCheck.file_id == file_row.id,
                        LibraryFileCheck.result.in_((LIB_CHECK_QUEUED, LIB_CHECK_RUNNING)),
                        LibraryFileCheck.job_id != job.id,
                    )
                    .order_by(LibraryFileCheck.id.desc())
                    .limit(1)
                )
            ).scalars().first()
            if foreign is not None:
                foreign_job = (
                    await session.get(LibraryJob, foreign.job_id)
                    if foreign.job_id is not None
                    else None
                )
                if foreign_job is not None and foreign_job.status in {
                    LIB_JOB_QUEUED,
                    LIB_JOB_SCANNING,
                    LIB_JOB_RUNNING,
                    LIB_JOB_PAUSED,
                }:
                    raise RetryLater("another verification is active")
                foreign.result = LIB_CHECK_FAILED
                foreign.error_category = "interrupted"
                foreign.error_message = "上一次检查任务已结束，未留下结果"
                foreign.finished_at = now()
                await session.flush()
            row = (
                await session.execute(
                    select(LibraryFileCheck)
                    .where(
                        LibraryFileCheck.job_id == job.id,
                        LibraryFileCheck.file_id == file_row.id,
                    )
                    .order_by(LibraryFileCheck.id.desc())
                    .limit(1)
                )
            ).scalars().first()
            if row is None:
                row = LibraryFileCheck(
                    file_id=file_row.id,
                    library_id=library.id,
                    job_id=job.id,
                    account_id=int(library.account_id),
                    channel_id=int(library.channel_id or 0),
                    file_version=bound_version,
                    layout_hash=bound_layout,
                    layout_version=CLEANUP_LAYOUT_VERSION,
                    version_uuid=str(file_row.version_uuid or ""),
                    content_sha256="",
                    hash_provenance=str(file_row.hash_provenance or "legacy_unknown"),
                    mode=mode,
                    result=LIB_CHECK_QUEUED,
                )
                session.add(row)
                await session.flush()
            elif row.result not in {LIB_CHECK_QUEUED, LIB_CHECK_RUNNING}:
                row = LibraryFileCheck(
                    file_id=file_row.id,
                    library_id=library.id,
                    job_id=job.id,
                    account_id=int(library.account_id),
                    channel_id=int(library.channel_id or 0),
                    file_version=bound_version,
                    layout_hash=bound_layout,
                    layout_version=CLEANUP_LAYOUT_VERSION,
                    version_uuid=str(file_row.version_uuid or ""),
                    content_sha256="",
                    hash_provenance=str(file_row.hash_provenance or "legacy_unknown"),
                    mode=mode,
                    result=LIB_CHECK_QUEUED,
                )
                session.add(row)
                await session.flush()
            elif row.mode != mode:
                row.mode = mode
            return row

    async def _finish_check(
        self,
        check_id: int,
        *,
        result: str,
        bytes_checked: int = 0,
        error: BaseException | None = None,
        identity_state: str = "",
        observed_document_ids: list[int] | None = None,
        hash_source: str = "",
        source: verification.SourceSnapshot | None = None,
        content_sha256: str = "",
        hash_provenance: str = "",
        layout_version: int = 0,
        version_uuid: str = "",
    ) -> None:
        stamp = now()
        async with self.db.write() as session:
            row = await session.get(LibraryFileCheck, check_id)
            if row is None:
                return
            row.result = result
            row.bytes_checked = int(bytes_checked or 0)
            if identity_state:
                row.identity_state = identity_state
            if observed_document_ids is not None:
                row.observed_document_ids = [int(item) for item in observed_document_ids]
            if hash_source:
                row.hash_source = hash_source
            if content_sha256:
                row.content_sha256 = content_sha256
            if hash_provenance:
                row.hash_provenance = hash_provenance
            if layout_version:
                row.layout_version = int(layout_version)
            if version_uuid:
                row.version_uuid = version_uuid
            if source is not None:
                row.source_size = int(source.st_size)
                row.source_mtime_ns = int(source.st_mtime_ns)
                row.source_ino = int(source.st_ino)
                row.source_dev = int(source.st_dev)
                row.source_ctime_ns = int(getattr(source, "st_ctime_ns", 0) or 0)
            if result == LIB_CHECK_RUNNING:
                row.started_at = row.started_at or stamp
                row.finished_at = None
                row.error_category = ""
                row.error_message = ""
            else:
                row.started_at = row.started_at or stamp
                row.finished_at = stamp
                if result == LIB_CHECK_OK:
                    row.error_category = ""
                    row.error_message = ""
                elif error is not None:
                    category = _verify_error_category(error)
                    safe = _safe_verify_error(error)
                    row.error_category = category
                    row.error_message = safe.split(":", 2)[-1][:255]

    async def _commit_check_success(
        self,
        check_id: int,
        file_row: LibraryFile,
        library: Library,
        mode: str,
        inspected: InspectionResult,
    ) -> bool:
        """Commit inspection evidence only if the exact layout is still current."""
        stamp = now()
        async with self.db.write() as session:
            row = await session.get(LibraryFileCheck, check_id)
            if row is None or row.result not in {LIB_CHECK_QUEUED, LIB_CHECK_RUNNING}:
                return False
            current = await session.get(LibraryFile, file_row.id)
            current_library = await session.get(Library, library.id)
            effective_version = str(file_row.version_uuid or "")
            current_parts = []
            version_row = None
            check_view = current
            if current is not None:
                if effective_version != str(current.version_uuid or ""):
                    version_row = (
                        await session.execute(
                            select(LibraryFileVersion).where(
                                LibraryFileVersion.file_id == file_row.id,
                                LibraryFileVersion.version_uuid == effective_version,
                            )
                        )
                    ).scalars().first()
                    check_view = file_row
                current_parts = list(
                    (
                        await session.execute(
                            select(LibraryPart)
                            .where(
                                LibraryPart.file_id == file_row.id,
                                LibraryPart.version_uuid == effective_version,
                            )
                            .order_by(LibraryPart.idx)
                        )
                    ).scalars().all()
                )
                if (
                    not current_parts
                    and effective_version
                    and effective_version == str(current.version_uuid or "")
                ):
                    current_parts = list(
                        (
                            await session.execute(
                                select(LibraryPart)
                                .where(
                                    LibraryPart.file_id == file_row.id,
                                    LibraryPart.version_uuid == "",
                                )
                                .order_by(LibraryPart.idx)
                            )
                        ).scalars().all()
                    )
            stale_error: str = ""
            if (
                current is None
                or current.deleted_at is not None
                or current_library is None
                or int(current_library.account_id) != int(library.account_id)
                or int(current_library.channel_id or 0) != int(library.channel_id or 0)
            ):
                stale_error = "source file changed during verification"
            elif effective_version == str(current.version_uuid or ""):
                if uploader.file_version(int(current.size), int(current.mtime_ns)) != inspected.version:
                    stale_error = "source file changed during verification"
            elif (
                version_row is None
                or version_row.state not in {"staging", "verified"}
                or uploader.file_version(int(version_row.size), int(version_row.mtime_ns))
                != inspected.version
                or str(version_row.sha256 or "") != str(getattr(file_row, "sha256", "") or "")
                or str(version_row.hash_provenance or "legacy_unknown")
                != str(getattr(file_row, "hash_provenance", "legacy_unknown") or "legacy_unknown")
            ):
                stale_error = "source file changed during verification"
            elif inspected.source is not None and not inspected.source.matches_row(check_view):
                stale_error = "source file changed during verification"
            else:
                try:
                    verification.check_layout(check_view, current_parts, current_library)
                    digest = verification.layout_hash(
                        current.id,
                        inspected.version,
                        int(current_library.account_id),
                        int(current_library.channel_id or 0),
                        current_parts,
                    )
                    if digest != inspected.layout_hash:
                        stale_error = "layout changed during verification"
                except Exception as exc:
                    stale_error = str(exc) or "layout changed during verification"
            if stale_error:
                row.result = LIB_CHECK_FAILED
                row.started_at = row.started_at or stamp
                row.finished_at = stamp
                row.error_category = "integrity"
                row.error_message = stale_error[:255]
                return False
            row.result = LIB_CHECK_OK
            row.started_at = row.started_at or stamp
            row.finished_at = stamp
            row.bytes_checked = int(inspected.bytes_checked or 0)
            row.identity_state = inspected.identity_state
            row.observed_document_ids = [int(item) for item in inspected.observed_document_ids]
            row.hash_source = inspected.hash_source
            row.content_sha256 = inspected.content_sha256
            row.hash_provenance = inspected.hash_provenance
            row.layout_version = CLEANUP_LAYOUT_VERSION
            row.version_uuid = effective_version
            if inspected.source is not None:
                row.source_size = int(inspected.source.st_size)
                row.source_mtime_ns = int(inspected.source.st_mtime_ns)
                row.source_ino = int(inspected.source.st_ino)
                row.source_dev = int(inspected.source.st_dev)
                row.source_ctime_ns = int(getattr(inspected.source, "st_ctime_ns", 0) or 0)
            row.error_category = ""
            row.error_message = ""
            return True

    async def _record_upload_check(
        self,
        job_id: int,
        file_row: LibraryFile,
        library: Library,
        mode: str,
        inspected: InspectionResult,
        error: BaseException | None = None,
    ) -> None:
        async with self.db.read() as session:
            job = await session.get(LibraryJob, job_id)
            if job is None:
                return
            existing = (
                await session.execute(
                    select(LibraryFileCheck)
                    .where(LibraryFileCheck.job_id == job_id, LibraryFileCheck.file_id == file_row.id)
                    .order_by(LibraryFileCheck.id.desc())
                    .limit(1)
                )
            ).scalars().first()
        if existing is None:
            check = await self._ensure_check(job, file_row, library, mode)
        else:
            check = existing
        if error is not None:
            await self._finish_check(
                check.id,
                result=LIB_CHECK_FAILED,
                error=error,
                identity_state=inspected.identity_state,
                observed_document_ids=inspected.observed_document_ids,
                hash_source=inspected.hash_source,
                content_sha256=inspected.content_sha256,
                hash_provenance=inspected.hash_provenance,
                source=inspected.source,
            )
            return
        if not await self._commit_check_success(check.id, file_row, library, mode, inspected):
            log.warning("upload check evidence became stale for file %s", file_row.id)

    async def _import_job(self, job: LibraryJob, library: Library, root: Path) -> None:
        """Rebuild DB rows from a channel's manifests or part captions."""
        options = dict(job.options_json or {})
        mode = str(options.get("mode") or "auto")
        if mode not in {"auto", "manifest", "scan"}:
            raise RuntimeError(f"unsupported import mode: {mode}")
        runtime = library_runtime(self.runtimes, library.account_id)
        if runtime is None or runtime.client is None:
            raise RetryLater("account is not connected")
        peer = await self._peer(runtime, library)
        await self._set_job(
            job.id, total=0, bytes_total=0, done=0, failed=0, skipped=0, error=""
        )

        parsed = importer.ParsedImport()
        used_scan = mode == "scan"
        if mode in {"auto", "manifest"}:
            try:
                parsed = await self._read_manifests(runtime, peer, job)
            except Exception as exc:
                if mode == "manifest":
                    raise
                log.warning("library import manifest scan failed, falling back: %s", exc)
                parsed = importer.ParsedImport()
            if not parsed.files and mode == "manifest":
                detail = parsed.errors[0] if parsed.errors else "no manifest found"
                raise RuntimeError(f"manifest import failed: {detail}")

        if not parsed.files and mode in {"auto", "scan"}:
            used_scan = True
            parsed = await self._scan_captions(runtime, peer, job)

        files = importer.merge_files(parsed.files)
        errors = list(parsed.errors)
        if not files and not errors:
            raise RuntimeError("未找到可导入的 manifest 或 #tgcopy 分片消息")
        if mode == "auto" and not used_scan and files:
            # A manifest is only written after every file in its job finished,
            # but a crashed job uploads parts without ever writing one.  Treat
            # caption parts the manifest set does not cover as an import error
            # instead of silently restoring a library with holes (AUD-004).
            errors.extend(await self._manifest_coverage(runtime, peer, job, files))

        await self._set_job(
            job.id,
            total=len(files) + len(errors),
            bytes_total=sum(file.size for file in files),
        )
        for message in errors:
            log.info("library import skipped invalid entry: %s", message)
            await self._bump(job.id, {"status": "failed", "bytes": 0})

        verify_parts = not used_scan
        for file in files:
            error = ""
            if verify_parts:
                error = await self._check_import_parts(runtime.client, peer, file, library)
            async with self.db.write() as session:
                outcome = await importer.replace_file_index(
                    session,
                    library_id=library.id,
                    job_id=job.id,
                    file=file,
                    error=error,
                    channel_id=int(library.channel_id or 0),
                )
            await self._bump(
                job.id,
                {
                    "status": outcome,
                    "bytes": file.size if outcome == "done" else 0,
                },
            )

    async def _download_manifest_bounded(
        self, client, message, declared: int, max_bytes: int
    ) -> bytes:
        """Read at most max_bytes from a manifest message, rejecting size lies."""
        if declared <= 0 or declared > max_bytes:
            raise ValueError("manifest size is outside the allowed bound")
        chunks: list[bytes] = []
        total = 0
        async for chunk in client.iter_download(
            message, request_size=64 * 1024, limit=max_bytes + 1
        ):
            if not isinstance(chunk, (bytes, bytearray)):
                raise ValueError("manifest download returned a non-bytes chunk")
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("manifest exceeded the byte limit while reading")
            chunks.append(bytes(chunk))
        if total != declared:
            raise ValueError(f"manifest size mismatch: declared {declared}, read {total}")
        return b"".join(chunks)

    async def _read_manifests(self, runtime, peer, job: LibraryJob) -> importer.ParsedImport:
        """Download every manifest message; the newest record for a path wins."""
        limit = max(1, int(self.settings.library_import_max_manifests or 1))
        max_bytes = max(1, int(self.settings.library_import_manifest_max_bytes or 1))
        files: list[importer.ImportFile] = []
        errors: list[str] = []
        found = 0
        async for message in runtime.client.iter_messages(
            peer, search="tgcopy manifest", limit=limit
        ):
            document = getattr(message, "document", None)
            if document is None:
                continue
            found += 1
            declared = int(getattr(document, "size", 0) or 0)
            if declared <= 0 or declared > max_bytes:
                errors.append(f"manifest message {message.id}: too large or missing size")
                continue
            try:
                payload = await self._download_manifest_bounded(
                    runtime.client, message, declared, max_bytes
                )
                parsed = importer.parse_manifest(
                    bytes(payload),
                    source_id=int(message.id),
                    max_files=max(1, int(self.settings.library_import_max_messages or 1)),
                )
            except Exception as exc:
                errors.append(f"manifest message {message.id}: {exc}")
                continue
            files.extend(parsed.files)
            errors.extend(parsed.errors)
        if not found:
            return importer.ParsedImport(errors=["no manifest messages found"])
        return importer.ParsedImport(files=files, errors=errors)

    async def _scan_captions(
        self, runtime, peer, job: LibraryJob, limit: int | None = None
    ) -> importer.ParsedImport:
        """Fallback for channels that predate manifests but have #tgcopy captions."""
        limit = max(1, int(limit or self.settings.library_import_max_messages or 1))
        collector = importer.CaptionCollector(max_files=limit)
        async for message in runtime.client.iter_messages(peer, limit=limit):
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

    async def _manifest_coverage(
        self, runtime, peer, job: LibraryJob, files: list[importer.ImportFile]
    ) -> list[str]:
        """Report caption parts the manifest set does not cover (AUD-004)."""
        if not bool(getattr(self.settings, "library_import_coverage", True)):
            return []
        known = {file.rel_path for file in files}
        window = max(1, int(getattr(self.settings, "library_import_coverage_messages", 5000) or 5000))
        try:
            scanned = await self._scan_captions(runtime, peer, job, limit=window)
        except Exception as exc:  # coverage is diagnostic, never fatal by itself
            log.warning("library import coverage scan failed: %s", exc)
            return [f"coverage check failed: {exc}"]
        uncovered = sorted(
            {file.rel_path for file in importer.merge_files(scanned.files)} - known
        )
        if not uncovered:
            return []
        sample = ", ".join(uncovered[:5])
        return [
            f"{len(uncovered)} file(s) have channel parts but no manifest entry "
            f"({sample}); they would be missing from the restored index"
        ]

    async def _check_import_parts(
        self, client, peer, file: importer.ImportFile, library: Library | None = None
    ) -> str:
        """Verify every referenced document, channel and account before import."""
        ids = [part.message_id for part in file.parts]
        found: dict[int, object] = {}
        for start in range(0, len(ids), 100):
            chunk = ids[start : start + 100]
            messages = await client.get_messages(peer, ids=chunk)
            if messages is None:
                continue
            if not isinstance(messages, (list, tuple)):
                messages = [messages]
            for message in messages:
                if message is not None:
                    found[int(getattr(message, "id", 0) or 0)] = message
        expected_channel = (
            canonical_channel_id(int(getattr(library, "channel_id", 0) or 0))
            if library is not None
            else 0
        )
        for part in file.parts:
            message = found.get(part.message_id)
            document = getattr(message, "document", None) if message is not None else None
            if document is None:
                return f"missing part message {part.message_id}"
            if expected_channel and not message_matches_channel(message, expected_channel):
                return f"part {part.idx} belongs to another channel"
            if int(getattr(document, "size", 0) or 0) != part.length:
                return f"part {part.idx} has the wrong document size"
            remote_document_id = int(getattr(document, "id", 0) or 0)
            if part.document_id is not None and remote_document_id != int(part.document_id):
                return f"part {part.idx} document identity mismatch"
            remote_dc_id = int(getattr(document, "dc_id", 0) or 0)
            if part.document_dc_id is not None and remote_dc_id and remote_dc_id != int(part.document_dc_id):
                return f"part {part.idx} document DC mismatch"
            if (
                part.remote_account_id is not None
                and library is not None
                and int(part.remote_account_id) != int(library.account_id)
            ):
                return f"part {part.idx} belongs to another account"
            caption = str(getattr(message, "caption", "") or "")
            if caption and not uploader.caption_identity_matches(
                caption,
                file.rel_path,
                part.idx,
                len(file.parts),
                part.length,
                file.sha256,
            ):
                return f"part {part.idx} caption does not match the manifest"
        return ""

    async def _reindex_job(self, job: LibraryJob, library: Library, root: Path) -> None:
        paths = [str(item) for item in (job.paths_json or [])]
        items = await asyncio.to_thread(
            lambda: list(
                scanner.iter_media(root, paths, max_files=max(1, self.settings.library_max_scan_files))
            )
        )
        await self._set_job(job.id, total=len(items), bytes_total=sum(item.size for item in items))
        ids = await self._upsert_files(job.id, library.id, items)
        for file_id in ids:
            async with self.db.read() as session:
                row = await session.get(LibraryFile, file_id)
            if row is None:
                continue
            await self._bump(job.id, {"status": "skipped" if row.status == LIB_FILE_DONE else "done", "bytes": 0})

    async def _verify_job(self, job: LibraryJob, library: Library, root: Path) -> None:
        options = (job.options_json or {}) or {}
        requested_file_id = int(options.get("file_id") or 0)
        paths = [str(item) for item in (job.paths_json or [])]
        async with self.db.read() as session:
            statement = select(LibraryFile).where(
                LibraryFile.library_id == library.id,
                LibraryFile.deleted_at.is_(None),
            )
            if requested_file_id:
                # A queued check is bound to the exact row it was created for;
                # a later row at the same relative path is a different file.
                statement = statement.where(LibraryFile.id == requested_file_id)
            elif paths:
                statement = statement.where(LibraryFile.rel_path.in_(paths))
            rows = list((await session.execute(statement)).scalars().all())
        if requested_file_id and not rows:
            await self._fail_job_check(
                job.id, RuntimeError("binding changed: target file is gone or replaced")
            )
            await self._set_job(
                job.id,
                total=0,
                status="failed",
                error=_safe_verify_error(RuntimeError("binding changed")),
            )
            return
        await self._set_job(job.id, total=len(rows))
        default_mode = str(options.get("verify_mode") or library.verify_mode or "size")
        for row in rows:
            mode = default_mode if default_mode in {"size", "sample", "full"} else "size"
            check = await self._ensure_check(job, row, library, mode)
            async with self.db.read() as session:
                source = await verification.resolve_source(
                    session, library, row, self.settings, root_override=root
                )
                current_parts = await self._load_parts(row.id, row.version_uuid)
            version = uploader.file_version(int(row.size), int(row.mtime_ns))
            expected_version = str(options.get("file_version") or "")
            expected_layout = str(options.get("layout_hash") or "")
            stale = bool(
                (expected_version and expected_version != version)
                or (
                    expected_layout
                    and (
                        verification.layout_hash(
                            row.id, version, int(library.account_id),
                            int(library.channel_id or 0), current_parts
                        )
                        != expected_layout
                    )
                )
            )
            try:
                await self._finish_check(check.id, result=LIB_CHECK_RUNNING)
                if stale:
                    raise RuntimeError("source file changed during verification")
                if mode == "sample" and source is None:
                    raise RuntimeError("local source unavailable for content verification")
                if mode == "full" and source is None and not _trusted_file_hash(row):
                    raw = str(row.sha256 or "").strip().lower()
                    if len(raw) == 64 and all(ch in "0123456789abcdef" for ch in raw):
                        raise RuntimeError(
                            "trusted hash provenance unavailable for remote full verification"
                        )
                    raise RuntimeError("local source unavailable for content verification")
                # Metadata checks use fresh Telegram replies.  Content checks
                # call hash_range -> read_exact, which bypasses the chunk cache
                # and forces a fresh message; no stale cache can become evidence.
                inspected = await self._inspect_file(
                    row, library, source, job.id, mode=mode
                )
                if not await self._commit_check_success(check.id, row, library, mode, inspected):
                    await self._bump(job.id, {"status": "failed", "bytes": 0})
                else:
                    await self._bump(job.id, {"status": "done", "bytes": 0})
            except errors.FloodError as exc:
                wait = max(1, int(getattr(exc, "seconds", 0) or 5))
                await self._finish_check(check.id, result=LIB_CHECK_FAILED, error=exc)
                await self._bump(job.id, {"status": "failed", "bytes": 0})
                runtime = library_runtime(self.runtimes, library.account_id)
                if runtime is not None:
                    await runtime.note_flood(wait)
                raise RetryLater(
                    f"Telegram FloodWait {wait}s", delay=wait + 1
                ) from exc
            except Exception as exc:
                # Verification is evidence only.  It must not call _fail_file:
                # an upload that is done stays done, a pending upload stays
                # pending, and watch cleanup/manifest state are untouched.
                identity_state = (
                    "mismatch" if isinstance(exc, DocumentIdentityMismatch) else ""
                )
                await self._finish_check(
                    check.id, result=LIB_CHECK_FAILED, error=exc, identity_state=identity_state
                )
                await self._bump(job.id, {"status": "failed", "bytes": 0})

    async def _cleanup_job(self, job: LibraryJob, library: Library) -> None:
        # Removing a row never deletes the Telegram messages: the channel is the
        # last-resort recovery path, and an accidental cleanup must be reversible.
        await self._set_job(job.id, done=0, failed=0, skipped=0)

    async def _manifest_generation(
        self,
        job_id: int,
        generation: int,
        *,
        manifest_uuid: str = "",
        payload: str = "",
        sha256: str = "",
        size: int = 0,
        source_hash: str = "",
        created_at=None,
        random_id: int = 0,
        state: str = "",
        message_id: int | None = None,
        document_id: int | None = None,
        peer_id: int = 0,
        document_dc_id: int = 0,
        document_size: int = 0,
        error: str = "",
    ) -> LibraryManifestGeneration:
        """Append-only manifest generation ledger; never rewrite an old intent."""
        async with self.db.write() as session:
            row = (
                await session.execute(
                    select(LibraryManifestGeneration).where(
                        LibraryManifestGeneration.job_id == job_id,
                        LibraryManifestGeneration.generation == int(generation),
                    )
                )
            ).scalars().first()
            if row is None:
                row = LibraryManifestGeneration(
                    job_id=job_id,
                    generation=int(generation),
                    uuid=manifest_uuid,
                    payload=payload,
                    sha256=sha256,
                    size=int(size),
                    source_hash=source_hash,
                    manifest_created_at=created_at,
                    random_id=int(random_id),
                    state=state or "pending",
                    message_id=message_id,
                    document_id=document_id,
                    peer_id=int(peer_id or 0),
                    document_dc_id=int(document_dc_id or 0),
                    document_size=int(document_size or 0),
                    error=error,
                )
                session.add(row)
                await session.flush()
                session.add(
                    LibraryManifestEvent(
                        job_id=job_id,
                        generation=int(generation),
                        state=row.state,
                        uuid=str(row.uuid or ""),
                        random_id=row.random_id,
                        message_id=row.message_id,
                        document_id=row.document_id,
                        peer_id=int(row.peer_id or 0),
                        document_dc_id=int(row.document_dc_id or 0),
                        document_size=int(row.document_size or 0),
                        sha256=str(row.sha256 or ""),
                        size=int(row.size or 0),
                        source_hash=str(row.source_hash or ""),
                        error=str(row.error or ""),
                    )
                )
                return row
            # An existing generation is immutable.  Refuse a different byte
            # stream under the same generation instead of overwriting history.
            if (
                (manifest_uuid and str(row.uuid or "") != manifest_uuid)
                or (payload and str(row.payload or "") != payload)
                or (sha256 and str(row.sha256 or "") != sha256)
                or (source_hash and str(row.source_hash or "") != source_hash)
                or (random_id and int(row.random_id or 0) != int(random_id))
                or (peer_id and int(row.peer_id or 0) not in (0, int(peer_id)))
                or (document_dc_id and int(row.document_dc_id or 0) not in (0, int(document_dc_id)))
                or (document_size and int(row.document_size or 0) not in (0, int(document_size)))
            ):
                raise RuntimeError(f"manifest generation {generation} is immutable")
            old_state = str(row.state or "")
            old_message = row.message_id
            old_document = row.document_id
            old_peer = int(row.peer_id or 0)
            old_dc = int(row.document_dc_id or 0)
            old_doc_size = int(row.document_size or 0)
            old_error = str(row.error or "")
            if state:
                row.state = state
            if message_id is not None:
                row.message_id = int(message_id)
            if document_id is not None:
                row.document_id = int(document_id)
            if peer_id and not int(row.peer_id or 0):
                row.peer_id = int(peer_id)
            if document_dc_id and not int(row.document_dc_id or 0):
                row.document_dc_id = int(document_dc_id)
            if document_size and not int(row.document_size or 0):
                row.document_size = int(document_size)
            if error:
                row.error = error[:2000]
            changed = (
                str(row.state or "") != old_state
                or row.message_id != old_message
                or row.document_id != old_document
                or int(row.peer_id or 0) != old_peer
                or int(row.document_dc_id or 0) != old_dc
                or int(row.document_size or 0) != old_doc_size
                or str(row.error or "") != old_error
            )
            if changed:
                session.add(
                    LibraryManifestEvent(
                        job_id=job_id,
                        generation=int(generation),
                        state=str(row.state or ""),
                        uuid=str(row.uuid or ""),
                        random_id=row.random_id,
                        message_id=row.message_id,
                        document_id=row.document_id,
                        peer_id=int(row.peer_id or 0),
                        document_dc_id=int(row.document_dc_id or 0),
                        document_size=int(row.document_size or 0),
                        sha256=str(row.sha256 or ""),
                        size=int(row.size or 0),
                        source_hash=str(row.source_hash or ""),
                        error=str(row.error or ""),
                    )
                )
            return row

    async def _publish_job_candidates(self, job_id: int) -> None:
        """Promote verified candidates only after their manifest was sent."""
        async with self.db.read() as session:
            versions = list(
                (
                    await session.execute(
                        select(LibraryFileVersion)
                        .join(LibraryFile, LibraryFile.id == LibraryFileVersion.file_id)
                        .where(
                            LibraryFileVersion.job_id == job_id,
                            LibraryFileVersion.state == "verified",
                            LibraryFile.job_id == job_id,
                            LibraryFile.deleted_at.is_(None),
                        )
                        .order_by(LibraryFileVersion.id)
                    )
                ).scalars().all()
            )
        for version in versions:
            await self._publish_file_version(
                int(version.file_id), str(version.version_uuid), job_id=job_id
            )

    async def _write_manifest(self, job_id: int, library_id: int, root: Path) -> bool:
        """Publish one immutable manifest generation, reusing its exact bytes."""
        async with self.db.read() as session:
            job = await session.get(LibraryJob, job_id)
            library = await session.get(Library, library_id)
            if library is None or job is None:
                return False
            if job.manifest_message_id:
                # The message id is the proof of publication. A retry after a
                # crash must not post a second manifest for the same job.
                published_id = int(job.manifest_message_id)
                await self._set_job(job_id, manifest_state="sent", error="")
                await self._manifest_generation(
                    job_id,
                    int(job.manifest_generation or 1),
                    manifest_uuid=str(job.manifest_uuid or ""),
                    payload=str(job.manifest_payload or ""),
                    sha256=str(job.manifest_sha256 or ""),
                    size=int(job.manifest_size or 0),
                    source_hash=str(job.manifest_source_hash or ""),
                    created_at=job.manifest_created_at,
                    random_id=int(job.manifest_random_id or 0),
                    state="sent",
                    message_id=published_id,
                    document_id=int(
                        (job.options_json or {}).get("manifest_document_id") or 0
                    )
                    or None,
                    peer_id=int((job.options_json or {}).get("manifest_peer_id") or 0),
                    document_dc_id=int(
                        (job.options_json or {}).get("manifest_document_dc_id") or 0
                    ),
                    document_size=int(
                        (job.options_json or {}).get("manifest_document_size") or 0
                    ),
                )
                try:
                    await self._publish_job_candidates(job_id)
                except Exception as exc:  # pragma: no cover - defensive
                    log.error("manifest %s already sent but publish failed: %s", job_id, exc)
                    await self._set_job(
                        job_id, error=f"candidate publish pending: {exc}"[:2000]
                    )
                    return False
                return bool(published_id)
            rows = list(
                (
                    await session.execute(
                        select(LibraryFile)
                        .where(
                            LibraryFile.job_id == job_id,
                            LibraryFile.deleted_at.is_(None),
                        )
                        .order_by(LibraryFile.rel_path)
                    )
                ).scalars().all()
            )
            versions = list(
                (
                    await session.execute(
                        select(LibraryFileVersion)
                        .where(
                            LibraryFileVersion.file_id.in_([row.id for row in rows]),
                            LibraryFileVersion.job_id == job_id,
                        )
                        .order_by(LibraryFileVersion.id)
                    )
                ).scalars().all()
            ) if rows else []
            parts = list(
                (
                    await session.execute(
                        select(LibraryPart)
                        .where(LibraryPart.file_id.in_([row.id for row in rows]))
                        .order_by(LibraryPart.file_id, LibraryPart.idx)
                    )
                ).scalars().all()
            ) if rows else []
            versions_by_file: dict[int, list[LibraryFileVersion]] = {}
            for version in versions:
                versions_by_file.setdefault(int(version.file_id), []).append(version)
            manifest_rows: list[LibraryFile | SimpleNamespace] = []
            for row in rows:
                candidates = versions_by_file.get(int(row.id), [])
                verified = [item for item in candidates if item.state == "verified"]
                if verified:
                    manifest_rows.append(self._version_view(row, verified[-1]))
                elif candidates:
                    # A failed or still-staging candidate must never fall back
                    # to publishing the previous current version in this job.
                    continue
                elif row.status == LIB_FILE_DONE:
                    manifest_rows.append(row)
            rows = manifest_rows
            existing_payload = str(job.manifest_payload or "")
            existing_digest = str(job.manifest_sha256 or "")
            existing_source = str(job.manifest_source_hash or "")
            generation = int(job.manifest_generation or 0)
            old_generation = generation
            old_uuid = str(job.manifest_uuid or "")
            old_caption = str(job.manifest_caption or "")
            old_random_id = job.manifest_random_id
            old_created_at = job.manifest_created_at
            old_options = dict(job.options_json or {})
            old_state = str(job.manifest_state or "")
            old_message_id = job.manifest_message_id
        source_files = _manifest_files_projection(rows, parts)
        source_hash = _manifest_source_hash(library, rows, parts)
        legacy_source_hash = _manifest_source_hash_legacy(library, rows, parts)
        existing_matches = bool(
            existing_payload
            and existing_digest
            and existing_source in {source_hash, legacy_source_hash}
        )
        needs_reconcile = (
            old_state in {"unknown", "pending", "sending"} and existing_matches
        )
        if existing_matches:
            text = existing_payload
            digest = existing_digest
            size = len(text.encode("utf-8"))
            created_at = old_created_at
            manifest_uuid = old_uuid
            caption = old_caption
            random_id = int(old_random_id or 0)
            if not random_id:
                digest_seed = hashlib.sha256(
                    f"tgcopy-manifest:{library_id}:{job_id}:{manifest_uuid}".encode()
                ).digest()
                random_id = int.from_bytes(digest_seed[:8], "big", signed=True)
                if random_id == 0:
                    random_id = 1
            generation = generation or 1
        else:
            generation = max(1, generation + 1)
            manifest_uuid = uuid.uuid4().hex
            created_at = now()
            caption = f"tgcopy manifest {library.name} job {job_id} {manifest_uuid[:12]}"
            digest_seed = hashlib.sha256(
                f"tgcopy-manifest:{library_id}:{job_id}:{manifest_uuid}".encode()
            ).digest()
            random_id = int.from_bytes(digest_seed[:8], "big", signed=True)
            if random_id == 0:
                random_id = 1
            payload = {
                "format": "tgcopy-library-manifest/1",
                "library_id": library_id,
                "library_name": getattr(library, "name", ""),
                "job_id": job_id,
                "manifest_uuid": manifest_uuid,
                "generation": generation,
                "created_at": utc_iso(created_at),
                # Deliberately no host path: the manifest is an index, not a
                # leak of the server's filesystem layout.
                "files": source_files,
            }
            text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            size = len(text.encode("utf-8"))
        if not existing_matches and existing_payload and existing_digest and old_generation:
            # Keep the previous unknown/failed generation addressable even
            # though the job row now points at the newly staged generation.
            await self._manifest_generation(
                job_id,
                old_generation,
                manifest_uuid=old_uuid,
                payload=existing_payload,
                sha256=existing_digest,
                size=len(existing_payload.encode("utf-8")),
                source_hash=existing_source,
                created_at=old_created_at,
                random_id=int(old_random_id or 0),
                state=old_state or "unknown",
                message_id=old_message_id,
                document_id=int(old_options.get("manifest_document_id") or 0) or None,
                peer_id=int(old_options.get("manifest_peer_id") or 0),
                document_dc_id=int(old_options.get("manifest_document_dc_id") or 0),
                document_size=int(old_options.get("manifest_document_size") or 0),
            )
        path = self.settings.library_manifest_dir / f"tgcopy-manifest-{library_id}-{job_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{manifest_uuid[:8]}.tmp")
        await asyncio.to_thread(tmp.write_text, text, encoding="utf-8")
        await asyncio.to_thread(os.replace, tmp, path)
        await self._set_job(
            job_id,
            manifest_payload=text,
            manifest_sha256=digest,
            manifest_size=int(size),
            manifest_created_at=created_at,
            manifest_random_id=int(random_id),
            manifest_generation=int(generation),
            manifest_source_hash=existing_source if existing_matches else source_hash,
            manifest_uuid=manifest_uuid,
            manifest_caption=caption,
            manifest_state="pending",
            manifest_attempts=LibraryJob.manifest_attempts + 1,
            options_json={**old_options, "manifest_random_id": int(random_id)},
            error="",
        )
        await self._manifest_generation(
            job_id,
            generation,
            manifest_uuid=manifest_uuid,
            payload=text,
            sha256=digest,
            size=int(size),
            source_hash=existing_source if existing_matches else source_hash,
            created_at=created_at,
            random_id=int(random_id),
            state="pending",
        )
        runtime = library_runtime(self.runtimes, int(getattr(library, "account_id", 0)))
        if runtime is None or runtime.sender is None:
            message = "manifest was written but no account is online to send it"
            log.warning("manifest %s: %s", path, message)
            await self._set_job(job_id, manifest_state="failed", error=message)
            await self._manifest_generation(
                job_id, generation, state="failed", error=message
            )
            return False
        try:
            peer = await self._peer(runtime, library)
            if needs_reconcile:
                try:
                    if await self._reconcile_manifest(runtime, peer, library, job_id):
                        try:
                            await self._publish_job_candidates(job_id)
                        except Exception as exc:  # pragma: no cover - defensive
                            log.error(
                                "manifest %s reconciled but publish failed: %s", job_id, exc
                            )
                            await self._set_job(
                                job_id,
                                error=f"candidate publish pending: {exc}"[:2000],
                            )
                            return False
                        return True
                except RetryLater as exc:
                    await self._set_job(
                        job_id,
                        manifest_state="unknown",
                        error=f"manifest outcome remains unknown: {exc}"[:2000],
                    )
                    await self._manifest_generation(
                        job_id,
                        generation,
                        state="unknown",
                        error=f"manifest outcome remains unknown: {exc}",
                    )
                    raise
            await self._set_job(job_id, manifest_state="sending", error="")
            await self._manifest_generation(job_id, generation, state="sending")
            timeout = float(getattr(self.settings, "library_manifest_send_timeout", 120.0) or 0)
            send = runtime.sender.send_library_document(
                peer,
                str(path),
                name=path.name,
                caption=caption,
                mime="application/json",
                random_id=int(random_id),
                expected_size=int(size),
            )
            message = await (asyncio.wait_for(send, timeout) if timeout > 0 else send)
            if int(getattr(message, "id", 0) or 0) <= 0:
                raise SendAckUnknownError("manifest response has no message id")
            document = getattr(message, "document", None)
            document_id = int(getattr(document, "id", 0) or 0)
            document_dc_id = int(getattr(document, "dc_id", 0) or 0)
            document_size = int(getattr(document, "size", 0) or 0)
            peer_id = canonical_channel_id(int(library.channel_id or 0))
            await self._set_job(
                job_id,
                manifest_message_id=int(message.id),
                manifest_state="sent",
                error="",
                options_json={
                    **old_options,
                    "manifest_random_id": int(random_id),
                    "manifest_document_id": document_id,
                    "manifest_peer_id": peer_id,
                    "manifest_document_dc_id": document_dc_id,
                    "manifest_document_size": document_size,
                },
            )
            await self._manifest_generation(
                job_id,
                generation,
                state="sent",
                message_id=int(message.id),
                document_id=document_id,
                peer_id=peer_id,
                document_dc_id=document_dc_id,
                document_size=document_size,
            )
            try:
                await self._publish_job_candidates(job_id)
            except Exception as exc:  # pragma: no cover - defensive
                log.error("manifest %s sent but candidate publish failed: %s", job_id, exc)
                await self._set_job(
                    job_id, error=f"candidate publish pending: {exc}"[:2000]
                )
                return False
            return True
        except errors.FloodError as exc:
            wait = max(1, int(getattr(exc, "seconds", 0) or 5))
            log.warning("manifest %s flood wait %ss; retry after the server deadline", path, wait)
            await runtime.note_flood(wait)
            await self._set_job(
                job_id,
                manifest_state="pending",
                error=f"Telegram FloodWait {wait}s; manifest intent is preserved",
            )
            await self._manifest_generation(
                job_id, generation, state="pending", error=f"Telegram FloodWait {wait}s"
            )
            raise RetryLater(f"Telegram FloodWait {wait}s", delay=wait + 1) from exc
        except RetryLater as exc:
            # Reconciliation already persisted manifest_state="unknown".
            # A retry must keep that state instead of turning it into a
            # terminal "failed" manifest and minting a new generation later.
            await self._manifest_generation(
                job_id, generation, state="unknown", error=str(exc)
            )
            raise
        except TimeoutError:
            log.error("manifest %s send timed out; retry will reuse random_id", path)
            await self._set_job(
                job_id,
                manifest_state="unknown",
                error="manifest send timed out; retry will reuse the same random_id",
            )
            await self._manifest_generation(
                job_id,
                generation,
                state="unknown",
                error="manifest send timed out; retry will reuse the same random_id",
            )
            return False
        except (SendAckUnknownError, errors.RandomIdDuplicateError) as exc:
            log.warning("manifest %s send acknowledgement unknown: %s", path, exc)
            await self._set_job(
                job_id,
                manifest_state="unknown",
                error="manifest send acknowledgement unknown; retry reuses the same random_id",
            )
            await self._manifest_generation(
                job_id,
                generation,
                state="unknown",
                error="manifest send acknowledgement unknown; retry reuses the same random_id",
            )
            return False
        except Exception as exc:
            log.error("manifest %s was written but not sent: %s", path, exc)
            await self._set_job(
                job_id,
                manifest_state="failed",
                error=f"manifest was not sent: {exc}"[:2000],
            )
            await self._manifest_generation(
                job_id,
                generation,
                state="failed",
                error=f"manifest was not sent: {exc}",
            )
            return False

    async def _reconcile_manifest(
        self, runtime, peer, library: Library, job_id: int
    ) -> bool:
        """Adopt one unambiguous manifest message with the exact durable bytes.

        Telegram search is not exhaustive: a full page, multiple candidates,
        a transport failure or a payload mismatch leaves the outcome unknown.
        The caller must not mint a new random_id in that state.
        """
        async with self.db.read() as session:
            job = await session.get(LibraryJob, job_id)
            if job is None:
                return False
            payload = str(job.manifest_payload or "")
            digest = str(job.manifest_sha256 or "")
            size = int(job.manifest_size or 0)
            caption = str(job.manifest_caption or "")
            manifest_uuid = str(job.manifest_uuid or "")
            generation = int(job.manifest_generation or 0)
            random_id = int(job.manifest_random_id or 0)
            old_options = dict(job.options_json or {})
        if not (payload and digest and size > 0 and caption and manifest_uuid and generation):
            return False
        expected_channel = canonical_channel_id(int(library.channel_id or 0))
        if not expected_channel:
            raise RetryLater("library channel is missing")
        limit = 20
        try:
            messages = await runtime.client.get_messages(peer, search=caption, limit=limit)
        except errors.FloodError:
            raise
        except Exception as exc:
            raise RetryLater("manifest search failed; outcome remains unknown") from exc
        if len(messages or []) >= limit:
            raise RetryLater("manifest search returned a full page; outcome remains unknown")
        matches = []
        for message in messages or []:
            document = getattr(message, "document", None)
            if document is None:
                continue
            if int(getattr(document, "size", 0) or 0) != size:
                continue
            if not message_matches_channel(message, expected_channel):
                continue
            text = str(
                getattr(message, "caption", None)
                or getattr(message, "message", None)
                or getattr(message, "text", None)
                or ""
            )
            if text != caption:
                continue
            if int(getattr(message, "id", 0) or 0) <= 0:
                continue
            matches.append(message)
        if len(matches) > 1:
            raise RetryLater("manifest search found multiple matches; outcome remains unknown")
        if not matches:
            return False
        message = matches[0]
        max_bytes = max(
            1,
            int(getattr(self.settings, "library_import_manifest_max_bytes", 0) or size),
        )
        if size > max_bytes:
            raise RetryLater("manifest is larger than the reconciliation bound")
        try:
            remote_payload = await self._download_manifest_bounded(
                runtime.client, message, size, max_bytes
            )
        except errors.FloodError:
            raise
        except Exception as exc:
            raise RetryLater("manifest payload could not be verified; outcome remains unknown") from exc
        if hashlib.sha256(remote_payload).hexdigest() != digest:
            raise RetryLater("manifest payload hash does not match; outcome remains unknown")
        try:
            parsed = json.loads(remote_payload.decode("utf-8"))
        except Exception as exc:
            raise RetryLater("manifest payload is not valid JSON; outcome remains unknown") from exc
        if (
            not isinstance(parsed, dict)
            or parsed.get("format") != "tgcopy-library-manifest/1"
            or str(parsed.get("manifest_uuid") or "") != manifest_uuid
            or int(parsed.get("generation") or 0) != generation
        ):
            raise RetryLater("manifest schema or generation does not match; outcome remains unknown")
        document = getattr(message, "document", None)
        document_id = int(getattr(document, "id", 0) or 0)
        document_dc_id = int(getattr(document, "dc_id", 0) or 0)
        document_size = int(getattr(document, "size", 0) or 0)
        if document_id <= 0:
            raise RetryLater("manifest message has no document identity")
        peer_id = canonical_channel_id(int(library.channel_id or 0))
        await self._set_job(
            job_id,
            manifest_message_id=int(message.id),
            manifest_state="sent",
            error="",
            options_json={
                **old_options,
                "manifest_random_id": random_id,
                "manifest_document_id": document_id,
                "manifest_peer_id": peer_id,
                "manifest_document_dc_id": document_dc_id,
                "manifest_document_size": document_size,
            },
        )
        await self._manifest_generation(
            job_id,
            generation,
            state="sent",
            message_id=int(message.id),
            document_id=document_id,
            peer_id=peer_id,
            document_dc_id=document_dc_id,
            document_size=document_size,
        )
        log.info("library adopted manifest message %s for job %s", message.id, job_id)
        return True

    async def _peer(self, runtime, library: Library) -> types.InputPeerChannel:
        if not library.channel_access_hash:
            entity = await runtime.client.get_entity(types.PeerChannel(int(library.channel_id)))
            library.channel_access_hash = int(getattr(entity, "access_hash", 0) or 0)
            async with self.db.write() as session:
                row = await session.get(Library, library.id)
                if row is not None:
                    row.channel_access_hash = library.channel_access_hash
        return types.InputPeerChannel(int(library.channel_id), int(library.channel_access_hash or 0))

    async def _pace(self) -> None:
        interval = max(0.0, float(self.settings.library_send_interval or 0))
        wait = interval - (time.monotonic() - self._last_send)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_send = time.monotonic()

    async def _job_state(self, job_id: int) -> str:
        async with self.db.read() as session:
            job = await session.get(LibraryJob, job_id)
            return job.status if job is not None else LIB_JOB_CANCELLED

    async def _set_job(self, job_id: int, **fields) -> None:
        async with self.db.write() as session:
            await session.execute(update(LibraryJob).where(LibraryJob.id == job_id).values(**fields))

    async def _set_library(self, library_id: int, **fields) -> None:
        async with self.db.write() as session:
            await session.execute(update(Library).where(Library.id == library_id).values(**fields))

    async def _set_file(self, file_id: int, **fields) -> None:
        async with self.db.write() as session:
            await session.execute(update(LibraryFile).where(LibraryFile.id == file_id).values(**fields))

    async def _fail_file(
        self, file_id: int, error: str, *, version_uuid: str = ""
    ) -> None:
        async with self.db.write() as session:
            row = await session.get(LibraryFile, file_id)
            if row is None:
                return
            has_current = bool(
                row.status == LIB_FILE_DONE
                and str(row.version_uuid or "")
                and row.parts_json
            )
            target_version = str(version_uuid or "")
            if target_version:
                version = (
                    await session.execute(
                        select(LibraryFileVersion).where(
                            LibraryFileVersion.file_id == file_id,
                            LibraryFileVersion.version_uuid == target_version,
                        )
                    )
                ).scalars().first()
                if version is not None and version.state in {"staging", "verified"}:
                    version.state = "failed"
            if has_current:
                # A failed candidate must never take the old readable version
                # offline.  The candidate row in library_file_versions keeps
                # the error evidence; the live pointer stays DONE.
                row.cleanup_state = "retained"
                row.cleanup_reason = "candidate version failed; old version remains readable"
                return
            row.status = LIB_FILE_FAILED
            row.error = str(error)[:2000]
            row.attempts = int(row.attempts or 0) + 1
            row.next_attempt_at = now() + timedelta(seconds=min(1800, 30 * (2 ** min(6, row.attempts))))
            if target_version and target_version == str(row.version_uuid or ""):
                version = (
                    await session.execute(
                        select(LibraryFileVersion).where(
                            LibraryFileVersion.file_id == file_id,
                            LibraryFileVersion.version_uuid == target_version,
                        )
                    )
                ).scalars().first()
                if version is not None and version.state in {"staging", "verified"}:
                    version.state = "failed"

    async def _bump(self, job_id: int, result: dict) -> None:
        status = result.get("status")
        size = int(result.get("bytes") or 0)
        values: dict = {}
        if status == "done":
            values["done"] = LibraryJob.done + 1
            values["bytes_done"] = LibraryJob.bytes_done + size
        elif status == "skipped":
            values["skipped"] = LibraryJob.skipped + 1
        elif status == "failed":
            values["failed"] = LibraryJob.failed + 1
        if not values:
            return
        async with self.db.write() as session:
            await session.execute(update(LibraryJob).where(LibraryJob.id == job_id).values(**values))

    async def _finish_job(self, job_id: int) -> None:
        async with self.db.read() as session:
            job = await session.get(LibraryJob, job_id)
            if job is None:
                return
            counts = dict(
                (
                    await session.execute(
                        select(LibraryFile.status, func.count())
                        .where(LibraryFile.job_id == job_id)
                        .group_by(LibraryFile.status)
                    )
                ).all()
            )
        values = {
            "status": LIB_JOB_DONE,
            "finished_at": now(),
            "next_run_at": None,
        }
        # A verify job touches files owned by earlier upload jobs, so counting by
        # job_id would always come back empty. Keep the counters that _bump wrote.
        if job.kind not in {"verify", "import"}:
            values.update(
                done=int(counts.get(LIB_FILE_DONE, 0)),
                skipped=int(counts.get(LIB_FILE_SKIPPED, 0)),
                failed=int(counts.get(LIB_FILE_FAILED, 0)),
            )
        if job.kind == "upload" and job.manifest_message_id is None:
            # Uploaded parts without a manifest are not a finished job: the channel
            # is readable, but there is no index to restore from. Keep the sources
            # and retry behind a deadline instead of reporting a clean DONE.
            attempts = int(job.manifest_attempts or 0)
            if attempts < 8:
                delay = min(1800, 30 * (2 ** max(0, attempts - 1)))
                values.update(
                    status=LIB_JOB_QUEUED,
                    finished_at=None,
                    next_run_at=now() + timedelta(seconds=delay),
                    error=(
                        f"manifest was not published after {attempts} attempt(s); "
                        f"retrying in {delay}s with local sources kept"
                    ),
                )
            else:
                values.update(
                    status=LIB_JOB_FAILED,
                    finished_at=now(),
                    next_run_at=None,
                    error=(
                        f"manifest could not be published after {attempts} attempts; "
                        "local sources were kept for a manual retry"
                    ),
                )
        async with self.db.write() as session:
            await session.execute(
                update(LibraryJob).where(LibraryJob.id == job_id).values(**values)
            )

    async def _fail_job(self, job_id: int, exc: BaseException) -> None:
        # A verify job creates its evidence row before the worker validates the
        # root/account.  If the job dies here the row must not stay queued and
        # block every later verification of the same file.
        await self._fail_job_check(job_id, exc)
        async with self.db.write() as session:
            job = await session.get(LibraryJob, job_id)
            if job is None:
                return
            job.status = LIB_JOB_FAILED
            job.error = str(exc)[:2000]
            job.finished_at = now()

    async def _retry(self, job_id: int, message: str, *, delay: float = 60.0) -> None:
        async with self.db.write() as session:
            job = await session.get(LibraryJob, job_id)
            if job is None:
                return
            job.status = LIB_JOB_QUEUED
            job.error = str(message)[:2000]
            job.next_run_at = now() + timedelta(seconds=max(1.0, float(delay)))
