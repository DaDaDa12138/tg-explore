import * as RadixMenu from "@radix-ui/react-dropdown-menu";
import { Check, type LucideIcon } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "../../lib/cn";

export interface DropdownItem {
  label: ReactNode;
  icon?: LucideIcon;
  onSelect: () => void;
  danger?: boolean;
  disabled?: boolean;
  /** Draw a hairline above this item. */
  divider?: boolean;
  /** Render a leading check mark (for "current selection" menus). */
  checked?: boolean;
}

export interface DropdownMenuProps {
  trigger: ReactNode;
  items: DropdownItem[];
  align?: "left" | "right";
  className?: string;
  /** Optional caption above the items. */
  heading?: ReactNode;
  side?: "top" | "bottom";
}

/**
 * Radix dropdown: portalled (so overflow-hidden cards cannot clip it), roving
 * focus, typeahead and Escape handling come from the primitive.
 */
export function DropdownMenu({ trigger, items, align = "right", className, heading, side = "bottom" }: DropdownMenuProps) {
  return (
    <RadixMenu.Root>
      <RadixMenu.Trigger asChild>{trigger}</RadixMenu.Trigger>
      <RadixMenu.Portal>
        <RadixMenu.Content
          align={align === "right" ? "end" : "start"}
          side={side}
          sideOffset={6}
          collisionPadding={8}
          className={cn(
            "z-70 min-w-[188px] animate-pop overflow-hidden rounded-control border border-line bg-surface p-1 shadow-pop",
            className
          )}
        >
          {heading ? (
            <RadixMenu.Label className="px-2.5 pb-1 pt-1.5 text-[11px] font-medium uppercase tracking-wide text-fg-subtle">
              {heading}
            </RadixMenu.Label>
          ) : null}
          {items.map((item, index) => (
            <div key={`${item.label}-${index}`}>
              {item.divider ? <RadixMenu.Separator className="my-1 h-px bg-line" /> : null}
              <RadixMenu.Item
                disabled={item.disabled}
                onSelect={item.onSelect}
                className={cn(
                  "flex cursor-pointer select-none items-center gap-2 rounded-[7px] px-2.5 py-2 text-sm outline-hidden transition data-disabled:cursor-not-allowed data-disabled:opacity-50",
                  item.danger
                    ? "text-danger data-highlighted:bg-danger/10"
                    : "text-fg data-highlighted:bg-surface-2"
                )}
              >
                {item.checked ? (
                  <Check className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden />
                ) : item.icon ? (
                  <item.icon className="h-4 w-4 shrink-0 opacity-80" aria-hidden />
                ) : (
                  <span className="h-4 w-4 shrink-0" aria-hidden />
                )}
                <span className="truncate">{item.label}</span>
              </RadixMenu.Item>
            </div>
          ))}
        </RadixMenu.Content>
      </RadixMenu.Portal>
    </RadixMenu.Root>
  );
}
