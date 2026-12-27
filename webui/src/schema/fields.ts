import { formatBytes } from "../lib/format";
import { getAt, object } from "../lib/types";
import type { Json, ObjectValue, Path } from "../lib/types";

export type FieldType =
  | "text"
  | "textarea"
  | "secret"
  | "number"
  | "duration"
  | "tokens"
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
  description?: string;
  tooltip?: string;
}

export interface PresetOption {
  label: string;
  value: number;
}

export interface OptionalZeroConfig {
  offLabel?: string;
  defaultOn: number;
  /** 开启（非 0）时的最小合法值，例如子代理超时提醒非 0 须 ≥ 30 秒。 */
  minWhenOn?: number;
}

export interface FieldDef {
  key: string;
  label: string;
  type: FieldType;
  /** ≤12 字的高风险平铺短提示，仅用于“不说会踩坑”的字段。 */
  summary?: string;
  /** 完整机制说明与默认值，挂在标签旁 ? 图标按需展开。 */
  tooltip?: string;
  /** 兼容旧调用的说明文案；字段未设置 summary 时回退展示。 */
  help?: string;
  /** 低频调优参数：在 ConfigSection 中自动收纳进默认折叠的“高级设置”区。 */
  advanced?: boolean;
  /** “填 0 关闭/不限”数字字段的显式开关配置。 */
  optionalZero?: OptionalZeroConfig;
  /** duration / tokens 等控件的快捷预设胶囊。 */
  presets?: PresetOption[];
  /** tags：是否按逗号切分（默认 true；如命令参数 args 设为 false）。 */
  splitComma?: boolean;
  /** 字段默认值（用于高级设置折叠头计算非默认摘要胶囊）。 */
  defaultValue?: Json;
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
  /** provider：空值也是有效选择时的说明，例如“沿用会话模型”。 */
  emptyLabel?: string;
  hidden?: (config: ObjectValue, base: Path) => boolean;
}

export interface SectionDef {
  id: string;
  title: string;
  description?: string;
  tooltip?: string;
  /** 整组设置均在重启后生效时标记，避免每行重复堆叠橙色标签。 */
  restart?: boolean;
  fields: FieldDef[];
}

const seconds = { unit: "秒", gt: 0 } as const;
const transport = (config: ObjectValue, base: Path) =>
  getAt(config, [...base, "transport"]);

const contextTokenPresets: PresetOption[] = [
  { label: "128K", value: 128_000 },
  { label: "200K", value: 200_000 },
  { label: "400K", value: 400_000 },
  { label: "1M", value: 1_000_000 },
];

export const reasoningEffortOptions: Option[] = [
  { value: "", label: "默认", tooltip: "不发送 reasoning_effort（使用接口默认）" },
  { value: "none", label: "关", tooltip: "none — 关闭推理" },
  { value: "minimal", label: "极低", tooltip: "minimal — 极低思考等级" },
  { value: "low", label: "低", tooltip: "low — 低思考等级" },
  { value: "medium", label: "中", tooltip: "medium — 中等思考等级" },
  { value: "high", label: "高", tooltip: "high — 高思考等级" },
  { value: "xhigh", label: "极高", tooltip: "xhigh — 极高思考等级" },
  { value: "max", label: "最大", tooltip: "max — 最大思考等级" },
];

export const napcatSection: SectionDef = {
  id: "napcat",
  title: "NapCat 接入",
  restart: true,
  tooltip: "NapCat 通过反向 WebSocket 连接到本服务；本组所有参数修改后需重启 MyBot 生效。",
  fields: [
    {
      key: "token",
      label: "连接密钥",
      type: "secret",
      generate: true,
      restart: true,
      summary: "留空将拒绝所有接入",
      tooltip: "须与 NapCat 反向 WebSocket 中填写的 Token 一致。",
    },
    {
      key: "expected_bot_id",
      label: "机器人 QQ 号",
      type: "text",
      restart: true,
      placeholder: "例如 10001",
      tooltip: "填写后只接受该账号接入；留空则接受任何持有正确密钥的机器人。",
    },
    {
      key: "action_timeout",
      label: "动作超时",
      type: "duration",
      ...seconds,
      restart: true,
      defaultValue: 180,
      presets: [
        { label: "30s", value: 30 },
        { label: "1m", value: 60 },
        { label: "3m", value: 180 },
        { label: "5m", value: 300 },
      ],
    },
    {
      key: "media_timeout",
      label: "媒体读取超时",
      type: "duration",
      ...seconds,
      restart: true,
      advanced: true,
      defaultValue: 180,
      presets: [
        { label: "30s", value: 30 },
        { label: "1m", value: 60 },
        { label: "3m", value: 180 },
        { label: "5m", value: 300 },
      ],
    },
    {
      key: "media_max_bytes",
      label: "媒体大小上限",
      type: "bytes",
      bytes: "decimal",
      gt: 0,
      integer: true,
      restart: true,
      advanced: true,
      defaultValue: 100_000_000,
      tooltip: "单个媒体的读取上限，同时限制单次发送的媒体总量（默认 100 MB）。",
    },
    {
      key: "media_concurrency",
      label: "媒体并发读取数",
      type: "number",
      min: 1,
      integer: true,
      restart: true,
      advanced: true,
      defaultValue: 8,
    },
    {
      key: "proxy",
      label: "媒体读取代理",
      type: "text",
      restart: true,
      advanced: true,
      defaultValue: "",
      placeholder: "http://127.0.0.1:7890",
    },
    {
      key: "allow_private_media_urls",
      label: "允许内网媒体地址",
      type: "toggle",
      restart: true,
      advanced: true,
      defaultValue: false,
      summary: "公网部署建议关闭",
      tooltip: "允许从局域网或本机私有 IP 下载媒体（默认关闭）。",
    },
    {
      key: "event_queue_size",
      label: "接入事件队列",
      type: "number",
      min: 1,
      integer: true,
      restart: true,
      advanced: true,
      defaultValue: 256,
      tooltip: "接入缓冲队列容量（默认 256）；溢出计数显示在概览页。",
    },
  ],
};

