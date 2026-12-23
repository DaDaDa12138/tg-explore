"""Media library API: browse host folders, define libraries, queue jobs.

A library binds one Telegram account and channel to one folder tree on the host.
The folder is never uploaded by the browser: the server reads it directly, which
is the only way a 40 GB remux can be imported without proxying it through the
admin's laptop.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import secrets
import stat as stat_module
import time
import uuid
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from telethon import errors
from telethon.tl import functions, types

from app.api.deps import current_user, get_app_config, get_db, get_runtimes
from app.config import Settings
from app.db.models import (
    LIB_CHECK_FAILED,
    LIB_CHECK_OK,
    LIB_CHECK_QUEUED,
    LIB_CHECK_RUNNING,
    LIB_FILE_DONE,
    LIB_FILE_FAILED,
    LIB_JOB_CANCELLED,
    LIB_JOB_DONE,
    LIB_JOB_FAILED,
    LIB_JOB_PAUSED,
    LIB_JOB_QUEUED,
    LIB_JOB_RUNNING,
    LIB_JOB_SCANNING,
    Account,
    AppSetting,
    Destination,
    Library,
    LibraryDir,
    LibraryFile,
    LibraryFileCheck,
    LibraryFileVersion,
    LibraryJob,
    LibraryPart,
    LibraryRemoteProbe,
    LibraryRemoteProbeBatch,
    LibraryTraffic,
    LibraryWatchSource,
    Route,
)
from app.db.session import Database
from app.library import exceptions as library_exceptions
from app.library import importer, remote_probe, restore_preview, restore_schemas, scanner, uploader, verification
from app.library.origin import normalize_amane_origin, normalize_origin_payload
from app.library.read_diagnostics import ReadDiagnosticsResponse
from app.library.runtime import AccountMismatch, library_runtime
from app.library.source_roles import safe_source_label, source_category
from app.library.webdav import GLOBAL_TOKEN_KEY, folder_name
from app.telegram.runtime import RuntimeManager
from app.utils import now, utc_iso

router = APIRouter(prefix="/api/library", tags=["library"])

VERIFY_MODES = {"size", "sample", "full"}
JOB_KINDS = {"upload", "reindex", "verify", "cleanup", "import"}
JobStatusFilter = Literal["queued", "scanning", "running", "paused", "cancelled", "done", "failed"]
JobKindFilter = Literal["upload", "reindex", "verify", "cleanup", "import"]
ACTIVE_JOB_STATUSES = {LIB_JOB_QUEUED, LIB_JOB_SCANNING, LIB_JOB_RUNNING, LIB_JOB_PAUSED}


class LibraryJobCleanup(BaseModel):
    total: int
    deleted: int
    waiting_verification: int
    waiting_cleanup: int
    unknown: int
    no_source: int
    retained: int
    policy_unknown: int
    failed: int
    state: str


class LibraryJobOrigin(BaseModel):
    kind: str
    torrent_hash_short: str | None = None
    torrent_name: str | None = None
    torrent_size: int | None = None
    added_on: int | None = None
    completed_at: int | None = None
    handoff_at: float | None = None
    covered_files: int | None = None
    total_files: int | None = None
    amane_task_id: int | None = None
    amane_source_task_id: int | None = None
    amane_library_id: int | None = None
    amane_task_finished_at: int | None = None
    count: int | None = None


class LibraryJobOut(BaseModel):
    id: int
    library_id: int
    kind: str
    root: str
    paths: list[str]
    status: str
    total: int
    done: int
    skipped: int
    failed: int
    bytes_total: int
    bytes_done: int
    error: str | None
    started_at: str | None
    finished_at: str | None
    next_run_at: str | None
    manifest_message_id: int | None
    manifest_state: str
    manifest_state_effective: str
    manifest_attempts: int
    source_id: int | None = None
    watch_source_id: int | None = None
    origin: LibraryJobOrigin | None = None
    cleanup: LibraryJobCleanup
    created_at: str | None


class LibraryJobsOut(BaseModel):
    items: list[LibraryJobOut]
    total: int
    limit: int
    offset: int


LifecycleState = Literal[
    "confirmed", "unknown", "ambiguous", "not_applicable", "stale", "failed", "processing"
]


class LibraryLifecycleStageOut(BaseModel):
    key: str
    state: LifecycleState
    at: str | None = None
    evidence: str
    detail: str | None = None


class LibraryLifecycleOut(BaseModel):
    job_id: int
    generated_at: str
    snapshot_at: str | None = None
    snapshot_state: Literal["fresh", "stale", "missing", "invalid", "not_applicable"]
    origin: Literal["qb-handoff", "amane-bundle", "partial", "ambiguous", "none", "unknown"]
    hash_short: str | None = None
    stages: list[LibraryLifecycleStageOut]
    notes: list[str] = Field(default_factory=list)


class LibraryArchiveSourceOut(BaseModel):
    id: int
    label: str
    category: Literal["fail", "finish", "other"]
    enabled: bool
    completion_mode: str
    delete_after_upload: bool
    pending_files: int | None = None
    pending_bytes: int | None = None
    pending_unknown: bool = False
    pending_state: str = "not-applicable"
    pending_entries: int = 0
    pending_truncated: bool = False
    pending_reason: str | None = None
    pending_as_of: str | None = None
    pending_cache_age_seconds: int | None = None
    pending_complete: bool = False
    queued_files: int = 0
    queued_bytes: int = 0
    last_scan_at: str | None = None
    last_error: str | None = None


class LibraryArchivePendingScanOut(BaseModel):
    state: str = "unknown"
    entries_seen: int = 0
    entry_budget: int = 0
    source_limit: int = 0
    sources_scanned: int = 0
    sources_skipped: int = 0
    cache_hits: int = 0
    max_cache_age_seconds: int | None = None
    time_budget_ms: int = 0
    truncated: bool = False


class LibraryArchiveJobOut(BaseModel):
    id: int
    library_id: int
    status: str
    kind: str
    total: int
    done: int
    failed: int
    bytes_total: int
    bytes_done: int
    manifest_state: str
    manifest_state_effective: str
    manifest_message_id: int | None
    cleanup: LibraryJobCleanup
    source_id: int | None = None
    watch_source_id: int | None = None
    created_at: str | None
    finished_at: str | None


class LibraryArchiveItemOut(BaseModel):
    job: LibraryArchiveJobOut
    source_id: int
    source_label: str | None = None
    source_category: Literal["fail", "finish", "other", "unknown"]
    source_exists: bool
    archive_state: str
    state_reason: str | None = None


class LibraryArchiveOut(BaseModel):
    library_id: int
    generated_at: str
    items: list[LibraryArchiveItemOut]
    total: int
    shown: int
    truncated: bool
    sources: list[LibraryArchiveSourceOut]
    pending_files: int | None
    pending_bytes: int | None
    pending_unknown: bool
    pending_state: str
    window_hours: int
    source_filter: int | None
    category_filter: str | None
    has_more: bool = False
    next_anchor_id: int | None = None
    query_complete: bool = True
    pending_scan: LibraryArchivePendingScanOut


class LibraryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    account_id: int
    destination_id: int | None = None
    create_channel: bool = False
    channel_title: str = Field(default="", max_length=128)
    root_id: str | None = None
    writable: bool = False
    part_bytes: int = 0
    verify_mode: str = "sample"


class LibraryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    enabled: bool | None = None
    writable: bool | None = None
    watch_dir: str | None = None
    watch_enabled: bool | None = None
    verify_mode: str | None = None
    part_bytes: int | None = None


class WatchSourceCreate(BaseModel):
    root_id: str
    subpath: str = ""
    label: str = Field(default="", max_length=128)
    target_prefix: str = Field(default="", max_length=1024)
    include_mode: Literal["video", "media", "all"] = "media"
    recursive: bool = True
    delete_after_upload: bool = True
    completion_mode: Literal["settle", "marker", "atomic"] = "marker"
    settle_seconds: int = Field(default=30, ge=0, le=3600)
    enabled: bool = True


class WatchSourceUpdate(BaseModel):
    root_id: str | None = None
    subpath: str | None = None
    label: str | None = Field(default=None, max_length=128)
    target_prefix: str | None = Field(default=None, max_length=1024)
    include_mode: Literal["video", "media", "all"] | None = None
    recursive: bool | None = None
    delete_after_upload: bool | None = None
    completion_mode: Literal["settle", "marker", "atomic"] | None = None
    settle_seconds: int | None = Field(default=None, ge=0, le=3600)
    enabled: bool | None = None


class JobCreate(BaseModel):
    library_id: int
    kind: str = "upload"
    root_id: str
    paths: list[str] = Field(default_factory=list)
    verify_mode: str | None = None


class ReindexRequest(BaseModel):
    root_id: str
    paths: list[str] = Field(default_factory=list)


class ImportRequest(BaseModel):
    mode: str = "auto"


def _mode(value: str | None) -> str:
    mode = (value or "sample").strip().lower()
    if mode not in VERIFY_MODES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "verify_mode must be size, sample or full")
    return mode


def _part_bytes(value: int) -> int:
    size = int(value or 0)
    if size and size < uploader.MIN_PART_BYTES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"part_bytes must be 0 or at least {uploader.MIN_PART_BYTES} bytes",
        )
    return size


def _library_out(row: Library, counts: dict[str, int], total_bytes: int) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "account_id": row.account_id,
        "destination_id": row.destination_id,
        "channel_id": int(row.channel_id),
        "channel_title": row.channel_title,
        "root": row.root,
        "writable": bool(row.writable),
        "watch_dir": row.watch_dir,
        "watch_enabled": bool(row.watch_enabled),
        "part_bytes": int(row.part_bytes),
        "verify_mode": row.verify_mode,
        "enabled": bool(row.enabled),
        "dav_enabled": bool(row.dav_enabled),
        "dav_token_hint": row.dav_token_hint,
        "dav_folder": folder_name(row.name, row.id),
        "created_at": utc_iso(row.created_at),
        "updated_at": utc_iso(row.updated_at),
        "last_upload_at": utc_iso(row.last_upload_at),
        "files": counts.get(LIB_FILE_DONE, 0),
        "failed": counts.get(LIB_FILE_FAILED, 0),
        "bytes": int(total_bytes),
    }


def _manifest_state_effective(row: LibraryJob) -> str:
    """Keep legacy rows readable without pretending they were backfilled.

    ``manifest_state`` was added after the first uploads. Older done jobs have
    a real ``manifest_message_id`` but the new column still says ``none``.
    Exposing that raw value makes the API look as if no manifest was sent.
    """
    state = str(row.manifest_state or "none")
    if state == "none" and row.manifest_message_id:
        return "legacy_recorded"
    return state


def _job_option_int(row: LibraryJob, key: str) -> int | None:
    options = getattr(row, "options_json", None)
    options = options if isinstance(options, dict) else {}
    value = options.get(key)
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _job_origin(row: LibraryJob) -> dict | None:
    options = getattr(row, "options_json", None)
    if not isinstance(options, dict):
        return None
    raw = options.get("origin")
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "")
    if kind == "ambiguous":
        try:
            count = int(raw.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        return {"kind": "ambiguous", "count": max(0, count)}
    if kind == "amane-bundle":
        origin = normalize_amane_origin(raw)
        if origin is None:
            return None
        return {
            "kind": "amane-bundle",
            "covered_files": origin["covered_files"],
            "total_files": origin["total_files"],
            "amane_task_id": origin["amane_task_id"],
            "amane_source_task_id": origin["amane_source_task_id"],
            "amane_library_id": origin["amane_library_id"],
            "amane_task_finished_at": origin["amane_task_finished_at"],
        }
    if kind != "qb-handoff":
        return None
    origin = normalize_origin_payload(raw, require_files=False)
    if origin is None:
        return None
    return {
        "kind": "qb-handoff",
        "torrent_hash_short": origin["torrent_hash_short"],
        "torrent_name": origin["torrent_name"] or None,
        "torrent_size": origin["torrent_size"],
        "added_on": origin["added_on"],
        "completed_at": origin["completed_at"],
        "handoff_at": origin["handoff_at"],
        "covered_files": origin["covered_files"],
        "total_files": origin["total_files"],
    }


def _cleanup_query(job_ids: list[int]):
    """Count exactly one cleanup category per file.

    A deleted or failed row can have no watch source/path left, so subtracting
    those flags from ``tracked`` double-counted it in the old receipt.  The
    CASE order below makes the categories mutually exclusive; ``untracked`` is
    split into unknown/no_source later using the job's ephemeral policy.
    """
    failed = and_(
        LibraryFile.source_deleted_at.is_(None),
        func.trim(func.coalesce(LibraryFile.cleanup_error, "")) != "",
    )
    # A historical cleanup decision must use the policy captured when the job
    # was created, never the current WatchSource row.  Jobs predating the
    # snapshot are explicitly policy-unknown instead of being reinterpreted.
    policy_delete = func.json_extract(
        LibraryJob.options_json, "$.cleanup_policy.delete_after_upload"
    )
    retained = and_(
        LibraryFile.source_deleted_at.is_(None),
        ~failed,
        policy_delete.is_not(None),
        policy_delete == 0,
    )
    tracked = or_(
        LibraryFile.watch_source_id.is_not(None),
        func.trim(func.coalesce(LibraryFile.source_path, "")) != "",
    )
    policy_unknown = and_(
        LibraryFile.source_deleted_at.is_(None),
        ~failed,
        ~retained,
        policy_delete.is_(None),
        tracked,
    )
    category = case(
        (LibraryFile.source_deleted_at.is_not(None), "deleted"),
        (failed, "failed"),
        (retained, "retained"),
        (policy_unknown, "policy_unknown"),
        (tracked, "waiting"),
        else_="untracked",
    )
    return (
        select(
            LibraryFile.job_id,
            func.count().label("total"),
            func.sum(case((category == "deleted", 1), else_=0)).label("deleted"),
            func.sum(case((category == "failed", 1), else_=0)).label("failed"),
            func.sum(case((category == "retained", 1), else_=0)).label("retained"),
            func.sum(case((category == "policy_unknown", 1), else_=0)).label("policy_unknown"),
            func.sum(case((category == "waiting", 1), else_=0)).label("waiting"),
            func.sum(case((category == "untracked", 1), else_=0)).label("untracked"),
        )
        .select_from(LibraryFile)
        .outerjoin(
            LibraryWatchSource,
            LibraryWatchSource.id == LibraryFile.watch_source_id,
        )
        .join(LibraryJob, LibraryJob.id == LibraryFile.job_id)
        .where(LibraryFile.job_id.in_(job_ids))
        .group_by(LibraryFile.job_id)
    )


def _cleanup_receipt(row: LibraryJob, counts: dict | None) -> dict:
    counts = counts or {}
    total = int(counts.get("total") or 0)
    deleted = int(counts.get("deleted") or 0)
    failed = int(counts.get("failed") or 0)
    retained = int(counts.get("retained") or 0)
    policy_unknown = int(counts.get("policy_unknown") or 0)
    waiting = int(counts.get("waiting") or 0)
    untracked = int(counts.get("untracked") or 0)
    options = getattr(row, "options_json", None)
    ephemeral = isinstance(options, dict) and bool(options.get("ephemeral"))
    unknown = untracked if ephemeral else 0
    no_source = untracked - unknown
    job_settled = (
        str(getattr(row, "status", "")) == LIB_JOB_DONE
        and str(getattr(row, "manifest_state", "")) == "sent"
    )
    waiting_verification = 0 if job_settled else waiting
    waiting_cleanup = waiting if job_settled else 0
    if total == 0:
        state = "empty"
    elif failed:
        state = "failed"
    elif waiting_verification:
        state = "waiting_verification"
    elif waiting_cleanup:
        state = "waiting_cleanup"
    elif policy_unknown:
        state = "historical_unknown"
    elif deleted == total:
        state = "complete"
    elif deleted:
        state = "partial"
    elif retained:
        state = "retained"
    elif unknown:
        state = "unknown"
    elif no_source:
        state = "no_source"
    else:
        state = "mixed"
    return {
        "total": total,
        "deleted": deleted,
        "waiting_verification": waiting_verification,
        "waiting_cleanup": waiting_cleanup,
        "unknown": unknown,
        "no_source": no_source,
        "retained": retained,
        "policy_unknown": policy_unknown,
        "failed": failed,
        "state": state,
    }


def _job_out(row: LibraryJob) -> dict:
    return {
        "id": row.id,
        "library_id": row.library_id,
        "kind": row.kind,
        "root": row.root,
        "paths": row.paths_json or [],
        "status": row.status,
        "total": int(row.total),
        "done": int(row.done),
        "skipped": int(row.skipped),
        "failed": int(row.failed),
        "bytes_total": int(row.bytes_total),
        "bytes_done": int(row.bytes_done),
        "error": row.error,
        "started_at": utc_iso(row.started_at),
        "finished_at": utc_iso(row.finished_at),
        "next_run_at": utc_iso(row.next_run_at),
        "manifest_message_id": row.manifest_message_id,
        "manifest_state": row.manifest_state,
        "manifest_state_effective": _manifest_state_effective(row),
        "manifest_attempts": int(row.manifest_attempts),
        "source_id": _job_option_int(row, "source_id"),
        "watch_source_id": _job_option_int(row, "watch_source_id"),
        "origin": _job_origin(row),
        "cleanup": _cleanup_receipt(row, getattr(row, "_cleanup_counts", None)),
        "created_at": utc_iso(row.created_at),
    }


def _file_error_category(row: LibraryFile) -> str | None:
    """Return a safe, stable category instead of the raw worker error."""
    if row.cleanup_error:
        return "cleanup"
    if not row.error:
        return None
    if row.error.startswith("verify:"):
        parts = row.error.split(":", 2)
        if len(parts) >= 2 and parts[1]:
            return parts[1]
        return "unknown"
    if row.status in {"failed", "pending", "hashing", "uploading", "verifying"}:
        return "upload"
    return "other"


def _file_out(row: LibraryFile, *, job_id: int | None = None) -> dict:
    return {
        "id": row.id,
        "library_id": row.library_id,
        "job_id": job_id,
        "rel_path": row.rel_path,
        "name": row.name,
        "ext": row.ext,
        "media_kind": row.media_kind,
        "size": int(row.size),
        "status": row.status,
        "error_category": _file_error_category(row),
        "checksum_available": bool(row.sha256),
        "attempts": int(row.attempts),
        "part_count": int(row.part_count),
        "mime": row.mime,
        "verified_at": utc_iso(row.verified_at),
        "uploaded_at": utc_iso(row.uploaded_at),
        "verify_mode": row.verify_mode or "",
        "created_at": utc_iso(row.created_at),
    }


def _source_cleanup_state(row: LibraryFile) -> str:
    state = str(getattr(row, "cleanup_state", "") or "")
    if state == "cleaned":
        return "deleted"
    if row.source_deleted_at is not None:
        # A timestamp alone is not an application receipt.  Historical rows
        # (including the pre-055 bug) must not be shown as confirmed deletion.
        if state in {"cleaned", "deleted"} and row.cleanup_receipt:
            return "deleted"
        return "historical_deleted_marker"
    if state in {"external_missing", "quarantine_conflict"}:
        return state
    if state == "deleted":
        # A deletion marker without our own source_deleted_at receipt is not
        # proof that this application removed the source.  Older builds wrote
        # this for paths that were already gone; surface it as external.
        return "external_missing"
    if state in {"retained", "deleting", "failed", "eligible"} and (
        row.cleanup_reason or row.cleanup_receipt or row.cleanup_error
    ):
        return state
    if row.cleanup_error:
        return "failed"
    if row.watch_source_id is not None:
        return "not_recorded"
    return "not_applicable"


async def _entry_source_snapshot(
    session, library: Library, row: LibraryFile, settings: Settings
):
    """Resolve a source and report whether the recorded snapshot still matches."""
    return await verification.resolve_source(session, library, row, settings)


_TRUSTED_HASH_PROVENANCE = frozenset(
    {"original_local_bound", "trusted_authenticated_backup"}
)


def _trusted_hash(row: LibraryFile) -> str:
    """A hash is trusted only when its provenance proves those exact bytes."""
    value = str(getattr(row, "sha256", "") or "").strip().lower()
    if len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value):
        return ""
    if str(getattr(row, "hash_provenance", "") or "") not in _TRUSTED_HASH_PROVENANCE:
        return ""
    return value


def _check_out(
    check: LibraryFileCheck | None,
    job: LibraryJob | None,
    *,
    current: bool,
) -> dict | None:
    if check is None:
        return None
    return {
        "id": int(check.id),
        "mode": check.mode,
        "result": check.result,
        "job_id": check.job_id,
        "job_status": job.status if job is not None else None,
        "job_done": int(job.done) if job is not None else None,
        "job_failed": int(job.failed) if job is not None else None,
        "job_next_run_at": utc_iso(job.next_run_at) if job is not None else None,
        "error_category": check.error_category or None,
        "error_message": check.error_message or None,
        "bytes_checked": int(check.bytes_checked or 0),
        "identity_state": getattr(check, "identity_state", "") or None,
        "hash_source": getattr(check, "hash_source", "") or None,
        "observed_document_count": len(getattr(check, "observed_document_ids", []) or []),
        "created_at": utc_iso(check.created_at),
        "started_at": utc_iso(check.started_at),
        "finished_at": utc_iso(check.finished_at),
        "stale": not current,
    }


async def _current_parts(session, row: LibraryFile) -> list[LibraryPart]:
    """Return the part map for the file's current immutable version."""
    version_uuid = str(getattr(row, "version_uuid", "") or "")
    parts = list(
        (
            await session.execute(
                select(LibraryPart)
                .where(
                    LibraryPart.file_id == row.id,
                    LibraryPart.version_uuid == version_uuid,
                )
                .order_by(LibraryPart.idx)
            )
        ).scalars().all()
    )
    # A concrete version may never borrow the pre-version empty-UUID rows.
    # Only a legacy row whose own version is empty can read that projection.
    return parts


