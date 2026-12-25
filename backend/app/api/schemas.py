"""Pydantic response models for the endpoints the UI depends on.

Responses used to be plain dicts, so nothing verified the shape the frontend
parses: a renamed key shipped silently and only showed up as a blank cell. Models
are added endpoint by endpoint, and each one must describe the *existing* payload
exactly — FastAPI filters the result through the model, so a forgotten field does
not fail loudly, it simply disappears from the response.

Only endpoints whose payload is stable live here; the remaining dict returns are
still covered by backend/tests/test_api_contract.py (timestamps, error bodies).
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class AuthStateOut(BaseModel):
    """GET /api/auth/state — the boot gate in frontend/src/App.tsx."""

    needs_setup: bool
    authenticated: bool
    public_api: bool
    api_id: int
    app_name: str


class BackfillJobOut(BaseModel):
    """One row of GET /api/backfills and the payload of the cancel endpoint."""

    id: int
    route_id: int
    status: str
    total: int
    done: int
    skipped: int
    error: str | None = None
    created_at: str | None = None
    finished_at: str | None = None


class BackfillListOut(BaseModel):
    items: list[BackfillJobOut]


class BackfillCancelOut(BaseModel):
    ok: bool
    status: str


class DeliveryThreadProgressOut(BaseModel):
    posted: bool
    upto: int
    done: int


class DeliveryOut(BaseModel):
    """One delivery as /api/deliveries and /api/stats.recent return it.

    Every key is always present in the dict `_serialise_delivery` builds; the model
    therefore declares nullable fields as `T | None` instead of optional, so the
    generated TypeScript has no `?` for values that never go missing.
    """

    id: int
    route_id: int
    account_id: int | None
    source_title: str
    destination_title: str
    destination_username: str | None
    status: str
    strategy: str
    origin: str
    attempts: int
    error: str | None
    preview: str | None
    next_attempt_at: str | None
    sent_at: str | None
    received_at: str | None
    thread: bool
    recheck: int
    src_channel_id: int | None
    src_msg_id: int | None
    dst_channel_id: int | None
    dst_msg_ids: list[int]
    media: str | None
    thread_progress: DeliveryThreadProgressOut | None
    down_bytes: int
    up_bytes: int
    first_claim_at: str | None
    started_at: str | None
    busy_ms: int


class DeliveryPageOut(BaseModel):
    items: list[DeliveryOut]
    has_more: bool
    total: int


class QueueCountsOut(BaseModel):
    pending: int
    sending: int
    sent: int
    failed: int
    skipped: int


class SeriesPointOut(BaseModel):
    """An hourly bucket; `hour` is already formatted in the operator's timezone."""

    hour: str
    sent: int
    failed: int


class PerDestinationOut(BaseModel):
    """Traffic per destination channel.

    Counters default to zero because the SQL groups by status and simply omits the
    statuses a channel has not seen; without the defaults those keys would vanish
    from the payload and the dashboard would render blanks.
    """

    channel_id: int
    account_id: int | None
    title: str
    pending: int = 0
    sending: int = 0
    sent: int = 0
    failed: int = 0
    skipped: int = 0


class StatsOut(BaseModel):
    queue: QueueCountsOut
    sent_24h: int
    failed_24h: int
    success_rate_24h: float | None
    avg_latency_seconds: float | None
    median_latency_seconds: float | None
    p95_latency_seconds: float | None
    transfer_median_seconds: float | None
    queue_median_seconds: float | None
    series: list[SeriesPointOut]
    sources: int
    routes: int
    destinations: int
    per_destination: list[PerDestinationOut]
    recent: list[DeliveryOut]


class RouteFolderOut(BaseModel):
    id: int
    folder_id: int
    title: str


class RouteSourceOut(BaseModel):
    id: int
    title: str


class RouteDestinationOut(BaseModel):
    id: int
    channel_id: int
    title: str
    username: str | None
    slowmode_seconds: int


class RouteTrafficOut(BaseModel):
    down: int
    up: int
    total: int


class RouteStatsOut(BaseModel):
    sent_24h: int
    failed_24h: int
    pending: int
    last_sent_at: str | None
    # The list endpoint fills this in; the bare `_serialise` default does not.
    traffic: RouteTrafficOut | None = None


class RouteOut(BaseModel):
    """GET /api/routes — one row per forwarding rule."""

    id: int
    account_id: int
    folder: RouteFolderOut | None
    source: RouteSourceOut | None
    destination: RouteDestinationOut
    mode: Literal["forward", "copy", "reupload"]
    enabled: bool
    auto_reupload: bool
    attribution: bool
    dedupe: bool
    include_comments: bool
    stats: RouteStatsOut
    filter_json: dict[str, Any] | None
    transform_json: dict[str, Any] | None
    paused_reason: str | None
    last_delivery_at: str | None

class AccountTransferOut(BaseModel):
    """Live transfer settings, learned at login; null while the runtime is down."""

    upload_streams: int
    download_streams: int
    download_gate: int
    send_slots: int
    thread_slots: int
    download_rate: float
    upload_rate: float


class AccountHealthEventOut(BaseModel):
    at: str | None
    delivery_id: int
    kind: str
    label: str
    # retry_due / retry_cooldown / retry_waiting / retry_unknown /
    # failed_exhausted / failed_permanent / failed_history /
    # skipped_filtered / skipped_protected / skipped_source_gone /
    # skipped_manual / skipped_unknown
    category: str | None = None
    status: str
    attempts: int
    next_retry_at: str | None
    flood_seconds: int | None


class AccountSuccessOut(BaseModel):
    at: str | None
    delivery_id: int
    kind: str = "success"
    category: str = "success"
    status: str
    attempts: int


class AccountDeliveryHealthOut(BaseModel):
    pending: int
    sending: int
    retrying: int
    failed: int
    exhausted: int
    # The retry axis, split by what the persisted row actually says.
    permanent: int = 0
    history_failed: int = 0
    due: int = 0
    waiting: int = 0
    cooldown: int = 0
    unscheduled: int = 0
    ready_since: str | None = None
    next_retry_at: str | None
    next_retry_state: str = "none"
    max_attempts: int
    affected_pending: int
    recent_successes: list[AccountSuccessOut]
    # Skipped is not one bucket: rule/protection skips differ from a row whose
    # reason was never recorded.
    skipped_filtered: int = 0
    skipped_protected: int = 0
    skipped_source_gone: int = 0
    skipped_manual: int = 0
    skipped_unknown: int = 0


