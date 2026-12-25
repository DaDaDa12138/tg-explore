import { Link } from "react-router";
import { EyeOff, LogIn, RefreshCw, ShieldCheck, Trash2 } from "lucide-react";
import { fmtAgo, fmtBytes, fmtDate, fmtDuration } from "../../lib/format";
import { Avatar } from "../../components/ui/avatar";
import { Badge, StatusDot, type Tone } from "../../components/ui/badge";
import { Button } from "../../components/ui/button";
import { Card, CardBody } from "../../components/ui/card";
import { Switch } from "../../components/ui/switch";
import type { Account } from "../../types";

const HEALTH_LABEL: Record<string, string> = {
  ok: "正常",
  retrying: "重试中",
  cooldown: "冷却中",
  degraded: "降级",
  paused: "已暂停",
  blocked: "需处理",
};

const STATUS: Record<string, { tone: Tone; label: string }> = {
  online: { tone: "success", label: "在线" },
  offline: { tone: "neutral", label: "离线" },
  need_login: { tone: "danger", label: "需要重新登录" },
  flood: { tone: "warn", label: "限流冷却中" },
  banned: { tone: "danger", label: "账号受限" },
};

// Newer fields until types.gen.ts is regenerated from the updated OpenAPI schema.
type HealthBase = NonNullable<Account["health"]>;
type HealthDelivery = HealthBase["delivery"] & {
  permanent?: number;
  history_failed?: number;
  due?: number;
  waiting?: number;
  cooldown?: number;
  unscheduled?: number;
  ready_since?: string | null;
  next_retry_state?: string;
  skipped_filtered?: number;
  skipped_protected?: number;
  skipped_source_gone?: number;
  skipped_manual?: number;
  skipped_unknown?: number;
};
type HealthEvent = HealthBase["recent"][number] & { category?: string | null };
type HealthHistory = {
  failed: number;
  exhausted: number;
  permanent: number;
  history_failed: number;
  actionable: number;
  label: string;
};
type HealthView = Omit<HealthBase, "delivery" | "recent"> & {
  delivery: HealthDelivery;
  history?: HealthHistory;
  recent: HealthEvent[];
};

const EVENT_STATUS: Record<string, string> = {
  retry_due: "已到期待重试",
  retry_cooldown: "限流冷却中",
  retry_waiting: "等待重试",
  retry_unknown: "重试时间未知",
  failed_exhausted: "重试耗尽",
  failed_permanent: "永久失败",
  failed_history: "历史失败",
  skipped_filtered: "规则过滤",
  skipped_protected: "保护跳过",
  skipped_source_gone: "来源已失效",
  skipped_manual: "手动跳过",
  skipped_unknown: "原因未知的跳过",
};

function eventStatusLabel(event: HealthEvent): string {
  const byCategory = EVENT_STATUS[event.category ?? ""];
  if (byCategory) return byCategory;
  if (event.status === "pending") return "等待重试";
  if (event.status === "failed") return "已失败";
  if (event.status === "skipped") return "已跳过";
  return event.status;
}