def _inventory_row(row) -> dict:
    """Classify one inventory row without exposing remote identifiers."""
    parts = int(row["parts"] or 0)
    expected = int(row["part_count"] or 0)
    doc_known = int(row["doc_known"] or 0)
    size_known = int(row["size_known"] or 0)
    random_known = int(row["random_known"] or 0)
    version_present = bool(row["version_uuid"])
    if parts == 0:
        if expected > 0:
            return {
                "file_id": int(row["file_id"]),
                "name": str(row["name"] or ""),
                "identity_state": "unknown",
                "document_id": "unknown",
                "document_size": "unknown",
                "material": "unknown",
                "strong_evidence": False,
                "parts": 0,
                "reason": "current_version_parts_missing",
            }
        return {
            "file_id": int(row["file_id"]),
            "name": str(row["name"] or ""),
            "identity_state": "not_applicable",
            "document_id": "not_applicable",
            "document_size": "not_applicable",
            "material": "not_applicable",
            "strong_evidence": False,
            "parts": 0,
            "reason": "no_uploaded_parts",
        }
    strong = bool(version_present and doc_known == parts and random_known == parts)
    return {
        "file_id": int(row["file_id"]),
        "name": str(row["name"] or ""),
        "identity_state": "confirmed" if strong else "legacy_unknown",
        "document_id": "known" if doc_known == parts else "unknown",
        "document_size": "known" if size_known == parts else "unknown",
        "material": "current" if version_present else "legacy",
        "strong_evidence": strong,
        "parts": parts,
        "reason": (
            "confirmed_remote_identity"
            if strong
            else ("legacy_material" if not version_present else "incomplete_remote_identity")
        ),
    }


@router.get("/libraries/{library_id}/identity-inventory")
async def identity_inventory(
    library_id: int,
    account_id: int | None = Query(None, ge=1),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Read-only aggregate of legacy/current remote identity evidence.

    This never contacts Telegram and never returns a document, message or
    channel identifier.  Only bounded, server-side aggregates are exposed.
    """
    library = await _get_library(db, library_id)
    if account_id is not None and int(library.account_id) != account_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "library belongs to another account")
    async with db.read() as session:
        part_agg = (
            select(
                LibraryFile.id.label("file_id"),
                LibraryFile.name.label("name"),
                LibraryFile.size.label("size"),
                LibraryFile.part_count.label("part_count"),
                LibraryFile.version_uuid.label("version_uuid"),
                func.count(LibraryPart.id).label("parts"),
                func.coalesce(
                    func.sum(case((LibraryPart.document_id > 0, 1), else_=0)), 0
                ).label("doc_known"),
                func.coalesce(
                    func.sum(case((LibraryPart.document_size > 0, 1), else_=0)), 0
                ).label("size_known"),
                func.coalesce(
                    func.sum(case((LibraryPart.send_random_id > 0, 1), else_=0)), 0
                ).label("random_known"),
            )
            .select_from(LibraryFile)
            .outerjoin(
                LibraryPart,
                and_(
                    LibraryPart.file_id == LibraryFile.id,
                    LibraryPart.version_uuid == LibraryFile.version_uuid,
                ),
            )
            .where(
                LibraryFile.library_id == library_id,
                LibraryFile.deleted_at.is_(None),
            )
            .group_by(
                LibraryFile.id,
                LibraryFile.name,
                LibraryFile.size,
                LibraryFile.part_count,
                LibraryFile.version_uuid,
            )
            .subquery()
        )
        summary = (
            await session.execute(
                select(
                    func.count().label("total"),
                    func.sum(
                        case(
                            (
                                and_(
                                    part_agg.c.parts == 0,
                                    part_agg.c.part_count > 0,
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ).label("unknown_material"),
                    func.sum(case((part_agg.c.parts == 0, 1), else_=0)).label(
                        "not_applicable"
                    ),
                    func.sum(
                        case(
                            (
                                and_(
                                    part_agg.c.parts > 0,
                                    part_agg.c.version_uuid != "",
                                    part_agg.c.doc_known == part_agg.c.parts,
                                    part_agg.c.random_known == part_agg.c.parts,
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ).label("strong_evidence"),
                    func.sum(
                        case(
                            (
                                and_(
                                    part_agg.c.parts > 0,
                                    part_agg.c.version_uuid != "",
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ).label("material_current"),
                    func.sum(
                        case(
                            (
                                and_(
                                    part_agg.c.parts > 0,
                                    part_agg.c.version_uuid == "",
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ).label("material_legacy"),
                    func.sum(
                        case(
                            (
                                and_(
                                    part_agg.c.parts > 0,
                                    part_agg.c.doc_known == part_agg.c.parts,
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ).label("doc_known"),
                    func.sum(
                        case(
                            (
                                and_(
                                    part_agg.c.parts > 0,
                                    part_agg.c.size_known == part_agg.c.parts,
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ).label("size_known"),
                ).select_from(part_agg)
            )
        ).one()
        rows = (
            await session.execute(
                select(part_agg)
                .order_by(part_agg.c.file_id)
                .offset(offset)
                .limit(limit)
            )
        ).mappings().all()
    total = int(summary.total or 0)
    unknown = int(summary.unknown_material or 0)
    not_applicable = int(summary.not_applicable or 0) - unknown
    with_parts = total - not_applicable - unknown
    strong = int(summary.strong_evidence or 0)
    legacy_unknown = max(0, with_parts - strong)
    doc_known = int(summary.doc_known or 0)
    size_known = int(summary.size_known or 0)
    return {
        "library_id": int(library_id),
        "account_id": int(library.account_id),
        "read_only": True,
        "remote_probe": False,
        "total": total,
        "returned": len(rows),
        "limit": limit,
        "offset": offset,
        "summary": {
            "strong_evidence": strong,
            "identity": {
                "confirmed": strong,
                "legacy_unknown": legacy_unknown,
                "unknown": unknown,
                "not_applicable": not_applicable,
            },
            "document_id": {
                "known": doc_known,
                "unknown": max(0, with_parts + unknown - doc_known),
                "not_applicable": not_applicable,
            },
            "document_size": {
                "known": size_known,
                "unknown": max(0, with_parts + unknown - size_known),
                "not_applicable": not_applicable,
            },
            "material": {
                "current": int(summary.material_current or 0),
                "legacy": int(summary.material_legacy or 0),
                "unknown": unknown,
                "not_applicable": not_applicable,
            },
        },
        "items": [_inventory_row(row) for row in rows],
    }


async def _entry_storage(session, row: LibraryFile, settings: Settings) -> dict:
    """Read-only storage health; only reported facts, never host paths/secrets."""
    library = await session.get(Library, row.library_id)
    parts = await _current_parts(session, row)
    versions = list(
        (
            await session.execute(
                select(LibraryFileVersion)
                .where(LibraryFileVersion.file_id == row.id)
                .order_by(LibraryFileVersion.id.desc())
                .limit(20)
            )
        ).scalars().all()
    )
    expected = int(row.part_count or 0)
    stored = [part for part in parts if part.message_id]
    verified = [part for part in stored if part.status == "verified"]
    contiguous = bool(parts)
    cursor = 0
    for index, part in enumerate(parts):
        if (
            int(part.idx) != index
            or int(part.offset) != cursor
            or int(part.length) <= 0
        ):
            contiguous = False
            break
        cursor += int(part.length)
    total = sum(int(part.length) for part in stored)
    complete = (
        expected > 0
        and len(parts) == expected
        and len(stored) == expected
        and contiguous
        and total == int(row.size)
    )
    if complete:
        coverage = "complete"
    elif stored:
        coverage = "partial"
    else:
        coverage = "none"
    version = uploader.file_version(int(row.size), int(row.mtime_ns))
    account_id = int(library.account_id) if library is not None else 0
    channel_id = int(library.channel_id or 0) if library is not None else 0
    layout = ""
    if parts and library is not None:
        try:
            verification.check_layout(row, parts, library)
            layout = verification.layout_hash(row.id, version, account_id, channel_id, parts)
        except verification.VerificationError:
            layout = ""
    current_ok_filter = (
        LibraryFileCheck.file_id == row.id,
        LibraryFileCheck.result == LIB_CHECK_OK,
        LibraryFileCheck.file_version == version,
        LibraryFileCheck.layout_hash == layout,
        LibraryFileCheck.account_id == account_id,
        LibraryFileCheck.channel_id == channel_id,
    ) if layout else None

    async def latest_check(*conditions):
        statement = select(LibraryFileCheck).where(LibraryFileCheck.file_id == row.id, *conditions)
        return (
            await session.execute(statement.order_by(LibraryFileCheck.id.desc()).limit(1))
        ).scalars().first()

    # "Latest" means the latest attempt for the generation currently indexed.
    # An old failure must not colour a newly replaced version; it remains
    # visible only through the historical evidence fields.
    generation_conditions = (
        LibraryFileCheck.file_version == version,
        LibraryFileCheck.account_id == account_id,
        LibraryFileCheck.channel_id == channel_id,
    )
    if layout:
        generation_conditions = (*generation_conditions, LibraryFileCheck.layout_hash == layout)
    latest = await latest_check(*generation_conditions)
    jobs_by_id: dict[int, LibraryJob] = {}
    for candidate in [latest]:
        if candidate is not None and candidate.job_id is not None:
            job = await session.get(LibraryJob, candidate.job_id)
            if job is not None:
                jobs_by_id[int(job.id)] = job
    current_success = await latest_check(*current_ok_filter) if current_ok_filter else None
    current_size = await latest_check(*current_ok_filter, LibraryFileCheck.mode == "size") if current_ok_filter else None
    current_sample = await latest_check(*current_ok_filter, LibraryFileCheck.mode == "sample") if current_ok_filter else None
    current_full = await latest_check(*current_ok_filter, LibraryFileCheck.mode == "full") if current_ok_filter else None
    last_success = (
        await session.execute(
            select(LibraryFileCheck)
            .where(LibraryFileCheck.file_id == row.id, LibraryFileCheck.result == LIB_CHECK_OK)
            .order_by(LibraryFileCheck.id.desc())
            .limit(1)
        )
    ).scalars().first()
    last_content_success = (
        await session.execute(
            select(LibraryFileCheck)
            .where(
                LibraryFileCheck.file_id == row.id,
                LibraryFileCheck.result == LIB_CHECK_OK,
                LibraryFileCheck.mode.in_(("sample", "full")),
            )
            .order_by(LibraryFileCheck.id.desc())
            .limit(1)
        )
    ).scalars().first()
    for candidate in (current_success, current_size, current_sample, current_full, last_success, last_content_success):
        if candidate is not None and candidate.job_id is not None and int(candidate.job_id) not in jobs_by_id:
            job = await session.get(LibraryJob, candidate.job_id)
            if job is not None:
                jobs_by_id[int(job.id)] = job

    def is_current(check: LibraryFileCheck) -> bool:
        return bool(
            layout
            and check.file_version == version
            and check.layout_hash == layout
            and int(check.account_id or 0) == account_id
            and int(check.channel_id or 0) == channel_id
        )

    current_verified = bool(current_success is not None and is_current(current_success))
    # The latest attempt is the health signal.  A historical success stays
    # visible separately, but a current failure must not be painted green.
    latest_current = bool(latest is not None and is_current(latest))
    if latest_current and latest.result in {LIB_CHECK_QUEUED, LIB_CHECK_RUNNING}:
        remote_state = "checking"
    elif latest_current and latest.result == LIB_CHECK_FAILED:
        remote_state = "checked_failed"
    elif current_verified and complete:
        remote_state = "verified"
    elif current_verified:
        remote_state = "partial"
    else:
        remote_state = "unchecked"
    if current_full is not None and is_current(current_full):
        content_state = "full_match"
    elif current_sample is not None and is_current(current_sample):
        content_state = "sample_match"
    elif current_size is not None and is_current(current_size):
        content_state = "size_match"
    else:
        content_state = "unknown"
    identity_state = (
        "confirmed"
        if parts
        and all(int(getattr(part, "document_id", 0) or 0) > 0 for part in parts)
        and all(bool(part.send_random_id) for part in parts)
        else "legacy_unknown"
    )
    if latest is not None and latest_current and latest.identity_state == "mismatch":
        identity_state = "mismatch"
    trusted_hash = _trusted_hash(row)
    # The old columns are kept for compatibility and migration display only;
    # new evidence comes exclusively from library_file_checks.
    legacy_mode = row.verify_mode or ""
    source_snapshot = (
        await _entry_source_snapshot(session, library, row, settings)
        if library is not None
        else None
    )
    source_available = bool(source_snapshot is not None and source_snapshot.matches_row(row))
    source_changed = bool(source_snapshot is not None and not source_available)
    manifest_state = "unknown"
    manifest_receipt = None
    if row.job_id is not None:
        job = await session.get(LibraryJob, row.job_id)
        if job is not None and job.library_id == row.library_id:
            manifest_state = _manifest_state_effective(job)
            manifest_receipt = {
                "state": manifest_state,
                "generation": int(job.manifest_generation or 0) or None,
                "uuid": job.manifest_uuid or None,
                "size": int(job.manifest_size or 0) or None,
                "created_at": utc_iso(job.manifest_created_at),
                "message_id": int(job.manifest_message_id or 0) or None,
                "document_id": int(
                    (job.options_json or {}).get("manifest_document_id") or 0
                )
                or None,
            }
    latest_job = jobs_by_id.get(int(latest.job_id)) if latest is not None and latest.job_id is not None else None
    verify_job = latest_job
    if verify_job is None and library is not None:
        # Compatibility for verify jobs created before the evidence table.
        recent = list(
            (
                await session.execute(
                    select(LibraryJob)
                    .where(LibraryJob.library_id == library.id, LibraryJob.kind == "verify")
                    .order_by(LibraryJob.id.desc())
                    .limit(64)
                )
            ).scalars().all()
        )
        for candidate in recent:
            if row.rel_path in [str(item) for item in (candidate.paths_json or [])]:
                verify_job = candidate
                break
    return {
        "parts_expected": expected,
        "parts_stored": len(stored),
        "parts_verified": len(verified),
        "parts_rows": len(parts),
        "covered_bytes": total,
        "coverage": coverage,
        "message_count": len({int(part.message_id) for part in stored}),
        "remote_state": remote_state,
        "content_state": content_state,
        "verified_at": utc_iso(row.verified_at),
        "verify_mode": legacy_mode,
        "source_available": source_available,
        "source_changed": source_changed,
        "trusted_hash_available": bool(trusted_hash),
        "hash_provenance": str(getattr(row, "hash_provenance", "") or "legacy_unknown"),
        "identity_state": identity_state,
        "hash_source": (
            (latest.hash_source if latest is not None and latest_current else "")
            or (last_content_success.hash_source if last_content_success is not None else "")
            or None
        ),
        "available_verify_modes": [
            mode
            for mode in ("size", "sample", "full")
            if mode == "size"
            or (mode == "sample" and source_available)
            or (mode == "full" and (source_available or bool(trusted_hash)))
        ],
        "manifest_state": manifest_state,
        "manifest": manifest_receipt,
        "current_version_uuid": str(getattr(row, "version_uuid", "") or "") or None,
        "versions": [
            {
                "version_uuid": item.version_uuid,
                "state": item.state,
                "size": int(item.size or 0),
                "sha256": item.sha256 or None,
                "hash_provenance": item.hash_provenance or "legacy_unknown",
                "part_count": len(item.parts_json or []),
                "published_at": utc_iso(item.published_at),
                "created_at": utc_iso(item.created_at),
            }
            for item in versions
        ],
        "source_cleanup_state": _source_cleanup_state(row),
        "cleanup": {
            "state": _source_cleanup_state(row),
            "reason": row.cleanup_reason or row.cleanup_error or None,
            "checked_at": utc_iso(row.cleanup_checked_at),
            "receipt": row.cleanup_receipt or None,
        },
        "source_deleted_at": utc_iso(row.source_deleted_at),
        "superseded_parts_count": len(row.superseded_parts_json or []),
        "superseded_at": utc_iso(row.superseded_at),
        "verify_job_id": verify_job.id if verify_job is not None else None,
        "verify_job_status": verify_job.status if verify_job is not None else None,
        "verify_job_done": int(verify_job.done) if verify_job is not None else None,
        "verify_job_failed": int(verify_job.failed) if verify_job is not None else None,
        "verify_job_created_at": utc_iso(verify_job.created_at) if verify_job is not None else None,
        "verify_job_finished_at": utc_iso(verify_job.finished_at) if verify_job is not None else None,
        "verify_job_next_run_at": utc_iso(verify_job.next_run_at) if verify_job is not None else None,
        "latest_check": _check_out(latest, latest_job, current=is_current(latest) if latest is not None else False),
        "latest_success": _check_out(
            last_success,
            jobs_by_id.get(int(last_success.job_id)) if last_success is not None and last_success.job_id is not None else None,
            current=is_current(last_success) if last_success is not None else False,
        ),
        "latest_metadata_success": _check_out(
            current_success,
            jobs_by_id.get(int(current_success.job_id)) if current_success is not None and current_success.job_id is not None else None,
            current=is_current(current_success) if current_success is not None else False,
        ),
        "latest_content_success": _check_out(
            last_content_success,
            jobs_by_id.get(int(last_content_success.job_id)) if last_content_success is not None and last_content_success.job_id is not None else None,
            current=is_current(last_content_success) if last_content_success is not None else False,
        ),
        "current_content_success": _check_out(
            current_full or current_sample,
            jobs_by_id.get(int((current_full or current_sample).job_id))
            if (current_full or current_sample) is not None
            and (current_full or current_sample).job_id is not None
            else None,
            current=True,
        ) if (current_full or current_sample) is not None else None,
    }


def _escape_like(value: str) -> str:
    """Make user text literal inside an ILIKE pattern (ESCAPE '\\')."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _entry_job_ids(session, library_id: int, rows: list[LibraryFile]) -> set[int]:
    ids = {row.job_id for row in rows if row.job_id is not None}
    if not ids:
        return set()
    found = await session.scalars(
        select(LibraryJob.id).where(LibraryJob.library_id == library_id, LibraryJob.id.in_(ids))
    )
    return set(found.all())


async def _get_library(db: Database, library_id: int) -> Library:
    async with db.read() as session:
        row = await session.get(Library, library_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "library not found")
    return row


async def _counts(db: Database, library_id: int) -> tuple[dict[str, int], int]:
    async with db.read() as session:
        rows = (
            await session.execute(
                select(LibraryFile.status, func.count(), func.coalesce(func.sum(LibraryFile.size), 0))
                .where(LibraryFile.library_id == library_id)
                .group_by(LibraryFile.status)
            )
        ).all()
    counts = {status_name: int(count) for status_name, count, _size in rows}
    total_bytes = sum(int(size) for status_name, _count, size in rows if status_name == LIB_FILE_DONE)
    return counts, total_bytes


async def _create_channel(runtimes: RuntimeManager, account_id: int, title: str):
    try:
        runtime = library_runtime(runtimes, account_id)
    except AccountMismatch as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    if runtime is None or runtime.client is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    try:
        updates = await runtime.client(
            functions.channels.CreateChannelRequest(
                title=title, about="tg-copy media library", megagroup=False
            )
        )
        channel = next((chat for chat in updates.chats if isinstance(chat, types.Channel)), None)
        if channel is None:
            raise RuntimeError("Telegram returned no channel")
        await runtime.client(functions.channels.GetFullChannelRequest(channel=channel))
        return channel
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"cannot create channel: {exc}") from exc


@router.get("/roots")
async def list_roots(
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    return {"roots": scanner.roots(settings.library_roots)}


@router.get("/browse")
async def browse(
    root_id: str,
    path: str = "",
    limit: int = 200,
    offset: int = 0,
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    try:
        root = scanner.find_root(settings.library_roots, root_id)
        return scanner.browse(root, path, limit=limit, offset=offset)
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.get("/libraries")
async def list_libraries(
    account_id: int | None = None,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    statement = select(Library).order_by(Library.name)
    if account_id is not None:
        statement = statement.where(Library.account_id == account_id)
    async with db.read() as session:
        rows = list((await session.scalars(statement)).all())
    result = []
    for row in rows:
        counts, total = await _counts(db, row.id)
        result.append(_library_out(row, counts, total))
    return {"items": result}


@router.post("/libraries", status_code=status.HTTP_201_CREATED)
async def create_library(
    payload: LibraryCreate,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    mode = _mode(payload.verify_mode)
    part_bytes = _part_bytes(payload.part_bytes)
    try:
        if payload.root_id:
            root = scanner.find_root(settings.library_roots, payload.root_id)
        else:
            root = settings.library_roots[0] if settings.library_roots else None
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if root is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "no library import root is configured")
    if not root.is_dir():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"library root is not available: {root}")
    async with db.read() as session:
        account = await session.get(Account, payload.account_id)
        destination = (
            await session.get(Destination, payload.destination_id)
            if payload.destination_id
            else None
        )
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
    if destination is not None and destination.account_id != account.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "destination belongs to another account")

    created_channel = False
    if destination is not None:
        channel_id = int(destination.channel_id)
        access_hash = int(destination.access_hash or 0)
        channel_title = destination.title
        destination_id = destination.id
    else:
        if not payload.create_channel:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "choose an existing destination or set create_channel",
            )
        channel = await _create_channel(
            runtimes, account.id, payload.channel_title or payload.name
        )
        channel_id = int(channel.id)
        access_hash = int(getattr(channel, "access_hash", 0) or 0)
        channel_title = getattr(channel, "title", None) or payload.name
        created_channel = True

    try:
        async with db.write() as session:
            row = Library(
                name=payload.name,
                account_id=account.id,
                destination_id=destination_id if destination is not None else None,
                channel_id=channel_id,
                channel_access_hash=access_hash or None,
                channel_title=channel_title,
                root=str(root),
                writable=bool(payload.writable),
                part_bytes=part_bytes,
                verify_mode=mode,
                enabled=True,
                dav_enabled=True,
            )
            session.add(row)
            await session.flush()
            if created_channel:
                destination = Destination(
                    account_id=account.id,
                    channel_id=channel_id,
                    access_hash=access_hash or None,
                    title=channel_title,
                    username=getattr(channel, "username", None),
                    can_post=True,
                    slowmode_seconds=0,
                    dismissed=False,
                    last_synced_at=now(),
                    audit_json={"created_by": "library"},
                )
                session.add(destination)
                await session.flush()
                row.destination_id = destination.id
            out = _library_out(row, {}, 0)
    except IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "a library with this name already exists") from exc
    return out


