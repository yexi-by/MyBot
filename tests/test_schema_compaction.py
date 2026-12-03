"""Schema 精简必须保持空值、联合分支、引用和业务数据的校验语义。"""

import json
from copy import deepcopy

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel

from qq_agent_harness.blackboard import local_board_definitions
from qq_agent_harness.contracts import (
    JSON_OBJECT,
    ConversationScope,
    JsonObject,
    JsonValue,
    compact_schema,
    model_binding,
    provider_schema,
    schema,
)
from qq_agent_harness.image import build_tools as image_tools
from qq_agent_harness.napcat.arguments import GroupMemberList, MemberInfo, ReadMedia, SendMessage
from qq_agent_harness.napcat.tools import build_tools as napcat_tools
from qq_agent_harness.registry import (
    _CALL_TOOL_DEFINITION,
    _READ_SPILL_TOOL_DEFINITION,
    _SEARCH_TOOL_DEFINITION,
    ToolRegistry,
)
from qq_agent_harness.settings import HarnessSettings, WorkspaceSettings
from qq_agent_harness.skills import build_tools as skill_tools
from qq_agent_harness.subagent import SubagentManager
from qq_agent_harness.subagent import build_tools as subagent_tools
from qq_agent_harness.timers import TimerManager
from qq_agent_harness.timers import build_tools as timer_tools
from qq_agent_harness.workspace import WorkspaceService
from qq_agent_harness.workspace import build_tools as workspace_tools


def assert_equivalent(original: JsonObject, compacted: JsonObject, values: list[JsonValue]) -> None:
    Draft202012Validator.check_schema(original)
    Draft202012Validator.check_schema(compacted)
    before = Draft202012Validator(original, format_checker=FormatChecker())
    after = Draft202012Validator(compacted, format_checker=FormatChecker())
    for value in values:
        assert before.is_valid(value) == after.is_valid(value), value


@pytest.mark.parametrize(
    "model,values",
    [
        (
            ReadMedia,
            [
                {"user_id": "20"},
                {"user_id": None, "message_id": "30"},
                {"user_id": "0"},
                {"user_id": 20},
                {"media_url": ""},
                {"message_id": "30", "indexes": None},
                {"message_id": "30", "indexes": [0, 3]},
                {"message_id": "30", "indexes": ["0"]},
                {"message_id": "30", "offset": -1},
                {"group_avatar": True, "extra": "forbidden"},
            ],
        ),
        (
            GroupMemberList,
            [
                {},
                {"query": None, "role": None},
                {"query": "管理员", "role": "admin"},
                {"query": "名" * 501},
                {"role": "guest"},
                {"limit": 5001},
            ],
        ),
        (MemberInfo, [{"user_id": "20"}, {"user_id": ""}, {}, {"user_id": None}]),
        (
            SendMessage,
            [
                {"parts": [{"type": "text", "text": "正文"}]},
                {"parts": [{"type": "image", "url": "https://example.com/image"}]},
                {"parts": [{"type": "reply", "message_id": "20"}]},
                {"parts": [{"type": "text", "text": ""}]},
                {"parts": [{"type": "unknown", "text": "正文"}]},
                {"parts": []},
                {"parts": None},
            ],
        ),
    ],
)
def test_real_tool_schemas_keep_accepted_and_rejected_inputs(
    model: type[BaseModel], values: list[JsonValue]
) -> None:
    original = JSON_OBJECT.validate_python(model.model_json_schema())
    compacted = schema(model)
    assert_equivalent(original, compacted, values)
    assert len(json.dumps(compacted, ensure_ascii=False)) < len(
        json.dumps(original, ensure_ascii=False)
    )


def test_business_keyword_fields_defaults_and_examples_remain_data() -> None:
    business_data: JsonObject = {"title": "报告", "default": None, "required": [], "anyOf": []}
    original: JsonObject = {
        "type": "object",
        "title": "Outer",
        "required": [],
        "default": business_data,
        "examples": [business_data],
        "properties": {
            "title": {"type": "string", "title": "Title", "minLength": 1},
            "default": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
            "required": {"type": "array", "items": {"type": "string", "title": "Item"}},
            "properties": {"type": "object", "properties": {"title": {"type": "integer"}}},
        },
        "additionalProperties": False,
    }
    untouched = deepcopy(original)
    compacted = compact_schema(original)
    assert original == untouched
    assert compacted["default"] == business_data and compacted["examples"] == [business_data]
    properties = compacted["properties"]
    assert isinstance(properties, dict) and set(properties) == {
        "title",
        "default",
        "required",
        "properties",
    }
    assert properties["default"] == {"type": ["string", "null"]}
    assert_equivalent(
        original,
        compacted,
        [{}, {"title": "报告", "default": None}, {"title": ""}, {"required": [1]}, {"unknown": 1}],
    )


