import { useQuery } from "@tanstack/react-query";
import { Activity, Copy, RefreshCw } from "lucide-react";
import { api, errorMessage } from "../api";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";
import { Card, CardBody, CardHeader } from "./ui/card";
import { EmptyState, ErrorState, SkeletonList } from "./ui/feedback";
import { fmtAgo, fmtBytes, fmtDuration, fmtNumber, fmtShortDate } from "../lib/format";
import { toast } from "./ui/toast";

interface DiagnosticsResponse {
  scope: { library_id: number; account_id: number };
  process_local: boolean;
  shared_across_workers: boolean;
  observed_since: string;
  updated_at: string | null;
  window_seconds: number;
  summary: {
    media_requests: number;
    active: number;
    completed: number;
    cancelled: number;
    failed: number;
    rejected_requests: number;
    metadata_only_requests: number;
    bytes_sent: number;
    bytes_expected: number;
    upstream_media_bytes: number;
    metadata_calls: number;
    cache: { hits: number; misses: number; coalesced: number; bypasses: number };
    first_byte_ms: { samples: number; p50: number | null; p95: number | null };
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
    upstream_bytes: number;
    metadata_calls: number;
    cache_hits: number;
    cache_misses: number;
    cache_coalesced: number;
    cache_bypasses: number;
    first_byte_ms: number | null;
    error_code: string | null;
  }>;
  technical: Record<string, string>;
  limits: { max_scopes: number; max_recent: number; max_age_seconds: number };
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

function Metric({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="min-w-0 rounded-control border border-line bg-surface-2/50 px-3 py-2">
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
  const scopeMismatch =
    data !== undefined &&
    (data.scope.library_id !== libraryId || data.scope.account_id !== accountId);

  function copySummary() {
    if (!data) return;
    const summary = data.summary;
    const lines = [
      `读取诊断 · 媒体库 #${data.scope.library_id} · 账号 #${data.scope.account_id}`,
      `观察窗口 ${fmtDuration(data.window_seconds)} · 媒体读取 ${summary.media_requests}（完成 ${summary.completed}，中断 ${summary.cancelled + summary.failed}，进行中 ${summary.active}）`,
      `发送/预期 ${fmtBytes(summary.bytes_sent)}/${fmtBytes(summary.bytes_expected)} · 上游 ${fmtBytes(summary.upstream_media_bytes)} · 元数据调用 ${summary.metadata_calls}`,
      `缓存 命中 ${summary.cache.hits} / 未命中 ${summary.cache.misses} / 合并 ${summary.cache.coalesced} / 绕过 ${summary.cache.bypasses}`,
      `首字节 p95 ${fmtMs(summary.first_byte_ms.p95)}（样本 ${summary.first_byte_ms.samples}）`,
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
        description="仅统计当前媒体库与账号；数据保留在当前进程内，重启或切换 worker 后会重新开始。"
        icon={Activity}
        actions={
          <>
            <Badge tone="neutral">仅本进程</Badge>
            <Button size="sm" variant="ghost" icon={Copy} disabled={!data || query.isError || scopeMismatch} onClick={copySummary}>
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
          <ErrorState message={`读取诊断加载失败：${errorMessage(query.error)}`} onRetry={() => void query.refetch()} />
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
              <span>观察窗口 {fmtDuration(data.window_seconds)}</span>
              <span>最近 GET-Range {data.summary.last_media_at ? fmtAgo(data.summary.last_media_at) : "尚未观察到"}</span>
              <span>更新于 {data.updated_at ? fmtShortDate(data.updated_at) : "—"}</span>
            </div>

            {data.summary.media_requests === 0 && data.summary.rejected_requests === 0 ? (
              <EmptyState
                compact
                icon={Activity}
                title={data.summary.metadata_only_requests > 0 ? "目前只有元数据请求" : "尚未观察到媒体读取"}
                description={
                  data.summary.metadata_only_requests > 0
                    ? `已观察到 ${fmtNumber(data.summary.metadata_only_requests)} 次 PROPFIND/HEAD；尚无媒体 GET-Range 读取。`
                    : "请通过 WebDAV 播放或读取媒体后刷新；PROPFIND/HEAD 只计入元数据请求。"
                }
              />
            ) : (
              <>
                <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                  <Metric
                    label="媒体读取"
                    value={fmtNumber(data.summary.media_requests)}
                    hint={`完成 ${fmtNumber(data.summary.completed)} · 中断 ${fmtNumber(data.summary.cancelled + data.summary.failed)} · 进行中 ${fmtNumber(data.summary.active)}`}
                  />
                  <Metric
                    label="首字节 p95"
                    value={fmtMs(data.summary.first_byte_ms.p95)}
                    hint={
                      data.summary.first_byte_ms.p95 === null
                        ? `样本 ${fmtNumber(data.summary.first_byte_ms.samples)}（需 20 条才显示 p95）`
                        : `p50 ${fmtMs(data.summary.first_byte_ms.p50)} · 样本 ${fmtNumber(data.summary.first_byte_ms.samples)}`
                    }
                  />
                  <Metric
                    label="发送 / 上游字节"
                    value={`${fmtBytes(data.summary.bytes_sent)} / ${fmtBytes(data.summary.upstream_media_bytes)}`}
                    hint={`请求预期 ${fmtBytes(data.summary.bytes_expected)}`}
                  />
                  <Metric
                    label="缓存 / 上游请求"
                    value={`${fmtNumber(data.summary.cache.hits)} 命中 · ${fmtNumber(data.summary.cache.misses)} 未命中`}
                    hint={`合并 ${fmtNumber(data.summary.cache.coalesced)} · 绕过 ${fmtNumber(data.summary.cache.bypasses)} · 元数据调用 ${fmtNumber(data.summary.metadata_calls)}`}
                  />
                </div>
                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-control border border-line px-3 py-2 text-[11px]">
                  <span>完成 {fmtNumber(data.summary.completed)}</span>
                  <span>取消 {fmtNumber(data.summary.cancelled)}</span>
                  <span className={data.summary.failed ? "text-danger" : ""}>失败 {fmtNumber(data.summary.failed)}</span>
                  <span>预检拒绝 {fmtNumber(data.summary.rejected_requests)}</span>
                  <span>仅元数据 {fmtNumber(data.summary.metadata_only_requests)}</span>
                  <span>最近错误：{data.summary.last_error ? (ERROR_LABEL[data.summary.last_error] ?? data.summary.last_error) : "无"}</span>
                </div>
              </>
            )}

            {data.recent.length > 0 ? (
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <p className="font-medium text-fg">最近请求（最多 {data.limits.max_recent} 条，展示最新 10 条）</p>
                  <span className="text-[11px] text-fg-subtle">仅摘要，不含路径、文档 ID 或令牌</span>
                </div>
                <div className="overflow-x-auto rounded-control border border-line">
                  <table className="w-full min-w-[760px] text-left text-[11px]">
                    <thead className="bg-surface-2 text-fg-subtle">
                      <tr>
                        <th className="px-2 py-1.5 font-medium">开始</th>
                        <th className="px-2 py-1.5 font-medium">范围</th>
                        <th className="px-2 py-1.5 font-medium">状态</th>
                        <th className="px-2 py-1.5 font-medium">发送/预期</th>
                        <th className="px-2 py-1.5 font-medium">首字节</th>
                        <th className="px-2 py-1.5 font-medium">缓存</th>
                        <th className="px-2 py-1.5 font-medium">元数据</th>
                        <th className="px-2 py-1.5 font-medium">下一步</th>
                      </tr>
                    </thead>
                    <tbody>
                      {[...data.recent].reverse().slice(0, 10).map((item) => (
                        <tr key={item.id} className="border-t border-line align-top">
                          <td className="px-2 py-1.5 font-mono text-fg-muted" title={fmtShortDate(item.started_at)}>
                            {fmtShortDate(item.started_at)}
                          </td>
                          <td className="px-2 py-1.5 font-mono text-fg">
                            {item.range_start}–{item.range_end}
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
                              <p className="mt-1 text-[10px] text-danger">{ERROR_LABEL[item.error_code] ?? item.error_code}</p>
                            ) : null}
                          </td>
                          <td className="px-2 py-1.5 font-mono text-fg-muted">
                            {fmtBytes(item.sent_bytes)} / {fmtBytes(item.expected_bytes)}
                          </td>
                          <td className="px-2 py-1.5 font-mono text-fg-muted">{fmtMs(item.first_byte_ms)}</td>
                          <td className="px-2 py-1.5 font-mono text-fg-muted">
                            {item.cache_hits} / {item.cache_misses} / {item.cache_coalesced}
                          </td>
                          <td className="px-2 py-1.5 font-mono text-fg-muted">{item.metadata_calls}</td>
                          <td className="px-2 py-1.5 text-fg-muted">
                            {item.error_code ? (ERROR_NEXT_STEP[item.error_code] ?? "查看服务日志") : "—"}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : null}

            <details className="rounded-control border border-line px-3 py-2">
              <summary className="cursor-pointer font-medium text-fg">技术详情（规划器、缓存命名空间与统计边界）</summary>
              <dl className="mt-3 grid gap-2 sm:grid-cols-2">
                <div><dt className="text-fg-subtle">Range 规划器</dt><dd className="font-mono text-fg">{data.technical.planner_engine ?? "—"} / {data.technical.range_planning ?? "—"}</dd></div>
                <div><dt className="text-fg-subtle">缓存命名空间</dt><dd className="break-all font-mono text-fg">{data.technical.cache_namespace ?? "—"}</dd></div>
                <div><dt className="text-fg-subtle">元数据缓存</dt><dd className="font-mono text-fg">{data.technical.metadata_cache ?? "—"}</dd></div>
                <div><dt className="text-fg-subtle">并发合并</dt><dd className="font-mono text-fg">{data.technical.coalescing ?? "—"}</dd></div>
                <div><dt className="text-fg-subtle">统计范围</dt><dd className="text-fg">{data.process_local ? "当前进程本地" : "共享"}；{data.shared_across_workers ? "跨 worker 共享" : "不跨 worker 共享"}</dd></div>
                <div><dt className="text-fg-subtle">有界窗口</dt><dd className="text-fg">最多 {data.limits.max_scopes} 个库/账号范围、{data.limits.max_recent} 条最近请求、保留 {fmtDuration(data.limits.max_age_seconds)}</dd></div>
              </dl>
              <p className="mt-2 text-[11px] leading-relaxed text-fg-subtle">
                计数仅来自真实 WebDAV 读路径与缓存/元数据调用；不包含额外探测 I/O。p50/p95 基于固定桶直方图，样本不足时保持为空。
              </p>
            </details>
          </>
        ) : null}
      </CardBody>
    </Card>
  );
}
