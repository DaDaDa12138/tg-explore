import {
  ArrowRight,
  CircleSlash,
  FolderOpen,
  History,
  Pencil,
  Radio,
  RefreshCw,
  ScanSearch,
  Trash2,
} from "lucide-react";
import { fmtAgo, fmtBytes } from "../../lib/format";
import { cn } from "../../lib/cn";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { Card, CardBody } from "../ui/card";
import { BackfillStatus } from "../backfill-status";
import type { BackfillJob, Route as RouteModel } from "../../types";
import { MEDIA, MODES, videoFloorLabel } from "./shared";

export function RouteCard({
  route,
  onOpen,
  onEdit,
  onToggle,
  onBackfill,
  onCancelBackfill,
  onPreview,
  onDelete,
  onPatch,
  busy,
  job,
  cancelling,
}: {
  route: RouteModel;
  onOpen: () => void;
  onEdit: () => void;
  onToggle: () => void;
  onBackfill: () => void;
  onCancelBackfill: () => void;
  onPreview: () => void;
  onDelete: () => void;
  onPatch: (body: Record<string, unknown>) => void;
  busy: boolean;
  job?: BackfillJob;
  cancelling: boolean;
}) {
  const stats = route.stats;
  const mode = MODES.find((item) => item.value === route.mode);
  const floor = videoFloorLabel(route.filter_json);
  return (
    <Card>
      <CardBody className="space-y-3">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <span className="inline-flex items-center gap-1.5 truncate font-medium text-fg">
                {route.folder ? <FolderOpen className="h-3.5 w-3.5 text-fg-muted" /> : <Radio className="h-3.5 w-3.5 text-fg-muted" />}
                {route.folder ? route.folder.title : route.source?.title ?? "单频道"}
              </span>
              <ArrowRight className="h-3.5 w-3.5 text-fg-subtle" />
              <span className="truncate font-medium text-primary">{route.destination.title}</span>
            </div>
            <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
              <Badge tone={route.enabled ? "success" : "neutral"} dot>
                {route.enabled ? "运行中" : "已停用"}
              </Badge>
              <Badge tone="primary">{mode?.label ?? route.mode}</Badge>
              {route.attribution ? <Badge tone="info">标注来源</Badge> : null}
              {route.dedupe ? <Badge tone="neutral">跨频道去重</Badge> : null}
              {route.include_comments ? <Badge tone="primary">含评论区</Badge> : null}
              {floor ? (
                <Badge tone="neutral" title="帖子里所有视频都低于这个门槛时整帖不转发；只要有一条过关，就只丢不合格的那几条">
                  视频 {floor}
                </Badge>
              ) : null}
              {stats?.traffic && stats.traffic.total > 0 ? (
                <Badge tone="neutral" title="本计费周期内经这条规则搬运的字节（下载 + 上传）">
                  本周期 {fmtBytes(stats.traffic.total)}
                </Badge>
              ) : null}
              {route.paused_reason ? <Badge tone="warn">暂停：{route.paused_reason}</Badge> : null}
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            <Button size="sm" variant="secondary" icon={ArrowRight} onClick={onOpen} aria-label="查看规则详情">
              <span className="hidden sm:inline">详情</span>
            </Button>
            <Button size="sm" variant="ghost" icon={Pencil} onClick={onEdit} aria-label="编辑规则">
              <span className="hidden sm:inline">编辑</span>
            </Button>
            <Button size="sm" variant="ghost" icon={ScanSearch} onClick={onPreview} aria-label="发送前预演">
              <span className="hidden sm:inline">预演</span>
            </Button>
            <Button size="sm" variant="ghost" icon={History} loading={busy} onClick={onBackfill} aria-label="补历史">
              <span className="hidden sm:inline">补历史</span>
            </Button>
            <Button
              size="sm"
              variant={route.enabled ? "ghost" : "secondary"}
              icon={route.enabled ? CircleSlash : RefreshCw}
              onClick={onToggle}
              aria-label={route.enabled ? "停用规则" : "启用规则"}
            >
              <span className="hidden sm:inline">{route.enabled ? "停用" : "启用"}</span>
            </Button>
            <Button size="sm" variant="ghost" icon={Trash2} onClick={onDelete} aria-label="删除规则" />
          </div>
        </div>

        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          {[
            { label: "24 小时已发送", value: stats?.sent_24h ?? 0, tone: "text-fg", hint: undefined },
            {
              label: "24 小时失败",
              value: stats?.failed_24h ?? 0,
              tone: (stats?.failed_24h ?? 0) > 0 ? "text-danger" : "text-fg",
              hint: undefined,
            },
            {
              // A switched-off rule keeps its queue: the rows wait for it to come back.
              label: route.enabled ? "排队中" : "已冻结",
              value: stats?.pending ?? 0,
              tone: !route.enabled && (stats?.pending ?? 0) > 0 ? "text-warn" : "text-fg",
              hint: route.enabled ? undefined : "规则已停用，队列原地等待；启用后从这里继续",
            },
            {
              label: "最后发送",
              value: fmtAgo(stats?.last_sent_at ?? route.last_delivery_at),
              tone: "text-fg-muted",
              hint: undefined,
            },
          ].map((item) => (
            <div
              key={item.label}
              title={item.hint}
              className="rounded-control border border-line bg-surface-2/40 px-2.5 py-1.5"
            >
              <p className="text-[10px] uppercase tracking-wide text-fg-subtle">{item.label}</p>
              <p className={cn("mt-0.5 text-sm font-medium tabular-nums", item.tone)}>{item.value}</p>
            </div>
          ))}
        </div>

        {job ? <BackfillStatus job={job} onCancel={onCancelBackfill} cancelling={cancelling} /> : null}

        <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-fg-muted">
          <button
            type="button"
            className="rounded-sm border border-line px-1.5 py-0.5 transition hover:border-line-strong hover:text-fg"
            title="复制/重新上传时在消息末尾追加「📎 来源：频道名」；转发模式本身自带来源"
            onClick={() => onPatch({ attribution: !route.attribution })}
          >
            {route.attribution ? "标注来源：开" : "标注来源：关"}
          </button>
          <button
            type="button"
            className="rounded-sm border border-line px-1.5 py-0.5 transition hover:border-line-strong hover:text-fg"
            title="同一份内容已在别的频道投递过时跳过"
            onClick={() => onPatch({ dedupe: !route.dedupe })}
          >
            {route.dedupe ? "去重：开" : "去重：关"}
          </button>
          {route.filter_json?.keywords?.length ? <span>关键词：{route.filter_json.keywords.join("、")}</span> : null}
          {route.filter_json?.blocked_keywords?.length ? <span>屏蔽：{route.filter_json.blocked_keywords.join("、")}</span> : null}
          {route.filter_json?.block_ads === false ? null : <span>拦截广告</span>}
          {route.filter_json?.media_types?.length ? (
            <span>
              仅：
              {route.filter_json.media_types
                .map((kind) => MEDIA.find((item) => item.value === kind)?.label ?? kind)
                .join("、")}
            </span>
          ) : null}
          {route.filter_json?.regex ? <span className="font-mono">正则：{route.filter_json.regex}</span> : null}
          {route.transform_json?.prefix ? <span>前缀：{route.transform_json.prefix}</span> : null}
          {route.transform_json?.suffix ? <span>后缀：{route.transform_json.suffix}</span> : null}
        </div>
      </CardBody>
    </Card>
  );
}
