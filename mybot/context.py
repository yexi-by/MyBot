"""强类型上下文账本、分项 token/字节计量、冷缓存零开销瘦身与路由切换处理。"""

from __future__ import annotations

import copy
import json
import math
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from .contracts import JSON_OBJECT, JsonObject, JsonValue
from .resilience import (
    CompactionError,
    ContextLimitError,
    ContextWindowExceeded,
    ProviderError,
    is_context_overflow,
)
from .spill import OutputSpillStore

__all__ = [
    "COLD_PRUNE_PREVIEW_CHARS",
    "COLD_TRIM_MIN_RATIO",
    "CompactionError",
    "ContextEntry",
    "ContextLedger",
    "ContextLimitError",
    "ContextWindowExceeded",
    "ItemKind",
    "ItemNote",
    "MediaInput",
    "ModelReply",
    "ModelResponse",
    "ProviderError",
    "SummaryOrigin",
    "ToolCall",
    "ToolGroup",
    "UsageDetails",
    "chunk_entries_for_summary",
    "estimate_payload_bytes",
    "estimate_text_tokens",
    "estimate_tokens",
    "is_context_overflow",
    "usage_details",
    "visible_data",
]

ItemKind = Literal[
    "system",
    "wake",
    "knowledge",
    "history",
    "background",
    "media",
    "notice",
    "output",
    "tool_result",
    "boundary",
    "summary",
    "transfer",
]

COLD_PRUNE_PREVIEW_CHARS = 2_000
COLD_TRIM_MIN_RATIO = 0.40
_COLD_PRUNE_EXEMPT_TOOLS = frozenset(
    {"skill__load", "qq__search_tools", "qq__read_spill", "subagent__inspect"}
)
_PCM_AUDIO_FORMATS = frozenset({"wav", "pcm", "aiff", "aif"})
_TRANSFER_PREFIX = "此前会话资料（已切换模型）：\n"


@dataclass(frozen=True)
class UsageDetails:
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    reasoning_tokens: int | None = None


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: JsonObject
    invalid: bool = False


@dataclass
class ModelReply:
    text: str = ""
    calls: list[ToolCall] = field(default_factory=list)
    truncated: bool = False


@dataclass
class ModelResponse:
    reply: ModelReply
    output: list[JsonObject]
    input_tokens: int | None
    output_tokens: int | None
    cached_tokens: int | None = None
    reasoning_tokens: int | None = None
    summary: str = ""


@dataclass
class MediaInput:
    kind: Literal["image", "audio", "video", "file"]
    mime_type: str
    base64: str
    filename: str = ""


SummaryOrigin = Literal["", "turn", "pre_expiry"]


@dataclass(frozen=True)
class ItemNote:
    """面向只读投影的条目标注视图；只含元信息，不含正文。"""

    kind: ItemKind
    turn: int
    at: float
    origin: SummaryOrigin = ""
    model: str = ""
    pruned: bool = False
    spill_ref: str | None = None


@dataclass
class ToolGroup:
    group_id: str
    turn: int
    expected: set[str]
    received: set[str] = field(default_factory=set)
    calls: list[ToolCall] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return self.expected == self.received


