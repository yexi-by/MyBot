import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, errorMessage, get, post } from "./api";
import { formatDuration } from "./format";
import { runtimeResource, toolsResource, useResource } from "./resource";
import { object } from "./types";
import type {
  Category,
  Json,
  ObjectValue,
  QQMessage,
  SessionDetail,
  SessionEntry,
  SubagentDetail,
  Tool,
  TurnContext,
} from "./types";
import { confirm, toast } from "./ui";

export const sessionRoute = (key: string) => "/sessions/" + encodeURIComponent(key);
export const subagentRoute = (key: string, id: string) =>
  sessionRoute(key) + "/subagents/" + encodeURIComponent(id);

/** 排队、运行、重试或压缩中的会话不能直接重置，查看器也按更短间隔刷新。 */
export const isBusy = (state: string | undefined) =>
  state === "queued" || state === "running" || state === "compacting" || state === "retrying";

export const isSubagentActive = (state: string | undefined) =>
  state === "queued" ||
  state === "running" ||
  state === "retrying" ||
  state === "compacting" ||
  state === "waiting_input";

export const isSubagentExecuting = (state: string | undefined) =>
  state === "running" || state === "retrying" || state === "compacting";

/** 子代理步数文案：max_steps 为 0 表示无步数上限。 */
export const formatSubagentSteps = (step: number, maxSteps: number) =>
  maxSteps > 0 ? `${step}/${maxSteps} 步` : `${step} 步`;

/** 完整工具目录元数据（保留分类、说明与参数 Schema，供检查器与标题映射共用）。 */
export interface ToolCatalog {
  tools: Tool[];
  categories: Category[];
  byName: Map<string, Tool>;
  titles: Map<string, string>;
  categoryLabels: Map<string, string>;
  loading: boolean;
  error: string;
}

const META_TOOL_TITLES: Record<string, string> = {
  qq__search_tools: "搜索扩展工具",
  qq__call_tool: "调用扩展工具",
  qq__read_spill: "读取转存输出",
};

export function useToolCatalog(): ToolCatalog {
  const { data, loading, error } = useResource(toolsResource);
  return useMemo(() => {
    const tools = data?.tools ?? [];
    const categories = data?.categories ?? [];
    const byName = new Map<string, Tool>();
    const titles = new Map<string, string>(Object.entries(META_TOOL_TITLES));
    for (const tool of tools) {
      byName.set(tool.name, tool);
      titles.set(tool.name, tool.title);
    }
    const categoryLabels = new Map<string, string>();
    for (const cat of categories) {
      categoryLabels.set(cat.id, cat.label);
    }
    return { tools, categories, byName, titles, categoryLabels, loading, error };
  }, [data, loading, error]);
}

