import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import {
  ArrowDown,
  Bot,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  CircleAlert,
  CircleStop,
  GitBranch,
  Play,
  RotateCcw,
  ScrollText,
  Send,
  Shrink,
  SlidersHorizontal,
  Terminal,
} from "lucide-react";
import { Badge, Banner, Button, EmptyState, Meter, Spinner, StatusDot } from "../components/primitives";
import { CopyButton, DetailHeader, MasterDetail, QQAvatar, SearchInput } from "../components/shell";
import { conversationRoute, scopeLabel } from "../lib/conversations";
import {
  formatBytes,
  formatClock,
  formatCooldown,
  formatDuration,
  formatNumber,
  formatRelative,
  parseScopeKey,
} from "../lib/format";
import {
  resultStatus,
  subagentProfileLabel,
  subagentState,
  turnState,
  usageSources,
  workflowState,
} from "../lib/labels";
import { linkHandler, navigate, prefersReducedMotion } from "../lib/navigation";
import { runtimeResource, toolsResource, useGroupNames, useResource } from "../lib/resource";
import {
  compactSession,
  groupEntries,
  isBusy,
  isSubagentActive,
  isSubagentExecuting,
  messageText,
  pretty,
  resetSession,
  sendPreview,
  sendSubagentInstruction,
  sendWorkflowInstruction,
  senderLabel,
  sessionRoute,
  stopSubagent,
  stopTurn,
  stopWorkflow,
  subagentRoute,
  useSessionDetail,
  useSubagentDetail,
  useWorkflowDetail,
} from "../lib/sessions";
import type { TimelineBlock } from "../lib/sessions";
import { object } from "../lib/types";
import type {
  BlackboardSnapshot,
  Json,
  LiveExecution,
  QQMessage,
  RuntimeEnvelope,
  SessionCapacity,
  SessionDetail,
  SessionEntry,
  SubagentDetail,
  SubagentSummary,
  ToolOutcome,
  WorkflowSummary,
} from "../lib/types";
import { useMediaQuery } from "../lib/ui";
import type { Tone } from "../lib/ui";
import type { Route } from "../routes";

type SessionsRoute = Extract<Route, { page: "sessions" }>;
type EntryOf<K extends SessionEntry["kind"]> = Extract<SessionEntry, { kind: K }>;

