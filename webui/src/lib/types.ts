export type Json =
  | null
  | boolean
  | number
  | string
  | Json[]
  | { [key: string]: Json };
export type ObjectValue = { [key: string]: Json };
export type Path = (string | number)[];

export interface Meta {
  boot_id: string;
  revision: number;
  config_file: string;
  restart_required: boolean;
  restart_sections: string[];
}
export interface ConfigEnvelope {
  config: ObjectValue;
  sha: string;
  meta: Meta;
}
export interface Issue {
  path: Path;
  message: string;
}
export interface SaveRecord {
  at: number;
  title: string;
  fields: string[];
}
export type ToolScope = "both" | "group" | "private" | "account";
export interface Tool {
  name: string;
  title: string;
  description: string;
  category: string;
  parameters: ObjectValue;
  scope: ToolScope;
  requires?: string[];
}
export interface Category {
  id: string;
  label: string;
}
export interface ToolsEnvelope {
  tools: Tool[];
  categories: Category[];
}
export interface ToolAccess {
  scopes: Record<string, string[]>;
}
export interface FileEnvelope {
  path: string;
  content: string;
  sha: string;
}
export interface WorkspaceStatus {
  enabled: boolean;
  available: boolean;
  over_limit?: boolean;
  busy: boolean;
  active_count?: number;
  root: string;
  max_bytes: number;
  used_bytes: number | null;
  reason: string;
  restart_required: boolean;
  configuration_notice?: string;
  execution_id?: string | null;
  queued?: number;
}
export interface WorkspaceFile {
  path: string;
  name: string;
  size: number;
  is_dir: boolean;
  mtime?: number;
  is_system?: boolean;
}
export interface TurnContext {
  input_tokens?: number;
  conversation_tokens?: number;
  tools_tokens?: number;
  max_tokens?: number;
  trigger_tokens?: number;
  epoch?: number;
  compactions?: number;
  prunes?: number;
  spill_count?: number;
  request_count?: number;
  model_request_count?: number;
  compaction_request_count?: number;
  retry_count?: number;
  cached_tokens?: number;
  reasoning_tokens?: number;
  cached_tokens_total?: number;
  prompt_tokens_total?: number;
  cache_hit_rate?: number;
  usage_source?: string;
}
export interface ProviderEndpointHealth {
  active: number;
  limit: number;
  queued: number;
  cooldown_remaining: number;
}
export interface ModelCircuitHealth {
  endpoint: string;
  provider: string;
  protocol?: string;
  model: string;
  state: "closed" | "open" | "half_open";
  reason: string;
  cooldown_remaining: number;
  reset_at: number | null;
  consecutive_failures: number;
  probe_in_flight: boolean;
}
export interface ProvidersHealth {
  endpoints: Record<string, ProviderEndpointHealth>;
  models: ModelCircuitHealth[];
}
export interface Turn {
  scope_key: string;
  session_id?: string;
  turn_id?: string;
  state: string;
  started_at: number;
  rounds?: number;
  context?: TurnContext;
  /** 闲时压缩：新唤醒到达时中断压缩，保留原文并立即接入。 */
  idle?: boolean;
}
export type SessionState = "idle" | "queued" | "running" | "compacting" | "retrying";
export type SubagentProfile = "general" | "researcher" | "engineer" | "writer" | "reviewer";
export type SubagentState =
  | "waiting"
  | "queued"
  | "running"
  | "retrying"
  | "compacting"
  | "completed"
  | "step_limit"
  | "timeout"
  | "failed"
  | "cancelled"
  | "skipped";
