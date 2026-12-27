"""唯一配置模型；权限不包含任何发起者角色或个人 ACL。"""

from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, JsonValue, field_validator, model_validator

from .contracts import ConversationScope, JsonObject, Model


class ParameterRule(Model):
    minimum: float | None = None
    maximum: float | None = None
    allowed: list[JsonValue] | None = None
    max_length: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def ordered_range(self) -> ParameterRule:
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("参数约束下限不能大于上限")
        return self


class Policy(Model):
    categories: dict[str, bool] = Field(default_factory=lambda: {"messages": True, "members": True})
    tools: dict[str, bool] = Field(default_factory=dict)
    parameters: dict[str, dict[str, ParameterRule]] = Field(default_factory=dict)
    allow_at_all: bool = False
    cross_groups: list[str] = Field(default_factory=list)
    cross_private: bool = False


ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
_HIGH_REASONING_SUFFIXES = ("-medium", "-high", "-xhigh", "-max")


def compaction_reasoning_effort(model: str) -> ReasoningEffort | None:
    """未单独指定压缩模型时计算思考等级：模型名带高思考后缀时显式传 low 覆盖上游默认，其余省略。"""
    if model.strip().lower().endswith(_HIGH_REASONING_SUFFIXES):
        return "low"
    return None


Modality = Literal["text", "image", "audio", "video", "file"]
ImageProtocol = Literal[
    "openai_images",
    "chat_completions",
    "responses",
    "gemini",
    "xai_images",
    "ark_images",
    "dashscope",
]
VideoProtocol = Literal[
    "flow_jobs",
    "chat_completions",
    "openai_videos",
]


class ModelChoice(Model):
    """会话或子代理选择的模型；服务商只提供连接，modalities 未配置时继承主会话。"""

    provider: str = ""
    name: str = ""
    reasoning_effort: ReasoningEffort | None = None
    max_context_tokens: int = Field(default=400_000, ge=4096)
    modalities: list[Modality] | None = None


class SessionModelSettings(ModelChoice):
    modalities: list[Modality] = Field(default_factory=lambda: ["text", "image"])  # pyright: ignore[reportIncompatibleVariableOverride]


COMPACTION_TRIGGER_PERCENT = 80
COMPACTION_TARGET_PERCENT = 35
PRUNE_RELIEF_PERCENT = 45
DEFAULT_TOOL_OUTPUT_MAX_CHARS = 100_000
DEFAULT_CACHE_COLD_SECONDS = 7_200
DEFAULT_COLD_TRIM_MIN_SAVINGS_PERCENT = 20
DEFAULT_COLD_TRIM_MIN_SAVINGS_TOKENS = 30_000
DEFAULT_PRE_EXPIRY_COMPACT_SECONDS = 2_700
DEFAULT_PRE_EXPIRY_COMPACT_PERCENT = 60
DEFAULT_PRE_EXPIRY_KEEP_RECENT_TURNS = 1


class ContextSettings(Model):
    """上下文工具入库溢写、冷缓存无损瘦身、热前缀压缩与临期预压缩策略。"""

    tool_output_max_chars: int = Field(
        default=DEFAULT_TOOL_OUTPUT_MAX_CHARS, ge=1000, le=1_000_000
    )
    cache_cold_seconds: int = Field(default=DEFAULT_CACHE_COLD_SECONDS, ge=0, le=86_400)
    cold_trim_min_savings_percent: int = Field(
        default=DEFAULT_COLD_TRIM_MIN_SAVINGS_PERCENT, ge=0, le=90
    )
    cold_trim_min_savings_tokens: int = Field(
        default=DEFAULT_COLD_TRIM_MIN_SAVINGS_TOKENS, ge=0, le=500_000
    )
    trigger_percent: int = Field(default=COMPACTION_TRIGGER_PERCENT, ge=20, le=95)
    target_percent: int = Field(default=COMPACTION_TARGET_PERCENT, ge=10, le=79)
    prune_relief_percent: int = Field(default=PRUNE_RELIEF_PERCENT, ge=10, le=94)
    in_prefix_compaction: bool = True
    pre_expiry_compact_seconds: int = Field(
        default=DEFAULT_PRE_EXPIRY_COMPACT_SECONDS, ge=0, le=86_400
    )
    pre_expiry_compact_percent: int = Field(
        default=DEFAULT_PRE_EXPIRY_COMPACT_PERCENT, ge=10, le=94
    )
    pre_expiry_keep_recent_turns: int = Field(
        default=DEFAULT_PRE_EXPIRY_KEEP_RECENT_TURNS, ge=0, le=10
    )

    @model_validator(mode="before")
    @classmethod
    def _drop_legacy_fields(cls, value: object) -> object:
        # 兼容旧 TOML 配置中的 idle_compaction 字段，升级时静默忽略。
        if isinstance(value, dict) and "idle_compaction" in value:
            cleaned = dict(value)
            cleaned.pop("idle_compaction", None)
            return cleaned
        return value

    @model_validator(mode="after")
    def ordered_compaction_percent(self) -> ContextSettings:
        if self.target_percent >= self.trigger_percent:
            raise ValueError("上下文压缩目标比例必须小于触发比例")
        return self


