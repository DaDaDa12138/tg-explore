import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ListChecks, RefreshCw } from "lucide-react";
import { api, errorMessage } from "../api";
import { fmtDate } from "../lib/format";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";
import { Dialog } from "./ui/dialog";
import { EmptyState, ErrorState } from "./ui/feedback";
import { Input, Select } from "./ui/input";
import { ProgressBar } from "./ui/progress";
import { toast } from "./ui/toast";
import {
  bucketTone,
  probeBucket,
  probeResultText,
  probeStateLabel,
  probeSummaryText,
  probeTone,
  type ProbeTarget,
  type ProbeTargetRole,
  type RemoteProbe,
} from "./remote-metadata-probe";

type PreviewItem = {
  file_id: number;
  file_name: string;
  rel_path: string;
  version_uuid: string;
  target_role: string;
  total_parts: number;
  eligible: boolean;
  action: "create" | "reuse" | "blocked" | string;
  reason: string;
  binding: string;
  existing_active_id: number | null;
  latest_probe: RemoteProbe | null;
};

type ProbePreview = {
  generated_at: string;
  library_id: number;
  targets: number;
  total_parts: number;
  new_targets: number;
  reused_targets: number;
  blocked_targets: number;
  items: PreviewItem[];
};

type ProbeBatch = {
  batch_id: string;
  request_key: string;
  created: boolean;
  requested: number;
  created_count: number;
  reused_count: number;
  total_parts: number;
  probes: RemoteProbe[];
};

type ProbeList = {
  generated_at: string;
  library_id: number;
  summary: {
    total: number;
    waiting: number;
    running: number;
    active: number;
    match: number;
    mismatch: number;
    unconfirmed: number;
    stale: number;
    cancelled: number;
    expired: number;
  };
  filters: Record<string, string>;
  pagination: { limit: number; offset: number; total: number; has_more: boolean };
  items: RemoteProbe[];
};

const STATUS_OPTIONS = [
  ["all", "全部记录"],
  ["active", "等待或运行中"],
  ["waiting", "等待"],
  ["running", "运行中"],
  ["match", "当时一致"],
  ["mismatch", "异常"],
  ["unconfirmed", "未知/未确认"],
  ["stale", "已失效"],
  ["cancelled", "已取消"],
  ["expired", "已过期"],
] as const;

function newRequestKey(): string {
  const raw =
    typeof crypto !== "undefined" && "randomUUID" in crypto
      ? crypto.randomUUID()
      : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return raw.replace(/[^A-Za-z0-9_.:-]/g, "").slice(0, 80);
}

function roleLabel(role: string): string {
  return role === "current" ? "当前版本" : "候选版本";
}

function shortVersion(value: string): string {
  return value.length > 14 ? `${value.slice(0, 12)}…` : value;
}

function actionBadge(action: string): { label: string; tone: "success" | "info" | "warn" | "danger" | "neutral" } {
  if (action === "create") return { label: "将新建检查", tone: "info" };
  if (action === "reuse") return { label: "复用进行中的检查", tone: "success" };
  return { label: "不可检查", tone: "danger" };
}

