"""Read-only archive exception projection and version comparison.

The workbench is deliberately library-scoped.  Lists never load media bytes and
never contact Telegram.  Only small, bounded projections are selected; the
materialized review fingerprint is derived from persisted facts so unrelated
polling cannot make a human review stale.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import and_, func, not_, or_, select

from app.db.models import (
    LIB_FILE_DONE,
    LibraryArchiveReview,
    LibraryArchiveReviewEvent,
    LibraryFile,
    LibraryFileCheck,
    LibraryFileVersion,
    LibraryJob,
    LibraryManifestGeneration,
    LibraryPart,
    LibraryQuarantineIntent,
    LibrarySourceCleanup,
)

KIND_VERIFIED = "verified_unpublished"
KIND_FAILED = "failed_candidate"
KIND_CLEANUP = "cleanup_issue"
KIND_HISTORY = "historical_unknown"
KINDS = (KIND_VERIFIED, KIND_FAILED, KIND_CLEANUP, KIND_HISTORY)
KIND_LABELS = {
    KIND_VERIFIED: "未发布 verified 候选",
    KIND_FAILED: "失败候选",
    KIND_CLEANUP: "源保留/清理异常",
    KIND_HISTORY: "历史证据未知",
}
SCOPES = ("open", "active", "history", "reviewed", "all")
REVIEW_STATUSES = ("seen", "reviewed", "conflict", "reopened")
REVIEW_LABELS = {
    "seen": "已查看，待进一步确认",
    "reviewed": "已核查，保留当前索引",
    "conflict": "证据冲突，继续待核查",
    "reopened": "已重新打开",
}
REVIEW_ACTIONS = ("review", "reopen")
UNRESOLVED = ("pending", "quarantined", "quarantine_conflict", "unknown")
ACTIVE_JOBS = {"queued", "running", "scanning"}
PART_FIELDS = (
    "idx", "offset", "length", "message_id", "channel_id", "document_id",
    "document_dc_id", "document_size", "remote_account_id",
)

REASON_LABELS = {
    "verified_manifest_pending": "候选版本已校验，等待 manifest 发送",
    "verified_publish_waiting": "Manifest 已发送，等待当前版本切换",
    "verified_sent_not_current": "Manifest 已发送但候选尚未成为 current",
    "verified_job_ended": "任务已结束/取消，旧 verified 候选仍未发布",
    "verified_job_missing": "候选所属任务记录缺失",
    "verified_job_incomplete": "任务已结束但候选版本证据不完整",
    "failed_candidate_old_current": "候选版本失败；旧 current 仍保留索引（不代表远端当前可读）",
    "failed_candidate_no_current": "候选版本失败且文件没有 current",
    "quarantine_conflict": "隔离对象或原路径冲突，需人工核查",
    "cleanup_unknown": "清理结果未知，需人工核查",
    "cleanup_retry_waiting": "清理失败，等待有界退避后重试",
    "cleanup_interrupted": "清理流程中断，源仍保留",
    "cleanup_failed": "清理失败，源仍保留",
    "source_retained": "源文件保留待核查",
    "historical_deleted_marker": "历史删除标记（无当前清理回执，不追认）",
    "legacy_cleanup_unknown": "历史清理状态未知",
    "verified_pending_review": "候选尚未被人工核查",
}


def _iso(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _redact(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    # Absolute paths never leave the server, even in labels or errors.
    return re.sub(r"/(?:[^/\s]+/)*[^/\s]+", "<path>", text)


def _locator(path: str | None, root: str | None = None) -> str:
    """Return only a library-relative locator or basename; never a host path."""
    if not path:
        return ""
    text = str(path)
    if root and text.startswith(str(root).rstrip("/") + "/"):
        return text[len(str(root).rstrip("/")) + 1:]
    return text.rsplit("/", 1)[-1]


def _has_receipt(row: Any) -> bool:
    if hasattr(row, "has_receipt"):
        return bool(row.has_receipt)
    return bool(getattr(row, "cleanup_receipt", None))


def _source_state(row: Any) -> str:
    state = str(getattr(row, "cleanup_state", "") or "")
    deleted_at = getattr(row, "source_deleted_at", None)
    if deleted_at is not None:
        if state in {"cleaned", "deleted"} and _has_receipt(row):
            return "deleted"
        return "historical_deleted_marker"
    if state in {"external_missing", "quarantine_conflict", "unknown"}:
        return state
    if state == "deleted":
        return "external_missing"
    if state in {"retained", "deleting", "failed", "eligible"} and (
        getattr(row, "cleanup_reason", "") or _has_receipt(row) or getattr(row, "cleanup_error", "")
    ):
        return state
    if getattr(row, "cleanup_error", ""):
        return "failed"
    if getattr(row, "watch_source_id", None) is not None:
        return "not_recorded"
    return "not_applicable"


def _current_exists(row: Any) -> bool:
    if hasattr(row, "has_parts"):
        has_parts = bool(row.has_parts)
    else:
        has_parts = bool(getattr(row, "parts_json", None))
    return bool(
        getattr(row, "status", "") == LIB_FILE_DONE
        and str(getattr(row, "version_uuid", "") or "")
        and has_parts
    )


def _job_active(job: LibraryJob | None) -> bool:
    return bool(job is not None and job.status in ACTIVE_JOBS)


def _next_step(reason: str) -> str:
    return {
        "verified_manifest_pending": "等待所属任务发送 manifest；任务停止时查看任务失败原因后人工登记结论。",
        "verified_publish_waiting": "等待 manifest 发送后的版本切换；打开所属任务确认发布步骤。",
        "verified_sent_not_current": "核对 manifest 代次与候选版本，确认未切换原因后人工登记结论。",
        "verified_job_ended": "任务已结束/取消；人工核查候选是否仍应发布，不自动重传或删源。",
        "verified_job_missing": "确认候选所属任务记录；保留版本证据供人工判断。",
        "verified_job_incomplete": "查看任务生命周期与失败原因，再人工决定是否登记保留当前索引。",
        "failed_candidate_old_current": "查看候选失败证据；旧 current 的远端可读性需单独核查，不能凭旧索引判断。",
        "failed_candidate_no_current": "该文件没有可读 current；查看失败 check 与任务后人工决定下一步。",
        "quarantine_conflict": "查看隔离记录与占用者；确认原路径和隔离对象后再人工处理。",
        "cleanup_unknown": "查看清理回执、隔离定位与未完成 intent；未确认前不要自动移动或删除源文件。",
        "cleanup_retry_waiting": "尚未到重试时间；先核查失败原因，不会在等待窗口内新建 intent。",
        "cleanup_interrupted": "查看清理回执与所属任务；确认是否有 worker 未完成或需要人工收尾。",
        "cleanup_failed": "查看清理错误与 gate 证据；人工确认后再重试。",
        "source_retained": "确认源文件保留原因，再决定后续人工处理。",
        "historical_deleted_marker": "历史删除标记不追认为当前删除；不自动清理或恢复。",
        "legacy_cleanup_unknown": "历史证据未知；仅保留记录，不作为当前可操作清理。",
        "verified_pending_review": "该候选尚未人工核查；查看对比与证据后登记结论。",
    }.get(reason, "查看证据后人工登记结论；本页不执行发布、重传或删除。")


def _forbidden(reason: str) -> list[str]:
    out = ["不自动重传或重新校验远端媒体内容", "不自动发布/回滚 current 版本", "不自动删除或移动源文件"]
    if reason.startswith("cleanup_") or reason in {"quarantine_conflict", "source_retained"}:
        out.append("不覆盖原路径占用者，不猜测隔离对象身份")
    if reason.startswith("verified"):
        out.append("不因旧 manifest 指针宣称候选已可恢复")
    return out


def _plan(reason: str) -> dict[str, Any]:
    return {
        "reason_code": reason,
        "reason_label": REASON_LABELS.get(reason, reason),
        "explanation": (
            "只读预演：基于当前数据库证据给出核查建议；登记人工结论不会改变归档、清理、发布或远端内容。"
        ),
        "forbidden_actions": _forbidden(reason),
        "next_step": _next_step(reason),
    }


def _parts_map(parts: Iterable[Any]) -> tuple[tuple[Any, ...], ...]:
    return tuple(
        sorted(
            (
                int(getattr(p, "idx", 0) or 0),
                int(getattr(p, "offset", 0) or 0),
                int(getattr(p, "length", 0) or 0),
                int(getattr(p, "message_id", 0) or 0),
                int(getattr(p, "channel_id", 0) or 0),
                int(getattr(p, "document_id", 0) or 0),
                int(getattr(p, "document_dc_id", 0) or 0),
                int(getattr(p, "document_size", 0) or 0),
                int(getattr(p, "remote_account_id", 0) or 0),
            )
            for p in parts
        )
    )


def _parts_from_json(raw: Any) -> tuple[Any, ...]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = []
    out = []
    for p in raw or []:
        if not isinstance(p, dict):
            continue
        out.append(tuple(int(p.get(k) or 0) for k in PART_FIELDS))
    return tuple(sorted(out))


def _parse_manifest(payload: Any) -> dict[str, Any] | None:
    if not payload:
        return None
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, str):
        try:
            value = json.loads(payload)
            return value if isinstance(value, dict) else None
        except Exception:
            return None
    return None


def _manifest_view(
    row: Any,
    version: Any | None,
    job: LibraryJob | None,
    parts: tuple[Any, ...] | None,
    ledger: LibraryManifestGeneration | None,
) -> dict[str, Any]:
    """Evidence for one candidate/current version, never inferred from job.status."""
    generation = int(getattr(job, "manifest_generation", 0) or 0) if job is not None else 0
    message_id = int(getattr(job, "manifest_message_id", 0) or 0) if job is not None else 0
    ledger_sent = ledger is not None and str(ledger.state) == "sent"
    code = "no_job"
    member = False
    if job is None:
        if version is not None and int(getattr(version, "job_id", 0) or 0):
            code = "job_missing"
        elif row is not None:
            code = "no_job"
    elif job.library_id != row.library_id:
        code = "scope_mismatch"
    elif job.status in ACTIVE_JOBS and not ledger_sent:
        code = "not_sent"
    elif not ledger_sent and not message_id and str(job.manifest_state or "none") in {"none", "pending", "failed"}:
        code = "not_sent"
    elif not ledger_sent:
        if message_id or str(job.manifest_state or "") == "sent":
            code = "sent_without_ledger"  # legacy pointer only
        else:
            code = "not_sent"
    else:
        payload = _parse_manifest(job.manifest_payload)
        if payload is None:
            code = "sent_unknown_payload"
        else:
            files = payload.get("files") if isinstance(payload, dict) else None
            if not isinstance(files, list):
                code = "sent_unknown_payload"
            else:
                rel_path = str(getattr(row, "rel_path", "") or "")
                path_entries = [f for f in files if isinstance(f, dict) and str(f.get("rel_path", "")) == rel_path]
                if not path_entries:
                    code = "sent_not_in_manifest"
                elif version is not None:
                    self_version = str(getattr(version, "version_uuid", "") or "")
                    matching = [f for f in path_entries if str(f.get("version_uuid", "")) == self_version]
                    if not matching:
                        code = "sent_not_member"
                    else:
                        entry = matching[0]
                        expected_parts = parts if parts is not None else ()
                        entry_parts = tuple(
                            sorted(
                                tuple(int(p.get(k) or 0) for k in PART_FIELDS)
                                for p in (entry.get("parts") or [])
                                if isinstance(p, dict)
                            )
                        )
                        attrs_match = (
                            int(entry.get("size") or 0) == int(getattr(version, "size", 0) or 0)
                            and str(entry.get("sha256", "")) == str(getattr(version, "sha256", "") or "")
                            and str(entry.get("hash_provenance", "")) == str(getattr(version, "hash_provenance", "") or "")
                        )
                        if attrs_match and entry_parts == expected_parts and expected_parts:
                            code = "sent_member"
                            member = True
                        else:
                            code = "sent_payload_mismatch"
                else:
                    code = "sent_not_member"
    return {
        "evidence": code,
        "sent": bool(ledger_sent),
        "member": member,
        "generation": int(ledger.generation or 0) if ledger is not None else generation,
        "job_generation": generation,
        "message_id": int(ledger.message_id or 0) if ledger is not None else message_id,
        "uuid": str(ledger.uuid or "") if ledger is not None else "",
        "ledger_state": str(ledger.state or "") if ledger is not None else "",
        "ledger_present": ledger is not None,
        "legacy_pointer": code in {"sent_without_ledger", "legacy_pointer"},
    }


EVIDENCE_LABELS = {
    "sent_member": "Manifest 已发送且收录此候选",
    "sent_not_member": "Manifest 已发送但未收录此候选版本",
    "sent_payload_mismatch": "Manifest 已发送但内容/布局不匹配",
    "sent_not_in_manifest": "Manifest 已发送但未包含此文件",
    "sent_without_ledger": "仅有任务消息指针/legacy（无 ledger 回执）",
    "sent_unknown_payload": "Ledger 显示已发送但 payload 缺失/不可读",
    "not_sent": "尚未发送 Manifest",
    "no_job": "无关联任务",
    "job_missing": "候选所属任务记录缺失",
    "scope_mismatch": "任务库范围不匹配",
}


def _version_item(
    row: Any,
    version: LibraryFileVersion,
    current: LibraryFileVersion | None,
    job: LibraryJob | None,
    ledger: LibraryManifestGeneration | None,
    parts: tuple[Any, ...],
    check: LibraryFileCheck | None,
) -> dict[str, Any]:
    active = _job_active(job)
    sent = ledger is not None and str(ledger.state) == "sent"
    state = str(version.state or "")
    if state == "failed":
        reason = "failed_candidate_old_current" if current is not None else "failed_candidate_no_current"
        kind = KIND_FAILED
    else:
        kind = KIND_VERIFIED
        if job is None:
            reason = "verified_job_missing"
        elif active:
            reason = "verified_publish_waiting" if sent else "verified_manifest_pending"
        elif job.status == "done" and sent:
            reason = "verified_job_incomplete" if job.done < job.total else "verified_publish_waiting"
        elif sent:
            reason = "verified_sent_not_current"
        else:
            reason = "verified_job_ended"
    manifest = _manifest_view(row, version, job, parts, ledger)
    current_uuid = str(getattr(current, "version_uuid", "") or "") if current is not None else ""
    latest_check = None
    if check is not None:
        latest_check = {
            "id": int(check.id),
            "result": str(check.result or ""),
            "mode": str(check.mode or ""),
            "version_uuid": str(check.version_uuid or ""),
            "error_message": _redact(check.error_message or ""),
            "created_at": _iso(getattr(check, "created_at", None)),
        }
    cleanup = _cleanup_projection(row, version_uuid=str(version.version_uuid))
    item = _item_base(row, version_uuid=str(version.version_uuid), kind=kind)
    item.update({
        "active": bool(active),
        "bucket": "active" if active else "review",
        "kind": kind,
        "kind_label": KIND_LABELS[kind],
        "reason_code": reason,
        "reason_label": REASON_LABELS.get(reason, reason),
        "candidate_version_uuid": str(version.version_uuid or ""),
        "candidate_state": state,
        "candidate_job_id": int(version.job_id or 0) or int(getattr(job, "id", 0) or 0) or None,
        "job_id": int(version.job_id or 0) or None,
        "job_status": str(job.status) if job is not None else None,
        "job_kind": str(job.kind) if job is not None else None,
        "manifest_state": str(job.manifest_state or "none") if job is not None else "none",
        "manifest_evidence": manifest["evidence"],
        "manifest_evidence_label": EVIDENCE_LABELS.get(manifest["evidence"], manifest["evidence"]),
        "manifest_generation": int(manifest["generation"]),
        "manifest_job_generation": int(manifest["job_generation"]),
        "manifest_message_id": int(manifest["message_id"]) or None,
        "manifest_member": bool(manifest["member"]),
        "manifest_ledger_present": bool(manifest["ledger_present"]),
        "manifest_ledger_state": manifest["ledger_state"],
        "candidate_size": int(version.size or 0),
        "candidate_sha256": str(version.sha256 or ""),
        "hash_provenance": str(version.hash_provenance or "legacy_unknown"),
        "candidate_provenance": str(version.hash_provenance or "legacy_unknown"),
        "candidate_part_count": len(parts),
        "candidate_part_map": [list(p) for p in parts],
        "current_version_uuid": current_uuid or None,
        "current_exists": current is not None and _current_exists(row),
        "latest_check": latest_check,
        "checks_total": int(getattr(check, "id", 0) and 1 or 0),
        "cleanup": cleanup,
        "cleanup_state": cleanup["source_state"],
        "cleanup_reason": cleanup["reason"],
        "cleanup_retry": cleanup["retry"],
        "source_cleanup_state": cleanup["source_state"],
        "source_deleted_at": _iso(getattr(row, "source_deleted_at", None)),
        "updated_at": _iso(getattr(version, "published_at", None) or getattr(version, "updated_at", None) or getattr(row, "updated_at", None)),
        "created_at": _iso(getattr(version, "created_at", None) or getattr(row, "created_at", None)),
        "next_step": _next_step(reason),
        "plan": _plan(reason),
    })
    item["evidence_fingerprint"] = _fingerprint(item)
    return item


def _item_base(row: Any, *, version_uuid: str = "", kind: str = "") -> dict[str, Any]:
    return {
        "id": f"{kind}:{row.id}:{version_uuid or 'file'}",
        "kind": kind,
        "file_id": int(row.id),
        "library_id": int(row.library_id),
        "rel_path": str(row.rel_path or ""),
        "name": str(row.name or ""),
        "media_kind": str(getattr(row, "media_kind", "") or ""),
        "size": int(getattr(row, "size", 0) or 0),
        "file_status": str(getattr(row, "status", "") or ""),
        "version_uuid": version_uuid or None,
        "current_version_uuid": str(getattr(row, "version_uuid", "") or "") or None,
        "current_exists": _current_exists(row),
        "source_state": _source_state(row),
        "source_deleted_at": _iso(getattr(row, "source_deleted_at", None)),
        "cleanup_state": str(getattr(row, "cleanup_state", "") or ""),
        "cleanup_reason": _redact(getattr(row, "cleanup_reason", "") or getattr(row, "cleanup_error", "") or ""),
        "created_at": _iso(getattr(row, "created_at", None)),
        "updated_at": _iso(getattr(row, "updated_at", None)),
        "active": False,
        "bucket": "review",
        "job_id": None,
        "candidate_job_id": None,
        "job_status": None,
        "job_kind": None,
        "manifest_state": "none",
        "manifest_evidence": "no_job",
        "manifest_evidence_label": EVIDENCE_LABELS["no_job"],
        "manifest_generation": 0,
        "manifest_message_id": None,
        "manifest_member": False,
        "candidate_version_uuid": None,
        "candidate_state": None,
        "candidate_size": int(getattr(row, "size", 0) or 0),
        "candidate_provenance": str(getattr(row, "hash_provenance", "") or "legacy_unknown"),
        "candidate_part_count": int(getattr(row, "part_count", 0) or 0),
        "latest_check": None,
        "cleanup": {},
        "next_step": "",
        "plan": {},
    }


def _cleanup_projection(row: Any, *, version_uuid: str | None = None) -> dict[str, Any]:
    state = _source_state(row)
    latest_intent = getattr(row, "latest_intent", None)
    latest_receipt = getattr(row, "latest_receipt", None)
    retry = None
    if latest_intent is not None:
        retry = {
            "attempt_id": str(latest_intent.attempt_id or ""),
            "state": str(latest_intent.state or ""),
            "outcome": str(latest_intent.outcome or ""),
            "detail": _redact(latest_intent.detail or ""),
            "retry_count": int(latest_intent.retry_count or 0),
            "next_retry_at": _iso(latest_intent.next_retry_at),
            "last_error": _redact(latest_intent.last_error or ""),
            "quarantine_locator": _locator(latest_intent.quarantine_path),
            "source_locator": _locator(latest_intent.source_path),
        }
    return {
        "source_state": state,
        "cleanup_state": str(getattr(row, "cleanup_state", "") or ""),
        "reason": _redact(getattr(row, "cleanup_reason", "") or getattr(row, "cleanup_error", "") or ""),
        "receipt_present": _has_receipt(row),
        "receipt": {
            "id": int(latest_receipt.id),
            "state": str(latest_receipt.state or ""),
            "reason": _redact(latest_receipt.reason or ""),
            "version_uuid": str(latest_receipt.version_uuid or ""),
        } if latest_receipt is not None else None,
        "retry": retry,
        "checked_at": _iso(getattr(row, "cleanup_checked_at", None)),
    }


def _cleanup_item(row: Any) -> dict[str, Any] | None:
    state = _source_state(row)
    intent = getattr(row, "latest_intent", None)
    unresolved = intent is not None and str(intent.state) in UNRESOLVED
    if state == "historical_deleted_marker":
        return None
    if state not in {"failed", "deleting", "quarantine_conflict", "unknown"} and not (
        state == "retained" and (getattr(row, "cleanup_error", "") or getattr(row, "cleanup_reason", ""))
    ) and not unresolved:
        return None
    if state == "quarantine_conflict":
        reason = "quarantine_conflict"
    elif state == "unknown":
        reason = "cleanup_unknown"
    elif intent is not None and str(intent.state) == "quarantine_conflict":
        reason = "quarantine_conflict"
    elif intent is not None and str(intent.state) == "unknown":
        reason = "cleanup_unknown"
    elif intent is not None and str(intent.state) == "failed" and intent.next_retry_at is not None:
        reason = "cleanup_retry_waiting"
    elif state == "deleting":
        reason = "cleanup_interrupted"
    elif state in {"failed", "retained"}:
        reason = "cleanup_failed" if (state == "failed" or getattr(row, "cleanup_error", "")) else "source_retained"
    else:
        reason = "source_retained"
    job = getattr(row, "cleanup_job", None)
    job_id = int(getattr(job, "id", 0) or 0) or int(getattr(row, "job_id", 0) or 0) or None
    active = state == "deleting"
    cleanup = _cleanup_projection(row)
    item = _item_base(row, kind=KIND_CLEANUP)
    item.update({
        "active": bool(active),
        "bucket": "active" if active else "review",
        "kind": KIND_CLEANUP,
        "kind_label": KIND_LABELS[KIND_CLEANUP],
        "reason_code": reason,
        "reason_label": REASON_LABELS[reason],
        "job_id": job_id,
        "candidate_job_id": job_id,
        "job_status": str(job.status) if job is not None else None,
        "job_kind": str(job.kind) if job is not None else None,
        "candidate_version_uuid": str(getattr(intent, "version_uuid", "") or "") or str(row.version_uuid or "") or None,
        "candidate_state": state,
        "manifest_evidence": "not_applicable",
        "manifest_evidence_label": "不适用于清理记录",
        "cleanup": cleanup,
        "cleanup_state": state,
        "cleanup_reason": cleanup["reason"],
        "cleanup_retry": cleanup["retry"],
        "source_cleanup_state": state,
        "next_step": _next_step(reason),
        "plan": _plan(reason),
    })
    item["evidence_fingerprint"] = _fingerprint(item)
    return item


def _history_item(row: Any) -> dict[str, Any] | None:
    state = _source_state(row)
    if state != "historical_deleted_marker":
        return None
    reason = "historical_deleted_marker"
    item = _item_base(row, kind=KIND_HISTORY)
    item.update({
        "bucket": "history",
        "kind": KIND_HISTORY,
        "kind_label": KIND_LABELS[KIND_HISTORY],
        "reason_code": reason,
        "reason_label": REASON_LABELS[reason],
        "cleanup": _cleanup_projection(row),
        "cleanup_state": state,
        "source_cleanup_state": state,
        "next_step": _next_step(reason),
        "plan": _plan(reason),
    })
    item["evidence_fingerprint"] = _fingerprint(item)
    return item


def _fingerprint(item: dict[str, Any]) -> str:
    """Stable hash of persisted facts that justify the current conclusion."""
    check = item.get("latest_check") or {}
    cleanup = item.get("cleanup") or {}
    intent = cleanup.get("retry") or {}
    facts = [
        item.get("library_id"), item.get("file_id"), item.get("kind"),
        item.get("version_uuid"), item.get("candidate_version_uuid"),
        item.get("current_version_uuid"), item.get("current_exists"),
        item.get("candidate_state"), item.get("candidate_size"), item.get("candidate_sha256"),
        item.get("candidate_provenance"), item.get("candidate_part_count"),
        item.get("job_id"), item.get("candidate_job_id"), item.get("job_status"),
        item.get("manifest_state"), item.get("manifest_evidence"), item.get("manifest_generation"),
        item.get("manifest_job_generation"), item.get("manifest_message_id"),
        item.get("manifest_member"), item.get("manifest_ledger_present"),
        check.get("id"), check.get("result"), check.get("version_uuid"),
        cleanup.get("source_state"), cleanup.get("cleanup_state"), cleanup.get("reason"),
        (cleanup.get("receipt") or {}).get("id"), (cleanup.get("receipt") or {}).get("state"),
        (cleanup.get("receipt") or {}).get("version_uuid"),
        intent.get("attempt_id"), intent.get("state"), intent.get("outcome"),
        intent.get("retry_count"), intent.get("next_retry_at"),
        item.get("source_deleted_at"),
    ]
    raw = json.dumps(facts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _history_marker_sql():
    """SQL form of ``_source_state == historical_deleted_marker``."""
    return and_(
        LibraryFile.source_deleted_at.is_not(None),
        not_(and_(
            LibraryFile.cleanup_state.in_(("cleaned", "deleted")),
            LibraryFile.cleanup_receipt.is_not(None),
        )),
    )


async def _load_rows(session, library_id: int, *, rows_mode: str = "nonhistory", file_id: int | None = None) -> list[Any]:
    cols = [
        LibraryFile.id, LibraryFile.library_id, LibraryFile.rel_path, LibraryFile.name,
        LibraryFile.media_kind, LibraryFile.size, LibraryFile.status, LibraryFile.version_uuid,
        LibraryFile.sha256, LibraryFile.hash_provenance, LibraryFile.job_id,
        LibraryFile.watch_source_id, LibraryFile.cleanup_state, LibraryFile.cleanup_reason,
        LibraryFile.cleanup_error, LibraryFile.cleanup_checked_at, LibraryFile.source_deleted_at,
        LibraryFile.source_path, LibraryFile.source_ino, LibraryFile.source_dev,
        LibraryFile.cleanup_receipt.isnot(None).label("has_receipt"),
        LibraryFile.parts_json.isnot(None).label("has_parts"), LibraryFile.created_at,
        LibraryFile.updated_at, LibraryFile.verified_at, LibraryFile.uploaded_at,
    ]
    statement = select(*cols).where(
        LibraryFile.library_id == library_id, LibraryFile.deleted_at.is_(None)
    )
    if file_id is not None:
        statement = statement.where(LibraryFile.id == file_id)
    if rows_mode == "nonhistory":
        statement = statement.where(not_(_history_marker_sql()))
    elif rows_mode == "history":
        statement = statement.where(_history_marker_sql())
    result = await session.execute(statement.order_by(LibraryFile.id))
    from types import SimpleNamespace
    rows = [SimpleNamespace(**r._mapping) for r in result.all()]
    # Persisted review data is loaded once; no per-row query.
    review_query = select(LibraryArchiveReview).where(LibraryArchiveReview.library_id == library_id)
    if file_id is not None:
        review_query = review_query.where(LibraryArchiveReview.file_id == file_id)
    reviews = list((await session.execute(review_query)).scalars().all())
    return rows, reviews


async def _collect(session, library_id: int, *, rows_mode: str = "nonhistory", file_id: int | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    rows, reviews = await _load_rows(session, library_id, rows_mode=rows_mode, file_id=file_id)
    file_ids = [r.id for r in rows]
    versions: list[LibraryFileVersion] = []
    if file_ids:
        version_query = select(LibraryFileVersion).where(
            LibraryFileVersion.state.in_(("current", "verified", "failed")),
        )
        if file_id is not None:
            version_query = version_query.where(LibraryFileVersion.file_id == file_id)
        else:
            version_query = version_query.where(
                LibraryFileVersion.file_id.in_(select(LibraryFile.id).where(LibraryFile.library_id == library_id))
            )
        versions = list((await session.execute(version_query.order_by(LibraryFileVersion.id.desc()))).scalars().all())
    versions_by_file: dict[int, list[LibraryFileVersion]] = {}
    current_by_file: dict[int, LibraryFileVersion] = {}
    candidate_versions: list[LibraryFileVersion] = []
    for v in versions:
        versions_by_file.setdefault(v.file_id, []).append(v)
        if v.state == "current":
            current_by_file.setdefault(v.file_id, v)
        elif v.state in {"verified", "failed"}:
            candidate_versions.append(v)
    candidate_file_ids = {v.file_id for v in candidate_versions}
    cleanup_file_ids = {r.id for r in rows if _source_state(r) not in {"deleted", "not_recorded", "not_applicable", "historical_deleted_marker"}}
    needed_files = candidate_file_ids | cleanup_file_ids
    job_ids = {int(v.job_id or 0) for v in candidate_versions} | {int(v.job_id or 0) for v in current_by_file.values() if v.file_id in candidate_file_ids}
    job_ids |= {int(r.job_id or 0) for r in rows if r.id in cleanup_file_ids}
    jobs: dict[int, LibraryJob] = {}
    if job_ids:
        jobs = {
            j.id: j for j in (await session.execute(
                select(LibraryJob).where(LibraryJob.id.in_(job_ids)).order_by(LibraryJob.id)
            )).scalars().all()
        }
    version_parts: dict[tuple[int, str], tuple[Any, ...]] = {}
    if candidate_versions or (needed_files and current_by_file):
        part_rows = list((await session.execute(
            select(LibraryPart).where(
                LibraryPart.file_id.in_(needed_files),
                or_(
                    LibraryPart.version_uuid.in_([v.version_uuid for v in candidate_versions] or [""]),
                    LibraryPart.version_uuid.in_([v.version_uuid for v in current_by_file.values() if v.file_id in candidate_file_ids] or [""]),
                ),
            )
        )).scalars().all())
        grouped_parts: dict[tuple[int, str], list[Any]] = {}
        for p in part_rows:
            grouped_parts.setdefault((p.file_id, str(p.version_uuid or "")), []).append(p)
        for key, values in grouped_parts.items():
            version_parts[key] = _parts_map(values)
    ledger_by_job: dict[int, LibraryManifestGeneration] = {}
    if job_ids:
        ledgers = list((await session.execute(
            select(LibraryManifestGeneration).where(LibraryManifestGeneration.job_id.in_(job_ids), LibraryManifestGeneration.state == "sent").order_by(LibraryManifestGeneration.generation.desc(), LibraryManifestGeneration.id.desc())
        )).scalars().all())
        for g in ledgers:
            ledger_by_job.setdefault(g.job_id, g)
    latest_check: dict[tuple[int, str], LibraryFileCheck] = {}
    if candidate_versions:
        checks = list((await session.execute(
            select(LibraryFileCheck).where(LibraryFileCheck.file_id.in_(candidate_file_ids)).order_by(LibraryFileCheck.id.desc())
        )).scalars().all())
        for c in checks:
            latest_check.setdefault((c.file_id, str(c.version_uuid or "")), c)
    latest_receipt: dict[int, LibrarySourceCleanup] = {}
    latest_intent: dict[int, LibraryQuarantineIntent] = {}
    if cleanup_file_ids:
        receipts = list((await session.execute(
            select(LibrarySourceCleanup).where(LibrarySourceCleanup.file_id.in_(cleanup_file_ids)).order_by(LibrarySourceCleanup.id.desc())
        )).scalars().all())
        for r in receipts:
            latest_receipt.setdefault(r.file_id, r)
        intents = list((await session.execute(
            select(LibraryQuarantineIntent).where(LibraryQuarantineIntent.file_id.in_(cleanup_file_ids)).order_by(LibraryQuarantineIntent.id.desc())
        )).scalars().all())
        for i in intents:
            latest_intent.setdefault(i.file_id, i)
    for row in rows:
        row.latest_receipt = latest_receipt.get(row.id)
        row.latest_intent = latest_intent.get(row.id)
        row.cleanup_job = jobs.get(int(row.job_id or 0)) if row.id in cleanup_file_ids else None
    items: list[dict[str, Any]] = []
    for row in rows:
        current = current_by_file.get(row.id)
        for version in versions_by_file.get(row.id, []):
            if version.state not in {"verified", "failed"}:
                continue
            job = jobs.get(int(version.job_id or 0))
            ledger = ledger_by_job.get(int(version.job_id or 0)) if job is not None else None
            parts = version_parts.get((row.id, str(version.version_uuid or "")), _parts_from_json(version.parts_json))
            check = latest_check.get((row.id, str(version.version_uuid or "")))
            items.append(_version_item(row, version, current, job, ledger, parts, check))
        cleanup = _cleanup_item(row)
        if cleanup is not None:
            items.append(cleanup)
        history = _history_item(row)
        if history is not None:
            items.append(history)
    reviews_by_key = {(r.file_id, r.issue_key): r for r in reviews}
    for item in items:
        _attach_review(item, reviews_by_key.get((item["file_id"], _issue_key(item))))
    return items, rows, reviews_by_key


def _issue_key(item: dict[str, Any]) -> str:
    kind = str(item.get("kind") or "")
    version = str(item.get("candidate_version_uuid") or item.get("version_uuid") or "") if kind in {KIND_VERIFIED, KIND_FAILED} else ""
    return f"{kind}:{version or 'file'}"


def _attach_review(item: dict[str, Any], review: LibraryArchiveReview | None) -> None:
    if item.get("kind") == KIND_HISTORY:
        item["reviewed"] = False
        item["needs_review"] = False
        item["review"] = None
        return
    if review is None:
        item["reviewed"] = False
        item["needs_review"] = not bool(item.get("active"))
        item["review"] = None
        return
    fresh = str(review.evidence_fingerprint or "") == str(item.get("evidence_fingerprint") or "")
    status = str(review.status or "reopened")
    # A human note must never silence an active workflow or an unresolved
    # quarantine conflict/unknown. Those remain in the alert scope until the
    # underlying safety fact changes.
    protected = bool(item.get("active")) or (
        item.get("kind") == KIND_CLEANUP
        and item.get("reason_code") in {"quarantine_conflict", "cleanup_unknown", "cleanup_retry_waiting"}
    )
    reviewed = fresh and status == "reviewed" and not protected
    item["review"] = {
        "id": int(review.id),
        "status": status,
        "status_label": REVIEW_LABELS.get(status, status),
        "note": review.note or "",
        "revision": int(review.revision or 0),
        "reviewer_id": int(review.reviewer_id or 0),
        "reviewer_name": review.reviewer_name or "",
        "reviewed_at": _iso(review.reviewed_at),
        "reopened_at": _iso(review.reopened_at),
        "evidence_fingerprint": review.evidence_fingerprint,
        "fresh": fresh,
        "stale": not fresh,
    }
    item["reviewed"] = reviewed
    item["needs_review"] = bool(
        (item.get("kind") == KIND_CLEANUP and item.get("reason_code") in {"quarantine_conflict", "cleanup_unknown", "cleanup_retry_waiting"})
        or (not reviewed and not item.get("active") and status != "reopened")
    )
    if not fresh and status == "reviewed":
        item["reason_code"] = "verified_pending_review" if item.get("kind") == KIND_VERIFIED else item.get("reason_code")
        item["review_stale"] = True


async def collect_exceptions(session, library_id: int) -> list[dict[str, Any]]:
    # Compatibility API for flat version view/export.  It intentionally loads
    # history too; the file-grouped workbench uses the filtered path below.
    items, _rows, _reviews = await _collect(session, library_id, rows_mode="all")
    return items


async def collect_file_exceptions(session, library_id: int, file_id: int) -> list[dict[str, Any]]:
    """Single-file projection for exact detail/review target checks."""
    items, _rows, _reviews = await _collect(session, library_id, rows_mode="all", file_id=file_id)
    return items


def summarize(items: list[dict[str, Any]], library_id: int) -> dict[str, Any]:
    by_kind = {kind: 0 for kind in KINDS}
    for item in items:
        by_kind[item["kind"]] = by_kind.get(item["kind"], 0) + 1
    files = {item["file_id"] for item in items}
    reviewable = [i for i in items if i["kind"] != KIND_HISTORY]
    pending = [i for i in reviewable if i.get("needs_review")]
    reviewed = [i for i in reviewable if i.get("reviewed")]
    active = [i for i in items if i.get("active")]
    history = [i for i in items if i["kind"] == KIND_HISTORY]
    open_items = [i for i in reviewable if not i.get("active") and not i.get("reviewed")]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "library_id": int(library_id),
        "total": len(items),
        "open": len(open_items),
        "active": len(active),
        "history": len(history),
        "needs_review_files": len({i["file_id"] for i in pending}),
        "needs_review_versions": len(pending),
        "reviewed_files": len({i["file_id"] for i in reviewed}),
        "reviewed_versions": len(reviewed),
        "active_files": len({i["file_id"] for i in active}),
        "active_versions": len(active),
        "history_files": len({i["file_id"] for i in history}),
        "history_items": len(history),
        "total_files": len(files),
        "by_kind": by_kind,
    }


def _matches(item: dict[str, Any], *, kind: str, scope: str, review: str, q: str, job_id: int | None, candidate_state: str, manifest_evidence: str) -> bool:
    if kind != "all" and item["kind"] != kind:
        return False
    if scope == "open":
        if item["kind"] == KIND_HISTORY or item.get("active") or item.get("reviewed"):
            return False
    elif scope == "active":
        if not item.get("active"):
            return False
    elif scope == "history":
        if item["kind"] != KIND_HISTORY:
            return False
    elif scope == "reviewed":
        if not item.get("reviewed"):
            return False
    if review and review != "all":
        rev = item.get("review") or {}
        if review == "pending":
            if not item.get("needs_review") and not rev.get("stale"):
                return False
        elif review == "reviewed":
            if not item.get("reviewed"):
                return False
        elif review == "stale":
            if not rev.get("stale"):
                return False
        elif review in REVIEW_STATUSES:
            if rev.get("status") != review:
                return False
    if job_id is not None and item.get("job_id") != job_id and item.get("candidate_job_id") != job_id:
        return False
    if candidate_state:
        if item["kind"] not in {KIND_VERIFIED, KIND_FAILED}:
            return False
        if candidate_state == "failed" and item.get("candidate_state") != "failed":
            return False
        if candidate_state == "verified" and not (item.get("candidate_state") == "verified"):
            return False
    if manifest_evidence:
        if item["kind"] not in {KIND_VERIFIED, KIND_FAILED}:
            return False
        ev = str(item.get("manifest_evidence") or "")
        if manifest_evidence == "member" and ev != "sent_member":
            return False
        if manifest_evidence == "conflict" and ev not in {"sent_not_member", "sent_payload_mismatch", "sent_not_in_manifest", "sent_unknown_payload", "scope_mismatch"}:
            return False
        if manifest_evidence == "pointer" and ev != "sent_without_ledger":
            return False
        if manifest_evidence == "none" and ev not in {"not_sent", "no_job", "job_missing"}:
            return False
        if manifest_evidence not in {"member", "conflict", "pointer", "none"} and ev != manifest_evidence:
            return False
    if q:
        needle = q.strip().lower()
        hay = " ".join(str(item.get(k) or "") for k in ("rel_path", "name", "reason_code", "reason_label", "candidate_version_uuid", "version_uuid", "manifest_evidence_label")).lower()
        if needle not in hay:
            return False
    return True


def _sort_items(items: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    if sort == "name":
        return sorted(items, key=lambda i: (str(i.get("rel_path") or "").lower(), i["id"]))
    if sort == "job":
        return sorted(items, key=lambda i: (-int(i.get("candidate_job_id") or i.get("job_id") or 0), i["id"]))
    if sort == "size":
        return sorted(items, key=lambda i: (-int(i.get("candidate_size") or i.get("size") or 0), i["id"]))
    return sorted(items, key=lambda i: (str(i.get("updated_at") or ""), i["id"]), reverse=True)


def filter_exceptions(items: list[dict[str, Any]], *, kind: str = "all", scope: str = "open", q: str = "", job_id: int | None = None, sort: str = "recent", review: str = "", candidate_state: str = "", manifest_evidence: str = "") -> list[dict[str, Any]]:
    out = [i for i in items if _matches(i, kind=kind, scope=scope, review=review, q=q, job_id=job_id, candidate_state=candidate_state, manifest_evidence=manifest_evidence)]
    return _sort_items(out, sort)


def _group_item(group: dict[str, Any]) -> dict[str, Any]:
    return {
        "group_id": group["group_id"],
        "file_id": group["file_id"],
        "library_id": group["library_id"],
        "rel_path": group["rel_path"],
        "name": group["name"],
        "media_kind": group["media_kind"],
        "size": group["size"],
        "current": group["current"],
        "candidate_count": group["candidate_count"],
        "candidate_total": group["candidate_total"],
        "job_ids": group["job_ids"],
        "job_count": group["job_count"],
        "primary_kind": group["primary_kind"],
        "primary_reason_code": group["primary_reason_code"],
        "primary_reason_label": group["primary_reason_label"],
        "priority": group["priority"],
        "latest_at": group["latest_at"],
        "review_progress": group["review_progress"],
        "reviewed": group["reviewed"],
        "needs_review": group["needs_review"],
        "active": group["active"],
        "items": group["items"],
        "next_step": group["next_step"],
    }


async def _history_count(session, library_id: int) -> int:
    return int((await session.execute(
        select(func.count()).select_from(LibraryFile).where(
            LibraryFile.library_id == library_id,
            LibraryFile.deleted_at.is_(None),
            _history_marker_sql(),
        )
    )).scalar() or 0)


def _include_history_count(summary: dict[str, Any], history_count: int) -> None:
    if history_count:
        summary["total"] += history_count
        summary["history"] += history_count
        summary["history_files"] += history_count
        summary["history_items"] += history_count
        summary["total_files"] += history_count
        summary["by_kind"][KIND_HISTORY] += history_count


async def collect_version_view(session, library_id: int, *, kind: str = "all", scope: str = "open", q: str = "", job_id: int | None = None, sort: str = "recent", review: str = "", candidate_state: str = "", manifest_evidence: str = "") -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Flat version view with the same SQL history filter as the grouped view."""
    items, _rows, _reviews = await _collect(session, library_id, rows_mode="nonhistory")
    summary = summarize(items, library_id)
    _include_history_count(summary, await _history_count(session, library_id))
    display_items = items
    if scope in {"history", "all"} or kind == KIND_HISTORY:
        history_items, _hrows, _hreviews = await _collect(session, library_id, rows_mode="history")
        display_items = items + history_items
    filtered = filter_exceptions(
        display_items, kind=kind, scope=scope, q=q, job_id=job_id, sort=sort,
        review=review, candidate_state=candidate_state, manifest_evidence=manifest_evidence,
    )
    return filtered, summary


