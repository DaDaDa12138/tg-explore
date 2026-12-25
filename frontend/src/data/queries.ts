import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { api } from "../api";
import type {
  Account,
  AuthState,
  BackupList,
  BackfillJob,
  CompareResult,
  DebugMessage,
  DeliveryPage,
  DeliveryReasons,
  Destination,
  FolderInfo,
  LibraryArchiveReceipts,
  LibraryJobLifecycle,
  Route as RouteModel,
  RouteDetail,
  RoutePreview,
  RssPickableChannel,
  RssPreview,
  RssSubscription,
  RuntimeSummary,
  SettingsSummary,
  Source,
  SourceDetail,
  SourceIssueCategory,
  SourceIssuePage,
  SourceIssueReason,
  SourceListPage,
  Stats,
  StoragePolicy,
  SystemInfo,
  TotpStatus,
  TrafficOverview,
} from "../types";

export function useAuthState() {
  return useQuery({
    queryKey: ["auth-state"],
    queryFn: ({ signal }) => api<AuthState>("/api/auth/state", { signal }),
    staleTime: 30000,
    // The session cookie can expire while the tab is open; without a poll the
    // shell keeps claiming to be logged in and every page turns into a 401.
    refetchInterval: 60000,
  });
}

export function useAccounts() {
  return useQuery({
    queryKey: ["accounts"],
    queryFn: ({ signal }) => api<Account[]>("/api/accounts", { signal }),
    refetchInterval: 15000,
  });
}

export function useFolders(accountId?: number) {
  return useQuery({
    queryKey: ["folders", accountId],
    queryFn: ({ signal }) => api<FolderInfo[]>("/api/folders", { query: { account_id: accountId }, signal }),
    enabled: Boolean(accountId),
  });
}

export function useSources(accountId?: number, folderId?: number) {
  return useQuery({
    queryKey: ["sources", accountId, folderId],
    queryFn: ({ signal }) => api<Source[]>("/api/sources", { query: { account_id: accountId, folder_id: folderId }, signal }),
    enabled: Boolean(accountId),
  });
}

export function useDestinations(accountId?: number) {
  return useQuery({
    queryKey: ["destinations", accountId],
    queryFn: ({ signal }) => api<Destination[]>("/api/destinations", { query: { account_id: accountId }, signal }),
    enabled: Boolean(accountId),
  });
}

export function useRoutes(accountId?: number) {
  return useQuery({
    queryKey: ["routes", accountId],
    queryFn: ({ signal }) => api<RouteModel[]>("/api/routes", { query: { account_id: accountId }, signal }),
    enabled: Boolean(accountId),
    refetchInterval: 20000,
  });
}

export function useRouteDetail(routeId?: number) {
  return useQuery({
    queryKey: ["route", routeId],
    queryFn: ({ signal }) => api<RouteDetail>(`/api/routes/${routeId}`, { signal }),
    enabled: Boolean(routeId),
    refetchInterval: 10000,
  });
}

export function useStats(accountId?: number) {
  return useQuery({
    queryKey: ["stats", accountId],
    queryFn: ({ signal }) => api<Stats>("/api/stats", { query: { account_id: accountId }, signal }),
    refetchInterval: 5000,
  });
}

/** Host-written, read-only download/media snapshot; polling is deliberately slow. */
export function useRuntimeSummary() {
  return useQuery({
    queryKey: ["runtime-summary"],
    queryFn: ({ signal }) => api<RuntimeSummary>("/api/runtime-summary", { signal }),
    refetchInterval: 60000,
    staleTime: 0,
  });
}

export interface DeliveryFilters {
  status?: string;
  route_id?: number;
  destination_id?: number;
  origin?: string;
  q?: string;
  /** Prefix of the error text, e.g. PROTECTED or FILTERED. */
  reason?: string;
  /** Local Source.id; only rows whose recorded source matches are returned. */
  source_id?: number;
  account_id?: number;
}

/** Why rows were skipped or failed, grouped by error code (not one row at a time). */
export function useDeliveryReasons(days: number, accountId?: number) {
  return useQuery({
    queryKey: ["delivery-reasons", days, accountId],
    queryFn: ({ signal }) =>
      api<DeliveryReasons>("/api/deliveries/reasons", { query: { days, account_id: accountId }, signal }),
    staleTime: 30000,
  });
}

export function useDeliveries(filters: DeliveryFilters) {
  return useInfiniteQuery({
    queryKey: ["deliveries", filters],
    initialPageParam: undefined as number | undefined,
    queryFn: ({ pageParam, signal }) =>
      api<DeliveryPage>("/api/deliveries", {
        query: {
          status_filter: filters.status,
          route_id: filters.route_id,
          destination_id: filters.destination_id,
          origin: filters.origin,
          q: filters.q,
          reason: filters.reason,
          source_id: filters.source_id,
          // Deliveries only carry channel ids, which two accounts can share.
          account_id: filters.account_id,
          before_id: pageParam,
          limit: 30,
        },
        signal,
      }),
    getNextPageParam: (last) => (last.has_more ? last.items[last.items.length - 1]?.id : undefined),
  });
}

