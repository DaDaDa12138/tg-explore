import type { components } from "./types.gen";

/**
 * Types generated from the backend's OpenAPI schema (`pnpm gen:api`).
 *
 * Only the endpoints that declare a `response_model` appear here; everything
 * else in this file is still hand-written. When a field moves, the backend test
 * `test_openapi_snapshot.py` fails first, then `pnpm gen:api` + `tsc` point at
 * every call site that has to change.
 */
export type ApiSchemas = components["schemas"];

export interface AuthState {
  needs_setup: boolean;
  authenticated: boolean;
  public_api: boolean;
  api_id: number;
  app_name: string;
}

export interface TotpStatus {
  enabled: boolean;
  pending: boolean;
}

export interface TotpSetup {
  secret: string;
  otpauth_url: string;
  recovery_codes: string[];
}

export type Account = components["schemas"]["AccountOut"];

export type FolderInfo = components["schemas"]["FolderOut"];

export type Source = components["schemas"]["SourceOut"];

/** `audit` is a free-form JSON column on the wire; the UI narrows it to DestinationAudit. */
export type Destination = Omit<components["schemas"]["DestinationOut"], "audit"> & {
  audit: DestinationAudit | null;
};

export type DestinationAudit = components["schemas"]["DestinationAuditOut"];

export type Candidate = components["schemas"]["DestinationCandidateOut"];

export type MediaKind = "photo" | "video" | "audio" | "voice" | "gif" | "document" | "text" | "link";

export interface RouteFilter {
  keywords?: string[];
  blocked_keywords?: string[];
  min_length?: number | null;
  max_length?: number | null;
  min_bytes?: number | null;
  max_bytes?: number | null;
  media_types?: MediaKind[];
  require_media?: boolean;
  since?: string | null;
  until?: string | null;
  regex?: string | null;
  /** false turns the built-in advert filter off for this route only. */
  block_ads?: boolean;
  /** Ad score at which a post is skipped (3..8); lower is stricter. */
  ad_score?: number | null;
  /** Ad rule short names switched off for this route (tool, paid, game...). */
  ad_off?: string[] | null;
  /** Hosts treated as ordinary even when a domain rule fires. */
  ad_allow_domains?: string[] | null;
  /** Short side (min of width and height) a video must reach, in pixels. */
  min_video_short_side?: number | null;
  /** Bytes a video must reach; smaller ones are skipped with their caption. */
  min_video_bytes?: number | null;
  /** Bytes above which a video is skipped; the only knob that lowers a mirroring bill. */
  max_video_bytes?: number | null;
  /** Bytes a single post may mirror (comments included) before the rest is dropped. */
  max_thread_bytes?: number | null;
}

export interface RouteTransform {
  prefix?: string;
  suffix?: string;
  silent?: boolean;
}

export type RouteStats = components["schemas"]["RouteStatsOut"];

export type TrafficDirection = "up" | "down" | "total";

/**
 * The wire format says `direction` and `key` are plain strings; the UI narrows
 * them to the values the backend actually emits so switches stay exhaustive.
 */
export type DiskCategoryKey = "database" | "backups" | "thumbs" | "media" | "rss" | "logs" | "other";

export type DiskCategory = Omit<components["schemas"]["DiskCategoryOut"], "key"> & {
  key: DiskCategoryKey;
};

export type TrafficQuota = Omit<components["schemas"]["TrafficQuotaOut"], "direction"> & {
  direction: TrafficDirection;
};

export type TrafficDisk = Omit<components["schemas"]["TrafficDiskOut"], "project"> & {
  project: Omit<components["schemas"]["DiskProjectOut"], "categories"> & { categories: DiskCategory[] };
};

export type TrafficRow = components["schemas"]["TrafficRowOut"];

export type TrafficOverview = Omit<components["schemas"]["TrafficOverviewOut"], "quota" | "disk"> & {
  quota: TrafficQuota;
  disk: TrafficDisk;
};

/**
 * The generated route row, narrowed where the wire format is looser than the UI:
 * `filter_json`/`transform_json` are free-form dicts in Python but have a known
 * shape in the rule form. Everything else stays generated.
 */
export type Route = Omit<components["schemas"]["RouteOut"], "filter_json" | "transform_json"> & {
  filter_json: RouteFilter | null;
  transform_json: RouteTransform | null;
};