def _library_root(row: Library, settings: Settings) -> Path:
    if row.root:
        return Path(row.root).expanduser().resolve()
    if settings.library_roots:
        return settings.library_roots[0]
    raise HTTPException(status.HTTP_400_BAD_REQUEST, "library has no host root")


def _watch_path(row: Library, settings: Settings, value: str) -> Path:
    root = _library_root(row, settings)
    raw = Path(value).expanduser()
    target = (raw if raw.is_absolute() else root / raw).resolve()
    if target == root or not target.is_relative_to(root):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "watch_dir must be a subdirectory of the library root",
        )
    return target


def _watch_source_target(settings: Settings, root_id: str, subpath: str) -> Path:
    try:
        root = scanner.find_root(settings.watch_roots, root_id)
        rel = scanner.clean_rel(subpath)
        return scanner.resolve(root, rel)
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


def _watch_source_out(row: LibraryWatchSource, settings: Settings) -> dict:
    path = Path(row.path)
    root_id = ""
    subpath = ""
    for root in settings.watch_roots:
        if path == root or path.is_relative_to(root):
            root_id = scanner.root_id(root)
            subpath = "" if path == root else path.relative_to(root).as_posix()
            break
    return {
        "id": row.id,
        "library_id": row.library_id,
        "path": row.path,
        "root_id": root_id,
        "subpath": subpath,
        "label": row.label,
        "target_prefix": row.target_prefix,
        "include_mode": row.include_mode,
        "recursive": bool(row.recursive),
        "delete_after_upload": bool(row.delete_after_upload),
        "completion_mode": str(row.completion_mode or "marker"),
        "settle_seconds": int(row.settle_seconds),
        "enabled": bool(row.enabled),
        "last_scan_at": utc_iso(row.last_scan_at),
        "last_error": row.last_error,
        "created_at": utc_iso(row.created_at),
        "updated_at": utc_iso(row.updated_at),
    }


async def _ensure_library_dirs(session, library_id: int, rel_path: str) -> None:
    """Create the logical directory chain for a watch target prefix."""
    await importer.ensure_dirs(session, library_id, rel_path, include_self=True)

async def _source_or_404(db: Database, source_id: int) -> LibraryWatchSource:
    async with db.read() as session:
        row = await session.get(LibraryWatchSource, source_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "watch source not found")
    return row


@router.get("/watch-roots")
async def list_watch_roots(
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    return {"roots": scanner.roots(settings.watch_roots)}


@router.get("/libraries/{library_id}/watch-sources")
async def list_watch_sources(
    library_id: int,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _get_library(db, library_id)
    async with db.read() as session:
        rows = list(
            (
                await session.execute(
                    select(LibraryWatchSource)
                    .where(LibraryWatchSource.library_id == library_id)
                    .order_by(LibraryWatchSource.id)
                )
            ).scalars().all()
        )
    return {"items": [_watch_source_out(row, settings) for row in rows]}


@router.post("/libraries/{library_id}/watch-sources", status_code=status.HTTP_201_CREATED)
async def create_watch_source(
    library_id: int,
    payload: WatchSourceCreate,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _get_library(db, library_id)
    target = _watch_source_target(settings, payload.root_id, payload.subpath)
    try:
        await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"cannot create watch path: {exc}") from exc
    if not target.is_dir():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "watch path is not a directory")
    try:
        prefix = scanner.clean_rel(payload.target_prefix)
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    try:
        async with db.write() as session:
            row = LibraryWatchSource(
                library_id=library_id,
                path=str(target),
                label=payload.label.strip() or target.name or "watch",
                target_prefix=prefix,
                include_mode=payload.include_mode,
                recursive=bool(payload.recursive),
                delete_after_upload=bool(payload.delete_after_upload),
                completion_mode=payload.completion_mode,
                settle_seconds=int(payload.settle_seconds),
                enabled=bool(payload.enabled),
                last_error="",
            )
            session.add(row)
            await session.flush()
            await _ensure_library_dirs(session, library_id, prefix)
            out = _watch_source_out(row, settings)
    except IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "this watch path is already used") from exc
    return out


@router.patch("/watch-sources/{source_id}")
async def update_watch_source(
    source_id: int,
    payload: WatchSourceUpdate,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _source_or_404(db, source_id)
    target: Path | None = None
    if payload.root_id is not None or payload.subpath is not None:
        if not payload.root_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "root_id is required")
        target = _watch_source_target(settings, payload.root_id, payload.subpath or "")
        try:
            await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"cannot create watch path: {exc}") from exc
        if not target.is_dir():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "watch path is not a directory")
    try:
        async with db.write() as session:
            current = await session.get(LibraryWatchSource, source_id)
            if current is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "watch source not found")
            if target is not None:
                current.path = str(target)
            if payload.label is not None:
                current.label = payload.label.strip() or Path(current.path).name or "watch"
            if payload.target_prefix is not None:
                try:
                    current.target_prefix = scanner.clean_rel(payload.target_prefix)
                except scanner.PathError as exc:
                    raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
            if payload.include_mode is not None:
                current.include_mode = payload.include_mode
            if payload.recursive is not None:
                current.recursive = payload.recursive
            if payload.delete_after_upload is not None:
                current.delete_after_upload = payload.delete_after_upload
            if payload.completion_mode is not None:
                current.completion_mode = payload.completion_mode
            if payload.settle_seconds is not None:
                current.settle_seconds = int(payload.settle_seconds)
            if payload.enabled is not None:
                current.enabled = payload.enabled
            current.last_error = ""
            await session.flush()
            if payload.target_prefix is not None:
                await _ensure_library_dirs(
                    session, current.library_id, current.target_prefix
                )
            out = _watch_source_out(current, settings)
    except IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "this watch path is already used") from exc
    return out


@router.delete("/watch-sources/{source_id}")
async def delete_watch_source(
    source_id: int,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.write() as session:
        row = await session.get(LibraryWatchSource, source_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "watch source not found")
        await session.delete(row)
    return {"ok": True}


@router.patch("/libraries/{library_id}")
async def update_library(
    library_id: int,
    payload: LibraryUpdate,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.write() as session:
        row = await session.get(Library, library_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "library not found")
        if payload.name is not None:
            row.name = payload.name
        if payload.enabled is not None:
            row.enabled = payload.enabled
        if payload.writable is not None:
            row.writable = payload.writable
        if payload.watch_dir is not None:
            value = payload.watch_dir.strip()
            if not value:
                row.watch_dir = ""
                row.watch_enabled = False
            else:
                target = _watch_path(row, settings, value)
                try:
                    await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)
                except OSError as exc:
                    raise HTTPException(
                        status.HTTP_400_BAD_REQUEST,
                        f"cannot create watch_dir: {exc}",
                    ) from exc
                if not target.is_dir():
                    raise HTTPException(status.HTTP_400_BAD_REQUEST, "watch_dir is not a directory")
                row.watch_dir = str(target)
        if payload.watch_enabled is not None:
            row.watch_enabled = payload.watch_enabled
        if row.watch_enabled and not row.watch_dir:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "set watch_dir before enabling auto upload",
            )
        if payload.verify_mode is not None:
            row.verify_mode = _mode(payload.verify_mode)
        if payload.part_bytes is not None:
            row.part_bytes = _part_bytes(payload.part_bytes)
        await session.flush()
    counts, total = await _counts(db, library_id)
    return _library_out(row, counts, total)


async def _delete_telegram_channel(runtimes: RuntimeManager, row: Library) -> None:
    try:
        runtime = library_runtime(runtimes, row.account_id)
    except AccountMismatch as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    if runtime is None or runtime.client is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    client = runtime.client
    try:
        if row.channel_access_hash:
            peer = types.InputPeerChannel(int(row.channel_id), int(row.channel_access_hash))
        else:
            peer = await client.get_entity(types.PeerChannel(int(row.channel_id)))
        await client(functions.channels.DeleteChannelRequest(channel=peer))
    except (errors.ChannelInvalidError, errors.ChannelPrivateError):
        # Already gone: the desired end state is reached.
        return
    except errors.FloodError as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Telegram flood wait: {int(getattr(exc, 'seconds', 0) or 0)}s",
        ) from exc
    except errors.ChatAdminRequiredError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "the account is not allowed to delete this channel",
        ) from exc
    except errors.RPCError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"cannot delete Telegram channel: {exc}",
        ) from exc


@router.delete("/libraries/{library_id}")
async def delete_library(
    library_id: int,
    delete_channel: bool = True,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    async with db.read() as session:
        row = await session.get(Library, library_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "library not found")
        active = (
            await session.execute(
                select(func.count())
                .select_from(LibraryJob)
                .where(LibraryJob.library_id == library_id, LibraryJob.status.in_(ACTIVE_JOB_STATUSES))
            )
        ).scalar_one()
        if active:
            raise HTTPException(status.HTTP_409_CONFLICT, "stop or finish the running job first")
        if delete_channel and row.destination_id:
            routes = (
                await session.execute(
                    select(func.count())
                    .select_from(Route)
                    .where(Route.destination_id == row.destination_id)
                )
            ).scalar_one()
            other_libraries = (
                await session.execute(
                    select(func.count())
                    .select_from(Library)
                    .where(Library.destination_id == row.destination_id, Library.id != library_id)
                )
            ).scalar_one()
            if routes or other_libraries:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "channel is still used by routes or another library; detach it first or keep the channel",
                )
    channel_deleted = False
    if delete_channel:
        await _delete_telegram_channel(runtimes, row)
        channel_deleted = True
    async with db.write() as session:
        current = await session.get(Library, library_id)
        if current is None:
            return {"ok": True, "channel_deleted": channel_deleted}
        destination_id = current.destination_id
        file_ids = select(LibraryFile.id).where(LibraryFile.library_id == library_id)
        await session.execute(delete(LibraryPart).where(LibraryPart.file_id.in_(file_ids)))
        await session.execute(delete(LibraryFile).where(LibraryFile.library_id == library_id))
        await session.execute(delete(LibraryJob).where(LibraryJob.library_id == library_id))
        await session.execute(delete(LibraryDir).where(LibraryDir.library_id == library_id))
        await session.execute(delete(LibraryTraffic).where(LibraryTraffic.library_id == library_id))
        await session.delete(current)
        await session.flush()
        if channel_deleted and destination_id:
            routes = (
                await session.execute(
                    select(func.count()).select_from(Route).where(Route.destination_id == destination_id)
                )
            ).scalar_one()
            libraries = (
                await session.execute(
                    select(func.count()).select_from(Library).where(Library.destination_id == destination_id)
                )
            ).scalar_one()
            if not routes and not libraries:
                destination = await session.get(Destination, destination_id)
                if destination is not None:
                    await session.delete(destination)
    return {"ok": True, "channel_deleted": channel_deleted}