export const serverSection: SectionDef = {
  id: "server",
  title: "控制台服务",
  tooltip: "控制台、API 与 NapCat 接入共用此监听地址与端口；地址和端口修改后需重启生效。",
  fields: [
    {
      key: "host",
      label: "监听地址",
      type: "text",
      restart: true,
      defaultValue: "0.0.0.0",
      tooltip: "0.0.0.0 接受所有网卡连接；仅本机访问可填 127.0.0.1。",
    },
    {
      key: "port",
      label: "端口",
      type: "number",
      min: 1,
      max: 65535,
      integer: true,
      restart: true,
      defaultValue: 6055,
    },
    {
      key: "auth_token",
      label: "控制台访问口令",
      type: "secret",
      generate: true,
      summary: "保存立即生效，留空免密",
      tooltip: "打开控制台时所需的解锁口令，不影响 NapCat 连接密钥。",
    },
  ],
};

export const runtimeSection: SectionDef = {
  id: "runtime",
  title: "运行限制",
  tooltip: "控制 Agent 并发、队列与内存预算，不影响模型的生成参数。",
  fields: [
    {
      key: "concurrent_conversations",
      label: "同时处理的会话数",
      type: "number",
      min: 1,
      integer: true,
      restart: true,
      defaultValue: 8,
      tooltip: "不同会话可并行处理；同一会话内的消息始终按顺序执行（默认 8）。",
    },
    {
      key: "max_active_subagents",
      label: "全局并行子代理上限",
      type: "number",
      min: 1,
      max: 128,
      integer: true,
      defaultValue: 24,
      tooltip: "所有会话在后台同时运行的子代理总上限（默认 24）；超出后自动排队调度，不拒收任务。",
    },
    {
      key: "history_count",
      label: "读取历史消息数",
      type: "number",
      min: 0,
      integer: true,
      unit: "条",
      defaultValue: 60,
      optionalZero: { offLabel: "不读取", defaultOn: 60 },
      tooltip: "每轮唤醒从 NapCat 拉取的近期群消息条数（默认 60）。",
    },
    {
      key: "max_pending_conversations",
      label: "排队会话上限",
      type: "number",
      min: 1,
      integer: true,
      advanced: true,
      defaultValue: 100,
      tooltip: "等待调度的会话超过上限后，新唤醒会被丢弃并记录（默认 100）。",
    },
    {
      key: "max_pending_messages",
      label: "单会话排队消息上限",
      type: "number",
      min: 1,
      integer: true,
      advanced: true,
      defaultValue: 200,
      tooltip: "处理期间收到的新唤醒会合并到下一轮，超过上限的被丢弃（默认 200）。",
    },
    {
      key: "activity_limit",
      label: "活动记录条数",
      type: "number",
      min: 1,
      integer: true,
      restart: true,
      advanced: true,
      defaultValue: 500,
    },
    {
      key: "max_retained_sessions",
      label: "保留会话数",
      type: "number",
      min: 1,
      integer: true,
      advanced: true,
      defaultValue: 100,
      tooltip: "超过上限时自动回收最久未活动的空闲会话（默认 100）。",
    },
    {
      key: "max_retained_bytes",
      label: "会话内存预算",
      type: "bytes",
      bytes: "binary",
      min: 1,
      integer: true,
      advanced: true,
      defaultValue: 1_073_741_824,
    },
    {
      key: "config_text_max_bytes",
      label: "配置文本编辑预算",
      type: "bytes",
      bytes: "decimal",
      min: 1,
      integer: true,
      advanced: true,
      defaultValue: 2_000_000,
      tooltip: "人格、知识库与 TOML 编辑器的单文件大小上限（默认 2 MB）。",
    },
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
      defaultValue: "responses",
      options: [
        { value: "responses", label: "Responses" },
        { value: "chat_completions", label: "Chat Completions" },
      ],
    },
    {
      key: "base_url",
      label: "接口地址",
      type: "text",
      placeholder: "https://api.openai.com/v1",
      tooltip: "OpenAI 兼容接口根地址；仅填域名时自动补齐 /v1。",
    },
    {
      key: "api_key",
      label: "API Key",
      type: "secret",
    },
    {
      key: "proxy",
      label: "HTTP 代理",
      type: "text",
      nullable: true,
      placeholder: "http://127.0.0.1:7890",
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
      type: "duration",
      ...seconds,
      defaultValue: 900,
      presets: [
        { label: "1m", value: 60 },
        { label: "5m", value: 300 },
        { label: "15m", value: 900 },
        { label: "30m", value: 1800 },
      ],
      tooltip: "单次模型请求（含响应正文接收）的最长等待时间（默认 15 分钟）；超时后按重试设置重新请求。",
    },
    {
      key: "max_retries",
      label: "失败重试次数",
      type: "number",
      min: 0,
      integer: true,
      unit: "次",
      defaultValue: 6,
      optionalZero: { offLabel: "不重试", defaultOn: 6 },
      tooltip: "首次失败后的最大重试次数（默认 6 次），用于临时错误、限流、断连与超时。",
    },
    {
      key: "quota_cooldown_seconds",
      label: "配额耗尽冷却时长",
      type: "duration",
      ...seconds,
      max: 604800,
      defaultValue: 10800,
      presets: [
        { label: "10m", value: 600 },
        { label: "1h", value: 3600 },
        { label: "3h", value: 10800 },
        { label: "6h", value: 21600 },
        { label: "24h", value: 86400 },
      ],
      tooltip:
        "配额耗尽或 HTTP 402 且上游未返回 Retry-After 时的默认路由冷却时长（默认 3 小时）；仅冷却报错模型，期间自动切换备用模型。",
    },
    {
      key: "idle_timeout",
      label: "流式空闲超时",
      type: "duration",
      ...seconds,
      advanced: true,
      defaultValue: 300,
      presets: [
        { label: "1m", value: 60 },
        { label: "3m", value: 180 },
        { label: "5m", value: 300 },
        { label: "10m", value: 600 },
      ],
      tooltip: "流式接收期间相邻数据分片的最长静默间隔（默认 5 分钟）；超时判定连接挂起并自动重试。",
    },
    {
      key: "max_concurrent_requests",
      label: "最大并发请求数",
      type: "number",
      min: 0,
      max: 256,
      integer: true,
      advanced: true,
      defaultValue: 0,
      optionalZero: { offLabel: "不限", defaultOn: 8 },
      tooltip: "限制同时发往该服务商的在途请求数；各会话共享 429 冷却窗口。",
    },
    {
      key: "stream",
      label: "启用 SSE 流式接收",
      type: "toggle",
      advanced: true,
      defaultValue: true,
      tooltip: "流式逐片接收正文与工具参数，防止长推理期间连接因静默被中间网关断开（默认开启）。",
    },
    {
      key: "store_supported",
      label: "禁止服务端留存",
      type: "toggle",
      advanced: true,
      defaultValue: true,
      summary: "接口不识别该参数时关闭",
      tooltip: "开启后在请求中附带 store: false，要求服务端不留存对话记录（默认开启）。",
    },
    {
      key: "headers",
      label: "自定义请求头",
      type: "map",
      advanced: true,
      defaultValue: {},
      placeholder: "请求头名称",
      tooltip: "请求模型与拉取模型列表时附带的额外 HTTP 请求头。",
    },
  ],
};

