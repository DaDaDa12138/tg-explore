import { ExternalLink, Rss, Trash2 } from "lucide-react";
import { fmtAgo, fmtBytes } from "../../lib/format";
import type { RssSubscription } from "../../types";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { CopyButton } from "../ui/copy-button";
import { Input } from "../ui/input";

/**
 * Address, storage footprint and the two destructive actions.
 *
 * The token in the URL is the credential, so this card is also where the
 * operator is told what "换新地址" does to readers that already subscribed.
 */
export function RssFeedHeader({
  data,
  busy,
  onRotate,
  onDelete,
}: {
  data: RssSubscription;
  busy: string | null;
  onRotate: () => void;
  onDelete: () => void;
}) {
  return (
    <div className="space-y-2 rounded-control border border-line bg-surface-2/40 px-3 py-2.5">
      <div className="flex flex-wrap items-center gap-2">
        <Rss className="h-4 w-4 text-fg-muted" aria-hidden />
        <span className="text-sm font-medium text-fg">{data.title || "未命名订阅"}</span>
        <Badge tone={data.enabled ? "success" : "neutral"} dot>
          {data.enabled ? "订阅中" : "已停用"}
        </Badge>
        <span className="text-[11px] text-fg-subtle">
          {data.channel_count} 个频道 · {data.items} 条 · 抓取 {data.fetch_count} 次 · 上次{" "}
          {fmtAgo(data.last_fetched_at)}
          {data.seeding
            ? " · 正在补齐历史…"
            : data.seeded_at
              ? " · 历史已补齐（" + fmtAgo(data.seeded_at) + "）"
              : ""}
        </span>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Input
          readOnly
          value={data.url}
          className="h-8 min-w-0 flex-1 font-mono text-xs"
          onFocus={(event) => event.currentTarget.select()}
        />
        <CopyButton value={data.url} label="复制地址" />
        <Button
          size="sm"
          variant="ghost"
          icon={ExternalLink}
          onClick={() => window.open(data.url, "_blank", "noopener")}
        >
          预览
        </Button>
      </div>
      <p className="text-[11px] leading-relaxed text-fg-subtle">
        地址里的令牌就是访问凭据，谁拿到都能订阅；泄漏时点「换新地址」即可吊销旧地址。阅读器按自己的节奏抓取，
        这里显示的抓取次数就是阅读器来访的次数。
      </p>
      <p className="text-[11px] leading-relaxed text-fg-subtle">
        {data.storage
          ? "媒体仓库：" + data.storage.files + " 个文件 / " + fmtBytes(data.storage.bytes) +
            "（按磁盘去重后计），小图 " + data.storage.thumbs + " 个永久保留、原图 " +
            data.storage.originals + " 个 / " + fmtBytes(data.storage.original_bytes)
          : "媒体仓库：正在统计…"}
        {data.original_days
          ? "；原图保留 " + data.original_days + " 天后自动清理，小图不清理，旧条目仍能显示图片"
          : "；原图不落盘，只有小图被永久保留"}
      </p>
      {data.items === 0 ? (
        <p className="text-[11px] leading-relaxed text-warning">
          {data.seeding
            ? "正在从这些频道补齐最近的历史消息，稍等几秒这里会自动刷新。"
            : "订阅还没有内容：打开本页会自动补齐历史，账号离线时可以稍后点「补齐历史消息」。"}
        </p>
      ) : null}
      <div className="flex flex-wrap items-center gap-2 pt-1">
        <Button size="sm" variant="ghost" disabled={busy === "rotate"} onClick={onRotate}>
          换新地址
        </Button>
        <Button size="sm" variant="ghost" icon={Trash2} className="text-danger" onClick={onDelete}>
          删除订阅
        </Button>
      </div>
    </div>
  );
}