@pytest.mark.parametrize(
    "original",
    [
        {"anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "null"}]},
        {
            "anyOf": [
                {"type": "string", "minLength": 2, "maxLength": 4, "pattern": "^a"},
                {"type": "null"},
            ]
        },
        {"anyOf": [{"type": "string", "format": "date"}, {"type": "null"}]},
        {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
        {"anyOf": [{"type": "object"}, {"type": "null"}]},
        {"anyOf": [{"type": "array"}, {"type": "null"}]},
    ],
)
def test_nullable_simple_union_flattens_without_losing_null_or_string_constraints(
    original: JsonObject,
) -> None:
    compacted = compact_schema(original)
    assert "anyOf" not in compacted
    assert_equivalent(
        original,
        compacted,
        [None, "", "a", "ab", "bb", "abcde", "2026-10-28", "bad-date", 3, 3.1, True, {}, []],
    )


@pytest.mark.parametrize(
    "original",
    [
        {"anyOf": [{"enum": ["owner", "admin", None]}, {"type": "null"}]},
        {"anyOf": [{"type": "string", "enum": ["owner", "admin"]}, {"type": "null"}]},
        {"anyOf": [{"type": "number", "minimum": 5}, {"type": "null"}]},
        {
            "anyOf": [
                {"type": "string", "pattern": "^a"},
                {"type": "string", "pattern": "^b"},
                {"type": "null"},
            ]
        },
        {"type": "string", "anyOf": [{"type": "string"}, {"type": "null"}]},
        {"minLength": 4, "anyOf": [{"type": "string", "minLength": 2}, {"type": "null"}]},
        {"anyOf": [{"oneOf": [{"type": "string"}, {"type": "number"}]}, {"type": "null"}]},
        {
            "$defs": {"Name": {"type": "string", "minLength": 2}},
            "anyOf": [{"$ref": "#/$defs/Name"}, {"type": "null"}],
        },
    ],
)
def test_complex_union_branches_and_parent_constraints_are_preserved(original: JsonObject) -> None:
    compacted = compact_schema(original)
    assert "anyOf" in compacted
    assert_equivalent(
        original, compacted, [None, "", "a", "ab", "bb", "owner", "admin", 3, 8, True, {}, []]
    )


def test_schema_keywords_recurse_but_enum_objects_and_oneof_remain_intact() -> None:
    original: JsonObject = {
        "type": "object",
        "$defs": {"Data": {"enum": [{"title": "data", "default": None, "required": []}]}},
        "properties": {
            "payload": {"$ref": "#/$defs/Data", "title": "Payload"},
            "values": {
                "type": "array",
                "items": {"oneOf": [{"type": "integer", "title": "Int"}, {"type": "number"}]},
            },
        },
        "dependentSchemas": {"payload": {"required": ["values"], "title": "Dependency"}},
        "additionalProperties": {"type": "object", "title": "Extra", "required": []},
    }
    compacted = compact_schema(original)
    assert compacted["$defs"] == original["$defs"]
    assert_equivalent(
        original,
        compacted,
        [
            {},
            {"values": [3]},
            {"values": [3.1]},
            {"payload": {"title": "data", "default": None, "required": []}, "values": [3.1]},
            {"other": {}},
            {"other": "bad"},
        ],
    )


@pytest.mark.parametrize("reference", ["#/$defs/Nullable/anyOf/0", "#/$defs/Nullable/%61nyOf/0"])
def test_reference_into_nullable_branch_keeps_its_json_pointer_target(reference: str) -> None:
    original: JsonObject = {
        "$defs": {"Nullable": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
        "allOf": [{"$ref": reference}],
    }
    compacted = compact_schema(original)
    assert_equivalent(original, compacted, [None, "", "文本", 2, {}, []])


def test_all_builtin_tool_provider_schemas_are_flat_and_valid() -> None:
    """全部内置工具发给模型的 wire schema 不得残留易被 Gemini/CPA 剥离的结构，同时保持合法 JSON Schema。"""
    settings = HarnessSettings()
    registry = ToolRegistry(lambda: settings)
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="group-1")
    all_defs: dict[str, JsonObject] = {}
    for tool_def in [
        *napcat_tools(),
        *workspace_tools(WorkspaceService(lambda: WorkspaceSettings())),
        *image_tools(lambda: settings.image, settings.napcat),
        *timer_tools(TimerManager(lambda *_args: None)),  # type: ignore[arg-type]
        *skill_tools(lambda: None),  # type: ignore[arg-type]
        *subagent_tools(SubagentManager(lambda: None, registry)),  # type: ignore[arg-type]
    ]:
        all_defs[tool_def.name] = JSON_OBJECT.validate_python(
            registry.definition(tool_def, scope)["parameters"]
        )
    for raw in [
        *local_board_definitions(),
        _SEARCH_TOOL_DEFINITION,
        _CALL_TOOL_DEFINITION,
        _READ_SPILL_TOOL_DEFINITION,
    ]:
        all_defs[str(raw["name"])] = JSON_OBJECT.validate_python(raw["parameters"])

    forbidden = {
        "$defs",
        "$ref",
        "definitions",
        "oneOf",
        "anyOf",
        "allOf",
        "discriminator",
        "const",
        "prefixItems",
    }

    def find_hazards(node: JsonValue, path: str = "$") -> list[str]:
        found: list[str] = []
        if isinstance(node, dict):
            for key, value in node.items():
                if key in forbidden:
                    found.append(f"{path}.{key}")
                if key == "type" and isinstance(value, list):
                    found.append(f"{path}.type={value}")
                found.extend(find_hazards(value, f"{path}.{key}"))
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                found.extend(find_hazards(item, f"{path}[{idx}]"))
        return found

    assert len(all_defs) >= 120
    for name, params in all_defs.items():
        Draft202012Validator.check_schema(params)
        hazards = find_hazards(params)
        assert not hazards, f"{name} wire schema 残留不兼容结构：{hazards}"

    # 关键高危工具的内联子字段必须直接可见
    send_props = all_defs["qq__send_message"]["properties"]["parts"]["items"]["properties"]  # type: ignore[index]
    assert {"type", "text", "qq", "message_id", "workspace_path", "generated_id", "message_ids"} <= set(
        send_props  # type: ignore[arg-type]
    )
    orch_props = all_defs["subagent__orchestrate"]["properties"]["nodes"]["items"]["properties"]  # type: ignore[index]
    assert {"key", "task", "profile", "depends_on", "max_steps", "timeout_seconds"} <= set(
        orch_props  # type: ignore[arg-type]
    )
    img_props = all_defs["image__generate"]["properties"]["images"]["items"]["properties"]  # type: ignore[index]
    assert {"message_id", "user_id", "group_avatar", "workspace_path", "generated_id"} <= set(
        img_props  # type: ignore[arg-type]
    )
    cp_props = all_defs["board__checkpoint"]["properties"]["artifacts"]["items"]["properties"]  # type: ignore[index]
    assert {"path", "generated_id", "kind", "description"} <= set(cp_props)  # type: ignore[arg-type]


def test_provider_schema_handles_recursive_refs_and_non_discriminated_unions() -> None:
    """循环 $ref 不得死循环，且无判别字段的联合对象（如 MCP anyOf）能安全合并为单层对象。"""
    recursive: JsonObject = {
        "type": "object",
        "$defs": {
            "Node": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "child": {"$ref": "#/$defs/Node"}},
            }
        },
        "properties": {"root": {"$ref": "#/$defs/Node", "description": "根节点"}},
    }
    flat_rec = provider_schema(recursive)
    Draft202012Validator.check_schema(flat_rec)
    assert "$defs" not in flat_rec
    assert "$ref" not in json.dumps(flat_rec)
    root_prop = flat_rec["properties"]["root"]  # type: ignore[index]
    assert root_prop["description"] == "根节点"  # type: ignore[index]
    assert "name" in root_prop["properties"]  # type: ignore[index]

    mcp_union: JsonObject = {
        "type": "object",
        "properties": {
            "people": {
                "type": "array",
                "items": {
                    "anyOf": [
                        {"required": ["email"], "properties": {"email": {"type": "string"}}},
                        {"required": ["phone"], "properties": {"phone": {"type": "string"}}},
                    ]
                },
            }
        },
    }
    flat_mcp = provider_schema(mcp_union)
    Draft202012Validator.check_schema(flat_mcp)
    item_schema = flat_mcp["properties"]["people"]["items"]  # type: ignore[index]
    assert item_schema["type"] == "object"  # type: ignore[index]
    assert set(item_schema["properties"]) == {"email", "phone"}  # type: ignore[index]


