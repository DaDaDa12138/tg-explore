import { useState } from "react";
import { Eye } from "lucide-react";
import { errorMessage } from "../../api";
import { useRssPreview } from "../../data/queries";
import { fmtAgo } from "../../lib/format";
import { Button } from "../ui/button";

/**
 * What a reader would receive, rendered as a list.
 *
 * Opening the XML in a browser tab only shows markup, so the panel asks the API
 * for the same entries the feed would emit and renders the first eight.
 */
export function RssFeedPreview({ feedId }: { feedId: number | null }) {
  const [open, setOpen] = useState(false);
  const preview = useRssPreview(feedId, open);

  return (
    <div className="space-y-2 rounded-control border border-line bg-surface-2/30 px-3 py-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-medium text-fg-muted">最近条目</span>
        <Button size="sm" variant="ghost" icon={Eye} onClick={() => setOpen((value) => !value)}>
          {open ? "收起" : "看看阅读器会收到什么"}
        </Button>
      </div>
      {open ? (
        preview.isLoading ? (
          <p className="text-[11px] text-fg-subtle">正在读取…</p>
        ) : preview.error ? (
          <p className="text-[11px] text-danger">{errorMessage(preview.error)}</p>
        ) : (preview.data?.items ?? []).length === 0 ? (
          <p className="text-[11px] text-fg-subtle">还没有条目：新帖入库后这里会出现最近 8 条。</p>
        ) : (
          <ul className="space-y-1.5">
            {(preview.data?.items ?? []).map((item) => (
              <li key={item.id} className="flex items-start gap-2 text-[11px]">
                <span className="w-14 shrink-0 text-fg-subtle">{fmtAgo(item.published_at)}</span>
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-fg">{item.title}</span>
                  <span className="block truncate text-fg-subtle">
                    {item.channel ? item.channel + " · " : ""}
                    {item.kinds.length ? item.kinds.join("/") + " · " : ""}
                    {item.summary}
                  </span>
                </span>
              </li>
            ))}
          </ul>
        )
      ) : (
        <p className="text-[11px] leading-relaxed text-fg-subtle">
          列出阅读器会拿到的最近 8 条：标题、来源频道、媒体类型与描述。地址本身只返回 XML，看不出订阅是不是空的。
        </p>
      )}
    </div>
  );
}
