import { useEffect, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Plus, Radio, Rss } from "lucide-react";
import { api, errorMessage } from "../api";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardBody, CardHeader } from "../components/ui/card";
import { Dialog } from "../components/ui/dialog";
import { EmptyState, ErrorState, SkeletonList } from "../components/ui/feedback";
import { Input } from "../components/ui/input";
import { PageHeader } from "../components/ui/page-header";
import { toast } from "../components/ui/toast";
import { RssFeedPanel } from "../components/rss-feed-panel";
import { useRssChannels, useRssFeeds } from "../data/queries";
import { cn } from "../lib/cn";
import { useAccount } from "../providers/account-provider";
import type { RssFeedDetailResult } from "../types";

/** One subscription in the list on the left. */
function FeedRow({
  title,
  channels,
  items,
  enabled,
  active,
  onSelect,
}: {
  /** Null when the feed was created without a title; the row falls back to a label. */
  title: string | null;
  channels: number | null;
  items: number;
  enabled: boolean;
  active: boolean;
  onSelect: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onSelect}
      className={cn(
        "w-full rounded-control border px-3 py-2 text-left transition",
        active ? "border-primary/50 bg-primary/5" : "border-line bg-surface hover:bg-surface-2",
      )}
    >
      <div className="flex items-center gap-2">
        <Rss className={cn("h-3.5 w-3.5 shrink-0", active ? "text-primary" : "text-fg-subtle")} aria-hidden />
        <span className="min-w-0 flex-1 truncate text-sm font-medium text-fg">{title || "未命名订阅"}</span>
        <Badge tone={enabled ? "success" : "neutral"} dot>
          {enabled ? "订阅中" : "已停用"}
        </Badge>
      </div>
      <p className="mt-0.5 pl-5 text-[11px] text-fg-subtle">
        {channels ?? 0} 个频道 · {items} 条
      </p>
    </button>
  );
}

