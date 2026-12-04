"""协议边界和共享工具契约。"""

import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Literal, Protocol
from urllib.parse import unquote

from jsonschema import Draft7Validator, Draft202012Validator
from jsonschema.exceptions import SchemaError as JsonSchemaError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

JsonObject = dict[str, JsonValue]
JSON_OBJECT = TypeAdapter(JsonObject)


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ConversationScope(Model):
    bot_id: str
    kind: Literal["group", "private"]
    peer_id: str

    @property
    def key(self) -> str:
        return f"{self.bot_id}:{self.kind}:{self.peer_id}"


class Message(Model):
    scope: ConversationScope
    message_id: str
    sender_id: str
    sender_name: str = ""
    time: int = 0
    segments: list[JsonObject] = Field(default_factory=list)

    @property
    def text(self) -> str:
        parts: list[str] = []
        for segment in self.segments:
            data = segment.get("data")
            if segment.get("type") == "text" and isinstance(data, dict):
                parts.append(str(data.get("text", "")))
        return "".join(parts)


class ToolResult(Model):
    status: Literal["ok", "error", "unknown", "cancelled"]
    data: JsonValue = None
    error_type: str | None = None
    message: str = ""

    @classmethod
    def success(cls, data: JsonValue = None) -> ToolResult:
        return cls(status="ok", data=data)

    @classmethod
    def failure(cls, message: str, error_type: str = "ToolError") -> ToolResult:
        return cls(status="error", error_type=error_type, message=message)


class NapCatConnection(Protocol):
    """协议入口负责把 QQ/NapCat 标识规范化为字符串。"""

    async def call(
        self, action: str, params: JsonObject, *, timeout: float | None = None
    ) -> JsonValue: ...


class SpillStore(Protocol):
    """会话级超长工具输出溢写缓冲协议。"""

    @property
    def count(self) -> int: ...

    @property
    def total_bytes(self) -> int: ...

    def read(
        self, spill_id: str, *, offset: int = 0, limit: int = 4000
    ) -> JsonObject | None: ...


@dataclass(frozen=True)
class GeneratedMedia:
    """工具在会话内生成的图片或音频；发送时按 MIME 类型检查用途。"""

    id: str
    content: bytes
    mime_type: str


# 每个会话只保留最近的生成物，数量和总字节任一超限时回收最早的项目。
MAX_GENERATED_MEDIA = 64
MAX_GENERATED_BYTES = 256 * 1024 * 1024


def remember_generated(store: OrderedDict[str, GeneratedMedia], item: GeneratedMedia) -> None:
    store[item.id] = item
    store.move_to_end(item.id)
    total = sum(len(entry.content) for entry in store.values())
    while len(store) > 1 and (len(store) > MAX_GENERATED_MEDIA or total > MAX_GENERATED_BYTES):
        _, oldest = store.popitem(last=False)
        total -= len(oldest.content)


@dataclass
class ToolContext:
    scope: ConversationScope
    turn_id: str
    napcat: NapCatConnection
    cancelled: Callable[[], bool] = lambda: False
    target_scope: ConversationScope | None = None
    sent_messages: list[JsonObject] = field(default_factory=list)
    send_attempts: int = 0
    unknown_sends: list[tuple[str, JsonObject]] = field(default_factory=list)
    unknown_actions: list[tuple[str, JsonObject]] = field(default_factory=list)
    generated_media: OrderedDict[str, GeneratedMedia] = field(default_factory=OrderedDict)
    spill_store: SpillStore | None = None
    read_workspace: Callable[[str], Awaitable[bytes]] | None = None
    write_workspace: Callable[..., Awaitable[None]] | None = None
    recheck: Callable[[], ToolResult | None] = lambda: None
    check_tool: Callable[[str, JsonObject], ToolResult | None] = lambda _name, _args: (
        ToolResult.failure("当前会话未开放该工具", "PermissionDenied")
    )
    is_subagent: bool = False
    subagent_id: str = ""

    @property
    def target(self) -> ConversationScope:
        return self.target_scope or self.scope

    async def save_workspace_bytes(
        self, path: str, data: bytes, *, overwrite: bool = False
    ) -> None:
        if self.write_workspace is None:
            raise ValueError("工作区文件写入服务不可用")
        if overwrite:
            await self.write_workspace(path, data, overwrite=True)
        else:
            await self.write_workspace(path, data)


