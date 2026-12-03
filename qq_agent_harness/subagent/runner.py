"""单个后台子智能体的执行循环、事件接线、本地黑板协作工具与看门狗。"""

import asyncio
import json
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable
from contextlib import suppress
from typing import Protocol

from ..blackboard import (
    BOARD_CONCURRENCY_SAFE,
    BOARD_TOOL_NAMES,
    MAX_ARTIFACTS,
    MAX_CHECKPOINTS_PER_SUBAGENT,
    ArtifactRef,
    BoardReadInput,
    BoardWriteInput,
    CheckpointInput,
    ProgressCheckpoint,
    SharedBlackboard,
    local_board_definitions,
    parse_board_arguments,
)
from ..context import ModelReply
from ..contracts import ConversationScope, JsonObject, JsonValue, ToolContext, ToolResult
from ..engine import (
    ExecutedCalls,
    ExecutionHooks,
    LoopGuard,
    execute_tool_calls,
    resolve_call_target,
)
from ..providers import (
    CompactionError,
    ContextLimitError,
    ModelSession,
    ProviderError,
    ToolCall,
)
from ..registry import ToolRegistry
from ..settings import ModelEndpoint
from .models import (
    MAX_PARALLEL_READ_TOOLS,
    MAX_STALL_NOTICES_PER_RUN,
    REPEAT_BLOCK_THRESHOLD,
    REPEAT_REMINDER_THRESHOLDS,
    SubagentRecord,
    SubagentState,
    WorkflowRecord,
    _source_label,
)
from .profiles import _build_profile_filter

logger = logging.getLogger(__name__)


class RunnerHost(Protocol):
    closed: bool
    registry: ToolRegistry
    watchdog_poll_seconds: float
    records: OrderedDict[str, SubagentRecord]
    workflows: OrderedDict[str, WorkflowRecord]

    def _policy_alive(self, record: SubagentRecord) -> str | None: ...
    def _subagent_endpoints(self, record: SubagentRecord) -> list[ModelEndpoint]: ...
    def _child_context(self, record: SubagentRecord) -> ToolContext: ...
    def _board_for_record(self, record: SubagentRecord) -> SharedBlackboard: ...
    def _sync_media(
        self, record: SubagentRecord, child_context: ToolContext, synced_ids: set[str]
    ) -> None: ...
    def _emit_record(self, scope_key: str, message: str, **extra: str) -> None: ...
    def _live_execution_for(self, record: SubagentRecord) -> JsonObject | None: ...
    def _stall_notice_for(self, scope: ConversationScope) -> float: ...
    async def _notify_parent(self, record: SubagentRecord, event_type: str) -> None: ...
    async def _on_node_terminal(self, record: SubagentRecord) -> None: ...
    async def _trim(self) -> None: ...


