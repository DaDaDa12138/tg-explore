import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { Link, NavLink, Outlet, useLocation } from "react-router";
import { useQueryClient } from "@tanstack/react-query";
import * as RadixDialog from "@radix-ui/react-dialog";
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  Command,
  LogOut,
  Menu,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  Sun,
  X,
} from "lucide-react";
import { api } from "../../api";
import { useAccount } from "../../providers/account-provider";
import { useTheme } from "../../providers/theme-provider";
import { NAV_GROUPS, findNavItem } from "../../lib/navigation";
import { cn } from "../../lib/cn";
import { Badge, StatusDot } from "../../components/ui/badge";
import { Button } from "../../components/ui/button";
import { Spinner } from "../../components/ui/feedback";
import { Avatar } from "../../components/ui/avatar";
import { DropdownMenu } from "../../components/ui/dropdown";
import { Tooltip } from "../../components/ui/tooltip";
import { CommandPalette } from "./command-palette";
import { MobileNav } from "./mobile-nav";
import { StatusBar } from "./status-bar";

const SIDEBAR_KEY = "tgcopy.sidebar";

/**
 * The public api_id warning used to be a 44px banner on every page. It is a
 * permanent fact about the deployment, so it belongs in the chrome as a badge
 * that only expands when someone asks what it means.
 */
function ApiIdNotice({ apiId }: { apiId: number }) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (event: MouseEvent) => {
      if (ref.current && !ref.current.contains(event.target as Node)) setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  return (
    <div className="relative" ref={ref}>
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
        aria-label="关于公共 api_id"
        className="inline-flex h-8 items-center gap-1.5 rounded-full border border-warn/40 bg-warn/10 px-2.5 text-[11px] font-medium text-warn transition hover:bg-warn/15"
      >
        <AlertTriangle className="h-3 w-3" aria-hidden />
        <span className="hidden sm:inline">试用凭据</span>
      </button>
      {open ? (
        <div className="absolute right-0 top-10 z-40 w-[300px] animate-pop rounded-card border border-line bg-surface p-3 shadow-pop">
          <p className="text-xs font-semibold text-fg">正在使用公共 api_id</p>
          <p className="mt-1.5 text-[11px] leading-relaxed text-fg-muted">
            当前 <code className="font-mono text-fg">{apiId}</code> 来自公开渠道，配额与他人共享，随时可能被 Telegram 限流或封禁。
            正式部署请在 <code className="font-mono text-fg">.env</code> 里换成你自己的 TELEGRAM_API_ID / TELEGRAM_API_HASH。
          </p>
          <Link
            to="/settings"
            onClick={() => setOpen(false)}
            className="mt-2 inline-block text-[11px] font-medium text-primary hover:underline"
          >
            查看部署说明 →
          </Link>
        </div>
      ) : null}
    </div>
  );
}

function AccountSwitcher({ compact = false }: { compact?: boolean }) {
  const { accounts, selected, selectedId, select } = useAccount();
  if (accounts.length === 0) return null;
  const current = selected ?? accounts[0];
  const name = current.display_name || current.phone;

  return (
    <DropdownMenu
      align="right"
      heading="切换账号"
      trigger={
        <button
          type="button"
          aria-label={"当前账号 " + name}
          className={cn(
            "inline-flex items-center gap-2 rounded-full border border-line bg-surface py-1 pl-1 pr-2 text-xs font-medium text-fg transition hover:bg-surface-2",
            compact && "pr-1"
          )}
        >
          <Avatar name={name} size={24} online={current.connected} />
          <span className="hidden max-w-[132px] truncate sm:block">{name}</span>
          <ChevronDown className="h-3.5 w-3.5 shrink-0 text-fg-subtle" aria-hidden />
        </button>
      }
      items={accounts.map((account) => ({
        label: (account.is_premium ? "★ " : "") + (account.display_name || account.phone),
        checked: account.id === selectedId,
        onSelect: () => select(account.id),
      }))}
    />
  );
}

interface SidebarBodyProps {
  collapsed: boolean;
  onToggle: () => void;
  onNavigate?: () => void;
  onLogout: () => void;
}