/** One account: identity, transport budget, unreadable-channel warning and actions. */
export function AccountCard({
  account,
  active,
  onSelect,
  onReconnect,
  onRelogin,
  onRemove,
  onEnableSensitive,
  onHideUnreadable,
  onTogglePause,
  pauseBusy,
}: {
  account: Account;
  active: boolean;
  onSelect: () => void;
  onReconnect: () => void;
  onRelogin: () => void;
  onRemove: () => void;
  onEnableSensitive: () => void;
  onHideUnreadable: () => void;
  onTogglePause: () => void;
  pauseBusy: boolean;
}) {
  const status = STATUS[account.status] ?? { tone: "neutral" as Tone, label: account.status };
  // A dead session cannot be revived by reconnecting: Telegram wants a new login,
  // so send the operator straight to the login drawer instead of a dead end.
  const needsLogin = account.status === "need_login";
  const health = account.health as HealthView | null;
  const delivery = health?.delivery;
  const history = health?.history;
  const skippedTotal = delivery
    ? (delivery.skipped_filtered ?? 0) +
      (delivery.skipped_protected ?? 0) +
      (delivery.skipped_source_gone ?? 0) +
      (delivery.skipped_manual ?? 0) +
      (delivery.skipped_unknown ?? 0)
    : 0;
  const detailHref = (deliveryId: number) => `/deliveries?delivery=${deliveryId}&account=${account.id}`;
  return (
    <Card data-testid="account-card" className={active ? "min-w-0 border-primary/40 ring-1 ring-primary/20" : "min-w-0"}>
      <CardBody className="space-y-3">
        <div className="flex items-start justify-between gap-3">
          <div className="flex min-w-0 items-center gap-2.5">
            <Avatar name={account.display_name || account.username || account.phone} size={40} />
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <span className="truncate text-sm font-semibold text-fg">
                  {account.display_name || account.phone}
                </span>
                <Badge tone={status.tone} dot>
                  {status.label}
                </Badge>
                {account.is_premium ? (
                  <Badge tone="primary" title="Premium：单文件上限 4 GB">
                    Premium
                  </Badge>
                ) : null}
                {account.paused ? <Badge tone="warn">已暂停</Badge> : null}
              </div>
              <p className="mt-0.5 truncate text-[11px] text-fg-muted">
                {account.username ? `@${account.username}` : account.phone}
                {account.dc_id ? ` · DC ${account.dc_id}` : ""}
                {account.tg_user_id ? ` · ID ${account.tg_user_id}` : ""}
              </p>
              <p className="mt-0.5 truncate text-[11px] text-fg-subtle">
                单文件上限 {fmtBytes(account.max_upload_bytes)}
                {account.is_premium ? "（Premium）" : "（普通账号，Premium 为 4 GB）"}
              </p>
              {account.transfer ? (
                <p className="mt-0.5 truncate text-[11px] text-fg-subtle">
                  传输 {account.transfer.download_streams} 路下载 / {account.transfer.upload_streams} 路上传
                  {account.transfer.send_slots
                    ? ` · ${account.transfer.send_slots} 并发发送 / ${account.transfer.thread_slots ?? 1} 条评论帖`
                    : ""}
                  {account.is_premium ? "（会员档）" : "（普通档）"}
                  {account.transfer.download_rate
                    ? ` · 下载上限 ${account.transfer.download_rate} 次/秒`
                    : ""}
                </p>
              ) : null}
            </div>
          </div>
          <Button size="sm" variant={active ? "secondary" : "ghost"} onClick={onSelect} disabled={active}>
            {active ? "当前账号" : "切换"}
          </Button>
        </div>

        <div className="flex items-center justify-between gap-3 rounded-control border border-line bg-surface-2/40 px-2.5 py-1.5">
          <div className="min-w-0">
            <p className="text-xs font-medium text-fg">接收新消息</p>
            <p className="mt-0.5 text-[11px] text-fg-muted">
              {account.paused ? "已暂停：不再取新消息，队列也不投递" : "关闭后这个账号的规则会停下来，会话保留"}
            </p>
          </div>
          <Switch
            checked={!account.paused}
            onChange={onTogglePause}
            disabled={pauseBusy}
            label={account.paused ? "恢复" : "暂停"}
          />
        </div>

        <div className="grid grid-cols-3 gap-2">
          {[
            { label: "源频道", value: account.sources },
            { label: "规则", value: account.routes },
            { label: "待发", value: account.pending },
          ].map((item) => (
            <div key={item.label} className="rounded-control border border-line bg-surface-2/50 px-2 py-1.5 text-center">
              <p className="text-sm font-semibold tabular-nums text-fg">{item.value}</p>
              <p className="text-[10px] text-fg-subtle">{item.label}</p>
            </div>
          ))}
        </div>

        {health && delivery ? (
          <div className="space-y-2 rounded-control border border-line bg-surface-2/40 px-2.5 py-2">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs font-medium text-fg">当前服务 · {health.label}</span>
              <Badge
                tone={
                  health.state === "ok"
                    ? "success"
                    : health.state === "cooldown" || health.state === "retrying"
                      ? "warn"
                      : health.state === "paused"
                        ? "neutral"
                        : "danger"
                }
                dot
              >
                {HEALTH_LABEL[health.state] ?? health.state}
              </Badge>
            </div>
            <div className="grid grid-cols-2 gap-x-3 gap-y-1 text-[11px] text-fg-muted">
              <span>
                待发 {delivery.pending} · 重试 {delivery.retrying} · 冷却 {delivery.cooldown ?? 0}
              </span>
              <span>
                已到期 {delivery.due ?? 0} · 等待 {delivery.waiting ?? 0} · 时间未知 {delivery.unscheduled ?? 0}
              </span>
              <span className="col-span-2">
                下次重试：
                {delivery.next_retry_state === "ready"
                  ? `已到期待重试${delivery.ready_since ? `（${fmtAgo(delivery.ready_since)}到期，${fmtDate(delivery.ready_since)}）` : ""}`
                  : delivery.next_retry_at
                    ? `${fmtAgo(delivery.next_retry_at)}（${fmtDate(delivery.next_retry_at)}）`
                    : delivery.next_retry_state === "unknown"
                      ? "重试时间未知"
                      : "当前没有排定的重试"}
              </span>
              <span className="col-span-2">
                {health.flood.label}
                {health.flood.remaining_seconds
                  ? ` · 约 ${fmtDuration(health.flood.remaining_seconds)}`
                  : ""}
                {health.flood.last_observed_at
                  ? ` · 最近观测 ${fmtAgo(health.flood.last_observed_at)}（${fmtDate(health.flood.last_observed_at)}）`
                  : " · 没有可靠观测记录"}
                {health.flood.last_observed_seconds
                  ? ` · 当时报 ${health.flood.last_observed_seconds}s`
                  : ""}
              </span>
              <div className="col-span-2 flex flex-wrap items-center gap-x-2 gap-y-1">
                <Link
                  to={`/accounts?account=${account.id}&issues=active`}
                  className="font-medium text-primary underline-offset-2 hover:underline"
                  aria-label={`查看账号读取异常源（${health.catchup.sources_with_errors} 个）`}
                >
                  读取异常 {health.catchup.sources_with_errors} 个源
                </Link>
                {health.catchup.unreadable_sources ? (
                  <span>其中 {health.catchup.unreadable_sources} 个不可读</span>
                ) : null}
                {health.catchup.label ? <span>· {health.catchup.label}</span> : null}
                <span className="text-fg-subtle">· 确认时点 {fmtDate(health.generated_at)}</span>
                {health.catchup.sources_with_errors === 0 ? (
                  <Link
                    to={`/sources?account=${account.id}`}
                    className="text-primary underline-offset-2 hover:underline"
                  >
                    查看全部来源
                  </Link>
                ) : null}
              </div>
            </div>
            {history ? (
              <div className="rounded-control border border-line bg-surface px-2 py-1.5 text-[11px] text-fg-muted">
                <p className="font-medium text-fg">
                  历史失败 ·{" "}
                  <Link
                    to={`/deliveries?account=${account.id}&status=failed`}
                    className="text-primary underline-offset-2 hover:underline"
                  >
                    {history.label}
                  </Link>
                </p>
                <p className="mt-0.5">
                  失败 {history.failed}（耗尽 {history.exhausted} · 永久 {history.permanent} · 可重试 {history.history_failed}）· 历史项不会自动清除
                </p>
                <p className="mt-0.5">
                  跳过 {skippedTotal}（规则 {delivery.skipped_filtered ?? 0} · 保护 {delivery.skipped_protected ?? 0} · 来源失效 {delivery.skipped_source_gone ?? 0} · 手动 {delivery.skipped_manual ?? 0} · 原因未知 {delivery.skipped_unknown ?? 0}）
                </p>
              </div>
            ) : null}
            {health.recent.length ? (
              <div className="space-y-1">
                {health.recent.slice(0, 3).map((event) => (
                  <a
                    key={event.delivery_id}
                    href={detailHref(event.delivery_id)}
                    className="flex items-center justify-between gap-2 rounded-control border border-line bg-surface px-2 py-1 text-[11px] text-fg-muted hover:text-fg"
                  >
                    <span className="min-w-0 truncate">
                      {event.label} · 第 {event.attempts} 次
                    </span>
                    <span className="shrink-0 text-fg-subtle">
                      {eventStatusLabel(event)}
                      {event.at ? ` · ${fmtAgo(event.at)}` : ""}
                      {event.next_retry_at ? ` · 下次 ${fmtAgo(event.next_retry_at)}` : ""}
                    </span>
                  </a>
                ))}
                {health.recent.length > 3 ? (
                  <details className="text-[11px] text-fg-subtle">
                    <summary className="cursor-pointer select-none">展开全部 {health.recent.length} 条</summary>
                    <div className="mt-1 space-y-1">
                      {health.recent.slice(3).map((event) => (
                        <a
                          key={event.delivery_id}
                          href={detailHref(event.delivery_id)}
                          className="flex items-center justify-between gap-2 rounded-control border border-line bg-surface px-2 py-1 text-fg-muted hover:text-fg"
                        >
                          <span className="min-w-0 truncate">
                            {event.label} · 第 {event.attempts} 次
                          </span>
                          <span className="shrink-0 text-fg-subtle">
                            {eventStatusLabel(event)}
                            {event.at ? ` · ${fmtAgo(event.at)}` : ""}
                          </span>
                        </a>
                      ))}
                    </div>
                  </details>
                ) : null}
              </div>
            ) : (
              <p className="text-[11px] text-fg-subtle">最近没有失败、重试或跳过记录。</p>
            )}
            {delivery.recent_successes.length ? (
              <details className="text-[11px] text-fg-subtle">
                <summary className="cursor-pointer select-none">
                  最近成功 {delivery.recent_successes.length} 条
                </summary>
                <div className="mt-1 space-y-1">
                  {delivery.recent_successes.map((item) => (
                    <a
                      key={item.delivery_id}
                      href={detailHref(item.delivery_id)}
                      className="flex items-center justify-between gap-2 rounded-control border border-line bg-surface px-2 py-1 text-fg-muted hover:text-fg"
                    >
                      <span>已发送 · 第 {item.attempts} 次</span>
                      <span className="shrink-0 text-fg-subtle">{fmtAgo(item.at)}</span>
                    </a>
                  ))}
                </div>
              </details>
            ) : null}
            <p className="text-[10px] text-fg-subtle">
              当前服务与历史失败分开展示；历史失败不会自动清除。最近 {health.recent.length} 条按异常优先排序（窗口 20 条）。
            </p>
          </div>
        ) : account.flood_remaining && account.flood_remaining > 0 ? (
          <p className="rounded-control border border-warn/30 bg-warn/10 px-2 py-1.5 text-[11px] text-warn">
            Telegram 限流冷却中，{fmtDuration(account.flood_remaining)}后自动恢复投递
          </p>
        ) : null}
        {account.unreadable_sources ? (
          <div className="space-y-1.5 rounded-control border border-warn/30 bg-warn/10 px-2 py-1.5">
            <p className="text-[11px] text-warn">
              {account.unreadable_sources} 个频道读不到任何历史：向 Telegram 要最新消息也返回空。
              {account.sensitive_enabled === false
                ? "多数是频道已被 Telegram 封禁（违反服务条款），少数是年龄分级或地区限制；该账号未开启「敏感内容」，可以试一下。"
                : "这些频道不是「敏感内容」开关的问题——Telegram 已封禁它们（违反服务条款），永远不会有内容。"}
            </p>
            <div className="flex flex-wrap gap-1.5">
              {account.sensitive_enabled === false ? (
                <Button size="sm" variant="secondary" icon={ShieldCheck} onClick={onEnableSensitive}>
                  开启敏感内容并重试
                </Button>
              ) : null}
              <Button size="sm" variant="ghost" icon={EyeOff} onClick={onHideUnreadable}>
                隐藏这些频道
              </Button>
            </div>
          </div>
        ) : null}

        <div className="flex flex-wrap gap-1.5">
          {needsLogin ? (
            <Button size="sm" variant="primary" icon={LogIn} onClick={onRelogin}>
              重新登录
            </Button>
          ) : (
            <Button size="sm" variant="ghost" icon={RefreshCw} onClick={onReconnect}>
              重连
            </Button>
          )}
          <Button size="sm" variant="ghost" icon={Trash2} onClick={onRemove}>
            移除
          </Button>
          <span className="ml-auto flex min-w-0 flex-wrap items-center gap-1.5">
            <StatusDot
              tone={account.connected ? "success" : "neutral"}
              pulse={account.connected}
              label={account.connected ? "已连接" : "未连接"}
            />
            <span className="text-[11px] text-fg-subtle" title="心跳来自每 10 分钟一次的 getMe 探测">
              {account.last_heartbeat_at ? "心跳 " + fmtAgo(account.last_heartbeat_at) : "尚未连接"}
              {account.last_event_at ? " · 最近消息 " + fmtAgo(account.last_event_at) : ""}
            </span>
          </span>
        </div>
      </CardBody>
    </Card>
  );
}
