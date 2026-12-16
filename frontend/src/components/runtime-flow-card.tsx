import { ArrowDownToLine, ChevronRight, Clock3, RefreshCw, TriangleAlert } from "lucide-react";
import { Link } from "react-router";
import { useRuntimeSummary } from "../data/queries";
import { runtimeViewStatus, type RuntimeViewStatus } from "../lib/runtime-status";
import { Badge, type Tone } from "./ui/badge";
import { Card, CardBody, CardHeader } from "./ui/card";
import { fmtAgo, fmtBytes, fmtDate, fmtNumber, fmtPercent, fmtSpeed } from "../lib/format";

type RuntimeData = NonNullable<NonNullable<import("../types").RuntimeSummary["data"]>>;
type SourceStatus = "fresh" | "stale" | "unavailable" | "invalid" | "partial";

const STATUS: Record<RuntimeViewStatus, { label: string; tone: Tone }> = {
  fresh: { label: "采样正常", tone: "success" },
  stale: { label: "数据已过期", tone: "warn" },
  unavailable: { label: "尚未生成", tone: "neutral" },
  invalid: { label: "快照不可用", tone: "danger" },
  disconnected: { label: "刷新失败", tone: "warn" },
};

const SOURCE_STATUS: Record<SourceStatus, { label: string; tone: Tone }> = {
  fresh: { label: "正常", tone: "success" },
  stale: { label: "过期", tone: "warn" },
  unavailable: { label: "不可用", tone: "neutral" },
  invalid: { label: "无效", tone: "danger" },
  partial: { label: "部分", tone: "warn" },
};

const SOURCE_LABEL: Record<string, string> = {
  qb: "qB",
  guard: "容量守卫",
  reaper: "淘汰器",
  env: "环境",
  pipeline: "媒体上传",
  events: "事件",
  budget: "删除预算",
  review: "待复核",
};

const PHASE_LABEL: Record<string, string> = {
  downloading: "下载",
  budget: "等待淘汰",
  trial: "探测",
  metadata: "元数据",
  waiting: "等待",
  other: "其他",
};

const WAIT_LABEL: Record<string, string> = {
  "budget-blocked": "删除预算已满",
  "eviction-pending": "等待淘汰确认",
  downloading: "下载中",
  "trial-no-progress": "探测中，暂无进度",
  "active-no-progress": "已启动但暂无进度",
  metadata: "获取元数据",
  "slot-waiting": "等待下载槽",
  "guard-waiting": "守卫等待",
  "guard-blocked": "容量守卫阻塞",
  "guard-slot": "守卫：下载槽已占",
  "guard-capacity": "守卫：剩余空间不足",
  "guard-staged": "守卫：暂存超过软上限",
  "guard-cold": "守卫：冷却未到",
  "guard-retry": "守卫：等待重试",
  "guard-protected": "守卫：用户保留或归属未明",
  "guard-parked": "守卫：已停靠",
  "start-pending": "守卫已选中，等待启动确认",
  "eviction-confirmed": "淘汰已确认",
  "eviction-eligible": "满足淘汰条件，等待执行",
  "speed-unknown": "速度未知",
  waiting: "等待调度",
  other: "原因未知",
};

const CAPACITY_REASON: Record<string, string> = {
  slot: "下载槽已占",
  capacity: "剩余空间不足",
  staged: "暂存超过软上限",
  cold: "冷却未到",
  retry: "等待重试",
  protected: "用户保留或归属未明",
  parked: "已停靠",
  blocked: "共享保护或阻塞",
};

function text(value?: number | null, suffix = ""): string {
  return value === null || value === undefined ? "—" : fmtNumber(value) + suffix;
}

function countText(value?: number | null): string {
  return value === null || value === undefined ? "—" : fmtNumber(value) + " 个";
}

function epochAgo(value?: number | null): string {
  if (value === null || value === undefined) return "—";
  return fmtAgo(new Date(value * 1000).toISOString());
}

