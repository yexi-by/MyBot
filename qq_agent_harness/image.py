"""多协议图像生成与编辑工具；独立连接配置，与会话服务商解耦。"""

import asyncio
import base64
import binascii
import math
import re
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal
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
from .diagnostics import remote_error_metadata
from .napcat.arguments import ReadMedia
from .napcat.media import MediaReader, detect_image_format
from .napcat.tools import media_segments
from .providers import permanent_request_error, retry_after_seconds, retry_delay
from .settings import ImageProtocol, ImageSettings, NapCatSettings

CATEGORY_LABELS = {"image": "生成图片"}

_IMG_MIME_RE = r"data:image/(?:png|jpe?g|gif|webp)"
_DATA_IMAGE_URL = re.compile(rf"^{_IMG_MIME_RE}(?:;[^,]*)?;base64,(.+)$", re.I | re.S)
_MARKDOWN_IMAGE = re.compile(
    rf"!\[[^\]]*\]\(\s*({_IMG_MIME_RE}(?:;[^,)]*)?;base64,[A-Za-z0-9+/=\s]+|https?://[^\s)]+)\s*\)",
    re.I,
)
_INLINE_DATA_IMAGE = re.compile(rf"{_IMG_MIME_RE};base64,[A-Za-z0-9+/=]+", re.I)
_DIMENSIONS = re.compile(r"^(\d{2,5})\s*[xX*×]\s*(\d{2,5})$")
_ASPECT_RATIO = re.compile(r"^(\d{1,2})\s*:\s*(\d{1,2})$")
_RESOLUTION_TIER = re.compile(r"^(512|1k|2k|4k)$", re.I)
_GEMINI_MODEL_ID = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]+"), "Bearer [REDACTED]"),
    (re.compile(r"\b(?:sk|pk|rk|ak|ghp|gho|github_pat|xox[baprs]|AIza)[-_A-Za-z0-9.]{2,}"), "[REDACTED]"),
    (re.compile(r"(?i)([?&](?:key|api_key|token|access_token|secret|signature)=)[^&\s\"']+"), r"\1[REDACTED]"),
)
_SENSITIVE_HEADER_KEYS = ("auth", "key", "token", "secret", "cookie")
_MAX_ERROR_BODY_BYTES = 65_536
_MAX_ERROR_MESSAGE_CHARS = 300

_KNOWN_RATIOS: tuple[tuple[int, int], ...] = (
    (1, 1), (16, 9), (9, 16), (4, 3), (3, 4), (3, 2), (2, 3),
    (21, 9), (9, 21), (5, 4), (4, 5), (20, 9), (9, 20),
)
_SINGLE_OUTPUT_PROTOCOLS = frozenset({"chat_completions", "responses", "gemini", "ark_images"})
_PERMANENT_STATUS_CODES = frozenset({
    "INVALID_ARGUMENT", "UNAUTHENTICATED", "PERMISSION_DENIED", "NOT_FOUND",
    "FAILED_PRECONDITION", "OUT_OF_RANGE", "UNIMPLEMENTED",
    "InvalidApiKey", "InvalidParameter", "AccessDenied", "ModelNotFound",
    "DataInspectionFailed", "BadRequest.EmptyInput", "BadRequest.TooLarge",
})
_KNOWN_ERROR_CODES = _PERMANENT_STATUS_CODES | frozenset({
    "RESOURCE_EXHAUSTED", "INTERNAL", "UNAVAILABLE", "DEADLINE_EXCEEDED",
    "Throttling", "Throttling.RateQuota", "Throttling.AllocationQuota",
    "InternalError", "ServiceUnavailable",
})
_GEMINI_BLOCK_REASONS = frozenset({
    "SAFETY", "IMAGE_SAFETY", "PROHIBITED_CONTENT", "RECITATION",
    "BLOCKLIST", "SPII", "OTHER", "NO_IMAGE",
})
_OPTIONAL_PARAM_NAMES = (
    "size", "aspect_ratio", "quality", "background", "output_format", "style", "response_format",
)
_ENDPOINT_LABELS: dict[str, str] = {
    "chat_completions": "/chat/completions",
    "responses": "/responses",
    "gemini": "/models/{model}:generateContent",
    "ark_images": "/images/generations",
    "dashscope": "/services/aigc/multimodal-generation/generation",
}

type DecodedImage = tuple[bytes, str, str, str | None]


@dataclass(frozen=True)
class _ExtractedImage:
    b64: str | None = None
    url: str | None = None
    revised_prompt: str | None = None


@dataclass(frozen=True)
class ImagePreviewResult:
    content: bytes
    mime_type: str
    protocol: ImageProtocol
    endpoint: str
    elapsed_ms: int
    revised_prompt: str | None = None