function SidebarBody({ collapsed, onToggle, onNavigate, onLogout }: SidebarBodyProps) {
  const { selected } = useAccount();

  return (
    <div className="flex h-full flex-col bg-surface">
      <div className={cn("flex h-14 items-center gap-2.5 border-b border-line px-3", collapsed && "justify-center px-0")}>
        <span className="grid h-8 w-8 shrink-0 place-items-center rounded-[10px] bg-linear-to-br from-primary to-chart-4 text-[13px] font-bold text-primary-fg shadow-xs">
          TG
        </span>
        {!collapsed ? (
          <div className="min-w-0 flex-1">
            <div className="truncate text-sm font-semibold text-fg">TG Copy</div>
            <div className="truncate text-[11px] text-fg-subtle">频道转发控制台</div>
          </div>
        ) : null}
        {!collapsed ? (
          <Button size="icon-sm" variant="ghost" onClick={onToggle} aria-label="折叠侧栏" className="hidden md:inline-flex">
            <PanelLeftClose className="h-4 w-4" />
          </Button>
        ) : null}
      </div>

      {collapsed ? (
        <div className="hidden justify-center py-2 md:flex">
          <Button size="icon-sm" variant="ghost" onClick={onToggle} aria-label="展开侧栏">
            <PanelLeftOpen className="h-4 w-4" />
          </Button>
        </div>
      ) : null}

      <nav className="flex-1 space-y-5 overflow-y-auto px-2 py-3 scrollbar-thin">
        {NAV_GROUPS.map((group) => (
          <div key={group.label}>
            {!collapsed ? (
              <p className="px-2.5 pb-1.5 text-[10px] font-semibold uppercase tracking-widest text-fg-subtle">{group.label}</p>
            ) : (
              <div className="mx-auto mb-1.5 h-px w-6 bg-line" aria-hidden />
            )}
            <div className="space-y-0.5">
              {group.items.map((item) => {
                const link = (
                  <NavLink
                    key={item.to}
                    to={item.to}
                    end={item.to === "/"}
                    onClick={onNavigate}
                    className={({ isActive }) =>
                      cn(
                        "group relative flex items-center gap-2.5 rounded-control py-2 text-sm transition",
                        collapsed ? "justify-center px-0" : "px-2.5",
                        isActive
                          ? "bg-primary/10 font-medium text-primary"
                          : "text-fg-muted hover:bg-surface-2 hover:text-fg"
                      )
                    }
                  >
                    {({ isActive }) => (
                      <>
                        {isActive && !collapsed ? (
                          <span className="absolute inset-y-1.5 left-0 w-[3px] rounded-full bg-primary" aria-hidden />
                        ) : null}
                        <item.icon className="h-4 w-4 shrink-0" aria-hidden />
                        {!collapsed ? <span className="truncate">{item.label}</span> : null}
                      </>
                    )}
                  </NavLink>
                );
                return collapsed ? (
                  <Tooltip key={item.to} label={item.label} side="right">
                    {link}
                  </Tooltip>
                ) : (
                  link
                );
              })}
            </div>
          </div>
        ))}
      </nav>

      <div className={cn("space-y-2 border-t border-line p-2", collapsed && "px-1")}>
        {selected && !collapsed ? (
          <div className="rounded-control bg-surface-2 px-2.5 py-2">
            <div className="flex items-center gap-2">
              <Avatar name={selected.display_name || selected.phone} size={26} online={selected.connected} />
              <div className="min-w-0 flex-1">
                <div className="truncate text-xs font-medium text-fg">{selected.display_name || selected.phone}</div>
                <StatusDot
                  tone={selected.connected ? "success" : "warn"}
                  pulse={selected.connected}
                  label={selected.connected ? "在线" : selected.status}
                />
              </div>
            </div>
            {selected.is_premium ? (
              <Badge tone="primary" className="mt-2">
                ★ Premium
              </Badge>
            ) : null}
          </div>
        ) : null}
        <Button
          variant="ghost"
          size={collapsed ? "icon-sm" : "sm"}
          onClick={onLogout}
          aria-label="退出登录"
          className={cn("w-full justify-start text-fg-muted", collapsed && "justify-center")}
        >
          <LogOut className="h-4 w-4" />
          {!collapsed ? "退出登录" : null}
        </Button>
      </div>
    </div>
  );
}

/** Left slide-over used by phones; Radix Dialog handles focus and the scroll lock. */
function MobileDrawer({ open, onClose, onLogout }: { open: boolean; onClose: () => void; onLogout: () => void }) {
  return (
    <RadixDialog.Root open={open} onOpenChange={(next) => (!next ? onClose() : undefined)}>
      <RadixDialog.Portal>
        <RadixDialog.Overlay className="fixed inset-0 z-40 bg-black/50 backdrop-blur-[2px] data-[state=open]:animate-fade-in md:hidden" />
        <RadixDialog.Content
          aria-describedby={undefined}
          className="fixed inset-y-0 left-0 z-50 w-[268px] overflow-hidden border-r border-line bg-surface shadow-pop focus:outline-hidden data-[state=open]:animate-slide-in-right md:hidden"
        >
          <RadixDialog.Title className="sr-only">主导航</RadixDialog.Title>
          <RadixDialog.Close asChild>
            <button
              type="button"
              aria-label="关闭菜单"
              className="absolute right-2 top-3 z-10 grid h-8 w-8 place-items-center rounded-control text-fg-muted hover:bg-surface-2"
            >
              <X className="h-4 w-4" />
            </button>
          </RadixDialog.Close>
          <SidebarBody collapsed={false} onToggle={() => undefined} onNavigate={onClose} onLogout={onLogout} />
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  );
}

