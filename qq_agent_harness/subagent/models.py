"""子代理与多节点 DAG 工作流的数据契约、参数校验模型与运行状态记录。"""

import asyncio
import json
import re
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import Field, model_validator

from ..blackboard import ArtifactRef, ProgressCheckpoint, SharedBlackboard
from ..contracts import (
    ConversationScope,
    GeneratedMedia,
    JsonObject,
    JsonValue,
    Model,
    NapCatConnection,
    OrderedSet,
)
from ..providers import ModelSession
from ..session_view import project
from ..settings import ReasoningEffort

CATEGORY_LABELS = {"subagent": "子任务委派"}

DEFAULT_MAX_STEPS = 30
MIN_MAX_STEPS = 5
MAX_MAX_STEPS = 60
DEFAULT_RESUME_STEPS = 20

DEFAULT_TIMEOUT_SECONDS = 900.0
MIN_TIMEOUT_SECONDS = 30.0
MAX_TIMEOUT_SECONDS = 3600.0

MIN_CHECK_IN_SECONDS = 30.0
MAX_CHECK_IN_SECONDS = 1800.0
DEFAULT_STALL_NOTICE_SECONDS = 180.0
MAX_STALL_NOTICES_PER_RUN = 3

MAX_ACTIVE_PER_SCOPE = 4
MAX_ACTIVE_TOTAL = 12
MAX_RETAINED_SUBAGENTS = 60
MAX_RETAINED_WORKFLOWS = 24
MAX_RETAINED_BYTES = 96 * 1024 * 1024

MAX_PARALLEL_READ_TOOLS = 8
REPEAT_REMINDER_THRESHOLDS = (3, 5)
REPEAT_BLOCK_THRESHOLD = 6

MAX_INLINE_REPORT_CHARS = 12_000
MAX_UPSTREAM_REPORT_CHARS = 4_000
MAX_INSPECT_ENTRY_CHARS = 3_000
MAX_INSPECT_TOTAL_CHARS = 16_000

NODE_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")

SubagentProfile = Literal["general", "researcher", "engineer", "writer", "reviewer"]
SubagentState = Literal[
    "waiting",
    "queued",
    "running",
    "retrying",
    "compacting",
    "completed",
    "step_limit",
    "timeout",
    "failed",
    "cancelled",
    "skipped",
]
WorkflowState = Literal["running", "completed", "partial", "failed", "cancelled"]
FailurePolicy = Literal["fail_fast_dependents", "abort_all", "continue_partial"]
WakePolicy = Literal["on_complete", "on_failure_or_complete", "each_node", "silent"]
SteerSource = Literal["main_agent", "operator"]

EXECUTING_SUBAGENT_STATES: frozenset[str] = frozenset({"running", "retrying", "compacting"})
LIVE_SUBAGENT_STATES: frozenset[str] = frozenset(
    {"waiting", "queued", "running", "retrying", "compacting"}
)
ACTIVE_SUBAGENT_STATES: frozenset[str] = LIVE_SUBAGENT_STATES
TERMINAL_SUBAGENT_STATES: frozenset[str] = frozenset(
    {"completed", "step_limit", "timeout", "failed", "cancelled", "skipped"}
)


class SubagentNotFound(LookupError):
    """子代理或工作流不存在、不属于当前会话或已被内存容量回收。"""


class SubagentBusyError(RuntimeError):
    """子代理队列或并发数达到上限，或当前状态不允许该操作。"""


