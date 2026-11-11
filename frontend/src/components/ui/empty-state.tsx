import type { LucideIcon } from "lucide-react";
import type { ReactNode } from "react";
import { AlertTriangle, RotateCw } from "lucide-react";
import { cn } from "../../lib/cn";
import { Button } from "./button";

export interface EmptyStateProps {
  icon?: LucideIcon;
  title: ReactNode;
  description?: ReactNode;
  action?: ReactNode;
  className?: string;
  compact?: boolean;
}

export function EmptyState({ icon: Icon, title, description, action, className, compact = false }: EmptyStateProps) {
  return (
    <div
      className={cn(
        "flex flex-col items-center justify-center gap-3 text-center",
        compact ? "px-4 py-8" : "px-6 py-12",
        className
      )}
    >
      {Icon ? (
        <span className="grid h-11 w-11 place-items-center rounded-full border border-line bg-surface-2 text-fg-subtle">
          <Icon className="h-5 w-5" aria-hidden />
        </span>
      ) : null}
      <div>
        <p className="text-sm font-medium text-fg">{title}</p>
        {description ? (
          <p className="mx-auto mt-1 max-w-sm text-xs leading-relaxed text-fg-muted">{description}</p>
        ) : null}
      </div>
      {action}
    </div>
  );
}

export interface ErrorStateProps {
  message: ReactNode;
  onRetry?: () => void;
  className?: string;
}

export function ErrorState({ message, onRetry, className }: ErrorStateProps) {
  return (
    <div
      role="alert"
      className={cn(
        "flex flex-col items-center gap-3 rounded-card border border-danger/30 bg-danger/5 px-6 py-8 text-center",
        className
      )}
    >
      <AlertTriangle className="h-5 w-5 text-danger" aria-hidden />
      <p className="max-w-md text-sm text-fg">{message}</p>
      {onRetry ? (
        <Button size="sm" variant="secondary" icon={RotateCw} onClick={onRetry}>
          重试
        </Button>
      ) : null}
    </div>
  );
}
