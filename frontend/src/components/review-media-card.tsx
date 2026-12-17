import { useEffect, useMemo, useState, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router";
import { ChevronRight, ShieldAlert } from "lucide-react";
import { useRuntimeSummary } from "../data/queries";
import { Badge, type Tone } from "./ui/badge";
import { Card, CardBody, CardHeader } from "./ui/card";
import { fmtAgo, fmtBytes, fmtDate, fmtNumber } from "../lib/format";

type RuntimeData = NonNullable<NonNullable<import("../types").RuntimeSummary["data"]>>;
type Review = NonNullable<RuntimeData["review"]>;
type ReviewItem = NonNullable<Review["items"]>[number];

type ReviewBadgeStatus = Review["status"] | "stale" | "invalid" | "disconnected";

const REVIEW_INTEGRITY: Record<ReviewBadgeStatus, { label: string; tone: Tone }> = {
  fresh: { label: "完整", tone: "success" },
  partial: { label: "部分可用", tone: "warn" },
  stale: { label: "完整", tone: "success" },
  invalid: { label: "完整性未知", tone: "warn" },
  unavailable: { label: "尚未生成", tone: "neutral" },
  disconnected: { label: "完整性未知", tone: "warn" },
};

const REVIEW_FRESHNESS: Record<ReviewBadgeStatus, { label: string; tone: Tone }> = {
  fresh: { label: "采样正常", tone: "success" },
  partial: { label: "采样正常", tone: "success" },
  stale: { label: "数据已过期", tone: "warn" },
  invalid: { label: "快照不可用", tone: "warn" },
  unavailable: { label: "尚未生成", tone: "neutral" },
  disconnected: { label: "刷新失败", tone: "warn" },
};

const CATEGORY_LABEL: Record<string, string> = {
  metadata_missing: "元数据缺失",
  organize_failed: "整理失败",
  processing: "处理中",
  failed_other: "其他失败",
  unknown: "原因未定",
};

const CATEGORY_ORDER = ["metadata_missing", "organize_failed", "processing", "failed_other", "unknown"];

const CHAIN_LABEL: Record<string, string> = {
  metadata_missing: "元数据缺失",
  organize_failed: "整理失败",
  processing: "处理中",
  failed_other: "其他失败",
  organize_done: "整理已完成",
  scrape_done_only: "仅抓取完成",
  ambiguous: "任务链不唯一",
  unknown: "状态未定",
  none: "无任务证据",
};

const EVIDENCE_LABEL: Record<string, string> = {
  "task-chain": "任务链已关联",
  "code-only": "仅编号线索，未采用",
  ambiguous: "任务链不唯一",
  none: "无任务证据",
};

const RECOVERY_LABEL: Record<string, string> = {
  "requires-metadata-source": "需要补充可靠元数据来源",
  "requires-source-investigation": "需要先排查源任务失败原因",
  "requires-organize-diagnosis": "需要先诊断整理失败",
  "wait-for-task": "任务仍在处理，先等待",
  "insufficient-evidence": "证据不足，保持未知",
  "verify-source-cleanup": "先核对源文件与清理回执",
};

function duration(seconds?: number | null): string {
  if (seconds === null || seconds === undefined) return "—";
  const value = Math.max(0, Math.floor(seconds));
  const days = Math.floor(value / 86400);
  const hours = Math.floor((value % 86400) / 3600);
  if (days > 0) return `${days} 天 ${hours} 小时`;
  const minutes = Math.floor((value % 3600) / 60);
  if (hours > 0) return `${hours} 小时 ${minutes} 分`;
  return `${minutes} 分钟`;
}

function stamp(value?: number | null): string {
  if (value === null || value === undefined) return "—";
  const iso = new Date(value * 1000).toISOString();
  return `${fmtDate(iso)} · ${fmtAgo(iso)}`;
}

function categoryTone(category?: string | null): Tone {
  return category === "metadata_missing" || category === "organize_failed" || category === "processing"
    ? "warn"
    : "neutral";
}

function DiagnosticRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="grid min-w-0 grid-cols-1 gap-0.5 sm:grid-cols-[8rem_minmax(0,1fr)] sm:gap-x-3">
      <dt className="text-fg-subtle">{label}</dt>
      <dd className="min-w-0 break-words text-fg-muted">{children}</dd>
    </div>
  );
}

