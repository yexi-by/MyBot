"""缓存命中率优化专项单测：收益门槛、热前缀压缩、临期预压缩防竞态、静态目录进 system 与父会话亲和。"""

from __future__ import annotations

import asyncio
import copy
import json
import time
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from test_mybot_core import FakeHub, make_store
from test_napcat import Bot

from mybot.contracts import (
    ConversationScope,
    JsonObject,
    Message,
    ToolContext,
    ToolResult,
)
from mybot.providers import IN_PREFIX_COMPACTION_MARKER, ModelSession
from mybot.registry import ToolRegistry
from mybot.runtime import AgentRuntime
from mybot.settings import ContextSettings, ModelEndpoint
from mybot.skills import build_tools as skill_tools
from mybot.spill import OutputSpillStore
from mybot.subagent import SubagentManager
from mybot.subagent import build_tools as subagent_tools


def _answer(protocol: Literal["chat_completions", "responses"], text: str = "ok", **extra: Any) -> JsonObject:
    if protocol == "chat_completions":
        return {
            "choices": [
                {"finish_reason": "stop", "message": {"role": "assistant", "content": text}}
            ],
            **extra,
        }
    return {
        "status": "completed",
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            }
        ],
        **extra,
    }


def _call_answer(protocol: Literal["chat_completions", "responses"], call_id: str) -> JsonObject:
    if protocol == "chat_completions":
        return {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": call_id,
                                "type": "function",
                                "function": {"name": "lookup", "arguments": "{}"},
                            }
                        ],
                    },
                }
            ]
        }
    return {
        "status": "completed",
        "output": [
            {
                "type": "function_call",
                "call_id": call_id,
                "name": "lookup",
                "arguments": "{}",
            }
        ],
    }


