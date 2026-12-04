"""MCP 按需懒加载、MediaPart 文件名推导、核心执行引擎不变量与配置热扩容调度测试。"""

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_harness_core import Empty, FakeHub, make_store
from test_napcat import Bot
from test_provider_context import answer

from qq_agent_harness.contracts import (
    ConversationScope,
    JsonObject,
    Message,
    Model,
    ToolContext,
    ToolDefinition,
    ToolResult,
    json_binding,
    model_binding,
    schema,
)
from qq_agent_harness.engine import ExecutionHooks, LoopGuard, execute_tool_calls
from qq_agent_harness.mcp_tools import MCPManager
from qq_agent_harness.napcat.arguments import MediaPart
from qq_agent_harness.providers import ModelSession, ToolCall
from qq_agent_harness.registry import ToolRegistry
from qq_agent_harness.runtime import AgentRuntime
from qq_agent_harness.settings import MCPSettings, ModelChoice
from qq_agent_harness.web import create_app


def _chat_tool_calls(*calls: tuple[str, str, JsonObject]) -> JsonObject:
    return {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": cid,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(args, ensure_ascii=False),
                            },
                        }
                        for cid, name, args in calls
                    ],
                },
            }
        ]
    }


def _extract_task_payload(body: JsonObject) -> JsonObject:
    """从 Chat Completions 请求体中解析子代理首条委派任务 JSON。"""
    messages = body.get("messages")
    assert isinstance(messages, list)
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            try:
                parsed = json.loads(content)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and "委派任务" in parsed:
                return parsed
    raise AssertionError("未在请求体中找到子代理委派任务 JSON")


