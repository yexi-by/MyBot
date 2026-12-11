"""架构升级 v2 全链路回归测试：
1. HTTP 200 SSE 限流与配额耗尽分类、按路由粒度冷却隔离与主/子代理自动降级。
2. 全链耗尽时 QQ 群保持静默、WebUI/运行时状态告警。
3. Tier 0 入库溢写控长 + qq__read_spill 分页 + 热缓存 Append-Only + Tier 1 冷缓存幂等瘦身。
4. 静态工具表（16 个常驻核心 QQ 工具 + 69 个延迟工具）、qq__search_tools 封顶、qq__call_tool 并发只读与循环熔断。
5. 新配置结构（context / fallback_models）TOML 增量落盘、旧字段兼容忽略与校验。
"""

import asyncio
import base64
import json
from pathlib import Path

import httpx
import pytest
from test_mybot_core import Empty, FakeHub, make_store
from test_provider_context import answer
from test_runtime_sessions import message, wake

from mybot.configuration import ConfigError, ConfigStore
from mybot.contracts import (
    ConversationScope,
    JsonObject,
    JsonValue,
    ToolContext,
    ToolDefinition,
    ToolResult,
    json_binding,
    model_binding,
)
from mybot.engine import ExecutionHooks, LoopGuard, execute_tool_calls
from mybot.napcat.tools import build_tools
from mybot.providers import MediaInput, ModelSession, ToolCall
from mybot.registry import ToolRegistry
from mybot.resilience import (
    QUOTA_DEFAULT_OPEN_SECONDS,
    ProviderCoordinator,
    classify_provider_error,
)
from mybot.runtime import AgentRuntime
from mybot.settings import (
    ModelChoice,
    ModelEndpoint,
    ProviderSettings,
)
from mybot.spill import OutputSpillStore
from mybot.subagent import (
    SpawnSubagentInput,
    SubagentManager,
)

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeBot:
    async def call(
        self, action: str, params: JsonObject, *, timeout: float | None = None
    ) -> JsonObject:
        _ = timeout
        return {"action": action, "params": params}


# ---------------------------------------------------------------------------
# 1. SSE HTTP 200 限流 / 日额度耗尽分类、按模型熔断隔离与自动降级
# ---------------------------------------------------------------------------


