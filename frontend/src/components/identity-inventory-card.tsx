import { useQuery } from "@tanstack/react-query";
import { ChevronLeft, ChevronRight, RefreshCw, ShieldCheck } from "lucide-react";
import { useRef } from "react";
import { useSearchParams } from "react-router";
import { api, errorMessage } from "../api";
import { Badge, type Tone } from "./ui/badge";
import { Button } from "./ui/button";
import { Card, CardBody, CardHeader } from "./ui/card";
import { ErrorState, SkeletonList } from "./ui/feedback";

const PAGE_SIZE = 20;

type CategoryKey = "complete" | "insufficient" | "conflict" | "legacy" | "not_applicable";

const CATEGORY_ORDER: CategoryKey[] = ["complete", "insufficient", "conflict", "legacy", "not_applicable"];

const CATEGORY_LABEL: Record<CategoryKey, string> = {
  complete: "完整本地证据",
  insufficient: "证据不足",
  conflict: "明确冲突",
  legacy: "旧材料",
  not_applicable: "不适用",
};

const CATEGORY_TONE: Record<CategoryKey, Tone> = {
  complete: "success",
  insufficient: "warn",
  conflict: "danger",
  legacy: "info",
  not_applicable: "neutral",
};

/** Mirrors backend REASON_LABELS (identity-inventory-066); stable API contract. */
const REASON_LABEL: Record<string, string> = {
  complete_identity_evidence: "本地证据完整",
  legacy_material: "旧材料（无版本标识）",
  zero_byte_file: "零字节文件",
  not_archived_yet: "尚未归档",
  skipped_by_rule: "规则跳过",
  failed_candidate: "失败候选",
  status_unknown: "状态未知",
  parts_missing: "缺少分片",
  current_version_parts_missing: "当前版本缺分片",
  part_count_unknown: "分片数未知",
  part_count_mismatch: "分片数不一致",
  layout_invalid: "布局缺口/重叠",
  duplicate_message: "重复远端消息",
  message_id_invalid: "消息标识无效",
  channel_mismatch: "频道不一致",
  account_mismatch: "账号不一致",
  account_binding_missing: "缺少账号绑定",
  document_size_mismatch: "文档大小不一致",
  document_identity_missing: "缺少文档标识",
  send_identity_missing: "缺少发送标识",
  part_not_delivered: "分片未送达",
  send_state_unconfirmed: "送达状态未确认",
};

type InventoryItem = {
  file_id: number;
  name: string;
  category: CategoryKey;
  reason: string;
  identity_state: string;
  document_id: string;
  document_size: string;
  material: string;
  strong_evidence: boolean;
  parts: number;
  expected_parts: number;
  other_version_parts: number;
  verified_at: string | null;
};

type InventoryReason = { reason: string; category: CategoryKey; count: number };

type InventorySummary = {
  total: number;
  categories: Record<CategoryKey, number>;
  reasons: InventoryReason[];
  strong_evidence: number;
  identity: {
    confirmed: number;
    legacy_unknown: number;
    unknown: number;
    conflict: number;
    insufficient: number;
    not_applicable: number;
  };
  document_id: { known: number; unknown: number; not_applicable: number };
  document_size: { known: number; unknown: number; not_applicable: number };
  material: { current: number; legacy: number; unknown: number; not_applicable: number };
};

type Inventory = {
  library_id: number;
  account_id: number;
  total: number;
  matched: number;
  returned: number;
  limit: number;
  offset: number;
  read_only: boolean;
  remote_probe: boolean;
  rules_version: string;
  generated_at: string;
  stale: boolean;
  summary: InventorySummary;
  items: InventoryItem[];
};

function reasonLabel(code: string) {
  return REASON_LABEL[code] ?? code;
}

function formatStamp(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("zh-CN", { hour12: false });
}

