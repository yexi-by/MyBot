import { formatBytes } from "../lib/format";
import { getAt, object } from "../lib/types";
import type { Json, ObjectValue, Path } from "../lib/types";

export type FieldType =
  | "text"
  | "secret"
  | "number"
  | "bytes"
  | "toggle"
  | "select"
  | "segmented"
  | "tags"
  | "checks"
  | "map"
  | "provider"
  | "model";
export interface Option {
  value: string;
  label: string;
}
export interface FieldDef {
  key: string;
  label: string;
  type: FieldType;
  help?: string;
  placeholder?: string;
  /** 与后端 ge / le / gt 约束保持一致。 */
  min?: number;
  max?: number;
  gt?: number;
  integer?: boolean;
  step?: number;
  unit?: string;
  bytes?: "decimal" | "binary";
  options?: Option[];
  /** select：除了候选项，也允许直接输入其他值。 */
  editable?: boolean;
  nullable?: boolean;
  restart?: boolean;
  /** tags：输入内容按 JSON 解析为数字或布尔值。 */
  typed?: boolean;
  /** secret：提供随机生成。 */
  generate?: boolean;
  /** provider：空值也是有效选择时的说明，例如“使用会话模型”。 */
  emptyLabel?: string;
  hidden?: (config: ObjectValue, base: Path) => boolean;
}
export interface SectionDef {
  id: string;
  title: string;
  description?: string;
  fields: FieldDef[];
}

const seconds = { unit: "秒", gt: 0 } as const;
const transport = (config: ObjectValue, base: Path) =>
  getAt(config, [...base, "transport"]);

export const napcatSection: SectionDef = {
  id: "napcat",
  title: "NapCat 接入",
  description: "NapCat 通过反向 WebSocket 连接到本服务。修改后需重启生效。",
  fields: [
    {
      key: "token",
      label: "连接密钥",
      type: "secret",
      generate: true,
      help: "须与 NapCat 反向 WebSocket 中填写的 Token 一致。留空时拒绝所有接入。",
    },
    {
      key: "expected_bot_id",
      label: "机器人 QQ 号",
      type: "text",
      placeholder: "例如 10001",
      help: "填写后只接受该账号接入；留空则接受任何持有正确密钥的机器人。",
    },
    {
      key: "action_timeout",
      label: "动作超时",
      type: "number",
      ...seconds,
      help: "单次 NapCat 接口调用的最长等待时间。",
    },
    {
      key: "media_timeout",
      label: "媒体读取超时",
      type: "number",
      ...seconds,
      help: "单个媒体下载或刷新的最长等待时间。",
    },
    {
      key: "media_max_bytes",
      label: "媒体大小上限",
      type: "bytes",
      bytes: "decimal",
      gt: 0,
      integer: true,
      help: "单个媒体的读取上限，也限制一次发送的媒体总量。",
    },
    {
      key: "media_concurrency",
      label: "媒体并发读取数",
      type: "number",
      min: 1,
      integer: true,
      help: "同一批消息中同时读取的媒体数量。",
    },
    { key: "event_queue_size", label: "接入事件队列", type: "number", min: 1, integer: true,
      help: "接入队列容量；溢出计数显示在概览页。" },
  ],
};

export const serverSection: SectionDef = {
  id: "server",
  title: "控制台服务",
  description: "控制台、API 和 NapCat 接入共用这个地址。监听地址与端口修改后需重启生效。",
  fields: [
    {
      key: "host",
      label: "监听地址",
      type: "text",
      restart: true,
      help: "0.0.0.0 接受所有网卡的连接；只在本机使用时可填 127.0.0.1。",
    },
    {
      key: "port",
      label: "端口",
      type: "number",
      min: 1,
      max: 65535,
      integer: true,
      restart: true,
    },
    {
      key: "auth_token",
      label: "控制台访问口令",
      type: "secret",
      generate: true,
      help: "填写后打开控制台需输入该口令解锁（保存后立即生效）；留空表示免密访问。不影响 NapCat 连接密钥。",
    },
  ],
};