async def collect_groups(session, library_id: int, *, kind: str = "all", scope: str = "open", q: str = "", job_id: int | None = None, sort: str = "recent", review: str = "", candidate_state: str = "", manifest_evidence: str = "") -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    # Default/open views are the hot path: the 15k+ historical deleted markers
    # are filtered in SQL and only counted, never materialised as ORM rows.
    items, _rows, _reviews = await _collect(session, library_id, rows_mode="nonhistory")
    summary = summarize(items, library_id)
    _include_history_count(summary, await _history_count(session, library_id))
    display_items = items
    if scope in {"history", "all"} or kind == KIND_HISTORY:
        history_items, _hrows, _hreviews = await _collect(session, library_id, rows_mode="history")
        display_items = items + history_items
    filtered = [i for i in display_items if _matches(i, kind=kind, scope=scope, review=review, q=q, job_id=job_id, candidate_state=candidate_state, manifest_evidence=manifest_evidence)]
    filtered = _sort_items(filtered, sort)
    grouped: dict[int, list[dict[str, Any]]] = {}
    for item in filtered:
        grouped.setdefault(int(item["file_id"]), []).append(item)
    # Candidate/version totals use the unfiltered library facts for the same file.
    all_by_file: dict[int, list[dict[str, Any]]] = {}
    for item in items:
        all_by_file.setdefault(int(item["file_id"]), []).append(item)
    groups: list[dict[str, Any]] = []
    for file_id, matched in grouped.items():
        all_items = all_by_file[file_id]
        candidates = [i for i in matched if i["kind"] in {KIND_VERIFIED, KIND_FAILED}]
        all_candidates = [i for i in all_items if i["kind"] in {KIND_VERIFIED, KIND_FAILED}]
        reviewable_all = [i for i in all_items if i["kind"] != KIND_HISTORY]
        reviewed_all = [i for i in reviewable_all if i.get("reviewed")]
        primary = next((i for i in matched if i.get("active")), matched[0])
        # Prefer the most operationally urgent item for the row summary.
        for candidate in matched:
            if candidate["kind"] == KIND_CLEANUP and candidate["reason_code"] in {"quarantine_conflict", "cleanup_unknown", "cleanup_retry_waiting"}:
                primary = candidate
                break
        current = {
            "exists": bool(primary.get("current_exists")),
            "version_uuid": primary.get("current_version_uuid"),
            "state": "current" if primary.get("current_exists") else "absent",
        }
        first = _item_base_for_row(primary)
        candidate_jobs = sorted({int(i.get("candidate_job_id") or i.get("job_id") or 0) for i in all_candidates if (i.get("candidate_job_id") or i.get("job_id"))})
        cleanup_jobs = sorted({int(i.get("job_id") or 0) for i in all_items if i["kind"] == KIND_CLEANUP and i.get("job_id")})
        job_ids = sorted(set(candidate_jobs) | set(cleanup_jobs))
        active = any(bool(i.get("active")) for i in all_items)
        needs_review = any(i.get("needs_review") for i in all_items)
        reviewed = bool(reviewable_all) and len(reviewed_all) == len(reviewable_all)
        priority = "cleanup" if any(i["kind"] == KIND_CLEANUP for i in all_items) else (
            "failed" if any(i["kind"] == KIND_FAILED for i in all_items) else (
                "active" if active else ("verified" if all_candidates else "history")
            )
        )
        groups.append({
            "group_id": f"file:{file_id}",
            "file_id": file_id,
            "library_id": int(first.get("library_id") or 0),
            "rel_path": str(first.get("rel_path") or ""),
            "name": str(first.get("name") or ""),
            "media_kind": str(first.get("media_kind") or ""),
            "size": int(first.get("size") or 0),
            "current": current,
            "candidate_count": len(candidates),
            "candidate_total": len(all_candidates),
            "job_ids": job_ids,
            "job_count": len(job_ids),
            "primary_kind": primary["kind"],
            "primary_reason_code": primary["reason_code"],
            "primary_reason_label": primary["reason_label"],
            "priority": priority,
            "latest_at": max((i.get("updated_at") or "" for i in matched), default=""),
            "review_progress": f"{len(reviewed_all)}/{len(reviewable_all)}",
            "reviewed": reviewed,
            "needs_review": needs_review,
            "active": active,
            "items": matched,
            "next_step": primary.get("next_step") or "",
        })
    if sort == "name":
        groups.sort(key=lambda g: (g["rel_path"].lower(), g["file_id"]))
    elif sort == "job":
        groups.sort(key=lambda g: (-max(g["job_ids"] or [0]), -g["file_id"]))
    elif sort == "size":
        groups.sort(key=lambda g: (-g["size"], -g["file_id"]))
    else:
        groups.sort(key=lambda g: (g["latest_at"], g["file_id"]), reverse=True)
    return [_group_item(g) for g in groups], filtered, summary


