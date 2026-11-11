import { useMemo, useState } from "react";
import { ArrowDownToLine, ArrowUpFromLine, Gauge, Info, RefreshCw, Server } from "lucide-react";
import { errorMessage } from "../api";
import { useTraffic } from "../data/queries";
import { fmtBytes, fmtNumber } from "../lib/format";
import { useUrlState } from "../lib/use-url-state";
import { Button } from "../components/ui/button";
import { Card, CardBody, CardHeader } from "../components/ui/card";
import { ErrorState, SkeletonCard } from "../components/ui/feedback";
import { PageHeader } from "../components/ui/page-header";
import { StatCard } from "../components/ui/stat";
import { Tabs } from "../components/ui/tabs";
import { AreaChart } from "../components/charts/area-chart";
import { CHART_COLORS } from "../components/charts/colors";
import { CalibrateDialog, QuotaDialog } from "./traffic/quota-dialogs";
import { DiskCard } from "./traffic/disk-card";
import { HostCard } from "./traffic/host-card";
import { QuotaCard } from "./traffic/quota-card";
import { RANGES } from "./traffic/shared";
import { TrafficTable } from "./traffic/traffic-table";

export default function TrafficPage() {
  const [days, setDays] = useUrlState("days", "30");
  const [quotaOpen, setQuotaOpen] = useState(false);
  const [calibrateOpen, setCalibrateOpen] = useState(false);

  const query = useTraffic(Number(days));
  const data = query.data;

  const chart = useMemo(
    () =>
      (data?.series ?? []).map((point) => ({
        label: point.label,
        values: { down: point.down, up: point.up },
      })),
    [data?.series]
  );

  if (query.isLoading && !data) {
    return (
      <div className="space-y-4">
        <SkeletonCard />
        <SkeletonCard />
      </div>
    );
  }
  if (query.error || !data) {
    return <ErrorState message={errorMessage(query.error ?? new Error("没有拿到流量数据"))} onRetry={() => void query.refetch()} />;
  }

  const projectTotal = data.totals.cycle.total;

  return (
    <div className="space-y-4">
      <PageHeader
        title="流量统计"
        description="按账号、按规则、按小时统计本项目搬运的字节，并和宿主机网卡计数对照，用来盯住云厂商的月流量额度。"
        actions={
          <Button
            size="sm"
            variant="secondary"
            icon={RefreshCw}
            loading={query.isFetching}
            onClick={() => void query.refetch()}
          >
            刷新
          </Button>
        }
      />

      <QuotaCard data={data} onSetQuota={() => setQuotaOpen(true)} onCalibrate={() => setCalibrateOpen(true)} />

      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <StatCard
          label="本周期合计"
          value={fmtBytes(projectTotal)}
          hint="本项目搬运的下载 + 上传"
          icon={Gauge}
        />
        <StatCard label="本周期下载" value={fmtBytes(data.totals.cycle.down)} hint="Telegram 下发的字节" icon={ArrowDownToLine} />
        <StatCard label="本周期上传" value={fmtBytes(data.totals.cycle.up)} hint="发往 Telegram 的字节" icon={ArrowUpFromLine} />
        <StatCard
          label="项目外流量"
          value={data.host.available && data.other > 0 ? fmtBytes(data.other) : "—"}
          hint={
            !data.host.available
              ? "接入宿主机采集后可见"
              : data.other > 0
                ? "同机其他软件的出入站"
                : "宿主机采样起点晚于本项目计量，暂时没有可比的部分"
          }
          icon={Server}
        />
      </div>

      <Card>
        <CardHeader
          title="流量曲线"
          description={"本项目搬运的下载与上传，共 " + fmtBytes(projectTotal) + "（本周期）"}
          actions={
            <Tabs
              items={RANGES}
              value={days}
              onChange={setDays}
              variant="segmented"
              aria-label="时间范围"
            />
          }
        />
        <CardBody>
          <AreaChart
            data={chart}
            series={[
              { key: "down", label: "下载", color: CHART_COLORS[0] },
              { key: "up", label: "上传", color: CHART_COLORS[1] },
            ]}
            height={240}
            format={(value) => fmtBytes(value)}
            emptyLabel="这段时间还没有流量"
          />
        </CardBody>
      </Card>

      <div className="grid gap-3 xl:grid-cols-2">
        <Card className="min-w-0">
          <CardHeader title="按账号" description="本周期各账号搬运的字节，合计即项目口径" />
          <CardBody className="px-0 py-0">
            <TrafficTable rows={data.accounts} empty="还没有账号产生流量" />
          </CardBody>
        </Card>
        <Card className="min-w-0">
          <CardHeader title="按规则" description="哪条规则最费流量；未归属的是缩略图、预览与测速" />
          <CardBody className="px-0 py-0">
            <TrafficTable rows={data.routes} empty="还没有规则产生流量" />
          </CardBody>
        </Card>
      </div>

      <HostCard host={data.host} />

      <DiskCard disk={data.disk} />

      <Card>
        <CardBody className="flex flex-wrap items-start gap-3 text-xs leading-relaxed text-fg-muted">
          <Info className="mt-0.5 h-4 w-4 shrink-0 text-fg-subtle" aria-hidden />
          <p className="max-w-4xl">
            这里是 Telegram 载荷字节（媒体与文本），不含 MTProto 与 TCP/IP 的封装开销，厂商面板通常高几个百分点。
            小时桶每 {fmtNumber(data.meter.flush_seconds)} 秒落盘一次，保留 {fmtNumber(data.meter.retention_days)} 天；
            当前还有 {fmtNumber(data.meter.pending)} 个桶在内存里等待写入。
            {data.quota.basis === "project" ? " 配额目前按项目口径计算，接上宿主机采集后会自动切到全机口径。" : ""}
          </p>
        </CardBody>
      </Card>

      <QuotaDialog open={quotaOpen} onClose={() => setQuotaOpen(false)} data={data} />
      <CalibrateDialog open={calibrateOpen} onClose={() => setCalibrateOpen(false)} host={data.host} />
    </div>
  );
}
