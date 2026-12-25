import { expect, test, type Page, type Route } from "@playwright/test";

const TOTAL_JOBS = 137;
const LIBRARY = {
  id: 1,
  name: "测试媒体库",
  account_id: 1,
  destination_id: 10,
  channel_id: 9001,
  channel_title: "测试频道",
  root: "/fixture/library",
  writable: true,
  watch_dir: "/fixture/watch",
  watch_enabled: true,
  part_bytes: 1_900_000_000,
  verify_mode: "sample",
  enabled: true,
  dav_enabled: false,
  dav_token_hint: null,
  dav_folder: "fixture-library",
  created_at: "2026-12-01T00:00:00Z",
  updated_at: "2026-12-14T00:00:00Z",
  last_upload_at: "2026-01-02T03:04:05Z",
  files: 42,
  failed: 0,
  bytes: 1048576,
};

const ACCOUNT = {
  id: 1,
  display_name: "合成账号",
  phone: "+10000000001",
  connected: true,
  flood_until: null,
};

type MockState = {
  authenticated: boolean;
  jobsRequests: URLSearchParams[];
  verifyRequests: URLSearchParams[];
  deliveryRequests: URLSearchParams[];
  deliveryListRequests: URLSearchParams[];
  failed24h: number;
  accountStatus: string;
  accountHealthMode: boolean;
  runtimeMode: "fresh" | "blocked" | "stale" | "invalid" | "unavailable" | "error";
  reviewMode: "fresh" | "zero" | "partial";
  diagnosticsMode:
    | "empty"
    | "data"
    | "overflowP95"
    | "overflowBoth"
    | "boundary60000"
    | "lossDropped"
    | "error"
    | "mismatch";
  diagnosticsRequests: URLSearchParams[];
  inventoryMode: "data" | "empty" | "error" | "stale";
  inventoryRequests: URLSearchParams[];
  entry3Storage: Record<string, unknown> | null;
  sourceIssueMode: "off" | "data" | "empty" | "paged" | "sameName" | "forbidden" | "notfound" | "invalid";
  sourceIssueRequests: URLSearchParams[];
  sourceListRequests: URLSearchParams[];
  sourceDetailRequests: URLSearchParams[];
  storageMode:
    | "normal"
    | "warn"
    | "blocked"
    | "stale"
    | "no_report"
    | "permission"
    | "invalid"
    | "partial"
    | "unknown"
    | "failed"
    | "protected"
    | "telemetry";
};
const state: MockState = {
  authenticated: true,
  jobsRequests: [],
  verifyRequests: [],
  deliveryRequests: [],
  deliveryListRequests: [],
  failed24h: 0,
  accountStatus: "online",
  accountHealthMode: false,
  runtimeMode: "fresh",
  reviewMode: "fresh",
  diagnosticsMode: "empty",
  diagnosticsRequests: [],
  inventoryMode: "data",
  inventoryRequests: [],
  entry3Storage: null,
  sourceIssueMode: "off",
  sourceIssueRequests: [],
  sourceListRequests: [],
  sourceDetailRequests: [],
  storageMode: "normal",
};

function runtimePayload(mode: MockState["runtimeMode"]) {
  if (mode === "unavailable" || mode === "invalid") {
    return {
      status: mode,
      generated_at: null,
      age_seconds: null,
      message: mode === "invalid" ? "运行摘要版本不兼容" : "尚未生成下载运行快照",
      data: null,
    };
  }
  const now = Math.floor(Date.now() / 1000);
  const blocked = mode === "blocked";
  const stale = mode === "stale";
  const reviewMode = state.reviewMode;
  const reviewPartial = reviewMode === "partial";
  const sources = {
    qb: { status: "fresh", as_of: now, age_seconds: 0, reason: null },
    guard: { status: stale ? "stale" : "fresh", as_of: stale ? now - 1200 : now, age_seconds: stale ? 1200 : 0, reason: stale ? "stale" : null },
    reaper: { status: "fresh", as_of: now, age_seconds: 0, reason: null },
    env: { status: "fresh", as_of: now, age_seconds: 0, reason: null },
    pipeline: { status: "fresh", as_of: now, age_seconds: 0, reason: null },
    events: { status: "fresh", as_of: now, age_seconds: 0, reason: null },
    budget: { status: "fresh", as_of: now, age_seconds: 0, reason: null },
    review: {
      status: reviewPartial ? "partial" : "fresh",
      as_of: now,
      age_seconds: 0,
      reason: reviewPartial ? "truncated" : null,
    },
  };
  const review =
    reviewMode === "zero"
      ? {
          status: "fresh",
          as_of: now,
          count: 0,
          shown: 0,
          media_files: 0,
          logical_bytes: 0,
          logical_bytes_complete: true,
          complete: true,
          exclusive_bytes: null,
          physical_status: "unknown",
          categories: { metadata_missing: 0, failed_other: 0, unknown: 0 },
          oldest_wait_seconds: 0,
          items: [],
        }
      : {
          status: reviewPartial ? "partial" : "fresh",
          as_of: now,
          count: 5,
          shown: 3,
          media_files: 5,
          logical_bytes: 17856098202,
          logical_bytes_complete: !reviewPartial,
          complete: !reviewPartial,
          exclusive_bytes: null,
          physical_status: "unknown",
          categories: reviewPartial
            ? null
            : { metadata_missing: 2, organize_failed: 0, processing: 0, failed_other: 1, unknown: 2 },
          oldest_wait_seconds: 172800,
          items: [
            {
              id: "r0a1b2c3d4e5f",
              category: "metadata_missing",
              files: 1,
              logical_bytes: 3410953761,
              wait_seconds: 172800,
              identity_verified: false,
              task_id: 48500,
              task_type: "SCRAPE",
              task_status: "FAILED",
              task_finished_at: now - 172800,
              task_root_id: 48498,
              task_chain_state: "metadata_missing",
              task_evidence: "task-chain",
              recovery_available: false,
              recovery_condition: "requires-metadata-source",
              extra_write_bytes: null,
              source_retained: true,
              cleanup_confirmed: false,
              receipt_stage: "diagnosis",
            },
            {
              id: "r1b2c3d4e5f6a",
              category: "unknown",
              files: 1,
              logical_bytes: 1827005487,
              wait_seconds: 86400,
              identity_verified: false,
              task_id: 49286,
              task_type: "ORGANIZE",
              task_status: "DONE",
              task_finished_at: now - 86400,
              task_root_id: 49284,
              task_chain_state: "ambiguous",
              task_evidence: "ambiguous",
              recovery_available: false,
              recovery_condition: "insufficient-evidence",
              extra_write_bytes: null,
              source_retained: true,
              cleanup_confirmed: false,
              receipt_stage: "diagnosis",
            },
            {
              id: "r2c3d4e5f6a7b",
              category: "failed_other",
              files: 1,
              logical_bytes: 2760333483,
              wait_seconds: 43200,
              identity_verified: false,
              task_id: 51229,
              task_type: "SCRAPE",
              task_status: "FAILED",
              task_finished_at: now - 43200,
              task_root_id: 51228,
              task_chain_state: "failed_other",
              task_evidence: "task-chain",
              recovery_available: false,
              recovery_condition: "requires-source-investigation",
              extra_write_bytes: null,
              source_retained: true,
              cleanup_confirmed: false,
              receipt_stage: "diagnosis",
            },
          ],
        };
  return {
    status: stale || reviewPartial ? "stale" : "fresh",
    generated_at: new Date((now - (stale ? 20 * 60 : 20)) * 1000).toISOString(),
    age_seconds: stale ? 1200 : 20,
    message: stale || reviewPartial ? "部分数据源已过期或不可用" : null,
    data: {
      qb: {
        count: blocked ? 11 : 5,
        active_content: blocked ? 2 : 1,
        stalled: blocked ? 2 : 0,
        active_meta: 1,
        waiting: blocked ? 8 : 3,
        other: 0,
        zero_progress: blocked ? 6 : 2,
        progress_unknown: 0,
        availability_zero: blocked ? 6 : 2,
        availability_unknown: 0,
        downloaded_bytes: 1048576,
        delta_downloaded_bytes: 524288,
        speed_bytes: blocked ? 0 : 1048576,
        speed_coverage: 1,
        speed_elapsed_seconds: 60,
        total_size_bytes: 8388608,
      },
      guard: {
        free_bytes: 32000000000,
        room_bytes: 11000000000,
        reserve_bytes: 20431323955,
        staged_bytes: 14000000000,
        active: blocked ? 0 : 1,
        waiting: blocked ? 8 : 3,
        blocked: blocked ? 2 : 0,
        torrents: blocked ? 11 : 5,
      },
      budget: {
        enabled: true,
        max_day: 24,
        used_count: blocked ? 145 : 2,
        max_bytes: 53687091200,
        used_bytes: blocked ? 30268527647 : 1000000,
        pending_bytes: 0,
        remaining_bytes: blocked ? 0 : 53686091200,
        blocked,
        reason: blocked ? "daily-count" : null,
      },
      pipeline: { jobs_24h: 18, sent_24h: 18, failed_24h: 0 },
      event_ledger: { handoff_committed_24h: 13, coverage_start: now - 3600 },
      sources,
      queue: {
        total: blocked ? 11 : 5,
        shown: 3,
        items: [
          {
            id: "a1b2c3d4e5f6",
            state: blocked ? "stoppedDL" : "downloading",
            phase: blocked ? "budget" : "downloading",
            wait_reason: blocked ? "budget-blocked" : "downloading",
            progress: 0.42,
            left_bytes: 5242880,
            downloaded_bytes: 3145728,
            speed_bytes: blocked ? 0 : 1048576,
            seeds: 8,
            availability: 3.5,
            probe_active_seconds: 900,
            added_at: now - 600,
          },
          {
            id: "task-2",
            state: "metaDL",
            phase: "metadata",
            wait_reason: "metadata",
            progress: null,
            left_bytes: 0,
            downloaded_bytes: 0,
            speed_bytes: 0,
            seeds: 0,
            availability: 0,
            probe_active_seconds: 600,
            added_at: now - 500,
          },
          {
            id: "task-3",
            state: "stoppedDL",
            phase: "waiting",
            wait_reason: "guard-waiting",
            progress: 0.1,
            left_bytes: 1000000,
            downloaded_bytes: 100000,
            speed_bytes: 0,
            seeds: 0,
            availability: 0,
            probe_active_seconds: 0,
            added_at: now - 400,
          },
        ],
      },
      review,
      capacity: {
        as_of: now,
        free_bytes: 32000000000,
        room_bytes: 11000000000,
        reserve_bytes: 20431323955,
        staged_bytes: 14000000000,
        slots: 1,
        active: blocked ? 0 : 1,
        candidate_count: 4,
        capacity_fit_count: 2,
        startable_count: 0,
        smallest_left_bytes: 5242880,
        gap_bytes: 0,
        blocked_reasons: blocked ? { capacity: 2, protected: 2 } : { slot: 2, capacity: 2 },
      },
    },
  };
}

const MOCK_STATUSES = ["done", "failed", "cancelled"] as const;
const MOCK_KINDS = ["upload", "verify", "cleanup", "import"] as const;

function job(
  id: number,
  origin: Record<string, unknown> | null = null,
  status: string = "done",
  kind: string = "upload",
) {
  return {
    id,
    library_id: 1,
    kind,
    root: "/fixture/library",
    paths: [`/fixture/library/Shows/TASK-${id}/video.mkv`],
    status,
    total: 24,
    done: status === "done" ? 24 : 0,
    skipped: 0,
    failed: 0,
    bytes_total: 1048576,
    bytes_done: 1048576,
    error: null,
    started_at: "2026-01-02T03:00:00Z",
    finished_at: "2026-01-02T03:04:05Z",
    next_run_at: null,
    manifest_message_id: 900001,
    manifest_state: "sent",
    manifest_state_effective: "sent",
    manifest_attempts: 1,
    source_id: 3,
    watch_source_id: 3,
    origin,
    cleanup: {
      total: 24,
      deleted: 24,
      waiting_verification: 0,
      waiting_cleanup: 0,
      unknown: 0,
      no_source: 0,
      retained: 0,
      policy_unknown: 0,
      failed: 0,
      state: "complete",
    },
    created_at: "2026-01-02T03:00:00Z",
  };
}

function archiveJob(
  id: number,
  cleanup: Partial<ReturnType<typeof job>["cleanup"]>,
  sourceId = 4,
) {
  const base = job(id);
  return {
    ...base,
    source_id: sourceId,
    watch_source_id: sourceId,
    cleanup: { ...base.cleanup, ...cleanup },
  };
}

const ARCHIVE_SOURCES = [
  {
    id: 4,
    label: "Scraper Fail",
    category: "fail",
    enabled: true,
    completion_mode: "atomic",
    delete_after_upload: true,
    pending_files: 1,
    pending_bytes: 10,
    pending_unknown: false,
    pending_state: "complete",
    pending_entries: 1,
    pending_truncated: false,
    pending_reason: null,
    pending_as_of: null,
    pending_cache_age_seconds: 0,
    pending_complete: true,
    queued_files: 0,
    queued_bytes: 0,
    last_scan_at: null,
    last_error: null,
  },
  {
    id: 5,
    label: "完成目录",
    category: "finish",
    enabled: true,
    completion_mode: "marker",
    delete_after_upload: true,
    pending_files: null,
    pending_bytes: null,
    pending_unknown: false,
    pending_state: "not-applicable",
    pending_entries: 0,
    pending_truncated: false,
    pending_reason: "category",
    pending_as_of: null,
    pending_cache_age_seconds: null,
    pending_complete: false,
    queued_files: 0,
    queued_bytes: 0,
    last_scan_at: null,
    last_error: null,
  },
];

const ARCHIVE_ITEMS = [
  {
    job: archiveJob(9001, { deleted: 24, total: 24, state: "complete" }),
    source_id: 4,
    source_label: "Scraper Fail",
    source_category: "fail",
    source_exists: true,
    archive_state: "complete",
    state_reason: "complete",
  },
  {
    job: archiveJob(9002, {
      total: 1,
      deleted: 0,
      waiting_verification: 0,
      waiting_cleanup: 0,
      policy_unknown: 1,
      state: "historical_unknown",
    }),
    source_id: 4,
    source_label: "Scraper Fail",
    source_category: "fail",
    source_exists: true,
    archive_state: "historical_unknown",
    state_reason: "historical_unknown",
  },
  {
    job: archiveJob(9003, { deleted: 1, total: 1, state: "complete" }, 5),
    source_id: 5,
    source_label: "完成目录",
    source_category: "finish",
    source_exists: true,
    archive_state: "complete",
    state_reason: "complete",
  },
];

const VERIFIED_CHECK = {
  id: 4343,
  mode: "sample",
  result: "ok",
  job_id: 4343,
  job_status: "done",
  job_done: 1,
  job_failed: 0,
  job_next_run_at: null,
  error_category: null,
  error_message: null,
  bytes_checked: 500,
  created_at: "2026-01-02T03:04:00Z",
  started_at: "2026-01-02T03:04:01Z",
  finished_at: "2026-01-02T03:04:05Z",
  stale: false,
  identity_state: "confirmed",
  observed_document_count: 1,
  hash_source: "local_source_vs_remote",
};

const ENTRIES = [
  {
    id: 1,
    library_id: 1,
    job_id: 4242,
    rel_path: "Shows/Alpha/100%_done.mkv",
    name: "100%_done.mkv",
    ext: ".mkv",
    media_kind: "video",
    size: 3000,
    checksum_available: false,
    status: "done",
    error_category: null,
    attempts: 1,
    part_count: 2,
    mime: "video/x-matroska",
    verified_at: "2026-01-02T03:04:05Z",
    uploaded_at: "2026-01-02T03:03:05Z",
    created_at: "2026-01-02T03:00:00Z",
  },
  {
    id: 2,
    library_id: 1,
    job_id: null,
    rel_path: "Shows/Alpha/100X_done.mp4",
    name: "100X_done.mp4",
    ext: ".mp4",
    media_kind: "video",
    size: 1000,
    checksum_available: false,
    status: "failed",
    error_category: "upload",
    attempts: 2,
    part_count: 0,
    mime: "video/mp4",
    verified_at: null,
    uploaded_at: null,
    created_at: "2026-01-02T03:00:00Z",
  },
  {
    id: 3,
    library_id: 1,
    job_id: 4242,
    rel_path: "Shows/中文/第01集.ass",
    name: "第01集.ass",
    ext: ".ass",
    media_kind: "subtitle",
    size: 500,
    checksum_available: false,
    status: "done",
    error_category: null,
    attempts: 1,
    part_count: 1,
    mime: "text/x-ssa",
    verified_at: "2026-01-02T03:04:05Z",
    uploaded_at: "2026-01-02T03:03:05Z",
    created_at: "2026-01-02T03:00:00Z",
    verify_mode: "sample",
    storage: {
      parts_expected: 1,
      parts_stored: 1,
      parts_verified: 1,
      parts_rows: 1,
      covered_bytes: 500,
      coverage: "complete",
      message_count: 1,
      remote_state: "verified",
      content_state: "sample_match",
      verified_at: "2026-01-02T03:04:05Z",
      verify_mode: "sample",
      source_available: true,
      available_verify_modes: ["size", "sample", "full"],
      manifest_state: "sent",
      source_cleanup_state: "not_applicable",
      source_deleted_at: null,
      superseded_parts_count: 0,
      superseded_at: null,
      verify_job_id: 4343,
      verify_job_status: "done",
      verify_job_done: 1,
      verify_job_failed: 0,
      verify_job_created_at: "2026-01-02T03:04:00Z",
      verify_job_finished_at: "2026-01-02T03:04:05Z",
      verify_job_next_run_at: null,
      latest_check: VERIFIED_CHECK,
      latest_success: VERIFIED_CHECK,
      latest_metadata_success: VERIFIED_CHECK,
      latest_content_success: VERIFIED_CHECK,
      current_content_success: VERIFIED_CHECK,
      identity_state: "confirmed",
      trusted_hash_available: false,
      hash_source: "local_source_vs_remote",
      manifest: {
        state: "sent",
        generation: 1,
        uuid: "12345678-1234-4234-8234-123456789abc",
        size: 1200,
        created_at: "2026-01-02T03:03:00Z",
        message_id: 900002,
        document_id: 900102,
      },
    },
  },
  {
    id: 4,
    library_id: 1,
    job_id: null,
    rel_path: "Shows/Beta/a\\b.mkv",
    name: "a\\b.mkv",
    ext: ".mkv",
    media_kind: "video",
    size: 2000,
    checksum_available: false,
    status: "done",
    error_category: null,
    attempts: 1,
    part_count: 1,
    mime: "video/x-matroska",
    verified_at: "2026-01-02T03:04:05Z",
    uploaded_at: "2026-01-02T03:03:05Z",
    created_at: "2026-01-02T03:00:00Z",
  },
  {
    id: 5,
    library_id: 1,
    job_id: null,
    rel_path: "Shows/Gamma/cover.jpg",
    name: "cover.jpg",
    ext: ".jpg",
    media_kind: "image",
    size: 100,
    checksum_available: false,
    status: "done",
    error_category: null,
    attempts: 1,
    part_count: 1,
    mime: "image/jpeg",
    verified_at: "2026-01-02T03:04:05Z",
    uploaded_at: "2026-01-02T03:03:05Z",
    created_at: "2026-01-02T03:00:00Z",
  },
];

function matchingJobs(status: string, kind: string) {
  return Array.from({ length: TOTAL_JOBS }, (_, index) => TOTAL_JOBS - index)
    .map((id) => ({
      id,
      status: id === 4242 ? "done" : MOCK_STATUSES[id % MOCK_STATUSES.length],
      kind: id === 4242 ? "upload" : MOCK_KINDS[id % MOCK_KINDS.length],
    }))
    .filter((row) => (!status || row.status === status) && (!kind || row.kind === kind));
}

function listJobs(offset: number, anchor: number, status: string, kind: string) {
  const all = matchingJobs(status, kind);
  const start = anchor > 0 ? Math.max(0, all.findIndex((row) => row.id <= anchor)) : 0;
  return all.slice(start + offset, start + offset + 50).map((row) =>
    job(row.id, null, row.status, row.kind),
  );
}

async function json(route: Route, body: unknown, status = 200) {
  await route.fulfill({
    status,
    contentType: "application/json",
    body: JSON.stringify(body),
  });
}

type InventoryFixtureRow = {
  file_id: number;
  name: string;
  category: "complete" | "insufficient" | "conflict" | "legacy" | "not_applicable";
  reason: string;
  parts: number;
  expected_parts: number;
  other_version_parts: number;
};

const INVENTORY_FIXTURE: InventoryFixtureRow[] = [
  { file_id: 1, name: "100%_done.mkv", category: "complete", reason: "complete_identity_evidence", parts: 2, expected_parts: 2, other_version_parts: 0 },
  { file_id: 3, name: "第01集.ass", category: "legacy", reason: "legacy_material", parts: 1, expected_parts: 1, other_version_parts: 0 },
  { file_id: 2, name: "100X_done.mp4", category: "insufficient", reason: "failed_candidate", parts: 0, expected_parts: 0, other_version_parts: 0 },
  ...Array.from({ length: 21 }, (_, index): InventoryFixtureRow => ({
    file_id: 100 + index,
    name: "conflict-" + index + ".bin",
    category: "conflict",
    reason: index % 2 ? "layout_invalid" : "document_size_mismatch",
    parts: 1,
    expected_parts: 1,
    other_version_parts: 0,
  })),
  { file_id: 130, name: "empty.bin", category: "not_applicable", reason: "zero_byte_file", parts: 0, expected_parts: 0, other_version_parts: 0 },
];