def _item_base_for_row(item: dict[str, Any]) -> dict[str, Any]:
    return {k: item.get(k) for k in ("library_id", "rel_path", "name", "media_kind", "size")}


def _csv_value(value: Any) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, (list, dict)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if not isinstance(value, str):
        value = str(value)
    # Spreadsheet formula injection and control-character prefixes.
    if re.match(r"^[\s\x00-\x1f]*[=+\-@]", value):
        return "'" + value
    return value


def export_rows(items: list[dict[str, Any]], *, sanitize: bool = True) -> list[dict[str, Any]]:
    rows = []
    for item in items:
        check = item.get("latest_check") or {}
        rev = item.get("review") or {}
        rows.append({
            "group_id": f"file:{item.get('file_id')}",
            "file_id": item.get("file_id"),
            "library_id": item.get("library_id"),
            "rel_path": item.get("rel_path"),
            "kind": item.get("kind"),
            "kind_label": item.get("kind_label"),
            "reason_code": item.get("reason_code"),
            "reason_label": item.get("reason_label"),
            "current_version_uuid": item.get("current_version_uuid"),
            "current_exists": item.get("current_exists"),
            "candidate_version_uuid": item.get("candidate_version_uuid"),
            "candidate_state": item.get("candidate_state"),
            "candidate_job_id": item.get("candidate_job_id"),
            "job_id": item.get("job_id"),
            "job_status": item.get("job_status"),
            "manifest_evidence": item.get("manifest_evidence"),
            "manifest_generation": item.get("manifest_generation"),
            "manifest_message_id": item.get("manifest_message_id"),
            "candidate_size": item.get("candidate_size"),
            "hash_provenance": item.get("hash_provenance"),
            "latest_check_id": check.get("id"),
            "latest_check_result": check.get("result"),
            "cleanup_state": item.get("cleanup_state"),
            "cleanup_reason": item.get("cleanup_reason"),
            "review_status": rev.get("status"),
            "review_fresh": rev.get("fresh"),
            "needs_review": item.get("needs_review"),
            "updated_at": item.get("updated_at"),
        })
    return [{k: (_csv_value(v) if sanitize else v) for k, v in row.items()} for row in rows]


