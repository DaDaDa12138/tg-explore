import { cn } from "../../lib/cn";
import type { Tone } from "./badge";

const TONES: Record<Tone, string> = {
  neutral: "bg-fg-subtle",
  primary: "bg-primary",
  success: "bg-success",
  warn: "bg-warn",
  danger: "bg-danger",
  info: "bg-info",
};

export interface ProgressBarProps {
  value?: number | null;
  tone?: Tone;
  className?: string;
  height?: number;
}

export function ProgressBar({ value, tone = "primary", className, height = 6 }: ProgressBarProps) {
  const clamped = Math.max(0, Math.min(100, value ?? 0));
  return (
    <div
      className={cn("w-full overflow-hidden rounded-full bg-surface-3", className)}
      style={{ height }}
      role="progressbar"
      aria-valuenow={Math.round(clamped)}
      aria-valuemin={0}
      aria-valuemax={100}
    >
      <div className={cn("h-full rounded-full transition-[width] duration-300", TONES[tone])} style={{ width: clamped + "%" }} />
    </div>
  );
}