function ReviewItemDetails({ item, complete }: { item: ReviewItem; complete?: boolean | null }) {
  const category = item.category ?? "unknown";
  const taskLabel = item.task_id
    ? `#${item.task_id} · ${item.task_type ?? "任务"} · ${item.task_status ?? "状态未知"}`
    : "未关联任务";
  const recovery = item.recovery_condition ?? "insufficient-evidence";
  const retained =
    item.source_retained === true
      ? "当次扫描时源文件可见"
      : item.source_retained === false
        ? "当次扫描未见源文件（可能已清理）"
        : "当次源文件状态未知";
  const cleanup =
    item.cleanup_confirmed === true
      ? "已确认清理"
      : item.cleanup_confirmed === false
        ? "未确认清理"
        : "清理状态未知";
  return (
    <div className="mt-2 border-t border-line/60 pt-2">
      <dl className="space-y-1.5 text-xs leading-relaxed">
        <DiagnosticRow label="可信身份">
          <span className="font-mono">{item.id}</span>
          {" · "}
          {item.identity_verified === true ? "身份已核验" : "脱敏目录 ID；未绑定可操作媒体身份"}
        </DiagnosticRow>
        <DiagnosticRow label="来源任务">{taskLabel}</DiagnosticRow>
        <DiagnosticRow label="最新状态">
          {CHAIN_LABEL[item.task_chain_state ?? "none"] ?? "状态未定"}
          {" · "}
          {EVIDENCE_LABEL[item.task_evidence ?? "none"] ?? "无任务证据"}
        </DiagnosticRow>
        <DiagnosticRow label="完整性">
          {complete === false ? "扫描不完整，数量与大小为下限" : "扫描完整"}
        </DiagnosticRow>
        <DiagnosticRow label="失败分类">{CATEGORY_LABEL[category] ?? "原因未定"}</DiagnosticRow>
        <DiagnosticRow label="数据时间">
          任务完成 {stamp(item.task_finished_at)} · 等待 {duration(item.wait_seconds)}
        </DiagnosticRow>
        <DiagnosticRow label="恢复条件">
          {RECOVERY_LABEL[recovery] ?? "证据不足，保持未知"}
          {" · "}
          {item.recovery_available === true ? "需另行授权" : "只读诊断，不提供执行入口"}
        </DiagnosticRow>
        <DiagnosticRow label="预计额外写入">
          {item.extra_write_bytes === null || item.extra_write_bytes === undefined
            ? "未知"
            : fmtBytes(item.extra_write_bytes)}
        </DiagnosticRow>
        <DiagnosticRow label="已有合法入口">
          <Link className="underline decoration-line underline-offset-2 hover:text-fg" to={`/library?review=${item.id}#review-media`}>
            复核项深链
          </Link>
        </DiagnosticRow>
        <DiagnosticRow label="回执">
          仅诊断 · {retained} · {cleanup}
        </DiagnosticRow>
      </dl>
      <p className="mt-2 break-words text-xs text-fg-subtle">
        当前仅展示只读诊断，不提供重试、移动、上传或删除按钮；恢复需要可靠接口与另行授权。
      </p>
    </div>
  );
}