export interface SourceIssueFilters {
  category: SourceIssueCategory;
  q: string;
  folder?: number;
  reason?: SourceIssueReason;
  limit: number;
  offset: number;
}

/**
 * One page of an account's source read issues. Read-only, bounded and
 * server-filtered: the account card never pulls the whole source list.
 */
export function useSourceIssues(accountId: number | undefined, filters: SourceIssueFilters) {
  return useQuery({
    queryKey: ["source-issues", accountId, filters],
    enabled: Boolean(accountId),
    queryFn: ({ signal }) =>
      api<SourceIssuePage>(`/api/accounts/${accountId}/source-issues`, {
        query: {
          category: filters.category,
          q: filters.q || undefined,
          folder: filters.folder,
          reason: filters.reason,
          limit: filters.limit,
          offset: filters.offset,
        },
        signal,
      }),
    // 404/422 are answers, not transient failures: retrying would only hide them.
    retry: (count, err) => {
      const status = (err as { status?: number }).status;
      return count < 1 && status !== 403 && status !== 404 && status !== 422;
    },
  });
}

export type SourceListView = "all" | "unassigned" | "folder";

export interface SourceListFilters {
  view: SourceListView;
  folder?: number;
  q?: string;
  status?: string;
  sort?: string;
  limit: number;
  offset: number;
}

/** One server-filtered page of an account's sources (distinct Source rows). */
export function useSourceList(accountId: number | undefined, filters: SourceListFilters, enabled = true) {
  return useQuery({
    queryKey: ["source-list", accountId, filters],
    enabled: Boolean(accountId) && enabled,
    queryFn: ({ signal }) =>
      api<SourceListPage>(`/api/accounts/${accountId}/sources`, {
        query: {
          view: filters.view,
          folder: filters.view === "folder" ? filters.folder : undefined,
          q: filters.q || undefined,
          status: filters.status && filters.status !== "all" ? filters.status : undefined,
          sort: filters.sort,
          limit: filters.limit,
          offset: filters.offset,
        },
        signal,
      }),
    // 403/404/422 are answers (missing account/folder, bad params), not transient.
    retry: (count, err) => {
      const status = (err as { status?: number }).status;
      return count < 1 && status !== 403 && status !== 404 && status !== 422;
    },
  });
}

/** Account-scoped single source detail: effective + configured rules and delivery counts. */
export function useSourceDetail(accountId: number | undefined, sourceId: number | undefined) {
  return useQuery({
    queryKey: ["source-detail", accountId, sourceId],
    enabled: Boolean(accountId) && Boolean(sourceId),
    queryFn: ({ signal }) =>
      api<SourceDetail>(`/api/accounts/${accountId}/sources/${sourceId}`, { signal }),
    retry: (count, err) => {
      const status = (err as { status?: number }).status;
      return count < 1 && status !== 403 && status !== 404 && status !== 422;
    },
  });
}

export function useSettings() {
  return useQuery({
    queryKey: ["settings"],
    queryFn: ({ signal }) => api<SettingsSummary>("/api/settings", { signal }),
    staleTime: 10000,
  });
}

export function useTotpStatus() {
  return useQuery({
    queryKey: ["totp"],
    queryFn: ({ signal }) => api<TotpStatus>("/api/auth/totp", { signal }),
    staleTime: 30000,
  });
}

export function useSystemInfo() {
  return useQuery({
    queryKey: ["system-info"],
    queryFn: ({ signal }) => api<SystemInfo>("/api/system/info", { signal }),
    refetchInterval: 30000,
  });
}

export function useBackups() {
  return useQuery({
    queryKey: ["backups"],
    queryFn: ({ signal }) => api<BackupList>("/api/system/backups", { signal }),
    refetchInterval: 60000,
  });
}

export function useStoragePolicy() {
  return useQuery({
    queryKey: ["storage-policy"],
    queryFn: ({ signal }) => api<StoragePolicy>("/api/system/storage-policy", { signal }),
    refetchInterval: 60000,
  });
}

export function useTraffic(days: number) {
  return useQuery({
    queryKey: ["traffic", days],
    queryFn: ({ signal }) => api<TrafficOverview>("/api/traffic", { query: { days }, signal }),
    refetchInterval: 30000,
  });
}