const reasoningField: FieldDef = {
  key: "reasoning_effort",
  label: "思考等级",
  type: "segmented",
  nullable: true,
  options: reasoningEffortOptions,
  summary: "不支持的取值会直接报错",
  tooltip: "仅在模型支持时选择；不支持的取值会直接失败且不会降级。选「默认」则不发送该参数。",
};

export const sessionModelSection: SectionDef = {
  id: "session-model",
  title: "会话模型",
  tooltip: "该会话回复时首选的模型；下方可配置配额耗尽或熔断时自动切换的回落模型链。",
  fields: [
    { key: "provider", label: "服务商", type: "provider", placeholder: "选择服务商" },
    { key: "name", label: "模型名称", type: "model" },
    reasoningField,
    {
      key: "max_context_tokens",
      label: "上下文预算",
      type: "tokens",
      min: 4096,
      integer: true,
      unit: "token",
      defaultValue: 400_000,
      presets: contextTokenPresets,
      tooltip: "请勿超过模型的实际总上下文长度；达到压缩触发比例时自动触发轮内摘要压缩（默认 400K）。",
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
        { value: "file", label: "文件" },
      ],
      summary: "仅勾选模型真实支持的类型",
      tooltip: "收到未勾选类型的媒体时会明确报错，避免上游接口拒收。",
    },
  ],
};

