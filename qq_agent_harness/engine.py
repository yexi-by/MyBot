"""统一智能体工具执行引擎与无进展循环防卫，供主会话与后台子代理共用。"""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .contracts import JsonObject, ToolContext, ToolDefinition, ToolResult
from .providers import ToolCall
from .registry import ToolRegistry

type ExecutedCalls = dict[str, tuple[str, JsonObject, ToolResult]]


class LoopGuard:
    """基于「工具名 + 规范化参数 + 结果指纹」的无进展重复调用检测器。"""

    def __init__(
        self,
        *,
        reminder_thresholds: tuple[int, ...],
        block_threshold: int,
        block_errors_only: bool,
        role_label: str = "智能体",
        ignored_tools: frozenset[str] = frozenset({"qq__search_tools"}),
    ) -> None:
        self.reminder_thresholds = reminder_thresholds
        self.block_threshold = block_threshold
        self.block_errors_only = block_errors_only
        self.role_label = role_label
        self.ignored_tools = ignored_tools
        self._signature: tuple[str, str, str] | None = None
        self._count = 0

    @property
    def repeat_count(self) -> int:
        return self._count

    def reset(self) -> None:
        self._signature = None
        self._count = 0

    def is_blocked(self, call: ToolCall) -> bool:
        if call.name in self.ignored_tools or self._signature is None:
            return False
        if self._count < self.block_threshold - 1:
            return False
        if self.block_errors_only and not self._signature[2].startswith("err:"):
            return False
        canon_args = json.dumps(call.arguments, sort_keys=True, ensure_ascii=False)
        return self._signature[0] == call.name and self._signature[1] == canon_args

    def observe(self, call: ToolCall, result: ToolResult) -> str | None:
        if call.name in self.ignored_tools:
            return None
        canon_args = json.dumps(call.arguments, sort_keys=True, ensure_ascii=False)
        outcome_fp = (
            f"err:{result.error_type}:{result.message}"
            if result.status != "ok"
            else "ok:" + json.dumps(result.data, sort_keys=True, ensure_ascii=False)[:1024]
        )
        sig = (call.name, canon_args, outcome_fp)
        if sig == self._signature:
            self._count += 1
        else:
            self._signature = sig
            self._count = 1
        if self._count not in self.reminder_thresholds:
            return None
        if self._count == self.reminder_thresholds[0]:
            return (
                "循环提醒：你已连续多次以相同参数调用同一工具且返回结果没有变化。"
                "请先仔细检查上一条工具结果，尝试更换参数、换用其他工具，或基于已有事实收尾。"
            )
        preview = canon_args if len(canon_args) <= 300 else canon_args[:300] + "…"
        return (
            f"循环警告：工具 {call.name}（参数 {preview}）已连续无进展重复调用 {self._count} 次。"
            "请勿再次发出完全相同的调用，立即更换方案或结束当前任务。"
        )


@dataclass
class ExecutionHooks:
    """调用执行期间的生命周期回调；允许调用方接入本地协作工具、观测状态与中断追踪。"""

    is_cancelled: Callable[[], bool]
    on_result: Callable[[ToolCall, ToolResult, int], str | None]
    tool_filter: Callable[[ToolDefinition], bool] | None = None
    local_tools: frozenset[str] = frozenset()
    local_executor: Callable[[ToolCall], Awaitable[ToolResult] | None] | None = None
    local_concurrency_safe: Callable[[str], bool] | None = None
    on_batch_start: Callable[[list[ToolCall]], None] | None = None
    on_batch_end: Callable[[list[ToolCall]], None] | None = None
    on_exclusive_start: Callable[[ToolCall], None] | None = None
    on_exclusive_end: Callable[[ToolCall, bool], None] | None = None
    should_yield: Callable[[], bool] | None = None
    yield_message: str = "收到新纠偏指令，暂停后续未开始的工具调用，请先响应最新指令"
    raise_on_cancel: bool = False
    denied_message: str = "当前执行上下文不允许调用该工具（对外发送或群管请交回主会话执行）"


async def _run_single(
    call: ToolCall,
    registry: ToolRegistry,
    context: ToolContext,
    hooks: ExecutionHooks,
) -> tuple[ToolResult, int]:
    started = time.monotonic()
    local_coro = hooks.local_executor(call) if hooks.local_executor is not None else None
    if local_coro is not None:
        result = await local_coro
    else:
        result = await registry.execute(
            context,
            call.name,
            call.arguments,
            tool_filter=hooks.tool_filter,
        )
    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    return result, duration_ms


