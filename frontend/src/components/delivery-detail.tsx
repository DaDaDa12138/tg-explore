import { useEffect, useState } from "react";
import { Link, useLocation } from "react-router";
import {
  ArrowUpRight,
  Clock,
  FileText,
  Images,
  Image as ImageIcon,
  MessagesSquare,
  Music,
  Send,
  Type,
  Video,
} from "lucide-react";
import { fmtDate } from "../lib/format";
import { fmtBytes, fmtDuration, fmtSpeed } from "../lib/format";
import { Badge } from "./ui/badge";
import { ProgressBar } from "./ui/progress";
import { cn } from "../lib/cn";
import type { Delivery } from "../types";

const MODE_LABEL: Record<string, string> = { forward: "转发", copy: "复制", reupload: "重传" };
const ORIGIN_LABEL: Record<string, string> = { live: "实时", catchup: "补偿", backfill: "补齐" };
const STATUS_LABEL: Record<string, string> = {
  sent: "已发送",
  pending: "待投递",
  sending: "发送中",
  failed: "失败",
  skipped: "已跳过",
};

/** Seconds between two stamps, both stored as naive UTC on the wire. */
function gapSeconds(from?: string | null, to?: string | null): number | null {
  if (!from || !to) return null;
  const parse = (value: string) => Date.parse(value.endsWith("Z") || value.includes("+") ? value : `${value}Z`);
  const start = parse(from);
  const end = parse(to);
  if (Number.isNaN(start) || Number.isNaN(end)) return null;
  return Math.max(0, (end - start) / 1000);
}

const MEDIA: Record<string, { icon: typeof ImageIcon; label: string }> = {
  photo: { icon: ImageIcon, label: "图片" },
  video: { icon: Video, label: "视频" },
  audio: { icon: Music, label: "音频" },
  document: { icon: FileText, label: "文件" },
  album: { icon: Images, label: "相册" },
  text: { icon: Type, label: "纯文本" },
};

function statusTone(status: string): "success" | "danger" | "warn" | "neutral" | "primary" {
  if (status === "sent") return "success";
  if (status === "failed") return "danger";
  if (status === "sending") return "primary";
  if (status === "skipped") return "neutral";
  return "warn";
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-start justify-between gap-4">
      <dt className="shrink-0 text-fg-muted">{label}</dt>
      <dd className="min-w-0 text-right text-fg">{children}</dd>
    </div>
  );
}

/**
 * What the operator actually wants from a delivery row: the picture, where it
 * came from, where it went, and how far a comment thread got. The list only has
 * room for the status, so the drawer carries the rest.
 */