class AccountHistoryHealthOut(BaseModel):
    """Historical failed stock: actionable backlog, not current service state."""

    failed: int
    exhausted: int
    permanent: int
    history_failed: int
    skipped_filtered: int
    skipped_protected: int
    skipped_source_gone: int
    skipped_manual: int
    skipped_unknown: int
    actionable: int
    label: str


class AccountFloodHealthOut(BaseModel):
    active: bool | None
    remaining_seconds: int | None
    until: str | None
    last_observed_at: str | None
    last_observed_seconds: int | None
    label: str
    source: str


class AccountCatchupHealthOut(BaseModel):
    unreadable_sources: int
    sources_with_errors: int
    last_failure_at: str | None
    code: str | None
    label: str
    source: str


class AccountHealthOut(BaseModel):
    state: str
    label: str
    delivery: AccountDeliveryHealthOut
    history: AccountHistoryHealthOut
    flood: AccountFloodHealthOut
    catchup: AccountCatchupHealthOut
    recent: list[AccountHealthEventOut]
    process_local: bool
    generated_at: str


class AccountOut(BaseModel):
    """GET /api/accounts — one row per logged-in account."""

    id: int
    phone: str
    display_name: str
    username: str | None
    tg_user_id: int | None
    dc_id: int | None
    is_premium: bool
    premium_until: str | None
    max_upload_bytes: int
    status: str
    paused: bool
    flood_until: str | None
    flood_remaining: int
    last_error: str | None
    last_event_at: str | None
    last_heartbeat_at: str | None
    connected: bool
    sensitive_enabled: bool | None
    transfer: AccountTransferOut | None
    sources: int
    routes: int
    pending: int
    unreadable_sources: int
    health: AccountHealthOut | None = None


class SourceIssueFolderOut(BaseModel):
    """A Telegram folder the problem source belongs to."""

    id: int
    folder_id: int
    title: str


class SourceIssueRuleOut(BaseModel):
    """An enabled rule that currently applies to this source.

    Mirrors the ingest resolution: a source-specific route wins over a folder
    route for the same destination; folder routes are the fallback.
    """

    id: int
    mode: str
    scope: Literal["source", "folder"]
    folder_title: str | None
    destination_id: int
    destination_channel_id: int
    destination_title: str
    destination_username: str | None


class SourceIssueRowOut(BaseModel):
    """One source with a recorded read problem.

    Raw last_error text is never returned: the persisted sentence can carry
    arbitrary Telegram details. Only the whitelisted classification, flags and
    timestamps leave the server. record_updated_at is the row's updated_at
    (when the record last changed), not when a read failed.
    """

    id: int
    channel_id: int
    title: str
    username: str | None
    kind: str
    category: Literal["unreadable", "read_error", "disabled"]
    code: str
    label: str
    error_code: str | None
    error_label: str | None
    enabled: bool
    unreadable: bool
    can_read: bool
    is_member: bool
    # block_reason is raw Telegram text; only its whitelisted classification
    # leaves the server, same as last_error.
    block_code: str | None
    block_label: str | None
    record_updated_at: str | None
    last_synced_at: str | None
    last_msg_id: int
    head_msg_id: int
    lag: int
    read_state: Literal["unreadable", "read_error", "disabled", "unknown", "behind", "caught_up"]
    folders: list[SourceIssueFolderOut]
    rule_count: int
    rules: list[SourceIssueRuleOut]
    rules_truncated: bool


class SourceIssueSummaryOut(BaseModel):
    """Account-wide exception counts; categories partition the rows."""

    sources_total: int
    active: int
    unreadable: int
    read_error: int
    disabled: int
    all: int
    sources_with_errors: int
    unreadable_sources: int


class SourceIssuePageOut(BaseModel):
    """GET /api/accounts/{id}/source-issues — bounded, SQL-filtered page."""

    schema_version: str
    generated_at: str
    account_id: int
    category: str
    q: str
    folder: int | None
    reason: str | None
    limit: int
    offset: int
    total: int
    has_more: bool
    summary: SourceIssueSummaryOut
    items: list[SourceIssueRowOut]


class SourceListFolderOut(BaseModel):
    """Minimal folder metadata for selectors and row labels."""

    id: int
    folder_id: int
    title: str
    emoticon: str | None


class SourceListRuleOut(BaseModel):
    """One route ingest would actually use for this source."""

    id: int
    mode: str
    scope: Literal["source", "folder"]
    folder_title: str | None
    destination_id: int
    destination_channel_id: int
    destination_title: str
    destination_username: str | None


class SourceListRowOut(BaseModel):
    """A source as the management list/detail shows it.

    Raw last_error and block_reason text never leaves the server; only the
    whitelisted classification, flags and timestamps are returned.
    """

    id: int
    channel_id: int
    title: str
    username: str | None
    kind: str
    is_member: bool
    can_read: bool
    noforwards: bool
    restricted: bool
    unreadable: bool
    enabled: bool
    error_code: str | None
    error_label: str | None
    block_code: str | None
    block_label: str | None
    last_msg_id: int
    head_msg_id: int
    lag: int
    read_state: Literal["unreadable", "read_error", "disabled", "unknown", "behind", "caught_up"]
    record_updated_at: str | None
    last_synced_at: str | None
    folders: list[SourceIssueFolderOut]
    rule_count: int
    rules: list[SourceListRuleOut]
    rules_truncated: bool


class SourceListSummaryOut(BaseModel):
    """Account-wide counts, independent of the current page filters."""

    sources_total: int
    unassigned: int
    enabled: int
    disabled: int
    unreadable: int
    read_error: int
    not_joined: int
    folders: int


class SourceListPageOut(BaseModel):
    """GET /api/accounts/{id}/sources — bounded, SQL-filtered source page."""

    schema_version: str
    generated_at: str
    account_id: int
    view: str
    folder: int | None
    q: str
    status: str
    sort: str
    limit: int
    offset: int
    total: int
    has_more: bool
    summary: SourceListSummaryOut
    folders: list[SourceListFolderOut]
    items: list[SourceListRowOut]


