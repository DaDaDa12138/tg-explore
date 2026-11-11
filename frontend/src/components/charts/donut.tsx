import { cn } from "../../lib/cn";
import { fmtNumber } from "../../lib/format";

export interface DonutSegment {
  label: string;
  value: number;
  color: string;
}

export interface DonutProps {
  segments: DonutSegment[];
  size?: number;
  thickness?: number;
  centerLabel?: string;
  centerValue?: string;
  className?: string;
  /** Render the value list under/next to the ring. */
  legend?: boolean;
}

export function Donut({ segments, size = 160, thickness = 16, centerLabel, centerValue, className, legend = false }: DonutProps) {
  const radius = (size - thickness) / 2;
  const circumference = 2 * Math.PI * radius;
  const total = segments.reduce((sum, segment) => sum + Math.max(0, segment.value), 0);
  const visible = segments.filter((segment) => Math.max(0, segment.value) > 0);
  const summary = visible.length
    ? visible.map((segment) => `${segment.label} ${fmtNumber(segment.value)}`).join("，")
    : "暂无数据";
  let offset = 0;

  const ring = (
    <div
      role="img"
      aria-label={(centerLabel ? `${centerLabel}：` : "") + summary}
      className="relative inline-flex items-center justify-center"
      style={{ width: size, height: size }}
    >
      <svg width={size} height={size} className="-rotate-90" aria-hidden="true">
        <circle cx={size / 2} cy={size / 2} r={radius} fill="none" strokeWidth={thickness} className="stroke-surface-3" />
        {total > 0
          ? visible.map((segment) => {
              const length = (Math.max(0, segment.value) / total) * circumference;
              // A round cap on a zero-length dash paints a dot, so empty segments are
              // dropped above and a lone segment fills the ring without a gap.
              const dash = visible.length === 1 ? circumference : Math.max(1, length - 2);
              const element = (
                <circle
                  key={segment.label}
                  cx={size / 2}
                  cy={size / 2}
                  r={radius}
                  fill="none"
                  strokeWidth={thickness}
                  strokeLinecap="round"
                  stroke={segment.color}
                  strokeDasharray={dash + " " + (circumference - dash)}
                  strokeDashoffset={-offset}
                  className="transition-all duration-500"
                />
              );
              offset += length;
              return element;
            })
          : null}
      </svg>
      <div className="absolute inset-0 flex flex-col items-center justify-center">
        {centerValue ? <span className="text-xl font-semibold tracking-tight text-fg">{centerValue}</span> : null}
        {centerLabel ? <span className="mt-0.5 text-[11px] text-fg-muted">{centerLabel}</span> : null}
      </div>
    </div>
  );

  if (!legend) return <div className={cn("inline-flex", className)}>{ring}</div>;

  return (
    <div className={cn("flex flex-wrap items-center justify-center gap-x-6 gap-y-3", className)}>
      {ring}
      <ul className="min-w-[140px] flex-1 space-y-1.5">
        {segments.map((segment) => {
          const share = total > 0 ? (Math.max(0, segment.value) / total) * 100 : 0;
          return (
            <li key={segment.label} className="flex items-center gap-2 text-xs">
              <span className="h-2 w-2 shrink-0 rounded-full" style={{ backgroundColor: segment.color }} aria-hidden />
              <span className="truncate text-fg-muted">{segment.label}</span>
              <span className="ml-auto font-medium tabular-nums text-fg">{fmtNumber(segment.value)}</span>
              <span className="w-10 text-right tabular-nums text-fg-subtle">{share.toFixed(0)}%</span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