ToolHandler = Callable[[ToolContext, JsonObject], Awaitable[ToolResult]]


@dataclass(frozen=True)
class PreparedToolCall:
    arguments: JsonObject
    invoke: Callable[[ToolContext], Awaitable[ToolResult]]


@dataclass(frozen=True)
class ToolBinding:
    parameters: JsonObject
    prepare: Callable[[JsonObject], PreparedToolCall]


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    category: str
    binding: ToolBinding
    scope: Literal["both", "group", "private", "account"] = "both"
    cross_scope: bool = False
    deferred: bool = False
    concurrency_safe: bool = False
    requires: tuple[str, ...] = ()
    # 面向控制台的简短名称；模型看到的仍是 description。
    title: str = ""

    @property
    def parameters(self) -> JsonObject:
        return self.binding.parameters

    def public(self) -> JsonObject:
        return {
            "name": self.name,
            "title": self.title or self.name,
            "description": self.description,
            "category": self.category,
            "parameters": self.parameters,
            "scope": self.scope,
            "requires": [name for name in self.requires],
        }


_SCHEMA_MAPS = {
    "properties",
    "patternProperties",
    "$defs",
    "definitions",
    "dependentSchemas",
    "dependencies",
}
_SCHEMA_ARRAYS = {"allOf", "anyOf", "oneOf", "prefixItems"}
_SCHEMA_CHILDREN = {
    "additionalProperties",
    "unevaluatedProperties",
    "propertyNames",
    "contains",
    "items",
    "additionalItems",
    "unevaluatedItems",
    "not",
    "if",
    "then",
    "else",
    "contentSchema",
}
_SIMPLE_TYPES = {"string", "number", "integer", "boolean", "array", "object", "null"}
_STRING_CONSTRAINTS = {"minLength", "maxLength", "pattern", "format"}


def _compact_nullable_union(node: JsonObject) -> None:
    branches = node.get("anyOf")
    if not isinstance(branches, list) or "type" in node:
        return
    types: list[JsonValue] = []
    constraints: JsonObject = {}
    for branch in branches:
        if not isinstance(branch, dict):
            return
        kind = branch.get("type")
        if not isinstance(kind, str) or kind not in _SIMPLE_TYPES or kind in types:
            return
        allowed = {"type"} | (_STRING_CONSTRAINTS if kind == "string" else set())
        if set(branch) - allowed:
            return
        types.append(kind)
        constraints.update({key: value for key, value in branch.items() if key != "type"})
    if "null" not in types or len(types) < 2 or constraints.keys() & node.keys():
        return
    # 字符串约束对 null 和其他类型不生效；复杂分支及父级同名约束不合并。
    node.pop("anyOf")
    node["type"] = types
    node.update(constraints)


def _references_union_branch(value: JsonValue) -> bool:
    if isinstance(value, list):
        return any(_references_union_branch(child) for child in value)
    if not isinstance(value, dict):
        return False
    if any(
        isinstance(reference := value.get(key), str) and "/anyOf/" in unquote(reference)
        for key in ("$ref", "$dynamicRef")
    ):
        return True
    return any(_references_union_branch(child) for child in value.values())


def _compact_schema_node(node: JsonObject, *, flatten_nullable: bool) -> None:
    node.pop("title", None)
    if node.get("default", False) is None:
        node.pop("default")
    if node.get("required") == []:
        node.pop("required")
    for key, value in list(node.items()):
        if key in _SCHEMA_MAPS and isinstance(value, dict):
            for child in value.values():
                if isinstance(child, dict):
                    _compact_schema_node(child, flatten_nullable=flatten_nullable)
        elif key in _SCHEMA_CHILDREN and isinstance(value, dict):
            _compact_schema_node(value, flatten_nullable=flatten_nullable)
        elif (key in _SCHEMA_ARRAYS or key == "items") and isinstance(value, list):
            for child in value:
                if isinstance(child, dict):
                    _compact_schema_node(child, flatten_nullable=flatten_nullable)
    if flatten_nullable:
        _compact_nullable_union(node)


