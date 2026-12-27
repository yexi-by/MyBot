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
  tool: { text: "工具", tone: "neutral" },
  subagent: { text: "子代理", tone: "accent" },
  model: { text: "模型", tone: "neutral" },
  compaction: { text: "压缩", tone: "neutral" },
  session: { text: "回收", tone: "warning" },
  reset: { text: "重置", tone: "neutral" },
  config: { text: "配置", tone: "neutral" },
  error: { text: "错误", tone: "danger" },
  overload: { text: "过载", tone: "warning" },
  wake: { text: "唤醒", tone: "neutral" },
};
export const activityKind = (kind: string | undefined) =>
  lookup(activityKinds, kind);

const results: Record<string, Label> = {
  ok: { text: "成功", tone: "success" },
  completed: { text: "已完成", tone: "success" },
  silent: { text: "未发言", tone: "neutral" },
  warning: { text: "提示", tone: "warning" },
  running: { text: "运行中", tone: "accent" },
  retrying: { text: "重试中", tone: "warning" },
  compacting: { text: "压缩中", tone: "warning" },
  error: { text: "失败", tone: "danger" },
  failed: { text: "失败", tone: "danger" },
  unknown: { text: "未知", tone: "warning" },
  cancelled: { text: "已停止", tone: "neutral" },
  limit: { text: "达上限", tone: "warning" },
  step_limit: { text: "达上限", tone: "warning" },
  timeout: { text: "超时", tone: "warning" },
  reset: { text: "已重置", tone: "neutral" },
};
export const resultStatus = (status: string | undefined) =>
  lookup(results, status);

const subagentStates: Record<string, Label> = {
  queued: { text: "排队中", tone: "neutral" },
  running: { text: "运行中", tone: "accent" },
  retrying: { text: "重试中", tone: "warning" },
  compacting: { text: "压缩中", tone: "warning" },
  waiting_input: { text: "等待回复", tone: "warning" },
  completed: { text: "已完成", tone: "success" },
  failed: { text: "失败", tone: "danger" },
  cancelled: { text: "已停止", tone: "neutral" },
};
export const subagentState = (state: string | undefined): Label =>
  lookup(subagentStates, state);

const circuitReasons: Record<string, string> = {
  quota_exhausted: "配额耗尽",
  rate_limit_short: "短时限流",
  rate_limit_exceeded: "上游限流",
  upstream_errors: "上游异常",
  http_error: "接口异常",
  failed_response: "流式失败",
  RequestTimeout: "请求超时",
  circuit_open: "冷却保护",
};
export const circuitReason = (reason: string | undefined): string =>
  (reason && circuitReasons[reason]) || reason || "";

const turnStates: Record<string, Label> = {
  idle: { text: "空闲", tone: "neutral" },
  queued: { text: "排队中", tone: "neutral" },
  running: { text: "运行中", tone: "accent" },
  compacting: { text: "压缩中", tone: "warning" },
  retrying: { text: "重试中", tone: "warning" },
};
export const turnState = (state: string | undefined): Label =>
  lookup(turnStates, state);

export const toolScopes: Record<ToolScope, string> = {
  both: "群与私聊",
  group: "仅群聊",
  private: "仅私聊",
  account: "机器人账号",
};

const mcpStates: Record<string, Label> = {
  connected: { text: "已连接", tone: "success" },
  connecting: { text: "连接中", tone: "accent" },
  reconnecting: { text: "重连中", tone: "warning" },
  stopped: { text: "已停止", tone: "neutral" },
  disabled: { text: "未启用", tone: "neutral" },
  pending_restart: { text: "待重启", tone: "warning" },
};
export const mcpState = (state: string | undefined) => lookup(mcpStates, state);

const coverageStates: Record<string, Label> = {
  implemented: { text: "已实现", tone: "success" },
  adapted: { text: "已适配", tone: "accent" },
  alias: { text: "别名", tone: "neutral" },
  internal: { text: "内部", tone: "neutral" },
  excluded: { text: "不提供", tone: "neutral" },
};
export const coverageState = (status: string | undefined) =>
  lookup(coverageStates, status);

export const usageSources: Record<string, string> = {
  api_calibrated: "实测",
  estimate: "估算",
};

export const restartSections: Record<string, string> = {
  server: "控制台服务",
  napcat: "NapCat 接入",
  mcp: "MCP 服务",
  workspace: "共享工作区",
  "runtime.concurrent_conversations": "并发会话数",
  "runtime.activity_limit": "活动记录条数",
};