function inventorySummary(rows: InventoryFixtureRow[]) {
  const categories = { complete: 0, insufficient: 0, conflict: 0, legacy: 0, not_applicable: 0 };
  const reasons = new Map<string, { reason: string; category: string; count: number }>();
  for (const row of rows) {
    categories[row.category] += 1;
    const current = reasons.get(row.reason);
    if (current) current.count += 1;
    else reasons.set(row.reason, { reason: row.reason, category: row.category, count: 1 });
  }
  const docKnown = categories.complete + categories.legacy;
  const unknownDoc = rows.length - docKnown;
  return {
    total: rows.length,
    categories,
    reasons: [...reasons.values()],
    strong_evidence: categories.complete,
    identity: {
      confirmed: categories.complete,
      legacy_unknown: categories.legacy,
      unknown: categories.insufficient + categories.conflict,
      conflict: categories.conflict,
      insufficient: categories.insufficient,
      not_applicable: categories.not_applicable,
    },
    document_id: { known: docKnown, unknown: unknownDoc, not_applicable: 0 },
    document_size: { known: docKnown, unknown: unknownDoc, not_applicable: 0 },
    material: {
      current: categories.complete + categories.conflict + categories.insufficient,
      legacy: categories.legacy,
      unknown: 0,
      not_applicable: categories.not_applicable,
    },
  };
}

function inventoryItem(row: InventoryFixtureRow) {
  return {
    ...row,
    identity_state:
      row.category === "complete"
        ? "confirmed"
        : row.category === "legacy"
          ? "legacy_unknown"
          : row.category === "not_applicable"
            ? "not_applicable"
            : "unknown",
    document_id: row.category === "complete" || row.category === "legacy" ? "known" : "unknown",
    document_size: row.category === "complete" || row.category === "legacy" ? "known" : "unknown",
    material:
      row.category === "legacy" ? "legacy" : row.category === "not_applicable" ? "not_applicable" : "current",
    strong_evidence: row.category === "complete",
    verified_at: row.category === "complete" ? "2026-12-22T11:00:00Z" : null,
  };
}

const DELIVERY = {
  id: 77,
  route_id: 7,
  account_id: 1,
  source_title: "测试来源",
  destination_title: "测试频道",
  destination_username: null,
  status: "failed",
  strategy: "forward",
  origin: "filter",
  attempts: 1,
  error: "SYNTHETIC failure",
  preview: "测试投递",
  next_attempt_at: null,
  sent_at: null,
  received_at: "2026-12-15T00:00:00Z",
  thread: false,
  recheck: 0,
  src_channel_id: 100,
  src_msg_id: 200,
  dst_channel_id: 9001,
  dst_msg_ids: [],
  media: "video",
  thread_progress: null,
  down_bytes: 0,
  up_bytes: 0,
  first_claim_at: null,
  started_at: null,
  busy_ms: 0,
};

const DELIVERY_B = {
  ...DELIVERY,
  id: 202,
  account_id: 2,
  preview: "B 账号投递",
  status: "pending",
  attempts: 2,
  error: "NETWORK: 连接超时",
  next_attempt_at: "2026-12-23T10:00:10Z",
};

const ROUTE_DETAIL = {
  route: {
    id: 7,
    account_id: 1,
    folder: null,
    source: { id: 3, title: "测试来源" },
    destination: {
      id: 10,
      channel_id: 9001,
      title: "测试频道",
      username: null,
      slowmode_seconds: 0,
    },
    mode: "forward",
    enabled: true,
    auto_reupload: false,
    attribution: true,
    dedupe: true,
    include_comments: false,
    stats: { sent_24h: 0, failed_24h: 1, pending: 0, last_sent_at: null },
    filter_json: {},
    transform_json: {},
    paused_reason: null,
    last_delivery_at: null,
  },
  sources: [],
  series: [],
  strategies: { forward: 1, copy: 0, reupload: 0 },
  recent: [],
  errors: [],
  threads: { pending: 0, sending: 0 },
};

// Account health fixture for iteration 066: current service and historical
// failures are separate axes, events carry categories, and flood observations
// are not conflated with a current cooldown.
const HEALTH_A = {
  state: "retrying",
  label: "存在等待重试的投递",
  delivery: {
    pending: 1,
    sending: 0,
    retrying: 1,
    failed: 1,
    exhausted: 1,
    next_retry_at: "2026-12-23T10:00:10Z",
    max_attempts: 8,
    affected_pending: 1,
    recent_successes: [],
    due: 0,
    waiting: 1,
    cooldown: 0,
    unscheduled: 0,
    ready_since: null,
    next_retry_state: "scheduled",
    permanent: 0,
    history_failed: 0,
    skipped_filtered: 0,
    skipped_protected: 0,
    skipped_source_gone: 0,
    skipped_manual: 0,
    skipped_unknown: 1,
  },
  history: {
    failed: 1,
    exhausted: 1,
    permanent: 0,
    history_failed: 0,
    skipped_filtered: 0,
    skipped_protected: 0,
    skipped_source_gone: 0,
    skipped_manual: 0,
    skipped_unknown: 1,
    actionable: 1,
    label: "有 1 条历史失败待处理",
  },
  flood: {
    active: true,
    remaining_seconds: 5,
    until: "2026-12-23T10:00:05Z",
    last_observed_at: "2026-12-23T10:00:00Z",
    last_observed_seconds: 5,
    label: "当前限流冷却中",
    source: "runtime",
  },
  catchup: {
    unreadable_sources: 1,
    sources_with_errors: 1,
    last_failure_at: "2026-12-23T10:00:00Z",
    code: "channel_unavailable",
    label: "频道不可访问",
    source: "database",
  },
  recent: [
    { at: "2026-12-23T10:00:00Z", delivery_id: 101, kind: "rate_limit", label: "Telegram 限流", category: "failed_exhausted", status: "failed", attempts: 8, next_retry_at: null, flood_seconds: 5 },
    { at: "2026-12-23T09:59:00Z", delivery_id: 102, kind: "permission", label: "发帖权限不足", category: "retry_waiting", status: "pending", attempts: 2, next_retry_at: "2026-12-23T10:00:10Z", flood_seconds: null },
    { at: "2026-12-23T09:58:00Z", delivery_id: 103, kind: "skipped_unknown", label: "原因未知的跳过", category: "skipped_unknown", status: "skipped", attempts: 0, next_retry_at: null, flood_seconds: null },
    { at: "2026-12-23T09:57:00Z", delivery_id: 104, kind: "network", label: "网络错误", category: "failed_history", status: "failed", attempts: 1, next_retry_at: null, flood_seconds: null },
  ],
  process_local: false,
  generated_at: "2026-12-23T10:00:01Z",
};

const HEALTH_B = {
  state: "retrying",
  label: "存在等待重试的投递",
  delivery: {
    pending: 1,
    sending: 0,
    retrying: 1,
    failed: 0,
    exhausted: 0,
    next_retry_at: "2026-12-23T10:00:10Z",
    max_attempts: 8,
    affected_pending: 1,
    recent_successes: [],
    due: 0,
    waiting: 1,
    cooldown: 0,
    unscheduled: 0,
    ready_since: null,
    next_retry_state: "scheduled",
    permanent: 0,
    history_failed: 0,
    skipped_filtered: 0,
    skipped_protected: 0,
    skipped_source_gone: 0,
    skipped_manual: 0,
    skipped_unknown: 0,
  },
  history: {
    failed: 0,
    exhausted: 0,
    permanent: 0,
    history_failed: 0,
    skipped_filtered: 0,
    skipped_protected: 0,
    skipped_source_gone: 0,
    skipped_manual: 0,
    skipped_unknown: 0,
    actionable: 0,
    label: "无历史失败",
  },
  flood: {
    active: null,
    remaining_seconds: null,
    until: null,
    last_observed_at: null,
    last_observed_seconds: null,
    label: "未观察到限流",
    source: "none",
  },
  catchup: {
    unreadable_sources: 0,
    sources_with_errors: 0,
    last_failure_at: null,
    code: null,
    label: "",
    source: "database",
  },
  recent: [
    { at: "2026-12-23T09:59:30Z", delivery_id: 202, kind: "network", label: "网络错误", category: "retry_waiting", status: "pending", attempts: 2, next_retry_at: "2026-12-23T10:00:10Z", flood_seconds: null },
  ],
  process_local: false,
  generated_at: "2026-12-23T10:00:01Z",
};


// Iteration 070: read-issue workbench fixtures. Rows cover the four distinct
// reasons (unreadable, rate limit, channel unavailable, disabled slow mode),
// unknown record times, empty folders and multiple effective rules.
const ISSUE_SOURCE_11 = {
  id: 11,
  channel_id: 900000011,
  title: "合成异常源 A",
  username: "synth_issue_a",
  kind: "channel",
  is_member: true,
  can_read: false,
  noforwards: false,
  restricted: false,
  unreadable: true,
  block_reason: "CHANNEL_PRIVATE",
  enabled: true,
  last_msg_id: 10,
  head_msg_id: 20,
  lag: 10,
  last_synced_at: "2026-12-23T08:00:00Z",
  last_error: "CHANNEL_PRIVATE: raw channel 900000011",
};
const ISSUE_SOURCE_12 = {
  ...ISSUE_SOURCE_11,
  id: 12,
  channel_id: 900000012,
  title: "合成异常源 B",
  username: null,
  can_read: true,
  unreadable: false,
  block_reason: null,
  last_msg_id: 100,
  head_msg_id: 150,
  lag: 50,
  last_error: "FLOOD_WAIT: raw 900000012",
};
const ISSUE_SOURCE_13 = {
  ...ISSUE_SOURCE_12,
  id: 13,
  channel_id: 900000013,
  title: "合成异常源 C",
  username: "synth_issue_c",
  last_msg_id: 0,
  head_msg_id: 0,
  lag: 0,
  last_synced_at: null,
  last_error: "CHANNEL_INVALID: raw 900000013",
};
const ISSUE_SOURCE_14 = {
  ...ISSUE_SOURCE_13,
  id: 14,
  channel_id: 900000014,
  title: "合成异常源 D",
  username: null,
  enabled: false,
  last_synced_at: "2026-12-23T08:40:00Z",
  last_error: "SLOW_MODE: raw 900000014",
};

const ISSUE_RULE_7 = {
  id: 7,
  mode: "forward",
  scope: "source" as const,
  folder_title: null,
  destination_id: 10,
  destination_channel_id: 9001,
  destination_title: "测试频道",
  destination_username: null,
};
const ISSUE_RULE_8 = {
  id: 8,
  mode: "copy",
  scope: "folder" as const,
  folder_title: "合成分组",
  destination_id: 11,
  destination_channel_id: 9002,
  destination_title: "测试频道二",
  destination_username: null,
};

const ISSUE_ROW_11 = {
  id: 11,
  channel_id: 900000011,
  title: "合成异常源 A",
  username: "synth_issue_a",
  kind: "channel",
  category: "unreadable",
  code: "unreadable",
  label: "频道历史不可读",
  error_code: null,
  error_label: null,
  enabled: true,
  unreadable: true,
  can_read: false,
  is_member: true,
  block_code: "restricted",
  block_label: "频道受限（原因未分类）",
  record_updated_at: "2026-12-23T09:00:00Z",
  last_synced_at: "2026-12-23T08:00:00Z",
  last_msg_id: 10,
  head_msg_id: 20,
  lag: 10,
  read_state: "unreadable",
  folders: [{ id: 10, folder_id: 100, title: "合成分组" }],
  rule_count: 2,
  rules: [ISSUE_RULE_7, ISSUE_RULE_8],
  rules_truncated: false,
};
const ISSUE_ROW_12 = {
  id: 12,
  channel_id: 900000012,
  title: "合成异常源 B",
  username: null,
  kind: "channel",
  category: "read_error",
  code: "rate_limit",
  label: "Telegram 限流",
  error_code: "rate_limit",
  error_label: "Telegram 限流",
  enabled: true,
  unreadable: false,
  can_read: true,
  is_member: true,
  block_code: null,
  block_label: null,
  record_updated_at: null,
  last_synced_at: "2026-12-23T08:30:00Z",
  last_msg_id: 100,
  head_msg_id: 150,
  lag: 50,
  read_state: "behind",
  folders: [{ id: 10, folder_id: 100, title: "合成分组" }],
  rule_count: 0,
  rules: [],
  rules_truncated: false,
};
const ISSUE_ROW_13 = {
  id: 13,
  channel_id: 900000013,
  title: "合成异常源 C",
  username: "synth_issue_c",
  kind: "channel",
  category: "read_error",
  code: "channel_unavailable",
  label: "频道不可访问",
  error_code: "channel_unavailable",
  error_label: "频道不可访问",
  enabled: true,
  unreadable: false,
  can_read: true,
  is_member: true,
  block_code: null,
  block_label: null,
  record_updated_at: "2026-12-23T09:10:00Z",
  last_synced_at: null,
  last_msg_id: 0,
  head_msg_id: 0,
  lag: 0,
  read_state: "unknown",
  folders: [],
  rule_count: 0,
  rules: [],
  rules_truncated: false,
};
const ISSUE_ROW_14 = {
  id: 14,
  channel_id: 900000014,
  title: "合成异常源 D",
  username: null,
  kind: "channel",
  category: "disabled",
  code: "slow_mode",
  label: "目标频道慢速模式",
  error_code: "slow_mode",
  error_label: "目标频道慢速模式",
  enabled: false,
  unreadable: false,
  can_read: true,
  is_member: true,
  block_code: null,
  block_label: null,
  record_updated_at: "2026-12-23T09:20:00Z",
  last_synced_at: "2026-12-23T08:40:00Z",
  last_msg_id: 0,
  head_msg_id: 0,
  lag: 0,
  read_state: "disabled",
  folders: [{ id: 10, folder_id: 100, title: "合成分组" }],
  rule_count: 0,
  rules: [],
  rules_truncated: false,
};
const ISSUE_ROWS_A = [ISSUE_ROW_11, ISSUE_ROW_12, ISSUE_ROW_13, ISSUE_ROW_14];
const ISSUE_ROWS_SAME_NAME_B = [
  {
    ...ISSUE_ROW_11,
    id: 21,
    channel_id: 900000021,
    username: "synth_issue_b2",
    folders: [{ id: 20, folder_id: 200, title: "B 分组" }],
    rule_count: 0,
    rules: [],
  },
];
const ISSUE_ROWS_PAGED_A = [
  ...ISSUE_ROWS_A,
  ...Array.from({ length: 26 }, (_, index) => ({
    ...ISSUE_ROW_12,
    id: 1001 + index,
    channel_id: 900001001 + index,
    title: `合成分页源 ${String(index + 1).padStart(2, "0")}`,
    username: null,
    record_updated_at: "2026-12-23T09:30:00Z",
    folders: [],
    rule_count: 0,
    rules: [],
  })),
];

// Iteration 071: source list / detail fixtures. The list reuses the issue rows
// above so both pages describe the same sources; the detail fixture covers all
// four configured-rule classifications (effective/overridden/disabled/not_effective).
type SourceFixtureRow = (typeof ISSUE_ROWS_A)[number];

function sourceListRow(row: SourceFixtureRow) {
  return {
    id: row.id,
    channel_id: row.channel_id,
    title: row.title,
    username: row.username,
    kind: row.kind,
    is_member: row.is_member,
    can_read: row.can_read,
    noforwards: false,
    restricted: false,
    unreadable: row.unreadable,
    enabled: row.enabled,
    error_code: row.error_code,
    error_label: row.error_label,
    block_code: row.block_code,
    block_label: row.block_label,
    last_msg_id: row.last_msg_id,
    head_msg_id: row.head_msg_id,
    lag: row.lag,
    read_state: row.read_state,
    record_updated_at: row.record_updated_at,
    last_synced_at: row.last_synced_at,
    folders: row.folders,
    rule_count: row.rule_count,
    rules: row.rules,
    rules_truncated: row.rules_truncated,
  };
}

const SOURCE_11_CONFIGURED_RULES = [
  {
    id: 7,
    mode: "forward",
    enabled: true,
    scope: "source",
    folder_id: null,
    folder_title: null,
    destination_id: 10,
    destination_channel_id: 9001,
    destination_title: "测试频道",
    destination_username: null,
    status: "effective",
    reason: "effective",
    winner_rule_id: null,
  },
  {
    id: 8,
    mode: "copy",
    enabled: true,
    scope: "folder",
    folder_id: 10,
    folder_title: "合成分组",
    destination_id: 11,
    destination_channel_id: 9002,
    destination_title: "测试频道二",
    destination_username: null,
    status: "effective",
    reason: "effective",
    winner_rule_id: null,
  },
  {
    id: 20,
    mode: "forward",
    enabled: true,
    scope: "folder",
    folder_id: 10,
    folder_title: "合成分组",
    destination_id: 10,
    destination_channel_id: 9001,
    destination_title: "测试频道",
    destination_username: null,
    status: "overridden",
    reason: "overridden_by_source_route",
    winner_rule_id: 7,
  },
  {
    id: 21,
    mode: "forward",
    enabled: false,
    scope: "source",
    folder_id: null,
    folder_title: null,
    destination_id: 12,
    destination_channel_id: 9003,
    destination_title: "测试频道三",
    destination_username: null,
    status: "disabled",
    reason: "route_disabled",
    winner_rule_id: null,
  },
  {
    id: 22,
    mode: "forward",
    enabled: true,
    scope: "folder",
    folder_id: 10,
    folder_title: "合成分组",
    destination_id: 13,
    destination_channel_id: 9004,
    destination_title: "测试频道四",
    destination_username: null,
    status: "not_effective",
    reason: "not_effective",
    winner_rule_id: null,
  },
];

function sourceDetailPayload(accountId: number, row: SourceFixtureRow) {
  const configured = row.id === 11 ? SOURCE_11_CONFIGURED_RULES : [];
  const count = (status: string) => configured.filter((rule) => rule.status === status).length;
  return {
    schema_version: "tgcopy-source-detail-1",
    generated_at: "2026-12-23T10:00:01Z",
    account_id: accountId,
    item: sourceListRow(row),
    configured_rules: configured,
    effective_rule_count: count("effective"),
    overridden_rule_count: count("overridden"),
    disabled_rule_count: count("disabled"),
    delivery_counts:
      row.id === 11
        ? { total: 3, sent: 1, failed: 2, pending: 0, skipped: 0 }
        : { total: 0, sent: 0, failed: 0, pending: 0, skipped: 0 },
  };
}

function sourceFixtureRows(accountId: number, mode: MockState["sourceIssueMode"]) {
  if (accountId === 1) {
    if (mode === "empty") return [];
    return mode === "paged" ? ISSUE_ROWS_PAGED_A : ISSUE_ROWS_A;
  }
  return mode === "sameName" ? ISSUE_ROWS_SAME_NAME_B : [];
}

const ISSUE_HEALTH_A = {
  ...HEALTH_A,
  state: "degraded",
  label: "存在读取异常",
  catchup: {
    unreadable_sources: 1,
    sources_with_errors: 3,
    last_failure_at: "2026-12-23T09:20:00Z",
    code: "channel_unavailable",
    label: "频道不可访问",
    source: "database",
  },
  history: {
    ...HEALTH_A.history,
    failed: 10,
    exhausted: 4,
    permanent: 3,
    history_failed: 2,
    actionable: 10,
    label: "有 10 条历史失败待处理",
  },
};
const ISSUE_HEALTH_EMPTY = { ...HEALTH_B, state: "ok", label: "当前投递正常" };

const ISSUE_FOLDER = {
  id: 10,
  folder_id: 100,
  kind: "custom",
  title: "合成分组",
  emoticon: null,
  peer_count: 2,
  synced_at: "2026-12-23T08:00:00Z",
  channels: [ISSUE_SOURCE_11, ISSUE_SOURCE_12, ISSUE_SOURCE_14],
};

function issueRoute(id: number, overrides: Record<string, unknown>) {
  return {
    ...ROUTE_DETAIL.route,
    id,
    ...overrides,
  };
}
const ISSUE_ROUTES = [
  issueRoute(7, { source: { id: 11, title: "合成异常源 A" } }),
  issueRoute(8, {
    source: null,
    folder: { id: 10, folder_id: 100, title: "合成分组" },
    mode: "copy",
  }),
  issueRoute(9, { source: { id: 12, title: "合成异常源 B" } }),
];

function lifecyclePayload(jobId: number) {
  const at = "2026-01-02T03:00:00Z";
  const confirmed = (key: string, evidence: string) => ({
    key,
    state: "confirmed",
    at,
    evidence,
    detail: null,
  });
  if (jobId !== 4242) {
    return {
      job_id: jobId,
      generated_at: at,
      snapshot_at: null,
      snapshot_state: "not_applicable",
      origin: "none",
      hash_short: null,
      stages: [
        { key: "accepted", state: "not_applicable", at: null, evidence: "ordinary-upload", detail: null },
        { key: "probe", state: "not_applicable", at: null, evidence: "ordinary-upload", detail: null },
        { key: "completed", state: "not_applicable", at: null, evidence: "ordinary-upload", detail: null },
        { key: "handoff", state: "not_applicable", at: null, evidence: "ordinary-upload", detail: null },
        { key: "organize", state: "not_applicable", at: null, evidence: "ordinary-upload", detail: null },
        confirmed("job_created", "library-job"),
        confirmed("upload", "library-files"),
        confirmed("manifest", "manifest-sent"),
        confirmed("cleanup", "cleanup-receipt"),
      ],
      notes: ["普通上传没有下载代次。"],
    };
  }
  return {
    job_id: jobId,
    generated_at: at,
    snapshot_at: at,
    snapshot_state: "fresh",
    origin: "qb-handoff",
    hash_short: "0123456789ab",
    stages: [
      confirmed("accepted", "monitor-ledger"),
      confirmed("probe", "monitor-ledger"),
      confirmed("completed", "job-origin"),
      confirmed("handoff", "job-origin"),
      confirmed("organize", "amane-task-links"),
      confirmed("job_created", "library-job"),
      confirmed("upload", "library-files"),
      confirmed("manifest", "manifest-sent"),
      confirmed("cleanup", "cleanup-receipt"),
    ],
    notes: [],
  };
}