class SourceConfiguredRuleOut(BaseModel):
    """A configured route touching this source and whether ingest uses it."""

    id: int
    mode: str
    enabled: bool
    scope: Literal["source", "folder"]
    folder_id: int | None
    folder_title: str | None
    destination_id: int
    destination_channel_id: int
    destination_title: str
    destination_username: str | None
    status: Literal["effective", "overridden", "disabled", "not_effective"]
    reason: str
    winner_rule_id: int | None


class SourceDeliveryCountsOut(BaseModel):
    """Historical deliveries attributed to this Source.id (not account-wide)."""

    total: int
    sent: int
    failed: int
    pending: int
    skipped: int


class SourceDetailOut(BaseModel):
    """GET /api/accounts/{id}/sources/{source_id} — account-scoped O(1) detail."""

    schema_version: str
    generated_at: str
    account_id: int
    item: SourceListRowOut
    configured_rules: list[SourceConfiguredRuleOut]
    effective_rule_count: int
    overridden_rule_count: int
    disabled_rule_count: int
    delivery_counts: SourceDeliveryCountsOut


class DestinationStatsOut(BaseModel):
    routes: int
    sent_24h: int
    last_sent_at: str | None


class DestinationOut(BaseModel):
    """GET /api/destinations — audit stays free-form, the UI narrows it."""

    id: int
    channel_id: int
    title: str
    username: str | None
    can_post: bool
    slowmode_seconds: int
    last_synced_at: str | None
    last_error: str | None
    last_audit_at: str | None
    audit: dict[str, Any] | None
    stats: DestinationStatsOut


class SourceOut(BaseModel):
    """A channel the account follows, as /api/sources and /api/folders return it."""

    id: int
    channel_id: int
    title: str
    username: str | None
    kind: str
    is_member: bool
    can_read: bool
    noforwards: bool
    restricted: bool
    unreadable: bool
    block_reason: str | None
    enabled: bool
    last_msg_id: int
    head_msg_id: int
    lag: int
    last_synced_at: str | None
    last_error: str | None


class FolderOut(BaseModel):
    """GET /api/folders — a Telegram folder with its channels inlined."""

    id: int
    folder_id: int
    kind: str
    title: str
    emoticon: str | None
    peer_count: int
    synced_at: str | None
    channels: list[SourceOut]


class FeedStorageOut(BaseModel):
    files: int
    bytes: int
    thumbs: int
    originals: int
    original_bytes: int


class RssChannelOut(BaseModel):
    id: int
    channel_id: int
    title: str
    username: str | None
    enabled: bool
    unreadable: bool


class RssPickableChannelOut(RssChannelOut):
    feeds: list[int]


class RssFeedOut(BaseModel):
    """One subscription; title/description are nullable because empty is stored as NULL."""

    id: int
    route_id: int | None
    account_id: int
    channel_count: int | None
    block_ads: bool
    enabled: bool
    token: str
    url: str
    title: str | None
    description: str | None
    language: str
    max_items: int
    include_media: bool
    media_max_bytes: int
    media_max_bytes_limit: int
    items: int
    fetch_count: int
    last_fetched_at: str | None
    seeded_at: str | None
    seeding: bool
    storage: FeedStorageOut | None
    retention_days: int | None
    original_days: int | None
    created_at: str | None


class RssFeedDetailOut(RssFeedOut):
    channels: list[RssChannelOut]


class RssFeedListOut(BaseModel):
    feeds: list[RssFeedOut]


class RssChannelListOut(BaseModel):
    channels: list[RssPickableChannelOut]


class RssPreviewItemOut(BaseModel):
    id: int
    title: str
    published_at: str | None
    channel: str | None
    kinds: list[str]
    summary: str
    link: str | None


class RssPreviewOut(BaseModel):
    feed_id: int
    items: list[RssPreviewItemOut]
    shown: int


class TrafficPairOut(BaseModel):
    down: int
    up: int
    total: int


class TrafficCycleOut(BaseModel):
    """The provider's billing window, already resolved to concrete instants."""

    start: str
    end: str
    reset_day: int
    timezone: str


class TrafficWindowOut(BaseModel):
    down: int
    up: int
    total: int
    days: int
    bucket: Literal["hour", "day"]


class TrafficTotalsOut(BaseModel):
    cycle: TrafficPairOut
    lifetime: TrafficPairOut
    window: TrafficWindowOut


class TrafficForecastOut(BaseModel):
    """Pace projection; absent until the cycle is six hours old (see traffic_store)."""

    per_day: int
    projected: int
    remaining: int
    days_elapsed: float
    days_total: float
    days_left: float | None
    exhausts_at: str | None
    over: bool
    ratio: float


class TrafficQuotaOut(BaseModel):
    bytes: int
    direction: str
    used: int
    ratio: float
    # "host" once the sampler reports, "project" while only this process is measured.
    basis: Literal["host", "project"]
    calibrated_at: str | None
    offset: int
    forecast: TrafficForecastOut | None


class TrafficHostCycleOut(BaseModel):
    down: int
    up: int
    measured: int
    offset: int
    total: int


class TrafficHostOut(BaseModel):
    available: bool
    stale: bool
    last_sample_at: str | None
    iface: str | None
    cycle: TrafficHostCycleOut
    lifetime: TrafficPairOut


class DiskVolumeOut(BaseModel):
    total: int
    used: int
    free: int
    percent: float
    tone: str


class DiskCategoryOut(BaseModel):
    key: str
    bytes: int
    files: int


class DiskProjectOut(BaseModel):
    bytes: int
    files: int
    share: float
    server: bool
    partial: bool
    errors: int
    categories: list[DiskCategoryOut]


class DiskThumbsOut(BaseModel):
    oldest_at: str | None


class DiskRetentionOut(BaseModel):
    thumbs_days: int
    deliveries_days: int
    traffic_days: int


class DiskThresholdsOut(BaseModel):
    warn: float
    danger: float


class DiskDockerOut(BaseModel):
    """What Docker holds on the host; only the sampler can see it."""

    images: int
    images_reclaimable: int
    containers: int
    volumes: int
    cache: int


class DiskHostOut(BaseModel):
    available: bool
    stale: bool
    last_sample_at: str | None
    path: str | None
    total: int
    used: int
    free: int
    docker: DiskDockerOut | None


class TrafficDiskOut(BaseModel):
    path: str
    volume: DiskVolumeOut
    project: DiskProjectOut
    thumbs: DiskThumbsOut
    retention: DiskRetentionOut
    thresholds: DiskThresholdsOut
    scanned_at: str
    host: DiskHostOut


