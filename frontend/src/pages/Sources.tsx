import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router";
import {
  ArrowUpDown,
  CircleSlash,
  FolderClosed,
  LogIn,
  MoreHorizontal,
  RefreshCw,
  Search,
  Users,
} from "lucide-react";
import { api, errorMessage } from "../api";
import { fmtAgo } from "../lib/format";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardHeader } from "../components/ui/card";
import { DropdownMenu } from "../components/ui/dropdown";
import { EmptyState, ErrorState, SkeletonList } from "../components/ui/feedback";
import { Input, Select } from "../components/ui/input";
import { PageHeader } from "../components/ui/page-header";
import { Table, Td, Th, Tr } from "../components/ui/table";
import { toast } from "../components/ui/toast";
import { Tabs } from "../components/ui/tabs";
import { useFolders } from "../data/queries";
import { useAccount } from "../providers/account-provider";
import { cn } from "../lib/cn";
import { useUrlState } from "../lib/use-url-state";
import type { BulkSourceResult, Source } from "../types";

const LINK_BUTTON =
  "inline-flex h-9 items-center justify-center gap-2 rounded-control border border-line bg-surface px-3.5 text-sm font-medium text-fg transition hover:bg-surface-2";

type Filter = "all" | "ok" | "dead" | "off" | "join";
type Sort = "lag" | "title" | "synced";

const FILTERS: Filter[] = ["all", "ok", "dead", "off", "join"];
const SORTS: Sort[] = ["lag", "title", "synced"];

function matchesFilter(channel: Source, filter: Filter): boolean {
  if (filter === "ok") return channel.enabled && !channel.unreadable;
  if (filter === "dead") return Boolean(channel.unreadable);
  if (filter === "off") return !channel.enabled;
  if (filter === "join") return !channel.is_member;
  return true;
}

function telegramLink(channel: Source): string {
  return channel.username ? `https://t.me/${channel.username}` : `https://t.me/c/${channel.channel_id}`;
}

