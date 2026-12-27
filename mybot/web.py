"""配置控制台和反向 WebSocket 接入，同端口提供 API、可选控制台鉴权与前端。"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path, PurePosixPath
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field, ValidationError, field_validator
from starlette.types import Scope

from .configuration import ConfigError, ConfigStore, ConflictError
from .contracts import JSON_OBJECT, ConversationScope, JsonObject, JsonValue, Model, ToolResult
from .image import CATEGORY_LABELS as IMAGE_CATEGORIES
from .image import build_tools as image_tools
from .image import preview_image
from .mcp_tools import MCPManager
from .memory import CATEGORY_LABELS as MEMORY_CATEGORIES
from .memory import MemoryCategory, MemoryService, MemoryUnavailable
from .memory import build_tools as memory_tools
from .napcat import MediaReader, NapCatError, NapCatHub, action_coverage
from .napcat import build_tools as napcat_tools
from .napcat.tools import CATEGORY_LABELS as NAPCAT_CATEGORIES
from .registry import ToolRegistry
from .runtime import AgentRuntime, SessionBusy
from .settings import validate_subagent_timeout
from .skills import CATEGORY_LABELS as SKILLS_CATEGORIES
from .skills import (
    SkillSource,
    delete_learned_skill,
    discover_skills,
    list_deleted_learned_skills_with_history,
    list_skill_versions,
    read_skill_detail_for_web,
    read_skill_version,
    rollback_learned_skill,
    save_learned_skill,
    save_learned_skill_file_for_web,
)
from .skills import build_tools as skills_tools
from .subagent import CATEGORY_LABELS as SUBAGENT_CATEGORIES
from .subagent import (
    MAX_MAX_STEPS,
    MAX_TIMEOUT_SECONDS,
    MIN_MAX_STEPS,
    MIN_TIMEOUT_SECONDS,
    SubagentBusyError,
    SubagentManager,
    SubagentNotFound,
)
from .subagent import build_tools as subagent_tools
from .timers import CATEGORY_LABELS as TIMER_CATEGORIES
from .timers import TimerManager
from .timers import build_tools as timer_tools
from .video import CATEGORY_LABELS as VIDEO_CATEGORIES
from .video import VideoProgress, preview_video
from .video import build_tools as video_tools
from .workspace import CATEGORY_LABELS as WORKSPACE_CATEGORIES
from .workspace import CleanupMode, WorkspaceService, WorkspaceUnavailable
from .workspace import build_tools as workspace_tools
from .workspace.executor import WorkspaceBusyError, WorkspaceOverloadedError
from .workspace.storage import (
    FileSortField,
    PreviewTooLargeError,
    PreviewUnsupportedError,
    SortOrder,
)

SESSION_COOKIE = "mybot_console_session"
PUBLIC_API_PATHS = frozenset(
    {"/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/logout"}
)
_WORKSPACE_FILE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


class _WebAssets(StaticFiles):
    """Vite 的构建资源带内容哈希，发布新版时地址随内容一起变更。"""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


class SaveConfig(Model):
    config: JsonObject
    sha: str


class SaveFile(Model):
    path: str
    content: str
    # None 表示只新建文件；同名文件已存在时返回冲突而不是覆盖。
    sha: str | None


class SaveMemoryEntryRequest(Model):
    scope_kind: Literal["group", "private"]
    peer_id: str = Field(min_length=1, max_length=64)
    id: str | None = Field(default=None, max_length=80)
    raw: str | None = Field(default=None, max_length=80_000)
    title: str | None = Field(default=None, max_length=160)
    category: MemoryCategory | None = None
    tags: list[str] | None = None
    source_message_ids: list[str] | None = None
    content: str | None = Field(default=None, max_length=60_000)
    sha: str | None = None


class SaveLearnedSkillRequest(Model):
    name: str = Field(min_length=1, max_length=80)
    content: str = Field(max_length=120_000)
    file: str | None = Field(default=None, max_length=256)
    sha: str | None = None
    reason: str = Field(default="", max_length=300)


class RollbackSkillRequest(Model):
    name: str = Field(min_length=1, max_length=80)
    version_id: str = Field(min_length=1, max_length=64)


class CancelTurn(Model):
    scope_key: str


class ResetSession(Model):
    scope_key: str
    # 会话正在处理时，先停止本轮再重置；否则返回冲突。
    stop: bool = False


class ResetProviderHealth(Model):
    all: bool = False
    provider: str = ""
    endpoint: str = ""
    protocol: str = ""
    model: str = ""


class Cleanup(Model):
    mode: CleanupMode
    paths: list[str] = Field(default_factory=list)
    confirmed: bool = False


class LoginRequest(Model):
    token: str = Field(min_length=1)


class CancelTimerRequest(Model):
    timer_id: str = Field(min_length=1)


class CancelSubagentRequest(Model):
    subagent_id: str = Field(min_length=1, max_length=64)
    reason: str = Field(default="", max_length=300)


class SendSubagentRequest(Model):
    subagent_id: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=6000)
    extra_steps: int | None = Field(default=None, ge=MIN_MAX_STEPS, le=MAX_MAX_STEPS)
    timeout_seconds: float | None = Field(
        default=None, ge=MIN_TIMEOUT_SECONDS, le=MAX_TIMEOUT_SECONDS
    )

    @field_validator("timeout_seconds")
    @classmethod
    def _check_timeout(cls, value: float | None) -> float | None:
        return None if value is None else validate_subagent_timeout(value)


class PreviewImageRequest(Model):
    prompt: str = Field(
        default="一只戴着草帽的橘猫，简约清新插画风格",
        min_length=1,
        max_length=500,
    )
    size: str | None = Field(default=None, min_length=1, max_length=64)
    aspect_ratio: str | None = Field(default=None, min_length=1, max_length=32)


class PreviewVideoRequest(Model):
    prompt: str = Field(
        default="一只橘猫在阳光洒满的窗台伸懒腰，镜头缓慢推进，电影质感",
        min_length=1,
        max_length=500,
    )
    aspect_ratio: str | None = Field(default=None, min_length=1, max_length=32)
    resolution: str | None = Field(default=None, min_length=1, max_length=32)
    duration: int | None = Field(default=None, ge=1, le=30)


def _parse_byte_range(header: str, total: int) -> tuple[int, int] | None:
    """解析单个 HTTP Range 字节范围（如 bytes=0-1023、bytes=0-、bytes=-512）。"""
    if total <= 0 or not header.lower().startswith("bytes="):
        return None
    spec = header[6:].strip()
    if "," in spec or "-" not in spec:
        return None
    start_str, end_str = spec.split("-", 1)
    start_str, end_str = start_str.strip(), end_str.strip()
    if not start_str and not end_str:
        return None
    try:
        if not start_str:
            suffix = int(end_str)
            if suffix <= 0:
                return None
            return max(0, total - suffix), total - 1
        start = int(start_str)
        end = total - 1 if not end_str else min(int(end_str), total - 1)
    except ValueError:
        return None
    if start < 0 or start >= total or end < start:
        return None
    return start, end


def create_app(config_path: Path, *, connect_mcp: bool = True) -> FastAPI:
    store = ConfigStore(config_path, allow_invalid=True)
    boot_id = uuid.uuid4().hex
    cookie_secret = secrets.token_bytes(32)
    started_at = time.time()
    startup = store.settings.model_copy(deep=True)
    registry = ToolRegistry(lambda: store.settings)
    registry.describe_categories(NAPCAT_CATEGORIES)
    registry.describe_categories(MEMORY_CATEGORIES)
    registry.describe_categories(IMAGE_CATEGORIES)
    registry.describe_categories(VIDEO_CATEGORIES)
    registry.describe_categories(WORKSPACE_CATEGORIES)
    registry.describe_categories(SKILLS_CATEGORIES)
    registry.describe_categories(SUBAGENT_CATEGORIES)
    registry.describe_categories(TIMER_CATEGORIES)
    hub = NapCatHub(startup.napcat)
    workspace_service = WorkspaceService(lambda: store.settings.workspace, config_root=store.root)

    def _workspace_root_if_enabled() -> Path | None:
        if not store.settings.workspace.enabled:
            return None
        try:
            return workspace_service.workspace().root
        except (WorkspaceUnavailable, OSError, ValueError):
            return None

    memory_service = MemoryService(
        lambda: store.settings,
        workspace_root_fn=_workspace_root_if_enabled,
        config_root=store.root,
    )
    runtime = AgentRuntime(store, registry, hub)
    runtime.memory = memory_service
    runtime.workspace_root_fn = _workspace_root_if_enabled
    for tool in napcat_tools(startup.napcat, on_sent=lambda msg: runtime._schedule_archive([msg])):
        registry.add(tool)
    for tool in memory_tools(memory_service):
        registry.add(tool)
    for tool in workspace_tools(workspace_service):
        registry.add(tool)
    runtime.provider_coordinator.sync_providers(store.settings.providers)
    runtime.read_workspace = workspace_service.read_file
    runtime.write_workspace = workspace_service.write_bytes
    media = MediaReader(startup.napcat)
    runtime.read_media = media.read_many
    timers = TimerManager(runtime.wake_timer)
    subagents = SubagentManager(
        lambda: store,
        registry,
        session_factory=lambda *args, **kwargs: runtime.session_factory(*args, **kwargs),
        get_napcat=hub.bot_connection,
        on_wake=runtime.wake_subagent,
        on_record=runtime.record,
        on_media=runtime.attach_generated_media,
        get_parent_session_id=runtime.session_id_for,
        get_parent_cache_session_id=runtime.cache_session_id_for,
        provider_coordinator=runtime.provider_coordinator,
        workspace_inspector=workspace_service,
        read_media=media.read_many,
        workspace_root_fn=_workspace_root_if_enabled,
    )
    runtime.subagents = subagents
    for tool in image_tools(lambda: store.settings.image, startup.napcat, reader=media):
        registry.add(tool)
    for tool in video_tools(lambda: store.settings.video, startup.napcat, reader=media):
        registry.add(tool)
    for tool in skills_tools(lambda: store, workspace_root_fn=_workspace_root_if_enabled):
        registry.add(tool)
    for tool in subagent_tools(subagents):
        registry.add(tool)
    for tool in timer_tools(timers):
        registry.add(tool)
    mcp = MCPManager(startup.mcp, registry)

    def session_signature(auth_token: str) -> str:
        return hmac.new(cookie_secret, auth_token.encode("utf-8"), hashlib.sha256).hexdigest()

    def is_authenticated(request: Request) -> bool:
        if store.auth_locked:
            return False
        expected = store.effective_auth_token()
        if not expected:
            return True
        auth_header = request.headers.get("authorization", "")
        if auth_header.startswith("Bearer ") and secrets.compare_digest(auth_header[7:], expected):
            return True
        cookie = request.cookies.get(SESSION_COOKIE, "")
        if cookie and secrets.compare_digest(cookie, session_signature(expected)):
            return True
        return False

    async def watch_config() -> None:
        invalid = False
        while True:
            await asyncio.sleep(0.5)
            try:
                changed = store.reload()
                if changed:
                    runtime.provider_coordinator.sync_providers(store.settings.providers)
                    runtime.on_config_updated()
                    subagents.schedule()
                    runtime.record("", "config", "配置已更新并生效")
                invalid = False
            except ConfigError, OSError, ValueError:
                if not invalid:
                    runtime.record(
                        "", "config", "配置文件格式有误，暂用上次有效配置", status="error"
                    )
                    invalid = True

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        watcher = asyncio.create_task(watch_config())
        runtime.start()
        if connect_mcp:
            await mcp.start()
        try:
            yield
        finally:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher
            await timers.close()
            await subagents.close()
            await runtime.close()
            await hub.close()
            await mcp.close()
            await workspace_service.close()

    app = FastAPI(title="MyBot", lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.state.store = store
    app.state.runtime = runtime
    app.state.registry = registry
    app.state.hub = hub
    app.state.workspace = workspace_service
    app.state.memory = memory_service
    app.state.timers = timers
    app.state.subagents = subagents
    app.state.shutdown = None

    @app.middleware("http")
    async def console_auth_guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.url.path
        if (
            path.startswith("/api/")
            and path not in PUBLIC_API_PATHS
            and not is_authenticated(request)
        ):
            return JSONResponse(
                {"detail": "控制台已启用访问口令，请先解锁", "auth_required": True},
                status_code=401,
            )
        return await call_next(request)

    @app.exception_handler(ConfigError)
    async def config_error(_request: Request, error: ConfigError) -> JSONResponse:
        return JSONResponse(
            {"detail": "配置无效", "issues": error.issues, "repair_path": store.path.name},
            status_code=422,
        )

    @app.exception_handler(ConflictError)
    async def conflict(_request: Request, error: ConflictError) -> JSONResponse:
        return JSONResponse({"detail": "文件已被外部修改", "sha": error.sha}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid_value(_request: Request, error: ValueError) -> JSONResponse:
        return JSONResponse(
            {"detail": "字段或响应格式无效" if isinstance(error, ValidationError) else str(error)},
            status_code=400,
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation(_request: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            {
                "detail": "请求字段无效",
                "issues": [
                    {"path": [str(part) for part in item["loc"]], "message": item["msg"]}
                    for item in error.errors()
                ],
            },
            status_code=422,
        )

    @app.exception_handler(FileNotFoundError)
    async def missing_file(_request: Request, _error: FileNotFoundError) -> JSONResponse:
        return JSONResponse({"detail": "文件不存在"}, status_code=404)

    @app.exception_handler(WorkspaceBusyError)
    async def workspace_busy(_request: Request, error: WorkspaceBusyError) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(WorkspaceOverloadedError)
    async def workspace_overloaded(
        _request: Request, error: WorkspaceOverloadedError
    ) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=429)

    @app.exception_handler(WorkspaceUnavailable)
    async def workspace_unavailable(_request: Request, error: WorkspaceUnavailable) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=503)

    @app.exception_handler(MemoryUnavailable)
    async def memory_unavailable(_request: Request, error: MemoryUnavailable) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=503)

    @app.exception_handler(httpx.HTTPError)
    async def remote_error(_request: Request, _error: httpx.HTTPError) -> JSONResponse:
        return JSONResponse({"detail": "远端服务暂不可用"}, status_code=502)

    @app.get("/api/auth/status")
    async def auth_status(request: Request) -> JsonObject:
        protected = store.auth_locked or bool(store.effective_auth_token())
        result: JsonObject = {"protected": protected, "authenticated": is_authenticated(request)}
        if store.auth_locked:
            result["locked"] = True
        return result

    @app.post("/api/auth/login")
    async def auth_login(payload: LoginRequest) -> JSONResponse:
        if store.auth_locked:
            raise HTTPException(401, "配置文件无法解析，控制台访问已锁定")
        expected = store.effective_auth_token()
        if not expected:
            return JSONResponse({"authenticated": True, "protected": False})
        if not secrets.compare_digest(payload.token, expected):
            raise HTTPException(401, "访问口令错误")
        response = JSONResponse({"authenticated": True, "protected": True})
        response.set_cookie(
            key=SESSION_COOKIE,
            value=session_signature(expected),
            httponly=True,
            samesite="lax",
            path="/",
            max_age=30 * 86_400,
        )
        return response

    @app.post("/api/auth/logout")
    async def auth_logout() -> JSONResponse:
        response = JSONResponse({"authenticated": False})
        response.delete_cookie(key=SESSION_COOKIE, path="/")
        return response

    def restart_sections() -> list[str]:
        """启动时固定下来的设置里，当前配置已改动、需要重启进程才生效的部分。"""
        current = store.settings
        sections: list[str] = []
        if (startup.server.host, startup.server.port) != (current.server.host, current.server.port):
            sections.append("server")
        for name in ("napcat", "mcp"):
            if getattr(startup, name) != getattr(current, name):
                sections.append(name)
        if workspace_service.restart_required:
            sections.append("workspace")
        # 并发信号量和活动队列长度在创建运行器时确定。
        for name in ("concurrent_conversations", "activity_limit"):
            if getattr(startup.runtime, name) != getattr(current.runtime, name):
                sections.append(f"runtime.{name}")
        return sections

    def snapshot() -> JsonObject:
        result = store.snapshot()
        sections = restart_sections()
        result["meta"] = {
            "boot_id": boot_id,
            "revision": store.revision,
            # 控制台的原文编辑与修复入口使用实际的配置文件名。
            "config_file": store.path.name,
            "restart_required": bool(sections),
            "restart_sections": [name for name in sections],
        }
        return result

    @app.get("/api/config")
    async def read_config(response: Response) -> JsonObject:
        snap = snapshot()
        expected = store.settings.server.auth_token
        if expected:
            # 修改 auth_token 保存后自动续签当前浏览器会话 Cookie，避免操作者把自己踢出控制台。
            response.set_cookie(
                key=SESSION_COOKIE,
                value=session_signature(expected),
                httponly=True,
                samesite="lax",
                path="/",
                max_age=30 * 86_400,
            )
        return snap

    @app.put("/api/config")
    async def save_config(request: SaveConfig, response: Response) -> JsonObject:
        store.save(request.config, request.sha)
        runtime.provider_coordinator.sync_providers(store.settings.providers)
        runtime.on_config_updated()
        subagents.schedule()
        snap = snapshot()
        expected = store.settings.server.auth_token
        if expected:
            response.set_cookie(
                key=SESSION_COOKIE,
                value=session_signature(expected),
                httponly=True,
                samesite="lax",
                path="/",
                max_age=30 * 86_400,
            )
        else:
            response.delete_cookie(key=SESSION_COOKIE, path="/")
        return snap

    @app.get("/api/files/list")
    async def list_files() -> JsonObject:
        files = sorted(
            str(path.relative_to(store.root)).replace("\\", "/")
            for path in store.root.rglob("*")
            if path.is_file()
            and not path.is_symlink()
            and path.suffix.lower() in (".md", ".txt", ".toml")
        )
        return {"files": [name for name in files]}

    @app.get("/api/files")
    async def read_file(path: str) -> JsonObject:
        return store.read_file(path)

    @app.put("/api/files")
    async def write_file(request: SaveFile) -> JsonObject:
        return store.save_file(request.path, request.content, request.sha)

    @app.get("/api/memory/scopes")
    async def memory_scopes() -> JsonObject:
        ok, reason = memory_service.is_available()
        if not ok:
            return {"available": False, "reason": reason, "scopes": []}
        scopes = await asyncio.to_thread(
            memory_service.list_scopes, list(store.settings.groups.keys())
        )
        return {"available": True, "reason": "", "scopes": [item for item in scopes]}

    @app.get("/api/memory/entries")
    async def memory_entries(
        scope_kind: Literal["group", "private"],
        peer_id: str = Query(min_length=1, max_length=64),
        query: str = "",
        category: str = "",
        tag: str = "",
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> JsonObject:
        tags = [tag] if tag.strip() else []
        return await asyncio.to_thread(
            memory_service.search_memories,
            scope_kind,
            peer_id,
            query=query,
            category=category or None,
            tags=tags,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/memory/entry")
    async def memory_entry(
        scope_kind: Literal["group", "private"],
        peer_id: str = Query(min_length=1, max_length=64),
        id: str = Query(min_length=1, max_length=80),
    ) -> JsonObject:
        return await asyncio.to_thread(memory_service.read_entry_for_web, scope_kind, peer_id, id)

    @app.put("/api/memory/entry")
    async def save_memory_entry(request: SaveMemoryEntryRequest) -> JsonObject:
        if request.raw is not None:
            entry_id = (request.id or "").strip()
            if not entry_id:
                raise ValueError("保存原始 Markdown 时必须提供记忆 id")
            return await asyncio.to_thread(
                memory_service.save_raw_markdown_for_web,
                request.scope_kind,
                request.peer_id,
                entry_id=entry_id,
                raw_content=request.raw,
                expected_sha=request.sha,
            )
        result = await asyncio.to_thread(
            memory_service.write_memory,
            request.scope_kind,
            request.peer_id,
            entry_id=request.id,
            title=request.title,
            content=request.content,
            category=request.category,
            tags=request.tags,
            source_message_ids=request.source_message_ids,
            author="operator",
            expected_sha=request.sha,
            require_sha=True,
            replace_source_ids=True,
        )
        saved_id = str(result["id"])
        return await asyncio.to_thread(
            memory_service.read_entry_for_web, request.scope_kind, request.peer_id, saved_id
        )

    @app.delete("/api/memory/entry")
    async def delete_memory_entry(
        scope_kind: Literal["group", "private"],
        peer_id: str = Query(min_length=1, max_length=64),
        id: str = Query(min_length=1, max_length=80),
    ) -> JsonObject:
        return await asyncio.to_thread(memory_service.delete_memory, scope_kind, peer_id, id)

    def _require_workspace_root() -> Path:
        ws_root = _workspace_root_if_enabled()
        if ws_root is None:
            raise WorkspaceUnavailable("尚未启用共享工作区，无法管理自建技能")
        return ws_root

    @app.get("/api/skills")
    async def list_all_skills() -> JsonObject:
        ws_root = _workspace_root_if_enabled()

        def _collect() -> JsonObject:
            catalog = discover_skills(store, workspace_root=ws_root)
            items: list[JsonValue] = []
            for s in catalog:
                versions = (
                    list_skill_versions(ws_root, s.name) if s.source == "learned" else []
                )
                items.append(
                    {
                        "name": s.name,
                        "source": s.source,
                        "description": s.description,
                        "path": s.relative_path,
                        "files": [f for f in s.files],
                        "updated_at": round(s.updated_at, 3),
                        "version_count": len(versions),
                    }
                )
            deleted = list_deleted_learned_skills_with_history(store, ws_root)
            return {
                "workspace_enabled": ws_root is not None,
                "skills": items,
                "deleted_learned": [d for d in deleted],
            }

        return await asyncio.to_thread(_collect)

    @app.get("/api/skills/detail")
    async def skill_detail(
        name: str = Query(min_length=1, max_length=80),
        source: SkillSource | None = None,
        file: str | None = None,
    ) -> JsonObject:
        ws_root = _workspace_root_if_enabled()
        return await asyncio.to_thread(
            read_skill_detail_for_web,
            store,
            ws_root,
            name=name,
            source=source,
            file=file,
        )

    @app.put("/api/skills/learned")
    async def save_learned_skill_api(request: SaveLearnedSkillRequest) -> JsonObject:
        ws_root = _require_workspace_root()
        sub_file = (request.file or "").strip()
        if sub_file:
            return await asyncio.to_thread(
                save_learned_skill_file_for_web,
                store,
                ws_root,
                name=request.name,
                file=sub_file,
                content=request.content,
                expected_sha=request.sha,
                reason=request.reason,
                author="operator",
            )
        await asyncio.to_thread(
            save_learned_skill,
            store,
            ws_root,
            name=request.name,
            description="",
            instructions="",
            reason=request.reason,
            author="operator",
            raw_override=request.content,
            expected_sha=request.sha,
            require_sha=True,
        )
        return await asyncio.to_thread(
            read_skill_detail_for_web,
            store,
            ws_root,
            name=request.name,
            source="learned",
        )

    @app.delete("/api/skills/learned")
    async def delete_learned_skill_api(
        name: str = Query(min_length=1, max_length=80),
        reason: str = "",
    ) -> JsonObject:
        ws_root = _require_workspace_root()
        return await asyncio.to_thread(
            delete_learned_skill,
            store,
            ws_root,
            name=name,
            reason=reason,
            author="operator",
        )

    @app.get("/api/skills/versions")
    async def skill_versions_api(name: str = Query(min_length=1, max_length=80)) -> JsonObject:
        ws_root = _require_workspace_root()
        versions = await asyncio.to_thread(list_skill_versions, ws_root, name)
        return {"name": name, "versions": [v for v in versions]}

    @app.get("/api/skills/version")
    async def skill_version_content_api(
        name: str = Query(min_length=1, max_length=80),
        version_id: str = Query(min_length=1, max_length=64),
        file: str | None = None,
    ) -> JsonObject:
        ws_root = _require_workspace_root()
        return await asyncio.to_thread(read_skill_version, ws_root, name, version_id, file=file)

    @app.post("/api/skills/rollback")
    async def rollback_skill_api(request: RollbackSkillRequest) -> JsonObject:
        ws_root = _require_workspace_root()
        return await asyncio.to_thread(
            rollback_learned_skill,
            store,
            ws_root,
            name=request.name,
            version_id=request.version_id,
            author="operator",
        )

    @app.get("/api/tools")
    async def tools(kind: Literal["group", "private"] = "group", peer_id: str = "") -> JsonObject:
        return registry.catalog(
            ConversationScope(
                bot_id=startup.napcat.expected_bot_id or "preview", kind=kind, peer_id=peer_id
            )
        )

    @app.get("/api/tools/access")
    async def tool_access() -> JsonObject:
        bot_id = startup.napcat.expected_bot_id or "preview"
        scopes: JsonObject = {
            "private": [
                name
                for name in registry.available(
                    ConversationScope(bot_id=bot_id, kind="private", peer_id="")
                )
            ]
        }
        for group_id in store.settings.groups:
            scopes[f"group:{group_id}"] = [
                name
                for name in registry.available(
                    ConversationScope(bot_id=bot_id, kind="group", peer_id=group_id)
                )
            ]
        return {"scopes": scopes}

    @app.get("/api/runtime")
    async def status() -> JsonObject:
        result = runtime.snapshot()
        result["started_at"] = started_at
        result["timers"] = timers.snapshot()
        result["subagents"] = subagents.snapshot()
        result["napcat"] = {**hub.status(), "expected_bot_id": startup.napcat.expected_bot_id}
        servers: JsonObject = {}
        for name, config in store.settings.mcp.items():
            if name in mcp.statuses:
                servers[name] = {**mcp.statuses[name], "tools": len(mcp.directories.get(name, {}))}
            else:
                # 启动后才新增或启用的服务，要到重启时才会连接。
                servers[name] = {"state": "pending_restart" if config.enabled else "disabled"}
        result["mcp"] = servers
        return result

    @app.post("/api/timers/cancel")
    async def cancel_timer(request: CancelTimerRequest) -> JsonObject:
        return {"cancelled": timers.cancel(request.timer_id)}

    @app.get("/api/subagents/detail")
    async def subagent_detail(id: str, since: int | None = None) -> JsonObject:
        detail = subagents.inspect_detail(id, since=since)
        if detail is None:
            raise HTTPException(404, "子代理不存在或已被回收")
        return detail

    @app.post("/api/subagents/cancel")
    async def cancel_subagent(request: CancelSubagentRequest) -> JsonObject:
        sub_id = request.subagent_id.strip()
        if sub_id not in subagents.records:
            raise HTTPException(404, "子代理不存在或已被回收")
        cancelled = await subagents.cancel(sub_id, reason=request.reason, source="operator")
        return {"cancelled": cancelled, "subagent_id": sub_id}

    @app.post("/api/subagents/send")
    async def send_subagent(request: SendSubagentRequest) -> JsonObject:
        try:
            return await subagents.send_message(
                request.subagent_id.strip(),
                request.message,
                source="operator",
                extra_steps=request.extra_steps,
                timeout_seconds=request.timeout_seconds,
            )
        except SubagentNotFound as error:
            raise HTTPException(404, str(error)) from None
        except SubagentBusyError as error:
            raise HTTPException(409, str(error)) from None
        except ValueError as error:
            raise HTTPException(400, str(error)) from None

    def console_bot() -> str:
        """控制台展示的机器人：优先配置的账号，否则取第一个在线连接。"""
        connected = [bot for bot, connection in hub.connections.items() if not connection.closed]
        expected = startup.napcat.expected_bot_id
        return expected if expected in connected else (connected[0] if connected else "")

    group_cache: dict[str, tuple[float, list[JsonValue]]] = {}

    @app.get("/api/napcat/groups")
    async def napcat_groups(refresh: bool = False) -> JsonObject:
        # 只读群目录，仅用于控制台显示群名称；不进入模型上下文，也不记录返回内容。
        bot_id = console_bot()
        if not bot_id:
            return {
                "available": False,
                "bot_id": "",
                "reason": "机器人尚未连接 NapCat",
                "groups": [],
            }
        cached = group_cache.get(bot_id)
        if cached and cached[0] > time.monotonic() and not refresh:
            return {"available": True, "bot_id": bot_id, "reason": "", "groups": cached[1]}
        try:
            data = await hub.bot_connection(bot_id).call(
                "get_group_list", {"no_cache": refresh}, timeout=10
            )
        except NapCatError, OSError:
            return {
                "available": False,
                "bot_id": bot_id,
                "reason": "读取群列表失败，请稍后重试",
                "groups": [],
            }
        groups: list[JsonValue] = []
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict) or not isinstance(group_id := item.get("group_id"), str):
                continue
            members, capacity = item.get("member_count"), item.get("max_member_count")
            groups.append(
                {
                    "group_id": group_id,
                    "group_name": str(item.get("group_name") or ""),
                    "member_count": members if isinstance(members, int) else None,
                    "max_member_count": capacity if isinstance(capacity, int) else None,
                }
            )
        group_cache[bot_id] = (time.monotonic() + 60, groups)
        return {"available": True, "bot_id": bot_id, "reason": "", "groups": groups}

    nickname_cache: dict[str, tuple[float, str]] = {}

    @app.get("/api/napcat/account")
    async def napcat_account() -> JsonObject:
        # 只读机器人昵称，仅用于控制台侧栏显示；读取失败时昵称留空，界面改显示 QQ 号。
        bot_id = console_bot()
        if not bot_id:
            return {"bot_id": "", "nickname": ""}
        cached = nickname_cache.get(bot_id)
        if cached and cached[0] > time.monotonic():
            return {"bot_id": bot_id, "nickname": cached[1]}
        try:
            data = await hub.bot_connection(bot_id).call("get_login_info", {}, timeout=10)
        except NapCatError, OSError:
            return {"bot_id": bot_id, "nickname": ""}
        nickname = str(data.get("nickname") or "").strip() if isinstance(data, dict) else ""
        nickname_cache[bot_id] = (time.monotonic() + 60, nickname)
        return {"bot_id": bot_id, "nickname": nickname}

    @app.get("/api/napcat/coverage")
    async def napcat_coverage() -> JsonObject:
        return action_coverage()

    @app.post("/api/runtime/cancel")
    async def cancel(request: CancelTurn) -> JsonObject:
        return {"cancelled": await runtime.cancel(request.scope_key)}

    @app.get("/api/sessions/detail")
    async def session_detail(key: str, since: int | None = None, session: str = "") -> JsonObject:
        # 只读投影内存中的可见上下文；不记录请求内容，也不写入文件。
        detail = runtime.inspect(key, since=since, session_id=session)
        if detail is None:
            raise HTTPException(404, "会话尚未建立或已被回收")
        return detail

    @app.post("/api/sessions/reset")
    async def reset_session(request: ResetSession) -> JsonObject:
        try:
            return {"session_id": await runtime.reset(request.scope_key, stop=request.stop)}
        except KeyError:
            raise HTTPException(404, "会话尚未建立或已被回收") from None
        except SessionBusy as error:
            raise HTTPException(409, str(error)) from None

    @app.post("/api/providers/health/reset")
    async def reset_provider_health(request: ResetProviderHealth) -> JsonObject:
        if not request.all and not (
            request.provider.strip()
            or request.endpoint.strip()
            or request.protocol.strip()
            or request.model.strip()
        ):
            raise HTTPException(400, "请指定要清除的模型路由，或传入 all=true 清除全部")
        cleared = runtime.reset_provider_health(
            provider="" if request.all else request.provider,
            endpoint="" if request.all else request.endpoint,
            protocol="" if request.all else request.protocol,
            model="" if request.all else request.model,
        )
        return {
            "cleared": cleared,
            "providers_health": runtime.provider_coordinator.status(),
        }

    async def attach_workspace_breakdown(result: JsonObject) -> JsonObject:
        if result.get("available"):
            with suppress(WorkspaceUnavailable, OSError, ValueError):
                ws = await asyncio.to_thread(workspace_service.workspace)
                breakdown = await asyncio.to_thread(ws.usage_breakdown, refresh_if_exec_dirty=True)
                result["breakdown"] = JSON_OBJECT.validate_python(breakdown)
                used = breakdown["user_bytes"] + breakdown["cache_bytes"] + breakdown["temp_bytes"]
                result["used_bytes"] = used
                max_bytes = result.get("max_bytes")
                if isinstance(max_bytes, int):
                    over = used > max_bytes
                    result["over_limit"] = over
                    result["reason"] = (
                        "已超出空间预算上限，新文件写入已暂停（仍允许执行命令清理文件）"
                        if over
                        else ""
                    )
        return result

    @app.get("/api/workspace/status")
    async def workspace_status() -> JsonObject:
        if store.settings.workspace.enabled:
            with suppress(WorkspaceUnavailable, OSError, ValueError):
                await asyncio.to_thread(workspace_service.prepare_sync)
                ws = await asyncio.to_thread(workspace_service.workspace)
                await asyncio.to_thread(ws.usage_breakdown, refresh_if_exec_dirty=True)
        result = await workspace_service.status()
        await attach_workspace_breakdown(result)
        if result.get("restart_required"):
            result["configuration_notice"] = "工作区目录已改动，重启服务后完全生效"
        return result

    @app.get("/api/workspace/files")
    async def workspace_files(
        path: str = "",
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1),
        sort: FileSortField = "name",
        order: SortOrder | None = None,
        include_system: bool = True,
    ) -> JsonObject:
        async with workspace_service.file_slot() as ws:
            return await asyncio.to_thread(
                ws.files,
                path,
                offset,
                limit,
                sort=sort,
                order=order,
                include_system=include_system,
            )

    @app.get("/api/workspace/file", response_model=None)
    async def workspace_file(
        path: str = Query(min_length=1),
        download: bool = False,
    ) -> Response:
        async with workspace_service.file_slot() as ws:
            if download:
                resolved, st = await asyncio.to_thread(ws.resolve_regular_file, path)
                download_name = (
                    PurePosixPath(path).name.replace("\r", "").replace("\n", "") or resolved.name
                )
                return FileResponse(
                    path=resolved,
                    media_type="application/octet-stream",
                    filename=download_name,
                    content_disposition_type="attachment",
                    stat_result=st,
                    headers=dict(_WORKSPACE_FILE_HEADERS),
                )
            try:
                preview = await asyncio.to_thread(ws.read_preview, path)
            except PreviewTooLargeError as error:
                return JSONResponse(
                    {"detail": str(error)},
                    status_code=413,
                    headers=dict(_WORKSPACE_FILE_HEADERS),
                )
            except PreviewUnsupportedError as error:
                return JSONResponse(
                    {"detail": str(error)},
                    status_code=415,
                    headers=dict(_WORKSPACE_FILE_HEADERS),
                )
        headers = {
            **_WORKSPACE_FILE_HEADERS,
            "Content-Disposition": "inline",
            "X-Workspace-Preview-Kind": preview.kind,
            "X-Workspace-Truncated": "true" if preview.truncated else "false",
            "X-Workspace-Total-Bytes": str(preview.total_bytes),
        }
        if preview.kind == "image":
            return FileResponse(
                path=preview.path,
                media_type=preview.media_type,
                stat_result=preview.stat_result,
                headers=headers,
            )
        if preview.encoding_fallback:
            headers["X-Workspace-Encoding-Fallback"] = "true"
        return Response(
            content=preview.content or b"",
            media_type=preview.media_type,
            headers=headers,
        )

    @app.post("/api/workspace/cleanup")
    async def workspace_cleanup(request: Cleanup) -> JsonObject:
        result = await workspace_service.cleanup(request.mode, request.paths, request.confirmed)
        return await attach_workspace_breakdown(result)

    @app.post("/api/workspace/cancel")
    async def workspace_cancel() -> JsonObject:
        return await workspace_service.cancel()

    model_cache: dict[str, tuple[float, object, list[str]]] = {}

    @app.get("/api/providers/{provider_id}/models")
    async def models(provider_id: str, refresh: bool = False) -> JsonObject:
        config = store.settings.providers.get(provider_id)
        if config is None:
            raise HTTPException(404, "请先保存服务商")
        fingerprint = (
            config.base_url,
            config.api_key,
            tuple(sorted(config.headers.items())),
            config.proxy,
        )
        cached = model_cache.get(provider_id)
        if cached and cached[0] > time.monotonic() and cached[1] == fingerprint and not refresh:
            return {"models": [model for model in cached[2]]}
        async with httpx.AsyncClient(
            timeout=config.timeout, proxy=config.proxy, trust_env=False
        ) as client:
            response = await client.get(
                config.endpoint_base() + "/models",
                headers=config.request_headers(),
            )
            if not response.is_success:
                raise HTTPException(502, f"模型列表接口返回 HTTP {response.status_code}")
            payload = JSON_OBJECT.validate_json(response.content)
            entries = payload.get("data")
            ids = (
                [
                    str(entry["id"])
                    for entry in entries
                    if isinstance(entry, dict) and isinstance(entry.get("id"), str)
                ]
                if isinstance(entries, list)
                else []
            )
        model_cache[provider_id] = (time.monotonic() + 30, fingerprint, ids)
        return {"models": [model for model in ids]}

    @app.get("/api/image/models")
    async def image_models(refresh: bool = False) -> JsonObject:
        config = store.settings.image
        if not config.base_url.strip():
            raise HTTPException(400, "请先保存生图接口地址")
        fingerprint = (
            config.protocol,
            config.base_url,
            config.api_key,
            tuple(sorted(config.headers.items())),
            config.proxy,
        )
        cached = model_cache.get("__image__")
        if cached and cached[0] > time.monotonic() and cached[1] == fingerprint and not refresh:
            return {"models": [model for model in cached[2]]}
        models_base = config.endpoint_base()
        if config.protocol == "dashscope":
            models_base = models_base.removesuffix(
                "/services/aigc/multimodal-generation/generation"
            )
        try:
            async with httpx.AsyncClient(
                timeout=config.timeout, proxy=config.proxy, trust_env=False
            ) as client:
                response = await client.get(
                    models_base + "/models",
                    headers=config.request_headers(),
                )
        except httpx.HTTPError as error:
            raise HTTPException(502, f"模型列表接口连接失败（{type(error).__name__}）") from None
        if not response.is_success:
            raise HTTPException(502, f"模型列表接口返回 HTTP {response.status_code}")
        try:
            payload = JSON_OBJECT.validate_json(response.content)
        except ValueError:
            raise HTTPException(502, "模型列表接口响应不是有效 JSON 对象") from None
        ids: list[str] = []
        if config.protocol == "gemini" and isinstance(raw_models := payload.get("models"), list):
            for entry in raw_models:
                if not isinstance(entry, dict):
                    continue
                raw_name = entry.get("name")
                raw_id = entry.get("id")
                if isinstance(raw_name, str) and raw_name:
                    ids.append(raw_name.removeprefix("models/"))
                elif isinstance(raw_id, str) and raw_id:
                    ids.append(raw_id)
        elif isinstance(entries := payload.get("data"), list):
            ids = [
                str(entry["id"])
                for entry in entries
                if isinstance(entry, dict) and isinstance(entry.get("id"), str)
            ]
        elif isinstance(raw_models := payload.get("models"), list):
            ids = [
                str(entry["name"]).removeprefix("models/")
                for entry in raw_models
                if isinstance(entry, dict) and isinstance(entry.get("name"), str)
            ]
        model_cache["__image__"] = (time.monotonic() + 30, fingerprint, ids)
        return {"models": [model for model in ids]}

    @app.post("/api/image/preview", response_model=None)
    async def image_preview(request: PreviewImageRequest) -> JSONResponse:
        # 按已保存的生图设置测试生成一张图，不要求先启用，不经过 QQ、不写日志或文件。
        config = store.settings.image
        if not config.endpoint_base():
            raise HTTPException(400, "请先填写有效的生图接口地址")
        if not config.model.strip():
            raise HTTPException(400, "请先选择或填写生图模型名称")
        result = await preview_image(
            config,
            request.prompt,
            size=request.size,
            aspect_ratio=request.aspect_ratio,
            napcat_settings=startup.napcat,
            reader=media,
        )
        if isinstance(result, ToolResult):
            status_code = (
                400 if result.error_type in ("InvalidConfiguration", "ValidationError") else 502
            )
            raise HTTPException(status_code, result.message)
        body: JsonObject = {
            "mime_type": result.mime_type,
            "size": len(result.content),
            "protocol": result.protocol,
            "endpoint": result.endpoint,
            "elapsed_ms": result.elapsed_ms,
            "data_url": (
                f"data:{result.mime_type};base64,{base64.b64encode(result.content).decode('ascii')}"
            ),
        }
        if result.revised_prompt:
            body["revised_prompt"] = result.revised_prompt
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    video_previews: OrderedDict[str, tuple[float, bytes, str]] = OrderedDict()
    video_preview_ttl = 600.0
    video_preview_limit = 2

    def _prune_video_previews() -> None:
        now = time.monotonic()
        for key in list(video_previews):
            if video_previews[key][0] <= now:
                video_previews.pop(key, None)
        while len(video_previews) > video_preview_limit:
            video_previews.popitem(last=False)

    @app.get("/api/video/models")
    async def video_models(refresh: bool = False) -> JsonObject:
        config = store.settings.video
        if not config.base_url.strip():
            raise HTTPException(400, "请先保存视频生成接口地址")
        fingerprint = (
            config.protocol,
            config.base_url,
            config.api_key,
            tuple(sorted(config.headers.items())),
            config.proxy,
        )
        cached = model_cache.get("__video__")
        if cached and cached[0] > time.monotonic() and cached[1] == fingerprint and not refresh:
            return {"models": [model for model in cached[2]]}
        models_base = config.endpoint_base()
        try:
            async with httpx.AsyncClient(
                timeout=min(config.timeout, 30.0), proxy=config.proxy, trust_env=False
            ) as client:
                response = await client.get(
                    models_base + "/models",
                    headers=config.request_headers(),
                )
        except httpx.HTTPError as error:
            raise HTTPException(502, f"模型列表接口连接失败（{type(error).__name__}）") from None
        if not response.is_success:
            raise HTTPException(502, f"模型列表接口返回 HTTP {response.status_code}")
        try:
            payload = JSON_OBJECT.validate_json(response.content)
        except ValueError:
            raise HTTPException(502, "模型列表接口响应不是有效 JSON 对象") from None
        ids: list[str] = []
        if isinstance(entries := payload.get("data"), list):
            dicts = [
                entry
                for entry in entries
                if isinstance(entry, dict) and isinstance(entry.get("id"), str)
            ]
            # 上游（如 Google-Flow-2api）显式标注 kind=video 时优先只展示视频模型，避免混入生图模型。
            video_only = [str(entry["id"]) for entry in dicts if entry.get("kind") == "video"]
            ids = video_only if video_only else [str(entry["id"]) for entry in dicts]
        elif isinstance(raw_models := payload.get("models"), list):
            ids = [
                str(entry["name"]).removeprefix("models/")
                for entry in raw_models
                if isinstance(entry, dict) and isinstance(entry.get("name"), str)
            ]
        model_cache["__video__"] = (time.monotonic() + 30, fingerprint, ids)
        return {"models": [model for model in ids]}

    @app.post("/api/video/preview", response_model=None)
    async def video_preview(
        request: Request, payload: PreviewVideoRequest
    ) -> StreamingResponse:
        # 按已保存的视频设置流式推送进度并生成测试视频，不要求先启用，不经 QQ、不写工作区。
        config = store.settings.video
        if not config.endpoint_base():
            raise HTTPException(400, "请先填写有效的视频生成接口地址")
        if not config.model.strip():
            raise HTTPException(400, "请先选择或填写视频生成模型名称")

        async def stream() -> AsyncIterator[str]:
            queue: asyncio.Queue[tuple[str, JsonObject] | None] = asyncio.Queue()
            cancelled = False
            started = time.monotonic()

            def on_progress(prog: VideoProgress) -> None:
                elapsed_ms = max(1, int((time.monotonic() - started) * 1000))
                event_data: JsonObject = {
                    "stage": prog.stage,
                    "status": prog.status,
                    "message": prog.message,
                    "elapsed_ms": elapsed_ms,
                }
                if prog.progress is not None:
                    event_data["progress"] = prog.progress
                if prog.job_id:
                    event_data["job_id"] = prog.job_id
                queue.put_nowait(("progress", event_data))

            async def watch_disconnect() -> None:
                nonlocal cancelled
                while not cancelled:
                    if await request.is_disconnected():
                        cancelled = True
                        return
                    await asyncio.sleep(0.5)

            async def run_job() -> None:
                try:
                    result = await preview_video(
                        config,
                        payload.prompt,
                        aspect_ratio=payload.aspect_ratio,
                        resolution=payload.resolution,
                        duration=payload.duration,
                        napcat_settings=startup.napcat,
                        reader=media,
                        cancel_check=lambda: cancelled,
                        on_progress=on_progress,
                    )
                    if isinstance(result, ToolResult):
                        if result.status != "cancelled":
                            queue.put_nowait(("error", {"detail": result.message}))
                    else:
                        _prune_video_previews()
                        preview_id = uuid.uuid4().hex[:16]
                        video_previews[preview_id] = (
                            time.monotonic() + video_preview_ttl,
                            result.content,
                            result.mime_type,
                        )
                        _prune_video_previews()
                        done_data: JsonObject = {
                            "preview_id": preview_id,
                            "video_url": f"/api/video/preview/{preview_id}",
                            "mime_type": result.mime_type,
                            "size": len(result.content),
                            "protocol": result.protocol,
                            "endpoint": result.endpoint,
                            "elapsed_ms": result.elapsed_ms,
                            "resolved_model": result.resolved_model,
                        }
                        if result.job_id:
                            done_data["job_id"] = result.job_id
                        queue.put_nowait(("done", done_data))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    queue.put_nowait(("error", {"detail": f"测试生视频发生异常：{type(exc).__name__}"}))
                finally:
                    queue.put_nowait(None)

            watcher = asyncio.create_task(watch_disconnect())
            worker = asyncio.create_task(run_job())
            try:
                while True:
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except TimeoutError:
                        if cancelled or await request.is_disconnected():
                            cancelled = True
                            break
                        yield ": keepalive\n\n"
                        continue
                    if item is None:
                        break
                    event_name, data = item
                    encoded = json.dumps(data, ensure_ascii=False)
                    yield f"event: {event_name}\ndata: {encoded}\n\n"
            finally:
                cancelled = True
                watcher.cancel()
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher
                with suppress(asyncio.CancelledError):
                    await worker

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "Content-Encoding": "identity",
            },
        )

    @app.get("/api/video/preview/{preview_id}", response_model=None)
    async def video_preview_file(preview_id: str, request: Request) -> Response:
        _prune_video_previews()
        entry = video_previews.get(preview_id)
        if entry is None:
            raise HTTPException(404, "测试视频预览不存在或已过期")
        _expires, content, mime_type = entry
        total = len(content)
        range_header = request.headers.get("range")
        if range_header:
            parsed = _parse_byte_range(range_header, total)
            if parsed is None:
                return Response(
                    status_code=416,
                    headers={"Content-Range": f"bytes */{total}", "Cache-Control": "no-store"},
                )
            start, end = parsed
            chunk = content[start : end + 1]
            return Response(
                content=chunk,
                status_code=206,
                media_type=mime_type,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{total}",
                    "Accept-Ranges": "bytes",
                    "Content-Length": str(len(chunk)),
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        return Response(
            content=content,
            media_type=mime_type,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Length": str(total),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/api/system/{operation}")
    async def power(operation: Literal["restart", "shutdown"]) -> JsonObject:
        callback = app.state.shutdown
        if callback is None:
            raise HTTPException(503, "进程入口尚未绑定电源控制")
        asyncio.get_running_loop().call_later(0.5, callback, operation == "restart")
        return {"accepted": True}

    @app.websocket("/napcat/ws")
    async def napcat_socket(websocket: WebSocket) -> None:
        # 空密钥不开放接入；避免全新配置被任意客户端注入机器人身份。
        if not startup.napcat.token:
            await websocket.close(code=1008, reason="请配置 NapCat token")
            return
        await hub.serve(websocket, runtime.receive)

    @app.get("/api/health")
    async def health() -> JsonObject:
        return {"ok": True, "boot_id": boot_id}

    distribution = Path(
        os.environ.get(
            "MYBOT_WEBUI_DIST", str(Path(__file__).resolve().parent.parent / "webui" / "dist")
        )
    ).resolve()
    assets = distribution / "assets"
    if assets.is_dir():
        app.mount("/assets", _WebAssets(directory=assets), name="assets")

    @app.get("/{route:path}", response_model=None)
    async def spa(route: str) -> FileResponse:
        if route.startswith("api/") or route.startswith("napcat/"):
            raise HTTPException(404, "接口不存在")
        requested = (distribution / route).resolve()
        if not requested.is_relative_to(distribution) or not requested.is_file():
            requested = distribution / "index.html"
            if not requested.is_file():
                raise HTTPException(404, "WebUI 尚未构建；开发时请使用 Vite")
        # 所有入口共用当前版本的资源地址，包含直接打开的 index.html 和前端深链接。
        return FileResponse(requested, headers={"Cache-Control": "no-cache"})

    return app