class SpawnSubagentInput(Model):
    task: str = Field(
        min_length=1,
        max_length=8000,
        description="委派给子智能体的明确任务目标、输入材料路径/ID 与期望产出的报告要点",
    )
    title: str = Field(
        default="",
        max_length=80,
        description="可选：简短任务标题（便于主会话和控制台区分多个子代理）；留空自动从 task 截取",
    )
    context_hint: str = Field(
        default="",
        max_length=4000,
        description="可选：补充给子智能体的简短会话背景说明",
    )
    profile: SubagentProfile = Field(
        default="general",
        description=(
            "可选：子代理专职角色，控制提示引导与工具面精简程度："
            "general（默认全能）/ researcher（检索调研）/ engineer（工作区脚本与媒体处理）"
            "/ writer（长文与排版成品）/ reviewer（只读核验）"
        ),
    )
    tool_categories: list[str] = Field(
        default_factory=list,
        max_length=12,
        description="可选：在所选 profile 基础上额外开放的工具分类（如 mcp.firecrawl、workspace）",
    )
    depends_on: list[str] = Field(
        default_factory=list,
        max_length=8,
        description="可选：前置依赖的同会话 subagent_id 列表；前置全部完成后自动携上游报告与工件启动",
    )
    reasoning_effort: ReasoningEffort | None = Field(
        default=None,
        description="可选：覆盖该子代理的思考等级（如简单抽取用 low/medium，深度综合用 high/xhigh）",
    )
    wake_policy: Literal["on_complete", "silent"] = Field(
        default="on_complete",
        description="可选：完成后是否唤醒主会话（默认 on_complete；若仅供后续子代理依赖可设 silent）",
    )
    max_steps: int | None = Field(
        default=None,
        ge=MIN_MAX_STEPS,
        le=MAX_MAX_STEPS,
        description="可选：本次运行允许的最大模型步数（默认按会话配置，通常 30，范围 5–60）",
    )
    timeout_seconds: float | None = Field(
        default=None,
        ge=MIN_TIMEOUT_SECONDS,
        le=MAX_TIMEOUT_SECONDS,
        description="可选：本次运行总超时上限秒数（默认按会话配置，通常 900 秒，范围 30–3600 秒）",
    )
    check_in_seconds: float | None = Field(
        default=None,
        ge=MIN_CHECK_IN_SECONDS,
        le=MAX_CHECK_IN_SECONDS,
        description="可选：定时巡检间隔秒数（30–1800 秒）；默认不启用盲目定时唤醒，仅在停滞或结束时通知",
    )


class WorkflowNodeInput(Model):
    key: str = Field(
        min_length=1,
        max_length=48,
        description="工作流内唯一节点标识（字母数字开头，可含 _ -，如 download / asr / slides / write）",
    )
    title: str = Field(
        default="",
        max_length=80,
        description="可选：节点可读标题；留空从 task 截取",
    )
    task: str = Field(
        min_length=1,
        max_length=8000,
        description="该节点的具体任务说明与期望产出（可引用上游节点写入的工作区路径或黑板键）",
    )
    profile: SubagentProfile = Field(
        default="general",
        description="节点专职角色（general / researcher / engineer / writer / reviewer）",
    )
    depends_on: list[str] = Field(
        default_factory=list,
        max_length=12,
        description="依赖的上游节点 key 列表；留空表示工作流启动后立即可并行执行",
    )
    context_hint: str = Field(
        default="",
        max_length=2000,
        description="可选：仅针对该节点的补充说明",
    )
    tool_categories: list[str] = Field(
        default_factory=list,
        max_length=12,
        description="可选：在 profile 基础上额外开放的工具分类（如 mcp.firecrawl）",
    )
    reasoning_effort: ReasoningEffort | None = Field(
        default=None,
        description="可选：覆盖该节点的思考等级",
    )
    max_steps: int | None = Field(
        default=None,
        ge=MIN_MAX_STEPS,
        le=MAX_MAX_STEPS,
        description="可选：该节点最大模型步数（5–60）",
    )
    timeout_seconds: float | None = Field(
        default=None,
        ge=MIN_TIMEOUT_SECONDS,
        le=MAX_TIMEOUT_SECONDS,
        description="可选：该节点超时上限秒数（30–3600）",
    )

    @model_validator(mode="after")
    def check_key(self) -> WorkflowNodeInput:
        if not NODE_KEY_PATTERN.match(self.key):
            raise ValueError("节点 key 必须以字母或数字开头，仅允许字母、数字、下划线或连字符")
        return self