def _b64_bytes(encoded: str) -> int:
    return max(0, len(encoded) * 3 // 4)


def _data_uri_b64_bytes(uri: str) -> int:
    return _b64_bytes(uri.partition(",")[2])


def estimate_payload_bytes(value: JsonValue) -> int:
    """无 JSON 序列化的轻量字节估算，用于替代热路径全量 json.dumps。"""
    if isinstance(value, str):
        if value.isascii():
            return len(value) + 2
        return len(value.encode("utf-8")) + 2
    if isinstance(value, dict):
        return 2 + sum(
            estimate_payload_bytes(key) + estimate_payload_bytes(item) + 2
            for key, item in value.items()
        )
    if isinstance(value, list):
        return 2 + sum(estimate_payload_bytes(item) + 1 for item in value)
    if value is None or isinstance(value, bool):
        return 5
    return len(str(value))


def estimate_text_tokens(text: str) -> int:
    """区分 ASCII/JSON 与 CJK 的快速本地估算（C 级字节统计，无外部 tokenizer 依赖）。"""
    if not text:
        return 0
    total = len(text)
    if text.isascii():
        return max(1, math.ceil(total / 3.5))
    ascii_chars = len(text.encode("ascii", "ignore"))
    non_ascii_chars = total - ascii_chars
    return max(1, math.ceil(ascii_chars / 3.5 + non_ascii_chars * 0.85))


def _estimate_audio_tokens(encoded: str, fmt: str) -> int:
    raw_bytes = _b64_bytes(encoded)
    if fmt.strip().lower() in _PCM_AUDIO_FORMATS:
        # 未压缩 PCM/WAV（如 44.1kHz 16-bit mono ≈ 88 KB/s，~30 tok/s => ~3000 B/tok）
        return max(256, math.ceil(raw_bytes / 3000))
    # 压缩音频（MP3/OGG/AAC/OPUS/M4A/FLAC 等）
    return max(256, math.ceil(raw_bytes / 1000))


def estimate_tokens(value: JsonValue) -> int:
    """内容感知 token 估算；原生媒体按单独预算计量，不把 base64 当文本。"""
    if isinstance(value, dict):
        kind = value.get("type")
        if kind in ("image_url", "input_image"):
            return 1024
        if kind == "input_audio":
            audio = value.get("input_audio")
            if isinstance(audio, dict) and isinstance(encoded := audio.get("data"), str):
                raw_fmt = audio.get("format")
                fmt = raw_fmt if isinstance(raw_fmt, str) else ""
                return _estimate_audio_tokens(encoded, fmt)
            return 256
        if kind == "input_file":
            file_data = value.get("file_data")
            raw_bytes = _data_uri_b64_bytes(file_data) if isinstance(file_data, str) else 0
            return max(256, math.ceil(raw_bytes / 1024)) if raw_bytes else 256
        if kind == "file":
            file_obj = value.get("file")
            file_data = file_obj.get("file_data") if isinstance(file_obj, dict) else None
            raw_bytes = _data_uri_b64_bytes(file_data) if isinstance(file_data, str) else 0
            return max(256, math.ceil(raw_bytes / 1024)) if raw_bytes else 256
        if kind in ("input_video", "video_url"):
            url = value.get("video_url")
            if isinstance(url, dict):
                url = url.get("url")
            raw_bytes = _data_uri_b64_bytes(url) if isinstance(url, str) else 0
            return max(1024, math.ceil(raw_bytes / 2048)) if raw_bytes else 1024
        return 2 + sum(
            estimate_text_tokens(key) + estimate_tokens(item) for key, item in value.items()
        )
    if isinstance(value, list):
        return 1 + sum(estimate_tokens(item) for item in value)
    if isinstance(value, str):
        return estimate_text_tokens(value)
    return max(1, math.ceil(len(json.dumps(value, ensure_ascii=False)) / 3.5))


def visible_data(value: JsonValue) -> JsonValue:
    """摘要与跨协议转移只接收可见内容；推理正文、加密推理与内联媒体负载不进入摘要。"""
    if isinstance(value, dict):
        kind = value.get("type")
        if kind == "reasoning":
            return None
        if kind in ("image_url", "input_image", "input_audio", "input_video", "video_url"):
            return {"type": kind, "media": "原生媒体内容省略"}
        if kind in ("input_file", "file"):
            filename = value.get("filename")
            if not isinstance(filename, str) and isinstance(fobj := value.get("file"), dict):
                filename = fobj.get("filename")
            out: JsonObject = {"type": kind, "media": "原生文件内容省略"}
            if isinstance(filename, str) and filename:
                out["filename"] = filename
            return out
        return {
            key: visible_data(item)
            for key, item in value.items()
            if key not in ("reasoning_content", "reasoning_details", "encrypted_content")
        }
    if isinstance(value, list):
        return [
            visible_data(item)
            for item in value
            if not (isinstance(item, dict) and item.get("type") == "reasoning")
        ]
    return value


def _nonneg_int(source: JsonObject, key: str) -> int | None:
    value = source.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def usage_details(data: JsonObject, protocol: str) -> UsageDetails:
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return UsageDetails()
    if protocol == "chat_completions":
        input_tokens = _nonneg_int(usage, "prompt_tokens")
        output_tokens = _nonneg_int(usage, "completion_tokens")
        prompt_details = usage.get("prompt_tokens_details")
        cached = (
            _nonneg_int(prompt_details, "cached_tokens")
            if isinstance(prompt_details, dict)
            else None
        )
        if cached is None:
            cached = _nonneg_int(usage, "prompt_cache_hit_tokens")
        comp_details = usage.get("completion_tokens_details")
        reasoning = (
            _nonneg_int(comp_details, "reasoning_tokens")
            if isinstance(comp_details, dict)
            else None
        )
        return UsageDetails(input_tokens, output_tokens, cached, reasoning)
    input_tokens = _nonneg_int(usage, "input_tokens")
    output_tokens = _nonneg_int(usage, "output_tokens")
    in_details = usage.get("input_tokens_details")
    cached = _nonneg_int(in_details, "cached_tokens") if isinstance(in_details, dict) else None
    out_details = usage.get("output_tokens_details")
    reasoning = (
        _nonneg_int(out_details, "reasoning_tokens") if isinstance(out_details, dict) else None
    )
    return UsageDetails(input_tokens, output_tokens, cached, reasoning)


@dataclass
class ContextEntry:
    """账本中的单条强类型上下文记录。"""

    entry_id: str
    kind: ItemKind
    turn: int
    epoch: int
    at: float
    payload: JsonObject
    pinned: bool = False
    pruned: bool = False
    accepted: bool = False
    spill_ref: str | None = None
    call_id: str | None = None
    tool_name: str | None = None
    group_id: str | None = None
    origin: SummaryOrigin = ""
    model: str = ""
    media_bytes: int = 0
    est_tokens: int = 0
    est_bytes: int = 0

    def __post_init__(self) -> None:
        if self.est_tokens <= 0:
            self.est_tokens = estimate_tokens(self.payload)
        if self.est_bytes <= 0:
            self.est_bytes = estimate_payload_bytes(self.payload)

    def recompute_tokens(self) -> int:
        self.est_tokens = estimate_tokens(self.payload)
        self.est_bytes = estimate_payload_bytes(self.payload)
        return self.est_tokens

    def to_note(self) -> ItemNote:
        return ItemNote(
            kind=self.kind,
            turn=self.turn,
            at=self.at,
            origin=self.origin,
            model=self.model,
            pruned=self.pruned,
            spill_ref=self.spill_ref,
        )


def _plan_compact_tool_result_text(
    raw: str,
    *,
    tool_name: str | None,
    spill_ref: str | None,
    has_spill_store: bool,
) -> tuple[JsonObject, str | None, str | None] | None:
    """为历史轮次工具结果规划保留换行与缩进的预览回执，不提前写入 spill_store。"""
    if len(raw) <= COLD_PRUNE_PREVIEW_CHARS + 160:
        return None
    status = "ok"
    error_type: JsonValue = None
    message = ""
    detected_spill = spill_ref
    preview_source = raw
    try:
        parsed = JSON_OBJECT.validate_json(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        if isinstance(s := parsed.get("status"), str):
            status = s
        error_type = parsed.get("error_type")
        if isinstance(m := parsed.get("message"), str):
            message = m
        data = parsed.get("data")
        if isinstance(data, dict):
            if isinstance(sid := data.get("spill_id"), str) and sid:
                detected_spill = sid
            if isinstance(prev := data.get("preview"), str) and prev:
                preview_source = prev
            else:
                preview_source = json.dumps(data, ensure_ascii=False)
        elif data is not None:
            preview_source = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)

    # 保留原始换行与缩进，避免破坏代码、日志、表格或堆栈可读性。
    snippet = preview_source[:COLD_PRUNE_PREVIEW_CHARS].rstrip()
    if len(preview_source) > COLD_PRUNE_PREVIEW_CHARS:
        snippet += "…"
    compact_message = message or "历史轮次工具回执已冷缓存瘦身"
    if len(compact_message) > 200:
        compact_message = compact_message[:200] + "…"
    compact: JsonObject = {
        "status": status,
        "pruned": True,
        "tool": tool_name or "",
        "message": compact_message,
        "summary": snippet,
    }
    if error_type is not None:
        compact["error_type"] = error_type
    if detected_spill:
        compact["spill_id"] = detected_spill
    probe_encoded = json.dumps(compact, ensure_ascii=False)
    if len(probe_encoded) + 40 >= len(raw):
        return None
    pending_spill_source: str | None = None
    if detected_spill is None and has_spill_store:
        pending_spill_source = preview_source
        probe_with_id = {**compact, "spill_id": "sp_000000000000"}
        if len(json.dumps(probe_with_id, ensure_ascii=False)) >= len(raw):
            return None
    return compact, detected_spill, pending_spill_source


def _split_oversized_entry(entry: ContextEntry, item: JsonValue, budget: int) -> list[JsonValue]:
    """将单条超出分片预算的条目按最终序列化 token 安全切分为多个合法 JSON 片段。"""
    raw = json.dumps(item, ensure_ascii=False)
    pieces: list[JsonValue] = []
    remaining = raw
    part_idx = 0
    while remaining:
        part_idx += 1
        low = 1
        high = min(len(remaining), max(64, budget * 4))
        while low < high:
            mid = (low + high + 1) // 2
            probe: JsonObject = {
                "kind": entry.kind,
                "turn": entry.turn,
                "part": part_idx,
                "content": remaining[:mid],
            }
            if estimate_text_tokens(json.dumps([probe], ensure_ascii=False)) <= budget:
                low = mid
            else:
                high = mid - 1
        pieces.append(
            {
                "kind": entry.kind,
                "turn": entry.turn,
                "part": part_idx,
                "content": remaining[:low],
            }
        )
        remaining = remaining[low:]
    return pieces


def chunk_entries_for_summary(
    entries: list[ContextEntry], *, max_chunk_tokens: int
) -> list[str]:
    """按完整 ContextEntry 边界分块；单条超限时安全拆分，确保每片严格低于预算。"""
    budget = max(256, max_chunk_tokens)
    chunks: list[str] = []
    current_items: list[JsonValue] = []
    current_tokens = 2

    for entry in entries:
        item = visible_data(entry.payload)
        if item is None:
            continue
        single_wire = estimate_text_tokens(json.dumps([item], ensure_ascii=False))
        units: list[JsonValue] = (
            _split_oversized_entry(entry, item, max(128, budget - 8))
            if single_wire > budget
            else [item]
        )
        for unit in units:
            unit_wire = estimate_text_tokens(json.dumps(unit, ensure_ascii=False)) + 2
            if current_items and current_tokens + unit_wire > budget:
                chunks.append(json.dumps(current_items, ensure_ascii=False))
                current_items = [unit]
                current_tokens = 2 + unit_wire
            else:
                current_items.append(unit)
                current_tokens += unit_wire

    if current_items:
        chunks.append(json.dumps(current_items, ensure_ascii=False))
    return chunks


def _unwrap_transfer_payloads(entry: ContextEntry) -> list[JsonValue]:
    """跨协议往返切换时展开既有 transfer 条目，避免多层 JSON 套娃。"""
    if entry.kind == "transfer" and isinstance(content := entry.payload.get("content"), str):
        if content.startswith(_TRANSFER_PREFIX):
            raw_json = content[len(_TRANSFER_PREFIX) :]
            try:
                parsed = json.loads(raw_json)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                return parsed
    vis = visible_data(entry.payload)
    return [vis] if vis is not None else []


class ContextLedger:
    """单一事实来源的会话上下文账本：维护强类型条目、工具组、轻量计量与冷缓存瘦身。"""

    def __init__(self, system: str, conversation: str) -> None:
        self.epoch = 1
        self.turn = 1
        self.turn_open = True
        self.version = 0
        self.prunes = 0
        self.compactions = 0
        self.last_request_at = 0.0
        self.last_usage = UsageDetails()
        # (last_actual_total_tokens, base_est_at_anchor, extra_est_at_anchor)
        self.usage_anchor: tuple[int, int, int] | None = None
        self.tools_est_tokens = 0
        self.prompt_tokens_total = 0
        self.cached_tokens_total = 0
        self.groups: dict[str, ToolGroup] = {}
        self.entries: list[ContextEntry] = []

        self.append("system", {"role": "system", "content": system}, pinned=True)
        self.append("wake", {"role": "user", "content": conversation})

    @property
    def system_prompt(self) -> str:
        content = self.entries[0].payload.get("content") if self.entries else ""
        return content if isinstance(content, str) else ""

    @property
    def items(self) -> list[JsonObject]:
        return [entry.payload for entry in self.entries]

    @property
    def media_bytes(self) -> int:
        return sum(entry.media_bytes for entry in self.entries if entry.turn == self.turn)

    def approx_bytes(self) -> int:
        return sum(entry.est_bytes for entry in self.entries)

    def has_incomplete_groups(self) -> bool:
        return any(not group.complete for group in self.groups.values())

    def contains(self, kind: ItemKind) -> bool:
        return any(entry.kind == kind for entry in self.entries)

    def note_for_payload(self, item: JsonObject) -> ItemNote | None:
        for entry in self.entries:
            if entry.payload is item:
                return entry.to_note()
        return None

    def append(
        self,
        kind: ItemKind,
        payload: JsonObject,
        *,
        pinned: bool = False,
        spill_ref: str | None = None,
        call_id: str | None = None,
        tool_name: str | None = None,
        group_id: str | None = None,
        origin: SummaryOrigin = "",
        model: str = "",
        media_bytes: int = 0,
    ) -> ContextEntry:
        entry = ContextEntry(
            entry_id=uuid.uuid4().hex[:12],
            kind=kind,
            turn=self.turn,
            epoch=self.epoch,
            at=time.time(),
            payload=payload,
            pinned=pinned,
            spill_ref=spill_ref,
            call_id=call_id,
            tool_name=tool_name,
            group_id=group_id,
            origin=origin,
            model=model,
            media_bytes=media_bytes,
        )
        self.entries.append(entry)
        self.version += 1
        return entry

    def insert_before_current_wake(
        self,
        kind: ItemKind,
        payload: JsonObject,
        *,
        pinned: bool = False,
    ) -> ContextEntry:
        entry = ContextEntry(
            entry_id=uuid.uuid4().hex[:12],
            kind=kind,
            turn=self.turn,
            epoch=self.epoch,
            at=time.time(),
            payload=payload,
            pinned=pinned,
        )
        if kind == "knowledge":
            # 知识库固定紧随 system 置于不可变静态前缀区，跨 Epoch 压缩依然命中缓存。
            old_indices = [
                i for i, existing in enumerate(self.entries) if existing.kind == "knowledge"
            ]
            prefix_mutated = bool(old_indices) or len(self.entries) > 2
            for idx in reversed(old_indices):
                del self.entries[idx]
            self.entries.insert(1 if self.entries else 0, entry)
            if prefix_mutated:
                self.last_usage = UsageDetails()
                self.usage_anchor = None
                self.last_request_at = 0.0
            self.version += 1
            return entry

        pos = next(
            (
                idx
                for idx, existing in enumerate(self.entries)
                if existing.turn == self.turn and existing.kind == "wake"
            ),
            len(self.entries),
        )
        self.entries.insert(pos, entry)
        self.version += 1
        return entry

    def update_system(self, system: str) -> bool:
        if not self.entries:
            self.append("system", {"role": "system", "content": system}, pinned=True)
            return True
        if self.entries[0].payload.get("content") == system:
            return False
        self.entries[0] = ContextEntry(
            entry_id=uuid.uuid4().hex[:12],
            kind="system",
            turn=self.turn,
            epoch=self.epoch,
            at=time.time(),
            payload={"role": "system", "content": system},
            pinned=True,
        )
        self.last_usage = UsageDetails()
        self.last_request_at = 0.0
        self.usage_anchor = None
        self.version += 1
        return True

    @staticmethod
    def _convert_media_payload(
        payload: JsonObject,
        *,
        target_protocol: str,
        target_modalities: Sequence[str],
    ) -> tuple[JsonObject | None, int]:
        """切换路由时转换原生媒体格式，对目标模型不支持的模态降级为文本占位。"""
        parts = payload.get("content")
        if not isinstance(parts, list):
            return None, 0
        text_type = "text" if target_protocol == "chat_completions" else "input_text"
        converted: list[JsonValue] = []
        media_bytes = 0
        for part in parts:
            if not isinstance(part, dict):
                continue
            pkind = part.get("type")
            if pkind in ("text", "input_text") and isinstance(text := part.get("text"), str):
                converted.append({"type": text_type, "text": text})
            elif pkind in ("image_url", "input_image"):
                url = part.get("image_url")
                if isinstance(url, dict):
                    url = url.get("url")
                if not isinstance(url, str) or not url:
                    continue
                if "image" not in target_modalities:
                    converted.append({"type": text_type, "text": "[当前备选模型不支持图片输入，已省略]"})
                    continue
                media_bytes += _data_uri_b64_bytes(url)
                converted.append(
                    {"type": "image_url", "image_url": {"url": url}}
                    if target_protocol == "chat_completions"
                    else {"type": "input_image", "image_url": url}
                )
            elif pkind == "input_audio" and isinstance(aud := part.get("input_audio"), dict):
                if "audio" not in target_modalities:
                    converted.append({"type": text_type, "text": "[当前备选模型不支持音频输入，已省略]"})
                    continue
                if isinstance(data_str := aud.get("data"), str):
                    media_bytes += _b64_bytes(data_str)
                converted.append({"type": "input_audio", "input_audio": dict(aud)})
            elif pkind in ("input_file", "file"):
                if pkind == "input_file":
                    fname = part.get("filename")
                    fdata = part.get("file_data")
                else:
                    fobj = part.get("file")
                    fname = fobj.get("filename") if isinstance(fobj, dict) else None
                    fdata = fobj.get("file_data") if isinstance(fobj, dict) else None
                if not isinstance(fdata, str) or not fdata:
                    continue
                filename = fname if isinstance(fname, str) and fname else "attachment"
                if "file" not in target_modalities:
                    converted.append(
                        {
                            "type": text_type,
                            "text": f"[当前备选模型不支持文件输入（{filename}），已省略]",
                        }
                    )
                    continue
                media_bytes += _data_uri_b64_bytes(fdata)
                converted.append(
                    {"type": "file", "file": {"filename": filename, "file_data": fdata}}
                    if target_protocol == "chat_completions"
                    else {"type": "input_file", "filename": filename, "file_data": fdata}
                )
            elif pkind in ("input_video", "video_url"):
                url = part.get("video_url")
                if isinstance(url, dict):
                    url = url.get("url")
                if not isinstance(url, str) or not url:
                    continue
                if "video" not in target_modalities:
                    converted.append({"type": text_type, "text": "[当前备选模型不支持视频输入，已省略]"})
                    continue
                media_bytes += _data_uri_b64_bytes(url)
                converted.append(
                    {"type": "video_url", "video_url": {"url": url}}
                    if target_protocol == "chat_completions"
                    else {"type": "input_video", "video_url": url}
                )
        if not converted:
            return None, 0
        return {"role": "user", "content": converted}, media_bytes

    def reset_for_route_change(
        self,
        system: str,
        *,
        source_protocol: str | None = None,
        target_protocol: str | None = None,
        target_modalities: Sequence[str] | None = None,
    ) -> None:
        """切换路由：同协议保留原始结构化消息与时间线；跨协议按原顺序折叠并展开既有 transfer 防套娃。"""
        self.epoch += 1
        self.last_usage = UsageDetails()
        self.last_request_at = 0.0
        self.usage_anchor = None

        system_entry = ContextEntry(
            entry_id=uuid.uuid4().hex[:12],
            kind="system",
            turn=self.turn,
            epoch=self.epoch,
            at=time.time(),
            payload={"role": "system", "content": system},
            pinned=True,
        )

        # 同协议切换：直接保留原始结构化消息、工具组与时间顺序，仅剥离跨模型不兼容的推理签名字段与不支持的模态。
        if source_protocol is not None and target_protocol is not None and source_protocol == target_protocol:
            kept: list[ContextEntry] = [system_entry]
            for entry in self.entries[1:]:
                if entry.kind == "output":
                    if entry.payload.get("type") == "reasoning":
                        continue
                    cleaned = {
                        k: copy.deepcopy(v)
                        for k, v in entry.payload.items()
                        if k not in ("reasoning_content", "reasoning_details", "encrypted_content")
                    }
                    kept.append(
                        ContextEntry(
                            entry_id=entry.entry_id,
                            kind=entry.kind,
                            turn=entry.turn,
                            epoch=entry.epoch,
                            at=entry.at,
                            payload=cleaned,
                            pinned=entry.pinned,
                            pruned=entry.pruned,
                            spill_ref=entry.spill_ref,
                            call_id=entry.call_id,
                            tool_name=entry.tool_name,
                            group_id=entry.group_id,
                            origin=entry.origin,
                            model=entry.model,
                            media_bytes=entry.media_bytes,
                        )
                    )
                    continue
                if entry.kind == "media" and not entry.pruned and target_modalities is not None:
                    converted_payload, converted_bytes = self._convert_media_payload(
                        entry.payload,
                        target_protocol=target_protocol,
                        target_modalities=target_modalities,
                    )
                    if converted_payload is None:
                        continue
                    kept.append(
                        ContextEntry(
                            entry_id=entry.entry_id,
                            kind="media",
                            turn=entry.turn,
                            epoch=entry.epoch,
                            at=entry.at,
                            payload=converted_payload,
                            accepted=entry.accepted,
                            group_id=entry.group_id,
                            media_bytes=converted_bytes,
                        )
                    )
                    continue
                kept.append(entry)
            self.entries = kept
            live_groups = {
                e.group_id
                for e in kept
                if e.group_id is not None and e.kind in ("output", "tool_result")
            }
            self.groups = {gid: grp for gid, grp in self.groups.items() if gid in live_groups}
            self.version += 1
            return

        # 跨协议切换：固定最新知识库，按原时间线交替输出折叠历史块与本轮保留的原始消息/媒体，防倒置与套娃。
        pinned_knowledge = [entry for entry in self.entries[1:] if entry.kind == "knowledge"][-1:]
        knowledge_ids = {entry.entry_id for entry in self.entries[1:] if entry.kind == "knowledge"}
        self.groups.clear()

        new_entries: list[ContextEntry] = [system_entry, *pinned_knowledge]
        pending_transfer: list[JsonValue] = []

        def flush_transfer() -> None:
            if not pending_transfer:
                return
            new_entries.append(
                ContextEntry(
                    entry_id=uuid.uuid4().hex[:12],
                    kind="transfer",
                    turn=self.turn,
                    epoch=self.epoch,
                    at=time.time(),
                    payload={
                        "role": "user",
                        "content": _TRANSFER_PREFIX
                        + json.dumps(pending_transfer, ensure_ascii=False),
                    },
                )
            )
            pending_transfer.clear()

        for entry in self.entries[1:]:
            if entry.entry_id in knowledge_ids:
                continue
            preserve_as_live = self.turn_open and entry.turn == self.turn and (
                entry.kind == "wake" or (entry.kind == "media" and not entry.pruned)
            )
            if not preserve_as_live:
                pending_transfer.extend(_unwrap_transfer_payloads(entry))
                continue
            flush_transfer()
            if (
                entry.kind == "media"
                and target_protocol is not None
                and target_modalities is not None
            ):
                converted_payload, converted_bytes = self._convert_media_payload(
                    entry.payload,
                    target_protocol=target_protocol,
                    target_modalities=target_modalities,
                )
                if converted_payload is not None:
                    new_entries.append(
                        ContextEntry(
                            entry_id=entry.entry_id,
                            kind="media",
                            turn=self.turn,
                            epoch=self.epoch,
                            at=entry.at,
                            payload=converted_payload,
                            accepted=entry.accepted,
                            media_bytes=converted_bytes,
                        )
                    )
            else:
                new_entries.append(
                    ContextEntry(
                        entry_id=entry.entry_id,
                        kind=entry.kind,
                        turn=self.turn,
                        epoch=self.epoch,
                        at=entry.at,
                        payload=copy.deepcopy(entry.payload),
                        accepted=entry.accepted,
                        media_bytes=entry.media_bytes,
                    )
                )
        flush_transfer()
        self.entries = new_entries
        self.version += 1

    def register_group(self, calls: list[ToolCall]) -> ToolGroup:
        group_id = uuid.uuid4().hex[:12]
        group = ToolGroup(
            group_id=group_id,
            turn=self.turn,
            expected={call.id for call in calls},
            calls=list(calls),
        )
        self.groups[group_id] = group
        return group

    def find_open_group_for_call(self, call_id: str) -> ToolGroup | None:
        for group in reversed(list(self.groups.values())):
            if call_id in group.expected:
                return group
        return None

    def is_cache_cold(self, cold_seconds: int, *, now: float | None = None) -> bool:
        if cold_seconds <= 0:
            return False
        if self.last_request_at <= 0.0:
            return True
        current = time.monotonic() if now is None else now
        return current - self.last_request_at >= cold_seconds

    def conversation_est_tokens(self) -> int:
        return sum(entry.est_tokens for entry in self.entries)

    def conversation_tokens(self) -> int:
        return self.conversation_est_tokens()

    def tools_tokens(self) -> int:
        return self.tools_est_tokens

    def total_tokens(self, *, extra_est: int = 0) -> int:
        """上次真实 API usage + 新增条目估算；无锚点或历史被缩减后直接返回当前估算。"""
        base_est = self.conversation_est_tokens() + self.tools_est_tokens
        if self.usage_anchor is not None:
            actual, anchor_base_est, anchor_extra_est = self.usage_anchor
            if base_est >= anchor_base_est:
                return max(
                    0, actual + (base_est - anchor_base_est) + (extra_est - anchor_extra_est)
                )
        return max(0, base_est + extra_est)

    def update_usage(
        self,
        details: UsageDetails,
        *,
        sent_body_est: int,
        post_step_est: int,
        tools_est: int,
        action_est: int = 0,
    ) -> None:
        self.last_usage = details
        self.last_request_at = time.monotonic()
        self.tools_est_tokens = max(0, tools_est)
        if details.input_tokens is not None and details.input_tokens > 0:
            self.prompt_tokens_total += details.input_tokens
            if details.cached_tokens is not None:
                self.cached_tokens_total += details.cached_tokens
            output_tokens = (
                details.output_tokens
                if details.output_tokens is not None
                else max(0, post_step_est - sent_body_est)
            )
            anchor_extra = max(0, action_est)
            anchor_base = max(0, post_step_est - anchor_extra)
            self.usage_anchor = (
                details.input_tokens + output_tokens,
                anchor_base,
                anchor_extra,
            )

    @staticmethod
    def _plan_unload_media_parts(
        entry: ContextEntry, *, text_type: str, reason: str | None = None
    ) -> list[JsonValue] | None:
        parts = entry.payload.get("content")
        if not isinstance(parts, list):
            return None
        new_parts: list[JsonValue] = []
        item_changed = False

        def _placeholder(kind_label: str, kb: int, name_suffix: str = "") -> JsonObject:
            if reason is None:
                text = f"[历史{kind_label}{name_suffix}（约 {kb} KB）已冷缓存卸载；需要时可重新读取]"
            else:
                text = f"[{kind_label}{name_suffix}（约 {kb} KB）未能被模型接口解析，已卸载：{reason}]"
            return {"type": text_type, "text": text}

        for part in parts:
            if not isinstance(part, dict):
                new_parts.append(part)
                continue
            pkind = part.get("type")
            if pkind in ("image_url", "input_image"):
                url = part.get("image_url")
                if isinstance(url, dict):
                    url = url.get("url")
                kb = max(1, _data_uri_b64_bytes(url if isinstance(url, str) else "") // 1024)
                new_parts.append(_placeholder("图片", kb))
                item_changed = True
            elif pkind == "input_audio" and isinstance(aud := part.get("input_audio"), dict):
                encoded = aud.get("data")
                kb = max(1, _b64_bytes(encoded) // 1024) if isinstance(encoded, str) else 1
                new_parts.append(_placeholder("音频", kb))
                item_changed = True
            elif pkind in ("input_file", "file"):
                fobj = part.get("file") if pkind == "file" else part
                fdata = fobj.get("file_data") if isinstance(fobj, dict) else None
                fname = fobj.get("filename") if isinstance(fobj, dict) else None
                kb = max(1, _data_uri_b64_bytes(fdata) // 1024) if isinstance(fdata, str) else 1
                label = f" {fname}" if isinstance(fname, str) and fname else ""
                new_parts.append(_placeholder("文件", kb, label))
                item_changed = True
            elif pkind in ("input_video", "video_url"):
                url = part.get("video_url")
                if isinstance(url, dict):
                    url = url.get("url")
                kb = max(1, _data_uri_b64_bytes(url if isinstance(url, str) else "") // 1024)
                new_parts.append(_placeholder("视频", kb))
                item_changed = True
            else:
                new_parts.append(part)
        return new_parts if item_changed else None

    @classmethod
    def _unload_media_entry(
        cls, entry: ContextEntry, *, text_type: str, reason: str | None = None
    ) -> bool:
        new_parts = cls._plan_unload_media_parts(entry, text_type=text_type, reason=reason)
        if new_parts is None:
            return False
        entry.payload["content"] = new_parts
        entry.pruned = True
        entry.media_bytes = 0
        entry.recompute_tokens()
        return True

    def mark_inputs_accepted(self) -> None:
        """以成功请求划分输入批次，一轮中每次工具回填都会形成新批次。"""
        for entry in self.entries:
            entry.accepted = True

    def discard_rejected_inputs(self) -> None:
        """上游未指出具体片段，移除本次新增输入，保留已执行动作的回执和调用配对。"""
        kept: list[ContextEntry] = []
        for entry in self.entries:
            if entry.accepted or entry.pinned or entry.kind in ("output", "summary", "transfer"):
                kept.append(entry)
            elif entry.kind == "tool_result":
                key = "output" if "output" in entry.payload else "content"
                raw = entry.payload[key]
                assert isinstance(raw, str)
                result = JSON_OBJECT.validate_json(raw)
                entry.payload[key] = json.dumps(
                    {
                        "status": result["status"],
                        "error_type": result.get("error_type"),
                        "message": "模型接口拒绝了本批输入，工具结果正文已移除。",
                    },
                    ensure_ascii=False,
                )
                entry.pruned = True
                entry.spill_ref = None
                entry.recompute_tokens()
                kept.append(entry)
        self.entries = kept
        self.usage_anchor = None
        self.version += 1

    def unload_unaccepted_media(self, *, protocol: str, reason: str) -> int:
        """卸载尚未被模型接受的媒体载荷并替换为错误说明，避免坏媒体永久阻塞后续对话。"""
        text_type = "text" if protocol == "chat_completions" else "input_text"
        unloaded = 0
        for entry in self.entries:
            if entry.kind == "media" and not entry.pruned and not entry.accepted:
                if self._unload_media_entry(entry, text_type=text_type, reason=reason):
                    unloaded += 1
        if unloaded:
            self.version += 1
            self.usage_anchor = None
        return unloaded

    def cold_trim(
        self,
        *,
        protocol: str,
        protect_turn: int | None = None,
        allow_current_turn_old_groups: bool = False,
        spill_store: OutputSpillStore | None = None,
        min_savings_percent: int = 0,
        min_savings_tokens: int = 0,
        max_after_tokens: int | None = None,
        extra_est: int = 0,
    ) -> tuple[bool, int, int]:
        """Tier 1 零模型开销瘦身：先预演收益，达标后才原地提交，未达标时零副作用。"""
        before = self.total_tokens(extra_est=extra_est)
        before_est = self.conversation_est_tokens() + self.tools_est_tokens + extra_est
        cutoff_turn = self.turn if protect_turn is None else protect_turn
        protected_groups: set[str] = set()
        if allow_current_turn_old_groups:
            current_groups = [
                g.group_id
                for g in self.groups.values()
                if g.complete and g.calls and g.turn >= cutoff_turn
            ]
            protected_groups = set(current_groups[-2:])

        changed = False
        text_type = "text" if protocol == "chat_completions" else "input_text"
        new_entries: list[ContextEntry] = []
        # 延迟提交计划，确保未满足最小收益门槛或目标回落线时零状态变更、零溢写污染。
        tool_plans: list[tuple[ContextEntry, str, JsonObject, str | None, str | None]] = []
        media_plans: list[tuple[ContextEntry, list[JsonValue]]] = []
        reasoning_plans: list[tuple[ContextEntry, bool, bool]] = []
        candidate_conv_tokens = 0

        latest_knowledge_id = next(
            (e.entry_id for e in reversed(self.entries) if e.kind == "knowledge"),
            None,
        )
        groups_requiring_reasoning = {
            e.group_id
            for e in self.entries
            if e.group_id is not None and e.kind == "output" and e.payload.get("type") != "reasoning"
        }

        for entry in self.entries:
            if entry.kind == "knowledge" and entry.entry_id != latest_knowledge_id:
                changed = True
                continue

            in_protected_turn = entry.turn >= cutoff_turn
            if in_protected_turn and not allow_current_turn_old_groups:
                new_entries.append(entry)
                candidate_conv_tokens += entry.est_tokens
                continue
            if in_protected_turn and allow_current_turn_old_groups:
                if entry.group_id is None or entry.group_id in protected_groups:
                    new_entries.append(entry)
                    candidate_conv_tokens += entry.est_tokens
                    continue

            if entry.pinned:
                new_entries.append(entry)
                candidate_conv_tokens += entry.est_tokens
                continue

            # 1. 折叠历史已完成工具回执（幂等，豁免关键检索/技能/溢写/子代理回读工具）。
            if (
                entry.kind == "tool_result"
                and not entry.pruned
                and entry.tool_name not in _COLD_PRUNE_EXEMPT_TOOLS
            ):
                field_name = (
                    "content"
                    if entry.payload.get("role") == "tool"
                    else "output"
                    if entry.payload.get("type") == "function_call_output"
                    else ""
                )
                if field_name and isinstance(raw_val := entry.payload.get(field_name), str):
                    planned = _plan_compact_tool_result_text(
                        raw_val,
                        tool_name=entry.tool_name,
                        spill_ref=entry.spill_ref,
                        has_spill_store=spill_store is not None,
                    )
                    if planned is not None:
                        compact, detected_spill, pending_spill = planned
                        probe = (
                            {**compact, "spill_id": "sp_000000000000"}
                            if pending_spill is not None
                            else compact
                        )
                        probe_payload = {
                            **entry.payload,
                            field_name: json.dumps(probe, ensure_ascii=False),
                        }
                        tool_plans.append(
                            (entry, field_name, compact, detected_spill, pending_spill)
                        )
                        candidate_conv_tokens += estimate_tokens(probe_payload)
                        changed = True
                        new_entries.append(entry)
                        continue
                new_entries.append(entry)
                candidate_conv_tokens += entry.est_tokens
                continue

            # 2. 卸载历史轮次内联媒体 base64（图片/音频/文件/视频）。
            if entry.kind == "media" and not entry.pruned:
                new_parts = self._plan_unload_media_parts(entry, text_type=text_type)
                if new_parts is not None:
                    media_plans.append((entry, new_parts))
                    candidate_conv_tokens += estimate_tokens(
                        {**entry.payload, "content": new_parts}
                    )
                    changed = True
                else:
                    candidate_conv_tokens += entry.est_tokens
                new_entries.append(entry)
                continue

            # 3. 清理已完成历史轮次的冗余推理负载，同时严格保护工具调用的推理配对与签名。
            if entry.kind == "output" and not in_protected_turn:
                if entry.payload.get("type") == "reasoning":
                    if entry.group_id is None or entry.group_id not in groups_requiring_reasoning:
                        changed = True
                        continue
                else:
                    strip_rc = "reasoning_content" in entry.payload
                    strip_rd = "reasoning_details" in entry.payload and not entry.payload.get(
                        "tool_calls"
                    )
                    if strip_rc or strip_rd:
                        probe_payload = {
                            k: v
                            for k, v in entry.payload.items()
                            if not (
                                (strip_rc and k == "reasoning_content")
                                or (strip_rd and k == "reasoning_details")
                            )
                        }
                        reasoning_plans.append((entry, strip_rc, strip_rd))
                        candidate_conv_tokens += estimate_tokens(probe_payload)
                        changed = True
                        new_entries.append(entry)
                        continue

            new_entries.append(entry)
            candidate_conv_tokens += entry.est_tokens

        if not changed:
            return False, before, before

        candidate_after = candidate_conv_tokens + self.tools_est_tokens + extra_est
        saved_est = max(0, before_est - candidate_after)
        if min_savings_tokens > 0 and saved_est < min_savings_tokens:
            return False, before, before
        if min_savings_percent > 0 and saved_est * 100 < max(1, before_est) * min_savings_percent:
            return False, before, before
        if max_after_tokens is not None and candidate_after > max_after_tokens:
            return False, before, before

        for entry, field_name, compact, detected_spill, pending_spill in tool_plans:
            final_spill = detected_spill
            if pending_spill is not None and spill_store is not None:
                final_spill = spill_store.put(entry.tool_name or "tool", pending_spill).spill_id
                compact["spill_id"] = final_spill
            entry.payload[field_name] = json.dumps(compact, ensure_ascii=False)
            if final_spill:
                entry.spill_ref = final_spill
            entry.pruned = True
            entry.recompute_tokens()

        for entry, new_parts in media_plans:
            entry.payload["content"] = new_parts
            entry.pruned = True
            entry.media_bytes = 0
            entry.recompute_tokens()

        for entry, strip_rc, strip_rd in reasoning_plans:
            if strip_rc:
                entry.payload.pop("reasoning_content", None)
            if strip_rd:
                entry.payload.pop("reasoning_details", None)
            entry.recompute_tokens()

        self.entries = new_entries
        live_groups = {
            e.group_id
            for e in self.entries
            if e.group_id is not None and e.kind in ("output", "tool_result")
        }
        self.groups = {gid: grp for gid, grp in self.groups.items() if gid in live_groups}
        self.prunes += 1
        self.version += 1
        self.last_usage = UsageDetails()
        self.usage_anchor = None
        after = self.total_tokens(extra_est=extra_est)
        return True, before, after
