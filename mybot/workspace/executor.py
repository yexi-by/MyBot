"""工作区受控本地命令执行与并发文件调度服务。"""

import asyncio
import os
import signal
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Literal, Protocol
from uuid import uuid4

from pydantic import Field

from ..contracts import JSON_OBJECT, JsonObject, Model
from ..settings import WorkspaceSettings
from .storage import (
    CleanupMode,
    Workspace,
    WorkspaceUnavailable,
    is_protected_internal,
    reject_protected_internal,
)
from .storage import (
    trim_utf8_end as _trim_utf8_end,
)
from .storage import (
    trim_utf8_start as _trim_utf8_start,
)

_STREAM_READ_BYTES = 65_536
_SPILL_FLUSH_BYTES = 262_144

_PASSTHROUGH_ENV_KEYS = (
    # 代理配置
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    # TLS / CA 证书
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    # 区域、终端、用户与 XDG 目录（不含任何凭据）
    "TZ",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "USER",
    "LOGNAME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
)


class WorkspaceBusyError(RuntimeError):
    """工作区正忙或正在清理，暂时拒绝互斥操作。"""


class WorkspaceOverloadedError(RuntimeError):
    """工作区排队或并发文件操作已满。"""


class ExecuteRequest(Model):
    command: str = Field(min_length=1, max_length=65_536)
    cwd: str = ""
    timeout: float | None = Field(default=None, gt=0, le=86_400)
    owner: str = ""
    priority: int = Field(default=0, ge=0, le=10)
    subagent_id: str = ""


def _cancelled_result() -> JsonObject:
    return {
        "status": "cancelled",
        "exit_code": None,
        "output": "",
        "stderr": "",
        "truncated": False,
    }


def _command_preview(command: str, limit: int = 240) -> str:
    compact = " ".join(command.strip().split())
    return compact if len(compact) <= limit else compact[:limit] + "…"


