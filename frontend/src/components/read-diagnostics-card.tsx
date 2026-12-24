import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Activity, Copy, RefreshCw } from "lucide-react";
import { api, errorMessage } from "../api";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";
import { Card, CardBody, CardHeader } from "./ui/card";
import { EmptyState, ErrorState, SkeletonList } from "./ui/feedback";
import { fmtAgo, fmtBytes, fmtDuration, fmtNumber, fmtShortDate } from "../lib/format";
import { toast } from "./ui/toast";

interface Percentile {
  samples: number;
  p50: number | null;
  p95: number | null;
  method?: string;
  p50_overflow?: boolean;
  p95_overflow?: boolean;
  overflow_samples?: number;
}

interface ProcessHistory {
  evicted_scopes: number;
  untracked_requests: number;
  loss_records_dropped: number;
  since: string;
}

interface DiagnosticsResponse {
  scope: { library_id: number; account_id: number };
  process_local: boolean;
  shared_across_workers: boolean;
  coverage: "full" | "partial" | "untracked" | string;
  coverage_reason?: string | null;
  active_untracked_requests?: number;
  tracked: boolean;
  evicted_scopes: number;
  untracked_requests: number;
  scope_evicted_in_window?: number;
  scope_untracked_in_window?: number;
  process_history?: ProcessHistory;
  observed_since: string;
  updated_at: string | null;
  window_seconds: number;
  summary: {
    media_requests: number;
    started_in_window?: number;
    settled_in_window?: number;
    settled_from_outside_window?: number;
    active: number;
    completed: number;
    cancelled: number;
    failed: number;
    rejected_requests: number;
    metadata_only_requests: number;
    webdav_metadata_requests: number;
    bytes_sent: number;
    bytes_expected: number;
    reader_bytes: number;
    upstream_media_bytes: number;
    metadata_calls: number;
    telegram_metadata_calls: number;
    touched_parts: number;
    legacy_touched_parts: number;
    identity_lock_calls: number;
    cache: { hits: number; misses: number; coalesced: number; bypasses: number };
    cache_hits_with_identity_rpc: number;
    cache_hits_without_identity_rpc: number;
    first_byte_ms: Percentile;
    server_first_body_ms: Percentile;
    reader_first_chunk_ms: Percentile;
    last_media_at: string | null;
    last_metadata_at: string | null;
    last_error: string | null;
  };
  recent: Array<{
    id: number;
    started_at: string;
    finished_at: string | null;
    kind: string;
    source: string;
    range_start: number;
    range_end: number;
    status: string;
    sent_bytes: number;
    expected_bytes: number;
    reader_bytes: number;
    upstream_bytes: number;
    metadata_calls: number;
    touched_parts: number;
    legacy_touched_parts: number;
    identity_lock_calls: number;
    cache_hits: number;
    cache_misses: number;
    cache_coalesced: number;
    cache_bypasses: number;
    cache_hits_with_identity_rpc: number;
    cache_hits_without_identity_rpc: number;
    first_byte_ms: number | null;
    preflight_ms: number | null;
    identity_lock_ms: number | null;
    server_first_body_ms: number | null;
    reader_first_chunk_ms: number | null;
    error_code: string | null;
  }>;
  technical: Record<string, string>;
  limits: {
    max_scopes: number;
    max_recent: number;
    max_age_seconds: number;
    bucket_seconds: number;
    buckets: number;
    max_loss_scopes?: number;
  };
}

const ERROR_LABEL: Record<string, string> = {
  invalid_range: "范围或分片映射无效",
  identity_changed: "远端文档身份或大小变化",
  scope_mismatch: "账号或频道范围不匹配",
  short_read: "上游短读",
  slot_timeout: "读取并发槽等待超时",
  rate_limited: "Telegram 限流",
  account_unavailable: "账号未连接",
  cache_unavailable: "缓存不可用",
  upstream_timeout: "上游读取超时",
  cancelled: "客户端取消",
  send_failed: "响应发送失败",
  read_failed: "读取失败",
};

