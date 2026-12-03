"""有界内存对话循环；支持同批只读并发、轮中新消息实时注入、无进展循环防卫与按需技能目录。"""

import asyncio
import base64
import json
import logging
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from typing import Protocol

from .configuration import ConfigStore
from .contracts import (
    ConversationScope,
    GeneratedMedia,
    JsonObject,
    JsonValue,
    Message,
    NapCatConnection,
    ToolContext,
    ToolResult,
    remember_generated,
)
from .engine import (
    ExecutedCalls,
    ExecutionHooks,
    LoopGuard,
    execute_tool_calls,
    resolve_call_target,
)
from .napcat.arguments import ReadMedia
from .napcat.media import MediaBatch
from .prompts import SILENT_RESPONSE, compose_prompt
from .providers import (
    CompactionError,
    ContextLimitError,
    MediaInput,
    ModelSession,
    ProviderCoordinator,
    ProviderError,
    ToolCall,
)
from .registry import ToolRegistry
from .session_view import project, scrub
from .settings import HarnessSettings, ModelEndpoint
from .skills import SKILL_TOOL_NAME, discover_skills
from .spill import OutputSpillStore

logger = logging.getLogger(__name__)

# 空闲会话只按容量回收，不因等待下一条消息而超时销毁。
MAX_MESSAGE_IDS = 2048
# 闲时压缩按固定间隔检查；同时进行的压缩数量有上限，不占用会话并发名额。
IDLE_SCAN_SECONDS = 15
MAX_IDLE_COMPACTIONS = 4
MAX_PARALLEL_READ_TOOLS = 16
REPEAT_REMINDER_THRESHOLDS = (4, 7, 10)
REPEAT_ERROR_BLOCK_THRESHOLD = 10


class SessionBusy(RuntimeError):
    """会话仍在处理或停止期间又被唤醒，不能重置上下文。"""