def validate_subagent_timeout(value: float) -> float:
    """子代理超时提醒阈值：0 表示关闭提醒，非 0 须不小于 30 秒。"""
    if 0 < value < 30.0:
        raise ValueError("子代理超时提醒阈值须为 0（关闭）或不小于 30 秒")
    return value


class SubagentSettings(Model):
    """子代理专属模型、回落链、能力说明与并发调度参数；model 留空时继承当前会话模型。"""

    model: ModelChoice = Field(default_factory=ModelChoice)
    fallback_models: list[ModelChoice] = Field(default_factory=list)
    capability_note: str = Field(default="", max_length=1000)
    inherit_session_fallbacks: bool = False
    max_active: int = Field(default=8, ge=1, le=32)
    default_max_steps: int = Field(default=80, ge=0, le=10_000)
    default_timeout_seconds: float = Field(default=1800.0, ge=0.0, le=86_400.0)
    max_depth: int = Field(default=2, ge=0, le=5)

    @field_validator("default_timeout_seconds")
    @classmethod
    def _check_default_timeout(cls, value: float) -> float:
        return validate_subagent_timeout(value)

    @model_validator(mode="before")
    @classmethod
    def _drop_legacy_fields(cls, value: object) -> object:
        # 兼容旧 TOML 配置中的 stall_notice_seconds 字段，升级时静默忽略。
        if isinstance(value, dict) and "stall_notice_seconds" in value:
            cleaned = dict(value)
            cleaned.pop("stall_notice_seconds", None)
            return cleaned
        return value


class ConversationSettings(Model):
    enabled: bool = False
    keywords: list[str] = Field(default_factory=list)
    persona_file: str = "persona.md"
    knowledge_files: list[str] = Field(default_factory=list)
    model: SessionModelSettings = Field(default_factory=SessionModelSettings)
    fallback_models: list[ModelChoice] = Field(default_factory=list)
    context: ContextSettings = Field(default_factory=ContextSettings)
    subagent: SubagentSettings = Field(default_factory=SubagentSettings)
    policy: Policy = Field(default_factory=Policy)

    @model_validator(mode="after")
    def check_references(self) -> ConversationSettings:
        for name in self.persona_paths:
            path = Path(name)
            if path.is_absolute() or ".." in path.parts or ":" in name or "\\" in name:
                raise ValueError("提示词和知识库路径必须位于配置目录内")
        return self

    @property
    def persona_paths(self) -> list[str]:
        return [self.persona_file, *self.knowledge_files]


DEFAULT_QUOTA_COOLDOWN_SECONDS = 10_800.0


