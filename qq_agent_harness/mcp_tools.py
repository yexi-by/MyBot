"""MCP 接入；远端注解不赋予权限，所有调用经过统一目录。"""

import asyncio
import hashlib
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import timedelta
from typing import BinaryIO, cast

import anyio
import httpx
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from jsonschema.exceptions import SchemaError
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from mcp.shared.message import SessionMessage
from mcp.shared.session import RequestResponder
from mcp.types import (
    CONNECTION_CLOSED,
    CallToolResult,
    ClientResult,
    ServerNotification,
    ServerRequest,
    ToolListChangedNotification,
)

from .contracts import (
    JSON_OBJECT,
    JsonObject,
    JsonValue,
    ToolContext,
    ToolDefinition,
    ToolResult,
    check_tool_schema,
    json_binding,
    sanitize_error_text,
)
from .registry import ToolRegistry
from .settings import MCPSettings

RETRY_INITIAL = 1.0
RETRY_MAX = 30.0
REFRESH_INTERVAL = 30.0
DEFAULT_DEFER_THRESHOLD = 40
_STDERR_BUFFER_BYTES = 8_192
_RAW_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_./-]+")
_HAS_ALNUM_RE = re.compile(r"[A-Za-z0-9]")


class _BoundedStderrBuffer:
    """有界内存 stderr 尾部缓冲；不直接透传到主进程 stdout/stderr，避免凭据泄露。"""

    def __init__(self, limit: int = _STDERR_BUFFER_BYTES) -> None:
        self.limit = max(256, limit)
        self._buf = bytearray()

    def push(self, chunk: bytes) -> None:
        if not chunk:
            return
        if len(chunk) >= self.limit:
            self._buf = bytearray(chunk[-self.limit :])
            return
        overflow = len(self._buf) + len(chunk) - self.limit
        if overflow > 0:
            del self._buf[:overflow]
        self._buf.extend(chunk)

    def text(self, *, max_chars: int = 500) -> str:
        if not self._buf:
            return ""
        raw = bytes(self._buf).decode("utf-8", errors="replace").strip()
        if not raw:
            return ""
        return sanitize_error_text(raw, limit=max_chars)


def _drain_fd(stream: BinaryIO, target: _BoundedStderrBuffer) -> None:
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            target.push(chunk)
    except OSError:
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def normalize_mcp_tool_name(raw_name: str) -> str | None:
    """将含 `.` 或 `/` 的 MCP 工具名规范化为 `[A-Za-z0-9_-]+`；非法字符返回 None。"""
    if not raw_name or not _RAW_TOOL_NAME_RE.fullmatch(raw_name):
        return None
    if not _HAS_ALNUM_RE.search(raw_name):
        return None
    return raw_name.replace(".", "_").replace("/", "_")


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:6]


