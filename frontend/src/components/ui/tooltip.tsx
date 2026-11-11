import * as RadixTooltip from "@radix-ui/react-tooltip";
import type { ReactNode } from "react";
import { cn } from "../../lib/cn";

export interface TooltipProps {
  label: ReactNode;
  children: ReactNode;
  side?: "top" | "right" | "bottom" | "left";
  align?: "start" | "center" | "end";
  className?: string;
  /** Skip the wrapper element when the child already lays itself out. */
  bare?: boolean;
}

/**
 * Radix tooltip in a portal: no more clipped bubbles inside tables or cards,
 * and it opens on focus as well as hover.
 */
export function Tooltip({ label, children, side = "top", align = "center", className, bare = false }: TooltipProps) {
  if (label === null || label === undefined || label === "") return <>{children}</>;
  return (
    <RadixTooltip.Provider delayDuration={160} skipDelayDuration={120}>
      <RadixTooltip.Root>
        <RadixTooltip.Trigger asChild>
          <span className={cn(bare ? "contents" : "inline-flex min-w-0", className)}>{children}</span>
        </RadixTooltip.Trigger>
        <RadixTooltip.Portal>
          <RadixTooltip.Content
            side={side}
            align={align}
            sideOffset={6}
            collisionPadding={8}
            className="z-70 max-w-[280px] animate-pop rounded-md border border-line bg-surface px-2 py-1 text-[11px] font-normal leading-snug text-fg shadow-pop"
          >
            {label}
            <RadixTooltip.Arrow className="fill-surface" width={9} height={5} />
          </RadixTooltip.Content>
        </RadixTooltip.Portal>
      </RadixTooltip.Root>
    </RadixTooltip.Provider>
  );
}