class ProviderSettings(Model):
    """服务商连接；模型名称和能力由各会话选择。"""

    protocol: Literal["chat_completions", "responses"] = "responses"
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    timeout: float = Field(default=900, gt=0)
    idle_timeout: float = Field(default=300, gt=0)
    max_retries: int = Field(default=6, ge=0)
    max_concurrent_requests: int = Field(default=0, ge=0, le=256)
    quota_cooldown_seconds: float = Field(
        default=DEFAULT_QUOTA_COOLDOWN_SECONDS, gt=0, le=604_800
    )
    proxy: str | None = None
    store_supported: bool = True
    stream: bool = True

    def endpoint_base(self) -> str:
        stripped = self.base_url.strip().rstrip("/")
        if not stripped:
            return ""
        parsed = urlsplit(stripped)
        if parsed.scheme and parsed.netloc and parsed.path in ("", "/"):
            return f"{stripped}/v1"
        return stripped

    def sanitized_endpoint_base(self) -> str:
        """用于日志、状态与界面展示的脱敏基址：剥离 userinfo、查询参数与片段。"""
        base = self.endpoint_base()
        if not base:
            return ""
        parsed = urlsplit(base)
        if not parsed.scheme or not parsed.netloc:
            return base.split("?", 1)[0].split("#", 1)[0]
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
        return f"{parsed.scheme}://{netloc}{parsed.path}"

    def request_headers(self) -> dict[str, str]:
        headers = dict(self.headers)
        if not any(key.lower() == "authorization" for key in headers):
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers


class ModelEndpoint(ProviderSettings):
    """运行时为会话解析出的请求设置：服务商连接加所选模型与上下文策略，不写入配置。"""

    model: str = ""
    provider_name: str = ""
    reasoning_effort: ReasoningEffort | None = None
    max_context_tokens: int = Field(default=400_000, ge=4096)
    compaction_trigger_percent: int = Field(default=COMPACTION_TRIGGER_PERCENT, ge=20, le=95)
    compaction_target_percent: int = Field(default=COMPACTION_TARGET_PERCENT, ge=10, le=79)
    prune_relief_percent: int = Field(default=PRUNE_RELIEF_PERCENT, ge=10, le=94)
    tool_output_max_chars: int = Field(
        default=DEFAULT_TOOL_OUTPUT_MAX_CHARS, ge=1000, le=1_000_000
    )
    cache_cold_seconds: int = Field(default=DEFAULT_CACHE_COLD_SECONDS, ge=0, le=86_400)
    cold_trim_min_savings_percent: int = Field(
        default=DEFAULT_COLD_TRIM_MIN_SAVINGS_PERCENT, ge=0, le=90
    )
    cold_trim_min_savings_tokens: int = Field(
        default=DEFAULT_COLD_TRIM_MIN_SAVINGS_TOKENS, ge=0, le=500_000
    )
    in_prefix_compaction: bool = True
    pre_expiry_compact_seconds: int = Field(
        default=DEFAULT_PRE_EXPIRY_COMPACT_SECONDS, ge=0, le=86_400
    )
    pre_expiry_compact_percent: int = Field(
        default=DEFAULT_PRE_EXPIRY_COMPACT_PERCENT, ge=10, le=94
    )
    pre_expiry_keep_recent_turns: int = Field(
        default=DEFAULT_PRE_EXPIRY_KEEP_RECENT_TURNS, ge=0, le=10
    )
    modalities: list[Modality] = Field(default_factory=lambda: ["text", "image"])

    def route_key(self) -> tuple[str, str, str, str]:
        return (
            self.provider_name or self.endpoint_base(),
            self.endpoint_base(),
            self.protocol,
            self.model,
        )


class NapCatSettings(Model):
    token: str = ""
    expected_bot_id: str = ""
    action_timeout: float = Field(default=180, gt=0)
    media_timeout: float = Field(default=180, gt=0)
    media_max_bytes: int = Field(default=100_000_000, gt=0)
    media_concurrency: int = Field(default=8, ge=1)
    event_queue_size: int = Field(default=256, ge=1)
    proxy: str = ""
    allow_private_media_urls: bool = False