function Metric({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="min-w-0 rounded-control border border-line/70 bg-surface-2/35 px-3 py-2.5">
      <p className="break-words text-[11px] font-medium leading-snug text-fg-muted">{label}</p>
      <p className="mt-1 break-words text-lg font-semibold leading-tight tracking-tight text-fg">{value}</p>
      {hint ? <p className="mt-1 break-words text-[11px] leading-snug text-fg-subtle">{hint}</p> : null}
    </div>
  );
}

function flowState(data: RuntimeData): { title: string; detail: string; tone: Tone } {
  const qb = data.qb;
  const guard = data.guard;
  const active = qb?.active_content;
  const stalled = qb?.stalled;
  if (active === null || active === undefined || stalled === null || stalled === undefined) {
    return {
      title: "下载状态未知",
      detail: "qB 采样或停滞字段缺失，当前无法判断是否有真实下载活动；未知不会按 0 处理。",
      tone: "neutral",
    };
  }
  const moving = Math.max(0, active - stalled);
  if (moving > 0) {
    return {
      title: `正在下载 ${fmtNumber(moving)} 个内容任务`,
      detail: `最近一次采样平均速度 ${fmtSpeed(qb?.speed_bytes)}；等待 ${countText(qb?.waiting)}，停滞 ${countText(qb?.stalled)}。`,
      tone: "success",
    };
  }
  if (stalled > 0) {
    return {
      title: `${fmtNumber(stalled)} 个内容任务停滞`,
      detail: "已进入真实探测；达到探测窗口后由淘汰器按证据决定继续或退出。",
      tone: "warn",
    };
  }
  if ((qb?.active_meta ?? 0) > 0) {
    return {
      title: `正在获取 ${fmtNumber(qb?.active_meta)} 个任务的元数据`,
      detail: "元数据还没有可下载内容；失败或超时由真实探测决定。",
      tone: "info",
    };
  }
  if (guard?.blocked === null || guard?.blocked === undefined) {
    return {
      title: "等待原因未知",
      detail: "容量守卫状态缺失，无法确认是否存在容量阻塞；请查看数据源状态。",
      tone: "neutral",
    };
  }
  if (guard.blocked > 0) {
    return {
      title: `${fmtNumber(guard.blocked)} 个任务因容量不足等待`,
      detail: `守卫可用空间 ${fmtBytes(guard.room_bytes)}，预留 ${fmtBytes(guard.reserve_bytes)}。`,
      tone: "warn",
    };
  }
  if ((qb?.waiting ?? 0) > 0) {
    return {
      title: `${fmtNumber(qb?.waiting)} 个任务在等待下载槽位`,
      detail: `当前没有内容任务占用下载槽；qB 共 ${countText(qb?.count)}。`,
      tone: "neutral",
    };
  }
  if (qb?.waiting === null || qb?.waiting === undefined) {
    return {
      title: "等待任务数未知",
      detail: "qB 等待字段缺失，无法判断队列是否为空。",
      tone: "neutral",
    };
  }
  return {
    title: "当前没有下载活动",
    detail: "下载槽位空闲。",
    tone: "neutral",
  };
}

function SourceStatus({ data }: { data: RuntimeData }) {
  const entries = Object.entries(data.sources ?? {});
  if (entries.length === 0) {
    return <p className="text-[11px] text-fg-subtle">数据源状态未提供，已按未知处理。</p>;
  }
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <span className="text-[11px] font-medium text-fg-muted">数据源</span>
      {entries.map(([name, source]) => {
        const status = SOURCE_STATUS[source.status];
        return (
          <Badge key={name} tone={status.tone}>
            {SOURCE_LABEL[name] ?? name} · {status.label}
          </Badge>
        );
      })}
    </div>
  );
}