/** 按钮内联二次确认：首次点击进入确认态（超时自动复位），二次点击执行动作并维护 busy 状态。 */
export function useInlineConfirm(
  action: () => Promise<void> | void,
  timeoutMs = 3000,
): {
  armed: boolean;
  busy: boolean;
  trigger: () => void;
  cancel: () => void;
} {
  const [armed, setArmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const actionRef = useRef(action);
  actionRef.current = action;

  const cancel = useCallback(() => {
    clearTimeout(timerRef.current);
    timerRef.current = undefined;
    setArmed(false);
  }, []);

  useEffect(() => () => clearTimeout(timerRef.current), []);

  const trigger = useCallback(() => {
    if (busy) return;
    if (!armed) {
      setArmed(true);
      clearTimeout(timerRef.current);
      timerRef.current = setTimeout(() => {
        timerRef.current = undefined;
        setArmed(false);
      }, timeoutMs);
      return;
    }
    clearTimeout(timerRef.current);
    timerRef.current = undefined;
    setArmed(false);
    setBusy(true);
    Promise.resolve(actionRef.current()).finally(() => {
      setBusy(false);
    });
  }, [armed, busy, timeoutMs]);

  return { armed, busy, trigger, cancel };
}

/** 统一计算当前/累计缓存命中率。 */
export interface CacheHitStats {
  /** 主展示命中率（有累计统计时优先展示累计，否则展示本次）。 */
  ratio: number | null;
  /** 本次请求缓存命中率。 */
  currentRatio: number | null;
  /** 累计缓存命中率。 */
  cumulativeRatio: number | null;
  cumulative: boolean;
  cachedTokens: number;
  cachedTotal: number;
  promptTotal: number;
}

export function cacheHitStats(context: TurnContext): CacheHitStats {
  const cachedTokens = typeof context.cached_tokens === "number" ? context.cached_tokens : 0;
  const cachedTotal = typeof context.cached_tokens_total === "number" ? context.cached_tokens_total : 0;
  const promptTotal = typeof context.prompt_tokens_total === "number" ? context.prompt_tokens_total : 0;
  const hasCumulative = promptTotal > 0;

  const cumulativeRatio = hasCumulative
    ? Math.min(
        100,
        Math.max(
          0,
          Math.round(
            (typeof context.cache_hit_rate === "number"
              ? context.cache_hit_rate
              : cachedTotal / promptTotal) * 100,
          ),
        ),
      )
    : null;

  const currentRatio =
    typeof context.input_tokens === "number" &&
    context.input_tokens > 0 &&
    typeof context.cached_tokens === "number"
      ? Math.min(100, Math.max(0, Math.round((context.cached_tokens / context.input_tokens) * 100)))
      : null;

  return {
    ratio: cumulativeRatio ?? currentRatio,
    currentRatio,
    cumulativeRatio,
    cumulative: cumulativeRatio !== null,
    cachedTokens,
    cachedTotal,
    promptTotal,
  };
}

/** 提取模型短标，完整模型名用于悬停提示。 */
export function shortModelName(model: string): string {
  const trimmed = model.trim();
  if (!trimmed) return "";
  const slash = trimmed.lastIndexOf("/");
  return slash >= 0 && slash < trimmed.length - 1 ? trimmed.slice(slash + 1) : trimmed;
}

/** 紧凑耗时：毫秒 / 秒 / 分时。 */
export function formatCompactElapsed(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "—";
  if (seconds < 1) return `${Math.round(seconds * 1000)}ms`;
  if (seconds < 10) return `${seconds.toFixed(1)}s`;
  if (seconds < 60) return `${Math.round(seconds)}s`;
  return formatDuration(seconds, { compact: true });
}

/** 估算纯文本字数、行数、字节数与大致 token 规模（用于系统提示与负载预览）。 */
export function estimateTextStats(text: string): {
  chars: number;
  lines: number;
  bytes: number;
  estTokens: number;
} {
  if (!text) return { chars: 0, lines: 0, bytes: 0, estTokens: 0 };
  const chars = text.length;
  let lines = 1;
  let cjk = 0;
  let bytes = 0;
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i);
    if (code === 10) lines++;
    if (code <= 0x7f) {
      bytes += 1;
    } else if (code <= 0x7ff) {
      bytes += 2;
    } else {
      bytes += 3;
      if (code >= 0x4e00 && code <= 0x9fff) cjk++;
    }
  }
  const nonCjk = Math.max(0, chars - cjk);
  const estTokens = Math.max(1, Math.round(cjk * 0.72 + nonCjk * 0.28));
  return { chars, lines, bytes, estTokens };
}

function cleanOneLine(value: string, max = 110): string {
  const one = value.replace(/\s+/g, " ").trim();
  return one.length > max ? one.slice(0, max - 1) + "…" : one;
}

const ARG_SUMMARY_KEYS = [
  "command",
  "cmd",
  "path",
  "file_path",
  "file",
  "dir",
  "directory",
  "url",
  "uri",
  "query",
  "q",
  "pattern",
  "title",
  "task",
  "prompt",
  "note",
  "message",
  "text",
  "name",
  "subagent_id",
  "spill_id",
  "target_group_id",
  "group_id",
  "target_user_id",
  "user_id",
  "message_id",
  "key",
];

