import { useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useNavigate, useParams } from "react-router";
import {
  ArrowLeft,
  ArrowRight,
  CircleSlash,
  FolderOpen,
  Gauge,
  ListChecks,
  MessagesSquare,
  Radio,
  TriangleAlert,
} from "lucide-react";
import { api } from "../api";
import { fmtAgo, fmtShortDate } from "../lib/format";
import { useAccount } from "../providers/account-provider";
import { useRouteDetail } from "../data/queries";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardBody, CardHeader } from "../components/ui/card";
import { ConfirmDialog } from "../components/ui/dialog";
import { EmptyState, ErrorState, SkeletonList } from "../components/ui/feedback";
import { PageHeader } from "../components/ui/page-header";
import { ProgressBar } from "../components/ui/progress";
import { StatCard } from "../components/ui/stat";
import { Table, Td, Th, Tr } from "../components/ui/table";
import { toast } from "../components/ui/toast";
import { AreaChart } from "../components/charts/area-chart";
import { CHART_COLORS } from "../components/charts/colors";
import { cn } from "../lib/cn";
import { fmtNumber } from "../lib/format";
import type { Delivery, RoutePurgeResult, RouteSourceHealth } from "../types";

const MODE_LABEL: Record<string, string> = { forward: "转发", copy: "复制", reupload: "重新上传" };

function statusTone(status: string): "success" | "danger" | "warn" | "neutral" | "primary" {
  if (status === "sent") return "success";
  if (status === "failed") return "danger";
  if (status === "sending") return "primary";
  if (status === "skipped") return "neutral";
  return "warn";
}

function statusLabel(row: Delivery): string {
  if (row.status === "skipped" && row.error?.startsWith("AD:")) return "拦截广告";
  if (row.status === "sent") return "已发送";
  if (row.status === "failed") return "失败";
  if (row.status === "sending") return "发送中";
  if (row.status === "skipped") return "已跳过";
  return "等待中";
}

function SourceRow({ source }: { source: RouteSourceHealth }) {
  const dead = source.unreadable || !source.enabled;
  return (
    <Tr>
      <Td className="max-w-[16rem]">
        <span className="flex items-center gap-1.5">
          <span className="truncate font-medium text-fg">{source.title}</span>
          {source.username ? <span className="shrink-0 text-xs text-fg-subtle">@{source.username}</span> : null}
        </span>
      </Td>
      <Td>
        <div className="flex flex-wrap gap-1">
          {source.enabled ? null : <Badge tone="neutral">已停用</Badge>}
          {source.unreadable ? (
            <Badge tone="danger" title={source.block_reason ?? "Telegram 不返回这个频道的任何消息"}>
              无法读取
            </Badge>
          ) : null}
          {source.enabled && !source.unreadable ? <Badge tone="success" dot>正常</Badge> : null}
        </div>
      </Td>
      <Td className={cn("tabular-nums", source.lag > 0 ? "text-warn" : "text-fg-muted")}>
        {dead ? "—" : fmtNumber(source.lag)}
      </Td>
      <Td className="whitespace-nowrap text-xs text-fg-muted">{fmtAgo(source.last_synced_at)}</Td>
    </Tr>
  );
}

