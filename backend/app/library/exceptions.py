"""Read-only projection of archive exceptions for the library workbench.

Nothing in this module mutates a file, version, source or Telegram message.
Every row is derived from persisted evidence and carries the reason code used
by the UI's read-only review plan.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.db.models import (
    LIB_FILE_DONE,
    LIB_JOB_CANCELLED,
    LIB_JOB_DONE,
    LIB_JOB_FAILED,
    LIB_JOB_PAUSED,
    LIB_JOB_QUEUED,
    LIB_JOB_RUNNING,
    LIB_JOB_SCANNING,
    Library,
    LibraryFile,
    LibraryFileCheck,
    LibraryFileVersion,
    LibraryJob,
    LibraryManifestEvent,
    LibraryManifestGeneration,
    LibraryQuarantineIntent,
    LibrarySourceCleanup,
)
from app.utils import now, utc_iso

ACTIVE_JOB_STATUSES = {
    LIB_JOB_QUEUED,
    LIB_JOB_SCANNING,
    LIB_JOB_RUNNING,
    LIB_JOB_PAUSED,
}
KIND_VERIFIED = "verified_unpublished"
KIND_FAILED = "failed_candidate"
KIND_CLEANUP = "cleanup_issue"
KIND_HISTORY = "historical_unknown"
KINDS = (KIND_VERIFIED, KIND_FAILED, KIND_CLEANUP, KIND_HISTORY)
SCOPES = ("open", "active", "history", "all")

KIND_LABELS = {
    KIND_VERIFIED: "未发布 verified 候选",
    KIND_FAILED: "失败候选",
    KIND_CLEANUP: "源保留 / 清理异常",
    KIND_HISTORY: "历史证据未知",
}

REASON_LABELS = {
    "verified_manifest_pending": "候选已校验，manifest 尚未发送",
    "verified_publish_waiting": "manifest 已发送，等待版本切换",
    "verified_sent_not_current": "manifest 已发送但未成为 current",
    "verified_job_ended": "所属任务已结束或取消，候选仍未发布",
    "verified_job_missing": "候选缺少所属任务",
    "verified_job_incomplete": "任务未完成，候选未发布",
    "failed_candidate_old_current": "候选失败；旧 current 仍保留索引",
    "failed_candidate_no_current": "候选失败且没有 current 版本",
    "quarantine_conflict": "隔离对象或恢复冲突，待人工核查",
    "cleanup_unknown": "清理结果未知，未确认删除",
    "cleanup_interrupted": "清理已开始但未收尾",
    "cleanup_failed": "清理失败，源文件保留",
    "source_retained": "源文件按策略或 gate 保留",
    "historical_deleted_marker": "历史删除标记，无当前清理回执",
    "legacy_cleanup_unknown": "历史清理证据未知",
}


def _iso(value) -> str | None:
    return utc_iso(value)


def _redact(text: str | None) -> str:
    if not text:
        return ""
    # Absolute host paths are operational detail; never expose them in the
    # browser or exports.  Relative library paths stay readable.
    cleaned = re.sub(r"/(?:[^/\s]+/)*[^/\s]+", "<path>", str(text))
    return cleaned[:500]


def _locator(value: str | None, root: str | None) -> str:
    """Return a library-relative locator (or basename), never an absolute host path."""
    if not value:
        return ""
    try:
        path = Path(str(value))
        if root:
            base = Path(str(root))
            if path.is_relative_to(base):
                return str(path.relative_to(base))
        return path.name
    except (OSError, ValueError):
        return ""


def _source_state(row: LibraryFile) -> str:
    state = str(row.cleanup_state or "")
    if state == "cleaned":
        return "deleted"
    if row.source_deleted_at is not None:
        if state in {"cleaned", "deleted"} and row.cleanup_receipt:
            return "deleted"
        return "historical_deleted_marker"
    if state in {"external_missing", "quarantine_conflict", "unknown"}:
        return state
    if state == "deleted":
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


def _current_exists(row: LibraryFile) -> bool:
    return bool(
        row.status == LIB_FILE_DONE
        and str(row.version_uuid or "")
        and row.parts_json
    )


def _manifest_state(job: LibraryJob | None) -> str:
    if job is None:
        return "none"
    state = str(job.manifest_state or "none")
    if state == "none" and job.manifest_message_id:
        return "sent"
    return state


def _job_active(job: LibraryJob | None) -> bool:
    return bool(job is not None and job.status in ACTIVE_JOB_STATUSES)


def _next_step(reason: str) -> str:
    return {
        "verified_manifest_pending": "等待所属任务发送 manifest；任务已停止时先查看任务失败原因。",
        "verified_publish_waiting": "等待 manifest 发送后的版本切换；打开所属任务确认发布步骤。",
        "verified_sent_not_current": "打开任务与版本记录，人工核查 manifest 已发送但 current 未切换的原因。",
        "verified_job_ended": "任务已结束或取消；核查候选是否仍应发布，不要自动重传或删源。",
        "verified_job_missing": "先确认候选所属任务是否已被清理；保留版本证据供人工判断。",
        "verified_job_incomplete": "查看任务生命周期与失败原因，再决定是否重新校验或重试。",
        "failed_candidate_old_current": "查看最新失败 check；旧 current 是否远端可读需重新校验，不能仅凭旧索引判断。",
        "failed_candidate_no_current": "该文件没有可读 current；查看失败 check 与任务，再决定下一步。",
        "quarantine_conflict": "到文件详情查看隔离记录；确认隔离对象与原路径占用者后再人工处理。",
        "cleanup_unknown": "查看清理回执与隔离记录；未确认前不要删除或移动源文件。",
        "cleanup_interrupted": "查看清理回执与所属任务；确认是否仍有 worker 或需要人工收尾。",
        "cleanup_failed": "查看清理错误与 gate 证据；修复原因后再由清理流程重试。",
        "source_retained": "查看 gate 拒绝原因；源文件被保留是有意保护，不要绕过 gate。",
        "historical_deleted_marker": "历史行没有当前清理回执；只做只读核查，不追认为已删除。",
        "legacy_cleanup_unknown": "补充只读核查；历史证据不足时保持 unknown。",
    }.get(reason, "只读核查该条异常。")


def _forbidden(reason: str) -> list[str]:
    base = ["不创建新候选", "不自动重传或发送 Telegram", "不批量删除源文件"]
    if reason.startswith("verified_"):
        base.append("不凭旧索引宣称远程可读")
    if reason.startswith("cleanup") or reason in {"quarantine_conflict", "source_retained"}:
        base.append("不绕过清理 gate")
    return base


def _plan(reason: str) -> dict[str, Any]:
    return {
        "reason_code": reason,
        "reason_label": REASON_LABELS.get(reason, reason),
        "explanation": _next_step(reason),
        "forbidden_actions": _forbidden(reason),
        "next_step": _next_step(reason),
    }


def _item_base(row: LibraryFile) -> dict[str, Any]:
    return {
        "library_id": row.library_id,
        "file_id": row.id,
        "rel_path": row.rel_path,
        "name": row.name,
        "media_kind": row.media_kind,
        "size": int(row.size or 0),
        "current_exists": _current_exists(row),
        "current_version_uuid": str(row.version_uuid or "") or None,
        "cleanup_state": _source_state(row),
        "source_deleted_at": _iso(row.source_deleted_at),
        "source_cleanup_state": _source_state(row),
    }


def _version_item(
    row: LibraryFile,
    version: LibraryFileVersion,
    job: LibraryJob | None,
) -> dict[str, Any]:
    current_exists = _current_exists(row)
    manifest_state = _manifest_state(job)
    active = _job_active(job)
    if version.state == "failed":
        reason = (
            "failed_candidate_old_current"
            if current_exists
            else "failed_candidate_no_current"
        )
        kind = KIND_FAILED
        active = False
    else:
        kind = KIND_VERIFIED
        if job is None:
            reason = "verified_job_missing"
        elif active and manifest_state != "sent":
            reason = "verified_manifest_pending"
        elif active and manifest_state == "sent":
            reason = "verified_publish_waiting"
        elif job.status == LIB_JOB_DONE and manifest_state == "sent":
            reason = "verified_sent_not_current"
        elif job.status in {LIB_JOB_CANCELLED, LIB_JOB_FAILED}:
            reason = "verified_job_ended"
        else:
            reason = "verified_job_incomplete"
        active = bool(active and kind == KIND_VERIFIED)
    updated = version.published_at or version.updated_at or version.created_at or row.updated_at
    base = _item_base(row)
    base.update(
        {
            "kind": kind,
            "kind_label": KIND_LABELS[kind],
            "reason_code": reason,
            "reason_label": REASON_LABELS.get(reason, reason),
            "active": active,
            "bucket": "active" if active else "history",
            "candidate_version_uuid": version.version_uuid,
            "candidate_state": version.state,
            "candidate_job_id": int(version.job_id or 0) or None,
            "job_id": int(version.job_id or 0) or None,
            "job_status": job.status if job is not None else None,
            "job_kind": job.kind if job is not None else None,
            "manifest_state": manifest_state,
            "manifest_generation": int(job.manifest_generation or 0) if job is not None else 0,
            "manifest_message_id": int(job.manifest_message_id or 0) or None if job is not None else None,
            "candidate_size": int(version.size or 0),
            "candidate_provenance": version.hash_provenance or "legacy_unknown",
            "candidate_part_count": len(version.parts_json or []),
            "cleanup_reason": _redact(row.cleanup_reason or row.cleanup_error),
            "created_at": _iso(version.created_at),
            "updated_at": _iso(updated),
            "next_step": _next_step(reason),
        }
    )
    return base


def _cleanup_item(row: LibraryFile, job: LibraryJob | None) -> dict[str, Any] | None:
    state = _source_state(row)
    if state in {"quarantine_conflict", "unknown"}:
        reason = "quarantine_conflict" if state == "quarantine_conflict" else "cleanup_unknown"
    elif state == "deleting":
        reason = "cleanup_interrupted"
    elif state == "failed":
        reason = "cleanup_failed"
    elif state == "retained" and (row.cleanup_error or row.cleanup_reason):
        reason = "source_retained"
    else:
        return None
    active = state in {"quarantine_conflict", "unknown", "deleting"}
    base = _item_base(row)
    base.update(
        {
            "kind": KIND_CLEANUP,
            "kind_label": KIND_LABELS[KIND_CLEANUP],
            "reason_code": reason,
            "reason_label": REASON_LABELS.get(reason, reason),
            "active": active,
            "bucket": "active" if active else "history",
            "candidate_version_uuid": None,
            "candidate_state": None,
            "candidate_job_id": int(row.job_id or 0) or None,
            "job_id": int(row.job_id or 0) or None,
            "job_status": job.status if job is not None else None,
            "job_kind": job.kind if job is not None else None,
            "manifest_state": _manifest_state(job),
            "manifest_generation": int(job.manifest_generation or 0) if job is not None else 0,
            "manifest_message_id": int(job.manifest_message_id or 0) or None if job is not None else None,
            "candidate_size": int(row.size or 0),
            "candidate_provenance": row.hash_provenance or "legacy_unknown",
            "candidate_part_count": int(row.part_count or 0),
            "cleanup_reason": _redact(row.cleanup_reason or row.cleanup_error),
            "created_at": _iso(row.created_at),
            "updated_at": _iso(row.cleanup_checked_at or row.updated_at),
            "next_step": _next_step(reason),
        }
    )
    return base


def _history_item(row: LibraryFile, job: LibraryJob | None) -> dict[str, Any] | None:
    state = _source_state(row)
    if state == "historical_deleted_marker":
        reason = "historical_deleted_marker"
    else:
        return None
    base = _item_base(row)
    base.update(
        {
            "kind": KIND_HISTORY,
            "kind_label": KIND_LABELS[KIND_HISTORY],
            "reason_code": reason,
            "reason_label": REASON_LABELS.get(reason, reason),
            "active": False,
            "bucket": "history",
            "candidate_version_uuid": None,
            "candidate_state": None,
            "candidate_job_id": int(row.job_id or 0) or None,
            "job_id": int(row.job_id or 0) or None,
            "job_status": job.status if job is not None else None,
            "job_kind": job.kind if job is not None else None,
            "manifest_state": _manifest_state(job),
            "manifest_generation": int(job.manifest_generation or 0) if job is not None else 0,
            "manifest_message_id": int(job.manifest_message_id or 0) or None if job is not None else None,
            "candidate_size": int(row.size or 0),
            "candidate_provenance": row.hash_provenance or "legacy_unknown",
            "candidate_part_count": int(row.part_count or 0),
            "cleanup_reason": _redact(row.cleanup_reason or row.cleanup_error),
            "created_at": _iso(row.created_at),
            "updated_at": _iso(row.updated_at),
            "next_step": _next_step(reason),
        }
    )
    return base


async def collect_exceptions(session, library_id: int) -> list[dict[str, Any]]:
    files = list(
        (
            await session.execute(
                select(LibraryFile)
                .where(LibraryFile.library_id == library_id, LibraryFile.deleted_at.is_(None))
                .order_by(LibraryFile.id)
            )
        ).scalars().all()
    )
    file_by_id = {row.id: row for row in files}
    versions = list(
        (
            await session.execute(
                select(LibraryFileVersion)
                .where(
                    LibraryFileVersion.file_id.in_(list(file_by_id)) if file_by_id else False,
                    LibraryFileVersion.state.in_(("verified", "failed")),
                )
                .order_by(LibraryFileVersion.id.desc())
            )
        ).scalars().all()
    ) if file_by_id else []
    job_ids = {int(row.job_id or 0) for row in files if row.job_id}
    job_ids |= {int(row.job_id or 0) for row in versions if row.job_id}
    jobs = {
        row.id: row
        for row in (
            await session.execute(select(LibraryJob).where(LibraryJob.id.in_(job_ids)))
        ).scalars().all()
    } if job_ids else {}
    items: list[dict[str, Any]] = []
    for version in versions:
        row = file_by_id.get(version.file_id)
        if row is None:
            continue
        current = bool(
            str(row.version_uuid or "") == version.version_uuid and _current_exists(row)
        )
        if version.state == "verified" and current:
            continue
        if version.state == "verified" and not current:
            items.append(_version_item(row, version, jobs.get(int(version.job_id or 0))))
        elif version.state == "failed" and not current:
            items.append(_version_item(row, version, jobs.get(int(version.job_id or 0))))
    for row in files:
        job = jobs.get(int(row.job_id or 0)) if row.job_id else None
        cleanup = _cleanup_item(row, job)
        if cleanup is not None:
            items.append(cleanup)
        history = _history_item(row, job)
        if history is not None:
            items.append(history)
    # The same file can have several candidate versions; each version/job is a
    # separate row.  A cleanup/history row is keyed by its file.
    for item in items:
        item["id"] = (
            f"{item['kind']}:{item['file_id']}:{item.get('candidate_version_uuid') or 'file'}"
        )
    return items


def summarize(items: list[dict[str, Any]], library_id: int) -> dict[str, Any]:
    by_kind = {kind: 0 for kind in KINDS}
    for item in items:
        by_kind[item["kind"]] = by_kind.get(item["kind"], 0) + 1
    return {
        "generated_at": utc_iso(now()),
        "library_id": library_id,
        "total": len(items),
        "open": sum(1 for item in items if item["kind"] != KIND_HISTORY),
        "active": sum(1 for item in items if item["active"]),
        "history": sum(1 for item in items if not item["active"]),
        "by_kind": by_kind,
    }


def filter_exceptions(
    items: list[dict[str, Any]],
    *,
    kind: str = "",
    scope: str = "open",
    q: str = "",
    job_id: int | None = None,
    sort: str = "recent",
) -> list[dict[str, Any]]:
    selected = list(items)
    if kind and kind != "all":
        selected = [item for item in selected if item["kind"] == kind]
    if scope == "open":
        selected = [item for item in selected if item["kind"] != KIND_HISTORY]
    elif scope == "active":
        selected = [item for item in selected if item["active"]]
    elif scope == "history":
        selected = [item for item in selected if not item["active"]]
    if job_id is not None:
        selected = [
            item
            for item in selected
            if item.get("job_id") == job_id or item.get("candidate_job_id") == job_id
        ]
    needle = q.strip().casefold()
    if needle:
        selected = [
            item
            for item in selected
            if needle in str(item.get("rel_path", "")).casefold()
            or needle in str(item.get("name", "")).casefold()
            or needle in str(item.get("reason_code", "")).casefold()
        ]
    if sort == "name":
        selected.sort(key=lambda item: (str(item.get("rel_path", "")).casefold(), item["file_id"]))
    elif sort == "job":
        selected.sort(key=lambda item: (-(item.get("job_id") or 0), item["file_id"]))
    elif sort == "size":
        selected.sort(key=lambda item: (-(item.get("candidate_size") or 0), item["file_id"]))
    else:
        selected.sort(key=lambda item: (str(item.get("updated_at") or ""), item["file_id"]), reverse=True)
    return selected


def export_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sanitized rows for CSV/JSON; no host paths, secrets or message text."""
    fields = (
        "id",
        "kind",
        "kind_label",
        "reason_code",
        "reason_label",
        "active",
        "bucket",
        "file_id",
        "library_id",
        "rel_path",
        "name",
        "media_kind",
        "size",
        "current_exists",
        "current_version_uuid",
        "candidate_version_uuid",
        "candidate_state",
        "candidate_job_id",
        "job_id",
        "job_status",
        "manifest_state",
        "manifest_generation",
        "manifest_message_id",
        "cleanup_state",
        "source_deleted_at",
        "candidate_size",
        "candidate_provenance",
        "candidate_part_count",
        "cleanup_reason",
        "created_at",
        "updated_at",
        "next_step",
    )
    return [{field: item.get(field) for field in fields} for item in items]