class RuntimeSettings(Model):
    concurrent_conversations: int = Field(default=8, ge=1)
    max_active_subagents: int = Field(default=24, ge=1, le=128)
    history_count: int = Field(default=60, ge=0)
    max_pending_conversations: int = Field(default=100, ge=1)
    max_pending_messages: int = Field(default=200, ge=1)
    max_retained_sessions: int = Field(default=100, ge=1)
    max_retained_bytes: int = Field(default=1_073_741_824, ge=1)
    config_text_max_bytes: int = Field(default=2_000_000, ge=1)
    activity_limit: int = Field(default=500, ge=1)


class MCPSettings(Model):
    enabled: bool = False
    transport: Literal["stdio", "streamable_http"] = "streamable_http"
    url: str = ""
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    proxy: str = ""
    timeout: float = Field(default=600, gt=0)
    # 单个 MCP 服务暴露的工具超过该数量时自动走静态延迟代理；0 表示关闭。
    defer_threshold: int = Field(default=40, ge=0, le=500)
    # 即使触发自动延迟代理，仍保持常驻顶层工具列表的高频工具名称（原始名或 mcp__<srv>__<name>）。
    eager_tools: list[str] = Field(default_factory=list)
    # 断线重连宽限秒数：窗口内保留工具定义防顶层 tools 抖动破坏缓存，期间调用直接返回断线错误；0 表示立即撤下。
    disconnect_grace_seconds: float = Field(default=20.0, ge=0.0, le=300.0)


class WorkspaceSettings(Model):
    enabled: bool = False
    root: str = Field(default="./workspace", min_length=1)
    max_bytes: int = Field(default=50_000_000_000, ge=1_000_000)
    concurrent_executions: int = Field(default=4, ge=1, le=32)
    command_timeout: float = Field(default=3600, gt=0)
    output_limit: int = Field(default=2_097_152, ge=1)
    transfer_max_bytes: int = Field(default=100_000_000, ge=1)
    max_pending_operations: int = Field(default=64, ge=1)


class ImageSettings(Model):
    """独立于会话服务商的生图接口配置。"""

    enabled: bool = False
    protocol: ImageProtocol = "openai_images"
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    timeout: float = Field(default=240, gt=0)
    max_retries: int = Field(default=3, ge=0)
    proxy: str | None = None

    def endpoint_base(self) -> str:
        stripped = self.base_url.strip().rstrip("/")
        if not stripped:
            return ""
        parsed = urlsplit(stripped)
        if parsed.scheme and parsed.netloc and parsed.path in ("", "/"):
            suffix = {
                "gemini": "/v1beta",
                "ark_images": "/api/v3",
                "dashscope": "/api/v1",
            }.get(self.protocol, "/v1")
            return f"{stripped}{suffix}"
        return stripped

    def request_headers(self) -> dict[str, str]:
        headers = dict(self.headers)
        lower_keys = {key.lower() for key in headers}
        token = self.api_key.strip()
        if not token:
            return headers
        if self.protocol == "gemini":
            if "x-goog-api-key" not in lower_keys and "authorization" not in lower_keys:
                headers["x-goog-api-key"] = token
        elif "authorization" not in lower_keys:
            headers["Authorization"] = f"Bearer {token}"
        return headers


class VideoSettings(Model):
    """独立于会话服务商的视频生成接口配置。"""

    enabled: bool = False
    protocol: VideoProtocol = "flow_jobs"
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    timeout: float = Field(default=660, gt=0)
    poll_interval: float = Field(default=3.0, ge=0.5, le=60.0)
    max_retries: int = Field(default=0, ge=0)
    proxy: str | None = None

    def endpoint_base(self) -> str:
        stripped = self.base_url.strip().rstrip("/")
        if not stripped:
            return ""
        parsed = urlsplit(stripped)
        if parsed.scheme and parsed.netloc and parsed.path in ("", "/"):
            return f"{stripped}/v1"
        return stripped

    def origin_base(self) -> str:
        stripped = self.base_url.strip()
        if not stripped:
            return ""
        parsed = urlsplit(stripped)
        if not parsed.scheme or not parsed.netloc:
            return ""
        return f"{parsed.scheme}://{parsed.netloc}"

    def request_headers(self) -> dict[str, str]:
        headers = dict(self.headers)
        lower_keys = {key.lower() for key in headers}
        token = self.api_key.strip()
        if token and "authorization" not in lower_keys:
            headers["Authorization"] = f"Bearer {token}"
        return headers