export const contextSection: SectionDef = {
  id: "context",
  title: "上下文与缓存策略",
  tooltip: "配置热前缀压缩、缓存临期预压缩、大工具输出溢写上限与冷缓存无损瘦身门槛。",
  fields: [
    {
      key: "trigger_percent",
      label: "压缩触发比例",
      type: "number",
      min: 20,
      max: 95,
      integer: true,
      unit: "%",
      defaultValue: 80,
      tooltip: "上下文用量达到预算的该百分比时自动触发轮内摘要压缩（默认 80%）。",
    },
    {
      key: "target_percent",
      label: "压缩目标比例",
      type: "number",
      min: 10,
      max: 79,
      integer: true,
      unit: "%",
      defaultValue: 35,
      tooltip: "轮内摘要压缩后尽量保留到预算的该百分比以下，须小于触发比例（默认 35%）。",
    },
    {
      key: "prune_relief_percent",
      label: "瘦身免压缩回落线",
      type: "number",
      min: 10,
      max: 94,
      integer: true,
      unit: "%",
      defaultValue: 45,
      tooltip: "触及压缩前仅当无损瘦身能压回该比例以下时才免去摘要；否则保留热前缀直接压缩（默认 45%）。",
    },
    {
      key: "pre_expiry_compact_seconds",
      label: "缓存临期预压缩等待",
      type: "duration",
      min: 0,
      max: 86400,
      integer: true,
      unit: "秒",
      defaultValue: 2700,
      optionalZero: { offLabel: "关闭", defaultOn: 2700 },
      presets: [
        { label: "15m", value: 900 },
        { label: "30m", value: 1800 },
        { label: "45m", value: 2700 },
        { label: "2h", value: 7200 },
      ],
      tooltip: "会话空闲达该时长且上下文占比超临期触发比例时，趁热缓存未过期自动预压缩；新消息到达立即取消并重置计时（默认 45 分钟）。",
    },
    {
      key: "pre_expiry_compact_percent",
      label: "临期预压缩触发比例",
      type: "number",
      min: 10,
      max: 94,
      integer: true,
      unit: "%",
      defaultValue: 60,
      tooltip: "仅当空闲会话上下文达到预算的该比例时才调度临期预压缩（默认 60%）。",
    },
    {
      key: "in_prefix_compaction",
      label: "启用热前缀压缩",
      type: "toggle",
      advanced: true,
      defaultValue: true,
      tooltip: "压缩时优先复用当前热前缀、工具表与 Session-Id 生成摘要以命中上游缓存，失败或溢出时自动回落分块摘要（默认开启）。",
    },
    {
      key: "pre_expiry_keep_recent_turns",
      label: "临期预压缩保留轮次",
      type: "number",
      min: 0,
      max: 10,
      integer: true,
      unit: "轮",
      advanced: true,
      defaultValue: 1,
      tooltip: "临期预压缩时原样保留最近已完成轮次的数量，确保后续追问衔接自然（默认 1 轮）。",
    },
    {
      key: "tool_output_max_chars",
      label: "工具输出入库上限",
      type: "tokens",
      min: 1000,
      max: 1_000_000,
      integer: true,
      unit: "字符",
      advanced: true,
      defaultValue: 100_000,
      presets: [
        { label: "20K", value: 20_000 },
        { label: "50K", value: 50_000 },
        { label: "100K", value: 100_000 },
        { label: "200K", value: 200_000 },
      ],
      tooltip: "单次工具结果超过该字符数时在入库前保留首尾预览并转存溢写区（默认 100K，模型可按需分段回读），避免事后改写破坏前缀缓存。",
    },
    {
      key: "cache_cold_seconds",
      label: "冷缓存瘦身阈值",
      type: "duration",
      min: 0,
      max: 86400,
      integer: true,
      unit: "秒",
      advanced: true,
      defaultValue: 7200,
      optionalZero: { offLabel: "关闭", defaultOn: 7200 },
      presets: [
        { label: "30m", value: 1800 },
        { label: "1h", value: 3600 },
        { label: "2h", value: 7200 },
        { label: "6h", value: 21600 },
      ],
      tooltip: "距上次请求超过该时长且上下文占比超 40% 时，允许执行零模型开销冷缓存瘦身（默认 2 小时）。",
    },
    {
      key: "cold_trim_min_savings_percent",
      label: "冷瘦身最小节省比例",
      type: "number",
      min: 0,
      max: 90,
      integer: true,
      unit: "%",
      advanced: true,
      defaultValue: 20,
      optionalZero: { offLabel: "不限", defaultOn: 20 },
      tooltip: "单次冷瘦身预计节省比例低于该值时跳过改写，避免为少量收益打碎前缀缓存（默认 20%）。",
    },
    {
      key: "cold_trim_min_savings_tokens",
      label: "冷瘦身最小节省量",
      type: "tokens",
      min: 0,
      max: 500_000,
      integer: true,
      unit: "token",
      advanced: true,
      defaultValue: 30_000,
      optionalZero: { offLabel: "不限", defaultOn: 30_000 },
      presets: [
        { label: "10K", value: 10_000 },
        { label: "30K", value: 30_000 },
        { label: "50K", value: 50_000 },
        { label: "100K", value: 100_000 },
      ],
      tooltip: "单次冷瘦身预计节省 token 低于该值时跳过改写，小窗口模型自动按预算 25% 封顶（默认 30K）。",
    },
  ],
};

const ownSubagentModelOff = (config: ObjectValue, base: Path) =>
  !getAt(config, [...base, "provider"]);

export const subagentSection: SectionDef = {
  id: "subagent",
  title: "子代理调度",
  tooltip: "控制该会话后台子代理的能力说明、并发额度、嵌套深度与默认提醒预算，保存后立即生效。",
  fields: [
    {
      key: "capability_note",
      label: "能力说明",
      type: "textarea",
      defaultValue: "",
      placeholder: "例如：独立工程模型，擅长架构设计、多文件编程、脚本排错与自动化测试；输入支持文本与图片。",
      tooltip: "静态注入主会话系统提示，让主代理准确了解后台子代理的工程强项、工具专长与边界，不影响前缀缓存。",
    },
    {
      key: "max_active",
      label: "单会话并行子代理上限",
      type: "number",
      min: 1,
      max: 32,
      integer: true,
      defaultValue: 8,
      tooltip: "单会话允许同时在后台运行的子代理上限（默认 8），超出后自动排队。",
    },
    {
      key: "max_depth",
      label: "最大嵌套深度",
      type: "number",
      min: 0,
      max: 5,
      integer: true,
      unit: "层",
      defaultValue: 2,
      optionalZero: { offLabel: "禁止嵌套", defaultOn: 2 },
      tooltip: "允许子代理继续派生下级子代理的最大层级（默认 2 层）。",
    },
    {
      key: "default_max_steps",
      label: "默认步数提醒",
      type: "number",
      min: 0,
      max: 10000,
      integer: true,
      unit: "步",
      defaultValue: 80,
      optionalZero: { offLabel: "关闭", defaultOn: 80 },
      summary: "仅提醒主控，不强制终止",
      tooltip: "派发或续跑子代理未显式指定步数时的提醒阈值（默认 80 步）。",
    },
    {
      key: "default_timeout_seconds",
      label: "默认超时提醒",
      type: "duration",
      min: 0,
      max: 86400,
      unit: "秒",
      defaultValue: 1800,
      optionalZero: { offLabel: "关闭", defaultOn: 1800, minWhenOn: 30 },
      presets: [
        { label: "5m", value: 300 },
        { label: "15m", value: 900 },
        { label: "30m", value: 1800 },
        { label: "1h", value: 3600 },
      ],
      summary: "仅提醒，开启须≥30秒",
      tooltip: "派发子代理未显式指定 timeout_seconds 时的提醒阈值（默认 30 分钟），到达后仅提醒主控而不终止。",
    },
    {
      key: "inherit_session_fallbacks",
      label: "追加主会话回落链",
      type: "toggle",
      advanced: true,
      defaultValue: false,
      tooltip: "配置了独立子代理模型后，是否在子代理专属回落链耗尽时继续回落到主会话的备用模型（默认关闭，避免工程子代理落回聊天模型）。",
    },
  ],
};

