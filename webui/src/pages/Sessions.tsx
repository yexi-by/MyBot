import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import {
  ArrowDown,
  Bot,
  ChevronDown,
  ChevronRight,
  CircleAlert,
  CircleStop,
  Code2,
  FileText,
  Play,
  RotateCcw,
  ScrollText,
  Send,
  SlidersHorizontal,
  Sparkles,
  Terminal,
  Wrench,
} from "lucide-react";
import { Dialog } from "../components/Dialog";
import { Menu } from "../components/Menu";
import type { MenuItem } from "../components/Menu";
import {
  Badge,
  Banner,
  Button,
  Disclosure,
  EmptyState,
  Kbd,
  Meter,
  MetricChip,
  Popover,
  Segmented,
  SegmentedBar,
  StatusDot,
  Tooltip,
  useCollapsiblePresence,
} from "../components/primitives";
import type { SegmentedBarSegment } from "../components/primitives";
import {
  CopyButton,
  DetailHeader,
  DetailPane,
  MasterDetail,
  QQAvatar,
  SearchInput,
} from "../components/shell";
import { SubagentRailToggle, SubagentsAside } from "../components/SubagentsAside";
import { conversationRoute, scopeLabel } from "../lib/conversations";
import {
  formatBytes,
  formatClock,
  formatCompactTokens,
  formatDuration,
  formatNumber,
  formatRelative,
  parseScopeKey,
} from "../lib/format";
import {
  resultStatus,
  subagentState,
  toolScopes,
  turnState,
  usageSources,
} from "../lib/labels";
import { linkHandler, navigate, prefersReducedMotion } from "../lib/navigation";
import { runtimeResource, useGroupNames, useResource } from "../lib/resource";
import {
  assignStableKeys,
  blockFingerprint,
  cacheHitStats,
  entryFingerprint,
  estimateTextStats,
  formatCompactElapsed,
  formatSubagentSteps,
  groupEntries,
  isBusy,
  isSubagentActive,
  isSubagentExecuting,
  messageText,
  pretty,
  resetSession,
  sameJsonValue,
  sendPreview,
  sendSubagentInstruction,
  senderLabel,
  sessionRoute,
  shortModelName,
  stabilizeBlocks,
  stopSubagent,
  stopTurn,
  subagentRoute,
  summarizeToolCallArgs,
  useInlineConfirm,
  useSessionDetail,
  useSubagentDetail,
  useToolCatalog,
} from "../lib/sessions";
import type { TimelineBlock, ToolCatalog } from "../lib/sessions";
import { object } from "../lib/types";
import type {
  Json,
  LiveExecution,
  ObjectValue,
  QQMessage,
  QueuedSteer,
  RuntimeEnvelope,
  SessionCapacity,
  SessionEntry,
  SubagentDetail,
  SubagentSummary,
  Tool,
  ToolOutcome,
  TurnContext,
} from "../lib/types";
import { modKeyLabel, useMediaQuery } from "../lib/ui";
import type { Tone } from "../lib/ui";
import type { Route } from "../routes";

type SessionsRoute = Extract<Route, { page: "sessions" }>;
type EntryOf<K extends SessionEntry["kind"]> = Extract<SessionEntry, { kind: K }>;
type TimelineViewMode = "full" | "chat";

interface Row {
  key: string;
  state: string;
  turns: number;
  updatedAt: number;
  tokens: number;
  maxTokens: number;
  triggerTokens: number;
  cleared: boolean;
  activeSubagents: number;
  /** 首次唤醒正在准备，会话对象还没有建立。 */
  preparing: boolean;
}

function rowsOf(data: RuntimeEnvelope | null): Row[] {
  if (!data) return [];
  const rows: Row[] = data.sessions.map((session) => ({
    key: session.scope_key,
    state: session.state,
    turns: session.turns,
    updatedAt: session.updated_at,
    tokens: session.context.input_tokens ?? 0,
    maxTokens: session.context.max_tokens ?? 0,
    triggerTokens: session.context.trigger_tokens ?? 0,
    cleared: session.cleared,
    activeSubagents: session.active_subagents ?? 0,
    preparing: false,
  }));
  const known = new Set(rows.map((row) => row.key));
  for (const turn of data.turns)
    if (!known.has(turn.scope_key))
      rows.push({
        key: turn.scope_key,
        state: turn.state,
        turns: 0,
        updatedAt: turn.started_at,
        tokens: turn.context?.input_tokens ?? 0,
        maxTokens: turn.context?.max_tokens ?? 0,
        triggerTokens: turn.context?.trigger_tokens ?? 0,
        cleared: false,
        activeSubagents: 0,
        preparing: true,
      });
  return rows.sort(
    (a, b) =>
      Number(isBusy(b.state) || b.activeSubagents > 0) -
        Number(isBusy(a.state) || a.activeSubagents > 0) || b.updatedAt - a.updatedAt,
  );
}

const stateTone = (state: string): Tone =>
  state === "running"
    ? "accent"
    : state === "compacting" || state === "retrying" || state === "waiting_input"
      ? "warning"
      : "neutral";

/* ---------- 通用内联二次确认按钮（用于应急停止，减少模态打断） ---------- */

function InlineStopButton({
  label,
  confirmLabel = "确认停止",
  size = "sm",
  onConfirm,
}: {
  label: string;
  confirmLabel?: string;
  size?: "sm" | "md";
  onConfirm: () => Promise<void> | void;
}) {
  const { armed, busy, trigger, cancel } = useInlineConfirm(onConfirm);
  return (
    <Button
      size={size}
      variant={armed ? "danger" : "danger-ghost"}
      icon={CircleStop}
      loading={busy}
      onBlur={cancel}
      onKeyDown={(event) => {
        if (armed && event.key === "Escape") {
          event.stopPropagation();
          cancel();
        }
      }}
      onClick={trigger}
    >
      {armed ? confirmLabel : label}
    </Button>
  );
}

/* ---------- 轻量 JSON 语义着色与负载查看器 ---------- */

const JSON_TOKEN_RE =
  /("(?:\\u[0-9a-fA-F]{4}|\\[^u]|[^\\"])*"(?:\s*:)?|\b(?:true|false|null)\b|-?\d+(?:\.\d*)?(?:[eE][+-]?\d+)?)/g;

const HIGHLIGHT_BYTE_LIMIT = 24 * 1024;

function renderHighlightedJson(text: string): ReactNode {
  const nodes: ReactNode[] = [];
  let cursor = 0;
  let match: RegExpExecArray | null;
  let index = 0;
  JSON_TOKEN_RE.lastIndex = 0;
  while ((match = JSON_TOKEN_RE.exec(text)) !== null) {
    if (match.index > cursor) {
      nodes.push(text.slice(cursor, match.index));
    }
    const token = match[0];
    let cls = "json-num";
    if (token.startsWith('"')) {
      if (token.endsWith(":")) {
        const keyPart = token.slice(0, -1);
        nodes.push(
          <span key={`k${index++}`} className="json-key">
            {keyPart}
          </span>,
          ":",
        );
        cursor = match.index + token.length;
        continue;
      }
      cls = "json-str";
    } else if (token === "true" || token === "false") {
      cls = "json-bool";
    } else if (token === "null") {
      cls = "json-null";
    }
    nodes.push(
      <span key={`t${index++}`} className={cls}>
        {token}
      </span>,
    );
    cursor = match.index + token.length;
  }
  if (cursor < text.length) {
    nodes.push(text.slice(cursor));
  }
  return nodes;
}

/** 仅含 ≤3 个标量字段的小对象生成单行紧凑预览。 */
function compactScalarPreview(value: Json | undefined): Array<[string, string]> | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const entries = Object.entries(value);
  if (entries.length === 0 || entries.length > 3) return null;
  const pairs: Array<[string, string]> = [];
  let totalChars = 0;
  for (const [key, item] of entries) {
    if (item !== null && typeof item === "object") return null;
    const raw = typeof item === "string" ? item.replace(/\s+/g, " ").trim() : String(item);
    const short = raw.length > 42 ? raw.slice(0, 41) + "…" : raw;
    totalChars += key.length + short.length;
    if (totalChars > 108) return null;
    pairs.push([key, short]);
  }
  return pairs;
}

const PayloadPre = memo(function PayloadPre({
  text,
  highlight,
}: {
  text: string;
  highlight: boolean;
}) {
  const rendered = useMemo(
    () => (highlight ? renderHighlightedJson(text) : text),
    [highlight, text],
  );
  return <pre className="entry-pre payload-pre">{rendered}</pre>;
});

const PayloadViewer = memo(function PayloadViewer({
  label,
  value,
  defaultOpen = false,
  variant = "row",
}: {
  label: string;
  value: Json | undefined;
  defaultOpen?: boolean;
  variant?: "row" | "subtle" | "card";
}) {
  const isString = typeof value === "string";
  const text = useMemo(() => pretty(value), [value]);
  const stats = useMemo(() => estimateTextStats(text), [text]);
  const scalarPairs = useMemo(() => (isString ? null : compactScalarPreview(value)), [isString, value]);
  const shouldHighlight = !isString && stats.bytes <= HIGHLIGHT_BYTE_LIMIT;

  const meta =
    stats.lines > 1
      ? `${formatNumber(stats.lines)} 行 · ${formatBytes(stats.bytes)}`
      : formatBytes(stats.bytes);

  return (
    <Disclosure
      lazy
      variant={variant}
      defaultOpen={defaultOpen}
      className="payload-viewer"
      summary={
        <span className="payload-summary">
          <span className="payload-label">{label}</span>
          {scalarPairs && (
            <span className="payload-inline-preview mono truncate">
              {scalarPairs.map(([k, v], i) => (
                <span key={k} className="payload-kv">
                  {i > 0 && <span className="muted"> · </span>}
                  <span className="payload-kv-key">{k}</span>
                  <span className="muted">=</span>
                  <span className="payload-kv-val">{v || '""'}</span>
                </span>
              ))}
            </span>
          )}
          <span className="payload-meta tiny muted num nowrap">{meta}</span>
        </span>
      }
      actions={<CopyButton text={text} label={"复制" + label} />}
    >
      <PayloadPre text={text} highlight={shouldHighlight} />
    </Disclosure>
  );
});

/* ---------- 左侧会话列表与单行容量条 ---------- */

function CapacityBar({ capacity }: { capacity: SessionCapacity | undefined }) {
  if (!capacity) return null;
  const ratio = Math.max(
    capacity.max_sessions > 0 ? capacity.sessions / capacity.max_sessions : 0,
    capacity.max_bytes > 0 ? capacity.bytes / capacity.max_bytes : 0,
  );
  return (
    <div className="session-capacity">
      <div className="session-capacity-line tiny muted num">
        <span>
          会话 {formatNumber(capacity.sessions)}/{formatNumber(capacity.max_sessions)}
        </span>
        <span>·</span>
        <span>
          {formatBytes(capacity.bytes, "binary")} / {formatBytes(capacity.max_bytes, "binary")}
        </span>
      </div>
      <Meter label="会话容量" value={ratio} max={1} tone={ratio >= 0.9 ? "warning" : "accent"} />
    </div>
  );
}

function SessionList({
  route,
  rows,
  capacity,
}: {
  route: SessionsRoute;
  rows: Row[];
  capacity?: SessionCapacity;
}) {
  const groups = useGroupNames();
  const [query, setQuery] = useState("");
  const text = query.trim().toLowerCase();
  const visible = rows.filter(
    (row) => !text || (scopeLabel(row.key, groups) + " " + row.key).toLowerCase().includes(text),
  );
  const busy = visible.filter((row) => isBusy(row.state) || row.activeSubagents > 0);
  const idle = visible.filter((row) => !isBusy(row.state) && row.activeSubagents === 0);
  const bots = new Set(rows.map((row) => parseScopeKey(row.key)?.bot));
  const now = Date.now();

  const item = (row: Row) => {
    const scope = parseScopeKey(row.key);
    const title = scopeLabel(row.key, groups);
    const to = sessionRoute(row.key);
    const active = route.key === row.key;
    const pct =
      row.maxTokens > 0 ? Math.min(100, Math.round((row.tokens / row.maxTokens) * 100)) : null;
    const barWarn =
      row.triggerTokens > 0
        ? row.tokens >= row.triggerTokens
        : row.maxTokens > 0 && row.tokens / row.maxTokens >= 0.8;
    const showBar = !row.cleared && !row.preparing && row.maxTokens > 0 && row.tokens > 0;

    const usageSub = row.preparing
      ? "正在建立会话"
      : row.cleared
        ? "已重置 · 等待唤醒"
        : row.maxTokens > 0 && row.tokens > 0
          ? `${formatCompactTokens(row.tokens)} / ${formatCompactTokens(row.maxTokens)} · ${pct}%`
          : row.tokens > 0
            ? `${formatCompactTokens(row.tokens)} token`
            : "暂无上下文";

    return (
      <li key={row.key}>
        <a
          href={to}
          className={"md-item session-list-item" + (active ? " active" : "")}
          aria-current={active ? "page" : undefined}
          onClick={linkHandler(to)}
        >
          <QQAvatar
            kind={scope?.kind === "private" ? "user" : "group"}
            id={scope?.peer ?? ""}
            name={title}
            size="lg"
          />
          <span className="md-item-text">
            <span className="qq-item-top">
              <span className="md-item-title">{title}</span>
              {row.updatedAt > 0 && (
                <time className="qq-item-time num" title={formatClock(row.updatedAt)}>
                  {formatRelative(row.updatedAt, now, { compact: true })}
                </time>
              )}
            </span>
            <span className="qq-item-bottom">
              <span className="md-item-sub num">
                {bots.size > 1 && scope ? `${scope.bot} · ` : ""}
                {usageSub}
              </span>
              <span className="qq-item-badges">
                {row.activeSubagents > 0 && (
                  <span className="qq-pill is-busy num">{row.activeSubagents}子</span>
                )}
                {row.turns > 0 && (
                  <span className={"qq-pill num" + (isBusy(row.state) ? " is-busy" : "")}>
                    {row.turns}轮
                  </span>
                )}
                <StatusDot
                  tone={row.activeSubagents > 0 && !isBusy(row.state) ? "accent" : stateTone(row.state)}
                  label={
                    row.activeSubagents > 0 && !isBusy(row.state)
                      ? `${row.activeSubagents} 个后台子代理运行中`
                      : turnState(row.state).text
                  }
                />
              </span>
            </span>
          </span>
          {showBar && (
            <span className="session-item-bar" aria-hidden="true">
              <span
                className={"session-item-bar-fill" + (barWarn ? " is-warn" : "")}
                style={{ width: `${Math.min(100, (row.tokens / row.maxTokens) * 100)}%` }}
              />
            </span>
          )}
        </a>
      </li>
    );
  };

  return (
    <>
      <div className="md-list-head">
        <SearchInput value={query} onChange={setQuery} placeholder="搜索群名或 QQ 号" label="搜索会话" />
        <CapacityBar capacity={capacity} />
      </div>
      <ul className="md-items">
        {busy.length > 0 && <li className="md-section">处理中 · {busy.length}</li>}
        {busy.map(item)}
        {idle.length > 0 && <li className="md-section">等待唤醒 · {idle.length}</li>}
        {idle.map(item)}
        {!rows.length && <li className="md-empty muted">还没有保留的会话。Agent 被唤醒后会出现在这里。</li>}
        {rows.length > 0 && !visible.length && <li className="md-empty muted">没有匹配的会话</li>}
      </ul>
    </>
  );
}