export function IdentityInventoryCard({
  libraryId,
  accountId,
  accountName,
  onOpenFile,
}: {
  libraryId: number;
  accountId: number;
  accountName: string;
  onOpenFile: (fileId: number) => void;
}) {
  // One URLSearchParams writer for every filter change: react-router evaluates
  // each setter against the location from the current render, so several
  // setters in one handler would each start from the same stale query and the
  // last one would win.
  const [searchParams, setSearchParams] = useSearchParams();
  const categoryParam = searchParams.get("invcat") ?? "";
  const reasonParam = searchParams.get("invreason") ?? "";
  const pageParam = searchParams.get("invpage") ?? "";
  function updateParams(mutate: (params: URLSearchParams) => void) {
    setSearchParams(
      (prev) => {
        const out = new URLSearchParams(prev);
        mutate(out);
        return out;
      },
      { replace: true }
    );
  }

  const category = (CATEGORY_ORDER as string[]).includes(categoryParam)
    ? (categoryParam as CategoryKey)
    : "";
  const reason = REASON_LABEL[reasonParam] ? reasonParam : "";
  const parsedPage = Number.parseInt(pageParam, 10);
  const page = Number.isFinite(parsedPage) && parsedPage > 0 ? parsedPage : 0;

  const refreshRef = useRef(false);
  const query = useQuery({
    queryKey: ["library-identity-inventory", libraryId, accountId, category, reason, page],
    queryFn: ({ signal }) =>
      api<Inventory>(`/api/library/libraries/${libraryId}/identity-inventory`, {
        query: {
          account_id: accountId,
          limit: PAGE_SIZE,
          offset: page * PAGE_SIZE,
          category: category || undefined,
          reason: reason || undefined,
          refresh: refreshRef.current ? true : undefined,
        },
        signal,
      }),
    enabled: libraryId > 0,
    staleTime: 30_000,
    refetchOnWindowFocus: false,
    retry: false,
  });

  const data = query.data;
  const summary = data?.summary;
  const activeCategory: CategoryKey | "" =
    category || (reason ? summary?.reasons.find((row) => row.reason === reason)?.category ?? "" : "");
  const categoryReasons = summary && activeCategory
    ? summary.reasons.filter((row) => row.category === activeCategory)
    : [];
  const totalPages = data ? Math.max(1, Math.ceil(data.matched / PAGE_SIZE)) : 1;

  function selectCategory(next: CategoryKey) {
    updateParams((params) => {
      params.delete("invpage");
      params.delete("invreason");
      if (category === next) params.delete("invcat");
      else params.set("invcat", next);
    });
  }

  function selectReason(next: string) {
    updateParams((params) => {
      params.delete("invpage");
      if (reason === next) params.delete("invreason");
      else params.set("invreason", next);
    });
  }

  function clearFilter() {
    updateParams((params) => {
      params.delete("invcat");
      params.delete("invreason");
      params.delete("invpage");
    });
  }

  function goPage(next: number) {
    updateParams((params) => {
      if (next <= 0) params.delete("invpage");
      else params.set("invpage", String(next));
    });
  }

  async function refresh() {
    refreshRef.current = true;
    try {
      await query.refetch();
    } finally {
      refreshRef.current = false;
    }
  }

  return (
    <Card className="min-w-0" data-testid="identity-inventory-card">
      <CardHeader
        title="身份证据盘点"
        description="只读统计当前版本分片的本地证据；不访问 Telegram，不返回真实远端 ID，也不写入数据库。"
        icon={ShieldCheck}
      />
      <CardBody className="space-y-3">
        {query.isLoading ? (
          <SkeletonList rows={2} />
        ) : query.error && !data ? (
          <ErrorState message={errorMessage(query.error)} onRetry={() => void query.refetch()} />
        ) : !data || !summary ? (
          <p className="text-sm text-fg-muted">尚无盘点结果。</p>
        ) : (
          <>
            <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs text-fg-muted">
              <span className="min-w-0 break-all">{accountName}</span>
              <span>·</span>
              <span>共 {data.total} 个文件</span>
              <span>·</span>
              <span>规则 {data.rules_version}</span>
              <span>·</span>
              <span>
                统计时点{" "}
                <time dateTime={data.generated_at}>{formatStamp(data.generated_at)}</time>
              </span>
              {data.stale ? <Badge tone="warn">缓存结果，可能已过期</Badge> : null}
              {data.remote_probe ? (
                <Badge tone="warn">已触发远端检查</Badge>
              ) : (
                <Badge tone="success">只读 · 未访问远端</Badge>
              )}
              <Button
                className="ml-auto"
                size="sm"
                variant="ghost"
                icon={RefreshCw}
                loading={query.isFetching}
                data-testid="inventory-refresh"
                onClick={() => void refresh()}
              >
                重新统计
              </Button>
            </div>
            <p className="text-xs text-fg-muted">
              “完整本地证据”只表示本地元数据齐全且互相一致，不代表远端文件刚被验证，也不代表可安全删除或重试；未访问 Telegram，也没有实时探测。
            </p>
            {query.error ? (
              <p className="text-xs text-danger">刷新失败：{errorMessage(query.error)}（显示的是上一次结果）</p>
            ) : null}
            {data.total === 0 ? (
              <p className="text-sm text-fg-muted">该库当前没有未删除的归档文件，暂无证据可分类。</p>
            ) : (
              <>
                <div
                  className="grid grid-cols-2 gap-2 sm:grid-cols-5"
                  data-testid="identity-inventory-categories"
                >
                  {CATEGORY_ORDER.map((key) => {
                    const active = activeCategory === key;
                    return (
                      <button
                        key={key}
                        type="button"
                        aria-pressed={active}
                        data-testid={`inventory-category-${key}`}
                        onClick={() => selectCategory(key)}
                        className={
                          "min-w-0 rounded-md border px-2 py-1.5 text-left text-xs transition " +
                          (active
                            ? "border-primary bg-primary/10 text-fg"
                            : "border-line bg-surface-2 text-fg hover:bg-surface-3")
                        }
                      >
                        <span className="block break-words text-[11px] text-fg-muted">
                          {CATEGORY_LABEL[key]}
                        </span>
                        <span className="block text-base font-semibold leading-6 text-fg">
                          {summary.categories[key]}
                        </span>
                      </button>
                    );
                  })}
                </div>
                {activeCategory ? (
                  <div className="min-w-0 space-y-2" data-testid="identity-inventory-drilldown">
                    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs">
                      <span className="font-medium text-fg">{CATEGORY_LABEL[activeCategory]}</span>
                      <span className="text-fg-muted">
                        命中 {data.matched} / 共 {data.total}
                      </span>
                      <Button className="ml-auto" size="sm" variant="ghost" onClick={clearFilter}>
                        返回汇总
                      </Button>
                    </div>
                    {categoryReasons.length > 0 ? (
                      <div className="flex min-w-0 flex-wrap gap-1.5">
                        {categoryReasons.map((row) => (
                          <button
                            key={row.reason}
                            type="button"
                            aria-pressed={reason === row.reason}
                            data-testid={`inventory-reason-${row.reason}`}
                            onClick={() => selectReason(row.reason)}
                            className={
                              "max-w-full rounded-full border px-2 py-0.5 text-left text-[11px] leading-5 transition " +
                              (reason === row.reason
                                ? "border-primary bg-primary/10 text-primary"
                                : "border-line bg-surface text-fg-muted hover:bg-surface-2 hover:text-fg")
                            }
                          >
                            <span className="break-words">{reasonLabel(row.reason)}</span>{" "}
                            <span className="font-semibold">{row.count}</span>
                          </button>
                        ))}
                      </div>
                    ) : null}
                    {reason ? (
                      <p className="text-xs text-fg-muted">原因筛选：{reasonLabel(reason)}</p>
                    ) : null}
                    {data.items.length === 0 ? (
                      <div className="space-y-2 text-xs text-fg-muted">
                        <p>当前筛选下没有匹配的文件。</p>
                        {data.matched > 0 && page > 0 ? (
                          <Button size="sm" variant="secondary" onClick={() => goPage(0)}>
                            回到第一页
                          </Button>
                        ) : null}
                      </div>
                    ) : (
                      <ul className="min-w-0 space-y-1" data-testid="identity-inventory-list">
                        {data.items.map((item) => (
                          <li key={item.file_id} className="min-w-0">
                            <button
                              type="button"
                              onClick={() => onOpenFile(item.file_id)}
                              className="flex w-full min-w-0 flex-wrap items-center gap-x-2 gap-y-1 rounded-md border border-line bg-surface px-2 py-1.5 text-left text-xs hover:bg-surface-2"
                            >
                              <span className="min-w-0 max-w-full break-all text-fg">{item.name}</span>
                              <Badge tone={CATEGORY_TONE[item.category]}>
                                {CATEGORY_LABEL[item.category]}
                              </Badge>
                              <span className="text-fg-muted">{reasonLabel(item.reason)}</span>
                              <span className="text-fg-muted">
                                分片 {item.parts}/{item.expected_parts}
                              </span>
                            </button>
                          </li>
                        ))}
                      </ul>
                    )}
                    {data.matched > PAGE_SIZE ? (
                      <div className="flex items-center justify-between gap-2 text-xs text-fg-muted">
                        <Button
                          size="sm"
                          variant="secondary"
                          icon={ChevronLeft}
                          disabled={page <= 0}
                          onClick={() => goPage(page - 1)}
                        >
                          上一页
                        </Button>
                        <span>
                          第 {page + 1} / {totalPages} 页
                        </span>
                        <Button
                          size="sm"
                          variant="secondary"
                          disabled={page + 1 >= totalPages}
                          onClick={() => goPage(page + 1)}
                        >
                          下一页
                          <ChevronRight className="h-3.5 w-3.5" aria-hidden />
                        </Button>
                      </div>
                    ) : null}
                  </div>
                ) : (
                  <p className="text-xs text-fg-muted">点击上方分类查看有界列表，再点文件名打开现有的文件详情。</p>
                )}
              </>
            )}
          </>
        )}
      </CardBody>
    </Card>
  );
}
