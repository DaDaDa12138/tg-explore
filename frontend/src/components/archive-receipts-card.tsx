import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router";
import { Archive, ChevronRight } from "lucide-react";
import { useLibraryArchiveReceipts } from "../data/queries";
import type { LibraryArchiveItem, LibraryArchiveSource } from "../types";
import { Badge, type Tone } from "./ui/badge";
import { Card, CardBody, CardHeader } from "./ui/card";
import { fmtAgo, fmtBytes, fmtDate, fmtNumber } from "../lib/format";

const ARCHIVE_LABEL: Record<string, string> = {
  waiting: "等待归档",
  queued: "已入队",
  scanning: "扫描中",
  uploading: "上传中",
  paused: "已暂停",
  verifying: "校验中",
  waiting_manifest: "等待 manifest",
  manifest_failed: "manifest 失败",
  manifest_unknown: "manifest 未知",
  waiting_cleanup: "待清理",
  complete: "清理完成",
  retained: "按任务快照保留",
  cleanup_failed: "清理失败",
  failed: "任务失败",
  cancelled: "已取消",
  partial: "部分清理",
  historical_unknown: "历史策略未知",
  unknown: "状态未知",
  no_source: "无来源",
  empty: "无文件",
  mixed: "状态混合",
};

const ARCHIVE_TONE: Record<string, Tone> = {
  queued: "info",
  scanning: "info",
  uploading: "info",
  paused: "warn",
  verifying: "info",
  waiting_manifest: "info",
  manifest_failed: "danger",
  manifest_unknown: "warn",
  waiting_cleanup: "info",
  complete: "success",
  retained: "neutral",
  cleanup_failed: "danger",
  failed: "danger",
  cancelled: "neutral",
  partial: "warn",
  historical_unknown: "warn",
  unknown: "warn",
  no_source: "neutral",
  empty: "neutral",
  mixed: "warn",
};

const CATEGORY_LABEL: Record<string, string> = {
  fail: "失败媒体",
  finish: "完成目录",
  other: "其他来源",
  unknown: "来源未知",
};

const CATEGORY_OPTIONS = ["all", "fail", "finish", "other", "unknown"] as const;

function sourceCategoryLabel(category: string): string {
  return CATEGORY_LABEL[category] ?? "来源未知";
}

function receiptTone(state: string): Tone {
  return ARCHIVE_TONE[state] ?? "warn";
}

function pendingLabel(source: Pick<LibraryArchiveSource, "pending_state" | "pending_files" | "pending_bytes" | "pending_complete">): string {
  const files = source.pending_files ?? 0;
  const bytes = source.pending_bytes ?? 0;
  if (source.pending_state === "complete" || (source.pending_state === "known" && source.pending_complete !== false)) {
    return `${fmtNumber(files)} 个 · ${fmtBytes(bytes)}`;
  }
  if (source.pending_state === "partial" || source.pending_state === "truncated") {
    return `≥${fmtNumber(files)} 个 · ≥${fmtBytes(bytes)}`;
  }
  if (source.pending_state === "no-source" || source.pending_state === "not-applicable") return "不适用";
  return "未知";
}