export default function SourcesPage() {
  const { accounts, selectedId, selected, select, loading: accountsLoading } = useAccount();
  const queryClient = useQueryClient();
  const { data: folders, isLoading, error, refetch } = useFolders(selectedId);
  // Folder, search, tab and sort are in the URL so a link reopens the same view.
  const [folderParam, setFolderParam] = useUrlState("folder");
  const [query, setQuery] = useUrlState("q");
  const [filterParam, setFilterParam] = useUrlState("filter", "all");
  const [sortParam, setSortParam] = useUrlState("sort", "lag");
  // Deep links from the account read-issue workbench: ?account=ID&source=ID.
  const [accountParam] = useUrlState("account");
  const [sourceParam, setSourceParam] = useUrlState("source");
  const accountParamId = accountParam ? Number(accountParam) : undefined;
  const accountParamValid =
    accountParamId !== undefined &&
    Number.isInteger(accountParamId) &&
    accounts.some((item) => item.id === accountParamId);
  const accountParamInvalid = Boolean(accountParam) && !accountsLoading && accounts.length > 0 && !accountParamValid;
  const effectiveAccountId = accountParamValid ? accountParamId : selectedId;
  const sourceId = sourceParam ? Number(sourceParam) : undefined;
  const activeFolder = folderParam ? Number(folderParam) : null;
  const filter = FILTERS.includes(filterParam as Filter) ? (filterParam as Filter) : "all";
  const sort = SORTS.includes(sortParam as Sort) ? (sortParam as Sort) : "lag";
  const [picked, setPicked] = useState<number[]>([]);

  useEffect(() => {
    if (accountParamValid && accountParamId !== undefined && accountParamId !== selectedId) {
      select(accountParamId);
    }
  }, [accountParamValid, accountParamId, selectedId, select]);

  const folder = useMemo(() => {
    if (!folders?.length) return undefined;
    return folders.find((item) => item.id === activeFolder) ?? folders[0];
  }, [folders, activeFolder]);

  // The source named in the URL may live in a different folder than the one
  // currently shown; switch to its folder once so the row is on screen.
  const sourceFolder = useMemo(() => {
    if (sourceId === undefined || !folders) return undefined;
    return folders.find((item) => item.channels.some((channel) => channel.id === sourceId));
  }, [folders, sourceId]);
  const sourceChannel = sourceFolder?.channels.find((channel) => channel.id === sourceId);
  const appliedSourceRef = useRef("");
  useEffect(() => {
    if (!sourceId || !sourceFolder) return;
    const key = `${sourceId}:${sourceFolder.id}`;
    if (appliedSourceRef.current === key) return;
    appliedSourceRef.current = key;
    if (folderParam !== String(sourceFolder.id)) setFolderParam(String(sourceFolder.id));
  }, [sourceId, sourceFolder, folderParam, setFolderParam]);

  // Bring the highlighted row into view once it has rendered.
  useEffect(() => {
    if (!sourceId || !folder?.channels.some((channel) => channel.id === sourceId)) return;
    const timer = window.setTimeout(() => {
      document
        .querySelector(`[data-source-id="${sourceId}"]`)
        ?.scrollIntoView({ block: "center", behavior: "smooth" });
    }, 150);
    return () => window.clearTimeout(timer);
  }, [sourceId, folder]);

  const channels = useMemo(() => {
    const list = folder?.channels ?? [];
    const needle = query.trim().toLowerCase();
    const filtered = list.filter(
      (channel) =>
        matchesFilter(channel, filter) &&
        (!needle ||
          channel.title.toLowerCase().includes(needle) ||
          (channel.username ?? "").toLowerCase().includes(needle))
    );
    return [...filtered].sort((left, right) => {
      if (sort === "title") return left.title.localeCompare(right.title, "zh-CN");
      if (sort === "synced") return (right.last_synced_at ?? "").localeCompare(left.last_synced_at ?? "");
      return (right.lag ?? 0) - (left.lag ?? 0);
    });
  }, [folder, query, filter, sort]);

  const counts = useMemo(() => {
    const list = folder?.channels ?? [];
    return {
      all: list.length,
      dead: list.filter((channel) => channel.unreadable).length,
      off: list.filter((channel) => !channel.enabled).length,
      join: list.filter((channel) => !channel.is_member).length,
    };
  }, [folder]);

  const invalidate = () => queryClient.invalidateQueries({ queryKey: ["folders", selectedId] });

  const sync = useMutation({
    mutationFn: () => api("/api/folders/sync", { json: { account_id: selectedId } }),
    onSuccess: async () => {
      await invalidate();
      toast.success("分组已同步");
    },
    onError: (err) => toast.error(errorMessage(err)),
  });

  const join = useMutation({
    mutationFn: (source: Source) => api(`/api/sources/${source.id}/join`, { method: "POST" }),
    onSuccess: async (_result, source) => {
      await invalidate();
      toast.success(`已加入「${source.title}」`);
    },
    onError: (err) => toast.error(errorMessage(err)),
  });

  const bulk = useMutation({
    // The ids travel with the call: a row menu acts on one channel while the
    // selection still holds something else.
    mutationFn: (payload: { ids: number[]; enabled: boolean }) =>
      api<BulkSourceResult>("/api/sources/bulk", {
        json: { account_id: selectedId, ids: payload.ids, enabled: payload.enabled },
      }),
    onSuccess: async (result, payload) => {
      setPicked([]);
      await invalidate();
      toast.success(`已${payload.enabled ? "启用" : "停用"} ${result.updated} 个频道`);
    },
    onError: (err) => toast.error(errorMessage(err)),
  });

  function toggle(id: number) {
    setPicked((current) => (current.includes(id) ? current.filter((item) => item !== id) : [...current, id]));
  }

  function toggleAll() {
    setPicked((current) => (current.length === channels.length ? [] : channels.map((channel) => channel.id)));
  }

  if (!selectedId) {
    return (
      <div>
        <PageHeader title="频道分组" description="读取 Telegram 账号中的文件夹（Folder）及其包含的频道" />
        <Card>
          <EmptyState
            icon={Users}
            title="请先添加 Telegram 账号"
            description="登录账号后即可读取它的频道分组"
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

  return (
    <div>
      <PageHeader
        title="频道分组"
        description="读取账号中的文件夹（Folder）及其包含的频道；未加入的频道需要先加入才能读取历史"
        actions={
          <Button
            variant="secondary"
            icon={RefreshCw}
            loading={sync.isPending}
            disabled={!selected?.connected}
            onClick={() => sync.mutate()}
          >
            同步分组
          </Button>
        }
      />

      {!selected?.connected ? (
        <div className="mb-4 rounded-control border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn">
          账号当前未连接（{selected?.status}），请先在「账号」页面重连。
        </div>
      ) : null}

      {accountParamInvalid ? (
        <div role="status" className="mb-4 rounded-control border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn">
          链接中的账号 #{accountParam} 不存在或已移除。
        </div>
      ) : null}

      {sourceParam && !isLoading && !error ? (
        sourceChannel ? (
          <div
            data-testid="source-deep-link-banner"
            className="mb-4 flex flex-wrap items-center gap-2 rounded-control border border-primary/30 bg-primary/5 px-3 py-2 text-xs text-fg"
          >
            <span className="min-w-0 break-words">
              已定位来源 #{sourceChannel.id}：{sourceChannel.title}
              {sourceChannel.username ? `（@${sourceChannel.username}）` : ""}
            </span>
            <Link
              className="ml-auto shrink-0 text-primary underline-offset-2 hover:underline"
              to={`/accounts?account=${effectiveAccountId}&issues=active`}
            >
              返回异常清单
            </Link>
          </div>
        ) : (
          <div
            data-testid="source-deep-link-missing"
            role="status"
            className="mb-4 flex flex-wrap items-center gap-2 rounded-control border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn"
          >
            <span className="min-w-0 break-words">
              未找到来源 #{sourceParam}（可能已移除、不属于该账号，或未归入任何已同步分组）。
            </span>
            <Link
              className="ml-auto shrink-0 text-primary underline-offset-2 hover:underline"
              to={`/accounts?account=${effectiveAccountId}&issues=active`}
            >
              返回异常清单
            </Link>
          </div>
        )
      ) : null}

      {error ? <ErrorState message={errorMessage(error)} onRetry={() => void refetch()} /> : null}

      {isLoading ? (
        <Card className="p-4">
          <SkeletonList rows={4} />
        </Card>
      ) : !folders?.length ? (
        <Card>
          <EmptyState
            icon={FolderClosed}
            title="还没有分组数据"
            description="点击右上角「同步分组」，从 Telegram 拉取文件夹与频道"
            action={
              <Button variant="primary" icon={RefreshCw} loading={sync.isPending} onClick={() => sync.mutate()}>
                立即同步
              </Button>
            }
          />
        </Card>
      ) : (
        <div className="grid gap-4 lg:grid-cols-[248px_1fr]">
          <Card className="h-fit overflow-hidden">
            <CardHeader title="分组" description={`共 ${folders.length} 个`} />
            <div className="space-y-1 p-2">
              {folders.map((item) => {
                const active = folder?.id === item.id;
                return (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => {
                      setFolderParam(String(item.id));
                      if (sourceParam) setSourceParam("");
                      setPicked([]);
                    }}
                    className={cn(
                      "flex w-full items-center justify-between gap-2 rounded-control px-2.5 py-2 text-left text-sm transition",
                      active ? "bg-primary/10 text-primary" : "text-fg-muted hover:bg-surface-2 hover:text-fg"
                    )}
                  >
                    <span className="min-w-0 truncate">
                      {item.emoticon ? `${item.emoticon} ` : ""}
                      {item.title}
                    </span>
                    <span className="shrink-0 text-[11px] text-fg-subtle">{item.peer_count}</span>
                  </button>
                );
              })}
            </div>
          </Card>

          <Card className="min-w-0 overflow-hidden">
            <CardHeader
              title={folder?.title ?? "频道"}
              description={`${folder?.kind === "chatlist" ? "分享文件夹" : "自定义文件夹"} · 同步于 ${fmtAgo(folder?.synced_at)} · ${folder?.channels.length ?? 0} 个频道`}
              actions={
                <div className="flex flex-wrap items-center gap-2">
                  <div className="relative">
                    <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-fg-subtle" />
                    <Input
                      value={query}
                      onChange={(event) => setQuery(event.target.value)}
                      placeholder="搜索频道"
                      className="h-8 w-40 pl-8 text-xs"
                    />
                  </div>
                  <Select
                    value={sort}
                    onChange={(event) => setSortParam(event.target.value)}
                    className="h-8 w-auto text-xs"
                    aria-label="排序"
                  >
                    <option value="lag">按落后排序</option>
                    <option value="title">按名称排序</option>
                    <option value="synced">按同步时间排序</option>
                  </Select>
                </div>
              }
            />

            <div className="flex flex-wrap items-center gap-2 border-b border-line px-3 py-2">
              <Tabs
                variant="segmented"
                value={filter}
                onChange={(value) => {
                  setFilterParam(value);
                  setPicked([]);
                }}
                items={[
                  { value: "all", label: `全部 ${counts.all}` },
                  { value: "dead", label: `无法读取 ${counts.dead}` },
                  { value: "off", label: `已停用 ${counts.off}` },
                  { value: "join", label: `未加入 ${counts.join}` },
                ]}
              />
              {picked.length ? (
                <div className="ml-auto flex flex-wrap items-center gap-1.5">
                  <span className="text-xs text-fg-muted">已选 {picked.length} 个</span>
                  <Button
                    size="sm"
                    variant="secondary"
                    loading={bulk.isPending}
                    onClick={() => bulk.mutate({ ids: picked, enabled: true })}
                  >
                    启用
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    icon={CircleSlash}
                    loading={bulk.isPending}
                    onClick={() => bulk.mutate({ ids: picked, enabled: false })}
                  >
                    停用
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => setPicked([])}>
                    取消
                  </Button>
                </div>
              ) : (
                <span className="ml-auto hidden items-center gap-1 text-[11px] text-fg-subtle sm:flex">
                  <ArrowUpDown className="h-3 w-3" aria-hidden />
                  勾选后可批量启用或停用
                </span>
              )}
            </div>

            {!folder?.channels.length ? (
              <EmptyState icon={FolderClosed} title="该分组下没有频道" description="在 Telegram 里把频道加入这个文件夹后重新同步" />
            ) : !channels.length ? (
              <EmptyState icon={Search} title="没有匹配的频道" description="换个筛选条件或搜索词试试" />
            ) : (
              <>
                <ul className="divide-y divide-line sm:hidden">
                  {channels.map((channel) => (
                    <li
                      key={channel.id}
                      data-source-id={channel.id}
                      data-highlighted={channel.id === sourceId ? "true" : undefined}
                      className={cn(
                        "flex items-start gap-3 px-3 py-3",
                        !channel.enabled && "opacity-70",
                        channel.id === sourceId && "bg-primary/5 ring-1 ring-inset ring-primary/40"
                      )}
                    >
                      <input
                        type="checkbox"
                        aria-label={`选择 ${channel.title}`}
                        className="mt-1 h-4 w-4 shrink-0 accent-[hsl(var(--primary))]"
                        checked={picked.includes(channel.id)}
                        onChange={() => toggle(channel.id)}
                      />
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-sm font-medium text-fg">{channel.title}</div>
                        <div className="truncate text-[11px] text-fg-subtle">
                          {channel.username ? `@${channel.username}` : channel.channel_id}
                        </div>
                        <div className="mt-1 flex flex-wrap gap-1">
                          {channel.enabled ? null : <Badge tone="neutral">已停用</Badge>}
                          {channel.is_member ? <Badge tone="success">已加入</Badge> : <Badge tone="warn">未加入</Badge>}
                          {channel.noforwards ? <Badge tone="danger">禁转发</Badge> : null}
                          {channel.unreadable ? (
                            <Badge tone="warn" title={channel.block_reason ?? "Telegram 不提供该频道的历史"}>
                              无法读取
                            </Badge>
                          ) : null}
                          {channel.lag && !channel.unreadable ? <Badge tone="warn">落后 {channel.lag}</Badge> : null}
                        </div>
                      </div>
                      <DropdownMenu
                        align="right"
                        trigger={<Button size="icon-sm" variant="ghost" icon={MoreHorizontal} aria-label="更多操作" />}
                        items={[
                          {
                            label: channel.enabled ? "停用这个频道" : "启用这个频道",
                            onSelect: () => bulk.mutate({ ids: [channel.id], enabled: !channel.enabled }),
                          },
                          {
                            label: "在 Telegram 打开",
                            onSelect: () => window.open(telegramLink(channel), "_blank", "noreferrer"),
                          },
                        ]}
                      />
                    </li>
                  ))}
                </ul>
                <div className="hidden sm:block">
              <Table>
                <thead>
                  <tr>
                    <Th className="w-8">
                      <input
                        type="checkbox"
                        aria-label="全选"
                        className="h-3.5 w-3.5 accent-[hsl(var(--primary))]"
                        checked={picked.length > 0 && picked.length === channels.length}
                        onChange={toggleAll}
                      />
                    </Th>
                    <Th>频道</Th>
                    <Th>状态</Th>
                    <Th className="text-right">游标</Th>
                    <Th className="text-right">操作</Th>
                  </tr>
                </thead>
                <tbody>
                  {channels.map((channel) => (
                    <Tr
                      key={channel.id}
                      data-source-id={channel.id}
                      data-highlighted={channel.id === sourceId ? "true" : undefined}
                      className={cn(
                        !channel.enabled && "opacity-70",
                        channel.id === sourceId && "bg-primary/5 ring-1 ring-inset ring-primary/40"
                      )}
                    >
                      <Td>
                        <input
                          type="checkbox"
                          aria-label={`选择 ${channel.title}`}
                          className="h-3.5 w-3.5 accent-[hsl(var(--primary))]"
                          checked={picked.includes(channel.id)}
                          onChange={() => toggle(channel.id)}
                        />
                      </Td>
                      <Td>
                        <div className="max-w-[280px] truncate font-medium text-fg">{channel.title}</div>
                        <div className="text-[11px] text-fg-subtle">
                          {channel.username ? `@${channel.username}` : channel.channel_id}
                        </div>
                      </Td>
                      <Td>
                        <div className="flex flex-wrap gap-1">
                          {channel.enabled ? null : <Badge tone="neutral">已停用</Badge>}
                          {channel.is_member ? <Badge tone="success">已加入</Badge> : <Badge tone="warn">未加入</Badge>}
                          {channel.noforwards ? <Badge tone="danger">禁转发</Badge> : null}
                          {!channel.can_read ? <Badge tone="neutral">无读取权限</Badge> : null}
                          {channel.unreadable ? (
                            <Badge
                              tone="warn"
                              title={
                                channel.block_reason
                                  ? `Telegram 不提供该频道的内容：${channel.block_reason}`
                                  : "Telegram 对该频道的最新消息请求返回空，历史无法读取（年龄分级、地区限制或频道已被封禁）"
                              }
                            >
                              无法读取
                            </Badge>
                          ) : null}
                        </div>
                      </Td>
                      <Td className="text-right font-mono text-[11px] text-fg-subtle">
                        #{channel.last_msg_id}
                        {channel.lag && !channel.unreadable ? (
                          <Badge tone="warn" className="ml-2 font-sans">
                            落后 {channel.lag}
                          </Badge>
                        ) : null}
                      </Td>
                      <Td className="text-right">
                        <div className="flex items-center justify-end gap-1">
                          {channel.is_member ? null : (
                            <Button
                              size="sm"
                              variant="secondary"
                              icon={LogIn}
                              loading={join.isPending && join.variables?.id === channel.id}
                              onClick={() => join.mutate(channel)}
                            >
                              加入
                            </Button>
                          )}
                          <DropdownMenu
                            align="right"
                            trigger={
                              <Button size="icon-sm" variant="ghost" icon={MoreHorizontal} aria-label="更多操作" />
                            }
                            items={[
                              {
                                label: channel.enabled ? "停用这个频道" : "启用这个频道",
                                onSelect: () => bulk.mutate({ ids: [channel.id], enabled: !channel.enabled }),
                              },
                              {
                                label: "在 Telegram 打开",
                                onSelect: () => window.open(telegramLink(channel), "_blank", "noreferrer"),
                              },
                            ]}
                          />
                        </div>
                      </Td>
                    </Tr>
                  ))}
                </tbody>
              </Table>
                </div>
              </>
            )}
          </Card>
        </div>
      )}
    </div>
  );
}
