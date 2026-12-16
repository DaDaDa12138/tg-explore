const BYTE_UNITS = ["B", "KiB", "MiB", "GiB", "TiB"];

export function fmtBytes(value?: number | null, digits = 1): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  if (value < 1024) return value + " B";
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < BYTE_UNITS.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return size.toFixed(size >= 100 ? 0 : digits) + " " + BYTE_UNITS[unit];
}

export function fmtSpeed(bytesPerSecond?: number | null): string {
  if (!bytesPerSecond || bytesPerSecond <= 0) return "—";
  return fmtBytes(bytesPerSecond) + "/s";
}

export function fmtNumber(value?: number | null): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return value.toLocaleString("zh-CN");
}

export function fmtPercent(value?: number | null, digits = 0): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return value.toFixed(digits) + "%";
}

/** 95 -> "1 分 35 秒" */
export function fmtDuration(seconds?: number | null): string {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds) || seconds < 0) return "—";
  const total = Math.round(seconds);
  if (total < 60) return total + " 秒";
  const minutes = Math.floor(total / 60);
  if (minutes < 60) {
    const rest = total % 60;
    return rest ? minutes + " 分 " + rest + " 秒" : minutes + " 分钟";
  }
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest ? hours + " 小时 " + rest + " 分" : hours + " 小时";
}

/** Backend timestamps are naive UTC; treat missing zone information as UTC. */
export function toDate(value?: string | null): Date | null {
  if (!value) return null;
  const normalized = value.endsWith("Z") || value.includes("+") ? value : value + "Z";
  const date = new Date(normalized);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function fmtDate(value?: string | null): string {
  const date = toDate(value);
  if (!date) return value ? value : "—";
  return date.toLocaleString("zh-CN", { hour12: false });
}

export function fmtShortDate(value?: string | null): string {
  const date = toDate(value);
  if (!date) return value ? value : "—";
  return date.toLocaleString("zh-CN", { hour12: false, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

/**
 * Relative time. A timestamp in the future (clock skew between hosts, a retry
 * scheduled ahead) must never render as "-2 小时前", so anything at or past
 * "now" collapses to 刚刚.
 */
export function fmtAgo(value?: string | null): string {
  const date = toDate(value);
  if (!date) return "—";
  const diff = (Date.now() - date.getTime()) / 1000;
  if (diff < 1) return "刚刚";
  if (diff < 60) return Math.max(1, Math.round(diff)) + " 秒前";
  if (diff < 3600) return Math.round(diff / 60) + " 分钟前";
  if (diff < 86400) return Math.round(diff / 3600) + " 小时前";
  if (diff < 86400 * 30) return Math.round(diff / 86400) + " 天前";
  return date.toLocaleDateString("zh-CN");
}