export type WorkflowState = "running" | "completed" | "partial" | "failed" | "cancelled";
export interface QueuedSteer {
  source: string;
  text: string;
}
export interface ProgressCheckpoint {
  stage: string;
  percent?: number;
  summary: string;
  next_step?: string;
  at: number;
}
export interface ArtifactRef {
  path?: string;
  generated_id?: string;
  kind: string;
  description: string;
  producer_id: string;
  producer_title: string;
  created_at: number;
}
export interface BlackboardEntryIndex {
  key: string;
  summary: string;
  author_id: string;
  author_title: string;
  tags: string[];
  updated_at: number;
  version: number;
  size_bytes: number;
  value?: Json;
}
export interface BlackboardSnapshot {
  entries: BlackboardEntryIndex[];
  artifacts: ArtifactRef[];
  total_entries: number;
  total_bytes: number;
}
export interface LiveExecution {
  execution_id: string;
  owner: string;
  command_preview: string;
  cwd: string;
  started_at: number;
  elapsed_seconds: number;
  output_bytes: number;
  output_tail: string;
  state: "running" | "queued";
}
export interface SubagentSummary {
  subagent_id: string;
  scope_key: string;
  title: string;
  profile?: SubagentProfile;
  workflow_id?: string | null;
  node_key?: string | null;
  depends_on?: string[];
  state: SubagentState;
  turns: number;
  step: number;
  total_steps: number;
  max_steps: number;
  created_at: number;
  started_at: number;
  updated_at: number;
  finished_at: number | null;
  last_activity_at: number;
  elapsed_seconds: number;
  idle_seconds: number;
  timeout_seconds: number;
  check_in_seconds: number | null;
  current_tool: string;
  current_tool_started_at: number | null;
  last_tool: string;
  live_execution?: LiveExecution | null;
  model: string;
  context: TurnContext;
  retained_bytes: number;
  generated_ids: string[];
  progress?: ProgressCheckpoint | null;
  artifacts?: ArtifactRef[];
  pending_steers: number;
  retry_count?: number;
  consecutive_retries?: number;
  last_request_error?: string;
  error: string;
  can_resume: boolean;
}
export interface WorkflowNodeSummary {
  key: string;
  subagent_id: string;
  title: string;
  profile: SubagentProfile;
  state: SubagentState;
  depends_on: string[];
  step: number;
  max_steps: number;
  elapsed_seconds: number;
  current_tool: string;
  retry_count?: number;
  consecutive_retries?: number;
  last_request_error?: string;
  error: string;
  artifact_count: number;
  stage?: string;
  percent?: number;
}
export interface WorkflowSummary {
  workflow_id: string;
  scope_key: string;
  title: string;
  description: string;
  state: WorkflowState;
  failure_policy: string;
  wake_policy: string;
  max_parallel: number;
  created_at: number;
  updated_at: number;
  finished_at: number | null;
  elapsed_seconds: number;
  counts: {
    total: number;
    completed: number;
    running: number;
    queued: number;
    waiting: number;
    failed: number;
    skipped: number;
  };
  nodes: WorkflowNodeSummary[];
  blackboard_entries: number;
  artifact_count: number;
}
export interface WorkflowDetail extends WorkflowSummary {
  subagents: SubagentSummary[];
  blackboard: BlackboardSnapshot;
}
export type IdleCompactionState =
  | "disabled"
  | "compacting"
  | "busy"
  | "unsettled"
  | "already_compacted"
  | "below_threshold"
  | "waiting"
  | "backoff"
  | "model_unavailable"
  | "ready";
export interface IdleCompactionStatus {
  enabled: boolean;
  after_minutes: number;
  min_tokens: number;
  keep_recent_turns: number;
  compactable_tokens: number;
  status: IdleCompactionState;
  due_in_seconds: number;
  retry_in_seconds: number;
}
export interface RetainedSession {
  scope_key: string;
  session_id: string;
  /** 当前上下文已接入的轮次；重置后为 0。 */
  turns: number;
  updated_at: number;
  state: SessionState;
  idle?: boolean;
  /** 排队等待下一轮的唤醒消息数。 */
  pending: number;
  /** 当前会话正在后台运行的子代理数量。 */
  active_subagents?: number;
  last_outcome: string;
  context: TurnContext;
  idle_compaction?: IdleCompactionStatus;
  retained_bytes: number;
  /** 上下文已在控制台重置，等待下次唤醒重新建立。 */
  cleared: boolean;
  model: string;
}
export interface SessionCapacity {
  sessions: number;
  max_sessions: number;
  bytes: number;
  max_bytes: number;
  rejected_messages: number;
}
export interface QQMessage {
  message_id: string;
  sender_id: string;
  sender_name: string;
  time: number;
  segments: ObjectValue[];
}
export interface ToolOutcome {
  status: string;
  message?: string;
  data?: Json;
  error_type?: string | null;
  truncated?: boolean;
  preview?: string;
}
interface EntryBase {
  turn: number | null;
  at: number | null;
}
/** 会话上下文中的一条可见内容；推理与媒体原始数据不在其中。 */
export type SessionEntry = EntryBase &
  (
    | { kind: "system" | "transfer"; text: string }
    | { kind: "summary"; text: string; origin?: "turn" | "idle" | ""; model?: string }
    | { kind: "knowledge"; files: { path: string; text: string }[] }
    | { kind: "history"; message: QQMessage }
    | { kind: "wake"; messages: QQMessage[]; notice: string }
    | {
        kind: "task";
        title: string;
        task: string;
        context_hint: string;
        profile?: string;
        workflow_id?: string;
        node_key?: string;
        upstream?: Json[];
      }
    | { kind: "steer"; resume?: boolean; messages: QueuedSteer[] }
    | { kind: "media"; items: { type: string; mime: string; bytes: number }[] }
    | { kind: "notice"; messages: string[] }
    | { kind: "assistant"; text: string }
    | {
        kind: "call";
        id: string;
        name: string;
        arguments: Json;
        result: ToolOutcome | null;
        result_at: number | null;
      }
    | { kind: "result"; call_id: string; result: ToolOutcome }
    | {
        kind: "boundary";
        outcome: string;
        sent_receipts?: ObjectValue[];
        send_attempts?: number;
      }
    | { kind: "other"; label: string; text: string }
  );