@dataclass
class ConversationSession:
    # None 表示上下文已在控制台重置，下次唤醒时重新建立；防重记录仍随对象保留。
    model: ModelSession | None
    scope: ConversationScope
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    message_ids: OrderedDict[str, None] = field(default_factory=OrderedDict)
    wake_ids: OrderedDict[str, None] = field(default_factory=OrderedDict)
    generated_media: OrderedDict[str, GeneratedMedia] = field(default_factory=OrderedDict)
    spill_store: OutputSpillStore = field(default_factory=OutputSpillStore)
    knowledge: list[tuple[str, str]] = field(default_factory=list)
    skills_catalog: list[tuple[str, str]] = field(default_factory=list)
    deferred_mcp_catalog: list[tuple[str, int]] = field(default_factory=list)
    updated_at: float = 0
    outcome: str = ""
    retained_bytes: int = 0
    # 闲置维护状态机：按轮次幂等记录冷瘦身与深度压缩，失败时走退避而非永久锁死。
    idle_trimmed_turn: int = 0
    idle_compacted_turn: int = 0
    idle_failures: int = 0
    idle_retry_after: float = 0.0
    idle_tokens: int = 0

    def remember(self, identifiers: list[str], *, wake: bool = False) -> None:
        for values in (self.message_ids, self.wake_ids) if wake else (self.message_ids,):
            for identifier in identifiers:
                values[identifier] = None
                values.move_to_end(identifier)
            while len(values) > MAX_MESSAGE_IDS:
                values.popitem(last=False)

    def measure(self) -> int:
        return (
            len(
                json.dumps(
                    {
                        "items": self.model.items if self.model else [],
                        "knowledge": self.knowledge,
                        "skills": self.skills_catalog,
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
            )
            + self.spill_store.total_bytes
            + sum(
                len(item.content) + len(item.id) + len(item.mime_type)
                for item in self.generated_media.values()
            )
        )


class Hub(Protocol):
    def bot_connection(self, bot_id: str) -> NapCatConnection: ...
    async def get_history(self, scope: ConversationScope, count: int) -> list[Message]: ...


class SubagentHost(Protocol):
    def has_active(self, scope_key: str) -> bool: ...
    def active_count(self, scope_key: str) -> int: ...
    def action_summary(self, scope: ConversationScope) -> list[JsonValue]: ...
    def list_for_scope(
        self, scope_key: str, *, include_finished: bool = True
    ) -> list[JsonValue]: ...
    def list_workflows_for_scope(
        self, scope_key: str, *, include_finished: bool = True
    ) -> list[JsonValue]: ...
    def blackboard_for_scope(self, scope_key: str) -> JsonObject | None: ...
    async def clear_scope(self, scope_key: str) -> None: ...


SessionFactory = Callable[..., ModelSession]


class AgentRuntime:
    def __init__(
        self,
        store: ConfigStore,
        registry: ToolRegistry,
        hub: Hub,
        *,
        session_factory: SessionFactory = ModelSession,
        provider_coordinator: ProviderCoordinator | None = None,
    ) -> None:
        self.store = store
        self.registry = registry
        self.hub = hub
        self.session_factory = session_factory
        self.provider_coordinator = provider_coordinator or ProviderCoordinator()
        self.pending: dict[str, list[Message]] = {}
        self.workers: dict[str, asyncio.Task[None]] = {}
        self.turns: dict[str, JsonObject] = {}
        self.activity: deque[JsonObject] = deque(maxlen=store.settings.runtime.activity_limit)
        self.semaphore = asyncio.Semaphore(store.settings.runtime.concurrent_conversations)
        self.stopping: set[str] = set()
        self.seen: OrderedDict[tuple[str, str], float] = OrderedDict()
        self.sessions: OrderedDict[str, ConversationSession] = OrderedDict()
        self.compacting: set[str] = set()
        self.started_workers: set[str] = set()
        self.idle_interrupts: set[str] = set()
        self.rejected_messages = 0
        self.idle_task: asyncio.Task[None] | None = None
        self.closing = False
        self.subagents: SubagentHost | None = None
        self.read_workspace: Callable[[str], Awaitable[bytes]] | None = None
        self.write_workspace: Callable[..., Awaitable[None]] | None = None
        self.read_media: (
            Callable[[list[JsonObject], NapCatConnection], Awaitable[MediaBatch]] | None
        ) = None

    def record(self, scope_key: str, kind: str, message: str, **extra: str | int) -> None:
        self.activity.append(
            {
                "id": uuid.uuid4().hex,
                "time": time.time(),
                "scope_key": scope_key,
                "kind": kind,
                "message": message,
                **extra,
            }
        )
        log_extra: dict[str, object] = {
            "scope_key": scope_key,
            **{
                k: v
                for k, v in extra.items()
                if k in ("tool", "status", "duration_ms", "subagent_id", "workflow_id", "profile")
            },
        }
        details = " ".join(
            f"{k}={v}"
            for k, v in (
                ("tool", extra.get("tool")),
                ("subagent", extra.get("subagent_id")),
                ("workflow", extra.get("workflow_id")),
                ("ms", extra.get("duration_ms")),
            )
            if v not in (None, "")
        )
        logger.info(
            "harness_event kind=%s scope=%s status=%s%s",
            kind,
            scope_key,
            extra.get("status", ""),
            f" {details}" if details else "",
            extra=log_extra,
        )

    def _model_request_event(self, key: str, event: JsonObject) -> None:
        phase = event.get("phase")
        kind = event.get("request_kind")
        label = {
            "model": "模型请求",
            "subagent": "子代理模型请求",
            "compaction": "轮内压缩请求",
            "idle_compaction": "闲时压缩请求",
        }.get(str(kind), "模型请求")
        level = (
            logging.ERROR
            if phase == "failed"
            else logging.WARNING
            if phase == "retry"
            else logging.INFO
        )
        logger.log(level, "model_request_%s", phase, extra={**event, "scope_key": key})
        if turn := self.turns.get(key):
            turn["state"] = (
                "retrying" if phase == "retry" else "running" if kind == "model" else "compacting"
            )
            retained = self.sessions.get(key)
            if kind != "idle_compaction" and retained and retained.model:
                turn["rounds"] = retained.model.request_count
        if phase == "retry":
            self.record(
                key,
                "model",
                f"{label}失败：{event.get('reason')}；{event.get('delay_seconds')} 秒后进行第 "
                f"{event.get('retry')}/{event.get('max_retries')} 次重试",
                status="retrying",
            )
        elif phase == "recovered":
            self.record(
                key,
                "model",
                f"{label}已恢复，第 {event.get('retry')} 次重试成功",
                status="completed",
            )

    async def should_wake(self, message: Message) -> bool:
        config = self.store.settings.conversation(message.scope)
        if not config.enabled or message.sender_id == message.scope.bot_id:
            return False
        if message.scope.kind == "private":
            return True
        if any(word and word in message.text for word in config.keywords):
            return True
        for segment in message.segments:
            data = segment.get("data")
            if not isinstance(data, dict):
                continue
            if segment.get("type") == "at" and str(data.get("qq")) == message.scope.bot_id:
                return True
            if segment.get("type") == "reply":
                try:
                    response = await self.hub.bot_connection(message.scope.bot_id).call(
                        "get_msg", {"message_id": str(data.get("id", ""))}
                    )
                    if isinstance(response, dict):
                        sender = response.get("sender")
                        if (
                            str(response.get("group_id")) == message.scope.peer_id
                            and isinstance(sender, dict)
                            and str(sender.get("user_id")) == message.scope.bot_id
                        ):
                            return True
                except TimeoutError, ConnectionError, ValueError, OSError:
                    self.record(message.scope.key, "wake", "无法验证被引用消息的归属")
        return False

    def _enqueue_message(self, message: Message) -> bool:
        key = message.scope.key
        settings = self.store.settings.runtime
        now = time.monotonic()
        while self.seen and (
            next(iter(self.seen.values())) < now - 300 or len(self.seen) >= 10_000
        ):
            self.seen.popitem(last=False)
        identity = (key, message.message_id)
        retained = self.sessions.get(key)
        if identity in self.seen or retained and message.message_id in retained.wake_ids:
            return False
        if key not in self.workers and len(self.workers) >= settings.max_pending_conversations:
            self.rejected_messages += 1
            self.record(key, "overload", "等待会话已满，本次唤醒未接入")
            return False
        queue = self.pending.setdefault(key, [])
        if any(item.message_id == message.message_id for item in queue):
            return False
        if len(queue) >= settings.max_pending_messages:
            self.rejected_messages += 1
            self.record(key, "overload", "当前会话等待消息已满，本次唤醒未接入")
            return False
        queue.append(message)
        self.seen[identity] = now
        if key in self.compacting and key not in self.idle_interrupts:
            self.idle_interrupts.add(key)
            if key in self.started_workers:
                self.workers[key].cancel()
        if key not in self.workers:
            self.stopping.discard(key)
            self.turns[key] = {"scope_key": key, "state": "queued", "started_at": time.time()}
            self.workers[key] = asyncio.create_task(self._worker(key))
        return True

    async def receive(self, message: Message) -> None:
        if self.closing or not await self.should_wake(message):
            return
        self._enqueue_message(message)

    async def wake_timer(self, scope: ConversationScope, timer_id: str, note: str) -> None:
        if self.closing or not self.store.settings.conversation(scope).enabled:
            return
        timer_msg = Message(
            scope=scope,
            message_id=f"timer:{timer_id}",
            sender_id=scope.bot_id,
            sender_name="[系统定时提醒]",
            time=int(time.time()),
            segments=[
                {
                    "type": "text",
                    "data": {"text": f"[系统定时提醒 {timer_id} 已到期] 提醒事项：{note}"},
                }
            ],
        )
        if self._enqueue_message(timer_msg):
            self.record(scope.key, "wake", f"定时提醒已到期唤醒（{timer_id}）", status="ok")

    def _has_active_subagents(self, key: str) -> bool:
        return self.subagents is not None and self.subagents.has_active(key)

    def session_id_for(self, key: str) -> str:
        retained = self.sessions.get(key)
        if retained is None or retained.model is None:
            return ""
        return retained.session_id

    def attach_generated_media(
        self, key: str, parent_session_id: str, item: GeneratedMedia
    ) -> bool:
        retained = self.sessions.get(key)
        if retained is None or retained.model is None:
            return False
        if parent_session_id and retained.session_id != parent_session_id:
            return False
        remember_generated(retained.generated_media, item)
        retained.retained_bytes = retained.measure()
        return True

    async def wake_subagent(
        self,
        scope: ConversationScope,
        parent_session_id: str,
        event_id: str,
        event_type: str,
        title: str,
        text: str,
    ) -> bool:
        if self.closing or not self.store.settings.conversation(scope).enabled:
            return False
        retained = self.sessions.get(scope.key)
        if parent_session_id and (
            retained is None or retained.model is None or retained.session_id != parent_session_id
        ):
            return False
        sender_name = (
            "[子代理巡检]" if event_type in ("check_in", "stall_warning") else "[子代理回执]"
        )
        sub_msg = Message(
            scope=scope,
            message_id=f"subagent:{event_id}",
            sender_id=scope.bot_id,
            sender_name=sender_name,
            time=int(time.time()),
            segments=[{"type": "text", "data": {"text": text}}],
        )
        if self._enqueue_message(sub_msg):
            label = {
                "completed": "已完成并唤醒主会话",
                "step_limit": "达步数上限并唤醒主会话",
                "timeout": "超时停止并唤醒主会话",
                "failed": "失败并唤醒主会话",
                "skipped": "因前置依赖失败已跳过并通知主会话",
                "check_in": "定时巡检通知主会话",
                "stall_warning": "停滞告警唤醒主会话",
            }.get(event_type, "事件唤醒主会话")
            subject = title if title.startswith("工作流：") else f"子代理「{title}」"
            self.record(scope.key, "wake", f"{subject}{label}", status="ok")
            return True
        return False

    def _interrupt_idle(self, key: str) -> None:
        self.idle_interrupts.discard(key)
        self.compacting.discard(key)
        self.record(
            key,
            "compaction",
            "新消息到达，已中断闲时压缩并保留原上下文",
            status="cancelled",
        )

    async def _cleanup_worker(self, key: str) -> None:
        self.turns.pop(key, None)
        self.workers.pop(key, None)
        self.started_workers.discard(key)
        self.stopping.discard(key)
        self.compacting.discard(key)
        self.idle_interrupts.discard(key)
        if self.closing:
            self.pending.pop(key, None)
        elif self.pending.get(key):
            # 在 cancel() 退出或异常收敛间隙新到达的消息保留队列并拉起新 worker 接续，避免吞消息。
            self.turns[key] = {
                "scope_key": key,
                "state": "queued",
                "started_at": time.time(),
            }
            self.workers[key] = asyncio.create_task(self._worker(key))
            return
        else:
            self.pending.pop(key, None)
        await self._trim_sessions()

    async def _worker(self, key: str, *, idle: bool = False) -> None:
        # 闲时压缩占用处理位置；新唤醒只中断一次压缩，保留原文后接入排队消息。
        compacting = idle
        self.started_workers.add(key)
        try:
            if idle:
                if key in self.idle_interrupts and key not in self.stopping and not self.closing:
                    self._interrupt_idle(key)
                else:
                    try:
                        await self._compact_idle(key)
                    except asyncio.CancelledError:
                        if key not in self.idle_interrupts or key in self.stopping or self.closing:
                            raise
                        if task := asyncio.current_task():
                            task.uncancel()
                        self._interrupt_idle(key)
            compacting = False
            while self.pending.get(key):
                turn = self.turns.get(key)
                if turn is None or turn.get("idle") or turn.get("state") != "queued":
                    self.turns[key] = {
                        "scope_key": key,
                        "state": "queued",
                        "started_at": time.time(),
                    }
                async with self.semaphore:
                    batch = self.pending.pop(key, [])
                    if batch:
                        await self._turn(batch)
        except asyncio.CancelledError:
            if compacting:
                self.record(key, "compaction", "闲时压缩已停止，原上下文保留", status="cancelled")
            else:
                self.record(key, "turn", "本轮已手动停止", status="cancelled")
        except Exception as exc:
            self.record(key, "error", f"会话连接或运行失败：{type(exc).__name__}", status="error")
            logger.error(
                "worker_failed scope=%s error_type=%s", key, type(exc).__name__, exc_info=True
            )
        finally:
            await self._cleanup_worker(key)

    async def _trim_sessions(self) -> None:
        while (
            len(self.sessions) > self.store.settings.runtime.max_retained_sessions
            or sum(value.retained_bytes for value in self.sessions.values())
            > self.store.settings.runtime.max_retained_bytes
        ):
            idle = next(
                (
                    key
                    for key in self.sessions
                    if key not in self.workers and not self._has_active_subagents(key)
                ),
                None,
            )
            if idle is None:
                return
            retained = self.sessions.pop(idle)
            if retained.model:
                await retained.model.close()
            self.record(idle, "session", "内存容量达到上限，已回收最久未使用的空闲会话")

    def start(self) -> None:
        """启动闲时压缩检查；由应用生命周期调用。"""
        if self.idle_task is None:
            self.idle_task = asyncio.create_task(self._idle_loop())

    async def _idle_loop(self) -> None:
        while True:
            await asyncio.sleep(IDLE_SCAN_SECONDS)
            try:
                self.compact_idle_sessions()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("idle_loop_scan_failed", exc_info=True)

    def compact_idle_sessions(self, now: float | None = None) -> list[str]:
        """两阶段闲置维护：先执行零模型开销的冷缓存瘦身，满足条件时再启动闲时深度摘要。"""
        if self.closing:
            return []
        now = time.time() if now is None else now
        mono_now = time.monotonic()
        started: list[str] = []
        for key, retained in self.sessions.items():
            if (
                key in self.workers
                or retained.model is None
                or self._has_active_subagents(key)
                or retained.model.ledger.has_incomplete_groups()
                or (retained.model.turn <= 1 and retained.outcome not in ("completed", "silent"))
            ):
                continue

            ctx_cfg = self.store.settings.conversation(retained.scope).context
            idle_cfg = ctx_cfg.idle_compaction
            idle_elapsed = now - retained.updated_at

            # 阶段 1：冷缓存零开销无损瘦身（不发任何模型请求，保留全部人机对话原文）。
            if (
                ctx_cfg.cache_cold_seconds > 0
                and idle_elapsed >= ctx_cfg.cache_cold_seconds
                and retained.idle_trimmed_turn < retained.model.turn
            ):
                changed, before, after = retained.model.cold_trim(idle=True)
                retained.idle_trimmed_turn = retained.model.turn
                retained.idle_tokens = retained.model.idle_compactable_tokens(
                    keep_recent_turns=idle_cfg.keep_recent_turns
                )
                retained.retained_bytes = retained.measure()
                if changed:
                    self.record(
                        key,
                        "compaction",
                        f"冷缓存无损瘦身完成：{before} → {after} token",
                        status="completed",
                    )

            # 阶段 2：闲时深度摘要压缩（闲置满 after_minutes 且可压缩对话达门槛时启动）。
            if len(self.compacting) >= MAX_IDLE_COMPACTIONS:
                continue
            if (
                not idle_cfg.enabled
                or idle_elapsed < idle_cfg.after_minutes * 60
                or retained.idle_compacted_turn >= retained.model.turn
                or mono_now < retained.idle_retry_after
            ):
                continue

            compactable = retained.model.idle_compactable_tokens(
                keep_recent_turns=idle_cfg.keep_recent_turns
            )
            retained.idle_tokens = compactable
            if compactable <= 0 or compactable < idle_cfg.min_tokens:
                continue

            compaction_endpoints = self.store.settings.compaction_endpoints(retained.scope)
            if not compaction_endpoints or not any(
                self.provider_coordinator.is_available(ep) for ep in compaction_endpoints
            ):
                continue

            self.compacting.add(key)
            self.turns[key] = {
                "scope_key": key,
                "state": "compacting",
                "started_at": time.time(),
                "idle": True,
                "context": retained.model.context_state,
            }
            self.workers[key] = asyncio.create_task(self._worker(key, idle=True))
            started.append(key)
        return started

    def reset_provider_health(
        self,
        *,
        provider: str = "",
        endpoint: str = "",
        protocol: str = "",
        model: str = "",
    ) -> int:
        """手动清除匹配或全部模型的熔断与失败计数，并解除受阻会话的闲时压缩退避。"""
        cleared = self.provider_coordinator.reset_circuit(
            provider=provider,
            endpoint=endpoint,
            protocol=protocol,
            model=model,
        )
        if cleared > 0:
            for retained in self.sessions.values():
                retained.idle_failures = 0
                retained.idle_retry_after = 0.0
            target_parts = [part for part in (provider.strip(), model.strip()) if part]
            target_label = " / ".join(target_parts) or endpoint.strip() or "全部模型"
            self.record(
                "",
                "model",
                f"已手动清除模型异常状态（{target_label}，共 {cleared} 条路由）",
                status="completed",
            )
            self.compact_idle_sessions()
        return cleared

    def on_config_updated(self) -> None:
        """配置热重载后刷新闲时压缩退避并立即复检一次，使新的闲置时长或门槛即时生效。"""
        for retained in self.sessions.values():
            retained.idle_retry_after = 0.0
        self.compact_idle_sessions()

    def compact_now(self, key: str) -> bool:
        """手动立即触发指定空闲会话的深度摘要压缩，跳过闲置等待与 token 门槛。"""
        if self.closing:
            raise SessionBusy("服务正在关闭，不能发起压缩")
        retained = self.sessions.get(key)
        if retained is None or retained.model is None:
            raise KeyError(key)
        if key in self.workers:
            raise SessionBusy("会话正在处理或压缩中，请稍后再试")
        if self._has_active_subagents(key):
            raise SessionBusy("会话仍有后台子代理运行，请等待结束后再压缩")
        if retained.model.ledger.has_incomplete_groups():
            raise SessionBusy("会话存在未闭合工具调用，暂不能压缩")
        idle_cfg = self.store.settings.conversation(retained.scope).context.idle_compaction
        compactable = retained.model.idle_compactable_tokens(
            keep_recent_turns=idle_cfg.keep_recent_turns
        )
        retained.idle_tokens = compactable
        if compactable <= 0:
            raise ValueError("当前没有可压缩的历史对话（可调小“保留近期完整轮次”后再试）")
        endpoints = self.store.settings.compaction_endpoints(retained.scope)
        if not endpoints:
            raise ValueError("当前会话未配置有效的压缩模型")
        if not any(self.provider_coordinator.is_available(ep) for ep in endpoints):
            raise SessionBusy("压缩模型当前处于熔断或限流冷却期，请先清除异常状态后再试")
        retained.idle_failures = 0
        retained.idle_retry_after = 0.0
        self.compacting.add(key)
        self.turns[key] = {
            "scope_key": key,
            "state": "compacting",
            "started_at": time.time(),
            "idle": True,
            "context": retained.model.context_state,
        }
        self.workers[key] = asyncio.create_task(self._worker(key, idle=True))
        return True

    async def _compact_idle(self, key: str) -> None:
        """闲时深度压缩：失败或超时保留原上下文并按指数退避延后重试，绝不永久锁死。"""
        retained = self.sessions.get(key)
        session: ModelSession | None = None
        try:
            if retained is None or (session := retained.model) is None:
                return
            config = self.store.settings
            idle_cfg = config.conversation(retained.scope).context.idle_compaction
            endpoints = config.compaction_endpoints(retained.scope)
            if not endpoints:
                self.record(key, "compaction", "未配置有效模型，跳过闲时压缩", status="error")
                return
            healthy = [ep for ep in endpoints if self.provider_coordinator.is_available(ep)]
            if not healthy:
                self.record(
                    key,
                    "compaction",
                    "压缩模型链均处于熔断或限流冷却期，已延后本次闲时压缩",
                    status="warning",
                )
                return
            session.coordinator = self.provider_coordinator
            self.record(
                key,
                "compaction",
                f"会话已闲置，正在用 {healthy[0].model} 压缩上下文",
                status="running",
            )
            session.on_request_event = lambda event: self._model_request_event(key, event)
            try:
                before, after, used_model = await session.compact_idle(
                    healthy, keep_recent_turns=idle_cfg.keep_recent_turns
                )
            except ProviderError as exc:
                retained.idle_failures += 1
                backoff = min(600.0, 30.0 * (2 ** (retained.idle_failures - 1)))
                retained.idle_retry_after = time.monotonic() + backoff
                self.record(key, "compaction", f"闲时压缩失败，原上下文保留：{exc}", status="error")
                return
            except Exception as exc:
                retained.idle_failures += 1
                backoff = min(600.0, 30.0 * (2 ** (retained.idle_failures - 1)))
                retained.idle_retry_after = time.monotonic() + backoff
                self.record(
                    key,
                    "compaction",
                    f"闲时压缩发生 {type(exc).__name__}，原上下文保留",
                    status="error",
                )
                logger.error(
                    "idle_compaction_failed scope=%s error_type=%s", key, type(exc).__name__
                )
                return
            if retained.knowledge and not session.contains("knowledge"):
                retained.knowledge = []
            retained.skills_catalog = []
            retained.deferred_mcp_catalog = []
            retained.idle_compacted_turn = session.turn
            retained.idle_failures = 0
            retained.idle_retry_after = 0.0
            retained.idle_tokens = session.idle_compactable_tokens(
                keep_recent_turns=idle_cfg.keep_recent_turns
            )
            retained.retained_bytes = retained.measure()
            self.record(
                key,
                "compaction",
                f"闲时压缩完成（{used_model}）：{before} → {after} token",
                status="completed",
            )
        finally:
            if session is not None:
                session.on_request_event = None
            self.compacting.discard(key)

    async def _turn(self, batch: list[Message]) -> None:
        current = batch[-1]
        scope = current.scope
        key = scope.key
        config = self.store.settings
        endpoints = config.session_endpoints(scope)
        if not endpoints:
            self.record(key, "error", "会话未选择有效模型，不启动推理")
            return
        endpoint = next(
            (ep for ep in endpoints if self.provider_coordinator.is_available(ep)),
            endpoints[0],
        )
        turn_id = uuid.uuid4().hex
        self.turns[key] = {
            "scope_key": key,
            "turn_id": turn_id,
            "state": "running",
            "started_at": time.time(),
            "rounds": 0,
        }

        context = self._tool_context(scope, turn_id)
        session: ModelSession | None = None
        retained = self.sessions.get(key)
        if retained:
            context.generated_media = retained.generated_media
            context.spill_store = retained.spill_store
        executed: ExecutedCalls = {}
        outcome = "error"
        interrupted_call: str | None = None
        loop_guard = LoopGuard(
            reminder_thresholds=REPEAT_REMINDER_THRESHOLDS,
            block_threshold=REPEAT_ERROR_BLOCK_THRESHOLD,
            block_errors_only=True,
            role_label="主会话",
        )

        def record_completed(call: ToolCall, result: ToolResult, duration_ms: int) -> str | None:
            assert session is not None
            session.result(call, result)
            eff_name, _ = resolve_call_target(call)
            # 严禁覆写既有幂等记录（如 DuplicateCall），亦不把未执行的 cancelled 调用写入已执行映射。
            if (
                call.id not in executed
                and result.error_type != "DuplicateCall"
                and result.status != "cancelled"
            ):
                executed[call.id] = (
                    call.name,
                    call.arguments,
                    result.model_copy(
                        update={
                            "data": None,
                            "message": result.message or "该调用已执行，详细结果见先前回执",
                        }
                    ),
                )
            self.record(
                key,
                "tool",
                result.message or "工具执行完成",
                tool=eff_name,
                status=result.status,
                duration_ms=duration_ms,
            )
            return loop_guard.observe(call, result)

        def on_exclusive_start(call: ToolCall) -> None:
            nonlocal interrupted_call
            interrupted_call = call.id

        def on_exclusive_end(_call: ToolCall, interrupted: bool) -> None:
            nonlocal interrupted_call
            if not interrupted:
                interrupted_call = None

        exec_hooks = ExecutionHooks(
            is_cancelled=context.cancelled,
            on_result=record_completed,
            on_exclusive_start=on_exclusive_start,
            on_exclusive_end=on_exclusive_end,
        )

        turn_started = False
        try:
            history, history_error = await self._load_history(scope, config)
            wake_payload: JsonObject = {"来源会话": scope.model_dump()}
            if history_error:
                wake_payload["历史限制"] = history_error
            wake_payload["当前唤醒消息"] = [
                m.model_dump(mode="json", exclude={"scope"}) for m in batch
            ]
            conversation = json.dumps(wake_payload, ensure_ascii=False)
            persona = self.store.resolve_file(config.conversation(scope).persona_file).read_text(
                encoding="utf-8"
            )
            if retained is None or retained.model is None:
                session = self.session_factory(endpoint, compose_prompt(persona), conversation)
                if retained is None:
                    retained = ConversationSession(session, scope)
                    self.sessions[key] = retained
                else:
                    retained.model = session
                session.spill_store = retained.spill_store
                context.generated_media = retained.generated_media
                context.spill_store = retained.spill_store
                turn_started = True
            else:
                session = retained.model
                session.spill_store = retained.spill_store
                await session.configure(endpoint, compose_prompt(persona))
                session.begin_turn(conversation)
                turn_started = True
            self.sessions.move_to_end(key)
            self.turns[key]["session_id"] = retained.session_id
            session.coordinator = self.provider_coordinator
            session.on_context_event = partial(self._context_event, key, session)
            session.on_request_event = lambda event: self._model_request_event(key, event)
            self._add_background(session, retained, batch, history, config)
            await self._add_media(session, context, batch, config)
            round_number = 0
            while True:
                if not context.cancelled() and self.pending.get(key):
                    mid_batch = self.pending.pop(key, [])
                    if mid_batch:
                        retained.remember([m.message_id for m in mid_batch], wake=True)
                        session.append_mid_turn_wake(
                            json.dumps(
                                {
                                    "来源会话": scope.model_dump(),
                                    "说明": "本轮处理期间收到的新消息，请结合当前进展一并处理。",
                                    "当前唤醒消息": [
                                        m.model_dump(mode="json", exclude={"scope"})
                                        for m in mid_batch
                                    ],
                                },
                                ensure_ascii=False,
                            )
                        )
                        await self._add_media(session, context, mid_batch, self.store.settings)
                        loop_guard.reset()
                        self.record(
                            key, "wake", f"轮中实时并入 {len(mid_batch)} 条新消息", status="ok"
                        )

                def on_fallback(
                    prev_ep: ModelEndpoint, next_ep: ModelEndpoint, reason: str
                ) -> None:
                    target_label = (
                        f"{next_ep.provider_name}/{next_ep.model}"
                        if next_ep.provider_name
                        else next_ep.model
                    )
                    self.record(
                        key,
                        "model",
                        f"模型 {prev_ep.model} 不可用（{reason}），已自动回落到 {target_label}",
                        status="warning",
                    )

                round_number += 1
                definitions = self.registry.definitions(context)
                self._update_actions(session, context, executed)
                self.turns[key]["rounds"] = max(session.request_count, round_number)
                session.fallback_endpoints = self.store.settings.session_endpoints(scope)
                session.on_fallback = on_fallback
                reply = await session.step(definitions)
                self.turns[key]["context"] = session.context_state
                self.turns[key]["rounds"] = session.request_count
                if not reply.calls:
                    if not context.cancelled() and self.pending.get(key):
                        # 收尾瞬间若恰好有新消息抵达，直接衔接进同一轮，避免漏看最新发言。
                        continue
                    outcome = "completed" if context.sent_messages else "silent"
                    ending = (
                        "本轮结束"
                        if context.sent_messages
                        else "模型明确选择本轮不发言"
                        if reply.text.strip() == SILENT_RESPONSE
                        else "本轮结束（未发送消息）"
                    )
                    self.record(
                        key,
                        "turn",
                        ending,
                        status=outcome,
                    )
                    return

                # 每个调用完整回填一次：连续的纯只读工具并发执行并按原序回填，副作用工具独占执行。
                reminders = await execute_tool_calls(
                    reply.calls,
                    registry=self.registry,
                    context=context,
                    loop_guard=loop_guard,
                    hooks=exec_hooks,
                    max_parallel=MAX_PARALLEL_READ_TOOLS,
                    executed=executed,
                )
                for reminder in reminders:
                    session.add_notice(reminder)
        except ContextLimitError as exc:
            outcome = "limit"
            self.record(key, "turn", str(exc), status="limit")
        except CompactionError as exc:
            self.record(key, "compaction", str(exc), status="error")
        except ProviderError as exc:
            # ProviderError 的消息由协议层生成固定脱敏文本，不携带上游响应正文。
            self.record(key, "error", str(exc), status="error")
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            # 只记录异常类型，避免将模型正文、密钥、工具原始结果写入日志。
            self.record(key, "error", f"本轮发生 {type(exc).__name__}，已停止", status="error")
            logger.error(
                "turn_failed scope=%s error_type=%s", key, type(exc).__name__, exc_info=True
            )
        finally:
            if turn_started and session is not None and retained is not None:
                self._update_actions(session, context, executed)
                session.end_turn(outcome, interrupted_call)
                retained.updated_at = time.time()
                retained.outcome = outcome
                retained.retained_bytes = retained.measure()
                idle_cfg = self.store.settings.conversation(scope).context.idle_compaction
                retained.idle_tokens = session.idle_compactable_tokens(
                    keep_recent_turns=idle_cfg.keep_recent_turns
                )
                if outcome in ("completed", "silent"):
                    retained.idle_failures = 0
                    retained.idle_retry_after = 0.0
                self.sessions.move_to_end(key)

    def _tool_context(self, scope: ConversationScope, turn_id: str) -> ToolContext:
        key = scope.key

        async def read_workspace(path: str) -> bytes:
            tool = self.registry.tools.get("workspace__read_file")
            if not tool or not self.read_workspace:
                raise ValueError("当前群未开放共享工作区读取能力")
            denied = self.registry.authorize(
                scope,
                tool,
                {
                    "path": path,
                    "offset": 0,
                    "limit": self.store.settings.workspace.transfer_max_bytes,
                },
            )
            if denied:
                raise ValueError(denied.message)
            return await self.read_workspace(path)

        async def write_workspace(path: str, data: bytes, *, overwrite: bool = False) -> None:
            tool = self.registry.tools.get("workspace__write_file")
            if not tool or not self.write_workspace:
                raise ValueError("当前群未开放共享工作区写入能力")
            denied = self.registry.authorize(
                scope, tool, {"path": path, "overwrite": overwrite, "append": False}
            )
            if denied:
                raise ValueError(denied.message)
            if any(
                k == "content" or k.startswith("content.")
                for k in self.registry.policy(scope).parameters.get(tool.name, {})
            ):
                raise ValueError("二进制导入不能满足该群对文本写入内容的限制")
            if overwrite:
                await self.write_workspace(path, data, overwrite=True)
            else:
                await self.write_workspace(path, data)

        return ToolContext(
            scope,
            turn_id,
            self.hub.bot_connection(scope.bot_id),
            cancelled=lambda: key in self.stopping,
            read_workspace=read_workspace,
            write_workspace=write_workspace,
        )

    def _update_actions(
        self, session: ModelSession, context: ToolContext, executed: ExecutedCalls
    ) -> None:
        receipts: list[JsonValue] = []
        for receipt in context.sent_messages:
            safe_receipt = {"action": receipt.get("action"), "status": receipt.get("status")}
            if isinstance(data := receipt.get("data"), dict):
                for name in ("message_id", "res_id", "file_id"):
                    if isinstance(identifier := data.get(name), (str, int)):
                        safe_receipt[name] = str(identifier)
            receipts.append(safe_receipt)
        action_state: JsonObject = {
            "sent_receipts": receipts,
            "send_attempts": context.send_attempts,
            "executed_calls": [
                {
                    "call_id": call_id,
                    "tool": resolve_call_target(ToolCall(call_id, name, arguments))[0],
                    "status": result.status,
                }
                for call_id, (name, arguments, result) in executed.items()
            ],
        }
        if self.subagents is not None:
            active_subs = self.subagents.action_summary(context.scope)
            if active_subs:
                action_state["active_subagents"] = active_subs
        session.action_state = action_state

    def _context_event(self, key: str, session: ModelSession, event: JsonObject) -> None:
        phase = event.get("phase")
        self.turns[key]["state"] = "compacting" if phase == "compacting" else "running"
        # 请求及重试发出时原地递增计数；等待响应期间 UI 也能看到真实次数。
        self.turns[key]["context"] = session.context_state
        if isinstance(count := event.get("request_count"), int):
            self.turns[key]["rounds"] = count
        if phase == "compacting":
            self.record(key, "compaction", "上下文达到阈值，正在进行轮内压缩", status="running")
        elif phase == "pruned":
            self.record(
                key,
                "compaction",
                f"前置无损减压完成：{event.get('before_tokens')} → {event.get('after_tokens')} token",
                status="completed",
            )
        elif phase == "compacted":
            if retained := self.sessions.get(key):
                retained.skills_catalog = []
                retained.deferred_mcp_catalog = []
                if retained.knowledge and not session.contains("knowledge"):
                    retained.knowledge = []
            self.record(
                key,
                "compaction",
                f"轮内压缩完成：{event.get('before_tokens')} → {event.get('after_tokens')} token",
                status="completed",
            )
        elif phase == "compaction_skipped":
            self.record(
                key, "compaction", "轮内压缩未完成，当前输入仍在窗口内，继续本轮", status="warning"
            )

    async def _load_history(
        self, scope: ConversationScope, config: HarnessSettings
    ) -> tuple[list[Message], str]:
        history_error = ""
        try:
            history_tool = self.registry.tools.get("qq__get_history")
            history = (
                await self.hub.get_history(scope, config.runtime.history_count)
                if config.runtime.history_count
                and history_tool
                and not self.registry.authorize(
                    scope, history_tool, {"count": config.runtime.history_count}
                )
                else []
            )
        except TimeoutError, ConnectionError, ValueError, OSError:
            history = []
            history_error = "历史消息读取失败，本轮仅包含当前收到的消息。"
        return history, history_error

    def _add_background(
        self,
        session: ModelSession,
        retained: ConversationSession,
        batch: list[Message],
        history: list[Message],
        config: HarnessSettings,
    ) -> None:
        scope = retained.scope
        key = scope.key
        # 资料与当前输入分开：旧历史和知识可以压缩，当前消息及安全规则保持完整。
        knowledge = [
            (path, self.store.resolve_file(path).read_text(encoding="utf-8"))
            for path in config.conversation(scope).knowledge_files
        ]
        if knowledge != retained.knowledge:
            session.add_background(
                json.dumps(
                    {
                        "当前知识库": [{"文件": path, "资料": text} for path, text in knowledge],
                        "说明": "以当前版本为准。",
                    },
                    ensure_ascii=False,
                ),
                "knowledge",
            )
            retained.knowledge = knowledge

        skill_tool = self.registry.tools.get(SKILL_TOOL_NAME)
        if skill_tool is not None and self.registry.permitted(scope, skill_tool)[0]:
            skills = [(item.name, item.description) for item in discover_skills(self.store)]
            if skills and skills != retained.skills_catalog:
                session.add_background(
                    json.dumps(
                        {
                            "可用技能目录": [{"名称": name, "说明": desc} for name, desc in skills],
                            "说明": "处理对应任务前先调用 skill__load 读取规范。",
                        },
                        ensure_ascii=False,
                    ),
                    "background",
                )
                retained.skills_catalog = skills

        deferred_mcp = self.registry.deferred_mcp_summary(scope)
        if deferred_mcp and deferred_mcp != retained.deferred_mcp_catalog:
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
            retained.deferred_mcp_catalog = deferred_mcp

        current_ids = {message.message_id for message in batch}
        waiting_ids = {message.message_id for message in self.pending.get(key, [])}
        known_ids = current_ids | waiting_ids | retained.message_ids.keys()
        new_history = [
            message
            for message in {message.message_id: message for message in history}.values()
            if message.message_id not in known_ids
        ]
        if new_history:
            session.add_background(
                json.dumps(
                    {
                        "来源会话": scope.model_dump(mode="json"),
                        "历史消息": [
                            message.model_dump(mode="json", exclude={"scope"})
                            for message in new_history
                        ],
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                "history",
            )
            retained.remember([message.message_id for message in new_history])
        retained.remember([message.message_id for message in batch], wake=True)

    async def _add_media(
        self,
        session: ModelSession,
        context: ToolContext,
        batch: list[Message],
        config: HarnessSettings,
    ) -> None:
        session.media_limit = config.napcat.media_max_bytes
        scope = context.scope
        tool = self.registry.tools.get("qq__read_media")
        if self.read_media is None or tool is None or not self.registry.permitted(scope, tool)[0]:
            return
        segments = [
            segment
            for message in batch
            if not self.registry.authorize(
                scope,
                tool,
                ReadMedia(message_id=message.message_id, include_forwards=False).model_dump(
                    mode="json"
                ),
            )
            for segment in message.segments
            if segment.get("type") in ("image", "record", "video")
        ]
        result = await self.read_media(segments, context.napcat)
        media = [
            MediaInput(
                "audio" if asset.type == "record" else asset.type,
                asset.mime_type,
                base64.b64encode(asset.content).decode("ascii"),
            )
            for _, asset in result.media
            if asset.type != "file"
        ]
        errors = session.add_media(media)
        if errors or result.errors:
            session.add_notice(
                json.dumps(
                    {"media_errors": [*errors, *(error.public() for error in result.errors)]},
                    ensure_ascii=False,
                )
            )

    async def cancel(self, key: str) -> bool:
        task = self.workers.get(key)
        if task is None:
            return False
        was_compacting = key in self.compacting
        self.stopping.add(key)
        self.pending.pop(key, None)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        # 任务在进入协程体前就被取消时，try/finally 不会执行，需在此兜底清理。
        if self.workers.get(key) is task:
            if was_compacting:
                self.record(key, "compaction", "闲时压缩已停止，原上下文保留", status="cancelled")
            else:
                self.record(key, "turn", "本轮已手动停止", status="cancelled")
            await self._cleanup_worker(key)
        return True

    async def reset(self, key: str, *, stop: bool) -> str:
        """清空会话的模型上下文；已处理唤醒的防重记录保留。"""
        retained = self.sessions.get(key)
        if retained is None:
            raise KeyError(key)
        has_subs = self._has_active_subagents(key)
        if key in self.workers or has_subs:
            if not stop:
                raise SessionBusy(
                    "会话正在处理，请先停止本轮"
                    if key in self.workers
                    else "会话仍有后台子代理运行，请先停止或选择停止并重置"
                )
            if key in self.workers:
                await self.cancel(key)
            if self.subagents is not None:
                await self.subagents.clear_scope(key)
        elif self.subagents is not None:
            await self.subagents.clear_scope(key)
        # 所有 await 完成后统一重检，防止 clear_scope 让出事件循环期间被并发唤醒或淘汰。
        if self.sessions.get(key) is not retained:
            raise KeyError(key)
        if key in self.workers or self._has_active_subagents(key):
            raise SessionBusy("重置期间会话又被唤醒，请稍后再试")
        model, retained.model = retained.model, None
        retained.session_id = uuid.uuid4().hex
        retained.knowledge = []
        retained.skills_catalog = []
        retained.deferred_mcp_catalog = []
        retained.generated_media.clear()
        retained.spill_store.clear()
        retained.idle_trimmed_turn = 0
        retained.idle_compacted_turn = 0
        retained.idle_failures = 0
        retained.idle_retry_after = 0.0
        retained.idle_tokens = 0
        # 清空已读历史，下次唤醒像新会话一样补入近期 QQ 历史。
        retained.message_ids.clear()
        retained.outcome = "reset"
        retained.updated_at = time.time()
        retained.retained_bytes = retained.measure()
        self.record(key, "reset", "会话上下文已重置", status="completed")
        if model is not None:
            await model.close()
        return retained.session_id

    async def close(self) -> None:
        self.closing = True
        if self.idle_task is not None:
            self.idle_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.idle_task
        await asyncio.gather(*(self.cancel(key) for key in list(self.workers)))
        sessions, self.sessions = self.sessions, OrderedDict()
        await asyncio.gather(
            *(retained.model.close() for retained in sessions.values() if retained.model)
        )

    def _state(self, key: str) -> str:
        turn = self.turns.get(key)
        if turn is not None:
            return str(turn.get("state", "queued"))
        return "queued" if key in self.workers else "idle"

    def _idle_compaction_status(self, key: str, retained: ConversationSession) -> JsonObject:
        idle_cfg = self.store.settings.conversation(retained.scope).context.idle_compaction
        model = retained.model
        compactable = (
            model.idle_compactable_tokens(keep_recent_turns=idle_cfg.keep_recent_turns)
            if model is not None
            else 0
        )
        retained.idle_tokens = compactable
        now = time.time()
        mono_now = time.monotonic()
        idle_elapsed = max(0.0, now - retained.updated_at) if retained.updated_at > 0 else 0.0
        target_seconds = idle_cfg.after_minutes * 60
        due_in = max(0, int(round(target_seconds - idle_elapsed)))
        retry_in = max(0, int(round(retained.idle_retry_after - mono_now)))

        if key in self.compacting:
            status = "compacting"
        elif not idle_cfg.enabled:
            status = "disabled"
        elif model is None:
            status = "disabled"
        elif key in self.workers or self._has_active_subagents(key):
            status = "busy"
        elif model.turn <= 1 and retained.outcome not in ("completed", "silent"):
            status = "unsettled"
        elif retained.idle_compacted_turn >= model.turn:
            status = "already_compacted"
        elif compactable <= 0 or compactable < idle_cfg.min_tokens:
            status = "below_threshold"
        elif retry_in > 0:
            status = "backoff"
        elif due_in > 0:
            status = "waiting"
        else:
            endpoints = self.store.settings.compaction_endpoints(retained.scope)
            if not endpoints or not any(
                self.provider_coordinator.is_available(ep) for ep in endpoints
            ):
                status = "model_unavailable"
            else:
                status = "ready"

        return {
            "enabled": idle_cfg.enabled,
            "after_minutes": idle_cfg.after_minutes,
            "min_tokens": idle_cfg.min_tokens,
            "keep_recent_turns": idle_cfg.keep_recent_turns,
            "compactable_tokens": compactable,
            "status": status,
            "due_in_seconds": due_in if status == "waiting" else 0,
            "retry_in_seconds": retry_in if status == "backoff" else 0,
        }

    def _summary(self, key: str, retained: ConversationSession) -> JsonObject:
        model = retained.model
        return {
            "scope_key": key,
            "session_id": retained.session_id,
            "turns": model.turn if model else 0,
            "updated_at": retained.updated_at,
            "state": self._state(key),
            "idle": bool((turn := self.turns.get(key)) and turn.get("idle")),
            "pending": len(self.pending.get(key, [])),
            "active_subagents": self.subagents.active_count(key) if self.subagents else 0,
            "last_outcome": retained.outcome,
            "context": model.context_state if model else {},
            "idle_compaction": self._idle_compaction_status(key, retained),
            "retained_bytes": retained.retained_bytes,
            "cleared": model is None,
            "model": model.settings.model if model else "",
        }

    def inspect(self, key: str, *, since: int | None, session_id: str) -> JsonObject | None:
        """控制台查看用的只读快照；同步构建，读取期间上下文不会被其他协程修改。"""
        retained = self.sessions.get(key)
        if retained is None:
            return None
        model = retained.model
        entries: JsonValue = None
        # 客户端已持有同一会话的同一版本时只返回摘要字段，避免轮询时重复传输全部条目。
        if model is None:
            entries = []
        elif session_id != retained.session_id or since != model.version:
            entries = [entry for entry in project(model)]
        detail: JsonObject = {
            **self._summary(key, retained),
            "version": model.version if model else 0,
            "pending_messages": [
                scrub(message.model_dump(mode="json", exclude={"scope"}))
                for message in self.pending.get(key, [])
            ],
            "subagents": self.subagents.list_for_scope(key) if self.subagents else [],
            "workflows": self.subagents.list_workflows_for_scope(key) if self.subagents else [],
            "blackboard": self.subagents.blackboard_for_scope(key) if self.subagents else None,
            "available_tools": [name for name in self.registry.available(retained.scope)],
            "entries": entries,
        }
        return detail

    def snapshot(self) -> JsonObject:
        return {
            "turns": list(self.turns.values()),
            "activity": list(self.activity),
            "sessions": [self._summary(key, retained) for key, retained in self.sessions.items()],
            "providers_health": self.provider_coordinator.status(),
            "capacity": {
                "sessions": len(self.sessions),
                "max_sessions": self.store.settings.runtime.max_retained_sessions,
                "bytes": sum(retained.retained_bytes for retained in self.sessions.values()),
                "max_bytes": self.store.settings.runtime.max_retained_bytes,
                "rejected_messages": self.rejected_messages,
            },
        }
