"""轻量异步子代理调度器、执行循环与生命周期管理。"""

import asyncio
import json
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress

from ..configuration import ConfigStore
from ..contracts import (
    ConversationScope,
    JsonObject,
    JsonValue,
    NapCatConnection,
    ToolContext,
    ToolDefinition,
    ToolResult,
    remember_generated,
)
from ..engine import (
    ExecutedCalls,
    ExecutionHooks,
    LoopGuard,
    execute_tool_calls,
    resolve_call_target,
)
from ..napcat.connection import LiveNapCatConnection
from ..prompts import append_static_catalogs
from ..providers import (
    CompactionError,
    ContextLimitError,
    ModelSession,
    ProviderCoordinator,
    ProviderError,
    ToolCall,
)
from ..registry import ToolRegistry
from ..session_view import project, scrub
from ..settings import ModelEndpoint
from ..skills import SKILL_TOOL_NAME, discover_skills
from ..spill import OutputSpillStore
from . import models as m
from .models import (
    CancelSource,
    SpawnSubagentInput,
    SteerSource,
    SubagentBusyError,
    SubagentNotFound,
    SubagentRecord,
    SubagentState,
)

logger = logging.getLogger(__name__)

SUBAGENT_SYSTEM_PREFIX = """你是后台子代理，在独立上下文中执行委派任务。
- 不能直接向 QQ 发消息或执行群管写入；完成后输出清晰的总结报告。
- 通过共享工作区文件交换数据与产物；跨步骤中间文件可放在 `$SUBAGENT_SCRATCH`（`.scratch/<subagent_id>`），避免覆盖其他并发子代理的临时文件。
- 可用 `subagent__list` / `subagent__inspect` / `subagent__send` 与同会话子代理协作；允许嵌套时可用 `subagent__spawn` 拆分独立子任务，并可用 `subagent__cancel` 取消自己派生的子任务。
- 延迟工具经 `qq__search_tools` 与 `qq__call_tool` 调用；超长输出附带 `spill_id` 时用 `qq__read_spill` 分段读取。"""

_PEER_TOOLS = frozenset({"subagent__list", "subagent__inspect", "subagent__send", "subagent__cancel"})
_CANCEL_REASONS = {
    "operator": "管理员已在控制台手动停止",
    "subagent": "父子代理已停止该子任务",
    "main_agent": "主会话已停止该子代理",
}
_TERMINAL_LABELS = {
    "completed": "已完成",
    "failed": "运行失败",
    "cancelled": "已停止",
}


def _unconsumed_child_event(child: SubagentRecord, child_text: str) -> str | None:
    if not child_text.startswith(f"[子代理 {child.id}（"):
        return None
    if child.state in ("completed", "failed"):
        return child.state
    if child.active:
        first_line = child_text.splitlines()[0]
        if first_line.endswith(f"{m._EVENT_LABELS['timeout']}]"):
            return "timeout"
        if first_line.endswith(f"{m._EVENT_LABELS['step_limit']}]"):
            return "step_limit"
    return None


def subagent_tool_filter(*, depth: int, max_depth: int) -> Callable[[ToolDefinition], bool]:
    """统一全能力子代理过滤：屏蔽外发与群管写入，放开协作、受控嵌套与只读定时查询。"""

    def allowed(tool: ToolDefinition) -> bool:
        name = tool.name
        if name == "subagent__spawn":
            return depth < max_depth
        if name.startswith("subagent__"):
            return name in _PEER_TOOLS
        if name.startswith("timer__"):
            return name == "timer__list"
        if name == "qq__send_message":
            return False
        if name.startswith("qq__"):
            return tool.concurrency_safe or name == "qq__save_media_to_workspace"
        return True

    return allowed


