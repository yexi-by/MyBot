"""有界内存多子代理与 DAG 工作流编排调度器。"""

import asyncio
import json
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Literal

from ..blackboard import MAX_ARTIFACTS, ArtifactRef, SharedBlackboard
from ..configuration import ConfigStore
from ..contracts import (
    ConversationScope,
    JsonObject,
    JsonValue,
    NapCatConnection,
    ToolContext,
    ToolDefinition,
    remember_generated,
)
from ..providers import ModelSession, ProviderCoordinator
from ..registry import ToolRegistry
from ..session_view import project, scrub
from ..settings import ModelEndpoint
from ..skills import SKILL_TOOL_NAME, discover_skills
from .dag import (
    _topological_order,
    build_upstream_handoff,
    format_wakeup,
    format_workflow_wakeup,
    revive_dependents_after_resume,
)
from .models import (
    DEFAULT_RESUME_STEPS,
    MAX_INLINE_REPORT_CHARS,
    MAX_INSPECT_ENTRY_CHARS,
    MAX_INSPECT_TOTAL_CHARS,
    MAX_RETAINED_BYTES,
    MAX_RETAINED_SUBAGENTS,
    MAX_RETAINED_WORKFLOWS,
    TERMINAL_SUBAGENT_STATES,
    FailurePolicy,
    MediaCallback,
    OrchestrateWorkflowInput,
    RecordCallback,
    SessionIdLookup,
    SpawnSubagentInput,
    SteerSource,
    SubagentBusyError,
    SubagentNotFound,
    SubagentRecord,
    SubagentState,
    WakeCallback,
    WorkflowRecord,
    WorkspaceInspector,
    _compact_entry,
    _derive_title,
    _LiveNapCat,
    _source_label,
    _truncate_text,
)
from .profiles import PROFILE_LABELS, _build_profile_filter, _compose_subagent_system
from .runner import run_subagent

logger = logging.getLogger(__name__)