/** 从工具调用参数中提取单行高信噪比摘要（命令 / 路径 / URL / 关键词等）。 */
export function summarizeToolCallArgs(name: string, args: Json): string {
  if (args === null || args === undefined) return "";
  if (typeof args === "string") return cleanOneLine(args);
  if (typeof args !== "object" || Array.isArray(args)) return cleanOneLine(String(args));

  const record = object(args);
  if (name === "qq__call_tool" && typeof record.name === "string") {
    const inner = record.arguments !== undefined ? summarizeToolCallArgs(record.name, record.arguments) : "";
    return cleanOneLine(inner ? `${record.name} · ${inner}` : record.name);
  }
  if (name === "qq__read_spill" && typeof record.spill_id === "string") {
    const offset = typeof record.offset === "number" ? ` @${record.offset}` : "";
    return cleanOneLine(`${record.spill_id}${offset}`);
  }
  if (name.startsWith("timer__")) {
    const parts: string[] = [];
    if (typeof record.delay_seconds === "number") {
      parts.push(formatDuration(record.delay_seconds, { compact: true }));
    }
    if (typeof record.note === "string" && record.note.trim()) {
      parts.push(record.note.trim());
    }
    if (parts.length) return cleanOneLine(parts.join(" · "));
  }

  for (const key of ARG_SUMMARY_KEYS) {
    const raw = record[key];
    if (typeof raw === "string" && raw.trim()) {
      return cleanOneLine(raw);
    }
    if (typeof raw === "number") {
      return `${key}=${raw}`;
    }
  }

  const entries = Object.entries(record).filter(([, v]) => v !== undefined && v !== null && v !== "");
  if (!entries.length) return "";
  const compact: string[] = [];
  for (const [k, v] of entries.slice(0, 2)) {
    if (typeof v === "string") compact.push(`${k}=${cleanOneLine(v, 48)}`);
    else if (typeof v === "number" || typeof v === "boolean") compact.push(`${k}=${String(v)}`);
    else if (Array.isArray(v)) compact.push(`${k}=[${v.length}]`);
    else compact.push(`${k}={…}`);
  }
  return cleanOneLine(compact.join(" · "));
}

/** 轻量字符串指纹，用于无天然 ID 的上下文条目构造稳定 React Key。 */
function shortHash(input: string): string {
  let hash = 5381;
  const len = Math.min(input.length, 256);
  for (let i = 0; i < len; i++) {
    hash = ((hash << 5) + hash + input.charCodeAt(i)) >>> 0;
  }
  return hash.toString(36);
}

/** 计算单条上下文项的稳定基础键（不依赖数组绝对下标）。 */
export function entryFingerprint(entry: SessionEntry): string {
  const prefix = `${entry.kind}:${entry.turn ?? "n"}:${entry.at ?? "x"}`;
  switch (entry.kind) {
    case "call":
      return `call:${entry.id}`;
    case "result":
      return `result:${entry.call_id}`;
    case "history":
      return `history:${entry.message.message_id || `${entry.message.sender_id}:${entry.message.time}`}`;
    case "wake":
      return `wake:${entry.turn ?? "n"}:${entry.messages[0]?.message_id ?? entry.at ?? "x"}:${entry.messages.length}`;
    case "boundary":
      return `boundary:${entry.turn ?? "n"}:${entry.at ?? "x"}:${entry.outcome}`;
    case "task":
      return `${prefix}:${shortHash(entry.title + "|" + entry.task)}`;
    case "steer":
      return `${prefix}:${entry.resume ? "r" : "s"}:${shortHash(entry.messages.map((m) => m.text).join("|"))}`;
    case "knowledge":
      return `${prefix}:${shortHash(entry.files.map((f) => f.path).join(","))}`;
    case "media":
      return `${prefix}:${entry.items.map((item) => `${item.type}:${item.bytes}:${item.name ?? ""}`).join(",")}`;
    case "notice":
      return `${prefix}:${shortHash(entry.messages.join("|"))}`;
    case "assistant":
    case "system":
    case "transfer":
      return `${prefix}:${shortHash(entry.text)}`;
    case "summary":
      return `${prefix}:${entry.origin ?? ""}:${shortHash(entry.text)}`;
    case "other":
      return `${prefix}:${shortHash(entry.label + "|" + entry.text)}`;
  }
}

/** 为任意列表生成稳定去重键（仅在完全相同指纹碰撞时追加同键序数，不受列表头部裁剪影响）。 */
export function assignStableKeys<T>(items: readonly T[], baseKeyOf: (item: T) => string): Array<{ key: string; item: T }> {
  const counts = new Map<string, number>();
  return items.map((item) => {
    const base = baseKeyOf(item);
    const seen = counts.get(base) ?? 0;
    counts.set(base, seen + 1);
    return { key: seen === 0 ? base : `${base}#${seen}`, item };
  });
}

