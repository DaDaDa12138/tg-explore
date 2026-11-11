import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Plus, Rss, X } from "lucide-react";
import { api, errorMessage } from "../api";
import { useRssFeed } from "../data/queries";
import { Button } from "./ui/button";
import { ConfirmDialog } from "./ui/dialog";
import { Input } from "./ui/input";
import { toast } from "./ui/toast";
import { ChannelPicker } from "./rss/channel-picker";
import { RssFeedHeader } from "./rss/feed-header";
import { RssFeedPreview } from "./rss/feed-preview";
import { RssFeedSettings } from "./rss/feed-settings";
import { draftFrom, type Draft } from "./rss/shared";
import type { RssChannel, RssRepairResult, RssSeedResult } from "../types";

/**
 * One subscription: its address, the channels it covers and its settings.
 *
 * Everything here is about the feed itself. A subscription no longer belongs to a
 * forwarding rule, so this panel is reached from the RSS page, not from a rule.
 */
export function RssFeedPanel({ feedId, onDeleted }: { feedId: number | null; onDeleted?: () => void }) {
  const client = useQueryClient();
  const feed = useRssFeed(feedId);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [seedCount, setSeedCount] = useState("50");
  const [confirm, setConfirm] = useState<null | "rotate" | "delete">(null);
  const [picking, setPicking] = useState(false);
  // The server refuses attachments above RSS_MEDIA_MAX_BYTES; a feed can only lower
  // that ceiling, so the input has to stop where the server stops.
  const limitMb = Math.max(0, Math.floor((feed.data?.media_max_bytes_limit ?? 0) / (1024 * 1024)));

  useEffect(() => {
    const data = feed.data;
    // Never clobber unsaved edits when the query refreshes underneath us.
    if (!data || dirty) return;
    setDraft(draftFrom(data));
  }, [feed.data, dirty]);

  const patch = (values: Partial<Draft>) => {
    setDraft((current) => (current ? { ...current, ...values } : current));
    setDirty(true);
  };

  const refresh = async () => {
    await client.invalidateQueries({ queryKey: ["rss-feed", feedId] });
    await client.invalidateQueries({ queryKey: ["rss-feeds"] });
    await client.invalidateQueries({ queryKey: ["rss-channels"] });
  };

  const save = async () => {
    if (!draft || !feedId) return;
    const maxItems = Number(draft.maxItems);
    const mediaMb = Number(draft.mediaMb);
    if (!Number.isFinite(maxItems) || maxItems < 1) return toast.error("最多条目数必须大于 0");
    if (!Number.isFinite(mediaMb) || mediaMb < 0) return toast.error("媒体上限必须大于等于 0");
    if (mediaMb > limitMb) return toast.error("媒体上限不能超过服务器上限 " + Math.floor(limitMb) + " MB");
    setBusy("save");
    try {
      await api("/api/rss/feeds/" + feedId, {
        method: "PATCH",
        json: {
          enabled: draft.enabled,
          title: draft.title.trim(),
          description: draft.description.trim(),
          language: draft.language.trim(),
          max_items: Math.round(maxItems),
          include_media: draft.includeMedia,
          block_ads: draft.blockAds,
          media_max_bytes: Math.round(mediaMb * 1024 * 1024),
        },
      });
      setDirty(false);
      await refresh();
      toast.success("订阅设置已保存");
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(null);
    }
  };

  const setChannels = async (ids: number[], message: string) => {
    if (!feedId) return;
    if (ids.length === 0) return toast.error("订阅至少要保留一个频道");
    setBusy("channels");
    try {
      await api("/api/rss/feeds/" + feedId, { method: "PATCH", json: { source_ids: ids } });
      await refresh();
      toast.success(message);
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(null);
    }
  };

  const rotate = async () => {
    if (!feedId) return;
    setBusy("rotate");
    try {
      await api("/api/rss/feeds/" + feedId + "/rotate", { method: "POST" });
      setConfirm(null);
      setDirty(false);
      await refresh();
      toast.success("订阅地址已更新，旧地址立即失效");
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(null);
    }
  };

  const remove = async () => {
    if (!feedId) return;
    setBusy("delete");
    try {
      await api("/api/rss/feeds/" + feedId, { method: "DELETE" });
      setConfirm(null);
      setDirty(false);
      client.removeQueries({ queryKey: ["rss-feed", feedId] });
      await refresh();
      toast.success("订阅已删除，地址立即失效");
      onDeleted?.();
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(null);
    }
  };

  const seed = async () => {
    if (!feedId) return;
    const limit = Number(seedCount);
    if (!Number.isFinite(limit) || limit < 1) return toast.error("补齐条数必须大于 0");
    setBusy("seed");
    try {
      const result = await api<RssSeedResult>(
        "/api/rss/feeds/" + feedId + "/seed",
        { method: "POST", json: { limit: Math.round(limit) } },
      );
      await refresh();
      toast.success(
        result.added
          ? "补入 " + result.added + " 条（读取 " + result.channels + " 个频道），订阅现有 " + result.items + " 条"
          : "没有新的历史可补，订阅现有 " + result.items + " 条",
      );
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(null);
    }
  };

  const repair = async () => {
    if (!feedId) return;
    setBusy("repair");
    try {
      const result = await api<RssRepairResult>(
        "/api/rss/feeds/" + feedId + "/repair",
        { method: "POST" },
      );
      await refresh();
      toast.success(
        result.changed
          ? "检查了 " + result.items + " 条，修正 " + result.changed + " 条（其中 " + result.dropped + " 条没有真实附件）"
          : "检查了 " + result.items + " 条，没有需要修正的附件",
      );
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(null);
    }
  };

  if (!feedId) {
    return (
      <div className="flex items-start gap-2 rounded-control border border-line bg-surface-2/40 px-3 py-2 text-xs text-fg-muted">
        <Rss className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
        <span>从左侧选一个订阅，或新建一个。</span>
      </div>
    );
  }

  if (feed.isLoading) {
    return <p className="text-xs text-fg-muted">正在读取订阅设置…</p>;
  }

  if (feed.error || !feed.data || !draft) {
    return <p className="text-xs text-danger">{feed.error ? errorMessage(feed.error) : "订阅设置不可用"}</p>;
  }

  const data = feed.data;
  const channels: RssChannel[] = data.channels ?? [];
  return (
    <div className="space-y-4">
      <RssFeedHeader
        data={data}
        busy={busy}
        onRotate={() => setConfirm("rotate")}
        onDelete={() => setConfirm("delete")}
      />

      <RssFeedPreview feedId={feedId} />

      <div className="space-y-2 rounded-control border border-line bg-surface-2/30 px-3 py-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-xs font-medium text-fg-muted">频道（{channels.length}）</span>
          <Button size="sm" variant="ghost" icon={Plus} onClick={() => setPicking(true)} loading={busy === "channels"}>
            添加频道
          </Button>
        </div>
        <div className="flex flex-wrap gap-1.5">
          {channels.map((channel) => (
            <span
              key={channel.id}
              className="inline-flex max-w-full items-center gap-1 rounded-full border border-line bg-surface px-2 py-0.5 text-[11px] text-fg-muted"
            >
              <span className="max-w-[220px] truncate">{channel.title || channel.channel_id}</span>
              {channel.unreadable ? <span className="text-warning">· 无法读取</span> : null}
              <button
                type="button"
                aria-label={"移除 " + (channel.title || channel.channel_id)}
                className="rounded-full p-0.5 text-fg-subtle transition hover:bg-danger/10 hover:text-danger"
                onClick={() =>
                  void setChannels(
                    channels.filter((row) => row.id !== channel.id).map((row) => row.id),
                    "已移除 " + (channel.title || channel.channel_id),
                  )
                }
              >
                <X className="h-3 w-3" aria-hidden />
              </button>
            </span>
          ))}
        </div>
        <p className="text-[11px] leading-relaxed text-fg-subtle">
          新帖入库时按这些频道收集；历史消息由「补齐历史消息」或首次打开自动填充。移除频道不会删除已有条目。
        </p>
      </div>

      <RssFeedSettings draft={draft} data={data} limitMb={limitMb} patch={patch} />

      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line pt-3">
        <div className="flex items-center gap-2">
          <Input
            type="number"
            min={1}
            max={1000}
            value={seedCount}
            onChange={(event) => setSeedCount(event.target.value)}
            className="h-8 w-20 text-xs"
          />
          <Button size="sm" variant="ghost" loading={busy === "seed"} onClick={seed}>
            补齐历史消息
          </Button>
          <Button
            size="sm"
            variant="ghost"
            loading={busy === "repair"}
            onClick={repair}
            title="重读消息，删掉被误记成附件的链接预览"
          >
            修复附件
          </Button>
          <span className="hidden text-[11px] text-fg-subtle sm:inline">
            首次订阅自动补齐最近的历史消息，只写入订阅，不会补发到目标频道
          </span>
        </div>
        <Button size="sm" variant="primary" loading={busy === "save"} disabled={!dirty} onClick={save}>
          {dirty ? "保存订阅设置" : "已保存"}
        </Button>
      </div>

      <ChannelPicker
        open={picking}
        accountId={data.account_id}
        taken={channels.map((row) => row.id)}
        busy={busy === "channels"}
        onClose={() => setPicking(false)}
        onConfirm={async (ids) => {
          setPicking(false);
          await setChannels(
            [...channels.map((row) => row.id), ...ids],
            "已添加 " + ids.length + " 个频道",
          );
        }}
      />

      <ConfirmDialog
        open={confirm === "rotate"}
        onClose={() => setConfirm(null)}
        onConfirm={rotate}
        title="换一个新的订阅地址？"
        description="当前地址会立即失效，已订阅的阅读器需要改成新地址。"
        confirmText="换新地址"
        tone="primary"
        loading={busy === "rotate"}
      />
      <ConfirmDialog
        open={confirm === "delete"}
        onClose={() => setConfirm(null)}
        onConfirm={remove}
        title="删除这个订阅？"
        description="地址立即失效，已收录的条目会一并删除；转发规则不受影响。"
        confirmText="删除订阅"
        loading={busy === "delete"}
      />
    </div>
  );
}
