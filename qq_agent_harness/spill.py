"""工具输出入库控长与会话级有界溢写缓冲；在写入上下文前完成截断，避免事后改写破坏前缀缓存。"""

from __future__ import annotations

import json
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass

from .contracts import JsonObject, JsonValue, ToolResult

DEFAULT_SPILL_MAX_ENTRIES = 128
DEFAULT_SPILL_MAX_BYTES = 32 * 1024 * 1024
DEFAULT_SPILL_READ_LIMIT = 32_000
MAX_SPILL_READ_LIMIT = 128_000
MESSAGE_PREVIEW_MAX_CHARS = 2_000

EXEMPT_OUTPUT_GATE_TOOLS = frozenset(
    {"qq__read_spill", "qq__search_tools", "skill__load", "subagent__inspect"}
)
_ALLOWED_MEDIA_KEYS = frozenset(
    {
        "type",
        "kind",
        "mime_type",
        "base64",
        "url",
        "name",
        "filename",
        "size",
        "size_bytes",
        "generated_id",
        "index",
        "source",
        "notice",
    }
)
_MAX_MEDIA_META_STRING_CHARS = 2048


@dataclass(frozen=True)
class SpillEntry:
    spill_id: str
    tool_name: str
    created_at: float
    total_chars: int
    content: str
    size_bytes: int


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix = "\n[... 溢写原文超过单条内存上限，末尾已截断 ...]"
    suffix_bytes = len(suffix.encode("utf-8"))
    keep = max(0, max_bytes - suffix_bytes)
    clipped = encoded[:keep].decode("utf-8", errors="ignore")
    return clipped + suffix


def _is_standard_media_list(value: JsonValue) -> bool:
    if not isinstance(value, list):
        return False
    for item in value:
        if not isinstance(item, dict):
            return False
        if not set(item).issubset(_ALLOWED_MEDIA_KEYS):
            return False
        media_type = item.get("type") if isinstance(item.get("type"), str) else item.get("kind")
        if not isinstance(media_type, str) or not isinstance(item.get("mime_type"), str):
            return False
        has_media_identity = (
            isinstance(item.get("base64"), str)
            or isinstance(item.get("url"), str)
            or isinstance(item.get("generated_id"), str)
            or isinstance(item.get("notice"), str)
            or (isinstance(item.get("size"), int) and not isinstance(item.get("size"), bool))
            or (
                isinstance(item.get("size_bytes"), int)
                and not isinstance(item.get("size_bytes"), bool)
            )
        )
        if not has_media_identity:
            return False
        for key, val in item.items():
            if key != "base64" and isinstance(val, str) and len(val) > _MAX_MEDIA_META_STRING_CHARS:
                return False
    return True


class OutputSpillStore:
    """按会话隔离的有界内存 LRU 溢写区；供模型按需通过 qq__read_spill 分段回读完整原文。"""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_SPILL_MAX_ENTRIES,
        max_bytes: int = DEFAULT_SPILL_MAX_BYTES,
    ) -> None:
        self.max_entries = max(1, max_entries)
        self.max_bytes = max(4096, max_bytes)
        self._entries: OrderedDict[str, SpillEntry] = OrderedDict()
        self._total_bytes = 0

    @property
    def count(self) -> int:
        return len(self._entries)

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def put(self, tool_name: str, content: str) -> SpillEntry:
        bounded_content = _truncate_utf8_bytes(content, self.max_bytes)
        size = len(bounded_content.encode("utf-8"))
        spill_id = "sp_" + uuid.uuid4().hex[:10]
        entry = SpillEntry(
            spill_id=spill_id,
            tool_name=tool_name,
            created_at=time.time(),
            total_chars=len(bounded_content),
            content=bounded_content,
            size_bytes=size,
        )
        self._entries[spill_id] = entry
        self._entries.move_to_end(spill_id)
        self._total_bytes += size
        while len(self._entries) > 1 and (
            len(self._entries) > self.max_entries or self._total_bytes > self.max_bytes
        ):
            _, oldest = self._entries.popitem(last=False)
            self._total_bytes -= oldest.size_bytes
        return entry

    def get(self, spill_id: str) -> SpillEntry | None:
        entry = self._entries.get(spill_id)
        if entry is not None:
            self._entries.move_to_end(spill_id)
        return entry

    def read(
        self, spill_id: str, *, offset: int = 0, limit: int = DEFAULT_SPILL_READ_LIMIT
    ) -> JsonObject | None:
        entry = self.get(spill_id)
        if entry is None:
            return None
        start = max(0, offset)
        step = max(1, min(limit, MAX_SPILL_READ_LIMIT))
        end = min(entry.total_chars, start + step)
        chunk = entry.content[start:end]
        return {
            "spill_id": entry.spill_id,
            "tool": entry.tool_name,
            "offset": start,
            "limit": step,
            "returned_chars": len(chunk),
            "total_chars": entry.total_chars,
            "has_more": end < entry.total_chars,
            "next_offset": end if end < entry.total_chars else None,
            "content": chunk,
        }

    def clear(self) -> None:
        self._entries.clear()
        self._total_bytes = 0


