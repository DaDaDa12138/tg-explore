import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useLocation } from "react-router";
import {
  AlertTriangle,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Database,
  FileVideo,
  Folder,
  FolderOpen,
  HardDrive,
  KeyRound,
  Link2,
  ListChecks,
  Pause,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Server,
  ShieldCheck,
  SlidersHorizontal,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import { api, errorMessage } from "../api";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardBody, CardHeader } from "../components/ui/card";
import { CopyButton } from "../components/ui/copy-button";
import { Dialog } from "../components/ui/dialog";
import { EmptyState, ErrorState, SkeletonList } from "../components/ui/feedback";
import { Field, Input, Select } from "../components/ui/input";
import { PageHeader } from "../components/ui/page-header";
import { ProgressBar } from "../components/ui/progress";
import { ArchiveExceptionsWorkbench } from "../components/archive-exceptions-workbench";
import { ArchiveReceiptsCard } from "../components/archive-receipts-card";
import { RemoteMetadataProbe } from "../components/remote-metadata-probe";
import { ReadDiagnosticsCard } from "../components/read-diagnostics-card";
import { IdentityInventoryCard } from "../components/identity-inventory-card";
import { RestorePreviewWorkbench } from "../components/restore-preview-workbench";
import { ReviewMediaCard } from "../components/review-media-card";
import { JobLifecycleTimeline } from "../components/job-lifecycle";
import { Switch } from "../components/ui/switch";
import { Table, TableEmpty, Td, Th, Tr } from "../components/ui/table";
import { Tabs } from "../components/ui/tabs";
import { toast } from "../components/ui/toast";
import { useDestinations } from "../data/queries";
import { cn } from "../lib/cn";
import { clampJobOffset, parseJobId } from "../lib/library-jobs";
import { fmtAgo, fmtBytes, fmtDate, fmtNumber } from "../lib/format";
import { useAccount } from "../providers/account-provider";
import { useClearUrlState, useUrlState } from "../lib/use-url-state";
import type {
  Destination,
  LibraryBrowse,
  LibraryDav,
  LibraryEntryRow,
  LibraryFileRow,
  LibraryJob,
  LibraryRoot,
  LibraryRow,
  LibraryStats,
  LibraryWatchSource,
} from "../types";

const ERROR_CATEGORY_LABEL: Record<string, string> = {
  upload: "上传或校验失败",
  cleanup: "清理未完成",
  other: "处理异常",
  local_source: "本地源不可用",
  source_changed: "本地源在校验期间发生变化",
  path: "库内路径无效",
  timeout: "远端校验超时",
  rate_limit: "Telegram 限流，等待重试",
  permission: "缺少频道读取权限",
  account: "账号未连接",
  channel: "远端消息与频道不匹配",
  integrity: "内容校验不一致",
  parts: "分片索引不完整或冲突",
  metadata: "远端元数据无法确认",
  unknown: "校验未完成",
};

type TabKey = "upload" | "content" | "access" | "jobs" | "exceptions";

const ACTIVE_JOB = new Set(["queued", "scanning", "running", "paused"]);
const STATUS_TONE: Record<string, "neutral" | "primary" | "success" | "warn" | "danger" | "info"> = {
  pending: "neutral",
  hashing: "info",
  uploading: "primary",
  verifying: "info",
  done: "success",
  failed: "danger",
  skipped: "warn",
  queued: "neutral",
  scanning: "info",
  running: "primary",
  paused: "warn",
  cancelled: "neutral",
};
const STATUS_LABEL: Record<string, string> = {
  pending: "待处理",
  hashing: "校验中",
  uploading: "上传中",
  verifying: "复核中",
  done: "已完成",
  failed: "失败",
  skipped: "跳过",
  queued: "排队",
  scanning: "扫描",
  running: "运行",
  paused: "暂停",
  cancelled: "已取消",
};
const JOB_LABEL: Record<string, string> = {
  upload: "上传",
  reindex: "重建索引",
  verify: "校验",
  cleanup: "清理",
  import: "导入频道",
};

const JOB_STATUS_FILTERS = [
  ["", "全部状态"],
  ["queued", "排队"],
  ["scanning", "扫描"],
  ["running", "运行"],
  ["paused", "暂停"],
  ["cancelled", "已取消"],
  ["done", "已完成"],
  ["failed", "失败"],
] as const;
const JOB_KIND_FILTERS = [
  ["", "全部类型"],
  ["upload", "上传"],
  ["reindex", "重建索引"],
  ["verify", "校验"],
  ["cleanup", "清理"],
  ["import", "导入频道"],
] as const;

const MEDIA_KIND_LABEL: Record<string, string> = {
  video: "视频",
  audio: "音频",
  image: "图片",
  subtitle: "字幕",
  other: "其他",
};

const CLEANUP_LABEL: Record<string, string> = {
  complete: "源已删除",
  waiting_verification: "等待校验或 manifest",
  waiting_cleanup: "等待清理",
  unknown: "来源未记录",
  no_source: "无源文件",
  retained: "按任务快照保留",
  historical_unknown: "历史策略未知（无快照）",
  partial: "部分已清理",
  failed: "清理失败",
  empty: "无文件",
  mixed: "状态混合",
};

const MANIFEST_LABEL: Record<string, string> = {
  none: "未发送",
  pending: "待发送",
  sent: "已发送",
  failed: "发送失败",
  unknown: "结果未知",
  legacy_recorded: "历史记录",
};

function epochLabel(value?: number | null): string {
  if (!value || value <= 0) return "—";
  return fmtDate(new Date(value * 1000).toISOString());
}

function originLabel(job: LibraryJob): string {
  const origin = job.origin;
  if (!origin) return "未记录（历史任务或非 qB 来源）";
  if (origin.kind === "ambiguous") return `来源链不唯一（${origin.count ?? 0} 个 qB 交接）`;
  if (origin.kind !== "qb-handoff") return "未记录（历史任务或非 qB 来源）";
  const hash = origin.torrent_hash_short ? `qB ${origin.torrent_hash_short}` : "qB 交接";
  const name = origin.torrent_name ? ` · ${origin.torrent_name}` : "";
  return `${hash}${name}`;
}

function cleanupLabel(job: LibraryJob): string {
  const cleanup = job.cleanup;
  if (!cleanup || cleanup.total === 0) return "清理记录 0/0 · 无文件";
  const parts = [`清理记录 ${cleanup.deleted}/${cleanup.total}`];
  if (cleanup.failed) parts.push(`失败 ${cleanup.failed}`);
  if (cleanup.waiting_verification) parts.push(`待校验 ${cleanup.waiting_verification}`);
  if (cleanup.waiting_cleanup) parts.push(`待清理 ${cleanup.waiting_cleanup}`);
  if (cleanup.unknown) parts.push(`来源未知 ${cleanup.unknown}`);
  if (cleanup.no_source) parts.push(`无来源 ${cleanup.no_source}`);
  if (cleanup.retained) parts.push(`按任务快照保留 ${cleanup.retained}`);
  if (cleanup.policy_unknown) parts.push(`历史策略未知 ${cleanup.policy_unknown}`);
  parts.push(CLEANUP_LABEL[cleanup.state] ?? cleanup.state);
  return parts.join(" · ");
}

function jobSourceLabel(job: LibraryJob, sources: LibraryWatchSource[]): string {
  const id = job.source_id ?? job.watch_source_id;
  if (!id) return "手动上传或历史任务（无来源记录）";
  const source = sources.find((row) => row.id === id);
  if (!source) return `自动源 #${id}（已删除或不在当前媒体库）`;
  return `${source.label || source.path || "自动源"} · #${id}`;
}

function toneFor(status: string) {
  return STATUS_TONE[status] ?? "neutral";
}

function labelFor(status: string) {
  return STATUS_LABEL[status] ?? status;
}

function progressOf(job: LibraryJob | null | undefined): number {
  if (!job) return 0;
  if (job.bytes_total > 0) return Math.min(100, (job.bytes_done / job.bytes_total) * 100);
  if (job.total > 0) return Math.min(100, (job.done / job.total) * 100);
  return 0;
}

function LibrarySummary({
  library,
  stats,
  accountName,
  watchEnabled,
  watchTotal,
}: {
  library: LibraryRow;
  stats?: LibraryStats;
  accountName: string;
  watchEnabled: number;
  watchTotal: number;
}) {
  const failed = stats?.files?.failed ?? library.failed;
  return (
    <Card className="mb-3">
      <CardBody className="flex flex-wrap items-center gap-x-4 gap-y-1.5 px-3 py-2 text-xs text-fg-muted">
        <span className="min-w-0 max-w-full truncate text-sm font-semibold text-fg">{library.name}</span>
        <span className="whitespace-nowrap">
          总占用 <b className="font-semibold text-fg">{fmtBytes(stats?.bytes ?? library.bytes)}</b>
        </span>
        <span className="whitespace-nowrap">
          已完成 <b className="font-semibold text-fg">{fmtNumber(stats?.files?.done ?? library.files)}</b>
        </span>
        <span className="whitespace-nowrap">
          失败 <b className={failed ? "font-semibold text-danger" : "font-semibold text-fg"}>{fmtNumber(failed)}</b>
        </span>
        <span className="min-w-0 max-w-full truncate">
          账号 <span className="text-fg">{accountName}</span>
        </span>
        <span className="whitespace-nowrap">
          自动上传{" "}
          <span className="text-fg">
            {watchEnabled > 0 ? `${watchEnabled}/${watchTotal} 个源` : "未开启"}
          </span>
        </span>
      </CardBody>
    </Card>
  );
}

function LibraryPicker({
  libraries,
  value,
  onChange,
  onCreate,
}: {
  libraries: LibraryRow[];
  value: number | null;
  onChange: (id: number) => void;
  onCreate: () => void;
}) {
  return (
    <div className="flex min-w-0 flex-1 items-center gap-2 sm:w-auto sm:flex-none">
      <Select
        aria-label="选择媒体库"
        className="min-w-0 flex-1 sm:w-[15rem] sm:flex-none"
        value={value ?? ""}
        onChange={(event) => onChange(Number(event.target.value))}
      >
        {libraries.length === 0 ? <option value="">还没有媒体库</option> : null}
        {libraries.map((row) => (
          <option key={row.id} value={row.id}>
            {row.name} · {fmtBytes(row.bytes)} · {row.channel_title}
          </option>
        ))}
      </Select>
      <Button icon={Plus} variant="secondary" className="shrink-0" onClick={onCreate}>
        <span className="sm:hidden">新建</span>
        <span className="hidden sm:inline">新建媒体库</span>
      </Button>
    </div>
  );
}

function Breadcrumb({
  path,
  onNavigate,
}: {
  path: string;
  onNavigate: (next: string) => void;
}) {
  const parts = path ? path.split("/") : [];
  return (
    <div className="flex flex-wrap items-center gap-1 text-xs text-fg-muted">
      <button type="button" className="rounded px-1 py-0.5 hover:bg-surface-2 hover:text-fg" onClick={() => onNavigate("")}>
        根目录
      </button>
      {parts.map((part, index) => {
        const target = parts.slice(0, index + 1).join("/");
        return (
          <span key={target} className="flex items-center gap-1">
            <ChevronRight className="h-3 w-3 text-fg-subtle" aria-hidden />
            <button
              type="button"
              className="rounded px-1 py-0.5 hover:bg-surface-2 hover:text-fg"
              onClick={() => onNavigate(target)}
            >
              {part}
            </button>
          </span>
        );
      })}
    </div>
  );
}

function BrowseList({
  data,
  selected,
  onToggle,
  onOpen,
}: {
  data: LibraryBrowse;
  selected: Set<string>;
  onToggle: (path: string) => void;
  onOpen: (path: string) => void;
}) {
  if (data.entries.length === 0) {
    return <EmptyState compact icon={FolderOpen} title="这个目录是空的" description="换一个目录，或把媒体文件放进服务器上的根目录。" />;
  }
  return (
    <div className="divide-y divide-line/70">
      {data.entries.map((entry: LibraryEntryRow) => {
        const selectable = !entry.is_dir;
        return (
          <div key={entry.path} className="flex items-center gap-3 px-3 py-2 hover:bg-surface-2/60">
            {entry.is_dir ? (
              <button
                type="button"
                className="flex min-w-0 flex-1 items-center gap-2 text-left"
                onClick={() => onOpen(entry.path)}
              >
                <Folder className="h-4 w-4 shrink-0 text-warn" aria-hidden />
                <span className="truncate text-sm text-fg">{entry.name}</span>
                <ChevronRight className="h-3.5 w-3.5 shrink-0 text-fg-subtle" aria-hidden />
              </button>
            ) : (
              <>
                <input
                  type="checkbox"
                  className="h-4 w-4 shrink-0 accent-[var(--color-primary)]"
                  checked={selected.has(entry.path)}
                  disabled={!selectable}
                  onChange={() => onToggle(entry.path)}
                  aria-label={`选择 ${entry.name}`}
                />
                <FileVideo className={cn("h-4 w-4 shrink-0", selectable ? "text-primary" : "text-fg-subtle")} aria-hidden />
                <div className="min-w-0 flex-1">
                  <p className={cn("truncate text-sm", selectable ? "text-fg" : "text-fg-muted")}>{entry.name}</p>
                  <p className="text-[11px] text-fg-subtle">
                    {fmtBytes(entry.size)} · {entry.media_kind}
                  </p>
                </div>
              </>
            )}
          </div>
        );
      })}
    </div>
  );
}

