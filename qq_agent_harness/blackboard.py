"""有界内存共享黑板、结构化工件注册表与阶段进度检查点，支持多子代理零中转协作。"""

import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Literal

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as SchemaError
from pydantic import Field, JsonValue, ValidationError, model_validator

from .contracts import JsonObject, Model, schema
from .session_view import scrub

MAX_BLACKBOARD_ENTRIES = 64
MAX_BLACKBOARD_VALUE_BYTES = 64 * 1024
MAX_BLACKBOARD_TOTAL_BYTES = 512 * 1024
MAX_ARTIFACTS = 64
MAX_CHECKPOINTS_PER_SUBAGENT = 20

KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$")
ArtifactKind = Literal["file", "image", "document", "data", "code", "report", "other"]


class ArtifactInput(Model):
    path: str = Field(default="", max_length=400, description="工作区相对文件路径（可选）")
    generated_id: str = Field(
        default="", max_length=80, description="image__generate 生成的媒体 ID（可选）"
    )
    kind: ArtifactKind = Field(default="file", description="工件类别")
    description: str = Field(default="", max_length=300, description="工件内容简述")

    @model_validator(mode="after")
    def require_target(self) -> ArtifactInput:
        path = self.path.strip()
        gid = self.generated_id.strip()
        if not path and not gid:
            raise ValueError("工件必须至少提供 path 或 generated_id 之一")
        if path:
            if "\\" in path or ":" in path or "\x00" in path or path.startswith("/"):
                raise ValueError("工件 path 必须使用工作区内的相对 POSIX 路径")
            if ".." in path.split("/"):
                raise ValueError("工件 path 不能包含 ..")
        self.path = path
        self.generated_id = gid
        return self


class CheckpointInput(Model):
    stage: str = Field(min_length=1, max_length=80, description="当前阶段名称（如「语音转写」）")
    percent: int | None = Field(
        default=None, ge=0, le=100, description="可选：整体完成百分比（0–100）"
    )
    summary: str = Field(
        min_length=1, max_length=1000, description="本阶段已确认的进展摘要或关键结果"
    )
    next_step: str = Field(default="", max_length=300, description="可选：下一步计划动作")
    artifacts: list[ArtifactInput] = Field(
        default_factory=list,
        max_length=16,
        description="可选：本阶段新产出并希望登记供主会话/下游复用的关键工件",
    )


class BoardWriteInput(Model):
    key: str = Field(
        min_length=1,
        max_length=80,
        description="黑板键名（字母数字开头，允许 . _ : / -，如 asr.transcript_meta）",
    )
    value: JsonValue = Field(description="要共享的结构化 JSON 数据或文本（单条不超过 64 KB）")
    summary: str = Field(
        default="",
        max_length=300,
        description="简短摘要（便于列出索引时快速识别该条目用途）",
    )
    tags: list[str] = Field(
        default_factory=list,
        max_length=8,
        description="可选：标签列表，便于按主题检索",
    )

    @model_validator(mode="after")
    def validate_key(self) -> BoardWriteInput:
        if not KEY_PATTERN.match(self.key):
            raise ValueError("黑板 key 必须以字母或数字开头，仅允许字母、数字及 . _ : / -")
        return self


class BoardReadInput(Model):
    key: str | None = Field(
        default=None,
        max_length=80,
        description="要读取的指定键名；省略则返回共享黑板的全部键索引、摘要与已登记工件清单",
    )
    tag: str | None = Field(
        default=None, max_length=40, description="按标签筛选条目（仅省略 key 时生效）"
    )


@dataclass(frozen=True)
class ArtifactRef:
    path: str
    generated_id: str
    kind: ArtifactKind
    description: str
    producer_id: str
    producer_title: str
    created_at: float

    @property
    def identity(self) -> tuple[str, str]:
        return (self.path, self.generated_id)

    def public(self) -> JsonObject:
        item: JsonObject = {
            "kind": self.kind,
            "description": scrub(self.description),
            "producer_id": self.producer_id,
            "producer_title": self.producer_title,
            "created_at": self.created_at,
        }
        if self.path:
            item["path"] = self.path
        if self.generated_id:
            item["generated_id"] = self.generated_id
        return item


@dataclass(frozen=True)
class ProgressCheckpoint:
    stage: str
    percent: int | None
    summary: str
    next_step: str
    at: float

    def public(self) -> JsonObject:
        payload: JsonObject = {
            "stage": scrub(self.stage),
            "summary": scrub(self.summary),
            "at": self.at,
        }
        if self.percent is not None:
            payload["percent"] = self.percent
        if self.next_step:
            payload["next_step"] = scrub(self.next_step)
        return payload


@dataclass
class BlackboardEntry:
    key: str
    value: JsonValue
    summary: str
    author_id: str
    author_title: str
    tags: list[str]
    updated_at: float
    version: int
    size_bytes: int

    def index_view(self) -> JsonObject:
        return {
            "key": self.key,
            "summary": scrub(self.summary),
            "author_id": self.author_id,
            "author_title": self.author_title,
            "tags": [t for t in self.tags],
            "updated_at": self.updated_at,
            "version": self.version,
            "size_bytes": self.size_bytes,
        }

    def full_view(self) -> JsonObject:
        return {
            **self.index_view(),
            "value": scrub(self.value),
        }


