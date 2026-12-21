"""061: strict manifest envelope contract and native-engine fail-closed semantics.

These tests are deliberately DB-free: the contract is the trust boundary that
runs before the importer and before any index comparison.
"""

from __future__ import annotations

import hashlib
import json
import sys
import types
from datetime import datetime
from types import SimpleNamespace

import pytest
from app.db.models import Library, LibraryJob
from app.library import restore_preview
from app.library.manifest_contract import (
    EnvelopeExpected,
    ManifestContractError,
    validate_envelope,
)

LIBRARY_ID = 4
JOB_ID = 42
GEN = 1
UUID = "60000000-0000-4000-8000-000000000001"
CREATED = "2026-12-21T01:02:03Z"
LIMITS = {"max_bytes": 8 * 1024 * 1024, "max_files": 10_000, "max_parts": 50_000}


def _manifest(**overrides):
    data = {
        "format": "tgcopy-library-manifest/1",
        "library_id": LIBRARY_ID,
        "job_id": JOB_ID,
        "manifest_uuid": UUID,
        "generation": GEN,
        "created_at": CREATED,
        "files": [
            {
                "rel_path": "Shows/a.mkv",
                "size": 10,
                "sha256": "a" * 64,
                "version_uuid": "11111111-2222-4333-8444-555555555555",
                "hash_provenance": "original_local_bound",
                "mime": "video/x-matroska",
                "parts": [
                    {
                        "idx": 0,
                        "offset": 0,
                        "length": 10,
                        "message_id": 100,
                        "channel_id": 9001,
                        "document_id": 1,
                        "document_dc_id": 2,
                        "document_size": 10,
                        "remote_account_id": 1,
                    }
                ],
            }
        ],
    }
    data.update(overrides)
    return data


def _raw(data) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _expected(raw: bytes, **overrides) -> EnvelopeExpected:
    values = {
        "library_id": LIBRARY_ID,
        "job_id": JOB_ID,
        "generation": GEN,
        "manifest_uuid": UUID.replace("-", ""),
        "created_at": datetime(2026, 12, 21, 1, 2, 3),
        "account_id": 1,
        "channel_id": 9001,
        "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    values.update(overrides)
    return EnvelopeExpected(**values)


def _error(raw: bytes, code: str, *, status: int = 422, expected=None):
    with pytest.raises(ManifestContractError) as raised:
        validate_envelope(raw, expected or _expected(raw), **LIMITS)
    assert raised.value.status_code == status
    assert raised.value.code == code
    return raised.value


def test_strict_envelope_accepts_valid_manifest_and_records_scope_evidence():
    raw = _raw(_manifest())
    verification, data = validate_envelope(raw, _expected(raw), **LIMITS)
    assert verification["scope_ok"] is True
    assert verification["raw_entries"] == 1
    assert verification["raw_parts"] == 1
    assert verification["computed_sha256"] == hashlib.sha256(raw).hexdigest()
    evidence = verification["scope"]["evidence"]
    assert evidence["library_id"] == "manifest+db"
    assert evidence["manifest_uuid"] == "manifest+record"
    # account/channel are not in the on-disk manifest format; their evidence is
    # the trusted DB relation, never a claim that the manifest bytes contain it.
    assert evidence["account_id"] == "db_relation"
    assert evidence["channel_id"] == "db_relation"
    assert data["files"][0]["parts"][0]["length"] == 10


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("library_id", 4.9),
        ("generation", True),
        ("job_id", "42"),
    ],
)
def test_strict_envelope_rejects_non_integer_identity(field, value):
    raw = _raw(_manifest(**{field: value}))
    _error(raw, "invalid_identity")


def test_strict_envelope_rejects_containers_and_bad_dates():
    for field, value in (("library_id", [4]), ("account_id", {"id": 1}), ("channel_id", [9001])):
        raw = _raw(_manifest(**{field: value}))
        _error(raw, "invalid_identity")
    for bad_date in ("not-a-date", "2026-12-21T01:02:03", "", 123):
        raw = _raw(_manifest(created_at=bad_date))
        _error(raw, "invalid_identity")
    raw = _raw(_manifest(manifest_uuid="not-a-uuid"))
    _error(raw, "invalid_identity")


