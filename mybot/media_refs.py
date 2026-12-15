"""生图与生视频共用的参考图加载、错误脱敏与辅助函数。"""

import base64
import math
import re
from collections.abc import Mapping, Sequence
from typing import Literal

from pydantic import Field, model_validator

from .contracts import JSON_OBJECT, JsonObject, Model, ToolContext
from .diagnostics import remote_error_metadata, sanitize_error_message
from .napcat.arguments import ReadMedia
from .napcat.media import MediaReader, detect_image_format
from .napcat.tools import media_segments
from .resilience import (
    RATE_LIMIT_COOLDOWN_CAP_SECONDS,
    parse_retry_after_raw,
    permanent_request_error,
)

_SENSITIVE_HEADER_KEYS = ("auth", "key", "token", "secret", "cookie")
_MAX_ERROR_BODY_BYTES = 65_536
_MAX_ERROR_MESSAGE_CHARS = 300

_PERMANENT_STATUS_CODES = frozenset({
    "INVALID_ARGUMENT",
    "UNAUTHENTICATED",
    "PERMISSION_DENIED",
    "NOT_FOUND",
    "FAILED_PRECONDITION",
    "OUT_OF_RANGE",
    "UNIMPLEMENTED",
    "InvalidApiKey",
    "InvalidParameter",
    "AccessDenied",
    "ModelNotFound",
    "DataInspectionFailed",
    "BadRequest.EmptyInput",
    "BadRequest.TooLarge",
    "INVALID_INPUT",
    "POLICY_VIOLATION",
    "SAFETY_BLOCKED",
    "INSUFFICIENT_CREDITS",
    "AUTH_EXPIRED",
})
_KNOWN_ERROR_CODES = _PERMANENT_STATUS_CODES | frozenset({
    "RESOURCE_EXHAUSTED",
    "INTERNAL",
    "UNAVAILABLE",
    "DEADLINE_EXCEEDED",
    "Throttling",
    "Throttling.RateQuota",
    "Throttling.AllocationQuota",
    "InternalError",
    "ServiceUnavailable",
})

VideoReferenceRole = Literal["start_frame", "end_frame", "reference"]


def encode_data_url(content: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(content).decode('ascii')}"


def collect_secrets(api_key: str, headers: Mapping[str, str]) -> tuple[str, ...]:
    tokens: list[str] = [api_key.strip()] if api_key.strip() else []
    for name, value in headers.items():
        if any(marker in name.lower() for marker in _SENSITIVE_HEADER_KEYS):
            if cleaned := value.strip():
                tokens.append(cleaned)
                stripped = re.sub(r"(?i)^bearer\s+", "", cleaned).strip()
                if stripped and stripped != cleaned:
                    tokens.append(stripped)
    return tuple(sorted({item for item in tokens if len(item) >= 4}, key=len, reverse=True))


def sanitize_media_error(raw: str, secrets: Sequence[str] = ()) -> str:
    text = raw
    for secret in secrets:
        text = text.replace(secret, "[REDACTED]")
    return sanitize_error_message(text, max_chars=_MAX_ERROR_MESSAGE_CHARS)


def parse_error_response(content: bytes) -> tuple[JsonObject, str]:
    snippet = content[:_MAX_ERROR_BODY_BYTES]
    try:
        return JSON_OBJECT.validate_json(snippet), ""
    except ValueError:
        text = snippet[:4096].decode("utf-8", errors="replace").strip()
        return {}, "" if text.startswith(("<html", "<!DOCTYPE", "<!doctype")) else text


def extract_error_codes(data: JsonObject) -> list[str]:
    err = data.get("error")
    out = data.get("output")
    candidates = (
        err.get("status") if isinstance(err, dict) else None,
        err.get("code") if isinstance(err, dict) else None,
        data.get("code"),
        out.get("code") if isinstance(out, dict) else None,
    )
    return [item for item in candidates if isinstance(item, str)]