function CapacityDetails({ data }: { data: RuntimeData }) {
  const capacity = data.capacity;
  const reasons = Object.entries(capacity?.blocked_reasons ?? {});
  return (
    <details className="group rounded-control border border-line/70 bg-surface-2/25">
      <summary className="flex cursor-pointer list-none items-center gap-2 px-3 py-2.5 text-sm font-medium text-fg">
        <ChevronRight className="h-4 w-4 shrink-0 text-fg-muted transition-transform group-open:rotate-90" aria-hidden />
        查看容量与准入
        <span className="ml-auto text-xs font-normal text-fg-muted">
          {capacity
            ? `可容纳 ${text(capacity.capacity_fit_count)} · 可启动 ${text(capacity.startable_count)}`
            : "等待同窗容量证据"}
        </span>
      </summary>
      <div className="border-t border-line/70 px-3 py-3">
        {!capacity ? (
          <p className="break-words text-xs text-fg-muted">
            容量守卫尚未提供可信的同窗准入决策；未知不会按 0 处理，也不会据此推断下载槽空闲的原因。
          </p>
        ) : (
          <div className="space-y-3">
            <p className="break-words text-[11px] leading-relaxed text-fg-muted">
              只读展示容量守卫最近一次准入判断，不启动、不停靠、不删除任何任务。实际可启动还取决于归属、用户保留、冷却、暂存、预留与下载槽。
            </p>
            <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
              <Metric label="下载卷实际空闲" value={fmtBytes(capacity.free_bytes)} hint="守卫读取的下载文件系统" />
              <Metric label="固定预留" value={fmtBytes(capacity.reserve_bytes)} hint="不用于新下载" />
              <Metric label="准入可用空间" value={fmtBytes(capacity.room_bytes)} hint="空闲减去预留" />
              <Metric label="最小剩余写入需求" value={fmtBytes(capacity.smallest_left_bytes)} hint={`差额 ${fmtBytes(capacity.gap_bytes)}`} />
              <Metric label="候选任务" value={countText(capacity.candidate_count)} hint="已排除阻塞、冷却、重试与用户保留" />
              <Metric label="容量可容纳" value={countText(capacity.capacity_fit_count)} hint="只看剩余空间与暂存软上限" />
              <Metric label="本次可启动" value={countText(capacity.startable_count)} hint="守卫实际选中并准入的任务" />
              <Metric label="下载槽" value={`${text(capacity.active)}/${text(capacity.slots)}`} hint={`暂存 ${fmtBytes(capacity.staged_bytes)}`} />
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-[11px] font-medium text-fg-muted">未启动原因</span>
              {reasons.length === 0 ? (
                <Badge tone="neutral">无未启动候选</Badge>
              ) : (
                reasons.map(([key, count]) => (
                  <Badge key={key} tone={key === "capacity" || key === "slot" ? "warn" : "neutral"}>
                    {CAPACITY_REASON[key] ?? "其他"} {fmtNumber(count)}
                  </Badge>
                ))
              )}
            </div>
            <p className="break-words text-[11px] text-fg-subtle">
              守卫判断时间 {capacity.as_of === null || capacity.as_of === undefined ? "—" : fmtDate(new Date(capacity.as_of * 1000).toISOString())}
              {capacity.active === 0 && (capacity.startable_count ?? 0) === 0
                ? " · 当前没有可启动任务；差额为最小候选剩余字节减去准入可用空间"
                : ""}
            </p>
          </div>
        )}
      </div>
    </details>
  );
}