function storageSnapshot(
  mode: "normal" | "warn" | "blocked" | "partial" | "unknown" | "failed" | "protected" | "telemetry",
) {
  const now = new Date();
  const total = 64 * 1024 ** 3;
  const base =
    mode === "warn" || mode === "partial" || mode === "unknown" || mode === "telemetry"
      ? "warn"
      : mode === "blocked" || mode === "failed"
        ? "blocked"
        : "normal";
  const free = base === "blocked" ? 4 * 1024 ** 3 : base === "warn" ? 13 * 1024 ** 3 : 20 * 1024 ** 3;
  const reasons =
    mode === "telemetry"
      ? ["cache_telemetry_not_ready", "cache_status_publish_failed"]
      : mode === "warn"
      ? ["managed_overhead_over_budget", "cache_over_budget"]
      : mode === "blocked"
        ? ["host_free_below_hard", "backup_sets_below_minimum"]
        : mode === "partial"
          ? ["maintenance_incomplete"]
          : mode === "failed"
            ? ["backup_sets_below_minimum", "maintenance_incomplete"]
            : mode === "unknown"
              ? ["incomplete_inventory"]
              : [];
  const complete = !(mode === "warn" || mode === "partial" || mode === "unknown");
  const partialReasons =
    mode === "warn"
      ? ["cache_invalid"]
      : mode === "partial"
        ? ["app_backup_scan_incomplete"]
        : mode === "unknown"
          ? ["cache_invalid", "app_backup_scan_incomplete"]
          : [];
  const protectedBackups =
    mode === "protected"
      ? [
          {
            name: "tgcopy-pre-deploy-20261224-000000.db",
            bytes: 97 * 1024 ** 2,
            complete: true,
            material_status: "material_verified",
            source: "deployment",
            reasons: ["latest_successful_deployment", "rollback_compatible"],
          },
          {
            name: "tgcopy-pinned-20261220-000000.db",
            bytes: 96 * 1024 ** 2,
            complete: true,
            material_status: "material_verified",
            source: "manual",
            reasons: ["pinned"],
          },
        ]
      : [
          {
            name: "tgcopy-pre-deploy-20261224-000000.db",
            bytes: 97 * 1024 ** 2,
            complete: true,
            material_status: "material_verified",
            source: "deployment",
            reasons: ["latest_successful_deployment", "rollback_compatible"],
          },
        ];
  const lastRun =
    mode === "unknown"
      ? {
          at: new Date(now.getTime() - 3 * 3600 * 1000).toISOString(),
          action_id: null,
          mode: "daily",
          source: null,
          applied: true,
          outcome: null,
          status: "warn",
          reclaimed_bytes: 0,
          reclaimed_file_bytes: null,
          reclaimed_image_bytes_estimate: null,
          fs_free_delta_bytes: null,
          removed_images: 0,
          removed_backup_sets: 0,
          created_backup_sets: 0,
          removed_temp_files: 0,
          error_count: null,
        }
      : {
          at: new Date(now.getTime() - 3 * 3600 * 1000).toISOString(),
          action_id: "act-069-0001",
          mode: "daily",
          source: "daily",
          applied: true,
          outcome:
            mode === "blocked"
              ? "blocked"
              : mode === "partial"
                ? "partial"
                : mode === "failed"
                  ? "failed"
                  : "completed",
          status: base,
          reclaimed_bytes: 120 * 1024 ** 2,
          reclaimed_file_bytes: mode === "partial" ? 20 * 1024 ** 2 : 120 * 1024 ** 2,
          reclaimed_image_bytes_estimate: mode === "partial" ? 100 * 1024 ** 2 : 0,
          fs_free_delta_bytes: 90 * 1024 ** 2,
          removed_images: 1,
          removed_backup_sets: 1,
          created_backup_sets: 0,
          removed_temp_files: 2,
          error_count: mode === "partial" ? 2 : mode === "failed" ? 3 : 0,
        };
  const budget = 5 * 1024 ** 3;
  const knownTotal = mode === "warn" || mode === "partial" ? 6 * 1024 ** 3 : 4 * 1024 ** 3;
  const protectedLegacy = 2.5 * 1024 ** 3;
  const managedBytes = knownTotal - protectedLegacy;
  const unknownBytes = mode === "unknown" ? 512 * 1024 ** 2 : 0;
  const known = mode === "unknown";
  const imageEstimate = 520 * 1024 ** 2;
  const containerLogBytes = 7 * 1024 ** 2;
  const ledgerFiles = knownTotal - imageEstimate - containerLogBytes;
  const businessBytes = 120 * 1024 ** 2;
  const persistentBytes = 31 * 1024 ** 2;
  const rebuildableBytes = 1.9 * 1024 ** 3;
  const pendingItems = known
    ? []
    : [
        {
          id: "old:tgcopy-pre-deploy-20261220-000000.db",
          root: "old",
          relative_path: "old/tgcopy-pre-deploy-20261220-000000.db",
          type: "database",
          classification: "manual_pending",
          action: "manual_review",
          reason: "legacy_root_requires_manual_decision",
          logical_bytes: 200 * 1024 ** 2,
          allocated_bytes: 200 * 1024 ** 2,
          age_days: 12,
          mode: "0600",
          set: null,
          version: null,
          revision: null,
          duplicate_of: null,
          reclaim_estimate_bytes: 200 * 1024 ** 2,
          reversible: false,
        },
        {
          id: "logs:tgcopy.log.1",
          root: "logs",
          relative_path: "logs/tgcopy.log.1",
          type: "log",
          classification: "manual_pending",
          action: "manual_review",
          reason: "historical_logs_rotation_pending",
          logical_bytes: 100 * 1024 ** 2,
          allocated_bytes: 100 * 1024 ** 2,
          age_days: 30,
          mode: "0640",
          set: null,
          version: null,
          revision: null,
          duplicate_of: null,
          reclaim_estimate_bytes: 100 * 1024 ** 2,
          reversible: false,
        },
        {
          id: "app:tgcopy-pre.db-wal",
          root: "app",
          relative_path: "app/tgcopy-pre.db-wal",
          type: "sqlite-wal",
          classification: "manual_pending",
          action: "manual_review",
          reason: "orphan_sidecar_without_database",
          logical_bytes: 100 * 1024 ** 2,
          allocated_bytes: 100 * 1024 ** 2,
          age_days: 20,
          mode: "0640",
          set: null,
          version: null,
          revision: null,
          duplicate_of: null,
          reclaim_estimate_bytes: 100 * 1024 ** 2,
          reversible: false,
        },
      ];
  const completeSets = known ? null : mode === "blocked" || mode === "failed" ? 1 : 3;
  const materialVerified = known ? null : mode === "blocked" || mode === "failed" ? 1 : 3;
  const materialUnverified = known ? null : mode === "blocked" || mode === "failed" ? 2 : 0;
  const restoreDrill = known ? null : 0;
  const cacheGovernance = known
    ? {
        mode: "unknown",
        action: "unknown",
        governance_available: false,
        generated_at: null,
        stale: true,
        high_watermark_bytes: null,
        low_watermark_bytes: null,
        active_leases: null,
        pinned_bytes: null,
        temp_bytes: null,
        chunks: null,
        ttl_seconds: null,
        expired_chunks: null,
        evictions: null,
        evictions_bytes: null,
        bypasses: null,
        bypass_reasons: {},
        last_action: null,
        last_action_at: null,
        last_action_bytes: null,
        skip_reason: "",
        fresh: false,
        status_source: "none",
        status_publish: null,
        telemetry: {
          present: true,
          ready: false,
          mode: 0o750,
          owned_by_data_owner: false,
          reason: "not_writable_by_app",
        },
      }
    : {
        mode: "enforce",
        action: mode === "warn" || mode === "partial" ? "evict" : mode === "protected" ? "protected" : "none",
        governance_available: true,
        generated_at: now.toISOString(),
        stale: false,
        high_watermark_bytes: 2 * 1024 ** 3,
        low_watermark_bytes: 1.6 * 1024 ** 3,
        active_leases: 2,
        pinned_bytes: 4 * 1024 ** 2,
        temp_bytes: 0,
        chunks: 486,
        ttl_seconds: 1209600,
        expired_chunks: 0,
        evictions: 4,
        evictions_bytes: 64 * 1024 ** 2,
        bypasses: mode === "protected" ? 3 : 0,
        bypass_reasons: mode === "protected" ? { all_pinned: 3 } : {},
        last_action: mode === "warn" || mode === "partial" ? "evict" : "none",
        last_action_at: now.toISOString(),
        last_action_bytes: mode === "warn" || mode === "partial" ? 64 * 1024 ** 2 : 0,
        skip_reason: mode === "protected" ? "all_pinned" : "",
        fresh: mode !== "telemetry",
        status_source: "telemetry",
        status_publish:
          mode === "telemetry"
            ? {
                ok: false,
                generation: 7,
                last_attempt_at: now.toISOString(),
                last_success_at: new Date(now.getTime() - 3600 * 1000).toISOString(),
                last_error_code: "permission_denied",
                last_error_at: now.toISOString(),
                failures: 3,
              }
            : {
                ok: true,
                generation: 7,
                last_attempt_at: now.toISOString(),
                last_success_at: now.toISOString(),
                last_error_code: null,
                last_error_at: null,
                failures: 0,
              },
        telemetry:
          mode === "telemetry"
            ? {
                present: true,
                ready: false,
                mode: 0o750,
                owned_by_data_owner: false,
                reason: "not_writable_by_app",
              }
            : {
                present: true,
                ready: true,
                mode: 0o750,
                owned_by_data_owner: true,
                reason: "",
              },
      };
  return {
    schema: "tgcopy-storage-status-1",
    policy_version: "storage-policy-069",
    generated_at: now.toISOString(),
    status: base,
    complete,
    partial_reasons: partialReasons,
    reasons,
    thresholds: {
      host_free_warn_bytes: 12 * 1024 ** 3,
      host_free_hard_bytes: 8 * 1024 ** 3,
      managed_overhead_soft_bytes: 5 * 1024 ** 3,
      backup_soft_bytes: 1024 ** 3,
      cache_soft_bytes: 2 * 1024 ** 3,
      images_keep: 2,
      backup_keep: 3,
      backup_min_restore_sets: 2,
    },
    filesystem: {
      total_bytes: total,
      free_bytes: free,
      used_bytes: total - free,
      free_percent: (free / total) * 100,
      inodes_total: 4_000_000,
      inodes_free: 3_600_000,
    },
    managed: {
      total_bytes: knownTotal,
      known_total_bytes: knownTotal,
      known_total_allocated_bytes: knownTotal,
      budget_bytes: budget,
      components: {
        files_bytes: ledgerFiles,
        files_allocated_bytes: ledgerFiles,
        image_estimate_bytes: imageEstimate,
        container_log_bytes: containerLogBytes,
        backups_bytes: 400 * 1024 ** 2,
        cache_bytes: 1.9 * 1024 ** 3,
        app_logs_bytes: 28 * 1024 ** 2,
        staging_bytes: 0,
        audit_bytes: 2048,
        managed_sum_bytes: knownTotal,
        protected_legacy_bytes: protectedLegacy,
        unknown_bytes: unknownBytes,
        unmeasured: ["library_media"],
        note: "镜像与容器日志为估算，媒体库未计入",
      },
      ledger: {
        schema: "tgcopy-storage-ledger-2",
        generated_at: now.toISOString(),
        budget_bytes: budget,
        known_total_bytes: knownTotal,
        files_bytes: ledgerFiles,
        files_allocated_bytes: ledgerFiles,
        image_estimate_bytes: imageEstimate,
        container_log_bytes: containerLogBytes,
        over_budget: knownTotal > budget,
        managed_bytes: managedBytes,
        managed_allocated_bytes: managedBytes,
        protected_legacy_bytes: protectedLegacy,
        protected_legacy_allocated_bytes: protectedLegacy,
        unknown_bytes: unknownBytes,
        unknown_allocated_bytes: unknownBytes,
        business_bytes: businessBytes,
        persistent_bytes: persistentBytes,
        rebuildable_bytes: rebuildableBytes,
        complete: !known,
        reclaimable_bytes: null,
        categories: {
          managed: { logical_bytes: managedBytes, allocated_bytes: managedBytes, files: 12, items: 6, complete: true },
          rebuildable: { logical_bytes: rebuildableBytes, allocated_bytes: rebuildableBytes, files: 8, items: 2, complete: true },
          persistent: { logical_bytes: persistentBytes, allocated_bytes: persistentBytes, files: 3, items: 2, complete: true },
          business: { logical_bytes: businessBytes, allocated_bytes: businessBytes, files: 5, items: 1, complete: true },
          protected_legacy: { logical_bytes: protectedLegacy, allocated_bytes: protectedLegacy, files: 9, items: 1, complete: true },
          unknown: { logical_bytes: unknownBytes, allocated_bytes: unknownBytes, files: known ? 2 : 0, items: known ? 1 : 0, complete: !known },
        },
        groups: {
          managed: {
            logical_bytes: managedBytes,
            allocated_bytes: managedBytes,
            files: 12,
            complete: true,
            items: [
              {
                id: "managed.backups",
                state: "complete",
                logical_bytes: 300 * 1024 ** 2,
                allocated_bytes: 300 * 1024 ** 2,
                files: 4,
                complete: true,
                category: "managed",
              },
            ],
          },
          protected_legacy: {
            logical_bytes: protectedLegacy,
            allocated_bytes: protectedLegacy,
            files: 9,
            complete: true,
            items: [],
          },
          unknown: {
            logical_bytes: unknownBytes,
            allocated_bytes: unknownBytes,
            files: known ? 2 : 0,
            complete: !known,
            items: [],
          },
        },
        business_media: { measured: false },
      },
      images: {
        available: true,
        count: 2,
        target: 2,
        unique_bytes: 520 * 1024 ** 2,
        virtual_bytes: 720 * 1024 ** 2,
        protected_count: 2,
        unknown_identity_count: 0,
        containers: 1,
        restore_source_protected: 2,
      },
      backups: {
        verified_sets: mode === "blocked" || mode === "failed" ? 1 : 3,
        db_verified_sets: mode === "unknown" ? null : mode === "blocked" || mode === "failed" ? 1 : 3,
        complete_restore_sets: completeSets,
        material_verified_sets: materialVerified,
        material_unverified_sets: materialUnverified,
        restore_drill_verified_sets: restoreDrill,
        restore_sets_target: 3,
        latest_recoverable_at: known ? null : new Date(now.getTime() - 3 * 3600 * 1000).toISOString(),
        latest_recoverable_version: known ? null : "0.1.56",
        rpo_age_seconds: known ? null : 3 * 3600,
        rpo_exceeded: known ? null : false,
        deployment_sets: mode === "blocked" || mode === "failed" ? 1 : 2,
        pending_sets: 0,
        failed_sets: 0,
        invalid_sets: 0,
        legacy_sets: 1,
        legacy_bytes: 97 * 1024 ** 2,
        managed_bytes: mode === "warn" ? 1.2 * 1024 ** 3 : 300 * 1024 ** 2,
        total_bytes: 400 * 1024 ** 2,
        budget_bytes: 1024 ** 3,
        keep: 3,
        min_restore_sets: 2,
        external: {
          verified_sets: 3,
          complete_restore_sets: known ? null : 0,
          legacy_sets: 1,
          legacy_bytes: 97 * 1024 ** 2,
          total_bytes: 290 * 1024 ** 2,
          scan_complete: !known,
          latest_verified_at: known ? null : new Date(now.getTime() - 4 * 3600 * 1000).toISOString(),
        },
        managed_dir: { verified_sets: 3, complete_restore_sets: completeSets, total_bytes: 290 * 1024 ** 2 },
        protected: protectedBackups,
        protected_count: protectedBackups.length,
      },
      cache: { bytes: 1.9 * 1024 ** 3, budget_bytes: 2 * 1024 ** 3, managed_by_app: true, ...cacheGovernance },
      logs:
        mode === "unknown"
          ? { container_bytes: null, app_bytes: null, total_bytes: null, driver: null, max_size: null, max_file: null, compliant: null }
          : {
              container_bytes: 7 * 1024 ** 2,
              app_bytes: 28 * 1024 ** 2,
              total_bytes: 35 * 1024 ** 2,
              driver: "json-file",
              max_size: "10m",
              max_file: "3",
              compliant: true,
            },
      staging:
        mode === "unknown"
          ? { bytes: 0, files: 0, removable_bytes: null, removable_files: null }
          : { bytes: 0, files: 0, removable_bytes: 0, removable_files: 0 },
      audit: { bytes: 2048 },
    },
    persistent: {
      database_bytes: 97 * 1024 ** 2,
      wal_bytes: 4 * 1024 ** 2,
      shm_bytes: 32768,
      total_bytes: 101 * 1024 ** 2 + 32768,
      secret_key_present: true,
      secret_key_mode: "0600",
      media_measured: false,
    },
    pending_confirmation: {
      legacy_backup_sets: 1,
      legacy_backup_bytes: 97 * 1024 ** 2,
      reason: "旧格式备份缺少 manifest，受保护不自动删除",
      inventory: {
        complete: !known,
        read_only: true,
        summary: known
          ? {}
          : {
              safe_managed_disposable: { files: 4, logical_bytes: 1.2 * 1024 ** 3, allocated_bytes: 1.2 * 1024 ** 3 },
              protected_required: { files: 2, logical_bytes: 200 * 1024 ** 2, allocated_bytes: 200 * 1024 ** 2 },
              manual_pending: { files: 3, logical_bytes: 400 * 1024 ** 2, allocated_bytes: 400 * 1024 ** 2 },
              unknown: { files: 0, logical_bytes: 0, allocated_bytes: 0 },
            },
        items: pendingItems,
        total_items: pendingItems.length,
        truncated: false,
        pending_bytes: 400 * 1024 ** 2,
        unknown_bytes: 0,
        safe_bytes: 1.2 * 1024 ** 3,
        protected_bytes: 200 * 1024 ** 2,
        pending_reclaim_estimate_bytes: 400 * 1024 ** 2,
        pending_reclaim_estimate_complete: true,
      },
    },
    last_run: lastRun,
  };
}

function storagePayload(mode: MockState["storageMode"]) {
  const staleAfter = 26 * 3600;
  if (mode === "no_report") {
    return {
      state: "no_report",
      message: "尚无存储维护快照；定时维护尚未运行",
      generated_at: null,
      age_seconds: null,
      stale_after_seconds: staleAfter,
      reasons: [],
      partial_reasons: [],
      snapshot: null,
    };
  }
  if (mode === "permission") {
    return {
      state: "permission",
      message: "当前进程无权读取存储状态快照",
      generated_at: null,
      age_seconds: null,
      stale_after_seconds: staleAfter,
      reasons: [],
      partial_reasons: [],
      snapshot: null,
    };
  }
  if (mode === "invalid") {
    return {
      state: "invalid",
      message: "存储状态快照内容不符合约定格式",
      generated_at: null,
      age_seconds: null,
      stale_after_seconds: staleAfter,
      reasons: [],
      partial_reasons: [],
      snapshot: null,
    };
  }
  if (mode === "stale") {
    return {
      state: "stale",
      message: "快照已过期，定时维护可能未运行",
      generated_at: new Date(Date.now() - 30 * 3600 * 1000).toISOString(),
      age_seconds: 30 * 3600,
      stale_after_seconds: staleAfter,
      reasons: [],
      partial_reasons: [],
      snapshot: storageSnapshot("normal"),
    };
  }
  const snapshot = storageSnapshot(mode);
  const messages = {
    normal: "存储占用在预算内",
    warn: "存储占用需要关注",
    blocked: "存储门禁已阻断新的维护操作",
    partial: "存储占用需要关注",
    unknown: "存储占用需要关注",
    failed: "存储门禁已阻断新的维护操作",
    protected: "存储占用在预算内",
    telemetry: "存储占用需要关注",
  };
  const state =
    mode === "partial" || mode === "unknown" || mode === "telemetry"
      ? "warn"
      : mode === "failed"
        ? "blocked"
        : mode === "protected"
          ? "normal"
          : mode;
  return {
    state,
    message: messages[mode],
    generated_at: snapshot.generated_at,
    age_seconds: 30,
    stale_after_seconds: staleAfter,
    reasons: snapshot.reasons,
    partial_reasons: snapshot.partial_reasons,
    snapshot,
  };
}

