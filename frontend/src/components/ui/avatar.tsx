import { cn } from "../../lib/cn";

const PALETTES = [
  ["199 85% 52%", "205 90% 40%"],
  ["262 62% 60%", "276 60% 45%"],
  ["152 52% 45%", "168 55% 36%"],
  ["32 88% 55%", "12 80% 50%"],
  ["340 70% 58%", "356 68% 48%"],
  ["188 70% 45%", "204 80% 40%"],
];

function hash(seed: string): number {
  let value = 0;
  for (let index = 0; index < seed.length; index += 1) value = (value * 31 + seed.charCodeAt(index)) % 100000;
  return value;
}

function initials(name: string): string {
  const trimmed = name.trim();
  if (!trimmed) return "?";
  // CJK names read best as the last one or two characters.
  if (/[\u4e00-\u9fff]/.test(trimmed)) return trimmed.slice(-2);
  const words = trimmed.split(/[\s_.-]+/).filter(Boolean);
  if (words.length >= 2) return (words[0][0] + words[1][0]).toUpperCase();
  return trimmed.slice(0, 2).toUpperCase();
}

export interface AvatarProps {
  name: string;
  src?: string | null;
  size?: number;
  className?: string;
  /** Rounded square reads better for channels, circle for people. */
  shape?: "circle" | "square";
  online?: boolean;
}

export function Avatar({ name, src, size = 32, className, shape = "circle", online }: AvatarProps) {
  const palette = PALETTES[hash(name) % PALETTES.length];
  return (
    <span className={cn("relative inline-flex shrink-0", className)} style={{ width: size, height: size }}>
      {src ? (
        <img
          src={src}
          alt={name}
          width={size}
          height={size}
          className={cn("h-full w-full object-cover", shape === "circle" ? "rounded-full" : "rounded-[28%]")}
        />
      ) : (
        <span
          className={cn(
            "grid h-full w-full place-items-center font-semibold text-white",
            shape === "circle" ? "rounded-full" : "rounded-[28%]"
          )}
          style={{
            backgroundImage: "linear-gradient(135deg, hsl(" + palette[0] + "), hsl(" + palette[1] + "))",
            fontSize: Math.max(10, Math.round(size * 0.36)),
          }}
          aria-hidden
        >
          {initials(name)}
        </span>
      )}
      {online ? (
        <span
          className="absolute -bottom-0.5 -right-0.5 h-2.5 w-2.5 rounded-full border-2 border-surface bg-success"
          aria-hidden
        />
      ) : null}
    </span>
  );
}
