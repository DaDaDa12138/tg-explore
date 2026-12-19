import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router";
import { AlertTriangle, Download, ExternalLink, RefreshCw, X } from "lucide-react";
import { api, errorMessage } from "../api";
import { useUrlState, useClearUrlState } from "../lib/use-url-state";
import { fmtBytes, fmtDate, fmtNumber } from "../lib/format";
import { Badge, type Tone } from "./ui/badge";
import { Button } from "./ui/button";
import { Card, CardBody, CardHeader } from "./ui/card";
import { Dialog } from "./ui/dialog";
import { EmptyState, ErrorState, SkeletonList } from "./ui/feedback";
import { Input, Select } from "./ui/input";

type ExceptionKind =
  | "all"
  | "verified_unpublished"
  | "failed_candidate"
  | "cleanup_issue"
  | "historical_unknown";
type ExceptionScope = "open" | "active" | "history" | "all";
type ExceptionSort = "recent" | "name" | "job" | "size";

type ExceptionItem = {
  id: string;
  kind: Exclude<ExceptionKind, "all">;
  kind_label: string;
  reason_code: string;
  reason_label: string;
  active: boolean;
  bucket: "active" | "history";
  library_id: number;
  file_id: number;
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
  manifest_generation: number;
  manifest_message_id: number | null;
  cleanup_state: string;
  source_deleted_at: string | null;
  candidate_size: number;
  candidate_provenance: string;
  candidate_part_count: number;
  cleanup_reason: string;
  created_at: string | null;
  updated_at: string | null;
  next_step: string;
};

type ExceptionSummary = {
  generated_at: string;
  library_id: number;
  total: number;
  open: number;
  active: number;
  history: number;
  by_kind: Record<string, number>;
};

type ExceptionListResponse = {
  generated_at: string;
  summary: ExceptionSummary;
  pagination: { limit: number; offset: number; total: number; has_more: boolean };
  items: ExceptionItem[];
};

type ManifestLedger = {
  job_id: number;
  generation: number;
  state: string;
  uuid: string | null;
  message_id: number | null;
  document_id: number | null;
  document_size: number;
  sha256: string | null;
  size: number;
  created_at: string | null;
};

type ExceptionDetailResponse = {
  generated_at: string;
  library_id: number;
  library_name: string | null;
  file: {
    id: number;
    rel_path: string;
    name: string;
    media_kind: string;
    size: number;
    status: string;
    version_uuid: string | null;
    hash_provenance: string;
    part_count: number;
    verified_at: string | null;
    uploaded_at: string | null;
    error: string;
  };
  current: {
    exists: boolean;
    version_uuid: string | null;
    state: string | null;
    size: number;
    sha256: string | null;
    hash_provenance: string;
    part_count: number;
    published_at: string | null;
    job_id: number | null;
    job_status: string | null;
  };
  candidate: {
    version_uuid: string;
    state: string;
    size: number;
    sha256: string | null;
    hash_provenance: string;
    part_count: number;
    job_id: number | null;
    job_status: string | null;
    created_at: string | null;
    published_at: string | null;
  } | null;
  job: {
    id: number;
    kind: string;
    status: string;
    total: number;
    done: number;
    failed: number;
    manifest_state: string;
    manifest_generation: number;
    manifest_message_id: number | null;
    manifest_size: number;
    created_at: string | null;
    finished_at: string | null;
  } | null;
  manifest: {
    state: string;
    generation: number;
    message_id: number | null;
    ledger: ManifestLedger[];
    events: Array<{
      job_id: number;
      generation: number;
      state: string;
      message_id: number | null;
      error: string;
      created_at: string | null;
    }>;
  };
  checks: Array<{
    id: number;
    mode: string;
    result: string;
    version_uuid: string | null;
    job_id: number | null;
    error_message: string;
    created_at: string | null;
    finished_at: string | null;
  }>;
  cleanup: {
    state: string;
    reason: string;
    checked_at: string | null;
    source_deleted_at: string | null;
    receipts: Array<{
      id: number;
      state: string;
      reason: string;
      version_uuid: string | null;
      job_id: number | null;
      manifest_generation: number;
      created_at: string | null;
    }>;
  };
  quarantine: Array<{
    attempt_id: string;
    state: string;
    outcome: string;
    detail: string;
    quarantine_locator: string;
    source_locator: string;
    version_uuid: string | null;
    job_id: number | null;
    check_id: number | null;
    manifest_generation: number;
    source_size: number;
    created_at: string | null;
    updated_at: string | null;
  }>;
  history: {
    source_deleted_at: string | null;
    cleanup_state: string;
    cleanup_reason: string;
    cleanup_receipt_present: boolean;
    hash_provenance: string;
    version_count: number;
  };
  plan: {
    reason_code: string;
    reason_label: string;
    explanation: string;
    forbidden_actions: string[];
    next_step: string;
  };
};

