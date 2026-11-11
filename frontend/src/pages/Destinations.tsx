import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router";
import { ListPlus, Plus, RefreshCw, Send, ShieldCheck, Trash2, Users } from "lucide-react";
import { api, errorMessage } from "../api";
import { fmtAgo } from "../lib/format";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card } from "../components/ui/card";
import { ConfirmDialog, Dialog } from "../components/ui/dialog";
import { EmptyState, ErrorState, SkeletonList } from "../components/ui/feedback";
import { Field, Input, Textarea } from "../components/ui/input";
import { PageHeader } from "../components/ui/page-header";
import { toast } from "../components/ui/toast";
import { useDestinations } from "../data/queries";
import { useAccount } from "../providers/account-provider";
import type {
  Candidate,
  Destination,
  DestinationAudit,
  DestinationSyncResult,
  TestMessageResult,
} from "../types";

const LINK_BUTTON =
  "inline-flex h-9 items-center justify-center gap-2 rounded-control border border-line bg-surface px-3.5 text-sm font-medium text-fg transition hover:bg-surface-2";

export default function DestinationsPage() {
  const { selectedId, selected } = useAccount();
  const queryClient = useQueryClient();
  const { data, isLoading, error, refetch } = useDestinations(selectedId);
  const [pickOpen, setPickOpen] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [candidates, setCandidates] = useState<Candidate[] | null>(null);
  const [loadingCandidates, setLoadingCandidates] = useState(false);
  const [title, setTitle] = useState("");
  const [about, setAbout] = useState("");
  const [removing, setRemoving] = useState<Destination | null>(null);

  const invalidate = () => queryClient.invalidateQueries({ queryKey: ["destinations", selectedId] });

  const sync = useMutation({
    mutationFn: () =>
      api<DestinationSyncResult>("/api/destinations/sync", {
        method: "POST",
        query: { account_id: selectedId },
      }),
    onSuccess: async (result) => {
      await invalidate();
      toast.success(
        `同步完成：共 ${result.total} 个可发帖频道，新增 ${result.added} 个` +
          (result.lost ? `，失效 ${result.lost} 个` : ""),
      );
    },
    onError: (err) => toast.error(errorMessage(err)),
  });

  const add = useMutation({
    mutationFn: (channelId: number) =>
      api("/api/destinations", { json: { account_id: selectedId, channel_id: channelId } }),
    onSuccess: async () => {
      await invalidate();
      setPickOpen(false);
      toast.success("已添加为目标频道");
    },
    onError: (err) => toast.error(errorMessage(err)),
  });

  const create = useMutation({
    mutationFn: () => api("/api/destinations/create", { json: { account_id: selectedId, title, about } }),
    onSuccess: async () => {
      await invalidate();
      setCreateOpen(false);
      setTitle("");
      setAbout("");
      toast.success("频道已创建并加入目标列表");
    },
    onError: (err) => toast.error(errorMessage(err)),
  });

  const test = useMutation({
    mutationFn: (item: Destination) =>
      api<TestMessageResult>(`/api/destinations/${item.id}/test`, { method: "POST" }),
    onSuccess: async () => {
      await invalidate();
      toast.success("测试消息已发送", { description: "去目标频道看一眼，收到就说明这条链路是通的。" });
    },
    onError: (err) => toast.error("发送失败", { description: errorMessage(err) }),
  });

  const audit = useMutation({
    mutationFn: (item: Destination) =>
      api<DestinationAudit>(`/api/destinations/${item.id}/audit`, { method: "POST" }),
    onSuccess: async (result) => {
      await invalidate();
      if (!result.missing_count && !result.foreign_count) {
        toast.success("对账一致", {
          description: result.busy
            ? `读了最近 ${result.scanned} 条消息；有一批发在途中，最新几条留到下次再看。`
            : `读了最近 ${result.scanned} 条消息，和投递记录完全对得上。`,
        });
        return;
      }
      const parts = [
        result.missing_count ? `${result.missing_count} 条记录里的消息在频道里找不到了` : "",
        result.foreign_count ? `${result.foreign_count} 条频道里的消息没有投递记录` : "",
      ].filter(Boolean);
      toast.warning("发现不一致", { description: parts.join("；") });
    },
    onError: (err) => toast.error("对账失败", { description: errorMessage(err) }),
  });

  const remove = useMutation({
    mutationFn: (item: Destination) => api(`/api/destinations/${item.id}`, { method: "DELETE" }),
    onSuccess: async () => {
      await invalidate();
      setRemoving(null);
      toast.success("已移除");
    },
    onError: (err) => {
      setRemoving(null);
      toast.error(errorMessage(err));
    },
  });

  async function openPicker() {
    setPickOpen(true);
    setCandidates(null);
    setLoadingCandidates(true);
    try {
      const result = await api<Candidate[]>("/api/destinations/candidates", { query: { account_id: selectedId } });
      setCandidates(result);
    } catch (err) {
      toast.error(errorMessage(err));
    } finally {
      setLoadingCandidates(false);
    }
  }

  if (!selectedId) {
    return (
      <div>
        <PageHeader title="目标频道" description="转发目标必须是你拥有发帖权限的频道" />
        <Card>
          <EmptyState
            icon={Users}
            title="请先添加 Telegram 账号"
            description="登录账号后才能读取你拥有发帖权限的频道"
            action={
              <Link className={LINK_BUTTON} to="/accounts">
                去登录账号
              </Link>
            }
          />
        </Card>
      </div>
    );
  }

  const lastSynced = data?.[0]?.last_synced_at;

  return (
    <div>
      <PageHeader
        title="目标频道"
        description="转发目标必须是你拥有发帖权限的频道（自己的频道或你是管理员）"
        actions={
          <>
            <Button
              variant="secondary"
              icon={RefreshCw}
              loading={sync.isPending}
              disabled={!selected?.connected}
              onClick={() => sync.mutate()}
            >
              立即同步
            </Button>
            <Button variant="secondary" icon={ListPlus} disabled={!selected?.connected} onClick={() => void openPicker()}>
              选择已有频道
            </Button>
            <Button variant="primary" icon={Plus} disabled={!selected?.connected} onClick={() => setCreateOpen(true)}>
              新建频道
            </Button>
          </>
        }
      />

      <p className="mb-4 text-xs text-fg-subtle">
        程序每 5 分钟自动同步一次你拥有发帖权限的频道{lastSynced ? `，上次同步 ${fmtAgo(lastSynced)}` : ""}。
      </p>

      {error ? <ErrorState message={errorMessage(error)} onRetry={() => void refetch()} /> : null}

      {isLoading ? (
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {Array.from({ length: 3 }).map((_, index) => (
            <Card key={index} className="p-4">
              <SkeletonList rows={2} />
            </Card>
          ))}
        </div>
      ) : !data?.length ? (
        <Card>
          <EmptyState
            icon={Send}
            title="还没有目标频道"
            description="可以新建一个私有频道，或从你管理的频道中选择一个"
            action={
              <Button variant="primary" icon={Plus} onClick={() => setCreateOpen(true)}>
                新建频道
              </Button>
            }
          />
        </Card>
      ) : (
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {data.map((item) => (
            <Card key={item.id} className="flex flex-col p-4">
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="truncate text-sm font-semibold text-fg">{item.title}</div>
                  <div className="mt-0.5 truncate text-xs text-fg-subtle">
                    {item.username ? `@${item.username}` : item.channel_id}
                  </div>
                </div>
                {item.can_post ? <Badge tone="success">可发帖</Badge> : <Badge tone="danger">无发帖权限</Badge>}
              </div>
              <dl className="mt-3 grid grid-cols-3 gap-1 rounded-control bg-surface-2/60 px-2 py-2 text-center">
                <div>
                  <dt className="text-[10px] text-fg-subtle">规则</dt>
                  <dd className="text-xs font-semibold tabular-nums text-fg">{item.stats?.routes ?? 0}</dd>
                </div>
                <div>
                  <dt className="text-[10px] text-fg-subtle">24h 已发送</dt>
                  <dd className="text-xs font-semibold tabular-nums text-fg">{item.stats?.sent_24h ?? 0}</dd>
                </div>
                <div>
                  <dt className="text-[10px] text-fg-subtle">最近投递</dt>
                  <dd className="truncate text-xs text-fg-muted">
                    {item.stats?.last_sent_at ? fmtAgo(item.stats.last_sent_at) : "—"}
                  </dd>
                </div>
              </dl>
              <div className="mt-2 flex items-center justify-between gap-2">
                <span className="truncate text-[11px] text-fg-subtle">
                  {item.last_audit_at ? `对账于 ${fmtAgo(item.last_audit_at)}` : "尚未对账"}
                </span>
                <div className="flex shrink-0 items-center gap-1">
                  {item.audit?.missing_count ? (
                    <Badge tone="danger">{item.audit.missing_count} 条已删</Badge>
                  ) : null}
                  {item.audit?.foreign_count ? (
                    <Badge tone="warn">{item.audit.foreign_count} 条未记账</Badge>
                  ) : null}
                  {item.audit && !item.audit.missing_count && !item.audit.foreign_count ? (
                    <Badge tone="success">一致</Badge>
                  ) : null}
                  <Button
                    size="sm"
                    variant="ghost"
                    icon={ShieldCheck}
                    loading={audit.isPending && audit.variables?.id === item.id}
                    disabled={!selected?.connected}
                    onClick={() => audit.mutate(item)}
                  >
                    对账
                  </Button>
                </div>
              </div>
              {item.last_error ? (
                <p className="mt-2 line-clamp-2 text-[11px] text-danger">{item.last_error}</p>
              ) : null}
              <div className="mt-auto flex items-center justify-between gap-2 pt-3 text-[11px] text-fg-subtle">
                <span>{item.slowmode_seconds ? `慢速模式 ${item.slowmode_seconds}s` : "无慢速限制"}</span>
                <div className="flex items-center gap-1">
                  <Button
                    size="sm"
                    variant="ghost"
                    icon={Send}
                    loading={test.isPending && test.variables?.id === item.id}
                    disabled={!item.can_post || !selected?.connected}
                    onClick={() => test.mutate(item)}
                  >
                    测试
                  </Button>
                  <Button size="sm" variant="ghost" icon={Trash2} onClick={() => setRemoving(item)}>
                    移除
                  </Button>
                </div>
              </div>
            </Card>
          ))}
        </div>
      )}

      <Dialog
        open={pickOpen}
        onClose={() => setPickOpen(false)}
        title="选择目标频道"
        description="只列出你拥有发帖权限、且还没添加过的频道"
        size="md"
      >
        {loadingCandidates ? (
          <SkeletonList rows={4} />
        ) : candidates?.length ? (
          <div className="space-y-1.5">
            {candidates.map((item) => (
              <button
                key={item.channel_id}
                type="button"
                className="flex w-full items-center justify-between gap-3 rounded-control border border-line px-3 py-2 text-left transition hover:border-primary/40 hover:bg-surface-2 disabled:opacity-60"
                onClick={() => add.mutate(item.channel_id)}
                disabled={add.isPending}
              >
                <span className="min-w-0">
                  <span className="block truncate text-sm text-fg">{item.title}</span>
                  <span className="block text-[11px] text-fg-subtle">
                    {item.username ? `@${item.username}` : item.channel_id} ·{" "}
                    {item.broadcast ? "频道" : item.megagroup ? "群组" : "其他"}
                    {item.participants ? ` · ${item.participants} 位成员` : ""}
                  </span>
                </span>
                <span className="shrink-0 text-xs font-medium text-primary">添加</span>
              </button>
            ))}
          </div>
        ) : (
          <EmptyState icon={Send} title="没有可添加的频道" description="你需要是频道创建者，或是拥有发帖权限的管理员" />
        )}
      </Dialog>

      <Dialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        title="新建目标频道"
        description="将创建一个私有广播频道，创建后自动加入目标列表"
        size="sm"
        footer={
          <>
            <Button variant="ghost" onClick={() => setCreateOpen(false)} disabled={create.isPending}>
              取消
            </Button>
            <Button
              variant="primary"
              loading={create.isPending}
              disabled={!title.trim()}
              onClick={() => create.mutate()}
            >
              创建
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <Field label="频道名称" required htmlFor="dest-title">
            <Input
              id="dest-title"
              value={title}
              onChange={(event) => setTitle(event.target.value)}
              placeholder="例如：我的聚合频道"
            />
          </Field>
          <Field label="简介（可选）" htmlFor="dest-about">
            <Textarea
              id="dest-about"
              rows={3}
              value={about}
              onChange={(event) => setAbout(event.target.value)}
              placeholder="这个频道会转发什么内容"
            />
          </Field>
        </div>
      </Dialog>

      <ConfirmDialog
        open={Boolean(removing)}
        onClose={() => setRemoving(null)}
        onConfirm={() => removing && remove.mutate(removing)}
        title="移除目标频道"
        description={`确定移除「${removing?.title ?? ""}」？关联的转发规则需要自行删除。`}
        confirmText="移除"
        loading={remove.isPending}
      />
    </div>
  );
}
