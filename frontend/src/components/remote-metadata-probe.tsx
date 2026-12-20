import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router";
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
  file_name?: string;
  rel_path?: string;
  version_uuid: string;
  target_role: "current" | "candidate" | string;
  batch_id?: string;
  account_id: number;
  state: "queued" | "running" | "completed" | "interrupted" | "cancelled" | "expired" | string;
  result_code: string;
  detail: string;
  total_parts: number;
  checked_parts: number;
  failed_part: number | null;
  retry_after_seconds: number | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  expires_at?: string | null;
  requested_by: string;
  cancelled_by?: string;
  cancel_reason?: string;
  reused: boolean;
  applicability?: "as_of" | "stale" | "invalid_target" | "invalid_role" | "unknown" | string | null;
  bucket?: string;
  wait_reason?: string;
  queue_position?: number | null;
  can_cancel?: boolean;
  expired?: boolean;
};

export type ProbeTargetRole = "current" | "candidate";

export type ProbeTarget = {
  key: string;
  file_id: number;
  version_uuid: string;
  target_role: ProbeTargetRole;
  file_name?: string;
  rel_path?: string;
  part_count?: number;
};

export function probeTargetKey(fileId: number, versionUuid: string, targetRole: ProbeTargetRole): string {
  return `${fileId}:${versionUuid}:${targetRole}`;
}

type LatestResponse = {
  version_uuid: string;
  probe: RemoteProbe | null;
};

export const RESULT_LABEL: Record<string, string> = {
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
  cancelled: "已取消",
  expired: "排队已过期",
};

export const BUCKET_LABEL: Record<string, string> = {
  waiting: "等待",
  running: "运行中",
  match: "当时一致",
  mismatch: "异常",
  unconfirmed: "未知/未确认",
  stale: "已失效",
  cancelled: "已取消",
  expired: "已过期",
};

const APPLICABILITY_LABEL: Record<string, string> = {
  as_of: "当前绑定一致",
  stale: "目标绑定已变化",
  invalid_target: "目标已失效",
  invalid_role: "角色已失效",
  unknown: "无法确认当前绑定",
};

export function probeBucket(probe: RemoteProbe): string {
  if (probe.bucket) return probe.bucket;
  if (probe.state === "queued") return probe.expired ? "expired" : "waiting";
  if (probe.state === "running") return "running";
  if (probe.state === "cancelled") return "cancelled";
  if (probe.state === "expired") return "expired";
  if (probe.state === "completed") {
    if (probe.applicability === "stale" || probe.applicability === "invalid_target" || probe.applicability === "invalid_role") {
      return "stale";
    }
    if (probe.applicability === "unknown" || !probe.applicability) return "unconfirmed";
    if (probe.result_code === "metadata_match") return "match";
    if (probe.result_code === "missing" || probe.result_code === "mismatch") return "mismatch";
    if (probe.result_code === "target_changed") return "stale";
  }
  return "unconfirmed";
}

export function probeTone(probe: RemoteProbe): Tone {
  return bucketTone(probeBucket(probe));
}

export function bucketTone(bucket: string): Tone {
  if (bucket === "match") return "success";
  if (bucket === "mismatch") return "danger";
  if (bucket === "waiting" || bucket === "running") return "info";
  if (bucket === "stale" || bucket === "cancelled" || bucket === "expired") return "warn";
  return "neutral";
}

export function probeApplicabilityLabel(probe: RemoteProbe): string {
  return probe.applicability ? (APPLICABILITY_LABEL[probe.applicability] ?? probe.applicability) : "";
}

export function probeResultText(probe: RemoteProbe): string {
  const bucket = probeBucket(probe);
  if (bucket === "expired") return "排队已过期，未读取远端";
  if (bucket === "cancelled") return "已取消，未读取远端";
  if (bucket === "waiting") return "排队等待，尚未读取远端";
  if (bucket === "running") {
    return `正在检查远端元数据（已查 ${probe.checked_parts}/${probe.total_parts} 分片）`;
  }
  if (probe.state === "interrupted" || probe.result_code === "interrupted") {
    return `服务重启，检查中断（已查 ${probe.checked_parts}/${probe.total_parts}）`;
  }
  const label = RESULT_LABEL[probe.result_code] ?? "检查未完成，元数据无法确认";
  if (bucket === "stale") {
    if (probe.applicability === "invalid_target" || probe.applicability === "invalid_role") {
      return `历史记录：${label}；当前目标已失效（已查 ${probe.checked_parts}/${probe.total_parts}）`;
    }
    return `历史记录：${label}；当前目标绑定已变化，结果不适用于当前版本（已查 ${probe.checked_parts}/${probe.total_parts}）`;
  }
  if (bucket === "unconfirmed" && probe.applicability && probe.applicability !== "as_of") {
    return `历史记录：${label}；当前绑定无法确认（已查 ${probe.checked_parts}/${probe.total_parts}）`;
  }
  if (probe.result_code === "metadata_match") {
    return `远端元数据一致（${probe.checked_parts}/${probe.total_parts} 分片已查）`;
  }
  return `${label}（已查 ${probe.checked_parts}/${probe.total_parts}）`;
}