def compact_schema(parameters: JsonObject) -> JsonObject:
    """精简冗余 schema 表达；只遍历 schema 位置，保留业务字段、数据和校验语义。"""
    result = deepcopy(parameters)
    # MCP 可用 JSON Pointer 直接引用 anyOf 子分支，此时必须保留原树形路径。
    _compact_schema_node(result, flatten_nullable=not _references_union_branch(parameters))
    return result


def _json_pointer_get(root: JsonObject, ref: str) -> JsonValue | None:
    if not ref.startswith("#/"):
        return None
    current: JsonValue = root
    for raw_part in ref[2:].split("/"):
        part = unquote(raw_part).replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
    return current


def _infer_json_type(value: JsonValue) -> str | None:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return None


def _is_null_branch(branch: JsonValue) -> bool:
    return isinstance(branch, dict) and branch.get("type") == "null" and set(branch) <= {"type", "title"}


def _branch_disc_values(branch: JsonObject, key: str) -> list[str] | None:
    props = branch.get("properties")
    if not isinstance(props, dict):
        return None
    prop = props.get(key)
    if not isinstance(prop, dict):
        return None
    if isinstance(const_val := prop.get("const"), str):
        return [const_val]
    enum_vals = prop.get("enum")
    if isinstance(enum_vals, list) and enum_vals and all(isinstance(v, str) for v in enum_vals):
        return [str(v) for v in enum_vals]
    return None


def _flatten_object_union(node: JsonObject, branches: list[JsonValue]) -> JsonObject | None:
    if len(branches) < 2:
        return None
    obj_branches: list[JsonObject] = []
    for branch in branches:
        if not isinstance(branch, dict):
            return None
        if not isinstance(branch.get("properties"), dict):
            return None
        obj_branches.append(branch)

    # 检测共享判别键（优先 "type"）
    disc_key: str | None = None
    first_props = obj_branches[0]["properties"]
    assert isinstance(first_props, dict)
    candidate_keys = (["type"] if "type" in first_props else []) + [
        k for k in first_props if k != "type"
    ]
    for candidate in candidate_keys:
        if all(_branch_disc_values(branch, candidate) is not None for branch in obj_branches):
            disc_key = candidate
            break

    merged_props: JsonObject = {}
    all_disc_values: list[str] = []
    prop_entries: dict[str, list[tuple[list[str], bool, JsonObject]]] = {}
    branch_required_sets: list[set[str]] = []

    for branch in obj_branches:
        props = branch["properties"]
        assert isinstance(props, dict)
        req_raw = branch.get("required")
        req_set = {str(r) for r in req_raw} if isinstance(req_raw, list) else set()
        branch_required_sets.append(req_set)
        disc_vals = _branch_disc_values(branch, disc_key) if disc_key else []
        assert disc_vals is not None
        for dv in disc_vals:
            if dv not in all_disc_values:
                all_disc_values.append(dv)
        for pname, pschema in props.items():
            if not isinstance(pschema, dict):
                continue
            if pname == disc_key:
                continue
            prop_entries.setdefault(pname, []).append((disc_vals, pname in req_set, pschema))

    if disc_key is not None:
        merged_props[disc_key] = {
            "type": "string",
            "enum": [v for v in all_disc_values],
        }

    for pname, entries in prop_entries.items():
        base = deepcopy(entries[0][2])
        # 收集同字段在各分支里的类型、枚举与说明
        descs: list[str] = []
        seen_types: list[str] = []
        used_by_all_disc: list[str] = []
        req_in_all = True
        for disc_vals, is_req, pschema in entries:
            if not is_req:
                req_in_all = False
            for dv in disc_vals:
                if dv not in used_by_all_disc:
                    used_by_all_disc.append(dv)
            ptype = pschema.get("type")
            if isinstance(ptype, str) and ptype not in seen_types:
                seen_types.append(ptype)
            desc = pschema.get("description")
            if isinstance(desc, str) and desc.strip():
                clean_desc = desc.strip()
                if len(entries) > 1 and disc_vals:
                    tagged = f"{'/'.join(disc_vals)}：{clean_desc}"
                    if tagged not in descs:
                        descs.append(tagged)
                elif clean_desc not in descs:
                    descs.append(clean_desc)

        if len(seen_types) == 1:
            base["type"] = seen_types[0]
        elif len(seen_types) > 1:
            base.pop("type", None)

        if disc_key and used_by_all_disc and len(used_by_all_disc) < len(all_disc_values):
            req_tag = " 必填" if req_in_all else ""
            prefix = f"[{disc_key}={'/'.join(used_by_all_disc)}{req_tag}] "
            body = "；".join(descs) if descs else ""
            base["description"] = (prefix + body).strip()
        elif descs:
            base["description"] = "；".join(descs)

        merged_props[pname] = base

    common_required = (
        sorted(set.intersection(*branch_required_sets)) if branch_required_sets else []
    )
    if disc_key and disc_key in common_required:
        common_required = [disc_key, *(k for k in common_required if k != disc_key)]

    flattened: JsonObject = {"type": "object", "properties": merged_props}
    if common_required:
        flattened["required"] = [k for k in common_required]
    if isinstance(desc := node.get("description"), str) and desc.strip():
        flattened["description"] = desc
    if "additionalProperties" in node:
        flattened["additionalProperties"] = node["additionalProperties"]
    return flattened