async function installApi(page: Page) {
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;

    if (path === "/api/auth/state") {
      return json(route, {
        needs_setup: false,
        authenticated: state.authenticated,
        public_api: false,
        api_id: 0,
        app_name: "TG Copy",
      });
    }
    if (path === "/api/auth/login" && request.method() === "POST") {
      state.authenticated = true;
      return json(route, {});
    }
    if (!state.authenticated) {
      return json(route, { detail: "unauthorized" }, 401);
    }
    if (path === "/api/accounts") {
      const issueMode = state.sourceIssueMode;
      const healthA =
        issueMode === "off" ? HEALTH_A : issueMode === "empty" ? ISSUE_HEALTH_EMPTY : ISSUE_HEALTH_A;
      const healthB = issueMode === "off" ? HEALTH_B : ISSUE_HEALTH_EMPTY;
      const accounts: Record<string, unknown>[] = [
        {
          ...ACCOUNT,
          status: state.accountStatus,
          paused: false,
          last_error: "SECRET: raw exception with channel 100 and message 200",
          unreadable_sources: 0,
          health: state.accountHealthMode ? healthA : null,
        },
      ];
      if (state.accountHealthMode) {
        accounts.push({
          ...ACCOUNT,
          id: 2,
          display_name: "合成账号 B",
          phone: "+10000000002",
          status: state.accountStatus,
          paused: false,
          last_error: null,
          unreadable_sources: 0,
          health: healthB,
        });
      }
      return json(route, accounts);
    }
    const sourceIssuesMatch = path.match(/^\/api\/accounts\/(\d+)\/source-issues$/);
    if (sourceIssuesMatch) {
      state.sourceIssueRequests.push(url.searchParams);
      const accountId = Number(sourceIssuesMatch[1]);
      const mode = state.sourceIssueMode;
      if (mode === "forbidden") return json(route, { detail: "forbidden" }, 403);
      if (mode === "notfound") return json(route, { detail: "not found" }, 404);
      if (mode === "invalid") return json(route, { detail: "invalid" }, 422);
      const category = url.searchParams.get("category") ?? "active";
      const q = (url.searchParams.get("q") ?? "").toLowerCase();
      const reason = url.searchParams.get("reason") ?? "";
      const folder = url.searchParams.get("folder") ?? "";
      const limit = Number(url.searchParams.get("limit") ?? "25");
      const offset = Number(url.searchParams.get("offset") ?? "0");
      let allRows: Record<string, unknown>[] =
        accountId === 1 ? ISSUE_ROWS_A : mode === "sameName" ? ISSUE_ROWS_SAME_NAME_B : [];
      if (accountId === 1 && mode === "paged") allRows = ISSUE_ROWS_PAGED_A;
      if (mode === "empty") allRows = [];
      const inCategory = (row: Record<string, unknown>) => {
        const rowCategory = String(row.category);
        if (category === "all") return true;
        if (category === "active") return rowCategory !== "disabled";
        return rowCategory === category;
      };
      const activeCount = allRows.filter((row) => row.category !== "disabled").length;
      const unreadableCount = allRows.filter((row) => row.category === "unreadable").length;
      const summary = {
        sources_total: accountId === 1 ? 10 : 2,
        active: activeCount,
        unreadable: unreadableCount,
        read_error: allRows.filter((row) => row.category === "read_error").length,
        disabled: allRows.filter((row) => row.category === "disabled").length,
        all: allRows.length,
        sources_with_errors: activeCount,
        unreadable_sources: unreadableCount,
      };
      const matched = allRows.filter(
        (row) =>
          inCategory(row) &&
          (!q ||
            String(row.title).toLowerCase().includes(q) ||
            String(row.username ?? "").toLowerCase().includes(q)) &&
          (!reason || row.code === reason) &&
          (!folder ||
            (row.folders as { id: number }[]).some((item) => String(item.id) === folder)),
      );
      const items = matched.slice(offset, offset + limit);
      return json(route, {
        schema_version: "tgcopy-source-issues-1",
        generated_at: "2026-12-23T10:00:01Z",
        account_id: accountId,
        category,
        q: url.searchParams.get("q") ?? "",
        folder: folder ? Number(folder) : null,
        reason: reason || null,
        limit,
        offset,
        total: matched.length,
        has_more: offset + items.length < matched.length,
        summary,
        items,
      });
    }
    const sourceDetailMatch = path.match(/^\/api\/accounts\/(\d+)\/sources\/(\d+)$/);
    if (sourceDetailMatch) {
      state.sourceDetailRequests.push(url.searchParams);
      const accountId = Number(sourceDetailMatch[1]);
      const sourceId = Number(sourceDetailMatch[2]);
      const row = sourceFixtureRows(accountId, state.sourceIssueMode).find((item) => item.id === sourceId);
      if (!row) return json(route, { detail: "source not found" }, 404);
      return json(route, sourceDetailPayload(accountId, row));
    }
    const sourceListMatch = path.match(/^\/api\/accounts\/(\d+)\/sources$/);
    if (sourceListMatch) {
      state.sourceListRequests.push(url.searchParams);
      const accountId = Number(sourceListMatch[1]);
      const view = url.searchParams.get("view") ?? "all";
      const folder = Number(url.searchParams.get("folder") ?? "0");
      const status = url.searchParams.get("status") ?? "all";
      const q = (url.searchParams.get("q") ?? "").trim().toLowerCase();
      const sort = url.searchParams.get("sort") ?? "title";
      const limit = Math.min(100, Number(url.searchParams.get("limit") ?? "25"));
      const offset = Number(url.searchParams.get("offset") ?? "0");
      const all = sourceFixtureRows(accountId, state.sourceIssueMode).map(sourceListRow);
      const summary = {
        sources_total: all.length,
        unassigned: all.filter((row) => row.folders.length === 0).length,
        enabled: all.filter((row) => row.enabled).length,
        disabled: all.filter((row) => !row.enabled).length,
        unreadable: all.filter((row) => row.enabled && row.unreadable).length,
        read_error: all.filter((row) => row.enabled && !row.unreadable && row.error_code).length,
        not_joined: all.filter((row) => !row.is_member).length,
        folders: accountId === 1 ? 1 : 0,
      };
      let matched = all;
      if (view === "unassigned") matched = matched.filter((row) => row.folders.length === 0);
      if (view === "folder") matched = matched.filter((row) => row.folders.some((item) => item.id === folder));
      if (status === "enabled") matched = matched.filter((row) => row.enabled);
      if (status === "off") matched = matched.filter((row) => !row.enabled);
      if (status === "unreadable") matched = matched.filter((row) => row.enabled && row.unreadable);
      if (status === "read_error") matched = matched.filter((row) => row.enabled && !row.unreadable && row.error_code);
      if (status === "not_joined") matched = matched.filter((row) => !row.is_member);
      if (q) {
        matched = matched.filter(
          (row) =>
            String(row.id) === q ||
            row.title.toLowerCase().includes(q) ||
            (row.username ?? "").toLowerCase().includes(q),
        );
      }
      const sorted = [...matched];
      if (sort === "id") sorted.sort((a, b) => a.id - b.id);
      else if (sort === "lag") sorted.sort((a, b) => b.lag - a.lag || a.id - b.id);
      else if (sort === "updated") {
        sorted.sort(
          (a, b) => String(b.record_updated_at ?? "").localeCompare(String(a.record_updated_at ?? "")) || a.id - b.id,
        );
      } else if (sort === "synced") {
        sorted.sort(
          (a, b) => String(b.last_synced_at ?? "").localeCompare(String(a.last_synced_at ?? "")) || a.id - b.id,
        );
      } else sorted.sort((a, b) => a.title.localeCompare(b.title, "zh") || a.id - b.id);
      const items = sorted.slice(offset, offset + limit);
      return json(route, {
        schema_version: "tgcopy-source-list-1",
        generated_at: "2026-12-23T10:00:01Z",
        account_id: accountId,
        view,
        folder: view === "folder" ? folder : null,
        q: url.searchParams.get("q") ?? "",
        status,
        sort,
        limit,
        offset,
        total: matched.length,
        has_more: offset + items.length < matched.length,
        summary,
        folders: accountId === 1 ? [{ id: 10, folder_id: 100, title: "合成分组", emoticon: null }] : [],
        items,
      });
    }
    if (path === "/api/stats") {
      return json(route, {
        queue: { pending: 3, sending: 0, sent: 0, failed: 0, skipped: 0 },
        queue_median_seconds: null,
        failed_24h: state.failed24h,
        sent_24h: 0,
        success_rate_24h: null,
        series: [],
        sources: 0,
        routes: 0,
        destinations: 0,
        per_destination: [],
        recent: [],
      });
    }
    if (path === "/api/runtime-summary") {
      if (state.runtimeMode === "error") return route.fulfill({ status: 503, json: { detail: "fixture refresh failure" } });
      return json(route, runtimePayload(state.runtimeMode));
    }
    if (path === "/api/library/libraries") return json(route, { items: [LIBRARY] });
    if (path === "/api/library/libraries/1/stats") {
      return json(route, { files: { done: 42, failed: 0 }, bytes: 1048576, last_job: null, cache: {} });
    }
    if (path === "/api/library/libraries/1/watch-sources") return json(route, { items: [] });
    if (path === "/api/library/libraries/1/identity-inventory") {
      state.inventoryRequests.push(url.searchParams);
      if (state.inventoryMode === "error") {
        return json(route, { detail: "fixture inventory failure" }, 503);
      }
      const rows = state.inventoryMode === "empty" ? [] : INVENTORY_FIXTURE;
      const category = url.searchParams.get("category") ?? "";
      const reason = url.searchParams.get("reason") ?? "";
      const limit = Number(url.searchParams.get("limit") ?? "50");
      const offset = Number(url.searchParams.get("offset") ?? "0");
      const matched = rows.filter(
        (row) => (!category || row.category === category) && (!reason || row.reason === reason),
      );
      const items = matched.slice(offset, offset + limit).map(inventoryItem);
      return json(route, {
        library_id: 1,
        account_id: 1,
        read_only: true,
        remote_probe: false,
        rules_version: "identity-inventory-066",
        generated_at: "2026-12-22T12:00:00Z",
        stale: state.inventoryMode === "stale",
        total: rows.length,
        matched: matched.length,
        returned: items.length,
        limit,
        offset,
        filters: { category: category || null, reason: reason || null },
        summary: inventorySummary(rows),
        items,
      });
    }
    if (path === "/api/library/libraries/1/read-diagnostics") {
      state.diagnosticsRequests.push(url.searchParams);
      if (state.diagnosticsMode === "error") {
        return json(route, { detail: "fixture diagnostics failure" }, 503);
      }
      const scope =
        state.diagnosticsMode === "mismatch"
          ? { library_id: 1, account_id: 2 }
          : { library_id: 1, account_id: 1 };
      const now = "2026-12-22T12:00:00Z";
      const mode = state.diagnosticsMode;
      const empty = mode === "empty";
      // Histogram-consistent fixtures shared with backend
      // test_library_read_diagnostics_066.py (same compositions and numbers):
      // - overflowP95: 94 samples in the 50 ms bucket + 6 overflow, n=100
      // - overflowBoth: 40 samples in the 200 ms bucket + 60 overflow, n=100
      // - boundary60000: 20 samples in the 60000 ms bucket, n=20
      const histogramOverflow = mode === "overflowP95" || mode === "overflowBoth";
      return json(route, {
        scope,
        process_local: true,
        shared_across_workers: false,
        coverage:
          empty || histogramOverflow || mode === "boundary60000"
            ? "full"
            : mode === "lossDropped"
              ? "unknown"
              : "partial",
        coverage_reason:
          mode === "data"
            ? "scope_evicted_in_window"
            : mode === "lossDropped"
              ? "loss_records_dropped_in_window"
              : null,
        active_untracked_requests: 0,
        tracked: mode !== "lossDropped",
        evicted_scopes: mode === "data" ? 1 : 0,
        untracked_requests: mode === "overflowP95" ? 2 : 0,
        scope_evicted_in_window: mode === "data" ? 1 : 0,
        scope_untracked_in_window: 0,
        process_history: {
          evicted_scopes: mode === "data" ? 1 : 0,
          untracked_requests: mode === "overflowP95" ? 2 : 0,
          loss_records_dropped: mode === "lossDropped" ? 1 : 0,
          since: now,
        },
        observed_since: now,
        updated_at: now,
        window_seconds: 86400,
        summary: empty
          ? {
              media_requests: 0,
              started_in_window: 0,
              settled_in_window: 0,
              settled_from_outside_window: 0,
              active: 0,
              completed: 0,
              cancelled: 0,
              failed: 0,
              rejected_requests: 0,
              metadata_only_requests: 0,
              webdav_metadata_requests: 0,
              bytes_sent: 0,
              bytes_expected: 0,
              reader_bytes: 0,
              upstream_media_bytes: 0,
              metadata_calls: 0,
              telegram_metadata_calls: 0,
              touched_parts: 0,
              legacy_touched_parts: 0,
              identity_lock_calls: 0,
              cache: { hits: 0, misses: 0, coalesced: 0, bypasses: 0 },
              cache_hits_with_identity_rpc: 0,
              cache_hits_without_identity_rpc: 0,
              first_byte_ms: { samples: 0, p50: null, p95: null, method: "fixed-histogram-upper-bound", p50_overflow: false, p95_overflow: false, overflow_samples: 0 },
              server_first_body_ms: { samples: 0, p50: null, p95: null, method: "fixed-histogram-upper-bound", p50_overflow: false, p95_overflow: false, overflow_samples: 0 },
              reader_first_chunk_ms: { samples: 0, p50: null, p95: null, method: "fixed-histogram-upper-bound", p50_overflow: false, p95_overflow: false, overflow_samples: 0 },
              last_media_at: null,
              last_metadata_at: null,
              last_error: null,
            }
          : mode === "overflowP95"
            ? {
                media_requests: 100,
                started_in_window: 100,
                settled_in_window: 100,
                settled_from_outside_window: 0,
                active: 0,
                completed: 100,
                cancelled: 0,
                failed: 0,
                rejected_requests: 0,
                metadata_only_requests: 0,
                webdav_metadata_requests: 0,
                bytes_sent: 102400,
                bytes_expected: 102400,
                reader_bytes: 102400,
                upstream_media_bytes: 102400,
                metadata_calls: 0,
                telegram_metadata_calls: 0,
                touched_parts: 100,
                legacy_touched_parts: 0,
                identity_lock_calls: 0,
                cache: { hits: 0, misses: 0, coalesced: 0, bypasses: 0 },
                cache_hits_with_identity_rpc: 0,
                cache_hits_without_identity_rpc: 0,
                first_byte_ms: { samples: 100, p50: 50, p95: 60001, method: "fixed-histogram-overflow", p50_overflow: false, p95_overflow: true, overflow_samples: 6 },
                server_first_body_ms: { samples: 100, p50: 50, p95: 60001, method: "fixed-histogram-overflow", p50_overflow: false, p95_overflow: true, overflow_samples: 6 },
                reader_first_chunk_ms: { samples: 100, p50: 50, p95: 60001, method: "fixed-histogram-overflow", p50_overflow: false, p95_overflow: true, overflow_samples: 6 },
                last_media_at: now,
                last_metadata_at: null,
                last_error: null,
              }
            : mode === "overflowBoth"
              ? {
                  media_requests: 100,
                  started_in_window: 100,
                  settled_in_window: 100,
                  settled_from_outside_window: 0,
                  active: 0,
                  completed: 100,
                  cancelled: 0,
                  failed: 0,
                  rejected_requests: 0,
                  metadata_only_requests: 0,
                  webdav_metadata_requests: 0,
                  bytes_sent: 102400,
                  bytes_expected: 102400,
                  reader_bytes: 102400,
                  upstream_media_bytes: 102400,
                  metadata_calls: 0,
                  telegram_metadata_calls: 0,
                  touched_parts: 100,
                  legacy_touched_parts: 0,
                  identity_lock_calls: 0,
                  cache: { hits: 0, misses: 0, coalesced: 0, bypasses: 0 },
                  cache_hits_with_identity_rpc: 0,
                  cache_hits_without_identity_rpc: 0,
                  first_byte_ms: { samples: 100, p50: 60001, p95: 60001, method: "fixed-histogram-overflow", p50_overflow: true, p95_overflow: true, overflow_samples: 60 },
                  server_first_body_ms: { samples: 100, p50: 60001, p95: 60001, method: "fixed-histogram-overflow", p50_overflow: true, p95_overflow: true, overflow_samples: 60 },
                  reader_first_chunk_ms: { samples: 100, p50: 60001, p95: 60001, method: "fixed-histogram-overflow", p50_overflow: true, p95_overflow: true, overflow_samples: 60 },
                  last_media_at: now,
                  last_metadata_at: null,
                  last_error: null,
                }
              : mode === "boundary60000"
                ? {
                    media_requests: 20,
                    started_in_window: 20,
                    settled_in_window: 20,
                    settled_from_outside_window: 0,
                    active: 0,
                    completed: 20,
                    cancelled: 0,
                    failed: 0,
                    rejected_requests: 0,
                    metadata_only_requests: 0,
                    webdav_metadata_requests: 0,
                    bytes_sent: 20480,
                    bytes_expected: 20480,
                    reader_bytes: 20480,
                    upstream_media_bytes: 20480,
                    metadata_calls: 0,
                    telegram_metadata_calls: 0,
                    touched_parts: 20,
                    legacy_touched_parts: 0,
                    identity_lock_calls: 0,
                    cache: { hits: 0, misses: 0, coalesced: 0, bypasses: 0 },
                    cache_hits_with_identity_rpc: 0,
                    cache_hits_without_identity_rpc: 0,
                    first_byte_ms: { samples: 20, p50: 60000, p95: 60000, method: "fixed-histogram-upper-bound", p50_overflow: false, p95_overflow: false, overflow_samples: 0 },
                    server_first_body_ms: { samples: 20, p50: 60000, p95: 60000, method: "fixed-histogram-upper-bound", p50_overflow: false, p95_overflow: false, overflow_samples: 0 },
                    reader_first_chunk_ms: { samples: 20, p50: 60000, p95: 60000, method: "fixed-histogram-upper-bound", p50_overflow: false, p95_overflow: false, overflow_samples: 0 },
                    last_media_at: now,
                    last_metadata_at: null,
                    last_error: null,
                  }
                : {
              media_requests: 7,
              started_in_window: 7,
              settled_in_window: 7,
              settled_from_outside_window: 0,
              active: 0,
              completed: 6,
              cancelled: 1,
              failed: 0,
              rejected_requests: 1,
              metadata_only_requests: 2,
              webdav_metadata_requests: 2,
              bytes_sent: 300,
              bytes_expected: 300,
              reader_bytes: 300,
              upstream_media_bytes: 200,
              metadata_calls: 1,
              telegram_metadata_calls: 1,
              touched_parts: 4,
              legacy_touched_parts: 1,
              identity_lock_calls: 1,
              cache: { hits: 2, misses: 1, coalesced: 1, bypasses: 0 },
              cache_hits_with_identity_rpc: 1,
              cache_hits_without_identity_rpc: 1,
              first_byte_ms: { samples: 3, p50: null, p95: null, method: "fixed-histogram-upper-bound", p50_overflow: false, p95_overflow: false, overflow_samples: 0 },
              server_first_body_ms: { samples: 3, p50: null, p95: null, method: "fixed-histogram-upper-bound", p50_overflow: false, p95_overflow: false, overflow_samples: 0 },
              reader_first_chunk_ms: { samples: 3, p50: null, p95: null, method: "fixed-histogram-upper-bound", p50_overflow: false, p95_overflow: false, overflow_samples: 0 },
              last_media_at: now,
              last_metadata_at: now,
              last_error: "invalid_range",
            },
        recent: empty
          ? []
          : [
              {
                id: 1,
                started_at: now,
                finished_at: now,
                kind: "range",
                source: "webdav",
                range_start: 0,
                range_end: 99,
                status: "complete",
                sent_bytes: 100,
                expected_bytes: 100,
                reader_bytes: 100,
                upstream_bytes: 100,
                metadata_calls: 0,
                touched_parts: 2,
                legacy_touched_parts: 1,
                identity_lock_calls: 1,
                cache_hits: 1,
                cache_misses: 0,
                cache_coalesced: 0,
                cache_bypasses: 0,
                cache_hits_with_identity_rpc: 1,
                cache_hits_without_identity_rpc: 0,
                first_byte_ms: 10,
                preflight_ms: 2,
                identity_lock_ms: 3,
                server_first_body_ms: 10,
                reader_first_chunk_ms: 4,
                error_code: null,
              },
              {
                id: 2,
                started_at: now,
                finished_at: now,
                kind: "range",
                source: "webdav",
                range_start: 100,
                range_end: 199,
                status: "failed",
                sent_bytes: 0,
                expected_bytes: 100,
                reader_bytes: 0,
                upstream_bytes: 0,
                metadata_calls: 0,
                touched_parts: 2,
                legacy_touched_parts: 0,
                identity_lock_calls: 0,
                cache_hits: 0,
                cache_misses: 1,
                cache_coalesced: 0,
                cache_bypasses: 0,
                cache_hits_with_identity_rpc: 0,
                cache_hits_without_identity_rpc: 0,
                first_byte_ms: null,
                preflight_ms: null,
                identity_lock_ms: null,
                server_first_body_ms: null,
                reader_first_chunk_ms: null,
                error_code: "invalid_range",
              },
              ...Array.from({ length: 4 }, (_, index) => ({
                id: 3 + index,
                started_at: now,
                finished_at: now,
                kind: "range",
                source: "webdav",
                range_start: (3 + index) * 100,
                range_end: (3 + index) * 100 + 99,
                status: "complete",
                sent_bytes: 100,
                expected_bytes: 100,
                reader_bytes: 100,
                upstream_bytes: 100,
                metadata_calls: 0,
                touched_parts: 1,
                legacy_touched_parts: 0,
                identity_lock_calls: 0,
                cache_hits: 1,
                cache_misses: 0,
                cache_coalesced: 0,
                cache_bypasses: 0,
                cache_hits_with_identity_rpc: 0,
                cache_hits_without_identity_rpc: 1,
                first_byte_ms: 10,
                preflight_ms: 1,
                identity_lock_ms: 0,
                server_first_body_ms: 10,
                reader_first_chunk_ms: 3,
                error_code: null,
              })),
            ],
        technical: {
          planner_engine: "python",
          range_planning: "local-first",
          cache_namespace: "library/1/account/1/version/...",
          metadata_cache: "MessageCache",
          coalescing: "ChunkCache singleflight",
          diagnostics_window: "rolling-24h",
          diagnostics_bucket_seconds: "300",
        },
        limits: {
          max_scopes: 64,
          max_recent: 20,
          max_age_seconds: 86400,
          bucket_seconds: 300,
          buckets: 288,
          max_loss_scopes: 128,
        },
      });
    }

    if (path === "/api/library/libraries/1/archive-receipts") {
      const category = url.searchParams.get("category");
      const sourceId = url.searchParams.get("source_id");
      const hours = Number(url.searchParams.get("hours") ?? "168");
      const limit = Number(url.searchParams.get("limit") ?? "20");
      const offset = Number(url.searchParams.get("offset") ?? "0");
      const filtered = ARCHIVE_ITEMS.filter(
        (item) =>
          (!category || item.source_category === category) &&
          (!sourceId || item.source_id === Number(sourceId)),
      );
      const items = filtered.slice(offset, offset + limit);
      const pendingApplicable = !category || category === "fail";
      return json(route, {
        library_id: 1,
        generated_at: new Date().toISOString(),
        items,
        total: filtered.length,
        shown: items.length,
        truncated: filtered.length > offset + items.length,
        sources: ARCHIVE_SOURCES,
        pending_files: pendingApplicable ? 1 : null,
        pending_bytes: pendingApplicable ? 10 : null,
        pending_unknown: false,
        pending_state: pendingApplicable ? "complete" : "unknown",
        window_hours: hours,
        source_filter: sourceId ? Number(sourceId) : null,
        category_filter: category,
        has_more: filtered.length > offset + items.length,
        next_anchor_id:
          filtered.length > offset + items.length && items.length
            ? items[items.length - 1].job.id
            : null,
        query_complete: true,
        pending_scan: {
          state: pendingApplicable ? "complete" : "unknown",
          entries_seen: pendingApplicable ? 1 : 0,
          entry_budget: 4096,
          source_limit: 8,
          sources_scanned: pendingApplicable ? 1 : 0,
          sources_skipped: 0,
          cache_hits: 0,
          max_cache_age_seconds: pendingApplicable ? 0 : null,
          time_budget_ms: 1500,
          truncated: false,
        },
      });
    }
    if (path === "/api/library/entries") {
      const q = (url.searchParams.get("q") ?? "").toLowerCase();
      const status = url.searchParams.get("status_filter") ?? "";
      const kind = url.searchParams.get("media_kind") ?? "";
      const sort = url.searchParams.get("sort") ?? "name";
      const offset = Number(url.searchParams.get("offset") ?? "0");
      const limit = Number(url.searchParams.get("limit") ?? "100");
      const filtered = ENTRIES.filter(
        (row) =>
          (!q || row.rel_path.toLowerCase().includes(q) || row.name.toLowerCase().includes(q)) &&
          (!status || row.status === status) &&
          (!kind || row.media_kind === kind),
      );
      const sorted = [...filtered].sort((a, b) => {
        if (sort === "size") return b.size - a.size;
        if (sort === "recent") return b.uploaded_at.localeCompare(a.uploaded_at);
        return a.rel_path.localeCompare(b.rel_path);
      });
      return json(route, {
        total: sorted.length,
        items: sorted.slice(offset, offset + limit),
      });
    }
    const entryVerify = path.match(/^\/api\/library\/entries\/(\d+)\/verify$/);
    if (entryVerify && request.method() === "POST") {
      state.verifyRequests.push(url.searchParams);
      return json(route, job(4242));
    }
    const entryMatch = path.match(/^\/api\/library\/entries\/(\d+)$/);
    if (entryMatch) {
      const id = Number(entryMatch[1]);
      if (request.method() === "DELETE") return json(route, {});
      let found = ENTRIES.find((row) => row.id === id);
      if (found && id === 3 && state.entry3Storage) {
        found = { ...found, storage: { ...found.storage, ...state.entry3Storage } };
      }
      return found ? json(route, found) : json(route, { detail: "entry not found" }, 404);
    }
    if (path === "/api/library/jobs") {
      state.jobsRequests.push(url.searchParams);
      const offset = Number(url.searchParams.get("offset") ?? "0");
      const anchor = Number(url.searchParams.get("anchor_id") ?? "0");
      const status = url.searchParams.get("status") ?? "";
      const kind = url.searchParams.get("kind") ?? "";
      const items = listJobs(offset, anchor, status, kind);
      return json(route, {
        items,
        total: matchingJobs(status, kind).length,
        limit: 50,
        offset,
      });
    }

    if (path === "/api/deliveries") {
      state.deliveryListRequests.push(url.searchParams);
      const accountId = url.searchParams.get("account_id");
      const sourceId = url.searchParams.get("source_id");
      // Source filtering is pushed down server-side; legacy rows without a
      // recorded source stay in the account-wide history, not in this list.
      let items = accountId === "2" ? [DELIVERY_B] : [DELIVERY];
      if (sourceId && !(accountId === "1" && sourceId === "11")) items = [];
      return json(route, { items, has_more: false, total: items.length });
    }
    const deliveryMatch = path.match(/^\/api\/deliveries\/(\d+)$/);
    if (deliveryMatch) {
      state.deliveryRequests.push(url.searchParams);
      const id = Number(deliveryMatch[1]);
      const accountId = url.searchParams.get("account_id");
      if (id === 101) {
        if (accountId !== "1") return json(route, { detail: "投递不属于当前账号" }, 403);
        return json(route, { ...DELIVERY, id: 101, status: "failed", attempts: 8, error: "FLOOD_WAIT: 需等待 5s", preview: "测试投递" });
      }
      if (id === 202) {
        if (accountId !== "2") return json(route, { detail: "投递不属于当前账号" }, 403);
        return json(route, DELIVERY_B);
      }
      return json(route, { detail: "投递不存在" }, 404);
    }
    if (path === "/api/deliveries/reasons") {
      return json(route, { days: 7, total: 0, items: [] });
    }
    if (path === "/api/folders") {
      const accountId = url.searchParams.get("account_id");
      return json(route, accountId === "1" ? [ISSUE_FOLDER] : []);
    }
    if (path === "/api/sources") {
      const accountId = url.searchParams.get("account_id");
      return json(route, accountId === "1" ? [ISSUE_SOURCE_11, ISSUE_SOURCE_12, ISSUE_SOURCE_14] : []);
    }
    if (path === "/api/routes") {
      const accountId = url.searchParams.get("account_id");
      return json(route, accountId === "1" ? ISSUE_ROUTES : []);
    }
    if (path === "/api/backfills") {
      return json(route, { items: [] });
    }
    if (path === "/api/destinations") {
      return json(route, [
        {
          id: 10,
          channel_id: 9001,
          title: "测试频道",
          username: null,
          can_post: true,
          slowmode_seconds: 0,
          last_synced_at: null,
          last_error: null,
          last_audit_at: null,
          audit: null,
          stats: null,
        },
      ]);
    }
    if (path === "/api/routes/7") {
      return json(route, ROUTE_DETAIL);
    }

    const lifecycleMatch = path.match(/^\/api\/library\/jobs\/(\d+)\/lifecycle$/);
    if (lifecycleMatch) {
      return json(route, lifecyclePayload(Number(lifecycleMatch[1])));
    }
    const jobMatch = path.match(/^\/api\/library\/jobs\/(\d+)$/);
    if (jobMatch) {
      const id = Number(jobMatch[1]);
      if (id === 4242) {
        return json(
          route,
          job(4242, {
            kind: "qb-handoff",
            torrent_hash_short: "0123456789ab",
            torrent_name: "SYNTH-001",
            torrent_size: 1048576,
            added_on: 1700000000,
            completed_at: 1700003600,
            handoff_at: 1700003600,
            count: null,
          }),
        );
      }
      if (id === 137) return json(route, job(137));
      if (id === 9001) {
        return json(
          route,
          archiveJob(9001, { deleted: 24, total: 24, state: "complete" }),
        );
      }
      return json(route, { detail: "job not found" }, 404);
    }

    if (path === "/api/auth/totp") {
      return json(route, { enabled: false, pending: false });
    }
    if (path === "/api/settings") {
      return json(route, {
        proxy: { mode: "none", host: "", port: 0, username: "", password_set: false, secret_set: false },
        api: { api_id: 0, public_api: false },
        transfer: {
          upload_streams: 1,
          download_streams: 1,
          download_gate: 1,
          premium_upload_streams: 1,
          premium_download_streams: 1,
          premium_download_gate: 1,
          stream_transfers: false,
          catchup_interval: 60,
          folder_sync_interval: 300,
          destination_sync_interval: 300,
          per_dest_rate: 0,
          per_account_rate: 0,
          max_attempts: 3,
          worker_concurrency: 1,
          dedupe_window_days: 7,
        },
        env_proxy: false,
      });
    }
    if (path === "/api/system/info") {
      const now = Date.now();
      return json(route, {
        version: "0.1.52",
        python: "3.12.3",
        platform: "Linux",
        started_at: new Date(now - 3600 * 1000).toISOString(),
        uptime_seconds: 3600,
        data_dir: "/data",
        database: { url: "sqlite:////data/tgcopy.db", file: "tgcopy.db", size_bytes: 101 * 1024 ** 2, server: false },
        disk: { total_bytes: 64 * 1024 ** 3, free_bytes: 20 * 1024 ** 3, used_bytes: 44 * 1024 ** 3, percent: 68.75, tone: "ok" },
        counts: { accounts: 1, sources: 1, destinations: 1, routes: 1, deliveries: 1, pending: 0 },
        instance: { lock: "owned", owner: "prod", multi_instance_allowed: false },
        api: { api_id: 0, public_api: false },
        maintenance: { last_run: new Date(now - 86400 * 1000).toISOString(), removed: { deliveries: 0 } },
        backups: {
          last_run: new Date(now - 3600 * 1000).toISOString(),
          last_file: "tgcopy-20261224-000000.db",
          last_error: null,
          total_bytes: 300 * 1024 ** 2,
        },
      });
    }
    if (path === "/api/system/backups") {
      return json(route, {
        folder: "/data/backups",
        enabled: true,
        interval: 86400,
        keep: 3,
        total_bytes: 300 * 1024 ** 2,
        items: [
          {
            name: "tgcopy-20261224-000000.db",
            bytes: 97 * 1024 ** 2,
            at: new Date(Date.now() - 3600 * 1000).toISOString(),
          },
        ],
        state: {
          last_run: new Date(Date.now() - 3600 * 1000).toISOString(),
          last_file: "tgcopy-20261224-000000.db",
          last_error: null,
          removed: [],
        },
      });
    }
    if (path === "/api/system/storage-policy") {
      return json(route, storagePayload(state.storageMode));
    }
    return json(route, { detail: "not found" }, 404);
  });
}

