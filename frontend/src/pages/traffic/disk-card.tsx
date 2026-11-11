import { HardDrive } from "lucide-react";
import { fmtAgo, fmtBytes, fmtNumber, fmtPercent } from "../../lib/format";
import { Badge, type Tone } from "../../components/ui/badge";
import { Card, CardBody, CardHeader } from "../../components/ui/card";
import { ProgressBar } from "../../components/ui/progress";
import { Table, Td, Th, Tr } from "../../components/ui/table";
import type { DiskCategory, TrafficOverview } from "../../types";
import { DISK_LABEL, DISK_NOTE } from "./shared";

export function DiskCard({ disk }: { disk: TrafficOverview["disk"] }) {
  const diskTone: Tone = disk.volume.tone === "danger" ? "danger" : disk.volume.tone === "warn" ? "warn" : "success";
  const diskNote = (key: DiskCategory["key"]) =>
    key === "thumbs"
      ? DISK_NOTE[key] + "，" + fmtNumber(disk.retention.thumbs_days) + " 天后自动清理"
      : DISK_NOTE[key];

  return (
    <Card className="min-w-0">
      <CardHeader
        icon={HardDrive}
        title="硬盘"
        description="数据卷所在的文件系统（容器里的 /data 就是宿主机上的盘）与本项目自己的占用"
        actions={
          <Badge tone={diskTone} dot>
            {disk.volume.tone === "danger" ? "空间告急" : disk.volume.tone === "warn" ? "注意容量" : "空间充足"}
          </Badge>
        }
      />
      <CardBody className="space-y-4">
        <div className="space-y-1.5">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <p className="text-sm font-medium tabular-nums">
              已用 {fmtBytes(disk.volume.used)} / {fmtBytes(disk.volume.total)}
            </p>
            <p className="text-sm tabular-nums text-fg-muted">
              剩余 {fmtBytes(disk.volume.free)}（已用 {fmtPercent(disk.volume.percent * 100, 1)}）
            </p>
          </div>
          <ProgressBar value={disk.volume.percent * 100} tone={diskTone} height={10} />
          <p className="text-xs text-fg-subtle">{disk.path}</p>
        </div>

        <div className="grid gap-3 sm:grid-cols-3">
          <div>
            <p className="text-xs text-fg-subtle">本项目占用</p>
            <p className="text-lg font-semibold tabular-nums">{fmtBytes(disk.project.bytes)}</p>
            <p className="text-xs text-fg-subtle">占这块盘的 {fmtPercent(disk.project.share * 100, 2)}</p>
          </div>
          <div>
            <p className="text-xs text-fg-subtle">文件数</p>
            <p className="text-lg font-semibold tabular-nums">{fmtNumber(disk.project.files)}</p>
            <p className="text-xs text-fg-subtle">
              {disk.project.errors ? disk.project.errors + " 个文件读不到" : "全部可读"}
            </p>
          </div>
          <div>
            <p className="text-xs text-fg-subtle">最老缩略图</p>
            <p className="text-lg font-semibold">
              {disk.thumbs.oldest_at ? fmtAgo(disk.thumbs.oldest_at) : "—"}
            </p>
            <p className="text-xs text-fg-subtle">保留 {fmtNumber(disk.retention.thumbs_days)} 天</p>
          </div>
        </div>

        <div className="overflow-x-auto">
          <Table>
            <thead>
              <tr>
                <Th>类别</Th>
                <Th className="text-right">占用</Th>
                <Th className="text-right">文件</Th>
                <Th className="hidden sm:table-cell">说明</Th>
              </tr>
            </thead>
            <tbody>
              {disk.project.categories.map((item) => (
                <Tr key={item.key}>
                  <Td>
                    <span className="whitespace-nowrap">{DISK_LABEL[item.key]}</span>
                    <span className="block text-xs text-fg-subtle sm:hidden">{diskNote(item.key)}</span>
                  </Td>
                  <Td className="whitespace-nowrap text-right tabular-nums">{fmtBytes(item.bytes)}</Td>
                  <Td className="whitespace-nowrap text-right tabular-nums">{fmtNumber(item.files)}</Td>
                  <Td className="hidden text-xs text-fg-muted sm:table-cell">{diskNote(item.key)}</Td>
                </Tr>
              ))}
            </tbody>
          </Table>
        </div>
        {disk.project.partial ? (
          <p className="text-xs text-warn">
            文件太多，这次只统计了前 {fmtNumber(disk.project.files)} 个，实际占用只会更大。
          </p>
        ) : null}

        <div className="rounded-control border border-line bg-surface-2/40 p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-sm font-medium">宿主机 Docker</p>
            <p className="text-xs text-fg-subtle">
              {disk.host.available && disk.host.docker
                ? "最近上报 " + fmtAgo(disk.host.last_sample_at)
                : "未上报"}
            </p>
          </div>
          {disk.host.docker ? (
            <>
              <div className="mt-2 grid gap-2 text-sm sm:grid-cols-4">
                <div>
                  <p className="text-xs text-fg-subtle">镜像</p>
                  <p className="font-semibold tabular-nums">{fmtBytes(disk.host.docker.images)}</p>
                </div>
                <div>
                  <p className="text-xs text-fg-subtle">其中可回收</p>
                  <p className="font-semibold tabular-nums text-warn">{fmtBytes(disk.host.docker.images_reclaimable)}</p>
                </div>
                <div>
                  <p className="text-xs text-fg-subtle">容器</p>
                  <p className="font-semibold tabular-nums">{fmtBytes(disk.host.docker.containers)}</p>
                </div>
                <div>
                  <p className="text-xs text-fg-subtle">构建缓存</p>
                  <p className="font-semibold tabular-nums">{fmtBytes(disk.host.docker.cache)}</p>
                </div>
              </div>
              <p className="mt-2 text-xs text-fg-muted">
                镜像与构建缓存通常是能回收的大头，在宿主机上执行
                <code className="mx-1 rounded-sm bg-surface-3 px-1 py-0.5">docker image prune -af</code>
                与
                <code className="mx-1 rounded-sm bg-surface-3 px-1 py-0.5">docker builder prune -f</code>
                即可；本项目自己的数据卷只有上面「本项目占用」那么多。
              </p>
            </>
          ) : (
            <p className="mt-2 text-xs text-fg-muted">
              宿主机采集脚本还没有上报 Docker 用量（脚本是旧版本，或这台机器上没有 Docker）。重新安装
              scripts/host-traffic.sh 后就会带上镜像、容器与构建缓存。
            </p>
          )}
        </div>
      </CardBody>
    </Card>
  );
}