@router.get("/dav")
async def dav_status(
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.read() as session:
        row = await session.get(AppSetting, GLOBAL_TOKEN_KEY)
    value = dict(row.value or {}) if row is not None else {}
    return {
        "username": settings.library_dav_username,
        "url": "/dav/",
        "hint": str(value.get("hint") or ""),
        "enabled": bool(value.get("hash")),
        "write_enabled": bool(settings.library_write_enabled),
    }


@router.post("/dav-token")
async def rotate_global_token(
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    async with db.write() as session:
        row = await session.get(AppSetting, GLOBAL_TOKEN_KEY)
        if row is None:
            session.add(
                AppSetting(
                    key=GLOBAL_TOKEN_KEY,
                    value={"hash": digest, "hint": token[:6]},
                )
            )
        else:
            row.value = {"hash": digest, "hint": token[:6]}
            row.updated_at = now()
    return {
        "token": token,
        "username": settings.library_dav_username,
        "url": "/dav/",
        "hint": token[:6],
    }


@router.post("/libraries/{library_id}/token")
async def rotate_token(
    library_id: int,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    async with db.write() as session:
        row = await session.get(Library, library_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "library not found")
        row.dav_token_hash = digest
        row.dav_token_hint = token[:6]
        row.dav_enabled = True
    return {
        "token": token,
        "username": settings.library_dav_username,
        "url": f"/dav/{library_id}/",
        "hint": token[:6],
    }


@router.get("/libraries/{library_id}/stats")
async def library_stats(
    library_id: int,
    request: Request,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _get_library(db, library_id)
    counts, total = await _counts(db, library_id)
    async with db.read() as session:
        last_job = (
            await session.execute(
                select(LibraryJob)
                .where(LibraryJob.library_id == library_id)
                .order_by(LibraryJob.id.desc())
                .limit(1)
            )
        ).scalars().first()
        if last_job is not None:
            raw = (await session.execute(_cleanup_query([last_job.id]))).mappings().first()
            last_job._cleanup_counts = dict(raw) if raw is not None else {}
    cache = getattr(request.app.state, "library_cache", None)
    return {
        "files": counts,
        "bytes": total,
        "last_job": _job_out(last_job) if last_job is not None else None,
        "cache": cache.stats() if cache is not None else {},
    }


@router.get(
    "/libraries/{library_id}/read-diagnostics",
    response_model=ReadDiagnosticsResponse,
    response_model_exclude_none=False,
)
async def library_read_diagnostics(
    library_id: int,
    request: Request,
    account_id: int | None = Query(default=None, ge=0),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    library = await _get_library(db, library_id)
    actual_account_id = int(getattr(library, "account_id", 0) or 0)
    if account_id is not None and int(account_id) != actual_account_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "read diagnostics scope does not match library account")
    diagnostics = getattr(request.app.state, "read_diagnostics", None)
    if diagnostics is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "read diagnostics are unavailable")
    return diagnostics.snapshot(library.id, actual_account_id)


def _root_for(db: Database, settings: Settings, library_id: int, rel: str, root_id: str | None):
    try:
        if root_id:
            return scanner.find_root(settings.library_roots, root_id)
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    for root in settings.library_roots:
        if (root / rel).exists():
            return root
    raise HTTPException(status.HTTP_400_BAD_REQUEST, "root_id is required for this library")


def _archive_source_category(row: LibraryWatchSource) -> str:
    return source_category(
        str(row.path or ""),
        str(row.label or ""),
        str(row.target_prefix or ""),
    )


ARCHIVE_PENDING_MAX_SOURCES = 8
ARCHIVE_PENDING_MAX_ENTRIES = 2048
ARCHIVE_PENDING_TOTAL_ENTRIES = 4096
ARCHIVE_PENDING_TIME_SECONDS = 1.5
ARCHIVE_PENDING_CACHE_SECONDS = 30
ARCHIVE_PENDING_UNKNOWN_CACHE_SECONDS = 5
ARCHIVE_PENDING_CACHE_ENTRIES = 64
ARCHIVE_PENDING_MAX_INFLIGHT = 4
_ARCHIVE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="archive-scan")
_ARCHIVE_CACHE: OrderedDict[tuple[int, str, str, bool], dict] = OrderedDict()
_ARCHIVE_INFLIGHT: dict[tuple[int, str, str, bool], object] = {}
_ARCHIVE_LOCK = Lock()


def _archive_cache_get(key: tuple[int, str, str, bool]) -> dict | None:
    with _ARCHIVE_LOCK:
        cached = _ARCHIVE_CACHE.get(key)
        if cached is not None:
            _ARCHIVE_CACHE.move_to_end(key)
        return cached


def _archive_cache_put(key: tuple[int, str, str, bool], value: dict) -> None:
    with _ARCHIVE_LOCK:
        _ARCHIVE_CACHE[key] = value
        _ARCHIVE_CACHE.move_to_end(key)
        while len(_ARCHIVE_CACHE) > ARCHIVE_PENDING_CACHE_ENTRIES:
            _ARCHIVE_CACHE.popitem(last=False)


def _archive_clear_inflight(key: tuple[int, str, str, bool], token: object) -> None:
    with _ARCHIVE_LOCK:
        if _ARCHIVE_INFLIGHT.get(key) is token:
            _ARCHIVE_INFLIGHT.pop(key, None)


def _archive_pending_result(report: scanner.ScanReport, as_of: float) -> dict:
    items = list(report.items)
    truncated_by_files = len(items) > 500
    lower = items[:500] if truncated_by_files else items
    if report.root_state != "ok":
        state = "unavailable"
        reason = report.root_state
    elif report.complete and not truncated_by_files:
        state = "complete"
        reason = None
    elif report.time_exhausted:
        state = "truncated"
        reason = "time-budget"
    elif report.truncated or truncated_by_files:
        state = "truncated"
        reason = "file-limit" if truncated_by_files and not report.truncated else "entry-limit"
    elif report.errors > 0:
        state = "partial"
        reason = "read-error"
    else:
        state = "unknown"
        reason = "incomplete"
    complete = state == "complete"
    return {
        "pending_files": len(lower) if state != "unavailable" else None,
        "pending_bytes": sum(int(item.size) for item in lower) if state != "unavailable" else None,
        "pending_unknown": not complete,
        "pending_state": state,
        "pending_entries": int(report.entries_seen),
        "pending_truncated": bool(report.truncated or truncated_by_files),
        "pending_reason": reason,
        "pending_as_of": as_of,
        "pending_complete": complete,
        "pending_errors": int(report.errors),
    }


def _archive_scan_sync(
    key: tuple[int, str, str, bool],
    token: object,
    path: Path,
    include_mode: str,
    recursive: bool,
    max_entries: int,
    deadline: float,
) -> dict:
    try:
        report = scanner.scan_source_report(
            path,
            include_mode=include_mode,
            recursive=recursive,
            max_files=501,
            max_entries=max_entries,
            deadline=deadline,
        )
        result = _archive_pending_result(report, time.time())
    except Exception:
        result = {
            "pending_files": None,
            "pending_bytes": None,
            "pending_unknown": True,
            "pending_state": "unavailable",
            "pending_entries": 0,
            "pending_truncated": False,
            "pending_reason": "scan-error",
            "pending_as_of": time.time(),
            "pending_complete": False,
            "pending_errors": 1,
        }
    _archive_cache_put(key, result)
    _archive_clear_inflight(key, token)
    return result


def _archive_pending_from_cache(cached: dict, *, stale: bool = False, reason: str | None = None) -> dict:
    result = dict(cached)
    raw_as_of = cached.get("pending_as_of")
    if isinstance(raw_as_of, (int, float)):
        result["pending_as_of"] = utc_iso(datetime.fromtimestamp(float(raw_as_of), tz=timezone.utc))
    age = max(0, int(time.time() - float(raw_as_of or time.time())))
    result["pending_cache_age_seconds"] = age
    if stale:
        result["pending_state"] = "stale"
        result["pending_unknown"] = True
        result["pending_reason"] = reason or "stale-cache"
        result["pending_complete"] = False
    else:
        result["pending_reason"] = reason or cached.get("pending_reason")
    return result


async def _archive_pending(
    row: LibraryWatchSource,
    category: str,
    *,
    deadline: float | None = None,
    max_entries: int | None = None,
    source_index: int = 0,
    stats: dict | None = None,
) -> dict:
    stats = stats if isinstance(stats, dict) else {}
    if category != "fail":
        return {
            "pending_files": None,
            "pending_bytes": None,
            "pending_unknown": False,
            "pending_state": "not-applicable",
            "pending_entries": 0,
            "pending_truncated": False,
            "pending_reason": "category",
            "pending_as_of": None,
            "pending_cache_age_seconds": None,
            "pending_complete": False,
        }
    path = Path(row.path)
    mode = str(row.include_mode or "video")
    recursive = bool(row.recursive)
    key = (int(row.id), str(path), mode, recursive)
    now_ts = time.time()
    cached = _archive_cache_get(key)
    with _ARCHIVE_LOCK:
        in_flight = key in _ARCHIVE_INFLIGHT
    if cached is not None:
        ttl = (
            ARCHIVE_PENDING_CACHE_SECONDS
            if cached.get("pending_complete")
            else ARCHIVE_PENDING_UNKNOWN_CACHE_SECONDS
        )
        if now_ts - float(cached.get("pending_as_of") or 0) <= ttl:
            stats["cache_hits"] = int(stats.get("cache_hits") or 0) + 1
            return _archive_pending_from_cache(cached)
    if in_flight:
        stats["sources_skipped"] = int(stats.get("sources_skipped") or 0) + 1
        if cached is not None:
            return _archive_pending_from_cache(cached, stale=True, reason="scan-in-flight")
        return {
            "pending_files": None,
            "pending_bytes": None,
            "pending_unknown": True,
            "pending_state": "pending",
            "pending_entries": 0,
            "pending_truncated": False,
            "pending_reason": "scan-in-flight",
            "pending_as_of": None,
            "pending_cache_age_seconds": None,
            "pending_complete": False,
        }
    if source_index >= ARCHIVE_PENDING_MAX_SOURCES:
        stats["sources_skipped"] = int(stats.get("sources_skipped") or 0) + 1
        return {
            "pending_files": None,
            "pending_bytes": None,
            "pending_unknown": True,
            "pending_state": "unknown",
            "pending_entries": 0,
            "pending_truncated": False,
            "pending_reason": "source-limit",
            "pending_as_of": None,
            "pending_cache_age_seconds": None,
            "pending_complete": False,
        }
    if deadline is None or time.monotonic() >= deadline or (max_entries is not None and max_entries <= 0):
        stats["sources_skipped"] = int(stats.get("sources_skipped") or 0) + 1
        reason = "time-budget" if deadline is not None and time.monotonic() >= deadline else "entry-budget"
        if cached is not None:
            return _archive_pending_from_cache(cached, stale=True, reason=reason)
        return {
            "pending_files": None,
            "pending_bytes": None,
            "pending_unknown": True,
            "pending_state": "unknown",
            "pending_entries": 0,
            "pending_truncated": False,
            "pending_reason": reason,
            "pending_as_of": None,
            "pending_cache_age_seconds": None,
            "pending_complete": False,
        }
    budget_entries = min(ARCHIVE_PENDING_MAX_ENTRIES, max_entries if max_entries is not None else ARCHIVE_PENDING_MAX_ENTRIES)
    token = object()
    in_flight_reason: str | None = None
    with _ARCHIVE_LOCK:
        if key in _ARCHIVE_INFLIGHT:
            in_flight_reason = "scan-in-flight"
        elif len(_ARCHIVE_INFLIGHT) >= ARCHIVE_PENDING_MAX_INFLIGHT:
            in_flight_reason = "queue-limit"
        else:
            _ARCHIVE_INFLIGHT[key] = token
    if in_flight_reason is not None:
        stats["sources_skipped"] = int(stats.get("sources_skipped") or 0) + 1
        if cached is not None:
            return _archive_pending_from_cache(cached, stale=True, reason=in_flight_reason)
        return {
            "pending_files": None,
            "pending_bytes": None,
            "pending_unknown": True,
            "pending_state": "pending",
            "pending_entries": 0,
            "pending_truncated": False,
            "pending_reason": in_flight_reason,
            "pending_as_of": None,
            "pending_cache_age_seconds": None,
            "pending_complete": False,
        }
    remaining = max(0.05, float(deadline) - time.monotonic())
    try:
        future: Future = _ARCHIVE_EXECUTOR.submit(
            _archive_scan_sync,
            key,
            token,
            path,
            mode,
            recursive,
            budget_entries,
            min(float(deadline), time.monotonic() + remaining),
        )
    except Exception:
        _archive_clear_inflight(key, token)
        return {
            "pending_files": None,
            "pending_bytes": None,
            "pending_unknown": True,
            "pending_state": "unavailable",
            "pending_entries": 0,
            "pending_truncated": False,
            "pending_reason": "scan-submit-failed",
            "pending_as_of": None,
            "pending_cache_age_seconds": None,
            "pending_complete": False,
        }
    def _done(fut: Future) -> None:
        if fut.cancelled():
            _archive_clear_inflight(key, token)
            return
        try:
            fut.result()
        except Exception:
            _archive_cache_put(
                key,
                {
                    "pending_files": None,
                    "pending_bytes": None,
                    "pending_unknown": True,
                    "pending_state": "unavailable",
                    "pending_entries": 0,
                    "pending_truncated": False,
                    "pending_reason": "scan-error",
                    "pending_as_of": time.time(),
                    "pending_complete": False,
                    "pending_errors": 1,
                },
            )
        finally:
            _archive_clear_inflight(key, token)

    future.add_done_callback(_done)
    try:
        result = await asyncio.wait_for(asyncio.wrap_future(future), timeout=remaining)
    except (asyncio.TimeoutError, TimeoutError):
        stats["sources_skipped"] = int(stats.get("sources_skipped") or 0) + 1
        finished = _archive_cache_get(key)
        if finished is not None:
            return _archive_pending_from_cache(finished)
        return {
            "pending_files": None,
            "pending_bytes": None,
            "pending_unknown": True,
            "pending_state": "unknown",
            "pending_entries": 0,
            "pending_truncated": False,
            "pending_reason": "time-budget",
            "pending_as_of": None,
            "pending_cache_age_seconds": None,
            "pending_complete": False,
        }
    except Exception:
        _archive_clear_inflight(key, token)
        return {
            "pending_files": None,
            "pending_bytes": None,
            "pending_unknown": True,
            "pending_state": "unavailable",
            "pending_entries": 0,
            "pending_truncated": False,
            "pending_reason": "scan-error",
            "pending_as_of": None,
            "pending_cache_age_seconds": None,
            "pending_complete": False,
        }
    stats["sources_scanned"] = int(stats.get("sources_scanned") or 0) + 1
    stats["entries_seen"] = int(stats.get("entries_seen") or 0) + int(result.get("pending_entries") or 0)
    if result.get("pending_truncated"):
        stats["truncated"] = True
    result = dict(result)
    result["pending_as_of"] = utc_iso(datetime.fromtimestamp(float(result.get("pending_as_of") or time.time()), tz=timezone.utc))
    result["pending_cache_age_seconds"] = 0
    return result

def _archive_state(row: LibraryJob, cleanup: dict) -> tuple[str, str | None]:
    status = str(row.status or "")
    if status in ACTIVE_JOB_STATUSES:
        if status == LIB_JOB_PAUSED:
            return "paused", "job-paused"
        if status == LIB_JOB_QUEUED:
            return "queued", "job-queued"
        if status == LIB_JOB_SCANNING:
            return "scanning", "job-scanning"
        return "uploading", "job-running"
    if status == LIB_JOB_FAILED:
        return "failed", "job-failed"
    if status == LIB_JOB_CANCELLED:
        return "cancelled", "job-cancelled"
    if status != LIB_JOB_DONE:
        return "unknown", "job-status-unknown"
    manifest = _manifest_state_effective(row)
    if manifest == "sent":
        state = str(cleanup.get("state") or "unknown")
        mapping = {
            "complete": "complete",
            "partial": "partial",
            "waiting_cleanup": "waiting_cleanup",
            "waiting_verification": "verifying",
            "failed": "cleanup_failed",
            "retained": "retained",
            "historical_unknown": "historical_unknown",
            "unknown": "unknown",
            "no_source": "no_source",
            "empty": "empty",
            "mixed": "mixed",
        }
        return mapping.get(state, "unknown"), state
    if manifest == "failed":
        return "manifest_failed", "manifest-failed"
    if manifest in {"none", "pending"}:
        return "waiting_manifest", "manifest-" + manifest
    if manifest == "legacy_recorded":
        return "manifest_unknown", "manifest-legacy-recorded"
    return "manifest_unknown", "manifest-" + manifest


def _archive_watch_source_id(row: LibraryJob) -> int | None:
    options = getattr(row, "options_json", None)
    if not isinstance(options, dict):
        return None
    source = str(options.get("source") or "")
    watch_id = _job_option_int(row, "watch_source_id")
    source_id = _job_option_int(row, "source_id")
    if source == "watch":
        return watch_id or source_id
    if watch_id is not None:
        return watch_id
    return None


def _archive_job_category(row: LibraryJob, sid: int) -> str:
    options = getattr(row, "options_json", None)
    if not isinstance(options, dict):
        return "unknown"
    snapshot = options.get("source_snapshot")
    if not isinstance(snapshot, dict):
        return "unknown"
    try:
        snapshot_id = int(snapshot.get("id") or 0)
    except (TypeError, ValueError):
        snapshot_id = 0
    role = str(snapshot.get("role") or "")
    if snapshot_id == sid and role in {"fail", "finish", "other"}:
        return role
    return "unknown"


def _archive_job_out(row: LibraryJob, cleanup: dict) -> LibraryArchiveJobOut:
    return LibraryArchiveJobOut(
        id=row.id,
        library_id=row.library_id,
        status=row.status,
        kind=row.kind,
        total=int(row.total),
        done=int(row.done),
        failed=int(row.failed),
        bytes_total=int(row.bytes_total),
        bytes_done=int(row.bytes_done),
        manifest_state=str(row.manifest_state or "none"),
        manifest_state_effective=_manifest_state_effective(row),
        manifest_message_id=row.manifest_message_id,
        cleanup=LibraryJobCleanup(**cleanup),
        source_id=_job_option_int(row, "source_id"),
        watch_source_id=_job_option_int(row, "watch_source_id"),
        created_at=utc_iso(row.created_at),
        finished_at=utc_iso(row.finished_at),
    )


class ArchiveReviewIn(BaseModel):
    """Register or reopen one human review conclusion (never an archive action)."""

    kind: Literal["verified_unpublished", "failed_candidate", "cleanup_issue"] = "verified_unpublished"
    version_uuid: str = Field(default="", max_length=64)
    action: Literal["review", "reopen"] = "review"
    status: Literal["seen", "reviewed", "conflict"] = "seen"
    note: str = Field(default="", max_length=2000)
    expected_fingerprint: str = Field(min_length=64, max_length=64)
    expected_revision: int | None = Field(default=None, ge=0)


class RemoteProbeIn(BaseModel):
    version_uuid: str = Field(min_length=1, max_length=64)
    target_role: Literal["current", "candidate"] = "current"


class RemoteTargetIn(BaseModel):
    file_id: int = Field(ge=1)
    version_uuid: str = Field(min_length=1, max_length=64)
    target_role: Literal["current", "candidate"] = "current"


class RemoteProbePreviewIn(BaseModel):
    targets: list[RemoteTargetIn] = Field(min_length=1, max_length=5)


class RemoteProbeBatchTargetIn(RemoteTargetIn):
    binding: str = Field(min_length=16, max_length=64)


class RemoteProbeBatchIn(BaseModel):
    request_key: str = Field(
        min_length=8, max_length=80, pattern=r"^[A-Za-z0-9_.:-]+$"
    )
    targets: list[RemoteProbeBatchTargetIn] = Field(min_length=1, max_length=5)


class RemoteProbeLookupIn(BaseModel):
    targets: list[RemoteTargetIn] = Field(min_length=1, max_length=100)


class RemoteProbeCancelIn(BaseModel):
    reason: str = Field(default="", max_length=200)


class RemoteProbeOut(BaseModel):
    id: int
    library_id: int
    file_id: int
    file_name: str = ""
    rel_path: str = ""
    version_uuid: str
    target_role: str
    batch_id: str = ""
    account_id: int
    state: str
    result_code: str
    detail: str
    total_parts: int
    checked_parts: int
    failed_part: int | None
    retry_after_seconds: int | None
    created_at: str
    started_at: str | None
    finished_at: str | None
    expires_at: str | None = None
    requested_by: str
    cancelled_by: str = ""
    cancel_reason: str = ""
    reused: bool = False
    applicability: str | None = None
    bucket: str = ""
    wait_reason: str = ""
    queue_position: int | None = None
    can_cancel: bool = False
    expired: bool = False


class LatestRemoteProbeOut(BaseModel):
    version_uuid: str
    probe: RemoteProbeOut | None


class RemoteProbePreviewItem(BaseModel):
    file_id: int
    file_name: str
    rel_path: str
    version_uuid: str
    target_role: str
    total_parts: int
    eligible: bool
    action: str
    reason: str
    binding: str
    existing_active_id: int | None
    latest_probe: RemoteProbeOut | None


class RemoteProbePreviewOut(BaseModel):
    generated_at: str
    library_id: int
    targets: int
    total_parts: int
    new_targets: int
    reused_targets: int
    blocked_targets: int
    items: list[RemoteProbePreviewItem]


class RemoteProbeBatchOut(BaseModel):
    batch_id: str
    request_key: str
    created: bool
    requested: int
    created_count: int
    reused_count: int
    total_parts: int
    probes: list[RemoteProbeOut]


class RemoteProbeBatchCancelOut(BaseModel):
    batch_id: str
    cancelled: int
    expired: int
    running: int
    already: int
    probes: list[RemoteProbeOut]


class RemoteProbeLookupItem(BaseModel):
    file_id: int
    version_uuid: str
    target_role: str
    probe: RemoteProbeOut | None


class RemoteProbeLookupOut(BaseModel):
    items: list[RemoteProbeLookupItem]


class RemoteProbeSummaryOut(BaseModel):
    total: int
    waiting: int
    running: int
    active: int
    match: int
    mismatch: int
    unconfirmed: int
    stale: int
    cancelled: int
    expired: int


class RemoteProbeListOut(BaseModel):
    generated_at: str
    library_id: int
    summary: RemoteProbeSummaryOut
    filters: dict[str, str]
    pagination: dict[str, int | bool]
    items: list[RemoteProbeOut]


def _probe_target_key(file_id: int, version_uuid: str, target_role: str) -> tuple[int, str, str]:
    return (int(file_id), str(version_uuid or "").strip(), str(target_role or ""))


def _probe_keys_json(targets) -> list[list[object]]:
    return sorted(
        [
            [int(target.file_id), str(target.version_uuid or "").strip(), str(target.target_role)]
            for target in targets
        ],
        key=lambda row: (row[0], row[1], row[2]),
    )


def _probe_is_expired(row, current: datetime) -> bool:
    return (
        str(row.state or "") == "queued"
        and row.expires_at is not None
        and row.expires_at <= current
    )


def _probe_bucket(row, applicability: str | None, expired: bool) -> str:
    state = str(row.state or "")
    if state == "queued":
        return "expired" if expired else "waiting"
    if state in {"running", "cancelled", "expired"}:
        return state
    if state != "completed":
        return "unconfirmed"
    result = str(row.result_code or "")
    if applicability == "as_of":
        if result == "metadata_match":
            return "match"
        if result in {"missing", "mismatch"}:
            return "mismatch"
        if result == "target_changed":
            return "stale"
        return "unconfirmed"
    if applicability in {"stale", "invalid_target", "invalid_role"}:
        return "stale"
    return "unconfirmed"


async def _probe_file_labels(session, file_ids: list[int]) -> dict[int, tuple[str, str]]:
    ids = sorted({int(file_id) for file_id in file_ids if int(file_id or 0) > 0})
    if not ids:
        return {}
    rows = (
        await session.execute(
            select(LibraryFile.id, LibraryFile.name, LibraryFile.rel_path).where(
                LibraryFile.id.in_(ids)
            )
        )
    ).all()
    return {int(row.id): (str(row.name or ""), str(row.rel_path or "")) for row in rows}


async def _annotate_probe_rows(
    session,
    rows,
    *,
    library_id: int,
    runtimes=None,
) -> dict[int, dict]:
    """Attach read-only queue context and live applicability to probe rows."""
    by_id: dict[int, object] = {}
    for row in rows:
        if row is not None:
            by_id[int(row.id)] = row
    if not by_id:
        return {}
    current = now()

    blocking_job_id = await session.scalar(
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
    running_probe_id = await session.scalar(
        select(LibraryRemoteProbe.id)
        .where(LibraryRemoteProbe.state == "running")
        .order_by(LibraryRemoteProbe.id)
        .limit(1)
    )
    queued_rows = (
        await session.execute(
            select(LibraryRemoteProbe.id, LibraryRemoteProbe.expires_at)
            .where(LibraryRemoteProbe.state == "queued")
            .order_by(LibraryRemoteProbe.id)
        )
    ).all()
    live_queue_ids: list[int] = []
    for queued in queued_rows:
        if queued.expires_at is not None and queued.expires_at <= current:
            continue
        live_queue_ids.append(int(queued.id))
    queue_positions = {probe_id: idx + 1 for idx, probe_id in enumerate(live_queue_ids)}

    account_ids = sorted({int(row.account_id or 0) for row in by_id.values()})
    account_map: dict[int, object] = {}
    if account_ids:
        accounts = (
            await session.execute(
                select(Account.id, Account.paused, Account.flood_until).where(
                    Account.id.in_(account_ids)
                )
            )
        ).all()
        account_map = {int(row.id): row for row in accounts}

    labels = await _probe_file_labels(session, [int(row.file_id) for row in by_id.values()])
    meta: dict[int, dict] = {}
    for probe_id, row in by_id.items():
        expired = _probe_is_expired(row, current)
        applicability: str | None = None
        if str(row.state or "") == "completed":
            try:
                applicability = await remote_probe.classify_applicability(
                    session,
                    library_id=int(row.library_id),
                    file_id=int(row.file_id),
                    version_uuid=str(row.version_uuid or ""),
                    target_role=str(row.target_role or ""),
                    target_fingerprint=str(row.target_fingerprint or ""),
                )
            except Exception:
                applicability = "unknown"
        bucket = _probe_bucket(row, applicability, expired)
        wait_reason = ""
        position = queue_positions.get(probe_id)
        if str(row.state or "") == "queued":
            account = account_map.get(int(row.account_id or 0))
            if expired:
                wait_reason = "排队超过 30 分钟，尚未执行"
            elif account is None or bool(getattr(account, "paused", False)):
                wait_reason = "账号已暂停"
            elif getattr(account, "flood_until", None) is not None and account.flood_until > current:
                wait_reason = f"该账号限流至 {utc_iso(account.flood_until)}"
            elif runtimes is not None and not _probe_account_online(runtimes, int(row.account_id or 0)):
                wait_reason = "账号未连接"
            elif blocking_job_id is not None:
                wait_reason = f"等待上传/校验任务 #{int(blocking_job_id)}"
            elif running_probe_id is not None:
                ahead = max(0, int(position or 1) - 1)
                wait_reason = (
                    f"前面还有 {ahead} 项，正在执行另一项检查"
                    if ahead
                    else "正在执行另一项检查"
                )
            elif position is not None and position > 1:
                wait_reason = f"前面还有 {position - 1} 项"
            else:
                wait_reason = "等待执行"
        file_name, rel_path = labels.get(int(row.file_id), ("", ""))
        meta[probe_id] = {
            "expired": expired,
            "applicability": applicability,
            "bucket": bucket,
            "wait_reason": wait_reason,
            "queue_position": position if str(row.state or "") == "queued" and not expired else None,
            "can_cancel": str(row.state or "") == "queued" and not expired,
            "file_name": file_name,
            "rel_path": rel_path,
        }
    return meta


def _probe_account_online(runtimes, account_id: int) -> bool:
    try:
        runtime = library_runtime(runtimes, int(account_id))
    except Exception:
        return False
    return runtime is not None and getattr(runtime, "client", None) is not None


def _remote_probe_out(
    row,
    *,
    reused: bool = False,
    meta: dict | None = None,
    file_name: str = "",
    rel_path: str = "",
) -> RemoteProbeOut:
    meta = meta or {}
    state = str(row.state or "")
    return RemoteProbeOut(
        id=int(row.id),
        library_id=int(row.library_id),
        file_id=int(row.file_id),
        file_name=str(meta.get("file_name", file_name) or ""),
        rel_path=str(meta.get("rel_path", rel_path) or ""),
        version_uuid=str(row.version_uuid or ""),
        target_role=str(row.target_role or "current"),
        batch_id=str(getattr(row, "batch_id", "") or ""),
        account_id=int(row.account_id or 0),
        state=state,
        result_code=str(row.result_code or ""),
        detail=str(row.detail or ""),
        total_parts=int(row.total_parts or 0),
        checked_parts=int(row.checked_parts or 0),
        failed_part=row.failed_part,
        retry_after_seconds=row.retry_after_seconds,
        created_at=utc_iso(row.created_at) or "",
        started_at=utc_iso(row.started_at),
        finished_at=utc_iso(row.finished_at),
        expires_at=utc_iso(getattr(row, "expires_at", None)),
        requested_by=str(row.created_by_name or ""),
        cancelled_by=str(getattr(row, "cancelled_by_name", "") or ""),
        cancel_reason=str(getattr(row, "cancel_reason", "") or ""),
        reused=bool(reused),
        applicability=meta.get("applicability"),
        bucket=str(meta.get("bucket", "") or ""),
        wait_reason=str(meta.get("wait_reason", "") or ""),
        queue_position=meta.get("queue_position"),
        can_cancel=bool(meta.get("can_cancel", False)),
        expired=bool(meta.get("expired", False)) or state == "expired",
    )


async def _probe_out_map(
    session,
    rows,
    *,
    library_id: int,
    runtimes=None,
    reused_ids: set[int] | None = None,
    reused: bool = False,
) -> dict[int, RemoteProbeOut]:
    unique = {int(row.id): row for row in rows if row is not None}
    if not unique:
        return {}
    annotations = await _annotate_probe_rows(
        session, list(unique.values()), library_id=library_id, runtimes=runtimes
    )
    output: dict[int, RemoteProbeOut] = {}
    for probe_id, row in unique.items():
        should_reuse = bool(reused) or bool(reused_ids and probe_id in reused_ids)
        output[probe_id] = _remote_probe_out(
            row, reused=should_reuse, meta=annotations.get(probe_id)
        )
    return output


async def _probe_outputs(
    session,
    rows,
    *,
    library_id: int,
    runtimes=None,
    reused_ids: set[int] | None = None,
    reused: bool = False,
) -> list[RemoteProbeOut]:
    mapping = await _probe_out_map(
        session,
        rows,
        library_id=library_id,
        runtimes=runtimes,
        reused_ids=reused_ids,
        reused=reused,
    )
    return [mapping[int(row.id)] for row in rows if row is not None and int(row.id) in mapping]


def _probe_active_clause(current: datetime):
    """Queued rows past their TTL no longer occupy queue capacity or dedupe slots."""
    return or_(
        LibraryRemoteProbe.state == "running",
        and_(
            LibraryRemoteProbe.state == "queued",
            or_(
                LibraryRemoteProbe.expires_at.is_(None),
                LibraryRemoteProbe.expires_at > current,
            ),
        ),
    )


async def _active_probe_for_target(session, library_id: int, file_id: int, version_uuid: str, target_role: str, current: datetime | None = None):
    current = current or now()
    return (
        await session.execute(
            select(LibraryRemoteProbe)
            .where(
                LibraryRemoteProbe.library_id == library_id,
                LibraryRemoteProbe.file_id == file_id,
                LibraryRemoteProbe.version_uuid == version_uuid,
                LibraryRemoteProbe.target_role == target_role,
                _probe_active_clause(current),
            )
            .order_by(LibraryRemoteProbe.id.desc())
            .limit(1)
        )
    ).scalars().first()


async def _latest_probe_for_target(session, library_id: int, file_id: int, version_uuid: str, target_role: str):
    return (
        await session.execute(
            select(LibraryRemoteProbe)
            .where(
                LibraryRemoteProbe.library_id == library_id,
                LibraryRemoteProbe.file_id == file_id,
                LibraryRemoteProbe.version_uuid == version_uuid,
                LibraryRemoteProbe.target_role == target_role,
            )
            .order_by(LibraryRemoteProbe.id.desc())
            .limit(1)
        )
    ).scalars().first()


async def _probe_preview_core(session, library_id: int, targets) -> tuple[list[dict], int]:
    if len(targets) > remote_probe.BATCH_MAX_TARGETS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"每批最多 {remote_probe.BATCH_MAX_TARGETS} 个精确目标",
        )
    seen: set[tuple[int, str, str]] = set()
    for target in targets:
        key = _probe_target_key(target.file_id, target.version_uuid, target.target_role)
        if key in seen:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="同一批次中目标不能重复",
            )
        seen.add(key)

    labels = await _probe_file_labels(session, [int(t.file_id) for t in targets])
    items: list[dict] = []
    total_parts = 0
    for target in targets:
        file_id = int(target.file_id)
        version_uuid = str(target.version_uuid or "").strip()
        role = str(target.target_role)
        file_name, rel_path = labels.get(file_id, ("", ""))
        try:
            snapshot = await remote_probe.load_target(
                session,
                library_id=int(library_id),
                file_id=file_id,
                version_uuid=version_uuid,
                target_role=role,
            )
        except remote_probe.ProbeTargetError as exc:
            if exc.status_code == 409:
                latest = await _latest_probe_for_target(
                    session, library_id, file_id, version_uuid, role
                )
                items.append({
                    "file_id": file_id,
                    "file_name": file_name,
                    "rel_path": rel_path,
                    "version_uuid": version_uuid,
                    "target_role": role,
                    "snapshot": None,
                    "total_parts": 0,
                    "eligible": False,
                    "action": "blocked",
                    "reason": exc.message,
                    "binding": "",
                    "existing_active": None,
                    "existing_active_id": None,
                    "latest": latest,
                })
                continue
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        total_parts += len(snapshot.parts)
        items.append({
            "file_id": file_id,
            "file_name": file_name,
            "rel_path": rel_path or snapshot.rel_path,
            "version_uuid": version_uuid,
            "target_role": role,
            "snapshot": snapshot,
            "total_parts": len(snapshot.parts),
            "eligible": False,
            "action": "blocked",
            "reason": "",
            "binding": "",
            "existing_active": None,
            "existing_active_id": None,
            "latest": None,
        })
    if total_parts > remote_probe.BATCH_MAX_PARTS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"本批目标共 {total_parts} 个分片，最多 {remote_probe.BATCH_MAX_PARTS} 个",
        )

    count_rows = (
        await session.execute(
            select(LibraryRemoteProbe.account_id, func.count())
            .where(_probe_active_clause(now()))
            .group_by(LibraryRemoteProbe.account_id)
        )
    ).all()
    account_counts = {int(row.account_id): int(row[1]) for row in count_rows}
    global_active = sum(account_counts.values())
    pending_account: dict[int, int] = {}
    pending_global = 0
    current = now()

    for item in items:
        snapshot = item["snapshot"]
        if snapshot is None:
            continue
        file_id = int(item["file_id"])
        version_uuid = str(item["version_uuid"])
        role = str(item["target_role"])
        account_id = int(snapshot.account_id)
        latest = await _latest_probe_for_target(
            session, library_id, file_id, version_uuid, role
        )
        active = await _active_probe_for_target(
            session, library_id, file_id, version_uuid, role, current
        )
        item["latest"] = latest
        if active is not None:
            item["existing_active"] = active
            item["existing_active_id"] = int(active.id)
            if str(active.target_fingerprint or "") == snapshot.fingerprint:
                item["eligible"] = True
                item["action"] = "reuse"
                item["reason"] = "已有相同目标绑定的等待或运行中检查，将复用该检查"
                item["binding"] = remote_probe.preview_binding(
                    library_id, snapshot, "reuse", int(active.id)
                )
            else:
                item["eligible"] = False
                item["action"] = "blocked"
                item["reason"] = "该目标已有不同绑定的活动检查，请等待完成或取消后重新确认"
            continue

        if (
            latest is not None
            and str(latest.state or "") == "completed"
            and latest.finished_at is not None
        ):
            age = (current - latest.finished_at).total_seconds()
            if 0 <= age < remote_probe.COOLDOWN_SECONDS:
                item["reason"] = "刚完成一次检查，请稍候再重新发起"
                continue
        pending_for_account = int(pending_account.get(account_id, 0))
        if int(account_counts.get(account_id, 0)) + pending_for_account >= remote_probe.PER_ACCOUNT_ACTIVE_LIMIT:
            item["reason"] = (
                f"该账号已有 {int(account_counts.get(account_id, 0)) + pending_for_account} 项等待或检查中，"
                f"最多同时保留 {remote_probe.PER_ACCOUNT_ACTIVE_LIMIT} 项"
            )
            continue
        if global_active + pending_global >= remote_probe.MAX_GLOBAL_ACTIVE:
            item["reason"] = f"检查队列已满（最多 {remote_probe.MAX_GLOBAL_ACTIVE} 项等待或运行中）"
            continue
        item["eligible"] = True
        item["action"] = "create"
        item["binding"] = remote_probe.preview_binding(
            library_id, snapshot, "create", None
        )
        pending_account[account_id] = pending_for_account + 1
        pending_global += 1
    return items, total_parts


