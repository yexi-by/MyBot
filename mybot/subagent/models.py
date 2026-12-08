"""后台子代理数据契约、参数模型、运行记录与唤醒格式化。"""

import asyncio
import json
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import Field, field_validator

from ..contracts import (
    ConversationScope,
    GeneratedMedia,
    JsonObject,
    JsonValue,
    Model,
    NapCatConnection,
)
from ..providers import ModelSession
from ..session_view import project
from ..settings import ReasoningEffort, validate_subagent_timeout
from ..spill import OutputSpillStore

CATEGORY_LABELS = {"subagent": "子任务委派"}
DEFAULT_MAX_STEPS, MIN_MAX_STEPS, MAX_MAX_STEPS = 80, 0, 10_000
DEFAULT_TIMEOUT_SECONDS, MIN_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS = 1800.0, 0.0, 86_400.0
DEFAULT_MAX_DEPTH = 2
MAX_RETAINED_SUBAGENTS = 120
MAX_PARALLEL_READ_TOOLS = 16
REPEAT_BLOCK_THRESHOLD = 10
DEFAULT_REPORT_LIMIT, MAX_REPORT_LIMIT = 32_000, 128_000
MAX_INSPECT_ENTRY_CHARS, MAX_INSPECT_TOTAL_CHARS = 12_000, 64_000

SubagentState = Literal[
    "queued", "running", "retrying", "compacting",
    "completed", "failed", "cancelled",
]
SteerSource = Literal["main_agent", "operator", "subagent"]
CancelSource = Literal["main_agent", "operator", "subagent", "system"]
EXECUTING_STATES = frozenset({"running", "retrying", "compacting"})
LIVE_STATES = frozenset({"queued", "running", "retrying", "compacting"})
_EVENT_LABELS = {
    "completed": "已完成",
    "step_limit": "已达步数阈值（仍在运行）",
    "timeout": "已超时限阈值（仍在运行）",
    "failed": "运行失败",
}


class SubagentNotFound(LookupError):
    """子代理不存在、不属于当前会话或已被淘汰。"""


class SubagentBusyError(RuntimeError):
    """子代理队列达到上限，或当前状态不允许该操作。"""


class SpawnSubagentInput(Model):
    task: str = Field(min_length=1, max_length=20_000, description="任务目标、输入与产出要求")
    title: str = Field(default="", max_length=80, description="简短标题；留空从 task 截取")
    context_hint: str = Field(default="", max_length=8_000, description="补充背景（可选）")
    reasoning_effort: ReasoningEffort | None = Field(default=None, description="思考等级覆盖")
    max_steps: int | None = Field(
        default=None,
        ge=MIN_MAX_STEPS,
        le=MAX_MAX_STEPS,
        description="步数提醒阈值（到达后仅提醒主控而不终止；0=不提醒）",
    )
    timeout_seconds: float | None = Field(
        default=None,
        ge=MIN_TIMEOUT_SECONDS,
        le=MAX_TIMEOUT_SECONDS,
        description="超时提醒秒数（到达后仅提醒主控而不终止；0=不提醒，非 0 须 ≥ 30）",
    )

    @field_validator("timeout_seconds")
    @classmethod
    def _check_timeout(cls, value: float | None) -> float | None:
        return None if value is None else validate_subagent_timeout(value)


class ListSubagentsInput(Model):
    include_finished: bool = Field(default=True, description="是否包含近期已结束的子代理")


class InspectSubagentInput(Model):
    subagent_id: str = Field(min_length=1, max_length=64, description="子代理 ID")
    tail: int = Field(default=12, ge=1, le=120, description="返回可见轨迹条数")
    offset: int | None = Field(default=None, ge=0, description="0 基起始条目偏移")
    include_report: bool = Field(default=True, description="是否附带最新报告文本")
    report_offset: int = Field(default=0, ge=0, description="报告字符起始偏移")
    report_limit: int = Field(default=DEFAULT_REPORT_LIMIT, ge=1, le=MAX_REPORT_LIMIT, description="单次返回报告上限")