class _ImageRequestError(RuntimeError):
    def __init__(
        self, message: str, *, retryable: bool = False, retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


def protocol_endpoint_label(protocol: ImageProtocol, *, has_references: bool = False) -> str:
    """返回不含密钥与动态输入的协议端点模板，用于错误诊断与控制台提示。"""
    if protocol in ("openai_images", "xai_images"):
        return "/images/edits" if has_references else "/images/generations"
    return _ENDPOINT_LABELS[protocol]


def _encode_data_url(content: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(content).decode('ascii')}"


def _decode_base64_image(raw_b64: str, max_bytes: int) -> bytes:
    compact = re.sub(r"\s+", "", raw_b64)
    if not compact:
        raise ValueError("生图接口返回的图片数据为空")
    if len(compact) > max_bytes * 4 // 3 + 16:
        raise ValueError("生成的图片超过媒体大小上限")
    try:
        return base64.b64decode(compact, validate=True)
    except ValueError, binascii.Error:
        raise ValueError("生图接口返回的 Base64 图片数据无效") from None


def _parse_data_url_b64(source: str) -> str:
    matched = _DATA_IMAGE_URL.match(source.strip())
    if matched is None:
        raise ValueError("生图接口返回的图片 data URL 格式无效")
    return matched.group(1)


def _ratio_from_dimensions(width: int, height: int) -> str | None:
    if width <= 0 or height <= 0:
        return None
    divisor = math.gcd(width, height)
    reduced = (width // divisor, height // divisor)
    if reduced in _KNOWN_RATIOS:
        return f"{reduced[0]}:{reduced[1]}"
    actual = width / height
    best = min(
        ((abs(actual - rw / rh) / (rw / rh), rw, rh) for rw, rh in _KNOWN_RATIOS),
        default=None,
    )
    return f"{best[1]}:{best[2]}" if best is not None and best[0] <= 0.05 else None


def _ratio_from_size(size: str | None) -> str | None:
    if size is None:
        return None
    raw = size.strip()
    if matched := _ASPECT_RATIO.match(raw):
        return f"{matched.group(1)}:{matched.group(2)}"
    if dims := _DIMENSIONS.match(raw):
        return _ratio_from_dimensions(int(dims.group(1)), int(dims.group(2)))
    return None


def _resolve_aspect_ratio(request: GenerateImageInput) -> str | None:
    if request.aspect_ratio is not None:
        raw = request.aspect_ratio.strip()
        if raw and raw.lower() != "auto":
            if matched := _ASPECT_RATIO.match(raw):
                return f"{matched.group(1)}:{matched.group(2)}"
            return raw
    return _ratio_from_size(request.size)


def _resolve_gemini_image_size(size: str | None) -> str | None:
    if size is not None and _RESOLUTION_TIER.match(raw := size.strip()):
        return raw.upper()
    return None


def _resolve_xai_resolution(size: str | None) -> str | None:
    if size is None:
        return None
    raw = size.strip()
    if (lower := raw.lower()) in ("1k", "2k"):
        return lower
    if (dims := _DIMENSIONS.match(raw)) and max(int(dims.group(1)), int(dims.group(2))) >= 2048:
        return "2k"
    return None


def _dashscope_size(size: str | None) -> str | None:
    if size is not None and (dims := _DIMENSIONS.match(size.strip())):
        return f"{dims.group(1)}*{dims.group(2)}"
    return None


def _ignored_parameters(protocol: ImageProtocol, request: GenerateImageInput) -> list[str]:
    """返回用户显式传入、但当前生图协议未消费的参数名列表。"""
    if protocol == "openai_images":
        return []
    has_ratio = bool(request.aspect_ratio and request.aspect_ratio.strip().lower() != "auto")
    if protocol in ("chat_completions", "gemini"):
        supported = {"aspect_ratio"}
        if _resolve_gemini_image_size(request.size) or (not has_ratio and _ratio_from_size(request.size)):
            supported.add("size")
    elif protocol == "responses":
        supported = {"size", "quality", "background", "output_format"}
    elif protocol == "xai_images":
        supported = {"aspect_ratio", "quality", "response_format"}
        if _resolve_xai_resolution(request.size) or (not has_ratio and _ratio_from_size(request.size)):
            supported.add("size")
    elif protocol == "ark_images":
        supported = {"size", "response_format"}
    else:
        supported = {"size"} if _dashscope_size(request.size) else set()
    return [n for n in _OPTIONAL_PARAM_NAMES if getattr(request, n) is not None and n not in supported]


def _gemini_model_path(model: str) -> str:
    cleaned = model.strip().removeprefix("models/")
    if not cleaned or not _GEMINI_MODEL_ID.fullmatch(cleaned) or any(
        seg in (".", "..") for seg in cleaned.split("/")
    ):
        raise _ImageRequestError("Gemini 生图模型名称包含非法字符", retryable=False)
    return cleaned


def _collect_secrets(config: ImageSettings) -> tuple[str, ...]:
    tokens: list[str] = [config.api_key.strip()] if config.api_key.strip() else []
    for name, value in config.headers.items():
        if any(marker in name.lower() for marker in _SENSITIVE_HEADER_KEYS):
            if cleaned := value.strip():
                tokens.append(cleaned)
                stripped = re.sub(r"(?i)^bearer\s+", "", cleaned).strip()
                if stripped and stripped != cleaned:
                    tokens.append(stripped)
    return tuple(sorted({item for item in tokens if len(item) >= 4}, key=len, reverse=True))


def _sanitize_error_message(raw: str, secrets: Sequence[str] = ()) -> str:
    text = raw
    for secret in secrets:
        text = text.replace(secret, "[REDACTED]")
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) > _MAX_ERROR_MESSAGE_CHARS:
        return compact[:_MAX_ERROR_MESSAGE_CHARS].rstrip() + "…"
    return compact


def _extract_error_codes(data: JsonObject) -> list[str]:
    err = data.get("error")
    out = data.get("output")
    candidates = (
        err.get("status") if isinstance(err, dict) else None,
        data.get("code"),
        out.get("code") if isinstance(out, dict) else None,
    )
    return [item for item in candidates if isinstance(item, str)]


def _image_error_metadata(
    data: JsonObject, *, secrets: Sequence[str] = (), fallback_text: str = ""
) -> str:
    parts: list[str] = []
    if base := remote_error_metadata(data):
        parts.append(_sanitize_error_message(base, secrets))
    parts.extend(code for code in _extract_error_codes(data) if code in _KNOWN_ERROR_CODES)
    raw_msg = next(
        (
            msg
            for box in (data.get("error"), data, data.get("output"))
            if isinstance(box, dict) and isinstance(msg := box.get("message"), str) and msg.strip()
        ),
        fallback_text,
    )
    if raw_msg:
        clean_msg = _sanitize_error_message(raw_msg, secrets)
        if clean_msg and not any(clean_msg in existing for existing in parts):
            parts.append(clean_msg)
    return "；".join(dict.fromkeys(parts))


def _is_permanent_image_error(data: JsonObject) -> bool:
    return permanent_request_error(data) or any(
        code in _PERMANENT_STATUS_CODES for code in _extract_error_codes(data)
    )


class ReferenceImage(Model):
    message_id: str | None = Field(default=None, min_length=1, description="当前会话消息 ID；引用消息或合并转发中的图片")
    index: int = Field(default=0, ge=0, description="消息内媒体的零起点索引，仅配合 message_id 使用")
    forward_path: list[str] = Field(default_factory=list, description="消息内嵌套转发路径，仅配合 message_id 使用")
    include_forwards: bool = Field(default=True, description="是否展开消息内合并转发中的媒体，仅配合 message_id 使用")
    user_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]*$", description="引用指定 QQ 号的公开头像")
    group_avatar: bool = Field(default=False, description="引用当前目标群的群头像")
    media_url: str | None = Field(default=None, min_length=1, description="引用任意无凭据公网 HTTP/HTTPS 图片 URL")
    workspace_path: str | None = Field(default=None, min_length=1, description="引用共享工作区内的图片相对路径")
    generated_id: str | None = Field(default=None, min_length=1, description="引用当前会话已生成的图片 ID")

    @model_validator(mode="after")
    def validate_source(self) -> ReferenceImage:
        sources = sum((
            bool(self.message_id), bool(self.user_id), self.group_avatar,
            bool(self.media_url), bool(self.workspace_path), bool(self.generated_id),
        ))
        if sources != 1:
            raise ValueError(
                "每张参考图必须且只能指定 message_id、user_id、group_avatar、"
                "media_url、workspace_path 或 generated_id 一种来源"
            )
        if (self.index != 0 or self.forward_path) and self.message_id is None:
            raise ValueError("index 与 forward_path 只能配合 message_id 使用")
        return self