/** One channel a subscription covers. */
export type RssChannel = components["schemas"]["RssChannelOut"];

/** A channel in the picker: the same row plus the subscriptions already covering it. */
export type RssPickableChannel = components["schemas"]["RssPickableChannelOut"];

/**
 * A subscription is a set of channels, not a rule: it keeps working when the
 * forwarding rules are paused, deleted, or were never created.
 */
/** One entry of a subscription, as the reader will receive it. */
export type RssPreviewItem = components["schemas"]["RssPreviewItemOut"];

export type RssPreview = components["schemas"]["RssPreviewOut"];

/**
 * A subscription. The list endpoint sends RssFeedOut; the detail endpoint adds
 * `channels`, so that key stays optional here.
 */
export type RssSubscription = components["schemas"]["RssFeedOut"] & { channels?: RssChannel[] };

/**
 * Files kept for every feed, not just this one: the store is content addressed, so a
 * picture that appears in two feeds is stored once.
 */
export type FeedStorage = components["schemas"]["FeedStorageOut"];

export type Delivery = components["schemas"]["DeliveryOut"];

export type RouteSourceHealth = components["schemas"]["RouteDetailSourceOut"];

export type RouteDetail = Omit<components["schemas"]["RouteDetailOut"], "route"> & { route: Route };

/** "unknown" means the album could not be read, so the post could not be judged. */
export type RoutePreviewItem = components["schemas"]["RoutePreviewItemOut"];

export type RoutePreview = components["schemas"]["RoutePreviewOut"];

export type DeliveryPage = components["schemas"]["DeliveryPageOut"];

export type SeriesPoint = components["schemas"]["SeriesPointOut"];

export type Stats = components["schemas"]["StatsOut"];

export type RuntimeSummary = components["schemas"]["RuntimeSummaryOut"];

export type LoginStartResult = components["schemas"]["LoginStartOut"];

export type LoginStatus = "code_sent" | "password_required" | "authorized";

export type LoginResult = Omit<components["schemas"]["LoginStepOut"], "status"> & {
  status: LoginStatus;
};

export type ProxyMode = "none" | "socks5" | "http" | "mtproxy";

export type ProxyPublic = Omit<components["schemas"]["ProxyPublicOut"], "mode"> & { mode: ProxyMode };

export type ProxyPayload = Omit<components["schemas"]["ProxyPayload"], "mode"> & { mode: ProxyMode };

export type ProxyTestResult = components["schemas"]["ProxyTestOut"];

/** Write results the UI reads field by field; generated from the response models. */
export type TrafficSettingsResult = components["schemas"]["TrafficSettingsOut"];
export type CalibrateResult = components["schemas"]["CalibrateOut"];
export type ProxyUpdateResult = components["schemas"]["ProxyUpdateOut"];
export type FolderSyncResult = components["schemas"]["FolderSyncOut"];
export type BulkSourceResult = components["schemas"]["BulkSourceOut"];
export type HideUnreadableResult = components["schemas"]["HideUnreadableOut"];
export type DestinationSyncResult = components["schemas"]["DestinationSyncOut"];
export type DestinationCreateResult = components["schemas"]["DestinationCreateOut"];
export type RetryResult = components["schemas"]["RetryOut"];
export type BackfillStartResult = components["schemas"]["BackfillStartOut"];
export type BackfillCancelResult = components["schemas"]["BackfillCancelOut"];
export type SensitiveContentResult = components["schemas"]["SensitiveContentOut"];
export type RoutePurgeResult = components["schemas"]["RoutePurgeOut"];
export type TestMessageResult = components["schemas"]["TestMessageOut"];
export type RssDeleteResult = components["schemas"]["RssDeleteOut"];
export type RssSeedResult = components["schemas"]["RssSeedOut"];
export type RssRepairResult = components["schemas"]["RssRepairOut"];
export type BackupCreateResult = components["schemas"]["BackupCreateOut"];
export type BackupDeleteResult = components["schemas"]["BackupDeleteOut"];
export type RssFeedDetailResult = components["schemas"]["RssFeedDetailOut"];

/** Read-only payloads that used to be hand-written; now generated. */
export type DeliveryReason = components["schemas"]["DeliveryReasonOut"];
export type DeliveryReasons = components["schemas"]["DeliveryReasonsOut"];
export type LogRecord = components["schemas"]["LogRecordOut"];

