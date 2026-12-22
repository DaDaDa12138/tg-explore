"""Pydantic response contracts for read-only restore preview endpoints.

The models intentionally keep ``extra="allow"``: older clients already read
additional evidence fields, and this file is meant to make the important
identity, verification and classification fields explicit without silently
dropping future additive fields.  The runtime service remains the source of
truth; these models describe and document its response.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


class RestoreErrorDetail(BaseModel):
    """Structured error returned by restore preview endpoints."""

    code: str
    message: str
    verification: dict[str, Any] | None = None


class RestoreErrorResponse(BaseModel):
    detail: RestoreErrorDetail


class RestoreReceipt(BaseModel):
    model_config = ConfigDict(extra="allow")

    state: str
    complete: bool
    message_id: int | None = None
    document_id: int | None = None
    peer_id: int | None = None
    document_dc_id: int | None = None
    document_size: int | None = None


class RestoreMaterial(BaseModel):
    model_config = ConfigDict(extra="allow")

    source: str
    source_label: str
    generation_id: int | None = None
    job_id: int
    generation: int
    uuid: str
    sha256: str
    size: int
    state: str
    source_hash: str = ""
    manifest_created_at: str | None = None
    created_at: str | None = None
    job_created_at: str | None = None
    job_status: str = ""
    job_kind: str = ""
    has_payload: bool
    receipt_complete: bool
    is_current_pointer: bool
    preview_ready: bool
    checksum_state: str
    label: str
    note: str
    filename: str
    receipt: RestoreReceipt


class RestoreSummary(BaseModel):
    model_config = ConfigDict(extra="allow")

    entries: int = 0
    classified: int = 0
    added: int = 0
    conflicts: int = 0
    deleted_markers: int = 0
    unknown: int = 0
    missing: int = 0
    unchanged: int = 0
    invalid: int = 0
    duplicate_entries: int = 0
    parser_errors: int = 0
    parser_errors_returned: int = 0
    counts_consistent: bool = False


class RestoreReason(BaseModel):
    model_config = ConfigDict(extra="allow")

    code: str
    message: str
    severity: str = "warning"


class RestoreExisting(BaseModel):
    model_config = ConfigDict(extra="allow")

    count: int
    live_count: int
    file_id: int | None = None
    live: bool
    locatable: bool
    status: str = ""
    deleted: bool
    version_uuid: str = ""
    size: int = 0
    sha256: str = ""
    hash_provenance: str = ""
    versions: list[str] = []
    part_count: int = 0


class RestoreItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    rel_path: str
    category: str
    reasons: list[RestoreReason] = []
    size: int = 0
    sha256: str = ""
    version_uuid: str = ""
    part_count: int = 0
    hash_provenance: str = ""
    hash_verified: bool = False
    existing: RestoreExisting | None = None


class RestoreInvalidItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    rel_path: str | None = None
    message: str


class RestoreLibraryRef(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    name: str
    account_id: int
    channel_id: int


class RestoreVerification(BaseModel):
    model_config = ConfigDict(extra="allow")

    checksum: str
    bytes_verified: bool
    hash_state: str
    size_ok: bool
    sha256_ok: bool
    computed_size: int | None = None
    recorded_size: int
    computed_sha256: str | None = None
    recorded_sha256: str
    encoding: str
    format: str | None = None
    manifest_uuid: str | None = None
    manifest_generation: int | None = None
    manifest_library_id: int | None = None
    manifest_job_id: int | None = None
    scope: dict[str, Any]
    scope_ok: bool
    raw_entries: int
    raw_parts: int
    parsed_files: int
    tombstones: int
    duplicate_entries: int
    invalid_entries: int
    parser_errors_total: int
    counts_consistent: bool
    engine: str | None = None
    shadow: dict[str, Any] | None = None
    native: dict[str, Any] | None = None
    cpu_worker: dict[str, Any] | None = None


class RestorePreviewReport(BaseModel):
    model_config = ConfigDict(extra="allow")

    report_version: int
    generated_at: str
    result: str
    library: RestoreLibraryRef
    material: RestoreMaterial
    verification: RestoreVerification
    summary: RestoreSummary
    items: list[RestoreItem]
    invalid_items: list[RestoreInvalidItem]
    parser_errors: list[str]
    parser_errors_truncated: int
    duplicate_paths: list[str]
    limitations: list[str]


class RestoreManifestItem(RestoreMaterial):
    model_config = ConfigDict(extra="allow")

    payload_chars: int = 0
    verification_note: str = ""
    library_id: int


class RestoreManifestSummary(BaseModel):
    model_config = ConfigDict(extra="allow")

    total: int
    ledger: int
    sent: int
    pointer_only: int
    preview_ready: int
    with_payload: int
    by_state: dict[str, int]


class RestoreManifestFilters(BaseModel):
    model_config = ConfigDict(extra="allow")

    state: str
    source: str
    job_id: int | None = None


class RestorePagination(BaseModel):
    model_config = ConfigDict(extra="allow")

    limit: int
    total: int
    next_cursor: str | None = None
    has_more: bool


class RestoreManifestList(BaseModel):
    model_config = ConfigDict(extra="allow")

    generated_at: str
    library_id: int
    summary: RestoreManifestSummary
    filters: RestoreManifestFilters
    pagination: RestorePagination
    items: list[RestoreManifestItem]