export default function RouteDetailPage() {
  const { id } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const returnTo = (location.state as { from?: string } | null)?.from;
  const safeReturn =
    returnTo && (returnTo === "/deliveries" || returnTo.startsWith("/deliveries?")) ? returnTo : null;
  const returnLabel = safeReturn ? "返回投递" : "返回规则列表";
  const returnPath = safeReturn ?? "/routes";
  const routeId = Number(id);
  const { data, isLoading, error } = useRouteDetail(Number.isFinite(routeId) ? routeId : undefined);
  const { accounts } = useAccount();
  const queryClient = useQueryClient();
  const [purgeOpen, setPurgeOpen] = useState(false);
  const [purging, setPurging] = useState(false);

  const route = data?.route;
  const account = accounts.find((item) => item.id === route?.account_id);
  const series = useMemo(
    () => (data?.series ?? []).map((point) => ({ label: point.hour, values: { sent: point.sent, failed: point.failed } })),
    [data?.series]
  );
  const totalStrategies = useMemo(() => {
    const counts = data?.strategies ?? { forward: 0, copy: 0, reupload: 0 };
    return Math.max(1, counts.forward + counts.copy + counts.reupload);
  }, [data?.strategies]);

  if (isLoading) {
    return (
      <div className="space-y-4">
        <SkeletonList rows={4} />
        <SkeletonList rows={3} />
      </div>
    );
  }

  if (error || !data || !route) {
    return (
      <div className="space-y-4">
        <Button variant="ghost" size="sm" icon={ArrowLeft} onClick={() => navigate(returnPath)}>
          {returnLabel}
        </Button>
        <ErrorState message="读不到这条规则：它可能已被删除，或账号无权访问。" />
      </div>
    );
  }

  const counts = data.strategies;
  const pending = route.stats?.pending ?? 0;

  const purge = async () => {
    setPurging(true);
    try {
      const result = await api<RoutePurgeResult>(`/api/routes/${routeId}/queue/purge`, { method: "POST" });
      toast.success(`已清空 ${result.removed} 条排队的投递`);
      setPurgeOpen(false);
      await queryClient.invalidateQueries({ queryKey: ["route", routeId] });
      await queryClient.invalidateQueries({ queryKey: ["routes"] });
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "清空失败");
    } finally {
      setPurging(false);
    }
  };

  return (
    <div className="space-y-4">
      <PageHeader
        title={route.destination.title}
        description={
          <span className="flex flex-wrap items-center gap-1.5">
            <Badge tone={route.enabled ? "success" : "neutral"} dot>
              {route.enabled ? "运行中" : "已停用"}
            </Badge>
            <Badge tone="primary">{MODE_LABEL[route.mode] ?? route.mode}</Badge>
            {route.include_comments ? <Badge tone="primary">含评论区</Badge> : null}
            {route.attribution ? <Badge tone="info">标注来源</Badge> : null}
            {route.paused_reason ? <Badge tone="warn">暂停：{route.paused_reason}</Badge> : null}
          </span>
        }
        actions={
          <div className="flex flex-wrap items-center gap-2">
            {!route.enabled && pending > 0 ? (
              // A switched-off rule keeps its rows so it can resume where it stopped.
              // When it will never run again those rows only make the queue look stuck.
              <Button variant="ghost" size="sm" icon={CircleSlash} onClick={() => setPurgeOpen(true)}>
                清空队列（{pending}）
              </Button>
            ) : null}
            <Button variant="ghost" size="sm" icon={ArrowLeft} onClick={() => navigate(returnPath)}>
              {returnLabel}
            </Button>
          </div>
        }
      />

      <Card>
        <CardBody className="flex flex-col gap-3 sm:flex-row sm:items-center">
          <div className="min-w-0 flex-1">
            <p className="text-[11px] uppercase tracking-wide text-fg-subtle">来源</p>
            <p className="mt-1 flex items-center gap-1.5 truncate text-sm font-medium text-fg">
              {route.folder ? <FolderOpen className="h-3.5 w-3.5 text-fg-muted" /> : <Radio className="h-3.5 w-3.5 text-fg-muted" />}
              {route.folder ? route.folder.title : route.source?.title ?? "单频道"}
            </p>
            <p className="mt-0.5 text-xs text-fg-muted">{data.sources.length} 个频道</p>
          </div>
          <ArrowRight className="hidden h-4 w-4 shrink-0 text-fg-subtle sm:block" />
          <div className="min-w-0 flex-1">
            <p className="text-[11px] uppercase tracking-wide text-fg-subtle">账号</p>
            <p className="mt-1 truncate text-sm font-medium text-fg">{account?.display_name ?? `账号 ${route.account_id}`}</p>
            <p className="mt-0.5 text-xs text-fg-muted">
              {account?.is_premium ? "会员传输档" : "普通传输档"}
              {account?.paused ? " · 已暂停" : ""}
            </p>
          </div>
          <ArrowRight className="hidden h-4 w-4 shrink-0 text-fg-subtle sm:block" />
          <div className="min-w-0 flex-1">
            <p className="text-[11px] uppercase tracking-wide text-fg-subtle">目标</p>
            <p className="mt-1 truncate text-sm font-medium text-primary">{route.destination.title}</p>
            <p className="mt-0.5 text-xs text-fg-muted">
              {route.destination.username ? `@${route.destination.username}` : `#${route.destination.channel_id}`}
              {route.destination.slowmode_seconds ? ` · 慢速 ${route.destination.slowmode_seconds}s` : ""}
            </p>
          </div>
        </CardBody>
      </Card>

      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <StatCard
          label="24 小时已发送"
          value={fmtNumber(route.stats?.sent_24h ?? 0)}
          icon={ListChecks}
          tone="success"
          spark={(data.series ?? []).map((point) => point.sent)}
        />
        <StatCard
          label="24 小时失败"
          value={fmtNumber(route.stats?.failed_24h ?? 0)}
          icon={TriangleAlert}
          tone={(route.stats?.failed_24h ?? 0) > 0 ? "danger" : "neutral"}
          spark={(data.series ?? []).map((point) => point.failed)}
        />
        <StatCard
          label="排队中"
          value={fmtNumber(pending)}
          icon={Gauge}
          tone={pending > 8 ? "warn" : "neutral"}
          hint={pending ? `最后投递 ${fmtAgo(route.last_delivery_at)}` : "队列已清空"}
        />
        <StatCard
          label="评论区投递"
          value={fmtNumber(data.threads.pending + data.threads.sending)}
          icon={MessagesSquare}
          tone="primary"
          hint={data.threads.sending ? `${data.threads.sending} 条正在发` : "没有在发的"}
        />
      </div>

      <div className="grid gap-4 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader title="24 小时流量" description="每小时的成功与失败条数" icon={Gauge} />
          <CardBody>
            <AreaChart
              data={series}
              series={[
                { key: "sent", label: "已发送", color: CHART_COLORS[2] },
                { key: "failed", label: "失败", color: CHART_COLORS[4] },
              ]}
              height={220}
              unit="条"
            />
          </CardBody>
        </Card>
        <Card>
          <CardHeader title="投递策略" description="最近 24 小时实际用到的路径" />
          <CardBody className="space-y-3">
            {(["forward", "copy", "reupload"] as const).map((key) => (
              <div key={key}>
                <div className="flex items-center justify-between text-xs">
                  <span className="text-fg-muted">{MODE_LABEL[key]}</span>
                  <span className="tabular-nums text-fg">{fmtNumber(counts[key])}</span>
                </div>
                <ProgressBar className="mt-1.5" value={(counts[key] / totalStrategies) * 100} tone={key === "reupload" ? "warn" : "primary"} />
              </div>
            ))}
            <p className="pt-1 text-[11px] leading-relaxed text-fg-muted">
              禁转发的频道只能重新上传，所以「重新上传」多不代表出错。
            </p>
          </CardBody>
        </Card>
      </div>

      <Card>
        <CardHeader
          title="来源健康"
          description="落后是频道最新消息与已处理游标之间的差"
          actions={<Badge tone="neutral">{data.sources.length}</Badge>}
        />
        <Table scrollable={data.sources.length > 12}>
          <thead>
            <tr>
              <Th>频道</Th>
              <Th>状态</Th>
              <Th>落后</Th>
              <Th>最后同步</Th>
            </tr>
          </thead>
          <tbody>
            {data.sources.length === 0 ? (
              <tr>
                <td colSpan={4} className="px-3 py-8 text-center text-sm text-fg-muted">
                  这个分组里没有频道。
                </td>
              </tr>
            ) : (
              data.sources.map((source) => <SourceRow key={source.id} source={source} />)
            )}
          </tbody>
        </Table>
      </Card>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader
            title="最近投递"
            actions={
              <Link className="text-xs text-primary hover:underline" to={`/deliveries?route_id=${route.id}`}>
                全部记录
              </Link>
            }
          />
          <CardBody className="p-0">
            {data.recent.length === 0 ? (
              <EmptyState compact icon={CircleSlash} title="还没有投递" description="规则启用后，新消息会出现在这里。" />
            ) : (
              <Table>
                <thead>
                  <tr>
                    <Th>状态</Th>
                    <Th>策略</Th>
                    <Th>来源消息</Th>
                    <Th>时间</Th>
                  </tr>
                </thead>
                <tbody>
                  {data.recent.map((row) => (
                    <Tr key={row.id}>
                      <Td>
                        <Badge tone={statusTone(row.status)} dot={row.status === "sending"}>
                          {statusLabel(row)}
                        </Badge>
                      </Td>
                      <Td className="text-xs text-fg-muted">{MODE_LABEL[row.strategy] ?? row.strategy ?? "—"}</Td>
                      <Td className="text-xs text-fg-muted">#{row.src_msg_id ?? "—"}</Td>
                      <Td className="whitespace-nowrap text-xs text-fg-muted">{fmtShortDate(row.received_at)}</Td>
                    </Tr>
                  ))}
                </tbody>
              </Table>
            )}
          </CardBody>
        </Card>

        <Card>
          <CardHeader title="失败与暂停" description="最近 10 条失败的投递" />
          <CardBody className="p-0">
            {data.errors.length === 0 ? (
              <EmptyState compact icon={TriangleAlert} title="没有失败" description="这条规则最近的投递都成功了。" />
            ) : (
              <ul className="divide-y divide-line/70">
                {data.errors.map((row) => (
                  <li key={row.id} className="px-4 py-3">
                    <div className="flex items-start justify-between gap-2">
                      <p className="text-xs font-medium text-danger">{row.error || "未知错误"}</p>
                      <span className="shrink-0 text-[11px] text-fg-subtle">#{row.id}</span>
                    </div>
                    <p className="mt-1 text-[11px] text-fg-muted">{fmtShortDate(row.received_at)}</p>
                  </li>
                ))}
              </ul>
            )}
          </CardBody>
        </Card>
      </div>

      <ConfirmDialog
        open={purgeOpen}
        onClose={() => setPurgeOpen(false)}
        onConfirm={() => void purge()}
        title="清空这条规则的队列？"
        description={`「${route.destination.title}」已停用，队列里还压着 ${pending} 条没有发出的投递。清空后这些消息不会再补发，已投递的记录不受影响。`}
        confirmText="清空"
        loading={purging}
      />
    </div>
  );
}
