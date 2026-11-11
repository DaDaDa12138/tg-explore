import { NavLink } from "react-router";
import { LayoutDashboard, ListChecks, MoreHorizontal, Route as RouteIcon } from "lucide-react";
import { cn } from "../../lib/cn";

const ITEMS = [
  { to: "/", label: "概览", icon: LayoutDashboard, end: true },
  { to: "/routes", label: "规则", icon: RouteIcon, end: false },
  { to: "/deliveries", label: "投递", icon: ListChecks, end: false },
];

/** Bottom tab bar for phones; "更多" opens the full drawer. */
export function MobileNav({ onMore }: { onMore: () => void }) {
  return (
    <nav
      aria-label="主导航"
      className="glass fixed inset-x-0 bottom-0 z-30 border-t border-line pb-[env(safe-area-inset-bottom)] md:hidden"
    >
      <ul className="flex items-stretch">
        {ITEMS.map((item) => (
          <li key={item.to} className="flex-1">
            <NavLink
              to={item.to}
              end={item.end}
              className={({ isActive }) =>
                cn(
                  "flex h-14 flex-col items-center justify-center gap-1 text-[11px] transition",
                  isActive ? "text-primary" : "text-fg-muted"
                )
              }
            >
              <item.icon className="h-5 w-5" aria-hidden />
              {item.label}
            </NavLink>
          </li>
        ))}
        <li className="flex-1">
          <button
            type="button"
            onClick={onMore}
            className="flex h-14 w-full flex-col items-center justify-center gap-1 text-[11px] text-fg-muted transition active:text-primary"
          >
            <MoreHorizontal className="h-5 w-5" aria-hidden />
            更多
          </button>
        </li>
      </ul>
    </nav>
  );
}