class SubagentManager:
    """支持受控嵌套与同会话协作的有界内存子代理调度器。"""

    def __init__(
        self,
        get_store: Callable[[], ConfigStore],
        registry: ToolRegistry,
        *,
        session_factory: Callable[..., ModelSession] = ModelSession,
        get_napcat: Callable[[str], NapCatConnection] | None = None,
        on_wake: m.WakeCallback | None = None,
        on_record: m.RecordCallback | None = None,
        on_media: m.MediaCallback | None = None,
        get_parent_session_id: m.SessionIdLookup | None = None,
        get_parent_cache_session_id: m.SessionIdLookup | None = None,
        provider_coordinator: ProviderCoordinator | None = None,
        workspace_inspector: m.WorkspaceInspector | None = None,
        max_active_per_scope: int | None = None,
        max_active_total: int | None = None,
        max_depth: int | None = None,
        max_retained: int = m.MAX_RETAINED_SUBAGENTS,
    ) -> None:
        self.get_store, self.registry, self.session_factory = get_store, registry, session_factory
        self.get_napcat, self.on_wake, self.on_record = get_napcat, on_wake, on_record
        self.on_media, self.get_parent_session_id = on_media, get_parent_session_id
        self.get_parent_cache_session_id = get_parent_cache_session_id
        self.provider_coordinator = provider_coordinator or ProviderCoordinator()
        self.workspace_inspector = workspace_inspector
        self._max_active_per_scope = max_active_per_scope
        self._max_active_total = max_active_total
        self._max_depth = max_depth
        self.max_retained = max(0, max_retained)
        self.records: OrderedDict[str, SubagentRecord] = OrderedDict()
        self.closed = False

    def _scope_limit(self, scope: ConversationScope) -> int:
        v = self._max_active_per_scope
        return max(1, v if v is not None else self.get_store().settings.conversation(scope).subagent.max_active)

    def _total_limit(self) -> int:
        v = self._max_active_total
        return max(1, v if v is not None else self.get_store().settings.runtime.max_active_subagents)

    def _max_depth_for(self, scope: ConversationScope) -> int:
        if self._max_depth is not None:
            return max(0, self._max_depth)
        return max(0, self.get_store().settings.conversation(scope).subagent.max_depth)

    def _emit(self, record: SubagentRecord, message: str, status: str) -> None:
        if self.on_record is not None:
            self.on_record(record.scope.key, "subagent", message, status=status, subagent_id=record.id)

    def _live_exec(self, record: SubagentRecord) -> JsonObject | None:
        if not record.executing or self.workspace_inspector is None:
            return None
        active = self.workspace_inspector.inspect_active(record.id)
        cleaned = scrub(active[0]) if active else None
        return cleaned if isinstance(cleaned, dict) else None

    def _bind_session(self, record: SubagentRecord, session: ModelSession, store: ConfigStore) -> None:
        session.default_request_kind = "subagent"
        session.coordinator = self.provider_coordinator
        session.media_limit = store.settings.napcat.media_max_bytes
        parent_cache_id = (
            self.get_parent_cache_session_id(record.scope.key)
            if self.get_parent_cache_session_id is not None
            else ""
        )
        if not parent_cache_id and record.parent_subagent_id:
            parent_rec = self.records.get(record.parent_subagent_id)
            if parent_rec is not None and parent_rec.model is not None:
                parent_cache_id = parent_rec.model.cache_session_id()
        session.parent_cache_session_id = parent_cache_id

    def _cancel_timeout_watch(self, record: SubagentRecord) -> None:
        watch = record.timeout_watch_handle
        record.timeout_watch_handle = None
        if watch is not None and not watch.done() and watch is not asyncio.current_task():
            watch.cancel()

    def _arm_timeout_watch(self, record: SubagentRecord, generation: int, delay: float) -> None:
        self._cancel_timeout_watch(record)
        if delay <= 0 or self.closed or record.cancel_requested:
            return

        async def _watch() -> None:
            try:
                await asyncio.sleep(delay)
                if (
                    self.closed
                    or record.run_generation != generation
                    or not record.executing
                    or record.cancel_requested
                    or record.timeout_seconds <= 0
                    or record.timeout_notice_sent
                ):
                    return
                record.timeout_notice_sent = True
                record.updated_at = time.time()
                self._emit(
                    record,
                    f"子代理「{record.title}」（{record.id}）运行超过 {m._fmt_seconds(record.timeout_seconds)} 秒阈值，已提醒主控（继续运行）",
                    "timeout",
                )
                await self._notify_controller(record, "timeout")
            except asyncio.CancelledError:
                return
            except Exception:
                logger.error(
                    "subagent_timeout_watch_failed id=%s scope=%s",
                    record.id,
                    record.scope.key,
                    exc_info=True,
                )
            finally:
                if record.timeout_watch_handle is asyncio.current_task():
                    record.timeout_watch_handle = None

        record.timeout_watch_handle = asyncio.create_task(_watch())

    def _finalize_unstarted(self, record: SubagentRecord, state: SubagentState, error: str = "") -> None:
        self._cancel_timeout_watch(record)
        record.state, record.error = state, error
        record.finished_at = record.updated_at = time.time()
        record.current_tool, record.current_tool_started_at, record.task_handle = "", None, None
        record.inbox.clear()
        if record.model is not None:
            record.model.end_turn(state)

    def _check_capacity(self, scope: ConversationScope) -> None:
        if self.closed:
            raise SubagentBusyError("服务正在关闭，无法启动子代理")
        scope_limit, total_limit = max(16, self._scope_limit(scope) * 4), max(48, self._total_limit() * 4)
        if sum(1 for r in self.records.values() if r.active and r.scope == scope) >= scope_limit:
            raise SubagentBusyError(f"当前会话活跃与排队子代理已达上限（{scope_limit} 个）")
        if sum(1 for r in self.records.values() if r.active) >= total_limit:
            raise SubagentBusyError(f"全局活跃与排队子代理已达上限（{total_limit} 个）")

    def _pick_endpoint(self, endpoints: list[ModelEndpoint], current: ModelEndpoint | None = None) -> ModelEndpoint:
        if (
            current is not None
            and not self.provider_coordinator.is_available(endpoints[0])
            and self.provider_coordinator.is_available(current)
            and (matched := next((e for e in endpoints if e.route_key() == current.route_key()), None))
        ):
            return matched
        return next((e for e in endpoints if self.provider_coordinator.is_available(e)), endpoints[0])

    def _compose_system_prompt(
        self, scope: ConversationScope, tool_filter: Callable[[ToolDefinition], bool]
    ) -> str:
        store = self.get_store()
        skill_tool = self.registry.tools.get(SKILL_TOOL_NAME)
        skills = (
            [(s.name, s.description) for s in discover_skills(store)]
            if skill_tool and self.registry.permitted(scope, skill_tool)[0]
            else []
        )
        deferred_builtin = self.registry.deferred_builtin_summary(scope, tool_filter=tool_filter)
        deferred_mcp = self.registry.deferred_mcp_summary(scope, tool_filter=tool_filter)
        return append_static_catalogs(
            SUBAGENT_SYSTEM_PREFIX,
            skills=skills,
            deferred_builtin=deferred_builtin,
            deferred_mcp=deferred_mcp,
        )

    def _launch(self, record: SubagentRecord) -> bool:
        if self.closed or record.cancel_requested:
            return False
        store = self.get_store()
        if record.model is None:
            endpoints = store.settings.subagent_endpoints(record.scope, reasoning_effort=record.reasoning_effort)
            if not endpoints:
                self._finalize_unstarted(record, "failed", "当前会话未配置有效模型")
                self._emit(record, f"子代理「{record.title}」（{record.id}）启动失败：{record.error}", "error")
                return False
            prompt: JsonObject = {
                "来源会话": record.scope.model_dump(mode="json"),
                "任务标题": record.title,
                "委派任务": record.task,
            }
            if record.parent_subagent_id:
                prompt["父子代理"] = record.parent_subagent_id
            if record.context_hint:
                prompt["补充背景"] = record.context_hint
            tf = subagent_tool_filter(depth=record.depth, max_depth=self._max_depth_for(record.scope))
            system_prompt = self._compose_system_prompt(record.scope, tf)
            session = self.session_factory(
                self._pick_endpoint(endpoints), system_prompt, json.dumps(prompt, ensure_ascii=False)
            )
            session.spill_store = record.spill_store
            record.model = session
            self._emit(record, f"启动后台子代理「{record.title}」（{record.id}）", "running")

        self._bind_session(record, record.model, store)
        record.state, record.finished_at = "running", None
        record.started_at = record.touch()
        self.records.move_to_end(record.id)
        record.task_handle = asyncio.create_task(self._run(record, record.run_generation))
        return True

    def schedule(self) -> list[SubagentRecord]:
        """按 FIFO 顺序在会话与全局并发上限内拉起排队子代理。"""
        if self.closed:
            return []
        total_limit = self._total_limit()
        scope_run: dict[str, int] = {}
        total_run = 0
        for r in self.records.values():
            if r.executing:
                total_run += 1
                scope_run[r.scope.key] = scope_run.get(r.scope.key, 0) + 1
        launched: list[SubagentRecord] = []
        for r in list(self.records.values()):
            if r.state != "queued" or r.cancel_requested:
                continue
            if reason := self._policy_alive(r):
                err = "" if reason == "cancelled" else reason
                self._finalize_unstarted(r, "cancelled", err)
                self._emit(r, f"子代理「{r.title}」已停止（{err or '已取消'}）", "cancelled")
                continue
            if total_run >= total_limit:
                break
            cur = scope_run.get(r.scope.key, 0)
            if cur < self._scope_limit(r.scope) and self._launch(r):
                total_run += 1
                scope_run[r.scope.key] = cur + 1
                launched.append(r)
        return launched

    def spawn(self, context: ToolContext, request: SpawnSubagentInput) -> SubagentRecord:
        scope = context.scope
        self._check_capacity(scope)
        store = self.get_store()
        if store.settings.subagent_endpoint(scope, reasoning_effort=request.reasoning_effort) is None:
            raise ValueError("当前会话未配置有效模型")
        parent_id, depth = "", 0
        parent_sid = self.get_parent_session_id(scope.key) if self.get_parent_session_id else ""
        if context.is_subagent and context.subagent_id:
            parent = self.records.get(context.subagent_id)
            parent_id = parent.id if parent else context.subagent_id
            depth = (parent.depth + 1) if parent else 1
            if parent and parent.parent_session_id:
                parent_sid = parent.parent_session_id
            max_depth = self._max_depth_for(scope)
            if depth > max_depth:
                raise ValueError(f"子代理嵌套深度已达上限（max_depth={max_depth}），无法继续派生")
        cfg = store.settings.conversation(scope).subagent
        now = time.time()
        sub_id = "sub_" + uuid.uuid4().hex[:10]
        record = SubagentRecord(
            id=sub_id, scope=scope, parent_session_id=parent_sid,
            parent_subagent_id=parent_id, depth=depth,
            title=m._derive_title(request.title, request.task),
            task=request.task, context_hint=request.context_hint.strip(),
            model=None, state="queued",
            created_at=now, started_at=now, updated_at=now, last_activity_at=now,
            max_steps=request.max_steps if request.max_steps is not None else cfg.default_max_steps,
            timeout_seconds=request.timeout_seconds if request.timeout_seconds is not None else cfg.default_timeout_seconds,
            reasoning_effort=request.reasoning_effort,
            read_workspace=context.read_workspace, write_workspace=context.write_workspace,
            fallback_napcat=context.napcat,
            fallback_generated_media=(
                parent.fallback_generated_media
                if (
                    context.is_subagent
                    and context.subagent_id
                    and (parent := self.records.get(context.subagent_id)) is not None
                    and parent.fallback_generated_media is not None
                )
                else context.generated_media
            ),
        )
        self.records[sub_id] = record
        self.records.move_to_end(sub_id)
        self.schedule()
        return record

    async def send_message(
        self,
        subagent_id: str,
        message: str,
        *,
        source: SteerSource,
        sender_id: str = "",
        scope: ConversationScope | None = None,
        extra_steps: int | None = None,
        timeout_seconds: float | None = None,
    ) -> JsonObject:
        record = self._get(subagent_id, scope=scope)
        text = message.strip()
        if not text:
            raise ValueError("指示内容不能为空")
        if source == "subagent" and sender_id and sender_id == record.id:
            raise ValueError("不能向自己发送消息")
        label = m._source_label(source, sender_id)
        if record.active:
            record.inbox.append((source, sender_id, text))
            if extra_steps is not None:
                record.max_steps = 0 if extra_steps == 0 else record.steps + extra_steps
                record.step_notice_sent = False
            if timeout_seconds is not None:
                record.timeout_seconds = timeout_seconds
                record.timeout_notice_sent = False
                if record.executing:
                    self._arm_timeout_watch(record, record.run_generation, timeout_seconds)
            record.updated_at = time.time()
            self.records.move_to_end(record.id)
            self._emit(record, f"向子代理「{record.title}」发送消息（{label}）", "running")
            return {
                "subagent_id": record.id, "title": record.title,
                "mode": "steered", "state": record.state, "queued_messages": len(record.inbox),
                "max_steps": record.max_steps, "timeout_seconds": record.timeout_seconds,
            }
        if record.model is None:
            raise SubagentBusyError("该子代理上下文已释放，无法续跑")
        if self.get_parent_session_id and record.parent_session_id:
            if self.get_parent_session_id(record.scope.key) != record.parent_session_id:
                raise SubagentBusyError("所属主会话已重置，不能续跑旧会话的子代理")
        self._check_capacity(record.scope)
        store = self.get_store()
        conv = store.settings.conversation(record.scope)
        if not conv.enabled:
            raise ValueError("所属会话当前未启用，无法续跑子代理")
        endpoints = store.settings.subagent_endpoints(record.scope, reasoning_effort=record.reasoning_effort)
        if not endpoints:
            raise ValueError("所属会话未配置有效模型，无法续跑子代理")
        tf = subagent_tool_filter(depth=record.depth, max_depth=self._max_depth_for(record.scope))
        await record.model.configure(
            self._pick_endpoint(endpoints, record.model.settings),
            self._compose_system_prompt(record.scope, tf),
        )
        self._bind_session(record, record.model, store)
        record.model.begin_turn(
            json.dumps(
                {"来源会话": record.scope.model_dump(mode="json"), "来源": label, "子代理续跑指令": text},
                ensure_ascii=False,
            )
        )
        record.steps = record.retry_count = record.consecutive_retries = 0
        record.step_notice_sent = record.timeout_notice_sent = False
        self._cancel_timeout_watch(record)
        record.max_steps = extra_steps if extra_steps is not None else conv.subagent.default_max_steps
        if timeout_seconds is not None:
            record.timeout_seconds = timeout_seconds
        record.cancel_requested = record.suppress_wake = False
        record.report = record.error = record.last_request_error = ""
        record.state, record.finished_at = "queued", None
        record.touch()
        record.run_generation += 1
        self.records.move_to_end(record.id)
        self._emit(record, f"续跑子代理「{record.title}」（{label}）", "running")
        self.schedule()
        return {
            "subagent_id": record.id, "title": record.title, "mode": "resumed",
            "state": record.state, "max_steps": record.max_steps, "timeout_seconds": record.timeout_seconds,
        }

    def is_descendant(self, subagent_id: str, ancestor_id: str) -> bool:
        if not ancestor_id or subagent_id == ancestor_id:
            return False
        seen: set[str] = set()
        cur = self.records.get(subagent_id)
        while cur is not None and (pid := cur.parent_subagent_id):
            if pid == ancestor_id:
                return True
            if pid in seen:
                return False
            seen.add(pid)
            cur = self.records.get(pid)
        return False

    async def cancel(
        self,
        subagent_id: str,
        *,
        scope: ConversationScope | None = None,
        reason: str = "",
        source: CancelSource = "main_agent",
        suppress_wake: bool = False,
    ) -> bool:
        record = self.records.get(subagent_id)
        if record is None or (scope is not None and record.scope != scope) or not record.active:
            return False
        record.cancel_requested = True
        if suppress_wake:
            record.suppress_wake = True
        record.error = reason.strip() or _CANCEL_REASONS.get(source, record.error)
        self._cancel_timeout_watch(record)
        if (task := record.task_handle) is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if record.active:
            self._finalize_unstarted(record, "cancelled", record.error)
            self._emit(record, f"子代理「{record.title}」已停止", "cancelled")
            self.schedule()
            await self._trim()
        return True

    def _wire_events(self, record: SubagentRecord, session: ModelSession) -> None:
        def on_context(event: JsonObject) -> None:
            phase = event.get("phase")
            if phase == "compacting":
                record.state = "compacting"
                self._emit(record, f"子代理「{record.title}」正在压缩上下文", "running")
            elif record.state == "compacting":
                record.state = "running"
            if phase in ("compacted", "pruned"):
                lbl = "上下文压缩" if phase == "compacted" else "前置减压"
                self._emit(
                    record,
                    f"子代理「{record.title}」{lbl}完成：{event.get('before_tokens')} → {event.get('after_tokens')} token",
                    "completed",
                )
            record.updated_at = time.time()

        def on_request(event: JsonObject) -> None:
            phase = str(event.get("phase") or "")
            lvl = logging.ERROR if phase == "failed" else logging.WARNING if phase == "retry" else logging.INFO
            logger.log(lvl, "model_request_%s", phase, extra={**event, "scope_key": record.scope.key, "subagent_id": record.id})
            active: SubagentState = "compacting" if event.get("request_kind") == "compaction" else "running"
            reason = str(event.get("reason") or event.get("error_type") or "")
            if phase == "retry":
                record.state = "retrying"
                record.retry_count += 1
                record.consecutive_retries += 1
                if reason:
                    record.last_request_error = reason
                self._emit(
                    record,
                    f"子代理「{record.title}」模型请求失败：{event.get('reason')}；"
                    f"{event.get('delay_seconds')} 秒后第 {event.get('retry')}/{event.get('max_retries')} 次重试",
                    "retrying",
                )
            elif phase == "recovered":
                record.state, record.consecutive_retries = active, 0
                self._emit(record, f"子代理「{record.title}」模型请求已恢复（第 {event.get('retry')} 次重试）", "completed")
            elif phase == "failed" and reason:
                record.last_request_error = reason
            elif phase == "attempt" and record.state == "retrying":
                record.state = active
            record.updated_at = time.time()

        def on_activity() -> None:
            record.touch()

        session.on_context_event, session.on_request_event, session.on_activity = on_context, on_request, on_activity

    async def _run(self, record: SubagentRecord, generation: int) -> None:
        session = record.model
        assert session is not None and record.fallback_napcat is not None
        child_ctx = ToolContext(
            scope=record.scope, turn_id=record.id,
            napcat=LiveNapCatConnection(
                self.get_napcat, record.scope.bot_id, fallback=record.fallback_napcat
            ),
            cancelled=lambda: record.cancel_requested or self.closed,
            spill_store=record.spill_store,
            read_workspace=record.read_workspace, write_workspace=record.write_workspace,
            is_subagent=True, subagent_id=record.id,
        )
        synced_media = set(record.generated_ids)
        self._wire_events(record, session)
        outcome: SubagentState = "failed"
        interrupted_call: str | None = None
        executed: ExecutedCalls = {}
        loop_guard = LoopGuard(
            reminder_thresholds=(), block_threshold=m.REPEAT_BLOCK_THRESHOLD,
            block_errors_only=True, role_label="子代理",
        )

        def sync_state() -> None:
            session.action_state = {"subagent_id": record.id, "step": record.steps, "max_steps": record.max_steps}

        def drain_inbox() -> bool:
            if not record.inbox:
                return False
            batch: list[JsonValue] = []
            while record.inbox:
                s, sid, t = record.inbox.popleft()
                batch.append({"来源": m._source_label(s, sid), "内容": t})
            session.append_mid_turn_wake(json.dumps({"子代理插话": batch}, ensure_ascii=False))
            record.touch()
            return True

        def set_tool(name: str) -> None:
            record.current_tool = name
            record.current_tool_started_at = record.touch() if name else None

        def on_result(call: ToolCall, res: ToolResult, _ms: int) -> str | None:
            session.result(call, res)
            eff_name, _ = resolve_call_target(call)
            if call.id not in executed and res.error_type != "DuplicateCall" and res.status != "cancelled":
                executed[call.id] = (
                    call.name, call.arguments,
                    res.model_copy(update={"data": None, "message": res.message or "该调用已执行，见先前回执"}),
                )
            if res.status != "cancelled":
                record.last_tool = eff_name
            record.touch()
            self._sync_media(record, child_ctx, synced_media)
            return None if res.status == "cancelled" else loop_guard.observe(call, res)

        def on_excl_start(call: ToolCall) -> None:
            nonlocal interrupted_call
            interrupted_call = call.id
            set_tool(resolve_call_target(call)[0])

        def on_excl_end(_call: ToolCall, interrupted: bool) -> None:
            nonlocal interrupted_call
            set_tool("")
            if not interrupted:
                interrupted_call = None

        def on_fallback(prev_ep: ModelEndpoint, next_ep: ModelEndpoint, reason: str) -> None:
            tgt = f"{next_ep.provider_name}/{next_ep.model}" if next_ep.provider_name else next_ep.model
            self._emit(record, f"子代理「{record.title}」模型 {prev_ep.model} 不可用（{reason}），已回落到 {tgt}", "warning")

        def refresh_fallback() -> None:
            session.fallback_endpoints = self.get_store().settings.subagent_endpoints(
                record.scope, reasoning_effort=record.reasoning_effort
            )
            session.on_fallback = on_fallback

        record.step_notice_sent = False
        record.timeout_notice_sent = False
        self._arm_timeout_watch(record, generation, record.timeout_seconds)
        try:
            while True:
                if reason := self._policy_alive(record):
                    outcome = "cancelled"
                    if reason != "cancelled":
                        record.error = reason
                    break
                if drain_inbox():
                    loop_guard.reset()
                if (
                    record.max_steps > 0
                    and record.steps >= record.max_steps
                    and not record.step_notice_sent
                ):
                    record.step_notice_sent = True
                    record.updated_at = time.time()
                    self._emit(
                        record,
                        f"子代理「{record.title}」（{record.id}）已达 {record.max_steps} 步阈值，已提醒主控（继续运行）",
                        "limit",
                    )
                    await self._notify_controller(record, "step_limit")
                record.steps += 1
                record.total_steps += 1
                record.touch()
                sync_state()
                tf = subagent_tool_filter(depth=record.depth, max_depth=self._max_depth_for(record.scope))
                refresh_fallback()
                reply = await session.step(self.registry.definitions(child_ctx, tool_filter=tf))
                record.consecutive_retries = 0
                record.touch()
                if not reply.calls:
                    if not record.cancel_requested and record.inbox:
                        continue
                    record.report, outcome = reply.text.strip(), "completed"
                    break
                # 不设 should_yield：运行中插话在当前工具批完整结束后自然注入。
                hooks = ExecutionHooks(
                    is_cancelled=lambda: record.cancel_requested or self.closed,
                    on_result=on_result, tool_filter=tf,
                    on_batch_start=lambda b: set_tool(
                        resolve_call_target(b[0])[0] if len(b) == 1
                        else f"{resolve_call_target(b[0])[0]} 等 {len(b)} 项"
                    ),
                    on_batch_end=lambda _b: set_tool(""),
                    on_exclusive_start=on_excl_start, on_exclusive_end=on_excl_end,
                    raise_on_cancel=True,
                    denied_message="子代理不允许调用该工具（对外发送或群管写入请交回主会话）",
                )
                await execute_tool_calls(
                    reply.calls, registry=self.registry, context=child_ctx,
                    loop_guard=loop_guard, hooks=hooks,
                    max_parallel=m.MAX_PARALLEL_READ_TOOLS, executed=executed,
                )
        except asyncio.CancelledError:
            outcome = "cancelled"
        except (ContextLimitError, CompactionError, ProviderError) as exc:
            outcome, record.error = "failed", f"子代理模型请求失败：{exc}"
        except Exception as exc:
            outcome, record.error = "failed", f"子代理运行发生 {type(exc).__name__}"
            logger.error("subagent_failed id=%s scope=%s", record.id, record.scope.key, exc_info=True)
        finally:
            self._cancel_timeout_watch(record)
            record.current_tool, record.current_tool_started_at = "", None
            self._sync_media(record, child_ctx, synced_media)
            record.finished_at = record.updated_at = time.time()
            record.state = outcome
            sync_state()
            session.end_turn(outcome, interrupted_call)
            session.on_context_event = session.on_request_event = session.on_activity = None
            unconsumed_children = tuple(
                (sid, txt) for src, sid, txt in record.inbox if src == "subagent"
            )
            record.inbox.clear()
            record.task_handle = None
            self.records.move_to_end(record.id)
            act = "error" if outcome == "failed" else outcome
            self._emit(record, f"子代理「{record.title}」（{record.id}）{_TERMINAL_LABELS[outcome]}", act)

        if record.run_generation == generation and not self.closed:
            await self._on_terminal(record, unconsumed_children=unconsumed_children)
        else:
            await self._trim()

    def _get(self, subagent_id: str, *, scope: ConversationScope | None = None) -> SubagentRecord:
        record = self.records.get(subagent_id)
        if record is None or (scope is not None and record.scope != scope):
            raise SubagentNotFound("未找到属于当前会话的该子代理（可能不存在或已被回收）")
        return record

    def _policy_alive(self, record: SubagentRecord) -> str | None:
        if self.closed or record.cancel_requested:
            return "cancelled"
        if not self.get_store().settings.conversation(record.scope).enabled:
            return "所属会话已禁用"
        if self.get_parent_session_id and record.parent_session_id:
            if self.get_parent_session_id(record.scope.key) != record.parent_session_id:
                return "所属主会话已重置"
        spawn_tool = self.registry.tools.get("subagent__spawn")
        if spawn_tool is not None and not self.registry.permitted(record.scope, spawn_tool)[0]:
            return "当前会话已关闭子代理权限"
        return None

    def _sync_media(self, record: SubagentRecord, child_ctx: ToolContext, synced_ids: set[str]) -> None:
        for gid, item in child_ctx.generated_media.items():
            if gid in synced_ids:
                continue
            synced_ids.add(gid)
            if self.on_media is not None:
                attached = self.on_media(record.scope.key, record.parent_session_id, item)
            elif record.fallback_generated_media is not None:
                remember_generated(record.fallback_generated_media, item)
                attached = True
            else:
                attached = False
            if attached and gid not in record.generated_ids:
                record.generated_ids.append(gid)

    async def _deliver_wake(
        self,
        record: SubagentRecord,
        text: str,
        *,
        event_type: str | None = None,
    ) -> None:
        if self.on_wake is None or self.closed or record.suppress_wake:
            return
        ev = event_type or record.state
        record.event_seq += 1
        eid = f"{record.id}:{record.run_generation}:{record.event_seq}:{ev}"
        try:
            await self.on_wake(record.scope, record.parent_session_id, eid, ev, record.title, text)
        except Exception:
            logger.error("subagent_wake_failed id=%s scope=%s", record.id, record.scope.key, exc_info=True)

    async def _notify_controller(self, record: SubagentRecord, event_type: str) -> None:
        if record.suppress_wake or self.closed:
            return
        parent = self.records.get(record.parent_subagent_id) if record.parent_subagent_id else None
        text = m.format_wakeup(record, event_type, live_execution=self._live_exec(record))
        if parent is not None and parent.active and not parent.cancel_requested:
            parent.inbox.append(("subagent", record.id, text))
            parent.updated_at = time.time()
        else:
            await self._deliver_wake(record, text, event_type=event_type)

    async def _on_terminal(
        self,
        record: SubagentRecord,
        *,
        unconsumed_children: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.schedule()
        if not record.suppress_wake and not self.closed and record.state in ("completed", "failed"):
            await self._notify_controller(record, record.state)
        if not record.suppress_wake and not self.closed:
            for child_id, child_text in unconsumed_children:
                child = self.records.get(child_id)
                if child is None or child.parent_subagent_id != record.id:
                    continue
                if child_ev := _unconsumed_child_event(child, child_text):
                    await self._deliver_wake(child, child_text, event_type=child_ev)
        await self._trim()

    def inspect_for_agent(
        self,
        subagent_id: str,
        scope: ConversationScope,
        *,
        tail: int = 12,
        offset: int | None = None,
        include_report: bool = True,
        report_offset: int = 0,
        report_limit: int = m.DEFAULT_REPORT_LIMIT,
        spill_store: OutputSpillStore | None = None,
    ) -> JsonObject:
        record = self._get(subagent_id, scope=scope)
        visible = [e for e in (project(record.model) if record.model else []) if e.get("kind") != "system"]
        total = len(visible)
        start = min(offset, total) if offset is not None else max(0, total - tail)
        end = min(total, start + tail) if offset is not None else total
        selected: list[JsonValue] = []
        used = 0
        for entry in visible[start:end]:
            compact = m._compact_entry(entry, m.MAX_INSPECT_ENTRY_CHARS)
            size = len(json.dumps(compact, ensure_ascii=False))
            if selected and used + size > m.MAX_INSPECT_TOTAL_CHARS:
                break
            selected.append(compact)
            used += size
        payload: JsonObject = {
            **record.summary(live_execution=self._live_exec(record)),
            "task": record.task, "total_entries": total,
            "returned_range": [start, start + len(selected)], "entries": selected,
        }
        if include_report:
            report = record.report
            start_r, step = max(0, report_offset), max(1, min(report_limit, m.MAX_REPORT_LIMIT))
            chunk = report[start_r : start_r + step]
            has_more = start_r + len(chunk) < len(report)
            payload.update({
                "report_chunk": chunk, "report_offset": start_r, "report_limit": step,
                "report_total_chars": len(report), "report_has_more": has_more,
                "report_next_offset": start_r + len(chunk) if has_more else None,
            })
            if has_more and spill_store is not None:
                payload["report_spill_id"] = spill_store.put("subagent__inspect", report).spill_id
        return payload

    def inspect_detail(self, subagent_id: str, *, since: int | None = None) -> JsonObject | None:
        record = self.records.get(subagent_id)
        return None if record is None else record.detail(since=since, live_execution=self._live_exec(record))

    def has_active(self, scope_key: str) -> bool:
        return any(r.active and r.scope.key == scope_key for r in self.records.values())

    def active_count(self, scope_key: str) -> int:
        return sum(1 for r in self.records.values() if r.active and r.scope.key == scope_key)

    def action_summary(self, scope: ConversationScope) -> list[JsonValue]:
        now = time.time()
        return [r.action_summary(now, live_execution=self._live_exec(r)) for r in self.records.values() if r.active and r.scope == scope]

    def _sorted_summaries(self, pred: Callable[[SubagentRecord], bool]) -> list[JsonValue]:
        now = time.time()
        items = sorted((r for r in self.records.values() if pred(r)), key=lambda r: (not r.active, -r.updated_at))
        return [r.summary(now, live_execution=self._live_exec(r)) for r in items]

    def list_for_scope(self, scope_key: str, *, include_finished: bool = True) -> list[JsonValue]:
        return self._sorted_summaries(lambda r: r.scope.key == scope_key and (include_finished or r.active))

    def snapshot(self) -> list[JsonValue]:
        return self._sorted_summaries(lambda _r: True)

    async def _trim(self) -> None:
        """按已完成记录条数上限淘汰最早的终态记录，零序列化开销。"""
        finished = [k for k, r in self.records.items() if not r.active]
        for victim_id in finished[: max(0, len(finished) - self.max_retained)]:
            victim = self.records.pop(victim_id, None)
            if victim is not None and victim.model is not None:
                await victim.model.close()
                victim.model = None

    async def clear_scope(self, scope_key: str) -> None:
        targets = [r for r in self.records.values() if r.scope.key == scope_key]
        for r in targets:
            if r.active:
                r.cancel_requested = r.suppress_wake = True
        await asyncio.gather(*(self.cancel(r.id, source="system", suppress_wake=True) for r in targets if r.active))
        for r in targets:
            self.records.pop(r.id, None)
            if r.model is not None:
                await r.model.close()
                r.model = None
        self.schedule()

    async def close(self) -> None:
        self.closed = True
        active_ids = [r.id for r in self.records.values() if r.active]
        await asyncio.gather(*(self.cancel(sid, source="system", suppress_wake=True) for sid in active_ids))
        records, self.records = list(self.records.values()), OrderedDict()
        await asyncio.gather(*(r.model.close() for r in records if r.model is not None))