export const subagentModelSection: SectionDef = {
  id: "subagent-model",
  title: "子代理模型",
  tooltip: "可选为后台子代理单独指定模型、思考等级与输入模态；留空则沿用当前会话模型。",
  fields: [
    {
      key: "provider",
      label: "服务商",
      type: "provider",
      emptyLabel: "沿用会话模型",
      tooltip: "留空时与主会话使用同一模型；可为高频后台任务选择更经济或更专长的模型。",
    },
    { key: "name", label: "模型名称", type: "model", hidden: ownSubagentModelOff },
    { ...reasoningField, hidden: ownSubagentModelOff },
    {
      key: "max_context_tokens",
      label: "上下文预算",
      type: "tokens",
      min: 4096,
      integer: true,
      unit: "token",
      defaultValue: 400_000,
      presets: contextTokenPresets,
      tooltip: "子代理独立上下文长度预算，按当前会话上下文触发阈值自动轮内压缩（默认 400K）。",
      hidden: ownSubagentModelOff,
    },
    {
      key: "modalities",
      label: "支持的输入类型",
      type: "checks",
      nullable: true,
      options: [
        { value: "text", label: "文本" },
        { value: "image", label: "图片" },
        { value: "audio", label: "音频" },
        { value: "video", label: "视频" },
        { value: "file", label: "文件" },
      ],
      summary: "全部不勾选则继承主会话设置",
      tooltip: "按子代理模型真实支持的输入模态勾选；全部取消勾选将继承当前主会话的输入类型设置。",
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
      summary: "@或回复机器人总会唤醒",
      tooltip: "消息包含任一关键词时唤醒；@机器人和回复机器人的消息始终唤醒。",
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
      tooltip: "仍受 QQ 平台每日 @全体 次数限制。",
      hidden: (_config, base) => base[0] === "private",
    },
    {
      key: "cross_private",
      label: "允许私聊其他用户",
      type: "toggle",
    },
    {
      key: "cross_groups",
      label: "可操作的其他群",
      type: "tags",
      placeholder: "输入群号后按回车",
      tooltip: "默认仅作用于当前会话；列出的群可作为发消息和已开放操作的目标。",
    },
  ],
};

export const promptsSection: SectionDef = {
  id: "prompts",
  title: "提示词与知识库",
  tooltip: "当前会话使用的人格提示词和知识库文件（相对配置目录的路径）。",
  fields: [
    {
      key: "persona_file",
      label: "人格文件",
      type: "select",
      editable: true,
      options: [],
      placeholder: "persona.md",
      summary: "必填，决定角色与风格",
      tooltip: "相对配置目录的路径，作为当前会话的系统人格指令注入。",
    },
    {
      key: "knowledge_files",
      label: "知识库文件",
      type: "tags",
      placeholder: "输入或选择知识库文件后按回车",
      tooltip: "作为背景资料按顺序注入当前会话，不进入系统指令。",
    },
  ],
};

export const mcpConnectionSection: SectionDef = {
  id: "mcp-connection",
  title: "连接",
  restart: true,
  tooltip: "MCP 服务的所有连接与工具加载配置均在重启 MyBot 后生效。",
  fields: [
    {
      key: "transport",
      label: "传输方式",
      type: "segmented",
      restart: true,
      options: [
        { value: "streamable_http", label: "Streamable HTTP" },
        { value: "stdio", label: "stdio" },
      ],
    },
    {
      key: "url",
      label: "服务地址",
      type: "text",
      restart: true,
      placeholder: "https://example.com/mcp",
      hidden: (config, base) => transport(config, base) !== "streamable_http",
    },
    {
      key: "proxy",
      label: "HTTP 代理",
      type: "text",
      restart: true,
      placeholder: "http://127.0.0.1:7890",
      hidden: (config, base) => transport(config, base) !== "streamable_http",
    },
    {
      key: "command",
      label: "启动命令",
      type: "text",
      restart: true,
      placeholder: "npx",
      hidden: (config, base) => transport(config, base) !== "stdio",
    },
    {
      key: "args",
      label: "命令参数",
      type: "tags",
      restart: true,
      splitComma: false,
      placeholder: "输入单个参数后按回车",
      hidden: (config, base) => transport(config, base) !== "stdio",
    },
    {
      key: "timeout",
      label: "调用超时",
      type: "duration",
      ...seconds,
      restart: true,
      defaultValue: 600,
      presets: [
        { label: "30s", value: 30 },
        { label: "2m", value: 120 },
        { label: "10m", value: 600 },
        { label: "30m", value: 1800 },
      ],
    },
    {
      key: "defer_threshold",
      label: "工具按需懒加载阈值",
      type: "number",
      min: 0,
      max: 500,
      integer: true,
      unit: "个",
      restart: true,
      advanced: true,
      defaultValue: 40,
      optionalZero: { offLabel: "全部常驻", defaultOn: 40 },
      tooltip: "该服务暴露的工具数超过此值时自动改为按需搜索加载（qq__search_tools），节省每轮提示词预算（默认 40 个）。",
    },
    {
      key: "eager_tools",
      label: "常驻可见工具",
      type: "tags",
      restart: true,
      advanced: true,
      defaultValue: [],
      placeholder: "输入工具原名后按回车",
      tooltip: "触发懒加载时仍保持常驻暴露的高频工具名称（如 firecrawl_scrape）。",
    },
    {
      key: "disconnect_grace_seconds",
      label: "断线保留工具宽限",
      type: "duration",
      min: 0,
      max: 300,
      unit: "秒",
      restart: true,
      advanced: true,
      defaultValue: 20,
      optionalZero: { offLabel: "立即撤下", defaultOn: 20 },
      presets: [
        { label: "10s", value: 10 },
        { label: "20s", value: 20 },
        { label: "1m", value: 60 },
        { label: "2m", value: 120 },
      ],
      tooltip: "连接抖动重连期间保留工具定义的宽限时长（默认 20 秒），避免工具表闪断破坏前缀缓存。",
    },
  ],
};

