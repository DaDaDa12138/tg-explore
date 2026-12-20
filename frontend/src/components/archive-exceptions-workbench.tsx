import { useEffect, useMemo, useRef, useState } from "react";
import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router";
import { AlertTriangle, Download, ListChecks, RefreshCw, X } from "lucide-react";
import { api, errorMessage } from "../api";
import { useUrlState, useClearUrlState } from "../lib/use-url-state";
import { fmtBytes, fmtDate, fmtNumber } from "../lib/format";
import { Badge, type Tone } from "./ui/badge";
import { Button } from "./ui/button";
import { Card, CardBody, CardHeader } from "./ui/card";
import { Dialog } from "./ui/dialog";
import { EmptyState, ErrorState, SkeletonList } from "./ui/feedback";
import { Input, Select, Textarea } from "./ui/input";
import {
  probeApplicabilityLabel,
  probeStateLabel,
  probeSummaryText,
  probeTargetKey,
  probeTone,
  RemoteMetadataProbe,
  type ProbeTarget,
  type ProbeTargetRole,
  type RemoteProbe,
} from "./remote-metadata-probe";
import { RemoteProbePreviewDialog, RemoteProbeQueueDialog } from "./remote-probe-queue";

type ExceptionKind = "all" | "verified_unpublished" | "failed_candidate" | "cleanup_issue" | "historical_unknown";
type ExceptionScope = "open" | "active" | "history" | "reviewed" | "all";
type ReviewFilter = "" | "all" | "pending" | "reviewed" | "stale" | "seen" | "conflict" | "reopened";
type ExceptionSort = "recent" | "name" | "job" | "size";
type ReviewBaseline = { key: string; fingerprint: string; revision: number };

type ReviewView = {
  id: number;
  status: string;
  status_label: string;
  note: string;
  revision: number;
  reviewer_name: string;
  reviewed_at: string | null;
  reopened_at: string | null;
  fresh: boolean;
  stale: boolean;
  evidence_fingerprint: string;
};

type LatestCheck = {
  id: number;
  result: string;
  mode: string;
  version_uuid: string;
  error_message: string;
  created_at: string | null;
};

type VersionItem = {
  id: string;
  kind: Exclude<ExceptionKind, "all">;
  kind_label: string;
  reason_code: string;
  reason_label: string;
  active: boolean;
  file_id: number;
  library_id: number;
  rel_path: string;
  name: string;
  media_kind: string;
  size: number;
  current_exists: boolean;
  current_version_uuid: string | null;
  candidate_version_uuid: string | null;
  candidate_state: string | null;
  candidate_job_id: number | null;
  job_id: number | null;
  job_status: string | null;
  job_kind: string | null;
  manifest_state: string;
  manifest_evidence: string;
  manifest_evidence_label: string;
  manifest_generation: number;
  manifest_message_id: number | null;
  candidate_size: number;
  candidate_provenance: string;
  candidate_part_count: number;
  cleanup_state: string;
  cleanup_reason: string;
  source_deleted_at: string | null;
  latest_check: LatestCheck | null;
  review: ReviewView | null;
  reviewed: boolean;
  needs_review: boolean;
  review_stale?: boolean;
  created_at: string | null;
  updated_at: string | null;
  next_step: string;
};

type FileGroup = {
  group_id: string;
  file_id: number;
  library_id: number;
  rel_path: string;
  name: string;
  media_kind: string;
  size: number;
  current: { exists: boolean; version_uuid: string | null; state: string };
  candidate_count: number;
  candidate_total: number;
  job_ids: number[];
  job_count: number;
  primary_kind: Exclude<ExceptionKind, "all">;
  primary_reason_code: string;
  primary_reason_label: string;
  latest_at: string | null;
  review_progress: string;
  reviewed: boolean;
  needs_review: boolean;
  active: boolean;
  next_step: string;
  items: VersionItem[];
};

type Summary = {
  generated_at: string;
  library_id: number;
  total: number;
  open: number;
  active: number;
  history: number;
  needs_review_files: number;
  needs_review_versions: number;
  reviewed_files: number;
  reviewed_versions: number;
  active_files: number;
  active_versions: number;
  history_files: number;
  history_items: number;
  total_files: number;
  by_kind: Record<string, number>;
};

type FilesResponse = {
  generated_at: string;
  summary: Summary;
  view: "files" | "versions";
  pagination: { limit: number; offset: number; total: number; matched_candidates: number; has_more: boolean };
  items: FileGroup[];
};

type ProbeLookupResponse = {
  items: Array<{
    file_id: number;
    version_uuid: string;
    target_role: string;
    probe: RemoteProbe | null;
  }>;
};

type VersionCandidateSummary = {
  version_uuid: string;
  job_id: number | null;
  state: string;
  size: number;
  part_count: number;
  manifest_evidence: string;
  manifest_member: boolean;
  latest_check: LatestCheck | null;
};

type ExceptionDetail = {
  generated_at: string;
  library_id: number;
  file_id: number;
  kind: string;
  issue_key: string;
  reason_code: string;
  rel_path: string;
  file: {
    name: string;
    size: number;
    status: string;
    current_version_uuid: string | null;
    cleanup_state: string;
    cleanup_reason: string;
    parts_present: boolean;
  };
  current: {
    version_uuid: string;
    job_id: number | null;
    job_status: string | null;
    job_kind: string | null;
    size: number;
    sha256: string;
    hash_provenance: string;
    hash_trusted: boolean;
    part_count: number;
    state: string;
    manifest: { evidence: string; sent: boolean; member: boolean; generation: number; message_id: number; ledger_present: boolean };
    latest_check: LatestCheck | null;
    exists: boolean;
    source_index_matches: boolean;
  } | null;
  candidate: {
    version_uuid: string;
    job_id: number | null;
    job_status: string | null;
    job_kind: string | null;
    size: number;
    sha256: string;
    hash_provenance: string;
    hash_trusted: boolean;
    part_count: number;
    state: string;
    manifest: { manifest_evidence: string; manifest_evidence_label: string; manifest_generation: number; manifest_member: boolean; manifest_message_id: number | null; manifest_state: string };
    latest_check: LatestCheck | null;
    reason_code: string;
    reason_label: string;
    plan: { reason_code: string; reason_label: string; explanation: string; forbidden_actions: string[]; next_step: string };
  } | null;
  candidates: VersionCandidateSummary[];
  compare: { result: string; label: string; verified_remote: boolean };
  job: { id: number; kind: string; status: string; total: number; done: number; failed: number; manifest_state: string; manifest_generation: number; manifest_message_id: number | null; created_at: string | null; finished_at: string | null } | null;
  manifest: { ledger: { id: number; generation: number; state: string; message_id: number | null; uuid: string | null; size: number; sha256: string | null; created_at: string | null } | null; candidate_evidence: unknown };
  checks: LatestCheck[];
  cleanup: { source_state: string; cleanup_state: string; reason: string; checked_at: string | null };
  receipts: Array<{ id: number; state: string; reason: string; version_uuid: string | null; job_id: number | null; created_at: string | null }>;
  quarantine: Array<{ attempt_id: string; state: string; outcome: string; detail: string; retry_count: number; next_retry_at: string | null; last_error: string; source_locator: string; quarantine_locator: string; version_uuid: string; created_at: string | null }>;
  reviews: Array<{ id: number; status: string; note: string; revision: number; reviewer_name: string; evidence_fingerprint: string; created_at: string | null; updated_at: string | null }>;
  review_events: Array<{ id: number; action: string; status: string; note: string; revision: number; reviewer_name: string; created_at: string | null }>;
  plan: { reason_code: string; reason_label: string; explanation: string; forbidden_actions: string[]; next_step: string };
  evidence_fingerprint: string | null;
  review: ReviewView | null;
};

const KIND_OPTIONS: Array<{ value: ExceptionKind; label: string }> = [
  { value: "all", label: "全部类型" },
  { value: "verified_unpublished", label: "未发布 verified 候选" },
  { value: "failed_candidate", label: "失败候选" },
  { value: "cleanup_issue", label: "源保留 / 清理异常" },
  { value: "historical_unknown", label: "历史证据未知" },
];

const SCOPE_OPTIONS: Array<{ value: ExceptionScope; label: string }> = [
  { value: "open", label: "需人工核查（不含历史）" },
  { value: "active", label: "正常处理中" },
  { value: "reviewed", label: "已核查" },
  { value: "history", label: "历史证据未知" },
  { value: "all", label: "全部记录" },
];

const REVIEW_FILTER_OPTIONS: Array<{ value: ReviewFilter; label: string }> = [
  { value: "", label: "全部核查状态" },
  { value: "pending", label: "尚未核查 / 待重查" },
  { value: "reviewed", label: "已核查（fresh）" },
  { value: "stale", label: "证据变化（stale）" },
  { value: "seen", label: "已查看，待确认" },
  { value: "conflict", label: "证据冲突，待核查" },
  { value: "reopened", label: "已重新打开" },
];

const SORT_OPTIONS: Array<{ value: ExceptionSort; label: string }> = [
  { value: "recent", label: "最近证据时间" },
  { value: "name", label: "路径名称" },
  { value: "job", label: "关联任务" },
  { value: "size", label: "文件大小" },
];

const KIND_TONE: Record<string, Tone> = {
  verified_unpublished: "warn",
  failed_candidate: "danger",
  cleanup_issue: "danger",
  historical_unknown: "neutral",
};