class TrafficRowOut(BaseModel):
    """One line of the per-account or per-rule table; account rows have no account_id."""

    id: int
    name: str
    account_id: int | None = None
    down: int
    up: int
    total: int
    share: float


class TrafficSeriesOut(BaseModel):
    label: str
    down: int
    up: int
    total: int


class TrafficMeterOut(BaseModel):
    pending: int
    flush_seconds: int
    retention_days: int


class TrafficOverviewOut(BaseModel):
    """GET /api/traffic — everything the traffic page draws, in one payload."""

    updated_at: str
    cycle: TrafficCycleOut
    totals: TrafficTotalsOut
    quota: TrafficQuotaOut
    host: TrafficHostOut
    disk: TrafficDiskOut
    other: int
    accounts: list[TrafficRowOut]
    routes: list[TrafficRowOut]
    series: list[TrafficSeriesOut]
    meter: TrafficMeterOut


class ProxyPublicOut(BaseModel):
    """The proxy as the UI may see it: secrets are booleans, never values."""

    mode: str
    host: str
    port: int
    username: str
    password_set: bool
    secret_set: bool


class ApiInfoOut(BaseModel):
    api_id: int
    public_api: bool


class TransferSettingsOut(BaseModel):
    """Read-only tuning knobs, so the settings page can explain what is in force."""

    upload_streams: int
    download_streams: int
    download_gate: int
    premium_upload_streams: int
    premium_download_streams: int
    premium_download_gate: int
    stream_transfers: bool
    catchup_interval: float
    folder_sync_interval: float
    destination_sync_interval: float
    per_dest_rate: float
    per_account_rate: float
    max_attempts: int
    worker_concurrency: int
    dedupe_window_days: int


class SettingsSummaryOut(BaseModel):
    """GET /api/settings — the proxy plus the effective configuration."""

    proxy: ProxyPublicOut
    api: ApiInfoOut
    transfer: TransferSettingsOut
    env_proxy: bool


class SystemDatabaseOut(BaseModel):
    url: str
    file: str | None
    size_bytes: int
    server: bool


class SystemDiskOut(BaseModel):
    total_bytes: int
    free_bytes: int
    used_bytes: int
    percent: float
    tone: str


class SystemCountsOut(BaseModel):
    accounts: int
    sources: int
    destinations: int
    routes: int
    deliveries: int
    pending: int


class SystemInstanceOut(BaseModel):
    lock: str
    owner: str
    multi_instance_allowed: bool


class SystemInfoOut(BaseModel):
    """GET /api/system/info; maintenance and backups stay free-form on purpose."""

    version: str
    python: str
    platform: str
    started_at: str | None
    uptime_seconds: int
    data_dir: str
    database: SystemDatabaseOut
    disk: SystemDiskOut
    counts: SystemCountsOut
    instance: SystemInstanceOut
    api: ApiInfoOut
    maintenance: dict[str, Any]
    backups: dict[str, Any]


class StorageThresholdsOut(BaseModel):
    host_free_warn_bytes: int = Field(ge=0)
    host_free_hard_bytes: int = Field(ge=0)
    managed_overhead_soft_bytes: int = Field(ge=0)
    backup_soft_bytes: int = Field(ge=0)
    cache_soft_bytes: int = Field(ge=0)
    images_keep: int = Field(ge=0)
    backup_keep: int = Field(ge=0)
    backup_min_restore_sets: int = Field(ge=0)


class StorageFilesystemOut(BaseModel):
    total_bytes: int = Field(ge=0)
    free_bytes: int = Field(ge=0)
    used_bytes: int = Field(ge=0)
    free_percent: float = Field(ge=0, le=100)
    inodes_total: int = Field(ge=0)
    inodes_free: int = Field(ge=0)


class StorageImagesOut(BaseModel):
    available: bool
    count: int | None = Field(default=None, ge=0)
    target: int = Field(ge=0)
    unique_bytes: int | None = Field(default=None, ge=0)
    virtual_bytes: int | None = Field(default=None, ge=0)
    protected_count: int | None = Field(default=None, ge=0)
    unknown_identity_count: int = Field(ge=0)
    containers: int | None = Field(default=None, ge=0)
    restore_source_protected: int | None = Field(default=None, ge=0)


class StorageProtectedBackupOut(BaseModel):
    name: str
    bytes: int = Field(ge=0)
    complete: bool
    material_status: str | None = None
    source: str
    reasons: list[str]


class StorageExternalBackupsOut(BaseModel):
    verified_sets: int = Field(ge=0)
    complete_restore_sets: int | None = Field(default=None, ge=0)
    legacy_sets: int = Field(ge=0)
    legacy_bytes: int = Field(ge=0)
    total_bytes: int = Field(ge=0)
    scan_complete: bool
    latest_verified_at: str | None = None


class StorageManagedDirBackupsOut(BaseModel):
    verified_sets: int = Field(ge=0)
    complete_restore_sets: int | None = Field(default=None, ge=0)
    total_bytes: int = Field(ge=0)


class StorageBackupsOut(BaseModel):
    verified_sets: int = Field(ge=0)
    db_verified_sets: int | None = Field(default=None, ge=0)
    complete_restore_sets: int | None = Field(default=None, ge=0)
    material_verified_sets: int | None = Field(default=None, ge=0)
    material_unverified_sets: int | None = Field(default=None, ge=0)
    restore_drill_verified_sets: int | None = Field(default=None, ge=0)
    restore_sets_target: int | None = Field(default=None, ge=0)
    latest_recoverable_at: str | None = None
    latest_recoverable_version: str | None = None
    rpo_age_seconds: int | None = Field(default=None, ge=0)
    rpo_exceeded: bool | None = None
    deployment_sets: int = Field(ge=0)
    pending_sets: int = Field(ge=0)
    failed_sets: int = Field(ge=0)
    invalid_sets: int = Field(ge=0)
    legacy_sets: int = Field(ge=0)
    legacy_bytes: int = Field(ge=0)
    managed_bytes: int = Field(ge=0)
    total_bytes: int = Field(ge=0)
    budget_bytes: int = Field(ge=0)
    keep: int = Field(ge=0)
    min_restore_sets: int = Field(ge=0)
    external: StorageExternalBackupsOut | None = None
    managed_dir: StorageManagedDirBackupsOut | None = None
    protected: list[StorageProtectedBackupOut] = Field(default_factory=list)
    protected_count: int | None = Field(default=None, ge=0)


