import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router";
import { useQueryClient } from "@tanstack/react-query";
import {
  ArrowDownToLine,
  Download,
  FileText,
  Filter,
  Image as ImageIcon,
  Images,
  Music,
  RotateCcw,
  Search,
  SkipForward,
  Video,
  X,
  type LucideIcon,
} from "lucide-react";
import { api, ApiError, errorMessage } from "../api";
import { fmtDate, fmtShortDate } from "../lib/format";
import { useAccount } from "../providers/account-provider";
import { useDeliveries, useDeliveryReasons, useDestinations, type DeliveryFilters } from "../data/queries";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardBody } from "../components/ui/card";
import { Drawer } from "../components/ui/dialog";
import { DeliveryDetail } from "../components/delivery-detail";
import { EmptyState, SkeletonList } from "../components/ui/feedback";
import { Input, Select } from "../components/ui/input";
import { PageHeader } from "../components/ui/page-header";
import { Tabs } from "../components/ui/tabs";
import { Table, Td, Th, Tr } from "../components/ui/table";
import { toast } from "../components/ui/toast";
import { cn } from "../lib/cn";
import { useClearUrlState, useUrlState } from "../lib/use-url-state";
import type { Delivery, RetryResult } from "../types";

const QUICK = [
  { value: "", label: "全部" },
  { value: "failed", label: "失败" },
  { value: "pending", label: "待投递" },
  { value: "sent", label: "已发送" },
  { value: "skipped", label: "已跳过" },
];

const MEDIA_ICON: Record<string, LucideIcon> = {
  photo: ImageIcon,
  video: Video,
  audio: Music,
  document: FileText,
  album: Images,
  text: FileText,
};

const STATUS_LABEL: Record<string, string> = {
  sent: "已发送",
  pending: "待投递",
  sending: "发送中",
  failed: "失败",
  skipped: "已跳过",
};

const STATUS_TONE: Record<string, "success" | "info" | "warn" | "danger" | "neutral"> = {
  sent: "success",
  pending: "info",
  sending: "info",
  failed: "danger",
  skipped: "warn",
};

const MODE_LABEL: Record<string, string> = { forward: "转发", copy: "复制", reupload: "重传" };

/** When a pending row is not due yet, say why instead of showing a stuck 「待投递」. */
function statusLabel(row: Delivery): string {
  // The advert filter keeps what it dropped as a skipped row, tagged "AD: <rules>".
  if (row.status === "skipped" && row.error?.startsWith("AD:")) return "拦截广告";
  const base = STATUS_LABEL[row.status] ?? row.status;
  if (row.status !== "pending" || !row.next_attempt_at) return base;
  if (new Date(row.next_attempt_at).getTime() <= Date.now()) return base;
  if (row.recheck) return "补看评论";
  if (row.thread) return "等评论区";
  return "等待重试";
}

function statusHint(row: Delivery): string | undefined {
  if (row.status === "skipped" && row.error?.startsWith("AD:")) return `被广告过滤拦下：${row.error.slice(3).trim()}`;
  if (row.status !== "pending" || !row.next_attempt_at) return undefined;
  const at = new Date(row.next_attempt_at);
  if (at.getTime() <= Date.now()) return undefined;
  const when = at.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  if (row.recheck) return `${when} 再检查一次评论区有没有新内容`;
  if (row.thread) return `${when} 开始投递：评论区内容发布完整后再转发`;
  return `${when} 自动重试`;
}

/** Readable deep-link failures; 401/403/404 are expected when a link crosses scope. */
function describeDetailError(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 401) return "登录状态已失效，请重新登录后再打开这条投递。";
    if (err.status === 403) return "这条投递不属于当前账号，可能链接来自其他账号；请切换到对应账号后再试。";
    if (err.status === 404) return "投递不存在或已被删除，链接可能已过时。";
  }
  return "无法打开这条投递：" + errorMessage(err);
}