/* ---------- 常驻吸顶上下文遥测条（主会话与子代理共用） ---------- */

function ContextTelemetryBar({
  mode,
  context,
  model,
  viewMode,
  onViewModeChange,
  turns,
  retainedBytes,
  updatedAt,
  lastOutcome,
  availableToolsCount = 0,
  onOpenTools,
  subagent,
  toolTitles,
}: {
  mode: "session" | "subagent";
  context: TurnContext;
  model: string;
  viewMode: TimelineViewMode;
  onViewModeChange: (mode: TimelineViewMode) => void;
  turns?: number;
  retainedBytes?: number;
  updatedAt?: number;
  lastOutcome?: string;
  availableToolsCount?: number;
  onOpenTools?: () => void;
  subagent?: SubagentDetail;
  toolTitles: Map<string, string>;
}) {
  const [popOpen, setPopOpen] = useState(false);

  const max = context.max_tokens ?? 0;
  const used = context.input_tokens ?? 0;
  const convTokens = context.conversation_tokens;
  const toolsTokens = context.tools_tokens;
  const reasoningTokens = context.reasoning_tokens ?? 0;
  const triggerTokens = context.trigger_tokens ?? 0;
  const hasBreakdown = convTokens !== undefined || toolsTokens !== undefined;
  const convDisplay = hasBreakdown
    ? (convTokens ?? Math.max(0, used - (toolsTokens ?? 0)))
    : used;
  const toolsDisplay = toolsTokens ?? 0;
  const otherDisplay = hasBreakdown ? Math.max(0, used - convDisplay - toolsDisplay) : 0;

  const pct = max > 0 ? Math.min(100, Math.round((used / max) * 100)) : 0;
  const warn = triggerTokens > 0 ? used >= triggerTokens : max > 0 && used / max >= 0.8;
  const cache = cacheHitStats(context);
  const sourceBadge = context.usage_source
    ? usageSources[context.usage_source] ?? context.usage_source
    : "";

  const compactions = context.compactions ?? 0;
  const prunes = context.prunes ?? 0;
  const spills = context.spill_count ?? 0;
  const retryTotal = subagent?.retry_count ?? context.retry_count ?? 0;
  const consecRetries = subagent?.consecutive_retries ?? 0;
  const modelRequests = context.model_request_count ?? 0;
  const compactionRequests = context.compaction_request_count ?? 0;

  const segments = useMemo<SegmentedBarSegment[]>(() => {
    const segs: SegmentedBarSegment[] = [];
    if (convDisplay > 0) {
      segs.push({
        key: "conversation",
        label: "对话上下文",
        value: convDisplay,
        tone: warn ? "warning" : "accent",
        striped: cache.cachedTokens > 0,
        detail:
          cache.cachedTokens > 0
            ? `${formatCompactTokens(convDisplay)}（含缓存 ${formatCompactTokens(cache.cachedTokens)}）`
            : formatCompactTokens(convDisplay),
      });
    }
    if (toolsDisplay > 0) {
      segs.push({
        key: "tools",
        label: "工具定义",
        value: toolsDisplay,
        tone: "info",
        detail: formatCompactTokens(toolsDisplay),
      });
    }
    if (otherDisplay > 0) {
      segs.push({
        key: "other",
        label: reasoningTokens > 0 ? "推理及其他" : "其他开销",
        value: otherDisplay,
        tone: "purple",
        detail: formatCompactTokens(otherDisplay),
      });
    } else if (!hasBreakdown && reasoningTokens > 0 && used + reasoningTokens <= Math.max(max, used)) {
      segs.push({
        key: "reasoning",
        label: "推理",
        value: reasoningTokens,
        tone: "purple",
        detail: formatCompactTokens(reasoningTokens),
      });
    }
    return segs;
  }, [convDisplay, toolsDisplay, otherDisplay, reasoningTokens, hasBreakdown, warn, cache.cachedTokens, used, max]);

  const executing = subagent ? isSubagentExecuting(subagent.state) : false;
  const activeToolName = subagent ? (executing ? subagent.current_tool : subagent.last_tool) : "";
  const activeToolLabel = activeToolName ? toolTitles.get(activeToolName) ?? activeToolName : "";
  const shortModel = shortModelName(model);

  const triggerContent = (
    <button
      type="button"
      className={"telemetry-meter-btn" + (popOpen ? " is-open" : "")}
      aria-haspopup="dialog"
      aria-expanded={popOpen}
      onClick={() => setPopOpen((open) => !open)}
    >
      {max > 0 ? (
        <>
          <span className="telemetry-bar-wrap">
            <SegmentedBar
              segments={segments}
              max={max}
              marker={triggerTokens > 0 ? triggerTokens : undefined}
              markerLabel={
                triggerTokens > 0 ? `自动压缩线：${formatCompactTokens(triggerTokens)}` : undefined
              }
              height={6}
              ariaLabel="上下文占用构成"
            />
          </span>
          <span className={"telemetry-ratio num" + (warn ? " is-warn" : "")}>
            {formatCompactTokens(used)} / {formatCompactTokens(max)} · {pct}%
          </span>
        </>
      ) : (
        <span className="telemetry-ratio muted num">上下文构成</span>
      )}
      {sourceBadge && <span className="telemetry-source">{sourceBadge}</span>}
      <ChevronDown size={13} className="telemetry-caret" aria-hidden="true" />
    </button>
  );

  return (
    <div className="telemetry-bar" role="region" aria-label="上下文遥测摘要">
      <div className="telemetry-left">
        <Popover
          open={popOpen}
          onOpenChange={setPopOpen}
          side="bottom"
          align="start"
          width={368}
          label="上下文构成详情"
          trigger={triggerContent}
        >
          <div className="telemetry-popover">
            <header className="telemetry-pop-head">
              <strong>上下文构成</strong>
              <span className="row">
                {context.epoch && context.epoch > 1 && <Badge>Epoch {context.epoch}</Badge>}
                {sourceBadge && <Badge tone="neutral">{sourceBadge}</Badge>}
              </span>
            </header>

            {max > 0 && (
              <div className="telemetry-pop-list">
                <div className="telemetry-pop-row">
                  <span className="telemetry-pop-key">
                    <span className={"telemetry-dot " + (warn ? "dot-warning" : "dot-accent")} />
                    <span>对话上下文</span>
                  </span>
                  <span className="telemetry-pop-val num">
                    {formatNumber(convDisplay)}
                    {max > 0 && <span className="muted"> ({Math.round((convDisplay / max) * 100)}%)</span>}
                  </span>
                </div>
                {toolsDisplay > 0 && (
                  <div className="telemetry-pop-row">
                    <span className="telemetry-pop-key">
                      <span className="telemetry-dot dot-info" />
                      <span>工具定义开销</span>
                    </span>
                    <span className="telemetry-pop-val num">
                      {formatNumber(toolsDisplay)}
                      {max > 0 && <span className="muted"> ({Math.round((toolsDisplay / max) * 100)}%)</span>}
                    </span>
                  </div>
                )}
                {reasoningTokens > 0 && (
                  <div className="telemetry-pop-row">
                    <span className="telemetry-pop-key">
                      <span className="telemetry-dot dot-purple" />
                      <span>推理开销</span>
                    </span>
                    <span className="telemetry-pop-val num">{formatNumber(reasoningTokens)}</span>
                  </div>
                )}
                {cache.cachedTokens > 0 && (
                  <div className="telemetry-pop-row">
                    <span className="telemetry-pop-key">
                      <span className="telemetry-dot dot-success" />
                      <span>本次命中缓存</span>
                    </span>
                    <span className="telemetry-pop-val num">
                      {formatNumber(cache.cachedTokens)}
                      {cache.currentRatio !== null && (
                        <span className="muted"> ({cache.currentRatio}%)</span>
                      )}
                    </span>
                  </div>
                )}
                {cache.cumulativeRatio !== null && (
                  <div className="telemetry-pop-row">
                    <span className="telemetry-pop-key">
                      <span className="telemetry-dot dot-success" />
                      <span>累计缓存命中率</span>
                    </span>
                    <span className="telemetry-pop-val num">
                      {cache.cumulativeRatio}%
                      <span className="muted">
                        {" "}
                        ({formatCompactTokens(cache.cachedTotal)} / {formatCompactTokens(cache.promptTotal)})
                      </span>
                    </span>
                  </div>
                )}
                {triggerTokens > 0 && (
                  <div className="telemetry-pop-row">
                    <span className="telemetry-pop-key">
                      <span className="telemetry-dot-line" />
                      <span>自动压缩线</span>
                    </span>
                    <span className={"telemetry-pop-val num" + (warn ? " is-warn" : "")}>
                      {formatNumber(triggerTokens)}
                      {used < triggerTokens ? (
                        <span className="muted">（余 {formatCompactTokens(triggerTokens - used)}）</span>
                      ) : (
                        <span>（已达阈值）</span>
                      )}
                    </span>
                  </div>
                )}
              </div>
            )}

            <dl className="telemetry-pop-grid">
              {mode === "session" ? (
                <>
                  <div>
                    <dt>已接入轮次</dt>
                    <dd className="num">{turns ?? 0} 轮</dd>
                  </div>
                  <div>
                    <dt>本轮模型请求</dt>
                    <dd className="num">
                      {modelRequests} 次
                      {compactionRequests > 0 ? ` · 压缩 ${compactionRequests}` : ""}
                      {retryTotal > 0 ? ` · 重试 ${retryTotal}` : ""}
                    </dd>
                  </div>
                </>
              ) : (
                subagent && (
                  <>
                    <div>
                      <dt>步数进度</dt>
                      <dd className="num">
                        {subagent.max_steps > 0
                          ? `${subagent.step} / ${subagent.max_steps} 步`
                          : `${subagent.step} 步（无步数上限）`}
                        {subagent.total_steps > subagent.step && (
                          <span className="muted"> · 累计 {subagent.total_steps}</span>
                        )}
                      </dd>
                    </div>
                    <div>
                      <dt>运行时长</dt>
                      <dd className="num">
                        {formatDuration(subagent.elapsed_seconds)}
                        {executing && subagent.idle_seconds >= 5
                          ? ` · 静默 ${formatDuration(subagent.idle_seconds, { compact: true })}`
                          : ""}
                      </dd>
                    </div>
                    <div>
                      <dt>{executing ? "当前执行" : "最近工具"}</dt>
                      <dd title={activeToolName || undefined}>
                        {executing ? activeToolLabel || "模型推理中" : activeToolLabel || "—"}
                      </dd>
                    </div>
                    <div>
                      <dt>模型请求</dt>
                      <dd className="num">
                        {modelRequests} 次
                        {compactionRequests > 0 ? ` · 压缩 ${compactionRequests}` : ""}
                        {retryTotal > 0
                          ? ` · 重试 ${retryTotal}${consecRetries > 0 ? `（连 ${consecRetries}）` : ""}`
                          : ""}
                      </dd>
                    </div>
                  </>
                )
              )}
              <div>
                <dt>摘要压缩</dt>
                <dd className="num">{compactions} 次</dd>
              </div>
              <div>
                <dt>旧输出裁剪</dt>
                <dd className="num">{prunes} 次</dd>
              </div>
              <div>
                <dt>大输出转存</dt>
                <dd className="num">{spills} 次</dd>
              </div>
              {mode === "session" && retainedBytes !== undefined && (
                <div>
                  <dt>内存占用</dt>
                  <dd className="num">{formatBytes(retainedBytes, "binary")}</dd>
                </div>
              )}
              {mode === "session" && (
                <div>
                  <dt>最近结束</dt>
                  <dd className="num">
                    {updatedAt && updatedAt > 0
                      ? `${formatRelative(updatedAt, Date.now(), { compact: true })} · ${resultStatus(lastOutcome).text}`
                      : "—"}
                  </dd>
                </div>
              )}
              {mode === "subagent" && subagent && subagent.depth > 0 && (
                <div>
                  <dt>嵌套层级</dt>
                  <dd className="num">第 {subagent.depth} 层</dd>
                </div>
              )}
            </dl>
          </div>
        </Popover>

        {cache.ratio !== null && (
          <Tooltip
            content={
              cache.cumulative
                ? `累计缓存命中率 ${cache.cumulativeRatio}%（本次命中 ${formatCompactTokens(cache.cachedTokens)}）`
                : `本次请求缓存命中 ${formatCompactTokens(cache.cachedTokens)}`
            }
            side="bottom"
          >
            <span>
              <MetricChip
                label="缓存"
                value={`${cache.ratio}%`}
                tone={cache.ratio >= 70 ? "success" : "neutral"}
              />
            </span>
          </Tooltip>
        )}

        {shortModel && (
          <Tooltip content={`当前模型：${model}`} side="bottom">
            <span className="telemetry-model mono truncate">{shortModel}</span>
          </Tooltip>
        )}

        {mode === "subagent" && subagent && (
          <>
            <MetricChip
              value={formatSubagentSteps(subagent.step, subagent.max_steps)}
              title={subagent.max_steps > 0 ? undefined : "无步数上限"}
            />
            <MetricChip value={formatDuration(subagent.elapsed_seconds, { compact: true })} />
            {executing && (
              <MetricChip
                dot="busy"
                tone="accent"
                value={activeToolLabel || "推理中"}
                title={subagent.current_tool || "模型推理中"}
              />
            )}
          </>
        )}

        {compactions > 0 && (
          <MetricChip
            label="压缩"
            value={compactions}
            tone="neutral"
            onClick={() => setPopOpen(true)}
            title="已触发上下文摘要压缩"
          />
        )}
        {prunes > 0 && (
          <MetricChip
            label="裁剪"
            value={prunes}
            tone="neutral"
            onClick={() => setPopOpen(true)}
            title="旧输出裁剪次数"
          />
        )}
        {spills > 0 && (
          <MetricChip
            label="转存"
            value={spills}
            tone="neutral"
            onClick={() => setPopOpen(true)}
            title="大输出转存次数"
          />
        )}
        {retryTotal > 0 && (
          <MetricChip
            label="重试"
            value={consecRetries > 0 ? `${retryTotal}·连${consecRetries}` : retryTotal}
            tone="warning"
            onClick={() => setPopOpen(true)}
            title="模型请求重试次数"
          />
        )}
      </div>

      <div className="telemetry-right">
        {mode === "session" && availableToolsCount > 0 && onOpenTools && (
          <MetricChip
            icon={<Wrench size={12} />}
            label="工具"
            value={availableToolsCount}
            onClick={onOpenTools}
            title="查看当前会话已开放的可用工具"
          />
        )}
        <Segmented
          size="sm"
          label="时间线视图模式"
          value={viewMode}
          onChange={onViewModeChange}
          options={[
            { value: "full", label: "完整轨迹" },
            { value: "chat", label: "仅对话" },
          ]}
        />
      </div>
    </div>
  );
}

