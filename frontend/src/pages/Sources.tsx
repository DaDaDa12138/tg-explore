import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useNavigate } from "react-router";
import {
  ArrowUpDown,
  ChevronLeft,
  ChevronRight,
  CircleSlash,
  ExternalLink,
  FolderClosed,
  LogIn,
  MoreHorizontal,
  RefreshCw,
  Search,
  Users,
} from "lucide-react";
import { api, errorMessage } from "../api";
import { fmtAgo } from "../lib/format";
import { Badge, type Tone } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardHeader } from "../components/ui/card";
import { ConfirmDialog, Drawer } from "../components/ui/dialog";
import { DropdownMenu } from "../components/ui/dropdown";
import { EmptyState, ErrorState, SkeletonList } from "../components/ui/feedback";
import { Input, Select } from "../components/ui/input";
import { PageHeader } from "../components/ui/page-header";
import { Table, Td, Th, Tr } from "../components/ui/table";
import { toast } from "../components/ui/toast";
import { Tabs } from "../components/ui/tabs";
import { useFolders, useSourceDetail, useSourceList, type SourceListView } from "../data/queries";
import { useAccount } from "../providers/account-provider";
import { cn } from "../lib/cn";
import { useUrlPatch, useUrlState } from "../lib/use-url-state";
import type { BulkSourceResult, SourceDetail, SourceListRow } from "../types";

const LINK_BUTTON =
  "inline-flex h-9 items-center justify-center gap-2 rounded-control border border-line bg-surface px-3.5 text-sm font-medium text-fg transition hover:bg-surface-2";

const PAGE_SIZE = 25;

type StatusFilter = "all" | "enabled" | "off" | "unreadable" | "read_error" | "not_joined";
type SortKey = "lag" | "title" | "synced" | "updated" | "id";

const FILTER_VALUES: StatusFilter[] = ["all", "enabled", "off", "unreadable", "read_error", "not_joined"];
const SORT_VALUES: SortKey[] = ["lag", "title", "synced", "updated", "id"];
const FILTER_ALIASES: Record<string, StatusFilter> = { ok: "enabled", dead: "unreadable", join: "not_joined" };

const MODE_LABEL: Record<string, string> = { forward: "转发", copy: "复制", reupload: "重传" };
const RULE_STATUS: Record<string, { label: string; tone: Tone }> = {
  effective: { label: "生效", tone: "success" },
  overridden: { label: "被覆盖", tone: "warn" },
  disabled: { label: "已停用", tone: "neutral" },
  not_effective: { label: "不生效", tone: "neutral" },
};
const RULE_REASON: Record<string, string> = {
  effective: "当前 ingest 会使用这条规则",
  route_disabled: "规则已停用，不参与投递",
  overridden_by_source_route: "同一目标有单频道规则，单频道规则优先",
  overridden_same_destination: "同一目标已有生效规则，只生效一条",
  not_effective: "不满足该来源的投递条件",
};

function parseId(raw: string): number | undefined {
  if (!raw) return undefined;
  const value = Number(raw);
  return Number.isInteger(value) && value > 0 ? value : undefined;
}

function parseFilter(raw: string): StatusFilter {
  const mapped = FILTER_ALIASES[raw] ?? raw;
  return (FILTER_VALUES as string[]).includes(mapped) ? (mapped as StatusFilter) : "all";
}

function parseSort(raw: string): SortKey {
  return (SORT_VALUES as string[]).includes(raw) ? (raw as SortKey) : "lag";
}

function parsePage(raw: string): number {
  const value = Number(raw);
  return Number.isInteger(value) && value >= 1 ? value : 1;
}

function telegramLink(row: { username: string | null; channel_id: number }): string {
  return row.username ? `https://t.me/${row.username}` : `https://t.me/c/${row.channel_id}`;
}

/**
 * Recorded facts only: a caught-up cursor with a live read error is not
 * "caught up" — we cannot confirm the latest message was actually read.
 */
function readStateLabel(item: SourceListRow): string {
  if (!item.enabled) return "已停用";
  if (item.unreadable) return "频道历史不可读";
  if (item.read_state === "unknown") return "读取进度未知（尚未同步）";
  if (item.read_state === "behind") return `落后 ${item.lag} 条`;
  if (item.read_state === "read_error") {
    return item.last_msg_id >= item.head_msg_id
      ? "已记录游标无差距，当前读取状态异常，无法确认最新"
      : "读取异常，无法确认最新";
  }
  if (item.error_code || item.error_label) {
    return item.last_msg_id >= item.head_msg_id
      ? "已记录游标无差距，当前读取状态异常，无法确认最新"
      : "已追平已记录游标，但当前读取异常，无法确认最新";
  }
  return "已追平到最新";
}

function RowBadges({ row }: { row: SourceListRow }) {
  return (
    <>
      {row.enabled ? null : <Badge tone="neutral">已停用</Badge>}
      {row.is_member ? null : <Badge tone="warn">未加入</Badge>}
      {row.noforwards ? <Badge tone="danger">禁转发</Badge> : null}
      {row.restricted ? <Badge tone="neutral">受限</Badge> : null}
      {row.unreadable ? (
        <Badge tone="warn" title={row.block_label ?? undefined}>
          无法读取
        </Badge>
      ) : null}
      {row.enabled && row.error_code ? (
        <Badge tone="warn" title={row.error_label ?? row.error_code}>
          读取异常
        </Badge>
      ) : null}
      {row.read_state === "behind" && row.lag > 0 ? <Badge tone="warn">落后 {row.lag}</Badge> : null}
      {row.rule_count > 0 ? (
        <Badge tone="neutral">规则 {row.rule_count}</Badge>
      ) : (
        <Badge tone="neutral">无生效规则</Badge>
      )}
      {row.folders.slice(0, 2).map((folder) => (
        <Badge key={folder.id} tone="neutral" className="max-w-[140px] truncate" title={folder.title}>
          {folder.title}
        </Badge>
      ))}
      {row.folders.length > 2 ? <Badge tone="neutral">+{row.folders.length - 2}</Badge> : null}
    </>
  );
}