class GenerateImageInput(Model):
    prompt: str = Field(min_length=1, description="生图画面描述或图生图修改指令")
    images: list[ReferenceImage] = Field(
        default_factory=list, max_length=16, description="参考图列表；为空时文生图，非空时结合参考图改图或图生图"
    )
    n: int = Field(default=1, ge=1, le=10, description="生成图片张数")
    size: str | None = Field(default=None, min_length=1, description="图片尺寸或分辨率档位，如 1024x1024、1K、2K、4K、auto；省略时由接口默认")
    aspect_ratio: str | None = Field(default=None, min_length=1, description="画面宽高比，如 1:1、16:9、9:16、4:3、3:4；省略时由接口默认")
    quality: str | None = Field(default=None, min_length=1, description="画面质量，如 auto、low、medium、high、standard、hd；省略时由接口默认")
    background: str | None = Field(default=None, min_length=1, description="背景设置，如 auto、transparent、opaque；省略时由接口默认")
    output_format: Literal["png", "jpeg", "webp"] | None = Field(default=None, description="输出图片格式；省略时由接口默认")
    style: str | None = Field(default=None, min_length=1, description="画面风格，如 vivid、natural；省略时由接口默认")
    response_format: Literal["b64_json", "url"] | None = Field(default=None, description="返回格式；省略时不发送该字段，兼容默认返回 b64_json 的模型")
    workspace_path: str | None = Field(default=None, min_length=1, description="可选：将生成的图片同时保存到共享工作区的相对路径")
    overwrite: bool = Field(default=False, description="保存到 workspace_path 且同名文件已存在时，是否覆盖已有文件")
    inspect: bool = Field(default=False, description="是否将生成的图片并入当前多模态上下文查看（默认 false）")


def _workspace_destinations(path: str, count: int, extensions: list[str]) -> list[str]:
    if count == 1:
        return [path]
    pure = PurePosixPath(path.replace("\\", "/"))
    stem = pure.stem or "image"
    parent = str(pure.parent)
    prefix = "" if parent in ("", ".") else parent.rstrip("/") + "/"
    return [f"{prefix}{stem}_{i + 1}{pure.suffix or f'.{extensions[i]}'}" for i in range(count)]


