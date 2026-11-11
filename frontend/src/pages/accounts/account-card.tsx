import { EyeOff, LogIn, RefreshCw, ShieldCheck, Trash2 } from "lucide-react";
import { fmtAgo, fmtBytes, fmtDuration } from "../../lib/format";
import { Avatar } from "../../components/ui/avatar";
import { Badge, StatusDot, type Tone } from "../../components/ui/badge";
import { Button } from "../../components/ui/button";
import { Card, CardBody } from "../../components/ui/card";
import { Switch } from "../../components/ui/switch";
import type { Account } from "../../types";

const STATUS: Record<string, { tone: Tone; label: string }> = {
  online: { tone: "success", label: "在线" },
  offline: { tone: "neutral", label: "离线" },
  need_login: { tone: "danger", label: "需要重新登录" },
  flood: { tone: "warn", label: "限流冷却中" },
  banned: { tone: "danger", label: "账号受限" },
};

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
  return (
    <Card className={active ? "border-primary/40 ring-1 ring-primary/20" : undefined}>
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

        {account.flood_remaining && account.flood_remaining > 0 ? (
          <p className="rounded-control border border-warn/30 bg-warn/10 px-2 py-1.5 text-[11px] text-warn">
            Telegram 限流冷却中，{fmtDuration(account.flood_remaining)}后自动恢复投递
          </p>
        ) : null}
        {account.last_error ? (
          <p className="truncate text-[11px] text-danger" title={account.last_error}>
            {account.last_error}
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

        <div className="flex gap-1.5">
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
          <span className="ml-auto flex items-center gap-1.5">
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
