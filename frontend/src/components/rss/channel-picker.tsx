import { useEffect, useMemo, useState } from "react";
import { useRssChannels } from "../../data/queries";
import { Button } from "../ui/button";
import { Dialog } from "../ui/dialog";
import { Input } from "../ui/input";

/** Pick more channels for an existing subscription. */
export function ChannelPicker({
  open,
  accountId,
  taken,
  onClose,
  onConfirm,
  busy,
}: {
  open: boolean;
  accountId: number;
  taken: number[];
  onClose: () => void;
  onConfirm: (ids: number[]) => void;
  busy: boolean;
}) {
  const [search, setSearch] = useState("");
  const [picked, setPicked] = useState<number[]>([]);
  const channels = useRssChannels(open ? accountId : undefined, search.trim());

  useEffect(() => {
    if (open) {
      setPicked([]);
      setSearch("");
    }
  }, [open]);

  const rows = useMemo(
    () => (channels.data?.channels ?? []).filter((row) => !taken.includes(row.id)),
    [channels.data, taken],
  );

  return (
    <Dialog
      open={open}
      onClose={onClose}
      title="添加频道"
      description="一个订阅可以覆盖多个频道，条目按发布时间混排。"
      footer={
        <>
          <Button size="sm" variant="ghost" onClick={onClose}>
            取消
          </Button>
          <Button
            size="sm"
            variant="primary"
            loading={busy}
            disabled={picked.length === 0}
            onClick={() => onConfirm(picked)}
          >
            添加 {picked.length ? picked.length + " 个" : ""}
          </Button>
        </>
      }
    >
      <div className="space-y-3">
        <Input placeholder="按标题或用户名搜索" value={search} onChange={(event) => setSearch(event.target.value)} />
        {channels.isLoading ? <p className="text-xs text-fg-muted">正在读取频道…</p> : null}
        {!channels.isLoading && rows.length === 0 ? (
          <p className="text-xs text-fg-muted">没有可添加的频道（全部已在订阅里，或搜索无结果）。</p>
        ) : null}
        <div className="max-h-[52vh] space-y-1 overflow-y-auto pr-1 scrollbar-thin">
          {rows.map((row) => (
            <label
              key={row.id}
              className="flex cursor-pointer items-start gap-2 rounded-control px-2 py-1.5 text-sm text-fg hover:bg-surface-2"
            >
              <input
                type="checkbox"
                className="mt-0.5 h-4 w-4 accent-[hsl(var(--primary))]"
                checked={picked.includes(row.id)}
                onChange={(event) =>
                  setPicked((current) =>
                    event.target.checked ? [...current, row.id] : current.filter((id) => id !== row.id),
                  )
                }
              />
              <span className="min-w-0">
                <span className="block truncate">{row.title || row.channel_id}</span>
                <span className="block truncate text-[11px] text-fg-subtle">
                  {row.username ? "@" + row.username : String(row.channel_id)}
                  {row.unreadable ? " · 无法读取" : ""}
                  {row.enabled ? "" : " · 已停用"}
                </span>
              </span>
            </label>
          ))}
        </div>
      </div>
    </Dialog>
  );
}