export function blockFingerprint(block: TimelineBlock): string {
  if (block.type === "turn") return `turn:${block.turn}`;
  return `standalone:${entryFingerprint(block.entry)}`;
}

/**
 * QQ 消息段或发送参数中的一段转成可读文字。NapCat 消息段的字段在 data 里，
 * 发送工具的 parts 字段直接在段上；媒体、卡片和转发只显示类型。
 */
export function segmentText(segment: Json): string {
  const part = object(segment);
  const data = part.data !== undefined ? object(part.data) : part;
  const value = (...keys: string[]) => {
    for (const key of keys) {
      const item = data[key];
      if (typeof item === "string" || typeof item === "number") return String(item);
    }
    return "";
  };
  switch (part.type) {
    case "text":
      return value("text");
    case "at":
      return value("qq") === "all" ? "@全体成员 " : "@" + (value("name") || value("qq")) + " ";
    case "reply":
      return "[回复 " + value("id", "message_id") + "] ";
    case "face":
      return "[表情]";
    case "mface":
      return "[商城表情]";
    case "image":
      return value("summary") || "[图片]";
    case "record":
      return "[语音]";
    case "video":
      return "[视频]";
    case "file":
      return "[文件" + (value("name", "file") ? " " + value("name", "file") : "") + "]";
    case "forward":
      return "[合并转发]";
    case "json":
    case "xml":
      return "[卡片消息]";
    case "poke":
      return "[戳一戳]";
    case "dice":
      return "[骰子]";
    case "rps":
      return "[猜拳]";
    case "ai_voice":
      return "[AI 语音] " + value("text");
    case "markdown":
      return value("content") || "[Markdown]";
    default:
      return "[" + String(part.type ?? "未知内容") + "]";
  }
}

export function messageText(segments: Json[]): string {
  return segments.map(segmentText).join("").trim();
}

/** 发送工具参数里的消息正文；其他工具返回 null。 */
export function sendPreview(name: string, args: Json): string | null {
  if (name !== "qq__send_message") return null;
  const parts = object(args).parts;
  return Array.isArray(parts) ? messageText(parts) : null;
}

export function senderLabel(message: QQMessage, botId: string): string {
  const name = message.sender_name || message.sender_id;
  return message.sender_id === botId ? name + "（机器人）" : name;
}

export type TimelineBlock =
  | { type: "entry"; entry: SessionEntry }
  | { type: "turn"; turn: number; entries: SessionEntry[] };

/**
 * 按上下文原顺序分段：系统提示、压缩摘要和切换模型转入的资料单独成块，
 * 其余条目按所属轮次合并为一段。
 */
export function groupEntries(entries: SessionEntry[]): TimelineBlock[] {
  const blocks: TimelineBlock[] = [];
  for (const entry of entries) {
    if (
      entry.turn === null ||
      entry.kind === "system" ||
      entry.kind === "summary" ||
      entry.kind === "transfer"
    ) {
      blocks.push({ type: "entry", entry });
      continue;
    }
    const last = blocks.at(-1);
    if (last?.type === "turn" && last.turn === entry.turn) last.entries.push(entry);
    else blocks.push({ type: "turn", turn: entry.turn, entries: [entry] });
  }
  return blocks;
}

export const pretty = (value: Json | undefined) =>
  typeof value === "string" ? value : JSON.stringify(value ?? null, null, 2);

/** 零序列化深比较（遇到同一引用立即 O(1) 返回），用于轮询去重与未变条目引用复用。 */
export function sameJsonValue(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (a === null || b === null || typeof a !== "object" || typeof b !== "object") return false;
  if (Array.isArray(a)) {
    if (!Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i++) {
      if (!sameJsonValue(a[i], b[i])) return false;
    }
    return true;
  }
  if (Array.isArray(b)) return false;
  const objA = a as Record<string, unknown>;
  const objB = b as Record<string, unknown>;
  const keysA = Object.keys(objA);
  const keysB = Object.keys(objB);
  if (keysA.length !== keysB.length) return false;
  for (let i = 0; i < keysA.length; i++) {
    const key = keysA[i];
    if (!Object.hasOwn(objB, key) || !sameJsonValue(objA[key], objB[key])) return false;
  }
  return true;
}

/**
 * 轮询收到全量新条目数组时，复用内容未变的旧条目对象引用，
 * 避免 React.memo 失效与已完成轮次反复重渲染。
 */