class MemorySettings(Model):
    """按群聊与私聊隔离的持久化长期记忆与本地历史消息归档配置。"""

    enabled: bool = True
    root: str = ""
    max_entries_per_scope: int = Field(default=2000, ge=10, le=50_000)
    archive_messages: bool = True
    archive_max_days: int = Field(default=180, ge=1, le=3650)
    archive_max_bytes: int = Field(default=500_000_000, ge=1_000_000, le=100_000_000_000)


class ServerSettings(Model):
    host: str = "0.0.0.0"
    port: int = Field(default=6055, ge=1, le=65535)
    auth_token: str = ""


class MyBotSettings(Model):
    server: ServerSettings = Field(default_factory=ServerSettings)
    napcat: NapCatSettings = Field(default_factory=NapCatSettings)
    runtime: RuntimeSettings = Field(default_factory=RuntimeSettings)
    providers: dict[str, ProviderSettings] = Field(default_factory=dict)
    groups: dict[str, ConversationSettings] = Field(default_factory=dict)
    private: ConversationSettings = Field(default_factory=ConversationSettings)
    mcp: dict[str, MCPSettings] = Field(default_factory=dict)
    workspace: WorkspaceSettings = Field(default_factory=WorkspaceSettings)
    memory: MemorySettings = Field(default_factory=MemorySettings)
    image: ImageSettings = Field(default_factory=ImageSettings)
    video: VideoSettings = Field(default_factory=VideoSettings)

    def conversations(self) -> list[tuple[list[str], ConversationSettings]]:
        return [
            (["private"], self.private),
            *((["groups", key], value) for key, value in self.groups.items()),
        ]

    def conversation(self, scope: ConversationScope) -> ConversationSettings:
        return (
            self.groups.get(scope.peer_id, ConversationSettings())
            if scope.kind == "group"
            else self.private
        )

    def missing_providers(self) -> list[list[str]]:
        """引用了不存在服务商的字段路径。"""
        missing: list[list[str]] = []
        for base, conversation in self.conversations():
            singles: list[tuple[list[str], ModelChoice]] = [
                (["model"], conversation.model),
                (["subagent", "model"], conversation.subagent.model),
            ]
            for section, choice in singles:
                if choice.provider and choice.provider not in self.providers:
                    missing.append([*base, *section, "provider"])
            lists: list[tuple[list[str], list[ModelChoice]]] = [
                (["fallback_models"], conversation.fallback_models),
                (["subagent", "fallback_models"], conversation.subagent.fallback_models),
            ]
            for section, choices in lists:
                for index, choice in enumerate(choices):
                    if choice.provider and choice.provider not in self.providers:
                        missing.append([*base, *section, str(index), "provider"])
        return missing

    def _endpoint_from_choice(
        self,
        choice: ModelChoice,
        *,
        context: ContextSettings,
        modalities: list[Modality],
        reasoning_override: ReasoningEffort | None = None,
    ) -> ModelEndpoint | None:
        provider = self.providers.get(choice.provider)
        name = choice.name.strip()
        if provider is None or not name:
            return None
        effort = reasoning_override if reasoning_override is not None else choice.reasoning_effort
        effective_modalities = (
            list(choice.modalities) if choice.modalities is not None else list(modalities)
        )
        return ModelEndpoint(
            **provider.model_dump(),
            provider_name=choice.provider,
            model=name,
            reasoning_effort=effort,
            max_context_tokens=choice.max_context_tokens,
            compaction_trigger_percent=context.trigger_percent,
            compaction_target_percent=context.target_percent,
            prune_relief_percent=context.prune_relief_percent,
            tool_output_max_chars=context.tool_output_max_chars,
            cache_cold_seconds=context.cache_cold_seconds,
            cold_trim_min_savings_percent=context.cold_trim_min_savings_percent,
            cold_trim_min_savings_tokens=context.cold_trim_min_savings_tokens,
            in_prefix_compaction=context.in_prefix_compaction,
            pre_expiry_compact_seconds=context.pre_expiry_compact_seconds,
            pre_expiry_compact_percent=context.pre_expiry_compact_percent,
            pre_expiry_keep_recent_turns=context.pre_expiry_keep_recent_turns,
            modalities=effective_modalities,
        )

    @staticmethod
    def _dedupe_endpoints(endpoints: list[ModelEndpoint]) -> list[ModelEndpoint]:
        seen: set[tuple[str, str, str, str]] = set()
        result: list[ModelEndpoint] = []
        for endpoint in endpoints:
            key = endpoint.route_key()
            if key in seen:
                continue
            seen.add(key)
            result.append(endpoint)
        return result

    def session_endpoints(self, scope: ConversationScope) -> list[ModelEndpoint]:
        """主会话可用模型链：必须配置有效首选模型，随后附加 fallback_models（按路由去重）。"""
        conversation = self.conversation(scope)
        ctx = conversation.context
        modalities = list(conversation.model.modalities)
        primary = self._endpoint_from_choice(conversation.model, context=ctx, modalities=modalities)
        if primary is None:
            return []
        resolved: list[ModelEndpoint] = [primary]
        for choice in conversation.fallback_models:
            endpoint = self._endpoint_from_choice(choice, context=ctx, modalities=modalities)
            if endpoint is not None:
                resolved.append(endpoint)
        return self._dedupe_endpoints(resolved)

    def subagent_endpoints(
        self,
        scope: ConversationScope,
        *,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> list[ModelEndpoint]:
        """子代理模型链：优先独立子代理模型及其回落链，留空时整体继承会话模型链。"""
        conversation = self.conversation(scope)
        ctx = conversation.context
        session_modalities = list(conversation.model.modalities)
        sub = conversation.subagent
        resolved: list[ModelEndpoint] = []
        primary = self._endpoint_from_choice(
            sub.model,
            context=ctx,
            modalities=session_modalities,
            reasoning_override=reasoning_effort,
        )
        if primary is not None:
            resolved.append(primary)
            # 子代理回落模型未显式指定 modalities 时，优先继承子代理首选模型模态（否则已继承主会话模态）。
            sub_modalities = list(primary.modalities)
            for fb in sub.fallback_models:
                endpoint = self._endpoint_from_choice(fb, context=ctx, modalities=sub_modalities)
                if endpoint is not None:
                    resolved.append(endpoint)
            if sub.inherit_session_fallbacks:
                for fb in conversation.fallback_models:
                    endpoint = self._endpoint_from_choice(
                        fb, context=ctx, modalities=session_modalities
                    )
                    if endpoint is not None:
                        resolved.append(endpoint)
            return self._dedupe_endpoints(resolved)
        inherited = self.session_endpoints(scope)
        if not inherited:
            return []
        if reasoning_effort is not None and reasoning_effort != inherited[0].reasoning_effort:
            inherited[0] = inherited[0].model_copy(update={"reasoning_effort": reasoning_effort})
        return inherited

    def subagent_endpoint(
        self,
        scope: ConversationScope,
        *,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> ModelEndpoint | None:
        endpoints = self.subagent_endpoints(scope, reasoning_effort=reasoning_effort)
        return endpoints[0] if endpoints else None

    def subagent_profile(self, scope: ConversationScope) -> JsonObject | None:
        """解析当前会话子代理的静态能力摘要，用于主会话系统提示感知。"""
        endpoints = self.subagent_endpoints(scope)
        if not endpoints:
            return None
        primary = endpoints[0]
        sub = self.conversation(scope).subagent
        independent = bool(sub.model.provider and sub.model.name.strip())
        profile: JsonObject = {
            "模型": primary.model,
            "独立配置": independent,
            "输入模态": [m for m in primary.modalities],
            "最大嵌套深度": sub.max_depth,
        }
        if primary.reasoning_effort:
            profile["思考等级"] = primary.reasoning_effort
        if len(endpoints) > 1:
            profile["备用模型数"] = len(endpoints) - 1
        if note := sub.capability_note.strip():
            profile["能力说明"] = note
        return profile