class StorageCachePublishOut(BaseModel):
    ok: bool = False
    generation: int = Field(default=0, ge=0)
    last_attempt_at: str | None = None
    last_success_at: str | None = None
    last_error_code: str | None = None
    last_error_at: str | None = None
    failures: int = Field(default=0, ge=0)


class StorageCacheTelemetryOut(BaseModel):
    present: bool = False
    ready: bool = False
    mode: str | None = None
    owned_by_data_owner: bool = False
    reason: str = ""


class StorageCacheOut(BaseModel):
    bytes: int | None = Field(default=None, ge=0)
    budget_bytes: int = Field(ge=0)
    managed_by_app: bool
    mode: str = "unknown"
    action: str = "unknown"
    governance_available: bool = False
    generated_at: str | None = None
    stale: bool = True
    fresh: bool = False
    status_source: str = "none"
    status_publish: StorageCachePublishOut | None = None
    telemetry: StorageCacheTelemetryOut = Field(default_factory=StorageCacheTelemetryOut)
    high_watermark_bytes: int | None = Field(default=None, ge=0)
    low_watermark_bytes: int | None = Field(default=None, ge=0)
    active_leases: int | None = Field(default=None, ge=0)
    pinned_bytes: int | None = Field(default=None, ge=0)
    temp_bytes: int | None = Field(default=None, ge=0)
    chunks: int | None = Field(default=None, ge=0)
    ttl_seconds: int | None = Field(default=None, ge=0)
    expired_chunks: int | None = Field(default=None, ge=0)
    evictions: int | None = Field(default=None, ge=0)
    evictions_bytes: int | None = Field(default=None, ge=0)
    bypasses: int | None = Field(default=None, ge=0)
    bypass_reasons: dict[str, int] = Field(default_factory=dict)
    last_action: str | None = None
    last_action_at: str | None = None
    last_action_bytes: int | None = Field(default=None, ge=0)
    skip_reason: str = ""


class StorageLogsOut(BaseModel):
    container_bytes: int | None = Field(default=None, ge=0)
    app_bytes: int | None = Field(default=None, ge=0)
    total_bytes: int | None = Field(default=None, ge=0)
    driver: str | None = None
    max_size: str | None = None
    max_file: str | None = None
    compliant: bool | None = None

    @field_validator("max_file", mode="before")
    @classmethod
    def _max_file_as_text(cls, value: Any) -> Any:
        # 067 snapshots were written before the producer emitted text here; accept
        # those ints so an upgrade never turns a healthy snapshot into invalid.
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        return value


class StorageStagingOut(BaseModel):
    bytes: int = Field(ge=0)
    files: int = Field(ge=0)
    removable_bytes: int | None = Field(default=None, ge=0)
    removable_files: int | None = Field(default=None, ge=0)


class StorageAuditOut(BaseModel):
    bytes: int | None = Field(default=None, ge=0)


class StorageLedgerItemOut(BaseModel):
    id: str
    state: str = ""
    category: str = ""
    logical_bytes: int = Field(default=0, ge=0)
    allocated_bytes: int = Field(default=0, ge=0)
    files: int = Field(default=0, ge=0)
    complete: bool = True


class StorageLedgerGroupOut(BaseModel):
    logical_bytes: int = Field(default=0, ge=0)
    allocated_bytes: int = Field(default=0, ge=0)
    files: int = Field(default=0, ge=0)
    complete: bool = True
    items: list[StorageLedgerItemOut] = Field(default_factory=list)


class StorageLedgerCategoryOut(BaseModel):
    logical_bytes: int = Field(default=0, ge=0)
    allocated_bytes: int = Field(default=0, ge=0)
    files: int = Field(default=0, ge=0)
    items: int = Field(default=0, ge=0)
    complete: bool = True


class StorageLedgerOut(BaseModel):
    schema_version: str = Field(default="", alias="schema")
    generated_at: str | None = None
    budget_bytes: int = Field(default=0, ge=0)
    known_total_bytes: int = Field(default=0, ge=0)
    files_bytes: int | None = Field(default=None, ge=0)
    files_allocated_bytes: int | None = Field(default=None, ge=0)
    image_estimate_bytes: int = Field(default=0, ge=0)
    container_log_bytes: int = Field(default=0, ge=0)
    over_budget: bool = False
    managed_bytes: int = Field(default=0, ge=0)
    managed_allocated_bytes: int = Field(default=0, ge=0)
    protected_legacy_bytes: int = Field(default=0, ge=0)
    protected_legacy_allocated_bytes: int = Field(default=0, ge=0)
    unknown_bytes: int = Field(default=0, ge=0)
    unknown_allocated_bytes: int = Field(default=0, ge=0)
    business_bytes: int = Field(default=0, ge=0)
    persistent_bytes: int = Field(default=0, ge=0)
    rebuildable_bytes: int = Field(default=0, ge=0)
    complete: bool = True
    reclaimable_bytes: int | None = None
    categories: dict[str, StorageLedgerCategoryOut] = Field(default_factory=dict)
    groups: dict[str, StorageLedgerGroupOut] = Field(default_factory=dict)
    business_media: dict[str, Any] = Field(default_factory=dict)


class StorageInventoryClassOut(BaseModel):
    files: int = Field(default=0, ge=0)
    logical_bytes: int = Field(default=0, ge=0)
    allocated_bytes: int = Field(default=0, ge=0)


class StoragePendingItemOut(BaseModel):
    """One bounded, masked entry of the read-only pending-approval list."""

    id: str
    root: str = ""
    relative_path: str = ""
    type: str = ""
    classification: str = ""
    action: str = "none"
    reason: str = ""
    logical_bytes: int = Field(default=0, ge=0)
    allocated_bytes: int = Field(default=0, ge=0)
    age_days: int = Field(default=0, ge=0)
    mode: str = ""
    set: str | None = None
    version: str | None = None
    revision: str | None = None
    duplicate_of: str | None = None
    reclaim_estimate_bytes: int = Field(default=0, ge=0)
    reversible: bool = False