export function reuseUnchangedEntries(
  prev: SessionEntry[] | null,
  next: SessionEntry[] | null,
): SessionEntry[] | null {
  if (!prev || !next || prev.length === 0) return next;

  let allSame = prev.length === next.length;
  let pool: Map<string, SessionEntry[]> | null = null;
  const result = new Array<SessionEntry>(next.length);

  for (let i = 0; i < next.length; i++) {
    const item = next[i];
    if (i < prev.length && sameJsonValue(prev[i], item)) {
      result[i] = prev[i];
      continue;
    }
    allSame = false;
    if (pool === null) {
      pool = new Map<string, SessionEntry[]>();
      for (let j = i; j < prev.length; j++) {
        const fp = entryFingerprint(prev[j]);
        const bucket = pool.get(fp);
        if (bucket) bucket.push(prev[j]);
        else pool.set(fp, [prev[j]]);
      }
    }
    const bucket = pool.get(entryFingerprint(item));
    let matched: SessionEntry | undefined;
    if (bucket) {
      for (let k = 0; k < bucket.length; k++) {
        if (sameJsonValue(bucket[k], item)) {
          matched = bucket[k];
          bucket.splice(k, 1);
          break;
        }
      }
    }
    result[i] = matched ?? item;
  }
  return allSame ? prev : result;
}

/** 复用内容完全未变的 TimelineBlock 引用，保证历史轮次直接命中 React.memo。 */
export function stabilizeBlocks(
  prev: TimelineBlock[],
  next: TimelineBlock[],
): TimelineBlock[] {
  if (!prev.length) return next;
  let allSame = prev.length === next.length;
  const prevByTurn = new Map<number, Extract<TimelineBlock, { type: "turn" }>>();
  for (const block of prev) {
    if (block.type === "turn") prevByTurn.set(block.turn, block);
  }
  const result = next.map((block, index) => {
    const direct = prev[index];
    if (block.type === "entry") {
      if (direct?.type === "entry" && direct.entry === block.entry) return direct;
      allSame = false;
      return block;
    }
    const candidate =
      direct?.type === "turn" && direct.turn === block.turn
        ? direct
        : prevByTurn.get(block.turn);
    if (
      candidate &&
      candidate.entries.length === block.entries.length &&
      candidate.entries.every((entry, idx) => entry === block.entries[idx])
    ) {
      if (candidate !== direct) allSame = false;
      return candidate;
    }
    allSame = false;
    return block;
  });
  return allSame ? prev : result;
}

function mergeDetailSnapshot<T extends { entries: SessionEntry[] | null }>(
  prev: T | null,
  next: T,
  sameIdentity: boolean,
): T {
  if (!sameIdentity || prev === null) return next;
  const entries =
    next.entries === null
      ? prev.entries
      : reuseUnchangedEntries(prev.entries, next.entries);
  const candidate = { ...next, entries };
  return sameJsonValue(prev, candidate) ? prev : candidate;
}

interface DetailState {
  detail: SessionDetail | null;
  missing: boolean;
  error: string;
  loading: boolean;
}
const blank: DetailState = { detail: null, missing: false, error: "", loading: true };

/**
 * 轮询会话详情：处理中每 2 秒、空闲或尚未建立时每 10 秒，页面隐藏时暂停。
 * 带上已有的会话和版本，服务端未变化时只返回摘要字段，条目沿用上次结果。
 * `signal` 取自运行摘要；它变化（会话建立、新一轮开始或结束、重置）时立即刷新，不等下一次轮询。
 */
