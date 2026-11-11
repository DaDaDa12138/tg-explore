import { ScanSearch } from "lucide-react";
import { errorMessage } from "../api";
import { useRoutePreview } from "../data/queries";
import { cn } from "../lib/cn";
import { fmtBytes } from "../lib/format";
import type { RoutePreviewItem } from "../types";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";
import { Dialog } from "./ui/dialog";
import { EmptyState, ErrorState, SkeletonList } from "./ui/feedback";

const ACTIONS = {
  send: { label: "会转发", tone: "success" },
  filtered: { label: "被过滤", tone: "warn" },
  ad: { label: "判为广告", tone: "danger" },
  unknown: { label: "无法判断", tone: "neutral" },
} as const;

const ORDER: (keyof typeof ACTIONS)[] = ["send", "filtered", "ad", "unknown"];

function PreviewRow({ item }: { item: RoutePreviewItem }) {
  const action = ACTIONS[item.action] ?? ACTIONS.unknown;
  return (
    <li className="flex items-start gap-2 py-2">
      <Badge tone={action.tone} className="mt-0.5">
        {action.label}
      </Badge>
      <div className="min-w-0 flex-1">
        <p className="truncate text-xs text-fg">{item.caption || "（无文字内容）"}</p>
        <p className="mt-0.5 flex flex-wrap gap-x-2 gap-y-0.5 text-[11px] text-fg-subtle">
          <span>{item.media ?? "text"}</span>
          {item.size ? <span>{fmtBytes(item.size)}</span> : null}
          {item.width && item.height ? <span>{item.width}×{item.height}</span> : null}
          {item.score != null ? <span>广告分 {item.score}</span> : null}
          <span className="tabular-nums">#{item.msg_id}</span>
        </p>
        {item.reason ? <p className="mt-0.5 text-[11px] leading-relaxed text-fg-muted">{item.reason}</p> : null}
      </div>
    </li>
  );
}

/**
 * Dry run for one rule: re-reads the posts it last delivered and reports how each
 * would be classified now. Nothing is queued and nothing is sent.
 */
export function RoutePreviewDialog({
  routeId,
  routeLabel,
  open,
  onClose,
}: {
  routeId: number | null;
  routeLabel: string;
  open: boolean;
  onClose: () => void;
}) {
  const preview = useRoutePreview(routeId, open);
  const data = preview.data;
  return (
    <Dialog
      open={open}
      onClose={onClose}
      title="发送前预演"
      description={routeLabel ? `按当前规则重新判断「${routeLabel}」最近投递过的消息；不会真的发送` : undefined}
      size="lg"
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            关闭
          </Button>
          <Button variant="secondary" loading={preview.isFetching} onClick={() => void preview.refetch()}>
            重新预演
          </Button>
        </>
      }
    >
      {preview.isLoading ? (
        <SkeletonList rows={4} />
      ) : preview.error ? (
        <ErrorState message={errorMessage(preview.error)} onRetry={() => void preview.refetch()} />
      ) : !data ? null : data.items.length === 0 ? (
        <EmptyState
          icon={ScanSearch}
          compact
          title="还没有可预演的消息"
          description="预演会重读这条规则最近成功投递过的帖子，新规则或只转发过空消息的规则没有样本。"
        />
      ) : (
        <div className="space-y-3">
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            {ORDER.map((key) => (
              <div key={key} className="rounded-control border border-line bg-surface-2/40 px-2.5 py-1.5">
                <p className="text-[10px] uppercase tracking-wide text-fg-subtle">{ACTIONS[key].label}</p>
                <p
                  className={cn(
                    "mt-0.5 text-sm font-medium tabular-nums",
                    key === "send" ? "text-success" : key === "ad" ? "text-danger" : "text-fg"
                  )}
                >
                  {data.counts[key] ?? 0}
                </p>
              </div>
            ))}
          </div>
          <p className="text-[11px] leading-relaxed text-fg-muted">
            采样 {data.sampled} 条 · 广告阈值 {data.threshold} 分
            {data.enabled ? "" : " · 这条规则当前关闭了广告拦截"}
            {data.estimated ? " · 含估算值（部分消息元数据缺失）" : ""}
          </p>
          <ul className="divide-y divide-line">
            {data.items.map((item) => (
              <PreviewRow key={`${item.channel_id}-${item.msg_id}`} item={item} />
            ))}
          </ul>
        </div>
      )}
    </Dialog>
  );
}