function ReviewDetails({ review }: { review: Review }) {
  const [params] = useSearchParams();
  const deepId = params.get("review");
  const items = useMemo(() => review.items ?? [], [review.items]);
  const total = review.count;
  const shown = review.shown ?? items.length;
  const [filter, setFilter] = useState("all");
  const [expanded, setExpanded] = useState<string | null>(null);
  const [detailsOpen, setDetailsOpen] = useState(false);

  const deepFound = Boolean(deepId && items.some((item) => item.id === deepId));

  useEffect(() => {
    if (!deepId) return;
    setFilter("all");
    setDetailsOpen(true);
    if (!deepFound) {
      setExpanded(null);
      return;
    }
    setExpanded(deepId);
    const timer = window.setTimeout(() => {
      document.getElementById(`review-item-${deepId}`)?.scrollIntoView({ block: "start" });
    }, 120);
    return () => window.clearTimeout(timer);
  }, [deepId, deepFound, items.length]);

  const counts = useMemo(() => {
    const result: Record<string, number> = {};
    for (const item of items) {
      const key = item.category ?? "unknown";
      result[key] = (result[key] ?? 0) + 1;
    }
    return result;
  }, [items]);

  const filters = useMemo(() => {
    const keys = CATEGORY_ORDER.filter((key) => (counts[key] ?? 0) > 0);
    return ["all", ...keys];
  }, [counts]);

  useEffect(() => {
    if (!filters.includes(filter)) setFilter("all");
  }, [filters, filter]);

  const filtered = filter === "all" ? items : items.filter((item) => (item.category ?? "unknown") === filter);

  return (
    <details
      open={detailsOpen}
      onToggle={(event) => setDetailsOpen(event.currentTarget.open)}
      className="group rounded-control border border-line/70 bg-surface-2/25"
    >
      <summary className="flex cursor-pointer list-none items-center gap-2 px-3 py-2.5 text-sm font-medium text-fg">
        <ChevronRight className="h-4 w-4 shrink-0 text-fg-muted transition-transform group-open:rotate-90" aria-hidden />
        查看复核媒体
        <span className="ml-auto text-xs font-normal text-fg-muted">
          显示 {shown === null || shown === undefined ? "—" : fmtNumber(shown)} / 共{" "}
          {total === null || total === undefined ? "—" : fmtNumber(total)}
        </span>
      </summary>
      <div className="border-t border-line/70 px-3 py-3">
        {items.length === 0 ? (
          <p className="text-xs text-fg-muted">当前没有可展示的复核媒体。</p>
        ) : (
          <div className="space-y-2">
            {filters.length > 1 ? (
              <div className="flex flex-wrap gap-1.5" aria-label="按失败分类筛选">
                {filters.map((key) => {
                  const count = key === "all" ? items.length : (counts[key] ?? 0);
                  const active = filter === key;
                  return (
                    <button
                      key={key}
                      type="button"
                      aria-pressed={active}
                      onClick={() => setFilter(key)}
                      className={`rounded-full border px-2.5 py-1 text-xs transition-colors ${
                        active
                          ? "border-fg/60 bg-fg text-bg"
                          : "border-line/70 bg-surface text-fg-muted hover:text-fg"
                      }`}
                    >
                      {key === "all" ? "全部" : CATEGORY_LABEL[key] ?? "原因未定"} {fmtNumber(count)}
                    </button>
                  );
                })}
              </div>
            ) : null}
            <p className="break-words text-xs text-fg-subtle">
              筛选与计数仅基于已展示的 {fmtNumber(items.length)} 项；全量扫描统计见上方分类徽标。
            </p>
            {deepId && !deepFound ? (
              <p className="break-words rounded-control border border-line/70 bg-surface px-2.5 py-2 text-xs text-fg-muted">
                未找到复核项 <span className="font-mono">{deepId}</span>，可能已归档或不在当前扫描范围。
                <Link className="ml-1 underline decoration-line underline-offset-2 hover:text-fg" to="/library?status=done&kind=upload">
                  查看近期归档任务历史
                </Link>
              </p>
            ) : null}
            {filtered.length === 0 ? (
              <p className="text-xs text-fg-muted">当前筛选下没有复核项。</p>
            ) : (
              filtered.map((item) => (
                <details
                  key={item.id}
                  id={`review-item-${item.id}`}
                  open={expanded === item.id}
                  onToggle={(event) => {
                    const open = event.currentTarget.open;
                    setExpanded((current) => (open ? item.id : current === item.id ? null : current));
                  }}
                  className="group min-w-0 scroll-mt-24 rounded-control border border-line/60 bg-surface px-2.5 py-2 text-xs"
                >
                  <summary className="flex cursor-pointer list-none flex-wrap items-center gap-x-2 gap-y-1">
                    <ChevronRight className="h-3.5 w-3.5 shrink-0 text-fg-muted transition-transform group-open:rotate-90" aria-hidden />
                    <span className="min-w-0 break-all font-mono text-xs text-fg-muted">{item.id}</span>
                    <Badge tone={categoryTone(item.category)}>
                      {CATEGORY_LABEL[item.category ?? "unknown"] ?? "原因未定"}
                    </Badge>
                    <span className="text-fg-muted">等待 {duration(item.wait_seconds)}</span>
                    <span className="ml-auto text-fg-muted">
                      视频 {item.files === null || item.files === undefined ? "—" : fmtNumber(item.files)} 个 · 逻辑大小{" "}
                      {item.logical_bytes === null || item.logical_bytes === undefined ? "—" : fmtBytes(item.logical_bytes)}
                    </span>
                  </summary>
                  <ReviewItemDetails item={item} complete={review.complete} />
                </details>
              ))
            )}
            {shown !== null && shown !== undefined && shown < (total ?? 0) ? (
              <p className="break-words text-xs text-fg-subtle">
                仅展示前 {fmtNumber(shown)} 项；其余未展示项不在此处推断分类。
              </p>
            ) : null}
          </div>
        )}
      </div>
    </details>
  );
}