const KIND_OPTIONS: Array<{ value: ExceptionKind; label: string }> = [
  { value: "all", label: "全部异常" },
  { value: "verified_unpublished", label: "未发布 verified" },
  { value: "failed_candidate", label: "失败候选" },
  { value: "cleanup_issue", label: "清理异常 / 源保留" },
  { value: "historical_unknown", label: "历史证据未知" },
];

const SCOPE_OPTIONS: Array<{ value: ExceptionScope; label: string }> = [
  { value: "open", label: "待核查（不含历史）" },
  { value: "active", label: "活跃" },
  { value: "history", label: "历史 / 已结束" },
  { value: "all", label: "全部" },
];

const SORT_OPTIONS: Array<{ value: ExceptionSort; label: string }> = [
  { value: "recent", label: "最近更新" },
  { value: "name", label: "路径名称" },
  { value: "job", label: "关联任务" },
  { value: "size", label: "候选大小" },
];

const KIND_TONE: Record<string, Tone> = {
  verified_unpublished: "warn",
  failed_candidate: "danger",
  cleanup_issue: "danger",
  historical_unknown: "neutral",
};

function shortId(value: string | null | undefined): string {
  if (!value) return "—";
  return value.length > 12 ? `${value.slice(0, 8)}…${value.slice(-4)}` : value;
}

function safeTime(value: string | null | undefined): string {
  return value ? fmtDate(value) : "—";
}

