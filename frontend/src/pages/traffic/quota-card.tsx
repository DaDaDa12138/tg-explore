import { Settings2, Target } from "lucide-react";
import { fmtAgo, fmtBytes, fmtPercent } from "../../lib/format";
import { Badge } from "../../components/ui/badge";
import { Button } from "../../components/ui/button";
import { Card, CardBody } from "../../components/ui/card";
import { ProgressBar } from "../../components/ui/progress";
import type { TrafficOverview } from "../../types";
import { DIRECTION_LABEL, quotaTone } from "./shared";

function paceDays(days: number): string {
  return days < 1 ? "不到一天" : Math.round(days) + " 天";
}

function paceDate(iso: string | null): string {
  return iso ? new Date(iso).toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" }) : "";
}

export function QuotaCard({
  data,
  onSetQuota,
  onCalibrate,
}: {
  data: TrafficOverview;
  onSetQuota: () => void;
  onCalibrate: () => void;
}) {
  const { quota, cycle, host } = data;
  const projectTotal = data.totals.cycle.total;
  const tone = quotaTone(quota.ratio);
  const remaining = quota.bytes ? quota.bytes - quota.used : null;
  const pace = quota.forecast;
  const daysLeft = Math.max(0, Math.ceil((new Date(cycle.end).getTime() - Date.now()) / 86400000));

  return (
    <Card>
      <CardBody className="space-y-3">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <p className="text-xs font-medium uppercase tracking-wide text-fg-subtle">本周期已用</p>
            <p className="mt-1 flex flex-wrap items-baseline gap-2">
              <span className="text-2xl font-semibold tabular-nums text-fg">{fmtBytes(quota.used)}</span>
              <span className="text-sm text-fg-muted">/ {quota.bytes ? fmtBytes(quota.bytes) : "未设置配额"}</span>
              {quota.bytes ? (
                <Badge tone={tone}>{fmtPercent(quota.ratio * 100, 1)}</Badge>
              ) : (
                <Badge tone="neutral">只统计，不告警</Badge>
              )}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            <Badge tone={host.available ? "info" : "neutral"}>
              {host.available ? "宿主机口径" : "项目口径"}
            </Badge>
            <Badge tone="neutral">计费：{DIRECTION_LABEL[quota.direction]}</Badge>
            <Badge tone="neutral">
              每月 {cycle.reset_day} 日 0 点重置（{cycle.timezone}）
            </Badge>
            {quota.calibrated_at ? (
              <Badge tone="warn" title={"上次校准 " + fmtAgo(quota.calibrated_at)}>
                已校准
              </Badge>
            ) : null}
            {pace?.over ? <Badge tone="warn">预计超配额</Badge> : null}
          </div>
        </div>

        <ProgressBar value={quota.bytes ? quota.ratio * 100 : 0} tone={tone} height={10} />

        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-fg-muted">
          <span>
            {remaining === null
              ? "填写配额后这里会显示余量与告警阈值（80% 警告，100% 红色）"
              : remaining >= 0
                ? "剩余 " + fmtBytes(remaining) + (daysLeft > 0 ? "，距重置还有 " + daysLeft + " 天" : "，本周期即将结束")
                : "已超出 " + fmtBytes(-remaining) + "，核对口径或调整配额"}
          </span>
          <span className="tabular-nums">
            {cycle.start.slice(0, 10)} → {cycle.end.slice(0, 10)}
          </span>
        </div>

        {pace ? (
          <p className={"text-xs leading-relaxed " + (pace.over ? "text-warn" : "text-fg-muted")}>
            {"按当前速度每天 " +
              fmtBytes(pace.per_day) +
              "，本周期" +
              (pace.over ? "会走到 " : "预计用 ") +
              fmtBytes(pace.projected) +
              (pace.over
                ? "，超出配额 " +
                  fmtBytes(pace.projected - quota.bytes) +
                  (pace.days_left === null
                    ? ""
                    : "；约 " + paceDays(pace.days_left) + " 后见底（" + paceDate(pace.exhausts_at) + "）")
                : "，还剩 " + fmtBytes(Math.max(0, quota.bytes - pace.projected)) + " 余量")}
          </p>
        ) : quota.bytes ? (
          <p className="text-xs text-fg-subtle">
            本周期刚开始（不足 6 小时），跑够半天再给预测，否则一次相册下载就能把「几天用完」算得很离谱。
          </p>
        ) : null}

        {!host.available ? (
          <p className="rounded-control bg-warn/10 px-3 py-2 text-xs leading-relaxed text-warn">
            还没有接入宿主机采集，配额只算本项目搬运的字节，会比厂商面板少（同一台机器上别的软件不计入）。
            在宿主机上安装 scripts/host-traffic.sh 的 cron 任务后即可看到全机口径。
          </p>
        ) : host.stale ? (
          <p className="rounded-control bg-warn/10 px-3 py-2 text-xs text-warn">
            宿主机采集已经 {fmtAgo(host.last_sample_at)}没有上报，下面的宿主机数字可能滞后。
          </p>
        ) : host.cycle.total < projectTotal ? (
          <p className="rounded-control bg-surface-2 px-3 py-2 text-xs leading-relaxed text-fg-muted">
            宿主机是从装好采集脚本那一刻开始计数的，本周期更早的字节没有进入全机口径，所以「本周期已用」会暂时小于项目口径；
            下一个计费周期起两者就一致了。要按厂商面板校正，用「手动校准」。
          </p>
        ) : null}

        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="secondary" icon={Settings2} onClick={onSetQuota}>
            设置配额
          </Button>
          <Button size="sm" variant="ghost" icon={Target} onClick={onCalibrate}>
            手动校准
          </Button>
        </div>
      </CardBody>
    </Card>
  );
}