def _to_provider_node(
    node: JsonObject, root: JsonObject, visiting: frozenset[str]
) -> JsonObject:
    current = deepcopy(node)

    # 1. 内联解析本地 $ref（兼容 sibling description），避免 Gemini/CPA 剥离 $defs 导致子字段消失。
    if isinstance(ref := current.get("$ref"), str):
        outer_desc = current.get("description")
        if ref not in visiting and isinstance(target := _json_pointer_get(root, ref), dict):
            resolved = _to_provider_node(target, root, visiting | {ref})
            siblings = {k: v for k, v in current.items() if k != "$ref"}
            merged: JsonObject = {**resolved, **siblings}
            if isinstance(outer_desc, str) and outer_desc.strip():
                merged["description"] = outer_desc
            current = merged
        else:
            current.pop("$ref", None)
            if "type" not in current:
                current["type"] = "object"

    current.pop("$defs", None)
    current.pop("definitions", None)
    current.pop("$schema", None)
    current.pop("discriminator", None)

    # 2. 递归处理子 schema 位置
    for key in ("properties", "patternProperties", "dependentSchemas"):
        mapping = current.get(key)
        if isinstance(mapping, dict):
            current[key] = {
                k: _to_provider_node(v, root, visiting) if isinstance(v, dict) else v
                for k, v in mapping.items()
            }
    for key in ("items", "additionalProperties", "contains"):
        child = current.get(key)
        if isinstance(child, dict):
            current[key] = _to_provider_node(child, root, visiting)
    for key in ("anyOf", "oneOf", "allOf"):
        arr = current.get(key)
        if isinstance(arr, list):
            current[key] = [
                _to_provider_node(item, root, visiting) if isinstance(item, dict) else item
                for item in arr
            ]

    # 3. const -> enum，兼容不支持 JSON Schema const 的接口协议
    if "const" in current:
        val = current.pop("const")
        current["enum"] = [val]
        if "type" not in current and (inferred := _infer_json_type(val)) is not None:
            current["type"] = inferred

    # 4. 拍平可空联合（含 enum / 数值边界 / items / description）与联合对象分支
    for union_key in ("anyOf", "oneOf"):
        branches = current.get(union_key)
        if not isinstance(branches, list):
            continue
        non_null = [b for b in branches if not _is_null_branch(b)]
        if len(non_null) == 1 and isinstance(non_null[0], dict):
            current.pop(union_key)
            parent_desc = current.get("description")
            for k, v in non_null[0].items():
                if k == "description":
                    if not (isinstance(parent_desc, str) and parent_desc.strip()):
                        current["description"] = v
                elif k not in current:
                    current[k] = v
            continue
        if (flattened := _flatten_object_union(current, non_null)) is not None:
            current = flattened

    # 5. 面向模型的 wire schema 简化可空数组类型 ["string", "null"] -> "string"（本地校验仍放行 null）
    raw_type = current.get("type")
    if isinstance(raw_type, list):
        non_null_types = [t for t in raw_type if t != "null"]
        if len(non_null_types) == 1:
            current["type"] = non_null_types[0]

    return current