export type SettingsSummary = Omit<components["schemas"]["SettingsSummaryOut"], "proxy"> & {
  proxy: ProxyPublic;
};

export type QrStatus = "waiting" | "password_required" | "authorized" | "expired" | "error";

/** The QR payload never carries the session string; the model strips it. */
export type QrSession = Omit<components["schemas"]["QrLoginOut"], "status"> & { status: QrStatus };

export interface DebugMessage {
  id: number;
  date?: string | null;
  text?: string | null;
  grouped_id?: number | null;
  media_type?: string | null;
  noforwards?: boolean;
  photo?: Record<string, unknown> | null;
  document?: Record<string, unknown> | null;
  entity_detail?: { type: string; offset: number; length: number; url?: string | null; text?: string }[];
}

export interface CompareResult {
  src_size: number;
  dst_size: number;
  size_matches: boolean;
  windows: { offset: number; src: string; dst: string }[];
  identical: boolean;
}
/** Written by the periodic cleanup task; empty until it has run once. */
export interface MaintenanceState {
  last_run?: string | null;
  removed?: Record<string, number>;
}

export type SystemInfo = Omit<components["schemas"]["SystemInfoOut"], "maintenance" | "backups"> & {
  maintenance: MaintenanceState;
  backups: BackupState;
};

export type BackupFile = components["schemas"]["BackupFileOut"];

export interface BackupState {
  last_run: string | null;
  last_file: string | null;
  last_bytes?: number;
  last_error: string | null;
  removed?: string[];
  total_bytes?: number;
}

export type BackupList = Omit<components["schemas"]["BackupListOut"], "state"> & { state: BackupState };

export type StoragePolicy = components["schemas"]["StoragePolicyOut"];

export type SourceIssuePage = components["schemas"]["SourceIssuePageOut"];
export type SourceIssueRow = components["schemas"]["SourceIssueRowOut"];
export type SourceIssueSummary = components["schemas"]["SourceIssueSummaryOut"];
export type SourceIssueRule = components["schemas"]["SourceIssueRuleOut"];
export type SourceIssueFolder = components["schemas"]["SourceIssueFolderOut"];
export type SourceIssueCategory = "active" | "unreadable" | "read_error" | "disabled" | "all";

/** Server-paged source management views (all / unassigned / one Telegram folder). */
export type SourceListPage = components["schemas"]["SourceListPageOut"];
export type SourceListRow = components["schemas"]["SourceListRowOut"];
export type SourceListSummary = components["schemas"]["SourceListSummaryOut"];
export type SourceListFolder = components["schemas"]["SourceListFolderOut"];
export type SourceListRule = components["schemas"]["SourceListRuleOut"];
export type SourceDetail = components["schemas"]["SourceDetailOut"];
export type SourceConfiguredRule = components["schemas"]["SourceConfiguredRuleOut"];
export type SourceDeliveryCounts = components["schemas"]["SourceDeliveryCountsOut"];
export type SourceIssueReason =
  | "unreadable"
  | "rate_limit"
  | "slow_mode"
  | "channel_unavailable"
  | "permission"
  | "session"
  | "network"
  | "filtered"
  | "protected"
  | "catchup_failed";

export type BackfillJobStatus = "running" | "finished" | "failed" | "cancelled";

export type BackfillJob = Omit<components["schemas"]["BackfillJobOut"], "status"> & {
  status: BackfillJobStatus;
};

/** A host folder the backend may read; `id` is stable across restarts. */
export interface LibraryRoot {
  id: string;
  name: string;
  path: string;
  exists: boolean;
}

export interface LibraryEntryRow {
  name: string;
  path: string;
  is_dir: boolean;
  size: number;
  mtime_ns: number;
  media_kind: string;
  media: boolean;
}

export interface LibraryBrowse {
  path: string;
  parent: string;
  total: number;
  offset: number;
  limit: number;
  entries: LibraryEntryRow[];
}

