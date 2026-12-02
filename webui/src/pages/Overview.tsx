import { useMemo, useState } from "react";
import type { ReactNode } from "react";
import {
  Activity as ActivityIcon,
  Bell,
  Bot,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  CircleAlert,
  CircleStop,
  Clock,
  FolderOpen,
  Gauge,
  GitBranch,
  MessageSquare,
  MessagesSquare,
  Plug,
  Radio,
  Recycle,
  RotateCcw,
  Settings2,
  Shrink,
  Sparkles,
  Trash2,
  Wrench,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { Badge, Button, EmptyState, Meter, Segmented, StatusDot } from "../components/primitives";
import { DetailHeader, MasterDetail, QQAvatar, SearchInput } from "../components/shell";
import { errorMessage, post } from "../lib/api";
import { useConfig } from "../lib/config";
import { scopeLabel } from "../lib/conversations";
import { conversationRefs, hasSessionModel } from "../lib/models";
import {
  dayKey,
  formatBytes,
  formatClock,
  formatCooldown,
  formatDateTimeShort,
  formatDay,
  formatDuration,
  formatNumber,
  formatRelative,
  parseScopeKey,
} from "../lib/format";
import {
  activityKind,
  circuitReason,
  mcpState,
  resultStatus,
  subagentProfileLabel,
  subagentState,
  turnState,
  usageSources,
  workflowState,
} from "../lib/labels";
import { linkHandler } from "../lib/navigation";
import {
  runtimeResource,
  toolsResource,
  useGroupNames,
  useResource,
  workspaceResource,
} from "../lib/resource";
import {
  isSubagentActive,
  isSubagentExecuting,
  resetProviderHealth,
  sessionRoute,
  stopSubagent,
  stopTurn,
  stopWorkflow,
  subagentRoute,
} from "../lib/sessions";
import { getAt, object } from "../lib/types";
import type {
  Activity,
  ProvidersHealth,
  RetainedSession,
  SubagentSummary,
  TimerItem,
  Turn,
  TurnContext,
  WorkflowSummary,
} from "../lib/types";
import { toast } from "../lib/ui";
import type { Tone } from "../lib/ui";

function Tile({
  icon: Icon,
  label,
  value,
  detail,
  tone,
  to,
}: {
  icon: LucideIcon;
  label: string;
  value: ReactNode;
  detail: ReactNode;
  tone: Tone;
  to: string;
}) {
  return (
    <a className={"md-item tile tile-" + tone} href={to} onClick={linkHandler(to)}>
      <QQAvatar kind="icon" icon={Icon} name={label} size="lg" tone={tone} />
      <span className="md-item-text">
        <span className="qq-item-top tile-head">
          <span className="md-item-title">{label}</span>
          <span className="qq-item-badges">
            <span className="tile-value">{value}</span>
            <StatusDot tone={tone} />
          </span>
        </span>
        <span className="qq-item-bottom">
          <span className="md-item-sub tile-detail">{detail}</span>
        </span>
      </span>
    </a>
  );
}

/** NapCat 反向 WebSocket 地址。生产环境由后端提供页面，与当前地址同源；Vite 开发时改用后端端口。 */
export function napcatAddress(port?: unknown) {
  const host =
    import.meta.env.DEV && typeof port === "number"
      ? window.location.hostname + ":" + port
      : window.location.host;
  return (window.location.protocol === "https:" ? "wss://" : "ws://") + host + "/napcat/ws";
}

function StatusTiles() {
  const { draft } = useConfig();
  const runtime = useResource(runtimeResource, 3000).data;
  const workspaceEnabled = object(draft.workspace).enabled === true;
  const workspace = useResource(workspaceResource, workspaceEnabled ? 15_000 : 0).data;
  const napcat = object(draft.napcat);
  const bots = runtime?.napcat.connected ?? [];
  const names = useGroupNames();
  const providers = Object.keys(object(draft.providers));
  // 只看已启用的会话：启用了却没选好模型的会话不会回复。
  const enabledRefs = conversationRefs(draft, names).filter(
    (ref) => object(getAt(draft, ref.base)).enabled === true,
  );
  const missing = enabledRefs.filter((ref) => !hasSessionModel(draft, object(getAt(draft, ref.base))));
  const models = [
    ...new Set(enabledRefs.map((ref) => String(getAt(draft, [...ref.base, "model", "name"]) ?? ""))),
  ];
  const groups = Object.values(object(draft.groups)).map(object);
  const enabledGroups = groups.filter((group) => group.enabled === true).length;
  const privateEnabled = object(draft.private).enabled === true;
  const servers = Object.entries(object(draft.mcp));
  const enabledServers = servers.filter(([, value]) => object(value).enabled === true);
  const connected = enabledServers.filter(([name]) => runtime?.mcp[name]?.state === "connected").length;

  const qq: [string, ReactNode, Tone] = bots.length
    ? ["已连接", "机器人 " + bots.join("、"), "success"]
    : !napcat.token
      ? ["未设置连接密钥", "NapCat 无法接入，请先在设置中填写密钥", "danger"]
      : ["等待连接", <span className="mono">{napcatAddress(object(draft.server).port)}</span>, "warning"];
  const model: [string, ReactNode, Tone, string] = !providers.length
    ? ["未添加服务商", "添加服务商后，在会话中选择模型", "danger", "/providers"]
    : !enabledRefs.length
      ? ["—", "还没有启用的会话", "neutral", "/conversations"]
      : missing.length
        ? [
            missing.length + " 个会话未选模型",
            missing.map((ref) => ref.label).join("、") + " 不会回复",
            "danger",
            missing[0].route,
          ]
        : [
            models.length === 1 ? models[0] : models.length + " 个模型",
            "已启用的会话都已选好模型",
            "success",
            "/conversations",
          ];
  const sessions: [string, ReactNode, Tone] = [
    enabledGroups + " / " + groups.length + " 个群",
    "私聊" + (privateEnabled ? "已启用" : "未启用"),
    enabledGroups || privateEnabled ? "success" : "warning",
  ];
  const box: [string, ReactNode, Tone] = !workspaceEnabled
    ? ["未启用", "持久化文件读写与命令执行未开启", "neutral"]
    : !workspace
      ? ["读取中", "正在检查工作区状态", "neutral"]
      : !workspace.available
        ? ["不可用", workspace.reason || "工作区目录不可用", "danger"]
        : workspace.over_limit
          ? [
              "空间已满",
              "已用 " + formatBytes(workspace.used_bytes) + " / " + formatBytes(workspace.max_bytes),
              "warning",
            ]
          : [
              workspace.busy ? "执行中" : "可用",
              "已用 " + formatBytes(workspace.used_bytes) + " / " + formatBytes(workspace.max_bytes),
              workspace.busy ? "accent" : "success",
            ];
  const mcp: [string, ReactNode, Tone] = !servers.length
    ? ["未配置", "可在工具页添加 MCP 服务", "neutral"]
    : !enabledServers.length
      ? ["未启用", servers.length + " 个服务均未启用", "neutral"]
      : [
          connected + " / " + enabledServers.length + " 已连接",
          enabledServers
            .map(([name]) => name + " " + mcpState(runtime?.mcp[name]?.state).text)
            .join("，"),
          connected === enabledServers.length ? "success" : "warning",
        ];
  return (
    <div className="tiles">
      <Tile icon={Radio} label="QQ 连接" value={qq[0]} detail={qq[1]} tone={qq[2]} to="/settings/napcat" />
      <Tile
        icon={Sparkles}
        label="会话模型"
        value={model[0]}
        detail={model[1]}
        tone={model[2]}
        to={model[3]}
      />
      <Tile
        icon={MessagesSquare}
        label="已启用会话"
        value={sessions[0]}
        detail={sessions[1]}
        tone={sessions[2]}
        to="/conversations"
      />
      <Tile icon={FolderOpen} label="共享工作区" value={box[0]} detail={box[1]} tone={box[2]} to="/workspace" />
      <Tile icon={Plug} label="MCP 服务" value={mcp[0]} detail={mcp[1]} tone={mcp[2]} to="/tools/mcp" />
    </div>
  );
}

/** 上下文用量：进度条 + 数字 + 缓存命中率，正在运行和已保留的会话共用同一种呈现。 */
function ContextMeter({ context, showSource = false }: { context: TurnContext; showSource?: boolean }) {
  const max = context.max_tokens ?? 0;
  const used = context.input_tokens ?? 0;
  if (max <= 0) return null;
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
      : used / max >= 0.8;
  return (
    <div className="turn-context">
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
        {hitRatio !== null ? ` · 缓存 ${hitRatio}%` : ""}
        {context.epoch && context.epoch > 1 ? ` · Epoch ${context.epoch}` : ""}
        {showSource && context.usage_source
          ? " · " + (usageSources[context.usage_source] ?? context.usage_source)
          : ""}
      </span>
    </div>
  );
}

function TurnRow({ turn }: { turn: Turn }) {
  const groups = useGroupNames();
  const state = turnState(turn.state, turn.idle);
  const context = turn.context;
  const route = sessionRoute(turn.scope_key);
  const scope = parseScopeKey(turn.scope_key);
  const title = scopeLabel(turn.scope_key, groups);
  return (
    <li className="turn is-link">
      <QQAvatar
        kind={scope?.kind === "private" ? "user" : "group"}
        id={scope?.peer ?? ""}
        name={title}
        size="md"
      />
      <div className="turn-main">
        <div className="turn-title">
          <a href={route} onClick={linkHandler(route)}>
            {title}
          </a>
          <Badge tone={state.tone}>{state.text}</Badge>
        </div>
        <div className="turn-meta muted">
          开始于 {formatRelative(turn.started_at)}
          {turn.rounds !== undefined && " · 模型请求 " + turn.rounds + " 次"}
          {context?.compactions ? " · 已压缩 " + context.compactions + " 次" : ""}
        </div>
      </div>
      {context ? <ContextMeter context={context} showSource /> : <span />}
      <Button size="sm" icon={CircleStop} onClick={() => void stopTurn(turn.scope_key)}>
        停止
      </Button>
    </li>
  );
}

function ActiveWorkflows({ workflows }: { workflows: WorkflowSummary[] }) {
  const groups = useGroupNames();
  if (!workflows.length) return null;
  const activeCount = workflows.filter((wf) => wf.state === "running").length;
  const shown = workflows.slice(0, 6);
  return (
    <section className="card">
      <header className="card-header">
        <div className="grow">
          <h2>多子代理工作流</h2>
          <p className="card-subtitle">
            DAG 依赖编排与并行扇出/汇合执行；点击任意节点可查看对应子代理轨迹。
          </p>
        </div>
        {activeCount > 0 ? (
          <Badge tone="accent">{activeCount} 个运行中</Badge>
        ) : (
          <span className="muted small">共 {workflows.length} 条记录</span>
        )}
      </header>
      <ul className="workflow-list">
        {shown.map((wf) => {
          const st = workflowState(wf.state);
          const scopeTitle = scopeLabel(wf.scope_key, groups);
          const sessionHref = sessionRoute(wf.scope_key);
          const done = wf.counts.completed;
          const total = wf.counts.total;
          return (
            <li className="workflow-card" key={wf.workflow_id}>
              <div className="workflow-card-head">
                <QQAvatar kind="icon" icon={GitBranch} name={wf.title} size="md" tone={st.tone} />
                <div className="workflow-card-main">
                  <div className="turn-title">
                    <a href={sessionHref} onClick={linkHandler(sessionHref)}>
                      {wf.title}
                    </a>
                    <Badge tone={st.tone}>{st.text}</Badge>
                    <span className="tiny muted num">
                      {done}/{total} 节点完成
                    </span>
                  </div>
                  <div className="turn-meta muted">
                    {scopeTitle}
                    {" · "}
                    <span className="mono">{wf.workflow_id}</span>
                    {" · 耗时 "}
                    {formatDuration(wf.elapsed_seconds)}
                    {wf.artifact_count > 0 ? ` · ${wf.artifact_count} 个工件` : ""}
                    {wf.blackboard_entries > 0 ? ` · 黑板 ${wf.blackboard_entries} 项` : ""}
                  </div>
                </div>
                {wf.state === "running" && (
                  <Button
                    size="sm"
                    variant="danger-ghost"
                    icon={CircleStop}
                    onClick={() => void stopWorkflow(wf.workflow_id, wf.title)}
                  >
                    停止工作流
                  </Button>
                )}
              </div>
              <div className="workflow-nodes">
                {wf.nodes.map((node) => {
                  const nst = subagentState(node.state);
                  const href = subagentRoute(wf.scope_key, node.subagent_id);
                  return (
                    <a
                      key={node.subagent_id}
                      href={href}
                      onClick={linkHandler(href)}
                      className={"workflow-node-chip tone-" + nst.tone}
                      title={
                        `${node.title}（${subagentProfileLabel(node.profile)}）· ${nst.text}` +
                        (node.stage ? ` · 阶段：${node.stage}` : "") +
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
                    </a>
                  );
                })}
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function ActiveSubagents({ subagents }: { subagents: SubagentSummary[] }) {
  const groups = useGroupNames();
  if (!subagents.length) return null;
  const activeCount = subagents.filter((item) => isSubagentActive(item.state)).length;
  const shown = subagents.slice(0, 8);
  return (
    <section className="card">
      <header className="card-header">
        <div className="grow">
          <h2>后台子代理</h2>
          <p className="card-subtitle">
            在独立上下文中异步运行，不阻塞主对话；点击可查看实时轨迹、纠偏或续跑。
          </p>
        </div>
        {activeCount > 0 ? (
          <Badge tone="accent">{activeCount} 个活跃</Badge>
        ) : (
          <span className="muted small">共 {subagents.length} 条记录</span>
        )}
      </header>
      <ul className="turns">
        {shown.map((item) => {
          const st = subagentState(item.state);
          const active = isSubagentActive(item.state);
          const executing = isSubagentExecuting(item.state);
          const route = subagentRoute(item.scope_key, item.subagent_id);
          const scopeTitle = scopeLabel(item.scope_key, groups);
          return (
            <li className="turn is-link" key={item.subagent_id}>
              <QQAvatar kind="icon" icon={Bot} name={item.title} size="md" tone={st.tone} />
              <div className="turn-main">
                <div className="turn-title">
                  <a href={route} onClick={linkHandler(route)}>
                    {item.title}
                  </a>
                  <Badge tone={st.tone}>{st.text}</Badge>
                  {item.profile && item.profile !== "general" && (
                    <Badge>{subagentProfileLabel(item.profile)}</Badge>
                  )}
                  <span className="tiny muted num">
                    {item.step}/{item.max_steps} 步
                  </span>
                </div>
                <div className="turn-meta muted">
                  {scopeTitle}
                  {item.node_key ? ` · 节点 ${item.node_key}` : ""}
                  {" · 耗时 "}
                  {formatDuration(item.elapsed_seconds)}
                  {item.progress?.stage
                    ? ` · ${item.progress.stage}${item.progress.percent !== undefined ? ` (${item.progress.percent}%)` : ""}`
                    : ""}
                  {executing && item.current_tool ? ` · 正在执行 ${item.current_tool}` : ""}
                  {!active && item.finished_at ? ` · 结束于 ${formatRelative(item.finished_at)}` : ""}
                  {executing && item.idle_seconds >= 30 ? ` · 静默 ${formatDuration(item.idle_seconds)}` : ""}
                </div>
              </div>
              {item.context?.max_tokens ? <ContextMeter context={item.context} /> : <span />}
              {active ? (
                <Button
                  size="sm"
                  icon={CircleStop}
                  onClick={() => void stopSubagent(item.subagent_id, item.title)}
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
    </section>
  );
}

function ActiveTimers({ timers }: { timers: TimerItem[] }) {
  const groups = useGroupNames();
  if (!timers.length) return null;
  const cancel = async (timerId: string) => {
    try {
      await post("/api/timers/cancel", { timer_id: timerId });
      toast("已取消定时提醒", "success");
      void runtimeResource.refresh();
    } catch (error) {
      toast(errorMessage(error), "danger");
    }
  };
  return (
    <section className="card">
      <header className="card-header">
        <div className="grow">
          <h2>活动定时提醒</h2>
          <p className="card-subtitle">到期后自动唤醒对应会话（仅保存在内存中，进程重启后清空）。</p>
        </div>
        <Badge tone="accent">{timers.length} 个等待中</Badge>
      </header>
      <ul className="turns">
        {timers.map((item) => {
          const scopeKey = item.scope_key ?? "";
          const scope = parseScopeKey(scopeKey);
          const title = scopeKey ? scopeLabel(scopeKey, groups) : "会话提醒";
          const route = scopeKey ? sessionRoute(scopeKey) : "/";
          return (
            <li className="turn is-link" key={item.timer_id}>
              <QQAvatar
                kind="icon"
                icon={Clock}
                name={title}
                size="md"
                tone="accent"
              />
              <div className="turn-main">
                <div className="turn-title">
                  <a href={route} onClick={linkHandler(route)}>
                    {title}
                  </a>
                  <Badge>剩余 {formatDuration(item.remaining_seconds)}</Badge>
                </div>
                <div className="turn-meta muted">
                  {item.note}
                  {scope ? ` · 延迟 ${formatDuration(item.delay_seconds)}` : ""}
                </div>
              </div>
              <span />
              <Button
                size="sm"
                variant="danger-ghost"
                icon={Trash2}
                onClick={() => void cancel(item.timer_id)}
              >
                取消
              </Button>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function RetainedSessions({ sessions }: { sessions: RetainedSession[] }) {
  const groups = useGroupNames();
  return (
    <section className="card">
      <header className="card-header">
        <div className="grow">
          <h2>已保留会话</h2>
          <p className="card-subtitle">
            再次唤醒会继续使用当前上下文；达到保留上限时会回收最久未活动的会话。
          </p>
        </div>
        <a className="small" href="/sessions" onClick={linkHandler("/sessions")}>
          查看上下文
        </a>
      </header>
      {sessions.length ? (
        <ul className="turns">
          {[...sessions].reverse().map((session) => {
            const state = turnState(session.state, session.idle);
            const route = sessionRoute(session.scope_key);
            const scope = parseScopeKey(session.scope_key);
            const title = scopeLabel(session.scope_key, groups);
            return (
              <li className="turn is-link" key={session.session_id}>
                <QQAvatar
                  kind={scope?.kind === "private" ? "user" : "group"}
                  id={scope?.peer ?? ""}
                  name={title}
                  size="md"
                />
                <div className="turn-main">
                  <div className="turn-title">
                    <a href={route} onClick={linkHandler(route)}>
                      {title}
                    </a>
                    <Badge tone={state.tone}>{state.text}</Badge>
                    {(session.active_subagents ?? 0) > 0 && (
                      <Badge tone="accent">{session.active_subagents} 个子代理</Badge>
                    )}
                    {session.cleared && <Badge>已重置</Badge>}
                  </div>
                  <div className="turn-meta muted">
                    {session.cleared ? "上下文已重置，下次唤醒时重新建立" : "已接入 " + session.turns + " 轮"}
                    {session.updated_at > 0 ? " · 最近结束于 " + formatRelative(session.updated_at) : ""}
                    {session.context.compactions ? " · 已压缩 " + session.context.compactions + " 次" : ""}
                    {!session.cleared && session.idle_compaction?.enabled && session.idle_compaction.status === "waiting" && session.idle_compaction.due_in_seconds > 0
                      ? " · 距闲时压缩 " + formatDuration(session.idle_compaction.due_in_seconds)
                      : ""}
                    {!session.cleared && session.idle_compaction?.enabled && session.idle_compaction.status === "backoff" && session.idle_compaction.retry_in_seconds > 0
                      ? " · 压缩重试等待 " + formatCooldown(session.idle_compaction.retry_in_seconds)
                      : ""}
                    {!session.cleared && session.idle_compaction?.enabled && session.idle_compaction.status === "model_unavailable"
                      ? " · 压缩模型冷却中"
                      : ""}
                  </div>
                </div>
                {!session.cleared ? <ContextMeter context={session.context} /> : <span />}
                <ChevronRight size={16} className="turn-arrow" aria-hidden="true" />
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="card-empty">暂无已保留的会话。</p>
      )}
    </section>
  );
}

type Filter = "all" | "turn" | "tool" | "problem";
const isProblem = (item: Activity) =>
  item.kind === "error" ||
  item.kind === "overload" ||
  ["error", "unknown", "limit", "timeout"].includes(item.status ?? "");

/** 首屏只放最近的若干条，避免概览页被几百条活动拉得很长；需要时再逐页展开。 */
const FIRST_PAGE = 20;
const NEXT_PAGE = 50;
const kindIcons: Record<string, LucideIcon> = {
  turn: MessageSquare,
  tool: Wrench,
  subagent: Bot,
  model: Sparkles,
  compaction: Shrink,
  session: Recycle,
  reset: RotateCcw,
  config: Settings2,
  error: CircleAlert,
  overload: Gauge,
  wake: Bell,
};
/** 成功是常态，不再逐行打绿色徽标；只把需要注意的结果标出来。 */
const quietStatuses = new Set(["ok", "completed"]);

function ActivityFeed({ activity }: { activity: Activity[] }) {
  const groups = useGroupNames();
  const tools = useResource(toolsResource).data;
  const [filter, setFilter] = useState<Filter>("all");
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState(FIRST_PAGE);
  const titles = useMemo(
    () => new Map((tools?.tools ?? []).map((tool) => [tool.name, tool.title])),
    [tools],
  );
  const ordered = useMemo(() => [...activity].reverse(), [activity]);
  // “进行中”只对同一会话、同一类型的最新一条成立；之后已有新事件的开始记录不再显示为进行中。
  const settled = useMemo(() => {
    const seen = new Set<string>();
    const result = new Set<string>();
    for (const item of ordered) {
      const key = item.scope_key + "\u0000" + item.kind;
      if (item.status === "running" && seen.has(key)) result.add(item.id);
      seen.add(key);
    }
    return result;
  }, [ordered]);
  const counts = {
    all: ordered.length,
    turn: ordered.filter(
      (item) => item.kind === "turn" || item.kind === "compaction" || item.kind === "subagent",
    ).length,
    tool: ordered.filter((item) => item.kind === "tool").length,
    problem: ordered.filter(isProblem).length,
  };
  const text = query.trim().toLowerCase();
  const visible = ordered.filter((item) => {
    if (
      filter === "turn" &&
      item.kind !== "turn" &&
      item.kind !== "compaction" &&
      item.kind !== "subagent"
    )
      return false;
    if (filter === "tool" && item.kind !== "tool") return false;
    if (filter === "problem" && !isProblem(item)) return false;
    if (!text) return true;
    const tool = item.tool ? (titles.get(item.tool) ?? item.tool) + " " + item.tool : "";
    return (item.message + " " + tool + " " + scopeLabel(item.scope_key, groups)).toLowerCase().includes(text);
  });
  const shown = visible.slice(0, limit);
  const rest = visible.length - shown.length;
  const rows: ReactNode[] = [];
  let lastDay = "";
  for (const item of shown) {
    const day = dayKey(item.time);
    if (day !== lastDay) {
      lastDay = day;
      rows.push(
        <li key={"day:" + day} className="activity-day">
          {formatDay(item.time)}
        </li>,
      );
    }
    const kind = activityKind(item.kind);
    const KindIcon = kindIcons[item.kind] ?? ActivityIcon;
    const status =
      item.status && !quietStatuses.has(item.status) && !settled.has(item.id) ? resultStatus(item.status) : null;
    const route = parseScopeKey(item.scope_key) ? sessionRoute(item.scope_key) : "";
    const problem = isProblem(item)
      ? " is-problem tone-" + (kind.tone === "danger" || status?.tone === "danger" ? "danger" : "warning")
      : "";
    rows.push(
      <li key={item.id} className={"activity-row" + problem}>
        <time className="activity-time num muted" title={new Date(item.time * 1000).toLocaleString("zh-CN")}>
          {formatClock(item.time)}
        </time>
        <span className={"activity-kind tone-" + kind.tone}>
          <KindIcon size={14} aria-hidden="true" />
          {kind.text}
        </span>
        <div className="activity-line">
          {item.tool && (
            <span className="activity-tool" title={item.tool}>
              {titles.get(item.tool) ?? item.tool}
            </span>
          )}
          <span className="activity-message">{item.message}</span>
        </div>
        {route ? (
          <a className="activity-scope" href={route} onClick={linkHandler(route)}>
            {scopeLabel(item.scope_key, groups)}
          </a>
        ) : (
          <span className="activity-scope">{item.scope_key}</span>
        )}
        <span className="activity-status">{status && <Badge tone={status.tone}>{status.text}</Badge>}</span>
      </li>,
    );
  }
  return (
    <section className="card">
      <header className="card-header sticky wrap">
        <h2 className="grow">最近活动</h2>
        <Segmented
          size="sm"
          label="活动类型"
          value={filter}
          onChange={(next) => {
            setFilter(next);
            setLimit(FIRST_PAGE);
          }}
          options={[
            { value: "all", label: "全部", count: counts.all },
            { value: "turn", label: "对话", count: counts.turn },
            { value: "tool", label: "工具", count: counts.tool },
            { value: "problem", label: "异常", count: counts.problem },
          ]}
        />
        <SearchInput
          value={query}
          onChange={(next) => {
            setQuery(next);
            setLimit(FIRST_PAGE);
          }}
          placeholder="搜索活动"
          label="搜索最近活动"
        />
      </header>
      {visible.length ? (
        <>
          <ol className="activity">{rows}</ol>
          {(rest > 0 || limit > FIRST_PAGE) && (
            <footer className="card-footer">
              <span className="muted small num">
                已显示 {shown.length} / {visible.length} 条
              </span>
              <span className="grow" />
              {limit > FIRST_PAGE && (
                <Button size="sm" variant="ghost" icon={ChevronUp} onClick={() => setLimit(FIRST_PAGE)}>
                  收起
                </Button>
              )}
              {rest > 0 && (
                <Button size="sm" icon={ChevronDown} onClick={() => setLimit((value) => value + NEXT_PAGE)}>
                  再显示 {Math.min(rest, NEXT_PAGE)} 条
                </Button>
              )}
            </footer>
          )}
        </>
      ) : (
        <EmptyState icon={ActivityIcon} title={ordered.length ? "没有符合条件的活动" : "还没有活动"} compact>
          {ordered.length ? "调整筛选条件或搜索词后再试。" : "对话唤醒、工具调用与异常事件会显示在这里。"}
        </EmptyState>
      )}
    </section>
  );
}

function QuickSessionList({ sessions, turns }: { sessions: RetainedSession[]; turns: Turn[] }) {
  const groups = useGroupNames();
  const busySet = new Set(turns.map((turn) => turn.scope_key));
  const ordered = [
    ...turns.filter((turn) => !sessions.some((session) => session.scope_key === turn.scope_key)),
    ...[...sessions].reverse(),
  ];
  if (!ordered.length) return null;
  return (
    <div className="overview-quick-sessions">
      <div className="md-section">活跃会话 · {ordered.length}</div>
      <ul className="md-items">
        {ordered.slice(0, 12).map((session) => {
          const scope = parseScopeKey(session.scope_key);
          const title = scopeLabel(session.scope_key, groups);
          const to = sessionRoute(session.scope_key);
          const state = turnState(session.state, "idle" in session ? session.idle : undefined);
          const busy =
            busySet.has(session.scope_key) ||
            ("active_subagents" in session && (session.active_subagents ?? 0) > 0);
          const activeSubs = "active_subagents" in session ? (session.active_subagents ?? 0) : 0;
          const count = "turns" in session ? session.turns : 0;
          const updatedAt = "updated_at" in session ? session.updated_at : session.started_at;
          return (
            <li key={session.scope_key}>
              <a className="md-item" href={to} onClick={linkHandler(to)}>
                <QQAvatar
                  kind={scope?.kind === "private" ? "user" : "group"}
                  id={scope?.peer ?? ""}
                  name={title}
                  size="md"
                />
                <span className="md-item-text">
                  <span className="qq-item-top">
                    <span className="md-item-title">{title}</span>
                    <span className="qq-item-badges">
                      {activeSubs > 0 && <span className="qq-pill is-busy num">{activeSubs}子</span>}
                      {count > 0 && (
                        <span className={"qq-pill num" + (busy ? " is-busy" : "")}>{count}轮</span>
                      )}
                      <StatusDot tone={activeSubs > 0 && state.tone === "neutral" ? "accent" : state.tone} label={state.text} />
                    </span>
                  </span>
                  <span className="qq-item-bottom">
                    <span className="md-item-sub">
                      {updatedAt > 0 ? formatRelative(updatedAt) : state.text}
                    </span>
                  </span>
                </span>
              </a>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function ProviderHealthCard({ health }: { health?: ProvidersHealth }) {
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const models = health?.models ?? [];
  const activeEndpoints = Object.entries(health?.endpoints ?? {}).filter(
    ([, ep]) => ep.active > 0 || ep.queued > 0 || ep.cooldown_remaining > 0,
  );
  if (!models.length && !activeEndpoints.length) return null;
  const openCount = models.filter((item) => item.state === "open").length;
  const degradedCount = models.filter(
    (item) => item.state === "half_open" || (item.state === "closed" && item.cooldown_remaining > 0),
  ).length;
  const abnormalCount = models.filter(
    (item) =>
      item.state !== "closed" || item.cooldown_remaining > 0 || item.consecutive_failures > 0,
  ).length;
  const clearAll = async () => {
    setBusyKey("__all__");
    try {
      await resetProviderHealth({ all: true });
    } finally {
      setBusyKey(null);
    }
  };
  const clearOne = async (rowKey: string, item: ProvidersHealth["models"][number]) => {
    setBusyKey(rowKey);
    try {
      await resetProviderHealth({
        provider: item.provider,
        endpoint: item.endpoint,
        protocol: item.protocol ?? "",
        model: item.model,
      });
    } finally {
      setBusyKey(null);
    }
  };
  return (
    <section className="card">
      <header className="card-header">
        <div className="grow">
          <h2>模型熔断与并发健康</h2>
          <p className="card-subtitle">
            按路由独立追踪日配额耗尽、限流冷却与熔断探针；配额耗尽时自动快速切换回落链，可随时手动清除异常状态。
          </p>
        </div>
        <div className="row">
          {openCount > 0 ? (
            <Badge tone="danger">{openCount} 个模型熔断中</Badge>
          ) : degradedCount > 0 ? (
            <Badge tone="warning">{degradedCount} 个模型冷却/探测中</Badge>
          ) : (
            <Badge tone="success">全部健康</Badge>
          )}
          {abnormalCount > 0 && (
            <Button
              size="sm"
              variant="ghost"
              icon={RotateCcw}
              loading={busyKey === "__all__"}
              disabled={busyKey !== null}
              onClick={() => void clearAll()}
            >
              全部重置
            </Button>
          )}
        </div>
      </header>
      <ul className="turns">
        {models.length > 0
          ? models.map((item) => {
              const rowKey = [item.provider, item.endpoint, item.protocol ?? "", item.model].join("::");
              const abnormal =
                item.state !== "closed" ||
                item.cooldown_remaining > 0 ||
                item.consecutive_failures > 0;
              const badgeTone: Tone =
                item.state === "open"
                  ? "danger"
                  : item.state === "half_open" || item.cooldown_remaining > 0
                    ? "warning"
                    : "success";
              const badgeText =
                item.state === "open"
                  ? "已熔断"
                  : item.state === "half_open"
                    ? "半开探测"
                    : item.cooldown_remaining > 0
                      ? "短冷却"
                      : "正常";
              const ep = health?.endpoints[item.endpoint];
              const reasonLabel = circuitReason(item.reason);
              const cooldownLabel = item.state === "open" ? "距下次探测" : "短冷却剩余";
              return (
                <li className="health-row" key={rowKey}>
                  <QQAvatar
                    kind="icon"
                    icon={Gauge}
                    name={item.model || item.endpoint}
                    size="md"
                    tone={badgeTone}
                  />
                  <div className="turn-main">
                    <div className="turn-title">
                      <span className="mono">
                        {item.provider ? item.provider + " / " : ""}
                        {item.model || "*"}
                      </span>
                      <Badge tone={badgeTone}>{badgeText}</Badge>
                      {reasonLabel && <span className="tiny muted">{reasonLabel}</span>}
                    </div>
                    <div className="turn-meta muted">
                      <span className="mono">{item.endpoint}</span>
                      {item.cooldown_remaining > 0
                        ? ` · ${cooldownLabel} ${formatCooldown(item.cooldown_remaining)}`
                        : ""}
                      {item.reset_at && item.reset_at > Date.now() / 1000
                        ? ` · 预计恢复 ${formatDateTimeShort(item.reset_at)}`
                        : ""}
                      {ep
                        ? ` · 并发 ${ep.active}/${ep.limit > 0 ? ep.limit : "∞"}${ep.queued > 0 ? `（排队 ${ep.queued}）` : ""}`
                        : ""}
                    </div>
                  </div>
                  <div className="health-actions">
                    {item.consecutive_failures > 0 && (
                      <span className="tiny muted num health-tail">
                        连续失败 {item.consecutive_failures} 次
                      </span>
                    )}
                    {abnormal && (
                      <Button
                        size="sm"
                        variant="ghost"
                        icon={RotateCcw}
                        loading={busyKey === rowKey}
                        disabled={busyKey !== null}
                        onClick={() => void clearOne(rowKey, item)}
                      >
                        清除异常
                      </Button>
                    )}
                  </div>
                </li>
              );
            })
          : activeEndpoints.map(([endpoint, ep]) => (
              <li className="health-row" key={endpoint}>
                <QQAvatar
                  kind="icon"
                  icon={Gauge}
                  name={endpoint}
                  size="md"
                  tone={ep.cooldown_remaining > 0 ? "warning" : "accent"}
                />
                <div className="turn-main">
                  <div className="turn-title">
                    <span className="mono">{endpoint}</span>
                    {ep.cooldown_remaining > 0 && <Badge tone="warning">冷却中</Badge>}
                  </div>
                  <div className="turn-meta muted">
                    并发 {ep.active}/{ep.limit > 0 ? ep.limit : "∞"}
                    {ep.queued > 0 ? `（排队 ${ep.queued}）` : ""}
                    {ep.cooldown_remaining > 0
                      ? ` · 剩余 ${formatCooldown(ep.cooldown_remaining)}`
                      : ""}
                  </div>
                </div>
                <span className="tiny muted num health-tail" />
              </li>
            ))}
      </ul>
    </section>
  );
}

export function OverviewPage() {
  const runtime = useResource(runtimeResource, 3000);
  const data = runtime.data;
  const uptimeText = data
    ? "Harness 已运行 " + formatDuration(Date.now() / 1000 - data.started_at)
    : "运行状态与最近活动";
  return (
    <MasterDetail
      label="系统状态"
      mode="dashboard"
      hasDetail
      list={
        <>
          <div className="md-list-head overview-list-head">
            <span className="md-pane-title">系统状态</span>
            <span className="tiny muted num">{uptimeText}</span>
          </div>
          <div className="md-items overview-tiles-pane">
            <StatusTiles />
            <QuickSessionList sessions={data?.sessions ?? []} turns={data?.turns ?? []} />
          </div>
        </>
      }
    >
      <div className="detail">
        <div className="detail-sticky">
          <DetailHeader title="概览" subtitle={uptimeText} />
        </div>
        <div className="detail-body stack">
          {!!data && (data.capacity.rejected_messages > 0 || data.napcat.dropped_events > 0) && (
            <p className="warning-text small" role="status">
              本次启动以来，接入队列已丢弃 {data.napcat.dropped_events} 条事件，运行队列已拒收{" "}
              {data.capacity.rejected_messages} 条唤醒。可在设置中调整队列容量，并查看最近活动。
            </p>
          )}
          {runtime.error && !data && (
            <p className="danger-text small" role="alert">
              无法读取运行状态：{runtime.error}
            </p>
          )}
          <section className="card">
            <header className="card-header">
              <h2 className="grow">正在运行</h2>
              <span className="muted small">{data?.turns.length ? data.turns.length + " 个会话" : ""}</span>
            </header>
            {data?.turns.length ? (
              <ul className="turns">
                {data.turns.map((turn) => (
                  <TurnRow key={turn.scope_key} turn={turn} />
                ))}
              </ul>
            ) : (
              <p className="card-empty">当前没有进行中的对话。被唤醒的会话会在这里显示进度和上下文用量。</p>
            )}
          </section>
          <ProviderHealthCard health={data?.providers_health} />
          <ActiveWorkflows workflows={data?.workflows ?? []} />
          <ActiveSubagents subagents={data?.subagents ?? []} />
          <ActiveTimers timers={data?.timers ?? []} />
          <RetainedSessions sessions={data?.sessions ?? []} />
          <ActivityFeed activity={data?.activity ?? []} />
        </div>
      </div>
    </MasterDetail>
  );
}