export default function DeliveriesPage() {
  const { selectedId, accounts, select, loading: accountsLoading } = useAccount();
  const queryClient = useQueryClient();
  // Filters live in the URL: a reload or a shared link shows the same view.
  const [status, setStatus] = useUrlState("status");
  const [destinationId, setDestinationId] = useUrlState("destination");
  const [origin, setOrigin] = useUrlState("origin");
  const [search, setSearch] = useUrlState("q");
  const [reason, setReason] = useUrlState("reason");
  const [deliveryParam, setDeliveryParam] = useUrlState("delivery");
  const [accountParam, setAccountParam] = useUrlState("account");
  const [routeParam, setRouteParam] = useUrlState("route");
  const [sourceParam, setSourceParam] = useUrlState("source");
  const clearFilters = useClearUrlState(["status", "destination", "origin", "q", "reason", "route", "source"]);
  const [selected, setSelected] = useState<number[]>([]);
  const [detail, setDetail] = useState<Delivery | null>(null);
  const [detailAccountId, setDetailAccountId] = useState<number | undefined>(undefined);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // A deep link can name the account it came from (?account=ID). The very first
  // list/detail request already uses that account, then the provider selection is
  // synced below, so nothing is fetched under the previously selected account.
  const accountParamId = accountParam ? Number(accountParam) : undefined;
  const deepAccountExists =
    accountParamId !== undefined && accounts.some((item) => item.id === accountParamId);
  const deepAccountInvalid =
    accountParamId !== undefined && !accountsLoading && accounts.length > 0 && !deepAccountExists;
  const targetAccountId =
    accountParamId !== undefined && !deepAccountInvalid ? accountParamId : selectedId;

  const destinations = useDestinations(targetAccountId);
  const reasons = useDeliveryReasons(7, targetAccountId ?? undefined);

  const filters = useMemo<DeliveryFilters>(
    () => ({
      status: status || undefined,
      destination_id: destinationId ? Number(destinationId) : undefined,
      origin: origin || undefined,
      q: search.trim() || undefined,
      reason: reason || undefined,
      route_id: routeParam ? Number(routeParam) : undefined,
      source_id: sourceParam ? Number(sourceParam) : undefined,
      account_id: targetAccountId ?? undefined,
    }),
    [status, destinationId, origin, search, reason, routeParam, sourceParam, targetAccountId]
  );

  const deliveries = useDeliveries(filters);
  const rows = useMemo(
    () => deliveries.data?.pages.flatMap((page) => page.items) ?? [],
    [deliveries.data]
  );

  // Sync the provider to the account named by a deep link, then drop the param so
  // a later manual switch is not pulled back to the link's account.
  useEffect(() => {
    if (!accountParam || accountsLoading || !accounts.length) return;
    if (accountParamId === undefined || !Number.isInteger(accountParamId) || !deepAccountExists) return;
    if (accountParamId !== selectedId) {
      const target = accounts.find((item) => item.id === accountParamId);
      select(accountParamId);
      toast.success(`已切换到账号 ${target?.display_name || target?.phone || accountParamId} 查看这条投递`);
    }
    setAccountParam("");
  }, [
    accountParam,
    accounts,
    accountsLoading,
    accountParamId,
    deepAccountExists,
    selectedId,
    select,
    setAccountParam,
  ]);

  // Switching accounts drops the old detail and the old deep-link id; the old
  // fetch is aborted by the detail effect cleanup, so stale rows cannot land.
  // A new link that names its own account (?delivery=..&account=..) keeps its
  // delivery id: only an account-less id belongs to the account we just left.
  const lastAccountRef = useRef<number | undefined>(undefined);
  useEffect(() => {
    const previous = lastAccountRef.current;
    if (previous !== undefined && previous !== targetAccountId) {
      setDetail(null);
      setDetailAccountId(undefined);
      setDetailError(null);
      if (deliveryParam && !accountParam) setDeliveryParam("");
      // Source and rule ids are account-scoped; a filter left over from the
      // previous account would point at a row that account never had.
      if (sourceParam && !accountParam) setSourceParam("");
      if (routeParam && !accountParam) setRouteParam("");
    }
    lastAccountRef.current = targetAccountId;
  }, [targetAccountId, deliveryParam, accountParam, sourceParam, routeParam, setDeliveryParam, setSourceParam, setRouteParam]);

  // A health event links straight to its delivery, scoped to the account in the
  // link. The API still enforces scope; a mismatch becomes a readable message.
  // Remember whether the open detail came from a link so that dropping the
  // link's ?delivery= never closes a detail opened from a list row.
  const lastLinkParamRef = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!deliveryParam) {
      if (lastLinkParamRef.current) {
        setDetail(null);
        setDetailAccountId(undefined);
        setDetailError(null);
      }
      lastLinkParamRef.current = undefined;
      return;
    }
    lastLinkParamRef.current = deliveryParam;
    const id = Number(deliveryParam);
    if (!Number.isInteger(id) || id <= 0) {
      setDetail(null);
      setDetailError("链接中的投递编号无效。");
      return;
    }
    if (accountsLoading) return;
    if (deepAccountInvalid) {
      setDetail(null);
      setDetailError("链接中的账号不存在或不可访问，无法打开这条投递。");
      return;
    }
    if (targetAccountId === undefined) return;
    const visible = rows.find((row) => row.id === id);
    if (visible) {
      setDetail(visible);
      setDetailAccountId(targetAccountId);
      setDetailError(null);
      return;
    }
    const controller = new AbortController();
    setDetailError(null);
    api<Delivery>(`/api/deliveries/${id}`, {
      query: { account_id: targetAccountId },
      signal: controller.signal,
    })
      .then((row) => {
        if (controller.signal.aborted) return;
        setDetail(row);
        setDetailAccountId(targetAccountId);
        setDetailError(null);
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        setDetail(null);
        setDetailAccountId(undefined);
        setDetailError(describeDetailError(err));
      });
    return () => controller.abort();
  }, [deliveryParam, rows, targetAccountId, accountsLoading, deepAccountInvalid]);

  function closeDetail() {
    setDetail(null);
    setDetailAccountId(undefined);
    setDetailError(null);
    if (deliveryParam) setDeliveryParam("");
  }

  /** A row opened from the list belongs to the account the list was fetched for. */
  function openRow(row: Delivery) {
    setDetail(row);
    setDetailAccountId(targetAccountId);
    setDetailError(null);
  }

  const activeFilters = Boolean(
    status || destinationId || origin || search.trim() || reason || routeParam || sourceParam
  );
  const failedAccount =
    status === "failed" && targetAccountId !== undefined
      ? accounts.find((item) => item.id === targetAccountId)
      : undefined;
  const failedHistory = failedAccount?.health?.history;

  /** The CSV endpoint takes the same filters, so an export always matches the view. */
  const csvHref = useMemo(() => {
    const params = new URLSearchParams();
    // The endpoint calls it status_filter; sending "status" exported every row.
    if (status) params.set("status_filter", status);
    if (destinationId) params.set("destination_id", destinationId);
    if (origin) params.set("origin", origin);
    if (search.trim()) params.set("q", search.trim());
    if (reason) params.set("reason", reason);
    if (routeParam) params.set("route_id", routeParam);
    if (sourceParam) params.set("source_id", sourceParam);
    if (targetAccountId) params.set("account_id", String(targetAccountId));
    const query = params.toString();
    return `/api/deliveries.csv${query ? `?${query}` : ""}`;
  }, [status, destinationId, origin, search, reason, routeParam, sourceParam, targetAccountId]);

  function toggle(id: number) {
    setSelected((current) =>
      current.includes(id) ? current.filter((item) => item !== id) : [...current, id]
    );
  }

  function toggleAll() {
    setSelected((current) => (current.length === rows.length ? [] : rows.map((row) => row.id)));
  }

  async function retry(ids: number[] | undefined) {
    setBusy(true);
    try {
      const result = await api<RetryResult>("/api/deliveries/retry", {
        method: "POST",
        json: ids ? { ids } : { account_id: targetAccountId ?? undefined },
      });
      toast.success(`已重新排队 ${result.retried} 条`);
      setSelected([]);
      setDetail(null);
      await queryClient.invalidateQueries({ queryKey: ["deliveries"] });
      await queryClient.invalidateQueries({ queryKey: ["delivery-reasons"] });
      await queryClient.invalidateQueries({ queryKey: ["stats"] });
    } catch (err) {
      toast.error("重试失败", { description: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  }

  /** One row at a time: the batch endpoint only touches failed rows. */
  async function act(id: number, action: "retry" | "skip") {
    setBusy(true);
    try {
      await api(`/api/deliveries/${id}/${action}`, { method: "POST" });
      toast.success(action === "retry" ? "已重新排队" : "已跳过");
      setDetail(null);
      setSelected([]);
      await queryClient.invalidateQueries({ queryKey: ["deliveries"] });
      await queryClient.invalidateQueries({ queryKey: ["delivery-reasons"] });
      await queryClient.invalidateQueries({ queryKey: ["stats"] });
    } catch (err) {
      toast.error(action === "retry" ? "重试失败" : "跳过失败", { description: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  }

  function reset() {
    clearFilters();
  }

  return (
    <div className="space-y-4">
      <PageHeader
        title="投递记录"
        description="每条记录是一次投递尝试；失败会自动退避重试，也可以手动重排"
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <Button
              variant="ghost"
              icon={Download}
              onClick={() => {
                window.location.href = csvHref;
              }}
            >
              导出 CSV
            </Button>
            <Button variant="secondary" icon={RotateCcw} loading={busy} onClick={() => retry(undefined)}>
              重试全部失败
            </Button>
          </div>
        }
      />

      {detailError ? (
        <div
          role="alert"
          className="flex items-start justify-between gap-3 rounded-control border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger"
        >
          <span>{detailError}</span>
          {deliveryParam ? (
            <button type="button" className="shrink-0 underline" onClick={closeDetail}>
              关闭
            </button>
          ) : null}
        </div>
      ) : null}

      {status === "failed" ? (
        <div
          data-testid="failed-history-banner"
          className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-control border border-line bg-surface px-3 py-2 text-xs text-fg-muted"
        >
          <span className="font-medium text-fg">历史失败</span>
          {failedHistory ? (
            <span>
              账号全部历史失败（不限于当前筛选）共 {failedHistory.failed} 条（耗尽 {failedHistory.exhausted} · 永久{" "}
              {failedHistory.permanent} · 可重试 {failedHistory.history_failed} · 未分类{" "}
              {Math.max(0, failedHistory.failed - failedHistory.exhausted - failedHistory.permanent - failedHistory.history_failed)}）
            </span>
          ) : null}
          <span>历史失败不会自动清除，也不代表当前都可重试；是否可重试以记录详情为准。</span>
          {sourceParam ? (
            <span className="flex items-center gap-1">
              当前按来源 #{sourceParam} 筛选（无法证明来源的旧记录仍留在账号历史中）
              <Button variant="ghost" size="sm" icon={X} onClick={() => setSourceParam("")}>
                清除来源筛选
              </Button>
            </span>
          ) : null}
          {routeParam ? (
            <span className="flex items-center gap-1">
              当前按规则 #{routeParam} 筛选
              <Button variant="ghost" size="sm" icon={X} onClick={() => setRouteParam("")}>
                清除规则筛选
              </Button>
            </span>
          ) : null}
        </div>
      ) : null}

      {sourceParam ? (
        <div
          data-testid="source-filter-banner"
          className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-control border border-line bg-surface px-3 py-2 text-xs text-fg-muted"
        >
          <span className="font-medium text-fg">当前按来源 #{sourceParam} 筛选</span>
          <span>只显示记录中明确归属该来源的投递；无法证明来源的历史记录仍留在账号历史中，不计入这里。</span>
          <Button variant="ghost" size="sm" icon={X} onClick={() => setSourceParam("")}>
            清除来源筛选
          </Button>
          <Link
            className="underline"
            to={`/deliveries?account=${targetAccountId ?? ""}&status=failed`}
          >
            查看该账号全部历史失败
          </Link>
        </div>
      ) : null}

      <div className="flex flex-col gap-3">
        <Tabs items={QUICK} value={status} onChange={setStatus} variant="segmented" />
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative min-w-[200px] flex-1">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-fg-subtle" />
            <Input
              value={search}
              placeholder="按频道名或正文搜索"
              className="pl-8"
              onChange={(event) => setSearch(event.target.value)}
            />
          </div>
          <Select
            value={destinationId}
            className="w-auto min-w-[150px]"
            onChange={(event) => setDestinationId(event.target.value)}
          >
            <option value="">全部目标频道</option>
            {destinations.data?.map((item) => (
              <option key={item.id} value={item.id}>
                {item.title}
              </option>
            ))}
          </Select>
          <Select
            value={origin}
            className="w-auto min-w-[120px]"
            onChange={(event) => setOrigin(event.target.value)}
          >
            <option value="">全部来源</option>
            <option value="live">实时</option>
            <option value="catchup">补偿</option>
            <option value="backfill">补齐</option>
          </Select>
          {activeFilters ? (
            <Button variant="ghost" size="sm" icon={X} onClick={reset}>
              清除筛选
            </Button>
          ) : null}
        </div>
      </div>

      {reasons.data?.items.length ? (
        <div className="flex flex-wrap items-center gap-1.5 rounded-control border border-line bg-surface px-3 py-2">
          <span className="mr-1 text-[11px] text-fg-muted">最近 {reasons.data.days} 天的原因</span>
          {reasons.data.items.slice(0, 6).map((item) => (
            <button
              key={`${item.status}-${item.code}`}
              type="button"
              title={item.sample ?? item.code}
              onClick={() => setReason(reason === item.code ? "" : item.code)}
              className={cn(
                "rounded-full border px-2 py-0.5 text-[11px] transition-colors",
                reason === item.code
                  ? "border-primary/50 bg-primary-soft text-primary"
                  : "border-line bg-surface text-fg-muted hover:text-fg"
              )}
            >
              {item.code} <span className="tabular-nums">{item.count}</span>
            </button>
          ))}
          {reason ? (
            <Button variant="ghost" size="sm" icon={X} onClick={() => setReason("")}>
              取消原因筛选
            </Button>
          ) : null}
        </div>
      ) : null}

      {selected.length ? (
        <div className="flex items-center gap-3 rounded-control border border-primary/30 bg-primary-soft/40 px-3 py-2 text-xs">
          <span className="text-fg">已选 {selected.length} 条</span>
          <Button size="sm" variant="primary" icon={RotateCcw} loading={busy} onClick={() => retry(selected)}>
            重试选中
          </Button>
          <Button size="sm" variant="ghost" onClick={() => setSelected([])}>
            取消选择
          </Button>
        </div>
      ) : null}

      <Card className="overflow-hidden">
        <CardBody className="p-0">
          {deliveries.isLoading ? (
            <div className="p-4">
              <SkeletonList rows={6} />
            </div>
          ) : deliveries.error ? (
            <div className="p-6">
              <EmptyState
                icon={Filter}
                title="加载失败"
                description={errorMessage(deliveries.error)}
                action={
                  <Button size="sm" variant="secondary" onClick={() => void deliveries.refetch()}>
                    重试
                  </Button>
                }
              />
            </div>
          ) : !rows.length ? (
            <div className="p-6">
              <EmptyState
                icon={ArrowDownToLine}
                title={activeFilters ? "没有符合条件的记录" : "还没有投递记录"}
                description={
                  activeFilters
                    ? "换个筛选条件试试，或者清除筛选查看全部。"
                    : "当来源频道有新消息并命中转发规则时，这里会出现记录。"
                }
                action={activeFilters ? <Button size="sm" variant="secondary" onClick={reset}>清除筛选</Button> : undefined}
              />
            </div>
          ) : (
            <>
              <ul className="divide-y divide-line md:hidden">
                {rows.map((row) => (
                  <li key={row.id} className="flex items-start gap-3 px-3 py-3 active:bg-surface-2">
                    <input
                      type="checkbox"
                      className="mt-1 h-4 w-4 shrink-0 accent-[hsl(var(--primary))]"
                      checked={selected.includes(row.id)}
                      onChange={() => toggle(row.id)}
                      aria-label={`选择记录 ${row.id}`}
                    />
                    <button type="button" className="min-w-0 flex-1 text-left" onClick={() => openRow(row)}>
                      <div className="flex items-center gap-2">
                        <span className="min-w-0 flex-1 truncate text-sm font-medium text-fg">
                          {row.source_title || "—"}
                        </span>
                        <Badge tone={STATUS_TONE[row.status] ?? "neutral"} dot title={statusHint(row)}>
                          {statusLabel(row)}
                        </Badge>
                      </div>
                      <div className="mt-0.5 flex items-center gap-1.5 text-[11px] text-fg-muted">
                        <span className="truncate">{row.destination_title || "—"}</span>
                        <span className="text-fg-subtle">·</span>
                        <span className="shrink-0">{fmtShortDate(row.sent_at ?? row.received_at ?? row.next_attempt_at)}</span>
                        <span className="text-fg-subtle">·</span>
                        <span className="shrink-0">{MODE_LABEL[row.strategy] ?? row.strategy}</span>
                      </div>
                      {row.error ? (
                        <p className="mt-1 line-clamp-1 text-[11px] text-danger/80">{row.error}</p>
                      ) : null}
                    </button>
                  </li>
                ))}
              </ul>
              <div className="hidden md:block">
              <Table scrollable>
                <thead className="[&>tr>th]:sticky [&>tr>th]:top-0 [&>tr>th]:z-10 [&>tr>th]:bg-surface-2">
                  <tr>
                      <Th className="w-9">
                        <input
                          type="checkbox"
                          className="h-3.5 w-3.5 accent-[hsl(var(--primary))]"
                          checked={selected.length === rows.length && rows.length > 0}
                          onChange={toggleAll}
                          aria-label="全选"
                        />
                      </Th>
                      <Th>时间</Th>
                      <Th className="hidden sm:table-cell">来源频道</Th>
                      <Th className="hidden sm:table-cell">目标频道</Th>
                      <Th className="sm:hidden">来源 → 目标</Th>
                      <Th>状态</Th>
                      <Th className="hidden md:table-cell">方式</Th>
                      <Th className="hidden text-right md:table-cell">尝试</Th>
                      <Th className="hidden lg:table-cell">备注</Th>
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((row) => (
                      <Tr
                        key={row.id}
                        className={cn("cursor-pointer", selected.includes(row.id) && "bg-primary-soft/30")}
                        onClick={() => openRow(row)}
                      >
                        <Td onClick={(event) => event.stopPropagation()}>
                          <input
                            type="checkbox"
                            className="h-3.5 w-3.5 accent-[hsl(var(--primary))]"
                            checked={selected.includes(row.id)}
                            onChange={() => toggle(row.id)}
                            aria-label={`选择记录 ${row.id}`}
                          />
                        </Td>
                        <Td className="whitespace-nowrap text-fg-muted">
                          <span className="hidden sm:inline">
                            {fmtDate(row.sent_at ?? row.received_at ?? row.next_attempt_at)}
                          </span>
                          <span className="sm:hidden">{fmtShortDate(row.sent_at ?? row.received_at ?? row.next_attempt_at)}</span>
                        </Td>
                        <Td className="hidden max-w-[200px] sm:table-cell">
                          <span className="flex items-center gap-1.5">
                            {(() => {
                              const Icon = row.media ? MEDIA_ICON[row.media] : undefined;
                              return Icon ? (
                                <Icon className="h-3.5 w-3.5 shrink-0 text-fg-subtle" aria-label={row.media ?? "media"} />
                              ) : null;
                            })()}
                            <span className="truncate">{row.source_title || "—"}</span>
                          </span>
                          {row.preview ? (
                            <span className="mt-0.5 block truncate text-[11px] text-fg-subtle" title={row.preview}>
                              {row.preview}
                            </span>
                          ) : null}
                        </Td>
                        <Td className="hidden max-w-[180px] truncate text-fg-muted sm:table-cell">
                          {row.destination_title || "—"}
                        </Td>
                        <Td className="max-w-[120px] truncate sm:hidden">
                          <span>{row.source_title || "—"}</span>
                          <span className="text-fg-subtle"> → </span>
                          <span className="text-fg-muted">{row.destination_title || "—"}</span>
                          {row.preview ? (
                            <span className="mt-0.5 block truncate text-[11px] text-fg-subtle">{row.preview}</span>
                          ) : null}
                        </Td>
                        <Td>
                          <Badge tone={STATUS_TONE[row.status] ?? "neutral"} dot title={statusHint(row)}>
                            {statusLabel(row)}
                          </Badge>
                        </Td>
                        <Td className="hidden text-fg-muted md:table-cell">{MODE_LABEL[row.strategy] ?? row.strategy}</Td>
                        <Td className="hidden text-right text-fg-muted md:table-cell">{row.attempts || "—"}</Td>
                        <Td
                          className="hidden max-w-[240px] truncate text-danger/80 lg:table-cell"
                          title={row.error ?? ""}
                        >
                          {row.error ?? ""}
                        </Td>
                      </Tr>
                    ))}
                </tbody>
              </Table>
              </div>
              {deliveries.hasNextPage ? (
                <div className="border-t border-line p-3 text-center">
                  <Button
                    variant="ghost"
                    size="sm"
                    loading={deliveries.isFetchingNextPage}
                    onClick={() => void deliveries.fetchNextPage()}
                  >
                    加载更多
                  </Button>
                </div>
              ) : (
                <p className="border-t border-line p-3 text-center text-[11px] text-fg-subtle">
                  已经到底了，共 {rows.length} 条
                </p>
              )}
            </>
          )}
        </CardBody>
      </Card>

      <Drawer
        open={Boolean(detail) && detailAccountId === targetAccountId}
        onClose={closeDetail}
        title={detail ? `投递 #${detail.id}` : ""}
        description={detail ? `${detail.source_title} → ${detail.destination_title}` : undefined}
        footer={
          detail ? (
            <div className="flex justify-end gap-2">
              <Button variant="ghost" onClick={closeDetail}>
                关闭
              </Button>
              {detail.status !== "sent" && detail.status !== "skipped" ? (
                <Button variant="ghost" icon={SkipForward} disabled={busy} onClick={() => act(detail.id, "skip")}>
                  跳过此条
                </Button>
              ) : null}
              <Button
                variant="secondary"
                icon={RotateCcw}
                loading={busy}
                onClick={() => act(detail.id, "retry")}
              >
                {detail.status === "skipped" ? "重新投递" : "重试"}
              </Button>
            </div>
          ) : null
        }
      >
        {detail ? <DeliveryDetail row={detail} /> : null}
      </Drawer>
    </div>
  );
}