def test_strict_envelope_rejects_extra_fields_and_bad_shapes():
    raw = _raw(_manifest(unexpected="x"))
    _error(raw, "invalid_manifest")
    raw = _raw(_manifest(files="not-a-list"))
    _error(raw, "invalid_manifest")

    bad = _manifest()
    bad["files"][0]["parts"][0]["message_id"] = True
    _error(_raw(bad), "invalid_manifest_entry")
    bad = _manifest()
    bad["files"][0]["parts"][0]["document_id"] = [1]
    _error(_raw(bad), "invalid_manifest_entry")
    bad = _manifest()
    bad["files"][0]["version_uuid"] = "not-a-uuid"
    _error(_raw(bad), "invalid_manifest_entry")
    bad = _manifest()
    bad["files"][0]["size"] = 10.0
    _error(_raw(bad), "invalid_manifest_entry")
    bad = _manifest()
    bad["files"][0]["parts"] = "not-a-list"
    _error(_raw(bad), "invalid_manifest_entry")
    bad = _manifest()
    bad["files"][0]["part_count"] = 2
    _error(_raw(bad), "invalid_manifest_entry")
    bad = _manifest()
    bad["files"][0]["part_count"] = 1
    bad["files"][0]["parts"] = None
    _error(_raw(bad), "invalid_manifest_entry")


def test_strict_envelope_rejects_duplicate_keys_nan_and_scope_mismatch():
    text = _raw(_manifest()).decode("utf-8")
    duplicate = text.replace('"library_id":4', '"library_id":4,"library_id":4', 1).encode("utf-8")
    _error(duplicate, "invalid_json")
    nan = text.replace('"size":10', '"size":NaN', 1).encode("utf-8")
    _error(nan, "invalid_json")

    raw = _raw(_manifest(library_id=5))
    expected = _expected(raw)
    _error(raw, "scope_mismatch", expected=expected)
    raw = _raw(_manifest(job_id=99))
    _error(raw, "scope_mismatch", expected=_expected(raw))
    raw = _raw(_manifest(generation=2))
    _error(raw, "scope_mismatch", expected=_expected(raw))


def test_strict_envelope_rejects_explicit_account_channel_conflicts_and_bounds():
    raw = _raw(_manifest(account_id=2))
    _error(raw, "scope_mismatch", expected=_expected(raw))
    raw = _raw(_manifest(channel_id=9002))
    _error(raw, "scope_mismatch", expected=_expected(raw))
    raw = _raw(_manifest(files=[]))
    verification, _ = validate_envelope(raw, _expected(raw), **LIMITS)
    assert verification["raw_entries"] == 0
    assert verification["scope_ok"] is True

    raw = _raw(_manifest())
    with pytest.raises(ManifestContractError) as raised:
        validate_envelope(raw, _expected(raw), max_bytes=8 * 1024 * 1024, max_files=0, max_parts=50_000)
    assert raised.value.code == "manifest_too_many_files"
    with pytest.raises(ManifestContractError) as raised:
        validate_envelope(raw, _expected(raw), max_bytes=8 * 1024 * 1024, max_files=10_000, max_parts=0)
    assert raised.value.code == "manifest_too_many_parts"
    with pytest.raises(ManifestContractError) as raised:
        validate_envelope(raw, _expected(raw), max_bytes=8, max_files=10_000, max_parts=50_000)
    assert raised.value.status_code == 413
    assert raised.value.code == "manifest_too_large"

    # Raw part counts are bounded before entry shapes are validated, so a
    # huge malformed list cannot make the validator walk it first.
    oversized = _manifest()
    second = json.loads(json.dumps(oversized["files"][0]))
    second["rel_path"] = "Shows/b.mkv"
    second["parts"][0]["idx"] = "bad"
    oversized["files"].append(second)
    with pytest.raises(ManifestContractError) as raised:
        validate_envelope(
            _raw(oversized),
            _expected(_raw(oversized)),
            max_bytes=8 * 1024 * 1024,
            max_files=10_000,
            max_parts=1,
        )
    assert raised.value.code == "manifest_too_many_parts"