@asynccontextmanager
async def _client_scope(
    config: ImageSettings, client: httpx.AsyncClient | None
) -> AsyncIterator[httpx.AsyncClient]:
    if client is not None:
        yield client
        return
    created = httpx.AsyncClient(timeout=config.timeout, proxy=config.proxy, trust_env=False)
    try:
        yield created
    finally:
        await created.aclose()


async def _load_reference(
    context: ToolContext, ref: ReferenceImage, reader: MediaReader
) -> tuple[bytes, str, str]:
    if ref.generated_id is not None:
        generated = context.generated_media.get(ref.generated_id)
        if generated is None:
            raise ValueError(f"参考图 generated_id ({ref.generated_id}) 不存在或已过期")
        if not generated.mime_type.startswith("image/"):
            raise ValueError(f"参考图 generated_id ({ref.generated_id}) 不是图片")
        content = generated.content
    elif ref.workspace_path is not None:
        denied = context.check_tool(
            "workspace__read_file", {"path": ref.workspace_path, "offset": 0, "limit": 65_536}
        )
        if denied is not None:
            raise PermissionError(denied.message or "当前会话未开放共享工作区读取权限")
        if context.read_workspace is None:
            raise ValueError("共享工作区读取服务不可用")
        content = await context.read_workspace(ref.workspace_path)
        if len(content) > reader.settings.media_max_bytes:
            raise ValueError("参考图超过媒体体积上限")
    elif ref.media_url is not None:
        content, _ = await reader.download(ref.media_url)
    else:
        read_req = ReadMedia(
            message_id=ref.message_id,
            user_id=ref.user_id,
            group_avatar=ref.group_avatar,
            forward_path=ref.forward_path,
            include_forwards=ref.include_forwards,
            indexes=[ref.index] if ref.message_id is not None else None,
        )
        denied = context.check_tool("qq__read_media", read_req.model_dump(mode="json"))
        if denied is not None:
            raise PermissionError(denied.message or "当前会话未开放读取参考图所需的媒体权限")
        selection = await media_segments(context, read_req)
        if len(selection.segments) != 1:
            raise ValueError("未找到指定的参考图媒体段")
        content = (await reader.read(selection.segments[0], context.napcat)).content
    mime, ext = detect_image_format(content)
    return content, mime, ext


async def _send_protocol_request(
    client: httpx.AsyncClient,
    config: ImageSettings,
    request: GenerateImageInput,
    references: list[tuple[bytes, str, str]],
) -> httpx.Response:
    base = config.endpoint_base()
    headers = config.request_headers()
    protocol = config.protocol

    if protocol == "openai_images":
        optional = {
            name: val
            for name in _OPTIONAL_PARAM_NAMES
            if (val := getattr(request, name)) is not None
        }
        if references:
            form = {"model": config.model, "prompt": request.prompt, "n": str(request.n)}
            form.update({k: str(v) for k, v in optional.items()})
            field = "image" if len(references) == 1 else "image[]"
            files = [(field, (f"image_{i}.{ext}", data, mime)) for i, (data, mime, ext) in enumerate(references)]
            mp_headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
            return await client.post(
                f"{base}/images/edits", headers=mp_headers, data=form, files=files, timeout=config.timeout
            )
        endpoint = f"{base}/images/generations"
        body: JsonObject = {"model": config.model, "prompt": request.prompt, "n": request.n, **optional}
    elif protocol == "chat_completions":
        content_val: JsonValue = (
            request.prompt
            if not references
            else [
                {"type": "text", "text": request.prompt},
                *({"type": "image_url", "image_url": {"url": _encode_data_url(d, m)}} for d, m, _ in references),
            ]
        )
        body = {
            "model": config.model,
            "stream": False,
            "modalities": ["image", "text"],
            "messages": [{"role": "user", "content": content_val}],
        }
        img_cfg: JsonObject = {}
        if ratio := _resolve_aspect_ratio(request):
            img_cfg["aspect_ratio"] = ratio
        if img_size := _resolve_gemini_image_size(request.size):
            img_cfg["image_size"] = img_size
        if img_cfg:
            body["image_config"] = img_cfg
        endpoint = f"{base}/chat/completions"
    elif protocol == "responses":
        input_val: JsonValue = (
            request.prompt
            if not references
            else [{
                "role": "user",
                "content": [
                    {"type": "input_text", "text": request.prompt},
                    *({"type": "input_image", "image_url": _encode_data_url(d, m)} for d, m, _ in references),
                ],
            }]
        )
        tool_spec: JsonObject = {
            "type": "image_generation",
            "action": "edit" if references else "generate",
            **{k: v for k in ("size", "quality", "background", "output_format") if (v := getattr(request, k)) is not None},
        }
        body = {
            "model": config.model,
            "stream": False,
            "store": False,
            "input": input_val,
            "tools": [tool_spec],
            "tool_choice": {"type": "image_generation"},
        }
        endpoint = f"{base}/responses"
    elif protocol == "gemini":
        model_path = _gemini_model_path(config.model)
        parts: list[JsonValue] = [
            {"text": request.prompt},
            *(
                {"inlineData": {"mimeType": m, "data": base64.b64encode(d).decode("ascii")}}
                for d, m, _ in references
            ),
        ]
        gen_cfg: JsonObject = {"responseModalities": ["TEXT", "IMAGE"]}
        img_cfg = {}
        if ratio := _resolve_aspect_ratio(request):
            img_cfg["aspectRatio"] = ratio
        if img_size := _resolve_gemini_image_size(request.size):
            img_cfg["imageSize"] = img_size
        if img_cfg:
            gen_cfg["imageConfig"] = img_cfg
        body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": gen_cfg}
        endpoint = f"{base}/models/{model_path}:generateContent"
    elif protocol == "xai_images":
        body = {"model": config.model, "prompt": request.prompt, "n": request.n}
        if ratio := _resolve_aspect_ratio(request):
            body["aspect_ratio"] = ratio
        if res := _resolve_xai_resolution(request.size):
            body["resolution"] = res
        if request.quality is not None:
            body["quality"] = request.quality
        if request.response_format is not None:
            body["response_format"] = request.response_format
        if len(references) == 1:
            body["image"] = {"type": "image_url", "url": _encode_data_url(references[0][0], references[0][1])}
        elif len(references) > 1:
            body["images"] = [{"type": "image_url", "url": _encode_data_url(d, m)} for d, m, _ in references]
        endpoint = f"{base}/images/{'edits' if references else 'generations'}"
    elif protocol == "ark_images":
        body = {"model": config.model, "prompt": request.prompt}
        if len(references) == 1:
            body["image"] = _encode_data_url(references[0][0], references[0][1])
        elif len(references) > 1:
            body["image"] = [_encode_data_url(d, m) for d, m, _ in references]
        if request.size is not None:
            body["size"] = request.size
        if request.response_format is not None:
            body["response_format"] = request.response_format
        endpoint = f"{base}/images/generations"
    else:
        ds_content: list[JsonValue] = [
            *({"image": _encode_data_url(d, m)} for d, m, _ in references),
            {"text": request.prompt},
        ]
        body = {"model": config.model, "input": {"messages": [{"role": "user", "content": ds_content}]}}
        params: JsonObject = {}
        if request.n > 1:
            params["n"] = request.n
        if ds_size := _dashscope_size(request.size):
            params["size"] = ds_size
        if params:
            body["parameters"] = params
        suffix = "/services/aigc/multimodal-generation/generation"
        endpoint = base if base.endswith(suffix) else f"{base}{suffix}"

    return await client.post(endpoint, headers=headers, json=body, timeout=config.timeout)