function JobReceipt({ item }: { item: LibraryArchiveItem }) {
  const { job } = item;
  const cleanup = job.cleanup;
  return (
    <details className="group min-w-0 rounded-control border border-line/60 bg-surface px-2.5 py-2 text-xs">
      <summary className="flex cursor-pointer list-none flex-wrap items-center gap-x-2 gap-y-1">
        <ChevronRight className="h-3.5 w-3.5 shrink-0 text-fg-muted transition-transform group-open:rotate-90" aria-hidden />
        <span className="font-mono text-xs text-fg-muted">job #{job.id}</span>
        <Badge tone={receiptTone(item.archive_state)}>
          {ARCHIVE_LABEL[item.archive_state] ?? "状态未知"}
        </Badge>
        <span className="min-w-0 break-words text-fg-muted">
          {item.source_label ?? `自动源 #${item.source_id}`}
        </span>
        <span className="ml-auto text-fg-muted">
          {job.created_at ? fmtDate(job.created_at) : "时间未知"} · {fmtBytes(job.bytes_done)}
        </span>
      </summary>
      <dl className="mt-2 space-y-1.5 border-t border-line/60 pt-2 text-xs leading-relaxed">
        <div className="flex flex-wrap gap-x-2">
          <dt className="shrink-0 text-fg-subtle">来源</dt>
          <dd className="min-w-0 break-words text-fg-muted">
            {item.source_label ?? `自动源 #${item.source_id}`} · {sourceCategoryLabel(item.source_category)}
            {item.source_exists ? "" : " · 当前已删除"}
          </dd>
        </div>
        <div className="flex flex-wrap gap-x-2">
          <dt className="shrink-0 text-fg-subtle">归档任务</dt>
          <dd className="min-w-0 break-words text-fg-muted">
            {job.status} · {job.done}/{job.total} 个 · 失败 {job.failed} · 字节 {fmtBytes(job.bytes_done)} / {fmtBytes(job.bytes_total)}
          </dd>
        </div>
        <div className="flex flex-wrap gap-x-2">
          <dt className="shrink-0 text-fg-subtle">manifest</dt>
          <dd className="min-w-0 break-words text-fg-muted">
            {job.manifest_state_effective}
            {job.manifest_message_id ? ` · 消息 #${job.manifest_message_id}` : " · 无消息 ID"}
          </dd>
        </div>
        <div className="flex flex-wrap gap-x-2">
          <dt className="shrink-0 text-fg-subtle">清理回执</dt>
          <dd className="min-w-0 break-words text-fg-muted">
            已删除 {cleanup.deleted}/{cleanup.total} · 待清理 {cleanup.waiting_cleanup} · 待校验 {cleanup.waiting_verification} · 失败 {cleanup.failed}
            {cleanup.retained ? ` · 按快照保留 ${cleanup.retained}` : ""}
            {cleanup.policy_unknown ? ` · 历史策略未知 ${cleanup.policy_unknown}` : ""}
            {cleanup.unknown ? ` · 来源未知 ${cleanup.unknown}` : ""}
            {cleanup.no_source ? ` · 无来源 ${cleanup.no_source}` : ""}
          </dd>
        </div>
        <div className="flex flex-wrap gap-x-2">
          <dt className="shrink-0 text-fg-subtle">当前状态</dt>
          <dd className="min-w-0 break-words text-fg-muted">
            {ARCHIVE_LABEL[item.archive_state] ?? "状态未知"}
            {item.state_reason ? ` · ${item.state_reason}` : ""}
          </dd>
        </div>
        <div className="flex flex-wrap gap-x-2">
          <dt className="shrink-0 text-fg-subtle">合法入口</dt>
          <dd className="min-w-0 break-words">
            <Link
              className="underline decoration-line underline-offset-2 hover:text-fg"
              to={`/library?job=${job.id}`}
            >
              查看真实任务历史 #{job.id}
            </Link>
          </dd>
        </div>
      </dl>
    </details>
  );
}

