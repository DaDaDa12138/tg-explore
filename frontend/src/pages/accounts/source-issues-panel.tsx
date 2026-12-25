import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router";
import { ArrowRight, ListFilter, RotateCw, Search, X } from "lucide-react";
import { errorMessage } from "../../api";
import { useFolders, useSourceIssues } from "../../data/queries";
import { fmtAgo, fmtDate } from "../../lib/format";
import { useUrlPatch, useUrlState } from "../../lib/use-url-state";
import { Badge, type Tone } from "../../components/ui/badge";
import { Button } from "../../components/ui/button";
import { Input, Select } from "../../components/ui/input";
import { EmptyState, ErrorState, SkeletonList } from "../../components/ui/feedback";
import { Tabs } from "../../components/ui/tabs";
import type {
  Account,
  SourceIssueCategory,
  SourceIssueReason,
  SourceIssueRow,
  SourceIssueRule,
} from "../../types";

const PAGE_SIZE = 25;

const CATEGORIES: { value: SourceIssueCategory; label: string; key: "active" | "unreadable" | "read_error" | "disabled" | "all" }[] = [
  { value: "active", label: "异常源", key: "active" },
  { value: "unreadable", label: "不可读", key: "unreadable" },
  { value: "read_error", label: "其他读取失败", key: "read_error" },
  { value: "disabled", label: "已禁用或仅历史", key: "disabled" },
  { value: "all", label: "全部", key: "all" },
];

export const SOURCE_ISSUE_CATEGORIES: SourceIssueCategory[] = CATEGORIES.map((item) => item.value);

const REASONS: { value: SourceIssueReason; label: string }[] = [
  { value: "unreadable", label: "不可读" },
  { value: "rate_limit", label: "Telegram 限流" },
  { value: "slow_mode", label: "目标频道慢速模式" },
  { value: "channel_unavailable", label: "频道不可访问" },
  { value: "permission", label: "发帖权限不足" },
  { value: "session", label: "登录状态失效" },
  { value: "network", label: "网络错误" },
  { value: "filtered", label: "规则过滤" },
  { value: "protected", label: "频道禁止转发" },
  { value: "catchup_failed", label: "读取失败（未分类）" },
];

const CATEGORY_LABEL: Record<SourceIssueRow["category"], string> = {
  unreadable: "不可读",
  read_error: "读取失败",
  disabled: "已禁用",
};

const CATEGORY_TONE: Record<SourceIssueRow["category"], Tone> = {
  unreadable: "warn",
  read_error: "danger",
  disabled: "neutral",
};

const READ_STATE_LABEL: Record<SourceIssueRow["read_state"], string> = {
  unreadable: "频道历史不可读",
  read_error: "读取失败",
  disabled: "已禁用",
  unknown: "读取进度未知（尚未同步）",
  behind: "落后",
  caught_up: "已追平到最新",
};

const LINK = "text-xs font-medium text-primary underline-offset-2 hover:underline";

/** A caught-up cursor with an error recorded is not proof the latest is readable. */
function readStateLabel(row: SourceIssueRow): string {
  if (row.read_state === "caught_up" && (row.error_code || row.error_label)) {
    return "已记录游标无差距，当前读取状态异常，无法确认最新";
  }
  return READ_STATE_LABEL[row.read_state];
}

function ruleScope(rule: SourceIssueRule): string {
  if (rule.scope === "source") return "单频道";
  return rule.folder_title ? `分组 ${rule.folder_title}` : "分组";
}

function fmtOptional(value: string | null | undefined, empty = "未知"): string {
  if (!value) return empty;
  return `${fmtDate(value)}（${fmtAgo(value)}）`;
}