class StorageInventoryOut(BaseModel):
    complete: bool = True
    read_only: bool = True
    summary: dict[str, StorageInventoryClassOut] = Field(default_factory=dict)
    items: list[StoragePendingItemOut] = Field(default_factory=list)
    total_items: int = Field(default=0, ge=0)
    truncated: bool = False
    pending_bytes: int = Field(default=0, ge=0)
    unknown_bytes: int = Field(default=0, ge=0)
    safe_bytes: int = Field(default=0, ge=0)
    protected_bytes: int = Field(default=0, ge=0)
    pending_reclaim_estimate_bytes: int = Field(default=0, ge=0)
    pending_reclaim_estimate_complete: bool = True


class StorageManagedOut(BaseModel):
    total_bytes: int | None = Field(default=None, ge=0)
    known_total_bytes: int | None = Field(default=None, ge=0)
    known_total_allocated_bytes: int | None = Field(default=None, ge=0)
    budget_bytes: int | None = Field(default=None, ge=0)
    components: dict[str, Any] = Field(default_factory=dict)
    ledger: StorageLedgerOut | None = None
    images: StorageImagesOut
    backups: StorageBackupsOut
    cache: StorageCacheOut
    logs: StorageLogsOut
    staging: StorageStagingOut
    audit: StorageAuditOut


class StoragePersistentOut(BaseModel):
    database_bytes: int = Field(ge=0)
    wal_bytes: int = Field(ge=0)
    shm_bytes: int = Field(ge=0)
    total_bytes: int = Field(ge=0)
    secret_key_present: bool
    secret_key_mode: str | None
    media_measured: bool


class StoragePendingConfirmationOut(BaseModel):
    legacy_backup_sets: int = Field(ge=0)
    legacy_backup_bytes: int = Field(ge=0)
    reason: str
    inventory: StorageInventoryOut | None = None


class StorageLastRunOut(BaseModel):
    at: str
    action_id: str | None = None
    mode: str
    source: str | None = None
    applied: bool
    outcome: str | None = None
    status: str
    reclaimed_bytes: int = Field(ge=0)
    reclaimed_file_bytes: int | None = Field(default=None, ge=0)
    reclaimed_image_bytes_estimate: int | None = Field(default=None, ge=0)
    fs_free_delta_bytes: int | None = None
    removed_images: int = Field(ge=0)
    removed_backup_sets: int = Field(ge=0)
    created_backup_sets: int = Field(ge=0)
    removed_temp_files: int = Field(ge=0)
    error_count: int | None = Field(default=None, ge=0)


class StoragePolicySnapshotOut(BaseModel):
    """Host maintenance snapshot, whitelisted: no paths, IDs, digests or secrets."""

    schema_version: str = Field(alias="schema")
    policy_version: str
    generated_at: str
    status: Literal["normal", "warn", "blocked"]
    complete: bool
    partial_reasons: list[str]
    reasons: list[str]
    thresholds: StorageThresholdsOut
    filesystem: StorageFilesystemOut
    managed: StorageManagedOut
    persistent: StoragePersistentOut
    pending_confirmation: StoragePendingConfirmationOut
    last_run: StorageLastRunOut | None = None


class StoragePolicyOut(BaseModel):
    """GET /api/system/storage-policy — read-only view of the host snapshot."""

    state: Literal["normal", "warn", "blocked", "stale", "no_report", "permission", "invalid"]
    message: str
    generated_at: str | None = None
    age_seconds: int | None = Field(default=None, ge=0)
    stale_after_seconds: int = Field(ge=0)
    reasons: list[str]
    partial_reasons: list[str]
    snapshot: StoragePolicySnapshotOut | None = None


class BackupFileOut(BaseModel):
    name: str
    bytes: int
    at: str


class BackupListOut(BaseModel):
    folder: str
    enabled: bool
    interval: float
    keep: int
    total_bytes: int
    items: list[BackupFileOut]
    state: dict[str, Any]


class RouteDetailSourceOut(BaseModel):
    """A channel the rule reads; the detail page shows lag and readability per row."""

    id: int
    channel_id: int
    title: str
    username: str | None
    enabled: bool
    unreadable: bool
    block_reason: str | None
    lag: int
    last_synced_at: str | None


class RouteStrategiesOut(BaseModel):
    forward: int
    # "copy" is the JSON key the UI reads, but as a Python attribute it would shadow
    # BaseModel.copy, which pydantic warns about on every import.
    copy_count: int = Field(alias="copy")
    reupload: int


class RouteThreadsOut(BaseModel):
    pending: int
    sending: int


class RouteErrorOut(BaseModel):
    id: int
    status: str
    error: str | None
    received_at: str | None


class RouteDetailOut(BaseModel):
    """GET /api/routes/{route_id} — one rule page in a single request."""

    route: RouteOut
    sources: list[RouteDetailSourceOut]
    series: list[SeriesPointOut]
    strategies: RouteStrategiesOut
    recent: list[DeliveryOut]
    errors: list[RouteErrorOut]
    threads: RouteThreadsOut


class RoutePreviewItemOut(BaseModel):
    channel_id: int
    msg_id: int
    media: str
    caption: str
    caption_length: int
    width: int | None
    height: int | None
    size: int | None
    action: Literal["send", "filtered", "ad", "unknown"]
    reason: str
    score: float | None


class RoutePreviewCountsOut(BaseModel):
    send: int
    filtered: int
    ad: int
    unknown: int


class RoutePreviewOut(BaseModel):
    """GET /api/routes/{route_id}/preview — a dry run, nothing is queued."""

    route_id: int
    sampled: int
    threshold: float
    enabled: bool
    counts: RoutePreviewCountsOut
    items: list[RoutePreviewItemOut]
    estimated: bool


class ProxyTestOut(BaseModel):
    """POST /api/settings/proxy/test — the probe result shown in the settings card."""

    ok: bool
    latency_ms: int | None = None
    dc: int | None = None
    nearest_dc: int | None = None
    country: str | None = None
    code: str | None = None
    error: str | None = None


class ProxyUpdateOut(BaseModel):
    """PUT /api/settings/proxy — the saved config plus how many runtimes restarted."""

    proxy: ProxyPublicOut
    restarted: int


class TrafficSettingsOut(BaseModel):
    """PUT /api/traffic/settings — the stored record after the write.

    offset_cycle stays out: it is an internal key (a naive local cycle stamp)
    used to expire the calibration offset, never read by the UI. Publishing it
    would put a second time format back into the API.
    """

    ok: bool
    quota_gb: float
    quota_bytes: int
    quota_direction: str
    reset_day: int
    offset_bytes: int
    calibrated_at: str