function ArchiveDetails({ libraryId }: { libraryId: number | null }) {
  const [category, setCategory] = useState<string>("fail");
  const [sourceId, setSourceId] = useState<number | null>(null);
  const [hours, setHours] = useState(168);
  const [anchors, setAnchors] = useState<Array<number | null>>([null]);
  const anchorId = anchors[anchors.length - 1] ?? null;
  const query = useLibraryArchiveReceipts({
    libraryId,
    category: category === "all" ? undefined : category,
    sourceId,
    hours,
    anchorId,
  });
  const payload = query.data ?? null;
  const sources = useMemo(() => payload?.sources ?? [], [payload]);
  const failSources = useMemo(() => sources.filter((source) => source.category === "fail"), [sources]);
  const items = payload?.items ?? [];

  useEffect(() => {
    if (sourceId !== null && !sources.some((source) => source.id === sourceId)) {
      setSourceId(null);
    }
  }, [sources, sourceId]);

  return (
    <div className="space-y-3 border-t border-line/70 px-3 py-3">
      <div className="flex flex-wrap items-center gap-2">
        <label className="flex items-center gap-1.5 text-xs text-fg-muted">
          类别
          <select
            aria-label="归档来源类别"
            className="rounded-control border border-line bg-surface px-2 py-1 text-xs text-fg"
            value={category}
            onChange={(event) => {
              setCategory(event.target.value);
              setSourceId(null);
              setAnchors([null]);
            }}
          >
            {CATEGORY_OPTIONS.map((key) => (
              <option key={key} value={key}>
                {key === "all" ? "全部来源" : sourceCategoryLabel(key)}
              </option>
            ))}
          </select>
        </label>
        <label className="flex items-center gap-1.5 text-xs text-fg-muted">
          来源
          <select
            aria-label="归档来源"
            className="max-w-52 rounded-control border border-line bg-surface px-2 py-1 text-xs text-fg"
            value={sourceId ?? ""}
            onChange={(event) => {
              setSourceId(event.target.value ? Number(event.target.value) : null);
              setAnchors([null]);
            }}
          >
            <option value="">全部来源</option>
            {sources
              .filter((source) => category === "all" || source.category === category)
              .map((source) => (
                <option key={source.id} value={source.id}>
                  {source.label} · #{source.id}
                </option>
              ))}
          </select>
        </label>
        <label className="flex items-center gap-1.5 text-xs text-fg-muted">
          时间
          <select
            aria-label="归档时间范围"
            className="rounded-control border border-line bg-surface px-2 py-1 text-xs text-fg"
            value={hours}
            onChange={(event) => {
              setHours(Number(event.target.value));
              setAnchors([null]);
            }}
          >
            <option value={24}>近 24 小时</option>
            <option value={168}>近 7 天</option>
            <option value={720}>近 30 天</option>
          </select>
        </label>
        <span className="ml-auto text-xs text-fg-subtle">
          {payload?.generated_at ? `采样 ${fmtAgo(payload.generated_at)}` : "尚未采样"}
        </span>
      </div>

      <div className="space-y-1.5">
        {failSources.length === 0 ? (
          <p className="break-words text-xs text-fg-muted">当前媒体库没有配置失败媒体来源；本地待归档数量未知。</p>
        ) : (
          failSources.map((source) => (
            <div key={source.id} className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-control border border-line/60 px-2.5 py-2 text-xs">
              <span className="min-w-0 break-words font-medium text-fg">{source.label}</span>
              <Badge tone={source.enabled ? "success" : "neutral"}>{source.enabled ? "监听中" : "已停用"}</Badge>
              <span className="text-fg-muted">完成判定 {source.completion_mode}</span>
              <span className="text-fg-muted">
                本地待归档 {pendingLabel(source)}
              </span>
              {source.queued_files ? (
                <span className="text-fg-subtle">已入队 {fmtNumber(source.queued_files)} 个 · {fmtBytes(source.queued_bytes ?? 0)}</span>
              ) : null}
              {source.last_error ? <Badge tone="warn">最近有错误</Badge> : null}
            </div>
          ))
        )}
      </div>

      {payload?.pending_scan ? (
        <p className="break-words text-[11px] leading-relaxed text-fg-subtle">
          扫描 {payload.pending_scan.state} · 目录项 {fmtNumber(payload.pending_scan.entries_seen)}/{fmtNumber(payload.pending_scan.entry_budget)} · 来源 {payload.pending_scan.sources_scanned}/{payload.pending_scan.source_limit}
          {payload.pending_scan.sources_skipped ? ` · 跳过 ${payload.pending_scan.sources_skipped}` : ""}
          {payload.pending_scan.cache_hits ? ` · 缓存 ${payload.pending_scan.cache_hits}` : ""}
          {payload.pending_scan.truncated ? " · 已达预算，数量为下限" : ""}
        </p>
      ) : null}

      {query.isError ? (
        <p className="break-words text-xs text-fg-muted">刷新失败，显示上次成功读取的回执；当前筛选结果可能已过期。</p>
      ) : null}
      {payload && payload.pending_unknown ? (
        <p className="break-words text-xs text-fg-muted">
          本地待归档统计不完整；未知部分不按 0 处理。
        </p>
      ) : null}

      {items.length === 0 ? (
        <p className="break-words text-xs text-fg-muted">
          {payload ? "当前筛选下没有归档回执；可放宽来源或时间范围。" : "尚未读取到归档回执。"}
        </p>
      ) : (
        <div className="space-y-2">
          {items.map((item) => (
            <JobReceipt key={item.job.id} item={item} />
          ))}
        </div>
      )}
      {payload ? (
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-fg-muted">
          <span>
            本页 {fmtNumber(payload.shown)} 条 · 共 {fmtNumber(payload.total)} 条 · 第 {anchors.length} 页
          </span>
          <span className="flex items-center gap-1.5">
            <button
              type="button"
              className="rounded-control border border-line px-2 py-1 text-xs disabled:opacity-40"
              disabled={anchors.length <= 1}
              onClick={() => setAnchors((current) => (current.length > 1 ? current.slice(0, -1) : current))}
            >
              上一页
            </button>
            <button
              type="button"
              className="rounded-control border border-line px-2 py-1 text-xs disabled:opacity-40"
              disabled={!payload.has_more || payload.next_anchor_id == null}
              onClick={() => {
                if (payload.next_anchor_id != null) setAnchors((current) => [...current, payload.next_anchor_id ?? null]);
              }}
            >
              下一页
            </button>
          </span>
        </div>
      ) : null}
      <p className="break-words text-xs leading-relaxed text-fg-subtle">
        归档成功不等于元数据恢复。归档字节是任务记录，清理计数来自文件记录；实际物理空间释放未独立证明时按未知处理。历史策略无快照的记录不按当前配置重解释。
      </p>
      <p className="break-words text-xs leading-relaxed text-fg-subtle">
        只读回执。需要修改自动上传源时，请前往{" "}
        <Link className="underline decoration-line underline-offset-2 hover:text-fg" to="/library#watch-sources">
          自动上传源配置
        </Link>
        。
      </p>
    </div>
  );
}

