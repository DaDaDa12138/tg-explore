import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Archive, Download, RefreshCw, Trash2 } from "lucide-react";
import { api, errorMessage } from "../../api";
import { fmtAgo, fmtBytes, fmtDuration } from "../../lib/format";
import { Badge } from "../../components/ui/badge";
import { Button } from "../../components/ui/button";
import { Card, CardBody, CardHeader } from "../../components/ui/card";
import { Skeleton } from "../../components/ui/feedback";
import { toast } from "../../components/ui/toast";
import type { BackupCreateResult, BackupDeleteResult, BackupList } from "../../types";

function backupCadence(seconds: number): string {
  if (seconds >= 86400) {
    const days = Math.round(seconds / 86400);
    return days === 1 ? "每天" : "每 " + days + " 天";
  }
  return "每 " + fmtDuration(seconds);
}

export function BackupCard({ backupList }: { backupList?: BackupList }) {
  const queryClient = useQueryClient();

  const runBackup = useMutation({
    mutationFn: () => api<BackupCreateResult>("/api/system/backups", { method: "POST", timeoutMs: 120_000 }),
    onSuccess: async (payload) => {
      toast.success("备份完成", { description: payload.file.name });
      await queryClient.invalidateQueries({ queryKey: ["backups"] });
      await queryClient.invalidateQueries({ queryKey: ["system-info"] });
    },
    onError: (err) => toast.error("备份失败", { description: errorMessage(err) }),
  });

  const dropBackup = useMutation({
    mutationFn: (name: string) => api<BackupDeleteResult>("/api/system/backups/" + encodeURIComponent(name), { method: "DELETE" }),
    onSuccess: async () => {
      toast.success("已删除备份");
      await queryClient.invalidateQueries({ queryKey: ["backups"] });
    },
    onError: (err) => toast.error("删除失败", { description: errorMessage(err) }),
  });

  return (
    <Card>
      <CardHeader
        icon={Archive}
        title="自动备份"
        description={
          backupList
            ? backupList.enabled
              ? backupCadence(backupList.interval) + "一份，保留最近 " + backupList.keep + " 份"
              : "已关闭（BACKUP_INTERVAL=0）"
            : undefined
        }
        actions={
          backupList ? (
            <Badge tone={backupList.state.last_error ? "warn" : "neutral"}>
              {backupList.items.length} / {backupList.keep}
            </Badge>
          ) : null
        }
      />
      <CardBody className="space-y-3">
        {backupList ? (
          <>
            <dl className="grid grid-cols-3 gap-2 text-xs">
              <div>
                <dt className="text-fg-subtle">上次备份</dt>
                <dd className="mt-0.5 text-fg">
                  {backupList.state.last_run ? fmtAgo(backupList.state.last_run) : "尚未运行"}
                </dd>
              </div>
              <div>
                <dt className="text-fg-subtle">占用</dt>
                <dd className="mt-0.5 text-fg">{fmtBytes(backupList.total_bytes)}</dd>
              </div>
              <div>
                <dt className="text-fg-subtle">目录</dt>
                <dd className="mt-0.5 truncate font-mono text-[11px] text-fg">{backupList.folder}</dd>
              </div>
            </dl>
            {backupList.state.last_error ? (
              <p className="text-xs leading-relaxed text-danger">上次备份失败：{backupList.state.last_error}</p>
            ) : null}
            <div className="flex flex-wrap gap-2">
              <Button icon={RefreshCw} loading={runBackup.isPending} onClick={() => runBackup.mutate()}>
                立即备份
              </Button>
              {backupList.items.length ? (
                <Button
                  variant="secondary"
                  icon={Download}
                  onClick={() => {
                    window.location.href = "/api/system/backups/" + backupList.items[0].name;
                  }}
                >
                  下载最新
                </Button>
              ) : null}
            </div>
            {backupList.items.length ? (
              <ul className="divide-y divide-line rounded-control border border-line">
                {backupList.items.map((item) => (
                  <li key={item.name} className="flex items-center justify-between gap-2 px-3 py-2">
                    <div className="min-w-0">
                      <p className="truncate font-mono text-[11px] text-fg">{item.name}</p>
                      <p className="text-[11px] text-fg-subtle">
                        {fmtAgo(item.at)} · {fmtBytes(item.bytes)}
                      </p>
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      <Button
                        size="icon-sm"
                        variant="ghost"
                        icon={Download}
                        aria-label={"下载 " + item.name}
                        onClick={() => {
                          window.location.href = "/api/system/backups/" + item.name;
                        }}
                      />
                      <Button
                        size="icon-sm"
                        variant="ghost"
                        icon={Trash2}
                        aria-label={"删除 " + item.name}
                        loading={dropBackup.isPending && dropBackup.variables === item.name}
                        onClick={() => dropBackup.mutate(item.name)}
                      />
                    </div>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="text-[11px] leading-relaxed text-fg-subtle">
                还没有自动备份文件；启用后第一份会在启动几分钟后写入 data/backups。
              </p>
            )}
            <p className="text-[11px] leading-relaxed text-fg-subtle">
              备份走 SQLite 在线备份接口，不用停机；只轮转自动备份，超出保留份数的旧文件会被删除。
              部署前的一致性备份（<code className="font-mono">tgcopy-pre-deploy-*.db</code>）由运维脚本单独保留，不在此列表。
            </p>
          </>
        ) : (
          <Skeleton className="h-20 w-full" />
        )}
      </CardBody>
    </Card>
  );
}