function JobLink({ jobId, onOpenJob }: { jobId: number | null; onOpenJob: (jobId: number) => void }) {
  if (!jobId) return <span className="text-fg-subtle">—</span>;
  return (
    <button
      type="button"
      className="text-primary underline-offset-2 hover:underline"
      onClick={() => onOpenJob(jobId)}
    >
      #{jobId}
    </button>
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
  const [kind, setKind] = useUrlState("xkind");
  const [scope, setScope] = useUrlState("xscope");
  const [q, setQ] = useUrlState("xq");
  const [jobParam, setJobParam] = useUrlState("xjob");
  const [sort, setSort] = useUrlState("xsort");
  const [fileParam] = useUrlState("xfile");
  const [versionParam] = useUrlState("xver");
  const [, setSearchParams] = useSearchParams();
  const clearFilters = useClearUrlState(["xkind", "xscope", "xq", "xjob", "xsort"]);
  const [queryInput, setQueryInput] = useState(q);
  const [jobInput, setJobInput] = useState(jobParam);
  const [offset, setOffset] = useState(0);
  const [filtersOpen, setFiltersOpen] = useState(false);
  const limit = 30;

  const effectiveKind = (kind || "all") as ExceptionKind;
  const effectiveScope = (scope || "open") as ExceptionScope;
  const effectiveSort = (sort || "recent") as ExceptionSort;
  const jobId = /^\d+$/.test(jobParam) ? Number(jobParam) : null;
  const fileId = /^\d+$/.test(fileParam) ? Number(fileParam) : null;

  useEffect(() => {
    setQueryInput(q);
  }, [q]);
  useEffect(() => {
    setJobInput(jobParam);
  }, [jobParam]);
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
  }, [libraryId, kind, scope, q, jobParam, sort]);

  const list = useQuery({
    queryKey: ["library-exceptions", libraryId, effectiveKind, effectiveScope, q, jobParam, effectiveSort, offset],
    queryFn: ({ signal }) =>
      api<ExceptionListResponse>(`/api/library/libraries/${libraryId}/exceptions`, {
        query: {
          kind: effectiveKind,
          scope: effectiveScope,
          q: q || undefined,
          job_id: jobId ?? undefined,
          sort: effectiveSort,
          limit,
          offset,
        },
        signal,
      }),
    enabled: Boolean(libraryId),
    refetchInterval: 15000,
  });

  const detail = useQuery({
    queryKey: ["library-exception-detail", libraryId, fileId, versionParam],
    queryFn: ({ signal }) =>
      api<ExceptionDetailResponse>(
        `/api/library/libraries/${libraryId}/exceptions/${fileId}`,
        { query: { version_uuid: versionParam || undefined }, signal }
      ),
    enabled: Boolean(libraryId && fileId),
    retry: false,
  });

  if (!libraryId) return null;

  const items = list.data?.items ?? [];
  const summary = list.data?.summary;
  const total = list.data?.pagination.total ?? 0;
  const page = Math.floor(offset / limit) + 1;
  const pages = Math.max(1, Math.ceil(total / limit));

  function refresh() {
    void client.invalidateQueries({ queryKey: ["library-exceptions", libraryId] });
    void client.invalidateQueries({ queryKey: ["library-exception-detail", libraryId] });
  }

  function clearAll() {
    clearFilters();
    setOffset(0);
  }

  function exportView(format: "csv" | "json") {
    if (!libraryId) return;
    const params = new URLSearchParams({
      kind: effectiveKind,
      scope: effectiveScope,
      sort: effectiveSort,
      format,
    });
    if (q) params.set("q", q);
    if (jobId) params.set("job_id", String(jobId));
    const anchor = document.createElement("a");
    anchor.href = `/api/library/libraries/${libraryId}/exceptions/export?${params.toString()}`;
    anchor.download = `library-${libraryId}-exceptions.${format}`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  }

  function openDetail(item: ExceptionItem) {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.set("xfile", String(item.file_id));
        if (item.candidate_version_uuid) next.set("xver", item.candidate_version_uuid);
        else next.delete("xver");
        return next;
      },
      { replace: true }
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
      { replace: true }
    );
  }

  function setKindFilter(next: ExceptionKind) {
    setKind(next === "all" ? "" : next);
    setOffset(0);
  }

  const activeFilterCount = [kind, scope, q, jobParam, sort].filter(Boolean).length;

  return (
    <>
      <Card>
        <CardHeader
          title="归档异常"
          description="只读核查未发布候选、失败候选、源保留与清理异常。异常行按版本/任务独立列出；这里不会创建候选、重传或删除源文件。"
          icon={AlertTriangle}
          actions={
            <div className="flex flex-wrap items-center gap-2">
              <Button size="sm" variant="ghost" onClick={refresh} disabled={list.isFetching}>
                <RefreshCw className={`h-4 w-4 ${list.isFetching ? "animate-spin" : ""}`} />
                刷新核查
              </Button>
              <Button size="sm" variant="secondary" onClick={() => exportView("csv")}>
                <Download className="h-4 w-4" />
                导出 CSV
              </Button>
              <Button size="sm" variant="secondary" onClick={() => exportView("json")}>
                导出 JSON
              </Button>
            </div>
          }
        />
        <CardBody className="space-y-4">
          {summary ? (
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
              <SummaryTile
                label="待核查"
                value={summary.open}
                tone="warn"
                onClick={() => {
                  setScope("open");
                  setKind("");
                }}
              />
              <SummaryTile
                label="活跃"
                value={summary.active}
                tone="info"
                onClick={() => setScope("active")}
              />
              <SummaryTile
                label="历史 / 已结束"
                value={summary.history}
                tone="neutral"
                onClick={() => setScope("history")}
              />
              <SummaryTile
                label="未发布 verified"
                value={summary.by_kind.verified_unpublished ?? 0}
                tone="warn"
                onClick={() => {
                  setScope("open");
                  setKindFilter("verified_unpublished");
                }}
              />
              <SummaryTile
                label="失败候选"
                value={summary.by_kind.failed_candidate ?? 0}
                tone="danger"
                onClick={() => {
                  setScope("open");
                  setKindFilter("failed_candidate");
                }}
              />
              <SummaryTile
                label="清理 / 历史未知"
                value={(summary.by_kind.cleanup_issue ?? 0) + (summary.by_kind.historical_unknown ?? 0)}
                tone="neutral"
                onClick={() => {
                  setScope("all");
                  setKindFilter("cleanup_issue");
                }}
              />
            </div>
          ) : null}
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-fg-muted">
            <span>
              库范围 #{libraryId} · 统计时间 {summary ? safeTime(summary.generated_at) : "—"} · 当前筛选{" "}
              {fmtNumber(total)} 条
            </span>
            <span>同文件多候选按版本 / 任务独立</span>
          </div>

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
            className={`${filtersOpen ? "grid" : "hidden"} grid-cols-1 gap-2 sm:grid sm:grid-cols-2 lg:grid-cols-5`}
          >
            <label className="space-y-1 text-xs text-fg-muted">
              类型
              <Select
                value={effectiveKind}
                onChange={(event) => setKindFilter(event.target.value as ExceptionKind)}
              >
                {KIND_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </Select>
            </label>
            <label className="space-y-1 text-xs text-fg-muted">
              范围
              <Select
                value={effectiveScope}
                onChange={(event) => setScope(event.target.value)}
              >
                {SCOPE_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </Select>
            </label>
            <label className="space-y-1 text-xs text-fg-muted">
              关联任务 ID
              <Input
                inputMode="numeric"
                placeholder="例如 1506"
                value={jobInput}
                onChange={(event) => setJobInput(event.target.value.replace(/[^\d]/g, ""))}
              />
            </label>
            <label className="space-y-1 text-xs text-fg-muted">
              排序
              <Select
                value={effectiveSort}
                onChange={(event) => setSort(event.target.value)}
              >
                {SORT_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </Select>
            </label>
            <div className="flex items-end">
              <Button variant="ghost" size="sm" className="w-full" onClick={clearAll}>
                <X className="h-4 w-4" />
                清除筛选
              </Button>
            </div>
          </div>

          {list.isLoading ? (
            <SkeletonList rows={4} />
          ) : list.error ? (
            <ErrorState message={errorMessage(list.error)} onRetry={() => void list.refetch()} />
          ) : items.length === 0 ? (
            <EmptyState
              icon={AlertTriangle}
              title="当前筛选没有归档异常"
              description="可以放宽类型/范围，或清除筛选后重新核查。历史证据未知只会在“全部/历史”范围显示。"
              action={
                <Button variant="secondary" onClick={clearAll}>
                  清除筛选
                </Button>
              }
            />
          ) : (
            <>
              <div className="hidden overflow-x-auto md:block">
                <table className="w-full min-w-[920px] text-left text-sm">
                  <thead className="border-b border-line text-xs text-fg-muted">
                    <tr>
                      <th className="px-2 py-2 font-medium">文件 / 原因</th>
                      <th className="px-2 py-2 font-medium">候选 / 任务</th>
                      <th className="px-2 py-2 font-medium">current</th>
                      <th className="px-2 py-2 font-medium">manifest / cleanup</th>
                      <th className="px-2 py-2 font-medium">下一步</th>
                      <th className="px-2 py-2 font-medium" />
                    </tr>
                  </thead>
                  <tbody>
                    {items.map((item) => (
                      <tr key={item.id} className="border-b border-line/60 align-top">
                        <td className="max-w-[260px] px-2 py-3">
                          <p className="truncate font-medium text-fg" title={item.rel_path}>
                            {item.rel_path}
                          </p>
                          <div className="mt-1 flex flex-wrap items-center gap-1">
                            <Badge tone={KIND_TONE[item.kind] ?? "neutral"}>{item.kind_label}</Badge>
                            <Badge tone={item.active ? "info" : "neutral"}>
                              {item.active ? "活跃" : "历史"}
                            </Badge>
                          </div>
                          <p className="mt-1 text-xs text-fg-muted">{item.reason_label}</p>
                          {item.cleanup_reason ? (
                            <p className="mt-1 line-clamp-2 text-xs text-fg-subtle">{item.cleanup_reason}</p>
                          ) : null}
                        </td>
                        <td className="px-2 py-3 text-xs text-fg-muted">
                          <p className="font-mono text-fg">{shortId(item.candidate_version_uuid)}</p>
                          <p>{item.candidate_state ?? "—"} · {fmtBytes(item.candidate_size)}</p>
                          <p>任务 <JobLink jobId={item.job_id} onOpenJob={onOpenJob} /></p>
                          <p>{item.candidate_provenance}</p>
                        </td>
                        <td className="px-2 py-3 text-xs text-fg-muted">
                          <p>{item.current_exists ? "存在" : "不存在"}</p>
                          <p className="font-mono">{shortId(item.current_version_uuid)}</p>
                          <p>{item.source_deleted_at ? "源已标记删除" : "源记录保留"}</p>
                        </td>
                        <td className="px-2 py-3 text-xs text-fg-muted">
                          <p>manifest: {item.manifest_state} · g{item.manifest_generation}</p>
                          <p>cleanup: {item.cleanup_state}</p>
                          <p>{safeTime(item.updated_at)}</p>
                        </td>
                        <td className="max-w-[220px] px-2 py-3 text-xs text-fg-muted">{item.next_step}</td>
                        <td className="px-2 py-3 text-right">
                          <Button size="sm" variant="secondary" onClick={() => openDetail(item)}>
                            查看核查方案
                          </Button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              <div className="space-y-3 md:hidden">
                {items.map((item) => (
                  <article key={item.id} className="rounded-control border border-line p-3">
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <p className="truncate font-medium text-fg">{item.rel_path}</p>
                        <p className="mt-1 text-xs text-fg-muted">{item.reason_label}</p>
                      </div>
                      <Badge tone={KIND_TONE[item.kind] ?? "neutral"}>{item.kind_label}</Badge>
                    </div>
                    <dl className="mt-3 grid grid-cols-2 gap-x-3 gap-y-1 text-xs">
                      <dt className="text-fg-muted">候选</dt>
                      <dd className="text-right font-mono">{shortId(item.candidate_version_uuid)}</dd>
                      <dt className="text-fg-muted">任务</dt>
                      <dd className="text-right"><JobLink jobId={item.job_id} onOpenJob={onOpenJob} /></dd>
                      <dt className="text-fg-muted">current</dt>
                      <dd className="text-right">{item.current_exists ? "存在" : "不存在"}</dd>
                      <dt className="text-fg-muted">manifest</dt>
                      <dd className="text-right">{item.manifest_state} · g{item.manifest_generation}</dd>
                      <dt className="text-fg-muted">cleanup</dt>
                      <dd className="text-right">{item.cleanup_state}</dd>
                    </dl>
                    <p className="mt-2 text-xs text-fg-muted">{item.next_step}</p>
                    <div className="mt-3 flex flex-wrap gap-2">
                      <Button size="sm" variant="secondary" className="flex-1" onClick={() => openDetail(item)}>
                        查看核查方案
                      </Button>
                      <Button size="sm" variant="ghost" onClick={() => onOpenFile(item.file_id)}>
                        文件详情
                      </Button>
                    </div>
                  </article>
                ))}
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line pt-3 text-xs text-fg-muted">
                <span>
                  第 {page} / {pages} 页 · 共 {fmtNumber(total)} 条
                </span>
                <div className="flex items-center gap-2">
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={offset === 0}
                    onClick={() => setOffset(Math.max(0, offset - limit))}
                  >
                    上一页
                  </Button>
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={offset + limit >= total}
                    onClick={() => setOffset(offset + limit)}
                  >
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
        title="归档异常核查方案"
        description="只读预演：以下动作仅展示证据与下一步，不会自动创建候选、重传、发送 Telegram 或删除源文件。"
        footer={
          <>
            {fileId ? (
              <Button size="sm" variant="secondary" onClick={() => onOpenFile(fileId)}>
                打开文件详情
              </Button>
            ) : null}
            {detail.data?.candidate?.job_id || detail.data?.current?.job_id ? (
              <Button
                size="sm"
                variant="secondary"
                onClick={() => {
                  const target = detail.data?.candidate?.job_id ?? detail.data?.current?.job_id;
                  if (target) onOpenJob(target);
                }}
              >
                打开所属任务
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
          <SkeletonList rows={4} />
        ) : detail.error ? (
          <ErrorState message={errorMessage(detail.error)} onRetry={() => void detail.refetch()} />
        ) : detail.data ? (
          <div className="space-y-4 text-sm">
            <div className="rounded-control border border-warn/30 bg-warn/5 p-3">
              <div className="flex flex-wrap items-center gap-2">
                <Badge tone="warn">{detail.data.plan.reason_label}</Badge>
                <code className="text-xs text-fg-muted">{detail.data.plan.reason_code}</code>
              </div>
              <p className="mt-2 text-fg">{detail.data.plan.explanation}</p>
              <p className="mt-1 text-xs text-fg-muted">下一步：{detail.data.plan.next_step}</p>
              <ul className="mt-2 list-disc space-y-0.5 pl-5 text-xs text-fg-muted">
                {detail.data.plan.forbidden_actions.map((action) => (
                  <li key={action}>{action}</li>
                ))}
              </ul>
            </div>

            <section>
              <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-fg-muted">文件</h3>
              <p className="break-all font-medium text-fg">{detail.data.file.rel_path}</p>
              <dl className="mt-2 grid grid-cols-1 gap-x-4 gap-y-1 text-xs sm:grid-cols-2">
                <KeyValue label="文件 ID" value={String(detail.data.file.id)} />
                <KeyValue label="媒体类型 / 大小" value={`${detail.data.file.media_kind || "—"} · ${fmtBytes(detail.data.file.size)}`} />
                <KeyValue label="状态 / 分片" value={`${detail.data.file.status} · ${detail.data.file.part_count} 片`} />
                <KeyValue label="provenance" value={detail.data.file.hash_provenance} />
                <KeyValue label="校验时间" value={safeTime(detail.data.file.verified_at)} />
                <KeyValue label="上传时间" value={safeTime(detail.data.file.uploaded_at)} />
              </dl>
            </section>

            <section className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div className="rounded-control border border-line p-3">
                <h3 className="mb-2 text-xs font-semibold text-fg-muted">current 版本</h3>
                <KeyValue label="存在" value={detail.data.current.exists ? "是" : "否"} />
                <KeyValue label="版本" value={shortId(detail.data.current.version_uuid)} mono />
                <KeyValue label="状态" value={detail.data.current.state ?? "—"} />
                <KeyValue label="大小 / 分片" value={`${fmtBytes(detail.data.current.size)} · ${detail.data.current.part_count}`} />
                <KeyValue label="provenance" value={detail.data.current.hash_provenance} />
                <KeyValue label="任务" value={detail.data.current.job_id ? `#${detail.data.current.job_id}` : "—"} />
              </div>
              <div className="rounded-control border border-line p-3">
                <h3 className="mb-2 text-xs font-semibold text-fg-muted">候选版本</h3>
                {detail.data.candidate ? (
                  <>
                    <KeyValue label="版本" value={shortId(detail.data.candidate.version_uuid)} mono />
                    <KeyValue label="状态" value={detail.data.candidate.state} />
                    <KeyValue label="大小 / 分片" value={`${fmtBytes(detail.data.candidate.size)} · ${detail.data.candidate.part_count}`} />
                    <KeyValue label="provenance" value={detail.data.candidate.hash_provenance} />
                    <KeyValue label="任务" value={detail.data.candidate.job_id ? `#${detail.data.candidate.job_id}` : "—"} />
                    <KeyValue label="创建时间" value={safeTime(detail.data.candidate.created_at)} />
                  </>
                ) : (
                  <p className="text-xs text-fg-muted">该行是清理 / 历史异常，没有候选版本。</p>
                )}
              </div>
            </section>

            <section className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div className="rounded-control border border-line p-3">
                <h3 className="mb-2 text-xs font-semibold text-fg-muted">所属任务</h3>
                {detail.data.job ? (
                  <>
                    <KeyValue label="任务" value={`#${detail.data.job.id} · ${detail.data.job.kind} · ${detail.data.job.status}`} />
                    <KeyValue label="完成 / 总数" value={`${detail.data.job.done} / ${detail.data.job.total}（失败 ${detail.data.job.failed}）`} />
                    <KeyValue label="manifest" value={`${detail.data.job.manifest_state} · g${detail.data.job.manifest_generation}`} />
                    <KeyValue label="消息 / 文档" value={`${detail.data.job.manifest_message_id ?? "—"} / ${fmtBytes(detail.data.job.manifest_size)}`} />
                    <KeyValue label="结束时间" value={safeTime(detail.data.job.finished_at)} />
                  </>
                ) : (
                  <p className="text-xs text-fg-muted">没有关联任务（可能已被清理或属于历史行）。</p>
                )}
              </div>
              <div className="rounded-control border border-line p-3">
                <h3 className="mb-2 text-xs font-semibold text-fg-muted">清理 / 源</h3>
                <KeyValue label="状态" value={detail.data.cleanup.state} />
                <KeyValue label="源标记删除" value={safeTime(detail.data.cleanup.source_deleted_at)} />
                <KeyValue label="检查时间" value={safeTime(detail.data.cleanup.checked_at)} />
                {detail.data.cleanup.reason ? (
                  <p className="mt-1 break-words text-xs text-fg-muted">{detail.data.cleanup.reason}</p>
                ) : null}
              </div>
            </section>

            <section>
              <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-fg-muted">Manifest 账本与发送证据</h3>
              <div className="overflow-x-auto rounded-control border border-line">
                <table className="w-full min-w-[620px] text-left text-xs">
                  <thead className="border-b border-line bg-surface-2 text-fg-muted">
                    <tr>
                      <th className="px-2 py-1.5">任务 / 代</th>
                      <th className="px-2 py-1.5">状态</th>
                      <th className="px-2 py-1.5">消息 / 文档</th>
                      <th className="px-2 py-1.5">大小</th>
                      <th className="px-2 py-1.5">时间</th>
                    </tr>
                  </thead>
                  <tbody>
                    {detail.data.manifest.ledger.length === 0 ? (
                      <tr><td className="px-2 py-2 text-fg-muted" colSpan={5}>没有 manifest 账本记录。</td></tr>
                    ) : detail.data.manifest.ledger.map((row) => (
                      <tr key={`${row.job_id}-${row.generation}`} className="border-b border-line/60">
                        <td className="px-2 py-1.5">#{row.job_id} · g{row.generation}</td>
                        <td className="px-2 py-1.5">{row.state}</td>
                        <td className="px-2 py-1.5">{row.message_id ?? "—"} / {row.document_id ?? "—"}</td>
                        <td className="px-2 py-1.5">{fmtBytes(row.size)}</td>
                        <td className="px-2 py-1.5">{safeTime(row.created_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {detail.data.manifest.events.length ? (
                <p className="mt-1 text-xs text-fg-muted">
                  事件：{detail.data.manifest.events.slice(0, 4).map((event) => `${event.state}@g${event.generation}`).join(" → ")}
                </p>
              ) : null}
            </section>

            <section className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div className="rounded-control border border-line p-3">
                <h3 className="mb-2 text-xs font-semibold text-fg-muted">校验 / 最新否定证据</h3>
                {detail.data.checks.length === 0 ? (
                  <p className="text-xs text-fg-muted">没有 check 记录。</p>
                ) : (
                  <ul className="space-y-2 text-xs">
                    {detail.data.checks.slice(0, 5).map((check) => (
                      <li key={check.id} className="border-b border-line/60 pb-1 last:border-0">
                        <span className="font-medium text-fg">{check.mode} · {check.result}</span>
                        <span className="text-fg-muted"> · {shortId(check.version_uuid)} · 任务 {check.job_id ?? "—"}</span>
                        {check.error_message ? <p className="text-danger">{check.error_message}</p> : null}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
              <div className="rounded-control border border-line p-3">
                <h3 className="mb-2 text-xs font-semibold text-fg-muted">隔离 / 清理回执</h3>
                {detail.data.quarantine.length === 0 ? (
                  <p className="text-xs text-fg-muted">没有持久化隔离 intent。</p>
                ) : (
                  <ul className="space-y-2 text-xs">
                    {detail.data.quarantine.map((intent) => (
                      <li key={intent.attempt_id} className="border-b border-line/60 pb-1 last:border-0">
                        <span className="font-medium text-fg">{intent.state} · {intent.outcome}</span>
                        <p className="font-mono text-fg-muted">attempt {shortId(intent.attempt_id)}</p>
                        {intent.quarantine_locator ? (
                          <p className="break-all text-fg-muted">隔离定位：{intent.quarantine_locator}</p>
                        ) : null}
                        {intent.source_locator ? (
                          <p className="break-all text-fg-muted">原位置：{intent.source_locator}</p>
                        ) : null}
                        {intent.detail ? <p className="break-words text-fg-muted">{intent.detail}</p> : null}
                      </li>
                    ))}
                  </ul>
                )}
                {detail.data.cleanup.receipts.length ? (
                  <p className="mt-2 text-xs text-fg-muted">
                    最近回执：{detail.data.cleanup.receipts.slice(0, 3).map((receipt) => `${receipt.state} (${shortId(receipt.version_uuid)})`).join("、")}
                  </p>
                ) : null}
              </div>
            </section>

            <section className="rounded-control border border-line p-3 text-xs text-fg-muted">
              <h3 className="mb-1 text-xs font-semibold text-fg-muted">历史证据</h3>
              <p>版本数 {detail.data.history.version_count} · 源标记删除 {safeTime(detail.data.history.source_deleted_at)} · cleanup receipt {detail.data.history.cleanup_receipt_present ? "有" : "无"}</p>
              <p>hash provenance：{detail.data.history.hash_provenance}</p>
            </section>

            <p className="flex items-center gap-1 text-xs text-fg-subtle">
              <ExternalLink className="h-3.5 w-3.5" />
              只读核查；导出会按当前筛选生成脱敏 CSV / JSON。
            </p>
          </div>
        ) : null}
      </Dialog>
    </>
  );
}

function SummaryTile({
  label,
  value,
  tone,
  onClick,
}: {
  label: string;
  value: number;
  tone: Tone;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="rounded-control border border-line bg-surface-2/60 p-2 text-left transition hover:border-primary/50 focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-primary/70"
    >
      <span className="flex items-center gap-1.5 text-[11px] text-fg-muted">
        <span className={`h-1.5 w-1.5 rounded-full ${tone === "danger" ? "bg-danger" : tone === "warn" ? "bg-warn" : tone === "info" ? "bg-info" : "bg-fg-subtle"}`} />
        {label}
      </span>
      <span className="mt-1 block text-lg font-semibold text-fg">{fmtNumber(value)}</span>
    </button>
  );
}

function KeyValue({ label, value, mono = false }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="flex items-baseline justify-between gap-3 py-0.5 text-xs">
      <span className="shrink-0 text-fg-muted">{label}</span>
      <span className={`min-w-0 break-words text-right text-fg ${mono ? "font-mono" : ""}`}>{value}</span>
    </div>
  );
}