export const runtimeSection: SectionDef = {
  id: "runtime",
  title: "运行限制",
  description: "控制 Agent 每轮对话可使用的资源，不影响模型的生成参数。",
  fields: [
    {
      key: "concurrent_conversations",
      label: "同时处理的会话数",
      type: "number",
      min: 1,
      integer: true,
      restart: true,
      help: "不同会话可以并行；同一会话的消息始终按顺序处理。",
    },
    {
      key: "max_active_subagents",
      label: "全局并行子代理上限",
      type: "number",
      min: 1,
      max: 64,
      integer: true,
      help: "所有会话同时在后台执行的子代理总上限；超出后自动排队调度，不拒收任务。",
    },
    {
      key: "history_count",
      label: "读取历史消息数",
      type: "number",
      min: 0,
      integer: true,
      help: "每轮从 NapCat 读取的近期消息条数，0 表示不读取。",
    },
    {
      key: "max_pending_conversations",
      label: "排队会话上限",
      type: "number",
      min: 1,
      integer: true,
      help: "等待处理的会话超过上限后，新的唤醒会被丢弃并记录。",
    },
    {
      key: "max_pending_messages",
      label: "单会话排队消息上限",
      type: "number",
      min: 1,
      integer: true,
      help: "处理期间收到的新唤醒会合并到下一轮，超过上限的被丢弃。",
    },
    {
      key: "activity_limit",
      label: "活动记录条数",
      type: "number",
      min: 1,
      integer: true,
      restart: true,
      help: "概览页保留的最近活动数量，只保存在内存中。",
    },
    { key: "max_retained_sessions", label: "保留会话数", type: "number", min: 1, integer: true,
      help: "超过上限时自动回收最久未活动的空闲会话。" },
    { key: "max_retained_bytes", label: "会话内存预算", type: "bytes", bytes: "binary", min: 1, integer: true,
      help: "所有保留会话在内存中占用的总大小上限。" },
    { key: "config_text_max_bytes", label: "配置文本编辑预算", type: "bytes", bytes: "decimal", min: 1, integer: true,
      help: "人格、知识库和 TOML 编辑器的单文件大小上限。" },
  ],
};

export const providerApiSection: SectionDef = {
  id: "provider-api",
  title: "接口",
  fields: [
    {
      key: "protocol",
      label: "接口协议",
      type: "segmented",
      options: [
        { value: "responses", label: "Responses" },
        { value: "chat_completions", label: "Chat Completions" },
      ],
      help: "按服务商实际支持的 OpenAI 兼容协议选择。",
    },
    {
      key: "base_url",
      label: "接口地址",
      type: "text",
      placeholder: "https://api.openai.com/v1",
      help: "OpenAI 兼容接口的根地址，通常以 /v1 结尾。",
    },
    {
      key: "api_key",
      label: "API Key",
      type: "secret",
      help: "服务商接口密钥。",
    },
    {
      key: "proxy",
      label: "HTTP 代理",
      type: "text",
      nullable: true,
      placeholder: "http://127.0.0.1:7890",
      help: "留空表示直连。",
    },
  ],
};

export const providerRequestSection: SectionDef = {
  id: "provider-request",
  title: "请求",
  fields: [
    {
      key: "timeout",
      label: "请求超时",
      type: "number",
      ...seconds,
      help: "每次模型请求的最长等待时间，包含响应正文接收；超时后按重试次数设置重新请求。",
    },
    {
      key: "idle_timeout",
      label: "流式空闲超时",
      type: "number",
      ...seconds,
      help: "流式接收期间相邻数据分片的最长间隔；超时即判定连接挂起并自动重试。",
    },
    {
      key: "max_retries",
      label: "失败重试次数",
      type: "number",
      min: 0,
      integer: true,
      help: "首次请求失败后最多重试的次数，默认 10 次（合计最多 11 次请求）；0 表示不重试。用于临时服务错误、限流、连接异常和超时。",
    },
    {
      key: "max_concurrent_requests",
      label: "最大并发请求数",
      type: "number",
      min: 0,
      max: 64,
      integer: true,
      help: "限制同时发往该服务商的在途请求数（0 表示不限）；排队时按「主会话 > 子代理 > 轮内压缩 > 闲时压缩」优先调度，且各会话共享 429 冷却窗口。",
    },
    {
      key: "stream",
      label: "启用 SSE 流式接收",
      type: "toggle",
      help: "流式逐片接收正文与工具参数，防止长推理期间连接因静默被中间网关断开。",
    },
    {
      key: "store_supported",
      label: "请求附带 store: false",
      type: "toggle",
      help: "要求服务端不保存对话记录。接口不认识该参数时请关闭。",
    },
    {
      key: "headers",
      label: "自定义请求头",
      type: "map",
      placeholder: "请求头名称",
      help: "请求模型和拉取模型列表时附带的额外 HTTP 请求头。",
    },
  ],
};

const reasoningField: FieldDef = {
  key: "reasoning_effort",
  label: "思考等级",
  type: "select",
  nullable: true,
  placeholder: "不发送（使用接口默认）",
  options: ["none", "minimal", "low", "medium", "high", "xhigh", "max"].map((value) => ({
    value,
    label: value,
  })),
  help: "只在模型支持时选择。不支持的取值会让请求直接失败，不会自动降级。",
};

export const sessionModelSection: SectionDef = {
  id: "session-model",
  title: "会话模型",
  description: "这个会话回复时首选使用的模型；下方可额外配置配额耗尽或熔断时自动切换的回落模型链。",
  fields: [
    { key: "provider", label: "服务商", type: "provider", placeholder: "选择服务商" },
    {
      key: "name",
      label: "模型名称",
      type: "model",
      help: "列表来自服务商接口；读取失败时可以直接输入。",
    },
    reasoningField,
    {
      key: "max_context_tokens",
      label: "上下文预算",
      type: "number",
      min: 4096,
      integer: true,
      unit: "token",
      help: "不要超过模型的总上下文长度；上下文策略中的触发与目标比例均按该预算计算。",
    },
    {
      key: "modalities",
      label: "支持的输入类型",
      type: "checks",
      options: [
        { value: "text", label: "文本" },
        { value: "image", label: "图片" },
        { value: "audio", label: "音频" },
        { value: "video", label: "视频" },
      ],
      help: "只勾选模型实际支持的类型；收到不支持的媒体时会明确报错。",
    },
  ],
};