async def _wait_until(predicate: Any, *, timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError("等待条件超时")
        await asyncio.sleep(0.01)


class _GateArg(Model):
    tag: str


async def test_mcp_auto_defer_threshold_eager_tools_and_runtime_background_hint(
    tmp_path: Path,
) -> None:
    """验证 MCP 工具超过 defer_threshold 且总允许工具数 > 32 时自动折叠、eager_tools 常驻并注入目录。"""
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.mcp["firecrawl"] = MCPSettings(
        enabled=True,
        transport="streamable_http",
        url="https://mcp.invalid/mcp",
        defer_threshold=12,
        eager_tools=["tool_0"],
    )
    store.settings.groups["a"].policy.categories["mcp.firecrawl"] = True

    registry = ToolRegistry(lambda: store.settings)
    manager = MCPManager(store.settings.mcp, registry)

    class _FakeMcpTool:
        def __init__(self, name: str) -> None:
            self.name = name
            self.title = None
            self.description = f"工具 {name}"
            self.inputSchema = {"type": "object", "properties": {}}
            self.annotations = None

    class _FakeSession:
        async def list_tools(self, _cursor: str | None = None) -> Any:
            return type(
                "ListResult",
                (),
                {
                    "tools": [_FakeMcpTool(f"tool_{i}") for i in range(35)],
                    "nextCursor": None,
                },
            )()

    disconnected = asyncio.Event()
    await manager._refresh(
        "firecrawl",
        store.settings.mcp["firecrawl"],
        _FakeSession(),  # type: ignore[arg-type]
        disconnected,
        disconnected.set,
    )
    assert manager.statuses["firecrawl"]["deferred_tools"] == 34

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())
    defs = registry.definitions(ctx)
    names = {str(d["name"]) for d in defs}
    assert "mcp__firecrawl__tool_0" in names
    assert "qq__search_tools" in names
    assert "qq__call_tool" in names
    assert "mcp__firecrawl__tool_1" not in names
    assert registry.deferred_mcp_summary(scope) == [("firecrawl", 34)]

    # 通过 qq__search_tools 按分类检索，返回参数 Schema 且绝不改写顶层工具定义前缀（静态工具表保缓存）
    search_res = await registry.execute(
        ctx, "qq__search_tools", {"category": "mcp.firecrawl", "query": "tool_7"}
    )
    assert search_res.status == "ok"
    assert isinstance(search_res.data, dict)
    tools_found = search_res.data.get("matched")
    assert isinstance(tools_found, list) and any(
        isinstance(item, dict) and item.get("name") == "mcp__firecrawl__tool_7"
        for item in tools_found
    )
    defs_after = registry.definitions(ctx)
    assert defs_after == defs
    assert "mcp__firecrawl__tool_7" not in {str(d["name"]) for d in defs_after}

    # 主会话 AgentRuntime 在唤醒时自动将「按需MCP工具目录」注入背景
    seen_bodies: list[str] = []

    def transport(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(request.content.decode("utf-8"))
        return httpx.Response(200, json=answer("chat_completions", "本轮不发言。"))

    hub = FakeHub()
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        runtime = AgentRuntime(
            store,
            registry,
            hub,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        try:
            await runtime.receive(
                Message(
                    scope=scope,
                    message_id="m1",
                    sender_id="u1",
                    sender_name="群友",
                    time=int(time.time()),
                    segments=[
                        {"type": "at", "data": {"qq": "bot"}},
                        {"type": "text", "data": {"text": " 看看工具"}},
                    ],
                )
            )
            await _wait_until(lambda: not runtime.workers)
            assert seen_bodies and "按需MCP工具目录" in seen_bodies[0]
            assert "firecrawl" in seen_bodies[0]
        finally:
            await runtime.close()


async def test_media_part_auto_derives_filename_and_engine_edge_cases(tmp_path: Path) -> None:
    """验证 MediaPart 缺省文件名自动推导、子代理 reasoning 继承与 engine.py 幂等/中断不变量。"""
    # 1. MediaPart 文件名自动推导
    derived = MediaPart.model_validate(
        {"type": "file", "workspace_path": "notes/lec1/深度学习讲义.pdf"}
    )
    assert derived.name == "深度学习讲义.pdf"

    explicit = MediaPart.model_validate(
        {"type": "file", "workspace_path": "notes/lec1/raw.pdf", "name": "最终版.pdf"}
    )
    assert explicit.name == "最终版.pdf"

    with pytest.raises(ValidationError, match="name"):
        MediaPart.model_validate({"type": "file", "url": "https://example.com/a.pdf"})

    # 2. engine.py 边缘路径：重复 call_id、非法 JSON、并行批保序、独占调用中断保留 interrupted=True
    store = make_store(tmp_path)
    store.settings.groups["a"].policy.categories["messages"] = True
    registry = ToolRegistry(lambda: store.settings)

    async def fast_read(_ctx: ToolContext, args: _GateArg) -> ToolResult:
        return ToolResult.success({"tag": args.tag})

    async def cancel_write(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        raise asyncio.CancelledError

    registry.add(
        ToolDefinition(
            "work__read",
            "读",
            "messages",
            model_binding(_GateArg, fast_read),
            concurrency_safe=True,
        )
    )
    registry.add(
        ToolDefinition(
            "work__write",
            "写",
            "messages",
            json_binding(schema(Empty), cancel_write),
            concurrency_safe=False,
        )
    )

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())
    recorded: list[tuple[str, str, str | None]] = []
    exclusive_flags: list[bool] = []
    loop_guard = LoopGuard(
        reminder_thresholds=(2,),
        block_threshold=3,
        block_errors_only=False,
    )

    def on_res(call: ToolCall, res: ToolResult, _ms: int) -> str | None:
        recorded.append((call.id, res.status, res.error_type))
        return None

    hooks = ExecutionHooks(
        is_cancelled=lambda: False,
        on_result=on_res,
        on_exclusive_end=lambda _call, interrupted: exclusive_flags.append(interrupted),
    )

    executed: dict[str, tuple[str, JsonObject, ToolResult]] = {
        "dup_id": ("work__read", {"tag": "a"}, ToolResult.success({"tag": "a"}))
    }

    await execute_tool_calls(
        [
            ToolCall("dup_id", "work__read", {"tag": "a"}),
            ToolCall("bad_json", "work__read", {}, invalid=True),
            ToolCall("r1", "work__read", {"tag": "one"}),
            ToolCall("r2", "work__read", {"tag": "two"}),
        ],
        registry=registry,
        context=ctx,
        loop_guard=loop_guard,
        hooks=hooks,
        executed=executed,
    )
    assert recorded == [
        ("dup_id", "ok", None),
        ("bad_json", "error", "InvalidArguments"),
        ("r1", "ok", None),
        ("r2", "ok", None),
    ]

    with pytest.raises(asyncio.CancelledError):
        await execute_tool_calls(
            [ToolCall("w1", "work__write", {})],
            registry=registry,
            context=ctx,
            loop_guard=loop_guard,
            hooks=hooks,
        )
    assert exclusive_flags == [True]

    # 3. 子代理模型未显式指定时继承主会话 reasoning_effort，传参覆盖生效
    store.settings.groups["a"].model.reasoning_effort = "high"
    store.settings.groups["a"].subagent.model = ModelChoice(
        provider="", name="", reasoning_effort="low"
    )
    ep_inherit = store.settings.subagent_endpoint(scope)
    assert ep_inherit is not None and ep_inherit.reasoning_effort == "high"
    ep_override = store.settings.subagent_endpoint(scope, reasoning_effort="low")
    assert ep_override is not None and ep_override.reasoning_effort == "low"

    # 4. 同批重复 call_id 不得并发绕过幂等检查，且自定义 local_tools 正常执行
    seen_calls: list[JsonObject] = []

    async def read_once(_c: ToolContext, args: _GateArg) -> ToolResult:
        seen_calls.append({"tag": args.tag})
        return ToolResult.success({"tag": args.tag})

    registry.add(
        ToolDefinition(
            "work__rd",
            "读",
            "messages",
            model_binding(_GateArg, read_once),
            concurrency_safe=True,
        )
    )
    executed_map: dict[str, tuple[str, JsonObject, ToolResult]] = {}
    results_seen: list[tuple[str, str, str | None]] = []

    def on_eng_res(call: ToolCall, res: ToolResult, _ms: int) -> str | None:
        executed_map[call.id] = (call.name, call.arguments, res)
        results_seen.append((call.id, res.status, res.error_type))
        return None

    async def custom_local(_call: ToolCall) -> ToolResult:
        return ToolResult.success({"local": True})

    await execute_tool_calls(
        [
            ToolCall("same_id", "work__rd", {"tag": "first"}),
            ToolCall("same_id", "work__rd", {"tag": "second"}),
            ToolCall("loc_1", "custom__ping", {}),
        ],
        registry=registry,
        context=ctx,
        loop_guard=LoopGuard(
            reminder_thresholds=(3,), block_threshold=4, block_errors_only=False
        ),
        hooks=ExecutionHooks(
            is_cancelled=lambda: False,
            on_result=on_eng_res,
            tool_filter=lambda td: td.name == "work__rd",
            local_tools=frozenset({"custom__ping"}),
            local_executor=lambda c: custom_local(c) if c.name == "custom__ping" else None,
            local_concurrency_safe=lambda name: name == "custom__ping",
        ),
        executed=executed_map,
    )
    assert seen_calls == [{"tag": "first"}]
    assert results_seen == [
        ("same_id", "ok", None),
        ("same_id", "error", "DuplicateCall"),
        ("loc_1", "ok", None),
    ]


def test_config_hot_schedule_launches_queued_subagent_and_preserves_toml_comments(
    tmp_path: Path,
) -> None:
    """PUT /api/config 扩容全局子代理并发上限时立即拉起排队任务，并保留 TOML 原注释。"""
    (tmp_path / "persona.md").write_text("你是一个简洁的助手。", encoding="utf-8")
    cfg_path = tmp_path / "harness.toml"
    cfg_path.write_text(
        """# 顶部注释保留
[runtime]
# 运行配置注释保留
max_active_subagents = 1

[providers.test]
protocol = "chat_completions"
base_url = "https://example.invalid/v1"
stream = false

[private]
# 私聊注释保留
enabled = true
persona_file = "persona.md"

[private.model]
provider = "test"
name = "m1"

[private.policy.categories]
subagent = true
messages = true
""",
        encoding="utf-8",
    )

    def transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        messages = body.get("messages", [])
        if any(isinstance(m, dict) and m.get("role") == "tool" for m in messages):
            return httpx.Response(200, json=answer("chat_completions", "done"))
        task_payload = _extract_task_payload(body)
        tag = str(task_payload["任务标题"])
        return httpx.Response(
            200, json=_chat_tool_calls((f"call_{tag}", "work__gate", {"tag": tag}))
        )

    app = create_app(cfg_path, connect_mcp=False)
    web_entered: dict[str, asyncio.Event] = {}
    web_gates: dict[str, asyncio.Event] = {}

    async def web_hold(_c: ToolContext, args: _GateArg) -> ToolResult:
        web_entered.setdefault(args.tag, asyncio.Event()).set()
        await web_gates.setdefault(args.tag, asyncio.Event()).wait()
        return ToolResult.success()

    with TestClient(app) as web_client:
        mock_http = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        app.state.registry.add(
            ToolDefinition(
                "work__gate",
                "闸门",
                "messages",
                model_binding(_GateArg, web_hold),
                concurrency_safe=True,
            )
        )
        app.state.subagents.session_factory = lambda *args: ModelSession(*args, client=mock_http)
        priv_scope = ConversationScope(bot_id="bot", kind="private", peer_id="u1")
        priv_ctx = ToolContext(scope=priv_scope, turn_id="tp", napcat=Bot())

        async def _spawn_two() -> tuple[str, str]:
            r1 = await app.state.registry.execute(
                priv_ctx, "subagent__spawn", {"title": "w1", "task": "w1"}
            )
            r2 = await app.state.registry.execute(
                priv_ctx, "subagent__spawn", {"title": "w2", "task": "w2"}
            )
            assert r1.status == "ok" and isinstance(r1.data, dict)
            assert r2.status == "ok" and isinstance(r2.data, dict)
            await asyncio.wait_for(
                web_entered.setdefault("w1", asyncio.Event()).wait(), timeout=2.0
            )
            return str(r1.data["subagent_id"]), str(r2.data["subagent_id"])

        assert web_client.portal is not None
        _id1, id2 = web_client.portal.call(_spawn_two)
        assert app.state.subagents.records[id2].state == "queued"

        # 通过 PUT /api/config 将全局上限从 1 调高为 2 -> w2 应立即被拉起运行
        cfg_resp = web_client.get("/api/config").json()
        cfg_data = cfg_resp["config"]
        cfg_data["runtime"]["max_active_subagents"] = 2
        put_resp = web_client.put(
            "/api/config", json={"config": cfg_data, "sha": cfg_resp["sha"]}
        )
        assert put_resp.status_code == 200
        assert app.state.subagents.records[id2].state == "running"

        saved_text = cfg_path.read_text(encoding="utf-8")
        assert "# 顶部注释保留" in saved_text
        assert "# 运行配置注释保留" in saved_text
        assert "# 私聊注释保留" in saved_text

        async def _finish() -> None:
            web_gates.setdefault("w1", asyncio.Event()).set()
            web_gates.setdefault("w2", asyncio.Event()).set()
            await _wait_until(lambda: not app.state.subagents.has_active(priv_scope.key))
            await mock_http.aclose()

        web_client.portal.call(_finish)
