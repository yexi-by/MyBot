"""架构升级 v2 全链路回归测试：
1. HTTP 200 SSE 限流与日额度耗尽分类、按 (endpoint, model) 粒度熔断隔离与主/子代理/压缩自动降级。
2. 全链耗尽时 QQ 群保持静默、WebUI/运行时状态告警，且不触发错误轮次的闲时压缩。
3. 闲时压缩指数退避自愈、keep_recent_turns 保留、前缀固定与陈旧 usage 清零、独立压缩模型不回退主模型。
4. Tier 0 入库溢写控长 + qq__read_spill 分页 + 热缓存 Append-Only + Tier 1 冷缓存幂等瘦身。
5. 静态工具表（9 个常驻核心 QQ 工具 + 21 个延迟工具）、qq__search_tools 封顶、qq__call_tool 并发只读与循环熔断。
6. 新配置结构（context / fallback_models / idle_compaction）TOML 增量落盘与校验。
"""

import asyncio
import base64
import json
import time
from pathlib import Path

import httpx
import pytest
from test_harness_core import Empty, FakeHub, make_store
from test_provider_context import answer
from test_runtime_sessions import message, wake

from qq_agent_harness.configuration import ConfigError, ConfigStore
from qq_agent_harness.contracts import (
    ConversationScope,
    JsonObject,
    ToolContext,
    ToolDefinition,
    ToolResult,
    json_binding,
    model_binding,
)
from qq_agent_harness.engine import ExecutionHooks, LoopGuard, execute_tool_calls
from qq_agent_harness.napcat.tools import build_tools
from qq_agent_harness.providers import MediaInput, ModelSession, ToolCall
from qq_agent_harness.registry import ToolRegistry
from qq_agent_harness.resilience import (
    QUOTA_PROBE_MAX_SECONDS,
    ProviderCoordinator,
    classify_provider_error,
)
from qq_agent_harness.runtime import AgentRuntime
from qq_agent_harness.settings import (
    IdleCompactionSettings,
    ModelChoice,
    ModelEndpoint,
    ProviderSettings,
)
from qq_agent_harness.spill import OutputSpillStore
from qq_agent_harness.subagent import SpawnSubagentInput, SubagentManager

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
                "code": "rate_limit_exceeded",
                "message": "Daily quota reached. Please retry in 14h27m30s.",
            },
        },
    )
    assert classified.error_class == "quota_exhausted"
    assert classified.retryable is False
    assert classified.reset_seconds is not None and classified.reset_seconds >= 14 * 3600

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
                'data: {"type":"error","error":{"code":"rate_limit_exceeded",'
                '"message":"Daily limit exceeded. Please retry in 14h27m30s"}}\n\n'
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
    assert isinstance(cooldown, (int, float)) and 0 < cooldown <= QUOTA_PROBE_MAX_SECONDS
    assert tripped["reset_at"] is not None


# ---------------------------------------------------------------------------
# 2. 全模型链耗尽：群内完全静默、WebUI/日志可观测、禁止对错误轮次做闲时压缩
# ---------------------------------------------------------------------------