export interface SessionDetail extends RetainedSession {
  version: number;
  pending_messages: QQMessage[];
  subagents?: SubagentSummary[];
  workflows?: WorkflowSummary[];
  blackboard?: BlackboardSnapshot | null;
  available_tools: string[];
  /** 与上次读取的会话和版本相同时为 null，沿用已有条目。 */
  entries: SessionEntry[] | null;
}
export interface SubagentDetail extends SubagentSummary {
  task: string;
  context_hint: string;
  report: string;
  version: number;
  checkpoints?: ProgressCheckpoint[];
  blackboard?: BlackboardSnapshot | null;
  queued_steers: QueuedSteer[];
  /** 与上次读取的版本相同时为 null，沿用已有条目。 */
  entries: SessionEntry[] | null;
}
export interface Activity {
  id: string;
  time: number;
  scope_key: string;
  kind: string;
  message: string;
  status?: string;
  tool?: string;
}
export interface McpStatus {
  state: string;
  message?: string;
  error_type?: string;
  tools?: number;
  deferred_tools?: number;
  excluded_tools?: { name: string; reason: string }[];
}
export interface TimerItem {
  timer_id: string;
  scope_key?: string;
  created_at: number;
  due_at: number;
  remaining_seconds: number;
  delay_seconds: number;
  note: string;
}
export interface AuthStatus {
  protected: boolean;
  authenticated: boolean;
}
export interface RuntimeEnvelope {
  started_at: number;
  turns: Turn[];
  sessions: RetainedSession[];
  capacity: SessionCapacity;
  activity: Activity[];
  timers?: TimerItem[];
  subagents?: SubagentSummary[];
  workflows?: WorkflowSummary[];
  providers_health?: ProvidersHealth;
  napcat: {
    connected: string[];
    expected_bot_id: string;
    baseline_version: string;
    dropped_events: number;
  };
  mcp: Record<string, McpStatus>;
}
export interface GroupInfo {
  group_id: string;
  group_name: string;
  member_count: number | null;
  max_member_count: number | null;
}
export interface GroupDirectory {
  available: boolean;
  bot_id: string;
  reason: string;
  groups: GroupInfo[];
}
/** 控制台展示的机器人账号；离线时 bot_id 为空，昵称读取失败时 nickname 为空。 */
export interface BotAccount {
  bot_id: string;
  nickname: string;
}
export interface CoverageAction {
  action: string;
  status: string;
  tool: string | null;
  reason: string;
  source?: string;
}
export interface Coverage {
  version: string;
  commit: string;
  source_url: string;
  aliases: string;
  actions: CoverageAction[];
}

export function object(value: Json | undefined): ObjectValue {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value
    : {};
}
export function list(value: Json | undefined): Json[] {
  return Array.isArray(value) ? value : [];
}
export function getAt(value: Json | undefined, path: Path): Json | undefined {
  let next = value;
  for (const key of path) {
    if (next === null || typeof next !== "object") return undefined;
    next = Array.isArray(next)
      ? next[Number(key)]
      : Object.hasOwn(next, String(key))
        ? next[String(key)]
        : undefined;
  }
  return next;
}
// 用 defineProperty 写入，避免群号等用户输入的键名触发原型链上的 setter。
function assign(target: ObjectValue, key: string, value: Json) {
  Object.defineProperty(target, key, {
    value,
    enumerable: true,
    writable: true,
    configurable: true,
  });
}
export function setAt(
  value: ObjectValue,
  path: Path,
  next: Json | undefined,
): ObjectValue {
  const copy = structuredClone(value);
  let node: ObjectValue | Json[] = copy;
  for (let i = 0; i < path.length - 1; i++) {
    const key = String(path[i]);
    if (Array.isArray(node)) {
      node = object(node[Number(key)]);
    } else {
      if (!Object.hasOwn(node, key) || node[key] === null) assign(node, key, {});
      node = node[key] as ObjectValue;
    }
  }
  const key = path.at(-1)!;
  if (Array.isArray(node)) {
    if (next === undefined) node.splice(Number(key), 1);
    else node[Number(key)] = next;
  } else if (next === undefined) delete node[String(key)];
  else assign(node, String(key), next);
  return copy;
}
export function equal(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}