export const mcpSecretsSection: SectionDef = {
  id: "mcp-secrets",
  title: "认证与环境",
  restart: true,
  fields: [
    {
      key: "headers",
      label: "HTTP 请求头",
      type: "map",
      restart: true,
      placeholder: "请求头名称",
      hidden: (config, base) => transport(config, base) !== "streamable_http",
    },
    {
      key: "env",
      label: "环境变量",
      type: "map",
      restart: true,
      placeholder: "变量名",
      hidden: (config, base) => transport(config, base) !== "stdio",
    },
  ],
};

export const imageConnectionSection: SectionDef = {
  id: "image-connection",
  title: "生图接口与模型",
  tooltip: "配置多协议图像生成接口（支持文生图与图生图），保存后立即生效。",
  fields: [
    {
      key: "enabled",
      label: "启用图像生成",
      type: "toggle",
      summary: "还需在会话开放生图权限",
      tooltip: "启用并选好模型后，在会话的「能力权限」中开放「生成图片」即可使用。",
    },
    {
      key: "protocol",
      label: "接口协议",
      type: "select",
      options: [
        {
          value: "openai_images",
          label: "OpenAI Images",
          description: "/images/generations & /edits · 适用 OpenAI、GPT Image 及标准兼容接口",
        },
        {
          value: "chat_completions",
          label: "Chat Completions",
          description: "/chat/completions · 适用 OpenRouter 及对话出图聚合接口",
        },
        {
          value: "responses",
          label: "OpenAI Responses",
          description: "/responses · 适用 Responses API 内置生图工具",
        },
        {
          value: "gemini",
          label: "Google Gemini 原生",
          description: "/v1beta :generateContent · 适用 Google AI Studio 及原生 Gemini 代理",
        },
        {
          value: "xai_images",
          label: "xAI Images",
          description: "JSON /images/edits · 适用 Grok Imagine 官方直连",
        },
        {
          value: "ark_images",
          label: "火山方舟 Ark",
          description: "/api/v3/images/generations · 适用火山方舟 / BytePlus Seedream",
        },
        {
          value: "dashscope",
          label: "阿里百炼 DashScope",
          description: "原生 multimodal-generation · 适用通义万相 / Qwen-Image",
        },
      ],
      tooltip: "按服务商或代理实际支持的生图接口选择；切换并保存后自动刷新模型列表。",
    },
    {
      key: "base_url",
      label: "接口地址",
      type: "text",
      placeholder: "https://api.openai.com/v1",
      tooltip: "仅填域名时按所选协议自动补齐默认路径（/v1、/v1beta、/api/v3 或 /api/v1）。",
    },
    {
      key: "api_key",
      label: "API Key",
      type: "secret",
      tooltip: "Gemini 原生协议默认使用 x-goog-api-key，其余协议使用 Bearer 鉴权。",
    },
    {
      key: "model",
      label: "模型名称",
      type: "model",
    },
    {
      key: "proxy",
      label: "HTTP 代理",
      type: "text",
      nullable: true,
      placeholder: "http://127.0.0.1:7890",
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
      type: "duration",
      ...seconds,
      defaultValue: 240,
      presets: [
        { label: "1m", value: 60 },
        { label: "2m", value: 120 },
        { label: "4m", value: 240 },
        { label: "10m", value: 600 },
      ],
    },
    {
      key: "max_retries",
      label: "失败重试次数",
      type: "number",
      min: 0,
      integer: true,
      unit: "次",
      defaultValue: 3,
      optionalZero: { offLabel: "不重试", defaultOn: 3 },
    },
    {
      key: "headers",
      label: "自定义请求头",
      type: "map",
      advanced: true,
      defaultValue: {},
      placeholder: "请求头名称",
    },
  ],
};

export const videoConnectionSection: SectionDef = {
  id: "video-connection",
  title: "视频接口与模型",
  tooltip: "配置多协议视频生成接口（支持文生视频、图生视频与视频续写），保存后立即生效。",
  fields: [
    {
      key: "enabled",
      label: "启用视频生成",
      type: "toggle",
      summary: "还需在会话开放生视频权限",
      tooltip: "启用并选好模型后，在会话的「能力权限」中开放「生成视频」即可使用。",
    },
    {
      key: "protocol",
      label: "接口协议",
      type: "select",
      options: [
        {
          value: "flow_jobs",
          label: "Flow Jobs 异步任务",
          description: "POST /v1/jobs + SSE/轮询 · 适用 Google-Flow-2api（完整支持首尾帧与续写）",
        },
        {
          value: "chat_completions",
          label: "Chat Completions（流式）",
          description: "POST /v1/chat/completions · 适用 Google-Flow-2api 及各类 2api 视频中转",
        },
        {
          value: "openai_videos",
          label: "OpenAI Videos 标准接口",
          description: "POST /v1/videos + 轮询 /content · 适用 OpenAI Sora 及标准兼容代理",
        },
      ],
      tooltip: "按视频上游或中转实际支持的协议选择；切换并保存后自动刷新模型列表。",
    },
    {
      key: "base_url",
      label: "接口地址",
      type: "text",
      placeholder: "http://127.0.0.1:38000/v1",
      tooltip: "仅填域名或 IP:端口 时自动补齐 /v1；支持局域网自建同源视频服务。",
    },
    {
      key: "api_key",
      label: "API Key",
      type: "secret",
      tooltip: "使用 Bearer 鉴权发送给上游接口；留空时不发送 Authorization 头。",
    },
    {
      key: "model",
      label: "模型名称",
      type: "model",
    },
    {
      key: "proxy",
      label: "HTTP 代理",
      type: "text",
      nullable: true,
      placeholder: "http://127.0.0.1:7890",
    },
  ],
};