def export_group_rows(groups: list[dict[str, Any]], *, sanitize: bool = True) -> list[dict[str, Any]]:
    rows = []
    for g in groups:
        candidates = [i for i in g["items"] if i["kind"] in {KIND_VERIFIED, KIND_FAILED}]
        rows.append({
            "group_id": g["group_id"],
            "file_id": g["file_id"],
            "library_id": g["library_id"],
            "rel_path": g["rel_path"],
            "current_version_uuid": g["current"].get("version_uuid"),
            "current_index_exists": g["current"].get("exists"),
            "candidate_count": g["candidate_count"],
            "candidate_total": g["candidate_total"],
            "candidate_versions": [c.get("candidate_version_uuid") for c in candidates],
            "job_ids": g["job_ids"],
            "primary_kind": g["primary_kind"],
            "primary_reason_code": g["primary_reason_code"],
            "review_progress": g["review_progress"],
            "reviewed": g["reviewed"],
            "needs_review": g["needs_review"],
            "next_step": g["next_step"],
        })
    return [{k: (_csv_value(v) if sanitize else v) for k, v in row.items()} for row in rows]


def _version_compare(current: dict[str, Any] | None, candidate: dict[str, Any]) -> dict[str, Any]:
    if current is None:
        return {"result": "no_current", "label": "没有 current 版本可供对比", "verified_remote": False}
    if not current.get("hash_trusted") or not candidate.get("hash_trusted"):
        return {"result": "unconfirmed", "label": "哈希/provenance 证据不足，无法确认内容关系", "verified_remote": False}
    if int(current.get("size") or 0) != int(candidate.get("size") or 0):
        return {"result": "different", "label": "大小不同，内容摘要不同", "verified_remote": False}
    if str(current.get("sha256") or "") == str(candidate.get("sha256") or ""):
        return {"result": "identical_digest", "label": "大小与可信哈希相同（摘要一致，非实时远端校验）", "verified_remote": False}
    if str(current.get("sha256") or "") and str(candidate.get("sha256") or ""):
        return {"result": "different", "label": "可信哈希不同，内容摘要不同", "verified_remote": False}
    return {"result": "unconfirmed", "label": "缺少可比较的哈希，未确认", "verified_remote": False}