function QueueDetails({ data }: { data: RuntimeData }) {
  const queue = data.queue;
  const items = queue?.items ?? [];
  const total = queue?.total;
  const shown = queue?.shown ?? items.length;
  return (
    <details className="group rounded-control border border-line/70 bg-surface-2/25">
      <summary className="flex cursor-pointer list-none items-center gap-2 px-3 py-2.5 text-sm font-medium text-fg">
        <ChevronRight className="h-4 w-4 shrink-0 text-fg-muted transition-transform group-open:rotate-90" aria-hidden />
        查看下载队列
        <span className="ml-auto text-xs font-normal text-fg-muted">
          显示 {text(shown)} / 共 {text(total)}
        </span>
      </summary>
      <div className="border-t border-line/70 px-3 py-3">
        {items.length === 0 ? (
          <p className="text-xs text-fg-muted">当前没有可展示的队列任务。</p>
        ) : (
          <div className="space-y-2">
            {items.map((item) => (
              <div key={item.id} className="min-w-0 rounded-control border border-line/60 bg-surface px-2.5 py-2 text-xs">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                  <span className="font-mono text-[11px] text-fg-muted">{item.id}</span>
                  <Badge tone={item.phase === "budget" ? "warn" : "neutral"}>
                    {PHASE_LABEL[item.phase ?? "other"] ?? "其他"}
                  </Badge>
                  <span className="font-medium text-fg">{WAIT_LABEL[item.wait_reason ?? "other"] ?? "原因未知"}</span>
                  <span className="ml-auto text-fg-muted">{item.state ?? "状态未知"}</span>
                </div>
                <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-fg-muted">
                  <span>进度 {item.progress === null || item.progress === undefined ? "—" : fmtPercent(item.progress * 100, 1)}</span>
                  <span>剩余 {fmtBytes(item.left_bytes)}</span>
                  <span>速度 {fmtSpeed(item.speed_bytes)}</span>
                  <span>种子 {text(item.seeds)}</span>
                  <span>可用性 {item.availability === null || item.availability === undefined ? "—" : fmtNumber(item.availability)}</span>
                  <span>探测 {item.probe_active_seconds === null || item.probe_active_seconds === undefined ? "—" : `${fmtNumber(item.probe_active_seconds)} 秒`}</span>
                  <span>加入 {epochAgo(item.added_at)}</span>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </details>
  );
}

export function RuntimeFlowCard() {
  const query = useRuntimeSummary();
  const payload = query.data;
  const data = payload?.data;
  const status = runtimeViewStatus(payload?.status, query.isError);
  const badge = STATUS[status];
  const state = data ? flowState(data) : null;

  return (
    <Card data-testid="runtime-flow">
      <CardHeader
        icon={ArrowDownToLine}
        title="下载与媒体流转"
        description="来自 qB 监控快照，只读；不会启动或删除任务"
        actions={
          <span className="flex flex-wrap items-center justify-end gap-2">
            <Badge tone={badge.tone} dot>{badge.label}</Badge>
            <Link
              to="/library#review-media"
              className="text-xs font-medium text-primary underline-offset-2 hover:underline"
            >
              前往媒体库待复核
            </Link>
          </span>
        }
      />
      <CardBody className="space-y-3">
        {!data ? (
          <div className="flex items-start gap-2 rounded-control border border-dashed border-line px-3 py-4 text-sm text-fg-muted">
            {query.isError ? (
              <RefreshCw className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
            ) : (
              <Clock3 className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
            )}
            <div className="min-w-0">
              <p className="font-medium text-fg">{query.isError ? "运行摘要暂时不可用" : payload?.message ?? "尚未生成下载运行快照"}</p>
              <p className="mt-1 text-xs text-fg-subtle">
                {payload?.generated_at ? `最后采样 ${fmtDate(payload.generated_at)}（${fmtAgo(payload.generated_at)}）` : "等待下一次五分钟采样；未知不会被显示成 0。"}
              </p>
            </div>
          </div>
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-fg-muted">
              <span className="inline-flex items-center gap-1">
                <Clock3 className="h-3.5 w-3.5" aria-hidden />
                最后采样 {fmtDate(payload?.generated_at)}（{fmtAgo(payload?.generated_at)}）
              </span>
              <span className="text-fg-subtle">qB · 容量守卫 · 媒体库，同一份快照</span>
              {query.isError ? (
                <span className="text-warn">刷新失败，显示上次成功采样</span>
              ) : payload?.message ? (
                <span className="text-warn">{payload.message}</span>
              ) : null}
            </div>

            <SourceStatus data={data} />

            {data.budget?.blocked ? (
              <div className="flex items-start gap-2 rounded-control border border-warn/40 bg-warn/5 px-3 py-2.5 text-sm">
                <TriangleAlert className="mt-0.5 h-4 w-4 shrink-0 text-warn" aria-hidden />
                <div className="min-w-0">
                  <p className="font-medium text-fg">淘汰受阻：删除预算已满</p>
                  <p className="mt-0.5 text-xs leading-relaxed text-fg-muted">
                    {data.budget.reason === "daily-bytes" ? "24 小时删除流量达到上限" : "24 小时淘汰条数达到上限"}；已用 {text(data.budget.used_count)}/{text(data.budget.max_day)} 条、
                    {" "}{fmtBytes(data.budget.used_bytes)} / {fmtBytes(data.budget.max_bytes)}，失败任务暂不会自动退出，也不会因此被当成下载失败。
                  </p>
                </div>
              </div>
            ) : null}

            {state ? (
              <div className={`flex items-start gap-2 rounded-control border px-3 py-2.5 text-sm ${
                state.tone === "warn" ? "border-warn/40 bg-warn/5" : "border-line bg-surface-2/35"
              }`}>
                {state.tone === "warn" ? (
                  <TriangleAlert className="mt-0.5 h-4 w-4 shrink-0 text-warn" aria-hidden />
                ) : (
                  <ArrowDownToLine className="mt-0.5 h-4 w-4 shrink-0 text-primary" aria-hidden />
                )}
                <div className="min-w-0">
                  <p className="font-medium text-fg">{state.title}</p>
                  <p className="mt-0.5 text-xs leading-relaxed text-fg-muted">{state.detail}</p>
                </div>
              </div>
            ) : null}

            <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
              <Metric
                label="内容下载槽"
                value={countText(data.qb?.active_content)}
                hint={`停滞 ${countText(data.qb?.stalled)} · 等待 ${countText(data.qb?.waiting)}`}
              />
              <Metric
                label="最近采样平均速度"
                value={fmtSpeed(data.qb?.speed_bytes)}
                hint="同一代任务两次采样之间的实测增量"
              />
              <Metric
                label="元数据任务"
                value={countText(data.qb?.active_meta)}
                hint={`零进度 ${countText(data.qb?.zero_progress)} · 进度未知 ${countText(data.qb?.progress_unknown)}`}
              />
              <Metric
                label="qB 任务总数"
                value={countText(data.qb?.count)}
                hint={`可用度为 0 ${countText(data.qb?.availability_zero)} · 未知 ${countText(data.qb?.availability_unknown)}`}
              />
              <Metric
                label="守卫可用空间"
                value={fmtBytes(data.guard?.room_bytes)}
                hint={`空闲 ${fmtBytes(data.guard?.free_bytes)} · 预留 ${fmtBytes(data.guard?.reserve_bytes)}`}
              />
              <Metric
                label="暂存体积"
                value={fmtBytes(data.guard?.staged_bytes)}
                hint={`等待 ${countText(data.guard?.waiting)} · 阻塞 ${countText(data.guard?.blocked)}`}
              />
              <Metric
                label="淘汰预算 · 条数"
                value={`${text(data.budget?.used_count)}/${text(data.budget?.max_day)}`}
                hint={`待确认 ${fmtBytes(data.budget?.pending_bytes)} · 剩余 ${fmtBytes(data.budget?.remaining_bytes)}`}
              />
              <Metric
                label="淘汰流量 · 24h"
                value={fmtBytes(data.budget?.used_bytes)}
                hint={`上限 ${fmtBytes(data.budget?.max_bytes)}`}
              />
              <Metric
                label="媒体上传 · 近24h创建"
                value={data.pipeline && data.pipeline.jobs_24h != null ? `${text(data.pipeline.sent_24h)}/${text(data.pipeline.jobs_24h)}` : "—"}
                hint={data.pipeline ? `已发送/全部任务 · 失败 ${text(data.pipeline.failed_24h)}` : "等待下一次采样"}
              />
              <Metric
                label="交接完成 · 24h"
                value={text(data.event_ledger?.handoff_committed_24h)}
                hint="同一代事件账本计数"
              />
            </div>

            <CapacityDetails data={data} />
            <QueueDetails data={data} />
          </>
        )}
      </CardBody>
    </Card>
  );
}