class SendSubagentInput(Model):
    subagent_id: str = Field(min_length=1, max_length=64, description="目标子代理 ID")
    message: str = Field(min_length=1, max_length=12_000, description="消息或续跑指令")
    extra_steps: int | None = Field(
        default=None,
        ge=MIN_MAX_STEPS,
        le=MAX_MAX_STEPS,
        description="步数提醒阈值（运行中表示再执行多少步后提醒；续跑表示新一轮阈值；0=关闭）",
    )
    timeout_seconds: float | None = Field(
        default=None,
        ge=MIN_TIMEOUT_SECONDS,
        le=MAX_TIMEOUT_SECONDS,
        description="超时提醒秒数（运行中表示从此刻起多少秒后提醒；0=关闭，非 0 须 ≥ 30）",
    )

    @field_validator("timeout_seconds")
    @classmethod
    def _check_timeout(cls, value: float | None) -> float | None:
        return None if value is None else validate_subagent_timeout(value)


class CancelSubagentInput(Model):
    subagent_id: str = Field(min_length=1, max_length=64, description="要停止的子代理 ID")
    reason: str = Field(default="", max_length=300, description="停止原因（可选）")


def _derive_title(title: str, task: str) -> str:
    if cleaned := " ".join(title.strip().split()):
        return cleaned[:80]
    first = " ".join(next((ln.strip() for ln in task.splitlines() if ln.strip()), "").split())
    return (first[:48] + "…" if len(first) > 48 else first) if first else "后台子任务"


def _source_label(source: SteerSource, sender_id: str = "") -> str:
    if source == "operator":
        return "控制台管理员"
    if source == "subagent":
        return f"子代理({sender_id})" if sender_id else "子代理"
    return "主会话"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}…[已截断，原长 {len(text)} 字]"


def _compact_json(value: JsonValue, limit: int) -> JsonValue:
    raw = json.dumps(value, ensure_ascii=False)
    return value if len(raw) <= limit else _clip(raw, limit)