const ERROR_NEXT_STEP: Record<string, string> = {
  invalid_range: "检查文件范围与分片索引",
  identity_changed: "确认当前版本，必要时刷新索引",
  scope_mismatch: "确认账号与媒体库归属",
  short_read: "稍后重试并检查上游",
  slot_timeout: "降低并发后重试",
  rate_limited: "等待限流窗口结束",
  account_unavailable: "检查账号连接",
  cache_unavailable: "检查缓存磁盘空间",
  upstream_timeout: "稍后重试",
  cancelled: "客户端取消，无需处理",
  send_failed: "检查客户端连接后重试",
  read_failed: "查看服务日志",
};

const STATUS_LABEL: Record<string, string> = {
  active: "读取中",
  complete: "完成",
  failed: "失败",
  cancelled: "已取消",
};

function fmtMs(value: number | null): string {
  if (value === null || value === undefined) return "—";
  return value >= 1000 ? `${(value / 1000).toFixed(2)} s` : `${value.toFixed(0)} ms`;
}

// Percentiles come from a fixed histogram: finite values are bucket upper
// bounds (≤), values in the overflow bucket are strictly > 60 s, and missing
// values mean "no samples" or "not enough samples" — never 60 s.
function fmtPercentile(
  value: number | null,
  overflow: boolean | undefined,
  samples: number
): string {
  if (overflow) return ">60 s";
  if (value === null || value === undefined) return samples === 0 ? "无样本" : "样本不足";
  return `≤${fmtMs(value)}`;
}

const COVERAGE_REASON_LABEL: Record<string, string> = {
  active_untracked_requests: "当前范围有进行中的请求未被跟踪（同时访问范围已满）",
  scope_evicted_in_window: "当前范围在窗口内因范围表容量被淘汰",
  scope_untracked_in_window: "当前范围在窗口内曾因容量未被跟踪",
  loss_records_dropped_in_window: "当前范围失真记录在窗口内因容量不足被丢弃，无法确认覆盖是否完整",
};

function Metric({
  label,
  value,
  hint,
  title,
}: {
  label: string;
  value: string;
  hint?: string;
  title?: string;
}) {
  return (
    <div
      className="min-w-0 rounded-control border border-line bg-surface-2/50 px-3 py-2"
      title={title}
    >
      <p className="text-[11px] text-fg-subtle">{label}</p>
      <p className="mt-0.5 break-words font-mono text-sm font-semibold text-fg">{value}</p>
      {hint ? <p className="mt-0.5 text-[10px] leading-relaxed text-fg-subtle">{hint}</p> : null}
    </div>
  );
}

