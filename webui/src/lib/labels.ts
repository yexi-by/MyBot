import type { Tone } from "./ui";
import type { ToolScope } from "./types";

export interface Label {
  text: string;
  tone: Tone;
}
function lookup(table: Record<string, Label>, key: string | undefined): Label {
  return (key && table[key]) || { text: key || "—", tone: "neutral" };
}

const activityKinds: Record<string, Label> = {
  turn: { text: "对话", tone: "neutral" },
  tool: { text: "工具调用", tone: "neutral" },
  subagent: { text: "子代理", tone: "accent" },
  model: { text: "模型请求", tone: "neutral" },
  compaction: { text: "上下文压缩", tone: "neutral" },
  session: { text: "会话回收", tone: "warning" },
  reset: { text: "会话重置", tone: "neutral" },
  config: { text: "配置", tone: "neutral" },
  error: { text: "错误", tone: "danger" },
  overload: { text: "排队已满", tone: "warning" },
  wake: { text: "唤醒", tone: "neutral" },
};
export const activityKind = (kind: string | undefined) =>
  lookup(activityKinds, kind);

const results: Record<string, Label> = {
  ok: { text: "成功", tone: "success" },
  completed: { text: "完成", tone: "success" },
  silent: { text: "未发送消息", tone: "neutral" },
  warning: { text: "提示", tone: "warning" },
  running: { text: "进行中", tone: "accent" },
  retrying: { text: "等待重试", tone: "warning" },
  compacting: { text: "压缩中", tone: "warning" },
  error: { text: "失败", tone: "danger" },
  failed: { text: "失败", tone: "danger" },
  unknown: { text: "结果未知", tone: "warning" },
  cancelled: { text: "已停止", tone: "neutral" },
  limit: { text: "达到上限", tone: "warning" },
  step_limit: { text: "达步数上限", tone: "warning" },
  timeout: { text: "超时", tone: "warning" },
  reset: { text: "已重置", tone: "neutral" },
};
export const resultStatus = (status: string | undefined) =>
  lookup(results, status);

const subagentStates: Record<string, Label> = {
  waiting: { text: "等待前置", tone: "neutral" },
  queued: { text: "排队调度", tone: "neutral" },
  running: { text: "运行中", tone: "accent" },
  retrying: { text: "等待重试", tone: "warning" },
  compacting: { text: "压缩中", tone: "warning" },
  completed: { text: "已完成", tone: "success" },
  step_limit: { text: "步数已满", tone: "warning" },
  timeout: { text: "已超时", tone: "warning" },
  failed: { text: "运行失败", tone: "danger" },
  cancelled: { text: "已停止", tone: "neutral" },
  skipped: { text: "已跳过", tone: "neutral" },
};
export const subagentState = (state: string | undefined): Label =>
  lookup(subagentStates, state);

const workflowStates: Record<string, Label> = {
  running: { text: "编排运行中", tone: "accent" },
  completed: { text: "全部完成", tone: "success" },
  partial: { text: "部分完成", tone: "warning" },
  failed: { text: "执行失败", tone: "danger" },
  cancelled: { text: "已停止", tone: "neutral" },
};
export const workflowState = (state: string | undefined): Label =>
  lookup(workflowStates, state);

const subagentProfiles: Record<string, string> = {
  general: "通用",
  researcher: "检索调研",
  engineer: "工程处理",
  writer: "文稿排版",
  reviewer: "核验审查",
};
export const subagentProfileLabel = (profile: string | undefined): string =>
  (profile && subagentProfiles[profile]) || profile || "通用";

const circuitReasons: Record<string, string> = {
  quota_exhausted: "配额耗尽",
  rate_limit_short: "短时限流",
  rate_limit_exceeded: "上游限流",
  upstream_errors: "上游连续异常",
  http_error: "接口异常",
  failed_response: "流式失败",
  empty_response: "空响应",
  RequestTimeout: "请求超时",
  circuit_open: "熔断保护",
  half_open_busy: "探针探测中",
};
export const circuitReason = (reason: string | undefined): string =>
  (reason && circuitReasons[reason]) || reason || "";

const turnStates: Record<string, Label> = {
  idle: { text: "等待唤醒", tone: "neutral" },
  queued: { text: "排队中", tone: "neutral" },
  running: { text: "运行中", tone: "accent" },
  compacting: { text: "轮内压缩", tone: "warning" },
  retrying: { text: "等待重试", tone: "warning" },
};
export const turnState = (state: string | undefined, idle?: boolean): Label =>
  idle && state === "compacting"
    ? { text: "闲时压缩", tone: "warning" }
    : lookup(turnStates, state);

export const toolScopes: Record<ToolScope, string> = {
  both: "群聊和私聊",
  group: "仅群聊",
  private: "仅私聊",
  account: "机器人账号",
};

const mcpStates: Record<string, Label> = {
  connected: { text: "已连接", tone: "success" },
  connecting: { text: "连接中", tone: "accent" },
  reconnecting: { text: "重新连接中", tone: "warning" },
  stopped: { text: "已停止", tone: "neutral" },
  disabled: { text: "未启用", tone: "neutral" },
  pending_restart: { text: "重启后连接", tone: "warning" },
};
export const mcpState = (state: string | undefined) => lookup(mcpStates, state);

const coverageStates: Record<string, Label> = {
  implemented: { text: "已实现", tone: "success" },
  adapted: { text: "统一适配", tone: "accent" },
  alias: { text: "归并别名", tone: "neutral" },
  internal: { text: "内部使用", tone: "neutral" },
  excluded: { text: "不提供", tone: "neutral" },
};
export const coverageState = (status: string | undefined) =>
  lookup(coverageStates, status);

export const usageSources: Record<string, string> = {
  api_calibrated: "按接口返回用量校准",
  estimate: "本地估算",
};

export const restartSections: Record<string, string> = {
  server: "控制台服务",
  napcat: "NapCat 接入",
  mcp: "MCP 服务",
  workspace: "共享工作区",
  "runtime.concurrent_conversations": "并发会话数",
  "runtime.activity_limit": "活动记录条数",
};
