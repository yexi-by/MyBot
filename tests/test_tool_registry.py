"""完整工具目录、延迟折叠阈值、同义词检索、精确报错与实时权限的行为回归。"""

from typing import Literal

import pytest
from pydantic import Field, field_validator

from qq_agent_harness.contracts import (
    ConversationScope,
    JsonObject,
    JsonValue,
    Model,
    ToolContext,
    ToolDefinition,
    ToolResult,
    json_binding,
    model_binding,
    schema,
)
from qq_agent_harness.registry import ToolRegistry
from qq_agent_harness.settings import (
    ConversationSettings,
    HarnessSettings,
    ParameterRule,
    Policy,
)
from qq_agent_harness.spill import OutputSpillStore


class Empty(Model):
    pass


class UserInput(Model):
    user_id: str = Field(min_length=1)


class CheckedInput(Model):
    code: str

    @field_validator("code")
    @classmethod
    def check_code(cls, value: str) -> str:
        if value != "ok":
            raise ValueError("code 必须等于 ok（token=super-secret-value）")
        return value


class Connection:
    async def call(
        self, action: str, params: JsonObject, *, timeout: float | None = None
    ) -> JsonValue:
        raise AssertionError("注册表测试不应发起网络请求")


async def echo(context: ToolContext, arguments: JsonObject) -> ToolResult:
    return ToolResult.success({"scope": context.target.key, "arguments": arguments})


async def user_echo(context: ToolContext, request: UserInput) -> ToolResult:
    return ToolResult.success({"scope": context.target.key, "user_id": request.user_id})


def setup_registry() -> tuple[ToolRegistry, ToolContext, Policy]:
    policy = Policy(categories={"fixture": True})
    settings = HarnessSettings(
        groups={"10": ConversationSettings(enabled=True, policy=policy)},
        private=ConversationSettings(enabled=True, policy=policy),
    )
    registry = ToolRegistry(lambda: settings)
    context = ToolContext(
        ConversationScope(bot_id="1", kind="group", peer_id="10"), "test-turn", Connection()
    )
    return registry, context, settings.groups["10"].policy


async def test_all_authorized_tools_are_immediately_visible_in_stable_order() -> None:
    registry, context, policy = setup_registry()
    for index in reversed(range(45)):
        registry.add(
            ToolDefinition(
                f"fixture__group_{index:02}",
                "当前群查询",
                "fixture",
                json_binding(schema(Empty), echo),
                title="群信息",
            )
        )
    registry.add(
        ToolDefinition(
            "fixture__hidden_avatar",
            "群主头像",
            "fixture",
            json_binding(schema(Empty), echo),
        )
    )
    policy.tools["fixture__hidden_avatar"] = False

    expected = [f"fixture__group_{index:02}" for index in range(45)]
    assert [item["name"] for item in registry.definitions(context)] == expected
    assert registry.available(context.scope) == expected
    assert (await registry.execute(context, expected[-1], {})).status == "ok"


async def test_definitions_follow_live_permissions_and_catalog_changes() -> None:
    registry, context, policy = setup_registry()
    for name in ("qq__read_media", "qq__get_history", "qq__get_message", "qq__send_message"):
        registry.add(ToolDefinition(name, "基础能力", "fixture", json_binding(schema(Empty), echo)))
    policy.tools["qq__read_media"] = False
    definitions = {item["name"]: item for item in registry.definitions(context)}
    assert "qq__get_history" in definitions and "qq__get_message" in definitions
    assert "qq__read_media" not in definitions
    registry.add(
        ToolDefinition("fixture__added", "新增能力", "fixture", json_binding(schema(Empty), echo))
    )
    assert "fixture__added" in [item["name"] for item in registry.definitions(context)]
    registry.remove_prefix("fixture__")
    assert "fixture__added" not in [item["name"] for item in registry.definitions(context)]
    assert (await registry.execute(context, "fixture__added", {})).error_type == "ToolNotFound"
    policy.categories["fixture"] = False
    assert (await registry.execute(context, "qq__get_history", {})).error_type == "PermissionDenied"
    assert registry.definitions(context) == []
    policy.tools["qq__read_media"] = True
    assert [item["name"] for item in registry.definitions(context)] == ["qq__read_media"]