def wire_session_events(
    host: RunnerHost, record: SubagentRecord, session: ModelSession
) -> None:
    def on_context(event: JsonObject) -> None:
        phase = event.get("phase")
        if phase == "compacting":
            record.state = "compacting"
            host._emit_record(
                record.scope.key,
                f"子代理「{record.title}」上下文达到阈值，正在轮内压缩",
                status="running",
                subagent_id=record.id,
                **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
            )
        elif record.state == "compacting":
            record.state = "running"
        if phase == "compacted":
            host._emit_record(
                record.scope.key,
                f"子代理「{record.title}」轮内压缩完成：{event.get('before_tokens')} → "
                f"{event.get('after_tokens')} token",
                status="completed",
                subagent_id=record.id,
                **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
            )
        elif phase == "pruned":
            host._emit_record(
                record.scope.key,
                f"子代理「{record.title}」前置减压完成：{event.get('before_tokens')} → "
                f"{event.get('after_tokens')} token",
                status="completed",
                subagent_id=record.id,
                **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
            )
        record.updated_at = time.time()

    def on_request(event: JsonObject) -> None:
        phase = str(event.get("phase") or "")
        level = (
            logging.ERROR
            if phase == "failed"
            else logging.WARNING
            if phase == "retry"
            else logging.INFO
        )
        log_extra: dict[str, object] = {
            **event,
            "scope_key": record.scope.key,
            "subagent_id": record.id,
            "profile": record.profile,
        }
        if record.workflow_id:
            log_extra["workflow_id"] = record.workflow_id
        logger.log(level, "model_request_%s", phase, extra=log_extra)

        kind = str(event.get("request_kind") or "")
        active_state: SubagentState = "compacting" if kind == "compaction" else "running"
        if phase == "retry":
            record.state = "retrying"
            record.retry_count += 1
            record.consecutive_retries += 1
            reason_text = str(event.get("reason") or event.get("error_type") or "")
            if reason_text:
                record.last_request_error = reason_text
            host._emit_record(
                record.scope.key,
                f"子代理「{record.title}」模型请求失败：{event.get('reason')}；"
                f"{event.get('delay_seconds')} 秒后第 {event.get('retry')}/"
                f"{event.get('max_retries')} 次重试",
                status="retrying",
                subagent_id=record.id,
                **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
            )
        elif phase == "recovered":
            record.state = active_state
            record.consecutive_retries = 0
            host._emit_record(
                record.scope.key,
                f"子代理「{record.title}」模型请求已恢复（第 {event.get('retry')} 次重试）",
                status="completed",
                subagent_id=record.id,
                **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
            )
        elif phase == "failed":
            reason_text = str(event.get("reason") or event.get("error_type") or "")
            if reason_text:
                record.last_request_error = reason_text
        elif phase == "attempt" and record.state == "retrying":
            # 切回 running/compacting 时保留 consecutive_retries / last_request_error，直到请求真正恢复。
            record.state = active_state
        record.updated_at = time.time()

    def on_activity() -> None:
        now = time.time()
        record.last_activity_at = now
        record.updated_at = now

    session.on_context_event = on_context
    session.on_request_event = on_request
    session.on_activity = on_activity


def drain_inbox(record: SubagentRecord, session: ModelSession) -> bool:
    if not record.inbox:
        return False
    batch: list[JsonValue] = []
    while record.inbox:
        src, text = record.inbox.popleft()
        batch.append({"来源": _source_label(src), "内容": text})
    session.append_mid_turn_wake(
        json.dumps(
            {
                "子代理插话": batch,
                "说明": "收到新指示，请结合当前进展优先处理。",
            },
            ensure_ascii=False,
        )
    )
    record.last_activity_at = time.time()
    record.updated_at = record.last_activity_at
    return True


async def execute_local_board_tool(
    host: RunnerHost, record: SubagentRecord, call: ToolCall
) -> ToolResult:
    if record.cancel_requested or host.closed:
        return ToolResult(status="cancelled", message="子代理已停止")
    try:
        parsed = parse_board_arguments(call.name, call.arguments)
    except ValueError as exc:
        return ToolResult.failure(str(exc), "InvalidArguments")
    board = host._board_for_record(record)
    now = time.time()
    if isinstance(parsed, CheckpointInput):
        cp = ProgressCheckpoint(
            stage=parsed.stage.strip(),
            percent=parsed.percent,
            summary=parsed.summary.strip(),
            next_step=parsed.next_step.strip(),
            at=now,
        )
        record.checkpoints.append(cp)
        if len(record.checkpoints) > MAX_CHECKPOINTS_PER_SUBAGENT:
            del record.checkpoints[:-MAX_CHECKPOINTS_PER_SUBAGENT]
        added_artifacts: list[JsonValue] = []
        for art_in in parsed.artifacts:
            art = ArtifactRef(
                path=art_in.path.strip(),
                generated_id=art_in.generated_id.strip(),
                kind=art_in.kind,
                description=art_in.description.strip(),
                producer_id=record.id,
                producer_title=record.title,
                created_at=now,
            )
            existing_idx = next(
                (i for i, old in enumerate(record.artifacts) if old.identity == art.identity),
                None,
            )
            if existing_idx is not None:
                record.artifacts[existing_idx] = art
            else:
                record.artifacts.append(art)
            if len(record.artifacts) > MAX_ARTIFACTS:
                del record.artifacts[:-MAX_ARTIFACTS]
            board.add_artifact(art)
            added_artifacts.append(art.public())
        record.last_activity_at = now
        record.updated_at = now
        if record.workflow_id and (wf := host.workflows.get(record.workflow_id)) is not None:
            wf.updated_at = now
        pct_str = f"（{cp.percent}%）" if cp.percent is not None else ""
        host._emit_record(
            record.scope.key,
            f"子代理「{record.title}」进度更新：{cp.stage}{pct_str}",
            status="running",
            subagent_id=record.id,
            **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
        )
        return ToolResult.success(
            {
                "recorded": True,
                "checkpoint": cp.public(),
                "registered_artifacts": added_artifacts,
            }
        )
    if isinstance(parsed, BoardWriteInput):
        try:
            entry = board.write(
                parsed.key,
                parsed.value,
                summary=parsed.summary,
                author_id=record.id,
                author_title=record.title,
                tags=parsed.tags,
            )
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")
        record.last_activity_at = now
        record.updated_at = now
        if record.workflow_id and (wf := host.workflows.get(record.workflow_id)) is not None:
            wf.updated_at = now
        return ToolResult.success({"written": True, **entry.index_view()})
    if isinstance(parsed, BoardReadInput):
        return ToolResult.success(board.read(parsed.key, tag=parsed.tag))
    return ToolResult.failure("未知的本地协作工具", "ToolNotFound")