def provider_schema(parameters: JsonObject) -> JsonObject:
    """生成面向模型接口的扁平兼容 Schema：内联 $defs/$ref、展平联合对象与可空联合，不改变本地严格校验。"""
    compacted = compact_schema(parameters)
    return _to_provider_node(compacted, compacted, frozenset())


def schema(model: type[BaseModel]) -> JsonObject:
    return compact_schema(JSON_OBJECT.validate_python(model.model_json_schema()))


def model_binding[Arguments: BaseModel](
    model: type[Arguments],
    handler: Callable[[ToolContext, Arguments], Awaitable[ToolResult]],
) -> ToolBinding:
    parameters = schema(model)
    validator = Draft202012Validator(parameters)

    def prepare(arguments: JsonObject) -> PreparedToolCall:
        # schema 限制原始 JSON 类型，避免 Pydantic 将字符串/布尔值隐式转成数字。
        # 模型只在此构造一次，执行跨字段约束并补齐参与授权的默认值。
        validator.validate(arguments)
        request = model.model_validate(arguments)
        return PreparedToolCall(
            request.model_dump(mode="json"), lambda context: handler(context, request)
        )

    return ToolBinding(parameters, prepare)


_SECRET_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@:]+:[^\s/@]+)@")
_SECRET_AUTH_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}")
_SECRET_TOKEN_RE = re.compile(
    r"\b(sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_-]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})\b"
)
_SECRET_KV_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token"
    r"|secret|password|passwd|authorization|cookie)\b(\s*[:=]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
)
_DATA_URI_RE = re.compile(r"data:[^;\s]+;base64,[A-Za-z0-9+/=]{32,}")


def sanitize_error_text(text: str, *, limit: int = 300) -> str:
    """脱敏报错摘要中的凭据与超长 data URI，并压缩空白与长度。"""
    cleaned = " ".join(text.split())
    if not cleaned:
        return ""
    cleaned = _DATA_URI_RE.sub("data:[REDACTED]", cleaned)
    cleaned = _SECRET_URL_RE.sub(r"\1***@", cleaned)
    cleaned = _SECRET_AUTH_RE.sub(r"\1 [REDACTED]", cleaned)
    cleaned = _SECRET_TOKEN_RE.sub("[REDACTED]", cleaned)
    cleaned = _SECRET_KV_RE.sub(r"\1\2[REDACTED]", cleaned)
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "…"


def check_tool_schema(
    parameters: JsonObject,
) -> type[Draft202012Validator] | type[Draft7Validator]:
    """校验工具 JSON Schema，优先 Draft 2020-12，宽松兼容 Draft-07。"""
    raw_meta = parameters.get("$schema")
    if isinstance(raw_meta, str) and ("draft-07" in raw_meta or "draft/07" in raw_meta):
        Draft7Validator.check_schema(parameters)
        return Draft7Validator
    try:
        Draft202012Validator.check_schema(parameters)
        return Draft202012Validator
    except JsonSchemaError as first_error:
        try:
            Draft7Validator.check_schema(parameters)
            return Draft7Validator
        except JsonSchemaError:
            raise first_error from None


def json_binding(parameters: JsonObject, handler: ToolHandler) -> ToolBinding:
    validator_cls = check_tool_schema(parameters)
    validator = validator_cls(parameters)

    def prepare(arguments: JsonObject) -> PreparedToolCall:
        validator.validate(arguments)
        return PreparedToolCall(arguments, lambda context: handler(context, arguments))

    return ToolBinding(parameters, prepare)
