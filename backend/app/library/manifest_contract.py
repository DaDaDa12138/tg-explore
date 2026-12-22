"""Strict, side-effect free validation of restore manifest envelopes.

This module is the Python reference for the manifest contract.  It deliberately
contains no database, Telegram, network or file-system access: callers pass in
raw UTF-8 bytes plus identity values they have already authorised from the
database.  Keep the accepted shape and error codes aligned with the Rust core
in ``rust/tgcopy-manifest-core`` and the golden vectors under
``backend/tests/fixtures/manifest_contract``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid as uuid_module
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

MAX_JSON_DEPTH = 64
MAX_INT = (1 << 63) - 1
MIN_INT = -(1 << 63)
CONTRACT_VERSION = 1
MANIFEST_FORMAT = "tgcopy-library-manifest/1"
ACCEPTED_SCOPE_EVIDENCE = {"manifest+db", "manifest+record", "db_relation"}
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:[Zz]|[+-]\d{2}:\d{2})$")
_REQUIRED_TOP_LEVEL = {
    "format",
    "library_id",
    "job_id",
    "manifest_uuid",
    "generation",
    "created_at",
    "files",
}
_OPTIONAL_TOP_LEVEL = {"library_name", "account_id", "channel_id", "source_hash"}
_KNOWN_TOP_LEVEL = _REQUIRED_TOP_LEVEL | _OPTIONAL_TOP_LEVEL


class ManifestContractError(Exception):
    """A contract failure with a stable code and verification evidence."""

    def __init__(self, status_code: int, code: str, message: str, verification: dict[str, Any]):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.verification = verification


@dataclass(frozen=True)
class EnvelopeExpected:
    """Trusted values already resolved by the caller from local materials."""

    library_id: int
    job_id: int
    generation: int
    manifest_uuid: str
    created_at: datetime | None
    account_id: int
    channel_id: int
    size: int
    sha256: str


def _strict_int(value: Any, name: str, *, minimum: int = 1) -> int:
    # bool is a subclass of int in Python; the exact type check is intentional.
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer")
    if value < minimum or value > MAX_INT:
        raise ValueError(f"{name} is out of range")
    return value


def _validate_part_shape(part: Any, index: int, verification: dict[str, Any]) -> None:
    if not isinstance(part, dict):
        raise ManifestContractError(422, "invalid_manifest_entry", f"Manifest 分片 #{index} 不是对象。", verification)

    def fail(message: str) -> None:
        raise ManifestContractError(
            422, "invalid_manifest_entry", f"Manifest 分片 #{index} 字段类型无效：{message}。", verification
        )

    for field in ("idx", "offset", "length", "message_id"):
        if field not in part:
            fail(f"缺少 {field}")
        try:
            minimum = 1 if field in {"length", "message_id"} else 0
            _strict_int(part.get(field), field, minimum=minimum)
        except ValueError as exc:
            fail(str(exc))
    for field in ("channel_id", "document_id", "document_dc_id", "document_size", "remote_account_id"):
        if field not in part or part.get(field) is None:
            continue
        try:
            _strict_int(part.get(field), field, minimum=0)
        except ValueError as exc:
            fail(str(exc))


def _validate_optional_file_fields(
    entry: dict[str, Any],
    fail: Any,
    verification: dict[str, Any],
) -> list[Any] | None:
    """Validate fields that are optional for tombstones and required for files.

    Returns the parts list when present.  No field value or path is included in
    error messages; only the field name and the entry index are exposed.
    """
    if "size" in entry:
        try:
            _strict_int(entry.get("size"), "size", minimum=1)
        except ValueError as exc:
            fail(str(exc))
    if "sha256" in entry and not isinstance(entry["sha256"], str):
        fail("sha256 必须是字符串")
    for field in ("mime", "hash_provenance"):
        if field in entry and not isinstance(entry[field], str):
            fail(f"{field} 必须是字符串")
    if "generation" in entry:
        try:
            _strict_int(entry.get("generation"), "generation", minimum=0)
        except ValueError as exc:
            fail(str(exc))
    for field in ("version_uuid", "parent_version_uuid"):
        if field not in entry:
            continue
        value = entry.get(field)
        if not isinstance(value, str):
            fail(f"{field} 必须是字符串")
        if value and normalize_uuid(value) is None:
            fail(f"{field} 不是合法 UUID")
    parts: list[Any] | None = None
    if "parts" in entry:
        raw_parts = entry.get("parts")
        if not isinstance(raw_parts, list):
            fail("parts 必须是列表")
        parts = raw_parts
    if "part_count" in entry:
        try:
            part_count = _strict_int(entry.get("part_count"), "part_count", minimum=0)
        except ValueError as exc:
            fail(str(exc))
        if parts is not None and part_count != len(parts):
            fail("part_count 必须等于 parts 的实际数量")
        if parts is None and part_count != 0:
            fail("part_count 必须等于 parts 的实际数量")
    if parts is not None:
        for part_index, part in enumerate(parts):
            _validate_part_shape(part, part_index, verification)
    return parts


def _validate_file_shape(entry: Any, index: int, verification: dict[str, Any]) -> None:
    if not isinstance(entry, dict):
        raise ManifestContractError(
            422, "invalid_manifest_entry", f"Manifest 文件条目 #{index} 不是对象。", verification
        )

    def fail(message: str) -> None:
        raise ManifestContractError(
            422, "invalid_manifest_entry", f"Manifest 文件条目 #{index} 字段类型无效：{message}。", verification
        )

    rel_path = entry.get("rel_path")
    if not isinstance(rel_path, str) or not rel_path or len(rel_path) > 1024:
        fail("rel_path 必须是 1..1024 字符的字符串")
    tombstone = entry.get("tombstone", False)
    if type(tombstone) is not bool:
        fail("tombstone 必须是布尔值")
    parts = _validate_optional_file_fields(entry, fail, verification)
    if tombstone:
        return
    if "size" not in entry:
        fail("缺少 size")
    if parts is None:
        fail("缺少 parts 列表")


def _strict_datetime(value: Any, name: str = "created_at") -> datetime:
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        raise ValueError(f"{name} must be an ISO-8601 string")
    text = value.strip()
    if not _ISO_RE.fullmatch(text):
        raise ValueError(f"{name} is not a valid ISO-8601 timestamp")
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError(f"{name} is not a valid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must include a UTC offset")
    try:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError(f"{name} is out of the supported UTC range") from exc


def normalize_uuid(value: Any) -> str | None:
    """Return a lowercase 32-hex UUID for either producer form, else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) == 32 and _HEX_RE.fullmatch(text):
        return text.lower()
    if len(text) == 36:
        try:
            parsed = uuid_module.UUID(text)
        except (ValueError, AttributeError):
            return None
        return parsed.hex
    return None