async def _probe_batch_record(session, library_id: int, request_key: str):
    return (
        await session.execute(
            select(LibraryRemoteProbeBatch).where(
                LibraryRemoteProbeBatch.library_id == library_id,
                LibraryRemoteProbeBatch.request_key == request_key,
            )
        )
    ).scalars().first()


async def _probe_batch_existing(
    session,
    library_id: int,
    request_key: str,
    expected_keys: list[list[object]],
    requested: int,
    runtimes=None,
) -> RemoteProbeBatchOut | None:
    record = await _probe_batch_record(session, library_id, request_key)
    if record is None:
        return None
    try:
        stored_keys = json.loads(record.target_keys_json or "[]")
    except (TypeError, ValueError):
        stored_keys = []
    if stored_keys != expected_keys:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="request_key 已被其他目标集合使用，请重新预览后使用新的 request_key",
        )
    try:
        probe_ids = [int(item) for item in json.loads(record.probe_ids_json or "[]")]
    except (TypeError, ValueError):
        probe_ids = []
    rows = []
    if probe_ids:
        found = (
            await session.execute(
                select(LibraryRemoteProbe).where(
                    LibraryRemoteProbe.id.in_(probe_ids),
                    LibraryRemoteProbe.library_id == library_id,
                )
            )
        ).scalars().all()
        by_id = {int(row.id): row for row in found}
        rows = [by_id[probe_id] for probe_id in probe_ids if probe_id in by_id]
    outputs = await _probe_outputs(
        session,
        rows,
        library_id=library_id,
        runtimes=runtimes,
        reused_ids=set(probe_ids),
    )
    return RemoteProbeBatchOut(
        batch_id=request_key,
        request_key=request_key,
        created=False,
        requested=requested,
        created_count=0,
        reused_count=len(rows),
        total_parts=sum(int(row.total_parts or 0) for row in rows),
        probes=outputs,
    )


@router.post(
    "/libraries/{library_id}/remote-probes/preview",
    response_model=RemoteProbePreviewOut,
)
async def preview_remote_probes(
    library_id: int,
    payload: RemoteProbePreviewIn,
    request: Request,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Validate exact targets and preview the batch without writing or calling Telegram."""
    await _get_library(db, library_id)
    runtimes = getattr(request.app.state, "runtimes", None)
    async with db.read() as session:
        items, total_parts = await _probe_preview_core(session, library_id, payload.targets)
        rows = []
        for item in items:
            if item.get("latest") is not None:
                rows.append(item["latest"])
            if item.get("existing_active") is not None:
                rows.append(item["existing_active"])
        outputs = await _probe_out_map(session, rows, library_id=library_id, runtimes=runtimes)
        out_items: list[RemoteProbePreviewItem] = []
        for item in items:
            latest = item.get("latest")
            latest_out = outputs.get(int(latest.id)) if latest is not None else None
            out_items.append(
                RemoteProbePreviewItem(
                    file_id=int(item["file_id"]),
                    file_name=str(item.get("file_name") or ""),
                    rel_path=str(item.get("rel_path") or ""),
                    version_uuid=str(item["version_uuid"]),
                    target_role=str(item["target_role"]),
                    total_parts=int(item["total_parts"]),
                    eligible=bool(item["eligible"]),
                    action=str(item["action"]),
                    reason=str(item["reason"] or ""),
                    binding=str(item["binding"] or ""),
                    existing_active_id=item.get("existing_active_id"),
                    latest_probe=latest_out,
                )
            )
        return RemoteProbePreviewOut(
            generated_at=utc_iso(now()) or "",
            library_id=int(library_id),
            targets=len(out_items),
            total_parts=int(total_parts),
            new_targets=sum(1 for item in out_items if item.action == "create"),
            reused_targets=sum(1 for item in out_items if item.action == "reuse"),
            blocked_targets=sum(1 for item in out_items if item.action == "blocked"),
            items=out_items,
        )


@router.post(
    "/libraries/{library_id}/remote-probes/batches",
    response_model=RemoteProbeBatchOut,
)
async def create_remote_probe_batch(
    library_id: int,
    payload: RemoteProbeBatchIn,
    request: Request,
    db: Database = Depends(get_db),
    user=Depends(current_user),
):
    """Confirm one small batch atomically; replays with the same key are idempotent."""
    await _get_library(db, library_id)
    request_key = str(payload.request_key)
    expected_keys = _probe_keys_json(payload.targets)
    runtimes = getattr(request.app.state, "runtimes", None)
    notify = False
    result: RemoteProbeBatchOut | None = None
    async with db.write() as session:
        existing = await _probe_batch_existing(
            session, library_id, request_key, expected_keys, len(payload.targets), runtimes
        )
        if existing is not None:
            return existing

        items, _total_parts = await _probe_preview_core(session, library_id, payload.targets)
        by_key = {
            _probe_target_key(item["file_id"], item["version_uuid"], item["target_role"]): item
            for item in items
        }
        for target in payload.targets:
            key = _probe_target_key(target.file_id, target.version_uuid, target.target_role)
            item = by_key.get(key)
            if item is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="目标校验结果缺失，请重新预览确认",
                )
            if not item["eligible"]:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=item["reason"] or "目标当前不可检查，请重新预览确认",
                )
            if str(item["binding"]) != str(target.binding):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="预览已过期或目标绑定/队列容量已变化，请重新预览确认",
                )

        created_at = now()
        expires_at = created_at + timedelta(seconds=remote_probe.QUEUE_TTL_SECONDS)
        created_rows: list[LibraryRemoteProbe] = []
        ordered_rows: list[LibraryRemoteProbe] = []
        reused_ids: set[int] = set()
        record = LibraryRemoteProbeBatch(
            library_id=int(library_id),
            request_key=request_key,
            target_keys_json=json.dumps(expected_keys, separators=(",", ":"), ensure_ascii=True),
            probe_ids_json="[]",
            created_by=int(user.id),
            created_by_name=str(user.username or ""),
        )
        try:
            async with session.begin_nested():
                session.add(record)
                pending_ids: list[int | None] = []
                for target in payload.targets:
                    key = _probe_target_key(target.file_id, target.version_uuid, target.target_role)
                    item = by_key[key]
                    if item["action"] == "reuse":
                        active = item["existing_active"]
                        ordered_rows.append(active)
                        reused_ids.add(int(active.id))
                        pending_ids.append(int(active.id))
                        continue
                    snapshot = item["snapshot"]
                    probe = LibraryRemoteProbe(
                        library_id=int(library_id),
                        file_id=int(target.file_id),
                        version_uuid=str(target.version_uuid or "").strip(),
                        target_role=str(target.target_role),
                        batch_id=request_key,
                        account_id=int(snapshot.account_id),
                        state="queued",
                        result_code="",
                        detail="等待执行；若已有上传或校验任务会先等其结束",
                        total_parts=len(snapshot.parts),
                        checked_parts=0,
                        layout_hash=snapshot.layout_hash,
                        target_fingerprint=snapshot.fingerprint,
                        attempt_count=0,
                        created_by=int(user.id),
                        created_by_name=str(user.username or ""),
                        expires_at=expires_at,
                    )
                    session.add(probe)
                    created_rows.append(probe)
                    ordered_rows.append(probe)
                    pending_ids.append(None)
                await session.flush()
                resolved_ids: list[int] = []
                created_iter = iter(created_rows)
                for value in pending_ids:
                    resolved_ids.append(
                        int(value) if value is not None else int(next(created_iter).id)
                    )
                record.probe_ids_json = json.dumps(resolved_ids, separators=(",", ":"))
                await session.flush()
        except IntegrityError:
            existing = await _probe_batch_existing(
                session, library_id, request_key, expected_keys, len(payload.targets), runtimes
            )
            if existing is not None:
                return existing
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="目标或请求键已被其他批次占用，请重新预览确认",
            ) from None

        outputs = await _probe_outputs(
            session,
            ordered_rows,
            library_id=library_id,
            runtimes=runtimes,
            reused_ids=reused_ids,
        )
        result = RemoteProbeBatchOut(
            batch_id=request_key,
            request_key=request_key,
            created=True,
            requested=len(payload.targets),
            created_count=len(created_rows),
            reused_count=len(reused_ids),
            total_parts=sum(int(row.total_parts or 0) for row in ordered_rows),
            probes=outputs,
        )
        notify = bool(created_rows)
    if notify:
        worker = getattr(request.app.state, "library_worker", None)
        if worker is not None and hasattr(worker, "notify_probe"):
            worker.notify_probe()
    return result


@router.post(
    "/libraries/{library_id}/remote-probes/batches/{batch_id}/cancel",
    response_model=RemoteProbeBatchCancelOut,
)
async def cancel_remote_probe_batch(
    library_id: int,
    batch_id: str,
    payload: RemoteProbeCancelIn,
    request: Request,
    db: Database = Depends(get_db),
    user=Depends(current_user),
):
    """Cancel only still-queued probes created by this exact batch."""
    await _get_library(db, library_id)
    runtimes = getattr(request.app.state, "runtimes", None)
    reason = str(payload.reason or "").strip()
    async with db.write() as session:
        record = await _probe_batch_record(session, library_id, batch_id)
        rows = (
            await session.execute(
                select(LibraryRemoteProbe)
                .where(
                    LibraryRemoteProbe.library_id == library_id,
                    LibraryRemoteProbe.batch_id == batch_id,
                )
                .order_by(LibraryRemoteProbe.id)
            )
        ).scalars().all()
        if record is None and not rows:
            raise HTTPException(status_code=404, detail="remote probe batch not found")
        current = now()
        cancelled = expired = running = already = 0
        who = str(user.username or "")
        for row in rows:
            state = str(row.state or "")
            if state == "queued":
                if row.expires_at is not None and row.expires_at <= current:
                    row.state = "expired"
                    row.result_code = "expired"
                    row.detail = "排队已超过 30 分钟，尚未开始远端检查"
                    row.finished_at = current
                    expired += 1
                else:
                    row.state = "cancelled"
                    row.result_code = "cancelled"
                    row.detail = "已由操作者取消排队" + (f"：{reason}" if reason else "")
                    row.cancelled_by_name = who
                    row.cancel_reason = reason
                    row.finished_at = current
                    cancelled += 1
            elif state == "running":
                running += 1
            elif state in {"cancelled", "expired"}:
                already += 1
        await session.flush()
        outputs = await _probe_outputs(session, rows, library_id=library_id, runtimes=runtimes)
        return RemoteProbeBatchCancelOut(
            batch_id=batch_id,
            cancelled=cancelled,
            expired=expired,
            running=running,
            already=already,
            probes=outputs,
        )


@router.post(
    "/libraries/{library_id}/remote-probes/{probe_id}/cancel",
    response_model=RemoteProbeOut,
)
async def cancel_remote_probe(
    library_id: int,
    probe_id: int,
    payload: RemoteProbeCancelIn,
    request: Request,
    db: Database = Depends(get_db),
    user=Depends(current_user),
):
    """Cancel one still-queued probe; running/completed probes stay immutable."""
    await _get_library(db, library_id)
    runtimes = getattr(request.app.state, "runtimes", None)
    reason = str(payload.reason or "").strip()
    async with db.write() as session:
        probe = (
            await session.execute(
                select(LibraryRemoteProbe).where(
                    LibraryRemoteProbe.id == probe_id,
                    LibraryRemoteProbe.library_id == library_id,
                )
            )
        ).scalars().first()
        if probe is None:
            raise HTTPException(status_code=404, detail="remote probe not found")
        current = now()
        state = str(probe.state or "")
        if state == "queued":
            if probe.expires_at is not None and probe.expires_at <= current:
                probe.state = "expired"
                probe.result_code = "expired"
                probe.detail = "排队已超过 30 分钟，尚未开始远端检查"
                probe.finished_at = current
            else:
                probe.state = "cancelled"
                probe.result_code = "cancelled"
                probe.detail = "已由操作者取消排队" + (f"：{reason}" if reason else "")
                probe.cancelled_by_name = str(user.username or "")
                probe.cancel_reason = reason
                probe.finished_at = current
            await session.flush()
        elif state not in {"cancelled", "expired"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="检查已开始或已结束，不能取消",
            )
        outputs = await _probe_outputs(session, [probe], library_id=library_id, runtimes=runtimes)
        return outputs[0]


@router.post(
    "/libraries/{library_id}/remote-probes/lookup",
    response_model=RemoteProbeLookupOut,
)
async def lookup_remote_probes(
    library_id: int,
    payload: RemoteProbeLookupIn,
    request: Request,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Read latest saved probes for exact targets; never writes or calls Telegram."""
    await _get_library(db, library_id)
    runtimes = getattr(request.app.state, "runtimes", None)
    async with db.read() as session:
        rows: list[tuple[RemoteTargetIn, object | None]] = []
        for target in payload.targets:
            probe = await _latest_probe_for_target(
                session,
                int(library_id),
                int(target.file_id),
                str(target.version_uuid or "").strip(),
                str(target.target_role),
            )
            rows.append((target, probe))
        outputs = await _probe_out_map(
            session,
            [probe for _target, probe in rows if probe is not None],
            library_id=library_id,
            runtimes=runtimes,
        )
        return RemoteProbeLookupOut(
            items=[
                RemoteProbeLookupItem(
                    file_id=int(target.file_id),
                    version_uuid=str(target.version_uuid or "").strip(),
                    target_role=str(target.target_role),
                    probe=outputs.get(int(probe.id)) if probe is not None else None,
                )
                for target, probe in rows
            ]
        )


@router.get(
    "/libraries/{library_id}/remote-probes",
    response_model=RemoteProbeListOut,
)
async def list_remote_probes(
    library_id: int,
    request: Request,
    status_filter: Literal[
        "all", "waiting", "running", "active", "match", "mismatch",
        "unconfirmed", "stale", "cancelled", "expired",
    ] = Query(default="all", alias="status"),
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Unified remote-probe queue/history view, read-only and DB-backed."""
    await _get_library(db, library_id)
    runtimes = getattr(request.app.state, "runtimes", None)
    async with db.read() as session:
        rows = (
            await session.execute(
                select(LibraryRemoteProbe)
                .where(LibraryRemoteProbe.library_id == library_id)
                .order_by(LibraryRemoteProbe.id.desc())
            )
        ).scalars().all()
        outputs = await _probe_out_map(session, rows, library_id=library_id, runtimes=runtimes)
        summary = {
            "total": len(rows),
            "waiting": 0, "running": 0, "active": 0, "match": 0, "mismatch": 0,
            "unconfirmed": 0, "stale": 0, "cancelled": 0, "expired": 0,
        }
        for output in outputs.values():
            bucket = output.bucket
            if bucket in summary:
                summary[bucket] += 1
            if bucket in {"waiting", "running"}:
                summary["active"] += 1
        needle = str(q or "").strip().lower()
        filtered: list[RemoteProbeOut] = []
        for row in rows:
            output = outputs.get(int(row.id))
            if output is None:
                continue
            bucket = output.bucket
            if status_filter == "active":
                matches_status = bucket in {"waiting", "running"}
            elif status_filter == "all":
                matches_status = True
            else:
                matches_status = bucket == status_filter
            if not matches_status:
                continue
            if needle:
                fields = (
                    output.file_name, output.rel_path, output.version_uuid,
                    output.batch_id, output.requested_by, output.detail,
                )
                if not any(needle in str(field or "").lower() for field in fields):
                    continue
            filtered.append(output)
        page = filtered[offset:offset + limit]
        return RemoteProbeListOut(
            generated_at=utc_iso(now()) or "",
            library_id=int(library_id),
            summary=RemoteProbeSummaryOut(**summary),
            filters={"status": status_filter, "q": str(q or "")},
            pagination={
                "limit": limit,
                "offset": offset,
                "total": len(filtered),
                "has_more": offset + limit < len(filtered),
            },
            items=page,
        )


@router.get("/libraries/{library_id}/exceptions")
async def list_library_exceptions(
    library_id: int,
    group: Literal["files", "versions"] = Query(default="files"),
    kind: Literal[
        "all",
        "verified_unpublished",
        "failed_candidate",
        "cleanup_issue",
        "historical_unknown",
    ] = Query(default="all"),
    scope: Literal["open", "active", "history", "reviewed", "all"] = Query(default="open"),
    review: Literal["", "all", "pending", "reviewed", "stale", "seen", "conflict", "reopened"] = Query(default=""),
    q: str = Query(default="", max_length=200),
    job_id: int | None = Query(default=None, ge=1),
    sort: Literal["recent", "name", "job", "size"] = Query(default="recent"),
    candidate_state: Literal["", "verified", "failed"] = Query(default=""),
    manifest_evidence: Literal["", "member", "conflict", "pointer", "none"] = Query(default=""),
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Library-scoped archive exception workbench.

    The default ``group=files`` returns one row per logical file, with candidate
    versions nested and never merged or deleted.  ``group=versions`` preserves
    the flat 056 API for older clients.
    """
    await _get_library(db, library_id)
    async with db.read() as session:
        if group == "files":
            groups, filtered, summary = await library_exceptions.collect_groups(
                session, library_id, kind=kind, scope=scope, q=q, job_id=job_id,
                sort=sort, review=review, candidate_state=candidate_state,
                manifest_evidence=manifest_evidence,
            )
            page = groups[offset : offset + limit]
            total = len(groups)
            payload_items = page
            matched_items = len(filtered)
        else:
            filtered, summary = await library_exceptions.collect_version_view(
                session, library_id, kind=kind, scope=scope, q=q, job_id=job_id,
                sort=sort, review=review, candidate_state=candidate_state,
                manifest_evidence=manifest_evidence,
            )
            total = len(filtered)
            payload_items = filtered[offset : offset + limit]
            groups = None
            matched_items = len(filtered)
    return {
        "generated_at": summary["generated_at"],
        "library_id": library_id,
        "view": group,
        "summary": summary,
        "filters": {
            "group": group, "kind": kind, "scope": scope, "review": review, "q": q,
            "job_id": job_id, "sort": sort, "candidate_state": candidate_state,
            "manifest_evidence": manifest_evidence,
        },
        "pagination": {
            "limit": limit, "offset": offset, "total": total,
            "matched_candidates": matched_items,
            "has_more": offset + limit < total,
        },
        "items": payload_items,
    }


@router.post(
    "/libraries/{library_id}/entries/{file_id}/remote-probes",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=RemoteProbeOut,
)
async def create_remote_probe(
    library_id: int,
    file_id: int,
    payload: RemoteProbeIn,
    request: Request,
    db: Database = Depends(get_db),
    user=Depends(current_user),
):
    """Queue one exact-version metadata-only Telegram probe (legacy single entry)."""
    await _get_library(db, library_id)
    version_uuid = str(payload.version_uuid or "").strip()
    runtimes = getattr(request.app.state, "runtimes", None)
    async with db.write() as session:
        try:
            snapshot = await remote_probe.load_target(
                session, library_id=library_id, file_id=file_id,
                version_uuid=version_uuid, target_role=payload.target_role,
            )
        except remote_probe.ProbeTargetError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        active = await _active_probe_for_target(
            session, library_id, file_id, version_uuid, payload.target_role
        )
        if active is not None:
            if str(active.target_fingerprint or "") == snapshot.fingerprint:
                return (await _probe_outputs(session, [active], library_id=library_id, runtimes=runtimes, reused=True))[0]
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="该目标已有不同绑定的活动检查，请等待完成或取消后重新确认",
            )
        account_active = int(
            await session.scalar(
                select(func.count()).select_from(LibraryRemoteProbe).where(
                    LibraryRemoteProbe.account_id == snapshot.account_id,
                    _probe_active_clause(now()),
                )
            ) or 0
        )
        if account_active >= remote_probe.PER_ACCOUNT_ACTIVE_LIMIT:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"该账号最多同时保留 {remote_probe.PER_ACCOUNT_ACTIVE_LIMIT} 项等待或检查中任务",
            )
        active_count = int(
            await session.scalar(
                select(func.count()).select_from(LibraryRemoteProbe).where(
                    _probe_active_clause(now())
                )
            ) or 0
        )
        if active_count >= remote_probe.MAX_GLOBAL_ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="远端检查队列已满，请稍后再试",
            )
        latest = await _latest_probe_for_target(
            session, library_id, file_id, version_uuid, payload.target_role
        )
        if latest is not None and latest.state == "completed" and latest.finished_at is not None:
            age = (now() - latest.finished_at).total_seconds()
            if 0 <= age < remote_probe.COOLDOWN_SECONDS:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="刚完成一次检查，请稍候再重新发起",
                )
        current = now()
        probe = LibraryRemoteProbe(
            library_id=library_id,
            file_id=file_id,
            version_uuid=version_uuid,
            target_role=payload.target_role,
            batch_id=uuid.uuid4().hex,
            account_id=snapshot.account_id,
            state="queued",
            result_code="",
            detail="等待执行；若已有上传或校验任务会先等其结束",
            total_parts=len(snapshot.parts),
            checked_parts=0,
            layout_hash=snapshot.layout_hash,
            target_fingerprint=snapshot.fingerprint,
            attempt_count=0,
            created_by=int(user.id),
            created_by_name=str(user.username or ""),
            expires_at=current + timedelta(seconds=remote_probe.QUEUE_TTL_SECONDS),
        )
        try:
            async with session.begin_nested():
                session.add(probe)
                await session.flush()
        except IntegrityError:
            active = await _active_probe_for_target(
                session, library_id, file_id, version_uuid, payload.target_role
            )
            if active is not None and str(active.target_fingerprint or "") == snapshot.fingerprint:
                return (await _probe_outputs(session, [active], library_id=library_id, runtimes=runtimes, reused=True))[0]
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="该目标已有不同绑定的活动检查，请等待完成或取消后重新确认",
            ) from None
        out = (await _probe_outputs(session, [probe], library_id=library_id, runtimes=runtimes))[0]
    worker = getattr(request.app.state, "library_worker", None)
    if worker is not None and hasattr(worker, "notify_probe"):
        worker.notify_probe()
    return out


