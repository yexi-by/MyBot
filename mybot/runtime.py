"""有界内存对话循环；支持同批只读并发、轮中新消息实时注入、重复报错熔断与按需技能/工具目录。"""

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
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from .configuration import ConfigStore

if TYPE_CHECKING:
    from .memory import MemoryService
from .contracts import (
    ConversationScope,
    GeneratedMedia,
    JsonObject,
    JsonValue,
    Message,
    NapCatConnection,
    ToolContext,
    ToolDefinition,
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
from .napcat.connection import LiveNapCatConnection
from .napcat.media import MediaBatch
from .prompts import SILENT_RESPONSE, append_static_catalogs, compose_prompt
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
from .settings import ModelEndpoint, MyBotSettings, compaction_reasoning_effort
from .skills import SKILL_TOOL_NAME, discover_skills
from .spill import OutputSpillStore

logger = logging.getLogger(__name__)

# 空闲会话只按容量回收，不因等待下一条消息而超时销毁。
MAX_MESSAGE_IDS = 2048
MAX_PARALLEL_READ_TOOLS = 16
REPEAT_ERROR_BLOCK_THRESHOLD = 10
MAX_EMPTY_TRUNCATION_CONTINUES = 1
WAKE_REPLY_LOOKUP_TIMEOUT = 10.0


def _main_tool_filter(tool: ToolDefinition) -> bool:
    return tool.name != "subagent__notify_parent"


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
    learned_skills_snapshot: tuple[tuple[str, str], ...] | None = None
    updated_at: float = 0
    outcome: str = ""
    retained_bytes: int = 0

    def remember(self, identifiers: list[str], *, wake: bool = False) -> None:
        for values in (self.message_ids, self.wake_ids) if wake else (self.message_ids,):
            for identifier in identifiers:
                values[identifier] = None
                values.move_to_end(identifier)
            while len(values) > MAX_MESSAGE_IDS:
                values.popitem(last=False)

    def measure(self) -> int:
        """基于账本条目增量估算的轻量内存计量，避免每次全量 json.dumps(items)。"""
        model_bytes = self.model.ledger.approx_bytes() if self.model else 0
        meta_bytes = sum(len(p.encode("utf-8")) + len(t.encode("utf-8")) for p, t in self.knowledge)
        media_bytes = sum(
            len(item.content) + len(item.id) + len(item.mime_type)
            for item in self.generated_media.values()
        )
        return model_bytes + meta_bytes + self.spill_store.total_bytes + media_bytes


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
        self.pre_expiry_tasks: dict[str, asyncio.Task[None]] = {}
        self.pre_expiry_active: set[str] = set()
        self.turns: dict[str, JsonObject] = {}
        self.activity: deque[JsonObject] = deque(maxlen=store.settings.runtime.activity_limit)
        self.semaphore = asyncio.Semaphore(store.settings.runtime.concurrent_conversations)
        self.stopping: set[str] = set()
        self.seen: OrderedDict[tuple[str, str], float] = OrderedDict()
        self.sessions: OrderedDict[str, ConversationSession] = OrderedDict()
        self.rejected_messages = 0
        self.closing = False
        self.subagents: SubagentHost | None = None
        self.memory: MemoryService | None = None
        self.workspace_root_fn: Callable[[], Path | None] | None = None
        self._archive_tasks: set[asyncio.Task[None]] = set()
        self.read_workspace: Callable[[str], Awaitable[bytes]] | None = None
        self.write_workspace: Callable[..., Awaitable[None]] | None = None
        self.read_media: (
            Callable[[list[JsonObject], NapCatConnection], Awaitable[MediaBatch]] | None
        ) = None

    def start(self) -> None:
        """应用生命周期兼容钩子（无后台轮询任务）。"""

    def on_config_updated(self) -> None:
        """配置热重载：同步空闲会话上下文策略并重算缓存临期预压缩定时器。"""
        if self.closing:
            return
        for key, retained in list(self.sessions.items()):
            if key in self.workers or key in self.pre_expiry_active:
                continue
            model = retained.model
            if model is None:
                self._cancel_pre_expiry_now(key)
                continue
            conv = self.store.settings.conversation(retained.scope)
            ctx = conv.context
            updates: dict[str, object] = {
                "compaction_trigger_percent": ctx.trigger_percent,
                "compaction_target_percent": ctx.target_percent,
                "prune_relief_percent": ctx.prune_relief_percent,
                "tool_output_max_chars": ctx.tool_output_max_chars,
                "cache_cold_seconds": ctx.cache_cold_seconds,
                "cold_trim_min_savings_percent": ctx.cold_trim_min_savings_percent,
                "cold_trim_min_savings_tokens": ctx.cold_trim_min_savings_tokens,
                "in_prefix_compaction": ctx.in_prefix_compaction,
                "pre_expiry_compact_seconds": ctx.pre_expiry_compact_seconds,
                "pre_expiry_compact_percent": ctx.pre_expiry_compact_percent,
                "pre_expiry_keep_recent_turns": ctx.pre_expiry_keep_recent_turns,
            }
            endpoints = self.store.settings.session_endpoints(retained.scope)
            if matched := next(
                (ep for ep in endpoints if ep.route_key() == model.settings.route_key()), None
            ):
                updates["max_context_tokens"] = matched.max_context_tokens
                updates["quota_cooldown_seconds"] = matched.quota_cooldown_seconds
            model.settings = model.settings.model_copy(update=updates)
            self._schedule_pre_expiry(key)

    def _cancel_pre_expiry_now(self, key: str, *, pop: bool = True) -> asyncio.Task[None] | None:
        task = self.pre_expiry_tasks.pop(key, None) if pop else self.pre_expiry_tasks.get(key)
        if task is not None and not task.done():
            task.cancel()
        return task

    async def _await_cancel_pre_expiry(self, key: str) -> None:
        task = self._cancel_pre_expiry_now(key, pop=True)
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task
        self.pre_expiry_active.discard(key)

    def _schedule_pre_expiry(self, key: str) -> None:
        """空闲且上下文超过临期预压缩比例时挂载一次性定时器，无轮询开销。"""
        self._cancel_pre_expiry_now(key, pop=True)
        if self.closing or key in self.workers or self.pending.get(key) or key in self.stopping:
            return
        retained = self.sessions.get(key)
        if retained is None or retained.model is None:
            return
        conv = self.store.settings.conversation(retained.scope)
        delay_seconds = conv.context.pre_expiry_compact_seconds
        if not conv.enabled or delay_seconds <= 0:
            return
        model = retained.model
        if not model.can_pre_expiry_compact():
            return
        elapsed = (
            max(0.0, time.monotonic() - model.ledger.last_request_at)
            if model.ledger.last_request_at > 0.0
            else 0.0
        )
        remaining = max(0.0, float(delay_seconds) - elapsed)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self.pre_expiry_tasks[key] = asyncio.create_task(
            self._pre_expiry_worker(key, retained.session_id, model.version, remaining)
        )

    async def _pre_expiry_worker(
        self, key: str, expected_session_id: str, expected_version: int, delay: float
    ) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            retained = self.sessions.get(key)
            if (
                self.closing
                or key in self.workers
                or self.pending.get(key)
                or key in self.stopping
                or retained is None
                or retained.session_id != expected_session_id
                or retained.model is None
                or retained.model.version != expected_version
            ):
                return
            conv = self.store.settings.conversation(retained.scope)
            if not conv.enabled or conv.context.pre_expiry_compact_seconds <= 0:
                return
            model = retained.model
            if not model.can_pre_expiry_compact():
                return
            endpoints = self.store.settings.session_endpoints(retained.scope)
            compaction_chain = [
                ep.model_copy(update={"reasoning_effort": compaction_reasoning_effort(ep.model)})
                for ep in endpoints
            ]

            def should_commit() -> bool:
                return (
                    not self.closing
                    and key not in self.workers
                    and not self.pending.get(key)
                    and key not in self.stopping
                    and self.sessions.get(key) is retained
                    and retained.session_id == expected_session_id
                    and retained.model is model
                    and model.version == expected_version
                    and not model.ledger.turn_open
                )

            def on_pre_expiry_event(event: JsonObject) -> None:
                phase = event.get("phase")
                if phase == "compacting":
                    self.record(key, "compaction", "缓存即将过期，正在执行临期预压缩", status="running")
                elif phase == "compacted":
                    if retained.knowledge and not model.contains("knowledge"):
                        retained.knowledge = []
                    self.record(
                        key,
                        "compaction",
                        f"缓存临期预压缩完成：{event.get('before_tokens')} → {event.get('after_tokens')} token",
                        status="completed",
                    )

            self.pre_expiry_active.add(key)
            prev_ctx_cb = model.on_context_event
            prev_req_cb = model.on_request_event
            model.on_context_event = on_pre_expiry_event
            model.on_request_event = lambda event: self._model_request_event(key, event)
            try:
                await model.compact_pre_expiry(
                    endpoints=compaction_chain,
                    keep_recent_turns=conv.context.pre_expiry_keep_recent_turns,
                    should_commit=should_commit,
                )
            finally:
                if model.on_context_event is on_pre_expiry_event:
                    model.on_context_event = prev_ctx_cb
                model.on_request_event = prev_req_cb
                self.pre_expiry_active.discard(key)
            retained.updated_at = time.time()
            retained.retained_bytes = retained.measure()
        except asyncio.CancelledError:
            return
        except (CompactionError, ContextLimitError, ProviderError) as exc:
            self.record(
                key,
                "compaction",
                f"缓存临期预压缩未完成，原上下文已保留：{exc}",
                status="warning",
            )
        except Exception as exc:
            logger.error(
                "pre_expiry_compaction_failed scope=%s error_type=%s",
                key,
                type(exc).__name__,
                exc_info=True,
            )
        finally:
            self.pre_expiry_active.discard(key)
            if self.pre_expiry_tasks.get(key) is asyncio.current_task():
                self.pre_expiry_tasks.pop(key, None)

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
                if k in ("tool", "status", "duration_ms", "subagent_id")
            },
        }
        details = " ".join(
            f"{k}={v}"
            for k, v in (
                ("tool", extra.get("tool")),
                ("subagent", extra.get("subagent_id")),
                ("ms", extra.get("duration_ms")),
            )
            if v not in (None, "")
        )
        logger.info(
            "mybot_event kind=%s scope=%s status=%s%s",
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
            "compaction": "上下文压缩请求",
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
            if retained and retained.model:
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

    def _schedule_archive(self, messages: list[Message]) -> None:
        """旁路异步归档已启用会话消息，不阻塞实时唤醒分发。"""
        memory = self.memory
        if memory is None or self.closing or not messages:
            return
        mem_cfg = self.store.settings.memory
        if not mem_cfg.enabled or not mem_cfg.archive_messages:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _worker() -> None:
            try:
                await asyncio.to_thread(memory.archive_messages, messages)
            except Exception:
                logger.debug("background_archive_failed", exc_info=True)

        task = asyncio.create_task(_worker())
        self._archive_tasks.add(task)
        task.add_done_callback(self._archive_tasks.discard)

    async def should_wake(self, message: Message) -> bool:
        config = self.store.settings.conversation(message.scope)
        if not config.enabled or message.sender_id == message.scope.bot_id:
            return False
        if message.scope.kind == "private":
            return True
        if any(word and word in message.text for word in config.keywords):
            return True
        reply_ids: list[str] = []
        for segment in message.segments:
            data = segment.get("data")
            if not isinstance(data, dict):
                continue
            seg_type = segment.get("type")
            if seg_type == "at" and str(data.get("qq")) == message.scope.bot_id:
                return True
            if seg_type == "reply":
                reply_id = str(data.get("id", ""))
                if reply_id:
                    reply_ids.append(reply_id)
        lookup_timeout = min(WAKE_REPLY_LOOKUP_TIMEOUT, self.store.settings.napcat.action_timeout)
        for reply_id in reply_ids:
            if self.memory is not None:
                local_sender = await asyncio.to_thread(
                    self.memory.lookup_message_sender, message.scope, reply_id
                )
                if local_sender is not None:
                    if local_sender == message.scope.bot_id:
                        return True
                    continue
            try:
                response = await self.hub.bot_connection(message.scope.bot_id).call(
                    "get_msg", {"message_id": reply_id}, timeout=lookup_timeout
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
        if identity in self.seen or (retained and message.message_id in retained.wake_ids):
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
        # 新消息到达立即中止尚未提交的临期预压缩（保留任务句柄供 _worker 等待退出，确保严格串行）。
        self._cancel_pre_expiry_now(key, pop=False)
        if key not in self.workers:
            self.stopping.discard(key)
            self.turns[key] = {"scope_key": key, "state": "queued", "started_at": time.time()}
            self.workers[key] = asyncio.create_task(self._worker(key))
        return True

    async def receive(self, message: Message) -> None:
        if self.closing:
            return
        if self.store.settings.conversation(message.scope).enabled:
            self._schedule_archive([message])
        if not await self.should_wake(message):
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

    def cache_session_id_for(self, key: str) -> str:
        retained = self.sessions.get(key)
        if retained is None or retained.model is None:
            return ""
        return retained.model.cache_session_id()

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
        sub_msg = Message(
            scope=scope,
            message_id=f"subagent:{event_id}",
            sender_id=scope.bot_id,
            sender_name="[子代理回执]",
            time=int(time.time()),
            segments=[{"type": "text", "data": {"text": text}}],
        )
        if self._enqueue_message(sub_msg):
            label = {
                "completed": "已完成并唤醒主会话",
                "step_limit": "已达步数阈值并提醒主会话",
                "timeout": "已超时限阈值并提醒主会话",
                "progress": "汇报阶段进展并唤醒主会话",
                "need_input": "请求补充信息并唤醒主会话",
                "failed": "失败并唤醒主会话",
            }.get(event_type, "事件唤醒主会话")
            self.record(scope.key, "wake", f"子代理「{title}」{label}", status="ok")
            return True
        return False

    async def _cleanup_worker(self, key: str) -> None:
        self.turns.pop(key, None)
        self.workers.pop(key, None)
        self.stopping.discard(key)
        if self.closing:
            self.pending.pop(key, None)
        elif self.pending.get(key):
            self.turns[key] = {"scope_key": key, "state": "queued", "started_at": time.time()}
            self.workers[key] = asyncio.create_task(self._worker(key))
            return
        else:
            self.pending.pop(key, None)
            self._schedule_pre_expiry(key)
        await self._trim_sessions()

    async def _worker(self, key: str) -> None:
        try:
            await self._await_cancel_pre_expiry(key)
            while self.pending.get(key):
                turn = self.turns.get(key)
                if turn is None or turn.get("state") != "queued":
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
                    if key not in self.workers
                    and key not in self.pre_expiry_active
                    and not self._has_active_subagents(key)
                ),
                None,
            )
            if idle is None:
                return
            await self._await_cancel_pre_expiry(idle)
            retained = self.sessions.pop(idle)
            if retained.model:
                await retained.model.close()
            self.record(idle, "session", "内存容量达到上限，已回收最久未使用的空闲会话")

    def reset_provider_health(
        self,
        *,
        provider: str = "",
        endpoint: str = "",
        protocol: str = "",
        model: str = "",
    ) -> int:
        """手动清除匹配或全部模型的冷却与失败计数。"""
        cleared = self.provider_coordinator.reset_circuit(
            provider=provider,
            endpoint=endpoint,
            protocol=protocol,
            model=model,
        )
        if cleared > 0:
            target_parts = [part for part in (provider.strip(), model.strip()) if part]
            target_label = " / ".join(target_parts) or endpoint.strip() or "全部模型"
            self.record(
                "",
                "model",
                f"已手动清除模型异常状态（{target_label}，共 {cleared} 条路由）",
                status="completed",
            )
        return cleared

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
        send_failed = False
        interrupted_call: str | None = None
        loop_guard = LoopGuard(
            reminder_thresholds=(),
            block_threshold=REPEAT_ERROR_BLOCK_THRESHOLD,
            block_errors_only=True,
            role_label="主会话",
        )

        def record_completed(call: ToolCall, result: ToolResult, duration_ms: int) -> str | None:
            nonlocal send_failed
            assert session is not None
            session.result(call, result)
            eff_name, _ = resolve_call_target(call)
            if eff_name == "qq__send_message" and result.status == "error":
                send_failed = True
            # 保留同轮 call_id 幂等映射；不覆写 DuplicateCall，也不记录未执行的 cancelled 调用。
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
            tool_filter=_main_tool_filter,
            on_exclusive_start=on_exclusive_start,
            on_exclusive_end=on_exclusive_end,
            denied_message="当前主会话不允许调用该工具",
        )

        turn_started = False
        truncation_continues = 0
        try:
            history, history_error = await self._load_history(scope, config)
            wake_payload: JsonObject = {"来源会话": scope.model_dump()}
            if history_error:
                wake_payload["历史限制"] = history_error
            wake_payload["当前唤醒消息"] = [
                m.model_dump(mode="json", exclude={"scope"}) for m in batch
            ]
            conversation = json.dumps(wake_payload, ensure_ascii=False)
            if retained is None or retained.model is None:
                learned_snap = self._snapshot_learned_skills(scope, config)
                system_prompt = self._compose_system_prompt(
                    scope, config, frozen_learned=learned_snap
                )
                session = self.session_factory(endpoint, system_prompt, conversation)
                if retained is None:
                    retained = ConversationSession(
                        session, scope, learned_skills_snapshot=learned_snap
                    )
                    self.sessions[key] = retained
                else:
                    retained.model = session
                    retained.learned_skills_snapshot = learned_snap
                session.spill_store = retained.spill_store
                context.generated_media = retained.generated_media
                context.spill_store = retained.spill_store
                turn_started = True
            else:
                session = retained.model
                session.spill_store = retained.spill_store
                # 热会话保持初始化时冻结的自建技能快照，避免运行期新建/删除自建技能改写 system 破坏缓存。
                if retained.learned_skills_snapshot is None:
                    retained.learned_skills_snapshot = self._snapshot_learned_skills(scope, config)
                system_prompt = self._compose_system_prompt(
                    scope, config, frozen_learned=retained.learned_skills_snapshot
                )
                await session.configure(endpoint, system_prompt)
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
                        mid_history, mid_history_error = await self._load_history(
                            scope, self.store.settings
                        )
                        new_mid_history = self._new_history(retained, mid_batch, mid_history)
                        if new_mid_history:
                            session.append_history(
                                self._format_history_payload(scope, new_mid_history)
                            )
                            retained.remember([m.message_id for m in new_mid_history])
                        retained.remember([m.message_id for m in mid_batch], wake=True)
                        mid_payload: JsonObject = {
                            "来源会话": scope.model_dump(),
                            "说明": "本轮处理期间收到的新消息，请结合上下文与当前进展处理。",
                            "当前唤醒消息": [
                                m.model_dump(mode="json", exclude={"scope"}) for m in mid_batch
                            ],
                        }
                        if mid_history_error:
                            mid_payload["历史限制"] = mid_history_error
                        session.append_mid_turn_wake(json.dumps(mid_payload, ensure_ascii=False))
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
                definitions = self.registry.definitions(context, tool_filter=_main_tool_filter)
                self._update_actions(session, context)
                self.turns[key]["rounds"] = max(session.request_count, round_number)
                session.fallback_endpoints = self.store.settings.session_endpoints(scope)
                session.on_fallback = on_fallback
                reply = await session.step(definitions)
                self.turns[key]["context"] = session.context_state
                self.turns[key]["rounds"] = session.request_count
                if not reply.calls:
                    if (
                        reply.truncated
                        and not reply.text.strip()
                        and truncation_continues < MAX_EMPTY_TRUNCATION_CONTINUES
                    ):
                        truncation_continues += 1
                        session.add_notice(
                            "上一条输出达到单次长度上限而被截断且无可见正文，请精简回复后继续。"
                        )
                        continue
                    has_sent = any(
                        receipt.get("status") == "ok" for receipt in context.sent_messages
                    )
                    has_unknown_send = any(
                        receipt.get("status") == "unknown" for receipt in context.sent_messages
                    )
                    trimmed = reply.text.strip()
                    if has_sent:
                        outcome = "completed"
                        ending = "本轮结束"
                    elif has_unknown_send:
                        outcome = "unknown"
                        ending = "本轮结束（发送结果未确认）"
                    elif send_failed:
                        outcome = "error"
                        ending = "本轮结束（发送消息失败）"
                    else:
                        outcome = "silent"
                        ending = (
                            "模型明确选择本轮不发言"
                            if trimmed == SILENT_RESPONSE
                            else "模型选择本轮不发言"
                            if not trimmed
                            else "本轮结束（未发送消息）"
                        )
                    if reply.truncated:
                        ending += "（输出达长度上限已截断）"
                    self.record(key, "turn", ending, status=outcome)
                    return

                reminders = await execute_tool_calls(
                    reply.calls,
                    registry=self.registry,
                    context=context,
                    loop_guard=loop_guard,
                    hooks=exec_hooks,
                    max_parallel=MAX_PARALLEL_READ_TOOLS,
                    executed=executed,
                )
                if reply.truncated:
                    session.add_notice(
                        "上一条输出达到单次长度上限被截断，若末尾工具参数不完整请精简或分段重试。"
                    )
                for reminder in reminders:
                    session.add_notice(reminder)
        except ContextLimitError as exc:
            outcome = "limit"
            self.record(key, "turn", str(exc), status="limit")
        except CompactionError as exc:
            self.record(key, "compaction", str(exc), status="error")
        except ProviderError as exc:
            self.record(key, "error", str(exc), status="error")
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            self.record(key, "error", f"本轮发生 {type(exc).__name__}，已停止", status="error")
            logger.error(
                "turn_failed scope=%s error_type=%s", key, type(exc).__name__, exc_info=True
            )
        finally:
            if turn_started and session is not None and retained is not None:
                session.end_turn(outcome, interrupted_call)
                retained.updated_at = time.time()
                retained.outcome = outcome
                retained.retained_bytes = retained.measure()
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
            LiveNapCatConnection(self.hub.bot_connection, scope.bot_id),
            cancelled=lambda: key in self.stopping,
            read_workspace=read_workspace,
            write_workspace=write_workspace,
        )

    def _update_actions(self, session: ModelSession, context: ToolContext) -> None:
        """仅在存在发送回执或活跃子代理时附带精简动态状态，不再重复注入 executed_calls 清单。"""
        action_state: JsonObject = {}
        if context.sent_messages or context.send_attempts:
            receipts: list[JsonValue] = []
            for receipt in context.sent_messages:
                safe_receipt: JsonObject = {
                    "action": receipt.get("action"),
                    "status": receipt.get("status"),
                }
                if isinstance(data := receipt.get("data"), dict):
                    for name in ("message_id", "res_id", "file_id"):
                        if isinstance(identifier := data.get(name), (str, int)):
                            safe_receipt[name] = str(identifier)
                receipts.append(safe_receipt)
            action_state["sent_receipts"] = receipts
            action_state["send_attempts"] = context.send_attempts
        if self.subagents is not None:
            sub_summaries = self.subagents.action_summary(context.scope)
            if sub_summaries:
                action_state["subagents"] = sub_summaries
        session.action_state = action_state

    def _context_event(self, key: str, session: ModelSession, event: JsonObject) -> None:
        phase = event.get("phase")
        self.turns[key]["state"] = "compacting" if phase == "compacting" else "running"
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
        self, scope: ConversationScope, config: MyBotSettings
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
        if history:
            self._schedule_archive(history)
        return history, history_error

    def _workspace_root(self, config: MyBotSettings) -> Path | None:
        if self.workspace_root_fn is not None:
            return self.workspace_root_fn()
        if not config.workspace.enabled:
            return None
        candidate = Path(config.workspace.root.strip() or "./workspace")
        if not candidate.is_absolute():
            candidate = self.store.root.parent / candidate
        return candidate.resolve()

    def _snapshot_learned_skills(
        self, scope: ConversationScope, config: MyBotSettings
    ) -> tuple[tuple[str, str], ...]:
        skill_tool = self.registry.tools.get(SKILL_TOOL_NAME)
        if skill_tool is None or not self.registry.permitted(scope, skill_tool)[0]:
            return ()
        ws_root = self._workspace_root(config)
        if ws_root is None:
            return ()
        return tuple(
            (item.name, item.description)
            for item in discover_skills(self.store, workspace_root=ws_root)
            if item.source == "learned"
        )

    def _compose_system_prompt(
        self,
        scope: ConversationScope,
        config: MyBotSettings,
        *,
        frozen_learned: tuple[tuple[str, str], ...] | None = None,
    ) -> str:
        persona = self.store.resolve_file(config.conversation(scope).persona_file).read_text(
            encoding="utf-8"
        )
        skill_tool = self.registry.tools.get(SKILL_TOOL_NAME)
        skills: list[tuple[str, str, str]] = []
        if skill_tool is not None and self.registry.permitted(scope, skill_tool)[0]:
            if frozen_learned is None:
                ws_root = self._workspace_root(config)
                skills = [
                    (item.name, item.description, item.source)
                    for item in discover_skills(self.store, workspace_root=ws_root)
                ]
            else:
                presets = discover_skills(self.store)
                preset_keys = {item.name.casefold() for item in presets}
                skills = [(item.name, item.description, "preset") for item in presets]
                for name, desc in frozen_learned:
                    if name.casefold() not in preset_keys:
                        skills.append((name, desc, "learned"))
        spawn_tool = self.registry.tools.get("subagent__spawn")
        subagent_profile = (
            config.subagent_profile(scope)
            if spawn_tool is not None and self.registry.permitted(scope, spawn_tool)[0]
            else None
        )
        deferred_builtin = self.registry.deferred_builtin_summary(
            scope, tool_filter=_main_tool_filter
        )
        deferred_mcp = self.registry.deferred_mcp_summary(scope, tool_filter=_main_tool_filter)
        return append_static_catalogs(
            compose_prompt(persona),
            skills=skills,
            deferred_builtin=deferred_builtin,
            deferred_mcp=deferred_mcp,
            subagent_profile=subagent_profile,
        )

    def _new_history(
        self,
        retained: ConversationSession,
        batch: list[Message],
        history: list[Message],
    ) -> list[Message]:
        current_ids = {message.message_id for message in batch}
        waiting_ids = {message.message_id for message in self.pending.get(retained.scope.key, [])}
        known_ids = current_ids | waiting_ids | retained.message_ids.keys()
        return [
            message
            for message in {message.message_id: message for message in history}.values()
            if message.message_id not in known_ids
        ]

    @staticmethod
    def _format_history_payload(scope: ConversationScope, messages: list[Message]) -> str:
        return json.dumps(
            {
                "来源会话": scope.model_dump(mode="json"),
                "历史消息": [
                    message.model_dump(mode="json", exclude={"scope"}) for message in messages
                ],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def _add_background(
        self,
        session: ModelSession,
        retained: ConversationSession,
        batch: list[Message],
        history: list[Message],
        config: MyBotSettings,
    ) -> None:
        scope = retained.scope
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

        new_history = self._new_history(retained, batch, history)
        if new_history:
            session.add_background(
                self._format_history_payload(scope, new_history),
                "history",
            )
            retained.remember([message.message_id for message in new_history])
        retained.remember([message.message_id for message in batch], wake=True)

    async def _add_media(
        self,
        session: ModelSession,
        context: ToolContext,
        batch: list[Message],
        config: MyBotSettings,
    ) -> None:
        session.media_limit = config.napcat.media_max_bytes
        scope = context.scope
        tool = self.registry.tools.get("qq__read_media")
        if self.read_media is None or tool is None or not self.registry.permitted(scope, tool)[0]:
            return
        allowed_types = {"image", "record", "video"}
        if "file" in session.settings.modalities:
            allowed_types.add("file")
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
            if segment.get("type") in allowed_types
        ]
        result = await self.read_media(segments, context.napcat)
        media: list[MediaInput] = []
        for idx, asset in result.media:
            if asset.type == "file" and "file" not in session.settings.modalities:
                continue
            seg_data = segments[idx].get("data") if 0 <= idx < len(segments) else None
            seg_name = ""
            if isinstance(seg_data, dict):
                raw_name = seg_data.get("name") or seg_data.get("file") or ""
                if isinstance(raw_name, str):
                    seg_name = raw_name
            media.append(
                MediaInput(
                    "audio" if asset.type == "record" else asset.type,
                    asset.mime_type,
                    base64.b64encode(asset.content).decode("ascii"),
                    filename=str(getattr(asset, "filename", "") or seg_name),
                )
            )
        errors = await session.add_media_async(media)
        if errors or result.errors:
            session.add_notice(
                json.dumps(
                    {"media_errors": [*errors, *(error.public() for error in result.errors)]},
                    ensure_ascii=False,
                )
            )

    async def cancel(self, key: str) -> bool:
        was_pre_expiry = key in self.pre_expiry_active
        await self._await_cancel_pre_expiry(key)
        task = self.workers.get(key)
        if task is None:
            return was_pre_expiry
        self.stopping.add(key)
        self.pending.pop(key, None)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        if self.workers.get(key) is task:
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
        await self._await_cancel_pre_expiry(key)
        if self.sessions.get(key) is not retained:
            raise KeyError(key)
        if key in self.workers or self._has_active_subagents(key):
            raise SessionBusy("重置期间会话又被唤醒，请稍后再试")
        model, retained.model = retained.model, None
        retained.session_id = uuid.uuid4().hex
        retained.knowledge = []
        retained.learned_skills_snapshot = None
        retained.generated_media.clear()
        retained.spill_store.clear()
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
        await asyncio.gather(*(self._await_cancel_pre_expiry(key) for key in list(self.pre_expiry_tasks)))
        await asyncio.gather(*(self.cancel(key) for key in list(self.workers)))
        if self._archive_tasks:
            await asyncio.gather(*list(self._archive_tasks), return_exceptions=True)
            self._archive_tasks.clear()
        sessions, self.sessions = self.sessions, OrderedDict()
        await asyncio.gather(
            *(retained.model.close() for retained in sessions.values() if retained.model)
        )

    def _state(self, key: str) -> str:
        turn = self.turns.get(key)
        if turn is not None:
            return str(turn.get("state", "queued"))
        if key in self.pre_expiry_active:
            return "compacting"
        return "queued" if key in self.workers else "idle"

    def _summary(self, key: str, retained: ConversationSession) -> JsonObject:
        model = retained.model
        return {
            "scope_key": key,
            "session_id": retained.session_id,
            "turns": model.turn if model else 0,
            "updated_at": retained.updated_at,
            "state": self._state(key),
            "pending": len(self.pending.get(key, [])),
            "active_subagents": self.subagents.active_count(key) if self.subagents else 0,
            "last_outcome": retained.outcome,
            "context": model.context_state if model else {},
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
        if model is None:
            entries = []
        elif session_id != retained.session_id or since != model.version:
            entries = [entry for entry in project(model)]
        return {
            **self._summary(key, retained),
            "version": model.version if model else 0,
            "pending_messages": [
                scrub(message.model_dump(mode="json", exclude={"scope"}))
                for message in self.pending.get(key, [])
            ],
            "subagents": self.subagents.list_for_scope(key) if self.subagents else [],
            "available_tools": [name for name in self.registry.available(retained.scope)],
            "entries": entries,
        }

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
