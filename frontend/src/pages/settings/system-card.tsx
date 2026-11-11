import { Download, HardDrive } from "lucide-react";
import { fmtAgo, fmtBytes, fmtDuration } from "../../lib/format";
import { Badge } from "../../components/ui/badge";
import { Button } from "../../components/ui/button";
import { Card, CardBody, CardHeader } from "../../components/ui/card";
import { Skeleton } from "../../components/ui/feedback";
import type { SystemInfo } from "../../types";

export function SystemCard({ system }: { system?: SystemInfo }) {
  return (
    <Card>
      <CardHeader
        icon={HardDrive}
        title="系统与备份"
        description="运行状态与数据库快照"
        actions={system ? <Badge tone="neutral">v{system.version}</Badge> : null}
      />
      <CardBody className="space-y-3">
        {system ? (
          <>
            <dl className="grid grid-cols-2 gap-x-3 gap-y-2 text-xs">
              <div>
                <dt className="text-fg-subtle">运行时长</dt>
                <dd className="mt-0.5 text-fg">{fmtDuration(system.uptime_seconds)}</dd>
              </div>
              <div>
                <dt className="text-fg-subtle">数据库大小</dt>
                <dd className="mt-0.5 text-fg">{fmtBytes(system.database.size_bytes)}</dd>
              </div>
              <div>
                <dt className="text-fg-subtle">磁盘剩余</dt>
                <dd className="mt-0.5 text-fg">{fmtBytes(system.disk.free_bytes)}</dd>
              </div>
              <div>
                <dt className="text-fg-subtle">排队中</dt>
                <dd className="mt-0.5 text-fg">{system.counts.pending}</dd>
              </div>
            </dl>
            <p className="font-mono text-[11px] text-fg-subtle">
              {system.instance.owner || "未加锁"} · Python {system.python}
            </p>
            <p className="text-[11px] text-fg-subtle">
              {system.maintenance.last_run
                ? "上次清理 " + fmtAgo(system.maintenance.last_run)
                : "清理任务尚未运行"}
              {" · 上次删除 " +
                Object.values(system.maintenance.removed ?? {}).reduce((sum, value) => sum + value, 0) +
                " 条历史记录"}
            </p>
            <Button
              variant="secondary"
              icon={Download}
              onClick={() => {
                window.location.href = "/api/system/backup";
              }}
            >
              下载数据库备份
            </Button>
            <p className="text-[11px] leading-relaxed text-fg-subtle">
              备份走 SQLite 在线备份接口，不用停机。恢复时把文件放回 data 目录并重启容器。
            </p>
          </>
        ) : (
          <Skeleton className="h-20 w-full" />
        )}
      </CardBody>
    </Card>
  );
}
