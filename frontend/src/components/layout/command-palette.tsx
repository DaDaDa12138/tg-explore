import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useNavigate } from "react-router";
import { useQueryClient } from "@tanstack/react-query";
import { ArrowLeftRight, CornerDownLeft, LogOut, Moon, RefreshCw, Search, Send, Sun, UserRound } from "lucide-react";
import { api } from "../../api";
import { useRoutes } from "../../data/queries";
import { useAccount } from "../../providers/account-provider";
import { useTheme } from "../../providers/theme-provider";
import { NAV_ITEMS } from "../../lib/navigation";
import { cn } from "../../lib/cn";
import { toast } from "../../components/ui/toast";

interface Command {
  id: string;
  label: string;
  hint?: string;
  icon: typeof Search;
  run: () => void | Promise<void>;
}

export function CommandPalette({ open, onClose }: { open: boolean; onClose: () => void }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { accounts, selectedId, select } = useAccount();
  const routes = useRoutes(selectedId);
  const { resolved, setMode } = useTheme();
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);

  const commands = useMemo<Command[]>(() => {
    const navigationCommands: Command[] = NAV_ITEMS.map((item) => ({
      id: "nav:" + item.to,
      label: item.label,
      hint: item.description,
      icon: item.icon,
      run: () => navigate(item.to),
    }));
    // Accounts and routes are searchable by name, so Ctrl+K doubles as a jump box.
    const accountCommands: Command[] = accounts.map((item) => ({
      id: "account:" + item.id,
      label: "切换账号：" + item.display_name,
      hint: item.id === selectedId ? "当前账号" : item.username ? "@" + item.username : item.phone,
      icon: UserRound,
      run: () => select(item.id),
    }));
    const routeCommands: Command[] = (routes.data ?? []).map((item) => ({
      id: "route:" + item.id,
      label: `规则 #${item.id}：${item.source?.title ?? item.folder?.title ?? "—"} → ${item.destination.title}`,
      hint: `24h 已发送 ${item.stats.sent_24h} · 排队 ${item.stats.pending}${item.enabled ? "" : " · 已暂停"}`,
      icon: ArrowLeftRight,
      // Jump straight to the rule: its detail page is where the queue, the
      // errors and the comment threads of that rule live.
      run: () => navigate(`/routes/${item.id}`),
    }));
    const actions: Command[] = [
      {
        id: "sync:folders",
        label: "同步频道分组",
        hint: "重新读取 Telegram 分组",
        icon: RefreshCw,
        run: async () => {
          if (!selectedId) return;
          await api("/api/folders/sync", { json: { account_id: selectedId } });
          await queryClient.invalidateQueries({ queryKey: ["folders"] });
          await queryClient.invalidateQueries({ queryKey: ["sources"] });
          toast.success("分组已同步");
        },
      },
      {
        id: "sync:destinations",
        label: "同步目标频道",
        hint: "扫描账号里有发帖权限的频道",
        icon: Send,
        run: async () => {
          if (!selectedId) return;
          await api("/api/destinations/sync", { method: "POST", query: { account_id: selectedId } });
          await queryClient.invalidateQueries({ queryKey: ["destinations"] });
          toast.success("目标频道已同步");
        },
      },
      {
        id: "theme",
        label: resolved === "dark" ? "切换到浅色主题" : "切换到深色主题",
        hint: "外观",
        icon: resolved === "dark" ? Sun : Moon,
        run: () => setMode(resolved === "dark" ? "light" : "dark"),
      },
      {
        id: "logout",
        label: "退出登录",
        hint: "结束当前管理会话",
        icon: LogOut,
        run: async () => {
          await api("/api/auth/logout", { method: "POST" });
          queryClient.clear();
          window.location.reload();
        },
      },
    ];
    return [...navigationCommands, ...accountCommands, ...routeCommands, ...actions];
  }, [accounts, navigate, queryClient, resolved, routes.data, select, selectedId, setMode]);

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return commands;
    return commands.filter((command) =>
      (command.label + " " + (command.hint ?? "")).toLowerCase().includes(needle)
    );
  }, [commands, query]);

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setActive(0);
    const timer = window.setTimeout(() => inputRef.current?.focus(), 30);
    return () => window.clearTimeout(timer);
  }, [open]);

  useEffect(() => {
    setActive(0);
  }, [query]);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
      } else if (event.key === "ArrowDown") {
        event.preventDefault();
        setActive((index) => Math.min(filtered.length - 1, index + 1));
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        setActive((index) => Math.max(0, index - 1));
      } else if (event.key === "Enter") {
        const command = filtered[active];
        if (command) {
          event.preventDefault();
          onClose();
          void command.run();
        }
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open, filtered, active, onClose]);

  if (!open) return null;

  return createPortal(
    <div className="fixed inset-0 z-60 flex items-start justify-center bg-black/50 px-4 pt-[12vh] backdrop-blur-xs" onClick={onClose}>
      <div
        className="w-full max-w-lg animate-fade-in overflow-hidden rounded-card border border-line bg-surface shadow-2xl"
        onClick={(event) => event.stopPropagation()}
        role="dialog"
        aria-modal="true"
      >
        <div className="flex items-center gap-2 border-b border-line px-3">
          <Search className="h-4 w-4 shrink-0 text-fg-subtle" aria-hidden />
          <input
            ref={inputRef}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="搜索页面或操作…"
            className="h-11 w-full bg-transparent text-sm text-fg placeholder:text-fg-subtle"
          />
          <kbd className="rounded-sm border border-line px-1.5 py-0.5 text-[10px] text-fg-subtle">ESC</kbd>
        </div>
        <div className="max-h-[320px] overflow-y-auto p-1.5 scrollbar-thin">
          {filtered.length === 0 ? (
            <p className="px-3 py-6 text-center text-sm text-fg-muted">没有匹配的结果</p>
          ) : (
            filtered.map((command, index) => (
              <button
                key={command.id}
                type="button"
                onMouseEnter={() => setActive(index)}
                onClick={() => {
                  onClose();
                  void command.run();
                }}
                className={cn(
                  "flex w-full items-center gap-2.5 rounded-control px-2.5 py-2 text-left transition",
                  index === active ? "bg-primary/10 text-fg" : "text-fg-muted hover:bg-surface-2"
                )}
              >
                <command.icon className={cn("h-4 w-4 shrink-0", index === active ? "text-primary" : "text-fg-subtle")} aria-hidden />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm">{command.label}</span>
                  {command.hint ? <span className="block truncate text-[11px] text-fg-subtle">{command.hint}</span> : null}
                </span>
                {index === active ? <CornerDownLeft className="h-3.5 w-3.5 text-fg-subtle" aria-hidden /> : null}
              </button>
            ))
          )}
        </div>
      </div>
    </div>,
    document.body
  );
}