def _parse_error_response(content: bytes) -> tuple[JsonObject, str]:
    snippet = content[:_MAX_ERROR_BODY_BYTES]
    try:
        return JSON_OBJECT.validate_json(snippet), ""
    except ValueError:
        text = snippet[:4096].decode("utf-8", errors="replace").strip()
        return {}, "" if text.startswith(("<html", "<!DOCTYPE", "<!doctype")) else text


async def _post_image_request(
    client: httpx.AsyncClient,
    config: ImageSettings,
    request: GenerateImageInput,
    references: list[tuple[bytes, str, str]],
) -> JsonObject:
    secrets = _collect_secrets(config)

    def raise_payload_error(prefix: str, payload: JsonObject, retry_after: float | None = None) -> None:
        details = _image_error_metadata(payload, secrets=secrets)
        raise _ImageRequestError(
            prefix + (f"；{details}" if details else ""),
            retryable=not _is_permanent_image_error(payload),
            retry_after=retry_after,
        )

    try:
        async with asyncio.timeout(config.timeout):
            response = await _send_protocol_request(client, config, request, references)
        retry_after = retry_after_seconds(response.headers.get("retry-after"))
        if response.is_error:
            error_obj, fallback_text = _parse_error_response(response.content)
            details = _image_error_metadata(error_obj, secrets=secrets, fallback_text=fallback_text)
            if response.status_code in (400, 404, 405, 422):
                ep = protocol_endpoint_label(config.protocol, has_references=bool(references))
                message = (
                    f"生图接口返回 HTTP {response.status_code}（协议 {config.protocol}，端点 {ep}）"
                    + (f"；{details}" if details else "")
                    + "；请确认当前模型与所选接口协议匹配"
                )
            else:
                message = f"生图接口返回 HTTP {response.status_code}（协议 {config.protocol}）" + (
                    f"；{details}" if details else ""
                )
            raise _ImageRequestError(
                message,
                retryable=(response.status_code in (408, 409, 429) or response.status_code >= 500)
                and not _is_permanent_image_error(error_obj),
                retry_after=retry_after,
            )
        payload = JSON_OBJECT.validate_json(response.content)
        if payload.get("error"):
            raise_payload_error("生图接口返回错误", payload, retry_after)
        if config.protocol == "responses" and payload.get("status") == "failed":
            raise_payload_error("生图响应执行失败", payload)
        if config.protocol == "dashscope":
            output = payload.get("output")
            has_code = isinstance(payload.get("code"), str) and bool(payload.get("code"))
            if (has_code and not isinstance(output, dict)) or (
                isinstance(output, dict) and output.get("task_status") == "FAILED"
            ):
                raise_payload_error("生图接口返回错误", payload)
        return payload
    except _ImageRequestError:
        raise
    except TimeoutError:
        raise _ImageRequestError("生图接口请求超时", retryable=True) from None
    except httpx.HTTPError as exc:
        retryable = isinstance(
            exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, httpx.ProxyError)
        )
        raise _ImageRequestError(f"生图接口连接失败（{type(exc).__name__}）", retryable=retryable) from None
    except ValueError:
        raise _ImageRequestError("生图接口响应不是有效 JSON 对象", retryable=True) from None


