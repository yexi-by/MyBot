function stripTrailingZeros(text: string): string {
  return text.replace(/(\.\d*?[1-9])0+$|\.0+$/, "$1");
}

function pad2(value: number): string {
  return String(value).padStart(2, "0");
}

export function formatNumber(value: number | null | undefined): string {
  return typeof value === "number" && Number.isFinite(value)
    ? Math.round(value).toLocaleString("zh-CN")
    : "—";
}

export function formatCompactTokens(n: number | null | undefined): string {
  if (typeof n !== "number" || !Number.isFinite(n)) return "—";
  const sign = n < 0 ? "-" : "";
  const abs = Math.abs(n);
  const rounded = Math.round(abs);
  if (rounded < 1000) return sign + String(rounded);
  if (rounded < 1_000_000) {
    const k = rounded / 1000;
    if (Number(k.toFixed(1)) >= 1000) return sign + "1M";
    return sign + stripTrailingZeros(k.toFixed(1)) + "K";
  }
  if (rounded < 1_000_000_000) {
    const m = rounded / 1_000_000;
    const digits = m < 10 ? 2 : 1;
    if (Number(m.toFixed(digits)) >= 1000) return sign + "1B";
    return sign + stripTrailingZeros(m.toFixed(digits)) + "M";
  }
  const b = rounded / 1_000_000_000;
  const digits = b < 10 ? 2 : 1;
  return sign + stripTrailingZeros(b.toFixed(digits)) + "B";
}

const decimal = ["B", "KB", "MB", "GB", "TB"];
const binary = ["B", "KiB", "MiB", "GiB", "TiB"];
export function formatBytes(
  value: number | null | undefined,
  family: "decimal" | "binary" = "decimal",
): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  const base = family === "binary" ? 1024 : 1000;
  const units = family === "binary" ? binary : decimal;
  let size = value,
    index = 0;
  while (Math.abs(size) >= base && index < units.length - 1) {
    size /= base;
    index++;
  }
  const digits = index === 0 || size >= 100 ? 0 : size >= 10 ? 1 : 2;
  return (
    Number(size.toFixed(digits)).toLocaleString("zh-CN") + " " + units[index]
  );
}

export function formatDuration(
  seconds: number,
  opts?: { compact?: boolean },
): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "—";
  const compact = opts?.compact === true;
  const totalSeconds = Math.floor(seconds);
  if (totalSeconds < 60) {
    return compact ? `${totalSeconds}s` : `${totalSeconds} 秒`;
  }
  const minutes = Math.floor(totalSeconds / 60);
  if (minutes < 60) {
    return compact ? `${minutes}m` : `${minutes} 分钟`;
  }
  const hours = Math.floor(minutes / 60);
  const remMinutes = minutes % 60;
  if (hours < 24) {
    if (compact) return remMinutes > 0 ? `${hours}h ${remMinutes}m` : `${hours}h`;
    return remMinutes > 0 ? `${hours} 小时 ${remMinutes} 分` : `${hours} 小时`;
  }
  const days = Math.floor(hours / 24);
  const remHours = hours % 24;
  if (compact) return remHours > 0 ? `${days}d ${remHours}h` : `${days}d`;
  return remHours > 0 ? `${days} 天 ${remHours} 小时` : `${days} 天`;
}

export function formatCooldown(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return "0 秒";
  if (seconds < 60) return Math.ceil(seconds) + " 秒";
  return formatDuration(seconds);
}

export function formatClock(epochSeconds: number): string {
  return new Date(epochSeconds * 1000).toLocaleTimeString("zh-CN", {
    hour12: false,
  });
}

/** 同日仅显示时分秒，跨日补充月日，避免 14 小时后的恢复时间产生歧义。 */
export function formatDateTimeShort(epochSeconds: number, now = Date.now()): string {
  const date = new Date(epochSeconds * 1000);
  const current = new Date(now);
  if (date.toDateString() === current.toDateString()) return formatClock(epochSeconds);
  const md = date.toLocaleDateString("zh-CN", { month: "2-digit", day: "2-digit" });
  return md + " " + formatClock(epochSeconds);
}

/** 本地日期键，用于把时间线按自然日分组。 */
export function dayKey(epochSeconds: number): string {
  return new Date(epochSeconds * 1000).toDateString();
}

/** 时间线的日期分隔标题：今天、昨天或具体日期。 */
export function formatDay(epochSeconds: number, now = Date.now()): string {
  const date = new Date(epochSeconds * 1000);
  const start = (value: Date) => new Date(value.getFullYear(), value.getMonth(), value.getDate()).getTime();
  const days = Math.round((start(new Date(now)) - start(date)) / 86_400_000);
  const text = date.toLocaleDateString("zh-CN", { month: "long", day: "numeric", weekday: "short" });
  return days === 0 ? "今天 · " + text : days === 1 ? "昨天 · " + text : text;
}

export function formatRelative(
  epochSeconds: number,
  now = Date.now(),
  opts?: { compact?: boolean },
): string {
  if (!Number.isFinite(epochSeconds)) return "—";
  const delta = Math.max(0, now / 1000 - epochSeconds);
  if (delta < 10) return "刚刚";
  if (delta < 60) return `${Math.floor(delta)}s前`;
  if (delta < 3600) return `${Math.floor(delta / 60)}m前`;
  if (delta < 86400) return `${Math.floor(delta / 3600)}h前`;
  if (delta < 7 * 86400) return `${Math.floor(delta / 86400)}d前`;
  const date = new Date(epochSeconds * 1000);
  const current = new Date(now);
  const mm = pad2(date.getMonth() + 1);
  const dd = pad2(date.getDate());
  if (date.getFullYear() === current.getFullYear()) {
    if (opts?.compact) return `${mm}/${dd}`;
    return `${mm}/${dd} ${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
  }
  return `${date.getFullYear()}/${mm}/${dd}`;
}

export interface ScopeKey {
  bot: string;
  kind: "group" | "private";
  peer: string;
}
/** 运行时会话键形如 `机器人:group:群号`。 */
export function parseScopeKey(key: string): ScopeKey | null {
  const [bot, kind, ...rest] = key.split(":");
  if (!bot || (kind !== "group" && kind !== "private") || !rest.length)
    return null;
  return { bot, kind, peer: rest.join(":") };
}