/* ---------- 分组可搜索工具检查器抽屉 ---------- */

const PARAM_TYPE_NAMES: Record<string, string> = {
  string: "文本",
  integer: "整数",
  number: "数字",
  boolean: "布尔",
  object: "对象",
  array: "列表",
  null: "空",
};

interface SimpleParamRow {
  name: string;
  type: string;
  required: boolean;
  description: string;
  enumValues: string[];
}

function resolveSchemaRef(schema: ObjectValue, root: ObjectValue): ObjectValue {
  const ref = schema.$ref;
  return typeof ref === "string" && ref.startsWith("#/$defs/")
    ? { ...object(object(root.$defs)[ref.slice(8)]), ...schema }
    : schema;
}

function describeParamType(raw: ObjectValue, root: ObjectValue, depth = 0): string {
  if (depth > 8) return "复杂类型";
  const schema = resolveSchemaRef(raw, root);
  if (Array.isArray(schema.enum)) return "可选值";
  const variants = Array.isArray(schema.anyOf)
    ? schema.anyOf
    : Array.isArray(schema.oneOf)
      ? schema.oneOf
      : null;
  if (variants) {
    const names = [
      ...new Set(
        variants
          .map((item) => describeParamType(object(item), root, depth + 1))
          .filter((item) => item !== "空"),
      ),
    ];
    return names.join(" / ") || "任意";
  }
  const type = schema.type;
  if (Array.isArray(type)) {
    return (
      type
        .filter((item) => item !== "null")
        .map((item) => PARAM_TYPE_NAMES[String(item)] ?? String(item))
        .join(" / ") || "任意"
    );
  }
  if (type === "array") {
    const itemSchema = object(schema.items);
    return Object.keys(itemSchema).length
      ? describeParamType(itemSchema, root, depth + 1) + "[]"
      : "列表";
  }
  return typeof type === "string" ? (PARAM_TYPE_NAMES[type] ?? type) : "任意";
}

function extractToolParams(parameters: ObjectValue | undefined): SimpleParamRow[] {
  if (!parameters) return [];
  const props = object(parameters.properties);
  const required = new Set(
    Array.isArray(parameters.required) ? parameters.required.map(String) : [],
  );
  const rows: SimpleParamRow[] = [];
  for (const [name, raw] of Object.entries(props)) {
    const prop = resolveSchemaRef(object(raw), parameters);
    const enumValues = Array.isArray(prop.enum)
      ? prop.enum.map((v) => (typeof v === "string" ? v : JSON.stringify(v)))
      : [];
    rows.push({
      name,
      type: describeParamType(prop, parameters),
      required: required.has(name),
      description: typeof prop.description === "string" ? prop.description : "",
      enumValues,
    });
  }
  return rows;
}

interface ToolGroupBucket {
  id: string;
  label: string;
  isMcp: boolean;
  items: Array<{
    name: string;
    title: string;
    tool?: Tool;
    categoryLabel: string;
  }>;
}

function AvailableToolsDrawerBody({
  names,
  catalog,
  settingsRoute,
  onClose,
}: {
  names: string[];
  catalog: ToolCatalog;
  settingsRoute: string;
  onClose: () => void;
}) {
  const [query, setQuery] = useState("");
  const [openGroups, setOpenGroups] = useState<Set<string> | null>(null);

  const groups = useMemo<ToolGroupBucket[]>(() => {
    const order = new Map(catalog.categories.map((cat, idx) => [cat.id, idx]));
    const buckets = new Map<string, ToolGroupBucket>();

    const ensureBucket = (id: string, label: string, isMcp: boolean) => {
      let bucket = buckets.get(id);
      if (!bucket) {
        bucket = { id, label, isMcp, items: [] };
        buckets.set(id, bucket);
      }
      return bucket;
    };

    for (const name of names) {
      const tool = catalog.byName.get(name);
      const rawCat = tool?.category ?? "";
      let groupId = rawCat;
      let isMcp = false;
      let label = "";

      if (rawCat.startsWith("mcp.")) {
        isMcp = true;
        groupId = rawCat;
        label = catalog.categoryLabels.get(rawCat) ?? `MCP · ${rawCat.slice(4)}`;
      } else if (name.startsWith("mcp__")) {
        isMcp = true;
        const server = name.split("__")[1] || "server";
        groupId = `mcp.${server}`;
        label = catalog.categoryLabels.get(groupId) ?? `MCP · ${server}`;
      } else if (rawCat) {
        groupId = rawCat;
        label = catalog.categoryLabels.get(rawCat) ?? rawCat;
      } else {
        groupId = "__system__";
        label = "内置扩展";
      }

      const bucket = ensureBucket(groupId, label, isMcp);
      bucket.items.push({
        name,
        title: tool?.title ?? catalog.titles.get(name) ?? name,
        tool,
        categoryLabel: label,
      });
    }

    return [...buckets.values()].sort((a, b) => {
      if (a.isMcp !== b.isMcp) return a.isMcp ? 1 : -1;
      const oa = order.get(a.id) ?? Number.MAX_SAFE_INTEGER;
      const ob = order.get(b.id) ?? Number.MAX_SAFE_INTEGER;
      if (oa !== ob) return oa - ob;
      return a.label.localeCompare(b.label, "zh-CN");
    });
  }, [names, catalog]);

  const keyword = query.trim().toLowerCase();
  const filteredGroups = useMemo(() => {
    if (!keyword) return groups;
    return groups
      .map((group) => ({
        ...group,
        items: group.items.filter((item) => {
          const hay = [
            item.title,
            item.name,
            group.label,
            group.id,
            item.tool?.description ?? "",
          ]
            .join(" ")
            .toLowerCase();
          return hay.includes(keyword);
        }),
      }))
      .filter((group) => group.items.length > 0);
  }, [groups, keyword]);

  const matchedCount = filteredGroups.reduce((sum, group) => sum + group.items.length, 0);

  // 默认态：内置分类默认展开（若内置总数过多则展开前 3 个内置分类），MCP 分组默认折叠并展示计数。
  const defaultOpenSet = useMemo(() => {
    const builtin = groups.filter((g) => !g.isMcp);
    const totalBuiltin = builtin.reduce((sum, g) => sum + g.items.length, 0);
    const picked = totalBuiltin <= 36 ? builtin : builtin.slice(0, 3);
    return new Set(picked.map((g) => g.id));
  }, [groups]);

  const effectiveOpen = openGroups ?? defaultOpenSet;

  const toggleGroup = (id: string, nextOpen: boolean) => {
    setOpenGroups((prev) => {
      const base = new Set(prev ?? defaultOpenSet);
      if (nextOpen) base.add(id);
      else base.delete(id);
      return base;
    });
  };

  const builtinGroups = filteredGroups.filter((g) => !g.isMcp);
  const mcpGroups = filteredGroups.filter((g) => g.isMcp);

  const renderGroup = (group: ToolGroupBucket) => {
    const isExpanded = Boolean(keyword) || effectiveOpen.has(group.id);
    return (
      <Disclosure
        key={group.id}
        lazy
        variant="card"
        open={isExpanded}
        onOpenChange={(next) => {
          if (!keyword) toggleGroup(group.id, next);
        }}
        className="tools-drawer-group"
        summary={
          <span className="tools-group-head">
            <span className="tools-group-title">{group.label}</span>
            {group.isMcp && <span className="tools-group-id mono tiny muted">{group.id}</span>}
            <span className="tools-group-count count">{group.items.length}</span>
          </span>
        }
      >
        <ul className="tools-drawer-list">
          {group.items.map(({ name, title, tool }) => {
            const params = tool ? extractToolParams(tool.parameters) : [];
            return (
              <li key={name} className="tools-drawer-item">
                <Disclosure
                  lazy
                  variant="subtle"
                  summary={
                    <span className="tools-item-head">
                      <span className="tools-item-title">{title}</span>
                      <code className="tools-item-id muted">{name}</code>
                    </span>
                  }
                  actions={<CopyButton text={name} label={`复制 ${name}`} />}
                >
                  <div className="tools-item-detail">
                    {tool ? (
                      <>
                        <div className="row wrap">
                          <Badge>{group.label}</Badge>
                          <Badge>{toolScopes[tool.scope]}</Badge>
                        </div>
                        {tool.description && (
                          <p className="tools-item-desc">{tool.description}</p>
                        )}
                        {params.length > 0 ? (
                          <div className="tools-param-list">
                            {params.map((param) => (
                              <div key={param.name} className="tools-param-row">
                                <div className="tools-param-top">
                                  <code>{param.name}</code>
                                  <span className="tiny muted">{param.type}</span>
                                  {param.required && <span className="required">必填</span>}
                                </div>
                                {param.description && (
                                  <p className="tiny secondary">{param.description}</p>
                                )}
                                {param.enumValues.length > 0 && (
                                  <div className="param-values">
                                    <span className="muted">可选</span>
                                    {param.enumValues.map((val) => (
                                      <code key={val}>{val}</code>
                                    ))}
                                  </div>
                                )}
                              </div>
                            ))}
                          </div>
                        ) : (
                          <p className="tiny muted">此工具无需参数。</p>
                        )}
                      </>
                    ) : (
                      <p className="tiny muted">暂无详细元数据（运行时内置/扩展工具）。</p>
                    )}
                  </div>
                </Disclosure>
              </li>
            );
          })}
        </ul>
      </Disclosure>
    );
  };

  const allExpanded =
    !keyword &&
    filteredGroups.length > 0 &&
    filteredGroups.every((g) => effectiveOpen.has(g.id));

  return (
    <>
      <div className="tools-drawer-toolbar">
        <SearchInput
          value={query}
          onChange={setQuery}
          placeholder="搜索中文名、英文 ID、分类或说明…"
          label="搜索可用工具"
          pageSearch={false}
        />
        <Button
          size="sm"
          icon={SlidersHorizontal}
          onClick={() => {
            onClose();
            void navigate(settingsRoute);
          }}
        >
          调整权限
        </Button>
      </div>

      <div className="tools-drawer-meta tiny muted">
        <span className="num">
          {keyword ? `匹配 ${matchedCount} / ${names.length} 个工具` : `共 ${names.length} 个工具 · ${groups.length} 个分组`}
        </span>
        {!keyword && filteredGroups.length > 1 && (
          <button
            type="button"
            className="link-button tiny"
            onClick={() =>
              setOpenGroups(allExpanded ? new Set() : new Set(filteredGroups.map((g) => g.id)))
            }
          >
            {allExpanded ? "全部收起" : "全部展开"}
          </button>
        )}
      </div>

      {filteredGroups.length === 0 ? (
        <EmptyState icon={Wrench} title="没有匹配的工具" compact>
          尝试更换关键词，或点击右上角「调整权限」为本会话开放更多能力。
        </EmptyState>
      ) : (
        <div className="tools-drawer-groups">
          {builtinGroups.length > 0 && (
            <div className="tools-drawer-section">
              <div className="tools-section-label">内置能力</div>
              {builtinGroups.map(renderGroup)}
            </div>
          )}
          {mcpGroups.length > 0 && (
            <div className="tools-drawer-section">
              <div className="tools-section-label">
                <span>MCP 扩展服务</span>
                <span className="num">
                  {mcpGroups.reduce((sum, g) => sum + g.items.length, 0)} 个工具
                </span>
              </div>
              {mcpGroups.map(renderGroup)}
            </div>
          )}
        </div>
      )}
    </>
  );
}

function AvailableToolsDrawer({
  open,
  onClose,
  names,
  catalog,
  settingsRoute,
}: {
  open: boolean;
  onClose: () => void;
  names: string[];
  catalog: ToolCatalog;
  settingsRoute: string;
}) {
  return (
    <Dialog
      open={open}
      onClose={onClose}
      variant="drawer"
      size="lg"
      title={
        <span className="row">
          <span>当前可用工具</span>
          <Badge tone="accent">{names.length}</Badge>
        </span>
      }
      description="按内置分类与 MCP 服务分组展示本会话当前已开放给模型的工具定义。"
    >
      <AvailableToolsDrawerBody
        names={names}
        catalog={catalog}
        settingsRoute={settingsRoute}
        onClose={onClose}
      />
    </Dialog>
  );
}

/* ---------- 时间线条目渲染（聊天气泡 / 轨迹行 / 旁白 / 边界） ---------- */

const EMPTY_ENTRIES: SessionEntry[] = [];
const EMPTY_MESSAGES: QQMessage[] = [];
const EMPTY_STEERS: QueuedSteer[] = [];
const EMPTY_SUBAGENTS = new Map<string, SubagentSummary>();