function IssueRowView({ row, accountId }: { row: SourceIssueRow; accountId: number }) {
  const folder = row.folders[0];
  const sourceHref = folder
    ? `/sources?account=${accountId}&folder=${folder.id}&source=${row.id}`
    : `/sources?account=${accountId}&source=${row.id}`;
  const rulesHref = `/routes?account=${accountId}&source=${row.id}`;
  // Deliveries are filtered by the recorded Source.id, never by the rule that
  // happens to apply today: a rule change must not move old history.
  const deliveriesHref = `/deliveries?account=${accountId}&source=${row.id}&status=failed`;

  return (
    <li
      data-testid={`source-issue-row-${row.id}`}
      data-category={row.category}
      className="rounded-card border border-line bg-surface p-3"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0 flex-1">
          <p className="break-words text-sm font-medium text-fg">{row.title || "（无标题）"}</p>
          <p className="mt-0.5 break-all text-[11px] text-fg-subtle">
            来源 #{row.id} · 频道 ID {row.channel_id}
            {row.username ? ` · @${row.username}` : ""}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-1">
          <Badge tone={CATEGORY_TONE[row.category]}>{CATEGORY_LABEL[row.category]}</Badge>
          {row.category !== "disabled" ? <Badge tone="neutral">{row.label}</Badge> : null}
        </div>
      </div>

      <dl className="mt-2 grid grid-cols-1 gap-x-4 gap-y-1 text-[11px] text-fg-muted sm:grid-cols-2">
        <div className="min-w-0 break-words">
          <dt className="inline text-fg-subtle">读取结果：</dt>
          <dd className="inline">
            {row.error_label ?? row.label}
            {row.error_code ? `（${row.error_code}）` : ""}
          </dd>
        </div>
        <div className="min-w-0 break-words">
          <dt className="inline text-fg-subtle">读取进度：</dt>
          <dd className="inline">
            {readStateLabel(row)}
            {row.read_state === "behind" ? ` ${row.lag} 条` : ""}
          </dd>
        </div>
        <div className="min-w-0 break-words">
          <dt className="inline text-fg-subtle">记录更新时间：</dt>
          <dd className="inline">{fmtOptional(row.record_updated_at)}</dd>
        </div>
        <div className="min-w-0 break-words">
          <dt className="inline text-fg-subtle">最近同步：</dt>
          <dd className="inline">{fmtOptional(row.last_synced_at, "从未同步")}</dd>
        </div>
        <div className="min-w-0 break-words sm:col-span-2">
          <dt className="inline text-fg-subtle">分组：</dt>
          <dd className="inline">
            {row.folders.length
              ? row.folders.map((item) => item.title || `分组 #${item.id}`).join("、")
              : "未归入任何分组"}
          </dd>
        </div>
        <div className="min-w-0 break-words sm:col-span-2">
          <dt className="inline text-fg-subtle">受影响规则：</dt>
          <dd className="inline">
            {row.rule_count === 0 ? (
              "当前没有启用的规则会投递这个来源"
            ) : (
              <>
                {row.rules.map((rule, index) => (
                  <span key={rule.id}>
                    {index > 0 ? "；" : ""}
                    <Link className={LINK} to={`/routes/${rule.id}`}>
                      规则 #{rule.id}
                    </Link>
                    （{ruleScope(rule)} → {rule.destination_title || `目标 #${rule.destination_id}`}）
                  </span>
                ))}
                {row.rules_truncated ? `；另有 ${row.rule_count - row.rules.length} 条` : ""}
              </>
            )}
          </dd>
        </div>
      </dl>

      <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1">
        <Link className={LINK} to={sourceHref} state={{ openSource: true }}>
          打开频道
        </Link>
        <Link className={LINK} to={rulesHref}>
          查看规则{row.rule_count ? `（${row.rule_count}）` : ""}
        </Link>
        <Link className={LINK} to={deliveriesHref}>
          投递记录
        </Link>
        {row.block_label ? (
          <span className="text-[11px] text-fg-subtle">
            频道标记：{row.block_label}
            {row.block_code ? `（${row.block_code}）` : ""}
          </span>
        ) : null}
      </div>
    </li>
  );
}