class HeadTailRetainer:
    """字节流头尾双端保留器：不超限时完整保留，超限时保留头尾并标明中间省略字节。"""

    def __init__(self, limit: int) -> None:
        self.limit = max(1, limit)
        self.total = 0
        self.head = bytearray()
        self.tail = bytearray()

    @property
    def truncated(self) -> bool:
        return self.total > self.limit

    def push(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.total += len(chunk)
        if len(self.head) < self.limit:
            need = self.limit - len(self.head)
            self.head.extend(chunk[:need])
        if len(chunk) >= self.limit:
            self.tail = bytearray(chunk[-self.limit :])
        else:
            overflow = len(self.tail) + len(chunk) - self.limit
            if overflow > 0:
                del self.tail[:overflow]
            self.tail.extend(chunk)

    def tail_text(self, max_bytes: int = 1500) -> str:
        if not self.tail:
            return ""
        cap = max(1, max_bytes)
        raw = bytes(self.tail[-cap:])
        if len(self.tail) > cap or self.total > len(self.tail):
            raw = _trim_utf8_start(raw)
        return _trim_utf8_end(raw).decode("utf-8", errors="replace")

    def render(self, output_path: str) -> str:
        if not self.truncated:
            return bytes(self.head).decode("utf-8", errors="replace")

        def make_notice(omitted: int) -> bytes:
            return f"\n... [中间省略 {omitted} 字节，完整输出见 {output_path}] ...\n".encode()

        max_notice = make_notice(self.total)
        if len(max_notice) + 32 > self.limit:
            return _trim_utf8_end(bytes(self.head[: self.limit])).decode("utf-8", errors="replace")
        available = self.limit - len(max_notice)
        head_budget = available // 2
        tail_budget = available - head_budget
        head_bytes = _trim_utf8_end(bytes(self.head[:head_budget]))
        tail_bytes = _trim_utf8_start(bytes(self.tail[-tail_budget:])) if tail_budget > 0 else b""
        omitted = max(0, self.total - len(head_bytes) - len(tail_bytes))
        notice = make_notice(omitted)
        return (
            head_bytes.decode("utf-8", errors="replace")
            + notice.decode("utf-8")
            + tail_bytes.decode("utf-8", errors="replace")
        )


class RunningProcess(Protocol):
    def output(self) -> AsyncIterator[bytes]: ...
    async def wait(self) -> int: ...
    async def terminate(self) -> None: ...


class ProcessSpawner(Protocol):
    async def spawn(self, command: str, cwd: Path, env: dict[str, str]) -> RunningProcess: ...


def _dedupe_path(entries: list[str], *, case_insensitive: bool) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in entries:
        item = raw.strip()
        if not item:
            continue
        key = os.path.normcase(item) if case_insensitive else item
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def build_clean_env(
    ws_root: Path,
    exec_tmp: Path,
    *,
    subagent_id: str = "",
    subagent_scratch: Path | None = None,
) -> dict[str, str]:
    """构造无服务凭据的子进程环境，同时保留工具链 PATH、代理、TLS 证书与本地化配置。"""
    home = ws_root / ".home"
    cache = ws_root / ".cache"
    venv_dir = ws_root / ".venv"
    host_path = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p.strip()]
    if os.name == "nt":
        sys_root = os.environ.get("SystemRoot", r"C:\Windows")
        path_parts = _dedupe_path(
            [
                *(([str(venv_dir / "Scripts")]) if (venv_dir / "Scripts").is_dir() else []),
                str(Path(sys.executable).parent),
                str(Path(sys.executable).resolve().parent),
                *host_path,
                rf"{sys_root}\System32",
                sys_root,
            ],
            case_insensitive=True,
        )
    else:
        path_parts = _dedupe_path(
            [
                *(([str(venv_dir / "bin")]) if (venv_dir / "bin").is_dir() else []),
                str(home / ".local/bin"),
                str(home / ".npm/bin"),
                str(Path(sys.executable).resolve().parent),
                "/usr/local/bin",
                "/usr/bin",
                "/bin",
                *host_path,
            ],
            case_insensitive=False,
        )

    env: dict[str, str] = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CACHE_HOME": str(cache),
        "UV_CACHE_DIR": str(cache / "uv"),
        "MPLCONFIGDIR": str(cache / "matplotlib"),
        "npm_config_cache": str(cache / "npm"),
        "npm_config_prefix": str(home / ".npm"),
        "TMPDIR": str(exec_tmp),
        "TMP": str(exec_tmp),
        "TEMP": str(exec_tmp),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "LANG": os.environ.get("LANG") or "C.UTF-8",
        "PATH": os.pathsep.join(path_parts),
    }
    if venv_dir.is_dir():
        env["VIRTUAL_ENV"] = str(venv_dir)
    if os.name == "nt":
        for key in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT"):
            if val := os.environ.get(key):
                env[key] = val
    for key in _PASSTHROUGH_ENV_KEYS:
        if val := os.environ.get(key):
            env[key] = val
    if subagent_id:
        env["SUBAGENT_ID"] = subagent_id
    if subagent_scratch is not None:
        env["SUBAGENT_SCRATCH"] = str(subagent_scratch)
    return env


async def _iter_stream(stream: asyncio.StreamReader | None) -> AsyncIterator[bytes]:
    if stream is None:
        return
    while True:
        chunk = await stream.read(_STREAM_READ_BYTES)
        if not chunk:
            break
        yield chunk