def _extract_image_entry(entry: JsonValue) -> _ExtractedImage | None:
    if isinstance(entry, str) and entry.strip():
        return _ExtractedImage(url=entry.strip())
    if not isinstance(entry, dict):
        return None
    revised = entry.get("revised_prompt")
    rp = revised if isinstance(revised, str) and revised else None
    if isinstance(b64 := entry.get("b64_json") or entry.get("b64"), str) and b64:
        return _ExtractedImage(b64=b64, revised_prompt=rp)
    image_url = entry.get("image_url")
    if isinstance(image_url, str) and image_url.strip():
        return _ExtractedImage(url=image_url.strip(), revised_prompt=rp)
    if isinstance(image_url, dict) and isinstance(u := image_url.get("url"), str) and u.strip():
        return _ExtractedImage(url=u.strip(), revised_prompt=rp)
    if isinstance(src := entry.get("source"), dict):
        if isinstance(d := src.get("data"), str) and d:
            return _ExtractedImage(b64=d, revised_prompt=rp)
        if isinstance(u := src.get("url"), str) and u.strip():
            return _ExtractedImage(url=u.strip(), revised_prompt=rp)
    inline = entry.get("inlineData") or entry.get("inline_data")
    if isinstance(inline, dict) and isinstance(d := inline.get("data"), str) and d:
        return _ExtractedImage(b64=d, revised_prompt=rp)
    if isinstance(u := entry.get("url") or entry.get("image"), str) and u.strip():
        return _ExtractedImage(url=u.strip(), revised_prompt=rp)
    return None


def _extract_list(raw_items: JsonValue) -> list[_ExtractedImage]:
    if not isinstance(raw_items, list):
        return []
    return [item for entry in raw_items if (item := _extract_image_entry(entry)) is not None]


def _extract_chat_images(payload: JsonObject) -> list[_ExtractedImage]:
    choices = payload.get("choices")
    if not isinstance(choices, list):
        return []
    extracted: list[_ExtractedImage] = []
    for choice in choices:
        if not isinstance(choice, dict) or not isinstance(msg := choice.get("message"), dict):
            continue
        before = len(extracted)
        extracted.extend(_extract_list(msg.get("images")))
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and (
                    part.get("type") in ("image_url", "image", "output_image")
                    or "inlineData" in part
                    or "inline_data" in part
                ):
                    if item := _extract_image_entry(part):
                        extracted.append(item)
        elif isinstance(content, str) and len(extracted) == before:
            urls = [m.group(1).strip() for m in _MARKDOWN_IMAGE.finditer(content)]
            if not urls:
                urls = [m.group(0) for m in _INLINE_DATA_IMAGE.finditer(content)]
            extracted.extend(_ExtractedImage(url=u) for u in urls)
    return extracted


def _extract_gemini_images(payload: JsonObject) -> list[_ExtractedImage]:
    extracted: list[_ExtractedImage] = []
    pf = payload.get("promptFeedback")
    block = (
        raw_b
        if isinstance(pf, dict) and isinstance(raw_b := pf.get("blockReason"), str) and raw_b in _GEMINI_BLOCK_REASONS
        else None
    )
    if isinstance(candidates := payload.get("candidates"), list):
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            if block is None and isinstance(fr := cand.get("finishReason"), str) and fr in _GEMINI_BLOCK_REASONS:
                block = fr
            content = cand.get("content")
            parts = content.get("parts") if isinstance(content, dict) else None
            if not isinstance(parts, list):
                continue
            for part in parts:
                if not isinstance(part, dict) or part.get("thought") is True:
                    continue
                inline = part.get("inlineData") or part.get("inline_data")
                if isinstance(inline, dict) and isinstance(d := inline.get("data"), str) and d:
                    extracted.append(_ExtractedImage(b64=d))
    if not extracted and block is not None:
        raise _ImageRequestError(f"生图请求被上游安全策略拦截（{block}）", retryable=False)
    return extracted


def _extract_dashscope_images(payload: JsonObject) -> list[_ExtractedImage]:
    output = payload.get("output")
    if not isinstance(output, dict):
        return []
    extracted: list[_ExtractedImage] = []
    if isinstance(choices := output.get("choices"), list):
        for choice in choices:
            msg = choice.get("message") if isinstance(choice, dict) else None
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                extracted.extend(
                    _ExtractedImage(url=img.strip())
                    for part in content
                    if isinstance(part, dict) and isinstance(img := part.get("image"), str) and img.strip()
                )
    return extracted or _extract_list(output.get("results"))