export function AppLayout({ publicApi, apiId }: { publicApi: boolean; apiId: number }) {
  const [collapsed, setCollapsed] = useState(() => {
    try {
      return localStorage.getItem(SIDEBAR_KEY) === "1";
    } catch {
      return false;
    }
  });
  const [mobileOpen, setMobileOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const location = useLocation();
  const queryClient = useQueryClient();
  const { resolved, setMode } = useTheme();
  const current = findNavItem(location.pathname);

  useEffect(() => {
    setMobileOpen(false);
  }, [location.pathname]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setPaletteOpen((value) => !value);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const toggle = useCallback(() => {
    setCollapsed((value) => {
      const next = !value;
      try {
        localStorage.setItem(SIDEBAR_KEY, next ? "1" : "0");
      } catch {
        /* ignore */
      }
      return next;
    });
  }, []);

  const logout = useCallback(async () => {
    await api("/api/auth/logout", { method: "POST" });
    queryClient.clear();
    window.location.reload();
  }, [queryClient]);

  return (
    <div className="flex min-h-full bg-bg">
      <a
        href="#main"
        className="sr-only focus:not-sr-only focus:fixed focus:left-3 focus:top-3 focus:z-50 focus:rounded-control focus:bg-surface focus:px-3 focus:py-2 focus:text-sm focus:text-fg focus:shadow-pop"
      >
        跳到主内容
      </a>
      <aside
        className={cn(
          "sticky top-0 hidden h-screen shrink-0 border-r border-line transition-[width] duration-200 md:block",
          collapsed ? "w-[76px]" : "w-[248px]"
        )}
      >
        <SidebarBody collapsed={collapsed} onToggle={toggle} onLogout={logout} />
      </aside>

      <MobileDrawer open={mobileOpen} onClose={() => setMobileOpen(false)} onLogout={logout} />

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="glass sticky top-0 z-30 border-b border-line">
          <div className="flex h-14 items-center gap-2 px-3 md:px-6">
            <Button
              size="icon-sm"
              variant="ghost"
              className="md:hidden"
              onClick={() => setMobileOpen(true)}
              aria-label="打开菜单"
            >
              <Menu className="h-4 w-4" />
            </Button>
            <div className="min-w-0">
              <nav aria-label="面包屑" className="hidden items-center gap-1 text-[11px] text-fg-subtle sm:flex">
                <Link to="/" className="transition hover:text-fg">
                  控制台
                </Link>
                <ChevronRight className="h-3 w-3" aria-hidden />
                <span className="text-fg-muted">{current?.label ?? "TG Copy"}</span>
              </nav>
              <h1 className="truncate text-sm font-semibold leading-tight text-fg">{current?.label ?? "TG Copy"}</h1>
            </div>

            <div className="ml-auto flex items-center gap-1.5">
              <StatusBar className="mr-1 hidden xl:flex" />
              <AccountSwitcher />
              {publicApi ? <ApiIdNotice apiId={apiId} /> : null}
              <Button
                size="icon-sm"
                variant="ghost"
                onClick={() => setMode(resolved === "dark" ? "light" : "dark")}
                aria-label="切换主题"
              >
                {resolved === "dark" ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
              </Button>
              <Button
                size="icon-sm"
                variant="ghost"
                onClick={() => setPaletteOpen(true)}
                aria-label="命令面板"
                className="hidden sm:inline-flex"
              >
                <Command className="h-4 w-4" />
              </Button>
            </div>
          </div>
        </header>

        <main id="main" tabIndex={-1} className="mx-auto w-full max-w-[1440px] flex-1 px-4 pb-[calc(6rem+env(safe-area-inset-bottom))] pt-5 md:px-6 md:pb-10 md:pt-6">
          <div key={location.pathname} className="animate-fade-up">
            {/* Pages are lazy chunks; keep the shell (sidebar, header, status bar) on screen
                while the chunk for the new route arrives instead of blanking the app. */}
            <Suspense
              fallback={
                <div className="grid place-items-center py-24 text-fg-muted">
                  <Spinner className="h-5 w-5" />
                </div>
              }
            >
              <Outlet />
            </Suspense>
          </div>
        </main>
      </div>

      <MobileNav onMore={() => setMobileOpen(true)} />
      <CommandPalette open={paletteOpen} onClose={() => setPaletteOpen(false)} />
    </div>
  );
}