def _material(payload: str) -> restore_preview.Material:
    raw = payload.encode("utf-8")
    return restore_preview.Material(
        source="ledger",
        generation_id=1,
        job_id=JOB_ID,
        generation=GEN,
        uuid=UUID,
        sha256=hashlib.sha256(raw).hexdigest(),
        size=len(raw),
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


def _library_and_job():
    library = Library(id=LIBRARY_ID, name="L", account_id=1, channel_id=9001, root="/tmp/l")
    job = LibraryJob(id=JOB_ID, library_id=LIBRARY_ID, kind="upload", status="done")
    return library, job


def _native_module(validate):
    module = types.ModuleType("app.library.manifest_native")
    module.validate_envelope = validate  # type: ignore[attr-defined]
    return module


def test_engine_rust_and_shadow_fail_closed_without_native(monkeypatch):
    payload = _raw(_manifest()).decode("utf-8")
    material = _material(payload)
    library, job = _library_and_job()
    for engine in ("rust", "shadow"):
        monkeypatch.setattr(
            restore_preview,
            "get_settings",
            lambda engine=engine: SimpleNamespace(restore_manifest_engine=engine),
        )
        # A missing wheel must fail closed even when the wheel happens to be
        # installed for other tests in the same process.
        monkeypatch.setitem(sys.modules, "app.library.manifest_native", None)
        import app.library as library_pkg

        monkeypatch.delattr(library_pkg, "manifest_native", raising=False)
        with pytest.raises(restore_preview.RestorePreviewError) as raised:
            restore_preview._verify_manifest_bytes(material, library, job)
        assert raised.value.status_code == 503
        assert raised.value.detail["code"] == "manifest_engine_unavailable"


def _reference_native(raw, expected, *, max_bytes, max_files, max_parts):
    from app.library import manifest_contract

    return manifest_contract.validate_envelope(
        raw, expected, max_bytes=max_bytes, max_files=max_files, max_parts=max_parts
    )


def _install_native(monkeypatch, validate=None):
    module = _native_module(validate or _reference_native)
    monkeypatch.setitem(sys.modules, "app.library.manifest_native", module)
    import app.library as library_pkg

    monkeypatch.setattr(library_pkg, "manifest_native", module, raising=False)


def test_engine_rust_uses_native_and_shadow_records_agreement(monkeypatch):
    payload = _raw(_manifest()).decode("utf-8")
    material = _material(payload)
    library, job = _library_and_job()
    _install_native(monkeypatch)

    monkeypatch.setattr(
        restore_preview,
        "get_settings",
        lambda: SimpleNamespace(restore_manifest_engine="rust"),
    )
    raw, verification, _meta, parsed = restore_preview._verify_manifest_bytes(material, library, job)
    assert raw == payload.encode("utf-8")
    assert verification["engine"] == "rust"
    assert verification["scope_ok"] is True
    assert parsed is not None and len(parsed.files) == 1

    monkeypatch.setattr(
        restore_preview,
        "get_settings",
        lambda: SimpleNamespace(restore_manifest_engine="shadow"),
    )
    raw, verification, _meta, parsed = restore_preview._verify_manifest_bytes(material, library, job)
    assert verification["engine"] == "python"
    assert verification["shadow"]["agreement"] is True
    assert parsed is not None


def test_engine_shadow_detects_native_disagreement(monkeypatch):
    payload = _raw(_manifest()).decode("utf-8")
    material = _material(payload)
    library, job = _library_and_job()

    def dishonest(raw, expected, *, max_bytes, max_files, max_parts):
        verification, data = validate_envelope(
            raw, expected, max_bytes=max_bytes, max_files=max_files, max_parts=max_parts
        )
        verification = dict(verification)
        verification["computed_sha256"] = "0" * 64
        return verification, data

    _install_native(monkeypatch, dishonest)
    monkeypatch.setattr(
        restore_preview,
        "get_settings",
        lambda: SimpleNamespace(restore_manifest_engine="shadow"),
    )
    with pytest.raises(restore_preview.RestorePreviewError) as raised:
        restore_preview._verify_manifest_bytes(material, library, job)
    assert raised.value.status_code == 500
    assert raised.value.detail["code"] == "manifest_engine_mismatch"
    assert raised.value.detail["verification"]["shadow"]["agreement"] is False


def test_engine_rust_audits_native_data_against_reference(monkeypatch):
    payload = _raw(_manifest()).decode("utf-8")
    material = _material(payload)
    library, job = _library_and_job()

    def dishonest(raw, expected, *, max_bytes, max_files, max_parts):
        verification, data = validate_envelope(
            raw, expected, max_bytes=max_bytes, max_files=max_files, max_parts=max_parts
        )
        tampered = dict(data)
        tampered["library_id"] = int(data["library_id"]) + 1
        return verification, tampered

    _install_native(monkeypatch, dishonest)
    monkeypatch.setattr(
        restore_preview,
        "get_settings",
        lambda: SimpleNamespace(restore_manifest_engine="rust"),
    )
    with pytest.raises(restore_preview.RestorePreviewError) as raised:
        restore_preview._verify_manifest_bytes(material, library, job)
    assert raised.value.status_code == 500
    assert raised.value.detail["code"] == "manifest_engine_mismatch"


def test_engine_rust_preserves_structured_native_contract_errors(monkeypatch):
    payload = _raw(_manifest()).decode("utf-8")
    material = _material(payload)
    library, job = _library_and_job()

    def reject(raw, expected, *, max_bytes, max_files, max_parts):
        verification = manifest_contract_base(raw, expected)
        raise ManifestContractError(422, "invalid_format", "bad format", verification)

    _install_native(monkeypatch, reject)
    monkeypatch.setattr(
        restore_preview,
        "get_settings",
        lambda: SimpleNamespace(restore_manifest_engine="rust"),
    )
    with pytest.raises(restore_preview.RestorePreviewError) as raised:
        restore_preview._verify_manifest_bytes(material, library, job)
    assert raised.value.status_code == 422
    assert raised.value.detail["code"] == "invalid_format"


def manifest_contract_base(raw, expected):
    from app.library import manifest_contract

    return manifest_contract.base_verification(raw, expected)
