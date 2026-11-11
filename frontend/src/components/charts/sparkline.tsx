import { cn } from "../../lib/cn";

export interface SparklineProps {
  points: number[];
  width?: number;
  height?: number;
  className?: string;
  strokeClassName?: string;
}

export function Sparkline({ points, width = 120, height = 32, className, strokeClassName = "stroke-primary" }: SparklineProps) {
  if (points.length < 2) return <div className={cn("h-8", className)} />;
  const max = Math.max(...points, 1);
  const min = Math.min(...points, 0);
  const span = max - min || 1;
  const stepX = width / (points.length - 1);
  const path = points
    .map((value, index) => {
      const x = index * stepX;
      const y = height - 2 - ((value - min) / span) * (height - 4);
      return (index === 0 ? "M" : "L") + x.toFixed(1) + " " + y.toFixed(1);
    })
    .join(" ");
  return (
    <svg
      viewBox={"0 0 " + width + " " + height}
      className={cn("h-8 w-full", className)}
      preserveAspectRatio="none"
      aria-hidden="true"
    >
      <path d={path} fill="none" strokeWidth={1.5} className={strokeClassName} strokeLinejoin="round" strokeLinecap="round" />
    </svg>
  );
}
