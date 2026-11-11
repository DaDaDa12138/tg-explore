import type { LucideIcon } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "../../lib/cn";
import { Sparkline } from "../charts/sparkline";
import type { Tone } from "./badge";

const TONES: Record<Tone, string> = {
  neutral: "bg-surface-2 text-fg-muted",
  primary: "bg-primary/10 text-primary",
  success: "bg-success/10 text-success",
  warn: "bg-warn/10 text-warn",
  danger: "bg-danger/10 text-danger",
  info: "bg-info/10 text-info",
};

const STROKES: Record<Tone, string> = {
  neutral: "stroke-fg-subtle",
  primary: "stroke-primary",
  success: "stroke-success",
  warn: "stroke-warn",
  danger: "stroke-danger",
  info: "stroke-info",
};

export interface StatDelta {
  value: ReactNode;
  tone?: Tone;
  label?: ReactNode;
}

export interface StatCardProps {
  label: ReactNode;
  value: ReactNode;
  hint?: ReactNode;
  icon?: LucideIcon;
  tone?: Tone;
  className?: string;
  /** Tiny trend line under the number. */
  spark?: number[];
  delta?: StatDelta;
}

export function StatCard({ label, value, hint, icon: Icon, tone = "primary", className, spark, delta }: StatCardProps) {
  return (
    <div
      className={cn(
        "group relative overflow-hidden rounded-card border border-line bg-surface p-4 shadow-card transition-shadow duration-200 hover:shadow-lift",
        className
      )}
    >
      <div className="flex items-start justify-between gap-2">
        <p className="text-xs font-medium text-fg-muted">{label}</p>
        {Icon ? (
          <span className={cn("grid h-7 w-7 place-items-center rounded-lg", TONES[tone])}>
            <Icon className="h-4 w-4" aria-hidden />
          </span>
        ) : null}
      </div>
      <div className="mt-2 flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <p className="text-2xl font-semibold leading-none tracking-tight text-fg">{value}</p>
        {delta ? (
          <span className={cn("text-[11px] font-medium", delta.tone === "danger" ? "text-danger" : "text-fg-muted")}>
            {delta.value}
            {delta.label ? <span className="ml-1 font-normal text-fg-subtle">{delta.label}</span> : null}
          </span>
        ) : null}
      </div>
      {hint ? <p className="mt-2 text-xs text-fg-subtle">{hint}</p> : null}
      {spark && spark.length > 1 ? (
        <div className="pointer-events-none mt-3 -mb-1 opacity-70 transition-opacity group-hover:opacity-100">
          <Sparkline points={spark} height={26} strokeClassName={STROKES[tone]} />
        </div>
      ) : null}
    </div>
  );
}
