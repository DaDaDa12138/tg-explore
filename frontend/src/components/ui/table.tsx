import type { HTMLAttributes, ReactNode, ThHTMLAttributes, TdHTMLAttributes } from "react";
import { cn } from "../../lib/cn";

/**
 * `scrollable` caps the wrapper height so long tables scroll inside the card
 * instead of pushing the page down; it is also what makes a sticky `thead`
 * actually stick, because the scroll container is then the wrapper itself.
 */
export function Table({
  className,
  children,
  scrollable,
  ...props
}: HTMLAttributes<HTMLTableElement> & { scrollable?: boolean }) {
  return (
    <div className={cn("w-full overflow-x-auto", scrollable && "max-h-[calc(100vh-20rem)] overflow-y-auto")}>
      <table className={cn("w-full min-w-full border-collapse text-left text-sm sm:min-w-[560px]", className)} {...props}>
        {children}
      </table>
    </div>
  );
}

export function Th({ className, children, ...props }: ThHTMLAttributes<HTMLTableCellElement>) {
  return (
    <th
      className={cn(
        "whitespace-nowrap border-b border-line bg-surface-2/60 px-3 py-2 text-[11px] font-semibold uppercase tracking-wide text-fg-subtle",
        className
      )}
      {...props}
    >
      {children}
    </th>
  );
}

export function Td({ className, children, ...props }: TdHTMLAttributes<HTMLTableCellElement>) {
  return (
    <td className={cn("border-b border-line/70 px-3 py-2.5 align-middle text-fg", className)} {...props}>
      {children}
    </td>
  );
}

export function Tr({ className, children, ...props }: HTMLAttributes<HTMLTableRowElement>) {
  return (
    <tr className={cn("transition hover:bg-surface-2/50", className)} {...props}>
      {children}
    </tr>
  );
}

export function TableEmpty({ colSpan, children }: { colSpan: number; children: ReactNode }) {
  return (
    <tr>
      <td colSpan={colSpan} className="px-3 py-10 text-center text-sm text-fg-muted">
        {children}
      </td>
    </tr>
  );
}
