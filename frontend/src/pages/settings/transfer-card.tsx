import { Gauge } from "lucide-react";
import { Card, CardBody, CardHeader } from "../../components/ui/card";
import { Skeleton } from "../../components/ui/feedback";
import type { SettingsSummary } from "../../types";

const TRANSFER_LABELS: Record<keyof SettingsSummary["transfer"], { label: string; unit?: string; hint: string }> = {
  upload_streams: { label: "上传并发流", hint: "大文件分片并发上传，8 条约 5 MB/s" },
  download_streams: { label: "下载并发流", hint: "单文件最多几路，每 16 MB 加一路" },
  download_gate: { label: "下载请求上限", hint: "整账号同时进行的下载请求数，非会员别调高" },
  premium_upload_streams: { label: "会员上传流", hint: "Premium 账号的上传并发，实测 16 路可跑 21.7 MB/s" },
  premium_download_streams: { label: "会员下载流", hint: "Premium 账号的单文件并行下载，实测 16 路 13–27 MB/s" },
  premium_download_gate: { label: "会员下载上限", hint: "Premium 账号同时进行的下载请求数" },
  stream_transfers: { label: "边下边传", hint: "大文件不落盘，墙钟时间约等于较慢的一侧" },
  catchup_interval: { label: "补偿轮询", unit: "秒", hint: "事件丢失时按游标补齐的间隔" },
  folder_sync_interval: { label: "分组刷新", unit: "秒", hint: "重新读取频道分组成员" },
  destination_sync_interval: { label: "目标扫描", unit: "秒", hint: "发现新建的、可发帖的频道" },
  per_dest_rate: { label: "单目标间隔", unit: "秒", hint: "同一目标频道两条消息的最小间隔" },
  per_account_rate: { label: "账号速率", unit: "条/分钟", hint: "整账号的发送上限" },
  max_attempts: { label: "最大重试", unit: "次", hint: "超过后标记失败，可在投递记录里手动重试" },
  worker_concurrency: { label: "账号并发", unit: "条", hint: "同一账号同时发送的消息数" },
  dedupe_window_days: { label: "去重窗口", unit: "天", hint: "跨频道相同内容在该窗口内只发一次" },
};

export function TransferCard({ data, isLoading }: { data?: SettingsSummary; isLoading: boolean }) {
  const keys = Object.keys(TRANSFER_LABELS) as (keyof SettingsSummary["transfer"])[];
  const primary = keys.slice(0, 4);
  const advanced = keys.slice(4);

  function row(key: keyof SettingsSummary["transfer"]) {
    const meta = TRANSFER_LABELS[key];
    const value = data?.transfer[key];
    return (
      <div key={key} className="flex items-start justify-between gap-3 px-4 py-2.5">
        <div className="min-w-0">
          <dt className="text-sm text-fg">{meta.label}</dt>
          <dd className="mt-0.5 text-xs text-fg-subtle">{meta.hint}</dd>
        </div>
        <span className="shrink-0 rounded-control bg-surface-2 px-2 py-0.5 font-mono text-xs text-fg">
          {typeof value === "boolean" ? (value ? "开" : "关") : value}
          {meta.unit ? <span className="ml-0.5 text-fg-subtle">{meta.unit}</span> : null}
        </span>
      </div>
    );
  }

  return (
    <Card>
      <CardHeader
        icon={Gauge}
        title="传输参数"
        description="服务端环境变量控制，只读；修改后需重启容器"
        actions={<span className="rounded-full bg-surface-2 px-2 py-0.5 text-[10px] text-fg-subtle">只读</span>}
      />
      <CardBody className="space-y-0 p-0">
        {isLoading || !data ? (
          <div className="space-y-2 p-4">
            <Skeleton className="h-6 w-full" />
            <Skeleton className="h-6 w-full" />
            <Skeleton className="h-6 w-2/3" />
          </div>
        ) : (
          <dl className="divide-y divide-line">
            {primary.map(row)}
            <div className="px-4 py-2">
              <details className="group">
                <summary className="flex cursor-pointer list-none [&::-webkit-details-marker]:hidden items-center justify-between gap-2 rounded-control px-1 py-1 text-xs text-fg-muted hover:bg-surface-2 focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-primary/75">
                  <span>高级参数（{advanced.length} 项）</span>
                  <span className="text-fg-subtle group-open:hidden">展开</span>
                  <span className="hidden text-fg-subtle group-open:inline">收起</span>
                </summary>
                <dl className="mt-1 divide-y divide-line border-t border-line">{advanced.map(row)}</dl>
              </details>
            </div>
          </dl>
        )}
      </CardBody>
    </Card>
  );
}
