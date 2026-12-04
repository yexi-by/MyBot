"""有界内存定时唤醒服务；不落盘持久化，进程重启后清空。"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from pydantic import Field, model_validator

from .contracts import (
    ConversationScope,
    JsonObject,
    JsonValue,
    Model,
    ToolContext,
    ToolDefinition,
    ToolResult,
    model_binding,
)

logger = logging.getLogger(__name__)

CATEGORY_LABELS = {"timer": "定时提醒"}

MAX_TOTAL_TIMERS = 256
MAX_SCOPE_TIMERS = 32
MIN_DELAY_SECONDS = 5.0
MAX_DELAY_SECONDS = 7 * 86_400.0
MAX_NOTE_LENGTH = 4000


def parse_due_at_delay(raw: str, *, now: float | None = None) -> float:
    """解析 ISO-8601 到期时间戳并换算为距今延时秒数；无时区时按本机时区处理。"""
    text = raw.strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"due_at 不是有效的 ISO-8601 时间戳：{text}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    ref = time.time() if now is None else now
    delay = parsed.timestamp() - ref
    if delay < MIN_DELAY_SECONDS:
        raise ValueError(f"due_at 距当前时间不足 {int(MIN_DELAY_SECONDS)} 秒或已过期")
    if delay > MAX_DELAY_SECONDS:
        raise ValueError(f"due_at 超出最大延时上限（{int(MAX_DELAY_SECONDS // 86_400)} 天）")
    return delay


class ScheduleTimerInput(Model):
    delay_seconds: float | None = Field(
        default=None,
        ge=MIN_DELAY_SECONDS,
        le=MAX_DELAY_SECONDS,
        description="多少秒后唤醒当前会话（5–604800 秒，即 7 天内；与 due_at 二选一）",
    )
    due_at: str | None = Field(
        default=None,
        max_length=64,
        description="到期 ISO-8601 时间戳（如 2026-12-04T22:30:00+08:00 或 Z；与 delay_seconds 二选一）",
    )
    note: str = Field(
        min_length=1,
        max_length=MAX_NOTE_LENGTH,
        description=f"到期唤醒时的提醒内容（最多 {MAX_NOTE_LENGTH} 字）",
    )

    @model_validator(mode="after")
    def require_single_schedule_mode(self) -> ScheduleTimerInput:
        has_delay = self.delay_seconds is not None
        has_due = bool(self.due_at and self.due_at.strip())
        if has_delay == has_due:
            raise ValueError("必须且只能指定 delay_seconds 或 due_at 之一")
        return self


class ListTimersInput(Model):
    pass


class CancelTimerInput(Model):
    timer_id: str = Field(min_length=1, max_length=64, description="要取消的定时器 ID")


@dataclass
class TimerEntry:
    id: str
    scope: ConversationScope
    created_at: float
    due_at: float
    delay_seconds: float
    note: str
    task: asyncio.Task[None]

    def public(self, *, include_scope: bool = False) -> JsonObject:
        now = time.time()
        payload: JsonObject = {
            "timer_id": self.id,
            "created_at": round(self.created_at, 3),
            "due_at": round(self.due_at, 3),
            "remaining_seconds": round(max(0.0, self.due_at - now), 1),
            "delay_seconds": round(self.delay_seconds, 3),
            "note": self.note,
        }
        if include_scope:
            payload["scope_key"] = self.scope.key
        return payload


FireCallback = Callable[[ConversationScope, str, str], Awaitable[None]]


class TimerManager:
    def __init__(self, on_fire: FireCallback) -> None:
        self.on_fire = on_fire
        self.timers: dict[str, TimerEntry] = {}
        self.closed = False

    def schedule(self, scope: ConversationScope, delay_seconds: float, note: str) -> TimerEntry:
        if self.closed:
            raise ValueError("服务正在关闭，无法创建新的定时提醒")
        cleaned_note = note.strip()
        if not cleaned_note:
            raise ValueError("提醒内容不能为空")
        if len(cleaned_note) > MAX_NOTE_LENGTH:
            raise ValueError(f"提醒内容超过 {MAX_NOTE_LENGTH} 字上限")
        if len(self.timers) >= MAX_TOTAL_TIMERS:
            raise ValueError(f"全局活动定时器已达上限（{MAX_TOTAL_TIMERS} 个）")
        scope_count = sum(1 for item in self.timers.values() if item.scope == scope)
        if scope_count >= MAX_SCOPE_TIMERS:
            raise ValueError(f"当前会话的活动定时器已达上限（{MAX_SCOPE_TIMERS} 个）")
        timer_id = "tmr_" + uuid4().hex[:10]
        now = time.time()
        due_at = now + delay_seconds

        async def runner() -> None:
            try:
                await asyncio.sleep(delay_seconds)
            except asyncio.CancelledError:
                return
            entry = self.timers.pop(timer_id, None)
            if entry is None or self.closed:
                return
            try:
                await self.on_fire(entry.scope, entry.id, entry.note)
            except Exception:
                logger.exception("timer_fire_failed id=%s scope=%s", entry.id, entry.scope.key)

        task = asyncio.create_task(runner())
        entry = TimerEntry(
            id=timer_id,
            scope=scope,
            created_at=now,
            due_at=due_at,
            delay_seconds=delay_seconds,
            note=cleaned_note,
            task=task,
        )
        self.timers[timer_id] = entry
        return entry

    def list_for_scope(self, scope: ConversationScope) -> list[JsonValue]:
        items = sorted(
            (item for item in self.timers.values() if item.scope == scope),
            key=lambda item: item.due_at,
        )
        return [item.public() for item in items]

    def snapshot(self) -> list[JsonValue]:
        items = sorted(self.timers.values(), key=lambda item: item.due_at)
        return [item.public(include_scope=True) for item in items]

    def cancel(self, timer_id: str, *, scope: ConversationScope | None = None) -> bool:
        entry = self.timers.get(timer_id)
        if entry is None:
            return False
        if scope is not None and entry.scope != scope:
            return False
        self.timers.pop(timer_id, None)
        entry.task.cancel()
        return True

    async def close(self) -> None:
        self.closed = True
        tasks = [entry.task for entry in self.timers.values()]
        self.timers.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def build_tools(manager: TimerManager) -> list[ToolDefinition]:
    async def schedule_tool(context: ToolContext, request: ScheduleTimerInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := context.recheck():
            return denied
        try:
            delay = (
                request.delay_seconds
                if request.delay_seconds is not None
                else parse_due_at_delay(request.due_at or "")
            )
            entry = manager.schedule(context.scope, delay, request.note)
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")
        return ToolResult.success(entry.public())

    async def list_tool(context: ToolContext, _request: ListTimersInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        items = manager.list_for_scope(context.scope)
        return ToolResult.success({"timers": items, "total": len(items)})

    async def cancel_tool(context: ToolContext, request: CancelTimerInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := context.recheck():
            return denied
        removed = manager.cancel(request.timer_id.strip(), scope=context.scope)
        if not removed:
            return ToolResult.failure(
                "未找到属于当前会话的该定时器（可能已触发或已取消）", "TimerNotFound"
            )
        return ToolResult.success({"cancelled": request.timer_id.strip()})

    return [
        ToolDefinition(
            "timer__schedule",
            "设定定时唤醒提醒（支持 delay_seconds 或 ISO-8601 due_at，5 秒至 7 天内，仅存内存），到期自动唤醒当前会话。",
            "timer",
            model_binding(ScheduleTimerInput, schedule_tool),
            title="创建定时提醒",
        ),
        ToolDefinition(
            "timer__list",
            "查看当前会话待触发的定时提醒。",
            "timer",
            model_binding(ListTimersInput, list_tool),
            concurrency_safe=True,
            title="查看定时提醒",
        ),
        ToolDefinition(
            "timer__cancel",
            "取消当前会话指定的未到期定时提醒。",
            "timer",
            model_binding(CancelTimerInput, cancel_tool),
            title="取消定时提醒",
        ),
    ]
