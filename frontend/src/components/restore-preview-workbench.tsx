import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Download, FileJson, RefreshCw, Search, ShieldCheck } from "lucide-react";
import { api, apiRaw, errorMessage } from "../api";
import { Badge, type Tone } from "./ui/badge";
import { Button } from "./ui/button";
import { Dialog } from "./ui/dialog";
import { EmptyState, ErrorState, SkeletonList } from "./ui/feedback";
import { Field, Input, Select } from "./ui/input";
import { toast } from "./ui/toast";
import { fmtBytes, fmtDate, fmtNumber } from "../lib/format";
import { sha256Hex } from "../lib/sha256";

type RestoreSource = "ledger" | "job_pointer";

export interface RestoreMaterial {
  source: RestoreSource;
  source_label: string;
  generation_id: number | null;
  job_id: number;
  generation: number;
  uuid: string;
  sha256: string;
  size: number;
  state: string;
  source_hash: string;
  manifest_created_at: string | null;
  created_at: string | null;
  job_created_at: string | null;
  job_status: string;
  job_kind: string;
  has_payload: boolean;
  receipt_complete: boolean;
  is_current_pointer: boolean;
  preview_ready: boolean;
  checksum_state: string;
  label: string;
  note: string;
  filename: string;
  receipt: Record<string, unknown>;
  payload_chars?: number;
  verification_note?: string;
}

interface RestoreListResponse {
  generated_at: string;
  library_id: number;
  summary: {
    total: number;
    ledger: number;
    sent: number;
    pointer_only: number;
    preview_ready: number;
    with_payload: number;
    by_state: Record<string, number>;
  };
  filters: { state: string; source: string; job_id: number | null };
  pagination: { limit: number; total: number; next_cursor: string | null; has_more: boolean };
  items: RestoreMaterial[];
}

interface RestoreReason {
  code: string;
  message: string;
  severity: string;
}

interface RestoreExisting {
  count: number;
  live_count: number;
  file_id: number | null;
  live: boolean;
  locatable: boolean;
  status: string;
  deleted: boolean;
  version_uuid: string;
  size: number;
  sha256: string;
  hash_provenance: string;
  versions: string[];
  part_count: number;
}

interface RestoreItem {
  rel_path: string;
  category: string;
  reasons: RestoreReason[];
  size: number;
  sha256: string;
  version_uuid: string;
  part_count: number;
  hash_provenance: string;
  hash_verified: boolean;
  existing: RestoreExisting | null;
}

interface RestorePreview {
  report_version: number;
  generated_at: string;
  result: "clean" | "review";
  library: { id: number; name: string; account_id: number; channel_id: number };
  material: RestoreMaterial;
  verification: {
    checksum: string;
    hash_state: string;
    recorded_sha256: string;
    computed_sha256: string | null;
    recorded_size: number;
    computed_size: number | null;
    bytes_verified: boolean;
    scope_ok: boolean;
    raw_entries: number;
    parsed_files: number;
    tombstones: number;
    duplicate_entries: number;
    invalid_entries: number;
    counts_consistent: boolean;
    engine?: string | null;
    scope?: {
      evidence?: Record<string, string>;
      [key: string]: unknown;
    };
    shadow?: {
      agreement?: boolean;
      native_available?: boolean;
      mismatch_fields?: string[];
      [key: string]: unknown;
    } | null;
    native?: Record<string, unknown> | null;
    cpu_worker?: {
      mode?: string;
      concurrency?: number;
      admission_timeout_seconds?: number;
      python_audit?: boolean;
      [key: string]: unknown;
    } | null;
  };
  summary: {
    entries: number;
    classified: number;
    added: number;
    conflicts: number;
    deleted_markers: number;
    unknown: number;
    missing: number;
    unchanged: number;
    invalid: number;
    duplicate_entries: number;
    parser_errors: number;
    parser_errors_returned: number;
    counts_consistent: boolean;
  };
  items: RestoreItem[];
  invalid_items: { rel_path: string | null; message: string }[];
  parser_errors: string[];
  parser_errors_truncated: number;
  duplicate_paths: string[];
  limitations: string[];
}

interface PreviewSnapshot {
  preview: RestorePreview;
  bytes: Uint8Array;
  text: string;
  sha256: string;
  requestToken: number;
  libraryId: number;
  accountId: number;
  material: RestoreMaterial;
}

const CATEGORY_LABEL: Record<string, string> = {
  unchanged: "本地一致",
  added: "可能新增",
  conflicts: "冲突",
  deleted_markers: "删除标记",
  unknown: "证据不足",
  missing: "缺少必要信息",
  invalid: "无效条目",
};

const CATEGORY_TONE: Record<string, Tone> = {
  unchanged: "success",
  added: "info",
  conflicts: "danger",
  deleted_markers: "warn",
  unknown: "warn",
  missing: "warn",
  invalid: "danger",
};

const REASON_LABEL: Record<string, string> = {
  comparable_fields_match: "字段一致",
};

const STATE_LABEL: Record<string, string> = {
  sent: "已发送回执",
  pending: "等待发送",
  sending: "发送中",
  failed: "发送失败",
  unknown: "状态未知",
  pointer: "仅任务指针",
};