function useStableSubagentsMap(
  runtimeSubs: readonly SubagentSummary[],
  detailSubs?: readonly SubagentSummary[],
): Map<string, SubagentSummary> {
  const prevRef = useRef<Map<string, SubagentSummary>>(EMPTY_SUBAGENTS);
  return useMemo(() => {
    if (!runtimeSubs.length && (!detailSubs || !detailSubs.length)) {
      prevRef.current = EMPTY_SUBAGENTS;
      return EMPTY_SUBAGENTS;
    }
    const next = new Map<string, SubagentSummary>();
    for (const item of runtimeSubs) next.set(item.subagent_id, item);
    if (detailSubs) {
      for (const item of detailSubs) next.set(item.subagent_id, item);
    }
    const prev = prevRef.current;
    if (prev.size === next.size) {
      let same = true;
      for (const [id, val] of next) {
        const old = prev.get(id);
        if (!old || !sameJsonValue(old, val)) {
          same = false;
          break;
        }
      }
      if (same) return prev;
    }
    prevRef.current = next;
    return next;
  }, [runtimeSubs, detailSubs]);
}

const MessageLine = memo(function MessageLine({
  message,
  botId,
  tag,
}: {
  message: QQMessage;
  botId: string;
  tag?: string;
}) {
  const sender = senderLabel(message, botId);
  return (
    <li className="qq-chat-item is-peer">
      <QQAvatar kind="user" id={message.sender_id} name={sender} size="md" />
      <div className="qq-chat-main">
        <div className="qq-chat-meta">
          {tag && <span className="qq-role-tag">{tag}</span>}
          <span className="session-sender">{sender}</span>
          {message.time > 0 && <time className="tiny muted num">{formatClock(message.time)}</time>}
        </div>
        <div className="qq-bubble bubble-peer">
          <span className="entry-text">{messageText(message.segments) || "（空消息）"}</span>
        </div>
      </div>
    </li>
  );
});

const EntryCard = memo(function EntryCard({
  label,
  note,
  tone = "neutral",
  at,
  children,
}: {
  label: string;
  note?: string;
  tone?: Tone;
  at: number | null;
  children: ReactNode;
}) {
  return (
    <li className={"session-entry entry-" + tone}>
      <div className="entry-head">
        <span className="entry-label">{label}</span>
        {note && <span className="tiny muted">{note}</span>}
        {at !== null && <time className="tiny muted num entry-time">{formatClock(at)}</time>}
      </div>
      <div className="entry-body">{children}</div>
    </li>
  );
});

const OutcomeView = memo(function OutcomeView({ result }: { result: ToolOutcome }) {
  return (
    <div className="entry-outcome">
      {result.message && <p className="small secondary">{result.message}</p>}
      {result.error_type && <p className="tiny danger-text mono">{result.error_type}</p>}
      {result.data !== undefined && result.data !== null && (
        <PayloadViewer label="返回数据" value={result.data} variant="subtle" />
      )}
      {result.preview && (
        <PayloadViewer
          label={result.truncated ? "截断预览" : "原始结果"}
          value={result.preview}
          variant="subtle"
        />
      )}
    </div>
  );
});

/** Bot 发送 QQ 消息气泡：去重标题，原始参数/回执收入角落极小 `</>` 图标按需惰性展开。 */
const SendMessageBubble = memo(function SendMessageBubble({
  entry,
  botId,
}: {
  entry: EntryOf<"call">;
  botId: string;
}) {
  const [inspectOpen, setInspectOpen] = useState(false);
  const {
    mounted: inspectMounted,
    visualOpen: inspectVisualOpen,
    panelRef: inspectPanelRef,
  } = useCollapsiblePresence(inspectOpen, true, 240);
  const preview = sendPreview(entry.name, entry.arguments);
  const args = object(entry.arguments);
  const target =
    typeof args.target_group_id === "string"
      ? "群 " + args.target_group_id
      : typeof args.target_user_id === "string"
        ? "私聊 " + args.target_user_id
        : "";
  const elapsed = entry.result_at !== null && entry.at !== null ? entry.result_at - entry.at : null;
  const failed = entry.result !== null && entry.result.status !== "ok" && entry.result.status !== "completed";
  const pending = entry.result === null;

  return (
    <li className="qq-chat-item is-bot">
      <QQAvatar kind="user" id={botId} name="Bot" size="md" />
      <div className="qq-chat-main">
        <div className="qq-chat-meta">
          {target && <span className="qq-role-tag">→ {target}</span>}
          {pending && <Badge tone="accent">发送中</Badge>}
          {failed && <Badge tone="danger">{resultStatus(entry.result?.status).text}</Badge>}
          {entry.at !== null && <time className="tiny muted num">{formatClock(entry.at)}</time>}
        </div>
        <div className={"qq-bubble bubble-self" + (failed ? " is-failed" : "")}>
          <div className="bubble-self-row">
            <p className="entry-text grow">{preview || "（空消息）"}</p>
            <Tooltip content={inspectOpen ? "收起原始参数与回执" : "查看原始参数与回执"} side="top">
              <button
                type="button"
                className={"bubble-inspect-btn" + (inspectOpen ? " is-active" : "")}
                aria-expanded={inspectOpen}
                aria-label="查看发送参数与回执"
                onClick={() => setInspectOpen((open) => !open)}
              >
                <Code2 size={13} aria-hidden="true" />
              </button>
            </Tooltip>
          </div>
          {failed && entry.result?.message && (
            <p className="tiny danger-text">{entry.result.message}</p>
          )}
          <div
            ref={inspectPanelRef}
            className={"bubble-inspect-panel" + (inspectVisualOpen ? " is-open" : "")}
            aria-hidden={!inspectVisualOpen || undefined}
            inert={!inspectOpen ? true : undefined}
          >
            <div className="bubble-inspect-inner">
              {inspectMounted && (
                <div className="bubble-inspect-body">
                  <div className="tiny muted row wrap">
                    <span className="mono">{entry.name}</span>
                    {elapsed !== null && <span className="num">耗时 {formatCompactElapsed(elapsed)}</span>}
                  </div>
                  <PayloadViewer label="发送参数" value={entry.arguments} variant="subtle" />
                  {entry.result && <OutcomeView result={entry.result} />}
                </div>
              )}
            </div>
          </div>
        </div>
      </div>
    </li>
  );
});

/** 内部工具调用紧凑轨迹行（用于 Trace Group 内）：单行高信噪比，点击平滑惰性展开详情。 */
const TraceRow = memo(function TraceRow({
  entry,
  tools,
  scopeKey,
  subagentsById,
  onSubagentChanged,
}: {
  entry: EntryOf<"call">;
  tools: Map<string, string>;
  scopeKey?: string;
  subagentsById?: Map<string, SubagentSummary>;
  onSubagentChanged?: () => void;
}) {
  const args = object(entry.arguments);
  const resultData = object(entry.result?.data);
  const elapsed = entry.result_at !== null && entry.at !== null ? entry.result_at - entry.at : null;
  const status = entry.result ? resultStatus(entry.result.status) : null;
  const dotTone: Tone = status ? status.tone : "accent";
  const isRunning = !entry.result;
  const isError = status?.tone === "danger";
  const toolTitle = tools.get(entry.name) ?? entry.name;
  const argSummary = useMemo(() => summarizeToolCallArgs(entry.name, entry.arguments), [entry.name, entry.arguments]);

  const linkedSubId = entry.name.startsWith("subagent__")
    ? typeof resultData.subagent_id === "string"
      ? resultData.subagent_id
      : typeof args.subagent_id === "string"
        ? args.subagent_id
        : ""
    : "";
  const linkedSub = linkedSubId ? subagentsById?.get(linkedSubId) : undefined;
  const linkedState = linkedSub ? subagentState(linkedSub.state) : null;
  const linkedActive = linkedSub ? isSubagentActive(linkedSub.state) : false;
  const linkedExecuting = linkedSub ? isSubagentExecuting(linkedSub.state) : false;
  const linkedHref = linkedSubId && scopeKey ? subagentRoute(scopeKey, linkedSubId) : "";
  const linkedCurrentTool =
    linkedSub?.current_tool ? tools.get(linkedSub.current_tool) ?? linkedSub.current_tool : "";

  return (
    <li className={"trace-item" + (isError ? " is-error" : "") + (isRunning ? " is-running" : "")}>
      <span className={"trace-node tone-" + dotTone + (isRunning ? " is-pulsing" : "")} aria-hidden="true" />
      <div className="trace-content">
        <Disclosure
          lazy
          variant="subtle"
          className="trace-disclosure"
          summary={
            <span className="trace-row-head">
              <span className="trace-tool-name" title={entry.name}>
                {toolTitle}
              </span>
              {argSummary && (
                <span className="trace-arg-summary mono truncate" title={argSummary}>
                  {argSummary}
                </span>
              )}
              {isError && entry.result?.message && (
                <span className="trace-err-snippet truncate">{entry.result.message}</span>
              )}
              <span className="trace-row-tail num">
                {isRunning ? (
                  <span className="trace-status-running">执行中</span>
                ) : elapsed !== null ? (
                  <span className="muted">{formatCompactElapsed(elapsed)}</span>
                ) : null}
                {isError && <Badge tone="danger">{status?.text ?? "失败"}</Badge>}
              </span>
            </span>
          }
        >
          <div className="trace-detail-body">
            <div className="trace-detail-meta tiny muted">
              <code className="mono">{entry.name}</code>
              <CopyButton text={entry.name} label="复制工具名" />
              {entry.at !== null && <time className="num">{formatClock(entry.at)}</time>}
              {status && <Badge tone={status.tone}>{status.text}</Badge>}
            </div>
            <PayloadViewer label="参数" value={entry.arguments} variant="subtle" />
            {entry.result && <OutcomeView result={entry.result} />}
          </div>
        </Disclosure>

        {linkedSubId && linkedHref && (
          <div className="subagent-inline-card">
            <div className="subagent-inline-main">
              <span className="subagent-inline-title">
                <Bot size={13} aria-hidden="true" />
                <a href={linkedHref} onClick={linkHandler(linkedHref)} className="plain-link truncate">
                  {linkedSub?.title || linkedSubId}
                </a>
                {linkedState && <Badge tone={linkedState.tone}>{linkedState.text}</Badge>}
                {linkedExecuting && linkedSub?.timeout_notice_sent && (
                  <Badge tone="warning">超时提醒</Badge>
                )}
                {linkedExecuting && linkedSub?.step_notice_sent && (
                  <Badge tone="warning">步数提醒</Badge>
                )}
                {linkedSub && linkedSub.depth > 0 && <Badge>{`L${linkedSub.depth}`}</Badge>}
              </span>
              <span className="tiny muted num">
                {linkedSub ? (
                  <>
                    {formatSubagentSteps(linkedSub.step, linkedSub.max_steps)} ·{" "}
                    {formatDuration(linkedSub.elapsed_seconds, { compact: true })}
                    {linkedExecuting && linkedCurrentTool ? ` · ${linkedCurrentTool}` : ""}
                  </>
                ) : (
                  `${linkedSubId}（可能已被回收）`
                )}
              </span>
            </div>
            <div className="subagent-inline-actions">
              <a className="btn btn-sm btn-secondary" href={linkedHref} onClick={linkHandler(linkedHref)}>
                详情
              </a>
              {linkedSub && linkedActive && (
                <InlineStopButton
                  label="停止"
                  confirmLabel="确认停止"
                  onConfirm={async () => {
                    await stopSubagent(linkedSub.subagent_id, linkedSub.title, { skipConfirm: true });
                    onSubagentChanged?.();
                  }}
                />
              )}
            </div>
          </div>
        )}
      </div>
    </li>
  );
});

/** 极简轮次结束分隔胶囊：常态省去尝试次数与 10 位消息 ID，放入 Tooltip。 */
const BoundaryEntry = memo(function BoundaryEntry({ entry }: { entry: EntryOf<"boundary"> }) {
  const receipts = entry.sent_receipts ?? [];
  const status = resultStatus(entry.outcome);
  const ids = receipts
    .map((receipt) => receipt.message_id ?? receipt.res_id ?? receipt.file_id)
    .filter((value) => value !== undefined && value !== null)
    .map(String);

  const summaryText =
    receipts.length > 0
      ? `本轮结束 · 已发 ${receipts.length} 条`
      : entry.outcome === "silent"
        ? "本轮结束 · 未发言"
        : `本轮结束 · ${status.text}`;

  const tooltipLines: string[] = [`状态：${status.text}`];
  if (entry.send_attempts && entry.send_attempts > 0) {
    tooltipLines.push(`发送尝试：${entry.send_attempts} 次`);
  }
  if (ids.length > 0) {
    tooltipLines.push(`消息 ID：${ids.join("、")}`);
  }
  const tooltipText = tooltipLines.join(" · ");

  return (
    <li className="session-boundary-line">
      <Tooltip content={tooltipText} side="top" delayMs={120}>
        <span className="session-boundary-pill" tabIndex={0}>
          <StatusDot tone={status.tone} />
          <span>{summaryText}</span>
          {entry.send_attempts && entry.send_attempts > 1 && (
            <span className="muted num">（重试 {entry.send_attempts - 1} 次）</span>
          )}
          {entry.at !== null && <time className="muted num">{formatClock(entry.at)}</time>}
        </span>
      </Tooltip>
    </li>
  );
});

const mediaKindLabels: Record<string, string> = {
  image: "图片",
  audio: "音频",
  video: "视频",
  file: "文件",
};

const KnowledgeFilesList = memo(function KnowledgeFilesList({
  files,
}: {
  files: EntryOf<"knowledge">["files"];
}) {
  return (
    <>
      {files.map((file) => (
        <div key={file.path} className="entry-file">
          <div className="row">
            <p className="tiny muted mono grow">{file.path}</p>
            <CopyButton text={file.text} label={`复制 ${file.path}`} />
          </div>
          <pre className="entry-pre">{file.text}</pre>
        </div>
      ))}
    </>
  );
});