async def _wait_until(predicate: Any, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_cold_trim_min_savings_guard_and_prune_relief_preserves_hot_prefix() -> None:
    """收益不足时 cold_trim 原子跳过且不污染 spill_store；80% 触发时压不回回落线则保前缀直进热压缩。"""
    bodies: list[JsonObject] = []
    headers: list[dict[str, str]] = []
    step_no = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal step_no
        body = json.loads(request.content)
        bodies.append(body)
        headers.append(dict(request.headers))
        if IN_PREFIX_COMPACTION_MARKER in json.dumps(body, ensure_ascii=False):
            return httpx.Response(200, json=_answer("chat_completions", "热前缀压缩摘要"))
        step_no += 1
        if step_no == 1:
            return httpx.Response(200, json=_call_answer("chat_completions", "c1"))
        return httpx.Response(200, json=_answer("chat_completions", "回复正文"))

    spill_store = OutputSpillStore()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        # 1) 收益低于门槛时原子跳过，既不修改条目也不写入 spill_store。
        session = ModelSession(
            ModelEndpoint(
                protocol="chat_completions",
                model="gemini-4-neon-xhigh",
                reasoning_effort="xhigh",
                max_context_tokens=20_000,
                cache_cold_seconds=60,
                cold_trim_min_savings_percent=30,
                cold_trim_min_savings_tokens=4_000,
                prune_relief_percent=45,
                tool_output_max_chars=50_000,
                stream=False,
            ),
            "固定系统提示",
            "第一轮问题",
            client=client,
            spill_store=spill_store,
        )
        r1 = await session.step([])
        # 历史工具结果 ~2500 字符（可裁约 200~300 token，远低于 30% / 4000 token 门槛）
        session.result(r1.calls[0], ToolResult.success({"content": "A" * 2_600}))
        await session.step([])
        session.end_turn("completed")

        session.begin_turn("第二轮很长的纯文本内容 " + ("背景文本" * 3_500))
        session.ledger.last_request_at = time.monotonic() - 120
        before_entries = copy.deepcopy(session.items)
        await session.step([])
        assert session.ledger.prunes == 0
        assert spill_store.count == 0
        assert session.items[: len(before_entries)] == before_entries

        # 2) 推高到 80%~92% 触发压缩，但可裁剪的工具结果远不足以压回 45%：
        #    cold_trim 必须跳过，保持完整热前缀进入热前缀压缩！
        session.end_turn("completed")
        session.begin_turn("第三轮推高到触发线 " + ("继续讨论" * 1_500))
        # 让 last_request_at 保持热态
        session.ledger.last_request_at = time.monotonic()
        tool_defs: list[JsonObject] = [
            {"name": "lookup", "description": "查询", "parameters": {"type": "object", "properties": {}}}
        ]
        await session.step(tool_defs)
        assert session.ledger.prunes == 0
        assert session.ledger.compactions == 1
        # 找到热前缀压缩请求，验证其保留了 tools、xhigh、Session-Id，且未改写历史工具结果
        comp_idx = next(
            i for i, b in enumerate(bodies) if IN_PREFIX_COMPACTION_MARKER in json.dumps(b, ensure_ascii=False)
        )
        comp_body = bodies[comp_idx]
        assert comp_body.get("reasoning_effort") == "xhigh"
        assert "tools" in comp_body and len(comp_body["tools"]) == 1  # type: ignore[arg-type]
        assert headers[comp_idx].get("session-id") == session.cache_session_id()
        assert "A" * 2_600 in json.dumps(comp_body, ensure_ascii=False)


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
async def test_in_prefix_compaction_fallback_to_standalone_on_tool_call_and_disable_toggle(
    protocol: Literal["chat_completions", "responses"],
) -> None:
    """热前缀压缩返回违规工具调用时自动回落独立分块摘要；关闭开关时直接走独立摘要。"""
    seen: list[tuple[bool, bool, str | None]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        is_in_prefix = IN_PREFIX_COMPACTION_MARKER in json.dumps(body, ensure_ascii=False)
        has_tools = "tools" in body
        seen.append((is_in_prefix, has_tools, request.headers.get("session-id")))
        if is_in_prefix:
            # 模拟模型无视指令误调用工具 -> 应自动回落到无 tools 的独立分块摘要
            return httpx.Response(200, json=_call_answer(protocol, "bad-tool-call"))
        if not has_tools:
            return httpx.Response(200, json=_answer(protocol, "独立分块兜底摘要"))
        return httpx.Response(200, json=_answer(protocol, "正常回答 " + ("内容" * 1_050)))

    tool_defs: list[JsonObject] = [
        {"name": "lookup", "description": "查询", "parameters": {"type": "object", "properties": {}}}
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = ModelSession(
            ModelEndpoint(
                protocol=protocol,
                model="gemini-4-neon-xhigh",
                reasoning_effort="xhigh",
                max_context_tokens=4_096,
                in_prefix_compaction=True,
                stream=False,
            ),
            "系统指令",
            "第一轮 " + ("问题" * 900),
            client=client,
        )
        await session.step(tool_defs)
        session.end_turn("completed")
        session.begin_turn("第二轮")
        await session.step(tool_defs)
        assert session.ledger.compactions == 1
        # 先尝试了一次热前缀压缩（带 tools + Session-Id），随后回落一次独立分块摘要（无 tools、无 Session-Id）
        assert any(in_p and has_t and sid == session.cache_session_id() for in_p, has_t, sid in seen)
        assert any((not in_p) and (not has_t) and sid is None for in_p, has_t, sid in seen)

        # 关闭 in_prefix_compaction 时不再尝试热前缀压缩
        seen.clear()
        off_session = ModelSession(
            ModelEndpoint(
                protocol=protocol,
                model="gemini-4-neon-xhigh",
                reasoning_effort="xhigh",
                max_context_tokens=4_096,
                in_prefix_compaction=False,
                stream=False,
            ),
            "系统指令",
            "第一轮 " + ("问题" * 900),
            client=client,
        )
        await off_session.step(tool_defs)
        off_session.end_turn("completed")
        off_session.begin_turn("第二轮")
        await off_session.step(tool_defs)
        assert off_session.ledger.compactions == 1
        assert not any(in_p for in_p, _, _ in seen)
        assert any((not has_t) and sid is None for _, has_t, sid in seen)


async def test_pre_expiry_compaction_keeps_recent_turn_and_cancels_atomically_on_new_message(
    tmp_path: Path,
) -> None:
    """空闲到期自动触发临期预压缩并保留最近 1 轮；压缩中途收到新消息立即取消且零改写、重算计时。"""
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].model.max_context_tokens = 4_096
    store.settings.groups["a"].context = ContextSettings(
        trigger_percent=85,
        target_percent=30,
        pre_expiry_compact_seconds=1,
        pre_expiry_compact_percent=50,
        pre_expiry_keep_recent_turns=1,
        cache_cold_seconds=7_200,
    )
    registry = ToolRegistry(lambda: store.settings)
    hub = FakeHub()
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")

    compaction_started = asyncio.Event()
    release_compaction = asyncio.Event()
    block_first_compaction = True
    seen_compaction_bodies: list[JsonObject] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal block_first_compaction
        body = json.loads(request.content)
        if IN_PREFIX_COMPACTION_MARKER in json.dumps(body, ensure_ascii=False):
            seen_compaction_bodies.append(body)
            if block_first_compaction:
                block_first_compaction = False
                compaction_started.set()
                await release_compaction.wait()
            return httpx.Response(200, json=_answer("chat_completions", "更早轮次的精炼记忆"))
        return httpx.Response(200, json=_answer("chat_completions", "本轮不发言。"))

    def make_msg(mid: str, text: str) -> Message:
        return Message(
            scope=scope,
            message_id=mid,
            sender_id="u1",
            sender_name="群友",
            time=int(time.time()),
            segments=[{"type": "at", "data": {"qq": "bot"}}, {"type": "text", "data": {"text": text}}],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runtime = AgentRuntime(
            store,
            registry,
            hub,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        try:
            # 1) Turn 1 塞入足够上下文超过 50% (2048 tokens) 但低于 85% (3481 tokens)
            await runtime.receive(make_msg("m1", "第一轮旧话题 " + ("长资料" * 900)))
            await _wait_until(lambda: not runtime.workers)
            retained = runtime.sessions[scope.key]
            assert retained.model is not None
            assert retained.model.ledger.compactions == 0

            # 2) 等 1 秒后临期预压缩开始进入在途请求；此时立刻发来一条新消息 m2！
            await asyncio.wait_for(compaction_started.wait(), timeout=3.0)
            assert scope.key in runtime.pre_expiry_active
            version_before = retained.model.version
            items_before = copy.deepcopy(retained.model.items)

            await runtime.receive(make_msg("m2", "打断预压缩的新消息"))
            await _wait_until(lambda: not runtime.workers)

            # 在途预压缩已被立即取消：未产生摘要、旧条目原封不动且新消息已接续在热上下文后！
            assert retained.model.ledger.compactions == 0
            assert retained.model.version > version_before
            assert retained.model.items[: len(items_before)] == items_before
            assert "打断预压缩的新消息" in json.dumps(retained.model.items, ensure_ascii=False)

            # 3) Turn 2 结束后重新计时，1 秒后无人说话 -> 临期预压缩顺利完成！
            #    保留最近 1 轮（m2）原文，压缩更早的 Turn 1（m1）为 origin="pre_expiry" 摘要。
            await _wait_until(lambda: retained.model is not None and retained.model.ledger.compactions == 1, timeout=4.0)
            assert any(
                e.kind == "summary" and e.origin == "pre_expiry" for e in retained.model.entries
            )
            serialized = json.dumps(retained.model.items, ensure_ascii=False)
            assert "更早轮次的精炼记忆" in serialized
            assert "打断预压缩的新消息" in serialized
            assert "第一轮旧话题" not in serialized
            # 压缩完成后占用已大幅低于阈值，不会再次触发重复预压缩。
            assert scope.key not in runtime.pre_expiry_tasks
        finally:
            release_compaction.set()
            await runtime.close()


async def test_static_catalogs_in_system_prompt_prevent_cross_group_first_message_collision(
    tmp_path: Path,
) -> None:
    """静态技能与延迟工具目录进入 system 提示词，使不同群的首条非系统消息天然唯一且跨压缩免重注入。"""
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["skills"] = True
    store.settings.groups["b"] = store.settings.groups["a"].model_copy(deep=True)
    store.save_file(
        "skills/demo-skill.md",
        "---\nname: demo-skill\ndescription: 示例技能规范\n---\n操作步骤。\n",
        expected_sha=None,
    )
    registry = ToolRegistry(lambda: store.settings)
    for t in skill_tools(lambda: store):
        registry.add(t)

    seen_bodies: list[JsonObject] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_answer("chat_completions", "本轮不发言。"))

    hub = FakeHub()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runtime = AgentRuntime(
            store,
            registry,
            hub,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        try:
            for peer in ("a", "b"):
                scope = ConversationScope(bot_id="bot", kind="group", peer_id=peer)
                await runtime.receive(
                    Message(
                        scope=scope,
                        message_id=f"m-{peer}",
                        sender_id="u1",
                        sender_name="群友",
                        time=int(time.time()),
                        segments=[
                            {"type": "at", "data": {"qq": "bot"}},
                            {"type": "text", "data": {"text": f" 你好群 {peer}"}},
                        ],
                    )
                )
            await _wait_until(lambda: not runtime.workers)
            assert len(seen_bodies) == 2
            msgs_a = seen_bodies[0]["messages"]
            msgs_b = seen_bodies[1]["messages"]
            assert isinstance(msgs_a, list) and isinstance(msgs_b, list)
            # system 提示词包含技能目录，且两群共享完全一致的 system 前缀
            sys_a = str(msgs_a[0]["content"])  # type: ignore[index]
            sys_b = str(msgs_b[0]["content"])  # type: ignore[index]
            assert "可用技能目录" in sys_a and "demo-skill" in sys_a
            assert sys_a == sys_b
            # 首条非 system 消息（contents[0]）直接是各自群聊消息，天然区分群号、绝不撞车
            first_user_a = str(msgs_a[1]["content"])  # type: ignore[index]
            first_user_b = str(msgs_b[1]["content"])  # type: ignore[index]
            assert "可用技能目录" not in first_user_a
            assert first_user_a != first_user_b
        finally:
            await runtime.close()


async def test_subagent_propagates_parent_cache_session_id_header(tmp_path: Path) -> None:
    """子代理启动时自动携带主会话 Session-Id 作为 X-Parent-Session-Id，并把静态目录放入 system。"""
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.settings.groups["a"].policy.categories["skills"] = True
    store.save_file(
        "skills/sub-skill.md",
        "---\nname: sub-skill\ndescription: 子代理技能\n---\n步骤。\n",
        expected_sha=None,
    )
    registry = ToolRegistry(lambda: store.settings)
    for t in skill_tools(lambda: store):
        registry.add(t)

    seen_headers: list[dict[str, str]] = []
    seen_bodies: list[JsonObject] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        seen_bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_answer("chat_completions", "子任务完成"))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    parent_cache_id = "11111111-2222-5333-8444-555555555555"
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        manager = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            get_parent_cache_session_id=lambda _key: parent_cache_id,
        )
        for t in subagent_tools(manager):
            registry.add(t)
        try:
            ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())
            res = await registry.execute(ctx, "subagent__spawn", {"task": "做个快速核对"})
            assert res.status == "ok"
            await _wait_until(lambda: not manager.has_active(scope.key))
            assert seen_headers and seen_headers[0].get("x-parent-session-id") == parent_cache_id
            assert seen_headers[0].get("session-id") != parent_cache_id
            msgs = seen_bodies[0]["messages"]
            assert isinstance(msgs, list)
            assert "可用技能目录" in str(msgs[0]["content"])  # type: ignore[index]
            assert "可用技能目录" not in str(msgs[1]["content"])  # type: ignore[index]
        finally:
            await manager.close()


async def test_api_calibrated_usage_preserved_for_pre_expiry_and_95_percent_trigger_in_prefix() -> None:
    """复现线上双场景：本地粗估偏低时空闲预压缩仍须命中 API 校准锚点；95% 触发线仍须走热前缀压缩。"""
    seen_bodies: list[JsonObject] = []
    seen_headers: list[dict[str, str]] = []
    step_no = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal step_no
        body = json.loads(request.content)
        seen_bodies.append(body)
        seen_headers.append(dict(request.headers))
        if IN_PREFIX_COMPACTION_MARKER in json.dumps(body, ensure_ascii=False):
            return httpx.Response(200, json=_answer("chat_completions", "热前缀高占比摘要"))
        step_no += 1
        if step_no == 1:
            # 模拟群 539522193：本地粗估仅约几百 token，但真实 API 校准已达 343,544 / 512,000 (67.1%)
            return httpx.Response(
                200,
                json=_answer(
                    "chat_completions",
                    "第一轮回答",
                    usage={"prompt_tokens": 343_494, "completion_tokens": 50},
                ),
            )
        if step_no == 2:
            # 模拟群 417632316：真实 API 校准到达 487,135 / 512,000 (95.14%)
            return httpx.Response(
                200,
                json=_answer(
                    "chat_completions",
                    "第二轮回答",
                    usage={"prompt_tokens": 485_962, "completion_tokens": 1_173},
                ),
            )
        return httpx.Response(200, json=_answer("chat_completions", "第三轮回答"))

    tool_defs: list[JsonObject] = [
        {"name": "lookup", "description": "查询", "parameters": {"type": "object", "properties": {}}}
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = ModelSession(
            ModelEndpoint(
                protocol="chat_completions",
                model="gemini-4-neon-xhigh",
                reasoning_effort="xhigh",
                max_context_tokens=512_000,
                compaction_trigger_percent=95,
                compaction_target_percent=35,
                pre_expiry_compact_seconds=2_700,
                pre_expiry_compact_percent=60,
                pre_expiry_keep_recent_turns=1,
                stream=False,
            ),
            "固定系统提示",
            "第一轮输入",
            client=client,
        )
        # 带非空 action_state（模拟发送回执使 _action_est() 变大），验证锚点不被临时尾部破坏。
        session.action_state = {
            "send_attempts": 1,
            "sent_receipts": [{"action": "send_group_msg", "status": "ok", "message_id": "12345678"}],
        }
        await session.step(tool_defs)
        session.end_turn("completed")

        # 空闲无额外尾部时 total_tokens() 仍保持 ~343k（不再跌回几百 token 粗估），且满足临期预压缩条件！
        assert session.ledger.total_tokens() > 340_000
        assert session.can_pre_expiry_compact() is True

        # 下一轮把真实用量推到 95.14% (487,135 / 512,000)，再进入第三轮触发 95% 轮内压缩：
        session.begin_turn("第二轮短输入")
        await session.step(tool_defs)
        session.end_turn("completed")
        assert session.ledger.total_tokens() > 486_400

        session.begin_turn("第三轮短输入")
        await session.step(tool_defs)
        assert session.ledger.compactions == 1
        # 确认 95% 触发时仍然命中热前缀压缩（保留 tools、xhigh、Session-Id），没有被 0.95 上限错误拦截！
        comp_idx = next(
            i for i, b in enumerate(seen_bodies) if IN_PREFIX_COMPACTION_MARKER in json.dumps(b, ensure_ascii=False)
        )
        assert "tools" in seen_bodies[comp_idx]
        assert seen_bodies[comp_idx].get("reasoning_effort") == "xhigh"
        assert seen_headers[comp_idx].get("session-id") == session.cache_session_id()
