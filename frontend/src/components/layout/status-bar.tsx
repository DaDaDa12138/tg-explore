import { useEffect, useState } from "react";
import { Activity, Clock, Gauge, ShieldAlert, Wifi, WifiOff } from "lucide-react";
import { useAccount } from "../../providers/account-provider";
import { useEventStream } from "../../providers/event-stream";
import { useStats } from "../../data/queries";
import { cn } from "../../lib/cn";
import { fmtDuration, toDate } from "../../lib/format";

function useTick(active: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [active]);
  return now;
}

/**
 * One-line health strip for the top bar: the five numbers an operator checks
 * before anything else. Hidden on small screens, where the dashboard owns them.
 */
export function StatusBar({ className }: { className?: string }) {
  const { accounts, selectedId } = useAccount();
  const { data: stats } = useStats(selectedId);
  const { status } = useEventStream();

  const floods = accounts
    .map((account) => {
      const until = toDate(account.flood_until);
      return until && until.getTime() > Date.now() ? { account, until } : null;
    })
    .filter((entry): entry is { account: (typeof accounts)[number]; until: Date } => entry !== null);
  const now = useTick(floods.length > 0);
  const online = accounts.filter((account) => account.connected).length;
  const pending = stats?.queue.pending ?? 0;
  const oldest = stats?.queue_median_seconds ?? null;
  const failed = stats?.failed_24h ?? 0;

  return (
    <div className={cn("flex items-center gap-1.5 text-[11px] text-fg-muted", className)}>
      <span
        role="status"
        aria-live="polite"
        aria-atomic="true"
        className={cn(
          "inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 font-medium",
          status === "open"
            ? "border-success/30 bg-success/10 text-success"
            : status === "connecting"
              ? "border-warn/30 bg-warn/10 text-warn"
              : "border-danger/30 bg-danger/10 text-danger"
        )}
        title={status === "open" ? "实时事件流已连接" : status === "connecting" ? "正在连接实时事件流" : "实时事件流已断开，数据每 5 秒轮询"}
      >
        {status === "open" ? (
          <Wifi className="h-3 w-3" aria-hidden />
        ) : (
          <WifiOff className="h-3 w-3" aria-hidden />
        )}
        {status === "open" ? "实时" : status === "connecting" ? "连接中" : "离线"}
      </span>

      <span className="inline-flex items-center gap-1 rounded-full border border-line bg-surface px-2 py-0.5 tabular-nums" title="在线账号 / 账号总数">
        <Activity className="h-3 w-3" aria-hidden />
        {online}/{accounts.length || 0}
      </span>

      {floods.map(({ account, until }) => {
        const seconds = Math.max(0, (until.getTime() - now) / 1000);
        if (seconds <= 0) return null;
        return (
          <span
            key={account.id}
            className="inline-flex items-center gap-1 rounded-full border border-warn/30 bg-warn/10 px-2 py-0.5 font-medium tabular-nums text-warn"
            title={"Telegram 限流中：" + (account.display_name || account.phone)}
          >
            <Gauge className="h-3 w-3" aria-hidden />
            {fmtDuration(seconds)}
          </span>
        );
      })}

      <span
        className={cn(
          "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 tabular-nums",
          pending > 0 ? "border-primary/30 bg-primary/10 text-primary" : "border-line bg-surface"
        )}
        title="待投递条数与排队中位耗时"
      >
        <Clock className="h-3 w-3" aria-hidden />
        {pending}
        {oldest ? <span className="text-[10px] opacity-70">· {fmtDuration(oldest)}</span> : null}
      </span>

      {failed > 0 ? (
        <span
          className="inline-flex items-center gap-1 rounded-full border border-danger/30 bg-danger/10 px-2 py-0.5 font-medium tabular-nums text-danger"
          title="24 小时内失败的投递"
        >
          <ShieldAlert className="h-3 w-3" aria-hidden />
          {failed}
        </span>
      ) : null}
    </div>
  );
}
