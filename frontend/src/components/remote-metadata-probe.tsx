import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { api, errorMessage } from "../api";
import { fmtDate } from "../lib/format";
import { cn } from "../lib/cn";
import { Badge, type Tone } from "./ui/badge";
import { Button } from "./ui/button";
import { toast } from "./ui/toast";

export type RemoteProbe = {
  id: number;
  library_id: number;
  file_id: number;
  version_uuid: string;
  target_role: "current" | "candidate" | string;
  account_id: number;
  state: "queued" | "running" | "completed" | "interrupted" | string;
  result_code: string;
  detail: string;
  total_parts: number;
  checked_parts: number;
  failed_part: number | null;
  retry_after_seconds: number | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  requested_by: string;
  reused: boolean;
};

type LatestResponse = {
  version_uuid: string;
  probe: RemoteProbe | null;
};

const RESULT_LABEL: Record<string, string> = {
  metadata_match: "远端元数据一致",
  missing: "远端消息未找到或已删除",
  mismatch: "远端身份或大小不一致",
  target_changed: "版本、分片或当前索引已变化",
  rate_limited: "Telegram 限流",
  permission_denied: "账号无权读取该频道",
  offline: "账号未连接",
  timeout: "检查超时",
  network: "网络失败",
  interrupted: "服务重启，检查中断",
  unknown: "检查未完成，元数据无法确认",
};

const STATE_LABEL: Record<string, string> = {
  queued: "排队等待",
  running: "检查中",
  completed: "已完成",
  interrupted: "已中断",
};

function probeTone(probe: RemoteProbe): Tone {
  if (probe.state === "queued" || probe.state === "running") return "info";
  if (probe.state === "interrupted") return "warn";
  if (probe.result_code === "metadata_match") return "success";
  if (probe.result_code === "missing" || probe.result_code === "mismatch") return "danger";
  if (probe.result_code === "target_changed") return "warn";
  return "neutral";
}

function probeResultText(probe: RemoteProbe): string {
  if (probe.state === "queued") return "排队等待，尚未读取远端";
  if (probe.state === "running") {
    return `正在检查远端元数据（已查 ${probe.checked_parts}/${probe.total_parts} 分片）`;
  }
  if (probe.result_code === "metadata_match") {
    return `远端元数据一致（${probe.checked_parts}/${probe.total_parts} 分片已查）`;
  }
  const label = RESULT_LABEL[probe.result_code] ?? "检查未完成，元数据无法确认";
  if (probe.checked_parts > 0) return `${label}（已查 ${probe.checked_parts}/${probe.total_parts}）`;
  return label;
}

function activeProbe(probe: RemoteProbe | null | undefined): boolean {
  return probe?.state === "queued" || probe?.state === "running";
}

/**
 * Explicit, manual metadata-only probe for one exact LibraryFileVersion.
 * This component never calls Telegram during render and never downloads media.
 */