class OrchestrateWorkflowInput(Model):
    title: str = Field(
        min_length=1,
        max_length=80,
        description="多子代理编排任务的总标题（如「B站讲座转写、PPT提取与讲义生成」）",
    )
    description: str = Field(
        default="",
        max_length=2000,
        description="可选：全体节点共享的全局背景、约束或最终交付标准",
    )
    nodes: list[WorkflowNodeInput] = Field(
        min_length=1,
        max_length=16,
        description="构成有向无环图（DAG）的子任务节点列表（1–16 个），支持并行扇出与汇合依赖",
    )
    max_parallel: int = Field(
        default=3,
        ge=1,
        le=8,
        description="可选：本工作流内部同时执行的最大节点数（默认 3，受会话与全局并发上限约束）",
    )
    failure_policy: FailurePolicy = Field(
        default="fail_fast_dependents",
        description=(
            "可选：节点失败时的传播策略："
            "fail_fast_dependents（默认：跳过下游依赖节点，无关并行分支继续）/"
            "abort_all（任一节点失败立即中止整个工作流）/"
            "continue_partial（允许下游携带上游残缺状态继续汇总）"
        ),
    )
    wake_policy: WakePolicy = Field(
        default="on_complete",
        description=(
            "可选：主会话唤醒策略："
            "on_complete（默认：整个工作流全部收敛后单次聚合唤醒，避免多节点反复打扰主会话）/"
            "on_failure_or_complete（节点失败时立刻提醒纠偏，完成后聚合唤醒）/"
            "each_node（每个节点完成都唤醒）/ silent（不自动唤醒）"
        ),
    )


class ListSubagentsInput(Model):
    include_finished: bool = Field(
        default=True,
        description="是否包含近期已结束的子代理与工作流（默认 true）",
    )


class InspectSubagentInput(Model):
    subagent_id: str = Field(
        default="",
        max_length=64,
        description="要查看的子代理 ID（与 workflow_id 二选一）",
    )
    workflow_id: str = Field(
        default="",
        max_length=64,
        description="要查看的多子代理工作流 ID（与 subagent_id 二选一，返回 DAG 状态、黑板与工件汇总）",
    )
    tail: int = Field(
        default=12,
        ge=1,
        le=60,
        description="读取末尾最近多少条可见会话记录（默认 12）；传入 offset 时按偏移分页",
    )
    offset: int | None = Field(
        default=None,
        ge=0,
        description="可选：0 基起始条目偏移，用于从头或按页阅读子代理轨迹",
    )
    include_report: bool = Field(
        default=True,
        description="是否附带当前最新报告文本（支持 report_offset 分段读取超长报告）",
    )
    report_offset: int = Field(
        default=0,
        ge=0,
        description="可选：读取完整报告时的字符起始偏移（默认 0）",
    )

    @model_validator(mode="after")
    def require_target(self) -> InspectSubagentInput:
        if bool(self.subagent_id.strip()) == bool(self.workflow_id.strip()):
            raise ValueError("必须且只能指定 subagent_id 或 workflow_id 之一")
        return self


class SendSubagentInput(Model):
    subagent_id: str = Field(
        default="",
        max_length=64,
        description="目标子代理 ID（与 workflow_id 二选一）",
    )
    workflow_id: str = Field(
        default="",
        max_length=64,
        description="目标工作流 ID（向该工作流下所有活跃节点广播纠偏/补充说明）",
    )
    message: str = Field(
        min_length=1,
        max_length=6000,
        description="发给子代理的纠偏指令、补充线索（运行中实时注入）或追问任务（已结束时原上下文续跑并可自动恢复后续依赖节点）",
    )
    extra_steps: int | None = Field(
        default=None,
        ge=MIN_MAX_STEPS,
        le=MAX_MAX_STEPS,
        description="仅续跑已结束子代理时生效：本次续跑允许的最大步数（默认 20）",
    )
    timeout_seconds: float | None = Field(
        default=None,
        ge=MIN_TIMEOUT_SECONDS,
        le=MAX_TIMEOUT_SECONDS,
        description="仅续跑已结束子代理时生效：本次续跑总超时秒数",
    )

    @model_validator(mode="after")
    def require_target(self) -> SendSubagentInput:
        if bool(self.subagent_id.strip()) == bool(self.workflow_id.strip()):
            raise ValueError("必须且只能指定 subagent_id 或 workflow_id 之一")
        return self


