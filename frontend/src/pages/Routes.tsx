import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router";
import { useQueryClient } from "@tanstack/react-query";
import { Plus, Radio, X } from "lucide-react";
import { api, errorMessage } from "../api";
import { useAccount } from "../providers/account-provider";
import { useBackfills, useDestinations, useFolders, useRoutes, useSourceDetail, useSources } from "../data/queries";
import { RoutePreviewDialog } from "../components/route-preview-dialog";
import { RouteCard } from "../components/routes/route-card";
import { RouteFormDialog, type RouteFormTab } from "../components/routes/route-form";
import {
  EMPTY_FORM,
  formFromRoute,
  gbToBytes,
  mbToBytes,
  routeLabel,
  splitList,
  type FormState,
  type SpamPreview,
} from "../components/routes/shared";
import { Button } from "../components/ui/button";
import { Card } from "../components/ui/card";
import { ConfirmDialog } from "../components/ui/dialog";
import { EmptyState, SkeletonList } from "../components/ui/feedback";
import { PageHeader } from "../components/ui/page-header";
import { toast } from "../components/ui/toast";
import { useUrlState } from "../lib/use-url-state";
import type { BackfillCancelResult, BackfillJob, BackfillStartResult, Route as RouteModel } from "../types";

export default function RoutesPage() {
  const navigate = useNavigate();
  const { accounts, selectedId, selected, select, loading: accountsLoading } = useAccount();
  const queryClient = useQueryClient();
  const routes = useRoutes(selectedId);
  const folders = useFolders(selectedId);
  const destinations = useDestinations(selectedId);
  const sources = useSources(selectedId);
  const backfills = useBackfills(selectedId);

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

  useEffect(() => {
    if (accountParamValid && accountParamId !== undefined && accountParamId !== selectedId) {
      select(accountParamId);
    }
  }, [accountParamValid, accountParamId, selectedId, select]);

  // Effective rules come from the same resolver ingest uses: a source rule
  // overrides a folder rule for the same destination and only one route per
  // destination delivers. Deriving this from folder membership would disagree
  // with what actually gets delivered.
  const sourceDetail = useSourceDetail(effectiveAccountId, sourceId);
  const configuredRules = useMemo(() => sourceDetail.data?.configured_rules ?? [], [sourceDetail.data]);
  const effectiveRouteIds = useMemo(
    () => new Set(configuredRules.filter((rule) => rule.status === "effective").map((rule) => rule.id)),
    [configuredRules]
  );
  const visibleRoutes = useMemo(() => {
    if (!routes.data) return [];
    if (sourceId === undefined) return routes.data;
    return routes.data.filter((route) => effectiveRouteIds.has(route.id));
  }, [routes.data, sourceId, effectiveRouteIds]);

  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<RouteModel | null>(null);
  const [form, setForm] = useState<FormState>(EMPTY_FORM);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [confirm, setConfirm] = useState<RouteModel | null>(null);
  const [tab, setTab] = useState<RouteFormTab>("basic");
  const [preview, setPreview] = useState<SpamPreview | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [previewRoute, setPreviewRoute] = useState<RouteModel | null>(null);
  const [cancelling, setCancelling] = useState<number | null>(null);

  const patchForm = (patch: Partial<FormState>) => setForm((current) => ({ ...current, ...patch }));

  const duplicate = useMemo(() => {
    if (!routes.data) return null;
    const wantFolder = form.scope === "folder" && form.folderId !== "" ? form.folderId : null;
    const wantSource = form.scope === "source" && form.sourceId !== "" ? form.sourceId : null;
    if (wantFolder === null && wantSource === null) return null;
    if (!form.destinationId) return null;
    return (
      routes.data.find(
        (item) =>
          item.id !== editing?.id &&
          item.destination.id === form.destinationId &&
          (item.folder?.folder_id ?? null) === wantFolder &&
          (item.source?.id ?? null) === wantSource
      ) ?? null
    );
  }, [routes.data, form, editing]);

  // One account-wide query; each card picks its newest job out of it.
  const jobsByRoute = useMemo(() => {
    const map = new Map<number, BackfillJob>();
    for (const job of backfills.data?.items ?? []) {
      if (!map.has(job.route_id)) map.set(job.route_id, job);
    }
    return map;
  }, [backfills.data]);

  const flatSources = useMemo(() => {
    const seen = new Set<number>();
    const result: { id: number; title: string }[] = [];
    (sources.data ?? []).forEach((item) => {
      if (seen.has(item.id)) return;
      seen.add(item.id);
      result.push({ id: item.id, title: item.title });
    });
    return result;
  }, [sources.data]);

  async function refresh() {
    await queryClient.invalidateQueries({ queryKey: ["routes", selectedId] });
    await queryClient.invalidateQueries({ queryKey: ["stats", selectedId] });
  }

  function openCreate() {
    setEditing(null);
    setForm({ ...EMPTY_FORM, destinationId: destinations.data?.[0]?.id ?? "" });
    setError("");
    setPreview(null);
    setTab("basic");
    setOpen(true);
  }

  function openEdit(route: RouteModel) {
    setEditing(route);
    setForm(formFromRoute(route));
    setError("");
    setPreview(null);
    setTab("basic");
    setOpen(true);
  }

  async function runPreview() {
    if (!editing) return;
    setPreviewing(true);
    try {
      setPreview(await api<SpamPreview>("/api/debug/spam", { query: { route_id: editing.id, limit: 30 } }));
    } catch (err) {
      toast.error("试跑失败", { description: errorMessage(err) });
    } finally {
      setPreviewing(false);
    }
  }

  function buildPayload() {
    const filter: Record<string, unknown> = {};
    const keywords = splitList(form.keywords);
    const blocked = splitList(form.blocked);
    const minBytes = mbToBytes(form.minMb);
    const maxBytes = mbToBytes(form.maxMb);
    const minVideoPx = Number(form.minVideoPx);
    const minVideoBytes = mbToBytes(form.minVideoMb);
    const maxVideoBytes = mbToBytes(form.maxVideoMb);
    const maxThreadBytes = gbToBytes(form.maxThreadGb);
    if (keywords.length) filter.keywords = keywords;
    if (blocked.length) filter.blocked_keywords = blocked;
    if (form.mediaTypes.length) filter.media_types = form.mediaTypes;
    if (form.requireMedia) filter.require_media = true;
    if (minBytes) filter.min_bytes = minBytes;
    if (maxBytes) filter.max_bytes = maxBytes;
    if (form.minVideoPx.trim() && Number.isFinite(minVideoPx) && minVideoPx > 0) {
      filter.min_video_short_side = Math.round(minVideoPx);
    }
    if (minVideoBytes) filter.min_video_bytes = minVideoBytes;
    if (maxVideoBytes) filter.max_video_bytes = maxVideoBytes;
    if (maxThreadBytes) filter.max_thread_bytes = maxThreadBytes;
    if (form.regex.trim()) filter.regex = form.regex.trim();
    // Always written, in both directions: the deployment default (AD_FILTER) is only a
    // fallback, and a route has to be able to turn the filter on against a default of
    // off just as well as off against a default of on.
    filter.block_ads = form.blockAds;
    const adScore = Number(form.adScore);
    if (form.blockAds && form.adScore.trim() && Number.isFinite(adScore)) {
      filter.ad_score = Math.min(8, Math.max(3, Math.round(adScore)));
    }
    if (form.blockAds) {
      const off = splitList(form.adOff);
      if (off.length) filter.ad_off = off;
      const allow = splitList(form.adAllowDomains);
      if (allow.length) filter.ad_allow_domains = allow;
    }

    const transform: Record<string, unknown> = {};
    if (form.prefix.trim()) transform.prefix = form.prefix;
    if (form.suffix.trim()) transform.suffix = form.suffix;
    if (form.silent) transform.silent = true;

    return {
      destination_id: form.destinationId,
      folder_id: form.scope === "folder" ? form.folderId : null,
      source_id: form.scope === "source" ? form.sourceId : null,
      mode: form.mode,
      auto_reupload: form.autoReupload,
      attribution: form.attribution,
      dedupe: form.dedupe,
      include_comments: form.includeComments,
      filter_json: Object.keys(filter).length ? filter : null,
      transform_json: Object.keys(transform).length ? transform : null,
    };
  }

  async function submit() {
    setBusy(true);
    setError("");
    try {
      if (editing) {
        await api(`/api/routes/${editing.id}`, { method: "PATCH", json: buildPayload() });
        toast.success("规则已保存");
      } else {
        await api("/api/routes", { json: { account_id: selectedId, ...buildPayload(), enabled: true } });
        toast.success("规则已创建");
      }
      setOpen(false);
      setEditing(null);
      setForm(EMPTY_FORM);
      await refresh();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function patch(route: RouteModel, body: Record<string, unknown>) {
    try {
      await api(`/api/routes/${route.id}`, { method: "PATCH", json: body });
      await refresh();
    } catch (err) {
      toast.error("更新失败", { description: errorMessage(err) });
    }
  }

  async function backfill(route: RouteModel) {
    setBusy(true);
    try {
      const result = await api<BackfillStartResult>(`/api/routes/${route.id}/backfill`, {
        method: "POST",
      });
      if (result.error) throw new Error(result.error);
      toast.success("补历史任务已开始", {
        description: `任务 #${result.job_id ?? "?"} 在后台扫描最近 200 条，进度显示在这条规则下方`,
      });
      await queryClient.invalidateQueries({ queryKey: ["backfills"] });
      await refresh();
    } catch (err) {
      toast.error("补历史失败", { description: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  }

  async function cancelBackfill(job: BackfillJob) {
    setCancelling(job.id);
    try {
      const result = await api<BackfillCancelResult>(`/api/backfills/${job.id}/cancel`, {
        method: "POST",
        query: { account_id: selectedId },
      });
      if (result.ok) toast.success("补历史已取消");
      else toast.info("任务已经结束", { description: `当前状态：${result.status ?? "未知"}` });
      await queryClient.invalidateQueries({ queryKey: ["backfills"] });
    } catch (err) {
      toast.error("取消失败", { description: errorMessage(err) });
    } finally {
      setCancelling(null);
    }
  }

  async function remove(route: RouteModel) {
    try {
      await api(`/api/routes/${route.id}`, { method: "DELETE" });
      toast.success("规则已删除");
      await refresh();
    } catch (err) {
      toast.error("删除失败", { description: errorMessage(err) });
    } finally {
      setConfirm(null);
    }
  }

  if (!selectedId) {
    return <EmptyState icon={Radio} title="请先添加 Telegram 账号" description="登录一个账号后才能配置转发规则。" />;
  }

  const scopeReady = form.scope === "folder" ? Boolean(form.folderId) : Boolean(form.sourceId);
  const canSubmit = Boolean(form.destinationId) && scopeReady && !duplicate && !busy;
  // A greyed-out submit button with no explanation is invisible on a phone: the
  // offending field is usually scrolled far above the pinned footer.
  const blockReason = duplicate
    ? `已有规则 #${duplicate.id}，请直接编辑它`
    : !form.destinationId
      ? "请选择目标频道"
      : !scopeReady
        ? form.scope === "folder"
          ? "请选择来源分组"
          : "请选择来源频道"
        : "";

  return (
    <div className="space-y-4">
      <PageHeader
        title="转发规则"
        description="把分组（或单个频道）的新消息投递到目标频道；同一目标内的消息严格保序"
        actions={
          <Button icon={Plus} onClick={openCreate} disabled={!destinations.data?.length}>
            新建规则
          </Button>
        }
      />

      {accountParamInvalid ? (
        <div role="status" className="rounded-control border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn">
          链接中的账号 #{accountParam} 不存在或已移除。
        </div>
      ) : null}

      {sourceId !== undefined ? (
        <div
          data-testid="route-source-banner"
          className="flex flex-wrap items-center gap-2 rounded-control border border-primary/30 bg-primary/5 px-3 py-2 text-xs text-fg"
        >
          <span className="min-w-0 break-words">
            仅显示会投递来源 #{sourceId} 的生效规则（单频道规则覆盖同目标的分组规则，同一目标只生效一条）
            {sourceDetail.data ? (
              <>
                {" "}· 生效 {sourceDetail.data.effective_rule_count} · 被覆盖 {sourceDetail.data.overridden_rule_count} · 已停用{" "}
                {sourceDetail.data.disabled_rule_count}
              </>
            ) : null}
          </span>
          <Button size="sm" variant="ghost" icon={X} onClick={() => setSourceParam("")}>
            查看全部规则
          </Button>
          <Link
            className="ml-auto shrink-0 text-primary underline-offset-2 hover:underline"
            to={`/accounts?account=${effectiveAccountId}&issues=active`}
          >
            返回异常清单
          </Link>
        </div>
      ) : null}

      {!destinations.data?.length && !destinations.isLoading ? (
        <div className="rounded-control border border-warn/30 bg-warn/5 px-3 py-2 text-xs text-warn">
          还没有目标频道，请先到「目标频道」页面添加。
        </div>
      ) : null}

      {routes.isLoading ? (
        <SkeletonList rows={3} />
      ) : routes.error ? (
        <EmptyState
          icon={Radio}
          title="加载规则失败"
          description={errorMessage(routes.error)}
          action={<Button size="sm" variant="secondary" onClick={() => void routes.refetch()}>重试</Button>}
        />
      ) : !routes.data?.length ? (
        <Card>
          <EmptyState
            icon={Radio}
            title="还没有转发规则"
            description="选择一个分组与目标频道，就能开始自动转发。"
            action={<Button size="sm" icon={Plus} onClick={openCreate} disabled={!destinations.data?.length}>新建规则</Button>}
          />
        </Card>
      ) : sourceId !== undefined && sourceDetail.isLoading ? (
        <SkeletonList rows={2} />
      ) : sourceId !== undefined && sourceDetail.error ? (
        <Card>
          <EmptyState
            icon={Radio}
            title={
              (sourceDetail.error as { status?: number }).status === 404
                ? "来源不存在或不属于该账号"
                : "加载来源的生效规则失败"
            }
            description={errorMessage(sourceDetail.error)}
            action={
              <Button size="sm" variant="secondary" onClick={() => void sourceDetail.refetch()}>
                重试
              </Button>
            }
          />
        </Card>
      ) : sourceId !== undefined && !visibleRoutes.length ? (
        <Card>
          <EmptyState
            icon={Radio}
            title="没有规则会投递这个来源"
            description={`来源 #${sourceId} 当前没有生效规则会投递它（已停用、被同目标规则覆盖或不满足条件的规则不会出现在这里）。`}
            action={
              <Link
                className="text-xs font-medium text-primary underline-offset-2 hover:underline"
                to={`/accounts?account=${effectiveAccountId}&issues=active`}
              >
                返回异常清单
              </Link>
            }
          />
        </Card>
      ) : (
        <div className="grid gap-2.5 xl:grid-cols-2">
          {visibleRoutes.map((route) => {
            const job = jobsByRoute.get(route.id);
            return (
              <RouteCard
                key={route.id}
                route={route}
                busy={busy}
                job={job}
                cancelling={cancelling === job?.id}
                onOpen={() => navigate(`/routes/${route.id}`)}
                onEdit={() => openEdit(route)}
                onToggle={() => void patch(route, { enabled: !route.enabled })}
                onBackfill={() => void backfill(route)}
                onCancelBackfill={() => (job ? void cancelBackfill(job) : undefined)}
                onPreview={() => setPreviewRoute(route)}
                onDelete={() => setConfirm(route)}
                onPatch={(body) => void patch(route, body)}
              />
            );
          })}
        </div>
      )}

      <RouteFormDialog
        open={open}
        editing={editing}
        form={form}
        patchForm={patchForm}
        tab={tab}
        onTabChange={setTab}
        error={error}
        busy={busy}
        canSubmit={canSubmit}
        blockReason={blockReason}
        folders={folders.data}
        sources={flatSources}
        destinations={destinations.data}
        duplicate={duplicate}
        accountConnected={Boolean(selected?.connected)}
        preview={preview}
        previewing={previewing}
        onPreview={() => void runPreview()}
        onSubmit={() => void submit()}
        onClose={() => setOpen(false)}
      />

      <RoutePreviewDialog
        routeId={previewRoute?.id ?? null}
        routeLabel={previewRoute ? routeLabel(previewRoute) : ""}
        open={Boolean(previewRoute)}
        onClose={() => setPreviewRoute(null)}
      />

      <ConfirmDialog
        open={Boolean(confirm)}
        onClose={() => setConfirm(null)}
        onConfirm={() => (confirm ? void remove(confirm) : undefined)}
        title="删除这条规则？"
        description={
          confirm
            ? `删除后「${confirm.folder ? confirm.folder.title : confirm.source?.title}」到「${confirm.destination.title}」将不再转发。已经投递的消息不受影响。`
            : undefined
        }
        confirmText="删除"
      />
    </div>
  );
}