test.beforeEach(async ({ page }) => {
  state.authenticated = true;
  state.jobsRequests = [];
  state.verifyRequests = [];
  state.deliveryRequests = [];
  state.deliveryListRequests = [];
  state.entry3Storage = null;
  state.sourceIssueMode = "off";
  state.sourceIssueRequests = [];
  state.sourceListRequests = [];
  state.sourceDetailRequests = [];
  state.storageMode = "normal";
  state.failed24h = 0;
  state.accountStatus = "online";
  state.accountHealthMode = false;
  state.runtimeMode = "fresh";
  state.reviewMode = "fresh";
  state.diagnosticsMode = "empty";
  state.diagnosticsRequests = [];
  state.inventoryMode = "data";
  state.inventoryRequests = [];
  await installApi(page);
});

test("library review media card is compact, expandable and honest about unknown occupancy", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/library");
  const card = page.getByTestId("review-media-card");
  await expect(card).toContainText("采样正常");
  await expect(card).toContainText("5");
  await expect(card).toContainText("5 个视频文件");
  await expect(card).toContainText("元数据缺失 2");
  await expect(card).toContainText("原因未定 2");
  await expect(card).toContainText("独占物理占用 未知");
  await expect(card).toContainText("逻辑大小 16.6 GiB");
  await card.getByText("查看复核媒体").click();
  await expect(card).toContainText("r0a1b2c3d4e5f");
  await expect(card).toContainText("元数据缺失");
  await card.locator("#review-item-r0a1b2c3d4e5f > summary").click();
  await expect(card).toContainText("脱敏目录 ID；未绑定可操作媒体身份");
  await expect(card).toContainText("任务链已关联");
  await expect(card).toContainText("需要补充可靠元数据来源");
  await expect(card).toContainText("仅诊断 · 当次扫描时源文件可见 · 未确认清理");
  await page.screenshot({ path: testInfo.outputPath("review-diagnostics-1440.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 900 });
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("review-diagnostics-390.png"), fullPage: true });

  await page.setViewportSize({ width: 320, height: 900 });
  const overflow320 = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow320).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("review-diagnostics-320.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 900 });

  await card.getByRole("button", { name: /原因未定 1/ }).click();
  await expect(card.locator("#review-item-r1b2c3d4e5f6a > summary")).toBeVisible();
  await expect(card.locator("#review-item-r0a1b2c3d4e5f")).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("review-filter-390.png"), fullPage: true });

  await page.goto("/library?review=r0a1b2c3d4e5f");
  const linkedCard = page.getByTestId("review-media-card");
  await expect(linkedCard.locator("#review-item-r0a1b2c3d4e5f")).toHaveAttribute("open", "");
  await expect(linkedCard).toContainText("需要补充可靠元数据来源");
  await page.screenshot({ path: testInfo.outputPath("review-deeplink-390.png"), fullPage: true });

  state.reviewMode = "zero";
  await page.goto("/library");
  await expect(card).toContainText("0");
  await expect(card).toContainText("当前没有可展示的复核媒体");

  state.reviewMode = "partial";
  await page.reload();
  await expect(card).toContainText("部分可用");
  await expect(card).toContainText("分类不可用");
  await expect(card).toContainText("扫描不完整");

  state.reviewMode = "partial";
  state.runtimeMode = "stale";
  await page.reload();
  await expect(card).toContainText("部分可用");
  await expect(card).toContainText("数据已过期");
  await page.screenshot({ path: testInfo.outputPath("review-media-partial-stale-390.png"), fullPage: true });
});

test("archive receipts stay compact, filter by source, and link to the real job", async ({ page }, testInfo) => {
  await page.goto("/library");
  const card = page.getByTestId("archive-receipts-card");
  await expect(card).toContainText("本地待归档 1 个");
  await card.getByText("查看失败媒体归档回执").click();
  await expect(card).toContainText("job #9001");
  await expect(card).toContainText("历史策略未知");
  await page.screenshot({ path: testInfo.outputPath("archive-receipts-1440.png"), fullPage: true });

  await page.setViewportSize({ width: 390, height: 900 });
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);
  await card.getByLabel("归档来源类别").selectOption("finish");
  await expect(card).toContainText("job #9003");
  await expect(card).not.toContainText("job #9001");
  await page.screenshot({ path: testInfo.outputPath("archive-filter-390.png"), fullPage: true });

  await card.getByLabel("归档来源类别").selectOption("fail");
  await expect(card).toContainText("job #9001");
  await card.getByText("job #9001").click();
  await card.getByRole("link", { name: "查看真实任务历史 #9001" }).click();
  await expect(page.getByText("已定位任务 #9001")).toBeVisible();
  await expect(page).toHaveURL(/job=9001/);
});

test("login form reaches the synthetic library", async ({ page }, testInfo) => {
  state.authenticated = false;
  await page.goto("/library");
  await expect(page.getByRole("heading", { name: "登录控制台" })).toBeVisible();
  await page.getByRole("textbox", { name: "密码" }).fill("correct-horse-battery");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });
  await page.screenshot({ path: testInfo.outputPath("login-to-library.png"), fullPage: true });
});

test("job pagination keeps a frozen anchor and reports the total", async ({ page }) => {
  await page.goto("/library");
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible();
  await page.getByRole("tab", { name: /任务/ }).click();
  await expect(page.getByText(/共 137 个任务.*第 1\/3 页/)).toBeVisible();
  await page.getByRole("button", { name: "下一页" }).click();
  await expect(page.getByText(/共 137 个任务.*第 2\/3 页/)).toBeVisible();

  const pageTwo = state.jobsRequests.at(-1);
  expect(pageTwo?.get("offset")).toBe("50");
  expect(pageTwo?.get("anchor_id")).toBe("137");
  await expect(page.getByText("87", { exact: false }).first()).toBeVisible();
});

test("job status and kind filters are URL state and clear back to the full list", async ({ page }, testInfo) => {
  await page.goto("/library?status=done&kind=upload");
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible();
  await page.getByRole("tab", { name: /任务/ }).click();
  await expect(page.getByText(/筛选后 11 个/)).toBeVisible();
  await expect(page.getByText(/筛选后共 11 个任务.*第 1\/1 页/)).toBeVisible();
  expect(state.jobsRequests.at(-1)?.get("status")).toBe("done");
  expect(state.jobsRequests.at(-1)?.get("kind")).toBe("upload");

  await page.getByLabel("状态筛选").selectOption("failed");
  await expect(page.getByText(/筛选后 12 个/)).toBeVisible();
  expect(state.jobsRequests.at(-1)?.get("status")).toBe("failed");
  expect(state.jobsRequests.at(-1)?.get("kind")).toBe("upload");

  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(page.getByText(/共 137 个任务.*第 1\/3 页/)).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("filters-1440.png"), fullPage: true });
});

test("deep link remains visible when filters exclude it", async ({ page }) => {
  await page.goto("/library?job=4242&status=failed&kind=upload");
  await expect(page.getByText("已定位任务 #4242")).toBeVisible();
  await expect(page.getByText("它不在当前筛选结果中")).toBeVisible();
  await expect(page.getByText(/筛选后共 12 个任务/)).toBeVisible();
});