class CancelSubagentInput(Model):
    subagent_id: str = Field(
        default="",
        max_length=64,
        description="要停止的子代理 ID（与 workflow_id 二选一）",
    )
    workflow_id: str = Field(
        default="",
        max_length=64,
        description="要整体停止的多子代理工作流 ID（与 subagent_id 二选一）",
    )
    reason: str = Field(
        default="",
        max_length=300,
        description="可选：停止原因说明（如已跑偏、卡死或群友取消需求）",
    )

    @model_validator(mode="after")
    def require_target(self) -> CancelSubagentInput:
        if bool(self.subagent_id.strip()) == bool(self.workflow_id.strip()):
            raise ValueError("必须且只能指定 subagent_id 或 workflow_id 之一")
        return self


def _derive_title(title: str, task: str) -> str:
    cleaned = " ".join(title.strip().split())
    if cleaned:
        return cleaned[:80]
    first_line = next((line.strip() for line in task.splitlines() if line.strip()), "")
    compact = " ".join(first_line.split())
    return compact[:48] + ("…" if len(compact) > 48 else "") if compact else "后台子任务"


def _source_label(source: SteerSource) -> str:
    return "控制台管理员" if source == "operator" else "主会话"


def _truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"…[已截断，原长 {len(text)} 字]"


def _compact_json(value: JsonValue, limit: int) -> JsonValue:
    serialized = json.dumps(value, ensure_ascii=False)
    if len(serialized) <= limit:
        return value
    return _truncate_text(serialized, limit)


