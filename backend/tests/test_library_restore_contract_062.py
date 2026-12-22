"""062: strict manifest contract regressions and shared Python/Rust golden vectors."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from app.db.models import Library, LibraryJob
from app.library import restore_preview
from app.library.manifest_contract import (
    EnvelopeExpected,
    ManifestContractError,
    validate_envelope,
)

VECTORS = Path(__file__).parent / "fixtures" / "manifest_contract" / "vectors.json"
DEFAULT_LIMITS = {"max_bytes": 8 * 1024 * 1024, "max_files": 10_000, "max_parts": 50_000}


def _load_vectors() -> dict:
    return json.loads(VECTORS.read_text(encoding="utf-8"))


def _expected(vector: dict) -> EnvelopeExpected:
    values = dict(vector["expected"])
    created = values["created_at"]
    if isinstance(created, str):
        parsed = datetime.fromisoformat(created.replace("Z", "+00:00"))
        values["created_at"] = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return EnvelopeExpected(**values)


def _limits(vector: dict) -> dict:
    limits = dict(DEFAULT_LIMITS)
    limits.update(vector.get("limits", {}))
    return limits


def _expected_for_bytes(vector: dict, raw: bytes) -> EnvelopeExpected:
    expected = _expected(vector)
    return EnvelopeExpected(
        library_id=expected.library_id,
        job_id=expected.job_id,
        generation=expected.generation,
        manifest_uuid=expected.manifest_uuid,
        created_at=expected.created_at,
        account_id=expected.account_id,
        channel_id=expected.channel_id,
        size=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
    )


def _check(verification: dict, key: str):
    current = verification
    for part in key.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _assert_checks(verification: dict, vector: dict) -> None:
    for key, wanted in vector.get("checks", {}).items():
        assert _check(verification, key) == wanted, f"{vector['name']}: {key}"


@pytest.mark.parametrize("vector", _load_vectors()["vectors"], ids=lambda item: item["name"])
def test_python_reference_matches_shared_golden_vectors(vector):
    raw = bytes.fromhex(vector["raw_hex"])
    limits = _limits(vector)
    try:
        verification, data = validate_envelope(raw, _expected(vector), **limits)
        status, code = 200, "ok"
    except ManifestContractError as exc:
        verification, status, code = exc.verification, exc.status_code, exc.code
        for forbidden in vector.get("forbidden_message_substrings", []):
            assert forbidden not in exc.message
    assert (status, code) == (vector["status"], vector["code"])
    _assert_checks(verification, vector)
    if status == 200:
        assert data["library_id"] == vector["expected"]["library_id"]
        assert isinstance(data["files"], list)


def test_413_does_not_fabricate_a_hash_for_empty_bytes():
    vector = next(item for item in _load_vectors()["vectors"] if item["name"] == "too_large")
    raw = bytes.fromhex(vector["raw_hex"])
    with pytest.raises(ManifestContractError) as raised:
        validate_envelope(raw, _expected(vector), max_bytes=8, max_files=10_000, max_parts=50_000)
    verification = raised.value.verification
    assert raised.value.status_code == 413
    assert raised.value.code == "manifest_too_large"
    assert verification["hash_state"] == "not_computed"
    assert verification["checksum"] == "not_computed"
    assert verification["computed_size"] is None
    assert verification["computed_sha256"] is None
    assert verification["bytes_verified"] is False


def test_timestamp_overflow_and_non_finite_numbers_are_422_not_500():
    base = _load_vectors()["vectors"][0]
    raw = bytes.fromhex(base["raw_hex"])
    text = raw.decode("utf-8")

    for bad in ("0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"):
        candidate = text.replace('"created_at":"2026-12-21T01:02:03Z"', f'"created_at":"{bad}"').encode()
        candidate_expected = _expected_for_bytes(base, candidate)
        with pytest.raises(ManifestContractError) as raised:
            validate_envelope(
                candidate, candidate_expected, max_bytes=8 * 1024 * 1024, max_files=10_000, max_parts=50_000
            )
        assert raised.value.status_code == 422
        assert raised.value.code == "invalid_identity"

    for bad in ("1e400", "NaN", "Infinity"):
        candidate = text.replace('"size":10', f'"size":{bad}', 1).encode()
        candidate_expected = _expected_for_bytes(base, candidate)
        with pytest.raises(ManifestContractError) as raised:
            validate_envelope(
                candidate, candidate_expected, max_bytes=8 * 1024 * 1024, max_files=10_000, max_parts=50_000
            )
        assert raised.value.status_code == 422
        assert raised.value.code == "invalid_json"


def test_tombstone_does_not_skip_malformed_optional_fields_and_errors_are_sanitized():
    base = _load_vectors()["vectors"][0]
    candidate = json.dumps(
        {
            "format": "tgcopy-library-manifest/1",
            "library_id": 4,
            "job_id": 42,
            "manifest_uuid": "60000000-0000-4000-8000-000000000001",
            "generation": 1,
            "created_at": "2026-12-21T01:02:03Z",
            "files": [{"rel_path": "secret/private.mkv", "tombstone": True, "size": "bad"}],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    with pytest.raises(ManifestContractError) as raised:
        validate_envelope(
            candidate,
            _expected_for_bytes(base, candidate),
            max_bytes=8 * 1024 * 1024,
            max_files=10_000,
            max_parts=50_000,
        )
    assert raised.value.status_code == 422
    assert raised.value.code == "invalid_manifest_entry"
    assert "secret/private.mkv" not in raised.value.message


def test_unknown_top_level_key_does_not_leak_the_key_name():
    base = _load_vectors()["vectors"][0]
    raw = bytes.fromhex(base["raw_hex"])
    text = raw.decode("utf-8")
    candidate = text[:-1] + ',"secret_extra":"value"}'
    candidate_bytes = candidate.encode("utf-8")
    expected = _expected_for_bytes(base, candidate_bytes)
    with pytest.raises(ManifestContractError) as raised:
        validate_envelope(candidate_bytes, expected, max_bytes=8 * 1024 * 1024, max_files=10_000, max_parts=50_000)
    assert raised.value.status_code == 422
    assert raised.value.code == "invalid_manifest"
    assert "secret_extra" not in raised.value.message


def test_verify_manifest_bytes_rejects_unencodable_surrogate_as_invalid_utf8():
    payload = "\ud800"
    material = restore_preview.Material(
        source="ledger",
        generation_id=1,
        job_id=42,
        generation=1,
        uuid="60000000-0000-4000-8000-000000000001",
        sha256="",
        size=1,
        state="sent",
        source_hash="f" * 64,
        manifest_created_at=datetime(2026, 12, 21, 1, 2, 3),
        created_at=datetime(2026, 12, 21, 1, 2, 3),
        job_created_at=datetime(2026, 12, 21, 1, 2, 3),
        job_status="done",
        job_kind="upload",
        has_payload=True,
        receipt_complete=True,
        is_current_pointer=True,
        preview_ready=True,
        receipt={},
        payload=payload,
    )
    library = Library(id=4, name="L", account_id=1, channel_id=9001, root="/tmp/l")
    job = LibraryJob(id=42, library_id=4, kind="upload", status="done")
    with pytest.raises(restore_preview.RestorePreviewError) as raised:
        restore_preview._verify_manifest_bytes(material, library, job)
    assert raised.value.status_code == 422
    assert raised.value.detail["code"] == "invalid_utf8"


def test_native_wheel_matches_shared_golden_vectors():
    pytest.importorskip("tgcopy_manifest_native")
    from app.library import manifest_native
    from app.library.manifest_contract import strict_json_equal

    for vector in _load_vectors()["vectors"]:
        raw = bytes.fromhex(vector["raw_hex"])
        limits = _limits(vector)
        expected = _expected(vector)
        try:
            py_verification, py_data = validate_envelope(raw, expected, **limits)
            py_status, py_code = 200, "ok"
        except ManifestContractError as exc:
            py_verification, py_status, py_code = exc.verification, exc.status_code, exc.code
        try:
            verification, data = manifest_native.validate_envelope(raw, expected, **limits)
            status, code = 200, "ok"
        except ManifestContractError as exc:
            verification, status, code = exc.verification, exc.status_code, exc.code
            for forbidden in vector.get("forbidden_message_substrings", []):
                assert forbidden not in exc.message
        assert (status, code) == (vector["status"], vector["code"]), vector["name"]
        assert (status, code) == (py_status, py_code), vector["name"]
        assert strict_json_equal(verification, py_verification), vector["name"]
        if status == 200:
            assert strict_json_equal(data, py_data), vector["name"]
            assert data["library_id"] == vector["expected"]["library_id"]
        _assert_checks(verification, vector)


def test_native_shim_rejects_wrong_contract_version(monkeypatch):
    # Keep this DB-free and independent of the optional wheel: a mismatched
    # transport contract must fail closed, never be treated as parsed data.
    pytest.importorskip("tgcopy_manifest_native")
    from app.library import manifest_native

    monkeypatch.setattr(manifest_native, "CONTRACT_VERSION", -1)
    with pytest.raises(ManifestContractError) as raised:
        manifest_native.validate_envelope(
            b"{}", _expected(_load_vectors()["vectors"][0]), max_bytes=8, max_files=1, max_parts=1
        )
    assert raised.value.status_code == 503
    assert raised.value.code == "manifest_engine_failed"