test("deep link opens a task outside page one and shows bounded qB origin", async ({ page }, testInfo) => {
  await page.goto("/library?job=4242");
  await expect(page.getByText("已定位任务 #4242")).toBeVisible();
  await expect(page.getByText("qB 0123456789ab · SYNTH-001")).toBeVisible();
  await expect(page.getByText(/下载完成 \d{4}\//).first()).toBeVisible();
  await expect(page.getByText("清理记录 24/24 · 源已删除")).toBeVisible();
  await expect(page.getByText("生命周期时间线")).toBeVisible();
  await expect(page.getByText("快照新鲜")).toBeVisible();
  await expect(page.getByText("Amane 整理已确认", { exact: true })).toBeVisible();
  await expect(page.getByText("已接单已确认", { exact: true })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("deep-link-origin.png"), fullPage: true });
});

test("deep link reports invalid and missing tasks without crashing", async ({ page }) => {
  await page.goto("/library?job=abc");
  await expect(page.getByText("任务链接无效")).toBeVisible();

  await page.goto("/library?job=9999");
  await expect(page.getByText(/任务 #9999/)).toBeVisible();
  await expect(page.getByText(/job not found/)).toBeVisible();
});

test("content search handles literal text, filters, sort and compact file detail", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/library");
  await page.getByRole("tab", { name: /内容/ }).click();
  await expect(page.getByText("共 5 条", { exact: true })).toBeVisible();

  const search = page.getByRole("textbox", { name: "搜索文件" });
  await search.fill("100%_done");
  await expect(page.getByText("匹配 1 条")).toBeVisible();
  await expect(page.locator("table").getByText("Shows/Alpha/100%_done.mkv")).toBeVisible();

  await search.fill("%");
  await expect(page.getByText("匹配 1 条")).toBeVisible();
  await search.fill("_");
  await expect(page.getByText("匹配 2 条")).toBeVisible();
  await search.fill("第01集");
  await expect(page.getByText("匹配 1 条")).toBeVisible();
  await expect(page.locator("table").getByText("Shows/中文/第01集.ass")).toBeVisible();
  await search.fill("a\\b");
  await expect(page.getByText("匹配 1 条")).toBeVisible();
  await expect(page.locator("table").getByText("Shows/Beta/a\\b.mkv")).toBeVisible();

  await page.getByRole("button", { name: "清空筛选" }).click();
  await expect(page.getByText("共 5 条", { exact: true })).toBeVisible();
  await page.getByLabel("按媒体类型筛选").selectOption("subtitle");
  await expect(page.getByText("匹配 1 条")).toBeVisible();
  await page.getByLabel("按媒体类型筛选").selectOption("video");
  await page.getByLabel("排序方式").selectOption("size");
  await expect(page.locator("tbody tr").first()).toContainText("Shows/Alpha/100%_done.mkv");

  const row = page.locator("tbody tr", { hasText: "Shows/Alpha/100%_done.mkv" });
  await row.getByTitle("文件详情").click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("文件详情");
  await expect(dialog).toContainText("Shows/Alpha/100%_done.mkv");
  await expect(dialog).toContainText("Job #4242");
  await expect(dialog).toContainText("2");
  await page.screenshot({ path: testInfo.outputPath("content-search-detail-1440.png"), fullPage: true });
  await page.getByRole("button", { name: "关闭" }).click();

  await page.goto("/library?file=3");
  await expect(page).toHaveURL(/file=3/);
  await expect(page.locator('[role="tab"][aria-selected="true"]')).toContainText("内容");
  await expect(page.getByRole("dialog")).toContainText("第01集.ass");

  for (const width of [320, 390, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/library");
    await page.getByRole("tab", { name: /内容/ }).click();
    await expect(page.getByText("共 5 条", { exact: true })).toBeVisible();
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow, `content overflow at ${width}px`).toBeLessThanOrEqual(1);
    await page.screenshot({
      path: testInfo.outputPath(`content-search-${width}.png`),
      fullPage: true,
    });
  }
});

test("verification detail keeps historical full evidence after a later failure and restricts missing source", async ({ page }, testInfo) => {
  state.entry3Storage = {
    remote_state: "checked_failed",
    content_state: "full_match",
    source_available: false,
    available_verify_modes: ["size"],
    latest_check: {
      ...VERIFIED_CHECK,
      id: 4345,
      result: "failed",
      mode: "size",
      error_category: "metadata",
      error_message: "远端元数据检查失败，请稍后重试",
      bytes_checked: 0,
      finished_at: "2026-01-03T03:04:05Z",
    },
    latest_success: { ...VERIFIED_CHECK, id: 4344, mode: "full", bytes_checked: 500 },
    latest_metadata_success: { ...VERIFIED_CHECK, id: 4344, mode: "full", bytes_checked: 500 },
    latest_content_success: { ...VERIFIED_CHECK, id: 4344, mode: "full", bytes_checked: 500 },
    current_content_success: { ...VERIFIED_CHECK, id: 4344, mode: "full", bytes_checked: 500 },
  };
  await page.setViewportSize({ width: 320, height: 760 });
  await page.goto("/library?lib=1&file=3");
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("最近一次检查失败（历史成功记录见下）");
  await expect(dialog).toContainText("完整哈希一致");
  await expect(dialog).toContainText("本次失败；曾于");
  await expect(dialog).toContainText("不可用（仅支持远端元数据检查）");
  await expect(dialog.locator('option[value="sample"]')).toBeDisabled();
  await expect(dialog.locator('option[value="full"]')).toBeDisabled();
  expect(await dialog.locator("select").inputValue()).toBe("size");
  await dialog.getByRole("button", { name: "检查远端" }).click();
  await expect.poll(() => state.verifyRequests.at(-1)?.get("verify_mode")).toBe("size");
  expect(state.verifyRequests.at(-1)?.get("library_id")).toBe("1");
  await page.screenshot({
    path: testInfo.outputPath("content-verify-failed-history-320.png"),
    fullPage: true,
  });
});

test("remote identity and trusted hash keep remote full available after source removal", async ({ page }, testInfo) => {
  state.entry3Storage = {
    remote_state: "checked_failed",
    content_state: "full_match",
    source_available: false,
    trusted_hash_available: true,
    identity_state: "confirmed",
    hash_source: "trusted_hash_vs_remote",
    available_verify_modes: ["size", "full"],
    manifest_state: "sent",
    manifest: {
      state: "sent",
      generation: 2,
      uuid: "abcdef12-1234-4234-8234-123456789abc",
      size: 1500,
      created_at: "2026-01-04T03:03:00Z",
      message_id: 900003,
      document_id: 900103,
    },
    latest_check: {
      ...VERIFIED_CHECK,
      id: 4346,
      result: "failed",
      mode: "full",
      error_category: "metadata",
      error_message: "远端元数据检查失败，请稍后重试",
      bytes_checked: 0,
      finished_at: "2026-01-04T03:04:05Z",
    },
    latest_success: { ...VERIFIED_CHECK, id: 4344, mode: "full", bytes_checked: 500 },
    latest_metadata_success: { ...VERIFIED_CHECK, id: 4344, mode: "full", bytes_checked: 500 },
    latest_content_success: { ...VERIFIED_CHECK, id: 4344, mode: "full", bytes_checked: 500 },
    current_content_success: { ...VERIFIED_CHECK, id: 4344, mode: "full", bytes_checked: 500 },
  };
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/library?lib=1&file=3");
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("远端身份已确认（逐分片记录频道/消息/文档）");
  await expect(dialog).toContainText("不可用（可凭可信完整哈希做远端全量校验）");
  await expect(dialog).toContainText("第 2 版");
  await expect(dialog).toContainText("abcdef12-123");
  await expect(dialog.locator('option[value="sample"]')).toBeDisabled();
  await expect(dialog.locator('option[value="full"]')).toBeEnabled();
  expect(await dialog.locator("select").inputValue()).toBe("size");
  await dialog.locator("select").selectOption("full");
  await dialog.getByRole("button", { name: "检查远端" }).click();
  await expect.poll(() => state.verifyRequests.at(-1)?.get("verify_mode")).toBe("full");
  expect(state.verifyRequests.at(-1)?.get("library_id")).toBe("1");
  await page.screenshot({
    path: testInfo.outputPath("content-remote-identity-390.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.screenshot({
    path: testInfo.outputPath("content-remote-identity-1440.png"),
    fullPage: true,
  });
});

test("content list stays compact on mobile with collapsible filters and bound detail", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/library?lib=1&file=3");
  await expect(page).toHaveURL(/file=3/);
  await expect(page.locator('[role="tab"][aria-selected="true"]')).toContainText("内容");
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("第01集.ass");
  await expect(dialog).toContainText("校验摘要");
  await expect(dialog).toContainText("未记录");
  await expect(dialog).toContainText("连续完整覆盖");
  await expect(dialog).toContainText("抽样一致");
  await expect(dialog).toContainText("最近一次检查已确认远端元数据可读");
  await expect(dialog).not.toContainText("完整哈希一致");
  await expect(dialog).toContainText("已发送");
  await dialog.locator("select").selectOption("sample");
  await dialog.getByRole("button", { name: "检查远端" }).click();
  await expect.poll(() => state.verifyRequests.at(-1)?.get("verify_mode")).toBe("sample");
  expect(state.verifyRequests.at(-1)?.get("library_id")).toBe("1");
  await dialog.getByRole("button", { name: "关闭" }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);

  await expect(page.locator("table")).toBeHidden();
  await page.getByRole("button", { name: /^筛选/ }).click();
  await expect(page.getByLabel("按媒体类型筛选")).toBeVisible();
  await page.getByLabel("按媒体类型筛选").selectOption("subtitle");
  await expect(page.getByText("匹配 1 条")).toBeVisible();
  await expect(page.getByText("第01集.ass").first()).toBeVisible();
  await page.getByRole("button", { name: "清空筛选" }).first().click();
  await page.getByRole("button", { name: /^筛选/ }).click();
  await expect(page.getByLabel("按媒体类型筛选")).toBeHidden();
  for (const width of [320, 390, 768]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/library");
    await page.getByRole("tab", { name: /内容/ }).click();
    await expect(page.getByText("共 5 条", { exact: true })).toBeVisible();
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow, `mobile content overflow at ${width}px`).toBeLessThanOrEqual(1);
    await page.screenshot({
      path: testInfo.outputPath(`content-mobile-${width}.png`),
      fullPage: true,
    });
  }
  await page.goto("/library?job=4242&file=3");
  await expect(page).not.toHaveURL(/file=3/);
  await expect(page.locator('[role="tab"][aria-selected="true"]')).toContainText("任务");
  await expect(page).toHaveURL(/job=4242/);
});

test("library stays inside the viewport at four widths", async ({ page }, testInfo) => {
  for (const width of [320, 390, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/library");
    await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible();
    await page.getByRole("tab", { name: /任务/ }).click();
    await expect(page.getByText(/共 137 个任务/)).toBeVisible();
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow, `horizontal overflow at ${width}px`).toBeLessThanOrEqual(1);
    await page.screenshot({ path: testInfo.outputPath(`library-jobs-${width}.png`), fullPage: true });
  }
});


test("dashboard shows a verified next action and links to failed deliveries", async ({ page }, testInfo) => {
  state.failed24h = 2;
  state.accountStatus = "offline";
  await page.goto("/");
  await expect(page.getByTestId("next-actions")).toContainText("账号未在线");
  await expect(page.getByTestId("next-actions")).toContainText("24 小时有 2 条投递失败");
  await expect(page.getByRole("link", { name: /查看失败/ })).toHaveAttribute(
    "href",
    "/deliveries?status=failed",
  );
  await page.screenshot({ path: testInfo.outputPath("dashboard-next-actions.png"), fullPage: true });
});
test("dashboard runtime summary distinguishes fresh, blocked, stale and unknown", async ({ page }, testInfo) => {
  await page.clock.install();
  const card = page.getByTestId("runtime-flow");
  await page.goto("/");
  await expect(card).toContainText("采样正常");
  await expect(card).toContainText("正在下载 1 个内容任务");
  await expect(card).toContainText("媒体上传 · 近24h创建");
  await expect(card).toContainText("18/18");
  await card.getByText("查看容量与准入").click();
  await expect(card).toContainText("下载卷实际空闲");
  await expect(card).toContainText("容量可容纳");
  await expect(card).toContainText("本次可启动");
  await expect(card).toContainText("下载槽已占 2");
  await card.getByText("查看下载队列").click();
  await expect(card).toContainText("守卫等待");
  await expect(card).toContainText("a1b2c3d4e5f6");
  await page.screenshot({ path: testInfo.outputPath("download-flow-fresh-1440.png"), fullPage: true });

  state.runtimeMode = "error";
  await page.clock.runFor(60000);
  await expect(card).toContainText("刷新失败，显示上次成功采样");
  await expect(card).toContainText("查看下载队列");

  state.runtimeMode = "blocked";
  await page.reload();
  await expect(card).toContainText("淘汰受阻：删除预算已满");
  await expect(card).toContainText("145/24");
  await expect(card).toContainText("2 个内容任务停滞");
  await card.getByText("查看容量与准入").click();
  await expect(card).toContainText("剩余空间不足 2");
  await page.setViewportSize({ width: 390, height: 900 });
  await page.screenshot({ path: testInfo.outputPath("download-flow-blocked-390.png"), fullPage: true });

  state.runtimeMode = "stale";
  await page.reload();
  await expect(card).toContainText("数据已过期");
  await expect(card).toContainText("最后采样");
  await expect(card).toContainText("容量守卫 · 过期");

  state.runtimeMode = "invalid";
  await page.reload();
  await expect(card).toContainText("快照不可用");
  await expect(card).toContainText("运行摘要版本不兼容");
  await page.screenshot({ path: testInfo.outputPath("download-flow-invalid-390.png"), fullPage: true });
  await page.getByRole("link", { name: "前往媒体库待复核" }).click();
  await expect(page).toHaveURL(/\/library#review-media$/);
  await expect(page.getByTestId("review-media-card")).toBeVisible();
});

test("account health explains limits without leaking raw errors and links to a scoped delivery", async ({ page }, testInfo) => {
  state.accountHealthMode = true;
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/accounts");
  const card = page.getByTestId("account-card").first();
  await expect(card).toContainText("当前服务 · 存在等待重试的投递");
  await expect(card).toContainText("待发 1 · 重试 1 · 冷却 0");
  await expect(card).toContainText("已到期 0 · 等待 1 · 时间未知 0");
  await expect(card).toContainText("历史失败 · 有 1 条历史失败待处理");
  await expect(card).toContainText("失败 1（耗尽 1 · 永久 0 · 可重试 0）· 历史项不会自动清除");
  await expect(card).toContainText("跳过 1（规则 0 · 保护 0 · 来源失效 0 · 手动 0 · 原因未知 1）");
  await expect(card).toContainText("当前限流冷却中");
  await expect(card).toContainText("当时报 5s");
  await expect(card).toContainText("读取异常 1 个源");
  await expect(card).toContainText("重试耗尽");
  await expect(card).toContainText("原因未知的跳过");
  await expect(card).not.toContainText("SECRET");
  await expect(card).not.toContainText("channel 100");
  await card.getByText("Telegram 限流").first().click();
  await expect(page).toHaveURL(/\/deliveries\?delivery=101$/);
  await expect(page.getByText("测试投递").first()).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("account-health-1440.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 900 });
  await page.goto("/accounts");
  const mobileCard = page.getByTestId("account-card").first();
  await expect(mobileCard).toContainText("当前服务 · 存在等待重试的投递");
  await expect(mobileCard).toContainText("当前限流冷却中");
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("account-health-390.png"), fullPage: true });
  await page.setViewportSize({ width: 320, height: 760 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
});

test("account health deep link switches to the linked account and loads that account's delivery", async ({ page }) => {
  state.accountHealthMode = true;
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/accounts");
  const cards = page.getByTestId("account-card");
  await expect(cards).toHaveCount(2);
  // Account A is selected; the event belongs to account B, so the link must
  // carry B and the page must switch before fetching the detail.
  await cards.nth(1).getByText("网络错误").first().click();
  await expect(page).toHaveURL(/\/deliveries\?delivery=202$/);
  await expect(page.getByText("已切换到账号 合成账号 B 查看这条投递").first()).toBeVisible();
  await expect(page.getByText("B 账号投递").first()).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(await page.evaluate(() => localStorage.getItem("tgcopy.account"))).toBe("2");
  expect(state.deliveryListRequests.length).toBeGreaterThan(0);
  expect(state.deliveryListRequests.every((q) => q.get("account_id") === "2")).toBe(true);
  expect(state.deliveryRequests.every((q) => q.get("account_id") === "2")).toBe(true);
  expect(state.deliveryRequests.some((q) => q.get("account_id") === "1")).toBe(false);

  // Reverse direction: B is now selected; account A's event must switch back
  // and load A's delivery under A's scope.
  state.deliveryListRequests = [];
  state.deliveryRequests = [];
  await page.goto("/accounts");
  await page.getByTestId("account-card").first().getByText("Telegram 限流").first().click();
  await expect(page).toHaveURL(/\/deliveries\?delivery=101$/);
  await expect(page.getByText("已切换到账号 合成账号 查看这条投递").first()).toBeVisible();
  await expect(page.getByText("测试投递").first()).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(await page.evaluate(() => localStorage.getItem("tgcopy.account"))).toBe("1");
  expect(state.deliveryListRequests.every((q) => q.get("account_id") === "1")).toBe(true);
  expect(state.deliveryRequests.every((q) => q.get("account_id") === "1")).toBe(true);
});

test("delivery deep link with account context survives refresh and stays scoped", async ({ page }) => {
  state.accountHealthMode = true;
  await page.goto("/deliveries?delivery=202&account=2");
  await expect(page.getByText("B 账号投递").first()).toBeVisible();
  await expect(page).toHaveURL(/\/deliveries\?delivery=202$/);
  expect(await page.evaluate(() => localStorage.getItem("tgcopy.account"))).toBe("2");
  expect(state.deliveryListRequests.every((q) => q.get("account_id") === "2")).toBe(true);
  expect(state.deliveryRequests.every((q) => q.get("account_id") === "2")).toBe(true);
  await page.reload();
  await expect(page.getByText("B 账号投递").first()).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(state.deliveryListRequests.every((q) => q.get("account_id") === "2")).toBe(true);
  expect(state.deliveryRequests.every((q) => q.get("account_id") === "2")).toBe(true);
});

test("switching accounts closes the open delivery detail and loads the newly linked one", async ({ page }) => {
  state.accountHealthMode = true;
  await page.goto("/deliveries?delivery=101&account=1");
  await expect(page.getByText("测试投递").first()).toBeVisible();
  // While account A's detail is open, follow a link that names account B
  // (same-route SPA navigation, no reload). The old detail must be dropped,
  // the old fetch cancelled, and the new delivery loaded under account B.
  state.deliveryRequests = [];
  await page.evaluate(() => {
    window.history.pushState({}, "", "/deliveries?delivery=202&account=2");
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  await expect(page.getByText("B 账号投递").first()).toBeVisible();
  await expect(page.getByText("测试投递")).toHaveCount(0);
  await expect(page.getByText("FLOOD_WAIT: 需等待 5s")).toHaveCount(0);
  expect(await page.evaluate(() => localStorage.getItem("tgcopy.account"))).toBe("2");
  await expect(page).toHaveURL(/\/deliveries\?delivery=202$/);
  expect(state.deliveryRequests.length).toBeGreaterThan(0);
  expect(state.deliveryRequests.every((q) => q.get("account_id") === "2")).toBe(true);
  // Closing the drawer shows the header switcher on account B and drops the link.
  await page.keyboard.press("Escape");
  await expect(page.getByRole("button", { name: "当前账号 合成账号 B" })).toBeVisible();
  await expect(page).not.toHaveURL(/delivery=/);
});

test("delivery deep link shows readable scope, stale and invalid-account messages", async ({ page }) => {
  state.accountHealthMode = true;
  // 403: the link names account B but delivery 101 belongs to account A.
  await page.goto("/deliveries?delivery=101&account=2");
  await expect(page.getByRole("alert")).toContainText("这条投递不属于当前账号，可能链接来自其他账号；请切换到对应账号后再试。");
  await expect(page.getByRole("button", { name: "当前账号 合成账号 B" })).toBeVisible();

  // 404: stale delivery id.
  await page.goto("/deliveries?delivery=999&account=1");
  await expect(page.getByRole("alert")).toContainText("投递不存在或已被删除，链接可能已过时。");

  // Unknown account in the link must not trigger a request under that id.
  state.deliveryListRequests = [];
  state.deliveryRequests = [];
  await page.goto("/deliveries?delivery=101&account=999");
  await expect(page.getByRole("alert")).toContainText("链接中的账号不存在或不可访问，无法打开这条投递。");
  expect(state.deliveryListRequests.every((q) => q.get("account_id") !== "999")).toBe(true);
  expect(state.deliveryRequests.every((q) => q.get("account_id") !== "999")).toBe(true);
});

test("delivery detail opens its rule and returns with filters", async ({ page }, testInfo) => {
  await page.goto("/deliveries?status=failed&q=SYNTH");
  await expect(page.locator("#main").getByRole("heading", { name: "投递记录" })).toBeVisible();
  await expect(page.getByText("测试投递").first()).toBeVisible();
  await page.getByText("测试投递").first().click();
  await expect(page.getByRole("link", { name: "查看规则 #7" })).toBeVisible();
  await page.getByRole("link", { name: "查看规则 #7" }).click();
  await expect(page).toHaveURL(/\/routes\/7$/);
  await expect(page.locator("#main").getByRole("heading", { name: "测试频道" })).toBeVisible();
  await page.getByRole("button", { name: "返回投递" }).click();
  await expect(page).toHaveURL(/\/deliveries\?status=failed&q=SYNTH$/);
  await expect(page.locator("#main").getByRole("heading", { name: "投递记录" })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("rule-return-delivery.png"), fullPage: true });
});

test("version history keeps the old readable version while a candidate fails and the source stays retained", async ({ page }, testInfo) => {
  state.entry3Storage = {
    source_available: false,
    available_verify_modes: ["size"],
    hash_provenance: "original_local_bound",
    current_version_uuid: "11111111-2222-4333-8444-555555555555",
    versions: [
      {
        version_uuid: "11111111-2222-4333-8444-555555555555",
        state: "current",
        size: 1500,
        sha256: "a".repeat(64),
        hash_provenance: "original_local_bound",
        part_count: 2,
        published_at: "2026-01-02T03:00:00Z",
        created_at: "2026-01-02T02:59:00Z",
      },
      {
        version_uuid: "66666666-7777-4888-8999-aaaaaaaaaaaa",
        state: "staging",
        size: 1600,
        sha256: "b".repeat(64),
        hash_provenance: "original_local_bound",
        part_count: 2,
        published_at: null,
        created_at: "2026-01-03T03:00:00Z",
      },
      {
        version_uuid: "cccccccc-dddd-4eee-8fff-000000000000",
        state: "failed",
        size: 1600,
        sha256: "c".repeat(64),
        hash_provenance: "legacy_unknown",
        part_count: 2,
        published_at: null,
        created_at: "2026-01-01T03:00:00Z",
      },
    ],
    cleanup: {
      state: "retained",
      reason: "no matching trusted verification receipt",
      checked_at: "2026-01-03T03:05:00Z",
      receipt: null,
    },
    latest_check: {
      ...VERIFIED_CHECK,
      id: 4347,
      result: "failed",
      mode: "sample",
      error_category: "integrity",
      error_message: "内容校验不一致，远端分片可能需要修复",
      bytes_checked: 500,
      finished_at: "2026-01-03T03:04:05Z",
    },
  };
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/library?lib=1&file=3");
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("版本与源保留");
  await expect(dialog).toContainText("11111111-222");
  await expect(dialog).toContainText("正在上传/校验；旧版本保持可读");
  await expect(dialog).toContainText("候选版本失败（旧版仍可读）");
  await expect(dialog).toContainText("远端数据已发送，源文件保留，待重新校验");
  await expect(dialog).toContainText("源文件保留");
  await expect(dialog).toContainText("no matching trusted verification receipt");
  await page.screenshot({
    path: testInfo.outputPath("content-version-retained-390.png"),
    fullPage: true,
  });
});

test("a legacy row without trusted hash or source cannot be promoted to a remote full check", async ({ page }) => {
  state.entry3Storage = {
    source_available: false,
    trusted_hash_available: false,
    hash_provenance: "legacy_unknown",
    available_verify_modes: ["size"],
    current_version_uuid: null,
    versions: [],
    cleanup: {
      state: "not_recorded",
      reason: null,
      checked_at: null,
      receipt: null,
    },
  };
  await page.setViewportSize({ width: 320, height: 760 });
  await page.goto("/library?lib=1&file=3");
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("尚未记录不可变版本");
  await expect(dialog).toContainText("历史记录，来源未知");
  await expect(dialog.locator('option[value="full"]')).toBeDisabled();
  expect(await dialog.locator("select").inputValue()).toBe("size");
});

test("read diagnostics shows empty, populated and failure states within the current scope", async ({ page }, testInfo) => {
  await page.addInitScript(() => {
    const store: string[] = [];
    (window as unknown as { __copiedDiagnostics: string[] }).__copiedDiagnostics = store;
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: (text: string) => {
          store.push(text);
          return Promise.resolve();
        },
      },
    });
  });
  state.diagnosticsMode = "empty";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/library?lib=1");
  await page.getByRole("tab", { name: /接入/ }).click();
  const card = page.getByTestId("read-diagnostics-card");
  await expect(card).toBeVisible();
  await expect(card).toContainText("尚未观察到媒体读取");
  await expect(card).toContainText("仅本进程");
  await expect(card.getByRole("button", { name: "复制摘要" })).toBeEnabled();

  const before = state.diagnosticsRequests.length;
  state.diagnosticsMode = "data";
  await card.getByRole("button", { name: "刷新" }).click();
  await expect(card).toContainText("范围或分片映射无效");
  await expect(card).toContainText("检查文件范围与分片索引");
  await expect(card).toContainText("完成 6");
  await expect(card).toContainText("样本不足");
  await expect(card).toContainText("服务端首个响应块 p95");
  expect(state.diagnosticsRequests.length).toBeGreaterThan(before);
  expect(state.diagnosticsRequests.at(-1)?.get("account_id")).toBe("1");
  await card.getByRole("button", { name: "复制摘要" }).click();
  const readCopied = () =>
    page.evaluate(
      () => (window as unknown as { __copiedDiagnostics?: string[] }).__copiedDiagnostics?.at(-1) ?? ""
    );
  await expect.poll(readCopied).toContain("窗口内开始 7（media_requests 同值）");
  const dataCopy = await readCopied();
  expect(dataCopy).toContain("p95 样本不足（p50 样本不足，样本 3");
  expect(dataCopy).toContain("覆盖：当前范围窗口内 已淘汰 scope 1 / 未跟踪请求 0");
  expect(dataCopy).toContain("进程历史累计");
  await expect(page.getByTestId("read-diagnostics-table")).toBeVisible();
  await expect(card).toContainText("覆盖不完整");
  await expect(card.getByRole("button", { name: /展开全部 6 条/ })).toBeVisible();
  await expect(page.getByTestId("read-diagnostics-table").locator("tbody tr")).toHaveCount(4);
  await card.getByRole("button", { name: /展开全部 6 条/ }).click();
  await expect(page.getByTestId("read-diagnostics-table").locator("tbody tr")).toHaveCount(6);
  await page.screenshot({ path: testInfo.outputPath("read-diagnostics-1440.png"), fullPage: true });

  await page.setViewportSize({ width: 390, height: 900 });
  await expect(page.getByTestId("read-diagnostics-cards")).toBeVisible();
  await expect(page.getByTestId("read-diagnostics-table")).toBeHidden();
  await expect(page.getByTestId("read-diagnostics-cards")).toContainText("Telegram 元数据 RPC");
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("read-diagnostics-390.png"), fullPage: true });
  await page.setViewportSize({ width: 320, height: 760 });
  await expect(page.getByTestId("read-diagnostics-cards")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("read-diagnostics-320.png"), fullPage: true });

  await card.getByText("技术详情（规划器、缓存命名空间与统计边界）").click();
  await expect(card).toContainText("Range 规划器");
  await expect(card).toContainText("ChunkCache singleflight");
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("read-diagnostics-technical-320.png"), fullPage: true });

  state.diagnosticsMode = "lossDropped";
  await card.getByRole("button", { name: "刷新" }).click();
  await expect(card).toContainText("失真记录在窗口内因容量不足被丢弃");
  await expect(card).toContainText("丢弃 1 条失真记录");
  await card.getByRole("button", { name: "复制摘要" }).click();
  await expect.poll(readCopied).toContain("覆盖 unknown（当前范围失真记录在窗口内因容量不足被丢弃，无法确认覆盖是否完整）");
  expect(await readCopied()).toContain("丢弃失真记录 1");
  await expect(card).toContainText("进行中未跟踪");

  state.diagnosticsMode = "error";
  await card.getByRole("button", { name: "刷新" }).click();
  await expect(card).toContainText("读取诊断加载失败");
  await expect(card.getByRole("button", { name: "复制摘要" })).toBeDisabled();

  state.diagnosticsMode = "mismatch";
  await card.getByRole("button", { name: "刷新" }).click();
  await expect(card).toContainText("诊断范围与当前账号或媒体库不一致");
  await expect(card.getByRole("button", { name: "复制摘要" })).toBeDisabled();
});

