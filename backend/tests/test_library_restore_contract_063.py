"""063: type-sensitive native result contract and evidence validation."""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest
from app.library import manifest_contract
from app.library.manifest_contract import (
    EnvelopeExpected,
    StrictJsonError,
    base_verification,
    strict_json_equal,
    validate_strict_json_value,
    validate_verification_evidence,
)


def _expected() -> EnvelopeExpected:
    return EnvelopeExpected(
        library_id=4,
        job_id=42,
        generation=1,
        manifest_uuid="60000000-0000-4000-8000-000000000001",
        created_at=datetime(2026, 12, 21, 1, 2, 3),
        account_id=2,
        channel_id=9001,
        size=2,
        sha256="0" * 64,
    )


def _verification() -> dict:
    return base_verification(b"{}", _expected())


def test_strict_json_equality_is_type_sensitive_and_rejects_non_json_values():
    assert strict_json_equal({"a": 1, "b": None}, {"a": 1, "b": None})
    assert not strict_json_equal({"a": 1}, {"a": 1.0})
    assert not strict_json_equal({"a": True}, {"a": 1})
    assert not strict_json_equal({"a": None}, {})
    assert not strict_json_equal({"a": 1}, {"a": 1, "b": 2})
    assert not strict_json_equal([1, 2], [2, 1])
    assert strict_json_equal({"f": -0.0}, {"f": 0.0})
    for bad in (float("nan"), float("inf"), (1, 2), {1: "x"}, 2**63):
        with pytest.raises(StrictJsonError):
            validate_strict_json_value(bad)
    cycle: list = []
    cycle.append(cycle)
    with pytest.raises(StrictJsonError):
        validate_strict_json_value(cycle)


def test_verification_evidence_requires_full_shape_and_known_values():
    verification = _verification()
    validate_verification_evidence(verification)
    for key in ("scope", "checksum", "bytes_verified", "counts_consistent"):
        broken = dict(verification)
        broken.pop(key)
        with pytest.raises(StrictJsonError):
            validate_verification_evidence(broken)
    broken = {**verification, "scope": {**verification["scope"], "evidence": {"library_id": "bogus"}}}
    with pytest.raises(StrictJsonError):
        validate_verification_evidence(broken)
    missing_scope = dict(verification["scope"])
    missing_scope.pop("channel_id")
    with pytest.raises(StrictJsonError):
        validate_verification_evidence({**verification, "scope": missing_scope})
    missing_evidence = dict(verification["scope"]["evidence"])
    missing_evidence.pop("created_at")
    with pytest.raises(StrictJsonError):
        validate_verification_evidence(
            {**verification, "scope": {**verification["scope"], "evidence": missing_evidence}}
        )
    broken = {**verification, "scope_errors": ["x"]}
    with pytest.raises(StrictJsonError):
        validate_verification_evidence(broken, allow_scope_errors=False)
    validate_verification_evidence(broken, allow_scope_errors=True)


def test_verification_evidence_rejects_bool_as_integer():
    verification = {**_verification(), "raw_entries": True}
    with pytest.raises(StrictJsonError):
        validate_verification_evidence(verification)


@pytest.fixture
def native(monkeypatch):
    pytest.importorskip("tgcopy_manifest_native")
    from app.library import manifest_native

    def install(result=None, *, version=1, core_version="0.1.0"):
        def validate_envelope(raw, expected, *, max_bytes, max_files, max_parts):
            if isinstance(result, Exception):
                raise result
            return result

        fake = SimpleNamespace(
            contract_version=lambda: version,
            core_version=lambda: core_version,
            validate_envelope=validate_envelope,
        )
        monkeypatch.setattr(manifest_native, "_native", fake)
        return manifest_native

    return install


def _success(verification=None, data=None, version=1):
    return {
        "contract_version": version,
        "ok": True,
        "verification": verification if verification is not None else _verification(),
        "data": data if data is not None else {"files": []},
    }


def test_native_shim_accepts_only_exact_success_shape(native):
    shim = native(_success())
    verification, data = shim.validate_envelope(b"{}", _expected(), max_bytes=8, max_files=1, max_parts=1)
    assert verification["scope"]["library_id"] == 4
    assert data == {"files": []}

    for bad in (
        _success(version=True),
        {**_success(), "extra": 1},
        _success(data={"files": True}),
        _success(data={"files": (), "nested": {"ok": 1}}),
        _success(verification={**_verification(), "raw_entries": True}),
        _success(verification={**_verification(), "scope_errors": ["no"]}),
    ):
        shim = native(bad)
        with pytest.raises(manifest_contract.ManifestContractError) as raised:
            shim.validate_envelope(b"{}", _expected(), max_bytes=8, max_files=1, max_parts=1)
        assert raised.value.status_code == 503
        assert raised.value.code == "manifest_engine_failed"


def test_native_shim_error_shape_and_status_mapping(native):
    verification = {**_verification(), "scope_errors": ["mismatch"]}
    bad = {
        "contract_version": 1,
        "ok": False,
        "status_code": 422,
        "code": "scope_mismatch",
        "message": "scope mismatch",
        "verification": verification,
    }
    shim = native(bad)
    with pytest.raises(manifest_contract.ManifestContractError) as raised:
        shim.validate_envelope(b"{}", _expected(), max_bytes=8, max_files=1, max_parts=1)
    assert raised.value.status_code == 422
    assert raised.value.code == "scope_mismatch"

    for mutation in (
        {"status_code": True},
        {"status_code": 413, "code": "scope_mismatch"},
        {"code": "not_a_code"},
        {"message": "x" * 4097},
        {"verification": {**_verification(), "scope_errors": [1]}},
    ):
        shim = native({**bad, **mutation})
        with pytest.raises(manifest_contract.ManifestContractError) as raised:
            shim.validate_envelope(b"{}", _expected(), max_bytes=8, max_files=1, max_parts=1)
        assert raised.value.status_code == 503


def test_native_shim_uses_independent_expected_version(native, monkeypatch):
    shim = native(_success())
    monkeypatch.setattr(shim, "CONTRACT_VERSION", -1)
    with pytest.raises(manifest_contract.ManifestContractError) as raised:
        shim.validate_envelope(b"{}", _expected(), max_bytes=8, max_files=1, max_parts=1)
    assert raised.value.status_code == 503

    shim = native(_success(), version=2)
    with pytest.raises(manifest_contract.ManifestContractError) as raised:
        shim.validate_envelope(b"{}", _expected(), max_bytes=8, max_files=1, max_parts=1)
    assert raised.value.status_code == 503


def test_native_shim_rejects_non_string_core_version(native):
    shim = native(_success(), core_version=1)
    with pytest.raises(manifest_contract.ManifestContractError) as raised:
        shim.native_info()
    assert raised.value.status_code == 503