class CalibrateOut(BaseModel):
    """POST /api/traffic/calibrate — measured bytes, the panel's number, the delta."""

    ok: bool
    measured: int
    target: int
    offset: int


class HostSampleOut(BaseModel):
    """POST /api/traffic/host — one accepted sampler reading."""

    ok: bool
    taken_at: str
    down: int
    up: int


class FolderSyncItemOut(BaseModel):
    """One folder in a sync summary; a broken folder reports error instead."""

    folder_id: int
    title: str
    channels: int = 0
    added: int = 0
    baselined: int = 0
    error: str | None = None


class FolderSyncOut(BaseModel):
    """POST /api/folders/sync — one summary per folder, failures included."""

    folders: list[FolderSyncItemOut]


class BulkSourceOut(BaseModel):
    """POST /api/sources/bulk — how many rows the account-scoped update touched."""

    updated: int


class HideUnreadableOut(BaseModel):
    """POST /api/sources/hide-unreadable — how many sources were switched off."""

    hidden: int


class DestinationAddOut(BaseModel):
    """POST /api/destinations — an existing channel added by id or link."""

    id: int
    title: str
    can_post: bool
    slowmode_seconds: int


class DestinationCreateOut(BaseModel):
    """POST /api/destinations/create — a channel created through the account."""

    id: int
    title: str
    channel_id: int
    can_post: bool


class DestinationSyncOut(BaseModel):
    """POST /api/destinations/sync — what the rescan changed in the destination table."""

    added: int
    updated: int
    lost: int
    total: int
    failed: int = 0


class TestMessageOut(BaseModel):
    """POST /api/destinations/{destination_id}/test — a real message was posted."""

    ok: bool
    message_id: int


class OkOut(BaseModel):
    """Endpoints that only report success (sync, delete, cancel)."""

    ok: bool


class BackfillStartOut(BaseModel):
    """POST /api/routes/{route_id}/backfill — the job id to poll, or why not."""

    job_id: int | None = None
    status: str | None = None
    error: str | None = None


class RetryOut(BaseModel):
    """POST /api/deliveries/retry — how many rows were put back in the queue."""

    retried: int


class DeliveryActionOut(BaseModel):
    """POST /api/deliveries/{id}/retry and /skip — the row after the change."""

    id: int
    status: str

class SetupOut(BaseModel):
    """POST /api/auth/setup — the first admin exists and is signed in."""

    ok: bool
    username: str


class LoginOut(BaseModel):
    """POST /api/auth/login — the session cookie is set; totp says a code was used."""

    ok: bool
    totp: bool


class MeOut(BaseModel):
    """GET /api/auth/me — who the cookie belongs to."""

    id: int
    username: str
    totp_enabled: bool


class TotpStatusOut(BaseModel):
    """GET /api/auth/totp — enforced, or a secret waiting to be confirmed."""

    enabled: bool
    pending: bool


class TotpSetupOut(BaseModel):
    """POST /api/auth/totp/setup — the secret and the one-time recovery codes."""

    secret: str
    otpauth_url: str
    recovery_codes: list[str]


class TotpToggleOut(BaseModel):
    """POST /api/auth/totp/enable and /disable — the switch after the change."""

    ok: bool
    enabled: bool


class AccountBriefOut(BaseModel):
    """The four fields a finished login hands back.

    Never the session string: the account row is stored, and the browser only needs
    enough to show "signed in as ..." before the account list is refetched.
    """

    id: int
    phone: str
    display_name: str
    username: str | None = None


class LoginStartOut(BaseModel):
    """POST /api/accounts/login/start — a code is on its way.

    next_send_at is when Telegram will accept a resend; it is UTC with a Z.
    """

    status: str
    phone: str
    code_type: str
    email_pattern: str | None = None
    next_send_at: str | None = None
    length: int | None = None


class LoginStepOut(BaseModel):
    """POST /api/accounts/login/verify-code and /verify-password.

    Either status="password_required" with the Telegram hint, or status="authorized"
    with the account that was just stored.
    """

    status: str
    hint: str | None = None
    account: AccountBriefOut | None = None


class QrLoginOut(BaseModel):
    """POST/GET /api/accounts/login/qr — the tg:// URL to render as a QR code.

    account stays None until the scan is confirmed; the response model also filters
    out the raw session payload the login manager keeps internally.
    """

    login_id: str
    status: str
    url: str
    expires_at: str
    hint: str | None = None
    code: str = ""
    message: str = ""
    account: AccountBriefOut | None = None


class AccountPauseOut(BaseModel):
    """POST /api/accounts/{account_id}/pause and /resume."""

    ok: bool
    paused: bool


class SensitiveContentOut(BaseModel):
    """POST /api/accounts/{account_id}/sensitive-content — cleared counts the re-probes."""

    ok: bool
    sensitive_enabled: bool
    cleared: int


class DestinationAuditOut(BaseModel):
    """POST /api/destinations/{destination_id}/audit — ledger vs channel.

    missing and foreign are truncated to the ids the UI shows; the *_count fields
    carry the real totals.
    """

    at: str
    scanned: int
    oldest: int
    newest: int
    baseline: int
    missing: list[int]
    missing_count: int
    foreign: list[int]
    foreign_count: int
    busy: bool


class DestinationCandidateOut(BaseModel):
    """GET /api/destinations/candidates — channels the account can post to."""

    channel_id: int
    title: str
    username: str | None = None
    broadcast: bool
    megagroup: bool
    participants: int | None = None


class RawFolderOut(BaseModel):
    """One DialogFilter as Telegram returns it, plus the getDialogs probe."""

    type: str
    id: int | None = None
    title: str
    peers: int
    get_dialogs: str | None = None


class RawFolderProbeOut(BaseModel):
    """One raw folder id asked for directly, and what GetDialogs said."""

    folder_id: int
    ok: bool
    count: int | None = None
    error: str | None = None


class RawFoldersOut(BaseModel):
    """GET /api/folders/raw — diagnostics only, no database rows involved."""

    filters: list[RawFolderOut]
    probes: list[RawFolderProbeOut]


class RoutePurgeOut(BaseModel):
    """POST /api/routes/{route_id}/queue/purge — frozen rows that went away."""

    ok: bool
    removed: int