def _extract_images(config: ImageSettings, payload: JsonObject) -> list[_ExtractedImage]:
    protocol = config.protocol
    if protocol in ("openai_images", "xai_images", "ark_images"):
        return _extract_list(payload.get("data"))
    if protocol == "chat_completions":
        return _extract_chat_images(payload)
    if protocol == "responses":
        outputs = payload.get("output")
        if not isinstance(outputs, list):
            return []
        return [
            _ExtractedImage(
                b64=res,
                revised_prompt=rp if isinstance(rp := item.get("revised_prompt"), str) and rp else None,
            )
            for item in outputs
            if isinstance(item, dict)
            and item.get("type") == "image_generation_call"
            and isinstance(res := item.get("result"), str)
            and res
        ]
    if protocol == "gemini":
        return _extract_gemini_images(payload)
    return _extract_dashscope_images(payload)


async def _fetch_and_extract(
    http_client: httpx.AsyncClient,
    config: ImageSettings,
    request: GenerateImageInput,
    references: list[tuple[bytes, str, str]],
    *,
    max_retries: int,
    context: ToolContext | None = None,
) -> list[_ExtractedImage] | ToolResult:
    for retry in range(max_retries + 1):
        if context is not None:
            if context.cancelled():
                return ToolResult(status="cancelled", message="当前轮次已停止")
            if denied := context.recheck():
                return denied
        try:
            payload = await _post_image_request(http_client, config, request, references)
            return _extract_images(config, payload)
        except _ImageRequestError as error:
            if not error.retryable or retry == max_retries:
                suffix = f"；已重试 {retry} 次" if retry else ""
                return ToolResult.failure(f"{error}{suffix}", "ImageGenerationError")
            await asyncio.sleep(retry_delay(retry + 1, error.retry_after))
    return ToolResult.failure("生图接口请求失败", "ImageGenerationError")


async def _decode_entries(
    entries: Sequence[_ExtractedImage],
    *,
    limit: int,
    config: ImageSettings,
    media_reader: MediaReader,
    http_client: httpx.AsyncClient,
    context: ToolContext | None = None,
    keep_partial: bool = False,
) -> tuple[list[DecodedImage], list[str]] | ToolResult:
    decoded: list[DecodedImage] = []
    warnings: list[str] = []
    total_bytes = 0
    max_bytes = media_reader.settings.media_max_bytes
    for entry in entries:
        if len(decoded) >= limit:
            break
        if context is not None:
            if context.cancelled():
                return ToolResult(status="cancelled", message="当前轮次已停止")
            if denied := context.recheck():
                return denied
        try:
            if entry.b64 is not None:
                content = _decode_base64_image(entry.b64, max_bytes)
            elif entry.url is not None:
                if entry.url.lower().startswith("data:"):
                    content = _decode_base64_image(_parse_data_url_b64(entry.url), max_bytes)
                else:
                    content, _ = await media_reader.download(
                        entry.url,
                        client=http_client if config.proxy else None,
                        proxy=config.proxy,
                        timeout=config.timeout,
                        max_redirects=10,
                    )
            else:
                continue
            if len(content) > max_bytes:
                raise ValueError("生成的图片超过媒体大小上限")
            mime, ext = detect_image_format(content)
        except (ValueError, httpx.HTTPError, OSError, TimeoutError) as exc:
            if keep_partial and decoded:
                warnings.append(f"后续图片解码/下载失败（{exc}），已保留前 {len(decoded)}/{limit} 张图片")
                break
            return ToolResult.failure(str(exc), "ImageGenerationError")
        if total_bytes + len(content) > max_bytes:
            if keep_partial and decoded:
                warnings.append(f"累计图片体积超过上限，已保留前 {len(decoded)}/{limit} 张图片")
                break
            return ToolResult.failure("生成的图片超过媒体大小上限", "ImageGenerationError")
        total_bytes += len(content)
        decoded.append((content, mime, ext, entry.revised_prompt))
    if not decoded:
        return ToolResult.failure("生图接口未返回可解析的图片内容", "ImageGenerationError")
    return decoded, warnings


async def preview_image(
    config: ImageSettings,
    prompt: str,
    *,
    size: str | None = None,
    aspect_ratio: str | None = None,
    napcat_settings: NapCatSettings | None = None,
    reader: MediaReader | None = None,
    client: httpx.AsyncClient | None = None,
) -> ImagePreviewResult | ToolResult:
    """按已保存的生图设置发起一次测试文生图；不依赖 enabled 开关，不重试，不落盘。"""
    if not config.endpoint_base():
        return ToolResult.failure("请先填写有效的生图接口地址", "InvalidConfiguration")
    if not config.model.strip():
        return ToolResult.failure("请先选择或填写生图模型名称", "InvalidConfiguration")
    if not (clean_prompt := prompt.strip()):
        return ToolResult.failure("测试提示词不能为空", "ValidationError")

    media_reader = reader or MediaReader(napcat_settings)
    request = GenerateImageInput(prompt=clean_prompt, size=size, aspect_ratio=aspect_ratio)
    started = time.monotonic()
    async with _client_scope(config, client) as http_client:
        fetched = await _fetch_and_extract(http_client, config, request, [], max_retries=0)
        if isinstance(fetched, ToolResult):
            return fetched
        if not fetched:
            return ToolResult.failure("生图接口未返回有效图片数据", "ImageGenerationError")
        outcome = await _decode_entries(
            fetched, limit=1, config=config, media_reader=media_reader, http_client=http_client
        )
        if isinstance(outcome, ToolResult):
            return outcome
        content, mime, _ext, revised = outcome[0][0]
        return ImagePreviewResult(
            content=content,
            mime_type=mime,
            protocol=config.protocol,
            endpoint=protocol_endpoint_label(config.protocol, has_references=False),
            elapsed_ms=max(1, int((time.monotonic() - started) * 1000)),
            revised_prompt=revised,
        )