export const contextSection: SectionDef = {
  id: "context",
  title: "上下文与缓存策略",
  description:
    "热缓存期严格保持前缀不变以维持高命中率；大工具输出在入库前控长溢写，缓存变冷后再零开销瘦身。",
  fields: [
    {
      key: "trigger_percent",
      label: "压缩触发阈值",
      type: "number",
      min: 20,
      max: 95,
      integer: true,
      unit: "%",
      help: "上下文达到预算的这一比例时触发轮内压缩，默认 80%。",
    },
    {
      key: "target_percent",
      label: "压缩目标比例",
      type: "number",
      min: 10,
      max: 79,
      integer: true,
      unit: "%",
      help: "轮内压缩把旧资料压回预算的这一比例（须低于触发阈值），默认 40%。",
    },
    {
      key: "tool_output_max_chars",
      label: "工具输出入库上限",
      type: "number",
      min: 1000,
      max: 200000,
      integer: true,
      unit: "字符",
      help: "单次工具结果超过该字符数时在写入上下文前保留首尾预览并转存溢写区（模型可按需分段回读），避免事后改写破坏前缀缓存。",
    },
    {
      key: "cache_cold_seconds",
      label: "冷缓存瘦身阈值",
      type: "number",
      min: 0,
      max: 86400,
      integer: true,
      unit: "秒",
      help: "距上次请求超过该秒数视为前缀缓存已冷，自动零模型开销清理旧轮次工具载荷、内联媒体与旧推理文本；填 0 关闭。",
    },
  ],
};

const idleOff = (config: ObjectValue, base: Path) => getAt(config, [...base, "enabled"]) !== true;

export const idleCompactionSection: SectionDef = {
  id: "idle-compaction",
  title: "闲时深度压缩",
  description:
    "会话正常结束并闲置够久时，先完成零开销冷缓存瘦身；若可压缩对话仍超门槛再生成摘要，并保留近期完整对话原文。",
  fields: [
    {
      key: "enabled",
      label: "启用闲时深度压缩",
      type: "toggle",
      help: "仅在上一轮正常结束（非报错/取消）且模型熔断器健康时运行；压缩期间有新消息到达会立即中断并保留原上下文。",
    },
    {
      key: "after_minutes",
      label: "闲置多久后压缩",
      type: "number",
      min: 1,
      max: 10080,
      integer: true,
      unit: "分钟",
      help: "默认 60 分钟；建议明显长于上游前缀缓存保留窗口，避免频繁打断热缓存。",
      hidden: idleOff,
    },
    {
      key: "min_tokens",
      label: "最少可压缩对话量",
      type: "number",
      min: 0,
      integer: true,
      unit: "token",
      help: "扣除系统提示、知识库、工具定义与保留的近期轮次后，剩余对话仍达到该阈值时才调用模型压缩（默认 80000）。",
      hidden: idleOff,
    },
    {
      key: "keep_recent_turns",
      label: "保留近期完整轮次",
      type: "number",
      min: 0,
      max: 20,
      integer: true,
      unit: "轮",
      help: "闲时压缩时原样保留最近 N 轮完整对话，只摘要更早的历史（默认 2 轮；填 0 表示全部并入摘要）。",
      hidden: idleOff,
    },
  ],
};

const compactorOff = (config: ObjectValue, base: Path) => idleOff(config, base.slice(0, -1));
const ownCompactorOff = (config: ObjectValue, base: Path) =>
  compactorOff(config, base) || !getAt(config, [...base, "provider"]);

export const compactionModelSection: SectionDef = {
  id: "compaction-model",
  title: "压缩模型",
  description: "生成闲时压缩摘要的模型；留空时沿用会话模型链并自动关闭思考等级，建议选用独立配额或轻量模型且不要开启高思考等级。",
  fields: [
    {
      key: "provider",
      label: "服务商",
      type: "provider",
      emptyLabel: "沿用会话模型链（无思考）",
      help: "选择“沿用会话模型链”时自动剥离 reasoning_effort。",
      hidden: compactorOff,
    },
    { key: "name", label: "模型名称", type: "model", hidden: ownCompactorOff },
    { ...reasoningField, hidden: ownCompactorOff },
    {
      key: "max_context_tokens",
      label: "上下文窗口",
      type: "number",
      min: 4096,
      integer: true,
      unit: "token",
      help: "压缩模型的总上下文长度；待摘要内容超出时按完整消息条目分片。",
      hidden: ownCompactorOff,
    },
  ],
};

const ownSubagentModelOff = (config: ObjectValue, base: Path) =>
  !getAt(config, [...base, "provider"]);