const REVIEW_STATUS_OPTIONS = [
  { value: "seen", label: "已查看，待进一步确认" },
  { value: "reviewed", label: "已核查，保留当前索引" },
  { value: "conflict", label: "证据冲突，继续待核查" },
];

function shortId(value: string | null | undefined): string {
  if (!value) return "—";
  return value.length > 14 ? `${value.slice(0, 8)}…${value.slice(-4)}` : value;
}

function safeTime(value: string | null | undefined): string {
  return value ? fmtDate(value) : "—";
}

function currentTargetForGroup(groupItem: FileGroup): ProbeTarget | null {
  if (!groupItem.current.exists || !groupItem.current.version_uuid) return null;
  return {
    key: probeTargetKey(groupItem.file_id, groupItem.current.version_uuid, "current"),
    file_id: groupItem.file_id,
    version_uuid: groupItem.current.version_uuid,
    target_role: "current",
    file_name: groupItem.name,
    rel_path: groupItem.rel_path,
  };
}

function candidateTargetForItem(item: VersionItem): ProbeTarget | null {
  if (
    (item.kind !== "verified_unpublished" && item.kind !== "failed_candidate") ||
    !item.candidate_version_uuid
  ) {
    return null;
  }
  return {
    key: probeTargetKey(item.file_id, item.candidate_version_uuid, "candidate"),
    file_id: item.file_id,
    version_uuid: item.candidate_version_uuid,
    target_role: "candidate",
    file_name: item.name,
    rel_path: item.rel_path,
    part_count: item.candidate_part_count,
  };
}

function currentTargetForDetail(d: ExceptionDetail): ProbeTarget | null {
  if (!d.current?.exists || !d.current.version_uuid) return null;
  return {
    key: probeTargetKey(d.file_id, d.current.version_uuid, "current"),
    file_id: d.file_id,
    version_uuid: d.current.version_uuid,
    target_role: "current",
    file_name: d.file.name,
    rel_path: d.rel_path,
    part_count: d.current.part_count,
  };
}

function candidateTargetForDetail(d: ExceptionDetail, versionUuid: string, state: string, partCount?: number): ProbeTarget | null {
  if (state !== "verified" && state !== "failed") return null;
  return {
    key: probeTargetKey(d.file_id, versionUuid, "candidate"),
    file_id: d.file_id,
    version_uuid: versionUuid,
    target_role: "candidate",
    file_name: d.file.name,
    rel_path: d.rel_path,
    part_count: partCount,
  };
}

function ProbeCheckbox({
  checked,
  onChange,
  label,
  ariaLabel,
}: {
  checked: boolean;
  onChange: (checked: boolean) => void;
  label: string;
  ariaLabel?: string;
}) {
  return (
    <label className="inline-flex items-center gap-1.5 text-[11px] text-fg-muted">
      <input
        type="checkbox"
        className="h-4 w-4 shrink-0 accent-[hsl(var(--primary))]"
        checked={checked}
        aria-label={ariaLabel ?? label}
        onChange={(event) => onChange(event.target.checked)}
      />
      <span>{label}</span>
    </label>
  );
}

function ProbeSummary({
  probe,
  emptyLabel = "远端检查：未检查",
}: {
  probe?: RemoteProbe | null;
  emptyLabel?: string;
}) {
  if (!probe) return <span className="text-[11px] text-fg-muted">{emptyLabel}</span>;
  return (
    <span className="flex flex-wrap items-center gap-1 text-[11px] text-fg-muted">
      <Badge tone={probeTone(probe)}>远端检查：{probeStateLabel(probe)}</Badge>
      <span>{probeSummaryText(probe)}</span>
      {probe.applicability && probe.applicability !== "as_of" ? (
        <span className="text-warn">（{probeApplicabilityLabel(probe)}）</span>
      ) : null}
    </span>
  );
}