class MCPManager:
    def __init__(self, configs: dict[str, MCPSettings], registry: ToolRegistry) -> None:
        self.configs = configs
        self.registry = registry
        self.tasks: list[asyncio.Task[None]] = []
        self.statuses: dict[str, JsonObject] = {}
        self.directories: dict[str, dict[str, ToolDefinition]] = {}
        self.connections: dict[str, asyncio.Event] = {}
        self._bound_events: dict[str, asyncio.Event] = {}
        self._grace_tasks: dict[str, asyncio.Task[None]] = {}
        self._digests: dict[str, str] = {}
        self._stderr_buffers: dict[str, _BoundedStderrBuffer] = {}

    def stderr_tail(self, name: str, *, max_chars: int = 500) -> str:
        buf = self._stderr_buffers.get(name)
        return buf.text(max_chars=max_chars) if buf is not None else ""

    async def start(self) -> None:
        for name, config in self.configs.items():
            if config.enabled:
                if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
                    raise ValueError("MCP 服务名称只能使用字母、数字、下划线或连字符")
                self.statuses[name] = {"state": "connecting"}
                self.tasks.append(asyncio.create_task(self._serve(name, config)))

    def _cancel_grace(self, name: str) -> None:
        task = self._grace_tasks.pop(name, None)
        if task is not None and not task.done():
            task.cancel()

    def _arm_grace_withdraw(
        self, name: str, event: asyncio.Event, grace_seconds: float
    ) -> None:
        if name in self._grace_tasks and not self._grace_tasks[name].done():
            return
        if self._bound_events.get(name) is not event or not self.directories.get(name):
            return

        async def _grace() -> None:
            try:
                await asyncio.sleep(grace_seconds)
                if self._bound_events.get(name) is event:
                    self._withdraw(name)
                    status = self.statuses.get(name)
                    if status is not None and status.get("state") == "reconnecting":
                        self.statuses[name] = {
                            **status,
                            "message": "MCP 连接持续中断，已撤下工具；等待重新连接",
                        }
            except asyncio.CancelledError:
                return
            finally:
                if self._grace_tasks.get(name) is asyncio.current_task():
                    self._grace_tasks.pop(name, None)

        self._grace_tasks[name] = asyncio.create_task(_grace())

    async def close(self) -> None:
        for task in self.tasks:
            task.cancel()
        grace_tasks = list(self._grace_tasks.values())
        self._grace_tasks.clear()
        for gtask in grace_tasks:
            gtask.cancel()
        await asyncio.gather(*self.tasks, *grace_tasks, return_exceptions=True)
        for name in list(self.directories):
            self._withdraw(name)

    async def _serve(self, name: str, config: MCPSettings) -> None:
        retry_delay = RETRY_INITIAL
        while True:
            disconnected = asyncio.Event()
            list_changed = asyncio.Event()
            self.connections[name] = disconnected
            self.statuses[name] = {"state": "connecting"}
            connected_at: float | None = None
            cancelled = False
            stderr_buf = _BoundedStderrBuffer()
            self._stderr_buffers[name] = stderr_buf

            def disconnect(event: asyncio.Event = disconnected) -> None:
                # 旧连接中尚未返回的调用不能撤掉重连后的新目录。
                event.set()
                if self.connections.get(name) is event:
                    grace = config.disconnect_grace_seconds
                    if grace > 0 and self.directories.get(name) and self._bound_events.get(name) is event:
                        self._arm_grace_withdraw(name, event, grace)
                        msg = f"MCP 连接中断，宽限 {grace:g} 秒内保留工具定义；等待重新连接"
                    else:
                        self._cancel_grace(name)
                        self._withdraw(name)
                        msg = "MCP 连接中断，已撤下工具；等待重新连接"
                    status: JsonObject = {"state": "reconnecting", "message": msg}
                    if tail := stderr_buf.text():
                        status["stderr_tail"] = tail
                    self.statuses[name] = status

            async def on_message(
                message: RequestResponder[ServerRequest, ClientResult]
                | ServerNotification
                | Exception,
            ) -> None:
                if isinstance(message, ServerNotification) and isinstance(
                    message.root, ToolListChangedNotification
                ):
                    list_changed.set()

            try:
                async with AsyncExitStack() as stack:
                    if config.transport == "stdio":
                        r_fd, w_fd = os.pipe()
                        try:
                            r_stream = os.fdopen(r_fd, "rb", buffering=0)
                        except Exception:
                            os.close(r_fd)
                            os.close(w_fd)
                            raise
                        try:
                            errlog = os.fdopen(w_fd, "w", encoding="utf-8", errors="replace")
                        except Exception:
                            r_stream.close()
                            os.close(w_fd)
                            raise
                        drain_task = asyncio.create_task(
                            asyncio.to_thread(_drain_fd, r_stream, stderr_buf)
                        )
                        stack.push_async_callback(self._finish_stderr_drain, drain_task, r_stream)
                        stack.enter_context(errlog)
                        read, write = await stack.enter_async_context(
                            stdio_client(
                                StdioServerParameters(
                                    command=config.command, args=config.args, env=config.env
                                ),
                                errlog=errlog,
                            )
                        )
                    else:
                        proxy = config.proxy.strip() or None
                        client = await stack.enter_async_context(
                            httpx.AsyncClient(
                                headers=config.headers,
                                timeout=config.timeout,
                                proxy=proxy,
                                trust_env=False,
                            )
                        )
                        read, write, _ = await stack.enter_async_context(
                            streamable_http_client(config.url, http_client=client)
                        )
                    observed_write, observed_read = anyio.create_memory_object_stream[
                        SessionMessage | Exception
                    ](16)
                    await stack.enter_async_context(observed_write)
                    await stack.enter_async_context(observed_read)
                    relay = asyncio.create_task(self._relay(read, observed_write, disconnect))
                    session = await stack.enter_async_context(
                        ClientSession(
                            observed_read,
                            write,
                            read_timeout_seconds=timedelta(seconds=config.timeout),
                            message_handler=on_message,
                        )
                    )
                    stack.push_async_callback(self._stop_relay, relay)
                    await session.initialize()
                    await self._refresh(name, config, session, disconnected, disconnect)
                    if disconnected.is_set():
                        raise ConnectionError("MCP connection closed")
                    connected_at = time.monotonic()
                    self.statuses[name] = {**self.statuses[name], "state": "connected"}
                    # 优先响应 notifications/tools/list_changed，并保留兜底周期校对（无变化时不重建工具）。
                    while True:
                        disc_task = asyncio.create_task(disconnected.wait())
                        changed_task = asyncio.create_task(list_changed.wait())
                        try:
                            done, pending = await asyncio.wait(
                                {disc_task, changed_task},
                                timeout=REFRESH_INTERVAL,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        finally:
                            for t in (disc_task, changed_task):
                                if not t.done():
                                    t.cancel()
                            await asyncio.gather(disc_task, changed_task, return_exceptions=True)
                        if disconnected.is_set() or disc_task in done:
                            raise ConnectionError("MCP connection closed")
                        if list_changed.is_set():
                            list_changed.clear()
                        try:
                            await self._refresh(name, config, session, disconnected, disconnect)
                        except (McpError, ValueError) as exc:
                            detail = sanitize_error_text(
                                exc.error.message if isinstance(exc, McpError) else str(exc)
                            )
                            suffix = f"（{detail}）" if detail else ""
                            self.statuses[name] = {
                                **self.statuses[name],
                                "state": "connected",
                                "message": f"工具目录刷新失败{suffix}，保留上次可用目录；稍后重试",
                            }
            except asyncio.CancelledError:
                cancelled = True
                self.statuses[name] = {"state": "stopped"}
                raise
            except Exception as error:
                # 连接稳定运行过后重置退避；快速反复掉线继续增加间隔。
                if connected_at is not None and time.monotonic() - connected_at >= REFRESH_INTERVAL:
                    retry_delay = RETRY_INITIAL
                detail = sanitize_error_text(str(error))
                status_info: JsonObject = {
                    "state": "reconnecting",
                    "message": f"MCP 连接断开（{detail}），正在自动重连"
                    if detail
                    else "MCP 连接断开，正在自动重连",
                    "error_type": type(error).__name__,
                    "retry_in": retry_delay,
                }
                if tail := stderr_buf.text():
                    status_info["stderr_tail"] = tail
                self.statuses[name] = status_info
            finally:
                disconnected.set()
                if cancelled or config.disconnect_grace_seconds <= 0:
                    self._cancel_grace(name)
                    self._withdraw(name)
                elif self.directories.get(name) and self._bound_events.get(name) is disconnected:
                    self._arm_grace_withdraw(name, disconnected, config.disconnect_grace_seconds)
                if self.connections.get(name) is disconnected:
                    del self.connections[name]
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, RETRY_MAX)

    @staticmethod
    async def _finish_stderr_drain(task: asyncio.Task[None], stream: BinaryIO) -> None:
        try:
            await asyncio.wait_for(task, timeout=1.0)
        except TimeoutError:
            try:
                stream.close()
            except OSError:
                pass
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        except Exception:
            pass

    @staticmethod
    async def _relay(
        source: MemoryObjectReceiveStream[SessionMessage | Exception],
        destination: MemoryObjectSendStream[SessionMessage | Exception],
        disconnect: Callable[[], None],
    ) -> None:
        try:
            async for message in source:
                if isinstance(message, Exception):
                    disconnect()
                    return
                await destination.send(message)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            disconnect()
            await destination.aclose()

    @staticmethod
    async def _stop_relay(task: asyncio.Task[None]) -> None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def _withdraw(self, name: str) -> None:
        # 精确移除自己登记的对象，服务名互为前缀时也不会删除别人的工具。
        self._digests.pop(name, None)
        self._bound_events.pop(name, None)
        for tool_name, definition in self.directories.pop(name, {}).items():
            if self.registry.tools.get(tool_name) is definition:
                del self.registry.tools[tool_name]

    def _directory_intact(self, name: str) -> bool:
        owned = self.directories.get(name)
        if owned is None:
            return False
        return all(self.registry.tools.get(tname) is defn for tname, defn in owned.items())

    async def _refresh(
        self,
        name: str,
        config: MCPSettings,
        session: ClientSession,
        disconnected: asyncio.Event,
        disconnect: Callable[[], None],
    ) -> None:
        cursor: str | None = None
        seen_cursors: set[str] = set()
        seen_raw_names: set[str] = set()
        raw_items: list[tuple[str, str, str, str, bool, JsonObject]] = []
        excluded: list[JsonValue] = []
        while True:
            page = await session.list_tools(cursor)
            for item in page.tools:
                if item.name in seen_raw_names:
                    excluded.append({"name": item.name, "reason": "工具名称重复"})
                    continue
                seen_raw_names.add(item.name)
                normalized = normalize_mcp_tool_name(item.name)
                if normalized is None:
                    excluded.append({"name": item.name, "reason": "工具名称不符合调用协议"})
                    continue
                try:
                    parameters = JSON_OBJECT.validate_python(item.inputSchema)
                    check_tool_schema(parameters)
                except ValueError, SchemaError:
                    excluded.append({"name": item.name, "reason": "工具参数 schema 无效"})
                    continue
                # 禁止 JSON schema 的远程引用触发额外网络读取。
                if any(
                    isinstance(ref, str) and not ref.startswith("#")
                    for ref in find_refs(parameters)
                ):
                    excluded.append({"name": item.name, "reason": "工具 schema 含外部引用"})
                    continue
                # 远端标题只用于控制台展示，不参与授权判断；readOnlyHint 仅用于允许同批只读并发。
                title = item.title or (item.annotations.title if item.annotations else None)
                read_only = bool(item.annotations and item.annotations.readOnlyHint is True)
                description = item.description or f"调用 MCP 服务 {name} 的 {item.name} 工具。"
                raw_items.append(
                    (item.name, normalized, description, title or item.name, read_only, parameters)
                )
            cursor = page.nextCursor
            if cursor is None:
                break
            if cursor in seen_cursors:
                raise ValueError("MCP 工具分页游标循环")
            seen_cursors.add(cursor)
        if disconnected.is_set():
            raise ConnectionError("MCP connection closed")

        # 规范化后若不同原始名发生冲突（如 a.b 与 a_b），追加短哈希避免静默丢弃。
        norm_counts: dict[str, int] = {}
        for _, norm, *_ in raw_items:
            norm_counts[norm] = norm_counts.get(norm, 0) + 1

        defer_threshold = config.defer_threshold
        auto_defer = defer_threshold > 0 and len(raw_items) > defer_threshold
        eager_set = {entry.strip() for entry in config.eager_tools if entry.strip()}

        resolved_specs: list[tuple[str, str, str, str, bool, bool, JsonObject]] = []
        for raw_name, norm, description, title, read_only, parameters in raw_items:
            exposed_suffix = f"{norm}_{_short_hash(raw_name)}" if norm_counts[norm] > 1 else norm
            full_name = f"mcp__{name}__{exposed_suffix}"
            should_defer = (
                auto_defer
                and raw_name not in eager_set
                and norm not in eager_set
                and exposed_suffix not in eager_set
                and full_name not in eager_set
            )
            resolved_specs.append(
                (raw_name, full_name, description, title, read_only, should_defer, parameters)
            )

        digest = hashlib.sha256(
            json.dumps(
                {"tools": resolved_specs, "excluded": excluded},
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        if (
            self._digests.get(name) == digest
            and self._directory_intact(name)
            and self._bound_events.get(name) is disconnected
        ):
            return

        final_definitions: list[ToolDefinition] = []
        for raw_name, full_name, description, title, read_only, should_defer, parameters in resolved_specs:
            base_def = ToolDefinition(
                full_name,
                description,
                f"mcp.{name}",
                json_binding(
                    parameters,
                    self._handler(
                        session,
                        raw_name,
                        config.timeout,
                        disconnected,
                        disconnect,
                    ),
                ),
                concurrency_safe=read_only,
                title=title,
            )
            final_definitions.append(replace(base_def, deferred=True) if should_defer else base_def)

        self._cancel_grace(name)
        self._withdraw(name)
        owned: dict[str, ToolDefinition] = {}
        self.directories[name] = owned
        for definition in final_definitions:
            if definition.name in owned:
                excluded.append({"name": definition.name, "reason": "工具名称重复"})
                continue
            self.registry.add(definition)
            owned[definition.name] = definition
        self._digests[name] = digest
        self._bound_events[name] = disconnected
        deferred_count = sum(1 for item in owned.values() if item.deferred)
        self.statuses[name] = {
            **self.statuses.get(name, {}),
            "excluded_tools": excluded,
            "deferred_tools": deferred_count,
        }

    @staticmethod
    def _handler(
        session: ClientSession,
        name: str,
        timeout: float,
        disconnected: asyncio.Event,
        disconnect: Callable[[], None],
    ):
        async def call(_context: ToolContext, arguments: JsonObject) -> ToolResult:
            if disconnected.is_set():
                return ToolResult.failure("MCP 连接已断开，调用未提交", "MCPDisconnected")
            operation: asyncio.Task[CallToolResult] | None = None
            connection_lost: asyncio.Task[bool] | None = None
            try:
                if denied := _context.recheck():
                    return denied
                operation = asyncio.create_task(
                    session.call_tool(
                        name, arguments, read_timeout_seconds=timedelta(seconds=timeout)
                    )
                )
                connection_lost = asyncio.create_task(disconnected.wait())
                done, _ = await asyncio.wait(
                    (operation, connection_lost), return_when=asyncio.FIRST_COMPLETED
                )
                if operation not in done:
                    raise ConnectionError("MCP connection closed before response")
                response = await operation
                raw = JSON_OBJECT.validate_python(
                    response.model_dump(mode="json", exclude_none=True)
                )
                media: list[JsonValue] = []
                content = raw.get("content")
                if isinstance(content, list):
                    for item in content:
                        if (
                            isinstance(item, dict)
                            and item.get("type") in ("image", "audio")
                            and isinstance(item.get("data"), str)
                        ):
                            media.append(
                                {
                                    "type": item["type"],
                                    "mime_type": item.get("mimeType", ""),
                                    "base64": item.pop("data"),
                                }
                            )
                _dedupe_structured_content(raw)
                raw["media"] = media
                return ToolResult(
                    status="error" if response.isError else "ok",
                    data=raw,
                    message="MCP 工具返回错误" if response.isError else "",
                )
            except asyncio.CancelledError:
                raise
            except McpError as error:
                detail = sanitize_error_text(error.error.message)
                # -32000 也可能是服务端普通错误；是否断线由接收通道确认。
                if error.error.code in (CONNECTION_CLOSED, 408, -32001):
                    msg = f"MCP 未收到响应（JSON-RPC {error.error.code}）"
                    return ToolResult.failure(f"{msg}：{detail}" if detail else msg, "MCPTransportError")
                msg = f"MCP 调用被拒绝（JSON-RPC {error.error.code}）"
                return ToolResult.failure(
                    f"{msg}：{detail}" if detail else f"{msg}，请检查工具参数",
                    "MCPRemoteError",
                )
            except (TimeoutError, httpx.TimeoutException) as error:
                detail = sanitize_error_text(str(error))
                msg = f"MCP 调用超时（{type(error).__name__}）"
                return ToolResult.failure(f"{msg}：{detail}" if detail else msg, "MCPTimeout")
            except (
                ConnectionError,
                OSError,
                httpx.TransportError,
                anyio.EndOfStream,
                anyio.BrokenResourceError,
                anyio.ClosedResourceError,
            ) as error:
                disconnect()
                return ToolResult.failure(
                    f"MCP 连接已断开（{type(error).__name__}）",
                    "MCPError",
                )
            except Exception as error:
                detail = sanitize_error_text(str(error))
                msg = f"MCP 调用失败（{type(error).__name__}）"
                return ToolResult.failure(f"{msg}：{detail}" if detail else msg, type(error).__name__)
            finally:
                pending = [task for task in (operation, connection_lost) if task is not None]
                for task in pending:
                    if not task.done():
                        task.cancel()
                waiting: list[Awaitable[object]] = [task for task in pending]
                await asyncio.gather(*waiting, return_exceptions=True)

        return call


def _json_strictly_equal(left: JsonValue, right: JsonValue) -> bool:
    """严格比较两个 JSON 反序列化值（区分 bool、int 与 float）。"""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return len(left) == len(right) and all(
            key in right and _json_strictly_equal(value, right[key])
            for key, value in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_strictly_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def _dedupe_structured_content(raw: JsonObject) -> None:
    """剔除 content 中与 structuredContent 完全等价的兼容 JSON 文本块。"""
    if "structuredContent" not in raw:
        return
    content = raw.get("content")
    if not isinstance(content, list):
        return
    structured = raw["structuredContent"]
    remaining: list[JsonValue] = []
    removed = False
    for item in content:
        if (
            isinstance(item, dict)
            and item.keys() == {"type", "text"}
            and item.get("type") == "text"
            and isinstance(text := item.get("text"), str)
        ):
            stripped = text.strip()
            if stripped[:1] in ("{", "["):
                try:
                    parsed = cast(JsonValue, json.loads(stripped))
                except ValueError:
                    pass
                else:
                    if _json_strictly_equal(parsed, structured):
                        removed = True
                        continue
        remaining.append(item)
    if removed:
        if remaining:
            raw["content"] = remaining
        else:
            raw.pop("content", None)


def find_refs(value: JsonValue) -> list[JsonValue]:
    if isinstance(value, dict):
        return [value[key] for key in ("$ref", "$dynamicRef") if key in value] + [
            ref for child in value.values() for ref in find_refs(child)
        ]
    if isinstance(value, list):
        return [ref for child in value for ref in find_refs(child)]
    return []
