import { ArrowDownToLine, Clock3, RefreshCw, TriangleAlert } from "lucide-react";
import { useRuntimeSummary } from "../data/queries";
import { Badge, type Tone } from "./ui/badge";
import { Card, CardBody, CardHeader } from "./ui/card";
import { fmtAgo, fmtBytes, fmtDate, fmtNumber, fmtSpeed } from "../lib/format";

type RuntimeData = NonNullable<NonNullable<import("../types").RuntimeSummary["data"]>>;
type RuntimeStatus = "fresh" | "stale" | "unavailable" | "invalid";

const STATUS: Record<RuntimeStatus, { label: string; tone: Tone }> = {
  fresh: { label: "采样正常", tone: "success" },
  stale: { label: "数据已过期", tone: "warn" },
  unavailable: { label: "尚未生成", tone: "neutral" },
  invalid: { label: "快照不可用", tone: "danger" },
};

function text(value?: number | null, suffix = ""): string {
  return value === null || value === undefined ? "—" : fmtNumber(value) + suffix;
}

function countText(value?: number | null): string {
  return value === null || value === undefined ? "—" : fmtNumber(value) + " 个";
}

function Metric({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="min-w-0 rounded-control border border-line/70 bg-surface-2/35 px-3 py-2.5">
      <p className="truncate text-[11px] font-medium text-fg-muted">{label}</p>
      <p className="mt-1 truncate text-lg font-semibold leading-tight tracking-tight text-fg">{value}</p>
      {hint ? <p className="mt-1 truncate text-[11px] text-fg-subtle">{hint}</p> : null}
    </div>
  );
}

function flowState(data: RuntimeData): { title: string; detail: string; tone: Tone } {
  const qb = data.qb;
  const budget = data.budget;
  const guard = data.guard;
  if (budget?.blocked) {
    const reason = budget.reason === "daily-bytes" ? "24 小时删除流量达到上限" : "24 小时淘汰条数达到上限";
    return {
      title: "淘汰受阻：删除预算已满",
      detail: `${reason}，失败任务暂时不能自动退出，也不会因此被当成下载失败。`,
      tone: "warn",
    };
  }
  if ((qb?.active_content ?? 0) > 0) {
    return {
      title: `正在下载 ${fmtNumber(qb?.active_content)} 个内容任务`,
      detail: `最近一次采样平均速度 ${fmtSpeed(qb?.speed_bytes)}；等待 ${countText(qb?.waiting)}。`,
      tone: "success",
    };
  }
  if ((qb?.active_meta ?? 0) > 0) {
    return {
      title: `正在获取 ${fmtNumber(qb?.active_meta)} 个任务的元数据`,
      detail: "元数据还没有可下载内容；失败或超时由真实探测决定。",
      tone: "info",
    };
  }
  if ((guard?.blocked ?? 0) > 0) {
    return {
      title: `${fmtNumber(guard?.blocked)} 个任务因容量不足等待`,
      detail: `守卫可用空间 ${fmtBytes(guard?.room_bytes)}，预留 ${fmtBytes(guard?.reserve_bytes)}。`,
      tone: "warn",
    };
  }
  return {
    title: "当前没有下载活动",
    detail: (qb?.waiting ?? 0) > 0 ? `${fmtNumber(qb?.waiting)} 个任务在等待下载槽位。` : "下载槽位空闲。",
    tone: "neutral",
  };
}

export function RuntimeFlowCard() {
  const query = useRuntimeSummary();
  const payload = query.data;
  const data = payload?.data;
  const status: RuntimeStatus = payload?.status ?? "unavailable";
  const badge = STATUS[status];

  return (
    <Card data-testid="runtime-flow">
      <CardHeader
        icon={ArrowDownToLine}
        title="下载与媒体流转"
        description="来自 qB 监控快照，只读；不会启动或删除任务"
        actions={<Badge tone={badge.tone} dot>{badge.label}</Badge>}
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
              {payload?.message ? <span className="text-warn">{payload.message}</span> : null}
            </div>

            <div className={`flex items-start gap-2 rounded-control border px-3 py-2.5 text-sm ${
              flowState(data).tone === "warn" ? "border-warn/40 bg-warn/5" : "border-line bg-surface-2/35"
            }`}>
              {flowState(data).tone === "warn" ? (
                <TriangleAlert className="mt-0.5 h-4 w-4 shrink-0 text-warn" aria-hidden />
              ) : (
                <ArrowDownToLine className="mt-0.5 h-4 w-4 shrink-0 text-primary" aria-hidden />
              )}
              <div className="min-w-0">
                <p className="font-medium text-fg">{flowState(data).title}</p>
                <p className="mt-0.5 text-xs leading-relaxed text-fg-muted">{flowState(data).detail}</p>
              </div>
            </div>

            <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
              <Metric
                label="内容下载槽"
                value={countText(data.qb?.active_content)}
                hint={`停滞 ${countText(data.qb?.stalled)} · 等待 ${countText(data.qb?.waiting)}`}
              />
              <Metric
                label="最近采样平均速度"
                value={fmtSpeed(data.qb?.speed_bytes)}
                hint="两次采样之间的实测增量，不是瞬时值"
              />
              <Metric
                label="元数据任务"
                value={countText(data.qb?.active_meta)}
                hint={`零进度 ${countText(data.qb?.zero_progress)}`}
              />
              <Metric
                label="qB 任务总数"
                value={countText(data.qb?.count)}
                hint={`无可用来源 ${countText(data.qb?.availability_zero)}`}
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
                hint={`待确认 ${fmtBytes(data.budget?.pending_bytes)}`}
              />
              <Metric
                label="淘汰流量 · 24h"
                value={fmtBytes(data.budget?.used_bytes)}
                hint={`上限 ${fmtBytes(data.budget?.max_bytes)}`}
              />
              <Metric
                label="媒体上传 · 24h"
                value={data.pipeline && data.pipeline.jobs_24h != null ? `${text(data.pipeline.sent_24h)}/${text(data.pipeline.jobs_24h)}` : "—"}
                hint={data.pipeline ? `失败 ${text(data.pipeline.failed_24h)} · 已发送/全部任务` : "等待下一次采样"}
              />
              <Metric
                label="交接完成 · 24h"
                value={text(data.event_ledger?.handoff_committed_24h)}
                hint="同一代事件账本计数"
              />
            </div>
          </>
        )}
      </CardBody>
    </Card>
  );
}
