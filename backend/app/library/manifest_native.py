"""Compatibility shim for the optional native manifest core.

The Rust extension is built as the top-level ``tgcopy_manifest_native`` module
by maturin and installed from the wheel.  ``app.library.manifest_native`` keeps
the import path used by the engine selector and tests.  Importing this module
never falls back to Python; a missing wheel is reported to the caller, which
fails closed for ``RESTORE_MANIFEST_ENGINE=shadow|rust``.

The expected contract version comes from the Python reference, never from the
native module itself.  A self-consistent but incompatible wheel is reported as
a stable 503 engine failure instead of being mistaken for an unavailable
module.
"""

from __future__ import annotations

from datetime import timezone
from typing import Any

from app.library.manifest_contract import (
    CONTRACT_VERSION as EXPECTED_CONTRACT_VERSION,
)
from app.library.manifest_contract import (
    MANIFEST_ERROR_STATUS,
    EnvelopeExpected,
    ManifestContractError,
    StrictJsonError,
    validate_strict_json_value,
    validate_verification_evidence,
)

try:  # pragma: no cover - the ImportError path is exercised without the wheel
    import tgcopy_manifest_native as _native
except ImportError as exc:  # pragma: no cover
    raise ImportError("tgcopy_manifest_native is not installed; build/install the Rust wheel") from exc

NATIVE_MODULE = "tgcopy_manifest_native"
NATIVE_ABI = "abi3-py312"
NATIVE_IMPLEMENTATION = "rust"
# Kept as a module attribute for compatibility; it is always derived from the
# Python reference contract, not from ``_native.contract_version()``.
CONTRACT_VERSION = EXPECTED_CONTRACT_VERSION


def _engine_failure(message: str, verification: dict[str, Any] | None = None) -> ManifestContractError:
    return ManifestContractError(503, "manifest_engine_failed", message, verification or {})


def _expected_version() -> int:
    if type(CONTRACT_VERSION) is not int or CONTRACT_VERSION != EXPECTED_CONTRACT_VERSION:
        raise _engine_failure("native manifest 核心合同版本与 Python 参考合同不兼容。")
    return CONTRACT_VERSION


def _declared_version() -> int:
    try:
        declared = _native.contract_version()
    except Exception as exc:  # pragma: no cover - depends on a broken wheel
        raise _engine_failure("native manifest 核心合同版本不可读取。") from exc
    if type(declared) is not int:
        raise _engine_failure("native manifest 核心合同版本类型无效。")
    expected = _expected_version()
    if declared != expected:
        raise _engine_failure("native manifest 核心合同版本不兼容。")
    attribute = getattr(_native, "CONTRACT_VERSION", None)
    if attribute is not None and (type(attribute) is not int or attribute != declared):
        raise _engine_failure("native manifest 核心合同版本声明不一致。")
    return declared


def native_info() -> dict[str, Any]:
    declared = _declared_version()
    try:
        core_version = _native.core_version()
    except Exception as exc:  # pragma: no cover - depends on a broken wheel
        raise _engine_failure("native manifest 核心版本信息不可读取。") from exc
    if type(core_version) is not str or not core_version:
        raise _engine_failure("native manifest 核心版本信息类型无效。")
    return {
        "module": NATIVE_MODULE,
        "core_version": core_version,
        "contract_version": declared,
        "declared_contract_version": declared,
        "abi": NATIVE_ABI,
        "implementation": NATIVE_IMPLEMENTATION,
        "gil_released": bool(getattr(_native, "GIL_RELEASED", False)),
    }


def _expected_dict(expected: EnvelopeExpected) -> dict[str, Any]:
    created = expected.created_at
    created_text: str | None = None
    if created is not None:
        if created.tzinfo is not None:
            created = created.astimezone(timezone.utc).replace(tzinfo=None)
        created_text = created.isoformat() + "Z"
    return {
        "library_id": expected.library_id,
        "job_id": expected.job_id,
        "generation": expected.generation,
        "manifest_uuid": expected.manifest_uuid,
        "created_at": created_text,
        "account_id": expected.account_id,
        "channel_id": expected.channel_id,
        "size": expected.size,
        "sha256": expected.sha256,
    }


def validate_envelope(
    raw: bytes,
    expected: EnvelopeExpected,
    *,
    max_bytes: int,
    max_files: int,
    max_parts: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Call the Rust core and strictly validate its structured result.

    The binding returns plain dictionaries (no Python object is ever accepted
    as executable input).  This shim validates the transport envelope and
    contract version; the caller still audits the returned evidence against the
    raw bytes and expected identity before using the parsed data.
    """
    _declared_version()
    try:
        result = _native.validate_envelope(
            raw,
            _expected_dict(expected),
            max_bytes=max_bytes,
            max_files=max_files,
            max_parts=max_parts,
        )
    except ManifestContractError:
        raise
    except Exception as exc:  # pragma: no cover - depends on a broken wheel
        raise _engine_failure("native manifest 核心调用失败。") from exc
    try:
        validate_strict_json_value(result)
    except StrictJsonError as exc:
        raise _engine_failure("native manifest 核心返回了非 JSON 或越界结果。") from exc
    if type(result) is not dict:
        raise _engine_failure("native manifest 核心返回了无效结果。")
    returned_version = result.get("contract_version")
    if type(returned_version) is not int or returned_version != _expected_version():
        raise _engine_failure("native manifest 核心返回了不兼容的合同版本。")
    ok = result.get("ok")
    if type(ok) is not bool:
        raise _engine_failure("native manifest 核心返回了无效结果标志。")
    verification = result.get("verification")
    try:
        validate_verification_evidence(verification, allow_scope_errors=not ok)
    except StrictJsonError as exc:
        raise _engine_failure("native manifest 核心返回了无效验证证据。") from exc
    assert isinstance(verification, dict)
    if ok:
        if set(result) != {"ok", "contract_version", "verification", "data"}:
            raise _engine_failure("native manifest 核心返回了未声明的成功字段。")
        data = result.get("data")
        if type(data) is not dict or type(data.get("files")) is not list:
            raise _engine_failure("native manifest 核心返回了无效数据。")
        return verification, data
    if set(result) != {"ok", "contract_version", "verification", "status_code", "code", "message"}:
        raise _engine_failure("native manifest 核心返回了未声明的错误字段。")
    status_code = result.get("status_code")
    code = result.get("code")
    message = result.get("message")
    if type(status_code) is not int or not (400 <= status_code <= 599):
        raise _engine_failure("native manifest 核心返回了无效错误状态。")
    if type(code) is not str or code not in MANIFEST_ERROR_STATUS:
        raise _engine_failure("native manifest 核心返回了未声明的错误码。")
    if status_code != MANIFEST_ERROR_STATUS[code]:
        raise _engine_failure("native manifest 核心错误状态与错误码不一致。")
    if type(message) is not str or len(message) > 4096:
        raise _engine_failure("native manifest 核心返回了无效错误消息。")
    raise ManifestContractError(status_code, code, message, verification)


__all__ = [
    "CONTRACT_VERSION",
    "NATIVE_ABI",
    "NATIVE_IMPLEMENTATION",
    "NATIVE_MODULE",
    "native_info",
    "validate_envelope",
]
