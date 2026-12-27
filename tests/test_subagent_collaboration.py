"""阶段一回归测试：子代理独立路由与模态继承、能力感知、无损交接、双向沟通与 waiting_input 续跑。"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path

import httpx
import pytest
from test_mybot_core import FakeHub, make_store
from test_provider_context import answer

from mybot.contracts import (
    ConversationScope,
    GeneratedMedia,
    JsonObject,
    JsonValue,
    Message,
    ToolContext,
    remember_generated,
)
from mybot.napcat.media import MediaReader
from mybot.napcat.tools import build_tools as napcat_tools
from mybot.providers import ModelSession
from mybot.registry import ToolRegistry
from mybot.runtime import AgentRuntime
from mybot.settings import ModelChoice, ProviderSettings
from mybot.subagent import SpawnSubagentInput, SubagentBusyError, SubagentManager, SubagentRecord
from mybot.subagent import build_tools as subagent_tools

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a3ioAAAAASUVORK5CYII="
)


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


class _MsgBot:
    def __init__(self, messages: dict[str, JsonObject]) -> None:
        self.messages = messages

    async def call(
        self, action: str, params: JsonObject, *, timeout: float | None = None
    ) -> JsonValue:
        _ = timeout
        if action == "get_msg":
            mid = str(params.get("message_id", ""))
            if mid not in self.messages:
                raise ValueError(f"消息不存在：{mid}")
            return self.messages[mid]
        return {}


def test_subagent_modalities_inheritance_and_fallback_isolation(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["eng"] = ProviderSettings(
        protocol="responses", base_url="https://eng.example/v1", stream=False
    )
    conv = store.settings.groups["a"]
    conv.model.modalities = ["text", "image", "audio"]
    conv.fallback_models = [ModelChoice(provider="test", name="chat-fallback")]

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")

    # 1. 未配置独立子代理模型时，整体继承主会话模型链与模态
    inherited = store.settings.subagent_endpoints(scope)
    assert [ep.model for ep in inherited] == [conv.model.name, "chat-fallback"]
    assert inherited[0].modalities == ["text", "image", "audio"]

    # 2. 配置独立子代理模型并覆写 modalities：其 fallback_models 优先继承子代理模态，默认不追加主会话回落链
    conv.subagent.model = ModelChoice(
        provider="eng",
        name="codex-5",
        reasoning_effort="high",
        modalities=["text", "image"],
    )
    conv.subagent.fallback_models = [
        ModelChoice(provider="eng", name="codex-5-mini"),
        ModelChoice(provider="eng", name="codex-text-only", modalities=["text"]),
    ]
    conv.subagent.inherit_session_fallbacks = False
    isolated = store.settings.subagent_endpoints(scope)
    assert [ep.model for ep in isolated] == ["codex-5", "codex-5-mini", "codex-text-only"]
    assert isolated[0].modalities == ["text", "image"]
    assert isolated[1].modalities == ["text", "image"]
    assert isolated[2].modalities == ["text"]

    # 3. 显式开启 inherit_session_fallbacks=True 时才追加主会话回落链
    conv.subagent.inherit_session_fallbacks = True
    with_session_fb = store.settings.subagent_endpoints(scope)
    assert [ep.model for ep in with_session_fb] == [
        "codex-5",
        "codex-5-mini",
        "codex-text-only",
        "chat-fallback",
    ]
    assert with_session_fb[-1].modalities == ["text", "image", "audio"]


def test_main_session_static_system_includes_subagent_profile(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["eng"] = ProviderSettings(
        protocol="responses", base_url="https://eng.example/v1", stream=False
    )
    conv = store.settings.groups["a"]
    conv.policy.categories["subagent"] = True
    conv.subagent.model = ModelChoice(
        provider="eng",
        name="gpt-5.3-codex",
        reasoning_effort="xhigh",
        modalities=["text", "image"],
    )
    conv.subagent.capability_note = "擅长复杂代码架构、测试调试与数据处理"

    registry = ToolRegistry(lambda: store.settings)
    runtime = AgentRuntime(store, registry, FakeHub())
    manager = SubagentManager(lambda: store, registry)
    for tool in subagent_tools(manager):
        registry.add(tool)

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    sys_prompt = runtime._compose_system_prompt(scope, store.settings)
    assert "后台子代理配置" in sys_prompt
    assert "gpt-5.3-codex" in sys_prompt
    assert "xhigh" in sys_prompt
    assert "擅长复杂代码架构、测试调试与数据处理" in sys_prompt

    # 未开放 subagent 权限的会话不注入后台子代理配置
    conv.policy.categories["subagent"] = False
    sys_no_sub = runtime._compose_system_prompt(scope, store.settings)
    assert "后台子代理配置" not in sys_no_sub


async def test_subagent_structured_handoff_reply_chain_generated_and_cross_group_denied(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.settings.groups["a"].policy.categories["media"] = True

    bot = _MsgBot(
        {
            "m1": {
                "message_id": "m1",
                "message_type": "group",
                "group_id": "a",
                "sender": {"user_id": "u1", "nickname": "群友甲"},
                "time": 1700000001,
                "message": [{"type": "text", "data": {"text": "最原始的需求说明"}}],
            },
            "m2": {
                "message_id": "m2",
                "message_type": "group",
                "group_id": "a",
                "sender": {"user_id": "u2", "nickname": "群友乙"},
                "time": 1700000002,
                "message": [
                    {"type": "reply", "data": {"id": "m1"}},
                    {"type": "text", "data": {"text": "按上面那个改一下"}},
                ],
            },
            "m_other_group": {
                "message_id": "m_other_group",
                "message_type": "group",
                "group_id": "other_group",
                "sender": {"user_id": "u9", "nickname": "外群人"},
                "time": 1700000003,
                "message": [{"type": "text", "data": {"text": "外群机密"}}],
            },
        }
    )

    registry = ToolRegistry(lambda: store.settings)
    for t in napcat_tools(store.settings.napcat):
        registry.add(t)

    seen_bodies: list[JsonObject] = []
    done = asyncio.Event()

    def respond(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content))
        return httpx.Response(200, json=answer("chat_completions", "交接已收到并完成"))

    async def on_wake(*_args: object) -> bool:
        done.set()
        return True

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            on_wake=on_wake,
            read_media=MediaReader(store.settings.napcat).read_many,
        )
        for t in subagent_tools(mgr):
            registry.add(t)
        try:
            scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
            ctx = ToolContext(scope=scope, turn_id="t1", napcat=bot)
            remember_generated(ctx.generated_media, GeneratedMedia("gen-main-1", PNG_BYTES, "image/png"))

            # 1. 跨群消息 ID 必须被拒绝
            denied = await registry.execute(
                ctx,
                "subagent__spawn",
                {"task": "越权测试", "message_ids": ["m_other_group"]},
            )
            assert denied.status == "error" and denied.error_type == "InvalidArguments"

            # 2. 合法结构化交接：m2 自动展开 reply 链拿到 m1，同时同步 generated_ids 与 work_dir
            ok = await registry.execute(
                ctx,
                "subagent__spawn",
                {
                    "title": "无损交接任务",
                    "task": "结合引用消息与参考图实现功能",
                    "work_dir": "projects/demo",
                    "message_ids": ["m2"],
                    "include_reply_chain": True,
                    "workspace_paths": ["projects/demo/spec.md"],
                    "generated_ids": ["gen-main-1"],
                },
            )
            assert ok.status == "ok" and isinstance(ok.data, dict)
            assert ok.data["work_dir"] == "projects/demo"
            assert ok.data["handed_off_messages"] == 2
            assert ok.data["handed_off_generated_ids"] == ["gen-main-1"]
            await asyncio.wait_for(done.wait(), timeout=3.0)

            assert seen_bodies
            req_dump = json.dumps(seen_bodies[0], ensure_ascii=False)
            assert "最原始的需求说明" in req_dump
            assert "按上面那个改一下" in req_dump
            assert "projects/demo" in req_dump
            assert "gen-main-1" in req_dump
            # 生成的 PNG 图片已作为原生多模态输入附带给支持 image 模态的子代理
            assert "data:image/png;base64," in req_dump
        finally:
            await mgr.close()


async def test_subagent_notify_parent_progress_and_waiting_input_releases_slot_and_resumes_in_place(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    # 单会话并发上限设为 1，严格验证 waiting_input 释放执行槽给排队中的子代理 B！
    store.settings.groups["a"].subagent.max_active = 1

    registry = ToolRegistry(lambda: store.settings)
    events: list[tuple[str, str]] = []
    need_input_evt = asyncio.Event()
    b_done_evt = asyncio.Event()
    a_done_evt = asyncio.Event()
    a_calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal a_calls
        body = json.loads(request.content)
        payload = json.dumps(body, ensure_ascii=False)
        if "TASK_B" in payload:
            return httpx.Response(200, json=answer("chat_completions", "子代理B顺利抢槽完成"))
        a_calls += 1
        if a_calls == 1:
            return httpx.Response(
                200,
                json=_chat_tool_calls(
                    (
                        "np-1",
                        "subagent__notify_parent",
                        {
                            "message": "已完成脚手架搭建",
                            "wait_for_reply": False,
                            "artifacts": ["proj/a/main.py"],
                        },
                    )
                ),
            )
        if a_calls == 2:
            return httpx.Response(
                200,
                json=_chat_tool_calls(
                    (
                        "np-2",
                        "subagent__notify_parent",
                        {
                            "message": "请问 API 返回使用 JSON 还是 YAML？",
                            "wait_for_reply": True,
                            "artifacts": ["proj/a/schema.json"],
                        },
                    )
                ),
            )
        assert "用 JSON 格式" in payload
        return httpx.Response(200, json=answer("chat_completions", "已按 JSON 完成开发验证"))

    async def on_wake(
        _scope: ConversationScope,
        _parent_sid: str,
        _event_id: str,
        event_type: str,
        title: str,
        text: str,
    ) -> bool:
        events.append((event_type, text))
        if event_type == "need_input":
            need_input_evt.set()
        elif event_type == "completed" and title == "任务B":
            b_done_evt.set()
        elif event_type == "completed" and title == "任务A":
            a_done_evt.set()
        return True

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            on_wake=on_wake,
        )
        for t in subagent_tools(mgr):
            registry.add(t)
        try:
            scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
            ctx = ToolContext(scope=scope, turn_id="t-main", napcat=_MsgBot({}))

            # 主会话不能调用 subagent__notify_parent
            main_denied = await registry.execute(
                ctx, "subagent__notify_parent", {"message": "不应允许"}
            )
            assert main_denied.status == "error" and main_denied.error_type == "InvalidOperation"

            # 同时派生 A 和 B（max_active=1，B 初始排队）
            rec_a = mgr.spawn(ctx, SpawnSubagentInput(title="任务A", task="TASK_A", work_dir="proj/a"))
            rec_b = mgr.spawn(ctx, SpawnSubagentInput(title="任务B", task="TASK_B"))
            assert rec_b.state == "queued"

            # 等待 A 发出 progress 后进入 waiting_input
            await asyncio.wait_for(need_input_evt.wait(), timeout=3.0)
            assert rec_a.state == "waiting_input"
            assert rec_a.active and not rec_a.executing
            assert rec_a.waiting_question == "请问 API 返回使用 JSON 还是 YAML？"
            assert rec_a.artifacts == ["proj/a/main.py", "proj/a/schema.json"]
            assert any(ev == "progress" and "已完成脚手架搭建" in txt for ev, txt in events)
            assert any(ev == "need_input" and "JSON 还是 YAML" in txt for ev, txt in events)

            # A 挂起释放并发槽后，排队的 B 必须自动启动并完成！
            await asyncio.wait_for(b_done_evt.wait(), timeout=3.0)
            assert rec_b.state == "completed"
            assert rec_b.report == "子代理B顺利抢槽完成"

            # 记录 A 在挂起前的 ModelSession 与 turn 编号，验证回复后原上下文无缝续跑
            model_before = rec_a.model
            assert model_before is not None
            turn_before = model_before.turn

            reply_res = await mgr.send_message(
                rec_a.id, "用 JSON 格式", source="main_agent", scope=scope
            )
            assert reply_res["mode"] == "replied"

            await asyncio.wait_for(a_done_evt.wait(), timeout=3.0)
            assert rec_a.state == "completed"
            assert rec_a.report == "已按 JSON 完成开发验证"
            assert rec_a.model is model_before
            assert model_before.turn == turn_before

            # 完成后 action_summary 仍保留近期可续跑子代理信息（含 work_dir / artifacts / can_resume）
            summaries = mgr.action_summary(scope)
            by_id = {str(item["subagent_id"]): item for item in summaries if isinstance(item, dict)}
            assert rec_a.id in by_id
            assert by_id[rec_a.id]["work_dir"] == "proj/a"
            assert by_id[rec_a.id]["artifacts"] == ["proj/a/main.py", "proj/a/schema.json"]
            assert by_id[rec_a.id]["can_resume"] is True
        finally:
            await mgr.close()


@pytest.mark.parametrize(
    "bad_dir", ["../escape", "/abs/path", "a\\b", ".memory", ".memory/scopes", ".skill_history"]
)
def test_spawn_rejects_invalid_work_dir(bad_dir: str) -> None:
    with pytest.raises(ValueError):
        SpawnSubagentInput(task="测试", work_dir=bad_dir)


async def test_nested_l1_waiting_input_cancel_forwards_l2_need_input_and_pause_not_in_elapsed(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.settings.groups["a"].subagent.max_depth = 2
    store.settings.groups["a"].subagent.max_active = 4

    registry = ToolRegistry(lambda: store.settings)
    wakes: list[tuple[str, str, str]] = []
    l1_waiting = asyncio.Event()
    l2_waiting = asyncio.Event()
    l2_forwarded = asyncio.Event()
    l1_step = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal l1_step
        dump = json.dumps(json.loads(request.content), ensure_ascii=False)
        if "TASK_L2" in dump:
            return httpx.Response(
                200,
                json=_chat_tool_calls(
                    (
                        "l2-ask",
                        "subagent__notify_parent",
                        {"message": "L2 需要确认目标版本", "wait_for_reply": True},
                    )
                ),
            )
        l1_step += 1
        if l1_step == 1:
            return httpx.Response(
                200,
                json=_chat_tool_calls(
                    ("l1-spawn", "subagent__spawn", {"title": "子任务L2", "task": "TASK_L2"})
                ),
            )
        if l1_step == 2:
            return httpx.Response(
                200,
                json=_chat_tool_calls(
                    (
                        "l1-ask",
                        "subagent__notify_parent",
                        {"message": "L1 等待主控指令", "wait_for_reply": True},
                    )
                ),
            )
        return httpx.Response(200, json=answer("chat_completions", "L1 完成"))

    async def on_wake(
        _scope: ConversationScope,
        _parent_sid: str,
        _event_id: str,
        event_type: str,
        title: str,
        text: str,
    ) -> bool:
        wakes.append((event_type, title, text))
        if title == "父任务L1" and event_type == "need_input":
            l1_waiting.set()
        if title == "子任务L2" and event_type == "need_input":
            l2_forwarded.set()
        return True

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            on_wake=on_wake,
        )
        for t in subagent_tools(mgr):
            registry.add(t)
        try:
            scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
            ctx = ToolContext(scope=scope, turn_id="t-nest", napcat=_MsgBot({}))
            rec_l1 = mgr.spawn(ctx, SpawnSubagentInput(title="父任务L1", task="TASK_L1"))
            await asyncio.wait_for(l1_waiting.wait(), timeout=3.0)

            # 等待 L2 也进入 waiting_input 并将其 need_input 投递进 L1.inbox
            for _ in range(60):
                children = [r for r in mgr.records.values() if r.parent_subagent_id == rec_l1.id]
                if children and children[0].state == "waiting_input" and rec_l1.inbox:
                    l2_waiting.set()
                    break
                await asyncio.sleep(0.05)
            assert l2_waiting.is_set()

            # 模拟 L1 在 waiting_input 暂停了 30 秒后再恢复前的耗时核算，不应把暂停时长计入执行耗时
            rec_l1.started_at -= 5.0
            rec_l1.paused_at = rec_l1.started_at + 1.0
            assert rec_l1.elapsed() == 1.0

            # 取消处于 waiting_input 的 L1：L1 inbox 中未消费的 L2 need_input 必须转发给主控 L0，且取消终态不计入暂停时长
            assert await mgr.cancel(rec_l1.id, scope=scope, reason="改由主控直接跟进") is True
            assert rec_l1.elapsed() == 1.0
            await asyncio.wait_for(l2_forwarded.wait(), timeout=3.0)
            assert any(
                ev == "need_input" and title == "子任务L2" and "L2 需要确认目标版本" in txt
                for ev, title, txt in wakes
            )
        finally:
            await mgr.close()


async def test_waiting_input_subagent_cancel_closes_ledger_cleanly(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True

    registry = ToolRegistry(lambda: store.settings)
    need_input = asyncio.Event()

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_chat_tool_calls(
                ("np-cancel", "subagent__notify_parent", {"message": "需要确认", "wait_for_reply": True})
            ),
        )

    async def on_wake(*args: object) -> bool:
        if len(args) >= 4 and args[3] == "need_input":
            need_input.set()
        return True

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            on_wake=on_wake,
        )
        for t in subagent_tools(mgr):
            registry.add(t)
        try:
            scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
            ctx = ToolContext(scope=scope, turn_id="t-cancel", napcat=_MsgBot({}))
            rec = mgr.spawn(ctx, SpawnSubagentInput(title="待取消任务", task="提问后被取消"))
            await asyncio.wait_for(need_input.wait(), timeout=3.0)
            assert rec.state == "waiting_input" and rec.in_open_turn is True

            # 模拟暂停前已执行 2 秒、在 waiting_input 暂停 120 秒后被取消：取消终态同样不计入暂停时长
            now = time.time()
            rec.started_at = now - 122.0
            rec.paused_at = now - 120.0
            assert rec.elapsed(now) == 2.0

            cancelled = await mgr.cancel(rec.id, scope=scope, reason="不再需要")
            assert cancelled is True
            assert rec.state == "cancelled"
            assert rec.in_open_turn is False
            assert rec.paused_at is None
            assert rec.waiting_question == ""
            assert 2.0 <= rec.elapsed() < 5.0
            assert rec.model is not None and not rec.model.ledger.turn_open
        finally:
            await mgr.close()


def test_toml_roundtrip_preserves_comments_for_new_subagent_and_memory_fields(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    original = (
        "# 顶部保留注释\n"
        + store.path.read_text(encoding="utf-8")
        + "\n# 子代理注释保留测试\n"
    )
    store.path.write_text(original, encoding="utf-8")
    store.reload()

    snap = store.snapshot()
    cfg = snap["config"]
    assert isinstance(cfg, dict)
    groups = cfg["groups"]
    assert isinstance(groups, dict)
    group_a = groups["a"]
    assert isinstance(group_a, dict)
    sub = group_a["subagent"]
    assert isinstance(sub, dict)
    sub["capability_note"] = "专长复杂工程与自动化测试"
    sub["inherit_session_fallbacks"] = True
    sub_model = sub["model"]
    assert isinstance(sub_model, dict)
    sub_model["provider"] = "test"
    sub_model["name"] = "codex-test"
    sub_model["modalities"] = ["text", "image"]
    mem = cfg["memory"]
    assert isinstance(mem, dict)
    mem["archive_max_days"] = 90

    store.save(cfg, str(snap["sha"]))
    saved_text = store.path.read_text(encoding="utf-8")
    assert "# 顶部保留注释" in saved_text
    assert "# 子代理注释保留测试" in saved_text
    assert store.settings.groups["a"].subagent.capability_note == "专长复杂工程与自动化测试"
    assert store.settings.groups["a"].subagent.inherit_session_fallbacks is True
    assert store.settings.groups["a"].subagent.model.modalities == ["text", "image"]
    assert store.settings.memory.archive_max_days == 90


async def test_waiting_input_resume_excludes_pause_duration_from_elapsed(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.settings.groups["a"].subagent.max_active = 1

    registry = ToolRegistry(lambda: store.settings)
    need_input_1 = asyncio.Event()
    need_input_2 = asyncio.Event()
    b_entered = asyncio.Event()
    b_release = asyncio.Event()
    b2_entered = asyncio.Event()
    b2_release = asyncio.Event()
    a_resumed_2 = asyncio.Event()
    a_done = asyncio.Event()
    a_calls = 0
    elapsed_during_run: list[float] = []
    seen_after_steer: list[str] = []
    rec_a_holder: list[SubagentRecord] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal a_calls
        payload = json.dumps(json.loads(request.content), ensure_ascii=False)
        if "TASK_BLOCKER_2" in payload:
            b2_entered.set()
            await asyncio.wait_for(b2_release.wait(), timeout=3.0)
            return httpx.Response(200, json=answer("chat_completions", "二次占槽完成"))
        if "TASK_BLOCKER" in payload:
            b_entered.set()
            await asyncio.wait_for(b_release.wait(), timeout=3.0)
            return httpx.Response(200, json=answer("chat_completions", "占槽任务完成"))
        a_calls += 1
        if a_calls == 1:
            return httpx.Response(
                200,
                json=_chat_tool_calls(
                    (
                        "ask-1",
                        "subagent__notify_parent",
                        {"message": "第一次澄清", "wait_for_reply": True},
                    )
                ),
            )
        if a_calls == 2:
            elapsed_during_run.append(rec_a_holder[0].elapsed())
            return httpx.Response(
                200,
                json=_chat_tool_calls(
                    (
                        "ask-2",
                        "subagent__notify_parent",
                        {"message": "第二次澄清", "wait_for_reply": True},
                    )
                ),
            )
        elapsed_during_run.append(rec_a_holder[0].elapsed())
        seen_after_steer.append(payload)
        a_resumed_2.set()
        return httpx.Response(200, json=answer("chat_completions", "两次恢复均完成"))

    async def on_wake(
        _scope: ConversationScope,
        _parent_sid: str,
        _event_id: str,
        event_type: str,
        title: str,
        text: str,
    ) -> bool:
        if title == "暂停计时任务" and event_type == "need_input":
            if "第一次澄清" in text:
                need_input_1.set()
            elif "第二次澄清" in text:
                need_input_2.set()
        elif title == "暂停计时任务" and event_type == "completed":
            a_done.set()
        return True

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            on_wake=on_wake,
        )
        for t in subagent_tools(mgr):
            registry.add(t)
        try:
            scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
            ctx = ToolContext(scope=scope, turn_id="t-elapsed", napcat=_MsgBot({}))
            rec_a = mgr.spawn(ctx, SpawnSubagentInput(title="暂停计时任务", task="TASK_PAUSE"))
            rec_a_holder.append(rec_a)

            # 1. 第一次暂停：模拟暂停前已执行 2 秒，随后在 waiting_input 暂停 120 秒后立即恢复
            await asyncio.wait_for(need_input_1.wait(), timeout=3.0)
            assert rec_a.state == "waiting_input" and rec_a.paused_at is not None
            now1 = time.time()
            rec_a.started_at = now1 - 122.0
            rec_a.paused_at = now1 - 120.0
            assert rec_a.elapsed(now1) == 2.0

            res1 = await mgr.send_message(
                rec_a.id, "第一次答复", source="main_agent", scope=scope
            )
            assert res1["mode"] == "replied"
            await asyncio.wait_for(need_input_2.wait(), timeout=3.0)
            assert len(elapsed_during_run) == 1
            assert 2.0 <= elapsed_during_run[0] < 10.0

            # 2. 第二次暂停：并发槽被任务 B 占用期间回复 A，A 先进入 queued 等槽再恢复
            assert rec_a.state == "waiting_input" and rec_a.paused_at is not None
            now2 = time.time()
            rec_a.started_at = now2 - 183.0
            rec_a.paused_at = now2 - 180.0
            assert rec_a.elapsed(now2) == 3.0

            mgr.spawn(ctx, SpawnSubagentInput(title="占槽任务", task="TASK_BLOCKER"))
            await asyncio.wait_for(b_entered.wait(), timeout=3.0)

            res2 = await mgr.send_message(
                rec_a.id, "第二次答复", source="main_agent", scope=scope
            )
            assert res2["mode"] == "replied"
            assert rec_a.state == "queued"
            assert rec_a.paused_at is not None
            assert rec_a.elapsed(now2 + 5.0) == 3.0

            # 等槽期间追加第二次 send_message（steered）：不破坏 paused_at，恢复时两条消息一并送达
            steer_res = await mgr.send_message(
                rec_a.id, "追加补充约束", source="main_agent", scope=scope
            )
            assert steer_res["mode"] == "steered"
            assert steer_res["state"] == "queued"
            assert rec_a.paused_at is not None
            assert rec_a.elapsed(now2 + 8.0) == 3.0

            # 释放并发槽，A 由 schedule -> _launch 拉起并完成
            b_release.set()
            await asyncio.wait_for(a_resumed_2.wait(), timeout=3.0)
            await asyncio.wait_for(a_done.wait(), timeout=3.0)

            assert rec_a.state == "completed"
            assert rec_a.paused_at is None
            assert len(elapsed_during_run) == 2
            assert 3.0 <= elapsed_during_run[1] < 10.0
            assert 3.0 <= rec_a.elapsed() < 10.0
            assert seen_after_steer and "第二次答复" in seen_after_steer[0]
            assert "追加补充约束" in seen_after_steer[0]

            # 3. 终态续跑因并发槽满暂处于 queued 时，elapsed() 应为 0.0（不能误用首轮 started_at），且未启动取消仍为 0.0
            rec_a.started_at -= 200.0
            mgr.spawn(ctx, SpawnSubagentInput(title="二次占槽", task="TASK_BLOCKER_2"))
            await asyncio.wait_for(b2_entered.wait(), timeout=3.0)
            resumed_q = await mgr.send_message(
                rec_a.id, "第二轮续跑指令", source="main_agent", scope=scope
            )
            assert resumed_q["mode"] == "resumed"
            assert rec_a.state == "queued"
            assert rec_a.elapsed() == 0.0

            assert await mgr.cancel(rec_a.id, scope=scope, reason="队列中取消续跑") is True
            assert rec_a.state == "cancelled"
            assert rec_a.elapsed() == 0.0
        finally:
            b_release.set()
            b2_release.set()
            await mgr.close()
            # 管理器关闭后对 waiting_input 子代理调用 send_message 应明确抛 SubagentBusyError
            closed_rec = SubagentRecord(
                id="sub_closed_wait",
                scope=ConversationScope(bot_id="bot", kind="group", peer_id="a"),
                parent_session_id="",
                title="关闭校验",
                task="t",
                context_hint="",
                model=None,
                state="waiting_input",
                created_at=time.time(),
                started_at=time.time(),
                updated_at=time.time(),
                last_activity_at=time.time(),
                max_steps=10,
                timeout_seconds=60.0,
                in_open_turn=True,
                paused_at=time.time(),
            )
            mgr.records[closed_rec.id] = closed_rec
            with pytest.raises(SubagentBusyError):
                await mgr.send_message(
                    closed_rec.id, "关闭后答复", source="main_agent", scope=closed_rec.scope
                )


async def test_main_session_search_tools_hides_subagent_notify_parent(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False

    registry = ToolRegistry(lambda: store.settings)
    for t in napcat_tools(store.settings.napcat):
        registry.add(t)

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    conv = store.settings.groups["a"]
    for cat in ("messages", "media", "members", "groups", "notices", "files", "albums", "contacts", "account", "utilities", "subagent"):
        conv.policy.categories[cat] = True

    seen_requests: list[JsonObject] = []
    call_round = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal call_round
        body = json.loads(request.content)
        seen_requests.append(body)
        call_round += 1
        if call_round == 1:
            return httpx.Response(
                200,
                json=_chat_tool_calls(
                    ("s-notify", "qq__search_tools", {"query": "notify"}),
                    ("s-subcat", "qq__search_tools", {"category": "subagent"}),
                    ("s-empty", "qq__search_tools", {}),
                    (
                        "c-bypass",
                        "qq__call_tool",
                        {"name": "subagent__notify_parent", "arguments": {"message": "主会话试探"}},
                    ),
                    (
                        "d-bypass",
                        "subagent__notify_parent",
                        {"message": "主会话直调试探"},
                    ),
                ),
            )
        return httpx.Response(200, json=answer("chat_completions", "本轮不发言。"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runtime = AgentRuntime(
            store,
            registry,
            FakeHub(),
            session_factory=lambda *a: ModelSession(*a, client=client),
        )
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            on_wake=runtime.wake_subagent,
        )
        runtime.subagents = mgr
        for t in subagent_tools(mgr):
            registry.add(t)
        try:
            await runtime.receive(
                Message(
                    scope=scope,
                    message_id="m-search-1",
                    sender_id="u1",
                    segments=[
                        {"type": "at", "data": {"qq": "bot"}},
                        {"type": "text", "data": {"text": "检查可用工具"}},
                    ],
                )
            )
            if task := runtime.workers.get(scope.key):
                await task

            assert len(seen_requests) == 2
            top_tools = seen_requests[0].get("tools")
            assert isinstance(top_tools, list)
            top_names: set[str] = set()
            for item in top_tools:
                if isinstance(item, dict) and isinstance(fn := item.get("function"), dict):
                    top_names.add(str(fn.get("name", "")))
            assert "qq__search_tools" in top_names
            assert "subagent__spawn" in top_names
            assert "subagent__notify_parent" not in top_names

            # 校验第 2 轮收到的工具回执：所有搜索结果都不暴露 subagent__notify_parent，且经 qq__call_tool 绕过调用被拒绝
            messages = seen_requests[1].get("messages")
            assert isinstance(messages, list)
            tool_results = {
                str(msg.get("tool_call_id")): json.loads(str(msg.get("content", "{}")))
                for msg in messages
                if isinstance(msg, dict) and msg.get("role") == "tool"
            }
            for cid in ("s-notify", "s-subcat", "s-empty"):
                assert tool_results[cid]["status"] == "ok"
                assert "subagent__notify_parent" not in json.dumps(
                    tool_results[cid], ensure_ascii=False
                )
            subcat_dump = json.dumps(tool_results["s-subcat"], ensure_ascii=False)
            assert "subagent__spawn" in subcat_dump
            assert "subagent__send" in subcat_dump

            for cid in ("c-bypass", "d-bypass"):
                assert tool_results[cid]["status"] == "error"
                assert tool_results[cid]["error_type"] == "PermissionDenied"
                assert tool_results[cid]["message"] == "当前主会话不允许调用该工具"
        finally:
            await mgr.close()
            await runtime.close()


