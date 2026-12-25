import * as RadixTabs from "@radix-ui/react-tabs";
import type { LucideIcon } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "../../lib/cn";

export interface TabItem {
  value: string;
  label: ReactNode;
  count?: number;
  icon?: LucideIcon;
}

export interface TabsProps {
  items: TabItem[];
  value: string;
  onChange: (value: string) => void;
  variant?: "underline" | "segmented";
  className?: string;
  "aria-label"?: string;
}

/**
 * Radix tabs for keyboard behaviour (arrow keys, Home/End, roving tabindex).
 * Panels stay with the caller, so the API is still items + value + onChange.
 */
export function Tabs({ items, value, onChange, variant = "underline", className, ...rest }: TabsProps) {
  const label = rest["aria-label"] ?? "视图切换";
  if (variant === "segmented") {
    return (
      <RadixTabs.Root value={value} onValueChange={onChange} className={cn("min-w-0 max-w-full", className)}>
        <RadixTabs.List
          aria-label={label}
          className="inline-flex max-w-full items-center gap-1 overflow-x-auto rounded-control border border-line bg-surface-2 p-1 no-scrollbar"
        >
          {items.map((item) => (
            <RadixTabs.Trigger
              key={item.value}
              value={item.value}
              className={cn(
                "inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-[7px] px-2.5 py-1 text-xs font-medium transition",
                "text-fg-muted hover:text-fg",
                "data-[state=active]:bg-surface data-[state=active]:text-fg data-[state=active]:shadow-xs"
              )}
            >
              {item.icon ? <item.icon className="h-3.5 w-3.5" aria-hidden /> : null}
              {item.label}
              {typeof item.count === "number" ? (
                <span className="rounded-full bg-surface-3 px-1.5 text-[10px] text-fg-subtle data-[state=active]:bg-primary/15">
                  {item.count}
                </span>
              ) : null}
            </RadixTabs.Trigger>
          ))}
        </RadixTabs.List>
      </RadixTabs.Root>
    );
  }

  return (
    <RadixTabs.Root value={value} onValueChange={onChange} className={cn("min-w-0 max-w-full", className)}>
      <RadixTabs.List
        aria-label={label}
        className="flex max-w-full gap-1 overflow-x-auto border-b border-line no-scrollbar"
      >
        {items.map((item) => (
          <RadixTabs.Trigger
            key={item.value}
            value={item.value}
            className={cn(
              "relative -mb-px inline-flex shrink-0 items-center gap-1.5 border-b-2 px-3 py-2 text-sm font-medium transition",
              "border-transparent text-fg-muted hover:border-line-strong hover:text-fg",
              "data-[state=active]:border-primary data-[state=active]:text-fg"
            )}
          >
            {item.icon ? <item.icon className="h-4 w-4" aria-hidden /> : null}
            {item.label}
            {typeof item.count === "number" ? (
              <span className="rounded-full bg-surface-2 px-1.5 text-[11px] text-fg-muted">{item.count}</span>
            ) : null}
          </RadixTabs.Trigger>
        ))}
      </RadixTabs.List>
    </RadixTabs.Root>
  );
}