export const subagentSection: SectionDef = {
  id: "subagent",
  title: "子代理调度",
  description: "控制该会话下后台子代理与多阶段 DAG 工作流的默认并发额度与运行预算，保存后立即生效。",
  fields: [
    {
      key: "max_active",
      label: "单会话并行子代理上限",
      type: "number",
      min: 1,
      max: 16,
      integer: true,
      help: "该会话允许同时在后台运行的子代理数量上限；超出后自动排队等待空闲槽位。",
    },
    {
      key: "default_max_steps",
      label: "默认最大步数",
      type: "number",
      min: 5,
      max: 60,
      integer: true,
      help: "派发子代理未显式指定 max_steps 时的默认步数上限。",
    },
    {
      key: "default_timeout_seconds",
      label: "默认超时时限",
      type: "number",
      min: 30,
      max: 3600,
      unit: "秒",
      help: "派发子代理未显式指定 timeout_seconds 时的默认超时上限；临近超时会自动进入无工具收尾阶段。",
    },
    {
      key: "stall_notice_seconds",
      label: "静默停滞告警阈值",
      type: "number",
      min: 0,
      max: 3600,
      unit: "秒",
      help: "流式输出或工具调用连续无进展超过该时间时提醒主会话；填 0 关闭停滞告警。",
    },
  ],
};

export const subagentModelSection: SectionDef = {
  id: "subagent-model",
  title: "子代理模型",
  description: "可选为后台子代理单独指定模型与思考等级；留空则继承当前会话模型。",
  fields: [
    {
      key: "provider",
      label: "服务商",
      type: "provider",
      emptyLabel: "沿用会话模型",
      help: "留空时与主会话使用同一模型；可为高频后台任务选择更经济或更专长的模型。",
    },
    { key: "name", label: "模型名称", type: "model", hidden: ownSubagentModelOff },
    { ...reasoningField, hidden: ownSubagentModelOff },
    {
      key: "max_context_tokens",
      label: "上下文预算",
      type: "number",
      min: 4096,
      integer: true,
      unit: "token",
      help: "子代理独立上下文长度预算；按当前会话上下文触发阈值自动轮内压缩。",
      hidden: ownSubagentModelOff,
    },
  ],
};

export const wakeSection: SectionDef = {
  id: "wake",
  title: "唤醒",
  fields: [
    {
      key: "keywords",
      label: "唤醒关键词",
      type: "tags",
      placeholder: "输入关键词后按回车",
      help: "消息包含任一关键词时唤醒。@机器人、回复机器人的消息总会唤醒。",
      hidden: (_config, base) => base[0] === "private",
    },
  ],
};

export const limitsSection: SectionDef = {
  id: "limits",
  title: "跨会话与 @全体",
  fields: [
    {
      key: "allow_at_all",
      label: "允许 @全体成员",
      type: "toggle",
      help: "仍受 QQ 平台的次数限制。",
      hidden: (_config, base) => base[0] === "private",
    },
    {
      key: "cross_private",
      label: "允许私聊其他用户",
      type: "toggle",
      help: "开启后，Agent 可以向当前会话以外的 QQ 用户发私聊。",
    },
    {
      key: "cross_groups",
      label: "可操作的其他群",
      type: "tags",
      placeholder: "输入群号后按回车",
      help: "默认只作用于当前会话。列出的群可作为发送消息和已开放操作的目标。",
    },
  ],
};

export const promptsSection: SectionDef = {
  id: "prompts",
  title: "提示词与知识库",
  description: "当前会话使用的人格提示词和知识库文件（相对配置目录的路径）。",
  fields: [
    {
      key: "persona_file",
      label: "人格文件",
      type: "select",
      editable: true,
      options: [],
      placeholder: "persona.md",
      help: "决定当前会话的角色设定与说话方式，留空无法保存。",
    },
    {
      key: "knowledge_files",
      label: "知识库文件",
      type: "tags",
      placeholder: "输入或选择知识库文件后按回车",
      help: "作为背景资料提供给当前会话，按顺序注入；不进入系统指令。",
    },
  ],
};

export const mcpConnectionSection: SectionDef = {
  id: "mcp-connection",
  title: "连接",
  description: "MCP 服务的所有设置都在重启 Harness 后生效。",
  fields: [
    {
      key: "transport",
      label: "传输方式",
      type: "segmented",
      options: [
        { value: "streamable_http", label: "Streamable HTTP" },
        { value: "stdio", label: "stdio" },
      ],
    },
    {
      key: "url",
      label: "服务地址",
      type: "text",
      placeholder: "https://example.com/mcp",
      hidden: (config, base) => transport(config, base) !== "streamable_http",
    },
    {
      key: "command",
      label: "启动命令",
      type: "text",
      placeholder: "npx",
      help: "本地 MCP 进程的启动命令（如 npx、uvx、node）。",
      hidden: (config, base) => transport(config, base) !== "stdio",
    },
    {
      key: "args",
      label: "命令参数",
      type: "tags",
      placeholder: "输入一个参数后按回车",
      help: "每项作为一个独立参数传入。",
      hidden: (config, base) => transport(config, base) !== "stdio",
    },
    {
      key: "timeout",
      label: "调用超时",
      type: "number",
      ...seconds,
      help: "单次工具调用的最长等待时间。",
    },
    {
      key: "defer_threshold",
      label: "工具按需懒加载阈值",
      type: "number",
      min: 0,
      max: 200,
      integer: true,
      help: "该服务暴露的工具数超过此值时自动改为按需搜索加载（qq__search_tools），避免占用每轮提示词预算；0 表示全部常驻。",
    },
    {
      key: "eager_tools",
      label: "常驻可见工具",
      type: "tags",
      placeholder: "输入工具原名后按回车",
      help: "触发懒加载时仍保持常驻暴露的高频工具名称（如 firecrawl_scrape）。",
    },
  ],
};