def _build_preview(raw_text: str, max_chars: int) -> tuple[str, int] | None:
    body_budget = max(512, max_chars - 320)
    head_len = max(320, int(body_budget * 0.78))
    tail_len = max(128, body_budget - head_len)
    if head_len + tail_len >= len(raw_text):
        return None
    omitted = len(raw_text) - head_len - tail_len
    preview = (
        raw_text[:head_len]
        + f"\n\n[... 工具输出过长，已省略中间 {omitted} 字符（总长 {len(raw_text)} 字符）...]\n\n"
        + raw_text[-tail_len:]
    )
    return preview, head_len


def gate_tool_output(
    tool_name: str,
    result: ToolResult,
    *,
    max_chars: int,
    store: OutputSpillStore | None = None,
) -> tuple[ToolResult, str | None]:
    """入库控长闸门：超过 max_chars 时保留首尾预览并把完整原文转存到 OutputSpillStore。"""
    if tool_name in EXEMPT_OUTPUT_GATE_TOOLS or max_chars <= 0:
        return result, None

    # 1. 处理无 data 但 message 异常超长的报错/回执，避免绕过闸门撑爆上下文。
    if result.data is None:
        if len(result.message) <= max_chars:
            return result, None
        built = _build_preview(result.message, max_chars)
        if built is None:
            return result, None
        preview, head_len = built
        spill_id = store.put(tool_name, result.message).spill_id if store is not None else None
        gated_data: JsonObject = {
            "truncated": True,
            "total_chars": len(result.message),
            "preview": preview,
        }
        if spill_id is not None:
            gated_data["spill_id"] = spill_id
            gated_data["hint"] = (
                f"完整消息已转存，如需查看省略部分请调用 qq__read_spill(spill_id='{spill_id}', "
                f"offset={head_len}, limit={DEFAULT_SPILL_READ_LIMIT})"
            )
        return (
            ToolResult(
                status=result.status,
                data=gated_data,
                error_type=result.error_type,
                message="工具返回消息超长，已保留首尾预览并转存完整原文",
            ),
            spill_id,
        )

    preserved_media: JsonValue | None = None
    payload_for_text: JsonValue = result.data
    if (
        isinstance(result.data, dict)
        and "media" in result.data
        and _is_standard_media_list(result.data["media"])
    ):
        preserved_media = result.data["media"]
        payload_for_text = {key: value for key, value in result.data.items() if key != "media"}

    raw_text = (
        payload_for_text
        if isinstance(payload_for_text, str)
        else json.dumps(payload_for_text, ensure_ascii=False)
    )
    msg_over = len(result.message) > max(MESSAGE_PREVIEW_MAX_CHARS, max_chars // 2)
    if len(raw_text) <= max_chars and not msg_over:
        return result, None

    if len(raw_text) <= max_chars and msg_over:
        spill_id = store.put(tool_name, result.message).spill_id if store is not None else None
        clipped_msg = (
            result.message[:MESSAGE_PREVIEW_MAX_CHARS]
            + f"…（已省略其余 {len(result.message) - MESSAGE_PREVIEW_MAX_CHARS} 字符）"
        )
        if spill_id:
            clipped_msg += f" [spill_id={spill_id}]"
        return (
            ToolResult(
                status=result.status,
                data=result.data,
                error_type=result.error_type,
                message=clipped_msg,
            ),
            spill_id,
        )

    # 先判断截断后是否确实能缩短，避免早退前写入孤儿溢写条目。
    built = _build_preview(raw_text, max_chars)
    if built is None:
        return result, None
    preview, head_len = built

    spill_id = store.put(tool_name, raw_text).spill_id if store is not None else None
    gated_data = {
        "truncated": True,
        "total_chars": len(raw_text),
        "preview": preview,
    }
    if spill_id is not None:
        gated_data["spill_id"] = spill_id
        gated_data["hint"] = (
            f"完整输出已转存，如需查看省略部分请调用 qq__read_spill(spill_id='{spill_id}', "
            f"offset={head_len}, limit={DEFAULT_SPILL_READ_LIMIT})"
        )
    if preserved_media is not None:
        gated_data["media"] = preserved_media

    safe_message = result.message or "工具输出超长，已保留首尾预览并转存完整原文"
    if len(safe_message) > MESSAGE_PREVIEW_MAX_CHARS:
        safe_message = safe_message[:MESSAGE_PREVIEW_MAX_CHARS] + "…"

    gated_result = ToolResult(
        status=result.status,
        data=gated_data,
        error_type=result.error_type,
        message=safe_message,
    )
    return gated_result, spill_id