export function RemoteMetadataProbe({
  libraryId,
  fileId,
  versionUuid,
  targetRole,
  embedded = false,
  compact = false,
}: {
  libraryId: number | null;
  fileId: number | null;
  versionUuid: string | null | undefined;
  targetRole: "current" | "candidate";
  embedded?: boolean;
  compact?: boolean;
}) {
  const client = useQueryClient();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const enabled = Boolean(libraryId && fileId && versionUuid);

  const latest = useQuery({
    queryKey: ["library-remote-probe", libraryId, fileId, versionUuid],
    queryFn: ({ signal }) =>
      api<LatestResponse>(
        `/api/library/libraries/${libraryId}/entries/${fileId}/remote-probes/latest`,
        { query: { version_uuid: versionUuid ?? "" }, signal },
      ),
    enabled,
    retry: false,
    refetchInterval: (query) =>
      activeProbe(query.state.data?.probe) && !document.hidden ? 2000 : false,
    refetchIntervalInBackground: false,
  });

  const probe = latest.data?.probe ?? null;

  async function startProbe() {
    if (!enabled || !versionUuid) return;
    setSubmitting(true);
    setError("");
    try {
      const result = await api<RemoteProbe>(
        `/api/library/libraries/${libraryId}/entries/${fileId}/remote-probes`,
        {
          method: "POST",
          json: { version_uuid: versionUuid, target_role: targetRole },
        },
      );
      client.setQueryData<LatestResponse>(
        ["library-remote-probe", libraryId, fileId, versionUuid],
        { version_uuid: versionUuid, probe: result },
      );
      toast.success(result.reused ? "该版本已有远端元数据检查在进行" : "已加入远端元数据检查队列", {
        description: "只读取消息编号、频道与文档身份/大小，不下载或读取媒体内容。",
      });
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setSubmitting(false);
    }
  }

  const wrapperClass = embedded
    ? "mt-2 min-w-0 border-t border-line pt-2"
    : "min-w-0 rounded-control border border-line bg-surface-2/30 p-2.5";

  if (!versionUuid) {
    return (
      <div className={wrapperClass}>
        <p className="text-xs text-fg-muted">尚无精确版本 UUID，无法执行精确版本远端元数据检查。</p>
      </div>
    );
  }

  const roleLabel = targetRole === "current" ? "当前版本" : "候选版本";
  return (
    <div className={wrapperClass} aria-label={`远端元数据检查 ${roleLabel} ${versionUuid.slice(0, 12)}`}>
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <p className={cn("font-medium text-fg", compact ? "text-[11px]" : "text-xs")}>
            远端元数据检查
          </p>
          <p className="mt-0.5 break-all font-mono text-[11px] text-fg-muted">
            {versionUuid.length > 18 ? `${versionUuid.slice(0, 12)}…` : versionUuid} ·{" "}
            {roleLabel}
          </p>
        </div>
        <Button
          size="sm"
          variant="secondary"
          className="h-9 shrink-0"
          loading={submitting || activeProbe(probe)}
          disabled={!enabled || submitting || activeProbe(probe)}
          onClick={() => void startProbe()}
        >
          <RefreshCw className="h-3.5 w-3.5" />
          {probe ? "重新检查元数据" : "检查远端元数据"}
        </Button>
      </div>

      <p className="mt-1.5 text-[11px] text-fg-muted">
        显式点击才访问 Telegram；只读消息与文档的元数据，不下载、不读取或哈希媒体字节，不改变当前版本、归档或清理状态。
      </p>

      {latest.isLoading ? (
        <p className="mt-1.5 text-[11px] text-fg-muted">正在读取已保存的检查记录…</p>
      ) : latest.error ? (
        <p className="mt-1.5 break-words text-[11px] text-danger" role="alert">
          {errorMessage(latest.error)}
        </p>
      ) : probe ? (
        <div className="mt-2 space-y-1 rounded-control bg-surface-2/60 px-2 py-1.5 text-[11px]">
          <div className="flex flex-wrap items-center gap-1.5">
            <Badge tone={probeTone(probe)}>
              {STATE_LABEL[probe.state] ?? probe.state}
            </Badge>
            <span className="break-words text-fg">{probeResultText(probe)}</span>
          </div>
          <p className="text-fg-muted">
            已查 {probe.checked_parts}/{probe.total_parts} 分片
            {probe.failed_part != null ? ` · 第 ${probe.failed_part + 1} 片失败` : ""}
            {probe.retry_after_seconds != null ? ` · Telegram 要求等待 ${probe.retry_after_seconds}s` : ""}
            {" · "}
            {fmtDate(probe.finished_at || probe.started_at || probe.created_at)}
            {probe.requested_by ? ` · ${probe.requested_by}` : ""}
          </p>
          {probe.detail ? <p className="break-words text-fg-muted">{probe.detail}</p> : null}
          <p className="text-fg-muted">
            仅表示已查分片的远端元数据结果，不代表内容完整、可播放或可恢复。
          </p>
        </div>
      ) : (
        <p className="mt-1.5 text-[11px] text-fg-muted">
          该精确版本尚无远端元数据检查记录。需要时手动点击上方按钮。
        </p>
      )}
      {error ? (
        <p className="mt-1.5 break-words text-[11px] text-danger" role="alert">
          {error}
        </p>
      ) : null}
    </div>
  );
}