@router.get(
    "/libraries/{library_id}/entries/{file_id}/remote-probes/latest",
    response_model=LatestRemoteProbeOut,
)
async def get_latest_remote_probe(
    library_id: int,
    file_id: int,
    request: Request,
    version_uuid: str = Query(..., min_length=1, max_length=64),
    target_role: Literal["current", "candidate"] | None = Query(default=None),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Return the persisted latest probe for one exact version; never calls Telegram."""
    runtimes = getattr(request.app.state, "runtimes", None)
    async with db.read() as session:
        file_row = (
            await session.execute(
                select(LibraryFile).where(
                    LibraryFile.id == file_id,
                    LibraryFile.library_id == library_id,
                    LibraryFile.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if file_row is None:
            raise HTTPException(status_code=404, detail="file not found in library")
        version = (
            await session.execute(
                select(LibraryFileVersion).where(
                    LibraryFileVersion.file_id == file_id,
                    LibraryFileVersion.version_uuid == version_uuid,
                )
            )
        ).scalar_one_or_none()
        if version is None:
            raise HTTPException(status_code=404, detail="exact version not found")
        query = select(LibraryRemoteProbe).where(
            LibraryRemoteProbe.library_id == library_id,
            LibraryRemoteProbe.file_id == file_id,
            LibraryRemoteProbe.version_uuid == version_uuid,
        )
        if target_role is not None:
            query = query.where(LibraryRemoteProbe.target_role == target_role)
        probe = (
            await session.execute(query.order_by(LibraryRemoteProbe.id.desc()).limit(1))
        ).scalars().first()
        out = None
        if probe is not None:
            outputs = await _probe_outputs(
                session, [probe], library_id=library_id, runtimes=runtimes
            )
            out = outputs[0]
        return LatestRemoteProbeOut(version_uuid=version_uuid, probe=out)


@router.get(
    "/libraries/{library_id}/entries/{file_id}/remote-probes/{probe_id}",
    response_model=RemoteProbeOut,
)
async def get_remote_probe(
    library_id: int,
    file_id: int,
    probe_id: int,
    request: Request,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Return one persisted exact-version probe; never calls Telegram."""
    runtimes = getattr(request.app.state, "runtimes", None)
    async with db.read() as session:
        file_row = (
            await session.execute(
                select(LibraryFile.id).where(
                    LibraryFile.id == file_id,
                    LibraryFile.library_id == library_id,
                    LibraryFile.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if file_row is None:
            raise HTTPException(status_code=404, detail="file not found in library")
        probe = (
            await session.execute(
                select(LibraryRemoteProbe).where(
                    LibraryRemoteProbe.id == probe_id,
                    LibraryRemoteProbe.library_id == library_id,
                    LibraryRemoteProbe.file_id == file_id,
                )
            )
        ).scalar_one_or_none()
        if probe is None:
            raise HTTPException(status_code=404, detail="remote probe not found for this file")
        outputs = await _probe_outputs(
            session, [probe], library_id=library_id, runtimes=runtimes
        )
        return outputs[0]


@router.get("/libraries/{library_id}/exceptions/export")
async def export_library_exceptions(
    library_id: int,
    group: Literal["files", "versions"] = Query(default="files"),
    kind: Literal[
        "all", "verified_unpublished", "failed_candidate", "cleanup_issue", "historical_unknown",
    ] = Query(default="all"),
    scope: Literal["open", "active", "history", "reviewed", "all"] = Query(default="open"),
    review: Literal["", "all", "pending", "reviewed", "stale", "seen", "conflict", "reopened"] = Query(default=""),
    q: str = Query(default="", max_length=200),
    job_id: int | None = Query(default=None, ge=1),
    sort: Literal["recent", "name", "job", "size"] = Query(default="recent"),
    candidate_state: Literal["", "verified", "failed"] = Query(default=""),
    manifest_evidence: Literal["", "member", "conflict", "pointer", "none"] = Query(default=""),
    file_id: int | None = Query(default=None, ge=1),
    format: Literal["csv", "json"] = Query(default="csv"),
    limit: int = Query(default=5000, ge=1, le=10000),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Sanitized read-only export; refuses to silently truncate a large scope."""
    await _get_library(db, library_id)
    async with db.read() as session:
        if group == "files":
            groups, _filtered, summary = await library_exceptions.collect_groups(
                session, library_id, kind=kind, scope=scope, q=q, job_id=job_id,
                sort=sort, review=review, candidate_state=candidate_state,
                manifest_evidence=manifest_evidence,
            )
            selected = groups
            if file_id is not None:
                selected = [g for g in groups if int(g["file_id"]) == file_id]
            if len(selected) > limit:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"export matches {len(selected)} files; narrow filters or raise limit (max 10000)",
                )
            rows = library_exceptions.export_group_rows(selected, sanitize=format == "csv")
            matched = len(selected)
        else:
            filtered, summary = await library_exceptions.collect_version_view(
                session, library_id, kind=kind, scope=scope, q=q, job_id=job_id,
                sort=sort, review=review, candidate_state=candidate_state,
                manifest_evidence=manifest_evidence,
            )
            if file_id is not None:
                filtered = [i for i in filtered if int(i["file_id"]) == file_id]
            if len(filtered) > limit:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"export matches {len(filtered)} versions; narrow filters or raise limit (max 10000)",
                )
            rows = library_exceptions.export_rows(filtered, sanitize=format == "csv")
            matched = len(filtered)
    scope_label = f"library-{library_id}-{group}-{kind}-{scope}-{matched}"
    if format == "json":
        body = json.dumps(
            {
                "generated_at": utc_iso(now()), "library_id": library_id,
                "filters": {
                    "group": group, "kind": kind, "scope": scope, "review": review,
                    "q": q, "job_id": job_id, "sort": sort,
                    "candidate_state": candidate_state, "manifest_evidence": manifest_evidence,
                    "file_id": file_id,
                },
                "total": matched, "items": rows,
            },
            ensure_ascii=False, indent=2,
        )
        return Response(
            content=body, media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="library-{library_id}-exceptions.json"',
                "X-Export-Rows": str(matched),
                "X-Export-Scope": scope_label,
            },
        )
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    fields = list(rows[0].keys()) if rows else list(library_exceptions.export_group_rows([])[0].keys() if group == "files" else library_exceptions.export_rows([{}])[0].keys())
    writer.writerow(fields)
    for row in rows:
        writer.writerow([
            json.dumps(row.get(field), ensure_ascii=False)
            if isinstance(row.get(field), (list, dict))
            else row.get(field)
            for field in fields
        ])
    return Response(
        content=buffer.getvalue(), media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="library-{library_id}-exceptions.csv"',
            "X-Export-Rows": str(matched),
            "X-Export-Scope": scope_label,
        },
    )


@router.get("/libraries/{library_id}/exceptions/{file_id}")
async def get_library_exception(
    library_id: int,
    file_id: int,
    version_uuid: str = Query(default="", max_length=64),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Version-level read-only review plan and evidence for one exception."""
    await _get_library(db, library_id)
    async with db.read() as session:
        detail = await library_exceptions.exception_detail(session, library_id, file_id, version_uuid)
    if detail is None:
        raise HTTPException(status_code=404, detail="exception file or version not found")
    return detail


@router.post("/libraries/{library_id}/exceptions/{file_id}/reviews")
async def review_library_exception(
    library_id: int,
    file_id: int,
    payload: ArchiveReviewIn,
    db: Database = Depends(get_db),
    user=Depends(current_user),
):
    """Append a human review conclusion; never publish, retry or delete."""
    await _get_library(db, library_id)
    from sqlalchemy import select as sa_select

    from app.db.models import LibraryArchiveReview, LibraryArchiveReviewEvent

    async with db.write() as session:
        file_row = (await session.execute(
            sa_select(LibraryFile).where(LibraryFile.id == file_id, LibraryFile.library_id == library_id, LibraryFile.deleted_at.is_(None))
        )).scalar_one_or_none()
        if file_row is None:
            raise HTTPException(status_code=404, detail="exception file not found")
        items = await library_exceptions.collect_file_exceptions(session, library_id, file_id)
        def _review_target(i):
            if int(i["file_id"]) != file_id or i["kind"] != payload.kind:
                return False
            if payload.kind == "cleanup_issue":
                return True
            return str(i.get("candidate_version_uuid") or "") == payload.version_uuid

        item = next((i for i in items if _review_target(i)), None)
        if item is None:
            raise HTTPException(status_code=404, detail="exception target or version not found")
        if item["kind"] == "historical_unknown":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="historical evidence unknown is retained for traceability and cannot be manually reviewed",
            )
        current_fp = str(item.get("evidence_fingerprint") or "")
        if payload.expected_fingerprint != current_fp:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "EVIDENCE_CHANGED", "message": "证据已变化，请刷新后重新登记", "current_fingerprint": current_fp},
            )
        issue_key = library_exceptions._issue_key(item)
        review = (await session.execute(
            sa_select(LibraryArchiveReview).where(
                LibraryArchiveReview.library_id == library_id,
                LibraryArchiveReview.file_id == file_id,
                LibraryArchiveReview.issue_key == issue_key,
            )
        )).scalar_one_or_none()
        if payload.expected_revision is not None and int(review.revision if review is not None else 0) != payload.expected_revision:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "REVIEW_CHANGED", "message": "核查结论已被更新，请刷新", "current_revision": int(review.revision or 0) if review else 0},
            )
        now = datetime.now(timezone.utc)
        changed = True
        if payload.action == "reopen":
            if review is None:
                raise HTTPException(status_code=404, detail="review not found")
            if str(review.status) == "reopened":
                changed = False
            else:
                review.status = "reopened"
                # Reopening keeps the prior human note; history records the event.
                review.revision = int(review.revision or 0) + 1
                review.reviewer_id = int(user.id)
                review.reviewer_name = str(user.username or "")
                review.reopened_at = now
                review.evidence_fingerprint = current_fp
                session.add(LibraryArchiveReviewEvent(
                    review_id=review.id, library_id=library_id, file_id=file_id,
                    issue_key=issue_key, action="reopen", status="reopened",
                    note=payload.note, evidence_fingerprint=current_fp,
                    revision=review.revision, reviewer_id=int(user.id),
                    reviewer_name=str(user.username or ""),
                ))
        else:
            if payload.status == "reviewed":
                # A conclusion is a human statement about the local index, not
                # a remote readability assertion.
                pass
            if review is not None and review.evidence_fingerprint == current_fp and str(review.status) == payload.status and (review.note or "") == payload.note:
                changed = False  # idempotent repeat click
            else:
                action_name = "create" if review is None else "change"
                if review is None:
                    review = LibraryArchiveReview(
                        library_id=library_id, file_id=file_id, issue_key=issue_key,
                        target_kind=payload.kind, version_uuid=payload.version_uuid,
                        status=payload.status, note=payload.note,
                        evidence_fingerprint=current_fp, revision=1,
                        reviewer_id=int(user.id), reviewer_name=str(user.username or ""),
                        reviewed_at=now if payload.status == "reviewed" else None,
                    )
                    session.add(review)
                    await session.flush()
                else:
                    review.status = payload.status
                    review.note = payload.note
                    review.revision = int(review.revision or 0) + 1
                    review.reviewer_id = int(user.id)
                    review.reviewer_name = str(user.username or "")
                    review.evidence_fingerprint = current_fp
                    if payload.status == "reviewed":
                        review.reviewed_at = now
                    review.reopened_at = None
                session.add(LibraryArchiveReviewEvent(
                    review_id=review.id, library_id=library_id, file_id=file_id,
                    issue_key=issue_key, action=action_name, status=payload.status,
                    note=payload.note, evidence_fingerprint=current_fp,
                    revision=int(review.revision or 0), reviewer_id=int(user.id),
                    reviewer_name=str(user.username or ""),
                ))
        await session.flush()
        return {
            "ok": True,
            "library_id": library_id,
            "file_id": file_id,
            "issue_key": issue_key,
            "evidence_fingerprint": current_fp,
            "review": {
                "id": int(review.id), "status": str(review.status), "note": review.note or "",
                "revision": int(review.revision or 0), "reviewer_name": review.reviewer_name or "",
                "evidence_fingerprint": review.evidence_fingerprint,
                "created_at": utc_iso(review.created_at), "updated_at": utc_iso(review.updated_at),
            },
            "action": payload.action,
            "changed": changed,
        }


@router.get(
    "/libraries/{library_id}/archive-receipts",
    response_model=LibraryArchiveOut,
)
async def list_archive_receipts(
    library_id: int,
    source_id: int | None = Query(default=None, ge=1),
    category: Literal["fail", "finish", "other", "unknown"] | None = None,
    hours: int = Query(default=168, ge=1, le=720),
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0, le=1000),
    anchor_id: int | None = Query(default=None, ge=1),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _get_library(db, library_id)
    if anchor_id is not None and offset:
        raise HTTPException(
            status_code=400, detail="anchor_id and offset cannot be combined"
        )
    cutoff = now() - timedelta(hours=hours)
    options_col = LibraryJob.options_json
    sid_expr = func.coalesce(
        func.json_extract(options_col, "$.watch_source_id"),
        func.json_extract(options_col, "$.source_id"),
    )
    watch_expr = or_(
        func.json_extract(options_col, "$.source") == "watch",
        func.json_extract(options_col, "$.watch_source_id").is_not(None),
    )
    snapshot_id_expr = func.json_extract(options_col, "$.source_snapshot.id")
    snapshot_role_expr = case(
        (snapshot_id_expr == sid_expr, func.json_extract(options_col, "$.source_snapshot.role")),
        else_=None,
    )
    conditions = [
        LibraryJob.library_id == library_id,
        watch_expr,
        LibraryJob.created_at.is_not(None),
        LibraryJob.created_at >= cutoff,
    ]
    if source_id is not None:
        conditions.append(sid_expr == source_id)
    if category is not None:
        if category == "unknown":
            conditions.append(
                or_(
                    snapshot_role_expr.is_(None),
                    snapshot_role_expr.notin_(("fail", "finish", "other")),
                )
            )
        else:
            conditions.append(snapshot_role_expr == category)
    count_conditions = list(conditions)
    if anchor_id is not None:
        conditions.append(LibraryJob.id < anchor_id)
    async with db.read() as session:
        source_rows = list(
            (
                await session.execute(
                    select(LibraryWatchSource)
                    .where(LibraryWatchSource.library_id == library_id)
                    .order_by(LibraryWatchSource.id)
                )
            ).scalars().all()
        )
        total = int(
            (
                await session.execute(
                    select(func.count()).select_from(LibraryJob).where(*count_conditions)
                )
            ).scalar_one()
        )
        job_rows = list(
            (
                await session.execute(
                    select(LibraryJob)
                    .where(*conditions)
                    .order_by(LibraryJob.id.desc())
                    .offset(offset)
                    .limit(limit + 1)
                )
            ).scalars().all()
        )
        queued_map: dict[int, tuple[int, int]] = {}
        source_ids = [int(row.id) for row in source_rows]
        if source_ids:
            queued_rows = await session.execute(
                select(
                    LibraryFile.watch_source_id,
                    func.count(),
                    func.coalesce(func.sum(LibraryFile.size), 0),
                )
                .where(
                    LibraryFile.library_id == library_id,
                    LibraryFile.watch_source_id.in_(source_ids),
                    LibraryFile.status.in_(
                        ("pending", "hashing", "uploading", "verifying")
                    ),
                )
                .group_by(LibraryFile.watch_source_id)
            )
            for sid, count, size in queued_rows:
                queued_map[int(sid)] = (int(count or 0), int(size or 0))
    has_more = len(job_rows) > limit
    page = job_rows[:limit]
    sources: list[LibraryArchiveSourceOut] = []
    source_map: dict[int, LibraryWatchSource] = {}
    pending_applicable = category in (None, "fail")
    deadline = time.monotonic() + ARCHIVE_PENDING_TIME_SECONDS
    scan_stats: dict = {
        "entries_seen": 0,
        "sources_scanned": 0,
        "sources_skipped": 0,
        "cache_hits": 0,
        "truncated": False,
    }
    fail_index = 0
    for row in source_rows:
        source_map[int(row.id)] = row
        source_category = _archive_source_category(row)
        pending = {
            "pending_files": None,
            "pending_bytes": None,
            "pending_unknown": False,
            "pending_state": "not-applicable",
            "pending_entries": 0,
            "pending_truncated": False,
            "pending_reason": "category",
            "pending_as_of": None,
            "pending_cache_age_seconds": None,
            "pending_complete": False,
        }
        if (
            pending_applicable
            and source_category == "fail"
            and (source_id is None or int(row.id) == source_id)
        ):
            remaining_entries = max(0, ARCHIVE_PENDING_TOTAL_ENTRIES - int(scan_stats["entries_seen"]))
            pending = await _archive_pending(
                row,
                source_category,
                deadline=deadline,
                max_entries=remaining_entries,
                source_index=fail_index,
                stats=scan_stats,
            )
            fail_index += 1
        queued_files, queued_bytes = queued_map.get(int(row.id), (0, 0))
        sources.append(
            LibraryArchiveSourceOut(
                id=int(row.id),
                label=safe_source_label(str(row.label or ""), int(row.id)),
                category=source_category,
                enabled=bool(row.enabled),
                completion_mode=str(row.completion_mode or "marker"),
                delete_after_upload=bool(row.delete_after_upload),
                pending_files=pending["pending_files"],
                pending_bytes=pending["pending_bytes"],
                pending_unknown=bool(pending["pending_unknown"]),
                pending_state=str(pending["pending_state"]),
                pending_entries=int(pending.get("pending_entries") or 0),
                pending_truncated=bool(pending.get("pending_truncated")),
                pending_reason=pending.get("pending_reason"),
                pending_as_of=pending.get("pending_as_of"),
                pending_cache_age_seconds=pending.get("pending_cache_age_seconds"),
                pending_complete=bool(pending.get("pending_complete")),
                queued_files=queued_files,
                queued_bytes=queued_bytes,
                last_scan_at=utc_iso(row.last_scan_at),
                last_error="error" if row.last_error else None,
            )
        )

    cleanup_rows: dict[int, dict] = {}
    if page:
        async with db.read() as session:
            result = await session.execute(_cleanup_query([row.id for row in page]))
            for raw in result.mappings():
                cleanup_rows[int(raw["job_id"])] = dict(raw)

    items: list[LibraryArchiveItemOut] = []
    for row in page:
        sid = _archive_watch_source_id(row)
        if sid is None:
            continue
        source = source_map.get(sid)
        cleanup = _cleanup_receipt(row, cleanup_rows.get(int(row.id)))
        state, reason = _archive_state(row, cleanup)
        items.append(
            LibraryArchiveItemOut(
                job=_archive_job_out(row, cleanup),
                source_id=sid,
                source_label=(
                    safe_source_label(str(source.label or ""), int(source.id))
                    if source is not None
                    else None
                ),
                source_category=_archive_job_category(row, sid),
                source_exists=source is not None,
                archive_state=state,
                state_reason=reason,
            )
        )

    fail_sources = [
        source
        for source in sources
        if source.category == "fail" and (source_id is None or source.id == source_id)
    ]
    if not pending_applicable:
        pending_files = None
        pending_bytes = None
        pending_unknown = False
        pending_state = "unknown"
    elif not fail_sources:
        pending_files = None
        pending_bytes = None
        pending_unknown = True
        pending_state = "no-source"
    else:
        pending_known = [source for source in fail_sources if source.pending_files is not None]
        pending_unknown = any(source.pending_unknown for source in fail_sources)
        pending_files = sum(int(source.pending_files or 0) for source in pending_known) if pending_known else None
        pending_bytes = sum(int(source.pending_bytes or 0) for source in pending_known) if pending_known else None
        if pending_unknown:
            pending_state = "unknown"
        elif all(source.pending_state == "complete" for source in fail_sources):
            pending_state = "complete"
        elif any(source.pending_state in {"partial", "truncated"} for source in fail_sources):
            pending_state = "partial"
        else:
            pending_state = "unknown"

    if not pending_applicable:
        scan_state = "unknown"
    elif not fail_sources:
        scan_state = "no-source"
    elif any(
        source.pending_state in {"unknown", "unavailable", "stale", "pending"}
        for source in fail_sources
    ):
        scan_state = "unknown"
    elif all(source.pending_state == "complete" for source in fail_sources):
        scan_state = "complete"
    else:
        scan_state = "partial"
    cache_ages = [
        int(source.pending_cache_age_seconds)
        for source in fail_sources
        if source.pending_cache_age_seconds is not None
    ]
    pending_scan = LibraryArchivePendingScanOut(
        state=scan_state,
        entries_seen=int(scan_stats["entries_seen"]),
        entry_budget=ARCHIVE_PENDING_TOTAL_ENTRIES,
        source_limit=ARCHIVE_PENDING_MAX_SOURCES,
        sources_scanned=int(scan_stats["sources_scanned"]),
        sources_skipped=int(scan_stats["sources_skipped"]),
        cache_hits=int(scan_stats["cache_hits"]),
        max_cache_age_seconds=max(cache_ages) if cache_ages else None,
        time_budget_ms=int(ARCHIVE_PENDING_TIME_SECONDS * 1000),
        truncated=bool(scan_stats["truncated"]),
    )
    return LibraryArchiveOut(
        library_id=library_id,
        generated_at=utc_iso(now()),
        items=items,
        total=total,
        shown=len(items),
        truncated=has_more or total > len(items),
        sources=sources,
        pending_files=pending_files,
        pending_bytes=pending_bytes,
        pending_unknown=pending_unknown,
        pending_state=pending_state,
        window_hours=hours,
        source_filter=source_id,
        category_filter=category,
        has_more=has_more,
        next_anchor_id=int(page[-1].id) if has_more and page else None,
        query_complete=True,
        pending_scan=pending_scan,
    )