export function ReadDiagnosticsCard({
  libraryId,
  accountId,
  accountName,
}: {
  libraryId: number;
  accountId: number;
  accountName: string;
}) {
  const query = useQuery({
    queryKey: ["library-read-diagnostics", libraryId, accountId],
    queryFn: ({ signal }) =>
      api<DiagnosticsResponse>(
        `/api/library/libraries/${libraryId}/read-diagnostics?account_id=${accountId}`,
        { signal }
      ),
    staleTime: 0,
    retry: false,
    refetchOnWindowFocus: false,
  });

  const data = query.data;
  const [showAll, setShowAll] = useState(false);
  const scopeMismatch =
    data !== undefined &&
    (data.scope.library_id !== libraryId || data.scope.account_id !== accountId);
  const orderedRecent = data
    ? [...data.recent].sort((left, right) => {
        const rank = (status: string) =>
          status === "failed" ? 0 : status === "cancelled" ? 1 : status === "active" ? 2 : 3;
        return rank(left.status) - rank(right.status) || right.id - left.id;
      })
    : [];
  const recent = showAll ? orderedRecent : orderedRecent.slice(0, 4);
  const started = data ? (data.summary.started_in_window ?? data.summary.media_requests) : 0;
  const settled = data
    ? (data.summary.settled_in_window ??
      data.summary.completed + data.summary.cancelled + data.summary.failed)
    : 0;
  const outsideWindow = data ? (data.summary.settled_from_outside_window ?? 0) : 0;
  const scopeEvicted = data ? (data.scope_evicted_in_window ?? 0) : 0;
  const scopeUntracked = data ? (data.scope_untracked_in_window ?? 0) : 0;
  const activeUntracked = data ? (data.active_untracked_requests ?? 0) : 0;
  const history = data?.process_history;

  function copySummary() {
    if (!data) return;
    const summary = data.summary;
    const server = summary.server_first_body_ms;
    const coverageLabel = data.coverage_reason
      ? (COVERAGE_REASON_LABEL[data.coverage_reason] ?? data.coverage_reason)
      : data.tracked
        ? "当前范围覆盖完整"
        : "当前范围未跟踪";
    const lines = [
      `读取诊断 · 媒体库 #${data.scope.library_id} · 账号 #${data.scope.account_id}`,
      `当前进程近 24 小时（窗口 ${fmtDuration(data.window_seconds)}，5 分钟桶） · 覆盖 ${data.coverage}（${coverageLabel}）`,
      `窗口内开始 ${started}（media_requests 同值） · 窗口内结束 ${settled}（完成 ${summary.completed}，取消 ${summary.cancelled}，失败 ${summary.failed}） · 进行中 ${summary.active}（当前 gauge） · 窗口外开始、窗口内结束 ${outsideWindow}（不跨桶补记开始计数）`,
      `服务端首个响应块 p95 ${fmtPercentile(server.p95, server.p95_overflow, server.samples)}（p50 ${fmtPercentile(server.p50, server.p50_overflow, server.samples)}，样本 ${server.samples}${server.overflow_samples ? `，overflow ${server.overflow_samples} 条` : ""}，ASGI 首帧不含客户端 RTT；≤ 为直方图桶上界，超出上界记入 overflow 桶）`,
      `发送/预期 ${fmtBytes(summary.bytes_sent)}/${fmtBytes(summary.bytes_expected)} · reader ${fmtBytes(summary.reader_bytes)} · 上游媒体 ${fmtBytes(summary.upstream_media_bytes)}`,
      `缓存 命中 ${summary.cache.hits}（含身份 RPC ${summary.cache_hits_with_identity_rpc} / 无 ${summary.cache_hits_without_identity_rpc}）/ 未命中 ${summary.cache.misses} / 合并 ${summary.cache.coalesced} / 绕过 ${summary.cache.bypasses}`,
      `WebDAV 元数据 ${summary.webdav_metadata_requests} · Telegram 元数据 RPC ${summary.telegram_metadata_calls} · 身份锁定 ${summary.identity_lock_calls}（touched ${summary.touched_parts} / legacy ${summary.legacy_touched_parts}）`,
      `覆盖：当前范围窗口内 已淘汰 scope ${scopeEvicted} / 未跟踪请求 ${scopeUntracked} / 进行中未跟踪 ${activeUntracked}${history ? ` · 进程历史累计（自 ${fmtShortDate(history.since)}）已淘汰 ${history.evicted_scopes} / 未跟踪 ${history.untracked_requests} / 丢弃失真记录 ${history.loss_records_dropped}` : ""}；未跟踪不等于零流量`,
      `缓存命中是 chunk 命中，不等于整次请求命中；发送字节是 ASGI 成功接受字节，不等于客户端已收到`,
      `最近错误 ${summary.last_error ? (ERROR_LABEL[summary.last_error] ?? summary.last_error) : "无"}`,
      `下一步 ${summary.last_error ? (ERROR_NEXT_STEP[summary.last_error] ?? "查看服务日志") : "无需处理"}`,
    ];
    void navigator.clipboard.writeText(lines.join("\n")).then(
      () => toast.success("已复制脱敏诊断摘要"),
      () => toast.error("复制失败，请检查浏览器剪贴板权限")
    );
  }

  return (
    <Card data-testid="read-diagnostics-card">
      <CardHeader
        title="读取诊断"
        description="当前进程近 24 小时；仅统计当前媒体库与账号，重启或切换 worker 后重新开始。"
        icon={Activity}
        actions={
          <>
            <Badge tone="neutral">仅本进程</Badge>
            <Button
              size="sm"
              variant="ghost"
              icon={Copy}
              disabled={!data || query.isError || scopeMismatch}
              onClick={copySummary}
            >
              复制摘要
            </Button>
            <Button
              size="sm"
              variant="secondary"
              icon={RefreshCw}
              loading={query.isFetching}
              onClick={() => void query.refetch()}
            >
              刷新
            </Button>
          </>
        }
      />
      <CardBody className="space-y-4 text-xs text-fg-muted">
        {query.isLoading ? <SkeletonList rows={3} /> : null}
        {query.isError ? (
          <ErrorState
            message={`读取诊断加载失败：${errorMessage(query.error)}`}
            onRetry={() => void query.refetch()}
          />
        ) : null}
        {scopeMismatch ? (
          <ErrorState
            message="诊断范围与当前账号或媒体库不一致，请刷新后重试。"
            onRetry={() => void query.refetch()}
          />
        ) : null}
        {data && !scopeMismatch && !query.isError ? (
          <>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-fg-subtle">
              <span>媒体库 #{data.scope.library_id}</span>
              <span>账号 {accountName || `#${data.scope.account_id}`}</span>
              <span>当前进程近 24 小时（{fmtDuration(data.window_seconds)}）</span>
              <span>最近 GET-Range {data.summary.last_media_at ? fmtAgo(data.summary.last_media_at) : "尚未观察到"}</span>
              <span>更新于 {data.updated_at ? fmtShortDate(data.updated_at) : "—"}</span>
            </div>

            {data.coverage !== "full" || !data.tracked ? (
              <div
                data-testid="read-diagnostics-coverage"
                className="rounded-control border border-warn/30 bg-warn/10 px-3 py-2 text-[11px] text-warn"
              >
                <p>
                  覆盖不完整：
                  {data.coverage_reason
                    ? (COVERAGE_REASON_LABEL[data.coverage_reason] ?? data.coverage_reason)
                    : data.tracked
                      ? "当前范围在窗口内有失真记录"
                      : "当前范围未跟踪"}
                  。
                </p>
                <p className="mt-1">
                  当前范围窗口内：已淘汰 {fmtNumber(scopeEvicted)} 个范围，未跟踪 {fmtNumber(scopeUntracked)} 次请求，进行中未跟踪 {fmtNumber(activeUntracked)} 次请求。
                  未跟踪请求不计入下面的数字，不能把这里当作“零流量”的确认。
                  当前范围失真记录在 24 小时无更新后自动过期；重启进程或降低同时访问的库/账号数可恢复完整覆盖。
                </p>
                {history &&
                (history.evicted_scopes > 0 ||
                  history.untracked_requests > 0 ||
                  history.loss_records_dropped > 0) ? (
                  <p className="mt-1">
                    进程历史累计（自 {fmtShortDate(history.since)}）：已淘汰 {fmtNumber(history.evicted_scopes)} 个范围、未跟踪 {fmtNumber(history.untracked_requests)} 次请求
                    {history.loss_records_dropped > 0
                      ? `、丢弃 ${fmtNumber(history.loss_records_dropped)} 条失真记录`
                      : ""}
                    ；仅为进程历史警告，不代表当前范围失真。
                  </p>
                ) : null}
              </div>
            ) : history &&
              (history.evicted_scopes > 0 ||
                history.untracked_requests > 0 ||
                history.loss_records_dropped > 0) ? (
              <div
                data-testid="read-diagnostics-process-history"
                className="rounded-control border border-line bg-surface-2/50 px-3 py-2 text-[11px] text-fg-subtle"
              >
                当前范围覆盖完整。进程历史累计（自 {fmtShortDate(history.since)}）：已淘汰 {fmtNumber(history.evicted_scopes)} 个范围、未跟踪 {fmtNumber(history.untracked_requests)} 次请求
                {history.loss_records_dropped > 0
                  ? `、丢弃 ${fmtNumber(history.loss_records_dropped)} 条失真记录`
                  : ""}
                ；仅为进程历史警告，不代表当前范围失真；当前范围失真记录在 24 小时无更新后过期。
              </div>
            ) : null}

            {started === 0 && settled === 0 && outsideWindow === 0 && data.summary.rejected_requests === 0 && data.summary.active === 0 ? (
              <EmptyState
                compact
                icon={Activity}
                title={
                  data.summary.webdav_metadata_requests > 0
                    ? "目前只有 WebDAV 元数据请求"
                    : "尚未观察到媒体读取"
                }
                description={
                  data.summary.webdav_metadata_requests > 0
                    ? `当前进程近 24 小时已观察到 ${fmtNumber(data.summary.webdav_metadata_requests)} 次 PROPFIND/HEAD/空 GET；尚无媒体 GET-Range 读取。`
                    : "请通过 WebDAV 播放或读取媒体后刷新；PROPFIND/HEAD 只计入 WebDAV 元数据请求。"
                }
              />
            ) : (
              <>
                <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                  <Metric
                    label="媒体读取"
                    value={fmtNumber(started)}
                    title="窗口内开始的媒体 GET-Range 数（media_requests 同值）；结束按结束所在桶计入，不跨桶补记开始计数；进行中为当前 gauge。"
                    hint={`窗口内结束 ${fmtNumber(settled)}（完成 ${fmtNumber(data.summary.completed)} · 取消 ${fmtNumber(data.summary.cancelled)} · 失败 ${fmtNumber(data.summary.failed)}） · 进行中 ${fmtNumber(data.summary.active)}${
                      outsideWindow ? ` · 跨窗结束 ${fmtNumber(outsideWindow)}` : ""
                    }`}
                  />
                  <Metric
                    label="服务端首个响应块 p95"
                    value={fmtPercentile(
                      data.summary.server_first_body_ms.p95,
                      data.summary.server_first_body_ms.p95_overflow,
                      data.summary.server_first_body_ms.samples
                    )}
                    title="ASGI 成功接受首个非空响应 body frame 的时间；不含客户端 RTT。≤ 为固定直方图桶上界，>60 s 为 overflow 桶（真实值大于 60 s）。"
                    hint={`p50 ${fmtPercentile(
                      data.summary.server_first_body_ms.p50,
                      data.summary.server_first_body_ms.p50_overflow,
                      data.summary.server_first_body_ms.samples
                    )}${
                      data.summary.server_first_body_ms.p95 === null &&
                      data.summary.server_first_body_ms.samples > 0
                        ? "（需 20 条才显示 p95）"
                        : ""
                    } · 样本 ${fmtNumber(data.summary.server_first_body_ms.samples)} · 不含客户端 RTT${
                      data.summary.server_first_body_ms.overflow_samples
                        ? ` · >60s ${fmtNumber(data.summary.server_first_body_ms.overflow_samples)} 条`
                        : ""
                    }`}
                  />
                  <Metric
                    label="ASGI 接受 / 读取字节"
                    value={`${fmtBytes(data.summary.bytes_sent)} / ${fmtBytes(data.summary.reader_bytes)}`}
                    hint={`ASGI accepted 不等于客户端已收到 · 请求预期 ${fmtBytes(data.summary.bytes_expected)} · 上游媒体 ${fmtBytes(data.summary.upstream_media_bytes)}`}
                  />
                  <Metric
                    label="缓存 chunk / 元数据"
                    value={`${fmtNumber(data.summary.cache.hits)} 命中 · ${fmtNumber(data.summary.cache.misses)} 未命中`}
                    hint={`chunk 命中不等于整次请求命中 · 合并 ${fmtNumber(data.summary.cache.coalesced)} · 绕过 ${fmtNumber(data.summary.cache.bypasses)} · WebDAV 元数据 ${fmtNumber(data.summary.webdav_metadata_requests)} · Telegram 元数据 RPC ${fmtNumber(data.summary.telegram_metadata_calls)}`}
                  />
                </div>
                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-control border border-line px-3 py-2 text-[11px]">
                  <span>完成 {fmtNumber(data.summary.completed)}</span>
                  <span>取消 {fmtNumber(data.summary.cancelled)}</span>
                  <span className={data.summary.failed ? "text-danger" : ""}>失败 {fmtNumber(data.summary.failed)}</span>
                  {outsideWindow ? (
                    <span>窗口外开始、窗口内结束 {fmtNumber(outsideWindow)}</span>
                  ) : null}
                  <span>预检拒绝 {fmtNumber(data.summary.rejected_requests)}</span>
                  <span>仅 WebDAV 元数据 {fmtNumber(data.summary.webdav_metadata_requests)}</span>
                  <span>缓存命中含身份 RPC {fmtNumber(data.summary.cache_hits_with_identity_rpc)} / 无 {fmtNumber(data.summary.cache_hits_without_identity_rpc)}</span>
                  <span>身份锁定 {fmtNumber(data.summary.identity_lock_calls)}（legacy {fmtNumber(data.summary.legacy_touched_parts)} / touched {fmtNumber(data.summary.touched_parts)}）</span>
                  <span>最近错误：{data.summary.last_error ? (ERROR_LABEL[data.summary.last_error] ?? data.summary.last_error) : "无"}</span>
                </div>
              </>
            )}

            {orderedRecent.length > 0 ? (
              <div className="space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="font-medium text-fg">
                    最近请求（异常优先，默认 4 条 / 最多 {data.limits.max_recent} 条）
                  </p>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-[11px] text-fg-subtle">仅摘要，不含路径、文档 ID 或令牌</span>
                    {orderedRecent.length > 4 ? (
                      <Button size="sm" variant="ghost" onClick={() => setShowAll((value) => !value)}>
                        {showAll ? "收起" : `展开全部 ${orderedRecent.length} 条`}
                      </Button>
                    ) : null}
                  </div>
                </div>

                <div
                  data-testid="read-diagnostics-table"
                  className="hidden overflow-hidden rounded-control border border-line md:block"
                >
                  <table className="w-full table-fixed text-left text-[11px]">
                    <thead className="bg-surface-2 text-fg-subtle">
                      <tr>
                        <th className="w-[22%] px-2 py-1.5 font-medium">开始 / 范围</th>
                        <th className="w-[17%] px-2 py-1.5 font-medium">状态</th>
                        <th className="w-[20%] px-2 py-1.5 font-medium">服务端首块</th>
                        <th className="w-[20%] px-2 py-1.5 font-medium">发送 / 预期</th>
                        <th className="w-[21%] px-2 py-1.5 font-medium">详情</th>
                      </tr>
                    </thead>
                    <tbody>
                      {recent.map((item) => (
                        <tr key={item.id} className="border-t border-line align-top">
                          <td className="px-2 py-1.5 font-mono text-fg-muted">
                            <span title={fmtShortDate(item.started_at)}>{fmtShortDate(item.started_at)}</span>
                            <p className="mt-1 break-words text-[10px] text-fg-subtle">
                              {item.range_start}–{item.range_end}
                            </p>
                          </td>
                          <td className="px-2 py-1.5">
                            <Badge
                              tone={
                                item.status === "complete"
                                  ? "success"
                                  : item.status === "failed"
                                    ? "danger"
                                    : item.status === "cancelled"
                                      ? "warn"
                                      : "info"
                              }
                            >
                              {STATUS_LABEL[item.status] ?? item.status}
                            </Badge>
                            {item.error_code ? (
                              <p className="mt-1 break-words text-[10px] text-danger">
                                {ERROR_LABEL[item.error_code] ?? item.error_code}
                              </p>
                            ) : null}
                          </td>
                          <td className="px-2 py-1.5 font-mono text-fg-muted">
                            {fmtMs(item.server_first_body_ms)}
                            <p className="mt-1 text-[10px] text-fg-subtle">
                              规划 {fmtMs(item.preflight_ms)} · 锁定 {fmtMs(item.identity_lock_ms)}
                            </p>
                          </td>
                          <td className="px-2 py-1.5 break-words font-mono text-fg-muted">
                            {fmtBytes(item.sent_bytes)} / {fmtBytes(item.expected_bytes)}
                            <p className="mt-1 text-[10px] text-fg-subtle">
                              读取 {fmtBytes(item.reader_bytes)} · 上游 {fmtBytes(item.upstream_bytes)}
                            </p>
                          </td>
                          <td className="px-2 py-1.5 text-fg-muted">
                            <details className="min-w-0">
                              <summary className="cursor-pointer text-[10px] text-primary">阶段 / 身份 / 缓存</summary>
                              <div className="mt-1 space-y-1 break-words text-[10px]">
                                <p>缓存 chunk 命中 {item.cache_hits}（含身份 RPC {item.cache_hits_with_identity_rpc}）/ 未命中 {item.cache_misses}</p>
                                <p>合并 {item.cache_coalesced} · 绕过 {item.cache_bypasses} · Telegram 元数据 {item.metadata_calls}</p>
                                <p>身份锁定 {item.identity_lock_calls} · touched {item.touched_parts} · legacy {item.legacy_touched_parts}</p>
                                {item.error_code ? (
                                  <p>下一步：{ERROR_NEXT_STEP[item.error_code] ?? "查看服务日志"}</p>
                                ) : null}
                              </div>
                            </details>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>

                <div data-testid="read-diagnostics-cards" className="space-y-2 md:hidden">
                  {recent.map((item) => (
                    <div key={item.id} className="min-w-0 rounded-control border border-line p-2.5">
                      <div className="flex flex-wrap items-start justify-between gap-x-2 gap-y-1">
                        <div className="min-w-0">
                          <p className="break-words font-mono text-[11px] text-fg-muted">
                            {fmtShortDate(item.started_at)} · {item.range_start}–{item.range_end}
                          </p>
                          <div className="mt-1 flex flex-wrap items-center gap-1.5">
                            <Badge
                              tone={
                                item.status === "complete"
                                  ? "success"
                                  : item.status === "failed"
                                    ? "danger"
                                    : item.status === "cancelled"
                                      ? "warn"
                                      : "info"
                              }
                            >
                              {STATUS_LABEL[item.status] ?? item.status}
                            </Badge>
                            {item.error_code ? (
                              <span className="break-words text-[10px] text-danger">
                                {ERROR_LABEL[item.error_code] ?? item.error_code}
                              </span>
                            ) : null}
                          </div>
                        </div>
                        <span className="shrink-0 font-mono text-[11px] text-fg-muted">
                          {fmtBytes(item.sent_bytes)} / {fmtBytes(item.expected_bytes)}
                        </span>
                      </div>
                      <div className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1.5 text-[11px]">
                        <div className="min-w-0">
                          <p className="text-fg-subtle">服务端首块</p>
                          <p className="break-words font-mono text-fg">{fmtMs(item.server_first_body_ms)}</p>
                        </div>
                        <div className="min-w-0">
                          <p className="text-fg-subtle">规划 / 锁定</p>
                          <p className="break-words font-mono text-fg">
                            {fmtMs(item.preflight_ms)} / {fmtMs(item.identity_lock_ms)}
                          </p>
                        </div>
                      </div>
                      <details className="mt-2 text-[11px]">
                        <summary className="cursor-pointer text-[10px] text-primary">阶段 / 身份 / 缓存</summary>
                        <dl className="mt-1.5 grid grid-cols-2 gap-x-3 gap-y-1.5">
                          <div className="min-w-0">
                            <dt className="text-fg-subtle">缓存 chunk 命中 / 未命中</dt>
                            <dd className="break-words font-mono text-fg">
                              {item.cache_hits} / {item.cache_misses}
                            </dd>
                          </div>
                          <div className="min-w-0">
                            <dt className="text-fg-subtle">命中含身份 RPC</dt>
                            <dd className="break-words font-mono text-fg">{item.cache_hits_with_identity_rpc}</dd>
                          </div>
                          <div className="min-w-0">
                            <dt className="text-fg-subtle">Telegram 元数据 RPC</dt>
                            <dd className="break-words font-mono text-fg">{item.metadata_calls}</dd>
                          </div>
                          <div className="min-w-0">
                            <dt className="text-fg-subtle">身份锁定</dt>
                            <dd className="break-words font-mono text-fg">
                              {item.identity_lock_calls}（legacy {item.legacy_touched_parts}）
                            </dd>
                          </div>
                          <div className="min-w-0">
                            <dt className="text-fg-subtle">读取 / 上游</dt>
                            <dd className="break-words font-mono text-fg">
                              {fmtBytes(item.reader_bytes)} / {fmtBytes(item.upstream_bytes)}
                            </dd>
                          </div>
                          {item.error_code ? (
                            <div className="col-span-2 min-w-0">
                              <dt className="text-fg-subtle">下一步</dt>
                              <dd className="break-words text-fg">
                                {ERROR_NEXT_STEP[item.error_code] ?? "查看服务日志"}
                              </dd>
                            </div>
                          ) : null}
                        </dl>
                      </details>
                    </div>
                  ))}
                </div>
              </div>
            ) : null}

            <details className="rounded-control border border-line px-3 py-2">
              <summary className="cursor-pointer font-medium text-fg">技术详情（规划器、缓存命名空间与统计边界）</summary>
              <dl className="mt-3 grid gap-2 sm:grid-cols-2">
                <div>
                  <dt className="text-fg-subtle">Range 规划器</dt>
                  <dd className="break-words font-mono text-fg">
                    {data.technical.planner_engine ?? "—"} / {data.technical.range_planning ?? "—"}
                  </dd>
                </div>
                <div>
                  <dt className="text-fg-subtle">缓存命名空间</dt>
                  <dd className="break-all font-mono text-fg">{data.technical.cache_namespace ?? "—"}</dd>
                </div>
                <div>
                  <dt className="text-fg-subtle">元数据缓存</dt>
                  <dd className="break-words font-mono text-fg">{data.technical.metadata_cache ?? "—"}</dd>
                </div>
                <div>
                  <dt className="text-fg-subtle">并发合并</dt>
                  <dd className="break-words font-mono text-fg">{data.technical.coalescing ?? "—"}</dd>
                </div>
                <div>
                  <dt className="text-fg-subtle">统计范围</dt>
                  <dd className="text-fg">
                    {data.process_local ? "当前进程本地" : "共享"}；
                    {data.shared_across_workers ? "跨 worker 共享" : "不跨 worker 共享"}
                  </dd>
                </div>
                <div>
                  <dt className="text-fg-subtle">滚动窗口</dt>
                  <dd className="text-fg">
                    近 {fmtDuration(data.window_seconds)}，{data.limits.buckets} 个 {data.limits.bucket_seconds}s 桶；最多 {data.limits.max_scopes} 个库/账号范围、{data.limits.max_recent} 条最近请求、{data.limits.max_loss_scopes ?? "—"} 条范围失真记录（24 小时无更新后过期）
                  </dd>
                </div>
              </dl>
              <p className="mt-2 break-words text-[11px] leading-relaxed text-fg-subtle">
                计数仅来自真实 WebDAV 读路径与缓存/元数据调用；不包含额外探测 I/O。服务端首个响应块以 ASGI 成功接受首个非空 body frame 为准，不含客户端 RTT；buffered 读取要等完整 buffer 后才计。发送字节是 ASGI 成功接受的字节，不等于客户端已收到；缓存命中是 chunk 命中，不等于整次请求命中。p50/p95 基于固定桶直方图：有限值以 ≤ 标出，表示桶上界；超过 60s 的样本进入 overflow 桶并显示为 &gt;60 s（下界），方法标记为 fixed-histogram-overflow；样本不足（p50 需 5 条、p95 需 20 条）显示为“样本不足”，无样本显示为“无样本”，不会把缺失值写成 60 s 上界。
              </p>
              <p className="mt-2 break-words text-[11px] leading-relaxed text-fg-subtle">
                时间窗口为近 24 小时、5 分钟桶。窗口内开始（started_in_window，media_requests 同值）按开始所在桶计数；窗口内结束（settled_in_window = 完成 + 取消 + 失败）与结束相关的字节、缓存、元数据与直方图记在结束所在桶；其中开始所在桶在当前快照窗口之外的部分，另计入“窗口外开始、窗口内结束”（settled_from_outside_window），按快照时刻重新判定，不补记开始计数。进行中（active）是当前 gauge，含未被跟踪的进行中请求。observed_since 是当前进程实际可观察起点，不早于滚动窗口起点。覆盖（coverage）只反映当前范围在当前窗口内的失真：当前范围窗口内被淘汰或未跟踪的计数、是否有进行中请求未被跟踪，以及失真记录是否因容量被丢弃（unknown）；进程历史累计（evicted_scopes/untracked_requests/loss_records_dropped，自进程启动）只是历史警告，不代表当前范围失真。当前范围失真记录在 24 小时无更新后过期，进程历史需重启进程归零；被丢弃的失真记录不会自动恢复为完整覆盖，需等风险窗口过期；未跟踪请求不计入统计，不能当作零流量。
              </p>
            </details>
          </>
        ) : null}
      </CardBody>
    </Card>
  );
}