def _soft_grace_seconds(timeout_seconds: float) -> float:
    """计算两阶段优雅超时收尾窗口：保证模型有充足时间完成无工具阶段汇报。"""
    if timeout_seconds < 60.0:
        return 0.0
    return min(120.0, max(min(60.0, timeout_seconds * 0.25), timeout_seconds * 0.12))


async def watchdog_loop(host: RunnerHost, record: SubagentRecord, generation: int) -> None:
    last_check_in = record.started_at
    poll = max(0.02, host.watchdog_poll_seconds)
    stall_limit = host._stall_notice_for(record.scope)
    soft_grace = _soft_grace_seconds(record.timeout_seconds)
    last_exec_progress: tuple[str, int] | None = None
    try:
        while record.executing and record.run_generation == generation and not host.closed:
            await asyncio.sleep(poll)
            if not record.executing or record.run_generation != generation or host.closed:
                return
            now = time.time()
            # 正在执行的工作区命令只要持续产生新输出，就刷新活跃时间，避免误报停滞告警。
            live_exec = host._live_execution_for(record)
            if isinstance(live_exec, dict) and live_exec.get("state") == "running":
                exec_id = str(live_exec.get("execution_id") or "")
                raw_out_bytes = live_exec.get("output_bytes")
                out_bytes = (
                    raw_out_bytes
                    if isinstance(raw_out_bytes, int) and not isinstance(raw_out_bytes, bool)
                    else 0
                )
                current_exec = (exec_id, out_bytes)
                if last_exec_progress is None or (
                    current_exec[0] != last_exec_progress[0]
                    or current_exec[1] > last_exec_progress[1]
                ):
                    record.last_activity_at = now
                    record.updated_at = now
                last_exec_progress = current_exec
            else:
                last_exec_progress = None

            elapsed = now - record.started_at
            hard_deadline = (
                record.timeout_seconds + soft_grace
                if record.wrapping_up
                else record.timeout_seconds
            )
            if elapsed >= hard_deadline:
                record.stop_reason = "timeout"
                record.cancel_requested = True
                if record.task_handle is not None and not record.task_handle.done():
                    record.task_handle.cancel()
                return
            if record.check_in_seconds is not None:
                if now - last_check_in >= record.check_in_seconds:
                    last_check_in = now
                    await host._notify_parent(record, "check_in")
            elif (
                stall_limit > 0
                and record.stall_notices_sent < MAX_STALL_NOTICES_PER_RUN
                and now - record.last_activity_at >= stall_limit
                and now - record.last_stall_notice_at >= stall_limit
            ):
                record.stall_notices_sent += 1
                record.last_stall_notice_at = now
                await host._notify_parent(record, "stall_warning")
    except asyncio.CancelledError:
        return