const EntryView = memo(function EntryView({
  entry,
  botId,
}: {
  entry: SessionEntry;
  botId: string;
}) {
  switch (entry.kind) {
    case "wake": {
      const keyed = assignStableKeys(
        entry.messages,
        (msg) => msg.message_id || `${msg.sender_id}:${msg.time}`,
      );
      return (
        <li className="session-wake-group">
          <ul className="session-messages">
            {keyed.map(({ key, item: message }, idx) => (
              <MessageLine
                key={key}
                message={message}
                botId={botId}
                tag={idx === 0 ? "唤醒" : undefined}
              />
            ))}
          </ul>
          {entry.notice && <p className="small session-warning-text">{entry.notice}</p>}
        </li>
      );
    }
    case "task":
      return (
        <EntryCard label="委派任务" note={entry.title || undefined} tone="accent" at={entry.at}>
          <p className="entry-text">{entry.task}</p>
          {entry.context_hint && (
            <PayloadViewer label="补充背景" value={entry.context_hint} variant="subtle" />
          )}
        </EntryCard>
      );
    case "steer": {
      const keyed = assignStableKeys(entry.messages, (m) => `${m.source}:${m.text.slice(0, 40)}`);
      return (
        <EntryCard label={entry.resume ? "续跑指令" : "运行中纠偏"} tone="accent" at={entry.at}>
          <div className="subagent-steer-list">
            {keyed.map(({ key, item }) => (
              <div key={key} className="subagent-steer-item">
                <span className="qq-role-tag">{item.source || "主会话"}</span>
                <p className="entry-text">{item.text}</p>
              </div>
            ))}
          </div>
        </EntryCard>
      );
    }
    case "history":
      return <MessageLine message={entry.message} botId={botId} tag="历史" />;
    case "knowledge":
      return (
        <li className="session-fold-row">
          <Disclosure
            lazy
            variant="row"
            summary={
              <span className="fold-summary">
                <span className="entry-label">知识库</span>
                <span className="tiny muted truncate">
                  {entry.files.length
                    ? entry.files.map((file) => file.path).join("、")
                    : "当前没有知识库文件"}
                </span>
                {entry.at !== null && (
                  <time className="tiny muted num fold-time">{formatClock(entry.at)}</time>
                )}
              </span>
            }
          >
            <KnowledgeFilesList files={entry.files} />
          </Disclosure>
        </li>
      );
    case "media": {
      const keyed = assignStableKeys(
        entry.items,
        (item) => `${item.type}:${item.name ?? ""}:${item.bytes}`,
      );
      return (
        <EntryCard label="媒体" at={entry.at} note="原始二进制数据不在控制台展示">
          <span className="chips">
            {keyed.map(({ key, item }) => (
              <span key={key} className="chip">
                {(mediaKindLabels[item.type] ?? item.type) +
                  (item.name ? " · " + item.name : "") +
                  (item.mime ? " · " + item.mime : "") +
                  " · " +
                  formatBytes(item.bytes)}
              </span>
            ))}
          </span>
        </EntryCard>
      );
    }
    case "notice": {
      const keyed = assignStableKeys(entry.messages, (text) => text.slice(0, 60));
      return (
        <EntryCard label="运行说明" tone="warning" at={entry.at}>
          <ul className="small session-warning-text">
            {keyed.map(({ key, item: text }) => (
              <li key={key}>{text}</li>
            ))}
          </ul>
        </EntryCard>
      );
    }
    case "assistant":
      return (
        <li className="assistant-aside">
          <Tooltip content="模型内部回复正文（未发送到 QQ）" side="top" delayMs={150}>
            <span className="assistant-aside-icon" aria-hidden="true">
              <Sparkles size={13} />
            </span>
          </Tooltip>
          <div className="assistant-aside-body">
            <p className="entry-text">{entry.text}</p>
          </div>
          {entry.at !== null && (
            <time className="assistant-aside-time tiny muted num">{formatClock(entry.at)}</time>
          )}
        </li>
      );
    case "call":
      return <SendMessageBubble entry={entry} botId={botId} />;
    case "result":
      return (
        <EntryCard label="工具结果" at={entry.at}>
          <OutcomeView result={entry.result} />
        </EntryCard>
      );
    case "boundary":
      return <BoundaryEntry entry={entry} />;
    case "other":
      return (
        <li className="session-fold-row">
          <PayloadViewer label={entry.label || "其他资料"} value={entry.text} variant="row" />
        </li>
      );
    default:
      return (
        <EntryCard label="资料" at={entry.at}>
          <pre className="entry-pre">{entry.text}</pre>
        </EntryCard>
      );
  }
});

/** 汇总历史消息折叠头行：时间区间 + 前 2-3 名发言者摘要。 */
function summarizeHistoryMessages(messages: QQMessage[], botId: string): {
  timeRange: string;
  speakers: string;
} {
  const times = messages.map((m) => m.time).filter((t) => t > 0);
  let timeRange = "";
  if (times.length === 1) {
    timeRange = formatClock(times[0]);
  } else if (times.length > 1) {
    const first = formatClock(Math.min(...times));
    const last = formatClock(Math.max(...times));
    timeRange = first === last ? first : `${first} – ${last}`;
  }
  const names: string[] = [];
  const seen = new Set<string>();
  for (const msg of messages) {
    const name = (msg.sender_name || msg.sender_id).trim();
    if (!name || seen.has(name)) continue;
    seen.add(name);
    names.push(msg.sender_id === botId ? `${name}(机)` : name);
  }
  const speakers =
    names.length === 0
      ? ""
      : names.length <= 3
        ? names.join("、")
        : `${names.slice(0, 3).join("、")} 等 ${names.length} 人`;
  return { timeRange, speakers };
}

const HistoryMessageList = memo(function HistoryMessageList({
  messages,
  botId,
}: {
  messages: QQMessage[];
  botId: string;
}) {
  const keyedMsgs = useMemo(
    () => assignStableKeys(messages, (msg) => msg.message_id || `${msg.sender_id}:${msg.time}`),
    [messages],
  );
  return (
    <ul className="session-messages">
      {keyedMsgs.map(({ key, item: message }) => (
        <MessageLine key={key} message={message} botId={botId} />
      ))}
    </ul>
  );
});

const HistoryDisclosure = memo(function HistoryDisclosure({
  messages,
  botId,
}: {
  messages: QQMessage[];
  botId: string;
}) {
  const { timeRange, speakers } = useMemo(
    () => summarizeHistoryMessages(messages, botId),
    [messages, botId],
  );
  return (
    <li className="session-fold-row">
      <Disclosure
        lazy
        variant="row"
        className="session-history-disclosure"
        summary={
          <span className="fold-summary">
            <span className="entry-label">补入历史消息 {messages.length} 条</span>
            {timeRange && <span className="tiny muted num nowrap">{timeRange}</span>}
            {speakers && <span className="tiny muted truncate">{speakers}</span>}
          </span>
        }
      >
        <HistoryMessageList messages={messages} botId={botId} />
      </Disclosure>
    </li>
  );
});

type TurnItem =
  | { type: "history"; key: string; messages: QQMessage[] }
  | { type: "traces"; key: string; calls: EntryOf<"call">[] }
  | { type: "entry"; key: string; entry: SessionEntry };

function isEntryVisibleInChatMode(entry: SessionEntry, isSubagent: boolean): boolean {
  if (entry.kind === "wake" || entry.kind === "summary" || entry.kind === "boundary") return true;
  if (entry.kind === "call" && entry.name === "qq__send_message") return true;
  if (isSubagent && (entry.kind === "task" || entry.kind === "steer" || entry.kind === "assistant")) {
    return true;
  }
  return false;
}

const TurnSection = memo(function TurnSection({
  block,
  current,
  botId,
  tools,
  scopeKey,
  subagentsById,
  onSubagentChanged,
  viewMode,
  isSubagent,
}: {
  block: Extract<TimelineBlock, { type: "turn" }>;
  current: boolean;
  botId: string;
  tools: Map<string, string>;
  scopeKey?: string;
  subagentsById?: Map<string, SubagentSummary>;
  onSubagentChanged?: () => void;
  viewMode: TimelineViewMode;
  isSubagent: boolean;
}) {
  const boundary = block.entries.find((entry): entry is EntryOf<"boundary"> => entry.kind === "boundary");
  const wake = block.entries.find(
    (entry) => entry.kind === "wake" || entry.kind === "task" || entry.kind === "steer",
  );
  const started = wake?.at ?? block.entries[0]?.at ?? null;
  const status = boundary ? resultStatus(boundary.outcome) : null;

  const visibleEntries = useMemo(
    () =>
      viewMode === "chat"
        ? block.entries.filter((entry) => isEntryVisibleInChatMode(entry, isSubagent))
        : block.entries,
    [block.entries, viewMode, isSubagent],
  );

  const hiddenTraceCount = block.entries.length - visibleEntries.length;

  const items = useMemo<TurnItem[]>(() => {
    const raw: Array<
      | { type: "history"; messages: QQMessage[] }
      | { type: "traces"; calls: EntryOf<"call">[] }
      | { type: "entry"; entry: SessionEntry }
    > = [];
    for (const entry of visibleEntries) {
      const last = raw.at(-1);
      if (entry.kind === "history") {
        if (last?.type === "history") last.messages.push(entry.message);
        else raw.push({ type: "history", messages: [entry.message] });
      } else if (entry.kind === "call" && entry.name !== "qq__send_message") {
        if (last?.type === "traces") last.calls.push(entry);
        else raw.push({ type: "traces", calls: [entry] });
      } else {
        raw.push({ type: "entry", entry });
      }
    }
    return assignStableKeys(raw, (item) => {
      if (item.type === "history") {
        const first = item.messages[0];
        return `hist:${first?.message_id || first?.time || "0"}:${item.messages.length}`;
      }
      if (item.type === "traces") {
        return `traces:${item.calls[0]?.id ?? "0"}`;
      }
      return entryFingerprint(item.entry);
    }).map(({ key, item }) => ({ ...item, key }));
  }, [visibleEntries]);

  if (viewMode === "chat" && visibleEntries.length === 0) return null;

  return (
    <section className="session-turn">
      <header className="session-turn-head">
        <h3>第 {block.turn} 轮</h3>
        {started !== null && (
          <span className="tiny muted num">
            {formatClock(started)}
            {boundary?.at != null ? " – " + formatClock(boundary.at) : ""}
          </span>
        )}
        {current ? (
          <Badge tone="accent">进行中</Badge>
        ) : (
          status && <Badge tone={status.tone}>{status.text}</Badge>
        )}
        {!wake && <span className="tiny muted">前段已压缩</span>}
        {viewMode === "chat" && hiddenTraceCount > 0 && (
          <span className="tiny muted num">已折叠 {hiddenTraceCount} 项内部轨迹</span>
        )}
      </header>

      <ol className="session-entries">
        {items.map((item) => {
          if (item.type === "history") {
            return <HistoryDisclosure key={item.key} messages={item.messages} botId={botId} />;
          }

          if (item.type === "traces") {
            return (
              <li key={item.key} className="trace-group-wrap">
                <ol className="trace-group" aria-label="工具调用轨迹">
                  {item.calls.map((call) => (
                    <TraceRow
                      key={call.id}
                      entry={call}
                      tools={tools}
                      scopeKey={scopeKey}
                      subagentsById={subagentsById}
                      onSubagentChanged={onSubagentChanged}
                    />
                  ))}
                </ol>
              </li>
            );
          }

          return <EntryView key={item.key} entry={item.entry} botId={botId} />;
        })}
      </ol>
    </section>
  );
});

const StandaloneEntry = memo(function StandaloneEntry({
  entry,
  botId,
  viewMode,
  isSubagent,
}: {
  entry: SessionEntry;
  botId: string;
  viewMode: TimelineViewMode;
  isSubagent: boolean;
}) {
  const stats = useMemo(
    () => (entry.kind === "system" || entry.kind === "transfer" ? estimateTextStats(entry.text) : null),
    [entry],
  );

  if (viewMode === "chat" && !isEntryVisibleInChatMode(entry, isSubagent)) {
    return null;
  }

  if (entry.kind === "system") {
    return (
      <Disclosure
        lazy
        variant="row"
        className="session-system-disclosure"
        summary={
          <span className="fold-summary">
            <span className="entry-label">系统提示</span>
            <span className="tiny muted num">
              {formatNumber(stats?.chars ?? 0)} 字 · 约 {formatCompactTokens(stats?.estTokens ?? 0)} token
            </span>
          </span>
        }
        actions={<CopyButton text={entry.text} label="复制系统提示" />}
      >
        <pre className="entry-pre">{entry.text}</pre>
      </Disclosure>
    );
  }

  if (entry.kind === "summary") {
    return (
      <section className="session-standalone session-digest">
        <div className="entry-head">
          <span className="entry-label">
            {entry.origin === "pre_expiry"
              ? "临期预压缩摘要"
              : entry.origin === "idle"
                ? "历史压缩摘要"
                : "轮内压缩摘要"}
          </span>
          <span className="tiny muted">
            {(entry.turn !== null ? "第 " + entry.turn + " 轮" : "") + "生成，替代了更早的原文"}
            {entry.model ? " · " + shortModelName(entry.model) : ""}
          </span>
          {entry.at !== null && (
            <time className="tiny muted num entry-time">{formatClock(entry.at)}</time>
          )}
        </div>
        <p className="entry-text">{entry.text}</p>
      </section>
    );
  }

  if (entry.kind === "transfer") {
    return (
      <Disclosure
        lazy
        variant="row"
        className="session-system-disclosure"
        summary={
          <span className="fold-summary">
            <span className="entry-label">切换模型前的资料</span>
            <span className="tiny muted num">{formatNumber(stats?.chars ?? 0)} 字</span>
          </span>
        }
        actions={<CopyButton text={entry.text} label="复制转入资料" />}
      >
        <pre className="entry-pre">{entry.text}</pre>
      </Disclosure>
    );
  }

  return (
    <ol className="session-entries">
      <EntryView entry={entry} botId={botId} />
    </ol>
  );
});

/* ---------- 实时命令尾块（归位到子代理时间线最底端） ---------- */

const LiveExecutionBlock = memo(function LiveExecutionBlock({ live }: { live: LiveExecution }) {
  const queued = live.state === "queued";
  return (
    <section className="live-exec-card" aria-label="实时工作区命令">
      <header className="live-exec-head">
        <Terminal size={14} className="live-exec-icon" aria-hidden="true" />
        <strong>实时工作区命令</strong>
        <Badge tone={queued ? "warning" : "accent"}>{queued ? "等待槽位" : "运行中"}</Badge>
        <span className="tiny muted num grow">
          {formatDuration(live.elapsed_seconds, { compact: true })}
          {!queued && ` · ${formatBytes(live.output_bytes)}`}
          {live.cwd ? ` · ${live.cwd}` : ""}
        </span>
        <CopyButton text={live.command_preview} label="复制命令" />
      </header>
      <div className="live-exec-box">
        <code className="live-exec-cmd">{live.command_preview}</code>
        {!queued && (
          <pre className="entry-pre live-exec-tail">{live.output_tail || "（尚无输出）"}</pre>
        )}
      </div>
    </section>
  );
});