async def test_all_models_exhausted_stays_silent_in_qq_and_blocks_idle_compaction(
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
    store.settings.groups["a"].context.idle_compaction = IdleCompactionSettings(
        enabled=True, after_minutes=5, min_tokens=0, keep_recent_turns=0, model=ModelChoice()
    )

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
                json={"error": {"message": "all available accounts are currently exhausted"}},
            )
        return httpx.Response(
            429,
            json={"error": {"message": "Daily limit exceeded. Please retry in 8h0m"}},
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
            # 两个模型各尝试 1 次即熔断，零重试风暴
            assert len(requests_seen) == 2
            # 群内完全静默（不发送任何错误刷屏消息）
            assert sent_qq == []
            key = "bot:group:a"
            retained = runtime.sessions[key]
            assert retained.outcome == "error"

            # WebUI 运行时快照明确展示两路模型已熔断
            snap = runtime.snapshot()
            health = snap["providers_health"]
            assert isinstance(health, dict)
            models = health["models"]
            assert isinstance(models, list) and len(models) == 2
            assert all(isinstance(m, dict) and m.get("state") == "open" for m in models)

            # 即使时间过去 2 小时且手动把冷却复位，error 轮次也绝不触发闲时压缩
            for ep in store.settings.session_endpoints(retained.scope):
                runtime.provider_coordinator.record_success(ep, time.monotonic() + 1.0)
            assert runtime.compact_idle_sessions(now=retained.updated_at + 7200) == []
        finally:
            await runtime.close()


# ---------------------------------------------------------------------------
# 3. 闲时压缩指数退避自愈、keep_recent_turns 保留、清空陈旧 usage、独立压缩不偷跑主模型
# ---------------------------------------------------------------------------


async def test_idle_compaction_backoff_recovery_keep_recent_turns_and_isolated_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = make_store(tmp_path)
    (tmp_path / "k.md").write_text("PINNED_KNOWLEDGE_V2", encoding="utf-8")
    store.settings.groups["a"].knowledge_files = ["k.md"]
    store.settings.providers["idle1"] = ProviderSettings(
        protocol="chat_completions", base_url="https://idle1.example/v1", max_retries=4
    )
    store.settings.providers["idle2"] = ProviderSettings(
        protocol="chat_completions", base_url="https://idle2.example/v1", max_retries=4
    )
    store.settings.groups["a"].context.idle_compaction = IdleCompactionSettings(
        enabled=True,
        after_minutes=5,
        min_tokens=1,
        keep_recent_turns=2,
        model=ModelChoice(provider="idle1", name="cheap-a"),
        fallback_models=[ModelChoice(provider="idle2", name="cheap-b")],
    )
    monkeypatch.setattr("qq_agent_harness.providers.retry_delay", lambda *_: 0)

    fail_idle2 = True
    summary_urls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        url = str(request.url)
        if "tools" not in body:
            summary_urls.append(url)
            if "idle1.example" in url:
                return httpx.Response(500, json={"error": {"message": "idle1 down"}})
            if "idle2.example" in url:
                if fail_idle2:
                    return httpx.Response(500, json={"error": {"message": "idle2 down"}})
                return httpx.Response(200, json=answer("chat_completions", "TURN1_SUMMARY"))
            pytest.fail(f"显式配置了独立闲时模型后绝不能回退调用主模型：{url}")
        usage = {
            "input_tokens": 500,
            "output_tokens": 20,
            "input_tokens_details": {"cached_tokens": 400},
        }
        return httpx.Response(200, json=answer("responses", "REPLY_OK", usage=usage))

    key = "bot:group:a"
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runtime = AgentRuntime(
            store,
            ToolRegistry(lambda: store.settings),
            FakeHub(),
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        try:
            await wake(runtime, message("TURN_ONE_OLD_" + "旧" * 80, "a", "group", "member"))
            await wake(runtime, message("TURN_TWO_KEEP", "a", "group", "member"))
            await wake(runtime, message("TURN_THREE_KEEP", "a", "group", "member"))
            retained = runtime.sessions[key]
            assert retained.model is not None
            assert retained.model.context_state["cached_tokens"] == 400

            ended = retained.updated_at
            # 第一次闲时压缩：idle1 与 idle2 均失败 -> 指数退避，且未调用主模型
            assert runtime.compact_idle_sessions(now=ended + 400) == [key]
            await asyncio.gather(*list(runtime.workers.values()))
            assert retained.idle_failures == 1
            assert retained.idle_retry_after > time.monotonic()
            assert retained.idle_compacted_turn == 0
            # 退避期内不会反复重试轰炸
            assert runtime.compact_idle_sessions(now=ended + 500) == []

            # 退避期结束且 idle2 恢复 -> 自动通过 idle2 完成压缩
            fail_idle2 = False
            retained.idle_retry_after = time.monotonic() - 1.0
            assert runtime.compact_idle_sessions(now=ended + 600) == [key]
            await asyncio.gather(*list(runtime.workers.values()))
            assert retained.idle_failures == 0
            assert retained.idle_compacted_turn == 3

            # 验证固定前缀 [system, knowledge] + summary(仅第 1 轮) + 保留的近期 2 轮原文
            items_text = json.dumps(retained.model.items, ensure_ascii=False)
            assert "PINNED_KNOWLEDGE_V2" in items_text
            assert "TURN1_SUMMARY" in items_text
            assert "TURN_ONE_OLD_" not in items_text
            assert "TURN_TWO_KEEP" in items_text
            assert "TURN_THREE_KEEP" in items_text

            # 验证压缩后清空陈旧 cached_tokens，并区分对话与工具 token
            state = retained.model.context_state
            assert state.get("cached_tokens") is None
            assert state["epoch"] == 2
            assert isinstance(state["conversation_tokens"], int)
            assert isinstance(state["tools_tokens"], int)
            assert any("idle2.example" in u for u in summary_urls)
            assert not any("api.openai.com" in u for u in summary_urls)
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
                max_context_tokens=64_000,
                tool_output_max_chars=2000,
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
        big_result = ToolResult.success(
            {
                "text": "HEAD_SPILL_" + ("A" * 10_000) + "_MIDDLE_MARKER_" + ("B" * 10_000) + "_TAIL_SPILL",
                "media": [{"type": "image", "data": "kept-media-meta"}],
            }
        )
        session.result(r1.calls[0], big_result)
        b64_img = base64.b64encode(PNG_BYTES).decode("ascii")
        assert session.add_media([MediaInput("image", "image/png", b64_img)]) == []

        # Tier 0 入库即溢写，同时完整保留 media 字段
        assert spill_store.count == 1
        tool_entry = next(e for e in session.ledger.entries if e.kind == "tool_result")
        assert tool_entry.spill_ref is not None
        parsed_tool = json.loads(str(tool_entry.payload["content"]))
        assert parsed_tool["data"]["media"] == [{"type": "image", "data": "kept-media-meta"}]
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

        # 超过 cache_cold_seconds 后进入第 3 轮：自动触发 Tier 1 冷缓存瘦身（零模型调用）
        session.ledger.last_request_at -= 400
        session.begin_turn("TURN_3_COLD")
        await session.step([])
        assert session.context_state["prunes"] == 1
        assert tool_entry.pruned is True
        final_text = json.dumps(bodies[-1], ensure_ascii=False)
        assert "已冷缓存卸载" in final_text
        assert "PRIVATE_REASONING_T1" not in final_text

        # 幂等性校验：再次调用 cold_trim 不产生二次改写
        changed_again, _, _ = session.cold_trim(idle=True)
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
    }
    # 仅 9 个核心常驻 QQ 工具（未开 workspace 时自动隐藏依赖工作区的 qq__save_media_to_workspace）+ 2 个静态代理元工具
    assert eager_names == (
        expected_core_qq - {"qq__save_media_to_workspace"}
    ) | {"qq__search_tools", "qq__call_tool"}
    # 其余所有低频 QQ 工具全部延迟，不占用常驻前缀
    assert {t.name for t in registry.tools.values() if not t.deferred} == expected_core_qq
    assert sum(1 for t in registry.tools.values() if t.deferred) >= 80

    # qq__search_tools 检索超过 8 个匹配项时：完整 Schema 封顶 8 项，其余收入 more_tools，且顶层定义不变
    defs_before = registry.definitions(ctx)
    search_all = await registry.execute(ctx, "qq__search_tools", {"query": "group"})
    assert search_all.status == "ok" and isinstance(search_all.data, dict)
    matched = search_all.data.get("matched")
    more_tools = search_all.data.get("more_tools")
    assert isinstance(matched, list) and len(matched) == 8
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
                429, json={"error": {"message": "Daily limit exceeded. Please retry in 10h0m"}}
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
# 7. 新配置 Schema（context + fallback_models + idle_compaction）TOML 往返与校验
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
        "target_percent": 35,
        "tool_output_max_chars": 8000,
        "cache_cold_seconds": 600,
        "idle_compaction": {
            "enabled": True,
            "after_minutes": 45,
            "min_tokens": 60000,
            "keep_recent_turns": 3,
            "model": {"provider": "cpa", "name": "gpt-5-mini"},
            "fallback_models": [{"provider": "test", "name": "test"}],
        },
    }
    store.save(data, store.last_sha)

    reloaded = ConfigStore(store.path)
    group_a = reloaded.settings.groups["a"]
    assert group_a.fallback_models[0].provider == "cpa"
    assert group_a.subagent.fallback_models[0].name == "gpt-5-mini"
    assert group_a.context.trigger_percent == 75
    assert group_a.context.target_percent == 35
    assert group_a.context.tool_output_max_chars == 8000
    assert group_a.context.cache_cold_seconds == 600
    assert group_a.context.idle_compaction.keep_recent_turns == 3
    assert group_a.context.idle_compaction.model.name == "gpt-5-mini"

    # target_percent >= trigger_percent 必须被配置校验拒绝
    bad_data = reloaded.settings.model_dump(mode="json")
    bad_data["groups"]["a"]["context"]["target_percent"] = 80
    with pytest.raises(ConfigError):
        reloaded.save(bad_data, reloaded.last_sha)

    # fallback_models 引用不存在的服务商必须被拒绝
    bad_fb = reloaded.settings.model_dump(mode="json")
    bad_fb["groups"]["a"]["fallback_models"] = [{"provider": "ghost", "name": "x"}]
    with pytest.raises(ConfigError) as err:
        reloaded.save(bad_fb, reloaded.last_sha)
    assert any(
        issue["path"] == ["groups", "a", "fallback_models", "0", "provider"]
        for issue in err.value.issues
    )
