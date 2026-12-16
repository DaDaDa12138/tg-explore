import { useMemo } from "react";
import { Link } from "react-router";
import {
  Activity,
  ArrowDownToLine,
  ArrowUpRight,
  CheckCircle2,
  Gauge,
  HardDrive,
  Radio,
  Send,
  Timer,
  TriangleAlert,
  UserRound,
} from "lucide-react";
import { fmtAgo, fmtDate } from "../lib/format";
import { useAccount } from "../providers/account-provider";
import { useEventStream } from "../providers/event-stream";
import { useStats, useTraffic } from "../data/queries";
import { Badge, StatusDot, type Tone } from "../components/ui/badge";
import { Card, CardBody, CardHeader } from "../components/ui/card";
import { EmptyState, SkeletonList, Spinner } from "../components/ui/feedback";
import { PageHeader } from "../components/ui/page-header";
import { ProgressBar } from "../components/ui/progress";
import { StatCard } from "../components/ui/stat";
import { Table, Td, Th, Tr } from "../components/ui/table";
import { RuntimeFlowCard } from "../components/runtime-flow-card";
import { AreaChart } from "../components/charts/area-chart";
import { CHART_COLORS } from "../components/charts/colors";
import { Donut } from "../components/charts/donut";
import { fmtBytes, fmtDuration, fmtNumber, fmtSpeed } from "../lib/format";
import type { Delivery } from "../types";

const STATUS_LABEL: Record<string, string> = {
  sent: "已发送",
  pending: "待投递",
  sending: "发送中",
  failed: "失败",
  skipped: "已跳过",
};

const STATUS_TONE: Record<string, Tone> = {
  sent: "success",
  pending: "info",
  sending: "info",
  failed: "danger",
  skipped: "warn",
};

const EVENT_LABEL: Record<string, string> = {
  account: "账号",
  queued: "入队",
  delivered: "已投递",
  failed: "失败",
  flood: "限流",
  folders: "分组同步",
  destinations: "目标同步",
};

/** Turn a websocket event into a sentence a human can read at a glance. */
function describeEvent(event: Record<string, unknown>): string {
  switch (event.type) {
    case "account":
      return event.status === "online" ? "账号已上线，开始接收消息" : `账号状态：${String(event.status ?? "未知")}`;
    case "queued":
      return `${String(event.source ?? "来源频道")}：${Number(event.created ?? 0)} 条新消息进入队列`;
    case "delivered":
      return `${String(event.destination ?? "目标频道")}：${Number(event.count ?? 1)} 条已发送（${
        event.strategy === "forward" ? "转发" : event.strategy === "copy" ? "复制" : "重传"
      }）`;
    case "failed":
      return `${String(event.destination ?? "目标频道")}：${String(event.code ?? "发送失败")}${
        event.status === "pending" ? `，${Number(event.retry_in ?? 0)} 秒后重试` : "，已停止重试"
      }`;
    case "flood":
      return `Telegram 限流，暂停 ${Number(event.seconds ?? 0)} 秒`;
    case "folders":
      return `同步了 ${Number(event.folders ?? 0)} 个分组，新增 ${Number(event.added ?? 0)} 个频道`;
    case "destinations":
      return `发现 ${Number(event.total ?? 0)} 个可发帖频道，新增 ${Number(event.added ?? 0)}，失去发帖权 ${
        Number(event.lost ?? 0)
      }`;
    default: {
      const detail = Object.entries(event)
        .filter(([key]) => !["type", "ts", "account_id"].includes(key))
        .map(([key, value]) => `${key}=${String(value)}`)
        .join(" · ");
      return detail || "—";
    }
  }
}

const LINK_BUTTON =
  "inline-flex h-9 items-center justify-center gap-2 rounded-control border border-line bg-surface px-3.5 text-sm font-medium text-fg transition hover:bg-surface-2";