export function useSessionDetail(key: string, signal: string) {
  const [state, setState] = useState<DetailState>(blank);
  const reload = useRef<() => void>(() => {});
  const lastSignal = useRef(signal);
  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let held: SessionDetail | null = null;
    let sequence = 0;
    setState(blank);
    const load = async () => {
      clearTimeout(timer);
      if (cancelled || document.hidden) return;
      const request = ++sequence;
      const params = new URLSearchParams({ key });
      if (held) {
        params.set("since", String(held.version));
        params.set("session", held.session_id);
      }
      try {
        const next = await get<SessionDetail>("/api/sessions/detail?" + params.toString());
        if (cancelled || request !== sequence) return;
        const merged = mergeDetailSnapshot(held, next, held?.session_id === next.session_id);
        const unchanged = merged === held;
        held = merged;
        setState((current) => {
          if (unchanged && current.detail === held && !current.missing && !current.error && !current.loading) {
            return current;
          }
          return { detail: held, missing: false, error: "", loading: false };
        });
      } catch (error) {
        if (cancelled || request !== sequence) return;
        if (error instanceof ApiError && error.status === 404) {
          held = null;
          setState({ detail: null, missing: true, error: "", loading: false });
        } else setState((current) => ({ ...current, error: errorMessage(error), loading: false }));
      }
      timer = setTimeout(
        () => void load(),
        isBusy(held?.state) || (held?.active_subagents ?? 0) > 0 ? 2000 : 10_000,
      );
    };
    reload.current = () => void load();
    const visible = () => {
      if (!document.hidden) void load();
    };
    document.addEventListener("visibilitychange", visible);
    void load();
    return () => {
      cancelled = true;
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [key]);
  useEffect(() => {
    if (lastSignal.current === signal) return;
    lastSignal.current = signal;
    reload.current();
  }, [signal]);
  const refresh = useCallback(() => reload.current(), []);
  return { ...state, refresh };
}

interface SubagentDetailState {
  detail: SubagentDetail | null;
  missing: boolean;
  error: string;
  loading: boolean;
}
const blankSubagent: SubagentDetailState = { detail: null, missing: false, error: "", loading: true };

/** 轮询单个子代理详情：运行中每 2 秒、结束后每 10 秒，带版本号避免重复传输全部条目。 */
export function useSubagentDetail(id: string, signal: string) {
  const [state, setState] = useState<SubagentDetailState>(blankSubagent);
  const reload = useRef<() => void>(() => {});
  const lastSignal = useRef(signal);
  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let held: SubagentDetail | null = null;
    let sequence = 0;
    setState(blankSubagent);
    const load = async () => {
      clearTimeout(timer);
      if (cancelled || document.hidden) return;
      const request = ++sequence;
      const params = new URLSearchParams({ id });
      if (held) params.set("since", String(held.version));
      try {
        const next = await get<SubagentDetail>("/api/subagents/detail?" + params.toString());
        if (cancelled || request !== sequence) return;
        const merged = mergeDetailSnapshot(held, next, held?.subagent_id === next.subagent_id);
        const unchanged = merged === held;
        held = merged;
        setState((current) => {
          if (unchanged && current.detail === held && !current.missing && !current.error && !current.loading) {
            return current;
          }
          return { detail: held, missing: false, error: "", loading: false };
        });
      } catch (error) {
        if (cancelled || request !== sequence) return;
        if (error instanceof ApiError && error.status === 404) {
          held = null;
          setState({ detail: null, missing: true, error: "", loading: false });
        } else setState((current) => ({ ...current, error: errorMessage(error), loading: false }));
      }
      timer = setTimeout(() => void load(), isSubagentActive(held?.state) ? 2000 : 10_000);
    };
    reload.current = () => void load();
    const visible = () => {
      if (!document.hidden) void load();
    };
    document.addEventListener("visibilitychange", visible);
    void load();
    return () => {
      cancelled = true;
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [id]);
  useEffect(() => {
    if (lastSignal.current === signal) return;
    lastSignal.current = signal;
    reload.current();
  }, [signal]);
  const refresh = useCallback(() => reload.current(), []);
  return { ...state, refresh };
}

/** 停止会话当前一轮；已发出的消息和执行过的操作不会撤回，后台子代理不受影响。 */
export async function stopTurn(
  key: string,
  options?: { skipConfirm?: boolean },
): Promise<boolean> {
  if (!options?.skipConfirm) {
    const accepted = await confirm({
      title: "停止这一轮对话？",
      message: "已经发出的消息和执行过的操作不会撤回，会话上下文与后台子代理会继续保留。",
      confirmLabel: "停止",
      danger: true,
    });
    if (!accepted) return false;
  }
  try {
    const result = await post<{ cancelled: boolean }>("/api/runtime/cancel", { scope_key: key });
    toast(result.cancelled ? "已停止" : "这一轮已经结束", result.cancelled ? "success" : "neutral");
    return result.cancelled;
  } catch (error) {
    toast("停止失败：" + errorMessage(error), "danger");
    return false;
  } finally {
    void runtimeResource.refresh();
  }
}