export function RemoteProbePreviewDialog({
  open,
  onClose,
  libraryId,
  targets,
  onSubmitted,
}: {
  open: boolean;
  onClose: () => void;
  libraryId: number;
  targets: ProbeTarget[];
  onSubmitted: (batch: ProbeBatch) => void;
}) {
  const [requestKey, setRequestKey] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState("");
  const signature = targets.map((target) => target.key).join("|");

  useEffect(() => {
    if (!open) return;
    setRequestKey(newRequestKey());
    setSubmitting(false);
    setSubmitError("");
  }, [open, libraryId, signature]);

  const preview = useQuery({
    queryKey: ["library-remote-probe-preview", libraryId, signature],
    queryFn: ({ signal }) =>
      api<ProbePreview>(`/api/library/libraries/${libraryId}/remote-probes/preview`, {
        method: "POST",
        json: {
          targets: targets.map((target) => ({
            file_id: target.file_id,
            version_uuid: target.version_uuid,
            target_role: target.target_role,
          })),
        },
        signal,
      }),
    enabled: open && Boolean(libraryId) && targets.length > 0,
    retry: false,
    staleTime: 0,
  });

  const data = preview.data;
  const blocked = data?.items.filter((item) => !item.eligible).length ?? 0;
  const canSubmit = Boolean(
    open && data && data.items.length > 0 && blocked === 0 && requestKey && !submitting,
  );

  async function submit() {
    if (!canSubmit || !data) return;
    setSubmitting(true);
    setSubmitError("");
    try {
      const batch = await api<ProbeBatch>(`/api/library/libraries/${libraryId}/remote-probes/batches`, {
        method: "POST",
        json: {
          request_key: requestKey,
          targets: data.items.map((item) => ({
            file_id: item.file_id,
            version_uuid: item.version_uuid,
            target_role: item.target_role,
            binding: item.binding,
          })),
        },
      });
      toast.success(
        batch.created ? `已加入检查队列：新建 ${batch.created_count} 项` : "已复用原有检查批次",
        {
          description:
            batch.reused_count > 0
              ? `复用 ${batch.reused_count} 项等待或运行中的检查；不会重复发起。`
              : "检查会避开上传/校验任务，并遵守账号限流与暂停状态。",
        },
      );
      onSubmitted(batch);
    } catch (err) {
      setSubmitError(errorMessage(err));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <Dialog
      open={open}
      onClose={onClose}
      title="预览并确认远端元数据检查"
      description="仅校验精确版本、分片绑定与队列容量；确认后才会加入队列。不下载媒体，不改变归档或清理状态。"
      size="lg"
      footer={
        <>
          <p className="mr-auto hidden text-[11px] text-fg-muted sm:block">
            {data
              ? blocked > 0
                ? `有 ${blocked} 个目标不可检查，请返回移除后重新预览。`
                : `共 ${data.targets} 个目标 · ${data.total_parts} 个分片`
              : "确认前不会写入队列"}
          </p>
          <Button variant="ghost" onClick={onClose}>
            取消
          </Button>
          <Button loading={submitting} disabled={!canSubmit} onClick={() => void submit()}>
            确认加入检查队列
          </Button>
        </>
      }
    >
      {preview.isLoading ? (
        <p className="py-6 text-center text-sm text-fg-muted">正在校验精确版本与分片绑定…</p>
      ) : preview.error ? (
        <ErrorState message={errorMessage(preview.error)} onRetry={() => void preview.refetch()} />
      ) : data ? (
        <div className="space-y-3">
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            {[
              ["目标", data.targets],
              ["分片", data.total_parts],
              ["新建", data.new_targets],
              ["复用", data.reused_targets],
            ].map(([label, value]) => (
              <div key={String(label)} className="rounded-control border border-line bg-surface-2/40 px-2.5 py-2">
                <p className="text-[11px] text-fg-muted">{label}</p>
                <p className="mt-0.5 text-lg font-semibold text-fg">{value}</p>
              </div>
            ))}
          </div>

          {blocked > 0 ? (
            <p className="rounded-control border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-danger" role="alert">
              有 {blocked} 个目标当前不可检查。原因保留在下方，不会静默移除或自动换成其他版本。
            </p>
          ) : null}

          <ul className="space-y-2">
            {data.items.map((item) => {
              const badge = actionBadge(item.action);
              return (
                <li key={`${item.file_id}:${item.version_uuid}:${item.target_role}`} className="rounded-control border border-line p-3">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0">
                      <p className="break-words text-sm font-medium text-fg">
                        {item.file_name || `文件 #${item.file_id}`}
                      </p>
                      {item.rel_path ? (
                        <p className="break-all text-[11px] text-fg-muted">{item.rel_path}</p>
                      ) : null}
                    </div>
                    <Badge tone={badge.tone}>{badge.label}</Badge>
                  </div>
                  <p className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-fg-muted">
                    <Badge tone={item.target_role === "current" ? "primary" : "neutral"}>
                      {roleLabel(item.target_role)}
                    </Badge>
                    <span className="break-all font-mono">{shortVersion(item.version_uuid)}</span>
                    <span>· {item.total_parts} 个分片</span>
                  </p>
                  {item.reason ? (
                    <p className={`mt-1 break-words text-[11px] ${item.eligible ? "text-fg-muted" : "text-danger"}`}>
                      {item.reason}
                    </p>
                  ) : null}
                  {item.latest_probe ? (
                    <p className="mt-1 break-words text-[11px] text-fg-muted">
                      上次记录：{probeStateLabel(item.latest_probe)} · {probeSummaryText(item.latest_probe)}
                      {item.latest_probe.finished_at ? ` · ${fmtDate(item.latest_probe.finished_at)}` : ""}
                    </p>
                  ) : (
                    <p className="mt-1 text-[11px] text-fg-muted">尚无检查记录。</p>
                  )}
                </li>
              );
            })}
          </ul>
          {submitError ? (
            <p className="break-words text-xs text-danger" role="alert">
              {submitError}
            </p>
          ) : null}
        </div>
      ) : null}
    </Dialog>
  );
}

export function RemoteProbeQueueDialog({
  open,
  onClose,
  libraryId,
  onOpenVersion,
}: {
  open: boolean;
  onClose: () => void;
  libraryId: number;
  onOpenVersion: (fileId: number, versionUuid: string, role: ProbeTargetRole) => void;
}) {
  const client = useQueryClient();
  const [status, setStatus] = useState("all");
  const [q, setQ] = useState("");
  const [offset, setOffset] = useState(0);
  const [busyProbeId, setBusyProbeId] = useState<number | null>(null);
  const [busyBatch, setBusyBatch] = useState("");
  const [actionError, setActionError] = useState("");
  const limit = 25;

  useEffect(() => {
    if (!open) return;
    setStatus("all");
    setQ("");
    setOffset(0);
    setActionError("");
  }, [open, libraryId]);

  const queue = useQuery({
    queryKey: ["library-remote-probe-queue", libraryId, status, q, offset],
    queryFn: ({ signal }) =>
      api<ProbeList>(`/api/library/libraries/${libraryId}/remote-probes`, {
        query: { status, q, limit, offset },
        signal,
      }),
    enabled: open && Boolean(libraryId),
    retry: false,
    refetchInterval: (query) => (query.state.data?.summary.active ? 3000 : false),
  });

  async function refreshAll() {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["library-remote-probe-queue", libraryId] }),
      client.invalidateQueries({ queryKey: ["library-remote-probe-lookup"] }),
      client.invalidateQueries({ queryKey: ["library-remote-probe"] }),
    ]);
  }

  async function cancelOne(probe: RemoteProbe) {
    setBusyProbeId(probe.id);
    setActionError("");
    try {
      await api<RemoteProbe>(`/api/library/libraries/${libraryId}/remote-probes/${probe.id}/cancel`, {
        method: "POST",
        json: { reason: "" },
      });
      toast.success("已取消排队中的检查", { description: "尚未开始的检查不会访问 Telegram。" });
      await refreshAll();
    } catch (err) {
      setActionError(errorMessage(err));
    } finally {
      setBusyProbeId(null);
    }
  }

  async function cancelBatch(batchId: string) {
    setBusyBatch(batchId);
    setActionError("");
    try {
      const result = await api<{
        batch_id: string;
        cancelled: number;
        expired: number;
        running: number;
        already: number;
      }>(`/api/library/libraries/${libraryId}/remote-probes/batches/${encodeURIComponent(batchId)}/cancel`, {
        method: "POST",
        json: { reason: "" },
      });
      toast.success(`已取消 ${result.cancelled} 项尚未开始的检查`, {
        description: result.running > 0 ? `${result.running} 项已在运行，未被打断。` : "运行中的检查不会被取消。",
      });
      await refreshAll();
    } catch (err) {
      setActionError(errorMessage(err));
    } finally {
      setBusyBatch("");
    }
  }

  const data = queue.data;
  const summary = data?.summary;
  const total = data?.pagination.total ?? 0;
  const hasMore = data?.pagination.has_more ?? false;

  return (
    <Dialog
      open={open}
      onClose={onClose}
      title="远端元数据检查队列与记录"
      description="这里只读取数据库中持久化的检查记录，不会访问 Telegram。结果仅描述远端元数据，不代表内容完整、可播放或可删除。"
      size="xl"
      footer={
        <>
          <p className="mr-auto text-[11px] text-fg-muted">
            共 {total} 条{summary?.active ? ` · ${summary.active} 项等待或运行中` : ""}
          </p>
          <Button variant="ghost" onClick={onClose}>
            关闭
          </Button>
        </>
      }
    >
      <div className="space-y-3">
        <div className="flex flex-wrap items-center gap-2">
          <Select
            aria-label="筛选检查状态"
            className="w-auto min-w-[9rem]"
            value={status}
            onChange={(event) => {
              setStatus(event.target.value);
              setOffset(0);
            }}
          >
            {STATUS_OPTIONS.map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </Select>
          <Input
            aria-label="搜索检查记录"
            className="min-w-[12rem] flex-1"
            placeholder="搜索文件、路径、版本、批次或请求人"
            value={q}
            onChange={(event) => {
              setQ(event.target.value);
              setOffset(0);
            }}
          />
          <Button
            size="sm"
            variant="secondary"
            className="h-9"
            loading={queue.isFetching}
            onClick={() => void refreshAll()}
          >
            <RefreshCw className="h-3.5 w-3.5" />
            刷新
          </Button>
        </div>

        {summary ? (
          <div className="grid grid-cols-3 gap-2 sm:grid-cols-5">
            {[
              ["全部", summary.total],
              ["等待", summary.waiting],
              ["运行中", summary.running],
              ["当时一致", summary.match],
              ["异常", summary.mismatch],
              ["未确认", summary.unconfirmed],
              ["已失效", summary.stale],
              ["已取消", summary.cancelled],
              ["已过期", summary.expired],
            ].map(([label, value]) => (
              <div key={String(label)} className="rounded-control border border-line bg-surface-2/40 px-2 py-1.5">
                <p className="text-[11px] text-fg-muted">{label}</p>
                <p className="text-base font-semibold text-fg">{value}</p>
              </div>
            ))}
          </div>
        ) : null}

        {actionError ? (
          <p className="break-words text-xs text-danger" role="alert">
            {actionError}
          </p>
        ) : null}

        {queue.isLoading ? (
          <p className="py-8 text-center text-sm text-fg-muted">正在读取检查队列…</p>
        ) : queue.error ? (
          <ErrorState message={errorMessage(queue.error)} onRetry={() => void queue.refetch()} />
        ) : data && data.items.length === 0 ? (
          <EmptyState
            icon={ListChecks}
            title="没有符合条件的检查记录"
            description="在归档异常中勾选精确版本并预览确认后，检查会出现在这里。"
            compact
          />
        ) : data ? (
          <ul className="space-y-2">
            {data.items.map((probe) => {
              const bucket = probeBucket(probe);
              const pct =
                probe.total_parts > 0
                  ? Math.round((probe.checked_parts / probe.total_parts) * 100)
                  : 0;
              const role = probe.target_role === "current" ? "current" : "candidate";
              return (
                <li key={probe.id} className="rounded-control border border-line p-3">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0">
                      <p className="break-words text-sm font-medium text-fg">
                        {probe.file_name || `文件 #${probe.file_id}`}
                      </p>
                      {probe.rel_path ? (
                        <p className="break-all text-[11px] text-fg-muted">{probe.rel_path}</p>
                      ) : null}
                      <p className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px] text-fg-muted">
                        <Badge tone={role === "current" ? "primary" : "neutral"}>{roleLabel(probe.target_role)}</Badge>
                        <span className="break-all font-mono">{shortVersion(probe.version_uuid)}</span>
                        {probe.batch_id ? <span>· 批次 {shortVersion(probe.batch_id)}</span> : null}
                      </p>
                    </div>
                    <Badge tone={probeTone(probe)}>{probeStateLabel(probe)}</Badge>
                  </div>

                  <p className="mt-1.5 break-words text-xs text-fg">{probeResultText(probe)}</p>

                  <div className="mt-1.5 flex items-center gap-2">
                    <ProgressBar
                      value={pct}
                      tone={bucketTone(bucket)}
                      height={5}
                      className="min-w-0 flex-1"
                    />
                    <span className="shrink-0 text-[11px] text-fg-muted">
                      {probe.checked_parts}/{probe.total_parts} 分片
                    </span>
                  </div>

                  {bucket === "waiting" && probe.wait_reason ? (
                    <p className="mt-1.5 break-words text-[11px] text-fg-muted">
                      {probe.wait_reason}
                      {probe.queue_position != null ? ` · 队列第 ${probe.queue_position} 位` : ""}
                    </p>
                  ) : null}
                  {probe.expires_at && (probe.state === "queued" || bucket === "expired") ? (
                    <p className="mt-1 text-[11px] text-fg-muted">排队有效期至 {fmtDate(probe.expires_at)}</p>
                  ) : null}
                  {probe.state === "cancelled" ? (
                    <p className="mt-1 break-words text-[11px] text-fg-muted">
                      由 {probe.cancelled_by || probe.requested_by || "维护人"} 取消
                      {probe.cancel_reason ? `：${probe.cancel_reason}` : ""}
                    </p>
                  ) : null}
                  <p className="mt-1 break-words text-[11px] text-fg-muted">
                    {fmtDate(probe.finished_at || probe.started_at || probe.created_at)}
                    {probe.requested_by ? ` · ${probe.requested_by}` : ""}
                    {probe.failed_part != null ? ` · 第 ${probe.failed_part + 1} 片失败` : ""}
                    {probe.retry_after_seconds != null
                      ? ` · Telegram 要求等待 ${probe.retry_after_seconds}s`
                      : ""}
                  </p>
                  {probe.detail ? (
                    <p className="mt-1 break-words text-[11px] text-fg-muted">{probe.detail}</p>
                  ) : null}
                  {probe.applicability && probe.applicability !== "as_of" ? (
                    <p className="mt-1 text-[11px] text-warn">
                      历史结果仅作记录保留，不能视为当前版本的通过结论。
                    </p>
                  ) : null}

                  <div className="mt-2 flex flex-wrap items-center gap-1.5">
                    {probe.can_cancel ? (
                      <Button
                        size="sm"
                        variant="secondary"
                        className="h-9"
                        loading={busyProbeId === probe.id}
                        disabled={busyProbeId !== null || Boolean(busyBatch)}
                        onClick={() => void cancelOne(probe)}
                      >
                        取消排队
                      </Button>
                    ) : null}
                    {probe.batch_id && probe.state === "queued" && probe.can_cancel ? (
                      <Button
                        size="sm"
                        variant="ghost"
                        className="h-9"
                        loading={busyBatch === probe.batch_id}
                        disabled={Boolean(busyBatch) || busyProbeId !== null}
                        onClick={() => void cancelBatch(probe.batch_id ?? "")}
                      >
                        取消本批未开始
                      </Button>
                    ) : null}
                    <Button
                      size="sm"
                      variant="ghost"
                      className="h-9"
                      onClick={() => onOpenVersion(probe.file_id, probe.version_uuid, role)}
                    >
                      打开精确版本
                    </Button>
                  </div>
                </li>
              );
            })}
          </ul>
        ) : null}

        {data && (offset > 0 || hasMore) ? (
          <div className="flex items-center justify-between gap-2">
            <Button
              size="sm"
              variant="secondary"
              disabled={offset <= 0}
              onClick={() => setOffset(Math.max(0, offset - limit))}
            >
              上一页
            </Button>
            <span className="text-[11px] text-fg-muted">
              第 {Math.floor(offset / limit) + 1} 页 · 共 {total} 条
            </span>
            <Button
              size="sm"
              variant="secondary"
              disabled={!hasMore}
              onClick={() => setOffset(offset + limit)}
            >
              下一页
            </Button>
          </div>
        ) : null}
      </div>
    </Dialog>
  );
}