class SubagentManager:
    """有界内存多子代理与 DAG 工作流编排调度器。"""

    def __init__(
        self,
        get_store: Callable[[], ConfigStore],
        registry: ToolRegistry,
        *,
        session_factory: Callable[..., ModelSession] = ModelSession,
        get_napcat: Callable[[str], NapCatConnection] | None = None,
        on_wake: WakeCallback | None = None,
        on_record: RecordCallback | None = None,
        on_media: MediaCallback | None = None,
        get_parent_session_id: SessionIdLookup | None = None,
        provider_coordinator: ProviderCoordinator | None = None,
        workspace_inspector: WorkspaceInspector | None = None,
        stall_notice_seconds: float | None = None,
        watchdog_poll_seconds: float = 1.0,
        max_active_per_scope: int | None = None,
        max_active_total: int | None = None,
        max_retained: int = MAX_RETAINED_SUBAGENTS,
        max_retained_workflows: int = MAX_RETAINED_WORKFLOWS,
        max_retained_bytes: int = MAX_RETAINED_BYTES,
    ) -> None:
        self.get_store = get_store
        self.registry = registry
        self.session_factory = session_factory
        self.get_napcat = get_napcat
        self.on_wake = on_wake
        self.on_record = on_record
        self.on_media = on_media
        self.get_parent_session_id = get_parent_session_id
        self.provider_coordinator = provider_coordinator or ProviderCoordinator()
        self.workspace_inspector = workspace_inspector
        self._stall_notice_override = stall_notice_seconds
        self.watchdog_poll_seconds = watchdog_poll_seconds
        self._max_active_per_scope_override = max_active_per_scope
        self._max_active_total_override = max_active_total
        self.max_retained = max_retained
        self.max_retained_workflows = max_retained_workflows
        self.max_retained_bytes = max_retained_bytes
        self.records: OrderedDict[str, SubagentRecord] = OrderedDict()
        self.workflows: OrderedDict[str, WorkflowRecord] = OrderedDict()
        self.scope_blackboards: dict[str, SharedBlackboard] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self.closed = False

    def _spawn_bg(self, coro: Awaitable[None]) -> asyncio.Task[None]:
        async def _runner() -> None:
            await coro

        task = asyncio.create_task(_runner())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _live_execution_for(self, record: SubagentRecord) -> JsonObject | None:
        if not record.executing or self.workspace_inspector is None:
            return None
        active = self.workspace_inspector.inspect_active(record.id)
        if not active:
            return None
        cleaned = scrub(active[0])
        return cleaned if isinstance(cleaned, dict) else None

    def _finalize_unstarted(
        self,
        record: SubagentRecord,
        state: SubagentState,
        error: str = "",
        *,
        now: float | None = None,
    ) -> None:
        """统一收尾尚未进入 _run 主循环的子代理记录，确保队列清空且已打开的会话轮次正确闭合。"""
        ts = time.time() if now is None else now
        record.state = state
        record.error = error
        record.finished_at = ts
        record.updated_at = ts
        record.current_tool = ""
        record.current_tool_started_at = None
        record.wrapping_up = False
        record.task_handle = None
        record.watchdog_handle = None
        record.inbox.clear()
        if record.model is not None:
            turn_outcome = "cancelled" if state in ("cancelled", "skipped") else state
            record.model.end_turn(turn_outcome)
            record.retained_bytes = record.measure()

    def _scope_exec_limit(self, scope: ConversationScope) -> int:
        if self._max_active_per_scope_override is not None:
            return max(1, self._max_active_per_scope_override)
        return max(1, self.get_store().settings.conversation(scope).subagent.max_active)

    def _total_exec_limit(self) -> int:
        if self._max_active_total_override is not None:
            return max(1, self._max_active_total_override)
        return max(1, self.get_store().settings.runtime.max_active_subagents)

    def _stall_notice_for(self, scope: ConversationScope) -> float:
        if self._stall_notice_override is not None:
            return self._stall_notice_override
        return self.get_store().settings.conversation(scope).subagent.stall_notice_seconds

    def _board_for_record(self, record: SubagentRecord) -> SharedBlackboard:
        if record.workflow_id and (wf := self.workflows.get(record.workflow_id)) is not None:
            return wf.blackboard
        return self.scope_blackboards.setdefault(record.scope.key, SharedBlackboard())

    def _emit_record(self, scope_key: str, message: str, **extra: str) -> None:
        if self.on_record is not None:
            self.on_record(scope_key, "subagent", message, **extra)

    def _executing_counts(self, scope_key: str) -> tuple[int, int]:
        total = 0
        scoped = 0
        for rec in self.records.values():
            if rec.executing:
                total += 1
                if rec.scope.key == scope_key:
                    scoped += 1
        return scoped, total

    def _live_counts(self, scope_key: str) -> tuple[int, int]:
        total = 0
        scoped = 0
        for rec in self.records.values():
            if rec.active:
                total += 1
                if rec.scope.key == scope_key:
                    scoped += 1
        return scoped, total

    def _workflow_executing_count(self, workflow_id: str) -> int:
        return sum(
            1
            for rec in self.records.values()
            if rec.workflow_id == workflow_id and rec.executing
        )

    def _check_queue_capacity(self, scope: ConversationScope, adding: int = 1) -> None:
        if self.closed:
            raise SubagentBusyError("服务正在关闭，无法启动子代理")
        scoped_live, total_live = self._live_counts(scope.key)
        scope_limit = max(16, self._scope_exec_limit(scope) * 4)
        total_limit = max(48, self._total_exec_limit() * 4)
        if scoped_live + adding > scope_limit:
            raise SubagentBusyError(
                f"当前会话活跃与排队子代理总数将超过上限（{scope_limit} 个），"
                "请等待现有任务完成或先取消无关任务"
            )
        if total_live + adding > total_limit:
            raise SubagentBusyError(
                f"全局活跃与排队子代理总数将超过上限（{total_limit} 个），请稍后再试"
            )

    def _inject_background(
        self,
        session: ModelSession,
        scope: ConversationScope,
        tool_filter: Callable[[ToolDefinition], bool],
    ) -> None:
        store = self.get_store()
        skill_tool = self.registry.tools.get(SKILL_TOOL_NAME)
        if skill_tool is not None and self.registry.permitted(scope, skill_tool)[0]:
            skills = [(item.name, item.description) for item in discover_skills(store)]
            if skills:
                session.add_background(
                    json.dumps(
                        {
                            "可用技能目录": [
                                {"名称": name, "说明": desc} for name, desc in skills
                            ],
                            "说明": "处理对应任务前先调用 skill__load 读取规范。",
                        },
                        ensure_ascii=False,
                    ),
                    "background",
                )
        deferred_mcp = self.registry.deferred_mcp_summary(scope, tool_filter=tool_filter)
        if deferred_mcp:
            session.add_background(
                json.dumps(
                    {
                        "按需MCP工具目录": [
                            {"服务": server, "工具数": count} for server, count in deferred_mcp
                        ],
                        "说明": "调用 qq__search_tools（传关键词或 category='mcp.<服务名>'）查看定义，再用 qq__call_tool 调用。",
                    },
                    ensure_ascii=False,
                ),
                "background",
            )

    def _launch_record(self, record: SubagentRecord) -> bool:
        """为已就绪的排队子代理初始化/复用独立会话并拉起执行协程；失败则直接收敛为 failed。"""
        if self.closed or record.cancel_requested:
            return False
        if record.model is not None:
            record.model.default_request_kind = "subagent"
            record.model.coordinator = self.provider_coordinator
            now = time.time()
            record.state = "running"
            record.started_at = now
            record.updated_at = now
            record.last_activity_at = now
            record.last_stall_notice_at = now
            record.finished_at = None
            record.skip_terminal_progression = False
            record.wrapping_up = False
            record.time_warned = False
            record.retained_bytes = record.measure()
            self.records.move_to_end(record.id)
            record.task_handle = asyncio.create_task(
                run_subagent(self, record, record.run_generation)
            )
            return True
        store = self.get_store()
        endpoints = store.settings.subagent_endpoints(
            record.scope, reasoning_effort=record.reasoning_effort
        )
        if not endpoints:
            record.state = "failed"
            record.error = "当前会话未配置有效模型"
            record.finished_at = time.time()
            record.updated_at = record.finished_at
            self._emit_record(
                record.scope.key,
                f"子代理「{record.title}」（{record.id}）启动失败：{record.error}",
                status="error",
                subagent_id=record.id,
                profile=record.profile,
                **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
            )
            return False
        endpoint = next(
            (ep for ep in endpoints if self.provider_coordinator.is_available(ep)),
            endpoints[0],
        )

        tool_filter = _build_profile_filter(record.profile, record.tool_categories)
        prompt_payload: JsonObject = {
            "来源会话": record.scope.model_dump(mode="json"),
            "任务标题": record.title,
            "角色": f"{record.profile}（{PROFILE_LABELS.get(record.profile, record.profile)}）",
            "委派任务": record.task,
        }
        if record.workflow_id:
            prompt_payload["所属工作流"] = record.workflow_id
        if record.node_key:
            prompt_payload["节点标识"] = record.node_key
        if record.context_hint:
            prompt_payload["补充背景"] = record.context_hint
        if record.depends_on_ids:
            upstream = build_upstream_handoff(record, self.records)
            if upstream:
                prompt_payload["上游依赖成果"] = upstream
        board = self._board_for_record(record)
        if board.entries or board.artifacts:
            prompt_payload["共享黑板索引"] = board.read()

        session = self.session_factory(
            endpoint,
            _compose_subagent_system(record.profile),
            json.dumps(prompt_payload, ensure_ascii=False),
        )
        session.default_request_kind = "subagent"
        session.coordinator = self.provider_coordinator
        session.spill_store = record.spill_store
        session.media_limit = store.settings.napcat.media_max_bytes
        self._inject_background(session, record.scope, tool_filter)

        now = time.time()
        record.model = session
        record.state = "running"
        record.started_at = now
        record.updated_at = now
        record.last_activity_at = now
        record.last_stall_notice_at = now
        record.finished_at = None
        record.skip_terminal_progression = False
        record.wrapping_up = False
        record.time_warned = False
        record.retained_bytes = record.measure()
        self.records.move_to_end(record.id)
        self._emit_record(
            record.scope.key,
            f"启动后台子代理「{record.title}」（{record.id}）",
            status="running",
            subagent_id=record.id,
            profile=record.profile,
            **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
        )
        record.task_handle = asyncio.create_task(run_subagent(self, record, record.run_generation))
        return True

    def schedule(self) -> list[SubagentRecord]:
        """公开调度入口：配置提高并发上限后可立即拉起排队中的子代理。"""
        return self._schedule()

    def _schedule(self) -> list[SubagentRecord]:
        """跨会话公平并发调度：按会话当前在跑数最少优先（同额保持 FIFO）拉起就绪子代理。"""
        if self.closed:
            return []
        launched: list[SubagentRecord] = []
        failed_during_launch: list[SubagentRecord] = []
        total_limit = self._total_exec_limit()

        scope_running: dict[str, int] = {}
        wf_running: dict[str, int] = {}
        total_running = 0
        for rec in self.records.values():
            if rec.executing:
                total_running += 1
                scope_running[rec.scope.key] = scope_running.get(rec.scope.key, 0) + 1
                if rec.workflow_id:
                    wf_running[rec.workflow_id] = wf_running.get(rec.workflow_id, 0) + 1

        candidates: list[tuple[int, SubagentRecord]] = [
            (fifo_idx, rec)
            for fifo_idx, rec in enumerate(list(self.records.values()))
            if rec.state == "queued" and not rec.cancel_requested
        ]

        eligible_pool: list[tuple[int, SubagentRecord]] = []
        for fifo_idx, rec in candidates:
            if reason := self._policy_alive(rec):
                err = "" if reason == "cancelled" else reason
                self._finalize_unstarted(rec, "cancelled", err)
                self._emit_record(
                    rec.scope.key,
                    f"子代理「{rec.title}」已停止（{err or '已取消'}）",
                    status="cancelled",
                    subagent_id=rec.id,
                    **({"workflow_id": rec.workflow_id} if rec.workflow_id else {}),
                )
                failed_during_launch.append(rec)
            else:
                eligible_pool.append((fifo_idx, rec))

        while total_running < total_limit and eligible_pool:
            best_pos: int | None = None
            best_key: tuple[int, int] | None = None
            for pos, (fifo_idx, rec) in enumerate(eligible_pool):
                s_run = scope_running.get(rec.scope.key, 0)
                if s_run >= self._scope_exec_limit(rec.scope):
                    continue
                if rec.workflow_id and (wf := self.workflows.get(rec.workflow_id)) is not None:
                    if wf_running.get(wf.id, 0) >= wf.max_parallel:
                        continue
                rank = (s_run, fifo_idx)
                if best_key is None or rank < best_key:
                    best_key = rank
                    best_pos = pos
            if best_pos is None:
                break
            _, chosen = eligible_pool.pop(best_pos)
            if self._launch_record(chosen):
                total_running += 1
                scope_running[chosen.scope.key] = scope_running.get(chosen.scope.key, 0) + 1
                if chosen.workflow_id:
                    wf_running[chosen.workflow_id] = wf_running.get(chosen.workflow_id, 0) + 1
                launched.append(chosen)
            elif not chosen.active:
                failed_during_launch.append(chosen)

        for failed_rec in failed_during_launch:
            self._spawn_bg(self._on_node_terminal(failed_rec))
        return launched

    def spawn(self, context: ToolContext, request: SpawnSubagentInput) -> SubagentRecord:
        scope = context.scope
        self._check_queue_capacity(scope, adding=1)
        store = self.get_store()
        endpoint = store.settings.subagent_endpoint(
            scope, reasoning_effort=request.reasoning_effort
        )
        if endpoint is None:
            raise ValueError("当前会话未配置有效模型")

        dep_ids: list[str] = []
        for raw_dep in request.depends_on:
            dep_id = raw_dep.strip()
            if not dep_id:
                continue
            dep_rec = self.records.get(dep_id)
            if dep_rec is None or dep_rec.scope != scope:
                raise ValueError(f"前置依赖子代理不存在或不属于当前会话：{dep_id}")
            if dep_id not in dep_ids:
                dep_ids.append(dep_id)

        sub_cfg = store.settings.conversation(scope).subagent
        max_steps = request.max_steps if request.max_steps is not None else sub_cfg.default_max_steps
        timeout_seconds = (
            request.timeout_seconds
            if request.timeout_seconds is not None
            else sub_cfg.default_timeout_seconds
        )
        sub_id = "sub_" + uuid.uuid4().hex[:10]
        title = _derive_title(request.title, request.task)
        parent_session_id = (
            self.get_parent_session_id(scope.key) if self.get_parent_session_id is not None else ""
        )

        initial_state: SubagentState = "queued"
        skip_error = ""
        if dep_ids:
            dep_records = [self.records[d] for d in dep_ids]
            if any(d.state in ("failed", "timeout", "cancelled", "skipped") for d in dep_records):
                bad = next(
                    d for d in dep_records if d.state in ("failed", "timeout", "cancelled", "skipped")
                )
                raise ValueError(f"前置依赖 {bad.id} 已处于异常状态（{bad.state}），无法继续依赖")
            if any(d.active for d in dep_records):
                initial_state = "waiting"

        now = time.time()
        record = SubagentRecord(
            id=sub_id,
            scope=scope,
            parent_session_id=parent_session_id,
            title=title,
            task=request.task,
            context_hint=request.context_hint.strip(),
            model=None,
            state=initial_state,
            created_at=now,
            started_at=now,
            updated_at=now,
            last_activity_at=now,
            last_stall_notice_at=now,
            max_steps=max_steps,
            timeout_seconds=timeout_seconds,
            check_in_seconds=request.check_in_seconds,
            profile=request.profile,
            tool_categories=tuple(request.tool_categories),
            reasoning_effort=request.reasoning_effort,
            depends_on_ids=tuple(dep_ids),
            wake_policy=request.wake_policy,
            read_workspace=context.read_workspace,
            write_workspace=context.write_workspace,
            fallback_napcat=context.napcat,
            fallback_generated_media=context.generated_media,
            error=skip_error,
        )
        self.records[sub_id] = record
        self.records.move_to_end(sub_id)
        if initial_state == "queued":
            self._schedule()
        else:
            self._emit_record(
                scope.key,
                f"登记等待前置依赖的子代理「{title}」（{sub_id}）",
                status="running",
                subagent_id=sub_id,
                profile=record.profile,
            )
        return record

    def orchestrate(
        self, context: ToolContext, request: OrchestrateWorkflowInput
    ) -> WorkflowRecord:
        """创建并调度多子代理 DAG 工作流：校验无环性、建立共享黑板并拉起所有无前置依赖的节点。"""
        scope = context.scope
        ordered_nodes = _topological_order(request.nodes)
        self._check_queue_capacity(scope, adding=len(ordered_nodes))
        store = self.get_store()
        if store.settings.subagent_endpoint(scope) is None:
            raise ValueError("当前会话未配置有效模型")

        sub_cfg = store.settings.conversation(scope).subagent
        wf_id = "wf_" + uuid.uuid4().hex[:10]
        parent_session_id = (
            self.get_parent_session_id(scope.key) if self.get_parent_session_id is not None else ""
        )
        now = time.time()
        key_to_id: dict[str, str] = {
            node.key: "sub_" + uuid.uuid4().hex[:10] for node in ordered_nodes
        }
        workflow = WorkflowRecord(
            id=wf_id,
            scope=scope,
            parent_session_id=parent_session_id,
            title=request.title.strip(),
            description=request.description.strip(),
            failure_policy=request.failure_policy,
            wake_policy=request.wake_policy,
            max_parallel=request.max_parallel,
            state="running",
            created_at=now,
            updated_at=now,
            node_keys=[node.key for node in ordered_nodes],
            key_to_id=key_to_id,
        )
        self.workflows[wf_id] = workflow
        self.workflows.move_to_end(wf_id)

        for node in ordered_nodes:
            sub_id = key_to_id[node.key]
            dep_keys = tuple(dict.fromkeys(node.depends_on))
            dep_ids = tuple(key_to_id[k] for k in dep_keys)
            hint_parts = [part for part in (workflow.description, node.context_hint.strip()) if part]
            record = SubagentRecord(
                id=sub_id,
                scope=scope,
                parent_session_id=parent_session_id,
                title=_derive_title(node.title, node.task),
                task=node.task,
                context_hint="\n\n".join(hint_parts),
                model=None,
                state="waiting" if dep_ids else "queued",
                created_at=now,
                started_at=now,
                updated_at=now,
                last_activity_at=now,
                last_stall_notice_at=now,
                max_steps=(
                    node.max_steps if node.max_steps is not None else sub_cfg.default_max_steps
                ),
                timeout_seconds=(
                    node.timeout_seconds
                    if node.timeout_seconds is not None
                    else sub_cfg.default_timeout_seconds
                ),
                check_in_seconds=None,
                profile=node.profile,
                tool_categories=tuple(node.tool_categories),
                reasoning_effort=node.reasoning_effort,
                workflow_id=wf_id,
                node_key=node.key,
                depends_on_ids=dep_ids,
                depends_on_keys=dep_keys,
                wake_policy="silent",
                read_workspace=context.read_workspace,
                write_workspace=context.write_workspace,
                fallback_napcat=context.napcat,
                fallback_generated_media=context.generated_media,
            )
            self.records[sub_id] = record
            self.records.move_to_end(sub_id)

        self._emit_record(
            scope.key,
            f"启动多子代理工作流「{workflow.title}」（{wf_id}，共 {len(ordered_nodes)} 个节点）",
            status="running",
            workflow_id=wf_id,
        )
        self._schedule()
        return workflow

    async def send_message(
        self,
        subagent_id: str,
        message: str,
        *,
        source: SteerSource,
        scope: ConversationScope | None = None,
        extra_steps: int | None = None,
        timeout_seconds: float | None = None,
    ) -> JsonObject:
        record = self._get(subagent_id, scope=scope)
        text = message.strip()
        if not text:
            raise ValueError("指示内容不能为空")
        now = time.time()
        if record.active:
            # 仅入队纠偏指令，不刷新 last_activity_at，避免掩盖子代理实际卡顿并重置停滞看门狗。
            record.inbox.append((source, text))
            record.updated_at = now
            self.records.move_to_end(record.id)
            self._emit_record(
                record.scope.key,
                f"向子代理「{record.title}」注入纠偏指令（{_source_label(source)}）",
                status="running",
                subagent_id=record.id,
                **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
            )
            return {
                "subagent_id": record.id,
                "title": record.title,
                "mode": "steered",
                "state": record.state,
                "queued_messages": len(record.inbox),
                "notice": (
                    "指令已入队，当前工具调用结束后立即注入。"
                    if record.executing
                    else "指令已入队，子代理启动后读取执行。"
                ),
            }

        if self.get_parent_session_id is not None and record.parent_session_id:
            current_parent = self.get_parent_session_id(record.scope.key)
            if current_parent != record.parent_session_id:
                raise SubagentBusyError("所属主会话已重置，不能续跑旧会话的子代理")
        self._check_queue_capacity(record.scope, adding=1)
        store = self.get_store()
        if not store.settings.conversation(record.scope).enabled:
            raise ValueError("所属会话当前未启用，无法续跑子代理")
        endpoints = store.settings.subagent_endpoints(
            record.scope, reasoning_effort=record.reasoning_effort
        )
        if not endpoints:
            raise ValueError("所属会话未配置有效模型，无法续跑子代理")
        # 若子代理当前已位于健康备选路由且主模型仍在冷却，优先沿用当前路由，避免 B->A->B 双重重置。
        current_ep = record.model.settings if record.model is not None else None
        if (
            current_ep is not None
            and not self.provider_coordinator.is_available(endpoints[0])
            and self.provider_coordinator.is_available(current_ep)
            and any(ep.route_key() == current_ep.route_key() for ep in endpoints)
        ):
            endpoint = next(ep for ep in endpoints if ep.route_key() == current_ep.route_key())
        else:
            endpoint = next(
                (ep for ep in endpoints if self.provider_coordinator.is_available(ep)),
                endpoints[0],
            )

        if record.model is None:
            if record.state != "skipped":
                raise SubagentBusyError("该子代理上下文已释放，无法续跑")
            record.context_hint = (
                f"{record.context_hint}\n\n[{_source_label(source)}补充指示]\n{text}".strip()
            )
            record.report = ""
            record.error = ""
            record.retry_count = 0
            record.consecutive_retries = 0
            record.last_request_error = ""
            record.inbox.clear()
            record.cancel_requested = False
            record.stop_reason = ""
            record.suppress_wake = False
            record.skip_terminal_progression = False
            record.wrapping_up = False
            record.time_warned = False
            record.finished_at = None
            record.state = "queued"
            record.updated_at = now
            record.last_activity_at = now
            record.last_stall_notice_at = now
            record.stall_notices_sent = 0
            record.run_generation += 1
            if extra_steps is not None:
                record.max_steps = extra_steps
            if timeout_seconds is not None:
                record.timeout_seconds = timeout_seconds
            self.records.move_to_end(record.id)
            revived = revive_dependents_after_resume(record, self.records, self.workflows)
            self._emit_record(
                record.scope.key,
                f"重新激活跳过的子代理「{record.title}」（{_source_label(source)}）",
                status="running",
                subagent_id=record.id,
                **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
            )
            self._schedule()
            return {
                "subagent_id": record.id,
                "title": record.title,
                "mode": "resumed",
                "state": record.state,
                "max_steps": record.max_steps,
                "timeout_seconds": record.timeout_seconds,
                "revived_dependents": revived,
                "notice": (
                    f"已重新激活此前跳过的节点并自动恢复 {revived} 个下游等待节点。"
                    if revived > 0
                    else "已重新激活此前跳过的节点并纳入调度队列。"
                ),
            }

        await record.model.configure(endpoint, _compose_subagent_system(record.profile))
        record.model.default_request_kind = "subagent"
        record.model.coordinator = self.provider_coordinator
        record.model.media_limit = store.settings.napcat.media_max_bytes
        resume_payload: JsonObject = {
            "来源会话": record.scope.model_dump(mode="json"),
            "来源": _source_label(source),
            "子代理续跑指令": text,
        }
        record.model.begin_turn(json.dumps(resume_payload, ensure_ascii=False))
        record.steps = 0
        record.max_steps = extra_steps if extra_steps is not None else DEFAULT_RESUME_STEPS
        if timeout_seconds is not None:
            record.timeout_seconds = timeout_seconds
        record.cancel_requested = False
        record.stop_reason = ""
        record.suppress_wake = False
        record.skip_terminal_progression = False
        record.wrapping_up = False
        record.time_warned = False
        record.report = ""
        record.error = ""
        record.retry_count = 0
        record.consecutive_retries = 0
        record.last_request_error = ""
        record.state = "queued"
        record.updated_at = now
        record.finished_at = None
        record.last_activity_at = now
        record.last_stall_notice_at = now
        record.stall_notices_sent = 0
        record.run_generation += 1
        record.retained_bytes = record.measure()
        self.records.move_to_end(record.id)
        revived = revive_dependents_after_resume(record, self.records, self.workflows)
        self._emit_record(
            record.scope.key,
            f"续跑子代理「{record.title}」（{_source_label(source)}）",
            status="running",
            subagent_id=record.id,
            **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
        )
        self._schedule()
        state_notice = (
            "已在原上下文中继续运行"
            if record.state == "running"
            else "并发已满，已排队等待恢复运行"
        )
        return {
            "subagent_id": record.id,
            "title": record.title,
            "mode": "resumed",
            "state": record.state,
            "max_steps": record.max_steps,
            "timeout_seconds": record.timeout_seconds,
            "revived_dependents": revived,
            "notice": (
                f"{state_notice}，已恢复 {revived} 个下游节点，完成后自动唤醒。"
                if revived > 0
                else f"{state_notice}，完成后自动唤醒。"
            ),
        }

    async def broadcast_workflow_steer(
        self,
        workflow_id: str,
        message: str,
        *,
        source: SteerSource,
        scope: ConversationScope | None = None,
    ) -> JsonObject:
        wf = self._get_workflow(workflow_id, scope=scope)
        text = message.strip()
        if not text:
            raise ValueError("指示内容不能为空")
        targets = [rec for rec in wf.node_records(self.records) if rec.active]
        if not targets:
            raise SubagentBusyError("该工作流当前没有活跃或等待中的节点可接收广播指令")
        now = time.time()
        steered_ids: list[str] = []
        for rec in targets:
            # 仅入队纠偏指令，不刷新 last_activity_at。
            rec.inbox.append((source, text))
            rec.updated_at = now
            steered_ids.append(rec.id)
        wf.updated_at = now
        self._emit_record(
            wf.scope.key,
            f"向工作流「{wf.title}」的 {len(steered_ids)} 个活跃节点广播纠偏指令（{_source_label(source)}）",
            status="running",
            workflow_id=wf.id,
        )
        return {
            "workflow_id": wf.id,
            "title": wf.title,
            "mode": "broadcast_steered",
            "affected_subagents": [sid for sid in steered_ids],
            "notice": f"已向 {len(steered_ids)} 个活跃/等待节点写入纠偏指令。",
        }

    async def cancel(
        self,
        subagent_id: str,
        *,
        scope: ConversationScope | None = None,
        reason: str = "",
        source: Literal["main_agent", "operator", "system"] = "main_agent",
        suppress_wake: bool = False,
        trigger_progression: bool = True,
    ) -> bool:
        record = self.records.get(subagent_id)
        if record is None or (scope is not None and record.scope != scope):
            return False
        if not record.active:
            return False
        record.cancel_requested = True
        record.stop_reason = "cancelled"
        if suppress_wake:
            record.suppress_wake = True
        if not trigger_progression:
            record.skip_terminal_progression = True
        if reason.strip():
            record.error = reason.strip()
        elif source == "operator":
            record.error = "管理员已在控制台手动停止"
        elif source == "main_agent":
            record.error = "主会话已停止该子代理"
        task = record.task_handle
        watchdog = record.watchdog_handle
        if watchdog is not None:
            watchdog.cancel()
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if record.active:
            self._finalize_unstarted(record, "cancelled", record.error)
            self._emit_record(
                record.scope.key,
                f"子代理「{record.title}」已停止",
                status="cancelled",
                subagent_id=record.id,
                **({"workflow_id": record.workflow_id} if record.workflow_id else {}),
            )
            if trigger_progression:
                await self._on_node_terminal(record)
            await self._trim()
        return True

    async def cancel_workflow(
        self,
        workflow_id: str,
        *,
        scope: ConversationScope | None = None,
        reason: str = "",
        source: Literal["main_agent", "operator", "system"] = "main_agent",
    ) -> JsonObject:
        wf = self._get_workflow(workflow_id, scope=scope)
        live = [rec for rec in wf.node_records(self.records) if rec.active]
        if not wf.active and not live:
            return {
                "workflow_id": wf.id,
                "cancelled": False,
                "state": wf.state,
                "cancelled_subagents": [],
            }
        wf.cancel_requested = True
        cancelled_ids: list[str] = []
        if live:
            results = await asyncio.gather(
                *(
                    self.cancel(
                        rec.id,
                        scope=scope,
                        reason=reason or "所属工作流已停止",
                        source=source,
                        suppress_wake=True,
                        trigger_progression=False,
                    )
                    for rec in live
                )
            )
            cancelled_ids = [
                rec.id for rec, ok in zip(live, results, strict=True) if ok
            ]
        wf.state = "cancelled"
        wf.finished_at = time.time()
        wf.updated_at = wf.finished_at
        wf.settled_generation = wf.run_generation
        self._emit_record(
            wf.scope.key,
            f"多子代理工作流「{wf.title}」（{wf.id}）已整体停止（取消 {len(cancelled_ids)} 个节点）",
            status="cancelled",
            workflow_id=wf.id,
        )
        self._schedule()
        await self._trim()
        return {
            "workflow_id": wf.id,
            "cancelled": True,
            "state": wf.state,
            "cancelled_subagents": [sid for sid in cancelled_ids],
        }

    def _get(self, subagent_id: str, *, scope: ConversationScope | None = None) -> SubagentRecord:
        record = self.records.get(subagent_id)
        if record is None or (scope is not None and record.scope != scope):
            raise SubagentNotFound("未找到属于当前会话的该子代理（可能不存在或已被回收）")
        return record

    def _get_workflow(
        self, workflow_id: str, *, scope: ConversationScope | None = None
    ) -> WorkflowRecord:
        wf = self.workflows.get(workflow_id)
        if wf is None or (scope is not None and wf.scope != scope):
            raise SubagentNotFound("未找到属于当前会话的该工作流（可能不存在或已被回收）")
        return wf

    def _policy_alive(self, record: SubagentRecord) -> str | None:
        if self.closed or record.cancel_requested:
            return "cancelled"
        store = self.get_store()
        if not store.settings.conversation(record.scope).enabled:
            return "所属会话已禁用"
        if self.get_parent_session_id is not None and record.parent_session_id:
            if self.get_parent_session_id(record.scope.key) != record.parent_session_id:
                return "所属主会话已重置"
        required_tool_name = "subagent__orchestrate" if record.workflow_id else "subagent__spawn"
        required_tool = self.registry.tools.get(required_tool_name)
        if required_tool is not None and not self.registry.permitted(record.scope, required_tool)[0]:
            return "当前会话已关闭子代理权限"
        return None

    def _subagent_endpoints(self, record: SubagentRecord) -> list[ModelEndpoint]:
        return self.get_store().settings.subagent_endpoints(
            record.scope, reasoning_effort=record.reasoning_effort
        )

    def _child_context(self, record: SubagentRecord) -> ToolContext:
        assert record.fallback_napcat is not None
        live_napcat = _LiveNapCat(self.get_napcat, record.scope.bot_id, record.fallback_napcat)
        tool_filter = _build_profile_filter(record.profile, record.tool_categories)
        read_tool = self.registry.tools.get("workspace__read_file")
        write_tool = self.registry.tools.get("workspace__write_file")
        allow_read = read_tool is None or tool_filter(read_tool)
        allow_write = write_tool is None or tool_filter(write_tool)
        return ToolContext(
            scope=record.scope,
            turn_id=record.id,
            napcat=live_napcat,
            cancelled=lambda: record.cancel_requested or self.closed,
            spill_store=record.spill_store,
            read_workspace=record.read_workspace if allow_read else None,
            write_workspace=record.write_workspace if allow_write else None,
            is_subagent=True,
            subagent_id=record.id,
        )

    def _sync_media(
        self, record: SubagentRecord, child_context: ToolContext, synced_ids: set[str]
    ) -> None:
        board = self._board_for_record(record)
        for gid, item in child_context.generated_media.items():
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
                art = ArtifactRef(
                    path="",
                    generated_id=gid,
                    kind="image" if item.mime_type.startswith("image/") else "other",
                    description=f"生成媒体（{item.mime_type}，{len(item.content)} 字节）",
                    producer_id=record.id,
                    producer_title=record.title,
                    created_at=time.time(),
                )
                record.artifacts.append(art)
                if len(record.artifacts) > MAX_ARTIFACTS:
                    del record.artifacts[:-MAX_ARTIFACTS]
                board.add_artifact(art)

    async def _notify_parent(self, record: SubagentRecord, event_type: str) -> None:
        if self.on_wake is None or self.closed:
            return
        record.event_seq += 1
        event_id = f"{record.id}:{record.run_generation}:{record.event_seq}:{event_type}"
        live_exec = (
            self._live_execution_for(record)
            if event_type in ("check_in", "stall_warning")
            else None
        )
        text = format_wakeup(record, event_type, live_execution=live_exec)
        try:
            await self.on_wake(
                record.scope,
                record.parent_session_id,
                event_id,
                event_type,
                record.title,
                text,
            )
        except Exception as exc:
            logger.error(
                "subagent_wake_failed id=%s scope=%s error_type=%s",
                record.id,
                record.scope.key,
                type(exc).__name__,
                exc_info=True,
            )

    async def _notify_parent_workflow(self, wf: WorkflowRecord, event_type: str) -> None:
        if self.on_wake is None or self.closed:
            return
        wf.event_seq += 1
        event_id = f"{wf.id}:{wf.run_generation}:{wf.event_seq}:{event_type}"
        text = format_workflow_wakeup(wf, self.records)
        try:
            await self.on_wake(
                wf.scope,
                wf.parent_session_id,
                event_id,
                event_type,
                f"工作流：{wf.title}",
                text,
            )
        except Exception as exc:
            logger.error(
                "workflow_wake_failed id=%s scope=%s error_type=%s",
                wf.id,
                wf.scope.key,
                type(exc).__name__,
                exc_info=True,
            )

    async def _on_node_terminal(self, record: SubagentRecord) -> None:
        """节点到达终态后的统一 DAG 推进、失败传播、队列拉起与聚合唤醒入口。"""
        now = time.time()
        wf = self.workflows.get(record.workflow_id) if record.workflow_id else None

        # 1. 工作流 abort_all 快速中止策略
        if (
            wf is not None
            and wf.active
            and not wf.cancel_requested
            and wf.failure_policy == "abort_all"
        ):
            failed_trigger = (
                record
                if record.state in ("failed", "timeout", "cancelled")
                else next(
                    (
                        n
                        for n in wf.node_records(self.records)
                        if n.state in ("failed", "timeout", "cancelled")
                    ),
                    None,
                )
            )
            if failed_trigger is not None:
                trigger_label = failed_trigger.node_key or failed_trigger.id
                others = [
                    rec
                    for rec in wf.node_records(self.records)
                    if rec.id != failed_trigger.id and rec.active
                ]
                for other in others:
                    if other.state in ("waiting", "queued"):
                        self._finalize_unstarted(
                            other,
                            "skipped",
                            f"因节点 {trigger_label} 失败（{failed_trigger.state}），触发工作流整体中止",
                            now=now,
                        )
                running_others = [other for other in others if other.executing]
                if running_others:
                    await asyncio.gather(
                        *(
                            self.cancel(
                                other.id,
                                reason=f"因节点 {trigger_label} 失败触发工作流整体中止",
                                source="system",
                                suppress_wake=True,
                                trigger_progression=False,
                            )
                            for other in running_others
                        )
                    )

        # 2. 扫描所有 waiting 节点
        skipped_standalone: list[SubagentRecord] = []
        propagated = True
        while propagated:
            propagated = False
            for candidate in list(self.records.values()):
                if candidate.state != "waiting" or not candidate.depends_on_ids:
                    continue
                cand_wf = (
                    self.workflows.get(candidate.workflow_id)
                    if candidate.workflow_id
                    else None
                )
                if cand_wf is not None and cand_wf.cancel_requested:
                    self._finalize_unstarted(candidate, "skipped", "所属工作流已停止", now=now)
                    propagated = True
                    continue
                if cand_wf is not None and cand_wf.failure_policy == "abort_all":
                    failed_peer = next(
                        (
                            n
                            for n in cand_wf.node_records(self.records)
                            if n.state in ("failed", "timeout", "cancelled")
                        ),
                        None,
                    )
                    if failed_peer is not None:
                        peer_label = failed_peer.node_key or failed_peer.id
                        self._finalize_unstarted(
                            candidate,
                            "skipped",
                            f"因节点 {peer_label} 失败（{failed_peer.state}），触发工作流整体中止",
                            now=now,
                        )
                        propagated = True
                        continue
                policy: FailurePolicy = (
                    cand_wf.failure_policy if cand_wf is not None else "fail_fast_dependents"
                )
                deps = [self.records.get(dep_id) for dep_id in candidate.depends_on_ids]
                if any(d is None for d in deps):
                    self._finalize_unstarted(candidate, "skipped", "前置依赖记录已被回收", now=now)
                    if cand_wf is None:
                        skipped_standalone.append(candidate)
                    propagated = True
                    continue
                dep_recs = [d for d in deps if d is not None]
                if any(d.active for d in dep_recs):
                    continue
                bad_dep = next(
                    (
                        d
                        for d in dep_recs
                        if d.state in ("failed", "timeout", "cancelled", "skipped")
                    ),
                    None,
                )
                if bad_dep is not None and policy != "continue_partial":
                    dep_label = bad_dep.node_key or bad_dep.id
                    self._finalize_unstarted(
                        candidate,
                        "skipped",
                        f"前置依赖 {dep_label} 未成功（{bad_dep.state}）",
                        now=now,
                    )
                    if cand_wf is None:
                        skipped_standalone.append(candidate)
                    propagated = True
                else:
                    candidate.state = "queued"
                    candidate.updated_at = now
                    propagated = True

        # 3. 释放槽位后立即公平调度
        self._schedule()

        # 3.5 通知被跳过的独立子代理
        for skipped in skipped_standalone:
            if skipped.wake_policy != "silent" and not skipped.suppress_wake and not self.closed:
                await self._notify_parent(skipped, "skipped")

        # 4. 工作流整体收敛判定与单次 Fan-In 唤醒
        if wf is not None:
            wf.updated_at = now
            nodes = wf.node_records(self.records)
            all_terminal = all(n.state in TERMINAL_SUBAGENT_STATES for n in nodes)
            if all_terminal and wf.settled_generation != wf.run_generation:
                wf.settled_generation = wf.run_generation
                wf.finished_at = now
                if wf.cancel_requested:
                    wf.state = "cancelled"
                elif all(n.state == "completed" for n in nodes):
                    wf.state = "completed"
                elif any(n.state in ("completed", "step_limit") for n in nodes):
                    wf.state = "partial"
                else:
                    wf.state = "failed"
                act_status = (
                    "error"
                    if wf.state == "failed"
                    else "warning"
                    if wf.state == "partial"
                    else wf.state
                )
                self._emit_record(
                    wf.scope.key,
                    f"多子代理工作流「{wf.title}」（{wf.id}）结束：{wf.state}",
                    status=act_status,
                    workflow_id=wf.id,
                )
                if wf.wake_policy != "silent" and not wf.cancel_requested and not self.closed:
                    wake_event = "completed" if wf.state in ("completed", "partial") else "failed"
                    await self._notify_parent_workflow(wf, wake_event)
            elif not all_terminal and not wf.cancel_requested and not record.suppress_wake:
                if wf.wake_policy == "each_node" and record.state in (
                    "completed",
                    "step_limit",
                    "timeout",
                    "failed",
                ):
                    await self._notify_parent(record, record.state)
                elif wf.wake_policy == "on_failure_or_complete" and record.state in (
                    "timeout",
                    "failed",
                ):
                    await self._notify_parent(record, record.state)
            await self._trim()
            return

        # 5. 独立子代理的唤醒通知
        if (
            record.wake_policy != "silent"
            and not record.suppress_wake
            and record.state in ("completed", "step_limit", "timeout", "failed")
            and not self.closed
        ):
            await self._notify_parent(record, record.state)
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
    ) -> JsonObject:
        record = self._get(subagent_id, scope=scope)
        raw_entries = project(record.model) if record.model is not None else []
        visible = [entry for entry in raw_entries if entry.get("kind") != "system"]
        total = len(visible)
        if offset is not None:
            start = min(offset, total)
            end = min(total, start + tail)
        else:
            end = total
            start = max(0, total - tail)

        selected: list[JsonValue] = []
        used_chars = 0
        for entry in visible[start:end]:
            compact = _compact_entry(entry, MAX_INSPECT_ENTRY_CHARS)
            size = len(json.dumps(compact, ensure_ascii=False))
            if selected and used_chars + size > MAX_INSPECT_TOTAL_CHARS:
                break
            selected.append(compact)
            used_chars += size

        payload: JsonObject = {
            **record.summary(live_execution=self._live_execution_for(record)),
            "task": _truncate_text(record.task, 2000),
            "checkpoints": [cp.public() for cp in record.checkpoints],
            "total_entries": total,
            "returned_range": [start, start + len(selected)],
            "entries": selected,
        }
        if include_report:
            report = record.report
            chunk = report[report_offset : report_offset + MAX_INLINE_REPORT_CHARS]
            payload["report_chunk"] = chunk
            payload["report_offset"] = report_offset
            payload["report_total_chars"] = len(report)
            payload["report_truncated"] = report_offset + len(chunk) < len(report)
        return payload

    def inspect_workflow_for_agent(
        self, workflow_id: str, scope: ConversationScope
    ) -> JsonObject:
        wf = self._get_workflow(workflow_id, scope=scope)
        return wf.detail(self.records, live_lookup=self._live_execution_for)

    def inspect_detail(self, subagent_id: str, *, since: int | None = None) -> JsonObject | None:
        record = self.records.get(subagent_id)
        if record is None:
            return None
        board = self._board_for_record(record)
        return record.detail(
            since=since,
            board=board,
            live_execution=self._live_execution_for(record),
        )

    def inspect_workflow_detail(self, workflow_id: str) -> JsonObject | None:
        wf = self.workflows.get(workflow_id)
        if wf is None:
            return None
        return wf.detail(self.records, live_lookup=self._live_execution_for)

    def has_active(self, scope_key: str) -> bool:
        return any(rec.active and rec.scope.key == scope_key for rec in self.records.values())

    def active_count(self, scope_key: str) -> int:
        return sum(1 for rec in self.records.values() if rec.active and rec.scope.key == scope_key)

    def action_summary(self, scope: ConversationScope) -> list[JsonValue]:
        now = time.time()
        active: list[JsonValue] = [
            rec.action_summary(now, live_execution=self._live_execution_for(rec))
            for rec in self.records.values()
            if rec.active and rec.scope == scope
        ]
        return active

    def list_for_scope(self, scope_key: str, *, include_finished: bool = True) -> list[JsonValue]:
        now = time.time()
        items = [
            rec
            for rec in self.records.values()
            if rec.scope.key == scope_key and (include_finished or rec.active)
        ]
        items.sort(key=lambda rec: (not rec.active, -rec.updated_at))
        return [rec.summary(now, live_execution=self._live_execution_for(rec)) for rec in items]

    def list_workflows_for_scope(
        self, scope_key: str, *, include_finished: bool = True
    ) -> list[JsonValue]:
        now = time.time()
        items = [
            wf
            for wf in self.workflows.values()
            if wf.scope.key == scope_key and (include_finished or wf.active)
        ]
        items.sort(key=lambda wf: (not wf.active, -wf.updated_at))
        return [wf.summary(self.records, now) for wf in items]

    def blackboard_for_scope(self, scope_key: str) -> JsonObject | None:
        board = self.scope_blackboards.get(scope_key)
        if board is None or (not board.entries and not board.artifacts):
            return None
        return board.snapshot(include_values=False)

    def snapshot(self) -> list[JsonValue]:
        now = time.time()
        items = sorted(self.records.values(), key=lambda rec: (not rec.active, -rec.updated_at))
        return [rec.summary(now, live_execution=self._live_execution_for(rec)) for rec in items]

    def workflow_snapshot(self) -> list[JsonValue]:
        now = time.time()
        items = sorted(self.workflows.values(), key=lambda wf: (not wf.active, -wf.updated_at))
        return [wf.summary(self.records, now) for wf in items]

    async def _trim(self) -> None:
        protected_ids: set[str] = {
            sid
            for wf in self.workflows.values()
            if wf.active
            for sid in wf.key_to_id.values()
        }
        for rec in self.records.values():
            if rec.active:
                protected_ids.update(rec.depends_on_ids)
        while len(self.workflows) > self.max_retained_workflows:
            victim_wf_id = next((k for k, wf in self.workflows.items() if not wf.active), None)
            if victim_wf_id is None:
                break
            self.workflows.pop(victim_wf_id, None)

        while (
            len(self.records) > self.max_retained
            or sum(rec.retained_bytes for rec in self.records.values()) > self.max_retained_bytes
        ):
            victim_id = next(
                (
                    k
                    for k, rec in self.records.items()
                    if not rec.active and k not in protected_ids
                ),
                None,
            )
            if victim_id is None:
                return
            victim = self.records.pop(victim_id)
            if victim.model is not None:
                await victim.model.close()
                victim.model = None

    async def clear_scope(self, scope_key: str) -> None:
        scope_wfs = [wf for wf in self.workflows.values() if wf.scope.key == scope_key]
        for wf in scope_wfs:
            wf.cancel_requested = True
            wf.state = "cancelled"
        targets = [rec for rec in self.records.values() if rec.scope.key == scope_key]
        await asyncio.gather(
            *(
                self.cancel(
                    rec.id, source="system", suppress_wake=True, trigger_progression=False
                )
                for rec in targets
                if rec.active
            )
        )
        for rec in targets:
            self.records.pop(rec.id, None)
            if rec.model is not None:
                await rec.model.close()
                rec.model = None
        for wf in scope_wfs:
            self.workflows.pop(wf.id, None)
        self.scope_blackboards.pop(scope_key, None)
        self._schedule()

    async def close(self) -> None:
        self.closed = True
        for wf in self.workflows.values():
            wf.cancel_requested = True
        active_ids = [rec.id for rec in self.records.values() if rec.active]
        await asyncio.gather(
            *(
                self.cancel(
                    sub_id, source="system", suppress_wake=True, trigger_progression=False
                )
                for sub_id in active_ids
            )
        )
        if self._bg_tasks:
            pending_bg = list(self._bg_tasks)
            for bg in pending_bg:
                bg.cancel()
            await asyncio.gather(*pending_bg, return_exceptions=True)
            self._bg_tasks.clear()
        records, self.records = list(self.records.values()), OrderedDict()
        self.workflows.clear()
        self.scope_blackboards.clear()
        await asyncio.gather(*(rec.model.close() for rec in records if rec.model is not None))