export const mcpSecretsSection: SectionDef = {
  id: "mcp-secrets",
  title: "认证与环境",
  fields: [
    {
      key: "headers",
      label: "HTTP 请求头",
      type: "map",
      help: "连接远端 MCP 服务时附带的 HTTP 请求头（如 Authorization）。",
      hidden: (config, base) => transport(config, base) !== "streamable_http",
    },
    {
      key: "env",
      label: "环境变量",
      type: "map",
      help: "传给本地 MCP 子进程的环境变量。",
      hidden: (config, base) => transport(config, base) !== "stdio",
    },
  ],
};

export const imageConnectionSection: SectionDef = {
  id: "image-connection",
  title: "生图接口与模型",
  description:
    "配置多协议图像生成接口（支持文生图与图生图），保存后立即生效。",
  fields: [
    {
      key: "enabled",
      label: "启用图像生成",
      type: "toggle",
      help: "启用并选好模型后，在会话的「能力权限」中开放「生成图片」即可使用。",
    },
    {
      key: "protocol",
      label: "接口协议",
      type: "select",
      options: [
        {
          value: "openai_images",
          label: "OpenAI Images（/images/generations & /edits，含 CPA GPT/Grok）",
        },
        {
          value: "chat_completions",
          label: "Chat Completions（/chat/completions，含 CPA Gemini / OpenRouter）",
        },
        {
          value: "responses",
          label: "OpenAI Responses（/responses 内置生图工具）",
        },
        {
          value: "gemini",
          label: "Google Gemini 原生（:generateContent，含 CPA /v1beta）",
        },
        {
          value: "xai_images",
          label: "xAI Images（JSON /images/edits，Grok Imagine 直连）",
        },
        {
          value: "ark_images",
          label: "火山方舟 Ark（/api/v3/images/generations，Seedream）",
        },
        {
          value: "dashscope",
          label: "阿里百炼 DashScope（原生 multimodal-generation）",
        },
      ],
      help: "按生图服务商或代理实际支持的接口协议选择；切换并保存后自动刷新模型列表。",
    },
    {
      key: "base_url",
      label: "接口地址",
      type: "text",
      placeholder: "https://api.openai.com/v1",
      help: "生图接口根地址；仅填域名时按协议自动补齐默认路径（/v1、/v1beta、/api/v3 或 /api/v1）。",
    },
    {
      key: "api_key",
      label: "API Key",
      type: "secret",
      help: "生图服务商接口密钥；Gemini 原生协议默认使用 x-goog-api-key，其余协议使用 Bearer 鉴权。",
    },
    {
      key: "model",
      label: "模型名称",
      type: "model",
      help: "列表来自生图接口；读取失败或接口不提供模型列表时可直接输入。",
    },
    {
      key: "proxy",
      label: "HTTP 代理",
      type: "text",
      nullable: true,
      placeholder: "http://127.0.0.1:7890",
      help: "留空表示直连。",
    },
  ],
};

export const imageRequestSection: SectionDef = {
  id: "image-request",
  title: "请求与重试",
  fields: [
    {
      key: "timeout",
      label: "请求超时",
      type: "number",
      ...seconds,
      help: "每次生图请求的最长等待时间；超时后按重试次数设置重新请求。",
    },
    {
      key: "max_retries",
      label: "失败重试次数",
      type: "number",
      min: 0,
      integer: true,
      help: "首次请求失败后最多重试的次数，默认 3 次；0 表示不重试。",
    },
    {
      key: "headers",
      label: "自定义请求头",
      type: "map",
      placeholder: "请求头名称",
      help: "请求生图接口时附带的额外 HTTP 请求头。",
    },
  ],
};