@pytest.mark.parametrize(
    ("scope", "cross_groups", "cross_private", "expected"),
    [
        ("group", [], False, set()),
        ("group", ["20"], True, {"target_group_id"}),
        ("private", ["20"], True, {"target_user_id"}),
        ("both", ["20"], False, {"target_group_id"}),
        ("both", [], True, {"target_user_id"}),
        ("account", ["20"], True, set()),
    ],
)
def test_target_schema_matches_policy_and_tool_scope(
    scope: Literal["group", "private", "both", "account"],
    cross_groups: list[str],
    cross_private: bool,
    expected: set[str],
) -> None:
    registry, context, policy = setup_registry()
    policy.cross_groups = cross_groups
    policy.cross_private = cross_private
    tool = ToolDefinition(
        "fixture__lookup",
        "资料",
        "fixture",
        json_binding(schema(UserInput), echo),
        scope=scope,
        cross_scope=True,
    )
    registry.add(tool)
    definition = registry.definition(tool, context.scope)
    parameters = definition["parameters"]
    assert isinstance(parameters, dict) and isinstance(parameters["properties"], dict)
    assert set(parameters["properties"]) == {"user_id"} | expected
    assert "target_group_id" not in str(tool.parameters)


async def test_precise_validation_and_transport_errors_without_schema_dump() -> None:
    registry, context, policy = setup_registry()
    for name in ("fixture__a", "fixture__b"):
        registry.add(
            ToolDefinition(
                name,
                "用户资料",
                "fixture",
                model_binding(UserInput, user_echo),
                cross_scope=True,
            )
        )

    async def checked_handler(_ctx: ToolContext, req: CheckedInput) -> ToolResult:
        return ToolResult.success({"code": req.code})

    async def timeout_handler(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        raise TimeoutError("upstream read timed out")

    async def value_err_handler(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        raise ValueError("无效参数 Bearer abcdefghijklmnop")

    registry.add(
        ToolDefinition("fixture__checked", "校验", "fixture", model_binding(CheckedInput, checked_handler))
    )
    registry.add(
        ToolDefinition("fixture__timeout", "超时", "fixture", json_binding(schema(Empty), timeout_handler))
    )
    registry.add(
        ToolDefinition("fixture__valerr", "值错", "fixture", json_binding(schema(Empty), value_err_handler))
    )

    # SchemaError：透出精确错误与字段路径，不倾倒整份 parameters schema，也不泄露输入值
    invalid = await registry.execute(context, "fixture__a", {"unknown": "SECRET_SENTINEL"})
    assert invalid.error_type == "InvalidArguments"
    assert isinstance(invalid.data, dict)
    assert "schema" not in invalid.data
    assert isinstance(invalid.data.get("problems"), list) and invalid.data["problems"]
    assert "unknown" in invalid.message or "user_id" in invalid.message
    assert "SECRET_SENTINEL" not in invalid.model_dump_json()

    # Pydantic ValidationError：透出 item["msg"] 并脱敏 secret
    pyd_err = await registry.execute(context, "fixture__checked", {"code": "bad"})
    assert pyd_err.error_type == "InvalidArguments"
    assert isinstance(pyd_err.data, dict) and "schema" not in pyd_err.data
    assert "code 必须等于 ok" in pyd_err.message
    problems = pyd_err.data["problems"]
    assert isinstance(problems, list) and isinstance(problems[0], dict)
    assert "code 必须等于 ok" in str(problems[0]["message"])

    # 运行期 ValueError 脱敏 Bearer token
    val_err = await registry.execute(context, "fixture__valerr", {})
    assert val_err.error_type == "InvalidArguments"
    assert "Bearer [REDACTED]" in val_err.message
    assert "abcdefghijklmnop" not in val_err.message

    # 网络/超时异常保留具体异常类型
    to_err = await registry.execute(context, "fixture__timeout", {})
    assert to_err.error_type == "TransportError"
    assert "TimeoutError" in to_err.message
    assert isinstance(to_err.data, dict) and to_err.data["exception_type"] == "TimeoutError"

    for name in ("fixture__a", "fixture__b", "fixture__a"):
        result = await registry.execute(context, name, {"user_id": "30"})
        assert result.status == "ok"
    policy.tools["fixture__a"] = False
    denied = await registry.execute(context, "fixture__a", {"user_id": "30"})
    assert denied.error_type == "PermissionDenied"


async def test_aggregate_check_enforces_child_parameters_parent_revocation_and_cancel() -> None:
    registry, context, policy = setup_registry()
    reached: list[str] = []
    cancel = False
    context.cancelled = lambda: cancel

    async def aggregate(ctx: ToolContext, request: UserInput) -> ToolResult:
        arguments = request.model_dump(mode="json")
        denied = ctx.check_tool("fixture__child", arguments)
        if denied:
            return denied
        reached.append(str(arguments["user_id"]))
        policy.tools["fixture__parent"] = False
        return ctx.check_tool("fixture__child", arguments) or ToolResult.success()

    registry.add(
        ToolDefinition(
            "fixture__parent", "复合查询", "fixture", model_binding(UserInput, aggregate)
        )
    )
    registry.add(
        ToolDefinition("fixture__child", "子查询", "fixture", model_binding(UserInput, user_echo))
    )
    policy.parameters["fixture__child"] = {"user_id": ParameterRule(allowed=["30"])}
    denied = await registry.execute(context, "fixture__parent", {"user_id": "40"})
    assert denied.error_type == "PermissionDenied" and not reached
    revoked = await registry.execute(context, "fixture__parent", {"user_id": "30"})
    assert revoked.error_type == "PermissionDenied" and reached == ["30"]
    assert context.check_tool("fixture__child", {"user_id": "30"}) is not None
    policy.tools["fixture__parent"] = True
    cancel = True
    assert (
        await registry.execute(context, "fixture__parent", {"user_id": "30"})
    ).status == "cancelled"
    assert reached == ["30"]


async def test_deferred_tools_fold_only_above_threshold_and_expose_summaries() -> None:
    registry, context, policy = setup_registry()
    policy.categories["mcp.demo"] = True
    registry.describe_categories({"fixture": "测试分类"})
    registry.add(
        ToolDefinition(
            "qq__common_action",
            "常用动作",
            "fixture",
            json_binding(schema(Empty), echo),
            title="常用动作",
        )
    )
    registry.add(
        ToolDefinition(
            "qq__rare_ban",
            "禁言指定群成员",
            "fixture",
            json_binding(schema(UserInput), echo),
            title="禁言群成员",
            deferred=True,
        )
    )
    registry.add(
        ToolDefinition(
            "qq__forbidden_kick",
            "踢出群成员",
            "fixture",
            json_binding(schema(UserInput), echo),
            title="踢出群成员",
            deferred=True,
        )
    )
    policy.tools["qq__forbidden_kick"] = False

    # 总允许工具数 <= 32 时不折叠，直接暴露完整原生 Schema，summary 为空
    small_names = [item["name"] for item in registry.definitions(context)]
    assert small_names == ["qq__common_action", "qq__rare_ban"]
    assert registry.deferred_builtin_summary(context.scope) == []
    assert registry.deferred_mcp_summary(context.scope) == []

    # 补充工具使总允许工具数 > 32，触发静态代理折叠并生成内置/MCP 摘要
    for index in range(30):
        registry.add(
            ToolDefinition(
                f"qq__core_{index:02d}",
                f"核心工具 {index}",
                "fixture",
                json_binding(schema(Empty), echo),
            )
        )
    registry.add(
        ToolDefinition(
            "mcp__demo__ping",
            "远端探测",
            "mcp.demo",
            json_binding(schema(Empty), echo),
            deferred=True,
        )
    )
    large_names = [item["name"] for item in registry.definitions(context)]
    assert "qq__rare_ban" not in large_names
    assert "mcp__demo__ping" not in large_names
    assert "qq__search_tools" in large_names and "qq__call_tool" in large_names
    assert registry.deferred_builtin_summary(context.scope) == [("fixture", ["qq__rare_ban"])]
    assert registry.deferred_mcp_summary(context.scope) == [("demo", 1)]

    # 权限开放时既可通过 qq__call_tool 调用，也可直接调用；未开放工具仍被拒绝且不可搜出
    assert (
        await registry.execute(
            context, "qq__call_tool", {"name": "qq__rare_ban", "arguments": {"user_id": "20"}}
        )
    ).status == "ok"
    assert (await registry.execute(context, "qq__rare_ban", {"user_id": "20"})).status == "ok"
    assert (
        await registry.execute(
            context, "qq__call_tool", {"name": "qq__forbidden_kick", "arguments": {"user_id": "20"}}
        )
    ).error_type == "PermissionDenied"

    searched = await registry.execute(context, "qq__search_tools", {"query": "禁言"})
    assert searched.status == "ok" and isinstance(searched.data, dict)
    matched = searched.data["matched"]
    assert isinstance(matched, list)
    assert [item["name"] for item in matched if isinstance(item, dict)] == ["qq__rare_ban"]
    assert [item["name"] for item in registry.definitions(context)] == large_names

    forbidden_search = await registry.execute(context, "qq__search_tools", {"query": "踢出"})
    assert forbidden_search.status == "ok" and isinstance(forbidden_search.data, dict)
    assert forbidden_search.data["matched"] == []

    # 撤销延迟工具权限后，自动隐藏元工具
    policy.tools["qq__rare_ban"] = False
    policy.tools["mcp__demo__ping"] = False
    after_revoke = [item["name"] for item in registry.definitions(context)]
    assert "qq__search_tools" not in after_revoke and "qq__call_tool" not in after_revoke


async def test_search_tools_caps_inline_schemas_at_32_and_keeps_top_level_static() -> None:
    registry, context, _ = setup_registry()
    for index in range(40):
        registry.add(
            ToolDefinition(
                f"qq__ext_{index:02d}",
                f"扩展能力 {index}",
                "fixture",
                json_binding(schema(Empty), echo),
                title=f"扩展动作 {index}",
                deferred=True,
            )
        )
    searched = await registry.execute(context, "qq__search_tools", {"query": "扩展"})
    assert searched.status == "ok" and isinstance(searched.data, dict)
    assert searched.data["total_matched"] == 40
    matched = searched.data["matched"]
    more = searched.data["more_tools"]
    assert isinstance(matched, list) and len(matched) == 32
    assert isinstance(more, list) and len(more) == 8
    assert [item["name"] for item in registry.definitions(context)] == [
        "qq__search_tools",
        "qq__call_tool",
    ]


@pytest.mark.parametrize(
    ("query", "expected_tool"),
    [
        ("mute", "qq__set_group_ban"),
        ("muting", "qq__set_group_ban"),
        ("recall", "qq__delete_msg"),
        ("recalling", "qq__delete_msg"),
        ("react", "qq__set_msg_emoji_like"),
        ("reacting", "qq__set_msg_emoji_like"),
        ("announce", "qq__send_group_notice"),
        ("pin", "qq__set_essence_msg"),
        ("deleting", "qq__delete_msg"),
    ],
)
async def test_search_tools_supports_english_stems_and_synonyms(
    query: str, expected_tool: str
) -> None:
    registry, context, _ = setup_registry()
    for name, desc in (
        ("qq__set_group_ban", "禁言群成员"),
        ("qq__delete_msg", "撤回消息"),
        ("qq__set_msg_emoji_like", "为消息添加表情回应"),
        ("qq__send_group_notice", "发布群公告"),
        ("qq__set_essence_msg", "设置群精华消息"),
    ):
        registry.add(
            ToolDefinition(name, desc, "fixture", json_binding(schema(Empty), echo), deferred=True)
        )
    res = await registry.execute(context, "qq__search_tools", {"query": query})
    assert res.status == "ok" and isinstance(res.data, dict)
    matched = res.data["matched"]
    assert isinstance(matched, list)
    names = [item["name"] for item in matched if isinstance(item, dict)]
    assert expected_tool in names


async def test_meta_tools_unified_validation_without_schema_dump() -> None:
    registry, context, _ = setup_registry()
    store = OutputSpillStore()
    entry = store.put("demo", "hello world")
    context.spill_store = store
    registry.add(
        ToolDefinition("fixture__ok", "测试", "fixture", json_binding(schema(Empty), echo))
    )

    # 可选字段传 null 仍兼容
    ok_search = await registry.execute(context, "qq__search_tools", {"query": None, "category": None})
    assert ok_search.status == "ok"
    ok_call = await registry.execute(
        context, "qq__call_tool", {"name": "fixture__ok", "arguments": None}
    )
    assert ok_call.status == "ok"

    # 非法参数返回精确问题列表，不倾倒整份 schema
    bad_search = await registry.execute(context, "qq__search_tools", {"extra": 1})
    assert bad_search.error_type == "InvalidArguments"
    assert isinstance(bad_search.data, dict) and "schema" not in bad_search.data

    bad_call = await registry.execute(context, "qq__call_tool", {"name": "   "})
    assert bad_call.error_type == "InvalidArguments"
    assert isinstance(bad_call.data, dict) and "schema" not in bad_call.data

    bad_spill = await registry.execute(
        context, "qq__read_spill", {"spill_id": entry.spill_id, "limit": 0}
    )
    assert bad_spill.error_type == "InvalidArguments"
    assert isinstance(bad_spill.data, dict) and "schema" not in bad_spill.data

    ok_spill = await registry.execute(
        context, "qq__read_spill", {"spill_id": entry.spill_id, "offset": 0, "limit": 5}
    )
    assert ok_spill.status == "ok" and isinstance(ok_spill.data, dict)
    assert ok_spill.data["content"] == "hello"