/** 清空会话的模型上下文；处理中的会话或运行中的子代理先停止再重置。 */
export async function resetSession(key: string, busy: boolean, activeSubagents = 0): Promise<boolean> {
  const needStop = busy || activeSubagents > 0;
  const accepted = await confirm({
    title: needStop ? "停止并重置这个会话？" : "重置这个会话的上下文？",
    message:
      (busy ? "正在处理的一轮会先停止。" : "") +
      (activeSubagents > 0 ? `当前会话关联的 ${activeSubagents} 个后台子代理也会一并停止并清理。` : "") +
      "清空当前会话的对话上下文、工具调用记录和摘要，下次唤醒时从近期 QQ 历史重新开始。已发出的消息不会撤回。",
    confirmLabel: needStop ? "停止并重置" : "重置",
    danger: true,
  });
  if (!accepted) return false;
  try {
    await post<{ session_id: string }>("/api/sessions/reset", { scope_key: key, stop: needStop });
    toast("会话上下文已重置", "success");
    return true;
  } catch (error) {
    toast("重置失败：" + errorMessage(error), "danger");
    return false;
  } finally {
    void runtimeResource.refresh();
  }
}

/** 停止运行中的指定子代理（不会自动触发主会话对外发言）。 */
export async function stopSubagent(
  subagentId: string,
  title?: string,
  options?: { skipConfirm?: boolean },
): Promise<boolean> {
  if (!options?.skipConfirm) {
    const accepted = await confirm({
      title: "停止这个后台子代理？",
      message:
        (title ? `将立即终止子代理「${title}」（${subagentId}）` : `将立即终止子代理 ${subagentId}`) +
        " 及其正在执行的工作区命令。已保留的轨迹可在控制台继续查看，也可以随时续跑。",
      confirmLabel: "停止子代理",
      danger: true,
    });
    if (!accepted) return false;
  }
  try {
    const result = await post<{ cancelled: boolean }>("/api/subagents/cancel", {
      subagent_id: subagentId,
    });
    toast(result.cancelled ? "子代理已停止" : "该子代理已经结束", result.cancelled ? "success" : "neutral");
    return result.cancelled;
  } catch (error) {
    toast("停止子代理失败：" + errorMessage(error), "danger");
    return false;
  } finally {
    void runtimeResource.refresh();
  }
}

/** 管理员向子代理发送回复（等待回复）、纠偏指令（运行中）或续跑指令（已结束）。 */
export async function sendSubagentInstruction(
  subagentId: string,
  message: string,
  options?: { extraSteps?: number; isResume?: boolean },
): Promise<{ mode: "steered" | "resumed" | "replied"; state: string } | null> {
  try {
    const payload: ObjectValue = {
      subagent_id: subagentId,
      message,
    };
    if (options?.isResume && options.extraSteps !== undefined) {
      payload.extra_steps = options.extraSteps;
    }
    const result = await post<{ mode: "steered" | "resumed" | "replied"; state: string }>(
      "/api/subagents/send",
      payload,
    );
    toast(
      result.mode === "replied"
        ? "已回复子代理，正在原上下文继续执行"
        : result.mode === "steered"
          ? "纠偏指令已入队，将在子代理下一步生效"
          : "子代理已按新指令继续运行",
      "success",
    );
    return result;
  } catch (error) {
    toast("发送指令失败：" + errorMessage(error), "danger");
    return null;
  } finally {
    void runtimeResource.refresh();
  }
}

export async function resetProviderHealth(target: {
  all?: boolean;
  provider?: string;
  endpoint?: string;
  protocol?: string;
  model?: string;
}): Promise<number> {
  try {
    const result = await post<{ cleared: number }>("/api/providers/health/reset", {
      all: Boolean(target.all),
      provider: target.provider ?? "",
      endpoint: target.endpoint ?? "",
      protocol: target.protocol ?? "",
      model: target.model ?? "",
    });
    toast(
      result.cleared > 0
        ? `已清除 ${result.cleared} 条模型异常状态`
        : "当前没有需要清除的异常状态",
      result.cleared > 0 ? "success" : "neutral",
    );
    return result.cleared;
  } catch (error) {
    toast("清除异常状态失败：" + errorMessage(error), "danger");
    return 0;
  } finally {
    void runtimeResource.refresh();
  }
}