def build_tools(
    get_image_settings: Callable[[], ImageSettings],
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

    async def generate(context: ToolContext, request: GenerateImageInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := context.recheck():
            return denied
        config = get_image_settings()
        if not config.enabled or not config.base_url.strip() or not config.model.strip():
            return ToolResult.failure("生图服务尚未启用或未完成配置", "PermissionDenied")
        if request.workspace_path is not None:
            if denied := check_write_path(context, request.workspace_path, request.overwrite):
                return denied
            if context.write_workspace is None:
                return ToolResult.failure("工作区文件写入服务不可用", "WorkspaceError")

        references: list[tuple[bytes, str, str]] = []
        try:
            for ref in request.images:
                if context.cancelled():
                    return ToolResult(status="cancelled", message="当前轮次已停止")
                if denied := context.recheck():
                    return denied
                references.append(await _load_reference(context, ref, media_reader))
        except PermissionError as exc:
            return ToolResult.failure(str(exc), "PermissionDenied")

        async with _client_scope(config, client) as http_client:
            rounds = request.n if config.protocol in _SINGLE_OUTPUT_PROTOCOLS else 1
            tasks = [
                _fetch_and_extract(
                    http_client, config, request, references,
                    max_retries=config.max_retries, context=context,
                )
                for _ in range(rounds)
            ]
            batch_results = [await tasks[0]] if rounds == 1 else list(await asyncio.gather(*tasks))

            extracted: list[_ExtractedImage] = []
            failures: list[ToolResult] = []
            for item in batch_results:
                if isinstance(item, ToolResult):
                    failures.append(item)
                else:
                    extracted.extend(item)
            if not extracted:
                cancelled = next((f for f in failures if f.status == "cancelled"), None)
                return cancelled or (
                    failures[0]
                    if failures
                    else ToolResult.failure("生图接口未返回有效图片数据", "ImageGenerationError")
                )

            outcome = await _decode_entries(
                extracted,
                limit=request.n,
                config=config,
                media_reader=media_reader,
                http_client=http_client,
                context=context,
                keep_partial=True,
            )
            if isinstance(outcome, ToolResult):
                return outcome
            decoded, warnings = outcome
            if failures:
                warnings.insert(
                    0, f"共发起 {rounds} 次并发请求，其中 {len(failures)} 次失败：{failures[0].message}"
                )

            paths: list[str] = []
            if request.workspace_path is not None:
                destinations = _workspace_destinations(
                    request.workspace_path, len(decoded), [ext for _, _, ext, _ in decoded]
                )
                # 多图写入前逐一校验所有实际目标路径，避免写入一半被参数策略拒绝。
                for dest in destinations:
                    if denied := check_write_path(context, dest, request.overwrite):
                        return denied
                for dest, (content, _, _, _) in zip(destinations, decoded, strict=True):
                    if context.cancelled():
                        return ToolResult(status="cancelled", message="当前轮次已停止")
                    if denied := context.recheck():
                        return denied
                    await context.save_workspace_bytes(dest, content, overwrite=request.overwrite)
                    paths.append(dest)

            images_out: list[JsonValue] = []
            media_out: list[JsonValue] = []
            for idx, (content, mime, _ext, revised) in enumerate(decoded):
                gen_id = f"gen_{uuid4().hex[:12]}"
                remember_generated(context.generated_media, GeneratedMedia(gen_id, content, mime))
                info: JsonObject = {"generated_id": gen_id, "mime_type": mime, "size": len(content)}
                if revised is not None:
                    info["revised_prompt"] = revised
                if idx < len(paths):
                    info["workspace_path"] = paths[idx]
                images_out.append(info)
                if request.inspect:
                    media_out.append({
                        "type": "image",
                        "mime_type": mime,
                        "base64": base64.b64encode(content).decode("ascii"),
                    })

            result_data: JsonObject = {
                "mode": "edits" if references else "generations",
                "protocol": config.protocol,
                "images": images_out,
            }
            if ignored := _ignored_parameters(config.protocol, request):
                result_data["ignored_parameters"] = [name for name in ignored]
            if warnings:
                result_data["warnings"] = [item for item in warnings]
            if media_out:
                result_data["media"] = media_out
            return ToolResult.success(result_data)

    return [
        ToolDefinition(
            "image__generate",
            (
                "生成或编辑图片。不传 images 时文生图；传入 images 时结合参考图改图"
                "（支持消息图片、QQ/群头像、任意公网图片 URL、工作区图片或 generated_id）。"
                "返回的 generated_id 可直接用于 qq__send_message 或修改头像。"
            ),
            "image",
            model_binding(GenerateImageInput, generate),
            title="生成或编辑图片",
        )
    ]