/* ---------- 时间线列表正文（独立记忆化，避免滚动显隐回底胶囊时重渲染整棵列表） ---------- */

const TimelineContent = memo(function TimelineContent({
  entries,
  active,
  botId,
  tools,
  scopeKey,
  subagentsById,
  onSubagentChanged,
  viewMode,
  onResetViewMode,
  isSubagent,
  pendingMessages,
  liveExecution,
  queuedSteers,
}: {
  entries: SessionEntry[];
  active: boolean;
  botId: string;
  tools: Map<string, string>;
  scopeKey?: string;
  subagentsById?: Map<string, SubagentSummary>;
  onSubagentChanged?: () => void;
  viewMode: TimelineViewMode;
  onResetViewMode?: () => void;
  isSubagent: boolean;
  pendingMessages: QQMessage[];
  liveExecution: LiveExecution | null;
  queuedSteers: QueuedSteer[];
}) {
  const prevBlocksRef = useRef<TimelineBlock[]>([]);
  const blocks = useMemo(() => {
    const next = stabilizeBlocks(prevBlocksRef.current, groupEntries(entries));
    prevBlocksRef.current = next;
    return next;
  }, [entries]);
  const keyedBlocks = useMemo(() => assignStableKeys(blocks, blockFingerprint), [blocks]);

  const lastTurn = useMemo(() => blocks.findLast((block) => block.type === "turn"), [blocks]);
  const hasVisibleInChat = useMemo(
    () =>
      viewMode === "full" ||
      entries.some((entry) => isEntryVisibleInChatMode(entry, isSubagent)) ||
      pendingMessages.length > 0 ||
      Boolean(liveExecution),
    [viewMode, entries, isSubagent, pendingMessages.length, liveExecution],
  );

  const keyedPending = useMemo(
    () =>
      assignStableKeys(
        pendingMessages,
        (msg) => msg.message_id || `${msg.sender_id}:${msg.time}`,
      ),
    [pendingMessages],
  );
  const keyedSteers = useMemo(
    () =>
      assignStableKeys(queuedSteers, (steer) => `${steer.source}:${steer.text.slice(0, 48)}`),
    [queuedSteers],
  );

  return (
    <>
      {!hasVisibleInChat ? (
        <EmptyState
          icon={ScrollText}
          title="当前没有对话消息"
          compact
          action={
            onResetViewMode && (
              <Button size="sm" onClick={onResetViewMode}>
                切换回完整轨迹
              </Button>
            )
          }
        >
          当前视图仅展示聊天与发送记录；已隐藏 {entries.length} 条系统与工具轨迹。
        </EmptyState>
      ) : (
        keyedBlocks.map(({ key, item: block }) =>
          block.type === "turn" ? (
            <TurnSection
              key={key}
              block={block}
              botId={botId}
              tools={tools}
              scopeKey={scopeKey}
              subagentsById={subagentsById}
              onSubagentChanged={onSubagentChanged}
              viewMode={viewMode}
              isSubagent={isSubagent}
              current={
                active &&
                block === lastTurn &&
                !block.entries.some((entry) => entry.kind === "boundary")
              }
            />
          ) : (
            <StandaloneEntry
              key={key}
              entry={block.entry}
              botId={botId}
              viewMode={viewMode}
              isSubagent={isSubagent}
            />
          ),
        )
      )}

      {/* 主会话排队消息归位到时间线最底端 */}
      {keyedPending.length > 0 && (
        <section className="session-pending-group" aria-label="即将进入下一轮的排队消息">
          <header className="session-pending-head">
            <Badge tone="accent">即将进入下一轮</Badge>
            <span className="tiny muted num">排队 {keyedPending.length} 条 · 本轮结束后合并处理</span>
          </header>
          <ul className="session-messages">
            {keyedPending.map(({ key, item: message }) => (
              <MessageLine key={key} message={message} botId={botId} tag="排队" />
            ))}
          </ul>
        </section>
      )}

      {/* 子代理实时命令归位到时间线最底端 */}
      {liveExecution && <LiveExecutionBlock live={liveExecution} />}

      {/* 子代理待注入纠偏指令归位到时间线最底端 */}
      {keyedSteers.length > 0 && (
        <section className="session-pending-group" aria-label="待注入的纠偏指令">
          <header className="session-pending-head">
            <Badge tone="accent">待注入纠偏</Badge>
            <span className="tiny muted num">共 {keyedSteers.length} 条 · 当前工具批结束后生效</span>
          </header>
          <div className="subagent-steer-list">
            {keyedSteers.map(({ key, item }) => (
              <div key={key} className="subagent-steer-item">
                <span className="qq-role-tag">{item.source}</span>
                <p className="entry-text">{item.text}</p>
              </div>
            ))}
          </div>
        </section>
      )}
    </>
  );
});

/* ---------- 时间线主组件（独立滚动 + 修复 autoFollow + 零热路径样式查询） ---------- */

const Timeline = memo(function Timeline({
  entries,
  sessionKey,
  marker,
  liveBytes = 0,
  active,
  cleared = false,
  botId,
  scopeKey,
  subagentsById,
  onSubagentChanged,
  onRefresh,
  viewMode,
  onResetViewMode,
  isSubagent = false,
  pendingMessages = EMPTY_MESSAGES,
  liveExecution = null,
  queuedSteers = EMPTY_STEERS,
  title = "保留的上下文",
  emptyTitle,
  emptyDetail,
}: {
  entries: SessionEntry[];
  sessionKey: string;
  marker: string;
  liveBytes?: number;
  active: boolean;
  cleared?: boolean;
  botId: string;
  scopeKey?: string;
  subagentsById?: Map<string, SubagentSummary>;
  onSubagentChanged?: () => void;
  onRefresh?: () => void;
  viewMode: TimelineViewMode;
  onResetViewMode?: () => void;
  isSubagent?: boolean;
  pendingMessages?: QQMessage[];
  liveExecution?: LiveExecution | null;
  queuedSteers?: QueuedSteer[];
  title?: string;
  emptyTitle?: string;
  emptyDetail?: string;
}) {
  const { titles: tools } = useToolCatalog();
  const hasAnyContent =
    entries.length > 0 ||
    pendingMessages.length > 0 ||
    Boolean(liveExecution) ||
    queuedSteers.length > 0;

  const sectionRef = useRef<HTMLElement>(null);
  const bodyPaneRef = useRef<HTMLElement | null>(null);
  const bodyScrollableRef = useRef(false);
  const endRef = useRef<HTMLDivElement>(null);
  const autoFollow = useRef(true);
  const initializedFor = useRef("");
  const seenMarker = useRef("");
  const seenLiveBytes = useRef(liveBytes);
  const lastScrollTop = useRef<number | null>(null);
  const programmaticUntil = useRef(0);
  const lastPullRefresh = useRef(0);
  const [fresh, setFresh] = useState(false);
  const [showJump, setShowJump] = useState(false);

  const syncScrollerMeta = useCallback(() => {
    const body = sectionRef.current?.closest<HTMLElement>(".detail-body") ?? null;
    bodyPaneRef.current = body;
    if (!body) {
      bodyScrollableRef.current = false;
      return;
    }
    const overflowY = getComputedStyle(body).overflowY;
    bodyScrollableRef.current = overflowY === "auto" || overflowY === "scroll";
  }, []);

  const activeScroller = useCallback((): HTMLElement | null => {
    let body = bodyPaneRef.current;
    if (!body && sectionRef.current) {
      syncScrollerMeta();
      body = bodyPaneRef.current;
    }
    if (body && bodyScrollableRef.current && body.scrollHeight > body.clientHeight + 4) {
      return body;
    }
    return null;
  }, [syncScrollerMeta]);

  const readScroll = useCallback(() => {
    const scroller = activeScroller();
    if (scroller) {
      return {
        top: scroller.scrollTop,
        client: scroller.clientHeight,
        height: scroller.scrollHeight,
        distance: scroller.scrollHeight - (scroller.scrollTop + scroller.clientHeight),
      };
    }
    const doc = document.documentElement;
    const top = window.scrollY;
    const client = window.innerHeight;
    const height = doc.scrollHeight;
    return { top, client, height, distance: height - (top + client) };
  }, [activeScroller]);

  const scrollToBottom = useCallback(
    (smooth = false) => {
      const behavior: ScrollBehavior = smooth && !prefersReducedMotion() ? "smooth" : "instant";
      programmaticUntil.current = performance.now() + (behavior === "smooth" ? 480 : 120);
      const scroller = activeScroller();
      if (scroller) {
        scroller.scrollTo({ top: scroller.scrollHeight, behavior });
      } else {
        window.scrollTo({ top: document.documentElement.scrollHeight, behavior });
      }
    },
    [activeScroller],
  );

  // 打开或切换会话后，直接定位到最底部并启用自动跟随。
  useLayoutEffect(() => {
    if (!hasAnyContent || initializedFor.current === sessionKey) return;
    initializedFor.current = sessionKey;
    seenMarker.current = marker;
    seenLiveBytes.current = liveBytes;
    autoFollow.current = true;
    setFresh(false);
    setShowJump(false);
    syncScrollerMeta();
    scrollToBottom(false);
    const raf1 = requestAnimationFrame(() => {
      if (autoFollow.current) scrollToBottom(false);
    });
    const raf2 = requestAnimationFrame(() => {
      lastScrollTop.current = readScroll().top;
    });
    return () => {
      cancelAnimationFrame(raf1);
      cancelAnimationFrame(raf2);
    };
  }, [hasAnyContent, sessionKey, marker, liveBytes, scrollToBottom, readScroll, syncScrollerMeta]);

  // 严格滚动状态机：任何向上滚动立即关闭 autoFollow；仅主动向下滚至 distance <= 20 或点按钮才恢复。
  useEffect(() => {
    if (!hasAnyContent) return;
    syncScrollerMeta();
    const bodyPane = bodyPaneRef.current;

    const triggerPullRefresh = () => {
      if (!onRefresh) return;
      const now = performance.now();
      if (now - lastPullRefresh.current < 1500) return;
      lastPullRefresh.current = now;
      onRefresh();
    };

    const pauseFollow = () => {
      programmaticUntil.current = 0;
      autoFollow.current = false;
    };

    const onWheel = (event: WheelEvent) => {
      if (event.deltaY < 0) {
        pauseFollow();
        return;
      }
      if (event.deltaY > 0) {
        const metrics = readScroll();
        if (metrics.distance <= 20) {
          autoFollow.current = true;
          setFresh(false);
          setShowJump(false);
          triggerPullRefresh();
        }
      }
    };

    let touchStartY: number | null = null;
    const onTouchStart = (event: TouchEvent) => {
      touchStartY = event.touches[0]?.clientY ?? null;
    };
    const onTouchMove = (event: TouchEvent) => {
      const currentY = event.touches[0]?.clientY;
      if (touchStartY === null || currentY === undefined) return;
      if (currentY > touchStartY + 4) {
        pauseFollow();
      } else if (currentY < touchStartY - 12 && readScroll().distance <= 20) {
        autoFollow.current = true;
        setFresh(false);
        setShowJump(false);
        triggerPullRefresh();
      }
    };

    const evaluateScroll = () => {
      const metrics = readScroll();
      const prevTop = lastScrollTop.current;
      lastScrollTop.current = metrics.top;
      if (performance.now() < programmaticUntil.current) return;

      const movedUp = prevTop !== null && metrics.top < prevTop - 1;
      const movedDown = prevTop !== null && metrics.top > prevTop + 1;

      if (movedUp) {
        autoFollow.current = false;
        setShowJump(metrics.distance > 120);
        return;
      }

      if (movedDown && metrics.distance <= 20) {
        autoFollow.current = true;
        setFresh(false);
        setShowJump(false);
        if (metrics.distance <= 8) triggerPullRefresh();
        return;
      }

      if (metrics.distance > 20) {
        autoFollow.current = false;
      }
      setShowJump(metrics.distance > 120);
    };

    let scrollRaf = 0;
    const onScroll = () => {
      if (scrollRaf) return;
      scrollRaf = requestAnimationFrame(() => {
        scrollRaf = 0;
        evaluateScroll();
      });
    };

    const onResize = () => {
      syncScrollerMeta();
      evaluateScroll();
    };

    const gestureTarget: EventTarget = bodyPane ?? window;
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", onResize);
    bodyPane?.addEventListener("scroll", onScroll, { passive: true });
    gestureTarget.addEventListener("wheel", onWheel as EventListener, { passive: true });
    gestureTarget.addEventListener("touchstart", onTouchStart as EventListener, { passive: true });
    gestureTarget.addEventListener("touchmove", onTouchMove as EventListener, { passive: true });
    return () => {
      cancelAnimationFrame(scrollRaf);
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", onResize);
      bodyPane?.removeEventListener("scroll", onScroll);
      gestureTarget.removeEventListener("wheel", onWheel as EventListener);
      gestureTarget.removeEventListener("touchstart", onTouchStart as EventListener);
      gestureTarget.removeEventListener("touchmove", onTouchMove as EventListener);
    };
  }, [hasAnyContent, onRefresh, readScroll, syncScrollerMeta]);

  const jump = useCallback(() => {
    autoFollow.current = true;
    setFresh(false);
    setShowJump(false);
    scrollToBottom(true);
    onRefresh?.();
  }, [onRefresh, scrollToBottom]);

  // 仅当新条目到达（marker 变化）或流式命令 output_bytes 增长且 autoFollow === true 时贴底。
  useEffect(() => {
    const prevMarker = seenMarker.current;
    const prevBytes = seenLiveBytes.current;
    seenMarker.current = marker;
    seenLiveBytes.current = liveBytes;

    const markerChanged = Boolean(prevMarker) && prevMarker !== marker;
    const bytesGrew = liveBytes > prevBytes;
    if (!markerChanged && !bytesGrew) return;

    if (autoFollow.current) {
      scrollToBottom(false);
      requestAnimationFrame(() => {
        if (autoFollow.current) scrollToBottom(false);
      });
    } else {
      setFresh(true);
    }
  }, [marker, liveBytes, scrollToBottom]);

  if (!hasAnyContent) {
    return (
      <EmptyState
        icon={ScrollText}
        title={emptyTitle ?? (cleared ? "上下文已清空" : "还没有内容")}
        compact
      >
        {emptyDetail ??
          (cleared ? "下次唤醒时会从近期 QQ 历史重新建立上下文。" : "会话建立后，这里会按轮次显示保留的内容。")}
      </EmptyState>
    );
  }

  const floatVisible = fresh || showJump;

  return (
    <section ref={sectionRef} className="session-timeline" aria-label={title}>
      <TimelineContent
        entries={entries}
        active={active}
        botId={botId}
        tools={tools}
        scopeKey={scopeKey}
        subagentsById={subagentsById}
        onSubagentChanged={onSubagentChanged}
        viewMode={viewMode}
        onResetViewMode={onResetViewMode}
        isSubagent={isSubagent}
        pendingMessages={pendingMessages}
        liveExecution={liveExecution}
        queuedSteers={queuedSteers}
      />

      <div ref={endRef} className="session-end" />

      {/* 移出文档流，绝对定位在 .session-detail-pane 视口底部居中 */}
      <div
        className={"session-fresh-anchor" + (floatVisible ? " is-visible" : "")}
        aria-hidden={!floatVisible || undefined}
      >
        <button
          type="button"
          tabIndex={floatVisible ? 0 : -1}
          className={"session-fresh" + (fresh ? "" : " is-subtle")}
          onClick={jump}
        >
          <ArrowDown size={14} aria-hidden="true" />
          <span>{fresh ? "有新内容" : "回到底部"}</span>
        </button>
      </div>
    </section>
  );
});