export function useRssFeeds(accountId?: number) {
  return useQuery({
    queryKey: ["rss-feeds", accountId],
    queryFn: ({ signal }) => api<{ feeds: RssSubscription[] }>("/api/rss/feeds", { query: { account_id: accountId }, signal }),
    enabled: Boolean(accountId),
    staleTime: 10000,
  });
}

export function useRssFeed(feedId?: number | null) {
  return useQuery({
    queryKey: ["rss-feed", feedId],
    queryFn: ({ signal }) => api<RssSubscription>(`/api/rss/feeds/${feedId}`, { signal }),
    enabled: Boolean(feedId),
    staleTime: 10000,
    // The first seed runs in the background (history reads can hit a FloodWait), so
    // poll until it lands instead of showing an empty feed until the user reloads.
    refetchInterval: (query) => (query.state.data && !query.state.data.seeded_at ? 4000 : false),
  });
}

export function useRssPreview(feedId: number | null | undefined, enabled: boolean) {
  return useQuery({
    queryKey: ["rss-preview", feedId],
    queryFn: ({ signal }) => api<RssPreview>(`/api/rss/feeds/${feedId}/preview`, { query: { limit: 8 }, signal, timeoutMs: 60_000 }),
    enabled: Boolean(feedId) && enabled,
    staleTime: 15000,
  });
}

export function useRssChannels(accountId?: number, q = "") {
  return useQuery({
    queryKey: ["rss-channels", accountId, q],
    queryFn: ({ signal }) => api<{ channels: RssPickableChannel[] }>("/api/rss/channels", { query: { account_id: accountId, q }, signal }),
    enabled: Boolean(accountId),
    staleTime: 30000,
  });
}

export function useDebugMessage(params: { accountId?: number; channelId?: string; msgId?: string }, enabled: boolean) {
  return useQuery({
    queryKey: ["debug-message", params],
    queryFn: ({ signal }) =>
      api<DebugMessage>("/api/debug/message", {
        query: { account_id: params.accountId, channel_id: params.channelId, msg_id: params.msgId },
        signal,
      }),
    enabled,
    retry: false,
  });
}

/**
 * Backfill jobs of one account (optionally of a single rule).
 *
 * A job scans a few hundred messages, so progress only exists as these rows: poll
 * while something is running and go quiet once everything has finished.
 */
export function useBackfills(accountId?: number, routeId?: number) {
  return useQuery({
    queryKey: ["backfills", accountId ?? null, routeId ?? null],
    queryFn: ({ signal }) =>
      api<{ items: BackfillJob[] }>("/api/backfills", {
        query: { account_id: accountId, route_id: routeId, limit: 50 },
        signal,
      }),
    enabled: Boolean(accountId),
    refetchInterval: (query) =>
      (query.state.data?.items ?? []).some((job) => job.status === "running") ? 3000 : false,
  });
}

/** Dry run: how this rule would classify the posts it last delivered. */
export function useRoutePreview(routeId: number | null, enabled: boolean) {
  return useQuery({
    queryKey: ["route-preview", routeId],
    queryFn: ({ signal }) => api<RoutePreview>(`/api/routes/${routeId}/preview`, { query: { limit: 30 }, signal, timeoutMs: 120_000 }),
    enabled: Boolean(routeId) && enabled,
    retry: false,
    staleTime: 0,
    gcTime: 0,
  });
}

export function useCompare(params: Record<string, string | number | undefined>, enabled: boolean) {
  return useQuery({
    queryKey: ["compare", params],
    queryFn: ({ signal }) => api<CompareResult>("/api/debug/compare", { query: params, signal, timeoutMs: 120_000 }),
    enabled,
    retry: false,
  });
}


export function useLibraryArchiveReceipts(params: {
  libraryId: number | null;
  category?: string;
  sourceId?: number | null;
  hours: number;
  anchorId?: number | null;
}) {
  return useQuery({
    queryKey: [
      "library-archive",
      params.libraryId,
      params.category ?? null,
      params.sourceId ?? null,
      params.hours,
      params.anchorId ?? null,
    ],
    queryFn: ({ signal }) =>
      api<LibraryArchiveReceipts>(
        `/api/library/libraries/${params.libraryId}/archive-receipts`,
        {
          query: {
            category: params.category,
            source_id: params.sourceId ?? undefined,
            hours: params.hours,
            limit: 20,
            anchor_id: params.anchorId ?? undefined,
          },
          signal,
        },
      ),
    enabled: Boolean(params.libraryId),
    refetchInterval: 15000,
  });
}

export function useJobLifecycle(jobId: number, enabled = true) {
  return useQuery({
    queryKey: ["library-job-lifecycle", jobId],
    queryFn: ({ signal }) => api<LibraryJobLifecycle>(`/api/library/jobs/${jobId}/lifecycle`, { signal }),
    enabled: enabled && Number.isFinite(jobId),
    refetchInterval: 15000,
  });
}