def _compact_entry(entry: JsonObject, per_entry_limit: int) -> JsonObject:
    kind = entry.get("kind")
    result: JsonObject = {"kind": kind, "turn": entry.get("turn"), "at": entry.get("at")}
    if kind == "task":
        result["title"] = entry.get("title")
        result["task"] = _truncate_text(str(entry.get("task") or ""), per_entry_limit)
        if hint := str(entry.get("context_hint") or ""):
            result["context_hint"] = _truncate_text(hint, per_entry_limit // 2)
        if profile := str(entry.get("profile") or ""):
            result["profile"] = profile
        return result
    if kind == "steer":
        result["resume"] = bool(entry.get("resume"))
        raw_msgs = entry.get("messages")
        msgs: list[JsonValue] = []
        if isinstance(raw_msgs, list):
            for item in raw_msgs:
                if isinstance(item, dict):
                    msgs.append(
                        {
                            "source": str(item.get("source") or ""),
                            "text": _truncate_text(str(item.get("text") or ""), per_entry_limit),
                        }
                    )
        result["messages"] = msgs
        return result
    if kind == "call":
        result["name"] = entry.get("name")
        result["arguments"] = _compact_json(entry.get("arguments"), per_entry_limit // 2)
        raw_res = entry.get("result")
        if isinstance(raw_res, dict):
            compact_res: JsonObject = {"status": raw_res.get("status")}
            if raw_res.get("message"):
                compact_res["message"] = _truncate_text(str(raw_res["message"]), 400)
            if raw_res.get("error_type"):
                compact_res["error_type"] = raw_res.get("error_type")
            if raw_res.get("data") is not None:
                compact_res["data"] = _compact_json(raw_res["data"], per_entry_limit // 2)
            result["result"] = compact_res
        else:
            result["result"] = None
        return result
    if kind in ("assistant", "summary", "other", "transfer"):
        if entry.get("label"):
            result["label"] = entry.get("label")
        result["text"] = _truncate_text(str(entry.get("text") or ""), per_entry_limit)
        return result
    if kind == "notice":
        raw_notices = entry.get("messages")
        result["messages"] = (
            [_truncate_text(str(m), 500) for m in raw_notices]
            if isinstance(raw_notices, list)
            else []
        )
        return result
    if kind == "boundary":
        result["outcome"] = entry.get("outcome")
        return result
    if kind == "media":
        result["items"] = entry.get("items")
        return result
    return {k: _compact_json(v, per_entry_limit // 2) for k, v in entry.items()}


class _LiveNapCat:
    """按 bot_id 实时解析当前活跃 NapCat 连接，避免后台长任务持有重连前的旧连接。"""

    def __init__(
        self,
        get_napcat: Callable[[str], NapCatConnection] | None,
        bot_id: str,
        fallback: NapCatConnection,
    ) -> None:
        self._get_napcat = get_napcat
        self._bot_id = bot_id
        self._fallback = fallback

    async def call(
        self, action: str, params: JsonObject, *, timeout: float | None = None
    ) -> JsonValue:
        conn = self._get_napcat(self._bot_id) if self._get_napcat is not None else self._fallback
        return await conn.call(action, params, timeout=timeout)


class WorkspaceInspector(Protocol):
    """只读查看当前工作区运行中/排队中命令的轻量协议，避免子代理模块反向依赖工作区实现。"""

    def inspect_active(self, owner: str = "", *, tail_bytes: int = 1500) -> list[JsonObject]: ...


WakeCallback = Callable[[ConversationScope, str, str, str, str, str], Awaitable[bool]]
RecordCallback = Callable[..., None]
MediaCallback = Callable[[str, str, GeneratedMedia], bool]
SessionIdLookup = Callable[[str], str]


@dataclass
class SubagentRecord:
    id: str
    scope: ConversationScope
    parent_session_id: str
    title: str
    task: str
    context_hint: str
    model: ModelSession | None
    state: SubagentState
    created_at: float
    started_at: float
    updated_at: float
    last_activity_at: float
    max_steps: int
    timeout_seconds: float
    check_in_seconds: float | None
    profile: SubagentProfile = "general"
    tool_categories: tuple[str, ...] = ()
    reasoning_effort: ReasoningEffort | None = None
    workflow_id: str | None = None
    node_key: str | None = None
    depends_on_ids: tuple[str, ...] = ()
    depends_on_keys: tuple[str, ...] = ()
    wake_policy: Literal["on_complete", "silent"] = "on_complete"
    discovered_tools: OrderedSet = field(default_factory=OrderedSet)
    read_workspace: Callable[[str], Awaitable[bytes]] | None = None
    write_workspace: Callable[..., Awaitable[None]] | None = None
    fallback_napcat: NapCatConnection | None = None
    fallback_generated_media: OrderedDict[str, GeneratedMedia] | None = None
    finished_at: float | None = None
    steps: int = 0
    total_steps: int = 0
    current_tool: str = ""
    current_tool_started_at: float | None = None
    last_tool: str = ""
    report: str = ""
    error: str = ""
    retry_count: int = 0
    consecutive_retries: int = 0
    last_request_error: str = ""
    generated_ids: list[str] = field(default_factory=list)
    checkpoints: list[ProgressCheckpoint] = field(default_factory=list)
    artifacts: list[ArtifactRef] = field(default_factory=list)
    retained_bytes: int = 0
    cancel_requested: bool = False
    stop_reason: str = ""
    suppress_wake: bool = False
    skip_terminal_progression: bool = False
    wrapping_up: bool = False
    time_warned: bool = False
    task_handle: asyncio.Task[None] | None = None
    watchdog_handle: asyncio.Task[None] | None = None
    inbox: deque[tuple[SteerSource, str]] = field(default_factory=deque)
    stall_notices_sent: int = 0
    last_stall_notice_at: float = 0.0
    run_generation: int = 1
    event_seq: int = 0

    @property
    def active(self) -> bool:
        return self.state in LIVE_SUBAGENT_STATES

    @property
    def executing(self) -> bool:
        return self.state in EXECUTING_SUBAGENT_STATES

    @property
    def latest_checkpoint(self) -> ProgressCheckpoint | None:
        return self.checkpoints[-1] if self.checkpoints else None

    def measure(self) -> int:
        if self.model is None:
            return 0
        return len(json.dumps(self.model.items, ensure_ascii=False).encode("utf-8"))

    def elapsed(self, now: float | None = None) -> float:
        if self.state in ("waiting", "queued", "skipped") and self.total_steps == 0:
            return 0.0
        ref = time.time() if now is None else now
        end = self.finished_at if (not self.executing and self.finished_at is not None) else ref
        return round(max(0.0, end - self.started_at), 1)

    def idle_seconds(self, now: float | None = None) -> float:
        if not self.executing:
            return 0.0
        ref = time.time() if now is None else now
        return round(max(0.0, ref - self.last_activity_at), 1)

    def summary(
        self,
        now: float | None = None,
        *,
        live_execution: JsonObject | None = None,
    ) -> JsonObject:
        ref = time.time() if now is None else now
        model = self.model
        latest = self.latest_checkpoint
        return {
            "subagent_id": self.id,
            "scope_key": self.scope.key,
            "title": self.title,
            "profile": self.profile,
            "workflow_id": self.workflow_id,
            "node_key": self.node_key,
            "depends_on": [dep for dep in (self.depends_on_keys or self.depends_on_ids)],
            "state": self.state,
            "turns": model.turn if model else 0,
            "step": self.steps,
            "total_steps": self.total_steps,
            "max_steps": self.max_steps,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "last_activity_at": self.last_activity_at,
            "elapsed_seconds": self.elapsed(ref),
            "idle_seconds": self.idle_seconds(ref),
            "timeout_seconds": self.timeout_seconds,
            "check_in_seconds": self.check_in_seconds,
            "current_tool": self.current_tool,
            "current_tool_started_at": self.current_tool_started_at,
            "last_tool": self.last_tool,
            "live_execution": live_execution,
            "model": model.settings.model if model else "",
            "context": model.context_state if model else {},
            "retained_bytes": self.retained_bytes,
            "generated_ids": [gid for gid in self.generated_ids],
            "progress": latest.public() if latest is not None else None,
            "artifacts": [art.public() for art in self.artifacts],
            "pending_steers": len(self.inbox),
            "retry_count": self.retry_count,
            "consecutive_retries": self.consecutive_retries,
            "last_request_error": self.last_request_error,
            "error": self.error,
            "can_resume": (
                (model is not None and not self.active)
                or (self.state == "skipped" and self.model is None)
            ),
        }

    def action_summary(
        self,
        now: float | None = None,
        *,
        live_execution: JsonObject | None = None,
    ) -> JsonObject:
        ref = time.time() if now is None else now
        payload: JsonObject = {
            "subagent_id": self.id,
            "title": self.title,
            "profile": self.profile,
            "state": self.state,
            "step": self.steps,
            "max_steps": self.max_steps,
            "elapsed_seconds": self.elapsed(ref),
            "idle_seconds": self.idle_seconds(ref),
        }
        if self.workflow_id:
            payload["workflow_id"] = self.workflow_id
        if self.node_key:
            payload["node_key"] = self.node_key
        if self.current_tool:
            payload["current_tool"] = self.current_tool
        elif self.last_tool:
            payload["last_tool"] = self.last_tool
        if live_execution is not None:
            payload["live_command"] = live_execution.get("command_preview", "")
        if latest := self.latest_checkpoint:
            payload["stage"] = latest.stage
            if latest.percent is not None:
                payload["percent"] = latest.percent
        if self.inbox:
            payload["pending_steers"] = len(self.inbox)
        if self.retry_count > 0:
            payload["retry_count"] = self.retry_count
        if self.consecutive_retries > 0:
            payload["consecutive_retries"] = self.consecutive_retries
        if self.last_request_error:
            payload["last_request_error"] = self.last_request_error
        return payload

    def detail(
        self,
        *,
        since: int | None = None,
        board: SharedBlackboard | None = None,
        live_execution: JsonObject | None = None,
    ) -> JsonObject:
        now = time.time()
        model = self.model
        entries: JsonValue = None
        if model is None:
            entries = []
        elif since != model.version:
            entries = [entry for entry in project(model)]
        return {
            **self.summary(now, live_execution=live_execution),
            "task": self.task,
            "context_hint": self.context_hint,
            "report": self.report,
            "version": model.version if model else 0,
            "checkpoints": [cp.public() for cp in self.checkpoints],
            "blackboard": board.snapshot(include_values=False) if board is not None else None,
            "queued_steers": [
                {"source": _source_label(src), "text": text} for src, text in self.inbox
            ],
            "entries": entries,
        }


@dataclass
class WorkflowRecord:
    id: str
    scope: ConversationScope
    parent_session_id: str
    title: str
    description: str
    failure_policy: FailurePolicy
    wake_policy: WakePolicy
    max_parallel: int
    state: WorkflowState
    created_at: float
    updated_at: float
    node_keys: list[str]
    key_to_id: dict[str, str]
    blackboard: SharedBlackboard = field(default_factory=SharedBlackboard)
    finished_at: float | None = None
    cancel_requested: bool = False
    run_generation: int = 1
    settled_generation: int = 0
    event_seq: int = 0

    @property
    def active(self) -> bool:
        return self.state == "running"

    def elapsed(self, now: float | None = None) -> float:
        ref = time.time() if now is None else now
        end = self.finished_at if (not self.active and self.finished_at is not None) else ref
        return round(max(0.0, end - self.created_at), 1)

    def node_records(self, records: OrderedDict[str, SubagentRecord]) -> list[SubagentRecord]:
        return [
            rec
            for key in self.node_keys
            if (rec := records.get(self.key_to_id[key])) is not None
        ]

    def summary(
        self, records: OrderedDict[str, SubagentRecord], now: float | None = None
    ) -> JsonObject:
        ref = time.time() if now is None else now
        nodes = self.node_records(records)
        counts: dict[str, int] = {
            "total": len(nodes),
            "completed": 0,
            "running": 0,
            "queued": 0,
            "waiting": 0,
            "failed": 0,
            "skipped": 0,
        }
        node_views: list[JsonValue] = []
        for rec in nodes:
            if rec.state in ("completed", "step_limit"):
                counts["completed"] += 1
            elif rec.executing:
                counts["running"] += 1
            elif rec.state == "queued":
                counts["queued"] += 1
            elif rec.state == "waiting":
                counts["waiting"] += 1
            elif rec.state == "skipped":
                counts["skipped"] += 1
            else:
                counts["failed"] += 1
            latest = rec.latest_checkpoint
            node_item: JsonObject = {
                "key": rec.node_key or rec.id,
                "subagent_id": rec.id,
                "title": rec.title,
                "profile": rec.profile,
                "state": rec.state,
                "depends_on": [dep for dep in rec.depends_on_keys],
                "step": rec.steps,
                "max_steps": rec.max_steps,
                "elapsed_seconds": rec.elapsed(ref),
                "current_tool": rec.current_tool,
                "retry_count": rec.retry_count,
                "consecutive_retries": rec.consecutive_retries,
                "last_request_error": rec.last_request_error,
                "error": rec.error,
                "artifact_count": len(rec.artifacts),
            }
            if latest is not None:
                node_item["stage"] = latest.stage
                if latest.percent is not None:
                    node_item["percent"] = latest.percent
            node_views.append(node_item)
        return {
            "workflow_id": self.id,
            "scope_key": self.scope.key,
            "title": self.title,
            "description": self.description,
            "state": self.state,
            "failure_policy": self.failure_policy,
            "wake_policy": self.wake_policy,
            "max_parallel": self.max_parallel,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "elapsed_seconds": self.elapsed(ref),
            "counts": {k: v for k, v in counts.items()},
            "nodes": node_views,
            "blackboard_entries": len(self.blackboard.entries),
            "artifact_count": len(self.blackboard.artifacts),
        }

    def detail(
        self,
        records: OrderedDict[str, SubagentRecord],
        *,
        live_lookup: Callable[[SubagentRecord], JsonObject | None] | None = None,
    ) -> JsonObject:
        now = time.time()
        nodes = self.node_records(records)
        return {
            **self.summary(records, now),
            "subagents": [
                rec.summary(now, live_execution=live_lookup(rec) if live_lookup else None)
                for rec in nodes
            ],
            "blackboard": self.blackboard.snapshot(include_values=True),
        }