@dataclass
class SharedBlackboard:
    """绑定到单个会话或工作流的有界共享状态总线（KV 黑板 + 工件清单）。"""

    entries: OrderedDict[str, BlackboardEntry] = field(default_factory=OrderedDict)
    artifacts: OrderedDict[tuple[str, str], ArtifactRef] = field(default_factory=OrderedDict)
    total_bytes: int = 0

    def write(
        self,
        key: str,
        value: JsonValue,
        *,
        summary: str = "",
        author_id: str = "",
        author_title: str = "",
        tags: list[str] | None = None,
    ) -> BlackboardEntry:
        if not KEY_PATTERN.match(key):
            raise ValueError("黑板 key 格式无效")
        serialized = json.dumps(value, ensure_ascii=False).encode("utf-8")
        size = len(serialized)
        if size > MAX_BLACKBOARD_VALUE_BYTES:
            raise ValueError(
                f"黑板单条数据过大（{size} 字节，上限 {MAX_BLACKBOARD_VALUE_BYTES} 字节）；"
                "请将大体积内容写入工作区文件，并在黑板中记录路径与摘要"
            )
        prev = self.entries.get(key)
        version = prev.version + 1 if prev is not None else 1
        if prev is not None:
            self.total_bytes -= prev.size_bytes
        clean_tags = [t.strip()[:40] for t in (tags or []) if t.strip()][:8]
        derived_summary = summary.strip()
        if not derived_summary:
            safe_val = scrub(value)
            raw_preview = (
                safe_val if isinstance(safe_val, str) else json.dumps(safe_val, ensure_ascii=False)
            )
            derived_summary = raw_preview[:160] + ("…" if len(raw_preview) > 160 else "")
        entry = BlackboardEntry(
            key=key,
            value=value,
            summary=derived_summary,
            author_id=author_id,
            author_title=author_title,
            tags=clean_tags,
            updated_at=time.time(),
            version=version,
            size_bytes=size,
        )
        self.entries[key] = entry
        self.entries.move_to_end(key)
        self.total_bytes += size
        while len(self.entries) > 1 and (
            len(self.entries) > MAX_BLACKBOARD_ENTRIES
            or self.total_bytes > MAX_BLACKBOARD_TOTAL_BYTES
        ):
            _, oldest = self.entries.popitem(last=False)
            self.total_bytes -= oldest.size_bytes
        return entry

    def add_artifact(self, artifact: ArtifactRef) -> ArtifactRef:
        ident = artifact.identity
        self.artifacts[ident] = artifact
        self.artifacts.move_to_end(ident)
        while len(self.artifacts) > MAX_ARTIFACTS:
            self.artifacts.popitem(last=False)
        return artifact

    def read(self, key: str | None = None, *, tag: str | None = None) -> JsonObject:
        if key is not None and key.strip():
            entry = self.entries.get(key.strip())
            if entry is None:
                return {
                    "found": False,
                    "key": key.strip(),
                    "available_keys": [k for k in self.entries],
                }
            return {"found": True, **entry.full_view()}
        tag_filter = (tag or "").strip().casefold()
        items: list[JsonValue] = []
        for entry in self.entries.values():
            if tag_filter and not any(t.casefold() == tag_filter for t in entry.tags):
                continue
            items.append(entry.index_view())
        return {
            "entries": items,
            "artifacts": [art.public() for art in self.artifacts.values()],
            "total_entries": len(self.entries),
            "total_bytes": self.total_bytes,
        }

    def snapshot(self, *, include_values: bool = False) -> JsonObject:
        entries_view: list[JsonValue] = [
            entry.full_view() if include_values else entry.index_view()
            for entry in self.entries.values()
        ]
        return {
            "entries": entries_view,
            "artifacts": [art.public() for art in self.artifacts.values()],
            "total_entries": len(self.entries),
            "total_bytes": self.total_bytes,
        }


def local_board_definitions() -> list[JsonObject]:
    """供子代理使用的内置本地协作工具定义（不占用主会话权限目录）。"""
    return [
        {
            "name": "board__checkpoint",
            "description": (
                "上报当前阶段进度、核心发现与已产出的工作区工件（路径/generated_id）。"
                "完成耗时的中间步骤后应及时调用，确保进度实时可见且超时/中断后成果不丢失。"
            ),
            "parameters": schema(CheckpointInput),
        },
        {
            "name": "board__write",
            "description": (
                "向当前工作流/会话的共享黑板写入轻量结构化数据（如索引、参数、文件路径表、核验结论），"
                "供并行或下游子代理直接读取，无需经主会话中转。"
            ),
            "parameters": schema(BoardWriteInput),
        },
        {
            "name": "board__read",
            "description": (
                "读取当前工作流/会话共享黑板中的数据与已登记工件清单。"
                "传入 key 读取单条完整值；留空列出全部键名、摘要与工件路径。"
            ),
            "parameters": schema(BoardReadInput),
        },
    ]


BOARD_TOOL_NAMES: frozenset[str] = frozenset({"board__checkpoint", "board__write", "board__read"})
BOARD_CONCURRENCY_SAFE: frozenset[str] = frozenset({"board__read"})

_BOARD_MODELS: dict[str, tuple[type[Model], Draft202012Validator]] = {
    "board__checkpoint": (CheckpointInput, Draft202012Validator(schema(CheckpointInput))),
    "board__write": (BoardWriteInput, Draft202012Validator(schema(BoardWriteInput))),
    "board__read": (BoardReadInput, Draft202012Validator(schema(BoardReadInput))),
}


def parse_board_arguments(name: str, arguments: JsonObject) -> Model:
    """严格按 JSON Schema 与 Pydantic 校验本地黑板工具参数，禁止隐式类型转换。"""
    model_cls, validator = _BOARD_MODELS[name]
    try:
        validator.validate(arguments)
        return model_cls.model_validate(arguments)
    except (SchemaError, ValidationError) as exc:
        raise ValueError(f"参数无效：{exc}") from None
