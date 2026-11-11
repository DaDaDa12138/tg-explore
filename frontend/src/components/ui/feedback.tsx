import { Loader2 } from "lucide-react";
import { cn } from "../../lib/cn";

// Kept as the single import site for feedback primitives; the implementations
// live in their own files now that they have grown.
export { Skeleton, SkeletonList, SkeletonCard } from "./skeleton";
export { EmptyState, ErrorState } from "./empty-state";
export type { EmptyStateProps, ErrorStateProps } from "./empty-state";

export function Spinner({ className }: { className?: string }) {
  return <Loader2 className={cn("h-4 w-4 animate-spin text-fg-muted", className)} aria-hidden />;
}