interface DetailProps {
  detail: SourceDetail;
  accountId: number;
  connected: boolean;
  toggling: boolean;
  joining: boolean;
  onToggle: (row: SourceListRow, enabled: boolean) => void;
  onJoin: (row: SourceListRow) => void;
}

/** One source: current effective rules, every configured rule, delivery counts. */
function SourceDetailContent({ detail, accountId, connected, toggling, joining, onToggle, onJoin }: DetailProps) {
  const item = detail.item;
  const counts = detail.delivery_counts;
  const notEffective = Math.max(
    0,
    detail.configured_rules.length -
      detail.effective_rule_count -
      detail.overridden_rule_count -
      detail.disabled_rule_count
  );
  return (
    <div className="space-y-5">
      <section>
        <div className="mb-2 flex flex-wrap gap-1">
          <RowBadges row={item} />
        </div>
        <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-xs sm:grid-cols-3">
          <div>
            <dt className="text-fg-subtle">来源 ID</dt>
            <dd className="font-mono text-fg">#{item.id}</dd>
          </div>
          <div>
            <dt className="text-fg-subtle">Telegram 频道 ID</dt>
            <dd className="truncate font-mono text-fg">{item.channel_id}</dd>
          </div>
          <div>
            <dt className="text-fg-subtle">类型</dt>
            <dd className="text-fg">{item.kind || "未知"}</dd>
          </div>
          <div>
            <dt className="text-fg-subtle">规则数</dt>
            <dd className="text-fg">{item.rule_count}</dd>
          </div>
          <div>
            <dt className="text-fg-subtle">最近同步</dt>
            <dd className="text-fg">{fmtAgo(item.last_synced_at)}</dd>
          </div>
          <div>
            <dt className="text-fg-subtle">记录更新</dt>
            <dd className="text-fg">{fmtAgo(item.record_updated_at)}</dd>
          </div>
        </dl>
        <div className="mt-3 rounded-control border border-line bg-surface-2 px-3 py-2 text-xs">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-fg">
            <span>
              已记录游标 <span className="font-mono">#{item.last_msg_id}</span>
            </span>
            <span>
              最新消息 <span className="font-mono">#{item.head_msg_id}</span>
            </span>
            {item.lag > 0 ? <span className="text-warn">差距 {item.lag}</span> : null}
          </div>
          <div className="mt-1 text-fg-muted">读取状态：{readStateLabel(item)}</div>
          {item.error_label ? <div className="mt-1 text-warn">最近错误：{item.error_label}</div> : null}
          {item.block_label ? <div className="mt-1 text-fg-subtle">无法读取原因：{item.block_label}</div> : null}
        </div>
      </section>

      <section>
        <h3 className="mb-1.5 text-xs font-semibold text-fg">当前生效规则（{detail.effective_rule_count}）</h3>
        {item.rules.length === 0 ? (
          <p className="text-xs text-fg-muted">当前没有生效规则：该来源的新消息不会被投递。</p>
        ) : (
          <ul className="space-y-1.5">
            {item.rules.map((rule) => (
              <li key={rule.id} className="rounded-control border border-line px-2.5 py-2 text-xs">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="font-medium text-fg">规则 #{rule.id}</span>
                  <Badge tone="neutral">{MODE_LABEL[rule.mode] ?? rule.mode}</Badge>
                  <Badge tone="neutral">
                    {rule.scope === "source" ? "单频道规则" : `分组「${rule.folder_title ?? "—"}」`}
                  </Badge>
                </div>
                <div className="mt-1 text-fg-muted">
                  投递到：{rule.destination_title}
                  {rule.destination_username ? `（@${rule.destination_username}）` : ""}
                </div>
              </li>
            ))}
          </ul>
        )}
        <Link
          className="mt-1.5 inline-block text-[11px] text-primary hover:underline"
          to={`/routes?account=${accountId}&source=${item.id}`}
        >
          在规则页查看该来源
        </Link>
      </section>

      <section>
        <h3 className="mb-1.5 text-xs font-semibold text-fg">已配置规则（{detail.configured_rules.length}）</h3>
        <div className="mb-2 flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-fg-muted">
          <span>生效 {detail.effective_rule_count}</span>
          <span>被覆盖 {detail.overridden_rule_count}</span>
          <span>已停用 {detail.disabled_rule_count}</span>
          <span>不生效 {notEffective}</span>
        </div>
        {detail.configured_rules.length === 0 ? (
          <p className="text-xs text-fg-muted">该来源没有任何已配置规则（单频道或分组）。</p>
        ) : (
          <ul className="space-y-1.5">
            {detail.configured_rules.map((rule) => {
              const status = RULE_STATUS[rule.status] ?? { label: rule.status, tone: "neutral" as Tone };
              return (
                <li
                  key={rule.id}
                  className={cn(
                    "rounded-control border border-line px-2.5 py-2 text-xs",
                    rule.status === "effective" && "border-primary/40 bg-primary/5"
                  )}
                >
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-medium text-fg">规则 #{rule.id}</span>
                    <Badge tone={status.tone}>{status.label}</Badge>
                    <Badge tone="neutral">{MODE_LABEL[rule.mode] ?? rule.mode}</Badge>
                    <Badge tone="neutral">
                      {rule.scope === "source" ? "单频道规则" : `分组「${rule.folder_title ?? "—"}」`}
                    </Badge>
                  </div>
                  <div className="mt-1 text-fg-muted">
                    投递到：{rule.destination_title}
                    {rule.destination_username ? `（@${rule.destination_username}）` : ""}
                  </div>
                  <div className="mt-1 text-fg-subtle">
                    {RULE_REASON[rule.reason] ?? rule.reason}
                    {rule.winner_rule_id ? ` · 由规则 #${rule.winner_rule_id} 生效` : ""}
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </section>

      <section>
        <h3 className="mb-1.5 text-xs font-semibold text-fg">投递记录</h3>
        <div className="flex flex-wrap gap-1.5">
          <Badge tone="neutral">全部 {counts.total}</Badge>
          <Badge tone="success">已发送 {counts.sent}</Badge>
          <Badge tone="danger">失败 {counts.failed}</Badge>
          <Badge tone="warn">待处理 {counts.pending}</Badge>
          <Badge tone="neutral">已跳过 {counts.skipped}</Badge>
        </div>
        <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-xs">
          <Link
            className="text-primary hover:underline"
            to={`/deliveries?account=${accountId}&source=${item.id}&status=failed`}
          >
            该频道失败投递
          </Link>
          <Link className="text-primary hover:underline" to={`/deliveries?account=${accountId}&source=${item.id}`}>
            该频道全部投递
          </Link>
          <Link className="text-primary hover:underline" to={`/deliveries?account=${accountId}&status=failed`}>
            该账号全部历史失败
          </Link>
        </div>
        <p className="mt-1.5 text-[11px] text-fg-subtle">
          投递按记录中的 Source.id 归属；无法证明来源的历史记录仍留在账号历史中，不计入本频道。
        </p>
      </section>

      {!item.is_member && !connected ? (
        <p className="text-[11px] text-fg-subtle">该来源未加入，账号当前未连接；在「账号」页面重连后可尝试加入。</p>
      ) : null}

      <div className="flex flex-wrap items-center gap-2 border-t border-line pt-4">
        <Button
          variant={item.enabled ? "secondary" : "primary"}
          icon={item.enabled ? CircleSlash : undefined}
          loading={toggling}
          onClick={() => onToggle(item, !item.enabled)}
        >
          {item.enabled ? "停用" : "启用"}
        </Button>
        {!item.is_member && connected ? (
          <Button variant="secondary" icon={LogIn} loading={joining} onClick={() => onJoin(item)}>
            加入
          </Button>
        ) : null}
        <Link className={LINK_BUTTON} to={`/routes?account=${accountId}&source=${item.id}`}>
          查看规则
        </Link>
        <a className={LINK_BUTTON} href={telegramLink(item)} target="_blank" rel="noreferrer">
          在 Telegram 打开
          <ExternalLink className="h-3.5 w-3.5" aria-hidden />
        </a>
      </div>
    </div>
  );
}

export default function SourcesPage() {
  const { accounts, selectedId, select, loading: accountsLoading } = useAccount();
  const queryClient = useQueryClient();
  const navigate = useNavigate();

  const [viewParam] = useUrlState("view");
  const [folderParam] = useUrlState("folder");
  const [sourceParam, setSourceParam] = useUrlState("source");
  const [query] = useUrlState("q");
  const [filterParam] = useUrlState("filter", "all");
  const [sortParam] = useUrlState("sort", "lag");
  const [pageParam] = useUrlState("page");
  const [accountParam] = useUrlState("account");
  const patch = useUrlPatch();

  const accountParamId = parseId(accountParam);
  const accountParamValid = accountParamId !== undefined && accounts.some((item) => item.id === accountParamId);
  const accountParamInvalid = Boolean(accountParam) && !accountsLoading && !accountParamValid;
  // An invalid account in the URL never falls back to the locally selected one.
  const targetAccountId = accountParam
    ? accountParamValid
      ? accountParamId
      : undefined
    : selectedId !== undefined && accounts.some((item) => item.id === selectedId)
      ? selectedId
      : undefined;
  const account = targetAccountId !== undefined ? accounts.find((item) => item.id === targetAccountId) : undefined;
  const connected = Boolean(account?.connected);

  const folderId = parseId(folderParam);
  const sourceId = parseId(sourceParam);
  const status = parseFilter(filterParam);
  const sort = parseSort(sortParam);
  const page = parsePage(pageParam);
  const rawView: SourceListView | "" =
    viewParam === "all" || viewParam === "unassigned" || viewParam === "folder" ? viewParam : "";
  const effectiveView: SourceListView =
    rawView === "unassigned"
      ? "unassigned"
      : rawView === "folder" || (!rawView && folderId !== undefined)
        ? "folder"
        : "all";
  const folderParamMissing = rawView === "folder" && folderId === undefined;

  const location = useLocation();
  const openDetailFromLink = Boolean((location.state as { openSource?: boolean } | null)?.openSource);
  const [detailOpen, setDetailOpen] = useState(false);
  const [picked, setPicked] = useState<number[]>([]);
  const [searchDraft, setSearchDraft] = useState(query);
  const [pendingDisable, setPendingDisable] = useState<{ ids: number[]; label: string } | null>(null);
  const appliedSourceRef = useRef("");
  const switchingToRef = useRef<number | null>(null);
  const lastSelectedRef = useRef<number | undefined>(undefined);

  // Provider-driven account switches drop everything tied to the old account.
  useEffect(() => {
    const previous = lastSelectedRef.current;
    lastSelectedRef.current = selectedId;
    if (previous === undefined || previous === selectedId) return;
    if (switchingToRef.current === selectedId) {
      switchingToRef.current = null;
      return;
    }
    patch({ source: null, q: null, filter: null, sort: null, page: null, folder: null, view: null });
    setPicked([]);
    appliedSourceRef.current = "";
  }, [selectedId, patch]);

  // A valid ?account=ID is consumed once: select it, then let the provider own
  // the selection so later manual switches are not pulled back by the URL.
  useEffect(() => {
    if (!accountParam || !accountParamValid || accountParamId === undefined) return;
    if (selectedId !== accountParamId) {
      switchingToRef.current = accountParamId;
      select(accountParamId);
      return;
    }
    if (accountParam) patch({ account: null });
  }, [accountParam, accountParamValid, accountParamId, selectedId, select, patch]);

  useEffect(() => {
    setSearchDraft(query);
  }, [query]);

  useEffect(() => {
    if (searchDraft === query) return;
    const timer = window.setTimeout(() => {
      setPicked([]);
      patch({ q: searchDraft || null, page: null });
    }, 300);
    return () => window.clearTimeout(timer);
  }, [searchDraft, query, patch]);

  const listFilters = useMemo(
    () => ({
      view: effectiveView,
      folder: effectiveView === "folder" ? folderId : undefined,
      q: query.trim() || undefined,
      status,
      sort,
      limit: PAGE_SIZE,
      offset: (page - 1) * PAGE_SIZE,
    }),
    [effectiveView, folderId, query, status, sort, page]
  );
  const listQuery = useSourceList(targetAccountId, listFilters, targetAccountId !== undefined && !accountParamInvalid);
  const foldersQuery = useFolders(targetAccountId);
  const detailQuery = useSourceDetail(targetAccountId, sourceId);
  const list = listQuery.data;
  const items = list?.items ?? [];
  const summary = list?.summary;
  const folders = foldersQuery.data ?? [];
  const detail = detailQuery.data;
  const detailStatus = (detailQuery.error as { status?: number } | null)?.status;
  const sourceMissing = sourceId !== undefined && detailQuery.isError && detailStatus === 404;
  const rowVisible = sourceId !== undefined && items.some((item) => item.id === sourceId);
  const totalPages = list ? Math.max(1, Math.ceil(list.total / PAGE_SIZE)) : 1;
  const activeFolder = folders.find((item) => item.id === folderId);
  const listStatus = (listQuery.error as { status?: number } | null)?.status;

  // Once the detail is loaded, bring the view to a place the source belongs to.
  useEffect(() => {
    if (sourceId === undefined) {
      appliedSourceRef.current = "";
      return;
    }
    if (!detail || detail.item.id !== sourceId) return;
    const key = `${targetAccountId}:${sourceId}`;
    if (appliedSourceRef.current === key) return;
    appliedSourceRef.current = key;
    const sourceFolders = detail.item.folders;
    if (sourceFolders.length === 0) {
      if (effectiveView !== "unassigned") patch({ view: "unassigned", folder: null, page: null });
      return;
    }
    if (effectiveView === "folder" && folderId !== undefined && sourceFolders.some((item) => item.id === folderId)) {
      return;
    }
    patch({ view: "folder", folder: String(sourceFolders[0].id), page: null });
  }, [sourceId, detail, targetAccountId, effectiveView, folderId, patch]);

  useEffect(() => {
    if (sourceId === undefined || !rowVisible) return;
    const timer = window.setTimeout(() => {
      document
        .querySelector(`[data-source-id="${sourceId}"]`)
        ?.scrollIntoView({ block: "center", behavior: "smooth" });
    }, 200);
    return () => window.clearTimeout(timer);
  }, [sourceId, rowVisible, listQuery.dataUpdatedAt]);

  const invalidate = async () => {
    if (targetAccountId === undefined) return;
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["source-list", targetAccountId] }),
      queryClient.invalidateQueries({ queryKey: ["source-detail", targetAccountId] }),
      queryClient.invalidateQueries({ queryKey: ["source-issues", targetAccountId] }),
      queryClient.invalidateQueries({ queryKey: ["folders", targetAccountId] }),
      queryClient.invalidateQueries({ queryKey: ["sources", targetAccountId] }),
      queryClient.invalidateQueries({ queryKey: ["routes", targetAccountId] }),
      queryClient.invalidateQueries({ queryKey: ["accounts"] }),
    ]);
  };

  const sync = useMutation({
    mutationFn: () => api("/api/folders/sync", { json: { account_id: targetAccountId } }),
    onSuccess: async () => {
      await invalidate();
      toast.success("分组已同步");
    },
    onError: (err) => toast.error(errorMessage(err)),
  });

  const join = useMutation({
    mutationFn: (row: SourceListRow) => api(`/api/sources/${row.id}/join`, { method: "POST" }),
    onSuccess: async (_result, row) => {
      await invalidate();
      toast.success(`已加入「${row.title}」`);
    },
    onError: (err) => toast.error(errorMessage(err)),
  });

  const bulk = useMutation({
    // Ids travel with the call: a row menu acts on one source while the
    // selection still holds something else.
    mutationFn: (payload: { ids: number[]; enabled: boolean }) =>
      api<BulkSourceResult>("/api/sources/bulk", {
        json: { account_id: targetAccountId, ids: payload.ids, enabled: payload.enabled },
      }),
    onSuccess: async (result, payload) => {
      setPicked((current) => current.filter((id) => !payload.ids.includes(id)));
      await invalidate();
      toast.success(`已${payload.enabled ? "启用" : "停用"} ${result.updated} 个频道`);
    },
    onError: (err) => toast.error(errorMessage(err)),
  });

  function toggle(id: number) {
    setPicked((current) => (current.includes(id) ? current.filter((item) => item !== id) : [...current, id]));
  }

  function toggleAll() {
    const pageIds = items.map((item) => item.id);
    const allPicked = pageIds.length > 0 && pageIds.every((id) => picked.includes(id));
    setPicked((current) =>
      allPicked
        ? current.filter((id) => !pageIds.includes(id))
        : Array.from(new Set([...current, ...pageIds]))
    );
  }

  function changeView(value: string) {
    setPicked([]);
    if (value === "all") {
      patch({ view: null, folder: null, page: null });
      return;
    }
    if (value === "unassigned") {
      patch({ view: "unassigned", folder: null, page: null });
      return;
    }
    const current = folderId !== undefined && folders.some((item) => item.id === folderId) ? folderId : undefined;
    const fallback = current ?? folders[0]?.id;
    if (fallback === undefined) {
      toast.info("该账号没有 Telegram 分组");
      return;
    }
    patch({ view: "folder", folder: String(fallback), page: null });
  }

  function clearFilters() {
    setPicked([]);
    patch({ q: null, filter: null, page: null });
  }

  function goPage(next: number) {
    const target = Math.min(Math.max(1, next), totalPages);
    setPicked([]);
    patch({ page: target <= 1 ? null : String(target) });
  }

  function toggleRow(row: SourceListRow, enabled: boolean) {
    if (enabled) {
      bulk.mutate({ ids: [row.id], enabled: true });
      return;
    }
    setPendingDisable({ ids: [row.id], label: `来源 #${row.id}「${row.title}」` });
  }

  function openSource(id: number) {
    setPicked([]);
    setSourceParam(String(id));
    setDetailOpen(true);
  }

  // "打开频道" from the issues panel carries an explicit flag so the click lands
  // on the detail drawer. A bare ?source= link (refresh, share) only locates the
  // row and leaves the list usable; the user opens the drawer from the row.
  useEffect(() => {
    if (sourceId === undefined) {
      setDetailOpen(false);
      return;
    }
    if (openDetailFromLink) setDetailOpen(true);
  }, [sourceId, openDetailFromLink]);

  function locateInList() {
    if (!detail) return;
    const sourceFolders = detail.item.folders;
    const current =
      effectiveView === "folder" && folderId !== undefined && sourceFolders.some((item) => item.id === folderId)
        ? folderId
        : undefined;
    const folder = current ?? sourceFolders[0]?.id;
    setPicked([]);
    patch({
      view: sourceFolders.length > 0 ? "folder" : "unassigned",
      folder: folder !== undefined ? String(folder) : null,
      q: String(detail.item.id),
      filter: null,
      sort: "id",
      page: null,
    });
  }

  const viewTabs = (
    <Tabs
      variant="segmented"
      aria-label="来源视图"
      value={effectiveView}
      onChange={changeView}
      items={[
        { value: "all", label: "全部频道", count: summary?.sources_total },
        { value: "unassigned", label: "未分组", count: summary?.unassigned },
        { value: "folder", label: "Telegram 分组", count: summary?.folders },
      ]}
    />
  );

  const detailBanner =
    sourceId !== undefined && targetAccountId !== undefined ? (
      detail ? (
        <div
          data-testid="source-deep-link-banner"
          className="mb-4 flex flex-wrap items-center gap-2 rounded-control border border-primary/30 bg-primary/5 px-3 py-2 text-xs text-fg"
        >
          <span className="min-w-0 break-words">
            已定位来源 #{detail.item.id}：{detail.item.title}
            {detail.item.username ? `（@${detail.item.username}）` : ""}
            {rowVisible ? "" : " · 当前筛选/分页未显示该行"}
          </span>
          {rowVisible ? null : (
            <Button size="sm" variant="secondary" onClick={locateInList}>
              在列表中显示
            </Button>
          )}
          <Link
            className="ml-auto shrink-0 text-primary underline-offset-2 hover:underline"
            to={`/accounts?account=${targetAccountId}&issues=active`}
          >
            返回异常清单
          </Link>
        </div>
      ) : sourceMissing ? (
        <div
          data-testid="source-deep-link-missing"
          role="status"
          className="mb-4 flex flex-wrap items-center gap-2 rounded-control border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn"
        >
          <span className="min-w-0 break-words">
            未找到来源 #{sourceId}（不存在或不属于该账号）。
          </span>
          <Button size="sm" variant="ghost" onClick={() => setSourceParam("")}>
            关闭
          </Button>
          <Link
            className="ml-auto shrink-0 text-primary underline-offset-2 hover:underline"
            to={`/accounts?account=${targetAccountId}&issues=active`}
          >
            返回异常清单
          </Link>
        </div>
      ) : detailQuery.isError ? (
        <div
          role="status"
          className="mb-4 flex flex-wrap items-center gap-2 rounded-control border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn"
        >
          <span className="min-w-0 break-words">加载来源 #{sourceId} 详情失败：{errorMessage(detailQuery.error)}</span>
          <Button size="sm" variant="ghost" onClick={() => void detailQuery.refetch()}>
            重试
          </Button>
        </div>
      ) : (
        <div data-testid="source-deep-link-loading" role="status" className="mb-4 rounded-control border border-line bg-surface-2 px-3 py-2 text-xs text-fg-muted">
          正在定位来源 #{sourceId}…
        </div>
      )
    ) : null;

  if (accountsLoading) {
    return (
      <div>
        <PageHeader title="频道分组" description="读取 Telegram 账号中的文件夹（Folder）及其包含的频道" />
        <Card className="p-4">
          <SkeletonList rows={4} />
        </Card>
      </div>
    );
  }

  if (accountParamInvalid) {
    return (
      <div>
        <PageHeader title="频道分组" description="读取 Telegram 账号中的文件夹（Folder）及其包含的频道" />
        <div
          role="status"
          className="mb-4 flex flex-wrap items-center gap-2 rounded-control border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn"
        >
          <span>链接中的账号 #{accountParam} 不存在或已移除；未加载任何账号数据。</span>
          <Button size="sm" variant="ghost" onClick={() => patch({ account: null })}>
            清除链接账号参数
          </Button>
        </div>
      </div>
    );
  }

  if (!accounts.length) {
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

  if (targetAccountId === undefined) {
    return (
      <div>
        <PageHeader title="频道分组" description="读取 Telegram 账号中的文件夹（Folder）及其包含的频道" />
        <Card className="p-4">
          <SkeletonList rows={4} />
        </Card>
      </div>
    );
  }

  const viewTitle =
    effectiveView === "folder"
      ? activeFolder
        ? `${activeFolder.emoticon ? `${activeFolder.emoticon} ` : ""}${activeFolder.title}`
        : "分组"
      : effectiveView === "unassigned"
        ? "未分组"
        : "全部频道";
  const viewDescription =
    effectiveView === "unassigned"
      ? "未归入任何 Telegram 分组的来源；未分组不等于删除、封禁或读取异常"
      : effectiveView === "folder"
        ? "该分组下的来源；同一来源可同时属于多个分组"
        : "账号下所有来源（跨分组去重，含正常与异常来源）";

  const hasActiveFilters = Boolean(query) || status !== "all";

  return (
    <div>
      <PageHeader
        title="频道分组"
        description="全部频道、未分组与 Telegram 分组共用一份来源视图；按来源查看当前生效规则与历史投递"
        actions={
          <Button
            variant="secondary"
            icon={RefreshCw}
            loading={sync.isPending}
            disabled={!connected}
            onClick={() => sync.mutate()}
          >
            同步分组
          </Button>
        }
      />

      {account && !connected ? (
        <div className="mb-4 rounded-control border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn">
          账号当前未连接（{account.status}），请先在「账号」页面重连；只读查看不受影响。
        </div>
      ) : null}

      {folderParamMissing ? (
        <div role="status" className="mb-4 rounded-control border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn">
          链接缺少分组参数，已显示全部频道。
        </div>
      ) : null}

      {detailBanner}

      <div className="mb-4 flex flex-wrap items-center gap-2">
        {viewTabs}
        <span className="text-[11px] text-fg-subtle">计数为账号范围；多分组来源只计一次</span>
      </div>

      <div className={cn("grid gap-4", effectiveView === "folder" && "lg:grid-cols-[248px_1fr]")}>
        {effectiveView === "folder" ? (
          <Card className="hidden h-fit overflow-hidden lg:block">
            <CardHeader title="Telegram 分组" description={`共 ${folders.length} 个`} />
            <div className="max-h-[560px] space-y-1 overflow-y-auto p-2">
              {folders.length === 0 ? (
                <p className="px-2 py-3 text-xs text-fg-muted">还没有分组数据，先点右上角「同步分组」。</p>
              ) : (
                folders.map((item) => {
                  const active = folderId === item.id;
                  return (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => {
                        setPicked([]);
                        patch({ view: "folder", folder: String(item.id), page: null, source: null });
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
                })
              )}
            </div>
          </Card>
        ) : null}

        <Card className="min-w-0 overflow-hidden">
          <CardHeader
            title={viewTitle}
            description={viewDescription}
            actions={
              <div className="flex flex-wrap items-center gap-2">
                {effectiveView === "folder" ? (
                  <Select
                    className="h-8 w-auto text-xs lg:hidden"
                    aria-label="选择分组"
                    value={folderId !== undefined && folders.some((item) => item.id === folderId) ? String(folderId) : ""}
                    onChange={(event) => {
                      setPicked([]);
                      patch({
                        view: "folder",
                        folder: event.target.value || null,
                        page: null,
                        source: null,
                      });
                    }}
                  >
                    <option value="" disabled>
                      选择分组
                    </option>
                    {folders.map((item) => (
                      <option key={item.id} value={item.id}>
                        {item.emoticon ? `${item.emoticon} ` : ""}
                        {item.title}
                      </option>
                    ))}
                  </Select>
                ) : null}
                <div className="relative">
                  <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-fg-subtle" />
                  <Input
                    value={searchDraft}
                    onChange={(event) => setSearchDraft(event.target.value)}
                    placeholder="搜索名称、@用户名或来源 ID"
                    className="h-8 w-48 pl-8 text-xs"
                  />
                </div>
                <Select
                  value={sort}
                  onChange={(event) => {
                    setPicked([]);
                    patch({ sort: event.target.value === "lag" ? null : event.target.value, page: null });
                  }}
                  className="h-8 w-auto text-xs"
                  aria-label="排序"
                >
                  <option value="lag">按落后排序</option>
                  <option value="title">按名称排序</option>
                  <option value="synced">按同步时间排序</option>
                  <option value="updated">按记录更新时间排序</option>
                  <option value="id">按来源 ID 排序</option>
                </Select>
              </div>
            }
          />

          <div className="flex flex-wrap items-center gap-2 border-b border-line px-3 py-2">
            <Tabs
              variant="segmented"
              value={status}
              onChange={(value) => {
                setPicked([]);
                patch({ filter: value === "all" ? null : value, page: null });
              }}
              items={[
                { value: "all", label: "全部", count: summary?.sources_total },
                { value: "enabled", label: "已启用", count: summary?.enabled },
                { value: "unreadable", label: "无法读取", count: summary?.unreadable },
                { value: "read_error", label: "读取异常", count: summary?.read_error },
                { value: "off", label: "已停用", count: summary?.disabled },
                { value: "not_joined", label: "未加入", count: summary?.not_joined },
              ]}
            />
            {picked.length ? (
              <div className="ml-auto flex flex-wrap items-center gap-1.5">
                <span className="text-xs text-fg-muted">已选 {picked.length} 个</span>
                <Button
                  size="sm"
                  variant="secondary"
                  loading={bulk.isPending && bulk.variables?.enabled === true}
                  onClick={() => bulk.mutate({ ids: picked, enabled: true })}
                >
                  启用
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  icon={CircleSlash}
                  loading={bulk.isPending && bulk.variables?.enabled === false}
                  onClick={() => setPendingDisable({ ids: picked, label: `已选的 ${picked.length} 个来源` })}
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
                状态计数为账号范围；勾选后可批量启用或停用
              </span>
            )}
          </div>

          {listQuery.isLoading ? (
            <div className="p-4">
              <SkeletonList rows={5} />
            </div>
          ) : listQuery.isError ? (
            listStatus === 404 && effectiveView === "folder" ? (
              <EmptyState
                icon={FolderClosed}
                title="该分组不存在或不属于该账号"
                description={`链接中的分组 #${folderId} 未找到。`}
                action={
                  <Button variant="secondary" onClick={() => patch({ view: null, folder: null, page: null })}>
                    查看全部频道
                  </Button>
                }
              />
            ) : listStatus === 404 ? (
              <EmptyState
                icon={Users}
                title="该账号不存在或已移除"
                description="请从账号页重新选择账号"
                action={
                  <Link className={LINK_BUTTON} to="/accounts">
                    去账号页
                  </Link>
                }
              />
            ) : (
              <ErrorState message={errorMessage(listQuery.error)} onRetry={() => void listQuery.refetch()} />
            )
          ) : !list || list.total === 0 ? (
            hasActiveFilters ? (
              <EmptyState
                icon={Search}
                title="没有匹配的来源"
                description="换个筛选条件或搜索词试试"
                action={
                  <Button variant="secondary" onClick={clearFilters}>
                    清除筛选
                  </Button>
                }
              />
            ) : effectiveView === "unassigned" ? (
              <EmptyState
                icon={FolderClosed}
                title="没有未分组的来源"
                description="该账号的所有来源都已归入 Telegram 分组"
              />
            ) : effectiveView === "folder" ? (
              <EmptyState
                icon={FolderClosed}
                title="该分组下没有来源"
                description="在 Telegram 里把频道加入这个文件夹后重新同步"
              />
            ) : (
              <EmptyState
                icon={Users}
                title="还没有来源"
                description="先在「账号」页面同步分组或添加来源"
                action={
                  <Button
                    variant="secondary"
                    icon={RefreshCw}
                    loading={sync.isPending}
                    disabled={!connected}
                    onClick={() => sync.mutate()}
                  >
                    立即同步
                  </Button>
                }
              />
            )
          ) : items.length === 0 ? (
            <EmptyState
              icon={Search}
              title="这一页没有数据"
              description={`共 ${list.total} 个来源，当前第 ${page} 页超出范围`}
              action={
                <Button variant="secondary" onClick={() => goPage(1)}>
                  回到第一页
                </Button>
              }
            />
          ) : (
            <>
              <ul className="divide-y divide-line sm:hidden">
                {items.map((row) => (
                  <li
                    key={row.id}
                    data-source-id={row.id}
                    data-highlighted={row.id === sourceId ? "true" : undefined}
                    className={cn(
                      "flex items-start gap-3 px-3 py-3",
                      !row.enabled && "opacity-70",
                      row.id === sourceId && "bg-primary/5 ring-1 ring-inset ring-primary/40"
                    )}
                  >
                    <input
                      type="checkbox"
                      aria-label={`选择 ${row.title}`}
                      className="mt-1 h-4 w-4 shrink-0 accent-[hsl(var(--primary))]"
                      checked={picked.includes(row.id)}
                      onChange={() => toggle(row.id)}
                    />
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-sm font-medium text-fg">{row.title}</div>
                      <div
                        className="truncate text-[11px] text-fg-subtle"
                        title={`来源 #${row.id} · ${row.username ? `@${row.username}` : `频道 ${row.channel_id}`}`}
                      >
                        来源 #{row.id} · {row.username ? `@${row.username}` : `频道 ${row.channel_id}`}
                      </div>
                      <div className="mt-1 flex flex-wrap gap-1">
                        <RowBadges row={row} />
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      <Button size="sm" variant="secondary" onClick={() => openSource(row.id)}>
                        打开频道
                      </Button>
                      <DropdownMenu
                        align="right"
                        trigger={<Button size="icon-sm" variant="ghost" icon={MoreHorizontal} aria-label="更多操作" />}
                        items={[
                          {
                            label: row.enabled ? "停用这个来源" : "启用这个来源",
                            onSelect: () => toggleRow(row, !row.enabled),
                          },
                          {
                            label: "加入这个频道",
                            onSelect: () => join.mutate(row),
                            disabled: row.is_member || !connected,
                            divider: true,
                          },
                          {
                            label: "查看规则",
                            onSelect: () => navigate(`/routes?account=${targetAccountId}&source=${row.id}`),
                          },
                          {
                            label: "在 Telegram 打开",
                            onSelect: () => window.open(telegramLink(row), "_blank", "noreferrer"),
                          },
                        ]}
                      />
                    </div>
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
                          aria-label="全选本页"
                          className="h-3.5 w-3.5 accent-[hsl(var(--primary))]"
                          checked={items.length > 0 && items.every((item) => picked.includes(item.id))}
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
                    {items.map((row) => (
                      <Tr
                        key={row.id}
                        data-source-id={row.id}
                        data-highlighted={row.id === sourceId ? "true" : undefined}
                        className={cn(
                          !row.enabled && "opacity-70",
                          row.id === sourceId && "bg-primary/5 ring-1 ring-inset ring-primary/40"
                        )}
                      >
                        <Td>
                          <input
                            type="checkbox"
                            aria-label={`选择 ${row.title}`}
                            className="h-3.5 w-3.5 accent-[hsl(var(--primary))]"
                            checked={picked.includes(row.id)}
                            onChange={() => toggle(row.id)}
                          />
                        </Td>
                        <Td>
                          <div className="max-w-[280px] truncate font-medium text-fg" title={row.title}>
                            {row.title}
                          </div>
                          <div
                            className="max-w-[280px] truncate text-[11px] text-fg-subtle"
                            title={`来源 #${row.id} · ${row.username ? `@${row.username}` : `频道 ${row.channel_id}`}`}
                          >
                            来源 #{row.id} · {row.username ? `@${row.username}` : `频道 ${row.channel_id}`}
                          </div>
                        </Td>
                        <Td>
                          <div className="flex max-w-[360px] flex-wrap gap-1">
                            <RowBadges row={row} />
                          </div>
                        </Td>
                        <Td className="text-right font-mono text-[11px] text-fg-subtle">
                          #{row.last_msg_id}
                          {row.read_state === "behind" && row.lag > 0 ? (
                            <div className="font-sans text-warn">落后 {row.lag}</div>
                          ) : null}
                        </Td>
                        <Td className="text-right">
                          <div className="flex items-center justify-end gap-1">
                            <Button size="sm" variant="secondary" onClick={() => openSource(row.id)}>
                              打开频道
                            </Button>
                            <DropdownMenu
                              align="right"
                              trigger={
                                <Button size="icon-sm" variant="ghost" icon={MoreHorizontal} aria-label="更多操作" />
                              }
                              items={[
                                {
                                  label: row.enabled ? "停用这个来源" : "启用这个来源",
                                  onSelect: () => toggleRow(row, !row.enabled),
                                },
                                {
                                  label: "加入这个频道",
                                  onSelect: () => join.mutate(row),
                                  disabled: row.is_member || !connected,
                                  divider: true,
                                },
                                {
                                  label: "查看规则",
                                  onSelect: () => navigate(`/routes?account=${targetAccountId}&source=${row.id}`),
                                },
                                {
                                  label: "在 Telegram 打开",
                                  onSelect: () => window.open(telegramLink(row), "_blank", "noreferrer"),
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

          {list && list.total > 0 ? (
            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line px-3 py-2 text-xs text-fg-muted">
              <span>
                第 {page} / {totalPages} 页 · 共 {list.total} 个来源
              </span>
              <div className="flex items-center gap-1.5">
                <Button
                  size="sm"
                  variant="ghost"
                  icon={ChevronLeft}
                  disabled={page <= 1 || listQuery.isFetching}
                  onClick={() => goPage(page - 1)}
                >
                  上一页
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={!list.has_more || listQuery.isFetching}
                  onClick={() => goPage(page + 1)}
                >
                  下一页
                  <ChevronRight className="h-4 w-4" aria-hidden />
                </Button>
              </div>
            </div>
          ) : null}
        </Card>
      </div>

      <Drawer
        open={detailOpen && sourceId !== undefined && Boolean(detail)}
        onClose={() => {
          setDetailOpen(false);
          setSourceParam("");
        }}
        title={detail ? `来源 #${detail.item.id}` : ""}
        description={detail ? `${detail.item.title}${detail.item.username ? `（@${detail.item.username}）` : ""}` : undefined}
        width="lg"
        footer={
          targetAccountId !== undefined ? (
            <Link
              className="text-xs font-medium text-primary underline-offset-2 hover:underline"
              to={`/accounts?account=${targetAccountId}&issues=active`}
            >
              返回异常清单
            </Link>
          ) : undefined
        }
      >
        {detail ? (
          <SourceDetailContent
            detail={detail}
            accountId={targetAccountId}
            connected={connected}
            toggling={bulk.isPending && bulk.variables?.ids.includes(detail.item.id) === true}
            joining={join.isPending && join.variables?.id === detail.item.id}
            onToggle={toggleRow}
            onJoin={(row) => join.mutate(row)}
          />
        ) : null}
      </Drawer>

      <ConfirmDialog
        open={pendingDisable !== null}
        onClose={() => setPendingDisable(null)}
        onConfirm={() => {
          if (!pendingDisable) return;
          const ids = pendingDisable.ids;
          bulk.mutate({ ids, enabled: false }, { onSettled: () => setPendingDisable(null) });
        }}
        title="停用来源"
        description={`${pendingDisable?.label ?? ""}。停用后新消息不再投递，已有投递记录与规则保留。`}
        confirmText="停用"
        loading={bulk.isPending}
      />
    </div>
  );
}
