"""多协议视频生成工具；独立连接配置，支持异步任务、Chat 流式与 OpenAI Videos 协议。"""

import asyncio
import base64
import binascii
import inspect
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import httpx
from pydantic import Field, model_validator

from .contracts import (
    JSON_OBJECT,
    GeneratedMedia,
    JsonObject,
    JsonValue,
    Model,
    ToolContext,
    ToolDefinition,
    ToolResult,
    model_binding,
    remember_generated,
)
from .media_refs import (
    VideoReferenceImage,
    VideoReferenceRole,
    collect_secrets,
    encode_data_url,
    is_permanent_media_error,
    load_reference_image,
    media_error_metadata,
    parse_error_response,
    sanitize_media_error,
)
from .napcat.media import MediaReader, detect_video_format
from .providers import retry_after_seconds, retry_delay
from .settings import NapCatSettings, VideoProtocol, VideoSettings

CATEGORY_LABELS = {"video": "生成视频"}

VideoMode = Literal["auto", "text", "start_image", "start_end", "references", "extend"]
CancelCheck = Callable[[], bool]
ProgressCallback = Callable[["VideoProgress"], Awaitable[None] | None]

_SAFE_PATH_ID = re.compile(r"^[A-Za-z0-9._:@-]+$")
_DIMENSIONS = re.compile(r"^(\d{2,5})\s*[xX*×]\s*(\d{2,5})$")
_DATA_VIDEO_URL = re.compile(
    r"^data:video/[A-Za-z0-9.+-]+(?:;[^,]*)?;base64,(.+)$", re.I | re.S
)
_INLINE_DATA_VIDEO = re.compile(
    r"data:video/[A-Za-z0-9.+-]+(?:;[^,\s)]*)?;base64,[A-Za-z0-9+/=]+", re.I
)
_HTML_VIDEO_SRC = re.compile(
    r"<(?:video|source)\b[^>]*?\bsrc=[\"']([^\"']+)[\"']", re.I
)
_MARKDOWN_MEDIA_URL = re.compile(
    r"!?\[[^\]]*\]\(\s*(https?://[^\s)]+|/media/[^\s)]+|data:video/[^\s)]+)\s*\)",
    re.I,
)
_BARE_HTTP_URL = re.compile(r"https?://[^\s<>'\"`)\]]+", re.I)
_BARE_RELATIVE_MEDIA = re.compile(r"(?<![A-Za-z0-9_.-])(/media/[A-Za-z0-9._~/%-]+)")
_PROGRESS_TAG = re.compile(r"\[(\d{1,3})%\s*([^\]]*)\]\s*(.*)")

_MAX_POLL_TRANSIENT_ERRORS = 5
_CANCEL_SLICE_SECONDS = 0.25
_MAX_DOWNLOAD_REDIRECTS = 10
_MAX_SSE_ERROR_BODY = 65_536

_OPTIONAL_PARAM_NAMES = (
    "mode",
    "aspect_ratio",
    "resolution",
    "size",
    "duration",
    "source_video_id",
    "seed",
)
_ROLE_RANK: dict[VideoReferenceRole | None, int] = {
    "start_frame": 0,
    "end_frame": 1,
    "reference": 2,
    None: 2,
}


@dataclass(frozen=True)
class VideoProgress:
    stage: str
    progress: int | None
    message: str
    status: str = "running"
    job_id: str | None = None


@dataclass(frozen=True)
class VideoPreviewResult:
    content: bytes
    mime_type: str
    protocol: VideoProtocol
    endpoint: str
    elapsed_ms: int
    resolved_model: str
    job_id: str | None = None
    upstream_media_id: str | None = None


@dataclass(frozen=True)
class _LoadedReference:
    content: bytes
    mime: str
    ext: str
    role: VideoReferenceRole | None = None


@dataclass(frozen=True)
class _VideoOutcome:
    url: str | None = None
    b64: str | None = None
    resolved_model: str = ""
    job_id: str | None = None
    upstream_media_id: str | None = None
    warnings: tuple[str, ...] = ()
    auth_download: bool = False


class _VideoRequestError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        retry_after: float | None = None,
        cancelled: bool = False,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after
        self.cancelled = cancelled


class _VideoDeniedError(RuntimeError):
    def __init__(self, result: ToolResult) -> None:
        super().__init__(result.message)
        self.result = result


def protocol_endpoint_label(
    protocol: VideoProtocol, *, has_source_video: bool = False
) -> str:
    """返回不含密钥与动态输入的协议端点模板，用于错误诊断与控制台提示。"""
    if protocol == "flow_jobs":
        return "/jobs"
    if protocol == "chat_completions":
        return "/chat/completions"
    return "/videos/{id}/remix" if has_source_video else "/videos"


def _validate_path_id(raw: str, label: str) -> str:
    cleaned = raw.strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _SAFE_PATH_ID.fullmatch(cleaned)
    ):
        raise _VideoRequestError(f"{label}包含非法字符", retryable=False)
    return cleaned


def _order_references(refs: Sequence[_LoadedReference]) -> list[_LoadedReference]:
    indexed = list(enumerate(refs))
    indexed.sort(key=lambda pair: (_ROLE_RANK.get(pair[1].role, 2), pair[0]))
    return [item for _, item in indexed]