def test_reply_part_accepts_id_alias_and_keeps_strict_local_validation() -> None:
    """qq__send_message 的 reply 片段兼容 id 别名并归一化为 message_id，同时本地仍严格拦截非法字段。"""
    async def noop(_ctx: object, _req: SendMessage) -> object:
        return None

    binding = model_binding(SendMessage, noop)  # type: ignore[arg-type]

    # 1) 标准 message_id 与兼容别名 id 均可通过，且规范化结果统一输出 message_id（不含 id）
    prep_std = binding.prepare({"parts": [{"type": "reply", "message_id": "838171733"}]})
    prep_alias = binding.prepare({"parts": [{"type": "reply", "id": "838171733"}]})
    assert prep_std.arguments == {"parts": [{"type": "reply", "message_id": "838171733"}]}
    assert prep_alias.arguments == {"parts": [{"type": "reply", "message_id": "838171733"}]}

    # 2) 冲突或空 reply、或跨类型非法字段仍被本地校验器严格拒绝
    with pytest.raises(ValueError, match="必须一致"):
        binding.prepare({"parts": [{"type": "reply", "message_id": "1", "id": "2"}]})
    with pytest.raises(ValueError, match="必须提供 message_id"):
        binding.prepare({"parts": [{"type": "reply"}]})
    with pytest.raises(Exception):
        binding.prepare({"parts": [{"type": "text", "qq": "123"}]})