def _compact_entry(entry: JsonObject, limit: int) -> JsonObject:
    out: JsonObject = {}
    for k, v in entry.items():
        if k in ("kind", "turn", "at", "name", "resume", "items", "outcome", "label"):
            out[k] = v
        elif isinstance(v, str):
            out[k] = _clip(v, limit)
        elif k == "result" and isinstance(v, dict):
            res: JsonObject = {"status": v.get("status")}
            if v.get("message"):
                res["message"] = _clip(str(v["message"]), 1000)
            if v.get("error_type"):
                res["error_type"] = v["error_type"]
            if v.get("data") is not None:
                res["data"] = _compact_json(v["data"], limit // 2)
            out[k] = res
        elif k == "messages" and entry.get("kind") == "steer" and isinstance(v, list):
            out[k] = [
                {"source": str(m.get("source") or ""), "text": _clip(str(m.get("text") or ""), limit)}
                for m in v
                if isinstance(m, dict)
            ]
        else:
            out[k] = _compact_json(v, limit // 2)
    return out


class _LiveNapCat:
    """按 bot_id 实时解析活跃 NapCat 连接，避免后台任务持有重连前旧连接。"""

    def __init__(
        self, get_napcat: Callable[[str], NapCatConnection] | None, bot_id: str, fallback: NapCatConnection
    ) -> None:
        self._get, self._bot_id, self._fallback = get_napcat, bot_id, fallback

    async def call(self, action: str, params: JsonObject, *, timeout: float | None = None) -> JsonValue:
        conn = self._get(self._bot_id) if self._get is not None else self._fallback
        return await conn.call(action, params, timeout=timeout)


class WorkspaceInspector(Protocol):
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
    parent_subagent_id: str = ""
    depth: int = 0
    reasoning_effort: ReasoningEffort | None = None
    spill_store: OutputSpillStore = field(default_factory=OutputSpillStore)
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
    cancel_requested: bool = False
    suppress_wake: bool = False
    step_notice_sent: bool = False
    timeout_notice_sent: bool = False
    task_handle: asyncio.Task[None] | None = None
    timeout_watch_handle: asyncio.Task[None] | None = None
    inbox: deque[tuple[SteerSource, str, str]] = field(default_factory=deque)
    run_generation: int = 1
    event_seq: int = 0

    @property
    def active(self) -> bool:
        return self.state in LIVE_STATES

    @property
    def executing(self) -> bool:
        return self.state in EXECUTING_STATES

    def touch(self) -> float:
        ts = time.time()
        self.last_activity_at = self.updated_at = ts
        return ts

    def elapsed(self, now: float | None = None) -> float:
        if self.state == "queued" and self.total_steps == 0:
            return 0.0
        ref = time.time() if now is None else now
        end = self.finished_at if (not self.executing and self.finished_at is not None) else ref
        return round(max(0.0, end - self.started_at), 1)

    def idle_seconds(self, now: float | None = None) -> float:
        if not self.executing:
            return 0.0
        return round(max(0.0, (time.time() if now is None else now) - self.last_activity_at), 1)

    def summary(self, now: float | None = None, *, live_execution: JsonObject | None = None) -> JsonObject:
        ref = time.time() if now is None else now
        m = self.model
        return {
            "subagent_id": self.id, "scope_key": self.scope.key,
            "parent_subagent_id": self.parent_subagent_id, "depth": self.depth,
            "title": self.title, "state": self.state, "turns": m.turn if m else 0,
            "step": self.steps, "total_steps": self.total_steps, "max_steps": self.max_steps,
            "created_at": self.created_at, "started_at": self.started_at,
            "updated_at": self.updated_at, "finished_at": self.finished_at,
            "last_activity_at": self.last_activity_at,
            "elapsed_seconds": self.elapsed(ref), "idle_seconds": self.idle_seconds(ref),
            "timeout_seconds": self.timeout_seconds,
            "step_notice_sent": self.step_notice_sent,
            "timeout_notice_sent": self.timeout_notice_sent,
            "current_tool": self.current_tool, "current_tool_started_at": self.current_tool_started_at,
            "last_tool": self.last_tool, "live_execution": live_execution,
            "model": m.settings.model if m else "", "context": m.context_state if m else {},
            "generated_ids": list(self.generated_ids), "pending_steers": len(self.inbox),
            "retry_count": self.retry_count, "consecutive_retries": self.consecutive_retries,
            "last_request_error": self.last_request_error, "error": self.error,
            "can_resume": m is not None and not self.active,
        }

    def action_summary(self, now: float | None = None, *, live_execution: JsonObject | None = None) -> JsonObject:
        out: JsonObject = {
            "subagent_id": self.id, "title": self.title, "state": self.state,
            "step": self.steps, "max_steps": self.max_steps, "elapsed_seconds": self.elapsed(now),
        }
        if self.parent_subagent_id:
            out["parent_subagent_id"], out["depth"] = self.parent_subagent_id, self.depth
        if self.current_tool:
            out["current_tool"] = self.current_tool
        elif self.last_tool:
            out["last_tool"] = self.last_tool
        if live_execution is not None:
            out["live_command"] = live_execution.get("command_preview", "")
        if self.inbox:
            out["pending_steers"] = len(self.inbox)
        if self.retry_count > 0:
            out["retry_count"] = self.retry_count
        if self.step_notice_sent:
            out["step_notice_sent"] = True
        if self.timeout_notice_sent:
            out["timeout_notice_sent"] = True
        if self.error:
            out["error"] = self.error
        return out

    def detail(self, *, since: int | None = None, live_execution: JsonObject | None = None) -> JsonObject:
        m = self.model
        entries: JsonValue = [] if m is None else (list(project(m)) if since != m.version else None)
        return {
            **self.summary(live_execution=live_execution),
            "task": self.task, "context_hint": self.context_hint, "report": self.report,
            "version": m.version if m else 0,
            "queued_steers": [{"source": _source_label(s, sid), "text": t} for s, sid, t in self.inbox],
            "entries": entries,
        }


def _fmt_seconds(seconds: float) -> str:
    val = float(seconds)
    return str(int(val)) if val.is_integer() else f"{val:g}"


def format_wakeup(
    record: SubagentRecord,
    event_type: str,
    *,
    live_execution: JsonObject | None = None,
) -> str:
    limit_txt = "∞" if record.max_steps == 0 else str(record.max_steps)
    meta = [
        f"状态：{record.state}",
        f"步数：{record.steps}/{limit_txt}（累计 {record.total_steps}）",
        f"耗时：{record.elapsed()} 秒",
    ]
    if event_type in ("step_limit", "timeout"):
        if event_type == "timeout" and record.timeout_seconds > 0:
            meta.append(f"时限阈值：{_fmt_seconds(record.timeout_seconds)} 秒")
        if idle := record.idle_seconds():
            meta.append(f"静默：{idle} 秒")
        if record.current_tool:
            meta.append(f"当前工具：{record.current_tool}")
        elif record.last_tool:
            meta.append(f"最近工具：{record.last_tool}")
        if live_execution is not None:
            cmd = live_execution.get("command_preview")
            if isinstance(cmd, str) and cmd.strip():
                meta.append(f"当前命令：{_clip(cmd.strip(), 160)}")
    if record.parent_subagent_id:
        meta.append(f"父任务：{record.parent_subagent_id}")
    if record.retry_count > 0:
        meta.append(f"重试：{record.retry_count} 次")
    if record.generated_ids:
        meta.append("生成媒体：" + "、".join(record.generated_ids))
    lines = [
        f"[子代理 {record.id}（{record.title}）{_EVENT_LABELS.get(event_type, event_type)}]",
        "｜".join(meta),
    ]
    if event_type == "timeout":
        lines.append(
            f"说明：已运行超过 {_fmt_seconds(record.timeout_seconds)} 秒提醒阈值，系统未强制终止，子代理仍在后台继续执行。"
            "请按需调用 subagent__inspect 检查进展、subagent__send 纠偏或重设下次提醒（可传 extra_steps / timeout_seconds，0=关闭）、"
            "subagent__cancel 终止任务；若确认健康运行可无需操作，等待完成回执。"
        )
    elif event_type == "step_limit":
        lines.append(
            f"说明：本轮已执行满 {record.max_steps} 步并将继续下一步，系统未强制终止。"
            "请按需调用 subagent__inspect 检查进展、subagent__send 纠偏或重设下次提醒（可传 extra_steps / timeout_seconds，0=关闭）、"
            "subagent__cancel 终止任务；若确认健康运行可无需操作，等待完成回执。"
        )
    elif event_type == "failed":
        lines.append(f"原因：{record.error or '未知错误'}")
        if record.last_request_error and record.last_request_error not in record.error:
            lines.append(f"最近模型错误：{record.last_request_error}")
    if report := record.report.strip():
        if len(report) > DEFAULT_REPORT_LIMIT:
            lines.append(f"汇报内容：\n{report[:DEFAULT_REPORT_LIMIT]}")
            lines.append(
                f"[共 {len(report)} 字，已显示前 {DEFAULT_REPORT_LIMIT} 字；"
                f'后续请调用 subagent__inspect(subagent_id="{record.id}", report_offset={DEFAULT_REPORT_LIMIT})]'
            )
        else:
            lines.append(f"汇报内容：\n{report}")
    elif event_type == "completed":
        lines.append("汇报内容：（未输出正文报告）")
    return "\n".join(lines)