def media_error_metadata(
    data: JsonObject, *, secrets: Sequence[str] = (), fallback_text: str = ""
) -> str:
    parts: list[str] = []
    if base := remote_error_metadata(data):
        parts.append(sanitize_media_error(base, secrets))
    parts.extend(code for code in extract_error_codes(data) if code in _KNOWN_ERROR_CODES)
    raw_msg = next(
        (
            msg
            for box in (data.get("error"), data, data.get("output"))
            if isinstance(box, dict) and isinstance(msg := box.get("message"), str) and msg.strip()
        ),
        fallback_text,
    )
    if not raw_msg and isinstance(err_msg := data.get("error_message"), str) and err_msg.strip():
        raw_msg = err_msg
    if raw_msg:
        clean_msg = sanitize_media_error(raw_msg, secrets)
        if clean_msg and not any(clean_msg in existing for existing in parts):
            parts.append(clean_msg)
    return "；".join(dict.fromkeys(parts))


def is_permanent_media_error(data: JsonObject) -> bool:
    return permanent_request_error(data) or any(
        code in _PERMANENT_STATUS_CODES for code in extract_error_codes(data)
    )


def media_http_error(
    status: int, body: bytes, retry_after_header: str | None, *, secrets: Sequence[str]
) -> tuple[str, bool, float | None]:
    """返回脱敏错误详情、是否在本次调用重试和等待秒数。"""
    error, fallback = parse_error_response(body)
    details = media_error_metadata(error, secrets=secrets, fallback_text=fallback)
    retry_after = parse_retry_after_raw(retry_after_header) or None
    retryable = (status in (408, 409, 429) or status >= 500) and not is_permanent_media_error(error)
    if retry_after is not None and status == 429:
        hint = f"至少等待 {math.ceil(retry_after)} 秒后再试"
        details = f"{details}；{hint}" if details else hint
        # 长冷却直接告知调用方，不能把服务端要求的最短等待时间截短后重试。
        if retry_after >= RATE_LIMIT_COOLDOWN_CAP_SECONDS:
            retryable = False
    elif retry_after is not None:
        retry_after = min(retry_after, RATE_LIMIT_COOLDOWN_CAP_SECONDS)
    return details, retryable, retry_after


class ReferenceImage(Model):
    message_id: str | None = Field(
        default=None, min_length=1, description="当前会话消息 ID；引用消息或合并转发中的图片"
    )
    index: int = Field(default=0, ge=0, description="消息内媒体的零起点索引，仅配合 message_id 使用")
    forward_path: list[str] = Field(
        default_factory=list, description="消息内嵌套转发路径，仅配合 message_id 使用"
    )
    include_forwards: bool = Field(
        default=True, description="是否展开消息内合并转发中的媒体，仅配合 message_id 使用"
    )
    user_id: str | None = Field(
        default=None, pattern=r"^[1-9][0-9]*$", description="引用指定 QQ 号的公开头像"
    )
    group_avatar: bool = Field(default=False, description="引用当前目标群的群头像")
    media_url: str | None = Field(
        default=None, min_length=1, description="引用任意无凭据公网 HTTP/HTTPS 图片 URL"
    )
    workspace_path: str | None = Field(
        default=None, min_length=1, description="引用共享工作区内的图片相对路径"
    )
    generated_id: str | None = Field(
        default=None, min_length=1, description="引用当前会话已生成的图片 ID"
    )

    @model_validator(mode="after")
    def validate_source(self) -> ReferenceImage:
        sources = sum((
            bool(self.message_id),
            bool(self.user_id),
            self.group_avatar,
            bool(self.media_url),
            bool(self.workspace_path),
            bool(self.generated_id),
        ))
        if sources != 1:
            raise ValueError(
                "每张参考图必须且只能指定 message_id、user_id、group_avatar、"
                "media_url、workspace_path 或 generated_id 一种来源"
            )
        if (self.index != 0 or self.forward_path) and self.message_id is None:
            raise ValueError("index 与 forward_path 只能配合 message_id 使用")
        return self


class VideoReferenceImage(ReferenceImage):
    role: VideoReferenceRole | None = Field(
        default=None,
        description="参考图角色：start_frame（首帧）、end_frame（尾帧）或 reference（主体/风格参考）；省略时按顺序自动推导",
    )


async def load_reference_image(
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
