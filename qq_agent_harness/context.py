"""强类型上下文账本、分项 token 计量、冷缓存零开销瘦身与低权限摘要数据处理。"""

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
    "ToolCall",
    "ToolGroup",
    "UsageDetails",
    "chunk_entries_for_summary",
    "estimate_text_tokens",
    "estimate_tokens",
    "is_context_overflow",
    "usage_details",
    "usage_totals",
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

COLD_PRUNE_PREVIEW_CHARS = 800
_COLD_PRUNE_EXEMPT_TOOLS = frozenset({"skill__load"})
MIN_CALIBRATION_RATIO = 0.25
MAX_CALIBRATION_RATIO = 4.00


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
    kind: Literal["image", "audio", "video"]
    mime_type: str
    base64: str


@dataclass(frozen=True)
class ItemNote:
    """面向只读投影的条目标注视图；只含元信息，不含正文。"""

    kind: ItemKind
    turn: int
    at: float
    origin: Literal["", "turn", "idle"] = ""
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


def estimate_tokens(value: JsonValue) -> int:
    """内容感知 token 估算；原生媒体按单独预算计量，不把 base64 当文本。"""
    if isinstance(value, dict):
        kind = value.get("type")
        if kind in ("image_url", "input_image"):
            return 1024
        if kind == "input_audio":
            audio = value.get("input_audio")
            encoded = audio.get("data") if isinstance(audio, dict) else None
            return (
                max(1024, math.ceil(len(encoded) * 3 / 4 / 64))
                if isinstance(encoded, str)
                else 1024
            )
        return 2 + sum(
            estimate_text_tokens(key) + estimate_tokens(item) for key, item in value.items()
        )
    if isinstance(value, list):
        return 1 + sum(estimate_tokens(item) for item in value)
    if isinstance(value, str):
        return estimate_text_tokens(value)
    return max(1, math.ceil(len(json.dumps(value, ensure_ascii=False)) / 3.5))


def visible_data(value: JsonValue) -> JsonValue:
    """摘要与跨模型转移只接收可见内容；推理正文、加密推理与内联媒体负载不进入摘要。"""
    if isinstance(value, dict):
        kind = value.get("type")
        if kind == "reasoning":
            return None
        if kind in ("image_url", "input_image", "input_audio"):
            return {"type": kind, "media": "原生媒体内容省略"}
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


def usage_totals(data: JsonObject, protocol: str) -> tuple[int | None, int | None]:
    details = usage_details(data, protocol)
    return details.input_tokens, details.output_tokens


@dataclass
class ContextEntry:
    """账本中的单条强类型上下文记录，替代基于对象 id() 的多集合隐式追踪。"""

    entry_id: str
    kind: ItemKind
    turn: int
    epoch: int
    at: float
    payload: JsonObject
    pinned: bool = False
    pruned: bool = False
    spill_ref: str | None = None
    call_id: str | None = None
    tool_name: str | None = None
    group_id: str | None = None
    origin: Literal["", "turn", "idle"] = ""
    model: str = ""
    media_bytes: int = 0
    est_tokens: int = 0

    def __post_init__(self) -> None:
        if self.est_tokens <= 0:
            self.est_tokens = estimate_tokens(self.payload)

    def recompute_tokens(self) -> int:
        self.est_tokens = estimate_tokens(self.payload)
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


def _compact_tool_result_text(
    raw: str,
    *,
    tool_name: str | None,
    spill_ref: str | None,
    spill_store: OutputSpillStore | None = None,
) -> tuple[str, str | None] | None:
    """将已完成历史轮次的工具结果折叠为轻量回执，并在必要时同步转存溢写区防止信息丢失。"""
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

    snippet = " ".join(preview_source[:COLD_PRUNE_PREVIEW_CHARS].split())
    if len(preview_source) > COLD_PRUNE_PREVIEW_CHARS:
        snippet += "…"
    compact_message = (message or "历史轮次工具回执已冷缓存瘦身")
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
    if detected_spill is None and spill_store is not None:
        detected_spill = spill_store.put(tool_name or "tool", preview_source).spill_id
        compact["spill_id"] = detected_spill
    encoded = json.dumps(compact, ensure_ascii=False)
    return (encoded, detected_spill) if len(encoded) < len(raw) else None


