import { useState } from "react";
import { ChevronRight, GitBranch } from "lucide-react";
import { useJobLifecycle } from "../data/queries";
import type { LibraryLifecycleStage } from "../types";
import { Badge, type Tone } from "./ui/badge";
import { fmtAgo, fmtDate } from "../lib/format";

const STAGE_LABEL: Record<string, string> = {
  accepted: "已接单",
  probe: "真实探测",
  completed: "下载完成",
  handoff: "交接",
  organize: "Amane 整理",
  job_created: "任务创建",
  upload: "上传",
  manifest: "manifest",
  cleanup: "清理",
};

const STATE_LABEL: Record<string, string> = {
  confirmed: "已确认",
  unknown: "未知",
  ambiguous: "歧义",
  not_applicable: "不适用",
  stale: "已过期",
  failed: "失败",
  processing: "处理中",
};

const EVIDENCE_LABEL: Record<string, string> = {
  "job-db": "任务库记录",
  "job-origin": "任务来源记录",
  "monitor-ledger": "监控事件账本",
  "snapshot-missing": "快照未包含该任务",
  "snapshot-invalid": "快照不可读",
  "ordinary-upload": "普通上传",
  "ambiguous-origin": "多个来源无法唯一关联",
  "partial-origin": "来源覆盖不完整",
  "invalid-origin": "来源字段无效",
  "no-origin-evidence": "任务未记录可验证的下载来源",
  "manifest-db": "任务库 manifest 记录",
  "cleanup-receipt": "清理回执",
  "amane-task-links": "Amane 任务关联",
  "amane-unavailable": "Amane 任务库不可用",
  "missing-identity": "缺少 Amane 身份",
  "amane-identity": "独立 Amane 身份",
  "missing-task": "Amane 任务缺失",
  "amane-mismatch": "Amane 任务不匹配",
  "identity-limit": "Amane 身份查询超限",
  "links-truncated": "Amane 任务链接被截断",
  missing: "快照未包含该任务",
};

const DETAIL_LABEL: Record<string, string> = {
  sent: "manifest 已发送（未记录发送时间）",
  "legacy-recorded": "仅旧记录，无法确认发送时间",
  legacy_recorded: "仅旧记录，无法确认发送时间",
  failed: "失败",
  partial: "部分完成",
  none: "尚未记录",
  pending: "待处理",
  unknown: "未知",
  complete: "清理完成",
  retained: "源文件保留",
  no_source: "无来源",
  empty: "无待清理",
  historical_unknown: "历史策略未知",
  waiting_cleanup: "等待清理",
  waiting_verification: "等待验证",
};

const STATE_TONE: Record<string, Tone> = {
  confirmed: "success",
  unknown: "warn",
  ambiguous: "warn",
  not_applicable: "neutral",
  stale: "warn",
  failed: "danger",
  processing: "info",
};

const SNAPSHOT_LABEL: Record<string, string> = {
  fresh: "快照新鲜",
  stale: "快照过期",
  missing: "快照缺失",
  invalid: "快照不可读",
  not_applicable: "无下载阶段",
};

const SNAPSHOT_TONE: Record<string, Tone> = {
  fresh: "success",
  stale: "warn",
  missing: "neutral",
  invalid: "warn",
  not_applicable: "neutral",
};

function stageAnchor(jobId: number, key: string): string | null {
  if (key === "job_created" || key === "upload") return `#job-${jobId}-lifecycle`;
  if (key === "manifest") return `#job-${jobId}-manifest`;
  if (key === "cleanup") return `#job-${jobId}-cleanup`;
  if (key === "completed" || key === "handoff") return `#job-${jobId}-origin`;
  return null;
}

function StageRow({ jobId, stage }: { jobId: number; stage: LibraryLifecycleStage }) {
  const anchor = stageAnchor(jobId, stage.key);
  return (
    <li className="min-w-0 rounded-control border border-line/60 bg-surface px-2.5 py-2 text-xs">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span className="font-medium text-fg">{STAGE_LABEL[stage.key] ?? stage.key}</span>
        <Badge tone={STATE_TONE[stage.state] ?? "warn"}>
          {STATE_LABEL[stage.state] ?? "未知"}
        </Badge>
        <span className="text-fg-muted">
          {stage.at ? fmtDate(stage.at) : "时间未知"}
        </span>
        {anchor ? (
          <a
            className="ml-auto text-[11px] underline decoration-line underline-offset-2 hover:text-fg"
            href={anchor}
          >
            查看证据
          </a>
        ) : null}
      </div>
      <p className="mt-1 break-words text-[11px] leading-relaxed text-fg-subtle">
        {EVIDENCE_LABEL[stage.evidence] ?? "证据状态未识别"}
        {stage.detail ? ` · ${DETAIL_LABEL[stage.detail] ?? stage.detail}` : ""}
      </p>
    </li>
  );
}