export default function LibraryPage() {
  const location = useLocation();

  useEffect(() => {
    if (location.hash !== "#review-media") return;
    const target = document.getElementById("review-media");
    if (target) target.scrollIntoView({ block: "start" });
  }, [location.hash, location.key]);

  const { accounts, selectedId, loading: accountsLoading } = useAccount();
  const client = useQueryClient();
  const [tab, setTab] = useState<TabKey>("upload");
  const [libraryId, setLibraryId] = useState<number | null>(null);
  const [libraryLinkError, setLibraryLinkError] = useState<string | null>(null);
  const accountHydratedRef = useRef(false);
  const previousAccountRef = useRef<number | undefined>(undefined);
  const [jobOffset, setJobOffset] = useState(0);
  const [jobAnchor, setJobAnchor] = useState(0);
  const [jobParam, setJobParam] = useUrlState("job");
  const [fileParam, setFileParam] = useUrlState("file");
  const [libParam, setLibParam] = useUrlState("lib");
  const [jobStatus, setJobStatus] = useUrlState("status");
  const [jobKind, setJobKind] = useUrlState("kind");
  const [restoreParam, setRestoreParam] = useUrlState("xrestore");
  const clearJobFilters = useClearUrlState(["status", "kind"]);
  const clearContentParams = useClearUrlState(["cq", "cstatus", "ckind", "csort"]);
  const clearInventoryParams = useClearUrlState(["invcat", "invreason", "invpage"]);
  const clearExceptionParams = useClearUrlState([
    "xgroup", "xkind", "xscope", "xreview", "xq", "xjob", "xsort",
    "xcand", "xmanifest", "xfile", "xver", "xqueue", "xrestore",
  ]);
  const deepJobId = parseJobId(jobParam);
  const invalidJobLink = Boolean(jobParam) && !deepJobId;
  const appliedJobRef = useRef("");

  useEffect(() => {
    if (location.hash === "#watch-sources") {
      setTab("upload");
      const timer = window.setTimeout(() => {
        document.getElementById("watch-sources")?.scrollIntoView({ block: "start" });
      }, 120);
      return () => window.clearTimeout(timer);
    }
    if (location.hash === "#review-media") {
      const timer = window.setTimeout(() => {
        document.getElementById("review-media")?.scrollIntoView({ block: "start" });
      }, 120);
      return () => window.clearTimeout(timer);
    }
  }, [location.hash, location.key]);

  useEffect(() => {
    if (jobStatus || jobKind) setTab("jobs");
  }, [jobStatus, jobKind]);

  useEffect(() => {
    const params = new URLSearchParams(location.search);
    if (jobParam) return;
    if (params.get("xrestore")) {
      setTab("access");
      return;
    }
    if (
      ["xgroup", "xkind", "xscope", "xreview", "xq", "xjob", "xsort", "xcand", "xmanifest", "xfile", "xver", "xqueue"].some((key) =>
        params.get(key),
      )
    ) {
      setTab("exceptions");
    } else if (["cq", "cstatus", "ckind", "csort", "file"].some((key) => params.get(key))) {
      setTab("content");
    } else if (["invcat", "invreason", "invpage"].some((key) => params.get(key))) {
      setTab("access");
    }
  }, [location.search, jobParam]);

  useEffect(() => {
    if (tab === "content" && jobParam) setJobParam("");
  }, [tab, jobParam, setJobParam]);
  const [createOpen, setCreateOpen] = useState(false);
  const [token, setToken] = useState<{ token: string; url: string; username: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleteChannel, setDeleteChannel] = useState(true);
  const [deleting, setDeleting] = useState(false);

  const libraries = useQuery({
    queryKey: ["library-libraries", selectedId],
    queryFn: ({ signal }) =>
      api<{ items: LibraryRow[] }>("/api/library/libraries", {
        query: { account_id: selectedId },
        signal,
      }),
    enabled: Boolean(selectedId),
    refetchInterval: 15000,
  });
  const rows = useMemo(() => libraries.data?.items ?? [], [libraries.data]);
  const library = useMemo(
    () => rows.find((row) => row.id === libraryId && row.account_id === selectedId) ?? null,
    [rows, libraryId, selectedId],
  );
  const activeLibraryId = library?.id ?? null;
  const deepJob = useQuery({
    queryKey: ["library-job", deepJobId],
    queryFn: ({ signal }) => api<LibraryJob>(`/api/library/jobs/${deepJobId}`, { signal }),
    enabled: deepJobId > 0,
    retry: false,
  });

  useEffect(() => {
    if (selectedId === undefined) return;
    const previous = previousAccountRef.current;
    previousAccountRef.current = selectedId;
    if (!accountHydratedRef.current) {
      accountHydratedRef.current = true;
      return;
    }
    if (previous === selectedId) return;
    setLibraryId(null);
    setLibraryLinkError(null);
    setToken(null);
    setDeleteOpen(false);
    setCreateOpen(false);
    setJobOffset(0);
    setJobAnchor(0);
    setFileParam("");
    setLibParam("");
    clearInventoryParams();
  }, [selectedId, setFileParam, setLibParam, clearInventoryParams]);

  useEffect(() => {
    setJobOffset(0);
    setJobAnchor(0);
  }, [activeLibraryId, jobStatus, jobKind]);

  useEffect(() => {
    if (jobParam) {
      setTab("jobs");
      if (fileParam) setFileParam("");
    }
  }, [jobParam, fileParam, setFileParam]);

  useEffect(() => {
    const job = deepJob.data;
    if (!job) return;
    const key = `${selectedId ?? 0}:${job.id}`;
    if (appliedJobRef.current === key) return;
    if (rows.some((row) => row.id === job.library_id && row.account_id === selectedId)) {
      appliedJobRef.current = key;
      setLibraryId(job.library_id);
      setTab("jobs");
    }
  }, [deepJob.data, rows, selectedId]);

  useEffect(() => {
    if (!selectedId || libraries.isLoading || !libraries.isFetched) return;
    if (libraries.isError) {
      if (libParam) setLibraryLinkError("无法加载当前账号的媒体库列表，请稍后重试。");
      return;
    }
    if (libParam) {
      const wanted = parseJobId(libParam);
      if (!wanted) {
        setLibraryId(null);
        setLibraryLinkError("媒体库链接无效：请检查地址中的 lib 参数。");
        return;
      }
      const match = rows.find((row) => row.id === wanted && row.account_id === selectedId);
      if (match) {
        setLibraryId(match.id);
        setLibraryLinkError(null);
      } else {
        setLibraryId(null);
        setLibraryLinkError(`找不到当前账号可访问的媒体库 #${wanted}。链接不会自动回退到其他媒体库。`);
      }
      return;
    }
    setLibraryLinkError(null);
    if (rows.length === 0) {
      if (libraryId !== null) setLibraryId(null);
      return;
    }
    if (!rows.some((row) => row.id === libraryId)) setLibraryId(rows[0].id);
  }, [selectedId, libraries.isLoading, libraries.isFetched, libraries.isError, rows, libParam, libraryId]);

  const jobs = useQuery({
    queryKey: ["library-jobs", activeLibraryId, jobOffset, jobAnchor, jobStatus, jobKind],
    queryFn: ({ signal }) =>
      api<{ items: LibraryJob[]; total?: number; limit?: number; offset?: number }>("/api/library/jobs", {
        query: {
          library_id: activeLibraryId ?? 0,
          limit: 50,
          offset: jobOffset,
          anchor_id: jobAnchor || undefined,
          status: jobStatus || undefined,
          kind: jobKind || undefined,
        },
        signal,
      }),
    enabled: Boolean(activeLibraryId),
    refetchInterval: 3000,
  });
  const jobTotal = jobs.data?.total ?? jobs.data?.items.length ?? 0;
  const jobPageSize = jobs.data?.limit ?? 50;
  const jobActive = jobs.data?.items.some((job) => ACTIVE_JOB.has(job.status)) ?? false;

  useEffect(() => {
    if (!jobs.data) return;
    const next = clampJobOffset(jobOffset, jobTotal, jobPageSize);
    if (next !== jobOffset) setJobOffset(next);
  }, [jobOffset, jobPageSize, jobTotal, jobs.data]);

  const deepJobWrongLibrary = Boolean(
    deepJob.data && !libraries.isLoading && !rows.some(
      (row) => row.id === deepJob.data?.library_id && row.account_id === selectedId,
    ),
  );

  function goJobPage(nextOffset: number) {
    if (nextOffset > 0 && jobOffset === 0) {
      const first = jobs.data?.items[0]?.id;
      if (first) setJobAnchor(first);
    }
    if (nextOffset <= 0) setJobAnchor(0);
    setJobOffset(Math.max(0, nextOffset));
  }

  const stats = useQuery({
    queryKey: ["library-stats", activeLibraryId],
    queryFn: ({ signal }) => api<LibraryStats>(`/api/library/libraries/${activeLibraryId}/stats`, { signal }),
    enabled: Boolean(activeLibraryId),
    refetchInterval: jobActive ? 5000 : false,
  });
  const watchSources = useQuery({
    queryKey: ["library-watch-sources", activeLibraryId],
    queryFn: ({ signal }) =>
      api<{ items: LibraryWatchSource[] }>(
        `/api/library/libraries/${activeLibraryId}/watch-sources`,
        { signal },
      ),
    enabled: Boolean(activeLibraryId),
    refetchInterval: 15000,
  });
  const watchRows = watchSources.data?.items ?? [];
  const enabledWatchCount = watchRows.filter((row) => row.enabled).length;

  async function refreshLibrary() {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["library-libraries"] }),
      client.invalidateQueries({ queryKey: ["library-jobs", activeLibraryId] }),
      client.invalidateQueries({ queryKey: ["library-stats", activeLibraryId] }),
      client.invalidateQueries({ queryKey: ["library-entries", activeLibraryId] }),
    ]);
  }

  async function deleteLibrary() {
    if (!library) return;
    setDeleting(true);
    try {
      await api(`/api/library/libraries/${library.id}?delete_channel=${deleteChannel}`, {
        method: "DELETE",
      });
      toast.success(deleteChannel ? "媒体库与 Telegram 频道已删除" : "媒体库已删除，频道保留");
      setDeleteOpen(false);
      setLibraryId(null);
      setToken(null);
      await client.invalidateQueries({ queryKey: ["library-libraries"] });
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setDeleting(false);
    }
  }

  async function createToken() {
    if (!library) return;
    setBusy(true);
    try {
      const created = await api<{ token: string; url: string; username: string }>(
        `/api/library/libraries/${library.id}/token`,
        { method: "POST" },
      );
      setToken(created);
      await refreshLibrary();
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  const tabs = [
    { value: "upload", label: "上传", icon: Upload },
    { value: "content", label: "内容", icon: Database, count: stats.data?.files?.done ?? library?.files },
    { value: "access", label: "接入", icon: Link2 },
    { value: "jobs", label: "任务", icon: ListChecks, count: jobTotal },
    { value: "exceptions", label: "归档异常", icon: AlertTriangle },
  ];

  const statusCards = (
    <div className="space-y-4">
      <ReviewMediaCard />
      <ArchiveReceiptsCard libraryId={activeLibraryId} />
    </div>
  );

  function changeTab(value: string) {
    const next = value as TabKey;
    setTab(next);
    if (next !== "exceptions") clearExceptionParams();
    if (next !== "content") clearContentParams();
    if (next !== "access") clearInventoryParams();
    if (next === "content") {
      setJobParam("");
    } else if (next === "jobs") {
      setFileParam("");
      setLibParam("");
    } else {
      setFileParam("");
      setLibParam("");
      setJobParam("");
    }
  }

  return (
    <div>
      <PageHeader
        title="媒体库"
        description={`当前账号：${accounts.find((row) => row.id === selectedId)?.display_name ?? "未选择"}。这里只显示该账号绑定的媒体库；上传、下载、校验和删除都使用同一个账号。`}
        actions={
          <div className="flex w-full min-w-0 flex-wrap items-center gap-2 sm:w-auto">
            <LibraryPicker
              libraries={rows}
              value={libraryId}
              onChange={(next) => {
                setJobParam("");
                setFileParam("");
                setLibParam("");
                clearExceptionParams();
                clearContentParams();
                clearInventoryParams();
                setLibraryId(next);
              }}
              onCreate={() => setCreateOpen(true)}
            />
            <Button
              size="icon-sm"
              variant="ghost"
              title="删除媒体库"
              disabled={!library}
              onClick={() => {
                setDeleteChannel(true);
                setDeleteOpen(true);
              }}
            >
              <Trash2 className="h-4 w-4" />
            </Button>
          </div>
        }
      />

      {accountsLoading ? (
        <SkeletonList rows={4} />
      ) : !selectedId ? (
        <Card>
          <EmptyState
            icon={HardDrive}
            title="没有可用的 Telegram 账号"
            description="先到账号页登录一个 Telegram 账号，媒体库必须绑定到具体账号。"
          />
        </Card>
      ) : libraries.error ? (
        <ErrorState message={errorMessage(libraries.error)} onRetry={() => void libraries.refetch()} />
      ) : libraries.isLoading ? (
        <SkeletonList rows={4} />
      ) : libraryLinkError ? (
        <Card>
          <EmptyState
            icon={AlertTriangle}
            title="无法打开指定媒体库"
            description={libraryLinkError}
            action={
              <Button
                variant="primary"
                onClick={() => {
                  setLibParam("");
                  setLibraryLinkError(null);
                }}
              >
                清除媒体库链接
              </Button>
            }
          />
        </Card>
      ) : rows.length === 0 ? (
        <Card>
          <EmptyState
            icon={HardDrive}
            title="当前账号还没有媒体库"
            description="先在页面顶部切换到目标 Telegram 账号，再为这个账号绑定频道和服务器媒体目录。媒体库创建后不会跨账号复用。"
            action={
              <Button variant="primary" icon={Plus} onClick={() => setCreateOpen(true)}>
                新建媒体库
              </Button>
            }
          />
        </Card>
      ) : (
        <>
          {library ? (
            <LibrarySummary
              library={library}
              stats={stats.data}
              accountName={
                accounts.find((row) => row.id === library.account_id)?.display_name ??
                `#${library.account_id}`
              }
              watchEnabled={enabledWatchCount}
              watchTotal={watchRows.length}
            />
          ) : null}
          {tab === "upload" || tab === "access" || tab === "jobs" ? (
            <div className="mb-4">{statusCards}</div>
          ) : null}
          <Tabs items={tabs} value={tab} onChange={changeTab} className="mb-4" />
          {tab === "upload" ? (
            <UploadTab
              library={library}
              recentJobs={jobs.data?.items ?? []}
              onQueued={refreshLibrary}
              onOpenJobs={() => setTab("jobs")}
            />
          ) : tab === "content" ? (
            <>
              <ContentTab library={library} active={jobActive} onChanged={refreshLibrary} />
              <div className="mt-4">{statusCards}</div>
            </>
          ) : tab === "access" ? (
            <AccessTab
              library={library}
              accountName={
                accounts.find((row) => row.id === library?.account_id)?.display_name ??
                (library ? `#${library.account_id}` : "")
              }
              token={token}
              busy={busy}
              onGenerate={() => void createToken()}
              onDismiss={() => setToken(null)}
              onChanged={refreshLibrary}
              onDelete={() => {
                setDeleteChannel(true);
                setDeleteOpen(true);
              }}
              restoreOpen={restoreParam === "1"}
              onRestoreOpenChange={(open) => setRestoreParam(open ? "1" : "")}
              onOpenFile={(fileId) => setFileParam(String(fileId))}
            />
          ) : tab === "exceptions" ? (
            <ArchiveExceptionsWorkbench
              libraryId={activeLibraryId}
              onOpenFile={(fileId) => {
                setJobParam("");
                setFileParam(String(fileId));
                setTab("content");
              }}
              onOpenJob={(jobId) => {
                setFileParam("");
                setJobParam(String(jobId));
                setTab("jobs");
              }}
            />
          ) : (
            <JobsTab
              jobs={jobs.data?.items ?? []}
              sources={watchRows}
              loading={jobs.isLoading}
              onChanged={refreshLibrary}
              focusId={deepJobId}
              focusJob={deepJobWrongLibrary ? null : deepJob.data ?? null}
              focusLoading={deepJob.isLoading}
              focusError={
                invalidJobLink
                  ? "任务链接无效"
                  : deepJobWrongLibrary
                    ? "任务不属于当前账号或媒体库"
                    : deepJob.error
                      ? errorMessage(deepJob.error)
                      : null
              }
              total={jobTotal}
              pageSize={jobPageSize}
              offset={jobOffset}
              onPage={goJobPage}
              statusFilter={jobStatus}
              kindFilter={jobKind}
              onStatusChange={setJobStatus}
              onKindChange={setJobKind}
              onClearFilters={clearJobFilters}
              error={jobs.isError ? errorMessage(jobs.error) : null}
              onRetry={() => void jobs.refetch()}
            />
          )}
        </>
      )}

      <CreateLibraryDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        defaultAccountId={selectedId ?? accounts[0]?.id ?? 0}
        onCreated={(created) => {
          setLibraryId(created.id);
          setJobParam("");
          setFileParam("");
          setLibParam("");
          setCreateOpen(false);
          void refreshLibrary();
        }}
      />

      <Dialog
        open={deleteOpen}
        onClose={() => {
          if (!deleting) setDeleteOpen(false);
        }}
        title="删除媒体库"
        description={library ? `将删除「${library.name}」的索引、任务和分片记录。` : ""}
        footer={
          <>
            <Button variant="ghost" onClick={() => setDeleteOpen(false)} disabled={deleting}>取消</Button>
            <Button variant="danger" loading={deleting} onClick={() => void deleteLibrary()}>确认删除</Button>
          </>
        }
      >
        <div className="space-y-3 text-sm text-fg-muted">
          <p>本地宿主目录和源文件不会被删除。请确认是否同时删除 Telegram 频道。</p>
          <div className="rounded-control border border-danger/30 bg-danger/5 p-3">
            <Switch
              checked={deleteChannel}
              onChange={setDeleteChannel}
              label="同时删除 Telegram 频道"
              description="频道及其全部消息会被永久删除；需要账号拥有频道管理权限。"
            />
          </div>
          {deleteChannel ? (
            <p className="text-xs text-danger">该操作不可恢复。如果频道仍被转发规则或其他媒体库使用，会拒绝删除。</p>
          ) : (
            <p className="text-xs text-fg-subtle">频道会保留，之后可以在目标频道列表里重新使用。</p>
          )}
        </div>
      </Dialog>
    </div>
  );
}

function UploadTab({
  library,
  recentJobs,
  onQueued,
  onOpenJobs,
}: {
  library: LibraryRow | null;
  recentJobs: LibraryJob[];
  onQueued: () => Promise<void>;
  onOpenJobs: () => void;
}) {
  const roots = useQuery({
    queryKey: ["library-roots"],
    queryFn: ({ signal }) => api<{ roots: LibraryRoot[] }>("/api/library/roots", { signal }),
  });
  const [rootId, setRootId] = useState("");
  const [path, setPath] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [manualOpen, setManualOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  const rootRows = useMemo(() => roots.data?.roots ?? [], [roots.data]);
  useEffect(() => {
    if (!rootId && rootRows.length > 0) setRootId(rootRows[0].id);
  }, [rootId, rootRows]);

  const browse = useQuery({
    queryKey: ["library-browse", rootId, path],
    queryFn: ({ signal }) =>
      api<LibraryBrowse>("/api/library/browse", { query: { root_id: rootId, path, limit: 500 }, signal }),
    enabled: Boolean(rootId) && manualOpen,
  });

  const currentRoot = rootRows.find((row) => row.id === rootId);
  const mediaFiles = (browse.data?.entries ?? []).filter((entry) => !entry.is_dir);
  const uploadJobs = recentJobs.filter((job) => job.kind === "upload");
  const currentJob = uploadJobs[0] ?? null;

  function toggle(next: string) {
    setSelected((old) => {
      const copy = new Set(old);
      if (copy.has(next)) copy.delete(next);
      else copy.add(next);
      return copy;
    });
  }

  async function queue(paths: string[]) {
    if (!library) return;
    setBusy(true);
    try {
      await api<LibraryJob>("/api/library/jobs", {
        json: { library_id: library.id, kind: "upload", root_id: rootId, paths },
      });
      toast.success("已加入上传队列", {
        description: paths.length ? `${paths.length} 个文件` : "整个根目录",
      });
      setSelected(new Set());
      setManualOpen(false);
      await onQueued();
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  if (!library) return null;

  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-[minmax(0,1fr)_22rem]">
      <Card className="min-w-0">
        <CardHeader
          title="上传详情"
          description="自动上传源与手动任务的进度、文件计数和最近执行记录。"
          icon={ListChecks}
          actions={
            <Button size="sm" variant="ghost" icon={RefreshCw} onClick={() => void onQueued()}>
              刷新
            </Button>
          }
        />
        <CardBody className="space-y-4">
          {currentJob ? (
            <>
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge tone={toneFor(currentJob.status)} dot>
                      {labelFor(currentJob.status)}
                    </Badge>
                    <span className="text-sm font-medium text-fg">{JOB_LABEL[currentJob.kind] ?? currentJob.kind}</span>
                    <span className="text-xs text-fg-subtle">#{currentJob.id}</span>
                  </div>
                  <p className="mt-1 truncate text-xs text-fg-muted">{currentJob.root || "—"}</p>
                </div>
                <span className="text-xs text-fg-subtle">
                  {currentJob.started_at ? fmtAgo(currentJob.started_at) : "尚未开始"}
                </span>
              </div>

              <div className="space-y-1.5">
                <div className="flex items-center justify-between text-xs text-fg-muted">
                  <span>总进度</span>
                  <span className="font-medium text-fg">{progressOf(currentJob).toFixed(0)}%</span>
                </div>
                <ProgressBar value={progressOf(currentJob)} tone={currentJob.status === "failed" ? "danger" : "primary"} />
              </div>

              <div className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-4">
                <div className="rounded-control border border-line p-2.5">
                  <p className="text-fg-subtle">文件</p>
                  <p className="mt-1 font-semibold text-fg">
                    {fmtNumber(currentJob.done)} / {fmtNumber(currentJob.total)}
                  </p>
                </div>
                <div className="rounded-control border border-line p-2.5">
                  <p className="text-fg-subtle">数据量</p>
                  <p className="mt-1 font-semibold text-fg">
                    {fmtBytes(currentJob.bytes_done)} / {fmtBytes(currentJob.bytes_total)}
                  </p>
                </div>
                <div className="rounded-control border border-line p-2.5">
                  <p className="text-fg-subtle">失败</p>
                  <p className={cn("mt-1 font-semibold", currentJob.failed ? "text-danger" : "text-fg")}>
                    {fmtNumber(currentJob.failed)}
                  </p>
                </div>
                <div className="rounded-control border border-line p-2.5">
                  <p className="text-fg-subtle">跳过</p>
                  <p className="mt-1 font-semibold text-fg">{fmtNumber(currentJob.skipped)}</p>
                </div>
              </div>

              {currentJob.error ? (
                <p className="rounded-control border border-danger/30 bg-danger/5 p-2.5 text-xs leading-relaxed text-danger">
                  {currentJob.error}
                </p>
              ) : null}

              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line pt-3">
                <p className="text-xs text-fg-subtle">历史任务、失败原因与 manifest 状态都在任务页。</p>
                <Button size="sm" variant="secondary" onClick={onOpenJobs}>
                  查看全部任务
                </Button>
              </div>
            </>
          ) : (
            <EmptyState
              compact
              icon={Upload}
              title="还没有上传任务"
              description="启用右侧的自动上传源后，任务和文件进度会显示在这里。"
            />
          )}
        </CardBody>
      </Card>

      <div className="min-w-0 space-y-4">
        <Card>
          <CardHeader title="上传选项" icon={Upload} />
          <CardBody className="space-y-3 text-xs text-fg-muted">
            <div className="flex justify-between gap-3">
              <span>目标频道</span>
              <span className="truncate text-fg">{library.channel_title}</span>
            </div>
            <div className="flex justify-between gap-3">
              <span>分片大小</span>
              <span className="text-fg">{library.part_bytes ? fmtBytes(library.part_bytes) : "自动（按账号上限）"}</span>
            </div>
            <div className="flex justify-between gap-3">
              <span>上传后校验</span>
              <span className="text-fg">{library.verify_mode === "full" ? "全量 SHA-256" : library.verify_mode === "sample" ? "首/中/尾抽样" : "仅大小"}</span>
            </div>
            <div className="flex flex-col gap-2 pt-1">
              <Button
                variant="primary"
                icon={FolderOpen}
                disabled={rootRows.length === 0}
                onClick={() => setManualOpen(true)}
              >
                手动选择文件
              </Button>
              <Button
                variant="secondary"
                icon={Folder}
                loading={busy}
                disabled={!rootId}
                onClick={() => void queue([])}
              >
                上传整个根目录
              </Button>
            </div>
            {rootRows.length === 0 ? (
              <p className="text-[11px] leading-relaxed text-fg-subtle">
                未配置导入根目录；自动上传源仍可正常工作。
              </p>
            ) : null}
            <p className="text-[11px] leading-relaxed text-fg-subtle">
              上传在后台任务里执行，关掉页面不会中断。分片按顺序发送到目标频道；每个分片带 <code>#tgcopy</code> 标记，重启后可以认领。
            </p>
          </CardBody>
        </Card>

        <WatchSourcesCard library={library} onChanged={onQueued} />
      </div>

      <Dialog
        open={manualOpen}
        onClose={() => setManualOpen(false)}
        title="手动上传"
        description="从服务器挂载目录选择文件；上传后由后台任务执行。"
        size="xl"
        footer={
          <>
            <Button variant="ghost" onClick={() => setManualOpen(false)} disabled={busy}>
              取消
            </Button>
            <Button
              variant="primary"
              icon={Upload}
              loading={busy}
              disabled={selected.size === 0}
              onClick={() => void queue([...selected])}
            >
              上传所选（{selected.size}）
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          {roots.error ? (
            <ErrorState message={errorMessage(roots.error)} onRetry={() => void roots.refetch()} />
          ) : rootRows.length === 0 ? (
            <EmptyState
              compact
              icon={Server}
              title="没有可用的导入根目录"
              description="在服务器 .env 里设置 LIBRARY_IMPORT_ROOTS，并把目录以只读方式挂进容器。"
            />
          ) : (
            <>
              <div className="flex flex-wrap items-center gap-2">
                <Select
                  aria-label="媒体根目录"
                  className="w-auto min-w-[12rem]"
                  value={rootId}
                  onChange={(event) => {
                    setRootId(event.target.value);
                    setPath("");
                    setSelected(new Set());
                  }}
                >
                  {rootRows.map((root) => (
                    <option key={root.id} value={root.id}>
                      {root.name} {root.exists ? "" : "（不存在）"}
                    </option>
                  ))}
                </Select>
                {currentRoot ? <span className="truncate text-xs text-fg-subtle">{currentRoot.path}</span> : null}
              </div>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <Breadcrumb path={path} onNavigate={setPath} />
                <div className="flex items-center gap-2">
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() =>
                      setSelected((old) => {
                        const copy = new Set(old);
                        mediaFiles.forEach((entry) => copy.add(entry.path));
                        return copy;
                      })
                    }
                    disabled={mediaFiles.length === 0}
                  >
                    全选本页
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => setSelected(new Set())} disabled={selected.size === 0}>
                    清空
                  </Button>
                </div>
              </div>
              {browse.isLoading ? (
                <SkeletonList rows={6} />
              ) : browse.error ? (
                <ErrorState message={errorMessage(browse.error)} onRetry={() => void browse.refetch()} />
              ) : browse.data ? (
                <div className="overflow-hidden rounded-control border border-line">
                  <BrowseList data={browse.data} selected={selected} onToggle={toggle} onOpen={setPath} />
                </div>
              ) : null}
              <p className="text-xs text-fg-subtle">已选 {selected.size} 个文件</p>
            </>
          )}
        </div>
      </Dialog>
    </div>
  );
}

const VERIFY_MODE_LABEL: Record<string, string> = {
  size: "大小一致（未读取内容）",
  sample: "抽样一致（文件级首/中/尾）",
  full: "完整哈希一致（全分片）",
  "": "未知（旧记录未保存方式）",
};

const CONTENT_STATE_LABEL: Record<string, string> = {
  size_match: "大小一致（未读取内容）",
  sample_match: "抽样一致（未覆盖全部内容）",
  full_match: "完整哈希一致",
  partial: "仅部分确认",
  unknown: "无法确认（无历史校验或方式未知）",
};

const CHECK_RESULT_LABEL: Record<string, string> = {
  queued: "排队中",
  running: "检查中",
  ok: "成功",
  failed: "失败",
};

const IDENTITY_STATE_LABEL: Record<string, string> = {
  confirmed: "远端身份已确认（逐分片记录频道/消息/文档）",
  legacy_unknown: "旧记录未保存完整远端身份（不视为已确认）",
  mismatch: "最近检查发现远端身份不一致",
};

const HASH_SOURCE_LABEL: Record<string, string> = {
  remote_metadata: "仅远端元数据（未读取内容）",
  local_source_vs_remote: "本地源与远端内容",
  trusted_hash_vs_remote: "可信完整哈希与远端内容",
};

const HASH_PROVENANCE_LABEL: Record<string, string> = {
  original_local_bound: "上传时绑定本地原始内容",
  trusted_authenticated_backup: "可信认证备份",
  import_claim_unverified: "导入声明（未经独立验证）",
  manifest_claim_unverified: "Manifest 声明（未经独立验证）",
  remote_observation: "远端观测",
  legacy_unknown: "历史记录，来源未知",
  absent: "未记录哈希",
};

const VERSION_STATE_LABEL: Record<string, string> = {
  current: "当前可读版本",
  staging: "正在上传/校验的候选版本",
  verified: "候选版本已校验，等待 Manifest 发布",
  failed: "候选版本失败（旧版仍可读）",
  superseded: "历史版本",
};

const REMOTE_STATE_LABEL: Record<string, string> = {
  verified: "最近一次检查已确认远端元数据可读",
  partial: "最近一次检查仅部分确认",
  checking: "检查任务进行中",
  checked_failed: "最近一次检查失败（历史成功记录见下）",
  unchecked: "尚未检查（已归档不等于当前远端可读）",
};

const MANIFEST_STATE_LABEL: Record<string, string> = {
  sent: "已发送",
  legacy_recorded: "仅旧记录，发送时间未知",
  pending: "待发送",
  sending: "发送中（结果待确认）",
  unknown: "发送结果未知",
  failed: "发送失败",
  partial: "部分记录",
  none: "尚未发送",
};

const SOURCE_CLEANUP_LABEL: Record<string, string> = {
  deleted: "已清理源文件",
  failed: "源清理失败",
  retained: "源文件保留",
  eligible: "满足清理门槛，等待清理",
  deleting: "清理回执已写入，等待完成",
  not_recorded: "已记录源，尚未清理",
  not_applicable: "非源文件上传",
  external_missing: "外部缺失（不是本应用确认删除）",
  quarantine_conflict: "清理冲突（保留，等待人工处理）",
  historical_deleted_marker: "历史删除标记（无当前清理回执，不追认）",
};

function ContentTab({
  library,
  active,
  onChanged,
}: {
  library: LibraryRow | null;
  active: boolean;
  onChanged: () => Promise<void>;
}) {
  const [queryParam, setQueryParam] = useUrlState("cq");
  const [status, setStatus] = useUrlState("cstatus");
  const [kind, setKind] = useUrlState("ckind");
  const [sortParam, setSortParam] = useUrlState("csort");
  const [fileParam, setFileParam] = useUrlState("file");
  const clearFilters = useClearUrlState(["cq", "cstatus", "ckind", "csort"]);
  const [queryInput, setQueryInput] = useState(queryParam);
  const [offset, setOffset] = useState(0);
  const [busy, setBusy] = useState<number | null>(null);
  const [verifyMode, setVerifyMode] = useState<"size" | "sample" | "full">("size");
  const [filtersOpen, setFiltersOpen] = useState(false);
  const scrollRef = useRef(0);
  const limit = 25;
  const sort = sortParam || "name";
  const fileId = parseJobId(fileParam);
  const hasFilters = Boolean(queryParam || status || kind || sortParam);

  useEffect(() => {
    setQueryInput(queryParam);
  }, [queryParam]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      const next = queryInput.trim();
      if (next !== queryParam) setQueryParam(next);
    }, 300);
    return () => window.clearTimeout(timer);
  }, [queryInput, queryParam, setQueryParam]);

  useEffect(() => {
    setOffset(0);
  }, [library?.id, queryParam, status, kind, sort]);

  const entries = useQuery({
    queryKey: ["library-entries", library?.id, queryParam, status, kind, sort, offset],
    queryFn: ({ signal }) =>
      api<{ total: number; items: LibraryFileRow[] }>("/api/library/entries", {
        query: {
          library_id: library?.id ?? 0,
          q: queryParam || undefined,
          status_filter: status || undefined,
          media_kind: kind || undefined,
          sort,
          limit,
          offset,
        },
        signal,
      }),
    enabled: Boolean(library),
    refetchInterval: active ? 15000 : false,
  });

  useEffect(() => {
    if (!entries.data) return;
    const next = clampJobOffset(offset, entries.data.total, limit);
    if (next !== offset) setOffset(next);
  }, [entries.data, offset]);

  const detail = useQuery({
    queryKey: ["library-entry", library?.id, fileId],
    queryFn: ({ signal }) =>
      api<LibraryFileRow>(`/api/library/entries/${fileId}`, {
        query: { library_id: library?.id ?? 0 },
        signal,
      }),
    enabled: Boolean(library && fileId),
    retry: false,
  });
  const selected =
    detail.data ?? entries.data?.items.find((row) => row.id === fileId) ?? null;
  const total = entries.data?.total ?? 0;
  const page = Math.floor(offset / limit) + 1;
  const pages = Math.max(1, Math.ceil(total / limit));

  useEffect(() => {
    const storage = selected?.storage;
    if (storage && !storage.available_verify_modes.includes(verifyMode)) {
      setVerifyMode("size");
    }
  }, [selected?.id, selected?.storage, verifyMode]);

  async function verify(row: LibraryFileRow, mode: "size" | "sample" | "full" = "size") {
    setBusy(row.id);
    try {
      await api<LibraryJob>(`/api/library/entries/${row.id}/verify`, {
        method: "POST",
        query: { library_id: library?.id ?? row.library_id, verify_mode: mode },
      });
      toast.success("已加入校验队列", {
        description: `${row.rel_path} · ${
          mode === "size" ? "仅检查远端元数据" : mode === "sample" ? "抽样内容校验" : "完整哈希校验"
        }`,
      });
      await onChanged();
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(null);
    }
  }

  async function remove(row: LibraryFileRow) {
    if (!window.confirm(`从索引中删除「${row.rel_path}」？Telegram 上的分片不会删除。`)) return;
    setBusy(row.id);
    try {
      await api(`/api/library/entries/${row.id}`, { method: "DELETE" });
      toast.success("索引已删除");
      await onChanged();
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(null);
    }
  }

  function openFile(row: LibraryFileRow) {
    scrollRef.current = window.scrollY;
    setFileParam(String(row.id));
  }

  function closeFile() {
    setFileParam("");
    const top = scrollRef.current;
    window.requestAnimationFrame(() => window.scrollTo({ top }));
  }

  function clearAllFilters() {
    clearFilters();
    setOffset(0);
  }

  if (!library) return null;

  const items = entries.data?.items ?? [];
  const activeFilterCount = [status, kind, sortParam].filter(Boolean).length;

  return (
    <>
      <Card>
        <CardHeader
          title="已索引内容"
          description="只有完成校验的文件才会出现在 WebDAV 目录里。删除索引不会删除 Telegram 上的消息。"
          icon={Database}
        />
        <CardBody className="p-0">
          <div className="border-b border-line p-3">
            <div className="flex items-center gap-2">
              <Input
                className="h-11 flex-1 sm:h-9 sm:max-w-64"
                placeholder="搜索路径、文件名或扩展名"
                aria-label="搜索文件"
                maxLength={128}
                value={queryInput}
                onChange={(event) => setQueryInput(event.target.value)}
              />
              <Button
                size="sm"
                variant="secondary"
                className="h-11 shrink-0 sm:hidden"
                aria-expanded={filtersOpen}
                aria-controls="content-advanced-filters"
                onClick={() => setFiltersOpen((value) => !value)}
              >
                <SlidersHorizontal className="h-4 w-4" />
                筛选{activeFilterCount ? ` ${activeFilterCount}` : ""}
              </Button>
            </div>
            <div
              id="content-advanced-filters"
              className={cn(
                "mt-2 flex-col gap-2",
                filtersOpen ? "flex" : "hidden",
                "sm:flex sm:flex-row sm:flex-wrap sm:items-center",
              )}
            >
              <Select
                className="h-11 w-full sm:h-9 sm:w-32"
                aria-label="按媒体类型筛选"
                value={kind}
                onChange={(event) => setKind(event.target.value)}
              >
                <option value="">全部类型</option>
                <option value="video">视频</option>
                <option value="audio">音频</option>
                <option value="image">图片</option>
                <option value="subtitle">字幕</option>
                <option value="other">其他</option>
              </Select>
              <Select
                className="h-11 w-full sm:h-9 sm:w-32"
                aria-label="按状态筛选"
                value={status}
                onChange={(event) => setStatus(event.target.value)}
              >
                <option value="">全部状态</option>
                <option value="done">已完成</option>
                <option value="failed">失败</option>
                <option value="uploading">上传中</option>
                <option value="verifying">复核中</option>
                <option value="pending">待处理</option>
              </Select>
              <Select
                className="h-11 w-full sm:h-9 sm:w-36"
                aria-label="排序方式"
                value={sort}
                onChange={(event) => setSortParam(event.target.value === "name" ? "" : event.target.value)}
              >
                <option value="name">按名称</option>
                <option value="recent">最近上传</option>
                <option value="size">按大小</option>
              </Select>
            </div>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              {status ? <Badge tone="info">状态：{labelFor(status)}</Badge> : null}
              {kind ? <Badge tone="info">类型：{MEDIA_KIND_LABEL[kind] ?? kind}</Badge> : null}
              {sortParam ? (
                <Badge tone="info">
                  排序：{sortParam === "recent" ? "最近上传" : sortParam === "size" ? "大小" : "名称"}
                </Badge>
              ) : null}
              <Button
                size="sm"
                variant="ghost"
                className="h-11 sm:h-9"
                disabled={!hasFilters}
                onClick={clearAllFilters}
              >
                <X className="h-4 w-4" />
                清空筛选
              </Button>
              <span className="text-xs text-fg-muted sm:ml-auto" aria-live="polite">
                {hasFilters ? `匹配 ${fmtNumber(total)} 条` : `共 ${fmtNumber(total)} 条`}
              </span>
            </div>
          </div>
          {pages > 1 && !entries.isLoading ? (
            <div className="flex items-center justify-between gap-2 border-b border-line px-4 py-2 text-xs text-fg-muted">
              <span>第 {page} / {pages} 页</span>
              <div className="flex gap-1">
                <Button
                  size="icon-sm"
                  className="h-11 w-11"
                  variant="ghost"
                  aria-label="顶部上一页"
                  title="上一页"
                  disabled={offset === 0}
                  onClick={() => setOffset(Math.max(0, offset - limit))}
                >
                  <ChevronLeft className="h-4 w-4" />
                </Button>
                <Button
                  size="icon-sm"
                  className="h-11 w-11"
                  variant="ghost"
                  aria-label="顶部下一页"
                  title="下一页"
                  disabled={offset + limit >= total}
                  onClick={() => setOffset(offset + limit)}
                >
                  <ChevronRight className="h-4 w-4" />
                </Button>
              </div>
            </div>
          ) : null}
          {entries.error ? (
            <div className="p-4">
              <ErrorState message={errorMessage(entries.error)} onRetry={() => void entries.refetch()} />
            </div>
          ) : entries.isLoading ? (
            <div className="p-4">
              <SkeletonList rows={5} />
            </div>
          ) : (
            <>
              {items.length === 0 ? (
                <div className="px-4 py-10 text-center text-sm text-fg-muted">
                  {hasFilters ? (
                    <span>
                      没有匹配的文件。
                      <button className="ml-1 text-primary underline" onClick={clearAllFilters}>
                        清空筛选
                      </button>
                    </span>
                  ) : (
                    "还没有索引。到「上传」页选择一个目录开始。"
                  )}
                </div>
              ) : (
                <>
                  <div className="divide-y divide-line md:hidden">
                    {items.map((row) => (
                      <div key={row.id} className="p-3">
                        <div className="flex items-start gap-2">
                          <button
                            className="min-w-0 flex-1 text-left"
                            onClick={() => openFile(row)}
                            aria-label={`查看 ${row.name || row.rel_path} 详情`}
                          >
                            <span className="block break-words text-sm font-medium text-fg">
                              {row.name || row.rel_path}
                            </span>
                            {row.rel_path !== row.name ? (
                              <span className="mt-0.5 block break-all text-xs text-fg-muted">
                                {row.rel_path}
                              </span>
                            ) : null}
                          </button>
                          <Button
                            size="icon-sm"
                            className="h-11 w-11 shrink-0"
                            variant="ghost"
                            title="文件详情"
                            onClick={() => openFile(row)}
                          >
                            <ChevronRight className="h-4 w-4" />
                          </Button>
                        </div>
                        <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-fg-muted">
                          <Badge tone={toneFor(row.status)} dot>
                            {labelFor(row.status)}
                          </Badge>
                          <span>{MEDIA_KIND_LABEL[row.media_kind] ?? row.media_kind}{row.ext ? ` · ${row.ext}` : ""}</span>
                          <span>·</span>
                          <span>{fmtBytes(row.size)}</span>
                          <span>·</span>
                          <span>{row.part_count} 分片</span>
                        </div>
                        {row.error_category ? (
                          <p className="mt-1 text-xs text-danger">
                            {ERROR_CATEGORY_LABEL[row.error_category] ?? "处理异常"}
                          </p>
                        ) : null}
                        <div className="mt-2 flex flex-wrap gap-2">
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-11"
                            loading={busy === row.id}
                            onClick={() => void verify(row, "size")}
                          >
                            <RefreshCw className="h-4 w-4" />
                            检查远端
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-11"
                            loading={busy === row.id}
                            onClick={() => void remove(row)}
                          >
                            <Trash2 className="h-4 w-4" />
                            删除索引
                          </Button>
                        </div>
                      </div>
                    ))}
                  </div>
                  <div className="hidden md:block">
                    <Table scrollable>
                      <thead>
                        <tr>
                          <Th>路径</Th>
                          <Th>类型</Th>
                          <Th>大小</Th>
                          <Th>状态</Th>
                          <Th>分片</Th>
                          <Th>上传时间</Th>
                          <Th className="text-right">操作</Th>
                        </tr>
                      </thead>
                      <tbody>
                        {items.map((row) => (
                          <Tr key={row.id}>
                            <Td className="max-w-[22rem]">
                              <button
                                className="block max-w-full truncate text-left text-sm hover:text-primary"
                                title={row.rel_path}
                                onClick={() => openFile(row)}
                              >
                                {row.rel_path}
                              </button>
                              {row.error_category ? (
                                <p className="mt-0.5 truncate text-[11px] text-danger">
                                  {ERROR_CATEGORY_LABEL[row.error_category] ?? "处理异常"}
                                </p>
                              ) : null}
                            </Td>
                            <Td className="whitespace-nowrap text-xs text-fg-muted">
                              {MEDIA_KIND_LABEL[row.media_kind] ?? row.media_kind}
                              {row.ext ? <span className="ml-1 text-fg-subtle">{row.ext}</span> : null}
                            </Td>
                            <Td className="whitespace-nowrap text-xs text-fg-muted">{fmtBytes(row.size)}</Td>
                            <Td>
                              <Badge tone={toneFor(row.status)} dot>
                                {labelFor(row.status)}
                              </Badge>
                            </Td>
                            <Td className="text-xs text-fg-muted">{row.part_count}</Td>
                            <Td className="whitespace-nowrap text-xs text-fg-muted">{row.uploaded_at ? fmtDate(row.uploaded_at) : "—"}</Td>
                            <Td>
                              <div className="flex justify-end gap-1">
                                <Button size="icon-sm" className="h-11 w-11 sm:h-8 sm:w-8" variant="ghost" title="文件详情" onClick={() => openFile(row)}>
                                  <ChevronRight className="h-4 w-4" />
                                </Button>
                                <Button size="icon-sm" className="h-11 w-11 sm:h-8 sm:w-8" variant="ghost" title="检查远端元数据" loading={busy === row.id} onClick={() => void verify(row, "size")}>
                                  <RefreshCw className="h-4 w-4" />
                                </Button>
                                <Button size="icon-sm" className="h-11 w-11 sm:h-8 sm:w-8" variant="ghost" title="删除索引" loading={busy === row.id} onClick={() => void remove(row)}>
                                  <Trash2 className="h-4 w-4" />
                                </Button>
                              </div>
                            </Td>
                          </Tr>
                        ))}
                      </tbody>
                    </Table>
                  </div>
                </>
              )}
              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line px-4 py-3 text-xs text-fg-muted">
                <span>
                  第 {page} / {pages} 页，共 {fmtNumber(total)} 条
                </span>
                <div className="flex gap-2">
                  <Button size="sm" className="h-11 sm:h-9" variant="secondary" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - limit))}>
                    上一页
                  </Button>
                  <Button
                    size="sm"
                    className="h-11 sm:h-9"
                    variant="secondary"
                    disabled={offset + limit >= total}
                    onClick={() => setOffset(offset + limit)}
                  >
                    下一页
                  </Button>
                </div>
              </div>
            </>
          )}
        </CardBody>
      </Card>
      <Dialog
        open={Boolean(fileParam)}
        onClose={closeFile}
        title="文件详情"
        description="只读详情，不改变文件或索引。"
        size="md"
      >
        {!fileId ? (
          <p className="text-sm text-fg-muted">文件链接无效，请从列表重新选择。</p>
        ) : !selected && detail.isLoading ? (
          <SkeletonList rows={4} />
        ) : detail.error && !selected ? (
          <ErrorState message={errorMessage(detail.error)} onRetry={() => void detail.refetch()} />
        ) : selected ? (
          <>
          <section aria-label="文件摘要">
            <h4 className="mb-2 text-xs font-semibold text-fg">摘要</h4>
            <dl className="grid grid-cols-[auto,minmax(0,1fr)] gap-x-3 gap-y-2 text-xs">
              <dt className="text-fg-muted">文件名</dt>
              <dd className="break-words text-fg">{selected.name}</dd>
              <dt className="text-fg-muted">库内路径</dt>
              <dd className="break-all text-fg">{selected.rel_path}</dd>
              <dt className="text-fg-muted">类型</dt>
              <dd className="text-fg">
                {MEDIA_KIND_LABEL[selected.media_kind] ?? selected.media_kind}
                {selected.ext ? ` · ${selected.ext}` : ""}
                {selected.mime ? ` · ${selected.mime}` : ""}
              </dd>
              <dt className="text-fg-muted">大小</dt>
              <dd className="text-fg">{fmtBytes(selected.size)}</dd>
              <dt className="text-fg-muted">上传状态</dt>
              <dd><Badge tone={toneFor(selected.status)} dot>{labelFor(selected.status)}</Badge></dd>
              <dt className="text-fg-muted">上传时间</dt>
              <dd className="text-fg">{selected.uploaded_at ? fmtDate(selected.uploaded_at) : "未知"}</dd>
              <dt className="text-fg-muted">索引分片</dt>
              <dd className="text-fg">
                {selected.storage
                  ? `${selected.storage.parts_stored}/${selected.storage.parts_expected} 已记录 · ${selected.storage.parts_verified} 已验证`
                  : selected.part_count}
              </dd>
              <dt className="text-fg-muted">索引覆盖</dt>
              <dd className="text-fg">
                {selected.storage
                  ? selected.storage.coverage === "complete"
                    ? "连续完整覆盖（仅代表索引，不代表远端当前可读）"
                    : selected.storage.coverage === "partial"
                      ? "部分覆盖（仍有分片未记录）"
                      : "尚无已记录分片"
                  : "未知"}
              </dd>
              <dt className="text-fg-muted">已记录远端消息</dt>
              <dd className="text-fg">
                {selected.storage ? `${selected.storage.message_count} 条` : "未知"}
              </dd>
              <dt className="text-fg-muted">远端身份</dt>
              <dd className="text-fg">
                {IDENTITY_STATE_LABEL[selected.storage?.identity_state || ""] ?? "未知"}
              </dd>
              <dt className="text-fg-muted">关联 Job</dt>
              <dd className="text-fg">
                {selected.job_id ? (
                  <Link className="text-primary underline" to={`/library?job=${selected.job_id}`} onClick={() => setFileParam("")}>
                    Job #{selected.job_id}
                  </Link>
                ) : (
                  "未知（索引未记录有效 Job）"
                )}
              </dd>
            </dl>
          </section>
          <section aria-label="远端元数据" className="mt-4 border-t border-line pt-3">
            <h4 className="mb-2 text-xs font-semibold text-fg">远端元数据</h4>
            {selected.storage?.current_version_uuid ? (
              <RemoteMetadataProbe
                libraryId={library?.id ?? selected.library_id}
                fileId={selected.id}
                versionUuid={selected.storage.current_version_uuid}
                targetRole="current"
                embedded
              />
            ) : (
              <p className="text-xs text-fg-muted">
                尚无不可变 current 版本 UUID，无法执行精确版本远端元数据检查；旧版检查入口不会被当作该精确版本探针。
              </p>
            )}
          </section>
          <section aria-label="远端检查" className="mt-4 border-t border-line pt-3">
            <h4 className="mb-2 text-xs font-semibold text-fg">检查</h4>
            <dl className="grid grid-cols-[auto,minmax(0,1fr)] gap-x-3 gap-y-2 text-xs">
              <dt className="text-fg-muted">本地源</dt>
              <dd className="text-fg">
                {selected.storage?.source_available
                  ? "可用（可抽样或全量校验）"
                  : selected.storage?.trusted_hash_available
                    ? "不可用（可凭可信完整哈希做远端全量校验）"
                    : "不可用（仅支持远端元数据检查）"}
              </dd>
              <dt className="text-fg-muted">内容依据</dt>
              <dd className="text-fg">
                {HASH_SOURCE_LABEL[selected.storage?.hash_source || ""] ?? "无内容证据"}
              </dd>
              <dt className="text-fg-muted">最近远端检查</dt>
              <dd className="text-fg">
                {selected.storage?.latest_check ? (
                  <>
                    {CHECK_RESULT_LABEL[selected.storage.latest_check.result] ?? "未知"}
                    {selected.storage.latest_check.mode ? ` · ${VERIFY_MODE_LABEL[selected.storage.latest_check.mode] ?? selected.storage.latest_check.mode}` : ""}
                    {selected.storage.latest_check.finished_at
                      ? ` · ${fmtDate(selected.storage.latest_check.finished_at)}`
                      : selected.storage.latest_check.created_at
                        ? ` · ${fmtDate(selected.storage.latest_check.created_at)}`
                        : ""}
                    {selected.storage.latest_check.stale ? " · 版本或布局已变化（结果已过期）" : ""}
                    {selected.storage.latest_check.job_id ? (
                      <>
                        {" · "}
                        <Link
                          className="text-primary underline"
                          to={`/library?job=${selected.storage.latest_check.job_id}`}
                          onClick={() => setFileParam("")}
                        >
                          Job #{selected.storage.latest_check.job_id}
                        </Link>
                      </>
                    ) : null}
                    {selected.storage.latest_check.error_message ? (
                      <span className="mt-1 block text-warn">{selected.storage.latest_check.error_message}</span>
                    ) : null}
                  </>
                ) : (
                  "尚无检查记录"
                )}
              </dd>
              <dt className="text-fg-muted">远端可用性</dt>
              <dd className="text-fg">
                {REMOTE_STATE_LABEL[selected.storage?.remote_state || "unchecked"] ?? "未知"}
              </dd>
              <dt className="text-fg-muted">内容校验</dt>
              <dd className="text-fg">
                {CONTENT_STATE_LABEL[selected.storage?.content_state || "unknown"] ?? "无法确认"}
              </dd>
            </dl>
            <div className="mt-3 flex flex-wrap items-end gap-2">
              <label className="min-w-0 flex-1 text-xs text-fg-muted">
                <span className="mb-1 block">检查方式</span>
                <Select
                  className="h-11 w-full sm:h-9"
                  value={verifyMode}
                  onChange={(event) => setVerifyMode(event.target.value as "size" | "sample" | "full")}
                >
                  <option value="size">仅远端元数据（默认，不读取内容）</option>
                  <option
                    value="sample"
                    disabled={!selected.storage?.available_verify_modes.includes("sample")}
                  >
                    抽样内容校验（首/中/尾，需要本地源）
                  </option>
                  <option
                    value="full"
                    disabled={!selected.storage?.available_verify_modes.includes("full")}
                  >
                    完整哈希校验（需读取 {fmtBytes(selected.size)}；需本地源或可信完整哈希）
                  </option>
                </Select>
              </label>
              <Button
                size="sm"
                className="h-11"
                loading={busy === selected.id}
                onClick={() => void verify(selected, verifyMode)}
              >
                <RefreshCw className="h-4 w-4" />
                检查远端
              </Button>
            </div>
            <p className="mt-2 text-xs text-fg-muted">
              显式检查才会访问 Telegram；不会自动扫描其他文件，也不会删除或重传。
              {verifyMode === "full"
                ? ` 完整哈希会读取全部远端内容（${fmtBytes(selected.size)}），耗时与流量取决于文件大小；任务可在任务页取消。`
                : verifyMode === "sample"
                  ? " 抽样只读取文件首/中/尾，不代表全部内容一致。"
                  : " 仅检查远端消息/文档大小，不读取内容。"}
            </p>
            <dl className="mt-3 grid grid-cols-[auto,minmax(0,1fr)] gap-x-3 gap-y-2 text-xs">
              <dt className="text-fg-muted">检查任务</dt>
              <dd className="text-fg">
                {selected.storage?.verify_job_id ? (
                  <Link
                    className="text-primary underline"
                    to={`/library?job=${selected.storage.verify_job_id}`}
                    onClick={() => setFileParam("")}
                  >
                    Job #{selected.storage.verify_job_id}
                  </Link>
                ) : "尚无独立检查任务"}
                {selected.storage?.verify_job_status
                  ? ` · ${STATUS_LABEL[selected.storage.verify_job_status] ?? selected.storage.verify_job_status}`
                  : ""}
                {selected.storage?.verify_job_done != null
                  ? ` · 完成 ${selected.storage.verify_job_done}`
                  : ""}
                {selected.storage?.verify_job_failed != null
                  ? ` · 失败 ${selected.storage.verify_job_failed}`
                  : ""}
                {selected.storage?.verify_job_next_run_at
                  ? ` · 下次重试 ${fmtDate(selected.storage.verify_job_next_run_at)}`
                  : ""}
              </dd>
            </dl>
          </section>
          <section aria-label="版本与源保留" className="mt-4 border-t border-line pt-3">
            <h4 className="mb-2 text-xs font-semibold text-fg">版本与源保留</h4>
            <dl className="grid grid-cols-[auto,minmax(0,1fr)] gap-x-3 gap-y-2 text-xs">
              <dt className="text-fg-muted">当前可读版本</dt>
              <dd className="break-all text-fg">
                {selected.storage?.current_version_uuid
                  ? selected.storage.current_version_uuid.slice(0, 12)
                  : "尚未记录不可变版本"}
              </dd>
              <dt className="text-fg-muted">候选版本</dt>
              <dd className="text-fg">
                {selected.storage?.versions?.some((item) => item.state === "staging")
                  ? "正在上传/校验；旧版本保持可读"
                  : selected.storage?.versions?.some((item) => item.state === "failed")
                    ? "最近候选版本失败；旧版本保持可读"
                    : "无"}
              </dd>
              <dt className="text-fg-muted">版本历史</dt>
              <dd className="text-fg">
                {selected.storage?.versions?.length
                  ? selected.storage.versions.map((item) => (
                      <span key={item.version_uuid} className="mr-2 inline-block">
                        {VERSION_STATE_LABEL[item.state] ?? item.state}
                        {` · ${fmtBytes(item.size)}`}
                        {` · ${HASH_PROVENANCE_LABEL[item.hash_provenance] ?? item.hash_provenance}`}
                      </span>
                    ))
                  : "无版本记录"}
              </dd>
              <dt className="text-fg-muted">可信原始内容依据</dt>
              <dd className="text-fg">
                {HASH_PROVENANCE_LABEL[selected.storage?.hash_provenance || "legacy_unknown"] ?? "历史记录，来源未知"}
              </dd>
              <dt className="text-fg-muted">源文件</dt>
              <dd className="text-fg">
                {SOURCE_CLEANUP_LABEL[selected.storage?.cleanup?.state || selected.storage?.source_cleanup_state || ""] ?? "未知"}
                {selected.storage?.cleanup?.reason ? ` · ${selected.storage.cleanup.reason}` : ""}
                {selected.storage?.cleanup?.checked_at ? ` · ${fmtDate(selected.storage.cleanup.checked_at)}` : ""}
              </dd>
              <dt className="text-fg-muted">清理回执</dt>
              <dd className="text-fg">
                {selected.storage?.cleanup?.receipt
                  ? "已记录（绑定版本、检查与清单）"
                  : "无（源文件不会仅因上传完成而删除）"}
              </dd>
            </dl>
            {selected.storage?.latest_check?.result === "failed" &&
              (selected.storage?.cleanup?.state || selected.storage?.source_cleanup_state) === "retained" && (
                <p className="mt-2 text-xs text-warning" role="status">
                  远端数据已发送，源文件保留，待重新校验。
                </p>
              )}
            {selected.storage?.hash_provenance &&
              !["original_local_bound", "trusted_authenticated_backup"].includes(
                selected.storage.hash_provenance,
              ) && (
                <p className="mt-2 text-xs text-warning" role="status">
                  当前内容依据不是可信原始来源；历史记录不会因此获得清理授权。
                </p>
              )}
            <p className="mt-2 text-[11px] text-fg-muted">
              校验模式决定证据强度：sample 只覆盖部分字节，不等于全量校验；旧版本成功不会覆盖当前版本的失败反证。
              源文件清理需要绑定版本、布局、可信内容校验、Manifest 发送回执和上传时捕获的清理策略。
            </p>
          </section>
          <section aria-label="历史证据" className="mt-4 border-t border-line pt-3">
            <h4 className="mb-2 text-xs font-semibold text-fg">历史证据</h4>
            <dl className="grid grid-cols-[auto,minmax(0,1fr)] gap-x-3 gap-y-2 text-xs">
              <dt className="text-fg-muted">最近成功（元数据）</dt>
              <dd className="text-fg">
                {selected.storage?.latest_metadata_success ? (
                  <>
                    {fmtDate(selected.storage.latest_metadata_success.finished_at || selected.storage.latest_metadata_success.created_at)}
                    {" · "}
                    {VERIFY_MODE_LABEL[selected.storage.latest_metadata_success.mode] ?? selected.storage.latest_metadata_success.mode}
                    {selected.storage.latest_metadata_success.stale ? " · 版本或布局已变化" : ""}
                  </>
                ) : "暂无"}
              </dd>
              <dt className="text-fg-muted">最近成功（内容）</dt>
              <dd className="text-fg">
                {selected.storage?.latest_content_success ? (
                  <>
                    {fmtDate(selected.storage.latest_content_success.finished_at || selected.storage.latest_content_success.created_at)}
                    {" · "}
                    {VERIFY_MODE_LABEL[selected.storage.latest_content_success.mode] ?? selected.storage.latest_content_success.mode}
                    {selected.storage.latest_content_success.stale ? " · 版本或布局已变化" : ""}
                  </>
                ) : "暂无"}
              </dd>
              <dt className="text-fg-muted">当前版本内容证据</dt>
              <dd className="text-fg">
                {selected.storage?.current_content_success
                  ? `${VERIFY_MODE_LABEL[selected.storage.current_content_success.mode] ?? selected.storage.current_content_success.mode}（${fmtDate(selected.storage.current_content_success.finished_at || selected.storage.current_content_success.created_at)}）`
                  : "无（旧记录或版本已变化，不回填为完整校验）"}
              </dd>
              {selected.storage?.latest_check?.result === "failed" && selected.storage.latest_success ? (
                <>
                  <dt className="text-fg-muted">本次与历史</dt>
                  <dd className="text-fg">
                    本次失败；曾于 {fmtDate(selected.storage.latest_success.finished_at || selected.storage.latest_success.created_at)} 成功
                    {selected.storage.latest_success.stale ? "（该成功属于旧版本/旧布局）" : ""}
                  </dd>
                </>
              ) : null}
              <dt className="text-fg-muted">Manifest</dt>
              <dd className="text-fg">
                {MANIFEST_STATE_LABEL[selected.storage?.manifest_state || ""] ?? "未知"}
                {selected.storage?.manifest?.generation ? ` · 第 ${selected.storage.manifest.generation} 版` : ""}
                {selected.storage?.manifest?.uuid ? ` · ${selected.storage.manifest.uuid.slice(0, 12)}` : ""}
                {selected.storage?.manifest?.size ? ` · ${fmtBytes(selected.storage.manifest.size)}` : ""}
                {selected.storage?.manifest?.created_at ? ` · ${fmtDate(selected.storage.manifest.created_at)}` : ""}
              </dd>
              <dt className="text-fg-muted">源清理</dt>
              <dd className="text-fg">
                {SOURCE_CLEANUP_LABEL[selected.storage?.source_cleanup_state || ""] ?? "未知"}
                {selected.storage?.source_deleted_at ? ` · ${fmtDate(selected.storage.source_deleted_at)}` : ""}
              </dd>
              {selected.storage && selected.storage.superseded_parts_count > 0 ? (
                <>
                  <dt className="text-fg-muted">历史版本证据</dt>
                  <dd className="text-fg">保留 {selected.storage.superseded_parts_count} 条旧分片记录（不自动删除）</dd>
                </>
              ) : null}
              <dt className="text-fg-muted">校验摘要</dt>
              <dd className="text-fg">{selected.checksum_available ? "已记录（不展示完整值）" : "未记录"}</dd>
              {selected.error_category ? (
                <>
                  <dt className="text-fg-muted">异常类别</dt>
                  <dd className="text-fg">{ERROR_CATEGORY_LABEL[selected.error_category] ?? "处理异常"}</dd>
                </>
              ) : null}
            </dl>
          </section>
          </>
        ) : (
          <p className="text-sm text-fg-muted">未找到该文件，可能已被删除或不属于当前媒体库。</p>
        )}
      </Dialog>
    </>
  );
}