def _split_oversized_entry(entry: ContextEntry, item: JsonValue, budget: int) -> list[JsonValue]:
    """将单条超出分片预算的条目按最终序列化 token 安全切分为多个合法 JSON 片段，不丢失内容。"""
    raw = json.dumps(item, ensure_ascii=False)
    pieces: list[JsonValue] = []
    remaining = raw
    part_idx = 0
    while remaining:
        part_idx += 1
        # 收紧二分上界为 O(budget) 避免 MB 级单条退化为 O(N^2/B)，并按最终 JSON 串计量消除二次转义低估。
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
            wire_tokens = estimate_text_tokens(json.dumps([probe], ensure_ascii=False))
            if wire_tokens <= budget:
                low = mid
            else:
                high = mid - 1
        piece_obj: JsonObject = {
            "kind": entry.kind,
            "turn": entry.turn,
            "part": part_idx,
            "content": remaining[:low],
        }
        pieces.append(piece_obj)
        remaining = remaining[low:]
    return pieces


def chunk_entries_for_summary(
    entries: list[ContextEntry], *, max_chunk_tokens: int
) -> list[str]:
    """按完整 ContextEntry 边界分块；单条超限时安全拆分，确保每片最终序列化文本严格低于预算。"""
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


class ContextLedger:
    """单一事实来源的会话上下文账本：维护强类型条目、工具组、分项计量与冷缓存瘦身。"""

    def __init__(self, system: str, conversation: str) -> None:
        self.epoch = 1
        self.turn = 1
        self.version = 0
        self.prunes = 0
        self.compactions = 0
        self.last_request_at = 0.0
        self.last_usage = UsageDetails()
        self.usage_anchor: tuple[int, int] | None = None
        self.calibration_ratio: float | None = None
        self.tools_est_tokens = 0
        self.prompt_tokens_total = 0
        self.cached_tokens_total = 0
        self.groups: dict[str, ToolGroup] = {}
        self.entries: list[ContextEntry] = []

        self.append(
            "system",
            {"role": "system", "content": system},
            pinned=True,
        )
        self.append(
            "wake",
            {"role": "user", "content": conversation},
        )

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
        origin: Literal["", "turn", "idle"] = "",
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
            old_indices = [i for i, existing in enumerate(self.entries) if existing.kind == "knowledge"]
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

        # 其他背景条目插入本轮首个唤醒消息之前，保持历史时间顺序。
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
        """跨协议切换路由时转换当前轮次未消费的原生媒体格式，避免故障转移丢失图片/音频。"""
        parts = payload.get("content")
        if not isinstance(parts, list):
            return None, 0
        text_type = "text" if target_protocol == "chat_completions" else "input_text"
        converted: list[JsonValue] = []
        media_bytes = 0
        has_media = False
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
                encoded = url.partition(",")[2]
                media_bytes += len(encoded) * 3 // 4
                has_media = True
                if target_protocol == "chat_completions":
                    converted.append({"type": "image_url", "image_url": {"url": url}})
                else:
                    converted.append({"type": "input_image", "image_url": url})
            elif pkind == "input_audio" and isinstance(aud := part.get("input_audio"), dict):
                if target_protocol != "chat_completions" or "audio" not in target_modalities:
                    converted.append({"type": text_type, "text": "[当前备选模型不支持音频输入，已省略]"})
                    continue
                data_str = aud.get("data")
                if isinstance(data_str, str):
                    media_bytes += len(data_str) * 3 // 4
                has_media = True
                converted.append(dict(part))
        if not converted:
            return None, 0
        if not has_media and all(
            isinstance(p, dict) and p.get("type") == text_type for p in converted
        ):
            return {"role": "user", "content": converted}, 0
        return {"role": "user", "content": converted}, media_bytes

    def reset_for_route_change(
        self,
        system: str,
        *,
        target_protocol: str | None = None,
        target_modalities: Sequence[str] | None = None,
    ) -> None:
        """切换服务商、协议或模型时保留可见事实；若处于进行中的当前轮次，则无损保留本轮唤醒与原生媒体。"""
        pinned_knowledge = [
            entry for entry in self.entries[1:] if entry.kind == "knowledge"
        ][-1:]
        pinned_ids = {entry.entry_id for entry in pinned_knowledge}
        turn_open = not any(
            entry.turn == self.turn and entry.kind == "boundary" for entry in self.entries
        )

        # 进行中的轮次降级切换时，保留本轮原始唤醒消息与尚未被目标模型消费的原生媒体。
        preserved_live: list[ContextEntry] = []
        preserved_ids: set[str] = set()
        if turn_open:
            for entry in self.entries[1:]:
                if entry.entry_id in pinned_ids or entry.turn != self.turn:
                    continue
                if entry.kind == "wake" or (entry.kind == "media" and not entry.pruned):
                    preserved_ids.add(entry.entry_id)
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
                            preserved_live.append(
                                ContextEntry(
                                    entry_id=entry.entry_id,
                                    kind="media",
                                    turn=self.turn,
                                    epoch=self.epoch + 1,
                                    at=entry.at,
                                    payload=converted_payload,
                                    media_bytes=converted_bytes,
                                )
                            )
                    else:
                        preserved_live.append(
                            ContextEntry(
                                entry_id=entry.entry_id,
                                kind=entry.kind,
                                turn=self.turn,
                                epoch=self.epoch + 1,
                                at=entry.at,
                                payload=copy.deepcopy(entry.payload),
                                media_bytes=entry.media_bytes,
                            )
                        )

        other_payloads: list[JsonValue] = [
            entry.payload
            for entry in self.entries[1:]
            if entry.entry_id not in pinned_ids and entry.entry_id not in preserved_ids
        ]
        self.epoch += 1
        self.groups.clear()
        self.last_usage = UsageDetails()
        self.last_request_at = 0.0
        self.usage_anchor = None
        self.calibration_ratio = None
        new_entries: list[ContextEntry] = [
            ContextEntry(
                entry_id=uuid.uuid4().hex[:12],
                kind="system",
                turn=self.turn,
                epoch=self.epoch,
                at=time.time(),
                payload={"role": "system", "content": system},
                pinned=True,
            ),
            *pinned_knowledge,
        ]
        if other_payloads:
            history_payload: JsonObject = {
                "role": "user",
                "content": "此前会话资料（已切换模型）：\n"
                + json.dumps(visible_data(other_payloads), ensure_ascii=False),
            }
            new_entries.append(
                ContextEntry(
                    entry_id=uuid.uuid4().hex[:12],
                    kind="transfer",
                    turn=self.turn,
                    epoch=self.epoch,
                    at=time.time(),
                    payload=history_payload,
                )
            )
        new_entries.extend(preserved_live)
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

    def scale_factor(self) -> float:
        return self.calibration_ratio if self.calibration_ratio is not None else 1.0

    def conversation_est_tokens(self) -> int:
        return sum(entry.est_tokens for entry in self.entries)

    def conversation_tokens(self) -> int:
        return max(0, round(self.conversation_est_tokens() * self.scale_factor()))

    def tools_tokens(self) -> int:
        return max(0, round(self.tools_est_tokens * self.scale_factor()))

    def total_tokens(self, *, extra_est: int = 0) -> int:
        current_est = self.conversation_est_tokens() + self.tools_est_tokens + extra_est
        if self.usage_anchor is not None:
            actual, anchor_est = self.usage_anchor
            if current_est >= anchor_est:
                delta = current_est - anchor_est
                return actual + round(delta * self.scale_factor())
            if anchor_est > 0:
                return max(1, round(actual * current_est / anchor_est))
        return max(0, round(current_est * self.scale_factor()))

    def update_usage(
        self,
        details: UsageDetails,
        *,
        sent_body_est: int,
        post_step_est: int,
        tools_est: int,
    ) -> None:
        self.last_usage = details
        self.last_request_at = time.monotonic()
        self.tools_est_tokens = max(0, tools_est)
        if details.input_tokens is not None and details.input_tokens > 0:
            self.prompt_tokens_total += details.input_tokens
            if details.cached_tokens is not None:
                self.cached_tokens_total += details.cached_tokens
            if sent_body_est > 0:
                ratio = details.input_tokens / sent_body_est
                self.calibration_ratio = max(
                    MIN_CALIBRATION_RATIO, min(MAX_CALIBRATION_RATIO, ratio)
                )
            output_tokens = (
                details.output_tokens
                if details.output_tokens is not None
                else max(0, round((post_step_est - sent_body_est) * self.scale_factor()))
            )
            self.usage_anchor = (details.input_tokens + output_tokens, post_step_est)

    def cold_trim(
        self,
        *,
        protocol: str,
        protect_turn: int | None = None,
        allow_current_turn_old_groups: bool = False,
        spill_store: OutputSpillStore | None = None,
    ) -> tuple[bool, int, int]:
        """Tier 1 零模型开销瘦身：仅在冷缓存或即将切换 Epoch 时执行，不破坏热缓存。"""
        before = self.total_tokens()
        cutoff_turn = self.turn if protect_turn is None else protect_turn
        protected_groups: set[str] = set()
        if allow_current_turn_old_groups:
            # 紧急接近上限时仍保留本轮最近 2 个工具组完整内容。
            current_groups = [
                g.group_id
                for g in self.groups.values()
                if g.complete and g.calls and g.turn >= cutoff_turn
            ]
            protected_groups = set(current_groups[-2:])

        changed = False
        text_type = "text" if protocol == "chat_completions" else "input_text"
        new_entries: list[ContextEntry] = []

        # 1. 去重旧知识库条目，仅保留最新版本；识别仍保留非推理输出的工具组以防破坏协议配对。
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
                continue
            if in_protected_turn and allow_current_turn_old_groups:
                if entry.group_id is None or entry.group_id in protected_groups:
                    new_entries.append(entry)
                    continue

            if entry.pinned:
                new_entries.append(entry)
                continue

            # 2. 折叠历史已完成工具回执（显式 entry.pruned 幂等标志，绝不重复包装；技能文档免裁）。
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
                    compacted = _compact_tool_result_text(
                        raw_val,
                        tool_name=entry.tool_name,
                        spill_ref=entry.spill_ref,
                        spill_store=spill_store,
                    )
                    if compacted is not None:
                        encoded_val, new_spill = compacted
                        entry.payload[field_name] = encoded_val
                        if new_spill:
                            entry.spill_ref = new_spill
                        entry.pruned = True
                        entry.recompute_tokens()
                        changed = True
                new_entries.append(entry)
                continue

            # 3. 卸载历史轮次内联媒体 base64。
            if entry.kind == "media" and not entry.pruned:
                parts = entry.payload.get("content")
                if isinstance(parts, list):
                    new_parts: list[JsonValue] = []
                    item_changed = False
                    for part in parts:
                        if not isinstance(part, dict):
                            new_parts.append(part)
                            continue
                        pkind = part.get("type")
                        if pkind in ("image_url", "input_image"):
                            url = part.get("image_url")
                            if isinstance(url, dict):
                                url = url.get("url")
                            encoded = (url if isinstance(url, str) else "").partition(",")[2]
                            kb = max(1, (len(encoded) * 3 // 4) // 1024)
                            new_parts.append(
                                {
                                    "type": text_type,
                                    "text": f"[历史图片（约 {kb} KB）已冷缓存卸载；需要时可重新读取]",
                                }
                            )
                            item_changed = True
                        elif pkind == "input_audio" and isinstance(
                            aud := part.get("input_audio"), dict
                        ):
                            encoded = aud.get("data")
                            kb = (
                                max(1, (len(encoded) * 3 // 4) // 1024)
                                if isinstance(encoded, str)
                                else 1
                            )
                            new_parts.append(
                                {
                                    "type": text_type,
                                    "text": f"[历史音频（约 {kb} KB）已冷缓存卸载；需要时可重新读取]",
                                }
                            )
                            item_changed = True
                        else:
                            new_parts.append(part)
                    if item_changed:
                        entry.payload["content"] = new_parts
                        entry.pruned = True
                        entry.media_bytes = 0
                        entry.recompute_tokens()
                        changed = True
                new_entries.append(entry)
                continue

            # 4. 清理已完成历史轮次的冗余推理负载，同时严格保护工具调用的推理配对与签名。
            if entry.kind == "output" and not in_protected_turn:
                if entry.payload.get("type") == "reasoning":
                    if entry.group_id is None or entry.group_id not in groups_requiring_reasoning:
                        changed = True
                        continue
                else:
                    stripped = False
                    if "reasoning_content" in entry.payload:
                        del entry.payload["reasoning_content"]
                        stripped = True
                    # Chat Completions 下带 tool_calls 的历史消息需保留 reasoning_details（可能含 thought_signature）。
                    if "reasoning_details" in entry.payload and not entry.payload.get("tool_calls"):
                        del entry.payload["reasoning_details"]
                        stripped = True
                    if stripped:
                        entry.recompute_tokens()
                        changed = True

            new_entries.append(entry)

        if not changed:
            return False, before, before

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
        # 冷瘦身后直接清空旧 usage_anchor（保留已校准的 calibration_ratio），避免将旧 actual 错配到含增量的新估算。
        self.usage_anchor = None
        after = self.total_tokens()
        return True, before, after

    def idle_partition(
        self, *, keep_recent_turns: int = 2
    ) -> tuple[list[ContextEntry], list[ContextEntry], list[ContextEntry]]:
        """将闲置账本划分为 (固定前缀, 待摘要条目, 保留的近期完整轮次)。"""
        if not self.entries:
            return [], [], []
        system_entry = self.entries[0]
        latest_knowledge = [e for e in self.entries[1:] if e.kind == "knowledge"][-1:]
        pinned_prefix = [system_entry, *latest_knowledge]
        knowledge_ids = {e.entry_id for e in self.entries[1:] if e.kind == "knowledge"}

        body = [e for e in self.entries[1:] if e.entry_id not in knowledge_ids]
        if not body:
            return pinned_prefix, [], []

        protected_turns: set[int] = set()
        if keep_recent_turns > 0:
            # 按实际出现的轮次号从新到旧选取最近 keep_recent_turns 轮（排除纯总结条目）
            distinct_turns: list[int] = []
            for entry in body:
                if entry.kind == "summary":
                    continue
                if not distinct_turns or distinct_turns[-1] != entry.turn:
                    if entry.turn not in distinct_turns:
                        distinct_turns.append(entry.turn)
            protected_turns = set(distinct_turns[-keep_recent_turns:])

        tail = [
            entry
            for entry in body
            if entry.turn in protected_turns and entry.kind != "summary"
        ]
        tail_ids = {entry.entry_id for entry in tail}
        compactable = [entry for entry in body if entry.entry_id not in tail_ids]

        # 若待摘要部分仅剩一份已生成的摘要（无论轮内还是闲时），无需重复摘要造成信息衰减。
        if len(compactable) == 1 and compactable[0].kind == "summary":
            return pinned_prefix, [], tail

        return pinned_prefix, compactable, tail

    def idle_compactable_tokens(self, *, keep_recent_turns: int = 2) -> int:
        """可被闲时深度压缩的对话 token（扣除固定前缀、工具定义与保留的近期原文轮次）。"""
        _, compactable, _ = self.idle_partition(keep_recent_turns=keep_recent_turns)
        if not compactable:
            return 0
        raw_est = sum(entry.est_tokens for entry in compactable)
        return max(1, round(raw_est * self.scale_factor()))
