import { useId, useMemo, useState } from "react";
import { cn } from "../../lib/cn";
import { fmtNumber } from "../../lib/format";

export interface AreaSeries {
  key: string;
  label: string;
  color: string;
}

export interface AreaPoint {
  label: string;
  values: Record<string, number>;
}

export interface AreaChartProps {
  data: AreaPoint[];
  series: AreaSeries[];
  height?: number;
  className?: string;
  emptyLabel?: string;
  /** Unit suffix in the tooltip, e.g. "条". */
  unit?: string;
  /** Custom value formatting for the axis and the tooltip, e.g. bytes. */
  format?: (value: number) => string;
}

const WIDTH = 720;

function niceCeil(value: number): number {
  const magnitude = Math.pow(10, Math.floor(Math.log10(Math.max(1, value))));
  const candidates = [1, 2, 2.5, 5, 10].map((factor) => factor * magnitude);
  const picked = candidates.find((candidate) => candidate >= value) ?? candidates[candidates.length - 1];
  return Math.max(4, Math.ceil(picked / 4) * 4);
}

function smoothPath(points: { x: number; y: number }[]): string {
  if (!points.length) return "";
  if (points.length < 3) return points.map((point, index) => (index ? "L" : "M") + point.x + " " + point.y).join(" ");
  let path = "M" + points[0].x + " " + points[0].y;
  for (let index = 1; index < points.length; index += 1) {
    const previous = points[index - 1];
    const current = points[index];
    const midX = (previous.x + current.x) / 2;
    path += " C" + midX + " " + previous.y + " " + midX + " " + current.y + " " + current.x + " " + current.y;
  }
  return path;
}

/**
 * Two-series area chart with a hover crosshair. Hand-rolled SVG keeps the
 * bundle small and lets the colours follow the CSS theme variables.
 */