export function ReviewMediaCard() {
  const query = useRuntimeSummary();
  const payload = query.data;
  const data = payload?.data;
  const review = data?.review ?? null;
  const freshness: ReviewBadgeStatus = query.isError
    ? "disconnected"
    : payload?.status === "invalid"
      ? "invalid"
      : payload?.status === "stale"
        ? "stale"
        : (review?.status ?? "unavailable");
  const integrity: ReviewBadgeStatus = review
    ? review.status
    : freshness === "disconnected" || freshness === "invalid"
      ? "invalid"
      : "unavailable";
  const countPrefix = review?.complete === false ? "≥ " : "";
  const logicalPrefix = review?.logical_bytes_complete === false ? "≥ " : "";
  const categories = review?.categories ?? null;
  const physicalKnown =
    review?.physical_status === "known" &&
    review.exclusive_bytes !== null &&
    review.exclusive_bytes !== undefined;
  return (
    <Card id="review-media" data-testid="review-media-card" className="scroll-mt-24">
      <CardHeader
        icon={ShieldAlert}
        title="待复核媒体"
        description="Amane fail / needs_review 固定目录的只读诊断；按分类筛选并查看任务链证据，不提供自动删除或批量重试。"
        actions={
          <span className="flex flex-wrap items-center gap-1.5">
            <Badge tone={REVIEW_INTEGRITY[integrity].tone}>
              {REVIEW_INTEGRITY[integrity].label}
            </Badge>
            <Badge tone={REVIEW_FRESHNESS[freshness].tone}>
              {REVIEW_FRESHNESS[freshness].label}
            </Badge>
          </span>
        }
      />
      <CardBody className="space-y-3">
        {!review ? (
          <p className="break-words text-xs text-fg-muted">
            {query.isError
              ? "刷新失败，显示上次成功采样；当前没有可用的复核汇总。"
              : payload?.message ?? "尚未生成复核汇总。"}
          </p>
        ) : (
          <>
            <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
              <span className="text-2xl font-semibold leading-none text-fg">
                {review.count === null || review.count === undefined
                  ? "—"
                  : `${countPrefix}${fmtNumber(review.count)}`}
              </span>
              <span className="text-xs text-fg-muted">
                个待复核目录 · {review.media_files === null || review.media_files === undefined ? "—" : fmtNumber(review.media_files)} 个视频文件
              </span>
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              {categories ? (
                Object.entries(categories).map(([key, count]) => (
                  <Badge key={key} tone={categoryTone(key)}>
                    {CATEGORY_LABEL[key] ?? "原因未定"} {fmtNumber(count)}
                  </Badge>
                ))
              ) : (
                <Badge tone="neutral">分类不可用</Badge>
              )}
              <Badge tone="neutral">等待最久 {duration(review.oldest_wait_seconds)}</Badge>
            </div>
            <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-fg-muted">
              <span>
                独占物理占用{" "}
                {physicalKnown ? fmtBytes(review.exclusive_bytes) : "未知"}
              </span>
              <span>
                逻辑大小{" "}
                {review.logical_bytes === null || review.logical_bytes === undefined
                  ? "—"
                  : `${logicalPrefix}${fmtBytes(review.logical_bytes)}`}
              </span>
            </div>
            <p className="break-words text-xs leading-relaxed text-fg-subtle">
              {physicalKnown
                ? "物理占用由固定目录的独占扫描确认；逻辑大小不作为可回收空间。"
                : "尚未证明文件独占物理块，物理占用显示为未知；逻辑大小不代表可回收空间。"}
            </p>
            <p className="break-words text-xs text-fg-subtle">
              最近采样{" "}
              {review.as_of === null || review.as_of === undefined
                ? "—"
                : `${fmtDate(new Date(review.as_of * 1000).toISOString())} · ${fmtAgo(new Date(review.as_of * 1000).toISOString())}`}
              {review.status === "partial" ? " · 扫描不完整，数量与逻辑大小为下限，未确认项按未知处理" : ""}
            </p>
            {review.status === "unavailable" ? (
              <p className="break-words text-xs text-fg-muted">尚未生成可用的复核汇总。</p>
            ) : (
              <ReviewDetails review={review} />
            )}
          </>
        )}
      </CardBody>
    </Card>
  );
}