def _normalise_sha(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if len(text) != 64 or not _HEX_RE.fullmatch(text):
        return None
    return text


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON number: {value}")


def _parse_json_int(value: str) -> int:
    parsed = int(value)
    if parsed < MIN_INT or parsed > MAX_INT:
        raise ValueError("JSON integer is outside the signed 64-bit range")
    return parsed


def _parse_json_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("non-finite JSON number")
    return parsed


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _check_json_depth(text: str, limit: int = MAX_JSON_DEPTH) -> None:
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > limit:
                raise ValueError("JSON nesting is too deep")
        elif char in "]}":
            depth -= 1


def _check_strings(value: Any) -> None:
    if isinstance(value, str):
        if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise ValueError("unpaired surrogate in JSON string")
        return
    if isinstance(value, list):
        for item in value:
            _check_strings(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _check_strings(key)
            _check_strings(item)


def _strict_json(text: str) -> Any:
    _check_json_depth(text)
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
            parse_int=_parse_json_int,
            parse_float=_parse_json_float,
        )
    except (ValueError, RecursionError) as exc:
        raise ValueError(str(exc) or "invalid JSON") from exc
    _check_strings(parsed)
    return parsed


def parse_strict_json(text: str) -> Any:
    """Public wrapper used by native-result audits and tests."""
    return _strict_json(text)


MAX_STRICT_JSON_NODES = 2_000_000
MANIFEST_ERROR_STATUS = {
    "invalid_manifest_entry": 422,
    "manifest_too_large": 413,
    "material_corrupt": 422,
    "invalid_manifest": 422,
    "invalid_format": 422,
    "invalid_identity": 422,
    "scope_mismatch": 422,
    "manifest_too_many_files": 422,
    "manifest_too_many_parts": 422,
    "invalid_utf8": 422,
    "invalid_json": 422,
}
SCOPE_EVIDENCE_VALUES = ACCEPTED_SCOPE_EVIDENCE | {"recorded_missing", "unverified"}


class StrictJsonError(ValueError):
    """A bounded, type-sensitive JSON validation failure."""

    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category


def validate_strict_json_value(
    value: Any,
    *,
    max_depth: int = MAX_JSON_DEPTH,
    max_nodes: int = MAX_STRICT_JSON_NODES,
) -> None:
    """Reject values that are not finite, bounded, acyclic JSON values.

    Exact built-in types are intentional: tuples, subclasses, bytes, arbitrary
    objects and self-referential containers must never enter a native-result
    comparison.  Signed zero floats compare numerically equal; ``-0`` in a
    JSON integer token is parsed by the reference as integer zero.
    """
    active: set[int] = set()
    nodes = 0

    def visit(item: Any, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if nodes > max_nodes:
            raise StrictJsonError("too_many_nodes", "strict JSON value has too many nodes")
        kind = type(item)
        if item is None or kind is bool or kind is int:
            if kind is int and (item < MIN_INT or item > MAX_INT):
                raise StrictJsonError("int_range", "integer is outside the signed 64-bit range")
            return
        if kind is float:
            if not math.isfinite(item):
                raise StrictJsonError("non_finite", "non-finite float")
            return
        if kind is str:
            if any(0xD800 <= ord(char) <= 0xDFFF for char in item):
                raise StrictJsonError("unpaired_surrogate", "unpaired surrogate in string")
            return
        if kind is list:
            if depth + 1 > max_depth:
                raise StrictJsonError("too_deep", "JSON nesting is too deep")
            marker = id(item)
            if marker in active:
                raise StrictJsonError("cycle", "cyclic JSON value")
            active.add(marker)
            try:
                for child in item:
                    visit(child, depth + 1)
            finally:
                active.remove(marker)
            return
        if kind is dict:
            if depth + 1 > max_depth:
                raise StrictJsonError("too_deep", "JSON nesting is too deep")
            marker = id(item)
            if marker in active:
                raise StrictJsonError("cycle", "cyclic JSON value")
            active.add(marker)
            try:
                for key, child in item.items():
                    if type(key) is not str:
                        raise StrictJsonError("invalid_key", "JSON object keys must be strings")
                    if any(0xD800 <= ord(char) <= 0xDFFF for char in key):
                        raise StrictJsonError("unpaired_surrogate", "unpaired surrogate in object key")
                    visit(child, depth + 1)
            finally:
                active.remove(marker)
            return
        raise StrictJsonError("invalid_type", "value is not a JSON type")

    visit(value, 0)


def strict_json_equal(left: Any, right: Any) -> bool:
    """Type-sensitive, bounded, recursive JSON equality.

    Objects must have identical key sets, arrays identical order/length, and
    ``None`` is distinct from a missing key.  bool/int/float/string are
    distinct types; finite floats use numeric equality (``-0.0 == 0.0``).
    """
    validate_strict_json_value(left)
    validate_strict_json_value(right)
    stack: list[tuple[Any, Any, int]] = [(left, right, 0)]
    while stack:
        a, b, depth = stack.pop()
        if type(a) is not type(b):
            return False
        kind = type(a)
        if kind is dict:
            if set(a) != set(b):
                return False
            for key, value in a.items():
                stack.append((value, b[key], depth + 1))
        elif kind is list:
            if len(a) != len(b):
                return False
            stack.extend((x, y, depth + 1) for x, y in zip(a, b, strict=False))
        elif kind is float:
            if a != b:
                return False
        elif a != b:
            return False
    return True


def validate_verification_evidence(
    verification: Any,
    *,
    allow_scope_errors: bool = False,
) -> None:
    """Validate the bounded verification/evidence shape returned by a native engine."""
    if type(verification) is not dict:
        raise StrictJsonError("verification_type", "verification must be an object")
    validate_strict_json_value(verification)
    allowed = {
        "checksum",
        "hash_state",
        "bytes_verified",
        "size_ok",
        "sha256_ok",
        "computed_size",
        "recorded_size",
        "computed_sha256",
        "recorded_sha256",
        "encoding",
        "format",
        "manifest_uuid",
        "manifest_generation",
        "manifest_library_id",
        "manifest_job_id",
        "scope",
        "scope_ok",
        "raw_entries",
        "raw_parts",
        "parsed_files",
        "tombstones",
        "duplicate_entries",
        "invalid_entries",
        "parser_errors_total",
        "counts_consistent",
    }
    if allow_scope_errors:
        allowed.add("scope_errors")
    if set(verification) - allowed:
        raise StrictJsonError("verification_keys", "verification contains undeclared fields")
    required = allowed - {"scope_errors"}
    if required - set(verification):
        raise StrictJsonError("verification_keys", "verification is missing required fields")
    for field in ("bytes_verified", "size_ok", "sha256_ok", "scope_ok", "counts_consistent"):
        if field in verification and type(verification[field]) is not bool:
            raise StrictJsonError("verification_type", f"{field} must be boolean")
    for field in ("checksum", "hash_state", "encoding"):
        if field in verification and type(verification[field]) is not str:
            raise StrictJsonError("verification_type", f"{field} must be string")
    for field in ("checksum", "hash_state"):
        if verification.get(field) not in {"not_computed", "verified", "failed"}:
            raise StrictJsonError("verification_type", f"{field} has an unknown state")
    if verification.get("encoding") != "utf-8":
        raise StrictJsonError("verification_type", "encoding must be utf-8")
    for field in (
        "computed_size",
        "recorded_size",
        "manifest_generation",
        "manifest_library_id",
        "manifest_job_id",
        "raw_entries",
        "raw_parts",
        "parsed_files",
        "tombstones",
        "duplicate_entries",
        "invalid_entries",
        "parser_errors_total",
    ):
        if field in verification:
            value = verification[field]
            if value is not None and type(value) is not int:
                raise StrictJsonError("verification_type", f"{field} must be integer or null")
    for field in ("computed_sha256", "recorded_sha256", "format", "manifest_uuid"):
        if field in verification:
            value = verification[field]
            if value is not None and type(value) is not str:
                raise StrictJsonError("verification_type", f"{field} must be string or null")
    if "scope" in verification:
        scope = verification["scope"]
        if type(scope) is not dict:
            raise StrictJsonError("scope_type", "scope must be an object")
        scope_keys = {"library_id", "account_id", "channel_id", "job_library_id", "evidence"}
        if set(scope) != scope_keys:
            raise StrictJsonError("scope_keys", "scope must contain exactly the declared fields")
        for key in ("library_id", "account_id", "channel_id", "job_library_id"):
            if type(scope[key]) is not int:
                raise StrictJsonError("scope_type", f"scope.{key} must be integer")
        evidence = scope["evidence"]
        if type(evidence) is not dict:
            raise StrictJsonError("scope_type", "scope.evidence must be an object")
        allowed_evidence = {
            "library_id",
            "job_id",
            "manifest_uuid",
            "generation",
            "created_at",
            "account_id",
            "channel_id",
        }
        if set(evidence) != allowed_evidence:
            raise StrictJsonError("scope_keys", "scope.evidence must contain exactly the declared fields")
        for key, value in evidence.items():
            if type(value) is not str or value not in SCOPE_EVIDENCE_VALUES:
                raise StrictJsonError("scope_type", f"scope.evidence.{key} is not a known evidence value")
    if "scope_errors" in verification:
        errors = verification["scope_errors"]
        if type(errors) is not list or any(type(item) is not str for item in errors):
            raise StrictJsonError("scope_type", "scope_errors must be a list of strings")


def base_verification(material_payload: Any, expected: EnvelopeExpected) -> dict[str, Any]:
    # Keep this shape stable: existing clients read the verification fields as
    # evidence, not as a promise that remote media bytes were checked.  A
    # missing payload is not an empty payload and never produces a fake hash.
    if material_payload is None:
        computed_size: int | None = None
        computed_sha: str | None = None
        size_ok = False
        sha256_ok = False
        checksum = "not_computed"
        hash_state = "not_computed"
    else:
        raw = material_payload if isinstance(material_payload, bytes) else str(material_payload or "").encode("utf-8")
        computed_size = len(raw)
        computed_sha = hashlib.sha256(raw).hexdigest()
        size_ok = computed_size == expected.size
        sha256_ok = computed_sha == expected.sha256.lower()
        checksum = "failed"
        hash_state = "failed"
    return {
        "checksum": checksum,
        "hash_state": hash_state,
        "bytes_verified": False,
        "size_ok": size_ok,
        "sha256_ok": sha256_ok,
        "computed_size": computed_size,
        "recorded_size": expected.size,
        "computed_sha256": computed_sha,
        "recorded_sha256": expected.sha256,
        "encoding": "utf-8",
        "format": None,
        "manifest_uuid": None,
        "manifest_generation": None,
        "manifest_library_id": None,
        "manifest_job_id": None,
        "scope": {
            "library_id": expected.library_id,
            "account_id": expected.account_id,
            "channel_id": expected.channel_id,
            "job_library_id": expected.library_id,
            "evidence": {
                "library_id": "unverified",
                "job_id": "unverified",
                "manifest_uuid": "unverified",
                "generation": "unverified",
                "created_at": "unverified",
                "account_id": "unverified",
                "channel_id": "unverified",
            },
        },
        "scope_ok": False,
        "raw_entries": 0,
        "raw_parts": 0,
        "parsed_files": 0,
        "tombstones": 0,
        "duplicate_entries": 0,
        "invalid_entries": 0,
        "parser_errors_total": 0,
        "counts_consistent": False,
    }


def validate_envelope(
    raw: bytes,
    expected: EnvelopeExpected,
    *,
    max_bytes: int,
    max_files: int,
    max_parts: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate raw UTF-8 bytes, identity, scope, size and bounded JSON.

    Returns ``(verification, parsed_json_object)``.  The caller still runs the
    existing importer and plan_restore comparison afterwards; this function is
    intentionally only the trusted envelope gate.
    """
    if len(raw) > max_bytes:
        raise ManifestContractError(
            413,
            "manifest_too_large",
            f"原始 Manifest 超过 {max_bytes // (1024 * 1024)} MiB 上限。",
            base_verification(None, expected),
        )
    verification = base_verification(raw, expected)
    if not verification["size_ok"] or not verification["sha256_ok"]:
        parts: list[str] = []
        if not verification["size_ok"]:
            parts.append(f"大小记录 {expected.size} B，实际 {verification['computed_size']} B")
        if not verification["sha256_ok"]:
            parts.append("SHA-256 不一致")
        raise ManifestContractError(
            422,
            "material_corrupt",
            "原始 Manifest 字节与记录不一致：" + "；".join(parts) + "。",
            verification,
        )
    verification["checksum"] = "verified"
    verification["bytes_verified"] = True
    verification["hash_state"] = "verified"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManifestContractError(422, "invalid_utf8", "Manifest 原文不是有效的 UTF-8。", verification) from exc
    try:
        data = _strict_json(text)
    except ValueError as exc:
        raise ManifestContractError(422, "invalid_json", "Manifest 原文不是严格有效 JSON。", verification) from exc
    if not isinstance(data, dict):
        raise ManifestContractError(422, "invalid_manifest", "Manifest 顶层必须是 JSON 对象。", verification)
    if set(data) - _KNOWN_TOP_LEVEL:
        raise ManifestContractError(422, "invalid_manifest", "Manifest 包含未声明的顶层字段。", verification)
    if data.get("format") != MANIFEST_FORMAT:
        raise ManifestContractError(422, "invalid_format", "Manifest format 不受支持。", verification)
    for required in ("format", "library_id", "job_id", "manifest_uuid", "generation", "created_at", "files"):
        if required not in data:
            raise ManifestContractError(422, "invalid_identity", f"Manifest 缺少必需字段 {required}。", verification)
    try:
        manifest_library_id = _strict_int(data.get("library_id"), "library_id")
        manifest_job_id = _strict_int(data.get("job_id"), "job_id")
        manifest_generation = _strict_int(data.get("generation"), "generation")
    except ValueError as exc:
        raise ManifestContractError(422, "invalid_identity", f"Manifest 身份字段无效：{exc}。", verification) from exc
    manifest_uuid_text = data.get("manifest_uuid")
    manifest_uuid = normalize_uuid(manifest_uuid_text)
    if manifest_uuid is None:
        raise ManifestContractError(422, "invalid_identity", "Manifest 的 manifest_uuid 不是合法 UUID。", verification)
    try:
        manifest_created = _strict_datetime(data.get("created_at"))
    except ValueError as exc:
        raise ManifestContractError(
            422, "invalid_identity", f"Manifest 的 created_at 无效：{exc}。", verification
        ) from exc
    verification.update(
        {
            "format": data.get("format"),
            "manifest_uuid": manifest_uuid_text,
            "manifest_generation": manifest_generation,
            "manifest_library_id": manifest_library_id,
            "manifest_job_id": manifest_job_id,
        }
    )
    scope = verification["scope"]
    evidence = scope["evidence"]
    scope_errors: list[str] = []
    if manifest_library_id != expected.library_id:
        scope_errors.append("Manifest 的 library_id 与所选媒体库不一致。")
    else:
        evidence["library_id"] = "manifest+db"
    if manifest_job_id != expected.job_id:
        scope_errors.append("Manifest 的 job_id 与所选任务不一致。")
    else:
        evidence["job_id"] = "manifest+db"
    expected_uuid = normalize_uuid(expected.manifest_uuid)
    if expected_uuid is None:
        scope_errors.append("本地记录中的 manifest_uuid 不是合法 UUID。")
    elif manifest_uuid != expected_uuid:
        scope_errors.append("Manifest 的 manifest_uuid 与记录不一致。")
    else:
        evidence["manifest_uuid"] = "manifest+record"
    if manifest_generation != expected.generation:
        scope_errors.append("Manifest 的 generation 与记录不一致。")
    else:
        evidence["generation"] = "manifest+record"
    if expected.created_at is None:
        evidence["created_at"] = "recorded_missing"
    elif manifest_created != expected.created_at:
        scope_errors.append("Manifest 的 created_at 与记录不一致。")
    else:
        evidence["created_at"] = "manifest+record"

    if "library_name" in data and not isinstance(data["library_name"], str):
        raise ManifestContractError(422, "invalid_identity", "Manifest 的 library_name 必须是字符串。", verification)
    if "source_hash" in data:
        source_hash = data["source_hash"]
        if source_hash != "" and _normalise_sha(source_hash) is None:
            raise ManifestContractError(
                422, "invalid_identity", "Manifest 的 source_hash 不是合法 SHA-256。", verification
            )

    expected_account_ok = expected.account_id > 0
    expected_channel_ok = expected.channel_id > 0
    if not expected_account_ok:
        scope_errors.append("本地媒体库缺少账号绑定。")
    if not expected_channel_ok:
        scope_errors.append("本地媒体库缺少频道绑定。")
    # account_id/channel_id are not produced in current manifests.  If they are
    # present they must be valid integers and must agree with the trusted
    # library row; absence is recorded as DB-relation evidence, not as direct
    # manifest confirmation.
    if "account_id" in data:
        try:
            raw_account = _strict_int(data["account_id"], "account_id")
        except ValueError as exc:
            raise ManifestContractError(
                422, "invalid_identity", f"Manifest 的 account_id 无效：{exc}。", verification
            ) from exc
        if not expected_account_ok:
            evidence["account_id"] = "recorded_missing"
        elif raw_account != expected.account_id:
            scope_errors.append("Manifest 的 account_id 与所选媒体库的账号不一致。")
        else:
            evidence["account_id"] = "manifest+db"
    else:
        evidence["account_id"] = "db_relation" if expected_account_ok else "recorded_missing"
    if "channel_id" in data:
        try:
            raw_channel = _strict_int(data["channel_id"], "channel_id", minimum=1)
        except ValueError as exc:
            raise ManifestContractError(
                422, "invalid_identity", f"Manifest 的 channel_id 无效：{exc}。", verification
            ) from exc
        if not expected_channel_ok:
            evidence["channel_id"] = "recorded_missing"
        elif raw_channel != expected.channel_id:
            scope_errors.append("Manifest 的 channel_id 与所选媒体库的频道不一致。")
        else:
            evidence["channel_id"] = "manifest+db"
    else:
        evidence["channel_id"] = "db_relation" if expected_channel_ok else "recorded_missing"
    if scope_errors:
        verification["scope_errors"] = scope_errors
        raise ManifestContractError(
            422,
            "scope_mismatch",
            "Manifest 身份或范围校验失败：" + " ".join(scope_errors),
            verification,
        )
    files = data.get("files")
    if not isinstance(files, list):
        raise ManifestContractError(422, "invalid_manifest", "Manifest 缺少 files 列表。", verification)
    if len(files) > max_files:
        raise ManifestContractError(
            422,
            "manifest_too_many_files",
            f"Manifest 包含 {len(files)} 条记录，超过 {max_files} 条预演上限。",
            verification,
        )
    raw_parts = 0
    for entry in files:
        if isinstance(entry, dict) and isinstance(entry.get("parts"), list):
            raw_parts += len(entry["parts"])
    if raw_parts > max_parts:
        raise ManifestContractError(
            422,
            "manifest_too_many_parts",
            f"Manifest 分片总数 {raw_parts} 超过 {max_parts} 个预演上限。",
            verification,
        )
    for index, entry in enumerate(files):
        _validate_file_shape(entry, index, verification)
    verification.update(
        {
            "scope_ok": all(
                evidence[key] in ACCEPTED_SCOPE_EVIDENCE
                for key in (
                    "library_id",
                    "job_id",
                    "manifest_uuid",
                    "generation",
                    "created_at",
                    "account_id",
                    "channel_id",
                )
            ),
            "raw_entries": len(files),
            "raw_parts": raw_parts,
        }
    )
    return verification, data
