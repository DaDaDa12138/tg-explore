import { X } from "lucide-react";
import { fmtAgo } from "../lib/format";
import type { BackfillJob } from "../types";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";
import { ProgressBar } from "./ui/progress";

const TONES = {
  running: "primary",
  finished: "success",
  failed: "danger",
  cancelled: "neutral",
} as const;

const LABELS = {
  running: "补历史进行中",
  finished: "补历史完成",
  failed: "补历史失败",
  cancelled: "补历史已取消",
} as const;

/**
 * Progress of one backfill job, shown under the rule that started it.
 *
 * The job runs in the background for minutes; without this row the only feedback
 * was a toast saying to look at the deliveries page, which never showed progress.
 */
export function BackfillStatus({
  job,
  onCancel,
  cancelling = false,
}: {
  job: BackfillJob;
  onCancel: () => void;
  cancelling?: boolean;
}) {
  const total = Math.max(job.total, job.done + job.skipped);
  const percent = total > 0 ? (job.done / total) * 100 : null;
  return (
    <div className="rounded-control border border-line bg-surface-2/40 px-2.5 py-2">
      <div className="flex items-center justify-between gap-2">
        <span className="flex min-w-0 flex-wrap items-center gap-1.5">
          <Badge tone={TONES[job.status]} dot>
            {LABELS[job.status]}
          </Badge>
          <span className="text-[11px] tabular-nums text-fg-muted">
            已扫 {job.done}
            {total > 0 ? ` / ${total}` : ""}
            {job.skipped > 0 ? ` · 跳过 ${job.skipped}` : ""}
          </span>
        </span>
        {job.status === "running" ? (
          <Button
            size="icon-sm"
            variant="ghost"
            icon={X}
            loading={cancelling}
            onClick={onCancel}
            aria-label="取消补历史"
            title="取消补历史"
          />
        ) : job.finished_at ? (
          <span className="shrink-0 text-[11px] text-fg-subtle">{fmtAgo(job.finished_at)}</span>
        ) : null}
      </div>
      {job.status === "running" && percent != null ? (
        <ProgressBar value={percent} height={4} className="mt-1.5" />
      ) : null}
      {job.error && job.status !== "cancelled" ? (
        <p className="mt-1 text-[11px] leading-relaxed text-danger">{job.error}</p>
      ) : null}
    </div>
  );
}
