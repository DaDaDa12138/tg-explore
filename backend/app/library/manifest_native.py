"""Compatibility shim for the optional native manifest core.

The Rust extension is built as the top-level ``tgcopy_manifest_native`` module
by maturin and installed from the wheel.  ``app.library.manifest_native`` keeps
the import path used by the engine selector and tests.  Importing this module
never falls back to Python; a missing wheel is reported to the caller, which
fails closed for ``RESTORE_MANIFEST_ENGINE=shadow|rust``.
"""

from __future__ import annotations

from datetime import timezone
from typing import Any

from app.library.manifest_contract import EnvelopeExpected, ManifestContractError

try:  # pragma: no cover - the ImportError path is exercised without the wheel
    import tgcopy_manifest_native as _native
except ImportError as exc:  # pragma: no cover
    raise ImportError("tgcopy_manifest_native is not installed; build/install the Rust wheel") from exc

NATIVE_MODULE = "tgcopy_manifest_native"
NATIVE_ABI = "abi3-py312"
NATIVE_IMPLEMENTATION = "rust"
CONTRACT_VERSION = int(_native.contract_version())


def native_info() -> dict[str, Any]:
    return {
        "module": NATIVE_MODULE,
        "core_version": str(_native.core_version()),
        "contract_version": CONTRACT_VERSION,
        "abi": NATIVE_ABI,
        "implementation": NATIVE_IMPLEMENTATION,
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
    """Call the Rust core and translate its structured result.

    The binding returns plain dictionaries (no Python object is ever accepted
    as executable input).  This shim only validates the transport envelope; the
    caller still audits the returned evidence against the raw bytes and
    expected identity before using the parsed data.
    """
    result = _native.validate_envelope(
        raw,
        _expected_dict(expected),
        max_bytes=max_bytes,
        max_files=max_files,
        max_parts=max_parts,
    )
    if not isinstance(result, dict):
        raise ManifestContractError(503, "manifest_engine_failed", "native manifest 核心返回了无效结果。", {})
    if result.get("contract_version") != CONTRACT_VERSION:
        raise ManifestContractError(
            503,
            "manifest_engine_failed",
            "native manifest 核心合同版本不兼容。",
            {},
        )
    verification = result.get("verification")
    if not isinstance(verification, dict):
        raise ManifestContractError(503, "manifest_engine_failed", "native manifest 核心返回了无效验证证据。", {})
    if result.get("ok") is True:
        data = result.get("data")
        if not isinstance(data, dict):
            raise ManifestContractError(
                503, "manifest_engine_failed", "native manifest 核心返回了无效数据。", verification
            )
        return verification, data
    status_code = result.get("status_code")
    code = result.get("code")
    message = result.get("message")
    if not isinstance(status_code, int) or not isinstance(code, str) or not isinstance(message, str):
        raise ManifestContractError(503, "manifest_engine_failed", "native manifest 核心返回了无效错误。", verification)
    raise ManifestContractError(status_code, code, message, verification)


__all__ = [
    "CONTRACT_VERSION",
    "NATIVE_ABI",
    "NATIVE_IMPLEMENTATION",
    "NATIVE_MODULE",
    "native_info",
    "validate_envelope",
]