export const workspaceSection: SectionDef = {
  id: "workspace",
  title: "目录与限制",
  description: "持久化共享工作区与本地子进程执行限制；预算与超时保存后立即生效，目录与并发数修改后需重启生效。",
  fields: [
    {
      key: "root",
      label: "工作区目录",
      type: "text",
      restart: true,
      placeholder: "./workspace",
      help: "持久化工作区路径（不能与配置目录重叠）。容器部署建议挂载独立宿主机目录到 /workspace。",
    },
    {
      key: "max_bytes",
      label: "空间预算上限",
      type: "bytes",
      bytes: "decimal",
      min: 1_000_000,
      integer: true,
      help: "工作区软容量上限；超出后暂停新写入与命令执行，文件读取与清理不受影响。",
    },
    {
      key: "command_timeout",
      label: "单次命令时限",
      type: "number",
      ...seconds,
      help: "单次子进程执行的最长等待时间；超时会终止进程树，已写入工作区的文件保留。",
    },
    {
      key: "output_limit",
      label: "输出预览上限",
      type: "bytes",
      bytes: "binary",
      min: 1,
      integer: true,
      help: "单次命令直接返回给模型的输出上限；超出时保留首尾摘要并将完整日志写入 .outputs/。",
    },
    {
      key: "transfer_max_bytes",
      label: "单次文件读写上限",
      type: "bytes",
      bytes: "decimal",
      min: 1,
      integer: true,
      help: "单次读写文件或保存媒体到工作区的大小上限。",
    },
    {
      key: "concurrent_executions",
      label: "并发命令数",
      type: "number",
      min: 1,
      max: 16,
      integer: true,
      restart: true,
      help: "允许同时运行的命令子进程上限；不同会话可并行执行命令。",
    },
    {
      key: "max_pending_operations",
      label: "排队操作上限",
      type: "number",
      min: 1,
      integer: true,
      help: "并发繁忙时允许排队等待的命令数量上限。",
    },
  ],
};

export function defaultPolicy(): ObjectValue {
  return {
    categories: {
      messages: true,
      members: true,
    },
    tools: {},
    parameters: {},
    allow_at_all: false,
    cross_groups: [],
    cross_private: false,
  };
}
export function defaultSessionModel(): ObjectValue {
  return {
    provider: "",
    name: "",
    reasoning_effort: null,
    max_context_tokens: 128000,
    modalities: ["text", "image"],
  };
}
export function defaultModelChoice(): ObjectValue {
  return {
    provider: "",
    name: "",
    reasoning_effort: null,
    max_context_tokens: 128000,
  };
}
export function defaultIdleCompaction(): ObjectValue {
  return {
    enabled: false,
    after_minutes: 60,
    min_tokens: 80000,
    keep_recent_turns: 2,
    model: defaultModelChoice(),
    fallback_models: [],
  };
}
export function defaultContext(): ObjectValue {
  return {
    trigger_percent: 80,
    target_percent: 40,
    tool_output_max_chars: 6000,
    cache_cold_seconds: 300,
    idle_compaction: defaultIdleCompaction(),
  };
}
export function defaultSubagent(): ObjectValue {
  return {
    max_active: 4,
    default_max_steps: 30,
    default_timeout_seconds: 900,
    stall_notice_seconds: 180,
    model: defaultModelChoice(),
    fallback_models: [],
  };
}
export function defaultConversation(): ObjectValue {
  return {
    enabled: false,
    keywords: [],
    persona_file: "persona.md",
    knowledge_files: [],
    model: defaultSessionModel(),
    fallback_models: [],
    context: defaultContext(),
    subagent: defaultSubagent(),
    policy: defaultPolicy(),
  };
}
export function defaultProvider(): ObjectValue {
  return {
    protocol: "responses",
    base_url: "https://api.openai.com/v1",
    api_key: "",
    headers: {},
    timeout: 600,
    idle_timeout: 120,
    max_retries: 10,
    max_concurrent_requests: 0,
    stream: true,
    proxy: null,
    store_supported: true,
  };
}
export function defaultMcp(): ObjectValue {
  return {
    enabled: false,
    transport: "streamable_http",
    url: "",
    command: "",
    args: [],
    env: {},
    headers: {},
    timeout: 300,
    defer_threshold: 12,
    eager_tools: [],
  };
}

/** 私聊和各群在配置中的路径与内容；私聊所有对象共用一套。 */
export function conversationEntries(config: ObjectValue): [Path, ObjectValue][] {
  return [
    [["private"], object(config.private)],
    ...Object.entries(object(config.groups)).map(
      ([id, value]) => [["groups", id], object(value)] as [Path, ObjectValue],
    ),
  ];
}

export interface FieldInstance {
  field: FieldDef;
  path: Path;
  section: SectionDef;
  /** 字段所在页面，用于搜索跳转和错误定位。 */
  route: string;
}
const enc = encodeURIComponent;
export function fieldInstances(config: ObjectValue, includeHidden = false): FieldInstance[] {
  const output: FieldInstance[] = [];
  const add = (section: SectionDef, base: Path, route: string) =>
    section.fields.forEach((field) => {
      if (includeHidden || !field.hidden?.(config, base))
        output.push({ field, path: [...base, field.key], section, route });
    });
  add(napcatSection, ["napcat"], "/settings/napcat");
  add(runtimeSection, ["runtime"], "/settings/runtime");
  add(serverSection, ["server"], "/settings/server");
  add(workspaceSection, ["workspace"], "/workspace/settings");
  add(imageConnectionSection, ["image"], "/tools/image");
  add(imageRequestSection, ["image"], "/tools/image");
  for (const id of Object.keys(object(config.providers))) {
    const route = "/providers/" + enc(id);
    add(providerApiSection, ["providers", id], route);
    add(providerRequestSection, ["providers", id], route);
  }
  for (const id of Object.keys(object(config.mcp))) {
    const route = "/tools/mcp/" + enc(id);
    add(mcpConnectionSection, ["mcp", id], route);
    add(mcpSecretsSection, ["mcp", id], route);
  }
  const conversations: [Path, string][] = [
    [["private"], "/conversations/private"],
    ...Object.keys(object(config.groups)).map(
      (id) => [["groups", id], "/conversations/group/" + enc(id)] as [Path, string],
    ),
  ];
  for (const [base, route] of conversations) {
    add(wakeSection, base, route);
    add(limitsSection, [...base, "policy"], route);
    add(promptsSection, base, route);
    add(sessionModelSection, [...base, "model"], route);
    add(contextSection, [...base, "context"], route);
    add(idleCompactionSection, [...base, "context", "idle_compaction"], route);
    add(compactionModelSection, [...base, "context", "idle_compaction", "model"], route);
    add(subagentSection, [...base, "subagent"], route);
    add(subagentModelSection, [...base, "subagent", "model"], route);
  }
  return output;
}

