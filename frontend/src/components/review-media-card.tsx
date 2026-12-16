import { ChevronRight, ShieldAlert } from "lucide-react";
import { useRuntimeSummary } from "../data/queries";
import { Badge, type Tone } from "./ui/badge";
import { Card, CardBody, CardHeader } from "./ui/card";
import { fmtAgo, fmtBytes, fmtDate, fmtNumber } from "../lib/format";

type RuntimeData = NonNullable<NonNullable<import("../types").RuntimeSummary["data"]>>;
type Review = NonNullable<RuntimeData["review"]>;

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
  failed_other: "其他失败",
  unknown: "原因未定",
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

function ReviewDetails({ review }: { review: Review }) {
  const items = review.items ?? [];
  const total = review.count;
  const shown = review.shown ?? items.length;
  return (
    <details className="group rounded-control border border-line/70 bg-surface-2/25">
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
            {items.map((item) => (
              <div
                key={item.id}
                className="min-w-0 rounded-control border border-line/60 bg-surface px-2.5 py-2 text-xs"
              >
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                  <span className="font-mono text-[11px] text-fg-muted">{item.id}</span>
                  <Badge tone={item.category === "metadata_missing" ? "warn" : "neutral"}>
                    {CATEGORY_LABEL[item.category ?? "unknown"] ?? "原因未定"}
                  </Badge>
                  <span className="ml-auto text-fg-muted">等待 {duration(item.wait_seconds)}</span>
                </div>
                <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-fg-muted">
                  <span>视频文件 {item.files === null || item.files === undefined ? "—" : fmtNumber(item.files)} 个</span>
                  <span>
                    逻辑大小 {item.logical_bytes === null || item.logical_bytes === undefined ? "—" : fmtBytes(item.logical_bytes)}
                  </span>
                </div>
              </div>
            ))}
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
        description="Amane fail / needs_review 固定目录的只读汇总，不提供自动删除或批量重试。"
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
                  <Badge key={key} tone={key === "metadata_missing" ? "warn" : "neutral"}>
                    {CATEGORY_LABEL[key] ?? "原因未定"} {fmtNumber(count)}
                  </Badge>
                ))
              ) : (
                <Badge tone="neutral">分类不可用</Badge>
              )}
              <Badge tone="neutral">等待最久 {duration(review.oldest_wait_seconds)}</Badge>
            </div>
            <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-fg-muted">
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
            <p className="break-words text-[11px] leading-relaxed text-fg-subtle">
              {physicalKnown
                ? "物理占用由固定目录的独占扫描确认；逻辑大小不作为可回收空间。"
                : "尚未证明文件独占物理块，物理占用显示为未知；逻辑大小不代表可回收空间。"}
            </p>
            <p className="break-words text-[11px] text-fg-subtle">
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