export function ArchiveReceiptsCard({ libraryId }: { libraryId: number | null }) {
  const [open, setOpen] = useState(false);
  const query = useLibraryArchiveReceipts({ libraryId, category: "fail", hours: 168 });
  const payload = query.data;
  const pending = payload ? pendingLabel(payload) : "未知";
  const error = query.isError;
  return (
    <Card id="archive-receipts" data-testid="archive-receipts-card">
      <CardHeader
        icon={Archive}
        title="失败媒体归档"
        description="失败媒体上传到 Telegram 媒体库后的校验、manifest 与本地清理回执；只读。"
        actions={
          <span className="flex flex-wrap items-center gap-1.5">
            <Badge tone={error ? "warn" : "neutral"}>
              本地待归档 {pending}
            </Badge>
            {error ? <Badge tone="warn">刷新失败</Badge> : null}
          </span>
        }
      />
      <CardBody className="p-0">
        <details
          open={open}
          onToggle={(event) => setOpen(event.currentTarget.open)}
          className="group"
        >
          <summary className="flex cursor-pointer list-none flex-wrap items-center gap-2 px-4 py-3 text-sm font-medium text-fg">
            <ChevronRight className="h-4 w-4 shrink-0 text-fg-muted transition-transform group-open:rotate-90" aria-hidden />
            查看失败媒体归档回执
            <span className="ml-auto text-xs font-normal text-fg-muted">
              {payload ? `最近 ${fmtNumber(payload.total)} 条` : "未读取"}
            </span>
          </summary>
          {libraryId ? (
            <ArchiveDetails libraryId={libraryId} />
          ) : (
            <p className="border-t border-line/70 px-4 py-3 text-xs text-fg-muted">请先选择媒体库。</p>
          )}
        </details>
      </CardBody>
    </Card>
  );
}