export default function Dashboard() {
  const { selectedId, accounts } = useAccount();
  const stats = useStats(selectedId);
  const { events, transfers, speed, status } = useEventStream();

  // Progress events arrive for every account; the card only shows the selected one.
  const mine = useMemo(
    () =>
      transfers.filter(
        (item) => item.accountId === undefined || item.accountId === null || item.accountId === selectedId
      ),
    [transfers, selectedId]
  );

  const traffic = useTraffic(30);
  const data = stats.data;
  const series = useMemo(
    () => (data?.series ?? []).map((point) => ({ label: point.hour, values: { sent: point.sent, failed: point.failed } })),
    [data?.series]
  );

  const successRate = data?.success_rate_24h;
  const donut = useMemo(() => {
    if (successRate === null || successRate === undefined) return [];
    const sent = Math.round(successRate * 100);
    return [
      { label: "成功", value: sent, color: "hsl(var(--success))" },
      { label: "失败", value: Math.max(0, 100 - sent), color: "hsl(var(--danger))" },
    ];
  }, [successRate]);

  const latencyHint = useMemo(() => {
    if (!data || data.median_latency_seconds === null) return "从来源发出到目标可见";
    const parts = ["p95 " + fmtDuration(data.p95_latency_seconds)];
    if (data.transfer_median_seconds !== null && data.transfer_median_seconds !== undefined) {
      parts.push("传输 " + fmtDuration(data.transfer_median_seconds));
    }
    if (data.queue_median_seconds) {
      parts.push("排队 " + fmtDuration(data.queue_median_seconds));
    }
    return parts.join(" · ");
  }, [data]);

  if (!accounts.length) {
    return (
      <div className="space-y-4">
        <PageHeader title="概览" description="还没有绑定 Telegram 账号" />
        <Card>
          <EmptyState
            icon={UserRound}
            title="先添加一个账号"
            description="登录你的 Telegram 账号后即可选择频道分组并建立转发规则。"
            action={
              <Link to="/accounts" className={LINK_BUTTON}>
                去添加账号 <ArrowUpRight className="h-4 w-4" />
              </Link>
            }
          />
        </Card>
      </div>
    );
  }

  const queue = data?.queue;
  const selectedAccount = accounts.find((item) => item.id === selectedId) ?? accounts[0];
  const nextActions: Array<{ key: string; title: string; detail: string; to: string; cta: string }> = [];
  if (selectedAccount && (selectedAccount.paused || selectedAccount.status !== "online")) {
    nextActions.push({
      key: "account",
      title: selectedAccount.paused ? "账号已暂停" : `账号${selectedAccount.status === "flood" ? "被限流" : "未在线"}`,
      detail: selectedAccount.last_error?.trim() || "检查登录状态或重新连接后再继续投递。",
      to: "/accounts",
      cta: "查看账号",
    });
  }
  if ((data?.failed_24h ?? 0) > 0) {
    nextActions.push({
      key: "failed",
      title: `24 小时有 ${fmtNumber(data?.failed_24h ?? 0)} 条投递失败`,
      detail: "打开失败记录查看原因，确认后可重试；这里不会自动重发。",
      to: "/deliveries?status=failed",
      cta: "查看失败",
    });
  } else if ((queue?.pending ?? 0) > 0) {
    nextActions.push({
      key: "pending",
      title: `当前有 ${fmtNumber(queue?.pending ?? 0)} 条待投递`,
      detail: "队列正在按规则处理；打开投递记录可查看排队与重试状态。",
      to: "/deliveries?status=pending",
      cta: "查看队列",
    });
  }

  return (
    <div className="space-y-4">
      <PageHeader
        title="概览"
        description="实时队列、24 小时吞吐与最近投递"
        actions={
          <>
            <StatusDot tone={status === "open" ? "success" : status === "connecting" ? "warn" : "danger"} pulse={status === "open"} label={status === "open" ? "实时连接" : status === "connecting" ? "连接中" : "已断开"} />
            {speed > 0 ? (
              <Badge tone="primary" dot>
                {fmtSpeed(speed)}
              </Badge>
            ) : null}
            <Link to="/routes" className={LINK_BUTTON}>
              管理转发规则 <ArrowUpRight className="h-4 w-4" />
            </Link>
          </>
        }
      />

      {nextActions.length ? (
        <Card data-testid="next-actions">
          <CardHeader
            icon={TriangleAlert}
            title="需要处理"
            description="只显示当前数据里可核实的下一步，不会自动执行"
          />
          <CardBody className="divide-y divide-line/60 p-0">
            {nextActions.slice(0, 2).map((item) => (
              <div key={item.key} className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-3 text-sm">
                <div className="min-w-0 flex-1">
                  <p className="font-medium text-fg">{item.title}</p>
                  <p className="mt-0.5 line-clamp-2 text-xs text-fg-muted">{item.detail}</p>
                </div>
                <Link to={item.to} className="shrink-0 text-primary hover:underline">
                  {item.cta} <ArrowUpRight className="inline h-3.5 w-3.5" aria-hidden />
                </Link>
              </div>
            ))}
          </CardBody>
        </Card>
      ) : null}

      <RuntimeFlowCard />

      {traffic.data?.quota && traffic.data.quota.bytes > 0 && traffic.data.quota.ratio >= 0.9 ? (
        <div
          className={
            "flex flex-wrap items-center gap-x-3 gap-y-1 rounded-card border px-3.5 py-2.5 text-sm " +
            (traffic.data.quota.ratio >= 1 ? "border-danger/40 bg-danger/5" : "border-warn/40 bg-warn/5")
          }
        >
          <TriangleAlert
            className={"h-4 w-4 shrink-0 " + (traffic.data.quota.ratio >= 1 ? "text-danger" : "text-warn")}
            aria-hidden
          />
          <span className="text-fg">
            本计费周期已用 {fmtBytes(traffic.data.quota.used)} / {fmtBytes(traffic.data.quota.bytes)}（
            {Math.round(traffic.data.quota.ratio * 100)}%）
          </span>
          <span className="text-fg-muted">
            {traffic.data.quota.ratio >= 1
              ? "已经超出额度，去流量统计里核对口径、校准或调高配额"
              : "流量快用完了，去流量统计里核对口径或调整配额"}
          </span>
          <Link to="/traffic" className="ml-auto shrink-0 text-primary hover:underline">
            查看流量统计
          </Link>
        </div>
      ) : null}

      {traffic.data?.disk && traffic.data.disk.volume.percent >= traffic.data.disk.thresholds.warn ? (
        <div
          className={
            "flex flex-wrap items-center gap-x-3 gap-y-1 rounded-card border px-3.5 py-2.5 text-sm " +
            (traffic.data.disk.volume.percent >= traffic.data.disk.thresholds.danger
              ? "border-danger/40 bg-danger/5"
              : "border-warn/40 bg-warn/5")
          }
        >
          <HardDrive
            className={
              "h-4 w-4 shrink-0 " +
              (traffic.data.disk.volume.percent >= traffic.data.disk.thresholds.danger
                ? "text-danger"
                : "text-warn")
            }
            aria-hidden
          />
          <span className="text-fg">
            数据盘已用 {fmtBytes(traffic.data.disk.volume.used)} / {fmtBytes(traffic.data.disk.volume.total)}（
            {Math.round(traffic.data.disk.volume.percent * 100)}%）
          </span>
          <span className="text-fg-muted">
            {traffic.data.disk.volume.percent >= traffic.data.disk.thresholds.danger
              ? "空间快满了，先去流量统计里看占用分布，再清理宿主机的镜像与构建缓存"
              : "空间开始紧张，去流量统计里看是数据库、缩略图还是宿主机 Docker 占的"}
          </span>
          <Link to="/traffic" className="ml-auto shrink-0 text-primary hover:underline">
            查看硬盘占用
          </Link>
        </div>
      ) : null}

      <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
        <StatCard
          label="待投递"
          value={fmtNumber(queue?.pending ?? 0)}
          hint={`发送中 ${queue?.sending ?? 0} 条`}
          icon={Send}
          tone="info"
        />
        <StatCard
          label="24 小时成功"
          value={fmtNumber(data?.sent_24h ?? 0)}
          hint={`累计 ${fmtNumber(queue?.sent ?? 0)} 条`}
          icon={CheckCircle2}
          tone="success"
        />
        <StatCard
          label="24 小时失败"
          value={fmtNumber(data?.failed_24h ?? 0)}
          hint={data?.failed_24h ? "可在投递记录里批量重试" : "没有失败"}
          icon={TriangleAlert}
          tone={data?.failed_24h ? "danger" : "neutral"}
        />
        <StatCard
          label="投递延迟"
          value={fmtDuration(data?.median_latency_seconds ?? null)}
          hint={latencyHint}
          icon={Timer}
          tone="warn"
        />
      </div>

      {mine.length > 0 ? (
        <Card>
          <CardHeader
            icon={ArrowDownToLine}
            title="正在传输"
            description="大文件的下载与上传，约每秒刷新"
            actions={<Badge tone="primary">{fmtSpeed(speed)}</Badge>}
          />
          <CardBody className="space-y-2.5">
            {mine.map((item) => (
              <div key={item.label}>
                <div className="flex items-center justify-between text-xs">
                  <span className="truncate text-fg">{item.label}</span>
                  <span className="ml-3 shrink-0 font-mono text-[11px] text-fg-muted">
                    {item.percent}%{item.total ? ` · ${fmtBytes(item.total)}` : ""}
                  </span>
                </div>
                <ProgressBar className="mt-1" value={item.percent} />
              </div>
            ))}
          </CardBody>
        </Card>
      ) : null}

      <div className="grid gap-4 xl:grid-cols-3">
        <Card className="xl:col-span-2">
          <CardHeader
            icon={Activity}
            title="24 小时投递量"
            description="每小时的成功与失败条数"
            actions={
              <div className="flex items-center gap-3 text-[11px] text-fg-muted">
                <span className="flex items-center gap-1">
                  <span className="h-2 w-2 rounded-xs bg-chart-1" /> 成功
                </span>
                <span className="flex items-center gap-1">
                  <span className="h-2 w-2 rounded-xs bg-danger" /> 失败
                </span>
              </div>
            }
          />
          <CardBody>
            {stats.isLoading ? (
              <SkeletonList rows={3} />
            ) : (
              <AreaChart
                data={series}
                series={[
                  { key: "sent", label: "已发送", color: CHART_COLORS[2] },
                  { key: "failed", label: "失败", color: CHART_COLORS[4] },
                ]}
                height={240}
                unit="条"
              />
            )}
          </CardBody>
        </Card>

        <Card>
          <CardHeader icon={Gauge} title="成功率" description="最近 24 小时" />
          <CardBody className="flex flex-col items-center gap-3">
            <Donut
              segments={donut}
              centerValue={successRate != null ? `${Math.round(successRate * 100)}%` : "—"}
              centerLabel="成功"
            />
            <dl className="w-full space-y-1.5 text-xs">
              {[
                ["已发送", fmtNumber(data?.sent_24h ?? 0)],
                ["失败", fmtNumber(data?.failed_24h ?? 0)],
                ["排队中", fmtNumber((queue?.pending ?? 0) + (queue?.sending ?? 0))],
                ["跳过", fmtNumber(queue?.skipped ?? 0)],
              ].map(([label, value]) => (
                <div key={label} className="flex items-center justify-between border-b border-line/60 pb-1 last:border-0">
                  <dt className="text-fg-muted">{label}</dt>
                  <dd className="font-medium tabular-nums text-fg">{value}</dd>
                </div>
              ))}
            </dl>
          </CardBody>
        </Card>
      </div>

      <div className="grid gap-4 xl:grid-cols-3">
        <Card className="min-w-0 xl:col-span-2">
          <CardHeader
            icon={Send}
            title="最近投递"
            actions={
              <Link to="/deliveries" className="text-xs text-primary hover:underline">
                查看全部
              </Link>
            }
          />
          <CardBody className="p-0">
            {stats.isLoading ? (
              <div className="p-4">
                <SkeletonList rows={4} />
              </div>
            ) : data?.recent?.length ? (
              <Table>
                <thead>
                  <tr>
                    <Th>来源</Th>
                    <Th>目标</Th>
                    <Th>状态</Th>
                    <Th>时间</Th>
                  </tr>
                </thead>
                <tbody>
                  {data.recent.slice(0, 8).map((row: Delivery) => (
                    <Tr key={row.id}>
                      <Td className="max-w-[160px] truncate">{row.source_title || "—"}</Td>
                      <Td className="max-w-[160px] truncate text-fg-muted">{row.destination_title || "—"}</Td>
                      <Td>
                        <Badge tone={STATUS_TONE[row.status] ?? "neutral"} dot>
                          {STATUS_LABEL[row.status] ?? row.status}
                        </Badge>
                      </Td>
                      <Td className="whitespace-nowrap text-fg-muted">{fmtAgo(row.sent_at ?? row.received_at)}</Td>
                    </Tr>
                  ))}
                </tbody>
              </Table>
            ) : (
              <EmptyState
                icon={Radio}
                title="还没有投递记录"
                description="创建转发规则后，新消息会自动出现在这里。"
              />
            )}
          </CardBody>
        </Card>

        <Card className="min-w-0">
          <CardHeader icon={Activity} title="实时事件" description="最近 150 条" />
          <CardBody className="p-0">
            <div className="max-h-[360px] space-y-1.5 overflow-y-auto p-3 scrollbar-thin">
              {!events.length ? (
                <p className="py-6 text-center text-xs text-fg-subtle">等待事件…</p>
              ) : (
                events
                  .filter((event) => event.type !== "progress")
                  // The socket carries every account; this page only speaks about one.
                  .filter(
                    (event) =>
                      event.account_id === undefined ||
                      event.account_id === null ||
                      event.account_id === selectedId
                  )
                  .slice(0, 60)
                  .map((event) => (
                    <div
                      key={event.seq ?? `${String(event.ts ?? "")}-${String(event.type)}`}
                      className="rounded-control border border-line bg-surface-2/40 px-2 py-1.5"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-[11px] font-medium text-primary">
                          {EVENT_LABEL[String(event.type)] ?? String(event.type)}
                        </span>
                        <span className="text-[10px] text-fg-subtle">{fmtDate(String(event.ts ?? ""))}</span>
                      </div>
                      <p className="mt-0.5 text-[11px] leading-relaxed text-fg-muted">{describeEvent(event)}</p>
                    </div>
                  ))
              )}
            </div>
          </CardBody>
        </Card>
      </div>

      {data?.per_destination?.length ? (
        <Card>
          <CardHeader icon={Radio} title="按目标频道" description="各目标的队列与历史计数" />
          <CardBody className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
            {data.per_destination.map((item) => (
              <div
                key={`${item.account_id ?? 0}:${item.channel_id}`}
                className="flex items-center justify-between gap-2 rounded-control border border-line px-3 py-2 text-xs"
              >
                <span className="truncate text-fg">{item.title}</span>
                <span className="flex shrink-0 gap-2 text-[11px]">
                  <span className="text-info">{item.pending ?? 0} 待发</span>
                  <span className="text-success">{item.sent ?? 0} 成功</span>
                  {item.failed ? <span className="text-danger">{item.failed} 失败</span> : null}
                </span>
              </div>
            ))}
          </CardBody>
        </Card>
      ) : null}

      {stats.isFetching && !stats.isLoading ? (
        <p className="flex items-center justify-center gap-2 text-[11px] text-fg-subtle">
          <Spinner className="h-3 w-3" /> 正在刷新
        </p>
      ) : null}
    </div>
  );
}
