import { Server } from "lucide-react";
import { fmtAgo, fmtBytes } from "../../lib/format";
import { Badge } from "../../components/ui/badge";
import { Card, CardBody, CardHeader } from "../../components/ui/card";
import { EmptyState } from "../../components/ui/feedback";
import type { TrafficOverview } from "../../types";

export function HostCard({ host }: { host: TrafficOverview["host"] }) {
  return (
    <Card>
      <CardHeader
        title="宿主机"
        description="网卡累计计数由宿主机上的 cron 每 5 分钟上报一次，包含这台机器上所有软件"
        actions={host.available ? <Badge tone={host.stale ? "warn" : "success"} dot>{host.stale ? "已滞后" : "采集中"}</Badge> : undefined}
      />
      <CardBody>
        {host.available ? (
          <div className="space-y-3">
            <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
              <div>
                <p className="text-xs text-fg-subtle">本周期合计</p>
                <p className="text-lg font-semibold tabular-nums">{fmtBytes(host.cycle.total)}</p>
              </div>
              <div>
                <p className="text-xs text-fg-subtle">本周期下载 / 上传</p>
                <p className="text-lg font-semibold tabular-nums">
                  {fmtBytes(host.cycle.down)} / {fmtBytes(host.cycle.up)}
                </p>
              </div>
              <div>
                <p className="text-xs text-fg-subtle">接口</p>
                <p className="text-lg font-semibold">{host.iface || "—"}</p>
              </div>
              <div>
                <p className="text-xs text-fg-subtle">最近一次上报</p>
                <p className="text-lg font-semibold">{fmtAgo(host.last_sample_at)}</p>
              </div>
            </div>
            <p className="text-xs text-fg-muted">
              开机以来累计 {fmtBytes(host.lifetime.total)}；校准偏移 {fmtBytes(host.cycle.offset)}。
              校准只影响本周期，样本本身从不改写。
            </p>
          </div>
        ) : (
          <EmptyState
            icon={Server}
            title="宿主机采集未接入"
            description="在宿主机上放一个 cron 任务读取 /sys/class/net 的累计计数并 POST 到 /api/traffic/host，配额就会按全机口径计算。安装步骤见 docs/deploy.md 的「宿主机流量采集」。"
          />
        )}
      </CardBody>
    </Card>
  );
}