test("read diagnostics formats overflow percentiles consistently in UI and copy", async ({ page }, testInfo) => {
  await page.addInitScript(() => {
    const store: string[] = [];
    (window as unknown as { __copiedDiagnostics: string[] }).__copiedDiagnostics = store;
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: (text: string) => {
          store.push(text);
          return Promise.resolve();
        },
      },
    });
  });
  state.diagnosticsMode = "empty";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/library?lib=1");
  await page.getByRole("tab", { name: /接入/ }).click();
  const card = page.getByTestId("read-diagnostics-card");
  await expect(card).toBeVisible();
  const copied = () =>
    page.evaluate(
      () => (window as unknown as { __copiedDiagnostics?: string[] }).__copiedDiagnostics?.at(-1) ?? ""
    );
  const copyCount = () =>
    page.evaluate(
      () => (window as unknown as { __copiedDiagnostics?: string[] }).__copiedDiagnostics?.length ?? 0
    );
  const copyNow = async () => {
    const before = await copyCount();
    await card.getByRole("button", { name: "复制摘要" }).click();
    await expect.poll(copyCount).toBeGreaterThan(before);
    return copied();
  };

  // No samples: copy says 无样本, never 60.00 s.
  await expect(card).toContainText("尚未观察到媒体读取");
  const emptyCopy = await copyNow();
  expect(emptyCopy).toContain("p95 无样本（p50 无样本，样本 0");
  expect(emptyCopy).not.toContain("60.00 s");

  // P95-only overflow: 94×50ms + 6 overflow, n=100 (mirrors backend 066 fixture).
  state.diagnosticsMode = "overflowP95";
  await card.getByRole("button", { name: "刷新" }).click();
  await expect(card).toContainText(">60 s");
  await expect(card).toContainText("p50 ≤50 ms");
  await expect(card).toContainText(">60s 6 条");
  await expect(card).toContainText("窗口内结束 100");
  await expect(card).not.toContainText("覆盖不完整");
  await expect(page.getByTestId("read-diagnostics-process-history")).toContainText("不代表当前范围失真");
  await expect(page.getByTestId("read-diagnostics-process-history")).toContainText("未跟踪 2 次请求");
  const p95Copy = await copyNow();
  expect(p95Copy).toContain("p95 >60 s（p50 ≤50 ms，样本 100，overflow 6 条");
  expect(p95Copy).toContain("窗口内开始 100（media_requests 同值） · 窗口内结束 100（完成 100，取消 0，失败 0） · 进行中 0（当前 gauge）");
  expect(p95Copy).toContain("覆盖：当前范围窗口内 已淘汰 scope 0 / 未跟踪请求 0");
  expect(p95Copy).toContain("进程历史累计");
  expect(p95Copy).not.toContain("p95 60.00 s");
  expect(p95Copy).not.toContain("p95 ≤60.00 s");
  await page.screenshot({ path: testInfo.outputPath("read-diagnostics-overflow-p95.png"), fullPage: true });

  // Both P50 and P95 overflow: 40×200ms + 60 overflow, n=100.
  state.diagnosticsMode = "overflowBoth";
  await card.getByRole("button", { name: "刷新" }).click();
  await expect(card).toContainText("p50 >60 s");
  const bothCopy = await copyNow();
  expect(bothCopy).toContain("p95 >60 s（p50 >60 s，样本 100，overflow 60 条");
  expect(bothCopy).not.toContain("60.00 s");

  // 60000 ms boundary stays finite (≤ 60.00 s); 60001 ms is overflow.
  state.diagnosticsMode = "boundary60000";
  await card.getByRole("button", { name: "刷新" }).click();
  await expect(card).toContainText("≤60.00 s");
  await expect(card).toContainText("p50 ≤60.00 s");
  const boundaryCopy = await copyNow();
  expect(boundaryCopy).toContain("p95 ≤60.00 s（p50 ≤60.00 s，样本 20");
  expect(boundaryCopy).not.toContain(">60 s");
});

test("identity inventory is read-only, bounded and drills down to file detail", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/library?lib=1&invcat=conflict");
  const card = page.getByTestId("identity-inventory-card");
  await expect(card).toBeVisible();
  await expect(card).toContainText("不访问 Telegram");
  await expect(card).toContainText("共 25 个文件");
  await expect(card).toContainText("identity-inventory-066");
  await expect(card).toContainText("统计时点");
  await expect(card).toContainText("只读 · 未访问远端");
  await expect(card).toContainText("不代表远端文件刚被验证");
  const drill = card.getByTestId("identity-inventory-drilldown");
  await expect(drill).toContainText("命中 21 / 共 25");
  await expect(drill).toContainText("第 1 / 2 页");
  await expect(drill).toContainText("conflict-0.bin");
  const first = state.inventoryRequests[0];
  expect(first.get("account_id")).toBe("1");
  expect(first.get("limit")).toBe("20");
  expect(first.get("category")).toBe("conflict");
  expect(first.get("offset")).toBe("0");
  expect(first.get("refresh")).toBeNull();
  await page.screenshot({ path: testInfo.outputPath("identity-inventory-drilldown-1440.png"), fullPage: true });

  await drill.getByRole("button", { name: "下一页" }).click();
  await expect(drill).toContainText("第 2 / 2 页");
  await expect(drill).toContainText("conflict-20.bin");
  await expect(drill).not.toContainText("conflict-0.bin");
  expect(state.inventoryRequests.at(-1)?.get("offset")).toBe("20");

  await drill.getByRole("button", { name: "返回汇总" }).click();
  await expect(card.getByTestId("identity-inventory-drilldown")).toHaveCount(0);
  await expect(card.getByTestId("inventory-category-conflict")).toContainText("21");
  await expect(card.getByTestId("inventory-category-complete")).toContainText("1");
  await expect.poll(() => state.inventoryRequests.at(-1)?.get("category")).toBeNull();

  await card.getByTestId("inventory-category-complete").click();
  await expect(drill).toContainText("命中 1 / 共 25");
  await expect(drill).toContainText("100%_done.mkv");
  await drill.getByRole("button", { name: /100%_done\.mkv/ }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("文件详情");
  await expect(dialog).toContainText("100%_done.mkv");
  await expect(page).toHaveURL(/file=1/);
  await dialog.getByRole("button", { name: "关闭" }).click();
  await expect(page).not.toHaveURL(/file=1/);
  await expect(card.getByTestId("identity-inventory-drilldown")).toBeVisible();

  await card.getByTestId("inventory-category-conflict").click();
  await card.getByTestId("inventory-reason-layout_invalid").click();
  await expect(drill).toContainText("命中 10 / 共 25");
  await expect(drill).toContainText("原因筛选：布局缺口/重叠");
  await expect(drill).toContainText("conflict-1.bin");
  await expect(card.getByTestId("inventory-reason-layout_invalid")).toHaveAttribute("aria-pressed", "true");
  expect(state.inventoryRequests.at(-1)?.get("reason")).toBe("layout_invalid");

  const before = state.inventoryRequests.length;
  await card.getByTestId("inventory-refresh").click();
  await expect.poll(() => state.inventoryRequests.length).toBeGreaterThan(before);
  expect(state.inventoryRequests.at(-1)?.get("refresh")).toBe("true");

  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("identity-inventory-390.png"), fullPage: true });
  await page.setViewportSize({ width: 320, height: 760 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("identity-inventory-320.png"), fullPage: true });
});

test("identity inventory keeps empty, stale and failed states distinct", async ({ page }) => {
  state.inventoryMode = "empty";
  await page.goto("/library?lib=1&invcat=complete");
  const card = page.getByTestId("identity-inventory-card");
  await expect(card).toBeVisible();
  await expect(card).toContainText("暂无证据可分类");
  await expect(card.getByTestId("identity-inventory-categories")).toHaveCount(0);

  state.inventoryMode = "stale";
  await page.goto("/library?lib=1");
  await page.getByRole("tab", { name: /接入/ }).click();
  await expect(card).toContainText("缓存结果，可能已过期");

  state.inventoryMode = "error";
  await page.goto("/library?lib=1");
  await page.getByRole("tab", { name: /接入/ }).click();
  await expect(card).toContainText("fixture inventory failure");
  await expect(card.getByTestId("identity-inventory-categories")).toHaveCount(0);
});

test("storage policy card shows normal, warn and blocked snapshots without overflow", async ({ page }, testInfo) => {
  await page.addInitScript(() => {
    const store: string[] = [];
    (window as unknown as { __copiedStorage: string[] }).__copiedStorage = store;
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: (text: string) => {
          store.push(text);
          return Promise.resolve();
        },
      },
    });
  });
  state.storageMode = "normal";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/settings");
  const card = page.getByTestId("storage-policy-card");
  await expect(card).toBeVisible();
  await expect(card).toContainText("正常");
  await expect(card).toContainText("存储占用在预算内");
  await expect(card).toContainText("2 个 / 目标 2 个");
  await expect(card).toContainText("主机恢复集合 3 / 至少 2 组");
  await expect(card).toContainText("材料已验证 3 组 · 材料未验证 0 组 · 演练已验证 0 组");
  await expect(card).toContainText("项目已知占用 / 软预算");
  await expect(card).toContainText("受保护旧数据 2.5 GiB");
  await expect(card).toContainText("旧数据只读清单（完整）");
  await expect(card).toContainText("可安全清理（需批准） 4 个");
  await expect(card).toContainText("模式 执行治理");
  await expect(card).toContainText("应用自动备份（仅数据库）3 组已验证");
  await expect(card).toContainText("受保护 1 组");
  await expect(card).toContainText("旧格式备份 1 份");
  await expect(card).toContainText("轮转合规");
  await expect(card).toContainText("已执行");
  await expect(card).toContainText("媒体库未计入");
  await expect(card).toContainText("构成：文件 ");
  await expect(card).toContainText("镜像估算 520 MiB");
  await expect(card).toContainText("容器日志 7.0 MiB（媒体库未计入）");
  await expect(card).toContainText("遥测目录 就绪 · 状态来源 遥测目录 · 发布代次 7");
  await expect(card).toContainText(
    "old/tgcopy-pre-deploy-20261220-000000.db · 200 MiB · 12 天 · 旧备份目录，需人工确认 · 估算可回收 200 MiB",
  );
  await expect(card).toContainText("logs/tgcopy.log.1 · 100 MiB · 30 天 · 历史日志，轮转待确认");
  await expect(card).toContainText("待人工确认 3 项 · 估算可回收 400 MiB · 仅只读清单，不自动删除");
  await expect(card.getByRole("button", { name: /删除/ })).toHaveCount(0);

  await card.getByRole("button", { name: "复制摘要" }).click();
  const copied = () =>
    page.evaluate(
      () => (window as unknown as { __copiedStorage?: string[] }).__copiedStorage?.at(-1) ?? ""
    );
  await expect.poll(copied).toContain("存储与保留策略：正常");
  expect(await copied()).toContain("镜像：2 / 目标 2");
  expect(await copied()).toContain("主机恢复集合：完整可恢复 3 组；材料已验证 3 组；材料未验证 0 组；演练已验证 0 组");
  expect(await copied()).toContain("项目已知占用：4.0 GiB / 软预算 5.0 GiB");
  expect(await copied()).toContain("受保护旧数据 2.5 GiB");
  expect(await copied()).toContain("已知占用构成：文件 ");
  expect(await copied()).toContain("镜像估算 520 MiB");
  expect(await copied()).toContain("（镜像与容器日志为估算，媒体库未计入）");
  expect(await copied()).toContain("待人工确认 3 项，估算可回收 400 MiB");
  await page.screenshot({ path: testInfo.outputPath("storage-policy-normal-1440.png"), fullPage: true });

  await page.setViewportSize({ width: 390, height: 900 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("storage-policy-normal-390.png"), fullPage: true });
  await page.setViewportSize({ width: 320, height: 760 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("storage-policy-normal-320.png"), fullPage: true });

  state.storageMode = "warn";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.reload();
  await expect(card).toContainText("需关注");
  await expect(card).toContainText("项目已知占用超过软预算");
  await expect(card).toContainText("已知占用超过软预算（含受保护旧数据），不等于可回收");
  await expect(card).toContainText("以下项目未能完整读取");
  await expect(card).toContainText("缓存占用无法确认");
  await page.screenshot({ path: testInfo.outputPath("storage-policy-warn-1440.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 900 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("storage-policy-warn-390.png"), fullPage: true });
  await page.setViewportSize({ width: 320, height: 760 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("storage-policy-warn-320.png"), fullPage: true });

  state.storageMode = "blocked";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.reload();
  await expect(card).toContainText("已阻断");
  await expect(card).toContainText("主机可用空间低于硬门限");
  await expect(card).toContainText("可恢复备份集合不足");
  await expect(card).toContainText("数据库已验证 1 组");
  await expect(card.getByRole("button", { name: /删除/ })).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("storage-policy-blocked-1440.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 900 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("storage-policy-blocked-390.png"), fullPage: true });
  await page.setViewportSize({ width: 320, height: 760 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("storage-policy-blocked-320.png"), fullPage: true });
});

test("storage policy card keeps stale, no-report, permission and invalid states explicit", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 844 });
  state.storageMode = "stale";
  await page.goto("/settings");
  const card = page.getByTestId("storage-policy-card");
  await expect(card).toContainText("快照过期");
  await expect(card).toContainText("快照已过期或时钟不一致");
  await expect(card).toContainText("2 个 / 目标 2 个");
  await page.setViewportSize({ width: 320, height: 760 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("storage-policy-stale-320.png"), fullPage: true });

  state.storageMode = "no_report";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.reload();
  await expect(card).toContainText("尚无报告");
  await expect(card).toContainText("尚无存储维护快照");
  await expect(card).not.toContainText("文件系统可用");
  await page.screenshot({ path: testInfo.outputPath("storage-policy-no-report-1440.png"), fullPage: true });

  state.storageMode = "permission";
  await page.reload();
  await expect(card).toContainText("无权限");
  await expect(card).toContainText("当前进程无权读取存储状态快照");
  await page.screenshot({ path: testInfo.outputPath("storage-policy-permission-1440.png"), fullPage: true });

  state.storageMode = "invalid";
  await page.reload();
  await expect(card).toContainText("快照无效");
  await expect(card).toContainText("存储状态快照内容不符合约定格式");
  await page.screenshot({ path: testInfo.outputPath("storage-policy-invalid-1440.png"), fullPage: true });
});

test("storage governance shows partial, unknown, failed and protected states honestly", async ({ page }, testInfo) => {
  const card = page.getByTestId("storage-policy-card");
  await page.setViewportSize({ width: 1440, height: 900 });

  state.storageMode = "partial";
  await page.goto("/settings");
  await expect(card).toContainText("需关注");
  await expect(card).toContainText("部分完成");
  await expect(card).toContainText("实际文件");
  await expect(card).toContainText("镜像估算");
  await expect(card).toContainText("文件系统净变");
  await expect(card).toContainText("错误 2");
  await expect(card).toContainText("应用自动备份扫描不完整");
  await page.screenshot({ path: testInfo.outputPath("storage-policy-partial-1440.png"), fullPage: true });
  await page.setViewportSize({ width: 320, height: 760 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("storage-policy-partial-320.png"), fullPage: true });

  state.storageMode = "unknown";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.reload();
  await expect(card).toContainText("主机恢复集合 未知 / 至少 2 组");
  await expect(card).toContainText("轮转状态未知");
  await expect(card).toContainText("结果未知");
  await expect(card).not.toContainText("轮转不合规");
  await expect(card).not.toContainText("轮转合规");
  await page.screenshot({ path: testInfo.outputPath("storage-policy-unknown-1440.png"), fullPage: true });

  state.storageMode = "failed";
  await page.reload();
  await expect(card).toContainText("已阻断");
  await expect(card).toContainText("失败");
  await expect(card).toContainText("错误 3");
  await page.screenshot({ path: testInfo.outputPath("storage-policy-failed-1440.png"), fullPage: true });

  state.storageMode = "protected";
  await page.reload();
  await expect(card).toContainText("正常");
  await expect(card).toContainText("受保护 2 组");
  await expect(card).toContainText("最近一次成功部署");
  await expect(card).toContainText("已固定保留");
  await expect(card).toContainText("跳过写入：全部被占用");
  await expect(card).toContainText("旁路原因：全部被占用 3");
  await expect(card.getByRole("button", { name: /删除/ })).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("storage-policy-protected-1440.png"), fullPage: true });

  state.storageMode = "telemetry";
  await page.reload();
  await expect(card).toContainText("需关注");
  await expect(card).toContainText("缓存遥测目录未就绪");
  await expect(card).toContainText("缓存状态发布失败");
  await expect(card).toContainText("遥测目录 未就绪（应用用户不可写） · 状态来源 遥测目录 · 发布代次 7 · 发布失败 permission_denied");
  await page.screenshot({ path: testInfo.outputPath("storage-policy-telemetry-1440.png"), fullPage: true });
  await page.setViewportSize({ width: 320, height: 760 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("storage-policy-telemetry-320.png"), fullPage: true });
});

test("account read-issue workbench lists distinct reasons and filters without leaking raw errors", async ({ page }, testInfo) => {
  state.accountHealthMode = true;
  state.sourceIssueMode = "data";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/accounts");
  const cardA = page.getByTestId("account-card").first();
  await expect(cardA).toContainText("读取异常 3 个源");
  await expect(cardA).toContainText("其中 1 个不可读");
  await expect(cardA).toContainText("确认时点");
  await expect(cardA).toContainText("历史失败 · 有 10 条历史失败待处理");
  await expect(cardA).toContainText("失败 10（耗尽 4 · 永久 3 · 可重试 2）· 历史项不会自动清除");
  await expect(cardA.getByRole("link", { name: "有 10 条历史失败待处理" })).toHaveAttribute(
    "href",
    "/deliveries?account=1&status=failed",
  );
  await cardA.getByRole("link", { name: "查看账号读取异常源（3 个）" }).click();
  await expect(page).toHaveURL(/\/accounts\?account=1&issues=active$/);
  const panel = page.getByTestId("source-issues-panel");
  await expect(panel).toBeVisible();
  await expect(panel).toContainText("读取异常 3 个源（其中 1 个不可读）");
  await expect(panel).toContainText("全部异常 4（启用 3 · 已禁用 1）");
  await expect(panel).toContainText("快照");
  await expect(panel).toContainText("不等同于频道被封、无权限或已删除");
  await expect(panel).toContainText("「记录更新时间」是本系统最后写入该来源记录的时间，不是失败发生时间");
  await expect(panel).not.toContainText("raw channel");
  await expect(panel).not.toContainText("FLOOD_WAIT");
  await expect(panel).not.toContainText("CHANNEL_INVALID");
  await expect(panel).not.toContainText("CHANNEL_PRIVATE");
  expect(state.sourceIssueRequests.at(-1)?.get("category")).toBe("active");
  expect(state.sourceIssueRequests.at(-1)?.get("limit")).toBe("25");
  expect(state.sourceIssueRequests.at(-1)?.get("offset")).toBe("0");

  const row11 = page.getByTestId("source-issue-row-11");
  const row12 = page.getByTestId("source-issue-row-12");
  const row13 = page.getByTestId("source-issue-row-13");
  await expect(page.getByTestId("source-issue-row-14")).toHaveCount(0);
  await expect(row11).toContainText("合成异常源 A");
  await expect(row11).toContainText("来源 #11 · 频道 ID 900000011 · @synth_issue_a");
  await expect(row11).toContainText("读取结果：频道历史不可读");
  await expect(row11).toContainText("读取进度：频道历史不可读");
  await expect(row11).toContainText("频道标记：频道受限（原因未分类）（restricted）");
  await expect(row11).toContainText("记录更新时间：");
  await expect(row11).toContainText("受影响规则：");
  await expect(row11).toContainText("规则 #7（单频道 → 测试频道）");
  await expect(row11).toContainText("规则 #8（分组 合成分组 → 测试频道二）");
  await expect(row11.getByRole("link", { name: "打开频道" })).toHaveAttribute(
    "href",
    "/sources?account=1&folder=10&source=11",
  );
  await expect(row11.getByRole("link", { name: "查看规则（2）" })).toHaveAttribute(
    "href",
    "/routes?account=1&source=11",
  );
  await expect(row11.getByRole("link", { name: "投递记录" })).toHaveAttribute(
    "href",
    "/deliveries?account=1&source=11&status=failed",
  );
  await expect(row11.getByRole("link", { name: "规则 #7" })).toHaveAttribute("href", "/routes/7");

  await expect(row12).toContainText("合成异常源 B");
  await expect(row12).toContainText("读取结果：Telegram 限流（rate_limit）");
  await expect(row12).toContainText("读取进度：落后 50 条");
  await expect(row12).toContainText("记录更新时间：未知");
  await expect(row12).toContainText("当前没有启用的规则会投递这个来源");
  await expect(row12.getByRole("link", { name: "查看规则" })).toHaveAttribute(
    "href",
    "/routes?account=1&source=12",
  );
  await expect(row12.getByRole("link", { name: "投递记录" })).toHaveAttribute(
    "href",
    "/deliveries?account=1&source=12&status=failed",
  );

  await expect(row13).toContainText("合成异常源 C");
  await expect(row13).toContainText("读取结果：频道不可访问（channel_unavailable）");
  await expect(row13).toContainText("读取进度：读取进度未知（尚未同步）");
  await expect(row13).toContainText("分组：未归入任何分组");
  await page.screenshot({ path: testInfo.outputPath("account-issues-1440.png"), fullPage: true });

  // Tabs partition the same snapshot.
  await panel.getByRole("tab", { name: /^不可读/ }).click();
  await expect(page).toHaveURL(/issues=unreadable/);
  await expect(page.getByTestId("source-issue-row-11")).toBeVisible();
  await expect(page.getByTestId("source-issue-row-12")).toHaveCount(0);
  await panel.getByRole("tab", { name: /^已禁用或仅历史/ }).click();
  await expect(page).toHaveURL(/issues=disabled/);
  const row14 = page.getByTestId("source-issue-row-14");
  await expect(row14).toContainText("合成异常源 D");
  await expect(row14).toContainText("已禁用");
  await expect(row14).toContainText("读取结果：目标频道慢速模式（slow_mode）");
  await expect(row14).toContainText("读取进度：已禁用");
  await expect(row14).toContainText("分组：合成分组");
  await expect(page.getByTestId("source-issue-row-11")).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("account-issues-disabled-1440.png"), fullPage: true });
  await panel.getByRole("tab", { name: /^全部/ }).click();
  await expect(page).toHaveURL(/issues=all/);
  await expect(page.getByTestId("source-issue-row-11")).toBeVisible();
  await expect(page.getByTestId("source-issue-row-14")).toBeVisible();

  // Search writes the URL after a pause and filters server-side.
  await panel.getByRole("tab", { name: /^异常源/ }).click();
  await panel.getByLabel("搜索来源频道").fill("合成异常源 B");
  await expect(page).toHaveURL(/iq=/);
  await expect(page.getByTestId("source-issue-row-12")).toBeVisible();
  await expect(page.getByTestId("source-issue-row-11")).toHaveCount(0);
  expect(state.sourceIssueRequests.at(-1)?.get("q")).toBe("合成异常源 B");
  await panel.getByRole("button", { name: "重置", exact: true }).click();
  await expect(page).not.toHaveURL(/iq=/);
  await expect(page.getByTestId("source-issue-row-11")).toBeVisible();

  // Folder and reason filters also round-trip through the URL.
  await panel.getByLabel("按分组筛选").selectOption("10");
  await expect(page).toHaveURL(/ifolder=10/);
  await expect(page.getByTestId("source-issue-row-13")).toHaveCount(0);
  await expect(page.getByTestId("source-issue-row-11")).toBeVisible();
  await panel.getByRole("button", { name: "重置", exact: true }).click();
  await expect(page).not.toHaveURL(/ifolder=10/);
  await panel.getByLabel("按原因筛选").selectOption("channel_unavailable");
  await expect(page).toHaveURL(/ireason=channel_unavailable/);
  await expect(page.getByTestId("source-issue-row-13")).toBeVisible();
  await expect(page.getByTestId("source-issue-row-11")).toHaveCount(0);
  await panel.getByRole("button", { name: "重置", exact: true }).click();
  await expect(page).not.toHaveURL(/ireason=channel_unavailable/);

  // Switching to a normal account must not show the previous account's rows.
  await page.goto("/accounts?account=2&issues=active");
  await expect(page.getByTestId("source-issues-panel")).toBeVisible();
  await expect(page.getByTestId("source-issues-panel")).toContainText("读取异常 0 个源");
  await expect(page.getByTestId("source-issues-panel")).toContainText("没有读取异常的来源");
  await expect(page.getByTestId("source-issue-row-11")).toHaveCount(0);
  expect(state.sourceIssueRequests.at(-1)?.get("category")).toBe("active");
});