@router.post("/jobs", status_code=status.HTTP_201_CREATED)
async def create_job(
    payload: JobCreate,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    if payload.kind not in JOB_KINDS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown job kind")
    await _get_library(db, payload.library_id)
    try:
        root = scanner.find_root(settings.library_roots, payload.root_id)
        paths = [scanner.clean_rel(item) for item in payload.paths if scanner.clean_rel(item)]
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    options = {}
    if payload.verify_mode is not None:
        options["verify_mode"] = _mode(payload.verify_mode)
    async with db.write() as session:
        job = LibraryJob(
            library_id=payload.library_id,
            kind=payload.kind,
            root=str(root),
            paths_json=paths,
            options_json=options or None,
            status=LIB_JOB_QUEUED,
            next_run_at=now(),
        )
        session.add(job)
        await session.flush()
        out = _job_out(job)
    return out


@router.get("/jobs", response_model=LibraryJobsOut)
async def list_jobs(
    library_id: int,
    limit: int = 50,
    offset: int = 0,
    anchor_id: int | None = None,
    status_filter: JobStatusFilter | None = Query(None, alias="status"),
    kind_filter: JobKindFilter | None = Query(None, alias="kind"),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Return one bounded page and the total for the same library.

    ``id`` is the only sort key. Callers that need stable later pages pass the
    newest id from their first page as ``anchor_id``; the page set is then
    frozen below that id while new jobs are created. The total is intentionally
    scoped to ``library_id`` (and to the anchor when present) and comes from the
    same read transaction as the page; it is not a global count.
    """
    page_limit = max(1, min(int(limit), 200))
    page_offset = max(0, int(offset))
    where = LibraryJob.library_id == library_id
    if anchor_id is not None:
        # Freeze the set at the newest id seen on the first page. New jobs
        # inserted while the operator is paging must not shift later pages.
        where = where & (LibraryJob.id <= anchor_id)
    if status_filter is not None:
        where = where & (LibraryJob.status == status_filter)
    if kind_filter is not None:
        where = where & (LibraryJob.kind == kind_filter)
    async with db.read() as session:
        total = int(
            (await session.scalar(select(func.count()).select_from(LibraryJob).where(where)))
            or 0
        )
        rows = list(
            (
                await session.scalars(
                    select(LibraryJob)
                    .where(where)
                    .order_by(LibraryJob.id.desc())
                    .offset(page_offset)
                    .limit(page_limit)
                )
            ).all()
        )
        job_ids = [int(row.id) for row in rows]
        cleanup_counts: dict[int, dict] = {}
        if job_ids:
            for raw in (await session.execute(_cleanup_query(job_ids))).mappings():
                cleanup_counts[int(raw["job_id"])] = dict(raw)
        for row in rows:
            row._cleanup_counts = cleanup_counts.get(int(row.id), {})
    return {
        "items": [_job_out(row) for row in rows],
        "total": total,
        "limit": page_limit,
        "offset": page_offset,
    }


LIFECYCLE_SNAPSHOT_PATH = Path(
    os.environ.get("LIBRARY_LIFECYCLE_SNAPSHOT", "/opt/tg-copy/data/runtime/lifecycle.json")
)
LIFECYCLE_MAX_BYTES = 512 * 1024
LIFECYCLE_STALE_SECONDS = 900


def _lifecycle_iso(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        stamp = int(value)
    except (TypeError, ValueError):
        return None
    if stamp <= 0:
        return None
    try:
        return utc_iso(datetime.fromtimestamp(stamp, tz=timezone.utc))
    except (OverflowError, OSError, ValueError):
        return None


def _read_regular_bounded(path: Path, limit: int) -> bytes | None:
    """Read one regular file without following symlinks or blocking on FIFOs."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat_module.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        chunks: list[bytes] = []
        total = 0
        while total <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > limit:
            return None
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


LIFECYCLE_MAX_JOBS = 300
LIFECYCLE_MAX_TIME = 4_102_444_800  # 2100-01-01, rejects overflow and far-future values
LIFECYCLE_ORGANIZE_STATES = {"confirmed", "ambiguous", "unknown"}
LIFECYCLE_ORGANIZE_EVIDENCE = {
    "missing-identity",
    "amane-unavailable",
    "missing-task",
    "amane-task-links",
    "amane-mismatch",
    "missing",
    "identity-limit",
    "links-truncated",
}


def _lifecycle_time(value: object) -> int | None:
    if type(value) is not int or value < 0 or value > LIFECYCLE_MAX_TIME:
        return None
    return value


def _validate_lifecycle_snapshot(raw: object) -> dict | None:
    if not isinstance(raw, dict) or type(raw.get("schema_version")) is not int:
        return None
    if raw.get("schema_version") != 1:
        return None
    generated = _lifecycle_time(raw.get("generated_at"))
    if generated is None or generated <= 0:
        return None
    collection = raw.get("collection")
    if collection is not None:
        if not isinstance(collection, dict) or type(collection.get("ok")) is not bool:
            return None
        if collection.get("error") is not None and not isinstance(collection.get("error"), str):
            return None
        if type(collection.get("truncated")) is not bool:
            return None
        for key in ("rows", "limit", "window_days"):
            if type(collection.get(key)) is not int or collection.get(key) < 0:
                return None
    jobs = raw.get("jobs")
    if not isinstance(jobs, list) or len(jobs) > LIFECYCLE_MAX_JOBS:
        return None
    seen: set[int] = set()
    time_keys = (
        "accepted_at",
        "baseline_observed_at",
        "probe_at",
        "completed_at",
        "handoff_at",
        "job_created_at",
        "manifest_sent_at",
        "source_cleanup_at",
    )
    for item in jobs:
        if not isinstance(item, dict):
            return None
        job_id = item.get("job_id")
        if type(job_id) is not int or job_id <= 0 or job_id in seen:
            return None
        seen.add(job_id)
        hash_value = item.get("torrent_hash")
        generation = item.get("generation")
        if (
            not isinstance(hash_value, str)
            or len(hash_value) != 40
            or any(c not in "0123456789abcdefABCDEF" for c in hash_value)
            or type(generation) is not int
            or generation <= 0
            or generation > LIFECYCLE_MAX_TIME
        ):
            return None
        times: dict[str, int] = {}
        for key in time_keys:
            value = item.get(key, 0)
            parsed = _lifecycle_time(value)
            if parsed is None:
                return None
            times[key] = parsed
        chain = [
            times["accepted_at"],
            times["probe_at"],
            times["completed_at"],
            times["handoff_at"],
        ]
        present = [value for value in chain if value > 0]
        if present != sorted(present):
            return None
        if times["job_created_at"] and times["handoff_at"] and times["job_created_at"] < times["handoff_at"]:
            return None
        if times["manifest_sent_at"] and times["job_created_at"] and times["manifest_sent_at"] < times["job_created_at"]:
            return None
        if times["source_cleanup_at"] and times["job_created_at"] and times["source_cleanup_at"] < times["job_created_at"]:
            return None
        covered = item.get("covered_files")
        total = item.get("total_files")
        if covered is not None or total is not None:
            if (
                type(covered) is not int
                or type(total) is not int
                or covered < 0
                or total <= 0
                or covered > total
            ):
                return None
            if item.get("coverage") not in {"complete", "partial", "unknown"}:
                return None
        organize = item.get("organize")
        if organize is None:
            continue
        if not isinstance(organize, dict):
            return None
        state = organize.get("state")
        evidence = organize.get("evidence")
        at = _lifecycle_time(organize.get("at", 0))
        if (
            state not in LIFECYCLE_ORGANIZE_STATES
            or evidence not in LIFECYCLE_ORGANIZE_EVIDENCE
            or at is None
        ):
            return None
        if state == "confirmed" and (evidence != "amane-task-links" or at <= 0):
            return None
    return raw


def _load_lifecycle_snapshot() -> tuple[dict | None, str]:
    try:
        raw_bytes = _read_regular_bounded(LIFECYCLE_SNAPSHOT_PATH, LIFECYCLE_MAX_BYTES)
    except OSError:
        return None, "missing"
    if raw_bytes is None:
        return None, "missing" if not LIFECYCLE_SNAPSHOT_PATH.exists() else "invalid"
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "invalid"
    validated = _validate_lifecycle_snapshot(raw)
    if validated is None:
        return None, "invalid"
    return validated, "ok"

def _lifecycle_stage(
    key: str,
    state: str,
    at: str | None,
    evidence: str,
    detail: str | None = None,
) -> LibraryLifecycleStageOut:
    allowed = {
        "confirmed", "unknown", "ambiguous", "not_applicable", "stale", "failed", "processing"
    }
    return LibraryLifecycleStageOut(
        key=key,
        state=state if state in allowed else "unknown",
        at=at,
        evidence=evidence,
        detail=detail,
    )


def _job_lifecycle(
    row: LibraryJob,
    cleanup: dict,
    cleanup_at: str | None,
    snapshot: dict | None,
    snapshot_state: str,
) -> LibraryLifecycleOut:
    options = row.options_json if isinstance(row.options_json, dict) else {}
    raw_origin = options.get("origin") if isinstance(options.get("origin"), dict) else None
    kind = str(raw_origin.get("kind") or "") if isinstance(raw_origin, dict) else ""
    watch_job = bool(options.get("source") == "watch" or options.get("watch_source_id"))
    validated: dict | None = None
    amane_validated: dict | None = None
    invalid_origin = False
    if kind == "ambiguous":
        origin_label = "ambiguous"
    elif kind == "qb-handoff":
        validated = normalize_origin_payload(raw_origin, require_files=False)
        if validated is None:
            origin_label = "unknown"
            invalid_origin = True
        elif validated["covered_files"] < validated["total_files"]:
            origin_label = "partial"
        else:
            origin_label = "qb-handoff"
    elif kind == "amane-bundle":
        amane_validated = normalize_amane_origin(raw_origin)
        if amane_validated is None:
            origin_label = "unknown"
            invalid_origin = True
        elif amane_validated["covered_files"] < amane_validated["total_files"]:
            origin_label = "partial"
        else:
            origin_label = "amane-bundle"
    elif raw_origin:
        origin_label = "unknown"
        invalid_origin = True
    elif watch_job:
        origin_label = "unknown"
    else:
        origin_label = "none"

    notes: list[str] = []
    generated_at = utc_iso(now()) or ""
    if row.kind != "upload":
        stages = [
            _lifecycle_stage(
                "job_created",
                "confirmed" if row.created_at is not None else "unknown",
                utc_iso(row.created_at),
                "job-db",
            )
        ]
        if row.status == LIB_JOB_DONE:
            execution_state, execution_at = "confirmed", utc_iso(row.finished_at)
        elif row.status == LIB_JOB_FAILED:
            execution_state, execution_at = "failed", utc_iso(row.finished_at)
        elif row.status in {LIB_JOB_QUEUED, LIB_JOB_SCANNING, LIB_JOB_RUNNING, LIB_JOB_PAUSED}:
            execution_state, execution_at = "processing", None
        else:
            execution_state, execution_at = "unknown", None
        stages.append(
            _lifecycle_stage(
                "execution", execution_state, execution_at, "job-db", f"任务类型：{row.kind}"
            )
        )
        notes.append("非上传任务不适用九阶段生命周期")
        return LibraryLifecycleOut(
            job_id=int(row.id),
            generated_at=generated_at,
            snapshot_at=None,
            snapshot_state="not_applicable",
            origin="none",
            hash_short=None,
            stages=stages,
            notes=notes,
        )

    hash_short: str | None = None
    full_hash = ""
    generation = 0
    origin_completed = 0
    origin_handoff = 0
    amane_ids = bool(amane_validated)
    if validated is not None:
        full_hash = validated["torrent_hash"]
        generation = validated["added_on"]
        origin_completed = validated["completed_at"]
        origin_handoff = int(validated["handoff_at"])
        hash_short = validated["torrent_hash_short"]
        amane_ids = bool(
            validated.get("amane_task_id") and validated.get("amane_source_task_id")
        )

    snapshot_row: dict | None = None
    if origin_label in {"qb-handoff", "partial"} and snapshot and snapshot_state in {"fresh", "stale"}:
        for item in snapshot.get("jobs") or []:
            if (
                item.get("job_id") == int(row.id)
                and item.get("torrent_hash") == full_hash
                and item.get("generation") == generation
            ):
                snapshot_row = item
                break
    if origin_label in {"qb-handoff", "partial"} and snapshot_row is None and snapshot_state == "fresh":
        snapshot_state = "missing"
    snapshot_usable = snapshot_row is not None and snapshot_state == "fresh"
    snapshot_stale = snapshot_row is not None and snapshot_state == "stale"

    stages: list[LibraryLifecycleStageOut] = []
    if origin_label == "ambiguous":
        for key in ("accepted", "probe", "completed", "handoff", "organize"):
            stages.append(
                _lifecycle_stage(key, "ambiguous", None, "ambiguous-origin", "多个来源无法唯一关联")
            )
    elif origin_label == "partial" and validated is not None:
        detail = (
            f"来源仅覆盖 {validated['covered_files']}/{validated['total_files']} 个文件，"
            "不能证明整个任务"
        )
        for key in ("accepted", "probe", "completed", "handoff", "organize"):
            stages.append(
                _lifecycle_stage(key, "ambiguous", None, "partial-origin", detail)
            )
        notes.append(detail)
    elif amane_validated is not None:
        detail = "独立 Amane 身份，未记录 qB 下载来源"
        if amane_validated["covered_files"] < amane_validated["total_files"]:
            detail = f"来源仅覆盖 {amane_validated['covered_files']}/{amane_validated['total_files']} 个文件，不能证明整个任务"
        for key in ("accepted", "probe", "completed", "handoff"):
            stages.append(_lifecycle_stage(key, "unknown", None, "amane-identity", detail))
        stages.append(
            _lifecycle_stage(
                "organize",
                "unknown",
                None,
                "amane-identity",
                "Amane 身份已记录，快照未提供可验证的整理阶段",
            )
        )
        notes.append(detail)
    elif origin_label == "none":
        for key in ("accepted", "probe", "completed", "handoff", "organize"):
            stages.append(
                _lifecycle_stage(key, "not_applicable", None, "ordinary-upload", None)
            )
    elif origin_label == "unknown":
        detail = "任务未记录可验证的 qB 下载来源"
        evidence = "invalid-origin" if invalid_origin else "no-origin-evidence"
        for key in ("accepted", "probe", "completed", "handoff", "organize"):
            stages.append(_lifecycle_stage(key, "unknown", None, evidence, detail))
        notes.append(detail)
    else:
        if snapshot_state == "missing":
            notes.append("生命周期快照未包含此任务，下载阶段保持未知")
        elif snapshot_state == "stale":
            notes.append("生命周期快照已过期，下载阶段按过期展示")
        elif snapshot_state == "invalid":
            notes.append("生命周期快照不可读，下载阶段保持未知")
        for key, snap_key in (
            ("accepted", "accepted_at"),
            ("probe", "probe_at"),
            ("completed", "completed_at"),
            ("handoff", "handoff_at"),
        ):
            snap_value = snapshot_row.get(snap_key) if isinstance(snapshot_row, dict) else None
            snap_iso = _lifecycle_iso(snap_value)
            if key == "completed" and origin_completed > 0:
                stages.append(
                    _lifecycle_stage(key, "confirmed", _lifecycle_iso(origin_completed), "job-origin")
                )
            elif key == "handoff" and origin_handoff > 0:
                stages.append(
                    _lifecycle_stage(key, "confirmed", _lifecycle_iso(origin_handoff), "job-origin")
                )
            elif snapshot_usable and snap_iso is not None:
                stages.append(_lifecycle_stage(key, "confirmed", snap_iso, "monitor-ledger"))
            elif snapshot_stale and snap_iso is not None:
                stages.append(_lifecycle_stage(key, "stale", snap_iso, "monitor-ledger"))
            else:
                stages.append(
                    _lifecycle_stage(
                        key,
                        "unknown",
                        None,
                        "snapshot-missing" if snapshot_state == "missing" else "monitor-ledger",
                    )
                )
        organize = snapshot_row.get("organize") if isinstance(snapshot_row, dict) else None
        if not amane_ids:
            stages.append(
                _lifecycle_stage(
                    "organize",
                    "unknown",
                    None,
                    "missing-identity",
                    "任务没有可验证的 Amane 身份",
                )
            )
        elif isinstance(organize, dict):
            org_state = str(organize.get("state") or "unknown")
            org_at = _lifecycle_iso(organize.get("at"))
            org_evidence = str(organize.get("evidence") or "missing")
            if snapshot_stale and org_state != "unknown":
                stages.append(_lifecycle_stage("organize", "stale", org_at, org_evidence[:64]))
            elif snapshot_state == "invalid":
                stages.append(_lifecycle_stage("organize", "unknown", None, "snapshot-invalid"))
            else:
                mapped = org_state if org_state in {"confirmed", "ambiguous", "unknown"} else "unknown"
                stages.append(_lifecycle_stage("organize", mapped, org_at, org_evidence[:64]))
        else:
            stages.append(_lifecycle_stage("organize", "unknown", None, "snapshot-missing"))

    stages.append(
        _lifecycle_stage(
            "job_created",
            "confirmed" if row.created_at is not None else "unknown",
            utc_iso(row.created_at),
            "job-db",
        )
    )

    total = int(row.total or 0)
    done = int(row.done or 0)
    if row.status == LIB_JOB_DONE and total > 0 and done >= total:
        upload_state = "confirmed"
        upload_at = utc_iso(row.finished_at)
    elif row.status == LIB_JOB_FAILED:
        upload_state = "failed"
        upload_at = utc_iso(row.finished_at)
    elif row.status in {LIB_JOB_QUEUED, LIB_JOB_SCANNING, LIB_JOB_RUNNING, LIB_JOB_PAUSED}:
        upload_state = "processing"
        upload_at = None
    else:
        upload_state = "unknown"
        upload_at = None
    stages.append(
        _lifecycle_stage(
            "upload",
            upload_state,
            upload_at,
            "job-db",
            f"{done}/{total}" if total > 0 else None,
        )
    )

    manifest = _manifest_state_effective(row)
    if manifest == "sent":
        manifest_state = "confirmed"
        manifest_at = None
        manifest_detail = "manifest 已发送（未记录发送时间）"
    elif manifest == "legacy_recorded":
        manifest_state = "ambiguous"
        manifest_at = None
        manifest_detail = "仅旧记录，无法确认发送时间"
    elif manifest == "failed":
        manifest_state = "failed"
        manifest_at = None
        manifest_detail = manifest
    elif manifest == "partial":
        manifest_state = "ambiguous"
        manifest_at = None
        manifest_detail = manifest
    else:
        manifest_state = "unknown"
        manifest_at = None
        manifest_detail = manifest or "unknown"
    stages.append(
        _lifecycle_stage(
            "manifest",
            manifest_state,
            manifest_at,
            "manifest-db",
            manifest_detail,
        )
    )

    cleanup_state = str(cleanup.get("state") or "empty")
    cleanup_map = {
        "complete": "confirmed",
        "failed": "failed",
        "partial": "ambiguous",
        "retained": "not_applicable",
        "no_source": "not_applicable",
        "empty": "not_applicable",
    }
    stages.append(
        _lifecycle_stage(
            "cleanup",
            cleanup_map.get(cleanup_state, "unknown"),
            cleanup_at if cleanup_state == "complete" else None,
            "cleanup-receipt",
            cleanup_state,
        )
    )

    if amane_validated is not None:
        snapshot_label = "not_applicable"
    elif origin_label in {"qb-handoff", "partial"} and snapshot_state == "fresh":
        snapshot_label = "fresh"
    elif origin_label in {"qb-handoff", "partial"} and snapshot_state == "stale":
        snapshot_label = "stale"
    elif origin_label in {"qb-handoff", "partial"} and snapshot_state in {"missing", "invalid"}:
        snapshot_label = snapshot_state
    elif origin_label == "unknown":
        snapshot_label = "missing"
    else:
        snapshot_label = "not_applicable"
    snapshot_generated = (
        _lifecycle_iso(snapshot.get("generated_at")) if isinstance(snapshot, dict) else None
    )
    if snapshot_label == "not_applicable":
        if origin_label == "none":
            notes.append("普通上传任务没有 qB 下载阶段")
    return LibraryLifecycleOut(
        job_id=int(row.id),
        generated_at=generated_at,
        snapshot_at=snapshot_generated,
        snapshot_state=snapshot_label,
        origin=origin_label,
        hash_short=hash_short,
        stages=stages,
        notes=notes,
    )

@router.get("/jobs/{job_id}", response_model=LibraryJobOut)
async def get_job(job_id: int, db: Database = Depends(get_db), _user=Depends(current_user)):
    async with db.read() as session:
        row = await session.get(LibraryJob, job_id)
        if row is not None:
            raw = (await session.execute(_cleanup_query([job_id]))).mappings().first()
            row._cleanup_counts = dict(raw) if raw is not None else {}
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    return _job_out(row)


@router.get("/jobs/{job_id}/lifecycle", response_model=LibraryLifecycleOut)
async def get_job_lifecycle(
    job_id: int,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.read() as session:
        row = await session.get(LibraryJob, job_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
        raw = (await session.execute(_cleanup_query([job_id]))).mappings().first()
        cleanup = _cleanup_receipt(row, dict(raw) if raw is not None else None)
        deleted_at = (
            await session.execute(
                select(func.max(LibraryFile.source_deleted_at)).where(LibraryFile.job_id == job_id)
            )
        ).scalar_one()
    snapshot, snapshot_status = _load_lifecycle_snapshot()
    snapshot_state = snapshot_status
    if snapshot_status == "ok" and isinstance(snapshot, dict):
        generated = snapshot.get("generated_at")
        try:
            stamp = int(generated)
        except (TypeError, ValueError):
            stamp = 0
        age = int(time.time()) - stamp
        if stamp <= 0 or age > LIFECYCLE_STALE_SECONDS or age < -300:
            snapshot_state = "stale"
        else:
            snapshot_state = "fresh"
    return _job_lifecycle(row, cleanup, utc_iso(deleted_at), snapshot, snapshot_state)


async def _job_action(job_id: int, action: str, db: Database) -> dict:
    async with db.write() as session:
        row = await session.get(LibraryJob, job_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
        if action == "pause":
            if row.status not in {LIB_JOB_QUEUED, LIB_JOB_SCANNING, LIB_JOB_RUNNING}:
                raise HTTPException(status.HTTP_409_CONFLICT, "only a queued or running job can pause")
            row.status = LIB_JOB_PAUSED
        elif action == "resume":
            if row.status != LIB_JOB_PAUSED:
                raise HTTPException(status.HTTP_409_CONFLICT, "only a paused job can resume")
            row.status = LIB_JOB_QUEUED
            row.next_run_at = now()
        elif action == "cancel":
            if row.status in {LIB_JOB_DONE, LIB_JOB_FAILED, LIB_JOB_CANCELLED}:
                raise HTTPException(status.HTTP_409_CONFLICT, "job is already finished")
            row.status = LIB_JOB_CANCELLED
            row.finished_at = now()
        else:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown action")
        await session.flush()
        return _job_out(row)


@router.post("/jobs/{job_id}/pause")
async def pause_job(job_id: int, db: Database = Depends(get_db), _user=Depends(current_user)):
    return await _job_action(job_id, "pause", db)


@router.post("/jobs/{job_id}/resume")
async def resume_job(job_id: int, db: Database = Depends(get_db), _user=Depends(current_user)):
    return await _job_action(job_id, "resume", db)


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: int, db: Database = Depends(get_db), _user=Depends(current_user)):
    return await _job_action(job_id, "cancel", db)


@router.get("/entries")
async def list_entries(
    library_id: int,
    q: str = Query("", max_length=128),
    status_filter: str = "",
    media_kind: Literal["", "video", "audio", "image", "subtitle", "other"] = "",
    sort: Literal["name", "recent", "size"] = "name",
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _get_library(db, library_id)
    async with db.read() as session:
        statement = select(LibraryFile).where(
            LibraryFile.library_id == library_id,
            LibraryFile.deleted_at.is_(None),
        )
        needle = q.strip()
        if needle:
            pattern = f"%{_escape_like(needle)}%"
            statement = statement.where(
                or_(
                    LibraryFile.rel_path.ilike(pattern, escape="\\"),
                    LibraryFile.name.ilike(pattern, escape="\\"),
                )
            )
        if status_filter.strip():
            statement = statement.where(LibraryFile.status == status_filter.strip())
        if media_kind:
            statement = statement.where(LibraryFile.media_kind == media_kind)
        total = (
            await session.execute(
                select(func.count()).select_from(statement.subquery())
            )
        ).scalar_one()
        if sort == "recent":
            order = (
                case((LibraryFile.uploaded_at.is_(None), 1), else_=0),
                LibraryFile.uploaded_at.desc(),
                LibraryFile.id.desc(),
            )
        elif sort == "size":
            order = (LibraryFile.size.desc(), LibraryFile.rel_path, LibraryFile.id)
        else:
            order = (func.lower(LibraryFile.rel_path), LibraryFile.rel_path, LibraryFile.id)
        rows = list(
            (
                await session.scalars(
                    statement.order_by(*order)
                    .offset(offset)
                    .limit(limit)
                )
            ).all()
        )
        valid_jobs = await _entry_job_ids(session, library_id, rows)
    return {
        "total": int(total),
        "items": [
            _file_out(row, job_id=row.job_id if row.job_id in valid_jobs else None)
            for row in rows
        ],
    }


@router.get("/entries/{file_id}")
async def get_entry(
    file_id: int,
    library_id: int = Query(..., ge=1),
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.read() as session:
        row = await session.get(LibraryFile, file_id)
        if row is None or row.deleted_at is not None or row.library_id != library_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "entry not found")
        library = await session.get(Library, row.library_id)
        if library is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "library not found")
        valid_jobs = await _entry_job_ids(session, row.library_id, [row])
        storage = await _entry_storage(session, row, settings)
    result = _file_out(row, job_id=row.job_id if row.job_id in valid_jobs else None)
    result["storage"] = storage
    return result


@router.post("/entries/{file_id}/verify")
async def verify_entry(
    file_id: int,
    library_id: int | None = Query(None, ge=1),
    verify_mode: str = Query("size"),
    root_id: str | None = None,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    mode = (verify_mode or "size").strip().lower()
    if mode not in VERIFY_MODES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "verify_mode must be size, sample or full")
    async with db.read() as session:
        row = await session.get(LibraryFile, file_id)
        if (
            row is None
            or row.deleted_at is not None
            or (library_id is not None and row.library_id != library_id)
        ):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "entry not found")
        library = await session.get(Library, row.library_id)
        if library is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "library not found")
        source = await verification.resolve_source(session, library, row, settings)
        source_available = source is not None
        source_changed = bool(source is not None and not source.matches_row(row))
        trusted_hash = _trusted_hash(row)
        if source_changed and mode in {"sample", "full"}:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "本地源已变化，请重新扫描或上传后再校验",
            )
        if mode == "sample" and not source_available:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "本地源不可用，仅支持远端元数据检查",
            )
        if mode == "full" and not source_available and not trusted_hash:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "本地源不可用且没有可信的完整哈希，无法执行远端完整校验",
            )
        parts = await _current_parts(session, row)
        version = uploader.file_version(int(row.size), int(row.mtime_ns))
        layout = ""
        if parts:
            try:
                verification.check_layout(row, parts, library)
                layout = verification.layout_hash(
                    row.id, version, int(library.account_id), int(library.channel_id or 0), parts
                )
            except verification.VerificationError:
                layout = ""
        active = (
            await session.execute(
                select(LibraryFileCheck)
                .where(
                    LibraryFileCheck.file_id == row.id,
                    LibraryFileCheck.result.in_((LIB_CHECK_QUEUED, LIB_CHECK_RUNNING)),
                )
                .order_by(LibraryFileCheck.id.desc())
                .limit(1)
            )
        ).scalars().first()
        if active is not None:
            active_job = await session.get(LibraryJob, active.job_id) if active.job_id else None
            if active_job is None or active_job.status in {
                LIB_JOB_QUEUED,
                LIB_JOB_SCANNING,
                LIB_JOB_RUNNING,
                LIB_JOB_PAUSED,
            }:
                raise HTTPException(status.HTTP_409_CONFLICT, "该文件已有检查任务在排队或运行中")
        if active is None:
            # Legacy verify jobs created before evidence rows had no active
            # LibraryFileCheck.  Match their path list so a duplicate click is
            # rejected while that job is still pending.
            legacy = list(
                (
                    await session.execute(
                        select(LibraryJob)
                        .where(
                            LibraryJob.library_id == library.id,
                            LibraryJob.kind == "verify",
                            LibraryJob.status.in_(
                                (LIB_JOB_QUEUED, LIB_JOB_SCANNING, LIB_JOB_RUNNING, LIB_JOB_PAUSED)
                            ),
                        )
                        .order_by(LibraryJob.id.desc())
                        .limit(32)
                    )
                ).scalars().all()
            )
            for candidate in legacy:
                if row.rel_path in [str(item) for item in (candidate.paths_json or [])]:
                    raise HTTPException(
                        status.HTTP_409_CONFLICT, "该文件已有检查任务在排队或运行中"
                    )
        if row.watch_source_id is not None:
            # The worker validates job.root against the configured library
            # roots.  A watch inbox is deliberately outside those roots (for
            # example /mnt/gx/complete/finish), while the file's target lives
            # in the library root.  Using watch.path here made every manual
            # verification of a watch-sourced file fail before it started.
            configured = {path.resolve() for path in settings.library_roots}
            library_root = (
                Path(library.root).expanduser().resolve() if library.root else None
            )
            if library_root is not None and library_root in configured:
                root = Path(library.root)
            elif settings.library_roots:
                root = settings.library_roots[0]
            elif library_root is not None:
                root = Path(library.root)
            else:
                root = Path(".")
        elif library.root:
            root = Path(library.root)
        elif root_id:
            try:
                root = scanner.find_root(settings.library_roots, root_id)
            except scanner.PathError as exc:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        elif settings.library_roots:
            root = settings.library_roots[0]
        else:
            root = Path(".")
    try:
        async with db.write() as session:
            # Close an active evidence row whose job has already ended (for
            # example a legacy/manual job cancellation).  Otherwise the partial
            # unique index would reject every future check for this file.
            stale = (
                await session.execute(
                    select(LibraryFileCheck)
                    .where(
                        LibraryFileCheck.file_id == row.id,
                        LibraryFileCheck.result.in_((LIB_CHECK_QUEUED, LIB_CHECK_RUNNING)),
                    )
                    .order_by(LibraryFileCheck.id.desc())
                    .limit(1)
                )
            ).scalars().first()
            if stale is not None:
                stale_job = (
                    await session.get(LibraryJob, stale.job_id)
                    if stale.job_id
                    else None
                )
                if stale_job is not None and stale_job.status in {
                    LIB_JOB_QUEUED,
                    LIB_JOB_SCANNING,
                    LIB_JOB_RUNNING,
                    LIB_JOB_PAUSED,
                }:
                    raise HTTPException(
                        status.HTTP_409_CONFLICT, "该文件已有检查任务在排队或运行中"
                    )
                stale.result = LIB_CHECK_FAILED
                stale.error_category = "interrupted"
                stale.error_message = "上一次检查任务已结束，未留下结果"
                stale.finished_at = now()
                await session.flush()
            job = LibraryJob(
                library_id=row.library_id,
                kind="verify",
                root=str(root),
                paths_json=[row.rel_path],
                options_json={
                    "verify_mode": mode,
                    "file_id": row.id,
                    "file_version": version,
                    "layout_hash": layout,
                },
                status=LIB_JOB_QUEUED,
                next_run_at=now(),
            )
            session.add(job)
            await session.flush()
            check = LibraryFileCheck(
                file_id=row.id,
                library_id=library.id,
                job_id=job.id,
                account_id=int(library.account_id),
                channel_id=int(library.channel_id or 0),
                file_version=version,
                layout_hash=layout,
                mode=mode,
                result=LIB_CHECK_QUEUED,
            )
            session.add(check)
            await session.flush()
            return _job_out(job)
    except IntegrityError as exc:
        # Two requests raced past the read-side check; the partial unique
        # index allows only one queued/running check per file.
        raise HTTPException(
            status.HTTP_409_CONFLICT, "该文件已有检查任务在排队或运行中"
        ) from exc