export default function RssPage() {
  const { selectedId } = useAccount();
  const client = useQueryClient();
  const feeds = useRssFeeds(selectedId);
  const [selected, setSelected] = useState<number | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [picked, setPicked] = useState<number[]>([]);
  const [title, setTitle] = useState("");
  const [search, setSearch] = useState("");
  const [busy, setBusy] = useState(false);
  const channels = useRssChannels(createOpen ? selectedId : undefined, search.trim());

  const rows = useMemo(() => feeds.data?.feeds ?? [], [feeds.data]);

  useEffect(() => {
    // The selection has to survive a refresh, and fall back when its feed is gone.
    if (rows.length === 0) {
      if (selected !== null) setSelected(null);
      return;
    }
    if (!rows.some((row) => row.id === selected)) setSelected(rows[0].id);
  }, [rows, selected]);

  const available = useMemo(
    () => (channels.data?.channels ?? []).filter((row) => !picked.includes(row.id)),
    [channels.data, picked],
  );

  function openCreate() {
    setPicked([]);
    setTitle("");
    setSearch("");
    setCreateOpen(true);
  }

  async function create() {
    if (!selectedId) return;
    if (picked.length === 0) return toast.error("至少选择一个频道");
    setBusy(true);
    try {
      const created = await api<RssFeedDetailResult>("/api/rss/feeds", {
        json: {
          account_id: selectedId,
          source_ids: picked,
          title: title.trim() || null,
        },
      });
      await client.invalidateQueries({ queryKey: ["rss-feeds"] });
      await client.invalidateQueries({ queryKey: ["rss-channels"] });
      setSelected(created.id);
      setCreateOpen(false);
      toast.success("订阅已创建", { description: "地址已经可用，正在后台补齐最近的历史消息。" });
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  if (!selectedId) {
    return <EmptyState icon={Radio} title="请先添加 Telegram 账号" description="订阅源读取的是账号关注的频道，先登录一个账号。" />;
  }

  return (
    <div>
      <PageHeader
        title="RSS 订阅"
        description="把账号关注的频道发布成订阅源：一个地址可以覆盖多个频道，阅读器直接订阅，不需要登录。"
        actions={
          <Button variant="primary" icon={Plus} onClick={openCreate}>
            新建订阅
          </Button>
        }
      />

      {feeds.error ? (
        <ErrorState message={errorMessage(feeds.error)} onRetry={() => void feeds.refetch()} />
      ) : (
        <div className="grid gap-4 lg:grid-cols-[minmax(0,20rem)_minmax(0,1fr)]">
          <div className="space-y-2">
            {feeds.isLoading ? (
              <SkeletonList rows={3} />
            ) : rows.length === 0 ? (
              <Card>
                <EmptyState
                  compact
                  icon={Rss}
                  title="还没有订阅"
                  description="选几个频道生成一个地址，条目按发布时间混排；订阅与转发规则互不影响。"
                  action={
                    <Button size="sm" variant="primary" icon={Plus} onClick={openCreate}>
                      新建订阅
                    </Button>
                  }
                />
              </Card>
            ) : (
              rows.map((row) => (
                <FeedRow
                  key={row.id}
                  title={row.title}
                  channels={row.channel_count}
                  items={row.items}
                  enabled={row.enabled}
                  active={row.id === selected}
                  onSelect={() => setSelected(row.id)}
                />
              ))
            )}
          </div>

          <Card className="min-w-0">
            <CardHeader
              icon={Rss}
              title="订阅设置"
              description="地址、频道、条目窗口与媒体策略；保存后立即生效。"
            />
            <CardBody>
              <RssFeedPanel feedId={selected} onDeleted={() => setSelected(null)} />
            </CardBody>
          </Card>
        </div>
      )}

      <Dialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        title="新建订阅"
        description="选择账号关注的频道；条目按发布时间混排，历史消息会自动补齐。"
        footer={
          <>
            <Button size="sm" variant="ghost" onClick={() => setCreateOpen(false)}>
              取消
            </Button>
            <Button size="sm" variant="primary" loading={busy} disabled={picked.length === 0} onClick={create}>
              创建订阅
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <div className="space-y-1.5">
            <label className="text-xs font-medium text-fg-muted">标题</label>
            <Input
              value={title}
              maxLength={255}
              placeholder="留空则用频道名自动生成"
              onChange={(event) => setTitle(event.target.value)}
            />
          </div>
          <div className="space-y-1.5">
            <div className="flex items-center justify-between gap-2">
              <label className="text-xs font-medium text-fg-muted">频道（已选 {picked.length}）</label>
              {picked.length ? (
                <button
                  type="button"
                  className="text-[11px] text-fg-subtle hover:text-danger"
                  onClick={() => setPicked([])}
                >
                  清空
                </button>
              ) : null}
            </div>
            {picked.length ? (
              <div className="flex flex-wrap gap-1.5">
                {picked.map((id) => {
                  const row = (channels.data?.channels ?? []).find((item) => item.id === id);
                  return (
                    <span
                      key={id}
                      className="inline-flex max-w-full items-center gap-1 rounded-full border border-line bg-surface-2 px-2 py-0.5 text-[11px] text-fg-muted"
                    >
                      <span className="max-w-[200px] truncate">{row?.title || id}</span>
                      <button
                        type="button"
                        aria-label="移除"
                        className="text-fg-subtle hover:text-danger"
                        onClick={() => setPicked((current) => current.filter((item) => item !== id))}
                      >
                        ×
                      </button>
                    </span>
                  );
                })}
              </div>
            ) : null}
            <Input placeholder="按标题或用户名搜索" value={search} onChange={(event) => setSearch(event.target.value)} />
            {channels.isLoading ? <p className="text-xs text-fg-muted">正在读取频道…</p> : null}
            <div className="max-h-[42vh] space-y-0.5 overflow-y-auto rounded-control border border-line p-1 scrollbar-thin">
              {available.length === 0 ? (
                <p className="px-2 py-3 text-xs text-fg-muted">
                  {channels.isLoading ? "正在读取…" : "没有可选的频道：同步频道分组后这里才会有内容。"}
                </p>
              ) : null}
              {available.map((row) => (
                <button
                  key={row.id}
                  type="button"
                  onClick={() => setPicked((current) => [...current, row.id])}
                  className="flex w-full items-center justify-between gap-2 rounded-control px-2 py-1.5 text-left text-sm text-fg transition hover:bg-surface-2"
                >
                  <span className="min-w-0">
                    <span className="block truncate">{row.title || row.channel_id}</span>
                    <span className="block truncate text-[11px] text-fg-subtle">
                      {row.username ? "@" + row.username : String(row.channel_id)}
                      {row.feeds.length ? " · 已在其他订阅里" : ""}
                      {row.unreadable ? " · 无法读取" : ""}
                    </span>
                  </span>
                  <Plus className="h-3.5 w-3.5 shrink-0 text-fg-subtle" aria-hidden />
                </button>
              ))}
            </div>
          </div>
        </div>
      </Dialog>
    </div>
  );
}