export const videoRequestSection: SectionDef = {
  id: "video-request",
  title: "超时、轮询与重试",
  fields: [
    {
      key: "timeout",
      label: "总超时时间",
      type: "duration",
      ...seconds,
      defaultValue: 660,
      presets: [
        { label: "5m", value: 300 },
        { label: "11m", value: 660 },
        { label: "15m", value: 900 },
        { label: "20m", value: 1200 },
      ],
      tooltip: "包含提交、等待渲染、超分与下载的完整时限；1080p/4K 视频建议不少于 10 分钟。",
    },
    {
      key: "poll_interval",
      label: "轮询间隔",
      type: "duration",
      min: 0.5,
      max: 60,
      unit: "秒",
      defaultValue: 3,
      presets: [
        { label: "2s", value: 2 },
        { label: "3s", value: 3 },
        { label: "5s", value: 5 },
        { label: "10s", value: 10 },
      ],
      tooltip: "openai_videos 轮询或 flow_jobs SSE 降级轮询时的状态查询间隔。",
    },
    {
      key: "max_retries",
      label: "提交重试次数",
      type: "number",
      min: 0,
      integer: true,
      unit: "次",
      defaultValue: 0,
      optionalZero: { offLabel: "不重试", defaultOn: 1 },
      tooltip: "仅用于提交阶段明确可重试错误；建议保持 0 避免重复消耗上游积分。",
    },
    {
      key: "headers",
      label: "自定义请求头",
      type: "map",
      advanced: true,
      defaultValue: {},
      placeholder: "请求头名称",
    },
  ],
};

export const workspaceSection: SectionDef = {
  id: "workspace",
  title: "目录与限制",
  tooltip: "持久化共享工作区与本地子进程限制；预算、超时与并发数立即生效，目录修改需重启生效。",
  fields: [
    {
      key: "root",
      label: "工作区目录",
      type: "text",
      restart: true,
      placeholder: "./workspace",
      summary: "不可与配置目录重叠",
      tooltip: "持久化工作区路径；容器部署建议挂载独立宿主机目录到 /workspace。",
    },
    {
      key: "max_bytes",
      label: "空间预算上限",
      type: "bytes",
      bytes: "decimal",
      min: 1_000_000,
      integer: true,
      defaultValue: 50_000_000_000,
      tooltip: "工作区软容量上限（默认 50 GB）；超出后仅暂停新写入，读取、清理与命令执行不受影响。",
    },
    {
      key: "command_timeout",
      label: "单次命令时限",
      type: "duration",
      ...seconds,
      defaultValue: 3600,
      presets: [
        { label: "5m", value: 300 },
        { label: "15m", value: 900 },
        { label: "1h", value: 3600 },
        { label: "2h", value: 7200 },
      ],
      tooltip: "单次子进程执行的最长等待时间（默认 1 小时）；超时会终止进程树，已写入工作区的文件保留。",
    },
    {
      key: "output_limit",
      label: "输出预览上限",
      type: "bytes",
      bytes: "binary",
      min: 1,
      integer: true,
      advanced: true,
      defaultValue: 2_097_152,
      tooltip: "单次命令直接返回给模型的输出上限（默认 2 MiB）；超出时保留首尾摘要并将完整日志写入 .outputs/。",
    },
    {
      key: "transfer_max_bytes",
      label: "单次文件读写上限",
      type: "bytes",
      bytes: "decimal",
      min: 1,
      integer: true,
      advanced: true,
      defaultValue: 100_000_000,
    },
    {
      key: "concurrent_executions",
      label: "并发命令数",
      type: "number",
      min: 1,
      max: 32,
      integer: true,
      advanced: true,
      defaultValue: 4,
    },
    {
      key: "max_pending_operations",
      label: "排队操作上限",
      type: "number",
      min: 1,
      integer: true,
      advanced: true,
      defaultValue: 64,
    },
  ],
};