function useMobile(): boolean {
  const [mobile, setMobile] = useState(() => typeof window !== "undefined" && window.matchMedia("(max-width: 767px)").matches);
  useEffect(() => {
    const query = window.matchMedia("(max-width: 767px)");
    const update = () => setMobile(query.matches);
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  return mobile;
}

function JobLink({ jobId, onOpenJob }: { jobId: number | null; onOpenJob: (jobId: number) => void }) {
  if (!jobId) return <span className="text-fg-subtle">—</span>;
  return (
    <button type="button" className="text-primary underline-offset-2 hover:underline" onClick={() => onOpenJob(jobId)}>
      #{jobId}
    </button>
  );
}

function SummaryTile({
  label,
  value,
  sub,
  tone,
  onClick,
  active,
}: {
  label: string;
  value: number | string;
  sub?: string;
  tone: Tone;
  onClick: () => void;
  active?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={`min-w-0 rounded-control border px-3 py-2 text-left transition-colors hover:border-primary/50 ${active ? "border-primary bg-primary/5" : "border-line bg-surface-2/40"}`}
    >
      <span className="block truncate text-[11px] text-fg-muted">{label}</span>
      <span className="mt-0.5 flex items-baseline gap-1 text-fg">
        <span className="text-lg font-semibold tabular-nums">{fmtNumber(Number(value))}</span>
        <Badge tone={tone}>{sub ?? "项"}</Badge>
      </span>
    </button>
  );
}

function StatusBadges({ item }: { item: VersionItem }) {
  return (
    <div className="flex flex-wrap items-center gap-1">
      <Badge tone={KIND_TONE[item.kind] ?? "neutral"}>{item.kind_label}</Badge>
      {item.kind === "historical_unknown" ? (
        <Badge tone="neutral">历史记录</Badge>
      ) : item.review?.stale ? (
        <Badge tone="warn">证据变化 · 待重查</Badge>
      ) : item.reviewed ? (
        <Badge tone="success">已核查</Badge>
      ) : item.active ? (
        <Badge tone="info">处理中</Badge>
      ) : (
        <Badge tone={item.review ? "neutral" : "warn"}>{item.review?.status_label ?? "待核查"}</Badge>
      )}
    </div>
  );
}

export function ArchiveExceptionsWorkbench({
  libraryId,
  onOpenFile,
  onOpenJob,
}: {
  libraryId: number | null;
  onOpenFile: (fileId: number) => void;
  onOpenJob: (jobId: number) => void;
}) {
  const client = useQueryClient();
  const mobile = useMobile();
  const limit = mobile ? 12 : 25;
  const [group, setGroup] = useUrlState("xgroup");
  const [kind, setKind] = useUrlState("xkind");
  const [scope, setScope] = useUrlState("xscope");
  const [reviewFilter, setReviewFilter] = useUrlState("xreview");
  const [q, setQ] = useUrlState("xq");
  const [jobParam, setJobParam] = useUrlState("xjob");
  const [sort, setSort] = useUrlState("xsort");
  const [candidateState, setCandidateState] = useUrlState("xcand");
  const [manifestFilter, setManifestFilter] = useUrlState("xmanifest");
  const [fileParam] = useUrlState("xfile");
  const [versionParam] = useUrlState("xver");
  const [queueParam, setQueueParam] = useUrlState("xqueue");
  const [, setSearchParams] = useSearchParams();
  const clearFilters = useClearUrlState([
    "xkind", "xscope", "xreview", "xq", "xjob", "xsort", "xcand", "xmanifest", "xfile", "xver",
  ]);
  const [queryInput, setQueryInput] = useState(q);
  const [jobInput, setJobInput] = useState(jobParam);
  const [offset, setOffset] = useState(0);
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [expanded, setExpanded] = useState<Record<number, boolean>>({});
  const [reviewStatus, setReviewStatus] = useState("seen");
  const [reviewBaseline, setReviewBaseline] = useState<ReviewBaseline | null>(null);
  const [reviewNotice, setReviewNotice] = useState("");
  const [reviewError, setReviewError] = useState("");
  const [saving, setSaving] = useState(false);
  const [selectedTargets, setSelectedTargets] = useState<ProbeTarget[]>([]);
  const [previewOpen, setPreviewOpen] = useState(false);
  const [selectionError, setSelectionError] = useState("");
  const reviewTargetRef = useRef("");
  const reviewNoteRef = useRef<HTMLTextAreaElement>(null);

  const effectiveGroup = group === "versions" ? "versions" : "files";
  const effectiveKind = (kind || "all") as ExceptionKind;
  const effectiveScope = (scope || "open") as ExceptionScope;
  const effectiveReview = (reviewFilter || "") as ReviewFilter;
  const effectiveSort = (sort || "recent") as ExceptionSort;
  const jobId = /^\d+$/.test(jobParam) ? Number(jobParam) : null;
  const fileId = /^\d+$/.test(fileParam) ? Number(fileParam) : null;

  useEffect(() => setQueryInput(q), [q]);
  useEffect(() => setJobInput(jobParam), [jobParam]);
  useEffect(() => {
    const timer = window.setTimeout(() => {
      const next = queryInput.trim();
      if (next !== q) setQ(next);
    }, 300);
    return () => window.clearTimeout(timer);
  }, [queryInput, q, setQ]);
  useEffect(() => {
    const timer = window.setTimeout(() => {
      const next = jobInput.trim();
      if (next !== jobParam) setJobParam(next);
    }, 300);
    return () => window.clearTimeout(timer);
  }, [jobInput, jobParam, setJobParam]);
  useEffect(() => {
    setOffset(0);
    setExpanded({});
  }, [libraryId, group, kind, scope, reviewFilter, q, jobParam, sort, candidateState, manifestFilter]);
  useEffect(() => {
    if (!fileId) {
      setReviewStatus("seen");
      setReviewBaseline(null);
      setReviewNotice("");
      setReviewError("");
    }
  }, [fileId]);
  useEffect(() => {
    setSelectedTargets([]);
    setPreviewOpen(false);
    setSelectionError("");
  }, [libraryId]);

  const list = useQuery({
    queryKey: ["library-exceptions", libraryId, effectiveGroup, effectiveKind, effectiveScope, effectiveReview, q, jobParam, effectiveSort, candidateState, manifestFilter, limit, offset],
    queryFn: ({ signal }) =>
      api<FilesResponse>(`/api/library/libraries/${libraryId}/exceptions`, {
        query: {
          group: effectiveGroup,
          kind: effectiveKind,
          scope: effectiveScope,
          review: effectiveReview || undefined,
          q: q || undefined,
          job_id: jobId ?? undefined,
          sort: effectiveSort,
          candidate_state: candidateState || undefined,
          manifest_evidence: manifestFilter || undefined,
          limit,
          offset,
        },
        signal,
      }),
    enabled: Boolean(libraryId),
    refetchInterval: (query) => {
      // Poll only while the foreground view has real active evidence; history
      // and manually-reviewed rows do not justify continuous global polling.
      const items = query.state.data?.items ?? [];
      const active = items.some((entry) => entry.active || entry.items?.some((item) => item.active));
      return active ? 15000 : 60000;
    },
    refetchIntervalInBackground: false,
  });

  const detail = useQuery({
    queryKey: ["library-exception-detail", libraryId, fileId, versionParam],
    queryFn: ({ signal }) =>
      api<ExceptionDetail>(`/api/library/libraries/${libraryId}/exceptions/${fileId}`, {
        query: { version_uuid: versionParam || undefined },
        signal,
      }),
    enabled: Boolean(libraryId && fileId),
    retry: false,
    refetchInterval: false,
  });

  const lookupTargets = useMemo(() => {
    const map = new Map<string, ProbeTarget>();
    for (const group of list.data?.items ?? []) {
      const current = currentTargetForGroup(group);
      if (current) map.set(current.key, current);
      for (const item of group.items) {
        const candidate = candidateTargetForItem(item);
        if (candidate) map.set(candidate.key, candidate);
      }
    }
    if (detail.data) {
      const current = currentTargetForDetail(detail.data);
      if (current) map.set(current.key, current);
      for (const candidate of detail.data.candidates) {
        const target = candidateTargetForDetail(
          detail.data,
          candidate.version_uuid,
          candidate.state,
          candidate.part_count,
        );
        if (target) map.set(target.key, target);
      }
      if (detail.data.candidate) {
        const target = candidateTargetForDetail(
          detail.data,
          detail.data.candidate.version_uuid,
          detail.data.candidate.state,
          detail.data.candidate.part_count,
        );
        if (target) map.set(target.key, target);
      }
    }
    return [...map.values()];
  }, [list.data?.items, detail.data]);

  const lookupChunks = useMemo(() => {
    const chunks: ProbeTarget[][] = [];
    for (let index = 0; index < lookupTargets.length; index += 100) {
      chunks.push(lookupTargets.slice(index, index + 100));
    }
    return chunks;
  }, [lookupTargets]);

  const lookupQueries = useQueries({
    queries: lookupChunks.map((chunk) => ({
      queryKey: ["library-remote-probe-lookup", libraryId, chunk.map((target) => target.key).join("|")],
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        api<ProbeLookupResponse>(`/api/library/libraries/${libraryId}/remote-probes/lookup`, {
          method: "POST",
          json: {
            targets: chunk.map((target) => ({
              file_id: target.file_id,
              version_uuid: target.version_uuid,
              target_role: target.target_role,
            })),
          },
          signal,
        }),
      enabled: Boolean(libraryId),
      retry: false,
      refetchInterval: (query: { state: { data?: ProbeLookupResponse } }) =>
        query.state.data?.items.some(
          (item) => item.probe && (item.probe.state === "queued" || item.probe.state === "running"),
        )
          ? 3000
          : false,
    })),
  });

  const probeByKey = useMemo(() => {
    const map = new Map<string, RemoteProbe | null>();
    for (const query of lookupQueries) {
      for (const item of query.data?.items ?? []) {
        map.set(
          probeTargetKey(item.file_id, item.version_uuid, item.target_role as ProbeTargetRole),
          item.probe,
        );
      }
    }
    return map;
  }, [lookupQueries]);
  const lookupError = lookupQueries.find((query) => query.error)?.error;
  const selectedKeys = useMemo(
    () => new Set(selectedTargets.map((target) => target.key)),
    [selectedTargets],
  );
  const selectedParts = selectedTargets.reduce((sum, target) => sum + (target.part_count ?? 0), 0);
  const queueOpen = queueParam === "1";

  const reviewTarget = detail.data
    ? `${libraryId}:${detail.data.file_id}:${detail.data.candidate?.version_uuid ?? "cleanup"}`
    : "";
  reviewTargetRef.current = reviewTarget;
  const currentReviewFingerprint = detail.data?.evidence_fingerprint ?? "";
  const currentReviewRevision = detail.data?.review?.revision ?? 0;
  const reviewDrifted = Boolean(
    detail.data &&
      reviewBaseline?.key === reviewTarget &&
      (reviewBaseline.fingerprint !== currentReviewFingerprint ||
        // A revision behind our just-saved baseline only means the detail query
        // has not caught up yet.  A newer revision means someone else changed it.
        currentReviewRevision > reviewBaseline.revision),
  );
  useEffect(() => {
    if (!detail.data || !reviewTarget) return;
    setReviewNotice("");
    setReviewError("");
    setReviewStatus("seen");
    setReviewBaseline({
      key: reviewTarget,
      fingerprint: detail.data.evidence_fingerprint ?? "",
      revision: detail.data.review?.revision ?? 0,
    });
    // Only reset when the reviewed target changes; background refetches must
    // keep the note the operator is typing and must not silently re-bind it.
  }, [reviewTarget]); // eslint-disable-line react-hooks/exhaustive-deps

  if (!libraryId) return null;

  const items = list.data?.items ?? [];
  const summary = list.data?.summary;
  const total = list.data?.pagination.total ?? 0;
  const page = Math.floor(offset / limit) + 1;
  const pages = Math.max(1, Math.ceil(total / limit));

  function refresh() {
    setReviewNotice("");
    void client.invalidateQueries({ queryKey: ["library-exceptions", libraryId] });
    void client.invalidateQueries({ queryKey: ["library-exception-detail", libraryId] });
    void client.invalidateQueries({ queryKey: ["library-remote-probe-lookup"] });
  }

  function toggleTarget(target: ProbeTarget, checked: boolean) {
    const exists = selectedTargets.some((item) => item.key === target.key);
    if (checked && !exists) {
      if (selectedTargets.length >= 5) {
        setSelectionError("每批最多选择 5 个精确版本目标；请先移除已选目标后再选择。");
        return;
      }
      setSelectedTargets([...selectedTargets, target]);
      setSelectionError("");
      return;
    }
    if (!checked && exists) {
      setSelectedTargets(selectedTargets.filter((item) => item.key !== target.key));
      setSelectionError("");
    }
  }

  function removeTarget(key: string) {
    setSelectedTargets(selectedTargets.filter((item) => item.key !== key));
    setSelectionError("");
  }

  function openVersionFromQueue(targetFileId: number, targetVersionUuid: string, targetRole: ProbeTargetRole) {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.delete("xqueue");
        next.set("xfile", String(targetFileId));
        if (targetRole === "candidate") next.set("xver", targetVersionUuid);
        else next.delete("xver");
        return next;
      },
      { replace: true },
    );
  }

  function clearAll() {
    clearFilters();
    setOffset(0);
  }

  function exportView(format: "csv" | "json", onlyFileId?: number) {
    if (!libraryId) return;
    const params = new URLSearchParams({
      group: effectiveGroup,
      kind: effectiveKind,
      scope: effectiveScope,
      sort: effectiveSort,
      format,
      limit: "5000",
    });
    if (effectiveReview) params.set("review", effectiveReview);
    if (q) params.set("q", q);
    if (jobId) params.set("job_id", String(jobId));
    if (candidateState) params.set("candidate_state", candidateState);
    if (manifestFilter) params.set("manifest_evidence", manifestFilter);
    if (onlyFileId) params.set("file_id", String(onlyFileId));
    const anchor = document.createElement("a");
    anchor.href = `/api/library/libraries/${libraryId}/exceptions/export?${params.toString()}`;
    anchor.download = `library-${libraryId}-exceptions.${format}`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  }

  function openDetail(
    item: Pick<VersionItem, "file_id" | "kind" | "candidate_version_uuid">,
    versionOverride?: string,
  ) {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.set("xfile", String(item.file_id));
        if (versionOverride !== undefined) {
          if (versionOverride) next.set("xver", versionOverride);
          else next.delete("xver");
        } else if (
          (item.kind === "verified_unpublished" || item.kind === "failed_candidate") &&
          item.candidate_version_uuid
        ) {
          next.set("xver", item.candidate_version_uuid);
        } else {
          next.delete("xver");
        }
        return next;
      },
      { replace: true },
    );
  }

  function closeDetail() {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.delete("xfile");
        next.delete("xver");
        return next;
      },
      { replace: true },
    );
  }

  function selectCandidate(versionUuid: string) {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.set("xver", versionUuid);
        return next;
      },
      { replace: true },
    );
  }

  function confirmCurrentEvidence() {
    const data = detail.data;
    if (!data) return;
    setReviewBaseline({
      key: reviewTarget,
      fingerprint: data.evidence_fingerprint ?? "",
      revision: data.review?.revision ?? 0,
    });
    setReviewError("");
    setReviewNotice("已确认当前显示的版本与核查修订；草稿备注仍保留，可继续登记。");
  }

  async function submitReview(action: "review" | "reopen") {
    const data = detail.data;
    if (!data?.evidence_fingerprint) return;
    if (!reviewBaseline || reviewBaseline.key !== reviewTarget || reviewDrifted) {
      setReviewError("当前显示的版本证据或核查修订已变化，请先点“重新确认当前证据”后再登记。");
      return;
    }
    const kind =
      data.candidate
        ? data.candidate.state === "failed"
          ? "failed_candidate"
          : "verified_unpublished"
        : "cleanup_issue";
    const version = data.candidate?.version_uuid ?? "";
    const targetAtSubmit = reviewTarget;
    const submittedNote = action === "review" ? (reviewNoteRef.current?.value ?? "") : "";
    setSaving(true);
    setReviewError("");
    setReviewNotice("");
    try {
      const result = await api<{ changed: boolean; review: ReviewView }>(
        `/api/library/libraries/${libraryId}/exceptions/${data.file_id}/reviews`,
        {
          json: {
            kind,
            version_uuid: version,
            action,
            status: action === "review" ? reviewStatus : "seen",
            note: submittedNote,
            // Bound to the opened/confirmed draft, never to a silent background refresh.
            expected_fingerprint: reviewBaseline.fingerprint,
            expected_revision: reviewBaseline.revision,
          },
        },
      );
      if (reviewTargetRef.current === targetAtSubmit) {
        if (reviewNoteRef.current) reviewNoteRef.current.value = result.review?.note ?? submittedNote;
        setReviewNotice(
          result.changed
            ? action === "reopen"
              ? "已重新打开该核查项；原结论与备注保留在事件历史中。"
              : "已登记人工核查结论；未改变归档、清理、发布或远端内容。"
            : "相同结论已存在，本次未重复追加事件。",
        );
        setReviewBaseline((previous) =>
          previous?.key === targetAtSubmit
            ? { ...previous, revision: result.review?.revision ?? previous.revision }
            : previous,
        );
      }
      await Promise.all([
        client.invalidateQueries({ queryKey: ["library-exceptions", libraryId] }),
        client.invalidateQueries({ queryKey: ["library-exception-detail", libraryId, fileId] }),
      ]);
    } catch (error) {
      if (reviewTargetRef.current === targetAtSubmit) {
        setReviewError(errorMessage(error));
      }
      // Keep the draft visible and refresh evidence so the operator can
      // explicitly re-confirm; never resubmit with the newer values.
      void client.invalidateQueries({ queryKey: ["library-exception-detail", libraryId, fileId] });
    } finally {
      setSaving(false);
    }
  }

  const activeFilterCount = [kind, scope, reviewFilter, q, jobParam, sort, candidateState, manifestFilter, effectiveGroup !== "files" ? effectiveGroup : ""].filter(Boolean).length;
  const d = detail.data;
  const detailCurrentTarget = d ? currentTargetForDetail(d) : null;
  const detailCandidateTarget = d?.candidate
    ? candidateTargetForDetail(d, d.candidate.version_uuid, d.candidate.state, d.candidate.part_count)
    : null;
  const trendTone: Tone = d?.compare.result === "identical_digest" ? "success" : d?.compare.result === "different" ? "danger" : "neutral";

  return (
    <>
      <Card>
        <CardHeader
          title="归档异常"
          description="按文件聚合查看异常：一个文件可展开多个候选版本并逐个对比、登记人工核查结论。此页只读展示证据，不创建候选、不重传、不发布版本、不删除源文件。"
          icon={AlertTriangle}
          actions={
            <div className="flex flex-wrap items-center gap-2">
              <Button size="sm" variant="secondary" onClick={() => setQueueParam("1")}>
                <ListChecks className="h-4 w-4" />
                检查队列
                {selectedTargets.length ? (
                  <span className="ml-1 rounded-full bg-primary/15 px-1.5 text-[10px]">{selectedTargets.length}</span>
                ) : null}
              </Button>
              <Button size="sm" variant="ghost" onClick={refresh} disabled={list.isFetching}>
                <RefreshCw className={`h-4 w-4 ${list.isFetching ? "animate-spin" : ""}`} />
                刷新
              </Button>
              <Button size="sm" variant="secondary" onClick={() => exportView("csv")}>
                <Download className="h-4 w-4" />
                导出 CSV
              </Button>
              <Button size="sm" variant="secondary" onClick={() => exportView("json")}>
                JSON
              </Button>
            </div>
          }
        />
        <CardBody className="space-y-4">
          {selectedTargets.length ? (
            <div
              role="region"
              aria-label="已选远端检查目标"
              className="rounded-control border border-primary/30 bg-primary/5 p-3"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="text-xs font-medium text-fg">
                  已选 {selectedTargets.length}/5 个精确版本
                  {selectedParts ? ` · 已知 ${selectedParts} 分片` : ""}
                  <span className="ml-1 font-normal text-fg-muted">（确认前不会发起远端请求）</span>
                </p>
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    size="sm"
                    variant="primary"
                    onClick={() => setPreviewOpen(true)}
                    disabled={selectedParts > 64}
                  >
                    预览并确认检查
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => setSelectedTargets([])}>
                    清空选择
                  </Button>
                </div>
              </div>
              <ul className="mt-2 flex flex-wrap gap-1.5">
                {selectedTargets.map((target) => (
                  <li
                    key={target.key}
                    className="flex max-w-full items-center gap-1 rounded-control border border-line bg-surface px-2 py-1 text-[11px]"
                  >
                    <span className="max-w-[200px] truncate">{target.file_name ?? target.rel_path ?? `文件 #${target.file_id}`}</span>
                    <span className="text-fg-muted">
                      · {target.target_role === "current" ? "当前版本" : "候选版本"} ·{" "}
                      <span className="font-mono">{shortId(target.version_uuid)}</span>
                    </span>
                    <button
                      type="button"
                      className="ml-0.5 rounded p-0.5 text-fg-muted hover:text-fg"
                      aria-label={`移除 ${target.file_name ?? target.file_id} ${shortId(target.version_uuid)}`}
                      onClick={() => removeTarget(target.key)}
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </li>
                ))}
              </ul>
              {selectedParts > 64 ? (
                <p className="mt-1 text-xs text-danger" role="alert">
                  已选目标合计超过 64 分片；请先移除部分目标，预览确认时也会复核。
                </p>
              ) : null}
            </div>
          ) : null}
          {selectionError ? (
            <p role="alert" className="rounded-control border border-danger/40 bg-danger/5 p-2 text-xs text-danger">
              {selectionError}
            </p>
          ) : null}
          {lookupError ? (
            <p role="alert" className="rounded-control border border-warn/40 bg-warn/5 p-2 text-xs text-warn">
              远端检查摘要读取失败：{errorMessage(lookupError)}
            </p>
          ) : null}
          {summary ? (
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-5">
              <SummaryTile
                label="需人工核查文件"
                value={summary.needs_review_files}
                sub={`${summary.needs_review_versions} 版本`}
                tone="warn"
                active={effectiveScope === "open" && !effectiveReview}
                onClick={() => {
                  setScope("open");
                  setKind("");
                  setReviewFilter("");
                }}
              />
              <SummaryTile
                label="已核查文件"
                value={summary.reviewed_files}
                sub={`${summary.reviewed_versions} 版本`}
                tone="success"
                active={effectiveScope === "reviewed"}
                onClick={() => {
                  setScope("reviewed");
                  setKind("");
                  setReviewFilter("");
                }}
              />
              <SummaryTile
                label="处理中文件"
                value={summary.active_files}
                sub={`${summary.active_versions} 版本`}
                tone="info"
                active={effectiveScope === "active"}
                onClick={() => {
                  setScope("active");
                  setKind("");
                  setReviewFilter("");
                }}
              />
              <SummaryTile
                label="清理 / 隔离异常"
                value={summary.by_kind.cleanup_issue ?? 0}
                sub="项"
                tone="danger"
                active={effectiveKind === "cleanup_issue" && effectiveScope !== "history"}
                onClick={() => {
                  setScope("all");
                  setKind("cleanup_issue");
                  setReviewFilter("");
                }}
              />
              <SummaryTile
                label="历史证据未知"
                value={summary.history_files}
                sub={`${summary.history_items} 历史标记`}
                tone="neutral"
                active={effectiveScope === "history"}
                onClick={() => {
                  setScope("history");
                  setKind("");
                  setReviewFilter("");
                }}
              />
            </div>
          ) : null}
          <p className="text-xs text-fg-muted">
            库范围 #{libraryId} · 统计时间 {summary ? safeTime(summary.generated_at) : "—"} · 当前筛选 {fmtNumber(total)}{" "}
            {effectiveGroup === "files" ? "个文件" : "个版本"} · 历史未知与当前告警分开统计；人工核查不会让活跃、清理冲突或 unknown 消失。
          </p>

          <div className="flex items-center gap-2">
            <Input
              className="h-11 flex-1 sm:h-9 sm:max-w-72"
              placeholder="搜索路径、文件名或原因"
              aria-label="搜索归档异常"
              maxLength={200}
              value={queryInput}
              onChange={(event) => setQueryInput(event.target.value)}
            />
            <Button
              size="sm"
              variant="secondary"
              className="h-11 shrink-0 sm:hidden"
              aria-expanded={filtersOpen}
              aria-controls="exception-advanced-filters"
              onClick={() => setFiltersOpen((value) => !value)}
            >
              筛选{activeFilterCount ? ` (${activeFilterCount})` : ""}
            </Button>
          </div>

          <div
            id="exception-advanced-filters"
            className={`${filtersOpen ? "grid" : "hidden"} grid-cols-1 gap-2 sm:grid sm:grid-cols-2 lg:grid-cols-4`}
          >
            <label className="space-y-1 text-xs text-fg-muted">
              视图
              <Select value={effectiveGroup} onChange={(event) => setGroup(event.target.value === "files" ? "" : event.target.value)} aria-label="分组视图">
                <option value="files">按文件聚合</option>
                <option value="versions">按版本展开（旧接口视图）</option>
              </Select>
            </label>
            <label className="space-y-1 text-xs text-fg-muted">
              异常类型
              <Select value={effectiveKind} onChange={(event) => setKind(event.target.value === "all" ? "" : event.target.value)}>
                {KIND_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>{option.label}</option>
                ))}
              </Select>
            </label>
            <label className="space-y-1 text-xs text-fg-muted">
              范围
              <Select value={effectiveScope} onChange={(event) => setScope(event.target.value)}>
                {SCOPE_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>{option.label}</option>
                ))}
              </Select>
            </label>
            <label className="space-y-1 text-xs text-fg-muted">
              人工核查
              <Select value={effectiveReview} onChange={(event) => setReviewFilter(event.target.value)}>
                {REVIEW_FILTER_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>{option.label}</option>
                ))}
              </Select>
            </label>
            <label className="space-y-1 text-xs text-fg-muted">
              候选状态
              <Select value={candidateState} onChange={(event) => setCandidateState(event.target.value)}>
                <option value="">全部候选状态</option>
                <option value="verified">verified</option>
                <option value="failed">failed</option>
              </Select>
            </label>
            <label className="space-y-1 text-xs text-fg-muted">
              Manifest 证据
              <Select value={manifestFilter} onChange={(event) => setManifestFilter(event.target.value)}>
                <option value="">全部证据</option>
                <option value="member">已发送且收录候选</option>
                <option value="conflict">未收录 / payload 不匹配</option>
                <option value="pointer">仅消息指针 / 无 ledger</option>
                <option value="none">未发送 / 无任务</option>
              </Select>
            </label>
            <label className="space-y-1 text-xs text-fg-muted">
              关联任务 ID
              <Input inputMode="numeric" placeholder="例如 1506" value={jobInput} onChange={(event) => setJobInput(event.target.value.replace(/[^\d]/g, ""))} />
            </label>
            <label className="space-y-1 text-xs text-fg-muted">
              排序
              <Select value={effectiveSort} onChange={(event) => setSort(event.target.value === "recent" ? "" : event.target.value)}>
                {SORT_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>{option.label}</option>
                ))}
              </Select>
            </label>
            <div className="flex items-end sm:col-span-2">
              <Button variant="ghost" size="sm" className="w-full" onClick={clearAll}>
                <X className="h-4 w-4" />
                清除筛选
              </Button>
            </div>
          </div>

          {list.isLoading ? (
            <SkeletonList rows={5} />
          ) : list.error ? (
            <ErrorState message={errorMessage(list.error)} onRetry={() => void list.refetch()} />
          ) : items.length === 0 ? (
            <EmptyState
              icon={AlertTriangle}
              title="当前筛选没有归档异常"
              description="默认只显示需人工核查项，不包含历史证据未知与已核查项；可切换范围、核查状态或清除筛选。"
              action={<Button variant="secondary" onClick={clearAll}>清除筛选</Button>}
            />
          ) : (
            <>
              <div className="hidden lg:block">
                <table className="w-full table-fixed text-left text-sm">
                  <thead className="border-b border-line text-xs text-fg-muted">
                    <tr>
                      <th className="px-2 py-2 font-medium">文件 / 当前索引</th>
                      <th className="px-2 py-2 font-medium">异常与核查进度</th>
                      <th className="px-2 py-2 font-medium">候选版本</th>
                      <th className="px-2 py-2 font-medium">关联任务</th>
                      <th className="px-2 py-2 font-medium">最近证据 / 下一步</th>
                      <th className="px-2 py-2 font-medium" />
                    </tr>
                  </thead>
                  <tbody>
                    {items.map((groupItem) => (
                      <GroupRows
                        key={groupItem.group_id}
                        groupItem={groupItem}
                        expanded={Boolean(expanded[groupItem.file_id])}
                        onToggle={() => setExpanded((prev) => ({ ...prev, [groupItem.file_id]: !prev[groupItem.file_id] }))}
                        onOpenDetail={openDetail}
                        onOpenFile={onOpenFile}
                        onOpenJob={onOpenJob}
                        probeByKey={probeByKey}
                        selectedKeys={selectedKeys}
                        onToggleTarget={toggleTarget}
                        mobile={false}
                      />
                    ))}
                  </tbody>
                </table>
              </div>

              <div className="space-y-2 lg:hidden">
                {items.map((groupItem) => (
                  <GroupRows
                    key={groupItem.group_id}
                    groupItem={groupItem}
                    expanded={Boolean(expanded[groupItem.file_id])}
                    onToggle={() => setExpanded((prev) => ({ ...prev, [groupItem.file_id]: !prev[groupItem.file_id] }))}
                    onOpenDetail={openDetail}
                    onOpenFile={onOpenFile}
                    onOpenJob={onOpenJob}
                    probeByKey={probeByKey}
                    selectedKeys={selectedKeys}
                    onToggleTarget={toggleTarget}
                    mobile
                  />
                ))}
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line pt-3 text-xs text-fg-muted">
                <span>
                  第 {page} / {pages} 页 · 共 {fmtNumber(total)} {effectiveGroup === "files" ? "个文件" : "个版本"}
                </span>
                <div className="flex items-center gap-2">
                  <Button size="sm" variant="secondary" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - limit))}>
                    上一页
                  </Button>
                  <Button size="sm" variant="secondary" disabled={offset + limit >= total} onClick={() => setOffset(offset + limit)}>
                    下一页
                  </Button>
                </div>
              </div>
            </>
          )}
        </CardBody>
      </Card>

      <Dialog
        open={Boolean(fileId)}
        onClose={closeDetail}
        size="xl"
        title="版本对比与核查结论"
        description="只读预演：证据来自持久化索引、manifest ledger、检查与隔离记录；不访问 Telegram、不读取媒体字节。登记结论仅记录人工判断，不改变归档、清理、发布或远端可读性。"
        footer={
          <>
            {fileId ? (
              <Button size="sm" variant="secondary" onClick={() => onOpenFile(fileId)}>
                打开文件详情
              </Button>
            ) : null}
            {d?.candidate?.job_id || d?.current?.job_id ? (
              <Button
                size="sm"
                variant="secondary"
                onClick={() => {
                  const target = d?.candidate?.job_id ?? d?.current?.job_id;
                  if (target) onOpenJob(target);
                }}
              >
                打开所属任务
              </Button>
            ) : null}
            {fileId ? (
              <Button size="sm" variant="ghost" onClick={() => exportView("csv", fileId)}>
                <Download className="h-4 w-4" />
                导出本文件组
              </Button>
            ) : null}
            <Button size="sm" variant="ghost" onClick={refresh} disabled={detail.isFetching}>
              <RefreshCw className={`h-4 w-4 ${detail.isFetching ? "animate-spin" : ""}`} />
              刷新核查
            </Button>
          </>
        }
      >
        {detail.isLoading ? (
          <SkeletonList rows={5} />
        ) : detail.error ? (
          <ErrorState message={errorMessage(detail.error)} onRetry={() => void detail.refetch()} />
        ) : d ? (
          <div className="space-y-4 text-sm">
            <div className="rounded-control border border-line bg-surface-2/40 p-3">
              <p className="break-words font-medium text-fg">{d.rel_path}</p>
              <p className="mt-1 text-xs text-fg-muted">
                {d.file.name} · {fmtBytes(d.file.size)} · 文件状态 {d.file.status} · 当前索引 {d.current?.exists ? "有 current" : "无 current"}
              </p>
              <div className="mt-2 flex flex-wrap items-center gap-2">
                <Badge tone={trendTone}>{d.compare.label}</Badge>
                <span className="text-xs text-fg-muted">只读比较（非实时远端校验）</span>
              </div>
            </div>

            {d.plan ? (
              <div className="rounded-control border border-warn/40 bg-warn/5 p-3">
                <p className="text-xs font-medium text-warn">只读预演：{d.plan.reason_code}</p>
                <p className="mt-1 text-sm text-fg">{d.plan.reason_label}</p>
                <p className="mt-1 text-xs text-fg-muted">{d.plan.explanation}</p>
                <p className="mt-2 text-xs text-fg-muted">下一步：{d.plan.next_step}</p>
                <ul className="mt-2 list-disc space-y-0.5 pl-5 text-xs text-fg-muted">
                  {d.plan.forbidden_actions.map((action) => <li key={action}>{action}</li>)}
                </ul>
              </div>
            ) : null}

            <div className="grid min-w-0 gap-3 sm:grid-cols-2">
              <section className="min-w-0 rounded-control border border-line p-3">
                <h3 className="text-xs font-medium text-fg-muted">当前索引（immutable current）</h3>
                {d.current ? (
                  <dl className="mt-2 grid grid-cols-[auto,minmax(0,1fr)] gap-x-3 gap-y-1 text-xs">
                    <dt className="text-fg-muted">UUID</dt><dd className="break-all font-mono">{shortId(d.current.version_uuid)}</dd>
                    <dt className="text-fg-muted">上传任务</dt><dd><JobLink jobId={d.current.job_id} onOpenJob={onOpenJob} /> · {d.current.job_status ?? "未知"}</dd>
                    <dt className="text-fg-muted">大小 / 分片</dt><dd>{fmtBytes(d.current.size)} · {d.current.part_count} 片</dd>
                    <dt className="text-fg-muted">哈希</dt><dd className="break-all">{shortId(d.current.sha256)} · {d.current.hash_provenance}{d.current.hash_trusted ? "" : "（不可信/未确认）"}</dd>
                    <dt className="text-fg-muted">Manifest</dt><dd>{d.current.manifest.evidence} · g{d.current.manifest.generation}{d.current.manifest.member ? " · 收录" : ""}</dd>
                    <dt className="text-fg-muted">最新检查</dt><dd>{d.current.latest_check ? `${d.current.latest_check.result} / ${d.current.latest_check.mode}` : "无"}</dd>
                    <dt className="text-fg-muted">索引一致</dt><dd>{d.current.source_index_matches ? "索引与 current 版本一致" : "索引未指向该 current（需核查）"}</dd>
                  </dl>
                ) : (
                  <p className="mt-2 text-xs text-fg-muted">数据库中没有 current 版本记录。</p>
                )}
                {detailCurrentTarget ? (
                  <div className="mt-2 flex flex-wrap items-center gap-2">
                    <ProbeCheckbox
                      checked={selectedKeys.has(detailCurrentTarget.key)}
                      onChange={(checked) => toggleTarget(detailCurrentTarget, checked)}
                      label="选入本批"
                      ariaLabel={`${shortId(detailCurrentTarget.version_uuid)} 当前版本 远端检查`}
                    />
                    <ProbeSummary probe={probeByKey.get(detailCurrentTarget.key)} />
                  </div>
                ) : null}
                {d.current ? (
                  <RemoteMetadataProbe
                    libraryId={libraryId}
                    fileId={d.file_id}
                    versionUuid={d.current.version_uuid}
                    targetRole="current"
                    embedded
                    compact
                  />
                ) : null}
              </section>
              <section className="min-w-0 rounded-control border border-line p-3">
                <h3 className="text-xs font-medium text-fg-muted">候选版本</h3>
                {d.candidate ? (
                  <>
                    <p className="mt-1 break-words text-xs text-fg">{d.candidate.reason_label}</p>
                    <dl className="mt-2 grid grid-cols-[auto,minmax(0,1fr)] gap-x-3 gap-y-1 text-xs">
                      <dt className="text-fg-muted">UUID</dt><dd className="break-all font-mono">{shortId(d.candidate.version_uuid)}</dd>
                      <dt className="text-fg-muted">状态 / 任务</dt><dd>{d.candidate.state} · <JobLink jobId={d.candidate.job_id} onOpenJob={onOpenJob} /> · {d.candidate.job_status ?? "未知"}</dd>
                      <dt className="text-fg-muted">大小 / 分片</dt><dd>{fmtBytes(d.candidate.size)} · {d.candidate.part_count} 片</dd>
                      <dt className="text-fg-muted">可信哈希</dt><dd className="break-all">{shortId(d.candidate.sha256)} · {d.candidate.hash_provenance}{d.candidate.hash_trusted ? "" : "（不参与摘要确认）"}</dd>
                      <dt className="text-fg-muted">Manifest</dt><dd>{d.candidate.manifest.manifest_evidence_label} · g{d.candidate.manifest.manifest_generation}</dd>
                      <dt className="text-fg-muted">最新检查</dt><dd>{d.candidate.latest_check ? `${d.candidate.latest_check.result} / ${d.candidate.latest_check.mode} · ${safeTime(d.candidate.latest_check.created_at)}` : "该候选版本暂无检查"}</dd>
                      <dt className="text-fg-muted">最新否定</dt><dd className="break-words">{d.candidate.latest_check?.error_message || "无"}</dd>
                    </dl>
                  </>
                ) : (
                  <p className="mt-2 text-xs text-fg-muted">当前查看的是文件级清理/隔离异常；可在下方候选版本列表切换到精确版本对比。</p>
                )}
                {detailCandidateTarget ? (
                  <div className="mt-2 flex flex-wrap items-center gap-2">
                    <ProbeCheckbox
                      checked={selectedKeys.has(detailCandidateTarget.key)}
                      onChange={(checked) => toggleTarget(detailCandidateTarget, checked)}
                      label="选入本批"
                      ariaLabel={`${shortId(detailCandidateTarget.version_uuid)} 候选版本 远端检查`}
                    />
                    <ProbeSummary probe={probeByKey.get(detailCandidateTarget.key)} />
                  </div>
                ) : null}
                {d.candidate ? (
                  <RemoteMetadataProbe
                    libraryId={libraryId}
                    fileId={d.file_id}
                    versionUuid={d.candidate.version_uuid}
                    targetRole="candidate"
                    embedded
                    compact
                  />
                ) : null}
              </section>
            </div>

            {d.candidates.length ? (
              <div className="rounded-control border border-line p-3">
                <h3 className="text-xs font-medium text-fg-muted">本文件全部候选版本（{d.candidates.length}）</h3>
                <div className="mt-2 flex flex-wrap gap-2">
                  {d.candidates.map((candidate) => {
                    const target = candidateTargetForDetail(
                      d,
                      candidate.version_uuid,
                      candidate.state,
                      candidate.part_count,
                    );
                    return (
                      <div
                        key={candidate.version_uuid}
                        className="flex min-w-0 max-w-full flex-col gap-1 rounded-control border border-line p-1.5"
                      >
                        <Button
                          size="sm"
                          variant={d.candidate?.version_uuid === candidate.version_uuid ? "primary" : "secondary"}
                          onClick={() => selectCandidate(candidate.version_uuid)}
                        >
                          {shortId(candidate.version_uuid)} · {candidate.state}
                          {candidate.manifest_member ? " · manifest 收录" : ""}
                        </Button>
                        {target ? (
                          <div className="flex flex-wrap items-center gap-1.5 px-1">
                            <ProbeCheckbox
                              checked={selectedKeys.has(target.key)}
                              onChange={(checked) => toggleTarget(target, checked)}
                              label="选入本批"
                              ariaLabel={`${shortId(target.version_uuid)} 候选版本 远端检查`}
                            />
                            <ProbeSummary probe={probeByKey.get(target.key)} />
                          </div>
                        ) : (
                          <span className="px-1 text-[11px] text-fg-muted">该候选状态不可执行远端检查</span>
                        )}
                      </div>
                    );
                  })}
                </div>
                <p className="mt-2 text-xs text-fg-muted">同文件多个候选各自按版本与任务独立对比，不合并内容，不会删除或替换任何版本。</p>
              </div>
            ) : null}

            <div className="grid min-w-0 gap-3 sm:grid-cols-2">
              <section className="min-w-0 rounded-control border border-line p-3">
                <h3 className="text-xs font-medium text-fg-muted">Manifest / 发送证据</h3>
                <div className="mt-2 space-y-1 text-xs">
                  {d.candidate ? <p>候选证据：{d.candidate.manifest.manifest_evidence_label}</p> : null}
                  <p>
                    Ledger：{d.manifest.ledger ? `g${d.manifest.ledger.generation} · ${d.manifest.ledger.state} · 消息 ${d.manifest.ledger.message_id ?? "—"} · ${safeTime(d.manifest.ledger.created_at)}` : "无 sent ledger（不能仅凭任务状态推导候选可恢复）"}
                  </p>
                  {d.job ? <p>任务 #{d.job.id} {d.job.status} · manifest {d.job.manifest_state} g{d.job.manifest_generation}</p> : null}
                </div>
              </section>
              <section className="min-w-0 rounded-control border border-line p-3">
                <h3 className="text-xs font-medium text-fg-muted">检查证据（精确版本）</h3>
                {d.checks.length ? (
                  <ul className="mt-2 space-y-1 text-xs">
                    {d.checks.slice(0, 3).map((check) => (
                      <li key={check.id}>#{check.id} · {check.result} / {check.mode} · {safeTime(check.created_at)}<br /><span className="text-fg-muted">{check.error_message || "无错误文本"}</span></li>
                    ))}
                  </ul>
                ) : <p className="mt-2 text-xs text-fg-muted">该精确候选版本暂无 check 记录。</p>}
              </section>
            </div>

            <div className="grid min-w-0 gap-3 sm:grid-cols-2">
              <section className="min-w-0 rounded-control border border-line p-3">
                <h3 className="text-xs font-medium text-fg-muted">清理 / 隔离定位</h3>
                <p className="mt-2 text-xs">清理状态：{d.cleanup.cleanup_state || d.cleanup.source_state || "未记录"} · {d.cleanup.reason || "无原因文本"}</p>
                {d.quarantine.length ? (
                  <ul className="mt-2 space-y-2 text-xs">
                    {d.quarantine.slice(0, 5).map((entry) => (
                      <li key={entry.attempt_id} className="break-words">
                        {entry.state}/{entry.outcome} · 重试 {entry.retry_count}{entry.next_retry_at ? ` · 下次 ${safeTime(entry.next_retry_at)}` : ""}<br />
                        原位置 {entry.source_locator || "—"} · 隔离定位 {entry.quarantine_locator || "—"}<br />
                        {entry.last_error || entry.detail || "无错误文本"}
                      </li>
                    ))}
                  </ul>
                ) : <p className="mt-2 text-xs text-fg-muted">无隔离 intent 记录；未持久化的历史对象不追认。</p>}
                {d.receipts.length ? <p className="mt-2 text-xs text-fg-muted">最近回执：#{d.receipts[0].id} {d.receipts[0].state} · {safeTime(d.receipts[0].created_at)}</p> : null}
              </section>
              <section className="min-w-0 rounded-control border border-line p-3">
                <h3 className="text-xs font-medium text-fg-muted">人工核查结论</h3>
                {d.review ? (
                  <div className="mt-2 space-y-1 text-xs">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge tone={d.review.stale ? "warn" : d.review.status === "reviewed" ? "success" : "neutral"}>
                        {d.review.status_label}{d.review.stale ? "（证据已变化）" : ""}
                      </Badge>
                      <span className="text-fg-muted">rev {d.review.revision} · {d.review.reviewer_name || "—"}</span>
                    </div>
                    <p className="break-words text-fg">{d.review.note || "（无备注）"}</p>
                    {d.review.stale ? <p className="text-warn">证据指纹已变化，旧结论已标记 stale；旧备注保留，请重新核查后登记。</p> : null}
                  </div>
                ) : <p className="mt-2 text-xs text-fg-muted">该异常尚无人工核查结论。</p>}
                {d.review_events.length ? (
                  <ul className="mt-2 space-y-1 text-xs text-fg-muted">
                    {d.review_events.slice(0, 3).map((event) => (
                      <li key={event.id}>{event.action} → {event.status} · rev {event.revision} · {event.reviewer_name} · {safeTime(event.created_at)}</li>
                    ))}
                  </ul>
                ) : null}
              </section>
            </div>

            {d.kind === "historical_unknown" ? (
              <p className="rounded-control border border-line bg-surface-2 p-3 text-xs text-fg-muted">
                历史证据未知仅保留追溯：未持久化的历史对象不追认，不参与人工核查，也不会被登记为已删除或已核查。
              </p>
            ) : (<section className="rounded-control border border-primary/30 bg-primary/5 p-3">
              <h3 className="text-sm font-medium text-fg">登记核查结论（仅登记，不改变索引/清理/发布/远端）</h3>
              <p className="mt-1 text-xs text-fg-muted">
                目标：{d.candidate ? `候选版本 ${shortId(d.candidate.version_uuid)}（${d.candidate.state}）` : "文件级清理/隔离异常"}。证据不足时也可以登记“已查看”或“证据冲突”，不会标成“已确认远端可读”。
              </p>
              {d.review?.stale ? <p className="mt-1 text-xs text-warn">当前显示的是 stale 旧结论；重新登记将追加新版本事件并保留旧备注。</p> : null}
              {reviewDrifted ? (
                <div
                  role="alert"
                  className="mt-2 rounded-control border border-warn/50 bg-warn/5 p-2.5 text-xs text-fg"
                >
                  <p className="font-medium text-warn">后台证据或核查修订已变化，草稿已保留但不会自动重绑。</p>
                  <p className="mt-1 text-fg-muted">
                    打开/确认时：指纹 {shortId(reviewBaseline?.fingerprint)} · rev {reviewBaseline?.revision ?? "—"}
                    {" → "}
                    当前：指纹 {shortId(d.evidence_fingerprint)} · rev {d.review?.revision ?? 0}
                  </p>
                  <Button size="sm" variant="secondary" className="mt-2" onClick={confirmCurrentEvidence}>
                    重新确认当前证据
                  </Button>
                </div>
              ) : null}
              <div className="mt-3 grid gap-2 sm:grid-cols-[minmax(0,220px),minmax(0,1fr)]">
                <label className="space-y-1 text-xs text-fg-muted">
                  结论
                  <Select value={reviewStatus} onChange={(event) => setReviewStatus(event.target.value)} aria-label="人工核查结论">
                    {REVIEW_STATUS_OPTIONS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                  </Select>
                </label>
                <label className="space-y-1 text-xs text-fg-muted">
                  备注（限 2000 字，可选）
                  <Textarea
                    key={reviewTarget}
                    ref={reviewNoteRef}
                    rows={2}
                    maxLength={2000}
                    defaultValue={d.review?.note ?? ""}
                    placeholder="例如：待进一步确认候选失败原因；当前索引暂保留"
                  />
                </label>
              </div>
              <div className="mt-3 flex flex-wrap items-center gap-2">
                <Button
                  size="sm"
                  loading={saving}
                  disabled={saving || reviewDrifted || !reviewBaseline || !d.evidence_fingerprint}
                  onClick={() => void submitReview("review")}
                >
                  登记核查结论
                </Button>
                {d.review ? (
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={saving || reviewDrifted || !reviewBaseline}
                    onClick={() => void submitReview("reopen")}
                  >
                    重新打开
                  </Button>
                ) : null}
                <span className="text-[11px] text-fg-muted">
                  草稿绑定指纹 {shortId(reviewBaseline?.fingerprint ?? d.evidence_fingerprint)} · rev{" "}
                  {reviewBaseline?.revision ?? d.review?.revision ?? 0}（当前显示 {shortId(d.evidence_fingerprint)} · rev{" "}
                  {d.review?.revision ?? 0}）
                </span>
              </div>
              {reviewNotice ? <p className="mt-2 text-xs text-success" role="status">{reviewNotice}</p> : null}
              {reviewError ? <p className="mt-2 break-words text-xs text-danger" role="alert">{reviewError}</p> : null}
              {d.review ? (
                <p className="mt-2 text-[11px] text-fg-muted">撤销/重开只追加事件并保留历史结论，不会恢复或删除任何文件。</p>
              ) : null}
            </section>)}
          </div>
        ) : null}
      </Dialog>

      {libraryId ? (
        <>
          <RemoteProbePreviewDialog
            open={previewOpen}
            onClose={() => setPreviewOpen(false)}
            libraryId={libraryId}
            targets={selectedTargets}
            onSubmitted={() => {
              setPreviewOpen(false);
              setSelectedTargets([]);
              setSelectionError("");
              void client.invalidateQueries({ queryKey: ["library-remote-probe-lookup"] });
              void client.invalidateQueries({ queryKey: ["library-remote-probe-queue", libraryId] });
              void client.invalidateQueries({ queryKey: ["library-remote-probe"] });
            }}
          />
          <RemoteProbeQueueDialog
            open={queueOpen}
            onClose={() => setQueueParam("")}
            libraryId={libraryId}
            onOpenVersion={openVersionFromQueue}
          />
        </>
      ) : null}
    </>
  );
}

function groupProbeTargets(groupItem: FileGroup): ProbeTarget[] {
  const targets = new Map<string, ProbeTarget>();
  const current = currentTargetForGroup(groupItem);
  if (current) targets.set(current.key, current);
  for (const item of groupItem.items) {
    const candidate = candidateTargetForItem(item);
    if (candidate) targets.set(candidate.key, candidate);
  }
  return [...targets.values()];
}

function GroupProbeTargets({
  groupItem,
  targets,
  probeByKey,
  selectedKeys,
  onToggleTarget,
  onOpenDetail,
}: {
  groupItem: FileGroup;
  targets: ProbeTarget[];
  probeByKey: Map<string, RemoteProbe | null>;
  selectedKeys: Set<string>;
  onToggleTarget: (target: ProbeTarget, checked: boolean) => void;
  onOpenDetail: (
    item: Pick<VersionItem, "file_id" | "kind" | "candidate_version_uuid">,
    versionOverride?: string,
  ) => void;
}) {
  if (!targets.length) return null;
  return (
    <div className="mt-2 space-y-1.5 border-t border-line pt-2">
      {targets.map((target) => {
        const roleLabel = target.target_role === "current" ? "当前版本" : "候选版本";
        return (
          <div key={target.key} className="flex min-w-0 flex-wrap items-center justify-between gap-1 text-[11px]">
            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
              <ProbeCheckbox
                checked={selectedKeys.has(target.key)}
                onChange={(checked) => onToggleTarget(target, checked)}
                label={roleLabel}
                ariaLabel={`${roleLabel} ${shortId(target.version_uuid)} 远端检查`}
              />
              <span className="font-mono text-fg-muted">{shortId(target.version_uuid)}</span>
              <ProbeSummary probe={probeByKey.get(target.key)} />
            </div>
            <button
              type="button"
              className="shrink-0 text-primary underline-offset-2 hover:underline"
              onClick={() =>
                onOpenDetail(
                  {
                    file_id: groupItem.file_id,
                    kind: groupItem.primary_kind,
                    candidate_version_uuid: target.target_role === "candidate" ? target.version_uuid : null,
                  },
                  target.target_role === "candidate" ? target.version_uuid : "",
                )
              }
            >
              查看
            </button>
          </div>
        );
      })}
    </div>
  );
}

function GroupRows({
  groupItem,
  expanded,
  onToggle,
  onOpenDetail,
  onOpenFile,
  onOpenJob,
  probeByKey,
  selectedKeys,
  onToggleTarget,
  mobile,
}: {
  groupItem: FileGroup;
  expanded: boolean;
  onToggle: () => void;
  onOpenDetail: (
    item: Pick<VersionItem, "file_id" | "kind" | "candidate_version_uuid">,
    versionOverride?: string,
  ) => void;
  onOpenFile: (fileId: number) => void;
  onOpenJob: (jobId: number) => void;
  probeByKey: Map<string, RemoteProbe | null>;
  selectedKeys: Set<string>;
  onToggleTarget: (target: ProbeTarget, checked: boolean) => void;
  mobile: boolean;
}) {
  const primaryCandidate = groupItem.items.find((item) => item.candidate_version_uuid && item.kind !== "cleanup_issue");
  const primaryJob = primaryCandidate?.candidate_job_id ?? primaryCandidate?.job_id ?? groupItem.job_ids[0] ?? null;
  const targets = groupProbeTargets(groupItem);
  const badge = groupItem.items.some((item) => item.review?.stale) ? (
    <Badge tone="warn">证据变化 · 待重查</Badge>
  ) : groupItem.reviewed ? (
    <Badge tone="success">已核查</Badge>
  ) : groupItem.active ? (
    <Badge tone="info">处理中</Badge>
  ) : groupItem.needs_review ? (
    <Badge tone="warn">待核查</Badge>
  ) : (
    <Badge tone="neutral">{groupItem.primary_kind === "historical_unknown" ? "历史记录" : "已查看待确认"}</Badge>
  );
  const progress = `${groupItem.review_progress} 已核查`;
  if (mobile) {
    return (
      <article className="min-w-0 rounded-control border border-line p-3">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <p className="break-words text-sm font-medium text-fg">{groupItem.rel_path}</p>
            <p className="mt-1 text-xs text-fg-muted">{groupItem.primary_reason_label}</p>
          </div>
          {badge}
        </div>
        <div className="mt-2 flex flex-wrap items-center gap-1">
          <Badge tone={KIND_TONE[groupItem.primary_kind] ?? "neutral"}>{groupItem.primary_kind === "failed_candidate" ? "失败候选" : groupItem.primary_kind === "cleanup_issue" ? "清理异常" : groupItem.primary_kind === "verified_unpublished" ? "未发布候选" : "历史证据未知"}</Badge>
          <Badge tone="neutral">候选 {groupItem.candidate_count}/{groupItem.candidate_total}</Badge>
          <Badge tone="neutral">任务 {groupItem.job_count}</Badge>
        </div>
        <p className="mt-2 text-xs text-fg-muted">
          {groupItem.current.exists ? "当前索引有 current" : "没有 current"} · 核查进度 {groupItem.review_progress} · {safeTime(groupItem.latest_at)}
        </p>
        <p className="mt-1 text-xs text-fg-muted">{groupItem.next_step}</p>
        <GroupProbeTargets
          groupItem={groupItem}
          targets={targets}
          probeByKey={probeByKey}
          selectedKeys={selectedKeys}
          onToggleTarget={onToggleTarget}
          onOpenDetail={onOpenDetail}
        />
        <div className="mt-3 flex flex-wrap gap-2">
          <Button size="sm" variant="primary" className="flex-1" onClick={() => onOpenDetail(groupItem.items[0]?.kind === "historical_unknown" ? groupItem.items[0] : (groupItem.items.find((item) => item.kind === groupItem.primary_kind) ?? groupItem.items[0]))}>
            核查方案
          </Button>
          <Button size="sm" variant="ghost" onClick={() => onOpenFile(groupItem.file_id)}>
            文件
          </Button>
          {primaryJob ? <Button size="sm" variant="ghost" onClick={() => onOpenJob(primaryJob)}>任务 #{primaryJob}</Button> : null}
        </div>
        {groupItem.items.length > 1 || targets.length > 0 ? (
          <button type="button" className="mt-2 text-xs text-primary underline-offset-2 hover:underline" onClick={onToggle} aria-expanded={expanded}>
            {expanded ? "收起异常记录" : `展开 ${groupItem.items.length} 条异常记录`}
          </button>
        ) : null}
        {expanded ? (
          <ul className="mt-2 space-y-2 border-t border-line pt-2 text-xs">
            {groupItem.items.map((item) => (
              <li key={item.id} className="min-w-0">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <p className="break-words">{item.kind_label} · {shortId(item.candidate_version_uuid)}</p>
                    <p className="text-fg-muted">{item.reason_label}</p>
                    <p className="text-fg-muted">manifest {item.manifest_evidence_label} · 清理 {item.cleanup_state || "—"}</p>
                    {item.latest_check?.error_message ? <p className="break-words text-danger">{item.latest_check.error_message}</p> : null}
                  </div>
                  <Button size="sm" variant="secondary" onClick={() => onOpenDetail(item)}>查看</Button>
                </div>
              </li>
            ))}
          </ul>
        ) : null}
      </article>
    );
  }
  return (
    <>
      <tr className="border-b border-line/60 align-top">
        <td className="w-[24%] px-2 py-3">
          <p className="break-words font-medium text-fg">{groupItem.rel_path}</p>
          <p className="mt-1 text-xs text-fg-muted">{groupItem.media_kind} · {fmtBytes(groupItem.size)} · {groupItem.current.exists ? `current ${shortId(groupItem.current.version_uuid)}` : "无 current"}</p>
        </td>
        <td className="w-[23%] px-2 py-3 text-xs">
          <div className="flex flex-wrap items-center gap-1">
            {badge}
            <Badge tone={KIND_TONE[groupItem.primary_kind] ?? "neutral"}>{groupItem.primary_kind === "historical_unknown" ? "历史证据未知" : groupItem.primary_kind === "cleanup_issue" ? "清理异常" : groupItem.primary_kind === "failed_candidate" ? "失败候选" : "未发布候选"}</Badge>
          </div>
          <p className="mt-1 max-w-[250px] break-words text-fg-muted">{groupItem.primary_reason_label}</p>
          <p className="mt-1 text-fg-muted">核查进度 {progress}</p>
        </td>
        <td className="w-[11%] px-2 py-3 text-xs text-fg-muted">
          <p>候选 {groupItem.candidate_count}/{groupItem.candidate_total}{groupItem.candidate_count !== groupItem.candidate_total ? "（匹配/全部）" : ""}</p>
          <GroupProbeTargets
            groupItem={groupItem}
            targets={targets}
            probeByKey={probeByKey}
            selectedKeys={selectedKeys}
            onToggleTarget={onToggleTarget}
            onOpenDetail={onOpenDetail}
          />
          {groupItem.items.length !== 1 || targets.length > 0 ? (
            <button type="button" className="mt-1 text-primary hover:underline" onClick={onToggle} aria-expanded={expanded}>
              {expanded ? "收起" : `展开 ${groupItem.items.length} 条记录`}
            </button>
          ) : null}
        </td>
        <td className="w-[11%] px-2 py-3 text-xs text-fg-muted">
          <p>{groupItem.job_count} 个任务</p>
          <p className="truncate">{groupItem.job_ids.slice(0, 3).map((id) => `#${id}`).join(" · ") || "—"}</p>
        </td>
        <td className="w-[20%] px-2 py-3 text-xs text-fg-muted">
          <p>{safeTime(groupItem.latest_at)}</p>
          <p className="mt-1 break-words">{groupItem.next_step}</p>
        </td>
        <td className="w-[11%] px-2 py-3 text-right">
          <div className="flex flex-wrap justify-end gap-1">
            <Button size="sm" variant="secondary" onClick={() => openGroupDetail(groupItem, onOpenDetail)}>核查方案</Button>
            <Button size="sm" variant="ghost" onClick={() => onOpenFile(groupItem.file_id)}>文件</Button>
            {primaryJob ? <Button size="sm" variant="ghost" onClick={() => onOpenJob(primaryJob)}>任务</Button> : null}
          </div>
        </td>
      </tr>
      {expanded ? (
        <tr className="border-b border-line/60 bg-surface-2/30">
          <td colSpan={6} className="px-3 py-2">
            <ul className="space-y-2 text-xs">
              {groupItem.items.map((item) => (
                <li key={item.id} className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-1"><StatusBadges item={item} /><span className="font-mono">{shortId(item.candidate_version_uuid)}</span></div>
                    <p className="mt-1 break-words text-fg-muted">{item.reason_label} · 任务 <JobLink jobId={item.candidate_job_id ?? item.job_id} onOpenJob={onOpenJob} /> · manifest {item.manifest_evidence_label} · 清理 {item.cleanup_state || "—"}</p>
                    {item.latest_check?.error_message ? <p className="mt-0.5 break-words text-danger">{item.latest_check.error_message}</p> : null}
                  </div>
                  <Button size="sm" variant="secondary" onClick={() => onOpenDetail(item)}>查看该版本</Button>
                </li>
              ))}
            </ul>
          </td>
        </tr>
      ) : null}
    </>
  );
}

function openGroupDetail(groupItem: FileGroup, onOpenDetail: (item: Pick<VersionItem, "file_id" | "kind" | "candidate_version_uuid">) => void) {
  const target =
    groupItem.items.find((item) => item.kind === groupItem.primary_kind && item.kind !== "historical_unknown") ??
    groupItem.items.find((item) => item.kind === "cleanup_issue") ??
    groupItem.items[0];
  if (target) onOpenDetail(target);
}