export function SourceIssuesPanel({
  account,
  category,
  onCategoryChange,
}: {
  account: Account;
  category: SourceIssueCategory;
  onCategoryChange: (next: SourceIssueCategory) => void;
}) {
  const [qParam] = useUrlState("iq");
  const [folderParam] = useUrlState("ifolder");
  const [reasonParam] = useUrlState("ireason");
  const [pageParam, setPageParam] = useUrlState("ipage");
  const patchUrl = useUrlPatch();

  const [search, setSearch] = useState(qParam);
  const [searchDirty, setSearchDirty] = useState(false);

  // The URL is the source of truth; typing only writes to it after a pause so
  // every keystroke does not become its own request.
  useEffect(() => {
    if (!searchDirty) setSearch(qParam);
  }, [qParam, searchDirty]);

  useEffect(() => {
    if (!searchDirty) return;
    if (search === qParam) {
      setSearchDirty(false);
      return;
    }
    const timer = window.setTimeout(() => {
      patchUrl({ iq: search, ipage: "" });
      setSearchDirty(false);
    }, 350);
    return () => window.clearTimeout(timer);
  }, [search, searchDirty, qParam, patchUrl]);

  const folderId = folderParam ? Number(folderParam) : undefined;
  const reason = REASONS.some((item) => item.value === reasonParam)
    ? (reasonParam as SourceIssueReason)
    : undefined;
  const page = Math.max(0, Math.floor(Number(pageParam) || 0));

  const folders = useFolders(account.id);
  const query = useSourceIssues(account.id, {
    category,
    q: qParam.trim(),
    folder: folderId,
    reason,
    limit: PAGE_SIZE,
    offset: page * PAGE_SIZE,
  });

  const data = query.data;
  const summary = data?.summary;
  const items = data?.items ?? [];

  const tabs = useMemo(
    () =>
      CATEGORIES.map((item) => ({
        value: item.value,
        label: item.label,
        count: summary ? summary[item.key] : undefined,
      })),
    [summary]
  );

  function resetFilters() {
    patchUrl({ iq: "", ifolder: "", ireason: "", ipage: "" });
    setSearch("");
    setSearchDirty(false);
  }

  const filtered = Boolean(qParam.trim() || folderId !== undefined || reason);
  const errorStatus = (query.error as { status?: number } | null)?.status;

  return (
    <div className="space-y-3" data-testid="source-issues-panel">
      <div className="rounded-control border border-line bg-surface-2 px-3 py-2 text-xs text-fg-muted">
        {summary ? (
          <>
            <span className="font-medium text-fg">读取异常 {summary.sources_with_errors} 个源</span>
            {summary.unreadable_sources ? `（其中 ${summary.unreadable_sources} 个不可读）` : ""}
            <span className="text-fg-subtle">
              {" "}
              · 全部异常 {summary.all}（启用 {summary.active} · 已禁用 {summary.disabled}）· 快照 {fmtDate(data?.generated_at)}
            </span>
          </>
        ) : (
          "正在读取异常源摘要…"
        )}
      </div>

      <Tabs
        items={tabs}
        value={category}
        onChange={(value) => {
          onCategoryChange(value as SourceIssueCategory);
        }}
        variant="segmented"
        aria-label="异常源分类"
        className="overflow-x-auto"
      />

      <div className="grid grid-cols-1 gap-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,170px)_minmax(0,170px)_auto]">
        <div className="relative">
          <Search className="pointer-events-none absolute left-2.5 top-2.5 h-4 w-4 text-fg-subtle" aria-hidden />
          <Input
            aria-label="搜索来源频道"
            placeholder="搜索频道名或用户名"
            className="pl-8"
            value={search}
            onChange={(event) => {
              setSearch(event.target.value);
              setSearchDirty(true);
            }}
          />
        </div>
        <Select
          aria-label="按分组筛选"
          value={folderId !== undefined ? String(folderId) : ""}
          onChange={(event) => {
            patchUrl({ ifolder: event.target.value, ipage: "" });
          }}
        >
          <option value="">全部分组</option>
          {(folders.data ?? []).map((folder) => (
            <option key={folder.id} value={folder.id}>
              {folder.title || `分组 #${folder.id}`}
            </option>
          ))}
        </Select>
        <Select
          aria-label="按原因筛选"
          value={reason ?? ""}
          onChange={(event) => {
            patchUrl({ ireason: event.target.value, ipage: "" });
          }}
        >
          <option value="">全部原因</option>
          {REASONS.map((item) => (
            <option key={item.value} value={item.value}>
              {item.label}
            </option>
          ))}
        </Select>
        <Button
          variant="ghost"
          icon={filtered ? X : ListFilter}
          disabled={!filtered}
          onClick={resetFilters}
        >
          重置
        </Button>
      </div>

      <p className="text-[11px] leading-relaxed text-fg-subtle">
        分类依据最近一次记录的读取结果，只说明当时的读取情况，不等同于频道被封、无权限或已删除。「记录更新时间」是本系统最后写入该来源记录的时间，不是失败发生时间。未同步过的来源，读取进度记为未知。
      </p>

      {query.isLoading ? (
        <SkeletonList rows={4} />
      ) : query.error ? (
        <ErrorState
          message={
            errorStatus === 404
              ? "账号或分组不存在，可能已被移除。"
              : errorStatus === 403
                ? "当前会话无权查看该账号的异常源。"
                : errorStatus === 422
                  ? "筛选参数无效，请重置筛选后重试。"
                  : errorMessage(query.error)
          }
          onRetry={errorStatus === 422 ? resetFilters : () => void query.refetch()}
        />
      ) : !items.length ? (
        <EmptyState
          compact
          icon={ListFilter}
          title={filtered ? "没有符合条件的异常源" : category === "active" ? "没有读取异常的来源" : "这一分类下没有来源"}
          description={
            filtered
              ? "换个关键词或清除筛选再试。"
              : category === "active"
                ? `该账号当前没有读取异常的来源（快照 ${data ? fmtDate(data.generated_at) : "未知"}）。`
                : undefined
          }
          action={
            filtered ? (
              <Button size="sm" variant="secondary" icon={X} onClick={resetFilters}>
                重置筛选
              </Button>
            ) : undefined
          }
        />
      ) : (
        <>
          <ul className="space-y-2">
            {items.map((row) => (
              <IssueRowView key={row.id} row={row} accountId={account.id} />
            ))}
          </ul>
          <div className="flex flex-wrap items-center justify-between gap-2 pt-1 text-xs text-fg-muted">
            <span>
              第 {data ? data.offset + 1 : 0}–{data ? data.offset + items.length : 0} 条 · 共 {data?.total ?? 0} 条
            </span>
            <div className="flex items-center gap-2">
              <Button
                size="sm"
                variant="secondary"
                disabled={page === 0}
                onClick={() => setPageParam(String(Math.max(0, page - 1)))}
              >
                上一页
              </Button>
              <span>第 {page + 1} 页</span>
              <Button
                size="sm"
                variant="secondary"
                icon={ArrowRight}
                disabled={!data?.has_more}
                onClick={() => setPageParam(String(page + 1))}
              >
                下一页
              </Button>
            </div>
          </div>
        </>
      )}

      <div className="flex items-center gap-2 border-t border-line pt-2 text-xs">
        <Link className={LINK} to={`/deliveries?account=${account.id}&status=failed`}>
          查看该账号的历史失败投递
        </Link>
        <Link className={LINK} to={`/sources?account=${account.id}`}>
          查看全部来源
        </Link>
        <Link className={LINK} to={`/routes?account=${account.id}`}>
          查看全部规则
        </Link>
        <button
          type="button"
          className="ml-auto inline-flex items-center gap-1 text-xs text-fg-muted hover:text-fg"
          onClick={() => void query.refetch()}
        >
          <RotateCw className="h-3.5 w-3.5" aria-hidden />
          刷新
        </button>
      </div>
    </div>
  );
}