/** 配置路径对应的页面；用于错误提示和保存记录的跳转。 */
export function routeForPath(path: Path): string {
  const [head, id] = path;
  if (head === "groups" && id !== undefined) return "/conversations/group/" + enc(String(id));
  if (head === "private") return "/conversations/private";
  if (head === "providers" && id !== undefined) return "/providers/" + enc(String(id));
  if (head === "image") return "/tools/image";
  if (head === "mcp" && id !== undefined) return "/tools/mcp/" + enc(String(id));
  if (head === "workspace") return "/workspace/settings";
  if (head === "napcat") return "/settings/napcat";
  if (head === "runtime") return "/settings/runtime";
  if (head === "server") return "/settings/server";
  return "/settings/config-file";
}

export function fieldId(path: Path): string {
  return "field-" + path.map((part) => enc(String(part))).join("--");
}

const conversationParts: Record<string, string> = {
  enabled: "启用",
  persona_file: "人格文件",
  knowledge_files: "知识库文件",
  categories: "能力权限",
  tools: "工具权限",
  parameters: "参数限制",
  model: "会话模型",
  fallback_models: "回落模型链",
  context: "上下文与压缩",
  idle_compaction: "闲时深度压缩",
  subagent: "子代理",
  headers: "自定义请求头",
  env: "环境变量",
};
const fallbackFieldNames: Record<string, string> = {
  provider: "服务商",
  name: "模型名称",
  reasoning_effort: "思考等级",
  max_context_tokens: "上下文预算",
};

function scoped(prefix: string, rest: Path, name: string | undefined) {
  // 识别三处回落模型链元素路径（会话 / 闲时压缩 / 子代理），展示精确顺位与字段名。
  const fbIndex = rest.indexOf("fallback_models");
  if (fbIndex >= 0) {
    const scopeName =
      fbIndex === 0
        ? "回落模型链"
        : rest[0] === "context" && rest[1] === "idle_compaction"
          ? "闲时压缩回落链"
          : rest[0] === "subagent"
            ? "子代理回落链"
            : "回落模型链";
    const slot = rest[fbIndex + 1];
    const leaf = rest[fbIndex + 2];
    const slotNum = typeof slot === "number" || /^\d+$/.test(String(slot ?? "")) ? Number(slot) + 1 : null;
    const leafLabel = typeof leaf === "string" ? (fallbackFieldNames[leaf] ?? leaf) : "";
    return [prefix, scopeName, slotNum !== null ? `第 ${slotNum} 顺位` : "", leafLabel]
      .filter(Boolean)
      .join(" · ");
  }
  // 会话模型、压缩模型与子代理模型的字段同名，带上所属部分以便区分。
  const part =
    rest[0] === "model"
      ? "会话模型"
      : rest[0] === "context" && rest[1] === "idle_compaction" && rest[2] === "model"
        ? "压缩模型"
        : rest[0] === "context" && rest[1] === "idle_compaction"
          ? "闲时压缩"
          : rest[0] === "context"
            ? "上下文策略"
            : rest[0] === "subagent" && rest[1] === "model"
              ? "子代理模型"
              : rest[0] === "subagent"
                ? "子代理"
                : "";
  if (name) return prefix + (part ? " · " + part : "") + " · " + name;
  const key = String(rest[0] === "policy" ? (rest[1] ?? "") : (rest[0] ?? ""));
  return conversationParts[key] ? prefix + " · " + conversationParts[key] : prefix;
}

/** 保存记录与错误提示中显示的字段名，带上所属会话或连接。 */
export function fieldLabel(config: ObjectValue, path: Path): string {
  const key = path.join("\u0000");
  const name = fieldInstances(config, true).find((item) => item.path.join("\u0000") === key)
    ?.field.label;
  const [head, id] = path;
  if (head === "groups") return scoped("群 " + id, path.slice(2), name);
  if (head === "private") return scoped("私聊", path.slice(1), name);
  if (head === "providers") return scoped("服务商 " + id, path.slice(2), name);
  if (head === "image") return scoped("图像生成", path.slice(1), name);
  if (head === "workspace") return name ? "工作区 · " + name : "工作区";
  if (head === "mcp") return scoped("MCP " + id, path.slice(2), name);
  if (name) return name;
  return path.join(".");
}