@router.delete("/entries/{file_id}")
async def delete_entry(
    file_id: int,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.write() as session:
        row = await session.get(LibraryFile, file_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "entry not found")
        await session.execute(delete(LibraryPart).where(LibraryPart.file_id == file_id))
        await session.delete(row)
    return {"ok": True}


class RestorePreviewIn(BaseModel):
    """Select exactly one manifest generation for a read-only restore preview."""

    source: Literal["ledger", "job_pointer"] = "ledger"
    generation_id: int | None = Field(default=None, ge=1)
    job_id: int | None = Field(default=None, ge=1)
    generation: int | None = Field(default=None, ge=1)
    expected_uuid: str = Field(default="", max_length=64)
    expected_sha256: str = Field(default="", max_length=64)


def _restore_identity(
    *,
    source: str,
    generation_id: int | None,
    job_id: int | None,
    generation: int | None,
    expected_uuid: str,
    expected_sha256: str,
) -> restore_preview.MaterialIdentity:
    return restore_preview.MaterialIdentity(
        source=source,
        generation_id=generation_id,
        job_id=job_id,
        generation=generation,
        expected_uuid=expected_uuid.strip(),
        expected_sha256=expected_sha256.strip().lower(),
    )


def _restore_download_response(raw: bytes, filename: str) -> Response:
    return Response(
        content=raw,
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


_RESTORE_ERROR_RESPONSES = {
    404: {"model": restore_schemas.RestoreErrorResponse},
    409: {"model": restore_schemas.RestoreErrorResponse},
    413: {"model": restore_schemas.RestoreErrorResponse},
    422: {"model": restore_schemas.RestoreErrorResponse},
    500: {"model": restore_schemas.RestoreErrorResponse},
    503: {"model": restore_schemas.RestoreErrorResponse},
}


@router.get(
    "/libraries/{library_id}/restore-manifests",
    response_model=restore_schemas.RestoreManifestList,
    responses=_RESTORE_ERROR_RESPONSES,
)
async def list_restore_manifests(
    library_id: int,
    state: str = Query(default=""),
    source: str = Query(default=""),
    job_id: int | None = Query(default=None, ge=1),
    cursor: str = Query(default=""),
    limit: int = Query(default=25, ge=1, le=100),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """List manifest metadata without selecting payloads or contacting Telegram."""
    async with db.read() as session:
        try:
            return await restore_preview.list_manifests(
                session,
                library_id,
                state=state,
                source=source,
                job_id=job_id,
                cursor=cursor,
                limit=limit,
            )
        except restore_preview.RestorePreviewError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post(
    "/libraries/{library_id}/restore-preview",
    response_model=restore_schemas.RestorePreviewReport,
    responses=_RESTORE_ERROR_RESPONSES,
)
async def preview_restore_manifest(
    library_id: int,
    payload: RestorePreviewIn,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Build a DB-only restore report for one exact generation. Never applies it."""
    identity = _restore_identity(
        source=payload.source,
        generation_id=payload.generation_id,
        job_id=payload.job_id,
        generation=payload.generation,
        expected_uuid=payload.expected_uuid,
        expected_sha256=payload.expected_sha256,
    )
    async with db.read() as session:
        try:
            return await restore_preview.preview_manifest(session, library_id, identity)
        except restore_preview.RestorePreviewError as exc:
            headers = (
                {"Retry-After": str(exc.retry_after)}
                if getattr(exc, "retry_after", None)
                else None
            )
            raise HTTPException(
                status_code=exc.status_code, detail=exc.detail, headers=headers
            ) from exc


@router.get(
    "/libraries/{library_id}/restore-manifests/download",
    responses=_RESTORE_ERROR_RESPONSES,
    response_class=Response,
)
async def download_restore_manifest(
    library_id: int,
    source: str = Query(default="ledger"),
    generation_id: int | None = Query(default=None, ge=1),
    job_id: int | None = Query(default=None, ge=1),
    generation: int | None = Query(default=None, ge=1),
    expected_uuid: str = Query(default=""),
    expected_sha256: str = Query(default=""),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Download the original UTF-8 bytes after identity, size and SHA checks."""
    identity = _restore_identity(
        source=source,
        generation_id=generation_id,
        job_id=job_id,
        generation=generation,
        expected_uuid=expected_uuid,
        expected_sha256=expected_sha256,
    )
    async with db.read() as session:
        try:
            raw, filename = await restore_preview.download_manifest(session, library_id, identity)
        except restore_preview.RestorePreviewError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return _restore_download_response(raw, filename)


@router.get(
    "/libraries/{library_id}/restore-preview/report",
    responses=_RESTORE_ERROR_RESPONSES,
    response_class=Response,
)
async def download_restore_preview_report(
    library_id: int,
    source: str = Query(default="ledger"),
    generation_id: int | None = Query(default=None, ge=1),
    job_id: int | None = Query(default=None, ge=1),
    generation: int | None = Query(default=None, ge=1),
    expected_uuid: str = Query(default=""),
    expected_sha256: str = Query(default=""),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Download the read-only preview report as a private attachment."""
    identity = _restore_identity(
        source=source,
        generation_id=generation_id,
        job_id=job_id,
        generation=generation,
        expected_uuid=expected_uuid,
        expected_sha256=expected_sha256,
    )
    async with db.read() as session:
        try:
            raw, filename = await restore_preview.preview_report(session, library_id, identity)
        except restore_preview.RestorePreviewError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return _restore_download_response(raw, filename)


@router.post("/libraries/{library_id}/import", status_code=status.HTTP_201_CREATED)
async def import_library(
    library_id: int,
    payload: ImportRequest,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Queue a rebuild of this library's index from its existing channel."""
    mode = (payload.mode or "auto").strip().lower()
    if mode not in {"auto", "manifest", "scan"}:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "mode must be auto, manifest or scan")
    library = await _get_library(db, library_id)
    if not library.channel_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "library has no Telegram channel")
    root_value = library.root or (str(settings.library_roots[0]) if settings.library_roots else "")
    if not root_value:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "no library root is configured")
    try:
        root = Path(root_value).expanduser().resolve()
    except OSError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"invalid library root: {exc}") from exc
    configured = {path.resolve() for path in settings.library_roots}
    if root not in configured:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "library root is not configured")
    await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
    async with db.write() as session:
        job = LibraryJob(
            library_id=library_id,
            kind="import",
            root=str(root),
            paths_json=[],
            options_json={"mode": mode},
            status=LIB_JOB_QUEUED,
            next_run_at=now(),
        )
        session.add(job)
        await session.flush()
        return _job_out(job)


@router.post("/libraries/{library_id}/reindex", status_code=status.HTTP_201_CREATED)
async def reindex_library(
    library_id: int,
    payload: ReindexRequest,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _get_library(db, library_id)
    try:
        root = scanner.find_root(settings.library_roots, payload.root_id)
        paths = [scanner.clean_rel(item) for item in payload.paths if scanner.clean_rel(item)]
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    async with db.write() as session:
        job = LibraryJob(
            library_id=library_id,
            kind="reindex",
            root=str(root),
            paths_json=paths,
            options_json=None,
            status=LIB_JOB_QUEUED,
            next_run_at=now(),
        )
        session.add(job)
        await session.flush()
        return _job_out(job)