class DeliveryReasonOut(BaseModel):
    """One error code and how often it hit, for GET /api/deliveries/reasons."""

    code: str
    status: str
    count: int
    sample: str | None = None
    latest_at: str | None = None
    routes: int


class DeliveryReasonsOut(BaseModel):
    """GET /api/deliveries/reasons — the week's failures grouped by reason."""

    days: int
    total: int
    items: list[DeliveryReasonOut]


class LogRecordOut(BaseModel):
    """One line of GET /api/logs, straight from the in-process ring buffer."""

    id: int
    ts: str
    level: str
    scope: str
    message: str


class RssDeleteOut(BaseModel):
    """DELETE /api/rss/feeds/{feed_id} — the rows and stored files that went with it."""

    ok: bool
    items: int
    media: int


class RssSeedOut(BaseModel):
    """POST /api/rss/feeds/{feed_id}/seed — what the history walk added."""

    added: int
    channels: int
    items: int


class RssRepairOut(BaseModel):
    """POST /api/rss/feeds/{feed_id}/repair — items rewritten, items emptied out."""

    items: int
    changed: int
    dropped: int


class BackupCreateOut(BaseModel):
    """POST /api/system/backups — the copy just written and what rotation removed."""

    file: BackupFileOut
    removed: list[str]
    total_bytes: int


class BackupDeleteOut(BaseModel):
    """DELETE /api/system/backups/{name} — the file that is no longer on disk."""

    removed: str



class RuntimeQbOut(BaseModel):
    """Aggregate qBittorrent state; every field is nullable when missing."""

    count: int | None = None
    active_content: int | None = None
    stalled: int | None = None
    active_meta: int | None = None
    waiting: int | None = None
    other: int | None = None
    zero_progress: int | None = None
    progress_unknown: int | None = None
    availability_zero: int | None = None
    availability_unknown: int | None = None
    downloaded_bytes: int | None = None
    delta_downloaded_bytes: int | None = None
    speed_bytes: int | None = None
    speed_coverage: float | None = None
    speed_elapsed_seconds: int | None = None
    total_size_bytes: int | None = None


class RuntimeGuardOut(BaseModel):
    free_bytes: int | None = None
    room_bytes: int | None = None
    reserve_bytes: int | None = None
    staged_bytes: int | None = None
    active: int | None = None
    waiting: int | None = None
    blocked: int | None = None
    torrents: int | None = None


class RuntimeBudgetOut(BaseModel):
    enabled: bool | None = None
    max_day: int | None = None
    used_count: int | None = None
    max_bytes: int | None = None
    used_bytes: int | None = None
    pending_bytes: int | None = None
    remaining_bytes: int | None = None
    blocked: bool | None = None
    reason: str | None = None


class RuntimeSourceOut(BaseModel):
    status: Literal["fresh", "stale", "unavailable", "invalid", "partial"]
    as_of: int | None = None
    age_seconds: int | None = None
    reason: str | None = None


class RuntimeQueueItemOut(BaseModel):
    id: str
    state: str | None = None
    phase: str | None = None
    wait_reason: str | None = None
    progress: float | None = None
    left_bytes: int | None = None
    downloaded_bytes: int | None = None
    speed_bytes: int | None = None
    seeds: int | None = None
    availability: float | None = None
    probe_active_seconds: int | None = None
    added_at: int | None = None


class RuntimeQueueOut(BaseModel):
    total: int | None = None
    shown: int | None = None
    items: list[RuntimeQueueItemOut] | None = None


class RuntimePipelineOut(BaseModel):
    jobs_24h: int | None = None
    sent_24h: int | None = None
    failed_24h: int | None = None


class RuntimeLedgerOut(BaseModel):
    handoff_committed_24h: int | None = None
    coverage_start: int | None = None


class RuntimeReviewItemOut(BaseModel):
    id: str
    category: str | None = None
    files: int | None = None
    logical_bytes: int | None = None
    wait_seconds: int | None = None
    identity_verified: bool | None = None
    task_id: int | None = None
    task_type: str | None = None
    task_status: str | None = None
    task_finished_at: int | None = None
    task_root_id: int | None = None
    task_chain_state: str | None = None
    task_evidence: str | None = None
    recovery_available: bool | None = None
    recovery_condition: str | None = None
    extra_write_bytes: int | None = None
    source_retained: bool | None = None
    cleanup_confirmed: bool | None = None
    receipt_stage: str | None = None


class RuntimeReviewOut(BaseModel):
    status: Literal["fresh", "partial", "unavailable"]
    as_of: int | None = None
    count: int | None = None
    shown: int | None = None
    media_files: int | None = None
    logical_bytes: int | None = None
    logical_bytes_complete: bool | None = None
    complete: bool | None = None
    exclusive_bytes: int | None = None
    physical_status: str | None = None
    categories: dict[str, int] | None = None
    oldest_wait_seconds: int | None = None
    items: list[RuntimeReviewItemOut] | None = None


class RuntimeCapacityOut(BaseModel):
    """Guard's own last admission decision; absent when the sample is untrusted."""

    as_of: int | None = None
    free_bytes: int | None = None
    room_bytes: int | None = None
    reserve_bytes: int | None = None
    staged_bytes: int | None = None
    slots: int | None = None
    active: int | None = None
    candidate_count: int | None = None
    capacity_fit_count: int | None = None
    startable_count: int | None = None
    smallest_left_bytes: int | None = None
    gap_bytes: int | None = None
    blocked_reasons: dict[str, int] | None = None


class RuntimeSummaryDataOut(BaseModel):
    qb: RuntimeQbOut | None = None
    guard: RuntimeGuardOut | None = None
    budget: RuntimeBudgetOut | None = None
    pipeline: RuntimePipelineOut | None = None
    event_ledger: RuntimeLedgerOut | None = None
    sources: dict[str, RuntimeSourceOut] | None = None
    queue: RuntimeQueueOut | None = None
    review: RuntimeReviewOut | None = None
    capacity: RuntimeCapacityOut | None = None


class RuntimeSummaryOut(BaseModel):
    """GET /api/runtime-summary; stale/unknown never masquerades as zero."""

    status: Literal["fresh", "stale", "unavailable", "invalid"]
    generated_at: str | None = None
    age_seconds: int | None = None
    message: str | None = None
    data: RuntimeSummaryDataOut | None = None