test("source issues deep links land on the exact channel, effective rules and failed delivery history", async ({ page }, testInfo) => {
  state.accountHealthMode = true;
  state.sourceIssueMode = "data";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/accounts?account=1&issues=active");
  const panel = page.getByTestId("source-issues-panel");
  await expect(panel).toBeVisible();
  const row11 = page.getByTestId("source-issue-row-11");

  await row11.getByRole("link", { name: "打开频道" }).click();
  await expect(page).toHaveURL(/\/sources\?account=1&folder=10&source=11$/);
  await expect(page.getByTestId("source-deep-link-banner")).toContainText(
    "已定位来源 #11：合成异常源 A（@synth_issue_a）",
  );
  await expect(page.locator('[data-source-id="11"][data-highlighted="true"]:visible')).toHaveCount(1);
  await expect(page.locator('[data-source-id="12"][data-highlighted="true"]')).toHaveCount(0);
  const sourceDrawer = page.getByRole("dialog");
  await expect(sourceDrawer).toContainText("来源 #11");
  await expect(sourceDrawer).toContainText("当前生效规则（2）");
  await page.screenshot({ path: testInfo.outputPath("account-issues-source-highlight-1440.png"), fullPage: true });
  await sourceDrawer.getByRole("link", { name: "返回异常清单" }).click();
  await expect(page).toHaveURL(/\/accounts\?account=1&issues=active$/);
  await expect(page.getByTestId("source-issues-panel")).toBeVisible();

  await page.getByTestId("source-issue-row-11").getByRole("link", { name: "查看规则（2）" }).click();
  await expect(page).toHaveURL(/\/routes\?account=1&source=11$/);
  await expect(page.getByTestId("route-source-banner")).toContainText("仅显示会投递来源 #11 的生效规则");
  await expect(page.getByText("合成异常源 A").first()).toBeVisible();
  await expect(page.getByText("合成分组").first()).toBeVisible();
  await expect(page.getByText("合成异常源 B")).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("account-issues-routes-1440.png"), fullPage: true });
  await page.getByRole("button", { name: "查看全部规则" }).click();
  await expect(page).not.toHaveURL(/source=11/);
  await expect(page.getByText("合成异常源 B")).toBeVisible();
  await page.goto("/routes?account=1&source=11");
  await page.getByTestId("route-source-banner").getByRole("link", { name: "返回异常清单" }).click();
  await expect(page).toHaveURL(/\/accounts\?account=1&issues=active$/);

  await page.getByTestId("source-issue-row-11").getByRole("link", { name: "规则 #7" }).click();
  await expect(page).toHaveURL(/\/routes\/7$/);
  await expect(page.locator("#main").getByRole("heading", { name: "测试频道" })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("account-issues-rule-detail-1440.png"), fullPage: true });

  await page.goto("/accounts?account=1&issues=active");
  await page.getByTestId("source-issue-row-11").getByRole("link", { name: "投递记录" }).click();
  await expect(page).toHaveURL(/\/deliveries\?account=1&source=11&status=failed$/);
  const banner = page.getByTestId("failed-history-banner");
  await expect(banner).toContainText("历史失败");
  await expect(banner).toContainText("账号全部历史失败（不限于当前筛选）共 10 条（耗尽 4 · 永久 3 · 可重试 2 · 未分类 1）");
  await expect(banner).toContainText("历史失败不会自动清除，也不代表当前都可重试");
  await expect(banner).toContainText("当前按来源 #11 筛选");
  expect(
    state.deliveryListRequests.some(
      (q) => q.get("source_id") === "11" && q.get("status_filter") === "failed" && q.get("account_id") === "1",
    ),
  ).toBe(true);
  await expect(page.getByTestId("source-filter-banner")).toContainText("当前按来源 #11 筛选");
  await expect(page.getByText("测试投递").first()).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("failed-history-1440.png"), fullPage: true });
  await page.getByRole("button", { name: "清除来源筛选" }).first().click();
  await expect(page).not.toHaveURL(/source=11/);
  await expect(page.getByTestId("failed-history-banner")).toContainText("历史失败");

  // Normal account: zero anomalies, confirmation time and a path to all sources.
  await page.goto("/accounts?account=2");
  const cardB = page.getByTestId("account-card").nth(1);
  await expect(cardB).toContainText("读取异常 0 个源");
  await expect(cardB).toContainText("确认时点");
  await expect(cardB).not.toContainText("其中");
  await cardB.getByRole("link", { name: "查看全部来源" }).click();
  await expect(page).toHaveURL(/\/sources\?account=2$/);
  await expect(page.getByText("还没有来源")).toBeVisible();
  await expect(page.getByText("先在「账号」页面同步分组或添加来源")).toBeVisible();
});

test("source issues errors are explicit and an invalid account link requests nothing", async ({ page }, testInfo) => {
  state.accountHealthMode = true;
  state.sourceIssueMode = "forbidden";
  await page.goto("/accounts?account=1&issues=active");
  await expect(page.getByRole("alert")).toContainText("当前会话无权查看该账号的异常源。");
  await page.screenshot({ path: testInfo.outputPath("account-issues-error-1440.png"), fullPage: true });

  state.sourceIssueMode = "notfound";
  await page.reload();
  await expect(page.getByRole("alert")).toContainText("账号或分组不存在，可能已被移除。");

  state.sourceIssueMode = "invalid";
  await page.goto("/accounts?account=1&issues=active&iq=x&ireason=network");
  await expect(page.getByRole("alert")).toContainText("筛选参数无效，请重置筛选后重试。");
  await page.getByRole("button", { name: "重试" }).click();
  await expect(page).not.toHaveURL(/iq=x/);
  await expect(page).not.toHaveURL(/ireason=network/);

  state.sourceIssueRequests = [];
  await page.goto("/accounts?account=999&issues=active");
  await expect(page.getByText("链接中的账号 #999 不存在或已移除，请从下面选择一个账号。")).toBeVisible();
  await expect(page.getByTestId("source-issues-panel")).toHaveCount(0);
  expect(state.sourceIssueRequests).toHaveLength(0);
});

test("source issues pagination is stable, URL-backed and fits 390 and 320 widths", async ({ page }, testInfo) => {
  state.accountHealthMode = true;
  state.sourceIssueMode = "paged";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/accounts?account=1&issues=active");
  const panel = page.getByTestId("source-issues-panel");
  await expect(panel).toContainText("第 1–25 条 · 共 29 条");
  await expect(panel).toContainText("第 1 页");
  await expect(page.getByTestId("source-issue-row-1022")).toBeVisible();
  await expect(page.getByTestId("source-issue-row-1023")).toHaveCount(0);
  await panel.getByRole("button", { name: "下一页" }).click();
  await expect(page).toHaveURL(/ipage=1/);
  await expect(panel).toContainText("第 26–29 条 · 共 29 条");
  await expect(panel).toContainText("第 2 页");
  await expect(page.getByTestId("source-issue-row-1023")).toBeVisible();
  await expect(panel.getByRole("button", { name: "下一页" })).toBeDisabled();
  expect(state.sourceIssueRequests.at(-1)?.get("offset")).toBe("25");
  expect(state.sourceIssueRequests.at(-1)?.get("limit")).toBe("25");

  await page.reload();
  await expect(page.getByTestId("source-issues-panel")).toContainText("第 26–29 条 · 共 29 条");
  await expect(page.getByTestId("source-issue-row-1026")).toBeVisible();

  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("account-issues-390.png"), fullPage: true });
  await page.setViewportSize({ width: 320, height: 760 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("account-issues-320.png"), fullPage: true });
});

test("same channel name across accounts stays scoped to the linked account", async ({ page }) => {
  state.accountHealthMode = true;
  state.sourceIssueMode = "sameName";
  await page.goto("/accounts?account=2&issues=active");
  const panel = page.getByTestId("source-issues-panel");
  await expect(panel).toContainText("读取异常 1 个源");
  await expect(page.getByTestId("source-issue-row-21")).toContainText("合成异常源 A");
  await expect(page.getByTestId("source-issue-row-21")).toContainText("B 分组");
  await expect(page.getByTestId("source-issue-row-11")).toHaveCount(0);

  await page.goto("/accounts?account=1&issues=active");
  await expect(page.getByTestId("source-issue-row-11")).toBeVisible();
  await expect(page.getByTestId("source-issue-row-21")).toHaveCount(0);
});


test("source list views, status filters, search and sort stay server-backed and URL-visible", async ({ page }, testInfo) => {
  state.accountHealthMode = true;
  state.sourceIssueMode = "data";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/sources?account=1");
  const viewTabs = page.getByRole("tablist", { name: "来源视图" });
  await expect(viewTabs.getByRole("tab", { name: /^全部频道/ })).toContainText("4");
  await expect(viewTabs.getByRole("tab", { name: /^未分组/ })).toContainText("1");
  await expect(viewTabs.getByRole("tab", { name: /^Telegram 分组/ })).toContainText("1");
  await expect(page.getByText("计数为账号范围；多分组来源只计一次")).toBeVisible();
  await expect(page.locator("[data-source-id]:visible")).toHaveCount(4);
  // Default sort is by lag, so the row that is furthest behind comes first.
  await expect(page.locator("[data-source-id]:visible").first()).toHaveAttribute("data-source-id", "12");
  await expect(page.locator('[data-source-id="12"]:visible')).toContainText("读取异常");
  await expect(page.locator('[data-source-id="11"]:visible')).toContainText("规则 2");
  await expect(page.locator('[data-source-id="11"]:visible')).toContainText("合成分组");
  await expect(page.locator('[data-source-id="14"]:visible')).toContainText("已停用");
  expect(state.sourceListRequests.at(-1)?.get("view")).toBe("all");
  expect(state.sourceListRequests.at(-1)?.get("sort")).toBe("lag");
  await page.screenshot({ path: testInfo.outputPath("source-list-all-1440.png"), fullPage: true });

  await page.getByLabel("排序").selectOption("id");
  await expect(page).toHaveURL(/sort=id/);
  await expect(page.locator("[data-source-id]:visible").first()).toHaveAttribute("data-source-id", "11");
  expect(state.sourceListRequests.at(-1)?.get("sort")).toBe("id");

  await page.getByPlaceholder("搜索名称、@用户名或来源 ID").fill("合成异常源 B");
  await expect(page).toHaveURL(/q=/);
  await expect(page.locator('[data-source-id="12"]:visible')).toHaveCount(1);
  await expect(page.locator('[data-source-id="11"]')).toHaveCount(0);
  expect(state.sourceListRequests.at(-1)?.get("q")).toBe("合成异常源 B");
  await page.getByPlaceholder("搜索名称、@用户名或来源 ID").fill("");
  await expect(page).not.toHaveURL(/q=/);
  await expect(page.locator("[data-source-id]:visible")).toHaveCount(4);

  const statusTabs = page.getByRole("tablist", { name: "视图切换" });
  await statusTabs.getByRole("tab", { name: /^已停用/ }).click();
  await expect(page).toHaveURL(/filter=off/);
  await expect(page.locator("[data-source-id]:visible")).toHaveCount(1);
  await expect(page.locator('[data-source-id="14"]:visible')).toHaveCount(1);
  await expect(page.locator('[data-source-id="11"]')).toHaveCount(0);
  await statusTabs.getByRole("tab", { name: /^全部/ }).click();
  await expect(page).not.toHaveURL(/filter=off/);

  await viewTabs.getByRole("tab", { name: /^未分组/ }).click();
  await expect(page).toHaveURL(/view=unassigned/);
  await expect(page.locator("[data-source-id]:visible")).toHaveCount(1);
  await expect(page.locator('[data-source-id="13"]:visible')).toHaveCount(1);
  await expect(page.getByText("未归入任何 Telegram 分组的来源；未分组不等于删除、封禁或读取异常")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("source-list-unassigned-1440.png"), fullPage: true });

  await viewTabs.getByRole("tab", { name: /^Telegram 分组/ }).click();
  await expect(page).toHaveURL(/view=folder/);
  await expect(page).toHaveURL(/folder=10/);
  await expect(page.locator("[data-source-id]:visible")).toHaveCount(3);
  await expect(page.locator('[data-source-id="13"]')).toHaveCount(0);
  await expect(page.locator('[data-source-id="11"]:visible')).toHaveCount(1);
  await page.screenshot({ path: testInfo.outputPath("source-list-folder-1440.png"), fullPage: true });

  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("source-list-folder-390.png"), fullPage: true });
  await page.setViewportSize({ width: 320, height: 760 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("source-list-folder-320.png"), fullPage: true });
});

test("source list pagination is URL-stable and a deep link outside the page can be located", async ({ page }, testInfo) => {
  state.accountHealthMode = true;
  state.sourceIssueMode = "paged";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/sources?account=1&sort=id");
  await expect(page.getByText("第 1 / 2 页 · 共 30 个来源")).toBeVisible();
  await expect(page.locator('[data-source-id="11"]:visible')).toHaveCount(1);
  await expect(page.locator('[data-source-id="1022"]')).toHaveCount(0);
  await page.getByRole("button", { name: "下一页" }).click();
  await expect(page).toHaveURL(/page=2/);
  await expect(page.getByText("第 2 / 2 页 · 共 30 个来源")).toBeVisible();
  await expect(page.locator('[data-source-id="1022"]:visible')).toHaveCount(1);
  await expect(page.locator('[data-source-id="11"]')).toHaveCount(0);
  expect(state.sourceListRequests.at(-1)?.get("offset")).toBe("25");
  expect(state.sourceListRequests.at(-1)?.get("limit")).toBe("25");
  await page.reload();
  await expect(page.getByText("第 2 / 2 页 · 共 30 个来源")).toBeVisible();
  await expect(page.locator('[data-source-id="1022"]:visible')).toHaveCount(1);
  await page.getByRole("button", { name: "上一页" }).click();
  await expect(page).not.toHaveURL(/page=2/);
  await expect(page.locator('[data-source-id="11"]:visible')).toHaveCount(1);

  // Deep link to a source that lives on page 2 of the unassigned view.
  await page.goto("/sources?account=1&sort=id&source=1026");
  const banner = page.getByTestId("source-deep-link-banner");
  await expect(banner).toContainText("已定位来源 #1026");
  await expect(banner).toContainText("当前筛选/分页未显示该行");
  await expect(page).toHaveURL(/view=unassigned/);
  await banner.getByRole("button", { name: "在列表中显示" }).click();
  await expect(banner).not.toContainText("当前筛选/分页未显示该行");
  await expect(page.locator('[data-source-id="1026"][data-highlighted="true"]:visible')).toHaveCount(1);
  expect(state.sourceListRequests.at(-1)?.get("q")).toBe("1026");
  await page.screenshot({ path: testInfo.outputPath("source-list-deep-link-located-1440.png"), fullPage: true });
});

test("source detail explains every configured rule and links delivery history by source", async ({ page }, testInfo) => {
  state.accountHealthMode = true;
  state.sourceIssueMode = "data";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/sources?account=1&folder=10");
  await expect(page.locator('[data-source-id="11"]:visible')).toHaveCount(1);
  await page.locator('[data-source-id="11"]:visible').getByRole("button", { name: "打开频道" }).click();
  await expect(page).toHaveURL(/source=11/);
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("来源 #11");
  await expect(dialog).toContainText("合成异常源 A（@synth_issue_a）");
  await expect(dialog).toContainText("当前生效规则（2）");
  await expect(dialog).toContainText("已配置规则（5）");
  await expect(dialog).toContainText("生效 2");
  await expect(dialog).toContainText("被覆盖 1");
  await expect(dialog).toContainText("已停用 1");
  await expect(dialog).toContainText("不生效 1");
  await expect(dialog).toContainText("同一目标有单频道规则，单频道规则优先");
  await expect(dialog).toContainText("由规则 #7 生效");
  await expect(dialog).toContainText("规则已停用，不参与投递");
  await expect(dialog).toContainText("不满足该来源的投递条件");
  await expect(dialog).toContainText("读取状态：频道历史不可读");
  await expect(dialog).toContainText("全部 3");
  await expect(dialog).toContainText("失败 2");
  await expect(dialog.getByRole("link", { name: "该频道失败投递" })).toHaveAttribute(
    "href",
    "/deliveries?account=1&source=11&status=failed",
  );
  await expect(dialog.getByRole("link", { name: "该频道全部投递" })).toHaveAttribute(
    "href",
    "/deliveries?account=1&source=11",
  );
  await expect(dialog.getByRole("link", { name: "该账号全部历史失败" })).toHaveAttribute(
    "href",
    "/deliveries?account=1&status=failed",
  );
  await expect(dialog.getByRole("link", { name: "在规则页查看该来源" })).toHaveAttribute(
    "href",
    "/routes?account=1&source=11",
  );
  await page.screenshot({ path: testInfo.outputPath("source-detail-1440.png"), fullPage: true });
  await dialog.getByRole("link", { name: "该频道失败投递" }).click();
  await expect(page).toHaveURL(/\/deliveries\?account=1&source=11&status=failed$/);
  await expect(page.getByTestId("source-filter-banner")).toContainText("当前按来源 #11 筛选");
  expect(state.deliveryListRequests.some((q) => q.get("source_id") === "11" && q.get("status_filter") === "failed")).toBe(
    true,
  );
  await page.screenshot({ path: testInfo.outputPath("source-delivery-filter-1440.png"), fullPage: true });
});

test("source deep links report missing and cross-account sources without falling back", async ({ page }, testInfo) => {
  state.accountHealthMode = true;
  state.sourceIssueMode = "sameName";
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/sources?account=2&source=11");
  await expect(page.getByTestId("source-deep-link-missing")).toContainText("未找到来源 #11（不存在或不属于该账号）。");
  await expect(page.getByTestId("source-deep-link-banner")).toHaveCount(0);
  await expect(page.locator('[data-highlighted="true"]')).toHaveCount(0);
  await expect(page.locator('[data-source-id="21"]:visible')).toHaveCount(1);
  await page.screenshot({ path: testInfo.outputPath("source-deep-link-missing-1440.png"), fullPage: true });

  await page.goto("/sources?account=2&source=21");
  await expect(page.getByTestId("source-deep-link-banner")).toContainText("已定位来源 #21");
  await expect(page.locator('[data-source-id="21"][data-highlighted="true"]:visible')).toHaveCount(1);

  // Same channel name in another account is not a match either.
  await page.goto("/sources?account=1&source=21");
  await expect(page.getByTestId("source-deep-link-missing")).toContainText("未找到来源 #21（不存在或不属于该账号）。");

  await page.goto("/sources?account=999&source=11");
  await expect(page.getByText("链接中的账号 #999 不存在或已移除；未加载任何账号数据。")).toBeVisible();
  await expect(page.getByRole("tablist", { name: "来源视图" })).toHaveCount(0);
  await expect(page.getByTestId("source-deep-link-banner")).toHaveCount(0);
});