export function AreaChart({ data, series, height = 220, className, emptyLabel = "暂无数据", unit = "条", format }: AreaChartProps) {
  const [active, setActive] = useState<number | null>(null);
  // Byte labels ("53.3 GB") are wider than "120", so the axis gutter grows with format.
  const PADDING = { top: 14, right: 10, bottom: 24, left: format ? 54 : 36 };
  const rawId = useId();
  const id = rawId.replace(/[^a-zA-Z0-9]/g, "");

  const innerWidth = WIDTH - PADDING.left - PADDING.right;
  const innerHeight = height - PADDING.top - PADDING.bottom;
  const peak = Math.max(1, ...data.flatMap((point) => series.map((item) => point.values[item.key] ?? 0)));
  const max = niceCeil(peak);
  const step = data.length > 1 ? innerWidth / (data.length - 1) : innerWidth;
  const scaleY = (value: number) => PADDING.top + innerHeight * (1 - value / max);
  const gridValues = [0, 0.25, 0.5, 0.75, 1].map((ratio) => max * ratio);
  const total = useMemo(
    () => data.reduce((sum, point) => sum + series.reduce((inner, item) => inner + (point.values[item.key] ?? 0), 0), 0),
    [data, series]
  );

  if (!data.length || total === 0) {
    return (
      <div
        className={cn(
          "flex items-center justify-center rounded-control border border-dashed border-line bg-surface/40 px-4 text-center text-xs text-fg-subtle",
          className
        )}
        style={{ height }}
        role="status"
      >
        {emptyLabel}
      </div>
    );
  }

  const pointsFor = (key: string) =>
    data.map((point, index) => ({ x: PADDING.left + index * step, y: scaleY(point.values[key] ?? 0) }));

  const handleMove = (event: React.PointerEvent<SVGSVGElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    if (!rect.width) return;
    const ratio = ((event.clientX - rect.left) / rect.width) * WIDTH;
    const index = Math.round((ratio - PADDING.left) / (step || 1));
    setActive(Math.max(0, Math.min(data.length - 1, index)));
  };

  const activePoint = active === null ? null : data[active];
  const activeLeft = active === null ? 0 : ((PADDING.left + active * step) / WIDTH) * 100;

  return (
    <div className={cn("relative w-full", className)}>
      <svg
        viewBox={"0 0 " + WIDTH + " " + height}
        className="h-auto w-full touch-none"
        role="img"
        aria-label={series.map((item) => item.label).join("、") + "趋势"}
        onPointerMove={handleMove}
        onPointerLeave={() => setActive(null)}
      >
        <defs>
          {series.map((item) => (
            <linearGradient key={item.key} id={id + "-" + item.key} x1="0" x2="0" y1="0" y2="1">
              <stop offset="0%" style={{ stopColor: item.color, stopOpacity: 0.28 }} />
              <stop offset="100%" style={{ stopColor: item.color, stopOpacity: 0.02 }} />
            </linearGradient>
          ))}
        </defs>

        {gridValues.map((value) => (
          <g key={value}>
            <line
              x1={PADDING.left}
              x2={WIDTH - PADDING.right}
              y1={scaleY(value)}
              y2={scaleY(value)}
              className="stroke-line"
              strokeDasharray={value === 0 ? undefined : "3 5"}
              strokeWidth={1}
            />
            <text x={PADDING.left - 6} y={scaleY(value) + 3} textAnchor="end" className="fill-fg-subtle" fontSize={9}>
              {format ? format(value) : fmtNumber(value)}
            </text>
          </g>
        ))}

        {series.map((item) => {
          const points = pointsFor(item.key);
          if (!points.length) return null;
          const line = smoothPath(points);
          const area = line + " L" + points[points.length - 1].x + " " + (PADDING.top + innerHeight) + " L" + points[0].x + " " + (PADDING.top + innerHeight) + " Z";
          return (
            <g key={item.key}>
              <path d={area} fill={"url(#" + id + "-" + item.key + ")"} />
              <path d={line} fill="none" strokeWidth={2} strokeLinecap="round" style={{ stroke: item.color }} />
            </g>
          );
        })}

        {active !== null ? (
          <g>
            <line
              x1={PADDING.left + active * step}
              x2={PADDING.left + active * step}
              y1={PADDING.top}
              y2={PADDING.top + innerHeight}
              className="stroke-line-strong"
              strokeDasharray="3 3"
            />
            {series.map((item) => (
              <circle
                key={item.key}
                cx={PADDING.left + active * step}
                cy={scaleY(data[active].values[item.key] ?? 0)}
                r={3.5}
                style={{ fill: item.color }}
                stroke="hsl(var(--surface))"
                strokeWidth={2}
              />
            ))}
          </g>
        ) : null}

        {data.map((point, index) =>
          index % Math.max(1, Math.ceil(data.length / 8)) === 0 ? (
            <text
              key={point.label + index}
              x={PADDING.left + index * step}
              y={height - 7}
              textAnchor="middle"
              className="fill-fg-subtle"
              fontSize={9}
            >
              {point.label}
            </text>
          ) : null
        )}
      </svg>

      {activePoint ? (
        <div
          className="pointer-events-none absolute top-0 z-10 -translate-x-1/2 rounded-control border border-line bg-surface/95 px-2 py-1.5 text-[11px] shadow-pop backdrop-blur-sm"
          style={{ left: Math.min(88, Math.max(12, activeLeft)) + "%" }}
        >
          <div className="mb-1 font-medium text-fg">{activePoint.label}</div>
          {series.map((item) => (
            <div key={item.key} className="flex items-center gap-1.5 text-fg-muted">
              <span className="h-1.5 w-1.5 rounded-full" style={{ backgroundColor: item.color }} aria-hidden />
              <span>{item.label}</span>
              <span className="ml-auto font-medium tabular-nums text-fg">
                {format
                  ? format(activePoint.values[item.key] ?? 0)
                  : fmtNumber(activePoint.values[item.key] ?? 0) + " " + unit}
              </span>
            </div>
          ))}
        </div>
      ) : null}

      {total === 0 ? <p className="mt-1 text-center text-xs text-fg-subtle">{emptyLabel}</p> : null}
    </div>
  );
}