type WatchForm = {
  root_id: string;
  subpath: string;
  label: string;
  target_prefix: string;
  include_mode: "video" | "media" | "all";
  recursive: boolean;
  delete_after_upload: boolean;
  completion_mode: "settle" | "marker" | "atomic";
  settle_seconds: string;
  enabled: boolean;
};

function WatchSourcesCard({
  library,
  onChanged,
}: {
  library: LibraryRow;
  onChanged: () => Promise<void>;
}) {
  const queryClient = useQueryClient();
  const roots = useQuery({
    queryKey: ["library-watch-roots"],
    queryFn: ({ signal }) => api<{ roots: LibraryRoot[] }>("/api/library/watch-roots", { signal }),
  });
  const sources = useQuery({
    queryKey: ["library-watch-sources", library.id],
    queryFn: ({ signal }) =>
      api<{ items: LibraryWatchSource[] }>(`/api/library/libraries/${library.id}/watch-sources`, { signal }),
  });
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<LibraryWatchSource | null>(null);
  const [busy, setBusy] = useState(false);
  const [form, setForm] = useState<WatchForm>({
    root_id: "",
    subpath: "",
    label: "",
    target_prefix: "",
    include_mode: "media",
    recursive: true,
    delete_after_upload: true,
    completion_mode: "marker",
    settle_seconds: "30",
    enabled: true,
  });
  const rootRows = useMemo(() => roots.data?.roots ?? [], [roots.data]);
  const sourceRows = sources.data?.items ?? [];

  useEffect(() => {
    if (open && !form.root_id && rootRows.length > 0) {
      setForm((old) => ({ ...old, root_id: rootRows[0].id }));
    }
  }, [open, form.root_id, rootRows]);

  function openCreate() {
    setEditing(null);
    setForm({
      root_id: rootRows[0]?.id ?? "",
      subpath: "",
      label: "",
      target_prefix: "",
      include_mode: "media",
      recursive: true,
      delete_after_upload: true,
      completion_mode: "marker",
      settle_seconds: "30",
      enabled: true,
    });
    setOpen(true);
  }

  function openEdit(row: LibraryWatchSource) {
    setEditing(row);
    setForm({
      root_id: row.root_id,
      subpath: row.subpath,
      label: row.label,
      target_prefix: row.target_prefix,
      include_mode: row.include_mode,
      recursive: row.recursive,
      delete_after_upload: row.delete_after_upload,
      completion_mode: row.completion_mode ?? "settle",
      settle_seconds: String(row.settle_seconds),
      enabled: row.enabled,
    });
    setOpen(true);
  }

  async function save() {
    setBusy(true);
    try {
      const payload = {
        root_id: form.root_id,
        subpath: form.subpath.trim(),
        label: form.label.trim(),
        target_prefix: form.target_prefix.trim(),
        include_mode: form.include_mode,
        recursive: form.recursive,
        delete_after_upload: form.delete_after_upload,
        completion_mode: form.completion_mode,
        settle_seconds: Number(form.settle_seconds || 30),
        enabled: form.enabled,
      };
      if (editing) {
        await api(`/api/library/watch-sources/${editing.id}`, { method: "PATCH", json: payload });
        toast.success("自动上传源已更新");
      } else {
        await api(`/api/library/libraries/${library.id}/watch-sources`, {
          method: "POST",
          json: payload,
        });
        toast.success("自动上传源已添加");
      }
      setOpen(false);
      await queryClient.invalidateQueries({ queryKey: ["library-watch-sources", library.id] });
      await onChanged();
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  async function remove(row: LibraryWatchSource) {
    if (!window.confirm(`删除自动上传源「${row.label}」？不会删除已上传到 Telegram 的文件。`)) return;
    try {
      await api(`/api/library/watch-sources/${row.id}`, { method: "DELETE" });
      toast.success("自动上传源已删除");
      await queryClient.invalidateQueries({ queryKey: ["library-watch-sources", library.id] });
      await onChanged();
    } catch (error) {
      toast.error(errorMessage(error));
    }
  }

  return (
    <Card id="watch-sources" className="scroll-mt-24">
      <CardHeader
        title="自动上传源"
        description="监听 qBittorrent 或刮削器目录；文件稳定且上传校验成功后删除源文件。"
        icon={FolderOpen}
        actions={
          <Button size="sm" variant="secondary" icon={Plus} onClick={openCreate}>
            添加源
          </Button>
        }
      />
      <CardBody className="space-y-3">
        {sources.isLoading ? (
          <SkeletonList rows={3} />
        ) : sources.error ? (
          <ErrorState message={errorMessage(sources.error)} onRetry={() => void sources.refetch()} />
        ) : sourceRows.length === 0 ? (
          <EmptyState
            compact
            icon={FolderOpen}
            title="还没有自动上传源"
            description="添加 qBittorrent 下载目录或刮削器完成目录，文件会自动进入当前媒体库。"
          />
        ) : (
          sourceRows.map((row) => (
            <div key={row.id} className="rounded-control border border-line px-3 py-2">
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-medium text-fg">{row.label}</span>
                    <Badge tone={row.enabled ? "success" : "neutral"} dot>
                      {row.enabled ? "监听中" : "已停用"}
                    </Badge>
                    <Badge tone="neutral">{row.include_mode === "all" ? "全部文件" : row.include_mode === "video" ? "仅视频" : "媒体"}</Badge>
                  </div>
                  <p className="mt-1 break-all font-mono text-[11px] text-fg-subtle">{row.path}</p>
                  <p className="mt-1 text-[11px] text-fg-muted">
                    目标：{row.target_prefix || "库根"} · 稳定 {row.settle_seconds}s
                    {row.last_scan_at ? ` · 上次扫描 ${fmtAgo(row.last_scan_at)}` : ""}
                  </p>
                  {row.last_error ? <p className="mt-1 text-[11px] text-danger">{row.last_error}</p> : null}
                </div>
                <div className="flex shrink-0 gap-1">
                  <Button size="sm" variant="ghost" icon={Pencil} onClick={() => openEdit(row)} />
                  <Button size="sm" variant="ghost" icon={Trash2} onClick={() => void remove(row)} />
                </div>
              </div>
            </div>
          ))
        )}
      </CardBody>

      <Dialog
        open={open}
        onClose={() => !busy && setOpen(false)}
        title={editing ? "编辑自动上传源" : "添加自动上传源"}
        description="监听目录必须位于 LIBRARY_WATCH_ROOTS 配置的根目录下。"
        footer={
          <>
            <Button variant="ghost" onClick={() => setOpen(false)}>取消</Button>
            <Button variant="primary" loading={busy} onClick={() => void save()}>
              {editing ? "保存" : "添加"}
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <Field label="监听根目录">
            <Select
              value={form.root_id}
              onChange={(event) => setForm((old) => ({ ...old, root_id: event.target.value }))}
            >
              {rootRows.map((root) => (
                <option key={root.id} value={root.id}>
                  {root.name} · {root.path} {root.exists ? "" : "（不存在）"}
                </option>
              ))}
            </Select>
          </Field>
          <Field label="子路径" hint="留空表示监听整个根目录；例如 qbittorrent 的 download。">
            <Input
              value={form.subpath}
              onChange={(event) => setForm((old) => ({ ...old, subpath: event.target.value }))}
              placeholder="download 或留空"
              className="font-mono text-xs"
            />
          </Field>
          <Field label="名称">
            <Input
              value={form.label}
              onChange={(event) => setForm((old) => ({ ...old, label: event.target.value }))}
              placeholder="qBittorrent"
            />
          </Field>
          <Field label="库内目标前缀" hint="例如 Movies、TV；留空则直接放在库根。">
            <Input
              value={form.target_prefix}
              onChange={(event) => setForm((old) => ({ ...old, target_prefix: event.target.value }))}
              placeholder="Movies"
            />
          </Field>
          <Field label="文件范围">
            <Select
              value={form.include_mode}
              onChange={(event) =>
                setForm((old) => ({
                  ...old,
                  include_mode: event.target.value as "video" | "media" | "all",
                }))
              }
            >
              <option value="video">仅视频（侧车文件不索引）</option>
              <option value="media">媒体与字幕</option>
              <option value="all">全部文件（含 .nfo、封面等）</option>
            </Select>
          </Field>
          <Field
            label="完成判定"
            hint="atomic 依赖生产者原子落盘；marker 要求 .tgcopy-done；settle 仅看稳定等待。"
          >
            <Select
              value={form.completion_mode}
              onChange={(event) =>
                setForm((old) => ({
                  ...old,
                  completion_mode: event.target.value as WatchForm["completion_mode"],
                }))
              }
            >
              <option value="settle">稳定等待（兼容旧行为）</option>
              <option value="marker">生产者标记 .tgcopy-done</option>
              <option value="atomic">生产者原子落盘</option>
            </Select>
          </Field>
          <Field label="稳定等待（秒）" hint="文件大小和修改时间连续稳定这么久才上传，避免读取未完成文件。">
            <Input
              type="number"
              min={0}
              max={3600}
              value={form.settle_seconds}
              onChange={(event) => setForm((old) => ({ ...old, settle_seconds: event.target.value }))}
            />
          </Field>
          <Switch
            checked={form.recursive}
            onChange={(value) => setForm((old) => ({ ...old, recursive: value }))}
            label="递归子目录"
          />
          <Switch
            checked={form.delete_after_upload}
            onChange={(value) => setForm((old) => ({ ...old, delete_after_upload: value }))}
            label="上传校验成功后删除源文件"
            description="qBittorrent 仍在做种时请关闭，否则会中断做种。"
          />
          <Switch
            checked={form.enabled}
            onChange={(value) => setForm((old) => ({ ...old, enabled: value }))}
            label="启用这个源"
          />
        </div>
      </Dialog>
    </Card>
  );
}

function AccessTab({
  library,
  accountName,
  token,
  busy,
  onGenerate,
  onDismiss,
  onChanged,
  onDelete,
  restoreOpen,
  onRestoreOpenChange,
  onOpenFile,
}: {
  library: LibraryRow | null;
  accountName: string;
  token: { token: string; url: string; username: string } | null;
  busy: boolean;
  onGenerate: () => void;
  onDismiss: () => void;
  onChanged: () => Promise<void>;
  onDelete: () => void;
  restoreOpen: boolean;
  onRestoreOpenChange: (open: boolean) => void;
  onOpenFile: (fileId: number) => void;
}) {
  const global = useQuery({
    queryKey: ["library-dav"],
    queryFn: ({ signal }) => api<LibraryDav>("/api/library/dav", { signal }),
  });
  const [globalToken, setGlobalToken] = useState<{ token: string; url: string; username: string } | null>(null);
  const [globalBusy, setGlobalBusy] = useState(false);
  const [importBusy, setImportBusy] = useState(false);
  const [importConfirmTarget, setImportConfirmTarget] = useState<{
    libraryId: number;
    accountId: number;
  } | null>(null);
  useEffect(() => {
    if (!importConfirmTarget) return;
    if (
      !library ||
      importConfirmTarget.libraryId !== library.id ||
      importConfirmTarget.accountId !== library.account_id
    ) {
      // Never confirm an import after the account or library scope changed.
      setImportConfirmTarget(null);
    }
  }, [importConfirmTarget, library]);
  if (!library) return null;
  const currentLibraryId = library.id;
  const davUrl = `${window.location.origin}/dav/${library.id}/`;
  const globalUrl = `${window.location.origin}${global.data?.url ?? "/dav/"}`;
  const globalRclone = `rclone config create tgcopy webdav url ${globalUrl} vendor other user dav pass $(rclone obscure TOKEN)`;
  const writable = Boolean(library.writable && global.data?.write_enabled);
  const mount = `rclone mount tgcopy: /mnt/tg-media ${writable ? "" : "--read-only "}--allow-other --vfs-cache-mode writes --dir-cache-time 1m --vfs-read-chunk-size 8M --vfs-read-ahead 64M`;

  async function toggleWritable(value: boolean) {
    try {
      await api(`/api/library/libraries/${library?.id}`, {
        method: "PATCH",
        json: { writable: value },
      });
      toast.success(value ? "已开启写入" : "已关闭写入");
      await onChanged();
    } catch (error) {
      toast.error(errorMessage(error));
    }
  }

  async function rebuildIndex(targetLibraryId: number) {
    if (!library || targetLibraryId !== library.id || targetLibraryId !== currentLibraryId) return;
    setImportBusy(true);
    try {
      await api(`/api/library/libraries/${targetLibraryId}/import`, { json: { mode: "auto" } });
      toast.success("已开始从频道重建索引", { description: "优先读取 manifest，找不到时回退到 #tgcopy 分片消息。" });
      await onChanged();
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setImportBusy(false);
    }
  }

  async function createGlobalToken() {
    setGlobalBusy(true);
    try {
      const created = await api<{ token: string; url: string; username: string }>(
        "/api/library/dav-token",
        { method: "POST" },
      );
      setGlobalToken(created);
      await global.refetch();
      toast.success("总挂载令牌已生成");
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setGlobalBusy(false);
    }
  }

  return (
    <>
    <div className="grid gap-4 lg:grid-cols-2">
      <div className="min-w-0 space-y-4">
        <Card>
          <CardHeader
            title="全部媒体库（总挂载）"
            description="一个 WebDAV 地址列出所有已启用的媒体库；新增、删除、改名后目录会自动变化，不需要在 OpenList 里反复加存储。"
            icon={HardDrive}
            actions={
              <Button size="sm" variant="secondary" icon={KeyRound} loading={globalBusy} onClick={() => void createGlobalToken()}>
                {global.data?.enabled ? "重新生成令牌" : "生成总挂载令牌"}
              </Button>
            }
          />
          <CardBody className="space-y-3 text-sm">
            <Field label="总挂载地址">
              <div className="flex items-center gap-2">
                <Input readOnly value={globalUrl} className="font-mono text-xs" />
                <CopyButton value={globalUrl} />
              </div>
            </Field>
            <Field label="用户名">
              <Input readOnly value={global.data?.username ?? "dav"} className="font-mono text-xs" />
            </Field>
            <Field
              label="令牌"
              hint={
                globalToken?.token
                  ? "令牌只显示这一次，请立即保存。"
                  : global.data?.hint
                    ? `当前令牌前缀：${global.data.hint}`
                    : "还没有生成总挂载令牌。"
              }
            >
              <Input readOnly value={globalToken?.token ?? "（只显示一次）"} className="font-mono text-xs" />
            </Field>
            {globalToken ? (
              <div className="rounded-control border border-success/30 bg-success/5 p-3 text-xs text-fg-muted">
                <p className="font-medium text-fg">令牌已生成，只显示这一次。</p>
                <div className="mt-2 flex items-center gap-2">
                  <code className="min-w-0 flex-1 break-all font-mono text-[11px]">{globalToken.token}</code>
                  <CopyButton value={globalToken.token} />
                </div>
                <Button size="sm" variant="ghost" className="mt-2" onClick={() => setGlobalToken(null)}>
                  我已保存
                </Button>
              </div>
            ) : null}
            <div>
              <p className="mb-1 text-xs font-medium text-fg">rclone 配置（总挂载）</p>
              <pre className="overflow-x-auto rounded-control bg-surface-2 p-3 font-mono text-[11px] leading-relaxed text-fg">{globalRclone}</pre>
              <CopyButton value={globalRclone} label="复制命令" className="mt-1" />
            </div>
          </CardBody>
        </Card>

        <Card>
        <CardHeader
          title="单库直连（可选）"
          description="只访问当前库的地址。令牌只显示一次，服务端只保存 SHA-256。"
          icon={KeyRound}
          actions={
            <Button size="sm" variant="secondary" icon={KeyRound} loading={busy} onClick={onGenerate}>
              {library.dav_token_hint ? "重新生成令牌" : "生成令牌"}
            </Button>
          }
        />
        <CardBody className="space-y-3 text-sm">
          <Field label="地址">
            <div className="flex items-center gap-2">
              <Input readOnly value={davUrl} className="font-mono text-xs" />
              <CopyButton value={davUrl} />
            </div>
          </Field>
          <Field label="用户名">
            <div className="flex items-center gap-2">
              <Input readOnly value="dav" className="font-mono text-xs" />
              <CopyButton value="dav" />
            </div>
          </Field>
          <Field label="令牌" hint={library.dav_token_hint ? `当前令牌前缀：${library.dav_token_hint}` : "还没有生成令牌，生成后请立即保存。"}>
            <Input readOnly value={token?.token ?? "（只显示一次）"} className="font-mono text-xs" />
          </Field>
          {token ? (
            <div className="rounded-control border border-success/30 bg-success/5 p-3 text-xs text-fg-muted">
              <p className="font-medium text-fg">令牌已生成，只显示这一次。</p>
              <div className="mt-2 flex items-center gap-2">
                <code className="min-w-0 flex-1 break-all font-mono text-[11px]">{token.token}</code>
                <CopyButton value={token.token} />
              </div>
              <Button size="sm" variant="ghost" className="mt-2" onClick={onDismiss}>
                我已保存
              </Button>
            </div>
          ) : null}
        </CardBody>
        </Card>
      </div>

      <div className="min-w-0 space-y-4">
        <Card>
          <CardHeader title="消费端接入（总挂载）" icon={Server} />
          <CardBody className="space-y-4 text-xs text-fg-muted">
            <div>
              <p className="mb-1 font-medium text-fg">1. 在宿主机创建 rclone 配置</p>
              <pre className="overflow-x-auto rounded-control bg-surface-2 p-3 font-mono text-[11px] leading-relaxed text-fg">{globalRclone}</pre>
              <CopyButton value={globalRclone} label="复制命令" className="mt-1" />
            </div>
            <div>
              <p className="mb-1 font-medium text-fg">2. 挂载目录（{writable ? "可写" : "只读"}）</p>
              <pre className="overflow-x-auto rounded-control bg-surface-2 p-3 font-mono text-[11px] leading-relaxed text-fg">{mount}</pre>
              <CopyButton value={mount} label="复制命令" className="mt-1" />
            </div>
            <div>
              <p className="mb-1 font-medium text-fg">3. 让消费端读取</p>
              <p className="leading-relaxed">
                OpenList 只添加一个 Local Storage：根目录填挂载点，挂载路径填 <code>/Telegram</code>；每个媒体库会以子文件夹出现
                （如 <code>/Telegram/Media NAS 1</code>）。Jellyfin 把挂载点以只读方式映射为 <code>/media</code>，媒体库指向
                <code> /media/&lt;库名&gt;/Movies</code>。库增删改后，目录树由总挂载自动反映。
                {writable ? " 当前库已开启写入：PUT/MKCOL/MOVE/DELETE 会写宿主目录并同步索引；DELETE 会删除 Telegram 分片，不可恢复。" : " 当前库只读；要写入需在库设置里开启，并由运维开启 LIBRARY_WRITE_ENABLED。"}
              </p>
            </div>
          </CardBody>
        </Card>

        <Card>
          <CardHeader title="库信息" icon={HardDrive} />
          <CardBody className="grid grid-cols-2 gap-3 text-xs text-fg-muted">
            <div>
              <p className="text-fg-subtle">频道</p>
              <p className="truncate text-fg">{library.channel_title}</p>
            </div>
            <div>
              <p className="text-fg-subtle">频道 ID</p>
              <p className="font-mono text-fg">{library.channel_id}</p>
            </div>
            <div>
              <p className="text-fg-subtle">已完成</p>
              <p className="text-fg">{fmtNumber(library.files)} 个 · {fmtBytes(library.bytes)}</p>
            </div>
            <div>
              <p className="text-fg-subtle">失败</p>
              <p className={library.failed ? "text-danger" : "text-fg"}>{fmtNumber(library.failed)}</p>
            </div>
            <div>
              <p className="text-fg-subtle">最近上传</p>
              <p className="text-fg">{library.last_upload_at ? fmtAgo(library.last_upload_at) : "—"}</p>
            </div>
            <div>
              <p className="text-fg-subtle">WebDAV</p>
              <p className="text-fg">{library.dav_enabled ? "已启用" : "未启用"}</p>
            </div>
            <div className="col-span-2 flex items-center justify-between gap-3 rounded-control border border-border px-3 py-2">
              <div>
                <p className="text-fg">允许写入</p>
                <p className="text-[11px] text-fg-subtle">总开关由 LIBRARY_WRITE_ENABLED 控制；删除会清 Telegram 分片。</p>
              </div>
              <Switch
                checked={library.writable}
                disabled={!global.data?.write_enabled}
                onChange={(value) => void toggleWritable(value)}
              />
            </div>
          </CardBody>
        </Card>

        <ReadDiagnosticsCard
          libraryId={library.id}
          accountId={library.account_id}
          accountName={accountName}
        />

        <IdentityInventoryCard
          libraryId={library.id}
          accountId={library.account_id}
          accountName={accountName}
          onOpenFile={onOpenFile}
        />

        <Card>
          <CardHeader
            title="索引恢复"
            description="先预演会恢复什么，再决定是否从当前频道实际重建索引。"
            icon={RefreshCw}
          />
          <CardBody className="space-y-3 text-xs text-fg-muted">
            <p>
              恢复预演只读取本地 Manifest 与索引记录，不访问 Telegram、不读取媒体字节、不写入任何表；它不会执行恢复，也不代表远端消息仍然存在。
            </p>
            <div className="flex flex-wrap gap-2">
              <Button variant="primary" icon={ShieldCheck} onClick={() => onRestoreOpenChange(true)}>
                恢复预演
              </Button>
              <Button
                variant="secondary"
                icon={RefreshCw}
                onClick={() => {
                  setImportConfirmTarget({ libraryId: currentLibraryId, accountId: library.account_id });
                }}
              >
                实际从频道重建索引
              </Button>
            </div>
            <p className="text-[11px] text-fg-subtle">
              实际重建会访问 Telegram 频道并写入索引，需要单独确认；它与恢复预演完全隔离。
            </p>
          </CardBody>
        </Card>

        <Card>
          <CardHeader title="删除媒体库" description="删除索引与任务，并选择是否同时删除 Telegram 频道。" icon={Trash2} />
          <CardBody className="space-y-3 text-xs text-fg-muted">
            <p>删除媒体库不会删除宿主目录里的源文件；Telegram 频道是否删除由确认对话框控制。</p>
            <Button variant="danger" icon={Trash2} onClick={onDelete}>删除媒体库</Button>
          </CardBody>
        </Card>
      </div>
    </div>
    <RestorePreviewWorkbench
      libraryId={currentLibraryId}
      libraryName={library.name}
      accountId={library.account_id}
      accountName={accountName}
      open={restoreOpen}
      onClose={() => onRestoreOpenChange(false)}
    />
    <Dialog
      open={importConfirmTarget !== null}
      onClose={() => setImportConfirmTarget(null)}
      title="实际从频道重建索引？"
      size="md"
      footer={
        <>
          <Button variant="secondary" onClick={() => setImportConfirmTarget(null)}>
            取消
          </Button>
          <Button
            variant="danger"
            loading={importBusy}
            onClick={() => {
              const target = importConfirmTarget;
              if (
                !target ||
                !library ||
                target.libraryId !== library.id ||
                target.accountId !== library.account_id
              ) {
                setImportConfirmTarget(null);
                return;
              }
              setImportConfirmTarget(null);
              void rebuildIndex(target.libraryId);
            }}
          >
            确认从频道重建索引
          </Button>
        </>
      }
    >
      <div className="space-y-2 text-sm text-fg-muted">
        <p className="text-fg">
          影响范围：媒体库 {library.name}（#{library.id}）· 账号 {accountName || `#${library.account_id}`}。确认前会再次核对范围，切换库或账号后此确认自动失效。
        </p>
        <p className="text-fg">这会立即排队一个 import 任务，访问当前 Telegram 频道并写入媒体库索引。</p>
        <p>它不是恢复预演，也不是只恢复某个 generation；缺失分片会标记失败，不会生成不可播放的完整文件。</p>
        <p>取消不会发送任何请求。</p>
      </div>
    </Dialog>
    </>
  );
}

function JobsTab({
  jobs,
  sources,
  loading,
  onChanged,
  focusId,
  focusJob,
  focusLoading,
  focusError,
  total,
  pageSize,
  offset,
  onPage,
  statusFilter,
  kindFilter,
  onStatusChange,
  onKindChange,
  onClearFilters,
  error,
  onRetry,
}: {
  jobs: LibraryJob[];
  sources: LibraryWatchSource[];
  loading: boolean;
  onChanged: () => Promise<void>;
  focusId: number;
  focusJob: LibraryJob | null;
  focusLoading: boolean;
  focusError: string | null;
  total: number;
  pageSize: number;
  offset: number;
  onPage: (offset: number) => void;
  statusFilter: string;
  kindFilter: string;
  onStatusChange: (value: string) => void;
  onKindChange: (value: string) => void;
  onClearFilters: () => void;
  error: string | null;
  onRetry: () => void;
}) {
  const [busy, setBusy] = useState<number | null>(null);
  const [expanded, setExpanded] = useState<number | null>(null);
  const focusJobId = focusJob?.id ?? 0;

  useEffect(() => {
    if (focusJobId) setExpanded(focusJobId);
    else if (focusId) setExpanded(focusId);
  }, [focusId, focusJobId]);

  const displayJobs = useMemo(() => {
    if (!focusJob || jobs.some((job) => job.id === focusJob.id)) return jobs;
    return [focusJob, ...jobs];
  }, [focusJob, jobs]);
  const focusOutsidePage = Boolean(focusJob && !jobs.some((job) => job.id === focusJob.id));
  const filterActive = Boolean(statusFilter || kindFilter);
  const pageCount = Math.max(1, Math.ceil(total / Math.max(1, pageSize)));
  const page = Math.min(pageCount, Math.floor(offset / Math.max(1, pageSize)) + 1);

  async function act(job: LibraryJob, action: "pause" | "resume" | "cancel") {
    setBusy(job.id);
    try {
      await api(`/api/library/jobs/${job.id}/${action}`, { method: "POST" });
      toast.success(action === "cancel" ? "任务已取消" : action === "pause" ? "任务已暂停" : "任务已恢复");
      await onChanged();
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(null);
    }
  }

  return (
    <Card>
      <CardHeader title="任务历史" description="上传、重建索引、校验和清理都在同一个队列里串行执行；列表按任务 ID 稳定分页。" icon={ListChecks} />
      <CardBody className="p-0">
        <div className="flex flex-wrap items-center gap-2 border-b border-line px-3 py-2 text-xs text-fg-muted">
          <label className="flex items-center gap-1.5">
            <span className="text-fg-subtle">状态</span>
            <Select
              aria-label="状态筛选"
              className="h-8 w-[7.5rem]"
              value={statusFilter}
              onChange={(event) => onStatusChange(event.target.value)}
            >
              {JOB_STATUS_FILTERS.map(([value, label]) => (
                <option key={value || "all"} value={value}>{label}</option>
              ))}
            </Select>
          </label>
          <label className="flex items-center gap-1.5">
            <span className="text-fg-subtle">类型</span>
            <Select
              aria-label="类型筛选"
              className="h-8 w-[8.5rem]"
              value={kindFilter}
              onChange={(event) => onKindChange(event.target.value)}
            >
              {JOB_KIND_FILTERS.map(([value, label]) => (
                <option key={value || "all"} value={value}>{label}</option>
              ))}
            </Select>
          </label>
          <Button
            size="sm"
            variant="ghost"
            onClick={onClearFilters}
            disabled={!filterActive}
          >
            清除筛选
          </Button>
          <span className="ml-auto whitespace-nowrap">
            {filterActive ? `筛选后 ${fmtNumber(total)} 个` : `共 ${fmtNumber(total)} 个`}
          </span>
        </div>
        {focusLoading || focusError || focusOutsidePage ? (
          <div className="border-b border-line px-4 py-2.5 text-xs">
            {focusLoading ? (
              <span className="text-fg-muted">正在读取任务 #{focusId}…</span>
            ) : focusError ? (
              <span className="text-danger">
                {focusId ? `任务 #${focusId}：` : ""}
                {focusError}
              </span>
            ) : (
              <span className="text-fg-muted">
                已定位任务 #{focusJob?.id}；
                {filterActive
                  ? "它不在当前筛选结果中，已临时显示在列表顶部，不计入当前筛选总数。"
                  : `它不在当前第 ${page} 页，已临时显示在列表顶部。`}
              </span>
            )}
          </div>
        ) : null}
        {error ? (
          <div className="flex flex-wrap items-center gap-2 border-b border-danger/30 bg-danger/5 px-3 py-2 text-xs text-danger">
            <span>任务列表加载失败：{error}</span>
            <Button size="sm" variant="secondary" onClick={onRetry}>重试</Button>
          </div>
        ) : null}
        {loading ? (
          <div className="p-4">
            <SkeletonList rows={4} />
          </div>
        ) : (
          <Table>
            <thead>
              <tr>
                <Th>任务</Th>
                <Th>状态</Th>
                <Th>进度</Th>
                <Th>创建</Th>
                <Th className="text-right">操作</Th>
              </tr>
            </thead>
            <tbody>
              {displayJobs.length === 0 ? (
                <TableEmpty colSpan={5}>
                  {filterActive ? "没有符合当前筛选的任务。" : "还没有任务。"}
                </TableEmpty>
              ) : (
                displayJobs.map((job) => (
                  <Fragment key={job.id}>
                    <Tr>
                      <Td>
                        <div className="flex min-w-0 items-start gap-1.5">
                          <Button
                            size="icon-sm"
                            variant="ghost"
                            className="mt-0.5 shrink-0"
                            title={expanded === job.id ? "收起详情" : "展开详情"}
                            aria-expanded={expanded === job.id}
                            onClick={() => setExpanded(expanded === job.id ? null : job.id)}
                          >
                            <ChevronDown
                              className={cn("h-4 w-4 transition-transform", expanded === job.id && "rotate-180")}
                            />
                          </Button>
                          <div className="min-w-0">
                            <p className="flex items-center gap-1 text-sm text-fg">
                              <span>{JOB_LABEL[job.kind] ?? job.kind} #{job.id}</span>
                              <Link
                                to={`/library?job=${job.id}`}
                                title="任务链接"
                                aria-label={`任务 #${job.id} 的链接`}
                                className="rounded p-0.5 text-fg-subtle hover:bg-surface-2 hover:text-fg"
                              >
                                <Link2 className="h-3.5 w-3.5" />
                              </Link>
                            </p>
                            <p className="truncate text-[11px] text-fg-subtle">
                              {job.paths.length ? job.paths.join("、") : "整个根目录"}
                            </p>
                            <p className="mt-0.5 truncate text-[11px] text-fg-subtle">
                              {jobSourceLabel(job, sources)}
                            </p>
                          </div>
                        </div>
                      </Td>
                      <Td>
                        <Badge tone={toneFor(job.status)} dot>{labelFor(job.status)}</Badge>
                      </Td>
                      <Td className="min-w-[10rem]">
                        <ProgressBar value={progressOf(job)} tone={job.status === "failed" ? "danger" : "primary"} />
                        <p className="mt-1 text-[11px] text-fg-subtle">
                          {job.done}/{job.total} · {fmtBytes(job.bytes_done)} / {fmtBytes(job.bytes_total)}
                        </p>
                      </Td>
                      <Td className="whitespace-nowrap text-xs text-fg-muted">{job.created_at ? fmtDate(job.created_at) : "—"}</Td>
                      <Td>
                        <div className="flex justify-end gap-1">
                          {job.status === "paused" ? (
                            <Button size="icon-sm" variant="ghost" title="恢复" loading={busy === job.id} onClick={() => void act(job, "resume")}>
                              <Play className="h-4 w-4" />
                            </Button>
                          ) : (
                            <Button
                              size="icon-sm"
                              variant="ghost"
                              title="暂停"
                              loading={busy === job.id}
                              disabled={!ACTIVE_JOB.has(job.status)}
                              onClick={() => void act(job, "pause")}
                            >
                              <Pause className="h-4 w-4" />
                            </Button>
                          )}
                          <Button
                            size="icon-sm"
                            variant="ghost"
                            title="取消"
                            loading={busy === job.id}
                            disabled={!ACTIVE_JOB.has(job.status)}
                            onClick={() => void act(job, "cancel")}
                          >
                            <X className="h-4 w-4" />
                          </Button>
                        </div>
                      </Td>
                    </Tr>
                    {expanded === job.id ? (
                      <Tr className="bg-surface-2/30">
                        <Td colSpan={5} className="px-4 py-3">
                          <div className="grid gap-3 text-xs sm:grid-cols-2 lg:grid-cols-3">
                            <div id={`job-${job.id}-origin`} className="min-w-0 scroll-mt-24">
                              <p className="text-fg-subtle">来源</p>
                              <p className="mt-0.5 break-words text-fg">{jobSourceLabel(job, sources)}</p>
                              <p className="mt-0.5 break-words text-[11px] text-fg-subtle">{originLabel(job)}</p>
                            </div>
                            <div id={`job-${job.id}-manifest`} className="min-w-0 scroll-mt-24">
                              <p className="text-fg-subtle">Manifest</p>
                              <p className="mt-0.5 text-fg">
                                {MANIFEST_LABEL[job.manifest_state_effective] ?? job.manifest_state_effective}
                                {job.manifest_message_id ? ` · 消息 #${job.manifest_message_id}` : ""}
                                {job.manifest_attempts ? ` · 尝试 ${job.manifest_attempts} 次` : ""}
                              </p>
                            </div>
                            <div className="min-w-0">
                              <p className="text-fg-subtle">时间</p>
                              <p className="mt-0.5 text-fg">
                                开始 {job.started_at ? fmtDate(job.started_at) : "—"} · 完成{" "}
                                {job.finished_at ? fmtDate(job.finished_at) : "—"}
                              </p>
                              {job.origin?.kind === "qb-handoff" ? (
                                <p className="mt-0.5 text-[11px] text-fg-subtle">
                                  下载完成 {epochLabel(job.origin.completed_at)} · 交接{" "}
                                  {epochLabel(job.origin.handoff_at)}
                                </p>
                              ) : null}
                            </div>
                            <div className="min-w-0 sm:col-span-2">
                              <p className="text-fg-subtle">路径</p>
                              <p className="mt-0.5 break-all font-mono text-[11px] text-fg-muted">
                                {job.root || "—"}
                                {job.paths.length ? ` / ${job.paths.join("、")}` : "（整个根目录）"}
                              </p>
                            </div>
                            <div id={`job-${job.id}-cleanup`} className="min-w-0 scroll-mt-24">
                              <p className="text-fg-subtle">清理 / 完成证据</p>
                              <p className="mt-0.5 leading-relaxed text-fg-muted">
                                {cleanupLabel(job)}
                              </p>
                              <p className="mt-0.5 text-[11px] text-fg-subtle">
                                计数来自服务端文件记录；不等于已确认的物理空间回收字节。
                                {job.cleanup?.policy_unknown
                                  ? " 无任务策略快照的旧记录不按当前配置重解释。"
                                  : ""}
                              </p>
                            </div>
                          </div>
                          <JobLifecycleTimeline jobId={job.id} enabled={expanded === job.id} />
                          {job.error ? (
                            <p className="mt-3 rounded-control border border-danger/30 bg-danger/5 p-2.5 text-xs leading-relaxed text-danger">
                              {job.error}
                            </p>
                          ) : null}
                        </Td>
                      </Tr>
                    ) : null}
                  </Fragment>
                ))
              )}
            </tbody>
          </Table>
        )}
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line px-3 py-2 text-xs text-fg-muted">
          <span>
            {filterActive ? "筛选后共" : "共"} {fmtNumber(total)} 个任务 · 第 {page}/{pageCount} 页
            {offset > 0 ? ` · 从第 ${offset + 1} 条开始` : ""}
          </span>
          <div className="flex items-center gap-1.5">
            <Button
              size="sm"
              variant="secondary"
              disabled={offset <= 0}
              onClick={() => onPage(Math.max(0, offset - pageSize))}
            >
              上一页
            </Button>
            <Button
              size="sm"
              variant="secondary"
              disabled={offset + pageSize >= total}
              onClick={() => onPage(offset + pageSize)}
            >
              下一页
            </Button>
          </div>
        </div>
      </CardBody>
    </Card>
  );
}

interface CreateForm {
  name: string;
  account_id: number;
  destination_id: number;
  create_channel: boolean;
  import_existing: boolean;
  existing_channel_id: string;
  channel_title: string;
  root_id: string;
  writable: boolean;
  part_bytes: number;
  verify_mode: "size" | "sample" | "full";
}

function CreateLibraryDialog({
  open,
  onClose,
  defaultAccountId,
  onCreated,
}: {
  open: boolean;
  onClose: () => void;
  defaultAccountId: number;
  onCreated: (row: LibraryRow) => void;
}) {
  const { accounts } = useAccount();
  const boundAccount = accounts.find((row) => row.id === defaultAccountId);
  const [form, setForm] = useState<CreateForm>({
    name: "",
    account_id: defaultAccountId,
    destination_id: 0,
    create_channel: false,
    import_existing: false,
    existing_channel_id: "",
    channel_title: "",
    root_id: "",
    writable: false,
    part_bytes: 0,
    verify_mode: "sample",
  });
  const [busy, setBusy] = useState(false);
  const destinations = useDestinations(form.account_id || undefined);
  const roots = useQuery({
    queryKey: ["library-roots"],
    queryFn: ({ signal }) => api<{ roots: LibraryRoot[] }>("/api/library/roots", { signal }),
    enabled: open,
  });

  const resetOnOpen = useRef(false);

  useEffect(() => {
    if (!open) {
      resetOnOpen.current = false;
      return;
    }
    // The account query refreshes every 15s. Do not reset a half-filled form
    // just because `accounts` got a new object identity while the dialog is open.
    if (resetOnOpen.current) return;
    resetOnOpen.current = true;
    setForm((old) => ({
      ...old,
      name: "",
      account_id: defaultAccountId || accounts[0]?.id || 0,
      destination_id: 0,
      create_channel: false,
      import_existing: false,
      existing_channel_id: "",
      channel_title: "",
      root_id: "",
      writable: false,
      part_bytes: 0,
      verify_mode: "sample",
    }));
  }, [open, defaultAccountId, accounts]);

  // If the dialog opened before accounts finished loading, fill only the
  // account id once it becomes available; never touch the typed name.
  useEffect(() => {
    if (!open || form.account_id) return;
    const fallback = defaultAccountId || accounts[0]?.id || 0;
    if (!fallback) return;
    setForm((old) => (old.account_id ? old : { ...old, account_id: fallback }));
  }, [open, defaultAccountId, accounts, form.account_id]);

  useEffect(() => {
    const first = roots.data?.roots.find((row) => row.exists);
    if (open && first && !form.root_id) {
      setForm((old) => ({ ...old, root_id: first.id }));
    }
  }, [open, roots.data, form.root_id]);

  const available = (destinations.data ?? []).filter((row: Destination) => row.can_post);

  async function submit() {
    if (!form.name.trim()) return toast.error("请填写媒体库名称");
    if (!form.account_id) return toast.error("请选择账号");
    if (form.import_existing) {
      if (!form.existing_channel_id.trim()) return toast.error("请填写已有频道 ID");
    } else if (!form.create_channel && !form.destination_id) {
      return toast.error("请选择目标频道，或勾选新建私有频道");
    }
    setBusy(true);
    try {
      let destinationId = form.create_channel ? null : form.destination_id || null;
      if (form.import_existing) {
        const raw = form.existing_channel_id.trim().replace(/^-100/, "");
        const channelId = Number(raw);
        if (!Number.isSafeInteger(channelId) || channelId <= 0) {
          throw new Error("频道 ID 必须是正整数，不要带 -100 前缀");
        }
        const existing = (destinations.data ?? []).find((row) => row.channel_id === channelId);
        if (existing) {
          destinationId = existing.id;
        } else {
          const added = await api<{ id: number }>("/api/destinations", {
            json: { account_id: form.account_id, channel_id: channelId },
          });
          destinationId = added.id;
        }
      }
      const created = await api<LibraryRow>("/api/library/libraries", {
        json: {
          name: form.name.trim(),
          account_id: form.account_id,
          destination_id: destinationId,
          create_channel: form.import_existing ? false : form.create_channel,
          channel_title: form.channel_title.trim(),
          root_id: form.root_id || null,
          writable: form.writable,
          part_bytes: form.part_bytes,
          verify_mode: form.verify_mode,
        },
      });
      if (form.import_existing) {
        await api(`/api/library/libraries/${created.id}/import`, { json: { mode: "auto" } });
        toast.success("媒体库已创建，正在导入历史索引", { description: created.channel_title });
      } else {
        toast.success("媒体库已创建", { description: created.channel_title });
      }
      onCreated(created);
    } catch (error) {
      toast.error(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog
      open={open}
      onClose={onClose}
      title="新建媒体库"
      description="一个媒体库对应一个 Telegram 频道；频道只存分片，目录树和索引留在本地 SQLite。"
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>取消</Button>
          <Button variant="primary" loading={busy} onClick={() => void submit()}>创建</Button>
        </>
      }
    >
      <div className="space-y-3">
        <Field label="名称" required>
          <Input
            value={form.name}
            onChange={(event) => setForm({ ...form, name: event.target.value })}
            placeholder="例如：Movies"
            maxLength={128}
          />
        </Field>
        <Field label="Telegram 账号" required hint="媒体库固定绑定当前账号；要换账号，请先在页面顶部切换账号后再新建。">
          <div className="rounded-control border border-line bg-surface-2/40 px-3 py-2 text-sm text-fg">
            {boundAccount ? (
              <>
                {boundAccount.display_name || boundAccount.phone}
                <span className="ml-2 text-xs text-fg-subtle">
                  {boundAccount.status === "online" ? "在线" : boundAccount.status}
                </span>
              </>
            ) : (
              <span className="text-fg-muted">未选择账号</span>
            )}
          </div>
        </Field>
        <div className="rounded-control border border-line p-3">
          <Switch
            checked={form.import_existing}
            onChange={(checked) => setForm({ ...form, import_existing: checked, create_channel: false, destination_id: checked ? 0 : form.destination_id })}
            label="已有频道，创建后导入"
            description="频道里已经有本项目的 manifest 或 #tgcopy 分片；创建空库后从频道重建索引，不重新上传文件。"
          />
        </div>
        {form.import_existing ? (
          <Field
            label="已有频道 ID"
            required
            hint="填数字频道 ID，不要带 -100 前缀。账号必须已经在频道内；创建后会排队导入。"
          >
            <Input
              value={form.existing_channel_id}
              onChange={(event) => setForm({ ...form, existing_channel_id: event.target.value })}
              placeholder="例如 4452022718"
              inputMode="numeric"
            />
          </Field>
        ) : (
          <>
            <div className="rounded-control border border-line p-3">
              <Switch
                checked={form.create_channel}
                onChange={(checked) => setForm({ ...form, create_channel: checked, destination_id: checked ? 0 : form.destination_id })}
                label="新建私有频道"
                description="用该账号创建一个广播频道；也可以复用下面已有的目标频道。"
              />
            </div>
            {form.create_channel ? (
              <Field label="新频道标题">
                <Input
                  value={form.channel_title}
                  onChange={(event) => setForm({ ...form, channel_title: event.target.value })}
                  placeholder={form.name || "tg-copy media"}
                  maxLength={128}
                />
              </Field>
            ) : (
              <Field label="目标频道" required hint="只列出该账号有发帖权限的目标。">
                <Select
                  value={form.destination_id}
                  onChange={(event) => setForm({ ...form, destination_id: Number(event.target.value) })}
                >
                  <option value={0}>请选择</option>
                  {available.map((row) => (
                    <option key={row.id} value={row.id}>
                      {row.title} {row.username ? `@${row.username}` : `#${row.channel_id}`}
                    </option>
                  ))}
                </Select>
              </Field>
            )}
          </>
        )}
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="宿主目录" hint="上传/写入从这个目录读取；库创建后不建议更改。">
            <Select
              value={form.root_id}
              onChange={(event) => setForm({ ...form, root_id: event.target.value })}
            >
              <option value="">默认（第一个导入根）</option>
              {(roots.data?.roots ?? []).map((root) => (
                <option key={root.id} value={root.id} disabled={!root.exists}>
                  {root.name} · {root.path}{root.exists ? "" : "（不存在）"}
                </option>
              ))}
            </Select>
          </Field>
          <div className="flex items-center justify-between gap-3 rounded-control border border-border px-3 py-2">
            <div>
              <p className="text-sm font-medium text-fg">允许通过 WebDAV 写入</p>
              <p className="text-xs text-fg-muted">还需要服务端开启 LIBRARY_WRITE_ENABLED；删除会同时删除 Telegram 分片。</p>
            </div>
            <Switch checked={form.writable} onChange={(value) => setForm({ ...form, writable: value })} />
          </div>
          <Field label="分片大小" hint="自动会按账号上限留出余量。">
            <Select
              value={form.part_bytes}
              onChange={(event) => setForm({ ...form, part_bytes: Number(event.target.value) })}
            >
              <option value={0}>自动</option>
              <option value={512 * 1024 ** 2}>512 MiB</option>
              <option value={1024 * 1024 ** 2}>1 GiB</option>
              <option value={1900 * 1024 ** 2}>1900 MiB（非 Premium 上限）</option>
              <option value={3900 * 1024 ** 2}>3900 MiB（Premium）</option>
            </Select>
          </Field>
          <Field label="上传后校验">
            <Select
              value={form.verify_mode}
              onChange={(event) => setForm({ ...form, verify_mode: event.target.value as CreateForm["verify_mode"] })}
            >
              <option value="size">仅大小</option>
              <option value="sample">首/中/尾抽样</option>
              <option value="full">全量 SHA-256</option>
            </Select>
          </Field>
        </div>
        {destinations.error ? <p className="text-xs text-danger">{errorMessage(destinations.error)}</p> : null}
      </div>
    </Dialog>
  );
}