export interface LibraryRow {
  id: number;
  name: string;
  account_id: number;
  destination_id: number | null;
  channel_id: number;
  channel_title: string;
  root: string;
  writable: boolean;
  watch_dir: string;
  watch_enabled: boolean;
  part_bytes: number;
  verify_mode: "size" | "sample" | "full";
  enabled: boolean;
  dav_enabled: boolean;
  dav_token_hint: string | null;
  dav_folder: string;
  created_at: string | null;
  updated_at: string | null;
  last_upload_at: string | null;
  files: number;
  failed: number;
  bytes: number;
}

export interface LibraryWatchSource {
  id: number;
  library_id: number;
  path: string;
  root_id: string;
  subpath: string;
  label: string;
  target_prefix: string;
  include_mode: "video" | "media" | "all";
  recursive: boolean;
  delete_after_upload: boolean;
  completion_mode: "settle" | "marker" | "atomic";
  settle_seconds: number;
  enabled: boolean;
  last_scan_at: string | null;
  last_error: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface LibraryJob {
  id: number;
  library_id: number;
  kind: "upload" | "reindex" | "verify" | "cleanup" | "import";
  root: string;
  paths: string[];
  status: "queued" | "scanning" | "running" | "paused" | "cancelled" | "done" | "failed";
  total: number;
  done: number;
  skipped: number;
  failed: number;
  bytes_total: number;
  bytes_done: number;
  error: string | null;
  started_at: string | null;
  finished_at: string | null;
  next_run_at: string | null;
  manifest_message_id: number | null;
  manifest_state: string;
  manifest_state_effective: string;
  manifest_attempts: number;
  source_id: number | null;
  watch_source_id: number | null;
  origin?: LibraryJobOrigin | null;
  cleanup: LibraryJobCleanup;
  created_at: string | null;
}

export interface LibraryJobCleanup {
  total: number;
  deleted: number;
  waiting_verification: number;
  waiting_cleanup: number;
  unknown: number;
  no_source: number;
  retained: number;
  policy_unknown: number;
  failed: number;
  state: string;
}

export interface LibraryArchiveSource {
  id: number;
  label: string;
  category: "fail" | "finish" | "other";
  enabled: boolean;
  completion_mode: string;
  delete_after_upload: boolean;
  pending_files: number | null;
  pending_bytes: number | null;
  pending_unknown: boolean;
  pending_state: string;
  pending_entries?: number;
  pending_truncated?: boolean;
  pending_reason?: string | null;
  pending_as_of?: string | null;
  pending_cache_age_seconds?: number | null;
  pending_complete?: boolean;
  queued_files?: number;
  queued_bytes?: number;
  last_scan_at: string | null;
  last_error: string | null;
}

export interface LibraryArchiveJob {
  id: number;
  library_id: number;
  status: string;
  kind: string;
  total: number;
  done: number;
  failed: number;
  bytes_total: number;
  bytes_done: number;
  manifest_state: string;
  manifest_state_effective: string;
  manifest_message_id: number | null;
  cleanup: LibraryJobCleanup;
  source_id: number | null;
  watch_source_id: number | null;
  created_at: string | null;
  finished_at: string | null;
}

export interface LibraryArchiveItem {
  job: LibraryArchiveJob;
  source_id: number;
  source_label: string | null;
  source_category: "fail" | "finish" | "other" | "unknown";
  source_exists: boolean;
  archive_state: string;
  state_reason: string | null;
}

export interface LibraryArchiveReceipts {
  library_id: number;
  generated_at: string;
  items: LibraryArchiveItem[];
  total: number;
  shown: number;
  truncated: boolean;
  sources: LibraryArchiveSource[];
  pending_files: number | null;
  pending_bytes: number | null;
  pending_unknown: boolean;
  pending_state: string;
  window_hours: number;
  source_filter: number | null;
  category_filter: string | null;
  has_more?: boolean;
  next_anchor_id?: number | null;
  query_complete?: boolean;
  pending_scan?: LibraryArchivePendingScan;
}

export interface LibraryArchivePendingScan {
  state: string;
  entries_seen: number;
  entry_budget: number;
  source_limit: number;
  sources_scanned: number;
  sources_skipped: number;
  cache_hits: number;
  max_cache_age_seconds: number | null;
  time_budget_ms: number;
  truncated: boolean;
}

export interface LibraryLifecycleStage {
  key: string;
  state: "confirmed" | "unknown" | "ambiguous" | "not_applicable" | "stale" | "failed" | "processing";
  at: string | null;
  evidence: string;
  detail: string | null;
}

export interface LibraryJobLifecycle {
  job_id: number;
  generated_at: string;
  snapshot_at: string | null;
  snapshot_state: "fresh" | "stale" | "missing" | "invalid" | "not_applicable";
  origin: "qb-handoff" | "amane-bundle" | "partial" | "ambiguous" | "none" | "unknown";
  hash_short: string | null;
  stages: LibraryLifecycleStage[];
  notes: string[];
}

export interface LibraryJobOrigin {
  kind: "qb-handoff" | "amane-bundle" | "ambiguous" | string;
  torrent_hash_short?: string | null;
  torrent_name?: string | null;
  torrent_size?: number | null;
  added_on?: number | null;
  completed_at?: number | null;
  handoff_at?: number | null;
  covered_files?: number | null;
  total_files?: number | null;
  amane_task_id?: number | null;
  amane_source_task_id?: number | null;
  amane_library_id?: number | null;
  amane_task_finished_at?: number | null;
  count?: number | null;
}

export interface LibraryFileRow {
  id: number;
  library_id: number;
  job_id: number | null;
  rel_path: string;
  name: string;
  ext: string;
  media_kind: string;
  size: number;
  status: string;
  error_category: string | null;
  checksum_available: boolean;
  attempts: number;
  part_count: number;
  mime: string | null;
  verified_at: string | null;
  uploaded_at: string | null;
  verify_mode?: string;
  created_at: string | null;
  storage?: LibraryFileStorage;
}

export interface LibraryFileCheck {
  id: number;
  mode: string;
  result: string;
  job_id: number | null;
  job_status: string | null;
  job_done: number | null;
  job_failed: number | null;
  job_next_run_at: string | null;
  error_category: string | null;
  error_message: string | null;
  bytes_checked: number;
  identity_state?: string | null;
  hash_source?: string | null;
  observed_document_count?: number;
  created_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  stale: boolean;
}

export interface LibraryFileStorage {
  parts_expected: number;
  parts_stored: number;
  parts_verified: number;
  parts_rows: number;
  covered_bytes: number;
  coverage: "complete" | "partial" | "none";
  message_count: number;
  remote_state: "verified" | "partial" | "checking" | "checked_failed" | "unchecked";
  content_state: "size_match" | "sample_match" | "full_match" | "partial" | "unknown";
  verified_at: string | null;
  verify_mode: string;
  source_available: boolean;
  source_changed?: boolean;
  trusted_hash_available: boolean;
  hash_provenance?: string;
  identity_state: "confirmed" | "legacy_unknown" | "mismatch" | string;
  hash_source: string | null;
  available_verify_modes: string[];
  manifest_state: string;
  manifest: {
    state: string;
    generation: number | null;
    uuid: string | null;
    size: number | null;
    created_at: string | null;
    message_id: number | null;
    document_id: number | null;
  } | null;
  current_version_uuid?: string | null;
  versions?: Array<{
    version_uuid: string;
    state: string;
    size: number;
    sha256: string | null;
    hash_provenance: string;
    part_count: number;
    published_at: string | null;
    created_at: string | null;
  }>;
  source_cleanup_state: string;
  cleanup?: {
    state: string;
    reason: string | null;
    checked_at: string | null;
    receipt: Record<string, unknown> | null;
  };
  source_deleted_at: string | null;
  superseded_parts_count: number;
  superseded_at: string | null;
  verify_job_id: number | null;
  verify_job_status: string | null;
  verify_job_done: number | null;
  verify_job_failed: number | null;
  verify_job_created_at: string | null;
  verify_job_finished_at: string | null;
  verify_job_next_run_at: string | null;
  latest_check: LibraryFileCheck | null;
  latest_success: LibraryFileCheck | null;
  latest_metadata_success: LibraryFileCheck | null;
  latest_content_success: LibraryFileCheck | null;
  current_content_success: LibraryFileCheck | null;
}

export interface LibraryDav {
  username: string;
  url: string;
  hint: string;
  enabled: boolean;
  write_enabled: boolean;
}

export interface LibraryStats {
  files: Record<string, number>;
  bytes: number;
  last_job: LibraryJob | null;
  cache: { hits?: number; misses?: number; evictions?: number; bypasses?: number; bytes?: number };
}