export const memorySection: SectionDef = {
  id: "memory",
  title: "长期记忆与历史归档",
  tooltip: "按群聊与私聊隔离的持久化记忆与本地聊天记录归档设置，保存后立即生效。",
  fields: [
    {
      key: "enabled",
      label: "启用长期记忆",
      type: "toggle",
      defaultValue: true,
      tooltip: "允许各已授权会话按群/私聊隔离读写持久化长期记忆与本地历史归档。",
    },
    {
      key: "root",
      label: "独立记忆目录",
      type: "text",
      defaultValue: "",
      placeholder: "留空则存入 <工作区>/.memory",
      tooltip: "可选配置工作区外的独立目录路径；多群开启命令执行且互不信任时可实现 OS 级物理隔离。",
    },
    {
      key: "archive_messages",
      label: "归档本地聊天记录",
      type: "toggle",
      defaultValue: true,
      tooltip: "旁路归档已启用会话的收发纯文本与媒体摘要（不存原始 base64），用于关键词与时间范围检索。",
    },
    {
      key: "archive_max_days",
      label: "归档保留天数",
      type: "number",
      min: 1,
      max: 3650,
      integer: true,
      unit: "天",
      advanced: true,
      defaultValue: 180,
    },
    {
      key: "archive_max_bytes",
      label: "索引库容量上限",
      type: "bytes",
      bytes: "decimal",
      min: 1_000_000,
      integer: true,
      advanced: true,
      defaultValue: 500_000_000,
    },
    {
      key: "max_entries_per_scope",
      label: "单会话记忆上限",
      type: "number",
      min: 10,
      max: 50_000,
      integer: true,
      unit: "条",
      advanced: true,
      defaultValue: 2000,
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
    max_context_tokens: 400000,
    modalities: ["text", "image"],
  };
}
export function defaultModelChoice(): ObjectValue {
  return {
    provider: "",
    name: "",
    reasoning_effort: null,
    max_context_tokens: 400000,
  };
}
export function defaultContext(): ObjectValue {
  return {
    trigger_percent: 80,
    target_percent: 35,
    prune_relief_percent: 45,
    in_prefix_compaction: true,
    pre_expiry_compact_seconds: 2700,
    pre_expiry_compact_percent: 60,
    pre_expiry_keep_recent_turns: 1,
    tool_output_max_chars: 100000,
    cache_cold_seconds: 7200,
    cold_trim_min_savings_percent: 20,
    cold_trim_min_savings_tokens: 30000,
  };
}
export function defaultSubagent(): ObjectValue {
  return {
    capability_note: "",
    inherit_session_fallbacks: false,
    max_active: 8,
    max_depth: 2,
    default_max_steps: 80,
    default_timeout_seconds: 1800,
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
    timeout: 900,
    idle_timeout: 300,
    max_retries: 6,
    max_concurrent_requests: 0,
    quota_cooldown_seconds: 10800,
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
    proxy: "",
    timeout: 600,
    defer_threshold: 40,
    eager_tools: [],
    disconnect_grace_seconds: 20,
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
  add(memorySection, ["memory"], "/settings/runtime");
  add(serverSection, ["server"], "/settings/server");
  add(workspaceSection, ["workspace"], "/workspace/settings");
  add(imageConnectionSection, ["image"], "/tools/image");
  add(imageRequestSection, ["image"], "/tools/image");
  add(videoConnectionSection, ["video"], "/tools/video");
  add(videoRequestSection, ["video"], "/tools/video");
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
  if (head === "video") return "/tools/video";
  if (head === "mcp" && id !== undefined) return "/tools/mcp/" + enc(String(id));
  if (head === "workspace") return "/workspace/settings";
  if (head === "memory") return "/settings/runtime";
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
  context: "上下文与缓存",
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
  // 识别回落模型链元素路径（会话 / 子代理），展示精确顺位与字段名。
  const fbIndex = rest.indexOf("fallback_models");
  if (fbIndex >= 0) {
    const scopeName =
      fbIndex === 0
        ? "回落模型链"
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
  // 会话模型与子代理模型的字段同名，带上所属部分以便区分。
  const part =
    rest[0] === "model"
      ? "会话模型"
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
  if (head === "video") return scoped("视频生成", path.slice(1), name);
  if (head === "workspace") return name ? "工作区 · " + name : "工作区";
  if (head === "memory") return name ? "长期记忆 · " + name : "长期记忆";
  if (head === "mcp") return scoped("MCP " + id, path.slice(2), name);
  if (name) return name;
  return path.join(".");
}

function limit(field: FieldDef, value: number) {
  if (field.type === "bytes") return formatBytes(value, field.bytes);
  if (field.type === "duration") return `${value} 秒`;
  return String(value);
}

const numericTypes = new Set<FieldType>(["number", "bytes", "duration", "tokens"]);

export function validateClient(config: ObjectValue): { path: Path; message: string }[] {
  const errors: { path: Path; message: string }[] = [];
  for (const { field, path } of fieldInstances(config, true)) {
    if (!numericTypes.has(field.type)) continue;
    const value: Json | undefined = getAt(config, path);
    if (value === null && field.nullable) continue;
    let message = "";
    if (typeof value !== "number" || !Number.isFinite(value)) message = "请填写数字";
    else if (field.integer && !Number.isInteger(value)) message = "须为整数";
    else if (field.gt !== undefined && value <= field.gt)
      message = "须大于 " + limit(field, field.gt);
    else if (field.min !== undefined && value < field.min)
      message = "最小为 " + limit(field, field.min);
    else if (
      field.optionalZero?.minWhenOn !== undefined &&
      value > 0 &&
      value < field.optionalZero.minWhenOn
    )
      message = "开启时最小为 " + limit(field, field.optionalZero.minWhenOn);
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
    const triggerPct = getAt(conversation, ["context", "trigger_percent"]);
    const targetPct = getAt(conversation, ["context", "target_percent"]);
    if (
      typeof triggerPct === "number" &&
      typeof targetPct === "number" &&
      Number.isFinite(triggerPct) &&
      Number.isFinite(targetPct) &&
      targetPct >= triggerPct
    ) {
      errors.push({
        path: [...base, "context", "target_percent"],
        message: "压缩目标比例须小于触发比例",
      });
    }
    for (const part of [["model"], ["subagent", "model"]]) {
      const provider = getAt(conversation, [...part, "provider"]);
      if (typeof provider === "string" && provider && !Object.hasOwn(providers, provider))
        errors.push({ path: [...base, ...part, "provider"], message: "所选服务商不存在，请重新选择" });
    }
    for (const listPart of [["fallback_models"], ["subagent", "fallback_models"]]) {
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