TRUSTED_HASH = {"original_local_bound", "trusted_authenticated_backup"}


async def exception_detail(session, library_id: int, file_id: int, version_uuid: str = "") -> dict[str, Any] | None:
    row = (await session.execute(
        select(LibraryFile).where(LibraryFile.id == file_id, LibraryFile.library_id == library_id, LibraryFile.deleted_at.is_(None))
    )).scalar_one_or_none()
    if row is None:
        return None
    versions = list((await session.execute(
        select(LibraryFileVersion).where(LibraryFileVersion.file_id == file_id).order_by(LibraryFileVersion.id.desc())
    )).scalars().all())
    current_version = next((v for v in versions if v.state == "current"), None)
    if not current_version and row.version_uuid:
        current_version = next((v for v in versions if v.version_uuid == row.version_uuid), None)
    candidates = [v for v in versions if v.state in {"verified", "failed"}]
    requested = next((v for v in candidates if v.version_uuid == version_uuid), None) if version_uuid else None
    if version_uuid and requested is None:
        # A precise detail URI must not silently retarget another version.
        return None
    if not version_uuid and not candidates:
        requested = None
    elif not version_uuid:
        # A file-level cleanup issue is the primary target for a bare file URI.
        state = _source_state(row)
        if state in {"failed", "deleting", "quarantine_conflict", "unknown"}:
            requested = None
        else:
            requested = candidates[0]
    # Scope all evidence to this file/version; never reuse another version's job.
    job_ids = {int(v.job_id or 0) for v in versions if v.job_id}
    jobs: dict[int, LibraryJob] = {}
    if job_ids:
        jobs = {j.id: j for j in (await session.execute(select(LibraryJob).where(LibraryJob.id.in_(job_ids)))).scalars().all()}
    version_parts: dict[tuple[int, str], tuple[Any, ...]] = {}
    parts_rows = list((await session.execute(select(LibraryPart).where(LibraryPart.file_id == file_id))).scalars().all())
    grouped: dict[tuple[int, str], list[Any]] = {}
    for p in parts_rows:
        grouped.setdefault((p.file_id, str(p.version_uuid or "")), []).append(p)
    for k, v in grouped.items():
        version_parts[k] = _parts_map(v)
    ledgers: dict[int, LibraryManifestGeneration] = {}
    for g in (await session.execute(select(LibraryManifestGeneration).where(LibraryManifestGeneration.job_id.in_(job_ids or {0})).order_by(LibraryManifestGeneration.generation.desc(), LibraryManifestGeneration.id.desc()))).scalars().all():
        if g.state == "sent":
            ledgers.setdefault(g.job_id, g)
    checks = list((await session.execute(select(LibraryFileCheck).where(LibraryFileCheck.file_id == file_id).order_by(LibraryFileCheck.id.desc()))).scalars().all())
    checks_by_version: dict[str, list[dict[str, Any]]] = {}
    for c in checks:
        checks_by_version.setdefault(str(c.version_uuid or ""), []).append({
            "id": int(c.id), "result": str(c.result or ""), "mode": str(c.mode or ""),
            "version_uuid": str(c.version_uuid or ""), "job_id": int(c.job_id or 0) or None,
            "error_message": _redact(c.error_message or ""), "created_at": _iso(c.created_at),
        })
    receipts = list((await session.execute(select(LibrarySourceCleanup).where(LibrarySourceCleanup.file_id == file_id).order_by(LibrarySourceCleanup.id.desc()))).scalars().all())
    intents = list((await session.execute(select(LibraryQuarantineIntent).where(LibraryQuarantineIntent.file_id == file_id).order_by(LibraryQuarantineIntent.id.desc()))).scalars().all())
    row.latest_receipt = receipts[0] if receipts else None
    row.latest_intent = intents[0] if intents else None
    row.cleanup_job = jobs.get(int(row.job_id or 0)) if row.job_id else None
    cleanup_item = _cleanup_item(row) if not version_uuid and requested is None else None
    # Build a precise candidate item without invoking a library-wide collect.
    def _parts(v):
        return version_parts.get((file_id, str(v.version_uuid or "")), _parts_from_json(v.parts_json))
    candidate_item = None
    if requested is not None:
        job = jobs.get(int(requested.job_id or 0))
        ledger = ledgers.get(int(requested.job_id or 0))
        check = checks_by_version.get(str(requested.version_uuid or ""), [None])[0]
        # Attach a row-like latest intent/receipt already set above.
        candidate_item = _version_item(row, requested, current_version, job, ledger, _parts(requested), _check_obj(check))
        rev = (await session.execute(select(LibraryArchiveReview).where(LibraryArchiveReview.library_id == library_id, LibraryArchiveReview.file_id == file_id, LibraryArchiveReview.issue_key == _issue_key(candidate_item)))).scalar_one_or_none()
        _attach_review(candidate_item, rev)
    current_payload = None
    if current_version is not None:
        job = jobs.get(int(current_version.job_id or 0))
        ledger = ledgers.get(int(current_version.job_id or 0))
        current_payload = {
            "version_uuid": str(current_version.version_uuid or ""),
            "job_id": int(current_version.job_id or 0) or None,
            "job_status": str(job.status) if job is not None else None,
            "job_kind": str(job.kind) if job is not None else None,
            "size": int(current_version.size or 0),
            "sha256": str(current_version.sha256 or ""),
            "hash_provenance": str(current_version.hash_provenance or "legacy_unknown"),
            "hash_trusted": str(current_version.hash_provenance or "") in TRUSTED_HASH,
            "part_count": len(_parts(current_version)),
            "state": str(current_version.state or ""),
            "manifest": _manifest_view(row, current_version, job, _parts(current_version), ledger),
            "latest_check": (checks_by_version.get(str(current_version.version_uuid or "")) or [None])[0],
            "exists": _current_exists(row),
            "source_index_matches": bool(row.version_uuid == current_version.version_uuid and row.status == LIB_FILE_DONE),
        }
    candidate_payload = None
    if candidate_item is not None:
        candidate_payload = {
            "version_uuid": candidate_item.get("candidate_version_uuid"),
            "job_id": candidate_item.get("candidate_job_id"),
            "job_status": candidate_item.get("job_status"),
            "job_kind": candidate_item.get("job_kind"),
            "size": candidate_item.get("candidate_size"),
            "sha256": candidate_item.get("candidate_sha256"),
            "hash_provenance": candidate_item.get("hash_provenance"),
            "hash_trusted": str(candidate_item.get("hash_provenance") or "") in TRUSTED_HASH,
            "part_count": candidate_item.get("candidate_part_count"),
            "part_map": candidate_item.get("candidate_part_map"),
            "state": candidate_item.get("candidate_state"),
            "manifest": {k: candidate_item.get(k) for k in ("manifest_state", "manifest_evidence", "manifest_evidence_label", "manifest_generation", "manifest_job_generation", "manifest_message_id", "manifest_member", "manifest_ledger_present")},
            "latest_check": candidate_item.get("latest_check"),
            "reason_code": candidate_item.get("reason_code"),
            "reason_label": candidate_item.get("reason_label"),
            "plan": candidate_item.get("plan"),
            "review": candidate_item.get("review"),
            "evidence_fingerprint": candidate_item.get("evidence_fingerprint"),
        }
    # Comparison is against the current version's actual immutable record, not
    # merely its job id or another candidate's manifest.
    comparison = _version_compare(
        {**(current_payload or {}), "hash_trusted": bool(current_payload and current_payload.get("hash_trusted"))} if current_payload else None,
        candidate_payload or {"size": 0, "sha256": "", "hash_provenance": "", "hash_trusted": False},
    )
    # Version list for switching within one file group.
    candidates_summary = []
    for v in candidates:
        parts = _parts(v)
        candidates_summary.append({
            "version_uuid": v.version_uuid, "job_id": int(v.job_id or 0) or None,
            "state": v.state, "size": int(v.size or 0), "part_count": len(parts),
            "manifest_evidence": _manifest_view(row, v, jobs.get(int(v.job_id or 0)), parts, ledgers.get(int(v.job_id or 0)))["evidence"],
            "manifest_member": _manifest_view(row, v, jobs.get(int(v.job_id or 0)), parts, ledgers.get(int(v.job_id or 0)))["member"],
            "latest_check": (checks_by_version.get(str(v.version_uuid or "")) or [None])[0],
        })
    cleanup = _cleanup_projection(row)
    file_reviews = list((await session.execute(select(LibraryArchiveReview).where(LibraryArchiveReview.library_id == library_id, LibraryArchiveReview.file_id == file_id).order_by(LibraryArchiveReview.id.desc()))).scalars().all())
    file_events = list((await session.execute(select(LibraryArchiveReviewEvent).where(LibraryArchiveReviewEvent.library_id == library_id, LibraryArchiveReviewEvent.file_id == file_id).order_by(LibraryArchiveReviewEvent.id.desc()).limit(50))).scalars().all())
    quarantine = []
    for i in intents:
        quarantine.append({
            "attempt_id": str(i.attempt_id or ""),
            "state": str(i.state or ""),
            "outcome": str(i.outcome or ""),
            "detail": _redact(i.detail or ""),
            "retry_count": int(i.retry_count or 0),
            "next_retry_at": _iso(i.next_retry_at),
            "last_error": _redact(i.last_error or ""),
            "source_locator": _locator(i.source_path),
            "quarantine_locator": _locator(i.quarantine_path),
            "source_size": int(i.source_size or 0),
            "version_uuid": str(i.version_uuid or ""),
            "job_id": int(i.job_id or 0) or None,
            "check_id": int(i.check_id or 0) or None,
            "manifest_generation": int(i.manifest_generation or 0),
            "created_at": _iso(getattr(i, "created_at", None)),
            "updated_at": _iso(getattr(i, "updated_at", None)),
        })
    history = [
        {"id": int(r.id), "state": str(r.state or ""), "reason": _redact(r.reason or ""),
         "version_uuid": str(r.version_uuid or "") or None, "job_id": int(r.job_id or 0) or None,
         "created_at": _iso(r.created_at)}
        for r in receipts
    ]
    job_obj = None
    requested_job_id = int(requested.job_id or 0) if requested is not None else None
    if requested_job_id and requested_job_id in jobs:
        j = jobs[requested_job_id]
        job_obj = {
            "id": int(j.id), "library_id": int(j.library_id), "kind": j.kind, "status": j.status,
            "total": int(j.total or 0), "done": int(j.done or 0), "failed": int(j.failed or 0),
            "manifest_state": str(j.manifest_state or "none"), "manifest_generation": int(j.manifest_generation or 0),
            "manifest_message_id": int(j.manifest_message_id or 0) or None,
            "created_at": _iso(getattr(j, "created_at", None)),
            "finished_at": _iso(getattr(j, "finished_at", None)),
        }
    primary_item = cleanup_item or candidate_item or {}
    return {
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "library_id": int(library_id),
        "file_id": int(file_id),
        "kind": primary_item.get("kind"),
        "issue_key": primary_item.get("issue_key"),
        "reason_code": primary_item.get("reason_code"),
        "rel_path": str(row.rel_path or ""),
        "file": {
            "name": str(row.name or ""), "size": int(row.size or 0), "status": str(row.status or ""),
            "current_version_uuid": str(row.version_uuid or "") or None,
            "cleanup_state": str(row.cleanup_state or ""), "cleanup_reason": _redact(row.cleanup_reason or row.cleanup_error or ""),
            "source_locator": _locator(row.source_path),
            "parts_present": bool(row.parts_json),
        },
        "current": current_payload,
        "candidate": candidate_payload,
        "candidates": candidates_summary,
        "compare": comparison,
        "comparison": comparison,
        "job": job_obj,
        "manifest": {
            "ledger": ({k: (getattr(ledgers.get(int(requested.job_id or 0)), k, None) if ledgers.get(int(requested.job_id or 0)) is not None else None) for k in ("id", "job_id", "generation", "state", "message_id", "uuid", "size", "sha256", "peer_id", "document_dc_id", "document_size", "created_at")} if requested is not None and ledgers.get(int(requested.job_id or 0)) is not None else None),
            "candidate_evidence": candidate_payload.get("manifest") if candidate_payload else None,
        },
        "checks": checks_by_version.get(str(requested.version_uuid or ""), []) if requested is not None else [],
        "current_checks": checks_by_version.get(str(current_version.version_uuid or ""), []) if current_version is not None else [],
        "cleanup": cleanup,
        "receipts": history,
        "quarantine": quarantine,
        "reviews": [{
            "id": int(r.id), "issue_key": r.issue_key, "status": str(r.status or ""),
            "note": r.note or "", "revision": int(r.revision or 0),
            "reviewer_name": r.reviewer_name or "",
            "evidence_fingerprint": r.evidence_fingerprint,
            "created_at": _iso(r.created_at), "updated_at": _iso(r.updated_at),
        } for r in file_reviews],
        "review_events": [{
            "id": int(e.id), "review_id": int(e.review_id), "issue_key": e.issue_key,
            "action": e.action, "status": e.status, "note": e.note or "",
            "revision": int(e.revision or 0), "reviewer_name": e.reviewer_name or "",
            "evidence_fingerprint": e.evidence_fingerprint,
            "created_at": _iso(e.created_at),
        } for e in file_events],
        "plan": (cleanup_item or candidate_item or {}).get("plan") or _plan("verified_pending_review"),
        "evidence_fingerprint": (cleanup_item or candidate_item or {}).get("evidence_fingerprint"),
        "review": (cleanup_item or candidate_item or {}).get("review"),
    }


def _check_obj(check: dict[str, Any] | None) -> Any:
    if check is None:
        return None
    from types import SimpleNamespace
    return SimpleNamespace(
        id=check.get("id"), result=check.get("result"), mode=check.get("mode"),
        version_uuid=check.get("version_uuid"), error_message=check.get("error_message"),
        created_at=check.get("created_at"),
    )