const CATEGORY_FILTERS = ["all", "unchanged", "added", "conflicts", "deleted_markers", "unknown", "missing", "invalid"];
const CATEGORY_PRIORITY: Record<string, number> = {
  conflicts: 0,
  added: 1,
  deleted_markers: 2,
  unknown: 3,
  missing: 4,
  unchanged: 5,
  invalid: 6,
};
const PAGE_SIZES = [25, 50] as const;

function short(value: string | null | undefined, length = 12): string {
  if (!value) return "—";
  return value.length > length ? `${value.slice(0, length)}…` : value;
}

function displayValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return "—";
  }
}

function materialKey(item: RestoreMaterial, libraryId: number): string {
  const generation = item.generation_id ?? `job:${item.job_id}:gen:${item.generation}`;
  return `${libraryId}:${item.source}:${generation}:${item.uuid}:${item.sha256}:${item.size}`;
}

function sameMaterial(actual: RestoreMaterial, expected: RestoreMaterial): boolean {
  return (
    actual.source === expected.source &&
    actual.generation_id === expected.generation_id &&
    actual.job_id === expected.job_id &&
    actual.generation === expected.generation &&
    actual.uuid === expected.uuid &&
    actual.sha256 === expected.sha256 &&
    actual.size === expected.size
  );
}

function reportFilename(material: RestoreMaterial): string {
  const token = material.uuid.replace(/[^A-Za-z0-9_-]/g, "").slice(0, 12) || "unknown";
  return `library-${material.source}-job-${material.job_id}-gen-${material.generation}-${token}-restore-report.json`;
}

function identityFromMaterial(item: RestoreMaterial) {
  return {
    source: item.source,
    generation_id: item.generation_id,
    job_id: item.job_id,
    generation: item.generation,
    expected_uuid: item.uuid,
    expected_sha256: item.sha256,
  };
}

function identityQuery(item: RestoreMaterial): Record<string, string | number> {
  const query: Record<string, string | number> = { source: item.source };
  if (item.generation_id !== null && item.generation_id !== undefined) query.generation_id = item.generation_id;
  if (item.job_id) query.job_id = item.job_id;
  if (item.generation) query.generation = item.generation;
  if (item.uuid) query.expected_uuid = item.uuid;
  if (item.sha256) query.expected_sha256 = item.sha256;
  return query;
}

function saveBlob(blob: Blob, filename: string) {
  const href = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = href;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  // Give the browser a tick to start the download before releasing the blob URL.
  window.setTimeout(() => URL.revokeObjectURL(href), 1000);
}

async function downloadAttachment(url: string, fallbackName: string, signal?: AbortSignal) {
  const response = await fetch(url, { credentials: "same-origin", signal });
  if (!response.ok) {
    let message = `下载失败（HTTP ${response.status}）`;
    try {
      const body = (await response.json()) as { detail?: unknown };
      if (typeof body.detail === "string") message = body.detail;
      else if (body.detail && typeof body.detail === "object") {
        const detail = body.detail as { message?: unknown };
        if (typeof detail.message === "string") message = detail.message;
      }
    } catch {
      // Keep the status-only message when the error body is not JSON.
    }
    throw new Error(message);
  }
  const blob = await response.blob();
  const disposition = response.headers.get("content-disposition") ?? "";
  const match = /filename="([^"]+)"/.exec(disposition);
  saveBlob(blob, match?.[1] ?? fallbackName);
}