interface Row {
  key: string;
  state: string;
  idle: boolean;
  turns: number;
  updatedAt: number;
  tokens: number;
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
    idle: Boolean(session.idle),
    turns: session.turns,
    updatedAt: session.updated_at,
    tokens: session.context.input_tokens ?? 0,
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
        idle: Boolean(turn.idle),
        turns: 0,
        updatedAt: turn.started_at,
        tokens: 0,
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
  state === "running" ? "accent" : state === "compacting" || state === "retrying" ? "warning" : "neutral";

function formatElapsed(seconds: number) {
  if (seconds >= 60) return formatDuration(seconds);
  return (seconds < 10 ? Math.max(0, seconds).toFixed(1) : Math.round(seconds)) + " 秒";
}

function useToolTitles() {
  const tools = useResource(toolsResource).data;
  return useMemo(() => new Map((tools?.tools ?? []).map((tool) => [tool.name, tool.title])), [tools]);
}

function CapacityBar({ capacity }: { capacity: SessionCapacity | undefined }) {
  if (!capacity) return null;
  const ratio = Math.max(capacity.sessions / capacity.max_sessions, capacity.bytes / capacity.max_bytes);
  return (
    <div className="session-capacity">
      <span className="small secondary num">
        已保留 {formatNumber(capacity.sessions)} / {formatNumber(capacity.max_sessions)} 个会话 · 内存{" "}
        {formatBytes(capacity.bytes, "binary")} / {formatBytes(capacity.max_bytes, "binary")}
      </span>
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
  // 只有一个机器人时不重复显示机器人账号。
  const bots = new Set(rows.map((row) => parseScopeKey(row.key)?.bot));
  const item = (row: Row) => {
    const scope = parseScopeKey(row.key);
    const title = scopeLabel(row.key, groups);
    const to = sessionRoute(row.key);
    const active = route.key === row.key;
    const sub = row.preparing
      ? "正在建立会话"
      : row.cleared
        ? "已重置 · 等待唤醒"
        : [
            "第 " + row.turns + " 轮",
            row.updatedAt > 0 ? formatRelative(row.updatedAt) : "",
            row.tokens ? formatNumber(row.tokens) + " token" : "",
          ]
            .filter(Boolean)
            .join(" · ");
    return (
      <li key={row.key}>
        <a
          href={to}
          className={"md-item" + (active ? " active" : "")}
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
              {row.updatedAt > 0 && <time className="qq-item-time num">{formatClock(row.updatedAt)}</time>}
            </span>
            <span className="qq-item-bottom">
              <span className="md-item-sub">
                {bots.size > 1 && scope ? "机器人 " + scope.bot + " · " : ""}
                {sub}
              </span>
              <span className="qq-item-badges">
                {row.activeSubagents > 0 && (
                  <span className="qq-pill is-busy num">{row.activeSubagents}子</span>
                )}
                {row.turns > 0 && (
                  <span className={"qq-pill num" + (isBusy(row.state) ? " is-busy" : "")}>{row.turns}轮</span>
                )}
                <StatusDot
                  tone={row.activeSubagents > 0 && !isBusy(row.state) ? "accent" : stateTone(row.state)}
                  label={
                    row.activeSubagents > 0 && !isBusy(row.state)
                      ? `${row.activeSubagents} 个后台子代理运行中`
                      : turnState(row.state, row.idle).text
                  }
                />
              </span>
            </span>
          </span>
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

function JsonBlock({ label, value }: { label: string; value: Json | undefined }) {
  return (
    <details className="entry-details">
      <summary>{label}</summary>
      <pre className="entry-pre">{pretty(value)}</pre>
    </details>
  );
}

function MessageLine({ message, botId, tag }: { message: QQMessage; botId: string; tag?: string }) {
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
}

function Entry({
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
}

function Outcome({ result }: { result: ToolOutcome }) {
  return (
    <div className="entry-outcome">
      {result.message && <p className="small secondary">{result.message}</p>}
      {result.error_type && <p className="tiny muted mono">{result.error_type}</p>}
      {result.data !== undefined && result.data !== null && <JsonBlock label="返回数据" value={result.data} />}
      {result.preview && <JsonBlock label={result.truncated ? "截断预览" : "原始结果"} value={result.preview} />}
    </div>
  );
}

function CallEntry({
  entry,
  botId,
  tools,
  scopeKey,
  subagentsById,
  workflowsById,
  onSubagentChanged,
}: {
  entry: EntryOf<"call">;
  botId: string;
  tools: Map<string, string>;
  scopeKey?: string;
  subagentsById?: Map<string, SubagentSummary>;
  workflowsById?: Map<string, WorkflowSummary>;
  onSubagentChanged?: () => void;
}) {
  const preview = sendPreview(entry.name, entry.arguments);
  const args = object(entry.arguments);
  const resultData = object(entry.result?.data);
  const target =
    typeof args.target_group_id === "string"
      ? "群 " + args.target_group_id
      : typeof args.target_user_id === "string"
        ? "私聊 " + args.target_user_id
        : "";
  const elapsed = entry.result_at !== null && entry.at !== null ? entry.result_at - entry.at : null;
  const status = entry.result ? resultStatus(entry.result.status) : null;
  const explicitSubArg = typeof args.subagent_id === "string" && args.subagent_id.trim() !== "";
  const linkedWorkflowId = entry.name.startsWith("subagent__")
    ? typeof args.workflow_id === "string" && args.workflow_id.trim() !== ""
      ? args.workflow_id
      : !explicitSubArg && typeof resultData.workflow_id === "string"
        ? resultData.workflow_id
        : ""
    : "";
  const linkedWf = linkedWorkflowId ? workflowsById?.get(linkedWorkflowId) : undefined;
  const linkedWfState = linkedWf ? workflowState(linkedWf.state) : null;
  const linkedSubId =
    !linkedWorkflowId && entry.name.startsWith("subagent__")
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
  return (
    <li className="qq-chat-item is-bot">
      <QQAvatar kind="user" id={botId} name="Bot" size="md" />
      <div className="qq-chat-main">
        <div className="qq-chat-meta">
          <span className="entry-label">{preview !== null ? "发送 QQ 消息" : "工具调用"}</span>
          {entry.at !== null && <time className="tiny muted num">{formatClock(entry.at)}</time>}
        </div>
        <div className={"qq-bubble " + (preview !== null ? "bubble-self" : "bubble-tool")}>
          <div className="entry-call-head">
            <span className="session-tool" title={entry.name}>
              {tools.get(entry.name) ?? entry.name}
            </span>
            <span className="tiny muted mono">{entry.name}</span>
            {status ? <Badge tone={status.tone}>{status.text}</Badge> : <Badge tone="accent">执行中</Badge>}
            {elapsed !== null && <span className="tiny muted num">耗时 {formatElapsed(elapsed)}</span>}
          </div>
          {preview !== null && <p className="entry-text entry-quote">{preview || "（空消息）"}</p>}
          {target && <p className="tiny muted">目标：{target}</p>}
          {linkedWorkflowId && (
            <div className="subagent-inline-card workflow-inline-card">
              <div className="subagent-inline-main">
                <span className="subagent-inline-title">
                  <GitBranch size={14} aria-hidden="true" />
                  <span>{linkedWf?.title || linkedWorkflowId}</span>
                  {linkedWfState && <Badge tone={linkedWfState.tone}>{linkedWfState.text}</Badge>}
                </span>
                <span className="tiny muted num">
                  {linkedWf ? (
                    <>
                      {linkedWf.counts.completed}/{linkedWf.counts.total} 节点完成 · 耗时{" "}
                      {formatDuration(linkedWf.elapsed_seconds)}
                    </>
                  ) : (
                    `${linkedWorkflowId}（可能已被回收）`
                  )}
                </span>
                {linkedWf && scopeKey && (
                  <div className="workflow-nodes">
                    {linkedWf.nodes.map((node) => {
                      const nst = subagentState(node.state);
                      const href = subagentRoute(scopeKey, node.subagent_id);
                      return (
                        <a
                          key={node.subagent_id}
                          href={href}
                          onClick={linkHandler(href)}
                          className={"workflow-node-chip tone-" + nst.tone}
                          title={`${node.title} · ${nst.text}`}
                        >
                          <StatusDot tone={nst.tone} />
                          <span className="mono">{node.key}</span>
                          <span className="workflow-node-meta">{node.stage || nst.text}</span>
                        </a>
                      );
                    })}
                  </div>
                )}
              </div>
              {linkedWf && linkedWf.state === "running" && (
                <div className="subagent-inline-actions">
                  <Button
                    size="sm"
                    variant="danger-ghost"
                    icon={CircleStop}
                    onClick={async () => {
                      await stopWorkflow(linkedWf.workflow_id, linkedWf.title);
                      onSubagentChanged?.();
                    }}
                  >
                    停止工作流
                  </Button>
                </div>
              )}
            </div>
          )}
          {linkedSubId && linkedHref && (
            <div className="subagent-inline-card">
              <div className="subagent-inline-main">
                <span className="subagent-inline-title">
                  <Bot size={14} aria-hidden="true" />
                  <span>{linkedSub?.title || linkedSubId}</span>
                  {linkedState && <Badge tone={linkedState.tone}>{linkedState.text}</Badge>}
                  {linkedSub?.profile && linkedSub.profile !== "general" && (
                    <Badge>{subagentProfileLabel(linkedSub.profile)}</Badge>
                  )}
                </span>
                <span className="tiny muted num">
                  {linkedSub ? (
                    <>
                      {linkedSub.step}/{linkedSub.max_steps} 步 · 耗时 {formatDuration(linkedSub.elapsed_seconds)}
                      {linkedSub.progress?.stage ? ` · ${linkedSub.progress.stage}` : ""}
                      {linkedExecuting && linkedSub.current_tool ? ` · 执行 ${linkedSub.current_tool}` : ""}
                    </>
                  ) : (
                    `${linkedSubId}（可能已被回收）`
                  )}
                </span>
              </div>
              <div className="subagent-inline-actions">
                <a className="btn btn-sm btn-default" href={linkedHref} onClick={linkHandler(linkedHref)}>
                  查看会话
                </a>
                {linkedSub && linkedActive && (
                  <Button
                    size="sm"
                    variant="danger-ghost"
                    icon={CircleStop}
                    onClick={async () => {
                      await stopSubagent(linkedSub.subagent_id, linkedSub.title);
                      onSubagentChanged?.();
                    }}
                  >
                    停止
                  </Button>
                )}
              </div>
            </div>
          )}
          <JsonBlock label="参数" value={entry.arguments} />
          {entry.result && <Outcome result={entry.result} />}
        </div>
      </div>
    </li>
  );
}

function BoundaryEntry({ entry }: { entry: EntryOf<"boundary"> }) {
  const receipts = entry.sent_receipts ?? [];
  const status = resultStatus(entry.outcome);
  const ids = receipts
    .map((receipt) => receipt.message_id ?? receipt.res_id ?? receipt.file_id)
    .filter((value) => value !== undefined && value !== null)
    .map(String);
  return (
    <li className="session-entry session-boundary">
      <Badge tone={status.tone}>{status.text}</Badge>
      <span className="small secondary">
        本轮结束 · 发送 {receipts.length} 条
        {entry.send_attempts ? "（尝试 " + entry.send_attempts + " 次）" : ""}
        {ids.length > 0 && " · 消息 " + ids.join("、")}
      </span>
      {entry.at !== null && <time className="tiny muted num entry-time">{formatClock(entry.at)}</time>}
    </li>
  );
}

function EntryView({
  entry,
  botId,
  tools,
  scopeKey,
  subagentsById,
  workflowsById,
  onSubagentChanged,
}: {
  entry: SessionEntry;
  botId: string;
  tools: Map<string, string>;
  scopeKey?: string;
  subagentsById?: Map<string, SubagentSummary>;
  workflowsById?: Map<string, WorkflowSummary>;
  onSubagentChanged?: () => void;
}) {
  switch (entry.kind) {
    case "wake":
      return (
        <li className="session-wake-group">
          <ul className="session-messages">
            {entry.messages.map((message, idx) => (
              <MessageLine
                key={message.message_id}
                message={message}
                botId={botId}
                tag={idx === 0 ? "唤醒" : undefined}
              />
            ))}
          </ul>
          {entry.notice && <p className="small session-warning-text">{entry.notice}</p>}
        </li>
      );
    case "task": {
      const meta = [
        entry.title,
        entry.profile,
        entry.workflow_id && entry.node_key ? `${entry.workflow_id}/${entry.node_key}` : entry.workflow_id,
      ]
        .filter(Boolean)
        .join(" · ");
      return (
        <Entry label="委派任务" note={meta || undefined} tone="accent" at={entry.at}>
          <p className="entry-text">{entry.task}</p>
          {entry.context_hint && (
            <details className="entry-details">
              <summary>补充背景</summary>
              <pre className="entry-pre">{entry.context_hint}</pre>
            </details>
          )}
          {entry.upstream && entry.upstream.length > 0 && (
            <JsonBlock label={`上游依赖成果（${entry.upstream.length} 项）`} value={entry.upstream} />
          )}
        </Entry>
      );
    }
    case "steer":
      return (
        <Entry label={entry.resume ? "续跑指令" : "运行中纠偏"} tone="accent" at={entry.at}>
          <div className="subagent-steer-list">
            {entry.messages.map((item, index) => (
              <div key={index} className="subagent-steer-item">
                <span className="qq-role-tag">{item.source || "主会话"}</span>
                <p className="entry-text">{item.text}</p>
              </div>
            ))}
          </div>
        </Entry>
      );
    case "history":
      return (
        <MessageLine message={entry.message} botId={botId} tag="历史" />
      );
    case "knowledge":
      return (
        <Entry label="知识库" at={entry.at}>
          <details className="entry-details">
            <summary>
              {entry.files.length ? entry.files.map((file) => file.path).join("、") : "当前没有知识库文件"}
            </summary>
            {entry.files.map((file) => (
              <div key={file.path} className="entry-file">
                <p className="tiny muted mono">{file.path}</p>
                <pre className="entry-pre">{file.text}</pre>
              </div>
            ))}
          </details>
        </Entry>
      );
    case "media":
      return (
        <Entry label="媒体" at={entry.at} note="原始数据不在控制台显示">
          <span className="chips">
            {entry.items.map((item, index) => (
              <span key={index} className="chip">
                {(item.type === "image" ? "图片" : "音频") +
                  (item.mime ? " · " + item.mime : "") +
                  " · " +
                  formatBytes(item.bytes)}
              </span>
            ))}
          </span>
        </Entry>
      );
    case "notice":
      return (
        <Entry label="运行说明" tone="warning" at={entry.at}>
          <ul className="small session-warning-text">
            {entry.messages.map((text, index) => (
              <li key={index}>{text}</li>
            ))}
          </ul>
        </Entry>
      );
    case "assistant":
      return (
        <li className="qq-chat-item is-bot">
          <QQAvatar kind="user" id={botId} name="Bot" size="md" />
          <div className="qq-chat-main">
            <div className="qq-chat-meta">
              <span className="entry-label">模型正文</span>
              <span className="tiny muted">未发送到 QQ</span>
              {entry.at !== null && <time className="tiny muted num">{formatClock(entry.at)}</time>}
            </div>
            <div className="qq-bubble bubble-thought">
              <p className="entry-text">{entry.text}</p>
            </div>
          </div>
        </li>
      );
    case "call":
      return (
        <CallEntry
          entry={entry}
          botId={botId}
          tools={tools}
          scopeKey={scopeKey}
          subagentsById={subagentsById}
          workflowsById={workflowsById}
          onSubagentChanged={onSubagentChanged}
        />
      );
    case "result":
      return (
        <Entry label="工具结果" at={entry.at}>
          <Outcome result={entry.result} />
        </Entry>
      );
    case "boundary":
      return <BoundaryEntry entry={entry} />;
    case "other":
      return (
        <Entry label={entry.label || "其他资料"} at={entry.at}>
          <details className="entry-details">
            <summary>展开内容</summary>
            <pre className="entry-pre">{entry.text}</pre>
          </details>
        </Entry>
      );
    default:
      return (
        <Entry label="资料" at={entry.at}>
          <pre className="entry-pre">{entry.text}</pre>
        </Entry>
      );
  }
}

type TurnItem = { type: "history"; messages: QQMessage[] } | { type: "entry"; entry: SessionEntry };

function TurnSection({
  block,
  current,
  botId,
  tools,
  scopeKey,
  subagentsById,
  workflowsById,
  onSubagentChanged,
}: {
  block: Extract<TimelineBlock, { type: "turn" }>;
  current: boolean;
  botId: string;
  tools: Map<string, string>;
  scopeKey?: string;
  subagentsById?: Map<string, SubagentSummary>;
  workflowsById?: Map<string, WorkflowSummary>;
  onSubagentChanged?: () => void;
}) {
  const boundary = block.entries.find((entry): entry is EntryOf<"boundary"> => entry.kind === "boundary");
  const wake = block.entries.find(
    (entry) => entry.kind === "wake" || entry.kind === "task" || entry.kind === "steer",
  );
  const started = wake?.at ?? block.entries[0]?.at ?? null;
  const status = boundary ? resultStatus(boundary.outcome) : null;
  const items: TurnItem[] = [];
  for (const entry of block.entries) {
    const last = items.at(-1);
    if (entry.kind !== "history") items.push({ type: "entry", entry });
    else if (last?.type === "history") last.messages.push(entry.message);
    else items.push({ type: "history", messages: [entry.message] });
  }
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
        {!wake && <span className="tiny muted">部分内容已压缩</span>}
      </header>
      <ol className="session-entries">
        {items.map((item, index) =>
          item.type === "history" ? (
            <li key={index} className="session-entry session-history-fold">
              <details className="entry-details">
                <summary>补入历史消息 {item.messages.length} 条</summary>
                <ul className="session-messages">
                  {item.messages.map((message) => (
                    <MessageLine key={message.message_id} message={message} botId={botId} />
                  ))}
                </ul>
              </details>
            </li>
          ) : (
            <EntryView
              key={index}
              entry={item.entry}
              botId={botId}
              tools={tools}
              scopeKey={scopeKey}
              subagentsById={subagentsById}
              workflowsById={workflowsById}
              onSubagentChanged={onSubagentChanged}
            />
          ),
        )}
      </ol>
    </section>
  );
}

function StandaloneEntry({
  entry,
  botId,
  tools,
  scopeKey,
  subagentsById,
  workflowsById,
  onSubagentChanged,
}: {
  entry: SessionEntry;
  botId: string;
  tools: Map<string, string>;
  scopeKey?: string;
  subagentsById?: Map<string, SubagentSummary>;
  workflowsById?: Map<string, WorkflowSummary>;
  onSubagentChanged?: () => void;
}) {
  if (entry.kind === "system")
    return (
      <details className="session-standalone">
        <summary>
          <span className="entry-label">系统提示</span>
          <span className="tiny muted">运行规则与人格，每轮按当前配置更新</span>
        </summary>
        <pre className="entry-pre">{entry.text}</pre>
      </details>
    );
  if (entry.kind === "summary")
    return (
      <section className="session-standalone session-digest">
        <div className="entry-head">
          <span className="entry-label">{entry.origin === "idle" ? "闲时压缩摘要" : "轮内压缩摘要"}</span>
          <span className="tiny muted">
            {entry.origin === "idle"
              ? (entry.turn !== null ? "第 " + entry.turn + " 轮后闲置时生成，" : "闲置时生成，") + "替代了此前的全部对话原文"
              : (entry.turn !== null ? "第 " + entry.turn + " 轮时生成，" : "") + "替代了更早的原文"}
            {entry.model ? " · " + entry.model : ""}
          </span>
          {entry.at !== null && <time className="tiny muted num entry-time">{formatClock(entry.at)}</time>}
        </div>
        <p className="entry-text">{entry.text}</p>
      </section>
    );
  if (entry.kind === "transfer")
    return (
      <details className="session-standalone">
        <summary>
          <span className="entry-label">切换模型前的资料</span>
          <span className="tiny muted">切换服务商或模型时转入的可见历史</span>
        </summary>
        <pre className="entry-pre">{entry.text}</pre>
      </details>
    );
  return (
    <ol className="session-entries">
      <EntryView
        entry={entry}
        botId={botId}
        tools={tools}
        scopeKey={scopeKey}
        subagentsById={subagentsById}
        workflowsById={workflowsById}
        onSubagentChanged={onSubagentChanged}
      />
    </ol>
  );
}

function blockKey(block: TimelineBlock, index: number) {
  const first = block.type === "turn" ? block.entries[0] : block.entry;
  return (block.type === "turn" ? "turn:" + block.turn : first.kind) + ":" + (first.at ?? index);
}

function Timeline({
  entries,
  sessionKey,
  marker,
  active,
  cleared = false,
  botId,
  scopeKey,
  subagentsById,
  workflowsById,
  onSubagentChanged,
  onRefresh,
  title = "保留的上下文",
  emptyTitle,
  emptyDetail,
}: {
  entries: SessionEntry[];
  sessionKey: string;
  marker: string;
  active: boolean;
  cleared?: boolean;
  botId: string;
  scopeKey?: string;
  subagentsById?: Map<string, SubagentSummary>;
  workflowsById?: Map<string, WorkflowSummary>;
  onSubagentChanged?: () => void;
  onRefresh?: () => void;
  title?: string;
  emptyTitle?: string;
  emptyDetail?: string;
}) {
  const tools = useToolTitles();
  const hasEntries = entries.length > 0;
  const blocks = useMemo(() => groupEntries(entries), [entries]);
  const sectionRef = useRef<HTMLElement>(null);
  const end = useRef<HTMLDivElement>(null);
  const autoFollow = useRef(true);
  const initializedFor = useRef("");
  const seen = useRef("");
  const lastScrollTop = useRef<number | null>(null);
  const programmaticUntil = useRef(0);
  const lastPullRefresh = useRef(0);
  const [fresh, setFresh] = useState(false);
  const [showJump, setShowJump] = useState(false);

  const getScroller = useCallback(() => {
    const pane = end.current?.closest(".md-detail") as HTMLElement | null;
    if (pane && pane.scrollHeight > pane.clientHeight + 4) return pane;
    return null;
  }, []);

  const readScroll = useCallback(() => {
    const pane = getScroller();
    if (pane) {
      return {
        top: pane.scrollTop,
        client: pane.clientHeight,
        height: pane.scrollHeight,
        distance: pane.scrollHeight - (pane.scrollTop + pane.clientHeight),
      };
    }
    const doc = document.documentElement;
    const top = window.scrollY;
    const client = window.innerHeight;
    const height = doc.scrollHeight;
    return { top, client, height, distance: height - (top + client) };
  }, [getScroller]);

  const scrollToBottom = useCallback(
    (smooth = false) => {
      const behavior: ScrollBehavior = smooth && !prefersReducedMotion() ? "smooth" : "instant";
      programmaticUntil.current = performance.now() + (behavior === "smooth" ? 480 : 140);
      const pane = getScroller();
      if (pane) {
        pane.scrollTo({ top: pane.scrollHeight, behavior });
      } else {
        window.scrollTo({ top: document.documentElement.scrollHeight, behavior });
      }
    },
    [getScroller],
  );

  // 打开或切换会话后，直接定位到最底部显示最新内容，并启用底部自动跟随。
  useLayoutEffect(() => {
    if (!hasEntries || initializedFor.current === sessionKey) return;
    initializedFor.current = sessionKey;
    seen.current = marker;
    autoFollow.current = true;
    setFresh(false);
    setShowJump(false);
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
  }, [hasEntries, sessionKey, marker, scrollToBottom, readScroll]);

  // 监听用户滚动：向上翻看历史时立刻暂停跟随，绝不强行跳回下面；滚回底部自动恢复跟随并触发刷新。
  useEffect(() => {
    if (!hasEntries) return;
    const pane = end.current?.closest(".md-detail") as HTMLElement | null;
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
        if (metrics.distance <= 16) {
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
      if (currentY > touchStartY + 8) {
        pauseFollow();
      } else if (currentY < touchStartY - 12 && readScroll().distance <= 16) {
        triggerPullRefresh();
      }
    };
    const onScroll = () => {
      const metrics = readScroll();
      const prevTop = lastScrollTop.current;
      lastScrollTop.current = metrics.top;
      if (performance.now() < programmaticUntil.current) return;
      const movedUp = prevTop !== null && metrics.top < prevTop - 2;
      const movedDown = prevTop !== null && metrics.top > prevTop + 2;
      if (movedUp && metrics.distance > 36) {
        autoFollow.current = false;
        setShowJump(metrics.distance > 120);
        return;
      }
      if (metrics.distance <= 64) {
        autoFollow.current = true;
        setFresh(false);
        setShowJump(false);
        if (movedDown && metrics.distance <= 12) triggerPullRefresh();
      } else {
        autoFollow.current = false;
        setShowJump(metrics.distance > 120);
      }
    };
    const gestureTarget: EventTarget = pane ?? window;
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", onScroll);
    pane?.addEventListener("scroll", onScroll, { passive: true });
    gestureTarget.addEventListener("wheel", onWheel as EventListener, { passive: true });
    gestureTarget.addEventListener("touchstart", onTouchStart as EventListener, { passive: true });
    gestureTarget.addEventListener("touchmove", onTouchMove as EventListener, { passive: true });
    return () => {
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", onScroll);
      pane?.removeEventListener("scroll", onScroll);
      gestureTarget.removeEventListener("wheel", onWheel as EventListener);
      gestureTarget.removeEventListener("touchstart", onTouchStart as EventListener);
      gestureTarget.removeEventListener("touchmove", onTouchMove as EventListener);
    };
  }, [hasEntries, onRefresh, readScroll]);

  const jump = useCallback(() => {
    autoFollow.current = true;
    setFresh(false);
    setShowJump(false);
    scrollToBottom(true);
    onRefresh?.();
  }, [onRefresh, scrollToBottom]);

  // 有新条目到达时：处于底部跟随则自动贴底，正在向上浏览则仅提示不拉回。
  useEffect(() => {
    const previous = seen.current;
    seen.current = marker;
    if (!previous || previous === marker) return;
    if (autoFollow.current) {
      scrollToBottom(false);
      requestAnimationFrame(() => {
        if (autoFollow.current) scrollToBottom(false);
      });
    } else {
      setFresh(true);
    }
  }, [marker, scrollToBottom]);

  // 内容高度动态增长（实时日志、媒体加载等）时仅在跟随模式下贴底，绝不干扰向上浏览。
  useEffect(() => {
    const node = sectionRef.current;
    if (!node || !hasEntries || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      if (autoFollow.current) scrollToBottom(false);
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, [hasEntries, scrollToBottom]);

  if (!hasEntries)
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
  const lastTurn = blocks.findLast((block) => block.type === "turn");
  return (
    <section ref={sectionRef} className="session-timeline" aria-label={title}>
      <div className="session-timeline-head">
        <h3 className="grow">{title}</h3>
        <Button size="sm" variant="ghost" icon={ArrowDown} onClick={jump}>
          跳到最新
        </Button>
      </div>
      {blocks.map((block, index) =>
        block.type === "turn" ? (
          <TurnSection
            key={blockKey(block, index)}
            block={block}
            botId={botId}
            tools={tools}
            scopeKey={scopeKey}
            subagentsById={subagentsById}
            workflowsById={workflowsById}
            onSubagentChanged={onSubagentChanged}
            current={
              active &&
              block === lastTurn &&
              !block.entries.some((entry) => entry.kind === "boundary")
            }
          />
        ) : (
          <StandaloneEntry
            key={blockKey(block, index)}
            entry={block.entry}
            botId={botId}
            tools={tools}
            scopeKey={scopeKey}
            subagentsById={subagentsById}
            workflowsById={workflowsById}
            onSubagentChanged={onSubagentChanged}
          />
        ),
      )}
      <div ref={end} className="session-end" />
      {(fresh || showJump) && (
        <button
          type="button"
          className={"session-fresh" + (fresh ? "" : " is-subtle")}
          onClick={jump}
        >
          <ArrowDown size={14} aria-hidden="true" />
          {fresh ? "有新内容" : "回到底部"}
        </button>
      )}
    </section>
  );
}

function BlackboardBlock({
  board,
  title = "共享黑板与工件",
  defaultOpen = false,
}: {
  board: BlackboardSnapshot | null | undefined;
  title?: string;
  defaultOpen?: boolean;
}) {
  if (!board || (board.entries.length === 0 && board.artifacts.length === 0)) return null;
  return (
    <div className="session-block">
      <h3>
        {title}
        <span className="count">{board.entries.length + board.artifacts.length}</span>
        {board.total_bytes > 0 && (
          <span className="tiny muted num">{formatBytes(board.total_bytes, "binary")}</span>
        )}
      </h3>
      {board.artifacts.length > 0 && (
        <ul className="artifact-list">
          {board.artifacts.map((art, index) => (
            <li key={`${art.path || art.generated_id}:${index}`} className="artifact-item">
              <Badge>{art.kind}</Badge>
              <span className="mono small">{art.path || art.generated_id}</span>
              {art.description && <span className="tiny muted">{art.description}</span>}
              {art.producer_title && <span className="tiny muted">· {art.producer_title}</span>}
            </li>
          ))}
        </ul>
      )}
      {board.entries.length > 0 && (
        <details className="entry-details" open={defaultOpen}>
          <summary>共享黑板条目（{board.entries.length} 项）</summary>
          <ul className="checkpoint-list">
            {board.entries.map((entry) => (
              <li key={entry.key} className="checkpoint-item">
                <div className="checkpoint-head">
                  <span className="mono small">{entry.key}</span>
                  <span className="tiny muted num">v{entry.version} · {formatBytes(entry.size_bytes)}</span>
                  {entry.author_title && <span className="tiny muted">· {entry.author_title}</span>}
                  {entry.tags.length > 0 &&
                    entry.tags.map((tag) => (
                      <Badge key={tag}>{tag}</Badge>
                    ))}
                </div>
                {entry.summary && <p className="tiny secondary">{entry.summary}</p>}
                {entry.value !== undefined && (
                  <pre className="entry-pre board-entry-value">{pretty(entry.value)}</pre>
                )}
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

const failurePolicyLabels: Record<string, string> = {
  fail_fast_dependents: "失败跳过下游",
  abort_all: "失败中止全部",
  continue_partial: "容错继续汇总",
};

const wakePolicyLabels: Record<string, string> = {
  on_complete: "收敛后单次唤醒",
  on_failure_or_complete: "失败或收敛时唤醒",
  each_node: "逐节点唤醒",
  silent: "静默不唤醒",
};

function WorkflowCard({
  scopeKey,
  wf,
  onChanged,
}: {
  scopeKey: string;
  wf: WorkflowSummary;
  onChanged: () => void;
}) {
  const st = workflowState(wf.state);
  const running = wf.state === "running";
  const [expanded, setExpanded] = useState(false);
  const [showBroadcast, setShowBroadcast] = useState(false);
  const [steerText, setSteerText] = useState("");
  const [sending, setSending] = useState(false);

  const signal = `${wf.state}:${wf.updated_at}:${wf.counts.completed}:${wf.blackboard_entries}:${wf.artifact_count}`;
  const {
    detail,
    missing: detailMissing,
    loading: detailLoading,
    error: detailError,
    refresh: refreshDetail,
  } = useWorkflowDetail(expanded ? wf.workflow_id : null, signal);
  const detailSubagentsById = useMemo(
    () => new Map((detail?.subagents ?? []).map((item) => [item.subagent_id, item])),
    [detail?.subagents],
  );

  const submitBroadcast = async () => {
    const trimmed = steerText.trim();
    if (!trimmed || sending) return;
    setSending(true);
    try {
      const result = await sendWorkflowInstruction(wf.workflow_id, trimmed);
      if (result) {
        setSteerText("");
        setShowBroadcast(false);
        onChanged();
        if (expanded) refreshDetail();
      }
    } finally {
      setSending(false);
    }
  };

  return (
    <li className="workflow-card">
      <div className="workflow-card-head">
        <QQAvatar kind="icon" icon={GitBranch} name={wf.title} size="md" tone={st.tone} />
        <div className="workflow-card-main">
          <div className="subagent-list-title">
            <span>{wf.title}</span>
            <Badge tone={st.tone}>{st.text}</Badge>
            <span className="tiny muted num">
              {wf.counts.completed}/{wf.counts.total} 节点
            </span>
          </div>
          <div className="subagent-list-meta tiny muted num">
            <span className="mono">{wf.workflow_id}</span>
            {" · 耗时 "}
            {formatDuration(wf.elapsed_seconds)}
            {wf.artifact_count > 0 ? ` · ${wf.artifact_count} 工件` : ""}
            {wf.blackboard_entries > 0 ? ` · 黑板 ${wf.blackboard_entries} 项` : ""}
          </div>
        </div>
        <div className="workflow-card-actions">
          <Button
            size="sm"
            variant="ghost"
            icon={expanded ? ChevronUp : ChevronDown}
            onClick={() => setExpanded((open) => !open)}
          >
            {expanded ? "收起详情" : "展开详情"}
          </Button>
          {running && (
            <Button
              size="sm"
              icon={Send}
              onClick={() => setShowBroadcast((open) => !open)}
            >
              广播纠偏
            </Button>
          )}
          {running && (
            <Button
              size="sm"
              variant="danger-ghost"
              icon={CircleStop}
              onClick={async () => {
                await stopWorkflow(wf.workflow_id, wf.title);
                onChanged();
                if (expanded) refreshDetail();
              }}
            >
              停止工作流
            </Button>
          )}
        </div>
      </div>
      <div className="workflow-nodes">
        {wf.nodes.map((node) => {
          const nst = subagentState(node.state);
          const href = subagentRoute(scopeKey, node.subagent_id);
          const retryCount = node.retry_count ?? 0;
          const consec = node.consecutive_retries ?? 0;
          return (
            <a
              key={node.subagent_id}
              href={href}
              onClick={linkHandler(href)}
              className={"workflow-node-chip tone-" + nst.tone}
              title={
                `${node.title}（${subagentProfileLabel(node.profile)}）· ${nst.text}` +
                (node.depends_on.length > 0 ? ` · 依赖 ${node.depends_on.join(", ")}` : "") +
                (node.stage ? ` · ${node.stage}` : "") +
                (retryCount > 0 ? ` · 重试 ${retryCount} 次` : "") +
                (node.last_request_error ? ` · ${node.last_request_error}` : "") +
                (node.error ? ` · ${node.error}` : "")
              }
            >
              <StatusDot tone={nst.tone} />
              <span className="mono">{node.key}</span>
              <span className="workflow-node-meta">
                {node.stage
                  ? node.stage + (node.percent !== undefined ? ` ${node.percent}%` : "")
                  : nst.text}
              </span>
              {(consec > 0 || retryCount > 0) && (
                <Badge tone="warning">{consec > 0 ? `重试 ${consec}` : `重试 ${retryCount}`}</Badge>
              )}
            </a>
          );
        })}
      </div>
      {running && showBroadcast && (
        <div className="workflow-broadcast">
          <div className="workflow-broadcast-head">
            <span className="small">向工作流全部活跃/等待节点广播纠偏指令</span>
            <span className="tiny muted">Ctrl+Enter 发送，正在运行的节点会在当前工具调用后优先响应</span>
          </div>
          <textarea
            className="subagent-control-input"
            rows={2}
            value={steerText}
            disabled={sending}
            placeholder="例如：优先保留原始时间戳，跳过无关附录分析，尽快汇总写入共享黑板…"
            onChange={(event) => setSteerText(event.target.value)}
            onKeyDown={(event) => {
              if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
                event.preventDefault();
                void submitBroadcast();
              }
            }}
          />
          <div className="subagent-control-foot">
            <span className="grow" />
            <Button size="sm" variant="ghost" disabled={sending} onClick={() => setShowBroadcast(false)}>
              取消
            </Button>
            <Button
              size="sm"
              variant="primary"
              icon={Send}
              loading={sending}
              disabled={!steerText.trim()}
              onClick={() => void submitBroadcast()}
            >
              发送广播纠偏
            </Button>
          </div>
        </div>
      )}
      {expanded && (
        <div className="workflow-detail-panel">
          {detailLoading && !detail ? (
            <div className="workflow-detail-loading">
              <Spinner label="正在加载工作流详情…" />
            </div>
          ) : detailMissing && !detail ? (
            <p className="muted small">该工作流记录已不存在或已被内存回收。</p>
          ) : detailError && !detail ? (
            <p className="danger-text small" role="alert">
              读取工作流详情失败：{detailError}
            </p>
          ) : detail ? (
            <>
              {detail.description && <p className="small secondary">{detail.description}</p>}
              <div className="chips">
                <span className="chip">
                  失败策略：{failurePolicyLabels[detail.failure_policy] ?? detail.failure_policy}
                </span>
                <span className="chip">
                  唤醒策略：{wakePolicyLabels[detail.wake_policy] ?? detail.wake_policy}
                </span>
                <span className="chip num">节点并行上限：{detail.max_parallel}</span>
              </div>
              <div className="workflow-dag-section">
                <h4 className="tiny muted">节点依赖关系与进度</h4>
                <ul className="workflow-dag-list">
                  {detail.nodes.map((node) => {
                    const nst = subagentState(node.state);
                    const href = subagentRoute(scopeKey, node.subagent_id);
                    const retryCount = node.retry_count ?? 0;
                    const consec = node.consecutive_retries ?? 0;
                    const live = detailSubagentsById.get(node.subagent_id)?.live_execution ?? null;
                    const showLastRequestError =
                      Boolean(node.last_request_error) &&
                      (!node.error || !node.error.includes(node.last_request_error ?? ""));
                    return (
                      <li key={node.subagent_id} className="workflow-dag-row">
                        <div className="workflow-dag-main">
                          <StatusDot tone={nst.tone} />
                          <a href={href} onClick={linkHandler(href)} className="mono small workflow-dag-link">
                            {node.key}
                          </a>
                          <span className="small">{node.title}</span>
                          <Badge tone={nst.tone}>{nst.text}</Badge>
                          {node.profile !== "general" && (
                            <Badge>{subagentProfileLabel(node.profile)}</Badge>
                          )}
                          {(consec > 0 || retryCount > 0) && (
                            <Badge tone="warning">
                              {consec > 0 ? `连续重试 ${consec}` : `模型重试 ${retryCount} 次`}
                            </Badge>
                          )}
                        </div>
                        <div className="workflow-dag-meta tiny muted num">
                          {node.depends_on.length > 0 ? (
                            <span className="workflow-dag-deps">
                              依赖 ←{" "}
                              {node.depends_on.map((dep) => (
                                <code key={dep} className="workflow-dep-tag">
                                  {dep}
                                </code>
                              ))}
                            </span>
                          ) : (
                            <span>入口节点</span>
                          )}
                          <span>
                            {node.step}/{node.max_steps} 步 · {formatDuration(node.elapsed_seconds)}
                          </span>
                          {node.current_tool && <span className="mono">执行 {node.current_tool}</span>}
                          {node.stage && <span>阶段：{node.stage}</span>}
                        </div>
                        {live && (
                          <div className="live-exec-box">
                            <code className="live-exec-cmd">
                              {live.state === "queued" ? "[排队] " : ""}
                              {live.command_preview}
                            </code>
                            {live.state !== "queued" && live.output_tail && (
                              <pre className="entry-pre live-exec-tail">{live.output_tail}</pre>
                            )}
                          </div>
                        )}
                        {node.error && <p className="tiny session-warning-text">{node.error}</p>}
                        {showLastRequestError && (
                          <p className="tiny session-warning-text">
                            最近模型请求异常：{node.last_request_error}
                          </p>
                        )}
                      </li>
                    );
                  })}
                </ul>
              </div>
              <BlackboardBlock
                board={detail.blackboard}
                title="工作流共享黑板与工件"
                defaultOpen
              />
            </>
          ) : null}
        </div>
      )}
    </li>
  );
}

function SessionWorkflows({
  scopeKey,
  workflows,
  onChanged,
}: {
  scopeKey: string;
  workflows: WorkflowSummary[];
  onChanged: () => void;
}) {
  if (!workflows.length) return null;
  const activeCount = workflows.filter((wf) => wf.state === "running").length;
  return (
    <div className="session-block">
      <h3>
        多子代理工作流
        <span className="count">{workflows.length}</span>
        {activeCount > 0 && <Badge tone="accent">{activeCount} 个运行中</Badge>}
      </h3>
      <ul className="workflow-list">
        {workflows.map((wf) => (
          <WorkflowCard key={wf.workflow_id} scopeKey={scopeKey} wf={wf} onChanged={onChanged} />
        ))}
      </ul>
    </div>
  );
}

function SessionSubagents({
  scopeKey,
  subagents,
  onChanged,
}: {
  scopeKey: string;
  subagents: SubagentSummary[];
  onChanged: () => void;
}) {
  if (!subagents.length) return null;
  const activeCount = subagents.filter((item) => isSubagentActive(item.state)).length;
  return (
    <div className="session-block">
      <h3>
        后台子代理
        <span className="count">{subagents.length}</span>
        {activeCount > 0 && <Badge tone="accent">{activeCount} 个活跃</Badge>}
      </h3>
      <ul className="subagent-list">
        {subagents.map((item) => {
          const st = subagentState(item.state);
          const active = isSubagentActive(item.state);
          const executing = isSubagentExecuting(item.state);
          const href = subagentRoute(scopeKey, item.subagent_id);
          const retryCount = item.retry_count ?? 0;
          const consec = item.consecutive_retries ?? 0;
          const liveCmd = executing ? item.live_execution?.command_preview : "";
          return (
            <li key={item.subagent_id} className="subagent-list-row">
              <QQAvatar kind="icon" icon={Bot} name={item.title} size="md" tone={st.tone} />
              <div className="subagent-list-main">
                <div className="subagent-list-title">
                  <a href={href} onClick={linkHandler(href)}>
                    {item.title}
                  </a>
                  <Badge tone={st.tone}>{st.text}</Badge>
                  {item.profile && item.profile !== "general" && (
                    <Badge>{subagentProfileLabel(item.profile)}</Badge>
                  )}
                  {(consec > 0 || retryCount > 0) && (
                    <Badge tone="warning">
                      {consec > 0 ? `连续重试 ${consec}` : `模型重试 ${retryCount} 次`}
                    </Badge>
                  )}
                  <span className="tiny muted num">
                    {item.step}/{item.max_steps} 步
                  </span>
                </div>
                <div className="subagent-list-meta tiny muted num">
                  <span className="mono">{item.subagent_id}</span>
                  {item.node_key ? ` · 节点 ${item.node_key}` : ""}
                  {" · 耗时 "}
                  {formatDuration(item.elapsed_seconds)}
                  {item.progress?.stage
                    ? ` · ${item.progress.stage}${item.progress.percent !== undefined ? ` (${item.progress.percent}%)` : ""}`
                    : ""}
                  {executing && item.current_tool ? ` · 执行 ${item.current_tool}` : ""}
                  {liveCmd ? ` (${liveCmd.slice(0, 60)}${liveCmd.length > 60 ? "…" : ""})` : ""}
                  {item.last_request_error ? ` · 最近请求异常：${item.last_request_error}` : ""}
                  {!active && item.finished_at ? ` · 结束于 ${formatRelative(item.finished_at)}` : ""}
                  {item.context?.input_tokens ? ` · ${formatNumber(item.context.input_tokens)} token` : ""}
                </div>
              </div>
              {active ? (
                <Button
                  size="sm"
                  variant="danger-ghost"
                  icon={CircleStop}
                  onClick={async () => {
                    await stopSubagent(item.subagent_id, item.title);
                    onChanged();
                  }}
                >
                  停止
                </Button>
              ) : (
                <ChevronRight size={16} className="turn-arrow" aria-hidden="true" />
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function SessionSummary({
  detail,
  botId,
  scopeKey,
  onSubagentChanged,
}: {
  detail: SessionDetail;
  botId: string;
  scopeKey: string;
  onSubagentChanged: () => void;
}) {
  const tools = useToolTitles();
  const context = detail.context;
  const max = context.max_tokens ?? 0;
  const used = context.input_tokens ?? 0;
  const available = detail.available_tools;
  const subagents = detail.subagents ?? [];
  const workflows = detail.workflows ?? [];
  const hasCumulativeHit =
    typeof context.prompt_tokens_total === "number" && context.prompt_tokens_total > 0;
  const hitRatio = hasCumulativeHit
    ? Math.min(
        100,
        Math.max(
          0,
          Math.round(
            (typeof context.cache_hit_rate === "number"
              ? context.cache_hit_rate
              : (context.cached_tokens_total ?? 0) / context.prompt_tokens_total!) * 100,
          ),
        ),
      )
    : context.input_tokens && context.input_tokens > 0 && typeof context.cached_tokens === "number"
      ? Math.min(100, Math.max(0, Math.round((context.cached_tokens / context.input_tokens) * 100)))
      : null;
  const warn =
    typeof context.trigger_tokens === "number" && context.trigger_tokens > 0
      ? used >= context.trigger_tokens
      : max > 0 && used / max >= 0.8;
  return (
    <section className="card session-overview">
      {max > 0 && (
        <div className="session-meter">
          <Meter
            label="上下文用量"
            value={used}
            max={max}
            marker={context.trigger_tokens}
            tone={warn ? "warning" : "accent"}
          />
          <span className="tiny muted num">
            上下文 {formatNumber(used)} / {formatNumber(max)} token
            {context.conversation_tokens !== undefined && context.tools_tokens !== undefined
              ? `（对话 ${formatNumber(context.conversation_tokens)} + 工具 ${formatNumber(context.tools_tokens)}）`
              : ""}
            {context.cached_tokens ? ` · 本次命中缓存 ${formatNumber(context.cached_tokens)}` : ""}
            {context.reasoning_tokens ? ` · 推理 ${formatNumber(context.reasoning_tokens)}` : ""}
            {context.epoch && context.epoch > 1 ? ` · Epoch ${context.epoch}` : ""}
            {context.usage_source ? " · " + (usageSources[context.usage_source] ?? context.usage_source) : ""}
          </span>
        </div>
      )}
      <dl className="session-stats">
        <div>
          <dt>已接入</dt>
          <dd className="num">{detail.turns} 轮</dd>
        </div>
        <div>
          <dt>本轮模型请求</dt>
          <dd className="num">
            {context.model_request_count ?? 0} 次
            {(context.compaction_request_count ?? 0) + (context.retry_count ?? 0) > 0 && (
              <span className="stat-note">
                压缩 {context.compaction_request_count ?? 0} · 重试 {context.retry_count ?? 0}
              </span>
            )}
          </dd>
        </div>
        <div>
          <dt>上下文瘦身 / 压缩</dt>
          <dd className="num">
            {context.compactions ?? 0} 次摘要
            {((context.prunes ?? 0) > 0 || (context.spill_count ?? 0) > 0) && (
              <span className="stat-note">
                冷瘦身 {context.prunes ?? 0} · 溢写 {context.spill_count ?? 0}
              </span>
            )}
          </dd>
        </div>
        {hitRatio !== null && (
          <div>
            <dt>{hasCumulativeHit ? "累计缓存命中率" : "本次缓存命中率"}</dt>
            <dd className="num">{hitRatio}%</dd>
          </div>
        )}
        <div>
          <dt>内存占用</dt>
          <dd className="num">{formatBytes(detail.retained_bytes, "binary")}</dd>
        </div>
        <div>
          <dt>最近结束</dt>
          <dd>
            {detail.updated_at > 0
              ? formatRelative(detail.updated_at) + " · " + resultStatus(detail.last_outcome).text
              : "—"}
          </dd>
        </div>
        {detail.idle_compaction && (
          <div>
            <dt>闲时压缩</dt>
            <dd className="num">
              {!detail.idle_compaction.enabled
                ? "未启用"
                : detail.idle_compaction.status === "compacting"
                  ? "压缩中"
                  : detail.idle_compaction.status === "waiting"
                    ? `距触发 ${formatDuration(detail.idle_compaction.due_in_seconds)}`
                    : detail.idle_compaction.status === "backoff"
                      ? `重试等待 ${formatCooldown(detail.idle_compaction.retry_in_seconds)}`
                      : detail.idle_compaction.status === "model_unavailable"
                        ? "模型冷却/熔断中"
                        : detail.idle_compaction.status === "already_compacted"
                          ? "本轮已压缩"
                          : detail.idle_compaction.status === "below_threshold"
                            ? `未达门槛（可压 ${formatNumber(detail.idle_compaction.compactable_tokens)} / ${formatNumber(detail.idle_compaction.min_tokens)}）`
                            : detail.idle_compaction.status === "ready"
                              ? "等待调度"
                              : "空闲后检查"}
              {detail.idle_compaction.enabled && (
                <span className="stat-note">闲置 {detail.idle_compaction.after_minutes} 分钟触发</span>
              )}
            </dd>
          </div>
        )}
      </dl>
      {workflows.length > 0 && (
        <SessionWorkflows scopeKey={scopeKey} workflows={workflows} onChanged={onSubagentChanged} />
      )}
      {subagents.length > 0 && (
        <SessionSubagents scopeKey={scopeKey} subagents={subagents} onChanged={onSubagentChanged} />
      )}
      <BlackboardBlock board={detail.blackboard} title="会话共享黑板与工件" />
      {detail.pending_messages.length > 0 && (
        <div className="session-block">
          <h3>排队中的唤醒消息 · {detail.pending_messages.length}</h3>
          <ul className="session-messages">
            {detail.pending_messages.map((message) => (
              <MessageLine key={message.message_id} message={message} botId={botId} />
            ))}
          </ul>
        </div>
      )}
      {available.length > 0 && <AvailableTools names={available} titles={tools} />}
    </section>
  );
}

/** 可用工具常有上百个，默认只露出前几行，避免摘要卡片被一整面标签撑满。 */
const TOOL_PREVIEW = 18;
function AvailableTools({ names, titles }: { names: string[]; titles: Map<string, string> }) {
  const [expanded, setExpanded] = useState(false);
  const shown = expanded ? names : names.slice(0, TOOL_PREVIEW);
  const rest = names.length - shown.length;
  return (
    <div className="session-block">
      <h3>
        当前可用工具 <span className="count">{names.length}</span>
      </h3>
      <span className="chips">
        {shown.map((name) => (
          <span key={name} className="chip" title={name}>
            {titles.get(name) ?? name}
          </span>
        ))}
        {rest > 0 && (
          <button type="button" className="chip chip-more" onClick={() => setExpanded(true)}>
            <ChevronDown size={13} aria-hidden="true" />
            其余 {rest} 个
          </button>
        )}
        {expanded && names.length > TOOL_PREVIEW && (
          <button type="button" className="chip chip-more" onClick={() => setExpanded(false)}>
            <ChevronUp size={13} aria-hidden="true" />
            收起
          </button>
        )}
      </span>
    </div>
  );
}

function SessionView({ scopeKey, runtime }: { scopeKey: string; runtime: RuntimeEnvelope | null }) {
  const groups = useGroupNames();
  const [compactingNow, setCompactingNow] = useState(false);
  const summary = runtime?.sessions.find((item) => item.scope_key === scopeKey);
  const preparing = runtime?.turns.some((turn) => turn.scope_key === scopeKey) ?? false;
  const runtimeSubs = useMemo(
    () => (runtime?.subagents ?? []).filter((item) => item.scope_key === scopeKey),
    [runtime?.subagents, scopeKey],
  );
  const runtimeWorkflows = useMemo(
    () => (runtime?.workflows ?? []).filter((item) => item.scope_key === scopeKey),
    [runtime?.workflows, scopeKey],
  );
  const subSignal = runtimeSubs
    .map(
      (item) =>
        `${item.subagent_id}:${item.state}:${item.step}:${item.updated_at}:${item.retry_count ?? 0}:${item.live_execution?.output_bytes ?? 0}`,
    )
    .join(",");
  const wfSignal = runtimeWorkflows
    .map((item) => `${item.workflow_id}:${item.state}:${item.counts.completed}:${item.updated_at}`)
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
      wfSignal,
    ].join("|"),
  );
  const subagentsById = useMemo(() => {
    const map = new Map<string, SubagentSummary>();
    for (const item of runtimeSubs) map.set(item.subagent_id, item);
    for (const item of detail?.subagents ?? []) map.set(item.subagent_id, item);
    return map;
  }, [runtimeSubs, detail?.subagents]);
  const workflowsById = useMemo(() => {
    const map = new Map<string, WorkflowSummary>();
    for (const item of runtimeWorkflows) map.set(item.workflow_id, item);
    for (const item of detail?.workflows ?? []) map.set(item.workflow_id, item);
    return map;
  }, [runtimeWorkflows, detail?.workflows]);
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
  if (!detail)
    return (
      <div className="detail">
        <div className="detail-sticky">
          <DetailHeader back={back} avatar={avatar} title={title} />
        </div>
        <div className="detail-body">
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
              它可能还没有被唤醒、已被容量回收，或者 Harness 重启过。
            </EmptyState>
          ) : error ? (
            <EmptyState icon={CircleAlert} title="无法读取会话" action={<Button onClick={refresh}>重试</Button>}>
              {error}
            </EmptyState>
          ) : (
            <div className="page-center">
              <Spinner label="正在读取会话…" />
            </div>
          )}
        </div>
      </div>
    );
  const busy = isBusy(detail.state);
  const activeSubs = detail.active_subagents ?? 0;
  const needStop = busy || activeSubs > 0;
  const canCompactNow =
    !detail.cleared && !needStop && (detail.idle_compaction?.compactable_tokens ?? 0) > 0;
  return (
    <div className="detail">
      <div className="detail-sticky">
        <DetailHeader
          back={back}
          avatar={avatar}
          title={title}
          badges={
            <>
              <Badge tone={stateTone(detail.state)}>{turnState(detail.state, detail.idle).text}</Badge>
              {activeSubs > 0 && <Badge tone="accent">{activeSubs} 个子代理运行中</Badge>}
              {detail.cleared && <Badge>已重置</Badge>}
            </>
          }
          subtitle={
            scope && (
              <span className="row wrap">
                <span className="mono">{(scope.kind === "group" ? "群 " : "私聊 ") + scope.peer}</span>
                <CopyButton text={scope.peer} label={scope.kind === "group" ? "复制群号" : "复制 QQ 号"} />
                <span className="muted">机器人 {scope.bot}</span>
                {detail.model && <span className="muted">模型 {detail.model}</span>}
              </span>
            )
          }
          actions={
            <>
              {busy && (
                <Button
                  icon={CircleStop}
                  onClick={async () => {
                    await stopTurn(scopeKey);
                    refresh();
                  }}
                >
                  停止本轮
                </Button>
              )}
              {!detail.cleared && !needStop && (
                <Button
                  icon={Shrink}
                  loading={compactingNow}
                  disabled={!canCompactNow}
                  onClick={async () => {
                    setCompactingNow(true);
                    try {
                      await compactSession(scopeKey);
                      refresh();
                    } finally {
                      setCompactingNow(false);
                    }
                  }}
                >
                  立即压缩
                </Button>
              )}
              <Button
                variant="danger-ghost"
                icon={RotateCcw}
                disabled={detail.cleared && !needStop}
                onClick={async () => {
                  await resetSession(scopeKey, busy, activeSubs);
                  refresh();
                }}
              >
                {needStop ? "停止并重置" : "重置上下文"}
              </Button>
              <Button icon={SlidersHorizontal} onClick={() => void navigate(settings)}>
                会话设置
              </Button>
            </>
          }
        />
      </div>
      <div className="detail-body">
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
        <SessionSummary
          detail={detail}
          botId={botId}
          scopeKey={scopeKey}
          onSubagentChanged={refresh}
        />
        <Timeline
          entries={detail.entries ?? []}
          sessionKey={scopeKey + ":" + detail.session_id}
          marker={detail.session_id + ":" + detail.version}
          active={busy}
          cleared={detail.cleared}
          botId={botId}
          scopeKey={scopeKey}
          subagentsById={subagentsById}
          workflowsById={workflowsById}
          onSubagentChanged={refresh}
          onRefresh={refresh}
        />
      </div>
    </div>
  );
}

function LiveExecutionBlock({ live }: { live: LiveExecution }) {
  const queued = live.state === "queued";
  return (
    <div className="session-block">
      <h3>
        <Terminal size={14} aria-hidden="true" />
        <span>实时工作区命令</span>
        <Badge tone={queued ? "warning" : "accent"}>{queued ? "等待执行槽位" : "运行中"}</Badge>
        <span className="tiny muted num">
          已耗时 {formatDuration(live.elapsed_seconds)}
          {!queued && ` · 已输出 ${formatBytes(live.output_bytes)}`}
          {live.cwd ? ` · 目录 ${live.cwd}` : ""}
        </span>
      </h3>
      <div className="live-exec-box">
        <code className="live-exec-cmd">{live.command_preview}</code>
        {!queued && (
          <pre className="entry-pre live-exec-tail">{live.output_tail || "（尚无输出）"}</pre>
        )}
      </div>
    </div>
  );
}

function SubagentSummaryCard({ detail }: { detail: SubagentDetail }) {
  const context = detail.context;
  const max = context.max_tokens ?? 0;
  const used = context.input_tokens ?? 0;
  const executing = isSubagentExecuting(detail.state);
  const checkpoints = detail.checkpoints ?? [];
  const artifacts = detail.artifacts ?? [];
  const retryTotal = detail.retry_count ?? context.retry_count ?? 0;
  const consecRetries = detail.consecutive_retries ?? 0;
  const hasCumulativeHit =
    typeof context.prompt_tokens_total === "number" && context.prompt_tokens_total > 0;
  const hitRatio = hasCumulativeHit
    ? Math.min(
        100,
        Math.max(
          0,
          Math.round(
            (typeof context.cache_hit_rate === "number"
              ? context.cache_hit_rate
              : (context.cached_tokens_total ?? 0) / context.prompt_tokens_total!) * 100,
          ),
        ),
      )
    : context.input_tokens && context.input_tokens > 0 && typeof context.cached_tokens === "number"
      ? Math.min(100, Math.max(0, Math.round((context.cached_tokens / context.input_tokens) * 100)))
      : null;
  const warn =
    typeof context.trigger_tokens === "number" && context.trigger_tokens > 0
      ? used >= context.trigger_tokens
      : max > 0 && used / max >= 0.8;
  return (
    <section className="card session-overview">
      {max > 0 && (
        <div className="session-meter">
          <Meter
            label="子代理上下文用量"
            value={used}
            max={max}
            marker={context.trigger_tokens}
            tone={warn ? "warning" : "accent"}
          />
          <span className="tiny muted num">
            上下文 {formatNumber(used)} / {formatNumber(max)} token
            {context.conversation_tokens !== undefined && context.tools_tokens !== undefined
              ? `（对话 ${formatNumber(context.conversation_tokens)} + 工具 ${formatNumber(context.tools_tokens)}）`
              : ""}
            {context.cached_tokens ? ` · 本次命中缓存 ${formatNumber(context.cached_tokens)}` : ""}
            {context.reasoning_tokens ? ` · 推理 ${formatNumber(context.reasoning_tokens)}` : ""}
            {context.epoch && context.epoch > 1 ? ` · Epoch ${context.epoch}` : ""}
            {context.usage_source ? " · " + (usageSources[context.usage_source] ?? context.usage_source) : ""}
          </span>
        </div>
      )}
      <dl className="session-stats">
        <div>
          <dt>步数进度</dt>
          <dd className="num">
            {detail.step} / {detail.max_steps} 步
            {detail.total_steps > detail.step && (
              <span className="stat-note">累计 {detail.total_steps} 步</span>
            )}
          </dd>
        </div>
        <div>
          <dt>运行时长</dt>
          <dd className="num">
            {formatDuration(detail.elapsed_seconds)}
            {executing && detail.idle_seconds >= 5 && (
              <span className="stat-note">静默 {formatDuration(detail.idle_seconds)}</span>
            )}
          </dd>
        </div>
        <div>
          <dt>{executing ? "当前执行" : "最近工具"}</dt>
          <dd className="mono">{executing ? detail.current_tool || "模型推理中" : detail.last_tool || "—"}</dd>
        </div>
        <div>
          <dt>模型请求</dt>
          <dd className="num">
            {context.model_request_count ?? 0} 次
            {(context.compaction_request_count ?? 0) + retryTotal > 0 && (
              <span className="stat-note">
                压缩 {context.compaction_request_count ?? 0} · 重试 {retryTotal}
                {consecRetries > 0 ? `（连续 ${consecRetries}）` : ""}
              </span>
            )}
          </dd>
        </div>
        <div>
          <dt>上下文瘦身 / 压缩</dt>
          <dd className="num">
            {context.compactions ?? 0} 次摘要
            {((context.prunes ?? 0) > 0 || (context.spill_count ?? 0) > 0) && (
              <span className="stat-note">
                冷瘦身 {context.prunes ?? 0} · 溢写 {context.spill_count ?? 0}
              </span>
            )}
          </dd>
        </div>
        {hitRatio !== null && (
          <div>
            <dt>{hasCumulativeHit ? "累计缓存命中率" : "本次缓存命中率"}</dt>
            <dd className="num">{hitRatio}%</dd>
          </div>
        )}
        <div>
          <dt>内存占用</dt>
          <dd className="num">{formatBytes(detail.retained_bytes, "binary")}</dd>
        </div>
      </dl>
      {detail.live_execution && <LiveExecutionBlock live={detail.live_execution} />}
      {checkpoints.length > 0 && (
        <div className="session-block">
          <h3>
            阶段进度检查点 <span className="count">{checkpoints.length}</span>
          </h3>
          <ul className="checkpoint-list">
            {checkpoints.map((cp, index) => (
              <li key={index} className="checkpoint-item">
                <div className="checkpoint-head">
                  <Badge tone={index === checkpoints.length - 1 ? "accent" : "neutral"}>
                    {cp.stage}
                    {cp.percent !== undefined ? ` · ${cp.percent}%` : ""}
                  </Badge>
                  <time className="tiny muted num">{formatClock(cp.at)}</time>
                </div>
                <p className="small secondary">{cp.summary}</p>
                {cp.next_step && <p className="tiny muted">下一步：{cp.next_step}</p>}
              </li>
            ))}
          </ul>
        </div>
      )}
      {artifacts.length > 0 && (
        <div className="session-block">
          <h3>
            已登记工件 <span className="count">{artifacts.length}</span>
          </h3>
          <ul className="artifact-list">
            {artifacts.map((art, index) => (
              <li key={`${art.path || art.generated_id}:${index}`} className="artifact-item">
                <Badge>{art.kind}</Badge>
                <span className="mono small">{art.path || art.generated_id}</span>
                {art.description && <span className="tiny muted">{art.description}</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
      {detail.generated_ids.length > 0 && (
        <div className="session-block">
          <h3>
            已回传生成媒体 <span className="count">{detail.generated_ids.length}</span>
          </h3>
          <span className="chips">
            {detail.generated_ids.map((gid) => (
              <span key={gid} className="chip mono">
                {gid}
              </span>
            ))}
          </span>
        </div>
      )}
      <BlackboardBlock board={detail.blackboard} title="共享黑板" />
      {detail.queued_steers.length > 0 && (
        <div className="session-block">
          <h3>待注入的纠偏指令 · {detail.queued_steers.length}</h3>
          <div className="subagent-steer-list">
            {detail.queued_steers.map((item, idx) => (
              <div key={idx} className="subagent-steer-item">
                <span className="qq-role-tag">{item.source}</span>
                <p className="entry-text">{item.text}</p>
              </div>
            ))}
          </div>
        </div>
      )}
    </section>
  );
}

function SubagentControlCard({
  detail,
  onSubmitted,
}: {
  detail: SubagentDetail;
  onSubmitted: () => void;
}) {
  const active = isSubagentActive(detail.state);
  const [message, setMessage] = useState("");
  const [extraSteps, setExtraSteps] = useState(20);
  const [submitting, setSubmitting] = useState(false);

  if (!active && !detail.can_resume) return null;

  const submit = async () => {
    const trimmed = message.trim();
    if (!trimmed || submitting) return;
    setSubmitting(true);
    try {
      const result = await sendSubagentInstruction(detail.subagent_id, trimmed, {
        isResume: !active,
        extraSteps: !active ? extraSteps : undefined,
      });
      if (result) {
        setMessage("");
        onSubmitted();
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <section className="card subagent-control">
      <div className="subagent-control-head">
        <h3>{active ? "发送纠偏 / 补充指令" : "在原上下文中续跑子代理"}</h3>
        <span className="tiny muted">
          {active
            ? "将在子代理下一步推理边界注入，用于纠正方向或补充约束（Ctrl+Enter 发送）"
            : "保留子代理已有历史与缓存，按新指令继续调查并自动唤醒主会话（Ctrl+Enter 发送）"}
        </span>
      </div>
      <textarea
        className="subagent-control-input"
        rows={3}
        value={message}
        disabled={submitting}
        placeholder={
          active
            ? "例如：不要再分析无关分支了，直接检查 manga_translator 核心链路并汇报…"
            : "例如：补充核对一下无框文字擦除的掩码阈值逻辑，再给出结论…"
        }
        onChange={(event) => setMessage(event.target.value)}
        onKeyDown={(event) => {
          if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
            event.preventDefault();
            void submit();
          }
        }}
      />
      <div className="subagent-control-foot">
        {!active && (
          <label className="subagent-steps-field tiny muted">
            <span>续跑步数上限</span>
            <input
              type="number"
              min={5}
              max={60}
              value={extraSteps}
              disabled={submitting}
              onChange={(event) => {
                const parsed = Number.parseInt(event.target.value, 10);
                if (!Number.isNaN(parsed)) setExtraSteps(Math.min(60, Math.max(5, parsed)));
              }}
            />
          </label>
        )}
        <span className="grow" />
        <Button
          variant="primary"
          size="sm"
          icon={active ? Send : Play}
          loading={submitting}
          disabled={!message.trim()}
          onClick={() => void submit()}
        >
          {active ? "发送纠偏" : "续跑子代理"}
        </Button>
      </div>
    </section>
  );
}

function SubagentView({
  scopeKey,
  subagentId,
  runtime,
}: {
  scopeKey: string;
  subagentId: string;
  runtime: RuntimeEnvelope | null;
}) {
  const groups = useGroupNames();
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
    ].join("|"),
  );
  const scope = parseScopeKey(detail?.scope_key ?? scopeKey);
  const effectiveScopeKey = detail?.scope_key ?? scopeKey;
  const parentTitle = scopeLabel(effectiveScopeKey, groups);
  const back = { to: sessionRoute(effectiveScopeKey), label: parentTitle };
  const botId = scope?.bot ?? "";
  const st = subagentState(detail?.state ?? summary?.state);
  const active = isSubagentActive(detail?.state ?? summary?.state);
  const avatar = <QQAvatar kind="icon" icon={Bot} name={detail?.title ?? subagentId} size="md" tone={st.tone} />;

  if (!detail)
    return (
      <div className="detail">
        <div className="detail-sticky">
          <DetailHeader back={back} avatar={avatar} title={summary?.title ?? subagentId} />
        </div>
        <div className="detail-body">
          {missing ? (
            <EmptyState
              icon={CircleAlert}
              title="这个子代理记录不存在或已被回收"
              action={<Button onClick={() => void navigate(sessionRoute(effectiveScopeKey))}>返回主会话</Button>}
            >
              子代理仅保留在有界运行内存中；主会话重置、容量淘汰或 Harness 重启后会清空。
            </EmptyState>
          ) : error ? (
            <EmptyState icon={CircleAlert} title="无法读取子代理详情" action={<Button onClick={refresh}>重试</Button>}>
              {error}
            </EmptyState>
          ) : (
            <div className="page-center">
              <Spinner label="正在读取子代理会话…" />
            </div>
          )}
        </div>
      </div>
    );

  const retryCount = detail.retry_count ?? 0;
  const consecRetries = detail.consecutive_retries ?? 0;
  const showRequestErrorBanner =
    Boolean(detail.last_request_error) &&
    (!detail.error || !detail.error.includes(detail.last_request_error ?? ""));

  return (
    <div className="detail">
      <div className="detail-sticky">
        <DetailHeader
          back={back}
          avatar={avatar}
          title={detail.title}
          badges={
            <>
              <Badge tone={st.tone}>{st.text}</Badge>
              {detail.profile && detail.profile !== "general" && (
                <Badge>{subagentProfileLabel(detail.profile)}</Badge>
              )}
              {(consecRetries > 0 || retryCount > 0) && (
                <Badge tone="warning">
                  {consecRetries > 0 ? `连续重试 ${consecRetries}` : `模型重试 ${retryCount} 次`}
                </Badge>
              )}
              <Badge>{`${detail.step}/${detail.max_steps} 步`}</Badge>
            </>
          }
          subtitle={
            <span className="row wrap">
              <span className="mono">{detail.subagent_id}</span>
              <CopyButton text={detail.subagent_id} label="复制子代理 ID" />
              {detail.workflow_id && (
                <span className="muted mono">
                  工作流 {detail.workflow_id}
                  {detail.node_key ? ` / ${detail.node_key}` : ""}
                </span>
              )}
              <span className="muted">所属 {parentTitle}</span>
              {detail.model && <span className="muted">模型 {detail.model}</span>}
            </span>
          }
          actions={
            <>
              {active && (
                <Button
                  variant="danger-ghost"
                  icon={CircleStop}
                  onClick={async () => {
                    await stopSubagent(detail.subagent_id, detail.title);
                    refresh();
                  }}
                >
                  停止子代理
                </Button>
              )}
              <Button onClick={() => void navigate(sessionRoute(effectiveScopeKey))}>返回主会话</Button>
            </>
          }
        />
      </div>
      <div className="detail-body">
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
        <SubagentSummaryCard detail={detail} />
        <SubagentControlCard detail={detail} onSubmitted={refresh} />
        <Timeline
          entries={detail.entries ?? []}
          sessionKey={"subagent:" + detail.subagent_id}
          marker={detail.subagent_id + ":" + detail.version}
          active={active}
          botId={botId}
          onRefresh={refresh}
          title="子代理会话轨迹"
          emptyTitle="还没有执行记录"
          emptyDetail="子代理启动后，任务输入、每步工具调用、纠偏指令与汇报会实时显示在这里。"
        />
      </div>
    </div>
  );
}

export function SessionsPage({ route }: { route: SessionsRoute }) {
  const runtime = useResource(runtimeResource, 3000);
  const rows = useMemo(() => rowsOf(runtime.data), [runtime.data]);
  const isMobile = useMediaQuery("(max-width: 767px)");
  useEffect(() => {
    // 桌面分栏打开会话页时，自动选中并展示最新会话。
    if (!isMobile && !route.key && rows.length > 0) {
      void navigate(sessionRoute(rows[0].key), { replace: true });
    }
  }, [isMobile, route.key, rows]);
  return (
    <MasterDetail
      label="会话列表"
      hasDetail={!!route.key}
      list={<SessionList route={route} rows={rows} capacity={runtime.data?.capacity} />}
    >
      {route.key && route.subagent ? (
        <SubagentView
          key={route.subagent}
          scopeKey={route.key}
          subagentId={route.subagent}
          runtime={runtime.data}
        />
      ) : route.key ? (
        <SessionView key={route.key} scopeKey={route.key} runtime={runtime.data} />
      ) : (
        <div className="detail">
          <div className="detail-sticky">
            <DetailHeader
              title="会话上下文"
              subtitle="查看各会话当前保留在内存中的对话上下文、工具调用与后台子代理记录"
            />
          </div>
          <div className="detail-body">
            {runtime.error && !runtime.data && (
              <p className="danger-text small" role="alert">
                无法读取运行状态：{runtime.error}
              </p>
            )}
            <EmptyState icon={ScrollText} title="选择一个会话">
              查看它保留的上下文：唤醒消息、模型正文、工具调用与结果、后台子代理与压缩摘要。
            </EmptyState>
          </div>
        </div>
      )}
    </MasterDetail>
  );
}