async def exception_detail(
    session,
    library_id: int,
    file_id: int,
    version_uuid: str = "",
) -> dict[str, Any] | None:
    row = await session.get(LibraryFile, file_id)
    if row is None or row.library_id != library_id or row.deleted_at is not None:
        return None
    library = await session.get(Library, library_id)
    versions = list(
        (
            await session.execute(
                select(LibraryFileVersion)
                .where(LibraryFileVersion.file_id == file_id)
                .order_by(LibraryFileVersion.id.desc())
            )
        ).scalars().all()
    )
    candidate = next(
        (item for item in versions if version_uuid and item.version_uuid == version_uuid),
        None,
    )
    current_version = next(
        (item for item in versions if item.version_uuid == row.version_uuid),
        None,
    )
    job_ids = {int(row.job_id or 0), int(candidate.job_id or 0) if candidate is not None else 0}
    jobs = {
        item.id: item
        for item in (
            await session.execute(select(LibraryJob).where(LibraryJob.id.in_([x for x in job_ids if x])))
        ).scalars().all()
    } if any(job_ids) else {}
    candidate_job = jobs.get(int(candidate.job_id or 0)) if candidate is not None else None
    current_job = jobs.get(int(row.job_id or 0))
    generations = list(
        (
            await session.execute(
                select(LibraryManifestGeneration)
                .where(LibraryManifestGeneration.job_id.in_(list(jobs)))
                .order_by(LibraryManifestGeneration.generation.desc(), LibraryManifestGeneration.id.desc())
            )
        ).scalars().all()
    ) if jobs else []
    events = list(
        (
            await session.execute(
                select(LibraryManifestEvent)
                .where(LibraryManifestEvent.job_id.in_(list(jobs)))
                .order_by(LibraryManifestEvent.id.desc())
                .limit(30)
            )
        ).scalars().all()
    ) if jobs else []
    checks = list(
        (
            await session.execute(
                select(LibraryFileCheck)
                .where(LibraryFileCheck.file_id == file_id)
                .order_by(LibraryFileCheck.id.desc())
                .limit(10)
            )
        ).scalars().all()
    )
    cleanups = list(
        (
            await session.execute(
                select(LibrarySourceCleanup)
                .where(LibrarySourceCleanup.file_id == file_id)
                .order_by(LibrarySourceCleanup.id.desc())
                .limit(10)
            )
        ).scalars().all()
    )
    intents = list(
        (
            await session.execute(
                select(LibraryQuarantineIntent)
                .where(LibraryQuarantineIntent.file_id == file_id)
                .order_by(LibraryQuarantineIntent.id.desc())
                .limit(10)
            )
        ).scalars().all()
    )
    # Derive the same reason code the list uses.
    candidate_items = [
        item
        for item in await collect_exceptions(session, library_id)
        if item["file_id"] == file_id
        and (
            (version_uuid and item.get("candidate_version_uuid") == version_uuid)
            or (not version_uuid and item["kind"] in {KIND_CLEANUP, KIND_HISTORY})
        )
    ]
    reason = candidate_items[0]["reason_code"] if candidate_items else "unknown"
    plan = _plan(reason)
    return {
        "generated_at": utc_iso(now()),
        "library_id": library_id,
        "library_name": library.name if library is not None else None,
        "file": {
            "id": row.id,
            "rel_path": row.rel_path,
            "name": row.name,
            "media_kind": row.media_kind,
            "size": int(row.size or 0),
            "status": row.status,
            "version_uuid": row.version_uuid or None,
            "hash_provenance": row.hash_provenance or "legacy_unknown",
            "part_count": int(row.part_count or 0),
            "verified_at": _iso(row.verified_at),
            "uploaded_at": _iso(row.uploaded_at),
            "error": _redact(row.error),
        },
        "current": {
            "exists": _current_exists(row),
            "version_uuid": row.version_uuid or None,
            "state": current_version.state if current_version is not None else None,
            "size": int(current_version.size or 0) if current_version is not None else int(row.size or 0),
            "sha256": current_version.sha256 or None if current_version is not None else None,
            "hash_provenance": (
                current_version.hash_provenance if current_version is not None else row.hash_provenance
            ) or "legacy_unknown",
            "part_count": len(current_version.parts_json or []) if current_version is not None else int(row.part_count or 0),
            "published_at": _iso(current_version.published_at) if current_version is not None else None,
            "job_id": int(row.job_id or 0) or None,
            "job_status": current_job.status if current_job is not None else None,
        },
        "candidate": None
        if candidate is None
        else {
            "version_uuid": candidate.version_uuid,
            "state": candidate.state,
            "size": int(candidate.size or 0),
            "sha256": candidate.sha256 or None,
            "hash_provenance": candidate.hash_provenance or "legacy_unknown",
            "part_count": len(candidate.parts_json or []),
            "job_id": int(candidate.job_id or 0) or None,
            "job_status": candidate_job.status if candidate_job is not None else None,
            "created_at": _iso(candidate.created_at),
            "published_at": _iso(candidate.published_at),
        },
        "job": None
        if candidate_job is None
        else {
            "id": candidate_job.id,
            "kind": candidate_job.kind,
            "status": candidate_job.status,
            "total": int(candidate_job.total or 0),
            "done": int(candidate_job.done or 0),
            "failed": int(candidate_job.failed or 0),
            "manifest_state": _manifest_state(candidate_job),
            "manifest_generation": int(candidate_job.manifest_generation or 0),
            "manifest_message_id": candidate_job.manifest_message_id,
            "manifest_size": int(candidate_job.manifest_size or 0),
            "created_at": _iso(candidate_job.created_at),
            "finished_at": _iso(candidate_job.finished_at),
        },
        "manifest": {
            "state": _manifest_state(candidate_job or current_job),
            "generation": int((candidate_job or current_job).manifest_generation or 0)
            if (candidate_job or current_job) is not None
            else 0,
            "message_id": (candidate_job or current_job).manifest_message_id
            if (candidate_job or current_job) is not None
            else None,
            "ledger": [
                {
                    "job_id": item.job_id,
                    "generation": item.generation,
                    "state": item.state,
                    "uuid": item.uuid or None,
                    "message_id": item.message_id,
                    "document_id": item.document_id,
                    "document_size": int(item.document_size or 0),
                    "sha256": item.sha256 or None,
                    "size": int(item.size or 0),
                    "created_at": _iso(item.created_at),
                }
                for item in generations
            ],
            "events": [
                {
                    "job_id": item.job_id,
                    "generation": item.generation,
                    "state": item.state,
                    "message_id": item.message_id,
                    "error": _redact(item.error),
                    "created_at": _iso(item.created_at),
                }
                for item in events
            ],
        },
        "checks": [
            {
                "id": item.id,
                "mode": item.mode,
                "result": item.result,
                "version_uuid": item.version_uuid or None,
                "job_id": item.job_id,
                "error_message": _redact(item.error_message),
                "created_at": _iso(item.created_at),
                "finished_at": _iso(item.finished_at),
            }
            for item in checks
        ],
        "cleanup": {
            "state": _source_state(row),
            "reason": _redact(row.cleanup_reason or row.cleanup_error),
            "checked_at": _iso(row.cleanup_checked_at),
            "source_deleted_at": _iso(row.source_deleted_at),
            "receipts": [
                {
                    "id": item.id,
                    "state": item.state,
                    "reason": _redact(item.reason),
                    "version_uuid": item.version_uuid or None,
                    "job_id": item.job_id,
                    "manifest_generation": item.manifest_generation,
                    "created_at": _iso(item.created_at),
                }
                for item in cleanups
            ],
        },
        "quarantine": [
            {
                "attempt_id": item.attempt_id,
                "state": item.state,
                "outcome": item.outcome,
                "detail": _redact(item.detail),
                "quarantine_locator": _locator(
                    item.quarantine_path, library.root if library is not None else None
                ),
                "source_locator": _locator(
                    item.source_path, library.root if library is not None else None
                ),
                "version_uuid": item.version_uuid or None,
                "job_id": item.job_id,
                "check_id": item.check_id,
                "manifest_generation": item.manifest_generation,
                "source_size": int(item.source_size or 0),
                "source_ino": int(item.source_ino or 0),
                "source_dev": int(item.source_dev or 0),
                "created_at": _iso(item.created_at),
                "updated_at": _iso(item.updated_at),
            }
            for item in intents
        ],
        "history": {
            "source_deleted_at": _iso(row.source_deleted_at),
            "cleanup_state": row.cleanup_state or "",
            "cleanup_reason": _redact(row.cleanup_reason),
            "cleanup_receipt_present": bool(row.cleanup_receipt),
            "hash_provenance": row.hash_provenance or "legacy_unknown",
            "version_count": len(versions),
        },
        "plan": plan,
    }