export function probeSummaryText(probe: RemoteProbe | null | undefined): string {
  if (!probe) return "未检查";
  const bucket = probeBucket(probe);
  if (bucket === "match") return `当时一致 ${probe.checked_parts}/${probe.total_parts}`;
  if (bucket === "mismatch") return `不一致 ${probe.checked_parts}/${probe.total_parts}`;
  if (bucket === "running") return `检查中 ${probe.checked_parts}/${probe.total_parts}`;
  if (bucket === "waiting") return "等待";
  if (bucket === "stale") return "已失效";
  if (bucket === "cancelled") return "已取消";
  if (bucket === "expired") return "已过期";
  return `未知 ${probe.checked_parts}/${probe.total_parts}`;
}

export function activeProbe(probe: RemoteProbe | null | undefined): boolean {
  return probe?.state === "queued" || probe?.state === "running";
}

export function probeStateLabel(probe: RemoteProbe): string {
  const bucket = probeBucket(probe);
  if (bucket === "match") return "当时一致";
  if (bucket === "mismatch") return "异常";
  if (bucket === "stale") return "已失效";
  if (bucket === "unconfirmed") return "未确认";
  if (bucket === "expired") return "已过期";
  if (bucket === "cancelled") return "已取消";
  if (bucket === "waiting") return "排队等待";
  if (bucket === "running") return "检查中";
  if (probe.state === "interrupted") return "已中断";
  return probe.state;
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
  showQueueLink = true,
}: {
  libraryId: number | null;
  fileId: number | null;
  versionUuid: string | null | undefined;
  targetRole: ProbeTargetRole;
  embedded?: boolean;
  compact?: boolean;
  showQueueLink?: boolean;
}) {
  const client = useQueryClient();
  const [submitting, setSubmitting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [error, setError] = useState("");
  const enabled = Boolean(libraryId && fileId && versionUuid);
  const targetKey = `${libraryId ?? ""}:${fileId ?? ""}:${versionUuid ?? ""}:${targetRole}`;
  const targetKeyRef = useRef(targetKey);
  targetKeyRef.current = targetKey;

  useEffect(() => {
    setSubmitting(false);
    setCancelling(false);
    setError("");
  }, [targetKey]);

  const latest = useQuery({
    queryKey: ["library-remote-probe", libraryId, fileId, versionUuid, targetRole],
    queryFn: ({ signal }) =>
      api<LatestResponse>(
        `/api/library/libraries/${libraryId}/entries/${fileId}/remote-probes/latest`,
        { query: { version_uuid: versionUuid ?? "", target_role: targetRole }, signal },
      ),
    enabled,
    retry: false,
    refetchInterval: (query) => {
      const probe = query.state.data?.probe;
      return probe && activeProbe(probe) && probeBucket(probe) !== "expired" && !document.hidden ? 2000 : false;
    },
    refetchIntervalInBackground: false,
  });

  const probe = latest.data?.probe ?? null;
  const bucket = probe ? probeBucket(probe) : "";

  async function startProbe() {
    if (!enabled || !versionUuid) return;
    const captured = {
      libraryId,
      fileId,
      versionUuid,
      targetRole,
      key: targetKey,
    };
    setSubmitting(true);
    setError("");
    try {
      const result = await api<RemoteProbe>(
        `/api/library/libraries/${captured.libraryId}/entries/${captured.fileId}/remote-probes`,
        {
          method: "POST",
          json: { version_uuid: captured.versionUuid, target_role: captured.targetRole },
        },
      );
      client.setQueryData<LatestResponse>(
        ["library-remote-probe", captured.libraryId, captured.fileId, captured.versionUuid, captured.targetRole],
        { version_uuid: captured.versionUuid, probe: result },
      );
      void client.invalidateQueries({ queryKey: ["library-remote-probe-lookup"] });
      void client.invalidateQueries({ queryKey: ["library-remote-probe-queue"] });
      if (targetKeyRef.current === captured.key) {
        toast.success(result.reused ? "该版本已有远端元数据检查在进行" : "已加入远端元数据检查队列", {
          description: "只读取消息编号、频道与文档身份/大小，不下载或读取媒体内容。",
        });
      }
    } catch (err) {
      if (targetKeyRef.current === captured.key) setError(errorMessage(err));
    } finally {
      if (targetKeyRef.current === captured.key) setSubmitting(false);
    }
  }

  async function cancelProbe() {
    if (!probe || !libraryId) return;
    const capturedKey = targetKey;
    setCancelling(true);
    setError("");
    try {
      const result = await api<RemoteProbe>(
        `/api/library/libraries/${libraryId}/remote-probes/${probe.id}/cancel`,
        { method: "POST", json: { reason: "" } },
      );
      client.setQueryData<LatestResponse>(
        ["library-remote-probe", libraryId, fileId, versionUuid, targetRole],
        { version_uuid: versionUuid ?? "", probe: result },
      );
      void client.invalidateQueries({ queryKey: ["library-remote-probe-lookup"] });
      void client.invalidateQueries({ queryKey: ["library-remote-probe-queue"] });
      if (targetKeyRef.current === capturedKey) {
        toast.success("已取消排队中的远端元数据检查");
      }
    } catch (err) {
      if (targetKeyRef.current === capturedKey) setError(errorMessage(err));
    } finally {
      if (targetKeyRef.current === capturedKey) setCancelling(false);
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
        <div className="flex flex-wrap items-center gap-1.5">
          <Button
            size="sm"
            variant="secondary"
            className="h-9 shrink-0"
            loading={submitting || activeProbe(probe)}
            disabled={!enabled || submitting || activeProbe(probe) || bucket === "expired"}
            onClick={() => void startProbe()}
          >
            <RefreshCw className="h-3.5 w-3.5" />
            {probe ? "重新检查元数据" : "检查远端元数据"}
          </Button>
          {probe?.can_cancel ? (
            <Button
              size="sm"
              variant="ghost"
              className="h-9 shrink-0"
              loading={cancelling}
              disabled={cancelling}
              onClick={() => void cancelProbe()}
            >
              取消排队
            </Button>
          ) : null}
        </div>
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
            <Badge tone={probeTone(probe)}>{probeStateLabel(probe)}</Badge>
            {probe.applicability ? (
              <Badge tone={bucket === "match" ? "success" : bucket === "stale" ? "warn" : "neutral"}>
                {probeApplicabilityLabel(probe)}
              </Badge>
            ) : null}
            <span className="break-words text-fg">{probeResultText(probe)}</span>
          </div>
          {bucket === "waiting" && probe.wait_reason ? (
            <p className="break-words text-fg-muted">
              {probe.wait_reason}
              {probe.queue_position != null ? ` · 队列第 ${probe.queue_position} 位` : ""}
            </p>
          ) : null}
          {bucket === "waiting" && probe.expires_at ? (
            <p className="text-fg-muted">排队有效期至 {fmtDate(probe.expires_at)}</p>
          ) : null}
          {probe.state === "cancelled" ? (
            <p className="break-words text-fg-muted">
              由 {probe.cancelled_by || probe.requested_by || "维护人"} 取消
              {probe.cancel_reason ? `：${probe.cancel_reason}` : ""}
            </p>
          ) : null}
          <p className="text-fg-muted">
            已查 {probe.checked_parts}/{probe.total_parts} 分片
            {probe.failed_part != null ? ` · 第 ${probe.failed_part + 1} 片失败` : ""}
            {probe.retry_after_seconds != null ? ` · Telegram 要求等待 ${probe.retry_after_seconds}s` : ""}
            {" · "}
            {fmtDate(probe.finished_at || probe.started_at || probe.created_at)}
            {probe.requested_by ? ` · ${probe.requested_by}` : ""}
          </p>
          {probe.detail ? <p className="break-words text-fg-muted">{probe.detail}</p> : null}
          {bucket === "stale" || bucket === "unconfirmed" ? (
            <p className="break-words text-warn" role="status">
              历史结果仅作记录保留，不能视为当前版本的通过结论；需要时请重新检查。
            </p>
          ) : null}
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
      {showQueueLink && libraryId ? (
        <p className="mt-1.5 text-[11px]">
          <Link className="text-primary underline" to={`/library?lib=${libraryId}&xqueue=1`}>
            查看检查队列与记录
          </Link>
        </p>
      ) : null}
    </div>
  );
}