async def run_subagent(host: RunnerHost, record: SubagentRecord, generation: int) -> None:
    session = record.model
    assert session is not None
    child_context = host._child_context(record)
    synced_media: set[str] = set(record.generated_ids)
    tool_filter = _build_profile_filter(record.profile, record.tool_categories)
    local_defs = local_board_definitions()
    wire_session_events(host, record, session)
    record.watchdog_handle = asyncio.create_task(watchdog_loop(host, record, generation))

    outcome: SubagentState = "failed"
    interrupted_call: str | None = None
    executed: ExecutedCalls = {}
    loop_guard = LoopGuard(
        reminder_thresholds=REPEAT_REMINDER_THRESHOLDS,
        block_threshold=REPEAT_BLOCK_THRESHOLD,
        block_errors_only=True,
        role_label="子智能体",
    )
    soft_enabled = record.timeout_seconds >= 60.0
    warn_reserve = min(180.0, record.timeout_seconds * 0.20) if soft_enabled else 0.0
    soft_grace = _soft_grace_seconds(record.timeout_seconds)

    def on_tool_result(call: ToolCall, res: ToolResult, _duration_ms: int) -> str | None:
        session.result(call, res)
        eff_name, _ = resolve_call_target(call)
        if (
            call.id not in executed
            and res.error_type != "DuplicateCall"
            and res.status != "cancelled"
        ):
            executed[call.id] = (
                call.name,
                call.arguments,
                res.model_copy(
                    update={
                        "data": None,
                        "message": res.message or "该调用已执行，详细结果见先前回执",
                    }
                ),
            )
        if res.status != "cancelled":
            record.last_tool = eff_name
        record.last_activity_at = time.time()
        record.updated_at = record.last_activity_at
        host._sync_media(record, child_context, synced_media)
        record.retained_bytes = record.measure()
        return None if res.status == "cancelled" else loop_guard.observe(call, res)

    def on_batch_start(batch: list[ToolCall]) -> None:
        first_name = resolve_call_target(batch[0])[0]
        now = time.time()
        record.current_tool = (
            first_name if len(batch) == 1 else f"{first_name} 等 {len(batch)} 项"
        )
        record.current_tool_started_at = now
        record.last_activity_at = now
        record.updated_at = now

    def on_batch_end(_batch: list[ToolCall]) -> None:
        record.current_tool = ""
        record.current_tool_started_at = None

    def on_exclusive_start(call: ToolCall) -> None:
        nonlocal interrupted_call
        interrupted_call = call.id
        now = time.time()
        record.current_tool = resolve_call_target(call)[0]
        record.current_tool_started_at = now
        record.last_activity_at = now
        record.updated_at = now

    def on_exclusive_end(_call: ToolCall, interrupted: bool) -> None:
        nonlocal interrupted_call
        record.current_tool = ""
        record.current_tool_started_at = None
        if not interrupted:
            interrupted_call = None

    def local_executor(call: ToolCall) -> Awaitable[ToolResult] | None:
        if call.name in BOARD_TOOL_NAMES:
            return execute_local_board_tool(host, record, call)
        return None

    hooks = ExecutionHooks(
        is_cancelled=lambda: record.cancel_requested or host.closed,
        on_result=on_tool_result,
        tool_filter=tool_filter,
        local_tools=BOARD_TOOL_NAMES,
        local_executor=local_executor,
        local_concurrency_safe=lambda name: name in BOARD_CONCURRENCY_SAFE,
        on_batch_start=on_batch_start,
        on_batch_end=on_batch_end,
        on_exclusive_start=on_exclusive_start,
        on_exclusive_end=on_exclusive_end,
        should_yield=lambda: bool(record.inbox),
        raise_on_cancel=True,
        denied_message="子智能体当前角色不允许调用该工具（对外发送或群管请交回主会话执行）",
    )

    def update_action_state(*, wrap_up: bool = False) -> None:
        state_obj: JsonObject = {
            "subagent_id": record.id,
            "profile": record.profile,
            "step": record.steps,
            "max_steps": record.max_steps,
            "remaining_steps": max(0, record.max_steps - record.steps),
            "elapsed_seconds": record.elapsed(),
            "timeout_seconds": record.timeout_seconds,
            "generated_ids": [gid for gid in record.generated_ids],
        }
        if record.workflow_id:
            state_obj["workflow_id"] = record.workflow_id
        if record.node_key:
            state_obj["node_key"] = record.node_key
        if latest := record.latest_checkpoint:
            state_obj["stage"] = latest.stage
            if latest.percent is not None:
                state_obj["percent"] = latest.percent
        if record.artifacts:
            state_obj["artifact_count"] = len(record.artifacts)
        if wrap_up:
            state_obj["wrap_up"] = True
        session.action_state = state_obj

    def on_fallback(prev_ep: ModelEndpoint, next_ep: ModelEndpoint, reason: str) -> None:
        target_label = (
            f"{next_ep.provider_name}/{next_ep.model}" if next_ep.provider_name else next_ep.model
        )
        host._emit_record(
            record.scope.key,
            f"子代理「{record.title}」模型 {prev_ep.model} 不可用（{reason}），已自动回落到 {target_label}",
            status="warning",
            subagent_id=record.id,
            **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
        )

    async def _run_wrap_up_step(timeout_cap: float | None = None) -> ModelReply:
        """无工具阶段收尾调用：临时剥离 reasoning_effort，防止高思考模型在收尾窗口内思考超时。"""
        orig_settings = session.settings
        session.settings = orig_settings.model_copy(update={"reasoning_effort": None})
        session.fallback_endpoints = [
            ep.model_copy(update={"reasoning_effort": None})
            for ep in host._subagent_endpoints(record)
        ]
        session.on_fallback = on_fallback
        try:
            if timeout_cap is not None:
                async with asyncio.timeout(timeout_cap):
                    return await session.step([])
            return await session.step([])
        finally:
            if session.settings.route_key() == orig_settings.route_key():
                session.settings = orig_settings

    try:
        finished_cleanly = False
        while record.steps < record.max_steps:
            if reason := host._policy_alive(record):
                if reason == "cancelled":
                    outcome = "timeout" if record.stop_reason == "timeout" else "cancelled"
                else:
                    outcome = "cancelled"
                    record.error = reason
                finished_cleanly = True
                break

            if drain_inbox(record, session):
                loop_guard.reset()

            elapsed_now = time.time() - record.started_at
            if soft_enabled and elapsed_now >= record.timeout_seconds - soft_grace:
                # 两阶段优雅超时：在步骤边界直接进入无工具收尾汇总，保留已有成果而不粗暴抛弃。
                record.wrapping_up = True
                session.add_notice(
                    f"时间接近上限（已耗时 {round(elapsed_now, 1)}/{int(record.timeout_seconds)} 秒），"
                    "工具已停用。请输出阶段交接报告（已完成内容、工作区文件路径、未完成项与续跑建议）。"
                )
                update_action_state(wrap_up=True)
                wrap_ok = False
                try:
                    wrap_reply = await _run_wrap_up_step(max(5.0, soft_grace))
                    record.report = wrap_reply.text.strip()
                    record.consecutive_retries = 0
                    record.last_activity_at = time.time()
                    record.updated_at = record.last_activity_at
                    record.retained_bytes = record.measure()
                    wrap_ok = bool(record.report)
                except TimeoutError, ProviderError:
                    record.report = ""
                outcome = "timeout"
                record.error = (
                    f"子代理接近 {int(record.timeout_seconds)} 秒上限，已自动收尾汇总阶段成果"
                    if wrap_ok
                    else f"子代理运行达到 {int(record.timeout_seconds)} 秒上限已停止（收尾汇总未返回正文）"
                )
                finished_cleanly = True
                break

            if (
                soft_enabled
                and not record.time_warned
                and elapsed_now >= record.timeout_seconds - warn_reserve
            ):
                record.time_warned = True
                remaining_s = max(1, int(record.timeout_seconds - elapsed_now))
                session.add_notice(
                    f"时间提醒：距超时还剩约 {remaining_s} 秒。"
                    "请用 `board__checkpoint` 登记已产出工件，停止发起长耗时命令并准备输出报告。"
                )

            record.steps += 1
            record.total_steps += 1
            record.last_activity_at = time.time()
            record.updated_at = record.last_activity_at

            if record.max_steps >= 6 and record.max_steps - record.steps == 2:
                session.add_notice(
                    f"步数提醒：距步数上限（{record.max_steps} 步）还剩 2 步，请尽快整理并输出报告。"
                )

            update_action_state()
            defs = [
                *host.registry.definitions(child_context, tool_filter=tool_filter),
                *local_defs,
            ]
            session.fallback_endpoints = host._subagent_endpoints(record)
            session.on_fallback = on_fallback
            reply = await session.step(defs)
            record.consecutive_retries = 0
            record.last_activity_at = time.time()
            record.updated_at = record.last_activity_at
            record.retained_bytes = record.measure()

            if not reply.calls:
                if not record.cancel_requested and record.inbox:
                    continue
                record.report = reply.text.strip()
                outcome = "completed"
                finished_cleanly = True
                break

            reminders = await execute_tool_calls(
                reply.calls,
                registry=host.registry,
                context=child_context,
                loop_guard=loop_guard,
                hooks=hooks,
                max_parallel=MAX_PARALLEL_READ_TOOLS,
                executed=executed,
            )
            for reminder in reminders:
                session.add_notice(reminder)

        if not finished_cleanly and not record.cancel_requested and not host.closed:
            # 到达步数上限时先排空最后一步期间到达的纠偏指令，再执行一次无工具强制收尾。
            drain_inbox(record, session)
            record.wrapping_up = True
            session.add_notice(
                f"已达步数上限（{record.max_steps} 步），工具已停用。"
                "请汇总已完成内容、关键路径/数据与未完成项。"
            )
            update_action_state(wrap_up=True)
            wrap_reply = await _run_wrap_up_step()
            record.report = wrap_reply.text.strip()
            record.consecutive_retries = 0
            record.last_activity_at = time.time()
            record.updated_at = record.last_activity_at
            record.retained_bytes = record.measure()
            outcome = "step_limit"
    except asyncio.CancelledError:
        if record.stop_reason == "timeout":
            outcome = "timeout"
            record.error = f"子代理运行超过 {int(record.timeout_seconds)} 秒上限已自动停止"
        else:
            outcome = "cancelled"
    except (ContextLimitError, CompactionError, ProviderError) as exc:
        outcome = "failed"
        record.error = f"子代理模型请求失败：{exc}"
    except Exception as exc:
        outcome = "failed"
        record.error = f"子代理运行发生 {type(exc).__name__}"
        logger.error(
            "subagent_failed id=%s scope=%s error_type=%s",
            record.id,
            record.scope.key,
            type(exc).__name__,
            exc_info=True,
        )
    finally:
        wd = record.watchdog_handle
        record.watchdog_handle = None
        record.current_tool = ""
        record.current_tool_started_at = None
        record.wrapping_up = False
        host._sync_media(record, child_context, synced_media)
        # 结束前先同步最新真实耗时与进度状态，避免 boundary 记录保留步骤启动前的陈旧 elapsed_seconds。
        record.finished_at = time.time()
        record.updated_at = record.finished_at
        record.state = outcome
        update_action_state()
        session.end_turn(outcome, interrupted_call)
        session.on_context_event = None
        session.on_request_event = None
        session.on_activity = None
        record.inbox.clear()
        record.retained_bytes = record.measure()
        record.task_handle = None
        host.records.move_to_end(record.id)
        status_text = {
            "completed": "已完成",
            "step_limit": "达步数上限并输出阶段汇报",
            "timeout": "运行超时已停止",
            "failed": "运行失败",
            "cancelled": "已停止",
        }.get(outcome, outcome)
        activity_status = (
            "error" if outcome == "failed" else "limit" if outcome == "step_limit" else outcome
        )
        host._emit_record(
            record.scope.key,
            f"子代理「{record.title}」（{record.id}）{status_text}",
            status=activity_status,
            subagent_id=record.id,
            profile=record.profile,
            **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
        )
        if wd is not None:
            wd.cancel()
            with suppress(asyncio.CancelledError):
                await wd

    if (
        record.run_generation == generation
        and not host.closed
        and not record.skip_terminal_progression
    ):
        await host._on_node_terminal(record)
    else:
        await host._trim()