def _normalize_origin(raw: str) -> tuple[str, str, int] | None:
    parsed = urlsplit(raw.strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return scheme, parsed.hostname.lower(), port


def _is_same_origin(url: str, origin: str) -> bool:
    left = _normalize_origin(url)
    right = _normalize_origin(origin)
    return left is not None and left == right


def _resolve_media_url(raw_url: str, config: VideoSettings) -> str:
    cleaned = raw_url.strip()
    if cleaned.lower().startswith(("http://", "https://", "data:")):
        return cleaned
    origin = config.origin_base()
    if not origin:
        raise _VideoRequestError("视频接口返回相对路径但未配置有效 base_url", retryable=False)
    return urljoin(origin + "/", cleaned)


def _strip_url_punctuation(url: str) -> str:
    return url.rstrip(".,;!?)'\"]>}`")


def _extract_video_urls_from_text(text: str) -> list[str]:
    found: list[str] = []

    def add(candidate: str) -> None:
        cleaned = _strip_url_punctuation(candidate.strip())
        if cleaned and cleaned not in found:
            found.append(cleaned)

    for pattern in (_HTML_VIDEO_SRC, _MARKDOWN_MEDIA_URL):
        for match in pattern.finditer(text):
            add(match.group(1))
    if found:
        return found
    for match in _INLINE_DATA_VIDEO.finditer(text):
        add(match.group(0))
    if found:
        return found
    for match in _BARE_HTTP_URL.finditer(text):
        add(match.group(0))
    for match in _BARE_RELATIVE_MEDIA.finditer(text):
        add(match.group(1))
    return found


def _extract_video_url_from_entry(entry: JsonValue) -> str | None:
    if isinstance(entry, str) and entry.strip():
        return entry.strip()
    if not isinstance(entry, dict):
        return None
    for key in ("video_url", "download_url", "media_url", "url", "file_uri", "fileUri"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict) and isinstance(nested := val.get("url"), str) and nested.strip():
            return nested.strip()
    return None


def _decode_base64_video(raw_b64: str, max_bytes: int) -> bytes:
    compact = re.sub(r"\s+", "", raw_b64)
    if not compact:
        raise ValueError("视频接口返回的视频数据为空")
    if len(compact) > max_bytes * 4 // 3 + 16:
        raise ValueError("生成的视频超过媒体大小上限")
    try:
        return base64.b64decode(compact, validate=True)
    except ValueError, binascii.Error:
        raise ValueError("视频接口返回的 Base64 视频数据无效") from None


def _parse_data_url_b64(source: str) -> str:
    matched = _DATA_VIDEO_URL.match(source.strip())
    if matched is None:
        raise ValueError("视频接口返回的视频 data URL 格式无效")
    return matched.group(1)


def _resolve_openai_video_size(request: GenerateVideoInput) -> str | None:
    if request.size is not None:
        raw_size = request.size.strip()
        if dims := _DIMENSIONS.match(raw_size):
            return f"{dims.group(1)}x{dims.group(2)}"
        return raw_size or None
    ratio = (request.aspect_ratio or "").strip().lower()
    res = (request.resolution or "").strip().lower()
    if not ratio and not res:
        return None
    high_res = any(tag in res for tag in ("1080", "4k", "2k", "high", "hd", "pro"))
    is_portrait = "portrait" in ratio or ratio in ("9:16", "3:4", "2:3")
    if is_portrait:
        return "1024x1792" if high_res else "720x1280"
    if "landscape" in ratio or ratio in ("16:9", "4:3", "3:2") or high_res:
        return "1792x1024" if high_res else "1280x720"
    return None


def _ignored_parameters(
    protocol: VideoProtocol, request: GenerateVideoInput, *, has_source_video: bool
) -> list[str]:
    """返回用户显式传入、但当前视频协议未消费的参数名列表。"""
    if protocol in ("flow_jobs", "chat_completions"):
        return []
    if has_source_video:
        supported = {"mode", "source_video_id"}
    else:
        supported = {"duration", "size"}
        if _resolve_openai_video_size(request) is not None:
            supported.update({"aspect_ratio", "resolution"})
    return [
        name
        for name in _OPTIONAL_PARAM_NAMES
        if getattr(request, name) is not None
        and not (name == "mode" and request.mode == "auto")
        and name not in supported
    ]


class GenerateVideoInput(Model):
    prompt: str = Field(min_length=1, description="视频画面、动作、运镜描述或续写引导指令")
    images: list[VideoReferenceImage] = Field(
        default_factory=list,
        max_length=8,
        description=(
            "可选参考图列表；为空时文生视频，非空时作首帧、首尾帧或主体参考"
            "（支持消息图片、QQ/群头像、公网图片 URL、工作区图片或 generated_id，可用 role 标注 start_frame/end_frame/reference）"
        ),
    )
    mode: VideoMode | None = Field(
        default=None,
        description="可选生成模式：text、start_image、start_end、references、extend 或 auto；省略时由接口按参考图自动推断",
    )
    aspect_ratio: str | None = Field(
        default=None,
        min_length=1,
        description="画面比例，如 16:9、9:16、landscape、portrait；省略时由接口默认",
    )
    resolution: str | None = Field(
        default=None,
        min_length=1,
        description="视频清晰度档位，如 720p、1080p、4k；省略时由接口默认",
    )
    size: str | None = Field(
        default=None,
        min_length=1,
        description="显式像素尺寸，如 1280x720、720x1280（常用于 openai_videos）；省略时由接口默认或按比例推导",
    )
    duration: int | None = Field(
        default=None,
        ge=1,
        le=30,
        description="视频时长（秒），如 4、6、8 或 3～15；省略时由接口默认",
    )
    source_video_id: str | None = Field(
        default=None,
        min_length=1,
        description="可选：视频续写/二创来源，支持上次 video__generate 返回的 generated_id 或上游视频 ID",
    )
    seed: int | None = Field(default=None, ge=0, description="可选随机种子；部分上游支持")
    workspace_path: str | None = Field(
        default=None,
        min_length=1,
        description="可选：将生成的视频同时保存到共享工作区的相对路径",
    )
    overwrite: bool = Field(
        default=False, description="保存到 workspace_path 且同名文件已存在时，是否覆盖已有文件"
    )
    inspect: bool = Field(
        default=False,
        description="是否将生成的视频并入当前多模态上下文查看（默认 false；仅会话模型支持 video 模态时生效）",
    )

    @model_validator(mode="after")
    def validate_mode_inputs(self) -> GenerateVideoInput:
        if self.mode == "extend" and not self.source_video_id:
            raise ValueError("mode=extend 时必须提供 source_video_id")
        return self


@asynccontextmanager
async def _client_scope(
    config: VideoSettings, client: httpx.AsyncClient | None
) -> AsyncIterator[httpx.AsyncClient]:
    if client is not None:
        yield client
        return
    timeout = httpx.Timeout(config.timeout, connect=min(config.timeout, 30.0))
    created = httpx.AsyncClient(timeout=timeout, proxy=config.proxy, trust_env=False)
    try:
        yield created
    finally:
        await created.aclose()


async def _emit_progress(callback: ProgressCallback | None, progress: VideoProgress) -> None:
    if callback is None:
        return
    outcome = callback(progress)
    if inspect.isawaitable(outcome):
        await outcome


def _check_abort(
    *,
    context: ToolContext | None,
    cancel_check: CancelCheck | None,
    deadline: float,
) -> float:
    if (context is not None and context.cancelled()) or (
        cancel_check is not None and cancel_check()
    ):
        raise _VideoRequestError("当前视频生成已取消", retryable=False, cancelled=True)
    if context is not None:
        if denied := context.recheck():
            raise _VideoDeniedError(denied)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _VideoRequestError("视频生成超时", retryable=False)
    return remaining


async def _sleep_cancelable(
    seconds: float,
    *,
    context: ToolContext | None,
    cancel_check: CancelCheck | None,
    deadline: float,
) -> None:
    end = min(time.monotonic() + max(0.0, seconds), deadline)
    while True:
        _check_abort(context=context, cancel_check=cancel_check, deadline=deadline)
        left = end - time.monotonic()
        if left <= 0:
            return
        await asyncio.sleep(min(left, _CANCEL_SLICE_SECONDS))


def _http_error_from_response(
    config: VideoSettings,
    response: httpx.Response,
    body: bytes,
    *,
    secrets: Sequence[str],
    has_source_video: bool,
    stage: str = "请求",
) -> _VideoRequestError:
    error_obj, fallback_text = parse_error_response(body)
    details = media_error_metadata(error_obj, secrets=secrets, fallback_text=fallback_text)
    retry_after = retry_after_seconds(response.headers.get("retry-after"))
    if response.status_code in (400, 404, 405, 422):
        ep = protocol_endpoint_label(config.protocol, has_source_video=has_source_video)
        message = (
            f"视频接口{stage}返回 HTTP {response.status_code}（协议 {config.protocol}，端点 {ep}）"
            + (f"；{details}" if details else "")
            + "；请确认当前模型、参数与所选接口协议匹配"
        )
    else:
        message = (
            f"视频接口{stage}返回 HTTP {response.status_code}（协议 {config.protocol}）"
            + (f"；{details}" if details else "")
        )
    retryable = (
        response.status_code in (408, 409, 429) or response.status_code >= 500
    ) and not is_permanent_media_error(error_obj)
    return _VideoRequestError(message, retryable=retryable, retry_after=retry_after)


def _opt_int(obj: JsonObject, key: str) -> int | None:
    val = obj.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _opt_str(obj: JsonObject, key: str) -> str | None:
    val = obj.get(key)
    return val.strip() if isinstance(val, str) and val.strip() else None


def _extract_flow_job_outcome(
    payload: JsonObject, *, default_model: str, config: VideoSettings
) -> _VideoOutcome:
    raw_id = payload.get("id")
    job_id = raw_id if isinstance(raw_id, str) and raw_id else None
    raw_model = payload.get("model")
    resolved_model = raw_model if isinstance(raw_model, str) and raw_model else default_model
    result_obj = payload.get("result")
    result_dict = result_obj if isinstance(result_obj, dict) else {}

    raw_media_url = payload.get("media_url") or result_dict.get("media_url")
    raw_media_id = payload.get("media_id") or result_dict.get("media_id")
    raw_upstream_id = result_dict.get("upstream_media_id") or raw_media_id

    url: str | None = None
    if isinstance(raw_media_url, str) and raw_media_url.strip():
        url = _resolve_media_url(raw_media_url, config)
    elif isinstance(raw_media_id, str) and raw_media_id.strip():
        url = _resolve_media_url(f"/media/{raw_media_id.strip()}", config)

    upstream_media_id = (
        raw_upstream_id.strip()
        if isinstance(raw_upstream_id, str) and raw_upstream_id.strip()
        else None
    )
    if not url:
        raise _VideoRequestError("视频任务已完成但未返回可下载的视频地址", retryable=False)
    return _VideoOutcome(
        url=url,
        resolved_model=resolved_model,
        job_id=job_id,
        upstream_media_id=upstream_media_id,
    )


def _flow_job_error(payload: JsonObject, secrets: Sequence[str]) -> _VideoRequestError:
    details = media_error_metadata(payload, secrets=secrets)
    raw_err = payload.get("error_message")
    if not details and isinstance(raw_err, str) and raw_err.strip():
        details = sanitize_media_error(raw_err, secrets)
    msg = "视频任务执行失败" + (f"；{details}" if details else "")
    return _VideoRequestError(msg, retryable=False)


async def _run_flow_jobs(
    http_client: httpx.AsyncClient,
    config: VideoSettings,
    request: GenerateVideoInput,
    references: Sequence[_LoadedReference],
    source_video_id: str | None,
    *,
    deadline: float,
    max_retries: int,
    context: ToolContext | None,
    cancel_check: CancelCheck | None,
    on_progress: ProgressCallback | None,
) -> _VideoOutcome:
    base = config.endpoint_base()
    headers = config.request_headers()
    secrets = collect_secrets(config.api_key, config.headers)
    has_source = bool(source_video_id)

    body: JsonObject = {"model": config.model, "prompt": request.prompt}
    if request.aspect_ratio is not None:
        body["aspect_ratio"] = request.aspect_ratio
    if request.resolution is not None:
        body["resolution"] = request.resolution
    if request.size is not None:
        body["size"] = request.size
    if request.duration is not None:
        body["duration_secs"] = request.duration
    if request.mode is not None and request.mode != "auto":
        body["video_mode"] = request.mode
    if source_video_id is not None:
        body["source_video_media_id"] = source_video_id
    if request.seed is not None:
        body["seed"] = request.seed
    if references:
        ordered = _order_references(references)
        ref_items: list[JsonValue] = []
        for idx, item in enumerate(ordered):
            entry: JsonObject = {
                "filename": f"ref_{idx}.{item.ext}",
                "mime_type": item.mime,
                "data_base64": base64.b64encode(item.content).decode("ascii"),
            }
            if item.role is not None:
                entry["role"] = item.role
            ref_items.append(entry)
        body["reference_images"] = ref_items

    await _emit_progress(
        on_progress, VideoProgress("submitting", 0, "正在提交视频生成任务…", status="queued")
    )

    submit_payload: JsonObject | None = None
    for retry in range(max_retries + 1):
        remaining = _check_abort(context=context, cancel_check=cancel_check, deadline=deadline)
        try:
            async with asyncio.timeout(min(remaining, 90.0)):
                response = await http_client.post(f"{base}/jobs", headers=headers, json=body)
            if response.is_error:
                raise _http_error_from_response(
                    config,
                    response,
                    response.content,
                    secrets=secrets,
                    has_source_video=has_source,
                    stage="提交",
                )
            submit_payload = JSON_OBJECT.validate_json(response.content)
            if submit_payload.get("error"):
                raise _VideoRequestError(
                    "视频接口返回错误"
                    + (
                        f"；{details}"
                        if (details := media_error_metadata(submit_payload, secrets=secrets))
                        else ""
                    ),
                    retryable=not is_permanent_media_error(submit_payload),
                )
            break
        except _VideoRequestError as err:
            if err.cancelled or not err.retryable or retry == max_retries:
                raise
            await _sleep_cancelable(
                retry_delay(retry + 1, err.retry_after),
                context=context,
                cancel_check=cancel_check,
                deadline=deadline,
            )
        except TimeoutError:
            err = _VideoRequestError("视频任务提交超时", retryable=False)
            raise err from None
        except httpx.HTTPError as exc:
            retryable = isinstance(
                exc, (httpx.ConnectTimeout, httpx.ConnectError, httpx.ProxyError)
            )
            if not retryable or retry == max_retries:
                raise _VideoRequestError(
                    f"视频接口连接失败（{type(exc).__name__}）", retryable=False
                ) from None
            await _sleep_cancelable(
                retry_delay(retry + 1, None),
                context=context,
                cancel_check=cancel_check,
                deadline=deadline,
            )
        except ValueError:
            raise _VideoRequestError("视频接口提交响应不是有效 JSON 对象", retryable=False) from None

    assert submit_payload is not None
    status = str(submit_payload.get("status") or "").lower()
    if status == "completed":
        return _extract_flow_job_outcome(submit_payload, default_model=config.model, config=config)
    if status == "failed":
        raise _flow_job_error(submit_payload, secrets)

    raw_job_id = submit_payload.get("id")
    if not isinstance(raw_job_id, str) or not raw_job_id.strip():
        raise _VideoRequestError("视频任务提交成功但未返回任务 ID", retryable=False)
    job_id = _validate_path_id(raw_job_id, "视频任务 ID")
    resolved_model = (
        str(submit_payload["model"])
        if isinstance(submit_payload.get("model"), str) and submit_payload["model"]
        else config.model
    )

    await _emit_progress(
        on_progress,
        VideoProgress(
            str(submit_payload.get("stage") or "queued"),
            _opt_int(submit_payload, "progress") or 0,
            f"任务已创建（{job_id[:8]}），等待渲染…",
            status=status or "queued",
            job_id=job_id,
        ),
    )

    # 优先通过 SSE 实时接收任务进度；若端点不支持或中途断流，无缝降级为轮询。
    sse_headers = {**headers, "Accept": "text/event-stream"}
    try:
        remaining = _check_abort(context=context, cancel_check=cancel_check, deadline=deadline)
        async with http_client.stream(
            "GET",
            f"{base}/jobs/{job_id}/events",
            headers=sse_headers,
            timeout=httpx.Timeout(remaining, connect=min(remaining, 30.0)),
        ) as sse_resp:
            if sse_resp.is_success and "text/event-stream" in sse_resp.headers.get(
                "content-type", ""
            ).lower():
                async for line in sse_resp.aiter_lines():
                    _check_abort(context=context, cancel_check=cancel_check, deadline=deadline)
                    stripped = line.strip()
                    if not stripped or stripped.startswith(":") or not stripped.startswith("data:"):
                        continue
                    data_str = stripped[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        evt = JSON_OBJECT.validate_json(data_str)
                    except ValueError:
                        continue
                    evt_status = str(evt.get("status") or "").lower()
                    evt_stage = str(evt.get("stage") or evt_status or "running")
                    evt_progress = _opt_int(evt, "progress")
                    evt_msg = _opt_str(evt, "message") or f"阶段：{evt_stage}"
                    await _emit_progress(
                        on_progress,
                        VideoProgress(
                            evt_stage, evt_progress, evt_msg, status=evt_status or "running", job_id=job_id
                        ),
                    )
                    if evt_status == "failed":
                        raise _flow_job_error(evt, secrets)
                    if evt_status == "completed":
                        # 补查一次 JobRecord 以拿到 result.upstream_media_id（供续写）。
                        try:
                            detail_resp = await http_client.get(
                                f"{base}/jobs/{job_id}", headers=headers, timeout=15.0
                            )
                            if detail_resp.is_success:
                                detail = JSON_OBJECT.validate_json(detail_resp.content)
                                if str(detail.get("status") or "").lower() == "completed":
                                    return _extract_flow_job_outcome(
                                        detail, default_model=resolved_model, config=config
                                    )
                        except (httpx.HTTPError, ValueError, TimeoutError):
                            pass
                        return _extract_flow_job_outcome(
                            {**evt, "id": job_id, "model": resolved_model},
                            default_model=resolved_model,
                            config=config,
                        )
    except (_VideoRequestError, _VideoDeniedError):
        raise
    except (httpx.HTTPError, TimeoutError, OSError):
        pass

    # 降级轮询：仅针对单次查询做有限次网络容错，不重新提交生成任务。
    transient_failures = 0
    while True:
        remaining = _check_abort(context=context, cancel_check=cancel_check, deadline=deadline)
        try:
            async with asyncio.timeout(min(remaining, 30.0)):
                poll_resp = await http_client.get(f"{base}/jobs/{job_id}", headers=headers)
            if poll_resp.is_error:
                err = _http_error_from_response(
                    config,
                    poll_resp,
                    poll_resp.content,
                    secrets=secrets,
                    has_source_video=has_source,
                    stage="轮询",
                )
                if not err.retryable:
                    raise err
                transient_failures += 1
                if transient_failures > _MAX_POLL_TRANSIENT_ERRORS:
                    raise err
                await _sleep_cancelable(
                    err.retry_after or config.poll_interval,
                    context=context,
                    cancel_check=cancel_check,
                    deadline=deadline,
                )
                continue
            poll_payload = JSON_OBJECT.validate_json(poll_resp.content)
            transient_failures = 0
        except (_VideoRequestError, _VideoDeniedError):
            raise
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            transient_failures += 1
            if transient_failures > _MAX_POLL_TRANSIENT_ERRORS:
                raise _VideoRequestError(
                    f"轮询视频任务状态连续失败（{type(exc).__name__}）", retryable=False
                ) from None
            await _sleep_cancelable(
                config.poll_interval,
                context=context,
                cancel_check=cancel_check,
                deadline=deadline,
            )
            continue

        poll_status = str(poll_payload.get("status") or "").lower()
        poll_stage = str(poll_payload.get("stage") or poll_status or "polling")
        poll_progress = _opt_int(poll_payload, "progress")
        await _emit_progress(
            on_progress,
            VideoProgress(
                poll_stage,
                poll_progress,
                f"正在生成视频（{poll_stage}）…",
                status=poll_status or "polling",
                job_id=job_id,
            ),
        )
        if poll_status == "completed":
            return _extract_flow_job_outcome(
                poll_payload, default_model=resolved_model, config=config
            )
        if poll_status == "failed":
            raise _flow_job_error(poll_payload, secrets)
        await _sleep_cancelable(
            config.poll_interval,
            context=context,
            cancel_check=cancel_check,
            deadline=deadline,
        )


def _extract_chat_video_payload(payload: JsonObject) -> tuple[list[str], str, str]:
    """从非流式 Chat Completions JSON 响应提取视频 URL 列表、聚合文本与模型名。"""
    model_name = str(payload.get("model") or "")
    choices = payload.get("choices")
    if not isinstance(choices, list):
        return [], "", model_name
    urls: list[str] = []
    texts: list[str] = []
    for choice in choices:
        if not isinstance(choice, dict) or not isinstance(msg := choice.get("message"), dict):
            continue
        if direct := _extract_video_url_from_entry(msg):
            urls.append(direct)
        if isinstance(videos := msg.get("videos"), list):
            for item in videos:
                if found := _extract_video_url_from_entry(item):
                    urls.append(found)
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            texts.append(content)
            urls.extend(_extract_video_urls_from_text(content))
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    if found := _extract_video_url_from_entry(part):
                        urls.append(found)
                    if isinstance(text_part := part.get("text"), str) and text_part.strip():
                        texts.append(text_part)
                        urls.extend(_extract_video_urls_from_text(text_part))
    return list(dict.fromkeys(urls)), "\n".join(texts).strip(), model_name


async def _run_chat_completions(
    http_client: httpx.AsyncClient,
    config: VideoSettings,
    request: GenerateVideoInput,
    references: Sequence[_LoadedReference],
    source_video_id: str | None,
    *,
    deadline: float,
    max_retries: int,
    context: ToolContext | None,
    cancel_check: CancelCheck | None,
    on_progress: ProgressCallback | None,
) -> _VideoOutcome:
    base = config.endpoint_base()
    headers = config.request_headers()
    secrets = collect_secrets(config.api_key, config.headers)
    has_source = bool(source_video_id)

    ordered = _order_references(references)
    content_val: JsonValue = (
        request.prompt
        if not ordered
        else [
            {"type": "text", "text": request.prompt},
            *(
                {"type": "image_url", "image_url": {"url": encode_data_url(item.content, item.mime)}}
                for item in ordered
            ),
        ]
    )
    body: JsonObject = {
        "model": config.model,
        "stream": True,
        "messages": [{"role": "user", "content": content_val}],
    }
    if request.aspect_ratio is not None:
        body["aspect_ratio"] = request.aspect_ratio
    if request.size is not None:
        body["size"] = request.size
    if request.resolution is not None:
        body["resolution"] = request.resolution
    if request.duration is not None:
        body["duration_secs"] = request.duration
    if request.mode is not None and request.mode != "auto":
        body["video_mode"] = request.mode
    if source_video_id is not None:
        body["source_video_media_id"] = source_video_id
    if request.seed is not None:
        body["seed"] = request.seed

    await _emit_progress(
        on_progress, VideoProgress("submitting", None, "正在请求视频生成接口…", status="running")
    )

    for retry in range(max_retries + 1):
        remaining = _check_abort(context=context, cancel_check=cancel_check, deadline=deadline)
        try:
            async with http_client.stream(
                "POST",
                f"{base}/chat/completions",
                headers=headers,
                json=body,
                timeout=httpx.Timeout(remaining, connect=min(remaining, 30.0)),
            ) as response:
                if response.is_error:
                    raw_err = await response.aread()
                    raise _http_error_from_response(
                        config,
                        response,
                        raw_err[:_MAX_SSE_ERROR_BODY],
                        secrets=secrets,
                        has_source_video=has_source,
                    )

                content_type = response.headers.get("content-type", "").lower()
                if "text/event-stream" not in content_type:
                    raw_body = await response.aread()
                    payload = JSON_OBJECT.validate_json(raw_body)
                    if payload.get("error"):
                        details = media_error_metadata(payload, secrets=secrets)
                        raise _VideoRequestError(
                            "视频接口返回错误" + (f"；{details}" if details else ""),
                            retryable=not is_permanent_media_error(payload),
                        )
                    urls, text_content, resolved = _extract_chat_video_payload(payload)
                    if not urls:
                        detail = sanitize_media_error(text_content, secrets) if text_content else ""
                        raise _VideoRequestError(
                            f"视频接口未返回视频链接；{detail}" if detail else "视频接口未返回可解析的视频链接",
                            retryable=False,
                        )
                    chosen = urls[0]
                    if chosen.lower().startswith("data:"):
                        return _VideoOutcome(
                            b64=_parse_data_url_b64(chosen),
                            resolved_model=resolved or config.model,
                        )
                    return _VideoOutcome(
                        url=_resolve_media_url(chosen, config),
                        resolved_model=resolved or config.model,
                    )

                # SSE 流式解析
                content_parts: list[str] = []
                direct_urls: list[str] = []
                resolved_model = config.model
                async for line in response.aiter_lines():
                    _check_abort(context=context, cancel_check=cancel_check, deadline=deadline)
                    stripped = line.strip()
                    if not stripped or stripped.startswith(":") or not stripped.startswith("data:"):
                        continue
                    data_str = stripped[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        chunk = JSON_OBJECT.validate_json(data_str)
                    except ValueError:
                        continue
                    if chunk.get("error"):
                        details = media_error_metadata(chunk, secrets=secrets)
                        raise _VideoRequestError(
                            "视频接口流式返回错误" + (f"；{details}" if details else ""),
                            retryable=False,
                        )
                    if isinstance(cm := chunk.get("model"), str) and cm.strip():
                        resolved_model = cm.strip()
                    choices = chunk.get("choices")
                    if not isinstance(choices, list):
                        continue
                    for choice in choices:
                        if not isinstance(choice, dict):
                            continue
                        delta = choice.get("delta")
                        if not isinstance(delta, dict):
                            continue
                        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                        if isinstance(reasoning, str) and reasoning.strip():
                            text_line = reasoning.strip().splitlines()[-1].strip()
                            if matched := _PROGRESS_TAG.match(text_line):
                                pct = min(100, int(matched.group(1)))
                                stage_name = matched.group(2).strip() or "running"
                                msg_text = matched.group(3).strip() or text_line
                                await _emit_progress(
                                    on_progress, VideoProgress(stage_name, pct, msg_text)
                                )
                            else:
                                await _emit_progress(
                                    on_progress, VideoProgress("running", None, text_line)
                                )
                        if direct := _extract_video_url_from_entry(delta):
                            direct_urls.append(direct)
                        if isinstance(videos := delta.get("videos"), list):
                            for item in videos:
                                if found := _extract_video_url_from_entry(item):
                                    direct_urls.append(found)
                        delta_content = delta.get("content")
                        if isinstance(delta_content, str) and delta_content:
                            content_parts.append(delta_content)
                        elif isinstance(delta_content, list):
                            for part in delta_content:
                                if isinstance(part, dict):
                                    if found := _extract_video_url_from_entry(part):
                                        direct_urls.append(found)
                                    if isinstance(t := part.get("text"), str) and t:
                                        content_parts.append(t)

                joined = "".join(content_parts).strip()
                urls = list(dict.fromkeys([*direct_urls, *_extract_video_urls_from_text(joined)]))
                if not urls:
                    detail = sanitize_media_error(joined, secrets) if joined else ""
                    raise _VideoRequestError(
                        f"视频接口未返回视频链接；{detail}" if detail else "视频接口未返回可解析的视频链接",
                        retryable=False,
                    )
                chosen = urls[0]
                if chosen.lower().startswith("data:"):
                    return _VideoOutcome(
                        b64=_parse_data_url_b64(chosen), resolved_model=resolved_model
                    )
                return _VideoOutcome(
                    url=_resolve_media_url(chosen, config), resolved_model=resolved_model
                )
        except (_VideoRequestError, _VideoDeniedError) as err:
            if isinstance(err, _VideoDeniedError) or err.cancelled or not err.retryable or retry == max_retries:
                raise
            await _sleep_cancelable(
                retry_delay(retry + 1, err.retry_after),
                context=context,
                cancel_check=cancel_check,
                deadline=deadline,
            )
        except TimeoutError:
            raise _VideoRequestError("视频接口请求超时", retryable=False) from None
        except httpx.HTTPError as exc:
            retryable = isinstance(
                exc, (httpx.ConnectTimeout, httpx.ConnectError, httpx.ProxyError)
            )
            if not retryable or retry == max_retries:
                raise _VideoRequestError(
                    f"视频接口连接失败（{type(exc).__name__}）", retryable=False
                ) from None
            await _sleep_cancelable(
                retry_delay(retry + 1, None),
                context=context,
                cancel_check=cancel_check,
                deadline=deadline,
            )
        except ValueError:
            raise _VideoRequestError("视频接口响应不是有效 JSON 对象", retryable=False) from None

    raise _VideoRequestError("视频接口请求失败", retryable=False)


async def _run_openai_videos(
    http_client: httpx.AsyncClient,
    config: VideoSettings,
    request: GenerateVideoInput,
    references: Sequence[_LoadedReference],
    source_video_id: str | None,
    *,
    deadline: float,
    max_retries: int,
    context: ToolContext | None,
    cancel_check: CancelCheck | None,
    on_progress: ProgressCallback | None,
) -> _VideoOutcome:
    base = config.endpoint_base()
    headers = config.request_headers()
    secrets = collect_secrets(config.api_key, config.headers)
    has_source = bool(source_video_id)
    warnings: list[str] = []

    ordered = _order_references(references)
    if not has_source and len(ordered) > 1:
        warnings.append(
            f"openai_videos 协议仅支持单张 input_reference，已使用首张参考图（共提供 {len(ordered)} 张）"
        )
    if has_source and ordered:
        warnings.append("openai_videos 续写/二创端点（/remix）不支持参考图，已忽略参考图")

    resolved_size = _resolve_openai_video_size(request)
    await _emit_progress(
        on_progress, VideoProgress("submitting", 0, "正在提交视频生成任务…", status="queued")
    )

    submit_payload: JsonObject | None = None
    for retry in range(max_retries + 1):
        remaining = _check_abort(context=context, cancel_check=cancel_check, deadline=deadline)
        try:
            async with asyncio.timeout(min(remaining, 90.0)):
                if has_source:
                    assert source_video_id is not None
                    clean_source = _validate_path_id(source_video_id, "source_video_id")
                    response = await http_client.post(
                        f"{base}/videos/{clean_source}/remix",
                        headers=headers,
                        json={"prompt": request.prompt},
                    )
                elif ordered:
                    ref = ordered[0]
                    form: dict[str, str] = {"model": config.model, "prompt": request.prompt}
                    if request.duration is not None:
                        form["seconds"] = str(request.duration)
                    if resolved_size is not None:
                        form["size"] = resolved_size
                    mp_headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
                    response = await http_client.post(
                        f"{base}/videos",
                        headers=mp_headers,
                        data=form,
                        files=[("input_reference", (f"reference.{ref.ext}", ref.content, ref.mime))],
                    )
                else:
                    body: JsonObject = {"model": config.model, "prompt": request.prompt}
                    if request.duration is not None:
                        body["seconds"] = str(request.duration)
                    if resolved_size is not None:
                        body["size"] = resolved_size
                    response = await http_client.post(
                        f"{base}/videos", headers=headers, json=body
                    )
            if response.is_error:
                raise _http_error_from_response(
                    config,
                    response,
                    response.content,
                    secrets=secrets,
                    has_source_video=has_source,
                    stage="提交",
                )
            submit_payload = JSON_OBJECT.validate_json(response.content)
            if submit_payload.get("error"):
                details = media_error_metadata(submit_payload, secrets=secrets)
                raise _VideoRequestError(
                    "视频接口返回错误" + (f"；{details}" if details else ""),
                    retryable=not is_permanent_media_error(submit_payload),
                )
            break
        except _VideoRequestError as err:
            if err.cancelled or not err.retryable or retry == max_retries:
                raise
            await _sleep_cancelable(
                retry_delay(retry + 1, err.retry_after),
                context=context,
                cancel_check=cancel_check,
                deadline=deadline,
            )
        except TimeoutError:
            raise _VideoRequestError("视频任务提交超时", retryable=False) from None
        except httpx.HTTPError as exc:
            retryable = isinstance(
                exc, (httpx.ConnectTimeout, httpx.ConnectError, httpx.ProxyError)
            )
            if not retryable or retry == max_retries:
                raise _VideoRequestError(
                    f"视频接口连接失败（{type(exc).__name__}）", retryable=False
                ) from None
            await _sleep_cancelable(
                retry_delay(retry + 1, None),
                context=context,
                cancel_check=cancel_check,
                deadline=deadline,
            )
        except ValueError:
            raise _VideoRequestError("视频接口提交响应不是有效 JSON 对象", retryable=False) from None

    assert submit_payload is not None
    raw_vid = submit_payload.get("id")
    if not isinstance(raw_vid, str) or not raw_vid.strip():
        raise _VideoRequestError("视频接口未返回视频任务 ID", retryable=False)
    video_id = _validate_path_id(raw_vid, "视频任务 ID")
    resolved_model = (
        str(submit_payload["model"])
        if isinstance(submit_payload.get("model"), str) and submit_payload["model"]
        else config.model
    )

    def build_outcome(record: JsonObject) -> _VideoOutcome:
        direct_url = _extract_video_url_from_entry(record)
        url = (
            _resolve_media_url(direct_url, config)
            if direct_url
            else f"{base}/videos/{video_id}/content"
        )
        return _VideoOutcome(
            url=url,
            resolved_model=str(record["model"])
            if isinstance(record.get("model"), str) and record["model"]
            else resolved_model,
            job_id=video_id,
            upstream_media_id=video_id,
            warnings=tuple(warnings),
            auth_download=direct_url is None,
        )

    def check_terminal(record: JsonObject) -> _VideoOutcome | None:
        st = str(record.get("status") or "").lower()
        if st in ("completed", "succeeded"):
            return build_outcome(record)
        if st in ("failed", "cancelled", "canceled", "expired"):
            details = media_error_metadata(record, secrets=secrets)
            raise _VideoRequestError(
                f"视频生成失败（{st}）" + (f"；{details}" if details else ""),
                retryable=False,
            )
        return None

    if done := check_terminal(submit_payload):
        return done

    await _emit_progress(
        on_progress,
        VideoProgress(
            str(submit_payload.get("status") or "queued"),
            _opt_int(submit_payload, "progress") or 0,
            f"任务已排队（{video_id[:12]}）…",
            status=str(submit_payload.get("status") or "queued"),
            job_id=video_id,
        ),
    )

    transient_failures = 0
    while True:
        await _sleep_cancelable(
            config.poll_interval,
            context=context,
            cancel_check=cancel_check,
            deadline=deadline,
        )
        remaining = _check_abort(context=context, cancel_check=cancel_check, deadline=deadline)
        try:
            async with asyncio.timeout(min(remaining, 30.0)):
                poll_resp = await http_client.get(f"{base}/videos/{video_id}", headers=headers)
            if poll_resp.is_error:
                err = _http_error_from_response(
                    config,
                    poll_resp,
                    poll_resp.content,
                    secrets=secrets,
                    has_source_video=has_source,
                    stage="轮询",
                )
                if not err.retryable:
                    raise err
                transient_failures += 1
                if transient_failures > _MAX_POLL_TRANSIENT_ERRORS:
                    raise err
                continue
            record = JSON_OBJECT.validate_json(poll_resp.content)
            transient_failures = 0
        except (_VideoRequestError, _VideoDeniedError):
            raise
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            transient_failures += 1
            if transient_failures > _MAX_POLL_TRANSIENT_ERRORS:
                raise _VideoRequestError(
                    f"轮询视频任务状态连续失败（{type(exc).__name__}）", retryable=False
                ) from None
            continue

        if done := check_terminal(record):
            return done
        st = str(record.get("status") or "in_progress")
        pct = _opt_int(record, "progress")
        await _emit_progress(
            on_progress,
            VideoProgress(
                st,
                pct,
                f"正在渲染视频（{pct}%）…" if pct is not None else f"正在渲染视频（{st}）…",
                status=st,
                job_id=video_id,
            ),
        )


async def _download_video(
    outcome: _VideoOutcome,
    *,
    config: VideoSettings,
    media_reader: MediaReader,
    http_client: httpx.AsyncClient,
    deadline: float,
    context: ToolContext | None,
    cancel_check: CancelCheck | None,
    on_progress: ProgressCallback | None,
) -> tuple[bytes, str, str]:
    max_bytes = media_reader.settings.media_max_bytes
    await _emit_progress(
        on_progress, VideoProgress("downloading", 95, "正在下载生成的视频…", status="running", job_id=outcome.job_id)
    )

    if outcome.b64 is not None:
        content = _decode_base64_video(outcome.b64, max_bytes)
        mime, ext = detect_video_format(content)
        return content, mime, ext

    if not outcome.url:
        raise _VideoRequestError("视频接口未返回可下载的视频地址", retryable=False)

    if outcome.url.lower().startswith("data:"):
        content = _decode_base64_video(_parse_data_url_b64(outcome.url), max_bytes)
        mime, ext = detect_video_format(content)
        return content, mime, ext

    origin = config.origin_base()
    current_url = outcome.url
    secrets = collect_secrets(config.api_key, config.headers)

    # 同源链接（包括管理员显式配置的内网自建上游）直接走同源下载并允许私网 IP；
    # 一旦初始链接或重定向目标跨源，剥离鉴权头并转交 MediaReader 执行完整公网安全校验。
    for _ in range(_MAX_DOWNLOAD_REDIRECTS):
        remaining = _check_abort(context=context, cancel_check=cancel_check, deadline=deadline)
        if not origin or not _is_same_origin(current_url, origin):
            try:
                content, _ = await media_reader.download(
                    current_url,
                    client=http_client if config.proxy else None,
                    proxy=config.proxy,
                    timeout=remaining,
                    max_redirects=_MAX_DOWNLOAD_REDIRECTS,
                )
            except (ValueError, httpx.HTTPError, OSError, TimeoutError) as exc:
                raise _VideoRequestError(
                    f"下载视频失败（{sanitize_media_error(str(exc), secrets)}）", retryable=False
                ) from None
            mime, ext = detect_video_format(content)
            return content, mime, ext

        req_headers = config.request_headers() if outcome.auth_download else {}
        try:
            async with http_client.stream(
                "GET",
                current_url,
                headers=req_headers,
                follow_redirects=False,
                timeout=httpx.Timeout(remaining, connect=min(remaining, 30.0)),
            ) as resp:
                if resp.is_redirect:
                    location = resp.headers.get("location")
                    if not location:
                        raise _VideoRequestError("视频下载重定向缺少目标地址", retryable=False)
                    current_url = urljoin(current_url, location)
                    continue
                if resp.is_error:
                    err_body = await resp.aread()
                    raise _http_error_from_response(
                        config,
                        resp,
                        err_body[:_MAX_SSE_ERROR_BODY],
                        secrets=secrets,
                        has_source_video=False,
                        stage="下载视频",
                    )
                length = resp.headers.get("content-length")
                if length and length.isascii() and length.isdecimal():
                    if int(length) > max_bytes:
                        raise _VideoRequestError(
                            f"生成的视频体积（{int(length)} 字节）超过媒体上限（{max_bytes} 字节）",
                            retryable=False,
                        )
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    _check_abort(context=context, cancel_check=cancel_check, deadline=deadline)
                    total += len(chunk)
                    if total > max_bytes:
                        raise _VideoRequestError(
                            f"生成的视频体积超过媒体上限（{max_bytes} 字节）", retryable=False
                        )
                    chunks.append(chunk)
                content = b"".join(chunks)
        except (_VideoRequestError, _VideoDeniedError):
            raise
        except (httpx.HTTPError, OSError, TimeoutError) as exc:
            raise _VideoRequestError(
                f"下载视频连接失败（{type(exc).__name__}）", retryable=False
            ) from None

        try:
            mime, ext = detect_video_format(content)
        except ValueError as exc:
            raise _VideoRequestError(str(exc), retryable=False) from None
        return content, mime, ext

    raise _VideoRequestError("视频下载重定向次数超过限制", retryable=False)


async def _execute_video_generation(
    http_client: httpx.AsyncClient,
    config: VideoSettings,
    request: GenerateVideoInput,
    references: Sequence[_LoadedReference],
    source_video_id: str | None,
    *,
    media_reader: MediaReader,
    max_retries: int,
    context: ToolContext | None = None,
    cancel_check: CancelCheck | None = None,
    on_progress: ProgressCallback | None = None,
) -> tuple[bytes, str, str, _VideoOutcome]:
    deadline = time.monotonic() + config.timeout
    if config.protocol == "flow_jobs":
        outcome = await _run_flow_jobs(
            http_client,
            config,
            request,
            references,
            source_video_id,
            deadline=deadline,
            max_retries=max_retries,
            context=context,
            cancel_check=cancel_check,
            on_progress=on_progress,
        )
    elif config.protocol == "chat_completions":
        outcome = await _run_chat_completions(
            http_client,
            config,
            request,
            references,
            source_video_id,
            deadline=deadline,
            max_retries=max_retries,
            context=context,
            cancel_check=cancel_check,
            on_progress=on_progress,
        )
    else:
        outcome = await _run_openai_videos(
            http_client,
            config,
            request,
            references,
            source_video_id,
            deadline=deadline,
            max_retries=max_retries,
            context=context,
            cancel_check=cancel_check,
            on_progress=on_progress,
        )
    content, mime, ext = await _download_video(
        outcome,
        config=config,
        media_reader=media_reader,
        http_client=http_client,
        deadline=deadline,
        context=context,
        cancel_check=cancel_check,
        on_progress=on_progress,
    )
    return content, mime, ext, outcome


async def preview_video(
    config: VideoSettings,
    prompt: str,
    *,
    aspect_ratio: str | None = None,
    resolution: str | None = None,
    duration: int | None = None,
    napcat_settings: NapCatSettings | None = None,
    reader: MediaReader | None = None,
    client: httpx.AsyncClient | None = None,
    cancel_check: CancelCheck | None = None,
    on_progress: ProgressCallback | None = None,
) -> VideoPreviewResult | ToolResult:
    """按已保存的视频设置发起一次测试文生视频；不依赖 enabled 开关，不重试，不落盘。"""
    if not config.endpoint_base():
        return ToolResult.failure("请先填写有效的视频生成接口地址", "InvalidConfiguration")
    if not config.model.strip():
        return ToolResult.failure("请先选择或填写视频生成模型名称", "InvalidConfiguration")
    if not (clean_prompt := prompt.strip()):
        return ToolResult.failure("测试提示词不能为空", "ValidationError")

    media_reader = reader or MediaReader(napcat_settings)
    request = GenerateVideoInput(
        prompt=clean_prompt,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
        duration=duration,
    )
    started = time.monotonic()
    try:
        async with _client_scope(config, client) as http_client:
            content, mime, _ext, outcome = await _execute_video_generation(
                http_client,
                config,
                request,
                [],
                None,
                media_reader=media_reader,
                max_retries=0,
                cancel_check=cancel_check,
                on_progress=on_progress,
            )
    except _VideoRequestError as err:
        if err.cancelled:
            return ToolResult(status="cancelled", message="测试视频生成已取消")
        return ToolResult.failure(str(err), "VideoGenerationError")
    except ValueError as err:
        return ToolResult.failure(str(err), "VideoGenerationError")

    return VideoPreviewResult(
        content=content,
        mime_type=mime,
        protocol=config.protocol,
        endpoint=protocol_endpoint_label(config.protocol, has_source_video=False),
        elapsed_ms=max(1, int((time.monotonic() - started) * 1000)),
        resolved_model=outcome.resolved_model or config.model,
        job_id=outcome.job_id,
        upstream_media_id=outcome.upstream_media_id,
    )


def _resolve_source_video_id(context: ToolContext, raw_id: str | None) -> str | None:
    if raw_id is None:
        return None
    cleaned = raw_id.strip()
    if not cleaned:
        return None
    generated = context.generated_media.get(cleaned)
    if generated is not None:
        if not generated.mime_type.startswith("video/"):
            raise ValueError(f"source_video_id ({cleaned}) 对应的媒体不是视频")
        if not generated.upstream_media_id:
            raise ValueError(f"source_video_id ({cleaned}) 未记录上游视频 ID，无法用于续写或二创")
        return generated.upstream_media_id
    if cleaned.startswith("gen_"):
        raise ValueError(f"source_video_id ({cleaned}) 不存在或已过期")
    if any(ch.isspace() for ch in cleaned) or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise ValueError("source_video_id 包含非法字符")
    return cleaned


def build_tools(
    get_video_settings: Callable[[], VideoSettings],
    napcat_settings: NapCatSettings | None = None,
    *,
    reader: MediaReader | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[ToolDefinition]:
    media_reader = reader or MediaReader(napcat_settings)

    def check_write_path(context: ToolContext, path: str, overwrite: bool) -> ToolResult | None:
        return context.check_tool(
            "workspace__write_file",
            {"path": path, "content": "", "overwrite": overwrite, "append": False},
        )

    async def generate(context: ToolContext, request: GenerateVideoInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := context.recheck():
            return denied
        config = get_video_settings()
        if not config.enabled or not config.base_url.strip() or not config.model.strip():
            return ToolResult.failure("视频生成服务尚未启用或未完成配置", "PermissionDenied")
        if request.workspace_path is not None:
            if denied := check_write_path(context, request.workspace_path, request.overwrite):
                return denied
            if context.write_workspace is None:
                return ToolResult.failure("工作区文件写入服务不可用", "WorkspaceError")

        try:
            source_video_id = _resolve_source_video_id(context, request.source_video_id)
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")

        references: list[_LoadedReference] = []
        try:
            for ref in request.images:
                if context.cancelled():
                    return ToolResult(status="cancelled", message="当前轮次已停止")
                if denied := context.recheck():
                    return denied
                data, mime, ext = await load_reference_image(context, ref, media_reader)
                references.append(_LoadedReference(data, mime, ext, role=ref.role))
        except PermissionError as exc:
            return ToolResult.failure(str(exc), "PermissionDenied")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")

        started = time.monotonic()
        try:
            async with _client_scope(config, client) as http_client:
                content, mime, _ext, outcome = await _execute_video_generation(
                    http_client,
                    config,
                    request,
                    references,
                    source_video_id,
                    media_reader=media_reader,
                    max_retries=config.max_retries,
                    context=context,
                )
        except _VideoDeniedError as exc:
            return exc.result
        except _VideoRequestError as err:
            if err.cancelled:
                return ToolResult(status="cancelled", message="当前轮次已停止")
            return ToolResult.failure(str(err), "VideoGenerationError")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "VideoGenerationError")

        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := context.recheck():
            return denied

        if request.workspace_path is not None:
            if denied := check_write_path(context, request.workspace_path, request.overwrite):
                return denied
            await context.save_workspace_bytes(
                request.workspace_path, content, overwrite=request.overwrite
            )

        elapsed_ms = max(1, int((time.monotonic() - started) * 1000))
        gen_id = f"gen_{uuid4().hex[:12]}"
        remember_generated(
            context.generated_media,
            GeneratedMedia(
                gen_id, content, mime, upstream_media_id=outcome.upstream_media_id
            ),
        )
        video_info: JsonObject = {
            "generated_id": gen_id,
            "mime_type": mime,
            "size": len(content),
            "elapsed_ms": elapsed_ms,
        }
        if outcome.upstream_media_id:
            video_info["upstream_media_id"] = outcome.upstream_media_id
        if outcome.job_id:
            video_info["job_id"] = outcome.job_id
        if request.workspace_path is not None:
            video_info["workspace_path"] = request.workspace_path

        mode_label = "extend" if source_video_id else ("references" if references else "generations")
        result_data: JsonObject = {
            "mode": mode_label,
            "protocol": config.protocol,
            "resolved_model": outcome.resolved_model or config.model,
            "video": video_info,
        }
        if ignored := _ignored_parameters(
            config.protocol, request, has_source_video=bool(source_video_id)
        ):
            result_data["ignored_parameters"] = [name for name in ignored]
        if outcome.warnings:
            result_data["warnings"] = [item for item in outcome.warnings]
        if request.inspect:
            result_data["media"] = [
                {
                    "type": "video",
                    "mime_type": mime,
                    "base64": base64.b64encode(content).decode("ascii"),
                }
            ]
        return ToolResult.success(result_data)

    return [
        ToolDefinition(
            "video__generate",
            (
                "生成、图生视频或续写视频。支持文生视频、参考图/首尾帧生视频（支持消息图片、QQ/群头像、公网图片 URL、"
                "工作区图片或 generated_id，可用 role 指定 start_frame/end_frame/reference）以及基于已有视频续写。"
                "视频生成通常耗时 1～5 分钟，若需在等待期间继续响应群聊，建议通过 subagent__spawn 放入后台执行；"
                "返回的 generated_id 可直接用于 qq__send_message 的 video 片段发送。"
            ),
            "video",
            model_binding(GenerateVideoInput, generate),
            title="生成视频",
        )
    ]