export function JobLifecycleTimeline({ jobId, enabled = true }: { jobId: number; enabled?: boolean }) {
  const [open, setOpen] = useState(false);
  const query = useJobLifecycle(jobId, enabled);
  const data = query.data;
  return (
    <section id={`job-${jobId}-lifecycle`} className="mt-3 scroll-mt-24 rounded-control border border-line/60 bg-surface/60 px-2.5 py-2">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
        <GitBranch className="h-3.5 w-3.5 shrink-0 text-fg-subtle" aria-hidden />
        <span className="font-medium text-fg">生命周期时间线</span>
        {data ? (
          <Badge tone={SNAPSHOT_TONE[data.snapshot_state] ?? "warn"}>
            {SNAPSHOT_LABEL[data.snapshot_state] ?? data.snapshot_state}
          </Badge>
        ) : null}
        {data?.stages.some((stage) => stage.key === "accepted") ? (
          <>
            {data.origin === "partial" ? <Badge tone="warn">来源部分覆盖</Badge> : null}
            {data.origin === "ambiguous" ? <Badge tone="warn">来源歧义</Badge> : null}
            {data.origin === "unknown" ? <Badge tone="warn">来源未记录</Badge> : null}
            {data.origin === "none" ? <Badge tone="neutral">普通上传</Badge> : null}
            {data.origin === "amane-bundle" ? <Badge tone="info">Amane 身份</Badge> : null}
          </>
        ) : null}
        {data?.hash_short ? (
          <span className="font-mono text-[11px] text-fg-subtle">短 hash {data.hash_short}</span>
        ) : null}
        {data?.snapshot_at ? (
          <span className="ml-auto text-[11px] text-fg-subtle">快照 {fmtAgo(data.snapshot_at)}</span>
        ) : null}
      </div>
      {query.isLoading ? (
        <p className="mt-1.5 text-[11px] text-fg-muted">正在读取生命周期证据…</p>
      ) : query.isError ? (
        <p className="mt-1.5 text-[11px] text-fg-muted">生命周期证据读取失败；任务库字段仍可查看。</p>
      ) : data ? (
        <>
          <div className="mt-2 flex flex-wrap gap-1.5">
            {data.stages.map((stage) => (
              <span
                key={stage.key}
                className="inline-flex items-center gap-1 rounded-full border border-line/70 px-2 py-0.5 text-[11px] text-fg-muted"
                title={`${STATE_LABEL[stage.state] ?? "未知"}${stage.at ? ` · ${fmtDate(stage.at)}` : ""}`}
              >
                {STAGE_LABEL[stage.key] ?? stage.key}
                <span className={`font-medium ${stage.state === "confirmed" ? "text-success" : stage.state === "failed" ? "text-danger" : "text-fg-subtle"}`}>
                  {STATE_LABEL[stage.state] ?? "未知"}
                </span>
              </span>
            ))}
          </div>
          <details
            open={open}
            onToggle={(event) => setOpen(event.currentTarget.open)}
            className="group mt-2"
          >
            <summary className="flex cursor-pointer list-none items-center gap-1 text-[11px] text-fg-muted">
              <ChevronRight className="h-3 w-3 transition-transform group-open:rotate-90" aria-hidden />
              查看各阶段证据
            </summary>
            <ol className="mt-2 space-y-1.5">
              {data.stages.map((stage) => (
                <StageRow key={stage.key} jobId={jobId} stage={stage} />
              ))}
            </ol>
          </details>
          {data.notes.length ? (
            <p className="mt-1.5 break-words text-[11px] leading-relaxed text-fg-subtle">
              {data.notes.join("；")}
            </p>
          ) : null}
        </>
      ) : null}
    </section>
  );
}