export function RestorePreviewWorkbench({
  libraryId,
  libraryName,
  accountId,
  accountName,
  open,
  onClose,
}: {
  libraryId: number;
  libraryName: string;
  accountId: number;
  accountName: string;
  open: boolean;
  onClose: () => void;
}) {
  const [sourceFilter, setSourceFilter] = useState<"all" | RestoreSource>("all");
  const [stateFilter, setStateFilter] = useState("all");
  const [jobFilter, setJobFilter] = useState("");
  const [cursor, setCursor] = useState("");
  const [cursorStack, setCursorStack] = useState<string[]>([]);
  const [selected, setSelected] = useState<RestoreMaterial | null>(null);
  const [preview, setPreview] = useState<RestorePreview | null>(null);
  const [snapshot, setSnapshot] = useState<PreviewSnapshot | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [previewError, setPreviewError] = useState("");
  const [downloading, setDownloading] = useState<"manifest" | "report" | "">("");
  const [categoryFilter, setCategoryFilter] = useState("all");
  const [itemQuery, setItemQuery] = useState("");
  const [pageSize, setPageSize] = useState<number>(PAGE_SIZES[0]);
  const [pageIndex, setPageIndex] = useState(0);
  const [view, setView] = useState<"materials" | "result">("materials");
  const requestSeqRef = useRef(0);
  const previewAbortRef = useRef<AbortController | null>(null);
  const downloadSeqRef = useRef(0);
  const downloadAbortRef = useRef<AbortController | null>(null);

  function cancelPendingPreview() {
    requestSeqRef.current += 1;
    previewAbortRef.current?.abort();
    previewAbortRef.current = null;
  }

  function cancelPendingDownload() {
    downloadSeqRef.current += 1;
    downloadAbortRef.current?.abort();
    downloadAbortRef.current = null;
  }

  useEffect(() => {
    cancelPendingPreview();
    cancelPendingDownload();
    setSourceFilter("all");
    setStateFilter("all");
    setJobFilter("");
    setCursor("");
    setCursorStack([]);
    setSelected(null);
    setPreview(null);
    setSnapshot(null);
    setPreviewError("");
    setPreviewing(false);
    setDownloading("");
    setCategoryFilter("all");
    setItemQuery("");
    setPageSize(PAGE_SIZES[0]);
    setPageIndex(0);
    setView("materials");
    // The cancellation helpers only touch refs; reset whenever the selected library or account changes.
  }, [libraryId, accountId]);

  useEffect(() => {
    if (open) return;
    cancelPendingPreview();
    cancelPendingDownload();
    setPreviewing(false);
    setDownloading("");
    setSelected(null);
    setPreview(null);
    setSnapshot(null);
    setPreviewError("");
    setView("materials");
    setPageIndex(0);
    // The cancellation helpers only touch refs; run only on dialog visibility changes.
  }, [open]);

  useEffect(() => {
    setCursor("");
    setCursorStack([]);
  }, [sourceFilter, stateFilter, jobFilter]);

  useEffect(() => {
    setPageIndex(0);
  }, [categoryFilter, itemQuery, pageSize, preview]);

  const jobFilterValid = jobFilter.trim() === "" || /^[1-9]\d*$/.test(jobFilter.trim());
  const listQuery = useQuery({
    queryKey: ["library-restore-manifests", libraryId, sourceFilter, stateFilter, jobFilter, cursor],
    queryFn: ({ signal }) =>
      api<RestoreListResponse>(`/api/library/libraries/${libraryId}/restore-manifests`, {
        query: {
          source: sourceFilter === "all" ? undefined : sourceFilter,
          state: stateFilter === "all" ? undefined : stateFilter,
          job_id: jobFilter.trim() || undefined,
          cursor: cursor || undefined,
          limit: 20,
        },
        signal,
      }),
    enabled: open && libraryId > 0 && jobFilterValid,
  });

  const data = listQuery.data;
  const selectedKey = selected ? materialKey(selected, libraryId) : "";
  const items = useMemo(() => preview?.items ?? [], [preview]);
  const filteredItems = useMemo(() => {
    const needle = itemQuery.trim().toLowerCase();
    return items.filter((item) => {
      if (categoryFilter !== "all" && item.category !== categoryFilter) return false;
      if (!needle) return true;
      return item.rel_path.toLowerCase().includes(needle) || item.sha256.toLowerCase().includes(needle);
    });
  }, [items, categoryFilter, itemQuery]);
  const sortedItems = useMemo(
    () =>
      [...filteredItems].sort((left, right) => {
        const priority = (CATEGORY_PRIORITY[left.category] ?? 99) - (CATEGORY_PRIORITY[right.category] ?? 99);
        if (priority !== 0) return priority;
        return left.rel_path.localeCompare(right.rel_path);
      }),
    [filteredItems],
  );
  const pageCount = Math.max(1, Math.ceil(sortedItems.length / pageSize));
  const currentPage = Math.min(pageIndex, pageCount - 1);
  const pagedItems = sortedItems.slice(currentPage * pageSize, (currentPage + 1) * pageSize);

  async function runPreview(item: RestoreMaterial) {
    cancelPendingPreview();
    const requestId = requestSeqRef.current;
    const controller = new AbortController();
    previewAbortRef.current = controller;
    const requestedLibraryId = libraryId;
    setSelected(item);
    setPreview(null);
    setSnapshot(null);
    setPreviewError("");
    setCategoryFilter("all");
    setItemQuery("");
    setPageIndex(0);
    setView("result");
    setPreviewing(true);
    try {
      const { data: result, bytes, text, response } = await apiRaw<RestorePreview>(
        `/api/library/libraries/${requestedLibraryId}/restore-preview`,
        {
          method: "POST",
          json: identityFromMaterial(item),
          signal: controller.signal,
        },
      );
      if (requestId !== requestSeqRef.current || controller.signal.aborted) return;
      if (!response.headers.get("content-type")?.toLowerCase().includes("application/json")) {
        throw new Error("预演响应不是 JSON，结果已丢弃；请重新预演。");
      }
      if (
        result.library?.id !== requestedLibraryId ||
        result.library?.account_id !== accountId ||
        !sameMaterial(result.material, item)
      ) {
        throw new Error("预演响应与所选账号、媒体库或 generation 不一致，结果已丢弃；请重新预演。");
      }
      const digest = await sha256Hex(bytes);
      if (requestId !== requestSeqRef.current || controller.signal.aborted) return;
      setPreview(result);
      setSnapshot({
        preview: result,
        bytes,
        text,
        sha256: digest,
        requestToken: requestId,
        libraryId: requestedLibraryId,
        accountId,
        material: item,
      });
    } catch (error) {
      if (requestId !== requestSeqRef.current || controller.signal.aborted) return;
      setPreviewError(errorMessage(error));
    } finally {
      if (requestId === requestSeqRef.current) {
        setPreviewing(false);
        previewAbortRef.current = null;
      }
    }
  }

  async function download(kind: "manifest" | "report") {
    if (kind === "report") {
      if (!snapshot) return;
      const report = snapshot.preview;
      // The report is the exact UTF-8 response body of this preview request.
      // Do not stringify the parsed object: that would round 64-bit integers.
      if (
        snapshot.requestToken !== requestSeqRef.current ||
        snapshot.libraryId !== libraryId ||
        snapshot.accountId !== accountId ||
        !selected ||
        !sameMaterial(report.material, selected) ||
        report.library.id !== libraryId ||
        report.library.account_id !== accountId
      ) {
        toast.error("预演结果已失效，请重新选择 generation 预演后再下载报告。");
        return;
      }
      setDownloading("report");
      try {
        const currentDigest = await sha256Hex(snapshot.bytes);
        if (currentDigest !== snapshot.sha256 || new TextDecoder("utf-8").decode(snapshot.bytes) !== snapshot.text) {
          toast.error("预演报告快照的 SHA-256 校验失败，请重新预演。");
          return;
        }
        const body = snapshot.bytes.buffer.slice(
          snapshot.bytes.byteOffset,
          snapshot.bytes.byteOffset + snapshot.bytes.byteLength,
        ) as ArrayBuffer;
        const blob = new Blob([body], { type: "application/json; charset=utf-8" });
        saveBlob(blob, reportFilename(report.material));
      } catch (error) {
        toast.error(errorMessage(error));
      } finally {
        setDownloading("");
      }
      return;
    }
    if (!selected) return;
    cancelPendingDownload();
    const downloadId = downloadSeqRef.current;
    const controller = new AbortController();
    downloadAbortRef.current = controller;
    const requestedLibraryId = libraryId;
    setDownloading("manifest");
    try {
      await downloadAttachment(
        `/api/library/libraries/${requestedLibraryId}/restore-manifests/download?${new URLSearchParams(
          Object.entries(identityQuery(selected)).map(([key, value]) => [key, String(value)]),
        ).toString()}`,
        "manifest.json",
        controller.signal,
      );
    } catch (error) {
      if (downloadId !== downloadSeqRef.current || controller.signal.aborted) return;
      toast.error(errorMessage(error));
    } finally {
      if (downloadId === downloadSeqRef.current) {
        setDownloading("");
        downloadAbortRef.current = null;
      }
    }
  }

  function nextPage() {
    const next = data?.pagination.next_cursor;
    if (!next) return;
    setCursorStack((previous) => [...previous, cursor]);
    setCursor(next);
  }

  function previousPage() {
    if (cursorStack.length === 0) return;
    const nextStack = cursorStack.slice(0, -1);
    setCursor(cursorStack[cursorStack.length - 1] ?? "");
    setCursorStack(nextStack);
  }

  return (
    <Dialog
      open={open}
      onClose={onClose}
      size="xl"
      title="索引恢复预演"
      description="只读取本地 Manifest 记录并比较索引，不访问 Telegram、不读取媒体字节、不写入任何表。"
      footer={
        <>
          <Button variant="secondary" onClick={onClose}>
            关闭
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        <div className="rounded-control border border-info/30 bg-info/5 p-3 text-xs leading-relaxed text-fg-muted">
          <p className="font-medium text-fg">预演不会执行恢复</p>
          <p className="mt-1">
            当前范围：媒体库 {libraryName || `#${libraryId}`}（#{libraryId}）· 账号 {accountName || `#${accountId}`}。
            sent 只表示本地发送回执，不代表远端消息仍然存在。预演中的“本地一致”只比较清单与本地索引字段，不等于媒体字节已经验证。
          </p>
        </div>

        <section className="space-y-3">
          <div className="flex flex-wrap items-end gap-2">
            <Field label="材料来源" className="min-w-[150px]">
              <Select value={sourceFilter} onChange={(event) => setSourceFilter(event.target.value as "all" | RestoreSource)}>
                <option value="all">全部来源</option>
                <option value="ledger">不可变账本</option>
                <option value="job_pointer">历史任务指针</option>
              </Select>
            </Field>
            <Field label="回执状态" className="min-w-[150px]">
              <Select value={stateFilter} onChange={(event) => setStateFilter(event.target.value)}>
                <option value="all">全部状态</option>
                <option value="sent">已发送回执</option>
                <option value="pointer">仅任务指针</option>
                <option value="pending">等待发送</option>
                <option value="sending">发送中</option>
                <option value="failed">发送失败</option>
                <option value="unknown">状态未知</option>
              </Select>
            </Field>
            <Field label="任务 ID" className="min-w-[130px] flex-1">
              <Input
                value={jobFilter}
                inputMode="numeric"
                placeholder="全部任务"
                aria-invalid={!jobFilterValid}
                onChange={(event) => setJobFilter(event.target.value)}
              />
            </Field>
            <Button
              size="sm"
              variant="secondary"
              icon={RefreshCw}
              loading={listQuery.isFetching}
              onClick={() => void listQuery.refetch()}
            >
              刷新材料
            </Button>
          </div>
          {!jobFilterValid ? <p className="text-xs text-danger">任务 ID 必须是正整数。</p> : null}
          {data ? (
            <p className="text-xs text-fg-muted">
              共 {fmtNumber(data.summary.total)} 份材料 · 账本 {fmtNumber(data.summary.ledger)} · 仅任务指针{" "}
              {fmtNumber(data.summary.pointer_only)} · 可预演 {fmtNumber(data.summary.preview_ready)} · 已发送回执{" "}
              {fmtNumber(data.summary.sent)}
            </p>
          ) : null}
        </section>

        {view === "materials" && listQuery.isLoading ? (
          <SkeletonList rows={4} />
        ) : view === "materials" && listQuery.error ? (
          <ErrorState message={errorMessage(listQuery.error)} onRetry={() => void listQuery.refetch()} />
        ) : view === "materials" && data && data.items.length === 0 ? (
          <EmptyState
            icon={FileJson}
            title="这个媒体库还没有可用的 Manifest 材料"
            description="只有账本记录或仍指向原始 payload 的历史任务指针可以预演。上传任务发送过 manifest 后，再回到这里选择具体 generation。"
          />
        ) : view === "materials" && data ? (
          <section className="space-y-2" aria-label="Manifest 材料列表">
            <ul className="space-y-2">
              {data.items.map((item) => {
                const key = materialKey(item, libraryId);
                const active = key === selectedKey;
                return (
                  <li
                    key={key}
                    className={`min-w-0 rounded-control border p-3 ${active ? "border-primary/60 bg-primary/5" : "border-line bg-surface-2/40"}`}
                  >
                    <div className="flex flex-wrap items-start justify-between gap-2">
                      <div className="min-w-0 space-y-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <Badge tone={item.source === "ledger" ? "primary" : "warn"}>{item.source_label}</Badge>
                          <Badge tone={item.state === "sent" ? "success" : item.state === "failed" ? "danger" : "neutral"}>
                            {STATE_LABEL[item.state] ?? item.state}
                          </Badge>
                          {!item.preview_ready ? <Badge tone="warn">材料不完整</Badge> : null}
                          {item.is_current_pointer ? <Badge tone="neutral">当前任务指针</Badge> : null}
                        </div>
                        <p className="break-all text-sm font-medium text-fg">{item.label}</p>
                        <p className="text-xs text-fg-muted">
                          任务 #{item.job_id} · generation {item.generation}
                          {item.generation_id !== null ? ` · 账本 #${item.generation_id}` : ""}
                        </p>
                      </div>
                      <Button
                        size="sm"
                        variant={active ? "primary" : "secondary"}
                        icon={ShieldCheck}
                        loading={previewing && active}
                        disabled={!item.preview_ready}
                        onClick={() => void runPreview(item)}
                      >
                        {active && previewing ? "预演中…" : "预演这个 generation"}
                      </Button>
                    </div>
                    <dl className="mt-2 grid min-w-0 grid-cols-1 gap-x-4 gap-y-1 text-[11px] text-fg-muted sm:grid-cols-2">
                      <div className="flex min-w-0 gap-1">
                        <dt className="shrink-0 text-fg-subtle">UUID</dt>
                        <dd className="min-w-0 break-all font-mono">{item.uuid || "—"}</dd>
                      </div>
                      <div className="flex min-w-0 gap-1">
                        <dt className="shrink-0 text-fg-subtle">记录时间</dt>
                        <dd className="min-w-0 break-all">{fmtDate(item.manifest_created_at ?? item.created_at)}</dd>
                      </div>
                      <div className="flex min-w-0 gap-1">
                        <dt className="shrink-0 text-fg-subtle">大小</dt>
                        <dd>{fmtBytes(item.size)}</dd>
                      </div>
                      <div className="flex min-w-0 gap-1">
                        <dt className="shrink-0 text-fg-subtle">SHA-256</dt>
                        <dd className="min-w-0 break-all font-mono">{item.sha256 || "—"}</dd>
                      </div>
                    </dl>
                    {!item.preview_ready ? (
                      <p className="mt-2 text-xs text-warn">缺少原始 payload 或必要身份字段，不能预演；仍可查看其元数据。</p>
                    ) : null}
                  </li>
                );
              })}
            </ul>
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-fg-muted">
              <span>
                筛选后 {fmtNumber(data.pagination.total)} 条 · 本页 {data.items.length} 条
              </span>
              <div className="flex items-center gap-2">
                <Button size="sm" variant="secondary" disabled={cursorStack.length === 0} onClick={previousPage}>
                  上一页
                </Button>
                <Button size="sm" variant="secondary" disabled={!data.pagination.has_more} onClick={nextPage}>
                  下一页
                </Button>
              </div>
            </div>
          </section>
        ) : null}

        {selected && view === "result" ? (
          <section className="space-y-3 rounded-control border border-line p-3" aria-label="所选 generation 的预演结果">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div className="min-w-0">
                <Button size="sm" variant="ghost" onClick={() => setView("materials")}>
                  ← 返回材料列表
                </Button>
                <h3 className="mt-2 text-sm font-semibold text-fg">所选 generation</h3>
                <p className="break-all text-xs text-fg-muted">
                  媒体库 {libraryName || `#${libraryId}`}（#{libraryId}） · 任务 #{selected.job_id} · generation {selected.generation} · {selected.label} · UUID {short(selected.uuid, 16)} · 原始 Manifest 大小 {fmtBytes(selected.size)}
                </p>
              </div>
              <div className="flex flex-wrap gap-2">
                <Button
                  size="sm"
                  variant="secondary"
                  icon={Download}
                  loading={downloading === "manifest"}
                  onClick={() => void download("manifest")}
                >
                  下载原始 Manifest
                </Button>
                <Button
                  size="sm"
                  variant="secondary"
                  icon={Download}
                  loading={downloading === "report"}
                  disabled={!preview}
                  onClick={() => void download("report")}
                >
                  下载预演报告
                </Button>
              </div>
            </div>
            <p className="text-[11px] text-fg-subtle">
              预演报告按本次结果快照导出，不会重新查询数据库；若需最新记录，请重新预演。
            </p>

            {previewError ? (
              <div role="alert" className="rounded-control border border-danger/30 bg-danger/5 p-3 text-xs text-danger">
                <p>{previewError}</p>
                {selected ? (
                  <Button
                    size="sm"
                    variant="secondary"
                    icon={RefreshCw}
                    loading={previewing}
                    className="mt-2"
                    onClick={() => void runPreview(selected)}
                  >
                    重新预演
                  </Button>
                ) : null}
              </div>
            ) : null}
            {previewing ? (
              <p className="flex items-center gap-2 text-xs text-fg-muted">
                <RefreshCw className="h-3.5 w-3.5 animate-spin" aria-hidden />
                正在读取本地记录并比较索引…
              </p>
            ) : null}
            {preview ? (
              <div className="space-y-4">
                <div
                  className={`rounded-control border p-3 text-xs ${
                    preview.result === "clean" ? "border-success/30 bg-success/5" : "border-warn/30 bg-warn/5"
                  }`}
                >
                  <p className="flex flex-wrap items-center gap-2 font-medium text-fg">
                    <Badge tone={preview.result === "clean" ? "success" : "warn"}>
                      {preview.result === "clean" ? "没有发现索引差异" : "需要人工核查"}
                    </Badge>
                    <span>预演结果不是恢复结果</span>
                  </p>
                  <p className="mt-1 leading-relaxed text-fg-muted">
                    原始 Manifest 字节与记录 SHA-256、大小、库绑定均已校验；以下只比较本地索引字段，不访问 Telegram，不读取媒体字节，也不写入索引。
                  </p>
                  <p className="mt-1 text-[11px] text-fg-subtle">
                    截至 {fmtDate(preview.generated_at)} · 预演库 {preview.library.name}（#{preview.library.id}） · 账号 #{preview.library.account_id}
                  </p>
                </div>

                <dl className="grid grid-cols-2 gap-2 text-[11px] text-fg-muted sm:grid-cols-4">
                  <div className="rounded-control bg-surface-2 p-2">
                    <dt className="text-fg-subtle">原始条目</dt>
                    <dd className="text-sm font-medium text-fg">{fmtNumber(preview.verification.raw_entries)}</dd>
                  </div>
                  <div className="rounded-control bg-surface-2 p-2">
                    <dt className="text-fg-subtle">解析文件</dt>
                    <dd className="text-sm font-medium text-fg">{fmtNumber(preview.verification.parsed_files)}</dd>
                  </div>
                  <div className="rounded-control bg-surface-2 p-2">
                    <dt className="text-fg-subtle">删除标记</dt>
                    <dd className="text-sm font-medium text-fg">{fmtNumber(preview.verification.tombstones)}</dd>
                  </div>
                  <div className="rounded-control bg-surface-2 p-2">
                    <dt className="text-fg-subtle">无效/重复</dt>
                    <dd className="text-sm font-medium text-fg">
                      {fmtNumber(preview.verification.invalid_entries)} / {fmtNumber(preview.verification.duplicate_entries)}
                    </dd>
                  </div>
                  <div className="rounded-control bg-surface-2 p-2">
                    <dt className="text-fg-subtle">字节校验</dt>
                    <dd className="text-sm font-medium text-fg">{preview.verification.bytes_verified ? "通过" : "未通过"}</dd>
                  </div>
                  <div className="rounded-control bg-surface-2 p-2">
                    <dt className="text-fg-subtle">库范围</dt>
                    <dd className="text-sm font-medium text-fg">{preview.verification.scope_ok ? "一致" : "不一致"}</dd>
                  </div>
                  <div className="rounded-control bg-surface-2 p-2">
                    <dt className="text-fg-subtle">条目计数</dt>
                    <dd className="text-sm font-medium text-fg">{preview.verification.counts_consistent ? "一致" : "不一致"}</dd>
                  </div>
                  <div className="rounded-control bg-surface-2 p-2">
                    <dt className="text-fg-subtle">比较路径</dt>
                    <dd className="text-sm font-medium text-fg">{fmtNumber(preview.summary.classified)}</dd>
                  </div>
                </dl>

                <div className="flex flex-wrap items-center gap-1.5" aria-label="按分类筛选预演条目">
                  {CATEGORY_FILTERS.filter((category) => category !== "all").map((category) => (
                    <button
                      key={category}
                      type="button"
                      onClick={() => setCategoryFilter(category)}
                      aria-pressed={categoryFilter === category}
                      className={`inline-flex min-w-0 items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] ${
                        categoryFilter === category
                          ? "border-primary/60 bg-primary/10 text-fg"
                          : "border-line bg-surface-2/40 text-fg-muted"
                      }`}
                    >
                      <span className="truncate">{CATEGORY_LABEL[category]}</span>
                      <span className="font-semibold text-fg">
                        {fmtNumber(preview.summary[category as keyof RestorePreview["summary"]] as number)}
                      </span>
                    </button>
                  ))}
                  {categoryFilter !== "all" ? (
                    <Button size="sm" variant="ghost" onClick={() => setCategoryFilter("all")}>
                      清除分类
                    </Button>
                  ) : null}
                </div>

                <div className="flex flex-wrap items-end gap-2">
                  <Field label="搜索路径或 SHA" className="min-w-[180px] flex-1">
                    <div className="relative">
                      <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-fg-subtle" aria-hidden />
                      <Input
                        value={itemQuery}
                        onChange={(event) => setItemQuery(event.target.value)}
                        placeholder="过滤路径或 SHA-256"
                        className="pl-8"
                      />
                    </div>
                  </Field>
                  <Field label="每页条数" className="min-w-[110px]">
                    <Select value={String(pageSize)} onChange={(event) => setPageSize(Number(event.target.value))}>
                      {PAGE_SIZES.map((size) => (
                        <option key={size} value={size}>
                          {size} 条
                        </option>
                      ))}
                    </Select>
                  </Field>
                </div>

                {sortedItems.length === 0 ? (
                  <p className="text-xs text-fg-muted">当前筛选没有条目。</p>
                ) : (
                  <>
                    <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-fg-muted">
                      <span>
                        筛选后 {fmtNumber(sortedItems.length)} 条 · 第 {currentPage + 1} / {pageCount} 页
                      </span>
                      <div className="flex items-center gap-1.5">
                        <Button
                          size="sm"
                          variant="secondary"
                          disabled={currentPage <= 0}
                          onClick={() => setPageIndex(Math.max(0, currentPage - 1))}
                        >
                          上一页
                        </Button>
                        <Button
                          size="sm"
                          variant="secondary"
                          disabled={currentPage >= pageCount - 1}
                          onClick={() => setPageIndex(Math.min(pageCount - 1, currentPage + 1))}
                        >
                          下一页
                        </Button>
                      </div>
                    </div>
                    <ul className="space-y-2" aria-label="恢复预演条目">
                      {pagedItems.map((item) => (
                        <li key={item.rel_path} className="min-w-0 rounded-control border border-line p-3">
                          <div className="flex flex-wrap items-start justify-between gap-2">
                            <p className="min-w-0 break-all text-xs font-medium text-fg">{item.rel_path}</p>
                            <Badge tone={CATEGORY_TONE[item.category] ?? "neutral"}>{CATEGORY_LABEL[item.category] ?? item.category}</Badge>
                          </div>
                          <p className="mt-1 break-all text-[11px] text-fg-muted">
                            {fmtBytes(item.size)} · SHA {short(item.sha256, 16)} · 版本 {short(item.version_uuid, 16)} · 分片{" "}
                            {fmtNumber(item.part_count)} · 来源 {item.hash_provenance || "未声明"}
                          </p>
                          {item.reasons.length > 0 ? (
                            <ul className="mt-2 space-y-1 text-[11px]">
                              {item.reasons.map((reason, index) => (
                                <li key={`${reason.code}-${index}`} className="flex gap-1.5 text-fg-muted">
                                  <Badge
                                    tone={reason.code === "comparable_fields_match" ? "neutral" : reason.severity === "error" ? "danger" : reason.severity === "info" ? "info" : "warn"}
                                    title={reason.code}
                                  >
                                    {REASON_LABEL[reason.code] ?? reason.code}
                                  </Badge>
                                  <span className="min-w-0 break-words">{reason.message}</span>
                                </li>
                              ))}
                            </ul>
                          ) : null}
                          {item.existing ? (
                            <p className="mt-2 break-all text-[11px] text-fg-subtle">
                              本地记录：{item.existing.live ? "存在" : "已删除"} · {item.existing.deleted ? "删除标记" : "live"} · 版本{" "}
                              {short(item.existing.version_uuid, 16)} · {fmtBytes(item.existing.size)}
                            </p>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  </>
                )}

                {preview.invalid_items.length > 0 ? (
                  <section className="space-y-1">
                    <h4 className="text-xs font-semibold text-fg">无效条目（单列，不计入六类主分类）</h4>
                    <ul className="space-y-1 text-[11px] text-fg-muted">
                      {preview.invalid_items.map((item, index) => (
                        <li key={`${item.rel_path ?? "unknown"}-${index}`} className="break-all">
                          <span className="font-mono text-fg">{item.rel_path ?? "清单条目"}</span>：{item.message}
                        </li>
                      ))}
                    </ul>
                  </section>
                ) : null}

                {preview.parser_errors.length > 0 ? (
                  <section className="space-y-1">
                    <h4 className="text-xs font-semibold text-fg">
                      解析错误（{preview.parser_errors.length} 条{preview.parser_errors_truncated > 0 ? "，已截断" : ""}）
                    </h4>
                    <ul className="space-y-1 text-[11px] text-fg-muted">
                      {preview.parser_errors.map((error, index) => (
                        <li key={`${error}-${index}`} className="break-all">
                          {error}
                        </li>
                      ))}
                    </ul>
                  </section>
                ) : null}

                {preview.duplicate_paths.length > 0 ? (
                  <p className="break-all text-[11px] text-fg-muted">
                    重复路径：{preview.duplicate_paths.join("、")}
                  </p>
                ) : null}

                <details className="rounded-control border border-line p-3 text-[11px] text-fg-muted">
                  <summary className="cursor-pointer text-xs font-medium text-fg">技术详情（引擎、Shadow 与范围证据）</summary>
                  <dl className="mt-2 grid gap-x-4 gap-y-1 sm:grid-cols-2">
                    <div className="min-w-0">
                      <dt className="text-fg-subtle">验证模式</dt>
                      <dd className="break-all font-mono text-fg">
                        {preview.verification.engine === "rust"
                          ? "rust（Rust 核心 + Python 独立审计）"
                          : preview.verification.shadow
                            ? "shadow（Python 参考 + Rust 对照）"
                            : "python（Python 参考合同）"}
                      </dd>
                    </div>
                    <div className="min-w-0">
                      <dt className="text-fg-subtle">Python 独立审计</dt>
                      <dd className="break-all font-mono text-fg">
                        {preview.verification.engine === "rust" || preview.verification.shadow
                          ? "已执行（参考合同逐字段审计）"
                          : "仅 Python 参考合同"}
                      </dd>
                    </div>
                    <div className="min-w-0">
                      <dt className="text-fg-subtle">原文哈希状态</dt>
                      <dd className="break-all font-mono text-fg">{displayValue(preview.verification.hash_state)}</dd>
                    </div>
                    <div className="min-w-0">
                      <dt className="text-fg-subtle">响应原始 SHA-256</dt>
                      <dd className="break-all font-mono text-fg">{displayValue(snapshot?.sha256)}</dd>
                    </div>
                    <div className="min-w-0">
                      <dt className="text-fg-subtle">Shadow 对照</dt>
                      <dd className="break-all font-mono text-fg">
                        {preview.verification.shadow
                          ? `${preview.verification.shadow.agreement ? "一致" : "不一致"}${
                              preview.verification.shadow.mismatch_fields?.length
                                ? ` · 差异 ${preview.verification.shadow.mismatch_fields.join(", ")}`
                                : ""
                            }`
                          : preview.verification.engine === "rust"
                            ? "未启用（不影响 Python 独立审计）"
                            : "未启用（Python 参考合同）"}
                      </dd>
                    </div>
                    <div className="min-w-0">
                      <dt className="text-fg-subtle">GIL 释放</dt>
                      <dd className="break-all font-mono text-fg">
                        {(() => {
                          const native = preview.verification.native ?? preview.verification.shadow;
                          if (!native || preview.verification.engine === "python") {
                            return "未启用（Python 参考合同）";
                          }
                          return native.gil_released === true
                            ? "已释放（纯 Rust 校验阶段）"
                            : "未确认（绑定未声明）";
                        })()}
                      </dd>
                    </div>
                    <div className="min-w-0">
                      <dt className="text-fg-subtle">CPU worker</dt>
                      <dd className="break-all font-mono text-fg">
                        {preview.verification.cpu_worker
                          ? `${preview.verification.cpu_worker.mode ?? "worker"} · 并发上限 ${
                              preview.verification.cpu_worker.concurrency ?? "?"
                            } · 排队超时 ${
                              preview.verification.cpu_worker.admission_timeout_seconds ?? "?"
                            }s`
                          : "—"}
                      </dd>
                    </div>
                    <div className="min-w-0 sm:col-span-2">
                      <dt className="text-fg-subtle">Native 核心</dt>
                      <dd className="break-all font-mono text-fg">
                        {(() => {
                          const shadow = preview.verification.shadow;
                          const native =
                            preview.verification.native ??
                            (shadow
                              ? Object.fromEntries(
                                  Object.entries(shadow).filter(([key]) =>
                                    ["module", "core_version", "contract_version", "declared_contract_version", "abi", "implementation"].includes(key)
                                  )
                                )
                              : null);
                          return native && Object.keys(native).length > 0
                            ? Object.entries(native)
                                .map(([key, value]) => `${key}=${displayValue(value)}`)
                                .join(" · ")
                            : "未启用（Python 参考合同）";
                        })()}
                      </dd>
                    </div>
                    <div className="min-w-0 sm:col-span-2">
                      <dt className="text-fg-subtle">范围证据</dt>
                      <dd className="break-all font-mono text-fg">
                        {preview.verification.scope?.evidence
                          ? Object.entries(preview.verification.scope.evidence)
                              .map(([key, value]) => `${key}=${displayValue(value)}`)
                              .join(" · ")
                          : "—"}
                      </dd>
                    </div>
                  </dl>
                </details>

                <details className="rounded-control border border-line p-3 text-[11px] text-fg-muted">
                  <summary className="cursor-pointer text-xs font-medium text-fg">边界与限制</summary>
                  <ul className="mt-2 list-disc space-y-1 pl-4">
                    {preview.limitations.map((item, index) => (
                      <li key={`${item}-${index}`}>{item}</li>
                    ))}
                  </ul>
                </details>
              </div>
            ) : null}
          </section>
        ) : null}
      </div>
    </Dialog>
  );
}