function limit(field: FieldDef, value: number) {
  return field.type === "bytes" ? formatBytes(value, field.bytes) : String(value);
}

export function validateClient(config: ObjectValue): { path: Path; message: string }[] {
  const errors: { path: Path; message: string }[] = [];
  for (const { field, path } of fieldInstances(config, true)) {
    if (field.type !== "number" && field.type !== "bytes") continue;
    const value: Json | undefined = getAt(config, path);
    if (value === null && field.nullable) continue;
    let message = "";
    if (typeof value !== "number" || !Number.isFinite(value)) message = "请填写数字";
    else if (field.integer && !Number.isInteger(value)) message = "须为整数";
    else if (field.gt !== undefined && value <= field.gt)
      message = "须大于 " + limit(field, field.gt);
    else if (field.min !== undefined && value < field.min)
      message = "最小为 " + limit(field, field.min);
    else if (field.max !== undefined && value > field.max)
      message = "最大为 " + limit(field, field.max);
    if (message) errors.push({ path, message });
  }
  const wsRoot = getAt(config, ["workspace", "root"]);
  if (wsRoot !== undefined && (typeof wsRoot !== "string" || !wsRoot.trim()))
    errors.push({ path: ["workspace", "root"], message: "请填写工作区目录" });
  const policies: [Path, Json | undefined][] = [
    [["private", "policy"], object(config.private).policy],
    ...Object.entries(object(config.groups)).map(
      ([id, value]) => [["groups", id, "policy"], object(value).policy] as [Path, Json | undefined],
    ),
  ];
  for (const [base, policy] of policies)
    for (const [tool, rules] of Object.entries(object(object(policy).parameters)))
      for (const [parameter, raw] of Object.entries(object(rules))) {
        const rule = object(raw);
        const path = [...base, "parameters", tool, parameter];
        if (
          typeof rule.minimum === "number" &&
          typeof rule.maximum === "number" &&
          rule.minimum > rule.maximum
        )
          errors.push({ path: [...path, "maximum"], message: "最大值不能小于最小值" });
        const length = rule.max_length;
        if (
          length !== undefined &&
          length !== null &&
          (typeof length !== "number" || !Number.isInteger(length) || length < 0)
        )
          errors.push({ path: [...path, "max_length"], message: "最大长度须为不小于 0 的整数" });
      }
  const providers = object(config.providers);
  for (const [base, conversation] of conversationEntries(config)) {
    const ctx = object(conversation.context);
    if (
      typeof ctx.trigger_percent === "number" &&
      typeof ctx.target_percent === "number" &&
      ctx.target_percent >= ctx.trigger_percent
    ) {
      errors.push({
        path: [...base, "context", "target_percent"],
        message: "压缩目标比例必须低于触发阈值",
      });
    }
    for (const part of [
      ["model"],
      ["context", "idle_compaction", "model"],
      ["subagent", "model"],
    ]) {
      const provider = getAt(conversation, [...part, "provider"]);
      if (typeof provider === "string" && provider && !Object.hasOwn(providers, provider))
        errors.push({ path: [...base, ...part, "provider"], message: "所选服务商不存在，请重新选择" });
    }
    for (const listPart of [
      ["fallback_models"],
      ["context", "idle_compaction", "fallback_models"],
      ["subagent", "fallback_models"],
    ]) {
      const rawList = getAt(conversation, listPart);
      if (Array.isArray(rawList)) {
        rawList.forEach((item, index) => {
          const entry = object(item);
          const provider = entry.provider;
          if (typeof provider === "string" && provider && !Object.hasOwn(providers, provider)) {
            errors.push({
              path: [...base, ...listPart, index, "provider"],
              message: "所选服务商不存在，请重新选择",
            });
          }
          const maxCtx = entry.max_context_tokens;
          if (
            typeof maxCtx !== "number" ||
            !Number.isFinite(maxCtx) ||
            !Number.isInteger(maxCtx) ||
            maxCtx < 4096
          ) {
            errors.push({
              path: [...base, ...listPart, index, "max_context_tokens"],
              message: "上下文预算须为不小于 4096 的整数",
            });
          }
        });
      }
    }
    const persona = conversation.persona_file;
    if (typeof persona !== "string" || !persona.trim())
      errors.push({ path: [...base, "persona_file"], message: "请选择人格文件" });
    const paths: [Path, Json][] = [
      [[...base, "persona_file"], persona ?? null],
      ...(Array.isArray(conversation.knowledge_files) ? conversation.knowledge_files : []).map(
        (value, index) => [[...base, "knowledge_files", index], value] as [Path, Json],
      ),
    ];
    for (const [path, value] of paths)
      if (
        typeof value === "string" &&
        (value.split("/").includes("..") ||
          value.includes(":") ||
          value.startsWith("/") ||
          value.includes("\\"))
      )
        errors.push({ path, message: "文件必须位于配置目录内" });
  }
  return errors;
}