/* ---------- 轻量切换骨架占位（替代整屏 Spinner 跳闪） ---------- */

function SessionLoadingSkeleton() {
  return (
    <div className="session-skeleton" role="status" aria-label="正在加载会话内容">
      <div className="skeleton-pill" />
      <div className="skeleton-row">
        <span className="skeleton-avatar" />
        <div className="skeleton-bubble w-60" />
      </div>
      <div className="skeleton-row is-right">
        <span className="skeleton-avatar" />
        <div className="skeleton-bubble w-48" />
      </div>
      <div className="skeleton-trace" />
      <div className="skeleton-row">
        <span className="skeleton-avatar" />
        <div className="skeleton-bubble w-72" />
      </div>
    </div>
  );
}

function TelemetryBarSkeleton() {
  return (
    <div className="telemetry-bar telemetry-bar-skeleton" aria-hidden="true">
      <span className="skeleton-bar-track" />
      <span className="skeleton-chip" />
      <span className="skeleton-chip w-short" />
    </div>
  );
}

/* ---------- 主会话详情页 ---------- */

function SessionView({
  scopeKey,
  runtime,
  multiBot,
  asideToggle,
  refreshNonce,
}: {
  scopeKey: string;
  runtime: RuntimeEnvelope | null;
  multiBot: boolean;
  asideToggle?: ReactNode;
  refreshNonce: number;
}) {
  const groups = useGroupNames();
  const catalog = useToolCatalog();
  const [viewMode, setViewMode] = useState<TimelineViewMode>("full");
  const [toolsDrawerOpen, setToolsDrawerOpen] = useState(false);

  const summary = runtime?.sessions.find((item) => item.scope_key === scopeKey);
  const preparing = runtime?.turns.some((turn) => turn.scope_key === scopeKey) ?? false;
  const runtimeSubs = useMemo(
    () => (runtime?.subagents ?? []).filter((item) => item.scope_key === scopeKey),
    [runtime?.subagents, scopeKey],
  );
  const subSignal = runtimeSubs
    .map(
      (item) =>
        `${item.subagent_id}:${item.state}:${item.step}:${item.updated_at}:${item.retry_count ?? 0}:${item.live_execution?.output_bytes ?? 0}`,
    )
    .join(",");

  const { detail, missing, error, refresh } = useSessionDetail(
    scopeKey,
    [
      summary?.session_id,
      summary?.updated_at,
      summary?.state,
      summary?.pending,
      summary?.active_subagents,
      preparing,
      subSignal,
      refreshNonce,
    ].join("|"),
  );

  const subagentsById = useStableSubagentsMap(runtimeSubs, detail?.subagents);
  const resetViewMode = useCallback(() => setViewMode("full"), []);
  const openToolsDrawer = useCallback(() => setToolsDrawerOpen(true), []);
  const closeToolsDrawer = useCallback(() => setToolsDrawerOpen(false), []);

  const scope = parseScopeKey(scopeKey);
  const back = { to: "/sessions", label: "会话列表" };
  const title = scopeLabel(scopeKey, groups);
  const settings = scope ? conversationRoute(scope.kind, scope.peer) : "/conversations";
  const botId = scope?.bot ?? "";
  const avatar = (
    <QQAvatar
      kind={scope?.kind === "private" ? "user" : "group"}
      id={scope?.peer ?? ""}
      name={title}
      size="md"
    />
  );

  const headerSubtitle = scope && (
    <span className="session-header-sub">
      <span className="mono">{(scope.kind === "group" ? "群 " : "私聊 ") + scope.peer}</span>
      <CopyButton text={scope.peer} label={scope.kind === "group" ? "复制群号" : "复制 QQ 号"} />
      {multiBot && <span className="muted">· 机器人 {scope.bot}</span>}
    </span>
  );

  if (!detail) {
    const fallbackState = summary?.state ?? (preparing ? "running" : undefined);
    return (
      <DetailPane
        className="session-detail-pane"
        header={
          <DetailHeader
            back={back}
            avatar={avatar}
            title={title}
            subtitle={headerSubtitle}
            badges={
              fallbackState && (
                <Badge tone={stateTone(fallbackState)}>{turnState(fallbackState).text}</Badge>
              )
            }
            actions={asideToggle}
          />
        }
        pinned={!missing && !error ? <TelemetryBarSkeleton /> : undefined}
      >
        {missing && preparing ? (
          <EmptyState title="正在建立会话" compact>
            首次唤醒正在读取历史，会话建立后会自动显示。
          </EmptyState>
        ) : missing ? (
          <EmptyState
            icon={CircleAlert}
            title="这个会话没有保留的上下文"
            action={<Button onClick={() => void navigate(settings)}>打开会话设置</Button>}
          >
            它可能还没有被唤醒、已被容量回收，或者 MyBot 重启过。
          </EmptyState>
        ) : error ? (
          <EmptyState icon={CircleAlert} title="无法读取会话" action={<Button onClick={refresh}>重试</Button>}>
            {error}
          </EmptyState>
        ) : (
          <SessionLoadingSkeleton />
        )}
      </DetailPane>
    );
  }

  const busy = isBusy(detail.state);
  const activeSubs = detail.active_subagents ?? 0;
  const needStop = busy || activeSubs > 0;
  const lastPendingId = detail.pending_messages.at(-1)?.message_id ?? "";
  const timelineMarker = `${detail.session_id}:${detail.version}:${detail.pending_messages.length}:${lastPendingId}`;

  const menuItems: MenuItem[] = [
    {
      label: "会话设置",
      icon: SlidersHorizontal,
      onSelect: () => void navigate(settings),
    },
    {
      label: needStop ? "停止并重置上下文" : "重置上下文",
      icon: RotateCcw,
      danger: true,
      disabled: detail.cleared && !needStop,
      onSelect: () => {
        void resetSession(scopeKey, busy, activeSubs).then(() => refresh());
      },
    },
  ];

  return (
    <>
      <DetailPane
        className="session-detail-pane"
        header={
          <DetailHeader
            back={back}
            avatar={avatar}
            title={title}
            subtitle={headerSubtitle}
            badges={
              <>
                <Badge tone={stateTone(detail.state)}>{turnState(detail.state).text}</Badge>
                {activeSubs > 0 && <Badge tone="accent">{activeSubs} 子代理</Badge>}
                {detail.cleared && <Badge>已重置</Badge>}
              </>
            }
            actions={
              <>
                {busy && (
                  <InlineStopButton
                    label="停止本轮"
                    confirmLabel="确认停止"
                    onConfirm={async () => {
                      await stopTurn(scopeKey, { skipConfirm: true });
                      refresh();
                    }}
                  />
                )}
                {asideToggle}
                <Menu items={menuItems} label="会话更多操作" />
              </>
            }
          />
        }
        pinned={
          <ContextTelemetryBar
            mode="session"
            context={detail.context}
            model={detail.model}
            viewMode={viewMode}
            onViewModeChange={setViewMode}
            turns={detail.turns}
            retainedBytes={detail.retained_bytes}
            updatedAt={detail.updated_at}
            lastOutcome={detail.last_outcome}
            availableToolsCount={detail.available_tools.length}
            onOpenTools={openToolsDrawer}
            toolTitles={catalog.titles}
          />
        }
      >
        {detail.cleared && (
          <Banner tone="accent" icon={RotateCcw}>
            上下文已重置，下次唤醒时将重新建立。
          </Banner>
        )}
        {error && (
          <p className="danger-text small" role="alert">
            刷新失败：{error}。下面是上次读取的内容。
          </p>
        )}
        <Timeline
          entries={detail.entries ?? EMPTY_ENTRIES}
          sessionKey={scopeKey + ":" + detail.session_id}
          marker={timelineMarker}
          active={busy}
          cleared={detail.cleared}
          botId={botId}
          scopeKey={scopeKey}
          subagentsById={subagentsById}
          onSubagentChanged={refresh}
          onRefresh={refresh}
          viewMode={viewMode}
          onResetViewMode={resetViewMode}
          pendingMessages={detail.pending_messages}
        />
      </DetailPane>

      <AvailableToolsDrawer
        open={toolsDrawerOpen}
        onClose={closeToolsDrawer}
        names={detail.available_tools}
        catalog={catalog}
        settingsRoute={settings}
      />
    </>
  );
}

/* ---------- 子代理底部固定输入栏（独立于滚动区） ---------- */

function SubagentComposerBar({
  detail,
  onSubmitted,
}: {
  detail: SubagentDetail;
  onSubmitted: () => void;
}) {
  const active = isSubagentActive(detail.state);
  const waitingInput = detail.state === "waiting_input";
  const [message, setMessage] = useState("");
  const [extraStepsText, setExtraStepsText] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  useLayoutEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = Math.min(132, Math.max(34, el.scrollHeight)) + "px";
  }, [message]);

  if (!active && !detail.can_resume) return null;

  const parseExtraSteps = (): number | undefined => {
    const raw = extraStepsText.trim();
    if (!raw) return undefined;
    const parsed = Number.parseInt(raw, 10);
    if (Number.isNaN(parsed)) return undefined;
    return Math.min(10000, Math.max(0, parsed));
  };

  const submit = async () => {
    const trimmed = message.trim();
    if (!trimmed || submitting) return;
    setSubmitting(true);
    try {
      const result = await sendSubagentInstruction(detail.subagent_id, trimmed, {
        isResume: !active,
        extraSteps: !active ? parseExtraSteps() : undefined,
      });
      if (result) {
        setMessage("");
        onSubmitted();
      }
    } finally {
      setSubmitting(false);
    }
  };

  const modKey = modKeyLabel();

  return (
    <div
      className="subagent-composer"
      role="region"
      aria-label={waitingInput ? "回复子代理" : active ? "发送纠偏指令" : "续跑子代理"}
    >
      <div className="subagent-composer-inner">
        <textarea
          ref={textareaRef}
          className="subagent-composer-input"
          rows={1}
          value={message}
          disabled={submitting}
          placeholder={
            waitingInput
              ? "输入补充信息或确认答复，子代理将在原上下文无缝续跑…"
              : active
                ? "输入纠偏或补充要求，当前工具批结束后注入…"
                : "输入续跑指令，保留原上下文继续执行…"
          }
          aria-label={waitingInput ? "回复子代理" : active ? "纠偏指令" : "续跑指令"}
          onChange={(event) => setMessage(event.target.value)}
          onKeyDown={(event) => {
            if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
              event.preventDefault();
              void submit();
            }
          }}
        />
        <div className="subagent-composer-controls">
          {!active && (
            <Tooltip content="续跑步数提醒：留空沿用默认，填 0 表示无步数上限" side="top">
              <label className="subagent-composer-steps tiny muted">
                <span>步数</span>
                <input
                  type="number"
                  min={0}
                  max={10000}
                  placeholder="默认"
                  value={extraStepsText}
                  disabled={submitting}
                  onChange={(event) => setExtraStepsText(event.target.value)}
                />
              </label>
            </Tooltip>
          )}
          <span className="subagent-composer-hint tiny muted">
            <Kbd>{modKey}+Enter</Kbd>
          </span>
          <Button
            variant="primary"
            size="sm"
            icon={active ? Send : Play}
            loading={submitting}
            disabled={!message.trim()}
            onClick={() => void submit()}
          >
            {waitingInput ? "回复并续跑" : active ? "发送纠偏" : "续跑"}
          </Button>
        </div>
      </div>
    </div>
  );
}

/* ---------- 子代理详情页 ---------- */