export function DeliveryDetail({ row }: { row: Delivery }) {
  const location = useLocation();
  const [thumbOk, setThumbOk] = useState(true);
  useEffect(() => setThumbOk(true), [row.id]);

  const media = row.media ? MEDIA[row.media] : undefined;
  const Icon = media?.icon ?? FileText;
  const hasThumb = Boolean(row.media && row.media !== "text" && thumbOk);
  const sourceLink =
    row.src_channel_id && row.src_msg_id ? `https://t.me/c/${row.src_channel_id}/${row.src_msg_id}` : null;
  const firstDst = row.dst_msg_ids?.[0];
  const destinationLink = firstDst
    ? row.destination_username
      ? `https://t.me/${row.destination_username}/${firstDst}`
      : row.dst_channel_id
        ? `https://t.me/c/${row.dst_channel_id}/${firstDst}`
        : null
    : null;
  const thread = row.thread_progress;
  const adBlocked = row.status === "skipped" && row.error?.startsWith("AD:");
  // Two different lateness: the wait before a worker picked the row up, and the
  // time it actually spent sending. Backoff between attempts belongs to neither.
  const queued = gapSeconds(row.received_at, row.first_claim_at ?? row.started_at);
  const busy = row.busy_ms ? row.busy_ms / 1000 : null;
  const moved = (row.down_bytes ?? 0) + (row.up_bytes ?? 0);
  const speed = busy && moved ? moved / busy : null;

  return (
    <div className="space-y-4 text-xs">
      <div className="flex items-start gap-3">
        <div className="relative h-20 w-20 shrink-0 overflow-hidden rounded-control border border-line bg-surface-2">
          {hasThumb ? (
            <img
              src={`/api/deliveries/${row.id}/thumb`}
              alt=""
              loading="lazy"
              className="h-full w-full object-cover"
              onError={() => setThumbOk(false)}
            />
          ) : (
            <span className="grid h-full w-full place-items-center text-fg-subtle">
              <Icon className="h-6 w-6" aria-hidden />
            </span>
          )}
        </div>
        <div className="min-w-0 flex-1 space-y-1.5">
          <p className="truncate text-sm font-medium text-fg">{row.source_title}</p>
          <p className="truncate text-fg-muted">→ {row.destination_title}</p>
          {row.preview ? (
            <p className="max-h-[3.6em] overflow-hidden text-fg-muted" title={row.preview}>
              {row.preview}
            </p>
          ) : null}
          <div className="flex flex-wrap gap-1">
            <Badge tone={statusTone(row.status)} dot={row.status === "sending"}>
              {adBlocked ? "拦截广告" : STATUS_LABEL[row.status] ?? row.status}
            </Badge>
            <Badge tone="neutral">{media?.label ?? "未知内容"}</Badge>
            <Badge tone="primary">{MODE_LABEL[row.strategy] ?? row.strategy}</Badge>
            {thread ? <Badge tone="info">含评论区</Badge> : null}
          </div>
        </div>
      </div>

      {thread ? (
        <div className="rounded-control border border-line bg-surface-2/50 p-3">
          <div className="flex items-center gap-1.5 text-fg-muted">
            <MessagesSquare className="h-3.5 w-3.5" aria-hidden />
            <span>评论区进度</span>
          </div>
          <div className="mt-2 flex items-center justify-between text-[11px] text-fg">
            <span>{thread.posted ? "正文已发" : "正文待发"}</span>
            <span className="tabular-nums text-fg-muted">
              {thread.done} 批完成 · 游标 #{thread.upto || "—"}
            </span>
          </div>
          <ProgressBar className="mt-2" value={thread.posted ? Math.min(90, 20 + thread.done * 10) : 5} />
          <p className="mt-2 text-[11px] leading-relaxed text-fg-muted">
            每发完一批评论相册就会写回进度，中途重启会从这条游标继续。
          </p>
        </div>
      ) : null}

      <dl className="space-y-2.5">
        <Row label="触发来源">{ORIGIN_LABEL[row.origin] ?? row.origin}</Row>
        <Row label="尝试次数">{row.attempts}</Row>
        <Row label="接收时间">{fmtDate(row.received_at)}</Row>
        <Row label="发送时间">{row.sent_at ? fmtDate(row.sent_at) : "—"}</Row>
        <Row label="排队耗时">{queued != null ? fmtDuration(queued) : "—"}</Row>
        <Row label="处理耗时">{busy != null ? fmtDuration(busy) : "—"}</Row>
        <Row label="下次重试">{row.next_attempt_at ? fmtDate(row.next_attempt_at) : "—"}</Row>
        <Row label="流量">
          {row.down_bytes || row.up_bytes
            ? "下载 " + fmtBytes(row.down_bytes ?? 0) + " · 上传 " + fmtBytes(row.up_bytes ?? 0)
            : "—"}
          {speed ? <span className="text-fg-muted"> · 均速 {fmtSpeed(speed)}</span> : null}
        </Row>
        <Row label="来源消息">
          {sourceLink ? (
            <a className="inline-flex items-center gap-1 text-primary hover:underline" href={sourceLink} target="_blank" rel="noreferrer">
              #{row.src_msg_id}
              <ArrowUpRight className="h-3 w-3" aria-hidden />
            </a>
          ) : (
            "—"
          )}
        </Row>
        <Row label="目标消息">
          {destinationLink ? (
            <a className="inline-flex items-center gap-1 text-primary hover:underline" href={destinationLink} target="_blank" rel="noreferrer">
              {row.dst_msg_ids?.length ? `#${firstDst} 等 ${row.dst_msg_ids.length} 条` : "—"}
              <ArrowUpRight className="h-3 w-3" aria-hidden />
            </a>
          ) : (
            "—"
          )}
        </Row>
        <Row label="规则">
          <Link
              className="text-primary hover:underline"
              to={`/routes/${row.route_id}`}
              state={{ from: `${location.pathname}${location.search}` }}
            >
            查看规则 #{row.route_id}
          </Link>
        </Row>
      </dl>

      {row.error ? (
        <div>
          <p className="mb-1 text-fg-muted">{adBlocked ? "拦截原因" : "错误"}</p>
          <p
            className={cn(
              "whitespace-pre-wrap wrap-break-word rounded-control border p-2 text-[11px]",
              adBlocked ? "border-warn/30 bg-warn/5 text-warn" : "border-danger/30 bg-danger/5 text-danger"
            )}
          >
            {adBlocked ? row.error.slice(3).trim() : row.error}
          </p>
        </div>
      ) : null}

      {row.status === "sent" ? (
        <p className="flex items-center gap-1.5 text-[11px] text-fg-subtle">
          <Clock className="h-3 w-3" aria-hidden />
          <Send className="h-3 w-3" aria-hidden />
          投递已完成，缩略图按需从 Telegram 取一次并缓存。
        </p>
      ) : null}
    </div>
  );
}