async def test_sse_http200_rate_limit_triggers_shared_cooldown_and_failover() -> None:
    classified = classify_provider_error(
        http_status=200,
        headers=None,
        payload={
            "type": "error",
            "error": {
                "code": "daily_limit_exceeded",
                "message": "Daily quota reached.",
            },
        },
    )
    assert classified.error_class == "quota_exhausted"
    assert classified.retryable is False
    assert classified.reset_seconds == QUOTA_DEFAULT_OPEN_SECONDS

    coord = ProviderCoordinator()
    primary = ModelEndpoint(
        provider_name="ag",
        protocol="responses",
        base_url="https://ag.example/v1",
        model="gemini-pro",
        max_retries=5,
        stream=True,
    )
    sibling = ModelEndpoint(
        provider_name="ag",
        protocol="responses",
        base_url="https://ag.example/v1",
        model="claude-sonnet",
        max_retries=5,
        stream=True,
    )
    fallback = ModelEndpoint(
        provider_name="cpa",
        protocol="chat_completions",
        base_url="https://cpa.example/v1",
        model="gpt-5",
        max_retries=2,
        stream=False,
    )

    seen_urls: list[str] = []
    fallback_events: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if "ag.example" in str(request.url):
            sse_payload = (
                "event: error\n"
                'data: {"type":"error","error":{"code":"daily_limit_exceeded",'
                '"message":"Daily limit exceeded"}}\n\n'
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse_payload.encode("utf-8"),
            )
        return httpx.Response(200, json=answer("chat_completions", "FALLBACK_OK"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = ModelSession(primary, "system", "hello", client=client, coordinator=coord)
        session.fallback_endpoints = [fallback]
        session.on_fallback = lambda old, new, _reason: fallback_events.append(
            (old.model, new.model)
        )
        reply = await session.step([])

    assert reply.text == "FALLBACK_OK"
    # 主模型识别为日额度耗尽：0 次本地重试，直接熔断并一次切换至备选模型
    assert seen_urls == [
        "https://ag.example/v1/responses",
        "https://cpa.example/v1/chat/completions",
    ]
    assert fallback_events == [("gemini-pro", "gpt-5")]
    assert not coord.is_available(primary)
    # 同网关下的兄弟模型不受影响（按 (endpoint, model) 独立熔断）
    assert coord.is_available(sibling)
    assert coord.is_available(fallback)

    status = coord.status()
    models = status["models"]
    assert isinstance(models, list)
    tripped = next(
        item
        for item in models
        if isinstance(item, dict) and item.get("model") == "gemini-pro"
    )
    assert tripped["state"] == "open"
    assert tripped["reason"] == "quota_exhausted"
    cooldown = tripped["cooldown_remaining"]
    assert isinstance(cooldown, (int, float)) and 0 < cooldown <= QUOTA_DEFAULT_OPEN_SECONDS
    assert tripped["reset_at"] is not None


async def test_provider_custom_quota_cooldown_seconds(tmp_path: Path) -> None:
    assert QUOTA_DEFAULT_OPEN_SECONDS == 10_800.0
    assert ProviderSettings().quota_cooldown_seconds == 10_800.0

    # 服务商自定义冷却时长（含小于 60 秒配置与大于 60 秒配置）与 Retry-After 优先级
    coord = ProviderCoordinator()
    short_ep = ModelEndpoint(
        provider_name="fast",
        protocol="chat_completions",
        base_url="https://fast.example/v1",
        model="fast-model",
        max_retries=2,
        quota_cooldown_seconds=30.0,
        stream=False,
    )
    long_ep = ModelEndpoint(
        provider_name="slow",
        protocol="chat_completions",
        base_url="https://slow.example/v1",
        model="slow-model",
        max_retries=2,
        quota_cooldown_seconds=1800.0,
        stream=False,
    )
    backup_ep = ModelEndpoint(
        provider_name="backup",
        protocol="chat_completions",
        base_url="https://backup.example/v1",
        model="backup-model",
        stream=False,
    )

    def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "fast.example" in url:
            return httpx.Response(
                429,
                json={"error": {"code": "insufficient_quota", "message": "quota out"}},
            )
        if "slow.example" in url:
            return httpx.Response(
                402,
                json={"error": {"message": "payment required"}},
            )
        return httpx.Response(200, json=answer("chat_completions", "OK"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = ModelSession(short_ep, "sys", "hi", client=client, coordinator=coord)
        session.fallback_endpoints = [long_ep, backup_ep]
        reply = await session.step([])

    assert reply.text == "OK"
    short_rem = coord.cooldown_remaining(short_ep)
    long_rem = coord.cooldown_remaining(long_ep)
    assert 20.0 < short_rem <= 30.0
    assert 1700.0 < long_rem <= 1800.0

    # 上游显式返回 Retry-After 时优先遵循上游时间
    hdr_classified = classify_provider_error(
        429,
        headers={"Retry-After": "7200"},
        payload={"error": {"code": "insufficient_quota"}},
        quota_default_open_seconds=30.0,
    )
    assert hdr_classified.reset_seconds == 7200.0

    # 配置持久化与范围校验
    store = make_store(tmp_path)
    snap = store.snapshot()
    cfg = snap["config"]
    assert isinstance(cfg, dict)
    providers = cfg["providers"]
    assert isinstance(providers, dict)
    test_provider = providers["test"]
    assert isinstance(test_provider, dict)
    test_provider["quota_cooldown_seconds"] = 3600.0
    store.save(cfg, str(snap["sha"]))
    assert store.settings.providers["test"].quota_cooldown_seconds == 3600.0

    snap2 = store.snapshot()
    bad_cfg = snap2["config"]
    assert isinstance(bad_cfg, dict)
    bad_providers = bad_cfg["providers"]
    assert isinstance(bad_providers, dict)
    bad_test = bad_providers["test"]
    assert isinstance(bad_test, dict)
    bad_test["quota_cooldown_seconds"] = 0
    with pytest.raises(ConfigError):
        store.save(bad_cfg, str(snap2["sha"]))
    bad_test["quota_cooldown_seconds"] = 700_000
    with pytest.raises(ConfigError):
        store.save(bad_cfg, str(snap2["sha"]))


# ---------------------------------------------------------------------------
# 2. 全模型链耗尽：群内完全静默、WebUI/日志可观测
# ---------------------------------------------------------------------------


async def test_all_models_exhausted_stays_silent_in_qq(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].max_retries = 5
    store.settings.providers["cpa"] = ProviderSettings(
        protocol="chat_completions",
        base_url="https://cpa.example/v1",
        max_retries=5,
        stream=False,
    )
    store.settings.groups["a"].fallback_models = [ModelChoice(provider="cpa", name="cpa-backup")]

    sent_qq: list[str] = []
    requests_seen: list[str] = []

    async def send_msg(_ctx: ToolContext, _args: Empty) -> ToolResult:
        sent_qq.append("sent")
        return ToolResult.success({})

    registry = ToolRegistry(lambda: store.settings)
    registry.add(
        ToolDefinition("qq__send_message", "发送", "messages", model_binding(Empty, send_msg))
    )

    def respond(request: httpx.Request) -> httpx.Response:
        requests_seen.append(str(request.url))
        if "cpa.example" in str(request.url):
            return httpx.Response(
                429,
                json={"error": {"code": "insufficient_quota", "message": "quota exhausted"}},
            )
        return httpx.Response(
            429,
            headers={"Retry-After": "28800"},
            json={"error": {"message": "Daily limit exceeded"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runtime = AgentRuntime(
            store,
            registry,
            FakeHub(),
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        try:
            await wake(runtime, message("在吗", "a", "group", "member"))
            # 两个模型各尝试 1 次即冷却，零重试风暴
            assert len(requests_seen) == 2
            # 群内完全静默（不发送任何错误刷屏消息）
            assert sent_qq == []
            key = "bot:group:a"
            retained = runtime.sessions[key]
            assert retained.outcome == "error"

            # WebUI 运行时快照明确展示两路模型已进入冷却
            snap = runtime.snapshot()
            health = snap["providers_health"]
            assert isinstance(health, dict)
            models = health["models"]
            assert isinstance(models, list) and len(models) == 2
            assert all(isinstance(m, dict) and m.get("state") == "open" for m in models)
        finally:
            await runtime.close()


# ---------------------------------------------------------------------------
# 4. Tier 0 入库溢写 + qq__read_spill 分页 + 热缓存 Append-Only + Tier 1 冷缓存幂等瘦身
# ---------------------------------------------------------------------------


async def test_tier0_spill_warm_append_only_and_tier1_cold_trim_idempotency(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    spill_store = OutputSpillStore()
    registry = ToolRegistry(lambda: store.settings)
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=_FakeBot(), spill_store=spill_store)

    bodies: list[JsonObject] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if len(bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "reasoning_content": "PRIVATE_REASONING_T1",
                                "tool_calls": [
                                    {
                                        "id": "call-big",
                                        "type": "function",
                                        "function": {"name": "web__scrape", "arguments": "{}"},
                                    }
                                ],
                            },
                        }
                    ]
                },
            )
        return httpx.Response(200, json=answer("chat_completions", "OK"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = ModelSession(
            ModelEndpoint(
                protocol="chat_completions",
                model="test",
                max_context_tokens=4_096,
                tool_output_max_chars=3_000,
                cache_cold_seconds=300,
                modalities=["image"],
                stream=False,
            ),
            "SYSTEM",
            "TURN_1",
            client=client,
            spill_store=spill_store,
        )
        r1 = await session.step([])
        std_media: list[JsonValue] = [
            {"type": "image", "mime_type": "image/png", "url": "https://example.com/kept.png"}
        ]
        big_result = ToolResult.success(
            {
                "text": "HEAD_SPILL_" + ("A" * 10_000) + "_MIDDLE_MARKER_" + ("B" * 10_000) + "_TAIL_SPILL",
                "media": std_media,
            }
        )
        session.result(r1.calls[0], big_result)
        b64_img = base64.b64encode(PNG_BYTES).decode("ascii")
        assert session.add_media([MediaInput("image", "image/png", b64_img)]) == []

        # Tier 0 入库即溢写，同时完整保留标准 media 字段
        assert spill_store.count == 1
        tool_entry = next(e for e in session.ledger.entries if e.kind == "tool_result")
        assert tool_entry.spill_ref is not None
        parsed_tool = json.loads(str(tool_entry.payload["content"]))
        assert parsed_tool["data"]["media"] == std_media
        assert "HEAD_SPILL_" in parsed_tool["data"]["preview"]
        assert "_TAIL_SPILL" in parsed_tool["data"]["preview"]

        # 通过内置元工具 qq__read_spill 分页读取中间被省略的内容
        read_res = await registry.execute(
            ctx,
            "qq__read_spill",
            {"spill_id": tool_entry.spill_ref, "offset": 9950, "limit": 200},
        )
        assert read_res.status == "ok"
        assert isinstance(read_res.data, dict)
        assert "_MIDDLE_MARKER_" in str(read_res.data["content"])

        await session.step([])
        session.end_turn("completed")

        # 热缓存期内进入第 2 轮：严格 Append-Only，不执行冷瘦身，不改动第 1 轮工具结果与媒体
        snapshot_before_warm = json.dumps(tool_entry.payload, ensure_ascii=False)
        session.begin_turn("TURN_2_WARM")
        await session.step([])
        assert session.context_state["prunes"] == 0
        assert json.dumps(tool_entry.payload, ensure_ascii=False) == snapshot_before_warm
        assert "PRIVATE_REASONING_T1" in json.dumps(bodies[-1])
        session.end_turn("completed")

        # 超过 cache_cold_seconds 且上下文占比 > 40% 后进入第 3 轮：自动触发 Tier 1 冷缓存瘦身（零模型调用）
        session.ledger.last_request_at -= 400
        session.begin_turn("TURN_3_COLD_" + ("X" * 2400))
        await session.step([])
        assert session.context_state["prunes"] == 1
        assert tool_entry.pruned is True
        final_text = json.dumps(bodies[-1], ensure_ascii=False)
        assert "已冷缓存卸载" in final_text
        assert "PRIVATE_REASONING_T1" not in final_text

        # 幂等性校验：再次调用 cold_trim 不产生二次改写
        changed_again, _, _ = session.cold_trim()
        assert changed_again is False


# ---------------------------------------------------------------------------
# 5. 静态工具表（9 常驻 + 21 延迟）、search 封顶、qq__call_tool 并发只读与循环熔断
# ---------------------------------------------------------------------------


async def test_static_tool_proxy_core_qq_trim_parallel_reads_and_loop_guard(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    policy = store.settings.groups["a"].policy
    for cat in (
        "messages",
        "media",
        "groups",
        "members",
        "notices",
        "files",
        "moderation",
        "account",
        "social",
    ):
        policy.categories[cat] = True

    registry = ToolRegistry(lambda: store.settings)
    for tool_def in build_tools():
        registry.add(tool_def)
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=_FakeBot())

    eager_names = {str(d["name"]) for d in registry.definitions(ctx)}
    expected_core_qq = {
        "qq__send_message",
        "qq__get_history",
        "qq__get_message",
        "qq__get_forward_messages",
        "qq__read_media",
        "qq__save_media_to_workspace",
        "qq__get_group_info",
        "qq__get_group_member_info",
        "qq__get_group_member_list",
        "qq__set_msg_emoji_like",
        "qq__delete_msg",
        "qq__get_stranger_info",
        "qq__get_essence_msg_list",
        "qq__get_group_notice",
        "qq__get_group_root_files",
        "qq__get_ai_characters",
    }
    # 16 个核心常驻 QQ 工具（未开 workspace 时自动隐藏依赖工作区的 qq__save_media_to_workspace）+ 2 个静态代理元工具
    assert eager_names == (
        expected_core_qq - {"qq__save_media_to_workspace"}
    ) | {"qq__search_tools", "qq__call_tool"}
    # 其余 69 个低频 QQ 工具全部延迟，不占用常驻前缀
    assert {t.name for t in registry.tools.values() if not t.deferred} == expected_core_qq
    assert sum(1 for t in registry.tools.values() if t.deferred) == 69

    # qq__search_tools 检索超过 32 个匹配项时：完整 Schema 封顶 32 项，其余收入 more_tools，且顶层定义不变
    defs_before = registry.definitions(ctx)
    search_all = await registry.execute(ctx, "qq__search_tools", {"query": "group"})
    assert search_all.status == "ok" and isinstance(search_all.data, dict)
    matched = search_all.data.get("matched")
    more_tools = search_all.data.get("more_tools")
    assert isinstance(matched, list) and len(matched) == 32
    assert isinstance(more_tools, list) and len(more_tools) > 0
    assert registry.definitions(ctx) == defs_before

    # 验证通过 qq__call_tool 并发执行只读延迟工具 + LoopGuard 解包目标名熔断
    entered_1 = asyncio.Event()
    entered_2 = asyncio.Event()
    fail_count = 0

    async def deferred_read_1(_c: ToolContext, _a: JsonObject) -> ToolResult:
        entered_1.set()
        await asyncio.wait_for(entered_2.wait(), timeout=1.0)
        return ToolResult.success({"id": 1})

    async def deferred_read_2(_c: ToolContext, _a: JsonObject) -> ToolResult:
        entered_2.set()
        await asyncio.wait_for(entered_1.wait(), timeout=1.0)
        return ToolResult.success({"id": 2})

    async def deferred_fail(_c: ToolContext, _a: JsonObject) -> ToolResult:
        nonlocal fail_count
        fail_count += 1
        return ToolResult.failure("固定错误", "FixedErr")

    registry.add(
        ToolDefinition(
            "ext__read_a",
            "延迟只读 A",
            "messages",
            json_binding({"type": "object", "properties": {}}, deferred_read_1),
            concurrency_safe=True,
            deferred=True,
        )
    )
    registry.add(
        ToolDefinition(
            "ext__read_b",
            "延迟只读 B",
            "messages",
            json_binding({"type": "object", "properties": {}}, deferred_read_2),
            concurrency_safe=True,
            deferred=True,
        )
    )
    registry.add(
        ToolDefinition(
            "ext__always_fail",
            "延迟失败工具",
            "messages",
            json_binding({"type": "object", "properties": {}}, deferred_fail),
            deferred=True,
        )
    )

    guard = LoopGuard(reminder_thresholds=(2,), block_threshold=3, block_errors_only=True)
    parallel_results: list[ToolResult] = []

    def record_parallel(_call: ToolCall, res: ToolResult, _ms: int) -> None:
        parallel_results.append(res)

    await execute_tool_calls(
        [
            ToolCall("c1", "qq__call_tool", {"name": "ext__read_a", "arguments": {}}),
            ToolCall("c2", "qq__call_tool", {"name": "ext__read_b", "arguments": {}}),
        ],
        registry=registry,
        context=ctx,
        loop_guard=guard,
        hooks=ExecutionHooks(is_cancelled=lambda: False, on_result=record_parallel),
    )
    assert [r.status for r in parallel_results] == ["ok", "ok"]

    # 连续调用同一失败的延迟工具：LoopGuard 解包 qq__call_tool 后在第 3 次调用触发拦截
    results: list[ToolResult] = []

    def record_fail(call: ToolCall, res: ToolResult, _ms: int) -> str | None:
        results.append(res)
        return guard.observe(call, res)

    for idx in range(3):
        await execute_tool_calls(
            [ToolCall(f"f{idx}", "qq__call_tool", {"name": "ext__always_fail", "arguments": {}})],
            registry=registry,
            context=ctx,
            loop_guard=guard,
            hooks=ExecutionHooks(is_cancelled=lambda: False, on_result=record_fail),
        )
    assert fail_count == 2
    assert results[-1].error_type == "RepeatedToolCallBlocked"


# ---------------------------------------------------------------------------
# 6. 子代理模型自动降级
# ---------------------------------------------------------------------------


async def test_subagent_model_failover_on_primary_quota_exhausted(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["cpa"] = ProviderSettings(
        protocol="chat_completions", base_url="https://cpa.example/v1", stream=False
    )
    store.settings.groups["a"].subagent.model = ModelChoice(provider="test", name="primary-sub")
    store.settings.groups["a"].subagent.fallback_models = [
        ModelChoice(provider="cpa", name="backup-sub")
    ]
    store.settings.groups["a"].policy.categories["subagent"] = True

    coord = ProviderCoordinator()
    seen_models: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_models.append(str(body["model"]))
        if body["model"] == "primary-sub":
            return httpx.Response(
                429,
                headers={"Retry-After": "36000"},
                json={"error": {"code": "daily_limit_exceeded", "message": "Daily limit exceeded"}},
            )
        return httpx.Response(200, json=answer("chat_completions", "SUBAGENT_BACKUP_DONE"))

    registry = ToolRegistry(lambda: store.settings)
    woke = asyncio.Event()
    wake_texts: list[str] = []

    async def on_wake(
        _scope: ConversationScope,
        _parent_sid: str,
        _event_id: str,
        _event_type: str,
        _title: str,
        text: str,
    ) -> bool:
        wake_texts.append(text)
        woke.set()
        return True

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            on_wake=on_wake,
            provider_coordinator=coord,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        try:
            scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
            ctx = ToolContext(scope=scope, turn_id="t1", napcat=_FakeBot())
            rec = mgr.spawn(ctx, SpawnSubagentInput(title="核查任务", task="收集事实"))
            await asyncio.wait_for(woke.wait(), timeout=3.0)
            assert rec.state == "completed"
            assert seen_models == ["primary-sub", "backup-sub"]
            assert any("SUBAGENT_BACKUP_DONE" in t for t in wake_texts)
        finally:
            await mgr.close()


# ---------------------------------------------------------------------------
# 7. 新配置 Schema（context + fallback_models）TOML 往返、旧字段忽略与校验
# ---------------------------------------------------------------------------


def test_config_store_toml_roundtrip_and_context_validation(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    data = store.settings.model_dump(mode="json")
    data["providers"]["cpa"] = {
        "protocol": "chat_completions",
        "base_url": "https://cpa.example/v1",
        "api_key": "k-cpa",
        "max_concurrent_requests": 2,
    }
    data["groups"]["a"]["fallback_models"] = [{"provider": "cpa", "name": "gpt-5"}]
    data["groups"]["a"]["subagent"]["fallback_models"] = [
        {"provider": "cpa", "name": "gpt-5-mini"}
    ]
    data["groups"]["a"]["context"] = {
        "trigger_percent": 75,
        "target_percent": 30,
        "tool_output_max_chars": 8000,
        "cache_cold_seconds": 600,
        # 兼容忽略已移除的旧配置节
        "idle_compaction": {"enabled": True, "after_minutes": 45},
    }
    store.save(data, store.last_sha)

    reloaded = ConfigStore(store.path)
    group_a = reloaded.settings.groups["a"]
    assert group_a.fallback_models[0].provider == "cpa"
    assert group_a.subagent.fallback_models[0].name == "gpt-5-mini"
    assert group_a.context.trigger_percent == 75
    assert group_a.context.target_percent == 30
    assert group_a.context.tool_output_max_chars == 8000
    assert group_a.context.cache_cold_seconds == 600
    scope_a = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    endpoints_a = reloaded.settings.session_endpoints(scope_a)
    assert endpoints_a
    assert endpoints_a[0].compaction_trigger_percent == 75
    assert endpoints_a[0].compaction_target_percent == 30
    saved_toml = reloaded.path.read_text(encoding="utf-8")
    assert "idle_compaction" not in saved_toml

    # target_percent >= trigger_percent 必须被拒绝
    bad_ctx = reloaded.settings.model_dump(mode="json")
    bad_ctx["groups"]["a"]["context"]["trigger_percent"] = 60
    bad_ctx["groups"]["a"]["context"]["target_percent"] = 60
    with pytest.raises(ConfigError):
        reloaded.save(bad_ctx, reloaded.last_sha)

    # fallback_models 引用不存在的服务商必须被拒绝
    bad_fb = reloaded.settings.model_dump(mode="json")
    bad_fb["groups"]["a"]["fallback_models"] = [{"provider": "ghost", "name": "x"}]
    with pytest.raises(ConfigError) as err:
        reloaded.save(bad_fb, reloaded.last_sha)
    assert any(
        issue["path"] == ["groups", "a", "fallback_models", "0", "provider"]
        for issue in err.value.issues
    )


# ---------------------------------------------------------------------------
# 9. 深度审查回归：同端点多账号隔离、跨协议故障转移保图、全失败回滚与 URL 脱敏
# ---------------------------------------------------------------------------


async def test_multi_account_isolation_failover_preserves_media_rollback_and_url_scrub(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    from mybot.resilience import sanitize_endpoint_url

    assert (
        sanitize_endpoint_url("https://user:topsecret@shared.example/v1?api_key=sk-leak")
        == "https://shared.example/v1"
    )
    store.settings.providers["acc1"] = ProviderSettings(
        protocol="responses",
        base_url="https://user:topsecret@shared.example/v1",
        api_key="k1",
        max_retries=0,
        stream=False,
    )
    store.settings.providers["acc2"] = ProviderSettings(
        protocol="chat_completions",
        base_url="https://shared.example/v1",
        api_key="k2",
        max_retries=0,
        stream=False,
    )
    store.settings.groups["a"].model.provider = "acc1"
    store.settings.groups["a"].model.name = "shared-model"
    store.settings.groups["a"].fallback_models = [
        ModelChoice(provider="acc2", name="shared-model")
    ]
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    chain = store.settings.session_endpoints(scope)
    assert len(chain) == 2
    assert chain[0].route_key() != chain[1].route_key()

    coord = ProviderCoordinator()
    seen_bodies: list[JsonObject] = []

    def respond_failover(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_bodies.append(body)
        if request.url.path.endswith("/responses"):
            return httpx.Response(429, json={"error": {"message": "Daily limit exceeded"}})
        return httpx.Response(200, json=answer("chat_completions", "SAW_IMAGE_OK"))

    b64_img = base64.b64encode(PNG_BYTES).decode("ascii")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond_failover)) as client:
        session = ModelSession(chain[0], "SYS", "帮我看图", client=client, coordinator=coord)
        session.fallback_endpoints = [chain[1]]
        assert session.add_media([MediaInput("image", "image/png", b64_img)]) == []
        reply = await session.step([])

    assert reply.text == "SAW_IMAGE_OK"
    # acc1 熔断但同 URL 同模型名的 acc2 保持可用，且 URL 凭据已被脱敏
    assert not coord.is_available(chain[0])
    assert coord.is_available(chain[1])
    status_dump = json.dumps(coord.status(), ensure_ascii=False)
    assert "topsecret" not in status_dump and "sk-leak" not in status_dump
    # 跨协议故障转移保留了当前轮次的原生图片（已从 input_image 转为 image_url）和 wake
    chat_payload = json.dumps(seen_bodies[-1], ensure_ascii=False)
    assert "image_url" in chat_payload and "帮我看图" in chat_payload

    # 全候选失败时原子回滚至原始 ledger 与 settings，不产生不可逆 transfer 污染
    coord2 = ProviderCoordinator()

    def all_fail(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": "down"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(all_fail)) as client:
        s2 = ModelSession(chain[0], "SYS", "原问题", client=client, coordinator=coord2)
        s2.fallback_endpoints = [chain[1]]
        assert s2.add_media([MediaInput("image", "image/png", b64_img)]) == []
        with pytest.raises(Exception):
            await s2.step([])
        assert s2.settings.provider_name == "acc1"
        assert not any(e.kind == "transfer" for e in s2.ledger.entries)
        assert any(e.kind == "media" for e in s2.ledger.entries)


# ---------------------------------------------------------------------------
# 10. 深度审查回归：冷瘦身保护推理工具配对与增量预算、轮内压缩保时序与本轮媒体
# ---------------------------------------------------------------------------


async def test_cold_trim_protects_reasoning_tool_pairs_and_budget_and_compact_preserves_media() -> None:
    bodies: list[JsonObject] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "tools" not in body:
            return httpx.Response(200, json=answer("responses", "工具阶段摘要"))
        bodies.append(body)
        if len(bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {"id": "rs_1", "type": "reasoning", "summary": []},
                        {
                            "type": "function_call",
                            "call_id": "fc_1",
                            "name": "lookup",
                            "arguments": "{}",
                        },
                    ],
                    "usage": {"input_tokens": 500, "output_tokens": 50},
                },
            )
        return httpx.Response(200, json=answer("responses", "DONE"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = ModelSession(
            ModelEndpoint(
                protocol="responses",
                model="o3-test",
                max_context_tokens=16_000,
                tool_output_max_chars=20_000,
                modalities=["image"],
                stream=False,
            ),
            "SYSTEM",
            "TURN_1_ASK",
            client=client,
        )
        r1 = await session.step([])
        session.result(r1.calls[0], ToolResult.success({"blob": "x" * 4000}))
        await session.step([])
        session.end_turn("completed")

        # Turn 2 追加大块内容后触发冷瘦身：
        # 1) Turn 1 带 function_call 的 reasoning 项必须保留（防止 Responses API 报 400）；
        # 2) usage_anchor 被清空，新增大块 token 绝不被抹零。
        session.ledger.last_request_at -= 400
        session.begin_turn("TURN_2_BIG_" + ("中" * 4000))
        changed, _, after = session.cold_trim()
        assert changed is True
        assert any(
            e.payload.get("type") == "reasoning" and e.payload.get("id") == "rs_1"
            for e in session.ledger.entries
        )
        assert session.ledger.usage_anchor is None
        assert after > 3000  # 4000 个中文字符约 3400+ token，不能被旧 550 actual 错算成几百

    # 轮内压缩必须完整保留本轮用户直发媒体且不把本轮 wake 挪到摘要之后
    compact_bodies: list[JsonObject] = []

    def respond_compact(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "tools" not in body:
            return httpx.Response(200, json=answer("responses", "阶段1已完成"))
        compact_bodies.append(body)
        if len(compact_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "big_call",
                            "name": "fetch",
                            "arguments": "{}",
                        }
                    ],
                },
            )
        return httpx.Response(200, json=answer("responses", "FINAL"))

    b64_img = base64.b64encode(PNG_BYTES).decode("ascii")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond_compact)) as client:
        s_media = ModelSession(
            ModelEndpoint(
                protocol="responses",
                model="test",
                max_context_tokens=4096,
                tool_output_max_chars=30_000,
                modalities=["image"],
                stream=False,
            ),
            "SYS",
            "USER_IMAGE_QUESTION",
            client=client,
        )
        assert s_media.add_media([MediaInput("image", "image/png", b64_img)]) == []
        r = await s_media.step([])
        s_media.result(r.calls[0], ToolResult.success({"text": "大结果" * 4500}))
        await s_media.step([])

    final_input = compact_bodies[-1]["input"]
    assert isinstance(final_input, list)
    serialized = json.dumps(final_input, ensure_ascii=False)
    assert "input_image" in serialized
    # 本轮原始问题在摘要之前，保持因果时间顺序
    assert serialized.index("USER_IMAGE_QUESTION") < serialized.index("阶段1已完成")


# ---------------------------------------------------------------------------
# 12. 深度审查回归：损坏/旧配置 fail-closed 鉴权与 TOML 回落链往返保注释
# ---------------------------------------------------------------------------


def test_invalid_config_fail_closed_auth_and_toml_comment_preservation(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from mybot.web import create_app

    cfg_dir = tmp_path / "fail_closed"
    cfg_dir.mkdir()
    store = make_store(cfg_dir)
    data = store.settings.model_dump(mode="json")
    data["server"]["auth_token"] = "strict-secret"
    store.save(data, store.last_sha)
    # 追加非法未知字段使全量 Schema 校验失败：仍须保留原 auth_token 保护，绝不免密暴露
    raw = store.path.read_text(encoding="utf-8") + "\n[unknown_legacy_section]\nfoo = 1\n"
    store.path.write_text(raw, encoding="utf-8")

    app = create_app(store.path, connect_mcp=False)
    with TestClient(app) as client:
        st = client.get("/api/auth/status")
        assert st.status_code == 200 and st.json()["protected"] is True
        assert client.get("/api/files/list").status_code == 401
        assert client.get(
            "/api/files/list", headers={"Authorization": "Bearer strict-secret"}
        ).status_code == 200

    # TOML 语法彻底损坏时强制锁定，拒绝任何未认证访问
    broken_dir = tmp_path / "corrupt_toml"
    broken_dir.mkdir()
    broken_path = broken_dir / "mybot.toml"
    broken_path.write_text("[[[broken toml", encoding="utf-8")
    app_broken = create_app(broken_path, connect_mcp=False)
    with TestClient(app_broken) as client:
        assert client.get("/api/auth/status").json()["locked"] is True
        assert client.get("/api/files/list").status_code == 401

    # TOML fallback_models 非空 <-> 空往返保持邻近注释完整
    rt_dir = tmp_path / "roundtrip_comments"
    rt_dir.mkdir()
    rt_store = make_store(rt_dir)
    rt_store.path.write_text(
        rt_store.path.read_text(encoding="utf-8").replace(
            "[groups.a.model]", "# KEEP_MODEL_COMMENT\n[groups.a.model]"
        ),
        encoding="utf-8",
    )
    rt_store.reload()
    d1 = rt_store.settings.model_dump(mode="json")
    d1["groups"]["a"]["fallback_models"] = [{"provider": "test", "name": "fb-1"}]
    rt_store.save(d1, rt_store.last_sha)
    text_with_fb = rt_store.path.read_text(encoding="utf-8")
    assert "# KEEP_MODEL_COMMENT" in text_with_fb
    assert text_with_fb.index("# KEEP_MODEL_COMMENT") < text_with_fb.index("[groups.a.model]")

    d2 = rt_store.settings.model_dump(mode="json")
    d2["groups"]["a"]["fallback_models"] = []
    rt_store.save(d2, rt_store.last_sha)
    assert "# KEEP_MODEL_COMMENT" in rt_store.path.read_text(encoding="utf-8")


def test_provider_health_manual_reset_api_and_probe_isolation(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from mybot.web import create_app

    store = make_store(tmp_path)
    app = create_app(store.path, connect_mcp=False)
    ep1 = ModelEndpoint(
        provider_name="cpa",
        protocol="responses",
        base_url="http://192.168.31.158:8317/v1",
        model="gemini-4",
    )
    ep2 = ModelEndpoint(
        provider_name="other",
        protocol="chat_completions",
        base_url="https://other.example/v1",
        model="gpt-5",
    )
    with TestClient(app) as client:
        coord: ProviderCoordinator = app.state.runtime.provider_coordinator
        for _ in range(5):
            coord.record_transient_failure(ep1, reason="http_error")
        coord.record_quota_exhausted(ep2, reset_seconds=3600.0)

        # 未指定任何过滤条件且 all=false 返回 400
        assert client.post("/api/providers/health/reset", json={}).status_code == 400

        # 精准清除 ep1，不影响 ep2
        res1 = client.post(
            "/api/providers/health/reset",
            json={
                "provider": "cpa",
                "endpoint": "http://192.168.31.158:8317/v1",
                "protocol": "responses",
                "model": "gemini-4",
            },
        )
        assert res1.status_code == 200
        body1 = res1.json()
        assert body1["cleared"] == 1
        assert len(body1["providers_health"]["models"]) == 1
        assert body1["providers_health"]["models"][0]["model"] == "gpt-5"
        assert coord.is_available(ep1) is True
        assert coord.is_available(ep2) is False

        # 一键清除全部剩余异常状态
        res2 = client.post("/api/providers/health/reset", json={"all": True})
        assert res2.status_code == 200
        body2 = res2.json()
        assert body2["cleared"] == 1
        assert body2["providers_health"]["models"] == []


# ---------------------------------------------------------------------------
# 15. 媒体提取顺序、豁免工具、冷瘦身无损落溢写、文本截断续留与子代理收尾/保活回归
# ---------------------------------------------------------------------------


async def test_read_media_large_base64_exempt_tools_and_lossless_cold_trim() -> None:
    """验证 qq__read_media 大图不被控长截断、skill__load/subagent__inspect 豁免截断、冷瘦身自动落溢写。"""
    step_no = 0
    bodies: list[JsonObject] = []

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal step_no
        step_no += 1
        bodies.append(json.loads(request.content))
        if step_no == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call-media",
                                        "type": "function",
                                        "function": {"name": "qq__read_media", "arguments": "{}"},
                                    },
                                    {
                                        "id": "call-skill",
                                        "type": "function",
                                        "function": {"name": "skill__load", "arguments": "{}"},
                                    },
                                    {
                                        "id": "call-inspect",
                                        "type": "function",
                                        "function": {
                                            "name": "subagent__inspect",
                                            "arguments": "{}",
                                        },
                                    },
                                    {
                                        "id": "call-mid",
                                        "type": "function",
                                        "function": {"name": "web__fetch", "arguments": "{}"},
                                    },
                                ],
                            },
                        }
                    ]
                },
            )
        return httpx.Response(200, json=answer("chat_completions", "OK"))

    spill_store = OutputSpillStore()
    large_b64 = base64.b64encode(PNG_BYTES + (b"Z" * 16_000)).decode("ascii")
    assert len(large_b64) > 20_000

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = ModelSession(
            ModelEndpoint(
                protocol="chat_completions",
                model="test",
                max_context_tokens=128_000,
                tool_output_max_chars=5_000,
                cache_cold_seconds=300,
                modalities=["image"],
                stream=False,
            ),
            "SYSTEM",
            "TURN_1",
            client=client,
            spill_store=spill_store,
        )
        r1 = await session.step([])
        call_media, call_skill, call_inspect, call_mid = r1.calls

        # 1) 真实 qq__read_media 结构（含 index 与 source）且大图 > 20KB base64
        media_result = ToolResult.success(
            {
                "media": [
                    {
                        "index": 0,
                        "type": "image",
                        "mime_type": "image/png",
                        "base64": large_b64,
                        "size": 16_068,
                        "source": "https://gchat.qpic.cn/test.png",
                    }
                ],
                "errors": [],
                "total": 1,
                "next_offset": None,
                "forward_paths": [],
            }
        )
        session.result(call_media, media_result)
        # 不得原地破坏调用方 ToolResult
        assert isinstance(media_result.data, dict)
        orig_media = media_result.data["media"]
        assert isinstance(orig_media, list) and isinstance(orig_media[0], dict)
        assert orig_media[0]["base64"] == large_b64
        assert len(session.pending_media) == 1
        assert session.pending_media[0].kind == "image"
        assert session.pending_media[0].base64 == large_b64
        assert spill_store.count == 0

        # 2) skill__load 与 subagent__inspect 即使超过 tool_output_max_chars 也不得被外层拍扁
        skill_body = "SKILL_START_" + ("规范正文" * 1_500) + "_SKILL_END"
        session.result(call_skill, ToolResult.success({"name": "demo", "instructions": skill_body}))
        inspect_report = "REPORT_START_" + ("报告内容" * 1_500) + "_REPORT_END"
        session.result(
            call_inspect,
            ToolResult.success({"subagent_id": "sub_1", "report_chunk": inspect_report}),
        )
        assert spill_store.count == 0

        # 3) 普通工具返回中等长度（未触发入库溢写，但超过冷瘦身 2000 字预览阈值）
        mid_text = "MID_START_" + ("数据行" * 1_000) + "_MID_END"
        session.result(call_mid, ToolResult.success({"text": mid_text}))
        assert spill_store.count == 0

        await session.step([])
        session.end_turn("completed")

        # 验证第 2 次请求确实把大图通过多模态 image_url 注入给模型，且未出现截断文本
        wire_turn1 = json.dumps(bodies[-1], ensure_ascii=False)
        assert "data:image/png;base64," + large_b64[:40] in wire_turn1
        assert "工具输出超长" not in wire_turn1
        assert "SKILL_END" in wire_turn1
        assert "REPORT_END" in wire_turn1

        # 4) 缓存变冷后执行冷瘦身：skill__load 完整保留；未溢写的 web__fetch 自动落入 spill_store 并附 spill_id
        session.ledger.last_request_at -= 400
        session.begin_turn("TURN_2")
        changed, _, _ = session.cold_trim()
        assert changed is True

        skill_entry = next(
            e for e in session.ledger.entries if e.kind == "tool_result" and e.tool_name == "skill__load"
        )
        assert skill_entry.pruned is False
        assert "SKILL_END" in str(skill_entry.payload["content"])

        mid_entry = next(
            e for e in session.ledger.entries if e.kind == "tool_result" and e.tool_name == "web__fetch"
        )
        assert mid_entry.pruned is True
        assert mid_entry.spill_ref is not None
        spilled = spill_store.read(mid_entry.spill_ref, offset=0, limit=10_000)
        assert spilled is not None and "_MID_END" in str(spilled["content"])


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
async def test_text_only_length_truncation_preserved_and_loop_guard_full_hash(
    protocol: str,
) -> None:
    """验证无工具调用的纯文本触发输出长度上限时保留正文不崩溃，且 LoopGuard 对超 1024 字符结果做全量哈希。"""
    def respond(_request: httpx.Request) -> httpx.Response:
        if protocol == "chat_completions":
            data = answer("chat_completions", "长正文前半段")
            data["choices"][0]["finish_reason"] = "length"
            return httpx.Response(200, json=data)
        data = answer("responses", "长正文前半段", status="incomplete")
        data["incomplete_details"] = {"reason": "max_output_tokens"}
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = ModelSession(
            ModelEndpoint(protocol=protocol, model="test", max_retries=0, stream=False),  # type: ignore[arg-type]
            "SYS",
            "USER",
            client=client,
        )
        reply = await session.step([])
        assert "长正文前半段" in reply.text
        assert "截断" in reply.text

    # LoopGuard 超过 1024 字符的相同前缀但尾部变化的结果不得误判为重复无进展
    guard = LoopGuard(reminder_thresholds=(2,), block_threshold=3, block_errors_only=False)
    shared_prefix = "P" * 2048
    call = ToolCall("c1", "poll__status", {"id": "1"})
    for step in range(5):
        note = guard.observe(call, ToolResult.success({"blob": shared_prefix + f"_step_{step}"}))
        assert note is None
        assert guard.is_blocked(call) is False