function SubagentView({
  scopeKey,
  subagentId,
  runtime,
  asideToggle,
  refreshNonce,
}: {
  scopeKey: string;
  subagentId: string;
  runtime: RuntimeEnvelope | null;
  asideToggle?: ReactNode;
  refreshNonce: number;
}) {
  const groups = useGroupNames();
  const { titles: toolTitles } = useToolCatalog();
  const [viewMode, setViewMode] = useState<TimelineViewMode>("full");

  const summary = runtime?.subagents?.find((item) => item.subagent_id === subagentId);
  const { detail, missing, error, refresh } = useSubagentDetail(
    subagentId,
    [
      summary?.state,
      summary?.step,
      summary?.updated_at,
      summary?.pending_steers,
      summary?.retry_count,
      summary?.consecutive_retries,
      summary?.current_tool,
      summary?.live_execution?.output_bytes,
      refreshNonce,
    ].join("|"),
  );

  const effectiveScopeKey = detail?.scope_key ?? scopeKey;
  const scope = parseScopeKey(effectiveScopeKey);
  const scopeSubagents = useMemo(
    () => (runtime?.subagents ?? []).filter((item) => item.scope_key === effectiveScopeKey),
    [runtime?.subagents, effectiveScopeKey],
  );
  const subagentsById = useStableSubagentsMap(scopeSubagents);
  const resetViewMode = useCallback(() => setViewMode("full"), []);
  const childrenSubagents = useMemo(
    () => scopeSubagents.filter((item) => item.parent_subagent_id === subagentId),
    [scopeSubagents, subagentId],
  );

  const parentTitle = scopeLabel(effectiveScopeKey, groups);
  const mainHref = sessionRoute(effectiveScopeKey);
  const back = { to: mainHref, label: parentTitle };
  const botId = scope?.bot ?? "";
  const st = subagentState(detail?.state ?? summary?.state);
  const active = isSubagentActive(detail?.state ?? summary?.state);
  const avatar = (
    <QQAvatar
      kind="icon"
      icon={Bot}
      name={detail?.title ?? summary?.title ?? subagentId}
      size="md"
      tone={st.tone}
    />
  );

  const parentSubId = detail?.parent_subagent_id ?? summary?.parent_subagent_id ?? "";
  const parentSub = parentSubId ? subagentsById.get(parentSubId) : undefined;
  const parentSubHref = parentSubId ? subagentRoute(effectiveScopeKey, parentSubId) : "";

  const breadcrumbSubtitle = (
    <nav className="subagent-breadcrumb" aria-label="子代理所属路径">
      <a href={mainHref} onClick={linkHandler(mainHref)} className="subagent-crumb-link truncate">
        {parentTitle}
      </a>
      {parentSubId && (
        <>
          <ChevronRight size={12} className="muted" aria-hidden="true" />
          {parentSub ? (
            <a
              href={parentSubHref}
              onClick={linkHandler(parentSubHref)}
              className="subagent-crumb-link truncate"
            >
              {parentSub.title}
            </a>
          ) : (
            <span className="mono muted">{parentSubId}</span>
          )}
        </>
      )}
      <span className="muted">·</span>
      <span className="mono muted">{detail?.subagent_id ?? subagentId}</span>
      <CopyButton text={detail?.subagent_id ?? subagentId} label="复制子代理 ID" />
    </nav>
  );

  if (!detail) {
    return (
      <DetailPane
        className="session-detail-pane"
        header={
          <DetailHeader
            back={back}
            avatar={avatar}
            title={summary?.title ?? subagentId}
            subtitle={breadcrumbSubtitle}
            badges={summary && <Badge tone={st.tone}>{st.text}</Badge>}
            actions={asideToggle}
          />
        }
        pinned={!missing && !error ? <TelemetryBarSkeleton /> : undefined}
      >
        {missing ? (
          <EmptyState
            icon={CircleAlert}
            title="这个子代理记录不存在或已被回收"
            action={<Button onClick={() => void navigate(mainHref)}>返回主会话</Button>}
          >
            子代理仅保留在有界运行内存中；主会话重置、记录淘汰或 MyBot 重启后会清空。
          </EmptyState>
        ) : error ? (
          <EmptyState icon={CircleAlert} title="无法读取子代理详情" action={<Button onClick={refresh}>重试</Button>}>
            {error}
          </EmptyState>
        ) : (
          <SessionLoadingSkeleton />
        )}
      </DetailPane>
    );
  }

  const retryCount = detail.retry_count ?? 0;
  const consecRetries = detail.consecutive_retries ?? 0;
  const showRequestErrorBanner =
    Boolean(detail.last_request_error) &&
    (!detail.error || !detail.error.includes(detail.last_request_error ?? ""));
  const hasReport = Boolean(detail.report?.trim());
  const artifacts = detail.artifacts ?? [];
  const hasAuxiliary =
    childrenSubagents.length > 0 ||
    detail.generated_ids.length > 0 ||
    Boolean(detail.work_dir) ||
    artifacts.length > 0;
  const timelineMarker = `${detail.subagent_id}:${detail.version}:${detail.queued_steers.length}:${detail.live_execution?.execution_id ?? ""}:${detail.live_execution?.state ?? ""}:${detail.waiting_question ?? ""}`;

  return (
    <div className="subagent-detail-shell">
      <DetailPane
        className="session-detail-pane"
        header={
          <DetailHeader
            back={back}
            avatar={avatar}
            title={detail.title}
            subtitle={breadcrumbSubtitle}
            badges={
              <>
                <Badge tone={st.tone}>{st.text}</Badge>
                {isSubagentExecuting(detail.state) && detail.timeout_notice_sent && (
                  <Badge tone="warning">超时提醒</Badge>
                )}
                {isSubagentExecuting(detail.state) && detail.step_notice_sent && (
                  <Badge tone="warning">步数提醒</Badge>
                )}
                {detail.depth > 0 && <Badge>{`L${detail.depth}`}</Badge>}
              </>
            }
            actions={
              <>
                {active && (
                  <InlineStopButton
                    label="停止子代理"
                    confirmLabel="确认停止"
                    onConfirm={async () => {
                      await stopSubagent(detail.subagent_id, detail.title, { skipConfirm: true });
                      refresh();
                    }}
                  />
                )}
                {asideToggle}
              </>
            }
          />
        }
        pinned={
          <ContextTelemetryBar
            mode="subagent"
            context={detail.context}
            model={detail.model}
            viewMode={viewMode}
            onViewModeChange={setViewMode}
            subagent={detail}
            toolTitles={toolTitles}
          />
        }
      >
        {detail.state === "waiting_input" && detail.waiting_question && (
          <Banner tone="warning" icon={CircleAlert} title="子代理正在等待回复">
            {detail.waiting_question}
          </Banner>
        )}
        {detail.error && (
          <Banner tone={detail.state === "failed" ? "danger" : "warning"} icon={CircleAlert}>
            {detail.error}
          </Banner>
        )}
        {showRequestErrorBanner && (
          <Banner tone="warning" icon={CircleAlert}>
            最近模型请求异常（累计重试 {retryCount} 次
            {consecRetries > 0 ? `，当前连续重试 ${consecRetries} 次` : ""}）：{detail.last_request_error}
          </Banner>
        )}
        {error && (
          <p className="danger-text small" role="alert">
            刷新失败：{error}。下面是上次读取的内容。
          </p>
        )}

        {hasReport && (
          <Disclosure
            lazy
            variant="card"
            defaultOpen={!active}
            className="subagent-report-card"
            summary={
              <span className="fold-summary">
                <FileText size={14} className="subagent-report-icon" aria-hidden="true" />
                <span className="subagent-report-title">最终汇报</span>
                <span className="tiny muted num">
                  {formatNumber(detail.report.length)} 字
                </span>
              </span>
            }
            actions={<CopyButton text={detail.report} label="复制汇报正文" />}
          >
            <p className="entry-text">{detail.report}</p>
          </Disclosure>
        )}

        {hasAuxiliary && (
          <div className="subagent-aux-strip">
            {childrenSubagents.length > 0 && (
              <div className="subagent-aux-group">
                <span className="tiny muted nowrap">下级子代理</span>
                <div className="subagent-children-list">
                  {childrenSubagents.map((child) => {
                    const cst = subagentState(child.state);
                    const href = subagentRoute(effectiveScopeKey, child.subagent_id);
                    return (
                      <a
                        key={child.subagent_id}
                        href={href}
                        onClick={linkHandler(href)}
                        className="subagent-child-chip"
                      >
                        <StatusDot tone={cst.tone} />
                        <span className="truncate">{child.title}</span>
                        <span className="tiny muted num">
                          {formatSubagentSteps(child.step, child.max_steps)}
                        </span>
                      </a>
                    );
                  })}
                </div>
              </div>
            )}
            {detail.work_dir && (
              <div className="subagent-aux-group">
                <span className="tiny muted nowrap">工作目录</span>
                <span className="chip mono">{detail.work_dir}</span>
              </div>
            )}
            {artifacts.length > 0 && (
              <div className="subagent-aux-group">
                <span className="tiny muted nowrap">阶段产物</span>
                <span className="chips">
                  {artifacts.map((art) => (
                    <span key={art} className="chip mono">
                      {art}
                    </span>
                  ))}
                </span>
              </div>
            )}
            {detail.generated_ids.length > 0 && (
              <div className="subagent-aux-group">
                <span className="tiny muted nowrap">生成媒体</span>
                <span className="chips">
                  {detail.generated_ids.map((gid) => (
                    <span key={gid} className="chip mono">
                      {gid}
                    </span>
                  ))}
                </span>
              </div>
            )}
          </div>
        )}

        <Timeline
          entries={detail.entries ?? EMPTY_ENTRIES}
          sessionKey={"subagent:" + detail.subagent_id}
          marker={timelineMarker}
          liveBytes={detail.live_execution?.output_bytes ?? 0}
          active={active}
          botId={botId}
          scopeKey={effectiveScopeKey}
          subagentsById={subagentsById}
          onSubagentChanged={refresh}
          onRefresh={refresh}
          viewMode={viewMode}
          onResetViewMode={resetViewMode}
          isSubagent
          liveExecution={detail.live_execution ?? null}
          queuedSteers={detail.queued_steers}
          title="子代理会话轨迹"
          emptyTitle="还没有执行记录"
          emptyDetail="子代理启动后，任务输入、每步工具调用、纠偏指令与汇报会实时显示在这里。"
        />
      </DetailPane>

      <SubagentComposerBar detail={detail} onSubmitted={refresh} />
    </div>
  );
}

/* ---------- 实时会话主页面 ---------- */

export function SessionsPage({ route }: { route: SessionsRoute }) {
  const runtime = useResource(runtimeResource, 3000);
  const rows = useMemo(() => rowsOf(runtime.data), [runtime.data]);
  const isMobile = useMediaQuery("(max-width: 767px)");
  const isWideDesktop = useMediaQuery("(min-width: 1180px)");

  const scopeSubagents = useMemo(
    () =>
      route.key
        ? (runtime.data?.subagents ?? []).filter((item) => item.scope_key === route.key)
        : [],
    [runtime.data?.subagents, route.key],
  );
  const asideActiveCount = scopeSubagents.filter((item) => isSubagentActive(item.state)).length;

  // 智能默认态：未手动钉住时，有子代理或正在看子代理详情则自动展开；无子代理默认收起释放 344px。
  const autoAsideOpen = Boolean(route.subagent) || scopeSubagents.length > 0;
  const [desktopOverride, setDesktopOverride] = useState<boolean | null>(null);
  const [drawerAsideOpen, setDrawerAsideOpen] = useState(false);
  const [subagentChangeNonce, setSubagentChangeNonce] = useState(0);

  useEffect(() => {
    setDesktopOverride(null);
  }, [route.key]);

  const desktopAsideOpen = desktopOverride ?? autoAsideOpen;
  const asideOpen = isWideDesktop ? desktopAsideOpen : drawerAsideOpen;

  const toggleAside = useCallback(() => {
    if (isWideDesktop) {
      setDesktopOverride((current) => !(current ?? autoAsideOpen));
    } else {
      setDrawerAsideOpen((current) => !current);
    }
  }, [isWideDesktop, autoAsideOpen]);

  const closeAside = useCallback(() => {
    if (isWideDesktop) {
      setDesktopOverride(false);
    } else {
      setDrawerAsideOpen(false);
    }
  }, [isWideDesktop]);

  const closeOverlayOnNavigate = useCallback(() => {
    if (!isWideDesktop) setDrawerAsideOpen(false);
  }, [isWideDesktop]);

  const notifySubagentChanged = useCallback(() => {
    setSubagentChangeNonce((n) => n + 1);
  }, []);

  useEffect(() => {
    if (isWideDesktop) setDrawerAsideOpen(false);
  }, [isWideDesktop]);

  useEffect(() => {
    if (isWideDesktop || !drawerAsideOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        setDrawerAsideOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [isWideDesktop, drawerAsideOpen]);

  useEffect(() => {
    if (!isMobile && !route.key && rows.length > 0) {
      void navigate(sessionRoute(rows[0].key), { replace: true });
    }
  }, [isMobile, route.key, rows]);

  const multiBot = useMemo(() => {
    const bots = new Set(rows.map((row) => parseScopeKey(row.key)?.bot).filter(Boolean));
    return bots.size > 1;
  }, [rows]);

  const asideToggle = route.key ? (
    <SubagentRailToggle
      open={asideOpen}
      docked={isWideDesktop}
      activeCount={asideActiveCount}
      totalCount={scopeSubagents.length}
      onToggle={toggleAside}
    />
  ) : undefined;

  return (
    <MasterDetail
      label="会话列表"
      hasDetail={!!route.key}
      list={<SessionList route={route} rows={rows} capacity={runtime.data?.capacity} />}
      asideLabel="子代理"
      asideOpen={asideOpen}
      onCloseAside={() => setDrawerAsideOpen(false)}
      aside={
        route.key ? (
          <SubagentsAside
            scopeKey={route.key}
            activeSubagentId={route.subagent}
            runtime={runtime.data}
            loading={runtime.loading && !runtime.data}
            docked={isWideDesktop}
            onClose={closeAside}
            onNavigate={closeOverlayOnNavigate}
            onSubagentChanged={notifySubagentChanged}
          />
        ) : undefined
      }
    >
      {route.key && route.subagent ? (
        <SubagentView
          key={route.subagent}
          scopeKey={route.key}
          subagentId={route.subagent}
          runtime={runtime.data}
          asideToggle={asideToggle}
          refreshNonce={subagentChangeNonce}
        />
      ) : route.key ? (
        <SessionView
          key={route.key}
          scopeKey={route.key}
          runtime={runtime.data}
          multiBot={multiBot}
          asideToggle={asideToggle}
          refreshNonce={subagentChangeNonce}
        />
      ) : (
        <DetailPane
          header={
            <DetailHeader
              title="实时会话"
              subtitle="查看各会话当前保留在内存中的对话上下文、工具调用与后台子代理记录"
            />
          }
        >
          {runtime.error && !runtime.data && (
            <p className="danger-text small" role="alert">
              无法读取运行状态：{runtime.error}
            </p>
          )}
          <EmptyState icon={ScrollText} title="选择一个会话">
            查看它保留的上下文：唤醒消息、模型正文、工具调用与结果、后台子代理与压缩摘要。
          </EmptyState>
        </DetailPane>
      )}
    </MasterDetail>
  );
}