class _LocalProcess:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc

    def output(self) -> AsyncIterator[bytes]:
        return _iter_stream(self.proc.stdout)

    def stderr_output(self) -> AsyncIterator[bytes]:
        return _iter_stream(self.proc.stderr)

    async def wait(self) -> int:
        return await self.proc.wait()

    async def terminate(self) -> None:
        if self.proc.returncode is not None:
            return
        pid = self.proc.pid
        if os.name == "nt":
            await asyncio.to_thread(
                subprocess.run,
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
        else:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError, PermissionError:
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass
        try:
            await asyncio.wait_for(self.proc.wait(), timeout=3.0)
        except TimeoutError:
            pass


class LocalSpawner:
    async def spawn(self, command: str, cwd: Path, env: dict[str, str]) -> RunningProcess:
        if os.name == "nt":
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                "/bin/bash",
                "--noprofile",
                "--norc",
                "-c",
                command,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        return _LocalProcess(proc)


class _SpillSink:
    """缓冲溢写器：仅在超限时懒创建日志文件，按 256 KB 批量落盘减少线程池调度。"""

    def __init__(self, ws: Workspace, output_path: str, retainer: HeadTailRetainer) -> None:
        self.ws = ws
        self.output_path = output_path
        self.retainer = retainer
        self.spilled = False
        self.complete = False
        self._file: BinaryIO | None = None
        self._pending = bytearray()

    async def consume(self, stream: AsyncIterator[bytes]) -> None:
        async for chunk in stream:
            if not chunk:
                continue
            if not self.spilled and self.retainer.total + len(chunk) > self.retainer.limit:
                self._pending.extend(self.retainer.head)
                self.spilled = True
            if self.spilled:
                self._pending.extend(chunk)
                if len(self._pending) >= _SPILL_FLUSH_BYTES:
                    await self.flush()
            self.retainer.push(chunk)
        if self.spilled and self._pending:
            await self.flush()
        self.complete = True

    async def flush(self) -> None:
        if not self._pending:
            return
        data = bytes(self._pending)
        self._pending.clear()

        def _write_batch() -> None:
            if self._file is None:
                self._file = self.ws.open_exclusive_binary(self.output_path)
            self._file.write(data)

        await asyncio.to_thread(_write_batch)

    async def close(self) -> None:
        if self.spilled and self._pending:
            await self.flush()
        if self._file is not None:
            fh = self._file
            self._file = None
            await asyncio.to_thread(fh.close)


@dataclass
class _ExecutionEntry:
    execution_id: str
    owner: str | None
    priority: int
    seq: int
    command_preview: str
    cwd: str
    enqueued_at: float
    state: Literal["queued", "running"] = "queued"
    started_at: float = 0.0
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    retainer: HeadTailRetainer | None = None
    stderr_retainer: HeadTailRetainer | None = None
    process: RunningProcess | None = None


class WorkspaceService:
    def __init__(
        self,
        get_settings: Callable[[], WorkspaceSettings],
        *,
        config_root: Path | None = None,
        spawner: ProcessSpawner | None = None,
    ) -> None:
        self.get_settings = get_settings
        self.config_root = config_root.resolve() if config_root is not None else None
        self.spawner: ProcessSpawner = spawner or LocalSpawner()
        self.startup_root = get_settings().root
        self._entries: dict[str, _ExecutionEntry] = {}
        self._wait_seq = 0
        self._cond = asyncio.Condition()
        self.active_file_ops = 0
        self.cleaning = False
        self._workspace: Workspace | None = None
        self._prepared_root: Path | None = None

    @property
    def waiting(self) -> dict[str, _ExecutionEntry]:
        return {k: v for k, v in self._entries.items() if v.state == "queued"}

    @property
    def active(self) -> dict[str, _ExecutionEntry]:
        return {k: v for k, v in self._entries.items() if v.state == "running"}

    def _resolve_root(self, raw_root: str) -> Path:
        candidate = Path(raw_root.strip() or "./workspace")
        if not candidate.is_absolute() and self.config_root is not None:
            candidate = self.config_root.parent / candidate
        return candidate.resolve()

    def workspace(self) -> Workspace:
        settings = self.get_settings()
        resolved = self._resolve_root(settings.root)
        if self._workspace is None or self._workspace.root != resolved:
            ws = Workspace(resolved)
            ws.ensure_distinct_from(self.config_root)
            self._workspace = ws
        else:
            self._workspace.ensure_distinct_from(self.config_root)
        return self._workspace

    def prepare_sync(self) -> None:
        settings = self.get_settings()
        if not settings.enabled:
            return
        ws = self.workspace()
        if self._prepared_root != ws.root:
            ws.prepare(clean_stale_exec_tmp=True)
            self._prepared_root = ws.root

    @property
    def execution_id(self) -> str | None:
        for entry in self._entries.values():
            if entry.state == "running":
                return entry.execution_id
        return None

    @property
    def is_busy(self) -> bool:
        return any(entry.state == "running" for entry in self._entries.values())

    @property
    def restart_required(self) -> bool:
        return self.startup_root != self.get_settings().root

    async def status(self) -> JsonObject:
        settings = self.get_settings()
        applied = JSON_OBJECT.validate_python(settings.model_dump(mode="json"))
        active_count = sum(1 for e in self._entries.values() if e.state == "running")
        queued_count = sum(1 for e in self._entries.values() if e.state == "queued")
        base: JsonObject = {
            "max_bytes": settings.max_bytes,
            "busy": active_count > 0,
            "active_count": active_count,
            "execution_id": self.execution_id,
            "queued": queued_count,
            "restart_required": self.restart_required,
            "applied_settings": applied,
        }
        if not settings.enabled:
            return {
                "enabled": False,
                "available": False,
                "reason": "尚未启用共享工作区",
                "root": settings.root,
                "used_bytes": None,
                **base,
            }
        try:
            ws = await asyncio.to_thread(self._prepared_workspace)
            used = await asyncio.to_thread(ws.used_bytes, refresh_if_exec_dirty=True)
            over = used > settings.max_bytes
            return {
                "enabled": True,
                "available": True,
                "over_limit": over,
                "reason": (
                    "已超出空间预算上限，新文件写入已暂停（仍允许执行命令清理文件）" if over else ""
                ),
                "root": str(ws.root),
                "used_bytes": used,
                **base,
            }
        except (WorkspaceUnavailable, OSError, ValueError) as error:
            return {
                "enabled": True,
                "available": False,
                "reason": str(error)
                if isinstance(error, WorkspaceUnavailable)
                else f"工作区目录不可用（{type(error).__name__}）",
                "root": settings.root,
                "used_bytes": None,
                **base,
            }

    def _prepared_workspace(self) -> Workspace:
        ws = self.workspace()
        if self._prepared_root != ws.root or not ws.root.exists():
            ws.prepare(clean_stale_exec_tmp=self._prepared_root is None)
            self._prepared_root = ws.root
        return ws

    def ensure_idle(self) -> None:
        if self._entries or self.active_file_ops > 0 or self.cleaning:
            raise WorkspaceBusyError("共享工作区正在执行命令或处理文件，请先停止执行")

    @asynccontextmanager
    async def file_slot(self) -> AsyncIterator[Workspace]:
        if self.cleaning:
            raise WorkspaceBusyError("共享工作区正在清理文件，请稍后重试")
        settings = self.get_settings()
        if self.active_file_ops >= settings.max_pending_operations:
            raise WorkspaceOverloadedError("工作区并发文件操作已满，请稍后重试")
        self.active_file_ops += 1
        try:
            ws = await asyncio.to_thread(self._prepared_workspace)
            yield ws
        finally:
            self.active_file_ops -= 1

    def _has_capacity(self, priority: int) -> bool:
        limit = max(1, self.get_settings().concurrent_executions)
        running = [e for e in self._entries.values() if e.state == "running"]
        if len(running) < limit:
            return True
        # 多子代理占满工作区并发槽位时，为主会话交互命令保留 1 个前景优先槽位防止饿死。
        return priority == 0 and limit >= 2 and all(e.priority > 0 for e in running)

    def _can_grant(self, entry: _ExecutionEntry) -> bool:
        if not self._has_capacity(entry.priority):
            return False
        rank = (entry.priority, entry.seq)
        return not any(
            other is not entry
            and other.state == "queued"
            and not other.cancel_event.is_set()
            and (other.priority, other.seq) < rank
            for other in self._entries.values()
        )

    @asynccontextmanager
    async def operation_slot(
        self,
        owner: str | None,
        *,
        priority: int = 0,
        command_preview: str = "",
        cwd: str = "",
    ) -> AsyncIterator[_ExecutionEntry | None]:
        async with self._cond:
            if self.cleaning:
                raise WorkspaceBusyError("共享工作区正在清理文件，请稍后重试")
            settings = self.get_settings()
            self._wait_seq += 1
            entry = _ExecutionEntry(
                execution_id=uuid4().hex,
                owner=owner,
                priority=priority,
                seq=self._wait_seq,
                command_preview=command_preview,
                cwd=cwd,
                enqueued_at=time.time(),
            )
            queued_count = sum(1 for e in self._entries.values() if e.state == "queued")
            if not self._can_grant(entry) and queued_count >= settings.max_pending_operations:
                raise WorkspaceOverloadedError(
                    "工作区等待队列已满，请稍后重试或调整 max_pending_operations"
                )
            self._entries[entry.execution_id] = entry
            try:
                while (
                    not entry.cancel_event.is_set()
                    and not self.cleaning
                    and not self._can_grant(entry)
                ):
                    await self._cond.wait()
                if entry.cancel_event.is_set():
                    self._entries.pop(entry.execution_id, None)
                    self._cond.notify_all()
                    entry_to_yield: _ExecutionEntry | None = None
                elif self.cleaning:
                    raise WorkspaceBusyError("共享工作区正在清理文件，请稍后重试")
                else:
                    entry.state = "running"
                    entry.started_at = time.time()
                    entry_to_yield = entry
            except BaseException:
                self._entries.pop(entry.execution_id, None)
                self._cond.notify_all()
                raise

        if entry_to_yield is None:
            yield None
            return
        try:
            yield entry_to_yield
        finally:
            async with self._cond:
                self._entries.pop(entry.execution_id, None)
                self._cond.notify_all()

    def inspect_active(self, owner: str = "", *, tail_bytes: int = 1500) -> list[JsonObject]:
        """只读返回运行中或排队中的命令预览、耗时与实时输出尾部片段。"""
        now = time.time()
        items: list[tuple[int, float, JsonObject]] = []
        for entry in list(self._entries.values()):
            if entry.cancel_event.is_set():
                continue
            if entry.state == "running" and not entry.command_preview:
                continue
            if owner and entry.owner != owner:
                continue
            ts = entry.started_at if entry.state == "running" else entry.enqueued_at
            retainer = entry.retainer
            stderr_ret = entry.stderr_retainer
            out_bytes = (retainer.total if retainer else 0) + (
                stderr_ret.total if stderr_ret else 0
            )
            tail = retainer.tail_text(tail_bytes) if retainer and retainer.total > 0 else ""
            if not tail and stderr_ret is not None and stderr_ret.total > 0:
                tail = stderr_ret.tail_text(tail_bytes)
            items.append(
                (
                    0 if entry.state == "running" else 1,
                    ts,
                    {
                        "execution_id": entry.execution_id,
                        "owner": entry.owner or "",
                        "command_preview": entry.command_preview,
                        "cwd": entry.cwd,
                        "started_at": ts,
                        "elapsed_seconds": round(max(0.0, now - ts), 1),
                        "output_bytes": out_bytes,
                        "output_tail": tail,
                        "state": entry.state,
                    },
                )
            )
        items.sort(key=lambda pair: (pair[0], pair[1]))
        return [item for _, _, item in items]

    async def cancel(self, owner: str = "") -> JsonObject:
        queued = 0
        running = False
        async with self._cond:
            for entry in list(self._entries.values()):
                if entry.owner is None or (owner and owner != entry.owner):
                    continue
                if entry.state == "queued":
                    if not entry.cancel_event.is_set():
                        entry.cancel_event.set()
                        queued += 1
                else:
                    entry.cancel_event.set()
                    running = True
            self._cond.notify_all()
        return {"cancelled": running or queued > 0, "queued_cancelled": queued}

    async def close(self) -> None:
        await self.cancel()
        for entry in list(self._entries.values()):
            if entry.process is not None:
                await entry.process.terminate()

    async def files(self, path: str = "", offset: int = 0, limit: int = 100) -> JsonObject:
        async with self.file_slot() as ws:
            return await asyncio.to_thread(ws.files, path, offset, limit)

    async def search(
        self,
        query: str = "",
        *,
        path: str = "",
        glob: str = "*",
        regex: bool = False,
        case_sensitive: bool = False,
        include_hidden: bool = False,
        max_results: int = 100,
    ) -> JsonObject:
        async with self.file_slot() as ws:
            return await asyncio.to_thread(
                ws.search,
                query,
                relative=path,
                glob_pattern=glob,
                regex=regex,
                case_sensitive=case_sensitive,
                include_hidden=include_hidden,
                max_results=max_results,
            )

    async def read_text(
        self,
        path: str,
        offset: int = 0,
        limit: int = 65_536,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> JsonObject:
        settings = self.get_settings()
        capped = min(limit, settings.transfer_max_bytes)
        async with self.file_slot() as ws:
            return await asyncio.to_thread(
                ws.read_text, path, offset, capped, start_line=start_line, end_line=end_line
            )

    async def read_file(self, path: str) -> bytes:
        settings = self.get_settings()
        async with self.file_slot() as ws:
            return await asyncio.to_thread(ws.read, path, settings.transfer_max_bytes)

    async def read_media(self, path: str) -> JsonObject:
        settings = self.get_settings()
        async with self.file_slot() as ws:
            return await asyncio.to_thread(ws.read_media, path, settings.transfer_max_bytes)

    async def write_file(
        self,
        path: str,
        content: str,
        *,
        overwrite: bool = False,
        append: bool = False,
    ) -> JsonObject:
        settings = self.get_settings()
        encoded = content.encode("utf-8")
        if len(encoded) > settings.transfer_max_bytes:
            raise ValueError("写入内容超过单次文件传输预算")
        async with self.file_slot() as ws:
            await asyncio.to_thread(ws.check_capacity, settings.max_bytes, len(encoded))
            await asyncio.to_thread(ws.write, path, encoded, overwrite=overwrite, append=append)
            return {"path": path, "bytes": len(encoded)}

    async def write_bytes(self, path: str, content: bytes, *, overwrite: bool = False) -> None:
        settings = self.get_settings()
        if len(content) > settings.transfer_max_bytes:
            raise ValueError("写入文件超过单次传输预算")
        async with self.file_slot() as ws:
            await asyncio.to_thread(ws.check_capacity, settings.max_bytes, len(content))
            await asyncio.to_thread(ws.write, path, content, overwrite=overwrite)

    async def edit_file(
        self,
        path: str,
        old_string: str,
        new_string: str,
        *,
        replace_all: bool = False,
    ) -> JsonObject:
        settings = self.get_settings()
        async with self.file_slot() as ws:
            await asyncio.to_thread(
                ws.check_capacity,
                settings.max_bytes,
                max(0, len(new_string.encode("utf-8")) - len(old_string.encode("utf-8"))),
            )
            return await asyncio.to_thread(
                ws.edit_text,
                path,
                old_string,
                new_string,
                replace_all=replace_all,
                max_bytes=settings.transfer_max_bytes,
            )

    async def delete_path(self, path: str, *, recursive: bool = False) -> JsonObject:
        async with self.file_slot() as ws:
            return await asyncio.to_thread(ws.delete, path, recursive=recursive)

    async def path_exists(self, path: str) -> bool:
        async with self.file_slot() as ws:
            return await asyncio.to_thread(lambda: ws.path(path).exists())

    async def cleanup(
        self, mode: CleanupMode, paths: list[str], confirmed: bool = False
    ) -> JsonObject:
        if not confirmed:
            raise ValueError("清理前必须确认影响范围")
        self.ensure_idle()
        self.cleaning = True
        try:
            ws = await asyncio.to_thread(self._prepared_workspace)
            removed = await asyncio.to_thread(ws.cleanup, mode, paths)
        finally:
            self.cleaning = False
            async with self._cond:
                self._cond.notify_all()
        return JSON_OBJECT.validate_python({"removed": removed, **await self.status()})

    async def execute(self, request: ExecuteRequest) -> JsonObject:
        preview = _command_preview(request.command)
        async with self.operation_slot(
            request.owner,
            priority=request.priority,
            command_preview=preview,
            cwd=request.cwd,
        ) as entry:
            if entry is None:
                return _cancelled_result()
            cancel_event = entry.cancel_event
            settings = self.get_settings()
            if not settings.enabled:
                raise WorkspaceUnavailable("尚未启用共享工作区")
            ws = await asyncio.to_thread(self._prepared_workspace)
            cached_used = ws.cached_used_bytes()
            quota_warning = ""
            if cached_used is not None and cached_used > settings.max_bytes:
                quota_warning = (
                    f"工作区当前占用（{cached_used} 字节）已超出空间预算上限"
                    f"（{settings.max_bytes} 字节），新文件写入已暂停；请及时清理无用文件。"
                )
            if cancel_event.is_set():
                return _cancelled_result()
            reject_protected_internal(request.cwd)
            cwd = ws.path(request.cwd, allow_root=True)
            resolved_cwd = cwd.resolve()
            if resolved_cwd != ws.root and is_protected_internal(
                resolved_cwd.relative_to(ws.root).as_posix()
            ):
                raise ValueError("长期记忆与技能快照内部目录受保护，不能作为命令执行目录")
            if not cwd.is_dir():
                raise ValueError("执行目录不存在")

            execution_id = entry.execution_id
            stdout_retainer = HeadTailRetainer(settings.output_limit)
            stderr_retainer = HeadTailRetainer(settings.output_limit)
            entry.retainer = stdout_retainer
            entry.stderr_retainer = stderr_retainer
            output_path = f".outputs/{execution_id}.log"
            stderr_path = f".outputs/{execution_id}.stderr.log"
            stdout_sink = _SpillSink(ws, output_path, stdout_retainer)
            stderr_sink = _SpillSink(ws, stderr_path, stderr_retainer)
            status, exit_code = "ok", -1
            timeout = min(request.timeout or settings.command_timeout, settings.command_timeout)
            deadline = asyncio.get_running_loop().time() + timeout
            exec_tmp = await asyncio.to_thread(ws.create_exec_tmp, execution_id)
            subagent_scratch = (
                await asyncio.to_thread(ws.ensure_subagent_scratch, request.subagent_id)
                if request.subagent_id
                else None
            )

            try:
                if cancel_event.is_set():
                    return _cancelled_result()
                env = build_clean_env(
                    ws.root,
                    exec_tmp,
                    subagent_id=request.subagent_id,
                    subagent_scratch=subagent_scratch,
                )
                proc = await self.spawner.spawn(request.command, cwd, env)
                entry.process = proc

                async def drain_all() -> None:
                    stderr_fn = getattr(proc, "stderr_output", None)
                    if callable(stderr_fn):
                        stderr_iter = stderr_fn()
                        await asyncio.gather(
                            stdout_sink.consume(proc.output()),
                            stderr_sink.consume(stderr_iter),  # type: ignore[arg-type]
                        )
                    else:
                        stderr_sink.complete = True
                        await stdout_sink.consume(proc.output())

                log_task = asyncio.create_task(drain_all())
                wait_task = asyncio.create_task(proc.wait())
                cancel_task = asyncio.create_task(cancel_event.wait())
                try:
                    async with asyncio.timeout_at(deadline):
                        done, _ = await asyncio.wait(
                            {wait_task, cancel_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if cancel_task in done:
                            status = "cancelled"
                            await proc.terminate()
                        else:
                            exit_code = await wait_task
                            if exit_code != 0:
                                status = "error"
                except TimeoutError:
                    status = "timeout"
                    await proc.terminate()
                finally:
                    cancel_task.cancel()
                    wait_task.cancel()
                    await asyncio.gather(wait_task, cancel_task, return_exceptions=True)

                if status in ("ok", "error"):
                    remaining = max(0.05, deadline - asyncio.get_running_loop().time())
                    cancel_drain = asyncio.create_task(cancel_event.wait())
                    try:
                        async with asyncio.timeout(remaining):
                            done_drain, _ = await asyncio.wait(
                                {log_task, cancel_drain},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if cancel_drain in done_drain and not log_task.done():
                                status = "cancelled"
                                await proc.terminate()
                                log_task.cancel()
                            else:
                                await log_task
                    except TimeoutError:
                        log_task.cancel()
                    finally:
                        cancel_drain.cancel()
                        await asyncio.gather(log_task, cancel_drain, return_exceptions=True)
                else:
                    log_task.cancel()
                    await asyncio.gather(log_task, return_exceptions=True)
            except asyncio.CancelledError:
                if entry.process is not None:
                    await entry.process.terminate()
                raise
            finally:
                await stdout_sink.close()
                await stderr_sink.close()
                if entry.process is not None:
                    await entry.process.terminate()
                await asyncio.to_thread(ws.remove_exec_tmp, execution_id)
                if stdout_sink.spilled or stderr_sink.spilled:
                    await asyncio.to_thread(ws.prune_outputs)
                ws.mark_exec_dirty()

            result: JsonObject = {
                "status": status,
                "exit_code": exit_code if status in ("ok", "error") else None,
                "output": stdout_retainer.render(output_path),
                "stderr": stderr_retainer.render(stderr_path),
                "truncated": stdout_retainer.truncated or stderr_retainer.truncated,
                "output_complete": stdout_sink.complete and stderr_sink.complete,
                "output_path": output_path if stdout_sink.spilled else None,
            }
            if stderr_sink.spilled:
                result["stderr_path"] = stderr_path
            if quota_warning:
                result["warning"] = quota_warning
            return result