async def execute_tool_calls(
    calls: list[ToolCall],
    *,
    registry: ToolRegistry,
    context: ToolContext,
    loop_guard: LoopGuard,
    hooks: ExecutionHooks,
    max_parallel: int = 8,
    executed: ExecutedCalls | None = None,
) -> list[str]:
    """按原顺序执行一批模型工具调用：连续只读调用自动并发，副作用工具独占顺序执行。"""
    reminders: list[str] = []
    idx = 0

    def is_local(name: str) -> bool:
        return hooks.local_executor is not None and name in hooks.local_tools

    def can_run_parallel(call: ToolCall) -> bool:
        if call.invalid:
            return False
        if executed is not None and call.id in executed:
            return False
        if loop_guard.is_blocked(call):
            return False
        if is_local(call.name):
            return (
                hooks.local_concurrency_safe is not None
                and hooks.local_concurrency_safe(call.name)
            )
        tool_def = registry.tools.get(call.name)
        if tool_def is None or not tool_def.concurrency_safe:
            return False
        if hooks.tool_filter is not None and not hooks.tool_filter(tool_def):
            return False
        return True

    def is_disallowed_registry_call(call: ToolCall) -> bool:
        if hooks.tool_filter is None or call.name == "qq__search_tools":
            return False
        if is_local(call.name):
            return False
        tool_def = registry.tools.get(call.name)
        return tool_def is None or not hooks.tool_filter(tool_def)

    while idx < len(calls):
        cancelled = hooks.is_cancelled()
        if hooks.raise_on_cancel and cancelled:
            raise asyncio.CancelledError
        if not cancelled and hooks.should_yield is not None and hooks.should_yield():
            yield_result = ToolResult(status="cancelled", message=hooks.yield_message)
            while idx < len(calls):
                hooks.on_result(calls[idx], yield_result, 0)
                idx += 1
            break
        call = calls[idx]

        if executed is not None and call.id in executed:
            old_name, old_args, prev_result = executed[call.id]
            result = (
                ToolResult.failure("模型复用了工具调用 ID 且参数不同", "DuplicateCall")
                if (old_name, old_args) != (call.name, call.arguments)
                else prev_result
            )
            if note := hooks.on_result(call, result, 0):
                reminders.append(note)
            idx += 1
            continue

        if call.invalid:
            result = ToolResult.failure("工具参数不是有效 JSON 对象", "InvalidArguments")
            if note := hooks.on_result(call, result, 0):
                reminders.append(note)
            idx += 1
            continue

        if is_disallowed_registry_call(call):
            result = ToolResult.failure(hooks.denied_message, "PermissionDenied")
            if note := hooks.on_result(call, result, 0):
                reminders.append(note)
            idx += 1
            continue

        if loop_guard.is_blocked(call):
            blocked_msg = (
                f"已拦截连续第 {loop_guard.repeat_count + 1} 次完全相同的失败调用；"
                "请修正参数、改换方法或直接结束。"
                if loop_guard.block_errors_only
                else f"{loop_guard.role_label}连续重复相同工具调用无进展，已拦截；"
                "请换方案或直接汇总已有发现。"
            )
            result = ToolResult.failure(blocked_msg, "RepeatedToolCallBlocked")
            if note := hooks.on_result(call, result, 0):
                reminders.append(note)
            idx += 1
            continue

        if can_run_parallel(call):
            batch = [call]
            seen_ids = {call.id}
            idx += 1
            while idx < len(calls) and len(batch) < max_parallel:
                nxt = calls[idx]
                if nxt.id in seen_ids or not can_run_parallel(nxt):
                    break
                seen_ids.add(nxt.id)
                batch.append(nxt)
                idx += 1

            if hooks.on_batch_start is not None:
                hooks.on_batch_start(batch)
            try:
                if len(batch) == 1:
                    single_res, single_ms = await _run_single(batch[0], registry, context, hooks)
                    batch_outcomes = [(single_res, single_ms)]
                else:
                    batch_outcomes = list(
                        await asyncio.gather(
                            *(_run_single(item, registry, context, hooks) for item in batch)
                        )
                    )
            finally:
                if hooks.on_batch_end is not None:
                    hooks.on_batch_end(batch)

            for item, (res, duration_ms) in zip(batch, batch_outcomes, strict=True):
                if note := hooks.on_result(item, res, duration_ms):
                    reminders.append(note)
            continue

        if hooks.on_exclusive_start is not None:
            hooks.on_exclusive_start(call)
        interrupted = True
        try:
            res, duration_ms = await _run_single(call, registry, context, hooks)
            interrupted = False
        finally:
            if hooks.on_exclusive_end is not None:
                hooks.on_exclusive_end(call, interrupted)
        if note := hooks.on_result(call, res, duration_ms):
            reminders.append(note)
        idx += 1

    return reminders
