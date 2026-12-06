"""精简后异步子代理（Subagent）核心回归测试。"""

import asyncio
import base64
import json
import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import tomlkit
from fastapi.testclient import TestClient
from test_harness_core import Empty, FakeHub, make_store
from test_napcat import Bot
from test_provider_context import answer

from qq_agent_harness.contracts import (
    ConversationScope,
    GeneratedMedia,
    JsonObject,
    JsonValue,
    Message,
    Model,
    ToolContext,
    ToolDefinition,
    ToolResult,
    json_binding,
    model_binding,
    remember_generated,
    schema,
)
from qq_agent_harness.providers import ModelSession
from qq_agent_harness.registry import ToolRegistry
from qq_agent_harness.runtime import AgentRuntime, SessionBusy
from qq_agent_harness.settings import WorkspaceSettings
from qq_agent_harness.skills import build_tools as skill_tools
from qq_agent_harness.spill import OutputSpillStore
from qq_agent_harness.subagent import (
    DEFAULT_REPORT_LIMIT,
    SpawnSubagentInput,
    SubagentManager,
)
from qq_agent_harness.subagent import (
    build_tools as subagent_tools,
)
from qq_agent_harness.subagent.models import format_wakeup
from qq_agent_harness.timers import TimerManager
from qq_agent_harness.timers import build_tools as timer_tools
from qq_agent_harness.web import create_app
from qq_agent_harness.workspace import WorkspaceService
from qq_agent_harness.workspace import build_tools as workspace_tools
from qq_agent_harness.workspace.executor import RunningProcess

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a3ioAAAAASUVORK5CYII="
)

REMOVED_SUMMARY_KEYS = {
    "profile",
    "workflow_id",
    "node_key",
    "depends_on",
    "check_in_seconds",
    "retained_bytes",
    "progress",
    "artifacts",
}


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


def _tool_names(body: JsonObject) -> list[str]:
    tools_raw = body.get("tools")
    if not isinstance(tools_raw, list):
        return []
    return [
        str(fn["name"])
        for item in tools_raw
        if isinstance(item, dict) and isinstance(fn := item.get("function"), dict)
    ]


class _TagArg(Model):
    tag: str


class _StepArg(Model):
    n: int


async def _wait_until(predicate: Any, *, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError("等待条件超时")
        await asyncio.sleep(0.01)


async def test_async_spawn_suspend_interrupt_by_at_and_auto_wake(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True

    registry = ToolRegistry(lambda: store.settings)
    sub_entered = asyncio.Event()
    release_sub = asyncio.Event()
    sent_texts: list[str] = []

    async def send_msg(ctx: ToolContext, args: _TagArg) -> ToolResult:
        sent_texts.append(args.tag)
        ctx.sent_messages.append(
            {"action": "send_group_msg", "status": "ok", "data": {"message_id": args.tag}}
        )
        return ToolResult.success({"sent": args.tag})

    async def slow_work(ctx: ToolContext, _args: JsonObject) -> ToolResult:
        sub_entered.set()
        await release_sub.wait()
        remember_generated(ctx.generated_media, GeneratedMedia("gen-sub-1", PNG_BYTES, "image/png"))
        return ToolResult.success({"finding": "检索结论", "generated_id": "gen-sub-1"})

    registry.add(
        ToolDefinition("qq__send_message", "发送", "messages", model_binding(_TagArg, send_msg))
    )
    registry.add(
        ToolDefinition(
            "slow_research",
            "慢查询",
            "messages",
            json_binding(schema(Empty), slow_work),
            concurrency_safe=True,
        )
    )

    main_turn = 0
    sub_step = 0
    wakes_seen: list[str] = []

    def transport_fn(request: httpx.Request) -> httpx.Response:
        nonlocal main_turn, sub_step
        body = json.loads(request.content)
        sys_text = str(body["messages"][0]["content"])
        if "你是后台子代理" in sys_text:
            sub_step += 1
            if sub_step == 1:
                return httpx.Response(200, json=_chat_tool_calls(("sr-1", "slow_research", {})))
            return httpx.Response(200, json=answer("chat_completions", "最终调研报告：已完成核验"))
        text = json.dumps(body, ensure_ascii=False)
        if "[子代理回执]" in text:
            wakes_seen.append(text)
            if "sent-final" not in text:
                return httpx.Response(
                    200, json=_chat_tool_calls(("m-final", "qq__send_message", {"tag": "sent-final"}))
                )
            return httpx.Response(200, json=answer("chat_completions", "done"))
        if "插队问候" in text and "sent-pong" not in text:
            return httpx.Response(
                200, json=_chat_tool_calls(("m-pong", "qq__send_message", {"tag": "sent-pong"}))
            )
        main_turn += 1
        if main_turn == 1:
            return httpx.Response(
                200,
                json=_chat_tool_calls(
                    ("m-spawn", "subagent__spawn", {"title": "后台调研", "task": "做慢查询"})
                ),
            )
        return httpx.Response(200, json=answer("chat_completions", "done"))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_fn)) as client:
        runtime = AgentRuntime(
            store, registry, FakeHub(), session_factory=lambda *a: ModelSession(*a, client=client)
        )
        manager = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            on_wake=runtime.wake_subagent,
            on_record=runtime.record,
            on_media=runtime.attach_generated_media,
            get_parent_session_id=runtime.session_id_for,
        )
        runtime.subagents = manager
        defs = subagent_tools(manager)
        assert [d.name for d in defs] == [
            "subagent__spawn",
            "subagent__list",
            "subagent__inspect",
            "subagent__send",
            "subagent__cancel",
        ]
        for t in defs:
            registry.add(t)

        try:
            await runtime.receive(
                Message(
                    scope=scope,
                    message_id="m1",
                    sender_id="u1",
                    segments=[
                        {"type": "at", "data": {"qq": "bot"}},
                        {"type": "text", "data": {"text": "帮我后台调研"}},
                    ],
                )
            )
            await asyncio.wait_for(sub_entered.wait(), 2.0)
            await _wait_until(lambda: scope.key not in runtime.workers)
            assert manager.has_active(scope.key)

            # 子代理运行期间主会话可立即响应 @ 插队消息
            await runtime.receive(
                Message(
                    scope=scope,
                    message_id="m2",
                    sender_id="u2",
                    segments=[
                        {"type": "at", "data": {"qq": "bot"}},
                        {"type": "text", "data": {"text": "插队问候"}},
                    ],
                )
            )
            await _wait_until(lambda: "sent-pong" in sent_texts)

            # 放行子代理并验证自动唤醒与媒体同步
            release_sub.set()
            await _wait_until(lambda: "sent-final" in sent_texts)
            assert wakes_seen and "最终调研报告：已完成核验" in wakes_seen[0]
            assert "提示：可用" not in wakes_seen[0]
            assert "gen-sub-1" in runtime.sessions[scope.key].generated_media

            summary = manager.list_for_scope(scope.key)[0]
            assert isinstance(summary, dict)
            assert summary["parent_subagent_id"] == ""
            assert summary["depth"] == 0
            assert REMOVED_SUMMARY_KEYS.isdisjoint(summary.keys())

            detail = manager.inspect_detail(str(summary["subagent_id"]))
            assert detail is not None
            assert "checkpoints" not in detail and "blackboard" not in detail
        finally:
            release_sub.set()
            await manager.close()
            await runtime.close()


async def test_subagent_completion_merges_mid_turn_when_main_is_busy(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True

    registry = ToolRegistry(lambda: store.settings)
    main_in_tool = asyncio.Event()
    release_main = asyncio.Event()
    release_sub = asyncio.Event()
    sub_report_seen = asyncio.Event()

    async def main_hold(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        main_in_tool.set()
        await release_main.wait()
        return ToolResult.success({"held": True})

    async def sub_hold(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        await release_sub.wait()
        return ToolResult.success({"done": True})

    registry.add(ToolDefinition("main_hold", "占位", "messages", json_binding(schema(Empty), main_hold)))
    registry.add(
        ToolDefinition(
            "sub_hold",
            "子占位",
            "messages",
            json_binding(schema(Empty), sub_hold),
            concurrency_safe=True,
        )
    )

    main_step = 0
    sub_step = 0

    def transport_fn(request: httpx.Request) -> httpx.Response:
        nonlocal main_step, sub_step
        body = json.loads(request.content)
        if "你是后台子代理" in str(body["messages"][0]["content"]):
            sub_step += 1
            if sub_step == 1:
                return httpx.Response(200, json=_chat_tool_calls(("sh-1", "sub_hold", {})))
            return httpx.Response(200, json=answer("chat_completions", "子代理中途回执内容"))
        text = json.dumps(body, ensure_ascii=False)
        if "子代理中途回执内容" in text:
            sub_report_seen.set()
            return httpx.Response(200, json=answer("chat_completions", "done"))
        main_step += 1
        if main_step == 1:
            return httpx.Response(
                200,
                json=_chat_tool_calls(
                    ("sp-1", "subagent__spawn", {"title": "并发子任务", "task": "等待完成"}),
                    ("mh-1", "main_hold", {}),
                ),
            )
        return httpx.Response(200, json=answer("chat_completions", "done"))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_fn)) as client:
        runtime = AgentRuntime(
            store, registry, FakeHub(), session_factory=lambda *a: ModelSession(*a, client=client)
        )
        manager = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            on_wake=runtime.wake_subagent,
            get_parent_session_id=runtime.session_id_for,
        )
        runtime.subagents = manager
        for t in subagent_tools(manager):
            registry.add(t)
        try:
            await runtime.receive(
                Message(
                    scope=scope,
                    message_id="mb-1",
                    sender_id="u1",
                    segments=[
                        {"type": "at", "data": {"qq": "bot"}},
                        {"type": "text", "data": {"text": "并行干活"}},
                    ],
                )
            )
            await asyncio.wait_for(main_in_tool.wait(), 2.0)
            release_sub.set()
            await _wait_until(lambda: not manager.has_active(scope.key))
            release_main.set()
            await asyncio.wait_for(sub_report_seen.wait(), 2.0)
        finally:
            release_sub.set()
            release_main.set()
            await manager.close()
            await runtime.close()


async def test_tool_filter_nested_depth_parent_inbox_and_cancel_boundary(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.settings.groups["a"].policy.categories["timer"] = True

    registry = ToolRegistry(lambda: store.settings)

    async def noop(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        return ToolResult.success({"ok": True})

    registry.add(ToolDefinition("qq__send_message", "发送", "messages", json_binding(schema(Empty), noop)))
    registry.add(
        ToolDefinition("qq__set_group_ban", "禁言", "messages", json_binding(schema(Empty), noop), concurrency_safe=False)
    )
    registry.add(
        ToolDefinition(
            "qq__save_media_to_workspace", "保存媒体", "messages", json_binding(schema(Empty), noop), concurrency_safe=False
        )
    )
    registry.add(
        ToolDefinition("qq__get_msg", "查消息", "messages", json_binding(schema(Empty), noop), concurrency_safe=True)
    )

    async def dummy_fire(_s: ConversationScope, _tid: str, _note: str) -> None:
        return None

    timers = TimerManager(dummy_fire)
    for t in timer_tools(timers):
        registry.add(t)

    tools_by_task: dict[str, list[str]] = {}
    release_l0 = asyncio.Event()
    release_l1 = asyncio.Event()
    child_done_inbox_seen = asyncio.Event()
    main_wakes: list[tuple[str, str]] = []

    async def wait_l0(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        await release_l0.wait()
        return ToolResult.success({"waited": "l0"})

    async def wait_l1(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        await release_l1.wait()
        return ToolResult.success({"waited": "l1"})

    registry.add(
        ToolDefinition("wait_l0", "等待L0", "messages", json_binding(schema(Empty), wait_l0), concurrency_safe=True)
    )
    registry.add(
        ToolDefinition("wait_l1", "等待L1", "messages", json_binding(schema(Empty), wait_l1), concurrency_safe=True)
    )

    def transport_fn(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        text = json.dumps(body, ensure_ascii=False)
        exposed = _tool_names(body)
        if "TASK_L0" in text:
            tools_by_task.setdefault("L0", exposed)
            if "L1结果汇报" in text:
                child_done_inbox_seen.set()
                return httpx.Response(200, json=answer("chat_completions", "L0汇总完成"))
            if "sp-l1" not in text:
                return httpx.Response(
                    200, json=_chat_tool_calls(("sp-l1", "subagent__spawn", {"title": "L1", "task": "TASK_L1"}))
                )
            return httpx.Response(200, json=_chat_tool_calls(("wp-1", "wait_l0", {})))
        if "TASK_L1" in text:
            tools_by_task.setdefault("L1", exposed)
            if "L2叶节点完成" in text:
                return httpx.Response(200, json=answer("chat_completions", "L1结果汇报"))
            if "sp-l2" not in text:
                return httpx.Response(
                    200, json=_chat_tool_calls(("sp-l2", "subagent__spawn", {"title": "L2", "task": "TASK_L2"}))
                )
            return httpx.Response(200, json=_chat_tool_calls(("wp-2", "wait_l1", {})))
        if "TASK_L2" in text:
            tools_by_task.setdefault("L2", exposed)
            return httpx.Response(200, json=answer("chat_completions", "L2叶节点完成"))
        return httpx.Response(200, json=answer("chat_completions", "HOLD_OK"))

    async def on_wake(
        _scope: ConversationScope, _sid: str, _eid: str, event_type: str, title: str, text: str
    ) -> bool:
        main_wakes.append((title, text))
        return True

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    root_media: OrderedDict[str, GeneratedMedia] = OrderedDict()
    root_ctx = ToolContext(scope=scope, turn_id="t0", napcat=Bot(), generated_media=root_media)
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_fn)) as client:
        manager = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            on_wake=on_wake,
            max_depth=2,
        )
        for t in subagent_tools(manager):
            registry.add(t)
        try:
            r0 = manager.spawn(root_ctx, SpawnSubagentInput(title="L0", task="TASK_L0"))
            await _wait_until(lambda: "L2" in tools_by_task)
            recs = list(manager.records.values())
            r1 = next(r for r in recs if r.title == "L1")
            r2 = next(r for r in recs if r.title == "L2")
            assert (r0.depth, r1.depth, r2.depth) == (0, 1, 2)
            assert r1.parent_subagent_id == r0.id and r2.parent_subagent_id == r1.id
            # 嵌套子代理继承顶层 fallback_generated_media
            assert r2.fallback_generated_media is root_media

            # 工具过滤边界
            for lvl in ("L0", "L1", "L2"):
                ex = tools_by_task[lvl]
                assert "qq__send_message" not in ex
                assert "qq__set_group_ban" not in ex
                assert "qq__save_media_to_workspace" in ex
                assert "qq__get_msg" in ex
                assert "timer__list" in ex
                assert "timer__schedule" not in ex and "timer__cancel" not in ex
                assert {"subagent__list", "subagent__inspect", "subagent__send", "subagent__cancel"} <= set(ex)
            assert "subagent__spawn" in tools_by_task["L0"]
            assert "subagent__spawn" in tools_by_task["L1"]
            assert "subagent__spawn" not in tools_by_task["L2"]

            # L2 直接调用 spawn 被深度上限拒绝
            l2_ctx = ToolContext(scope=scope, turn_id=r2.id, napcat=Bot(), is_subagent=True, subagent_id=r2.id)
            with pytest.raises(ValueError, match="嵌套深度"):
                manager.spawn(l2_ctx, SpawnSubagentInput(task="over-depth"))

            # 等待 L2 完成 -> 投递进活跃父任务 L1 的 inbox，不唤醒主会话
            await _wait_until(lambda: r2.state == "completed")
            assert main_wakes == []

            # cancel 权限边界：L1 不可取消父任务 L0，也不可给自己 send
            l1_ctx = ToolContext(scope=scope, turn_id=r1.id, napcat=Bot(), is_subagent=True, subagent_id=r1.id)
            deny_cancel = await registry.execute(l1_ctx, "subagent__cancel", {"subagent_id": r0.id})
            assert deny_cancel.status == "error" and deny_cancel.error_type == "PermissionDenied"
            self_send = await registry.execute(l1_ctx, "subagent__send", {"subagent_id": r1.id, "message": "self"})
            assert self_send.status == "error" and self_send.error_type == "InvalidArguments"
            assert manager.is_descendant(r2.id, r0.id) is True
            assert manager.is_descendant(r0.id, r2.id) is False

            # 先放行 L1 消费 L2 汇报并投递给 L0，再放行 L0，最终仅 L0 唤醒主会话
            release_l1.set()
            await _wait_until(lambda: r1.state == "completed")
            assert main_wakes == []
            release_l0.set()
            await asyncio.wait_for(child_done_inbox_seen.wait(), 2.0)
            await _wait_until(lambda: r0.state == "completed")
            assert len(main_wakes) == 1 and main_wakes[0][0] == "L0"

            # 父任务已结束时，子任务完成回退唤醒主会话
            orphan_parent_ctx = ToolContext(
                scope=scope, turn_id=r0.id, napcat=Bot(), is_subagent=True, subagent_id=r0.id
            )
            orphan = manager.spawn(orphan_parent_ctx, SpawnSubagentInput(title="ORPHAN", task="TASK_L2"))
            await _wait_until(lambda: orphan.state == "completed")
            assert len(main_wakes) == 2 and f"父任务：{r0.id}" in main_wakes[1][1]
        finally:
            release_l1.set()
            release_l0.set()
            await manager.close()
            await timers.close()


async def test_subagent_can_cancel_own_descendant_only(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    registry = ToolRegistry(lambda: store.settings)
    block = asyncio.Event()

    async def hold(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        await block.wait()
        return ToolResult.success({"ok": True})

    registry.add(ToolDefinition("hold", "阻塞", "messages", json_binding(schema(Empty), hold)))

    def transport_fn(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_chat_tool_calls(("h1", "hold", {})))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_fn)) as client:
        manager = SubagentManager(
            lambda: store, registry, session_factory=lambda *a: ModelSession(*a, client=client), max_depth=2
        )
        for t in subagent_tools(manager):
            registry.add(t)
        try:
            root = ToolContext(scope=scope, turn_id="t", napcat=Bot())
            a = manager.spawn(root, SpawnSubagentInput(title="A", task="A"))
            b = manager.spawn(root, SpawnSubagentInput(title="B", task="B"))
            a_ctx = ToolContext(scope=scope, turn_id=a.id, napcat=Bot(), is_subagent=True, subagent_id=a.id)
            a_child = manager.spawn(a_ctx, SpawnSubagentInput(title="A1", task="A1"))
            a1_ctx = ToolContext(scope=scope, turn_id=a_child.id, napcat=Bot(), is_subagent=True, subagent_id=a_child.id)
            a_grand = manager.spawn(a1_ctx, SpawnSubagentInput(title="A2", task="A2"))

            # A 不能取消同伴 B
            peer_res = await registry.execute(a_ctx, "subagent__cancel", {"subagent_id": b.id})
            assert peer_res.status == "error" and peer_res.error_type == "PermissionDenied"
            # A 可以取消自己的孙任务 A2
            ok_res = await registry.execute(a_ctx, "subagent__cancel", {"subagent_id": a_grand.id})
            assert ok_res.status == "ok" and a_grand.state == "cancelled"
        finally:
            block.set()
            await manager.close()


async def test_steer_completes_current_batch_and_resume_inherits_default_max_steps(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.settings.groups["b"].policy.categories["subagent"] = True
    store.settings.groups["a"].subagent.default_max_steps = 73

    registry = ToolRegistry(lambda: store.settings)
    step1_started = asyncio.Event()
    release_step1 = asyncio.Event()
    executed_steps: list[int] = []

    async def write_step(_ctx: ToolContext, args: _StepArg) -> ToolResult:
        executed_steps.append(args.n)
        if args.n == 1:
            step1_started.set()
            await release_step1.wait()
        return ToolResult.success({"n": args.n})

    registry.add(
        ToolDefinition("write_step", "顺序工具", "messages", model_binding(_StepArg, write_step), concurrency_safe=False)
    )

    seen_bodies: list[JsonObject] = []
    req_no = 0

    def transport_fn(request: httpx.Request) -> httpx.Response:
        nonlocal req_no
        req_no += 1
        body = json.loads(request.content)
        seen_bodies.append(body)
        if req_no == 1:
            # 同一批两个顺序独占工具：steer 在第一个运行期间到达，第二个不应被取消
            return httpx.Response(
                200,
                json=_chat_tool_calls(
                    ("c1", "write_step", {"n": 1}),
                    ("c2", "write_step", {"n": 2}),
                ),
            )
        if req_no == 2:
            return httpx.Response(200, json=answer("chat_completions", "初轮含插话完成"))
        return httpx.Response(200, json=answer("chat_completions", "续跑完成"))

    current_sid = "sess-1"
    scope_a = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    scope_b = ConversationScope(bot_id="bot", kind="group", peer_id="b")
    ctx_a = ToolContext(scope=scope_a, turn_id="ta", napcat=Bot())
    ctx_b = ToolContext(scope=scope_b, turn_id="tb", napcat=Bot())

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_fn)) as client:
        manager = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            get_parent_session_id=lambda _k: current_sid,
        )
        for t in subagent_tools(manager):
            registry.add(t)
        try:
            rec = manager.spawn(ctx_a, SpawnSubagentInput(title="批处理任务", task="跑两步"))
            await asyncio.wait_for(step1_started.wait(), 2.0)

            # 同伴子代理发送运行中插话
            peer_ctx = ToolContext(
                scope=scope_a, turn_id="peer", napcat=Bot(), is_subagent=True, subagent_id="sub_peer01"
            )
            steered = await registry.execute(
                peer_ctx, "subagent__send", {"subagent_id": rec.id, "message": "顺便核对第三项"}
            )
            assert steered.status == "ok" and isinstance(steered.data, dict)
            assert steered.data["mode"] == "steered" and "notice" not in steered.data

            release_step1.set()
            await _wait_until(lambda: rec.state == "completed")
            # 关键断言：同批两个工具全部执行，未取消 step 2
            assert executed_steps == [1, 2]
            second_text = json.dumps(seen_bodies[1], ensure_ascii=False)
            assert "顺便核对第三项" in second_text and "子代理(sub_peer01)" in second_text

            # 跨会话隔离
            cross = await registry.execute(ctx_b, "subagent__inspect", {"subagent_id": rec.id})
            assert cross.status == "error" and cross.error_type == "SubagentNotFound"

            # 续跑未传 extra_steps：继承会话 default_max_steps (73)，而非硬编码 40
            resumed = await registry.execute(
                ctx_a, "subagent__send", {"subagent_id": rec.id, "message": "继续补充"}
            )
            assert resumed.status == "ok" and isinstance(resumed.data, dict)
            assert resumed.data["mode"] == "resumed" and resumed.data["max_steps"] == 73
            await _wait_until(lambda: rec.state == "completed")
            assert rec.report == "续跑完成"

            # 主会话重置后拒绝续跑
            current_sid = "sess-2"
            denied = await registry.execute(
                ctx_a, "subagent__send", {"subagent_id": rec.id, "message": "旧会话续跑"}
            )
            assert denied.status == "error" and denied.error_type == "SubagentBusy"
        finally:
            release_step1.set()
            await manager.close()


async def test_threshold_reminders_do_not_kill_subagent_and_error_only_loop_guard(
    tmp_path: Path,
) -> None:
    from pydantic import ValidationError

    from qq_agent_harness.settings import SubagentSettings
    from qq_agent_harness.subagent.models import SendSubagentInput
    from qq_agent_harness.web import SendSubagentRequest

    # 校验：timeout_seconds 支持 0（关闭）及 >=30..86400，拒绝 (0, 30) 区间
    assert SubagentSettings(default_timeout_seconds=0).default_timeout_seconds == 0.0
    assert SubagentSettings(default_timeout_seconds=86_400).default_timeout_seconds == 86_400.0
    assert SubagentSettings(default_max_steps=10_000).default_max_steps == 10_000
    assert SpawnSubagentInput(task="t", timeout_seconds=0).timeout_seconds == 0.0
    assert SendSubagentInput(subagent_id="s1", message="m", timeout_seconds=0).timeout_seconds == 0.0
    assert SendSubagentRequest(subagent_id="s1", message="m", timeout_seconds=0).timeout_seconds == 0.0
    for bad in (0.5, 29.9):
        with pytest.raises(ValidationError):
            SubagentSettings(default_timeout_seconds=bad)
        with pytest.raises(ValidationError):
            SpawnSubagentInput(task="t", timeout_seconds=bad)
        with pytest.raises(ValidationError):
            SendSubagentInput(subagent_id="s1", message="m", timeout_seconds=bad)
        with pytest.raises(ValidationError):
            SendSubagentRequest(subagent_id="s1", message="m", timeout_seconds=bad)

    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "responses"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True

    registry = ToolRegistry(lambda: store.settings)
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()
    slow_cancelled = False

    async def ok_poll(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        return ToolResult.success({"status": "running"})

    async def fail_op(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        return ToolResult.failure("boom", "BoomError")

    async def slow_op(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        nonlocal slow_cancelled
        slow_started.set()
        try:
            await release_slow.wait()
        except asyncio.CancelledError:
            slow_cancelled = True
            raise
        return ToolResult.success({"done": True})

    registry.add(ToolDefinition("ok_poll", "轮询", "messages", json_binding(schema(Empty), ok_poll), concurrency_safe=True))
    registry.add(ToolDefinition("fail_op", "必败", "messages", json_binding(schema(Empty), fail_op)))
    registry.add(ToolDefinition("slow_op", "慢操作", "messages", json_binding(schema(Empty), slow_op)))

    bodies: list[JsonObject] = []
    wakes: list[tuple[str, str, str, str]] = []
    cancel_on_timeout_id: str | None = None
    mode = "over_steps"
    call_idx = 0

    def transport_fn(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        body = json.loads(request.content)
        bodies.append(body)
        if mode == "over_steps":
            if call_idx <= 7:
                return httpx.Response(
                    200,
                    json={
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": f"ok-{call_idx}",
                                "name": "ok_poll",
                                "arguments": "{}",
                            }
                        ]
                    },
                )
            return httpx.Response(200, json=answer("responses", "越过阈值后自然完成"))
        if mode == "exact_steps":
            if call_idx <= 2:
                return httpx.Response(
                    200,
                    json={
                        "output": [
                            {"type": "function_call", "call_id": f"ex-{call_idx}", "name": "ok_poll", "arguments": "{}"}
                        ]
                    },
                )
            return httpx.Response(200, json=answer("responses", "卡线完成"))
        if mode == "unlimited":
            if call_idx <= 3:
                return httpx.Response(
                    200,
                    json={
                        "output": [
                            {"type": "function_call", "call_id": f"u-{call_idx}", "name": "ok_poll", "arguments": "{}"}
                        ]
                    },
                )
            return httpx.Response(200, json=answer("responses", "不提醒完成"))
        if mode == "err_loop":
            if call_idx <= 11:
                return httpx.Response(
                    200,
                    json={
                        "output": [
                            {"type": "function_call", "call_id": f"e-{call_idx}", "name": "fail_op", "arguments": "{}"}
                        ]
                    },
                )
            return httpx.Response(200, json=answer("responses", "失败拦截后结束"))
        if call_idx == 1:
            return httpx.Response(
                200,
                json={"output": [{"type": "function_call", "call_id": "sl-1", "name": "slow_op", "arguments": "{}"}]},
            )
        return httpx.Response(200, json=answer("responses", "慢任务健康完成"))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_fn)) as client:
        async def on_wake(
            _scope: ConversationScope,
            _sid: str,
            eid: str,
            etype: str,
            title: str,
            text: str,
        ) -> bool:
            wakes.append((eid, etype, title, text))
            if etype == "timeout" and cancel_on_timeout_id is not None:
                await manager.cancel(cancel_on_timeout_id, reason="主控裁决停止")
            return True

        manager = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            on_wake=on_wake,
        )
        try:
            # 1. 超过步数阈值：不掐死、不禁用工具、不剥离 reasoning_effort，仅发一次 step_limit 提醒
            rec = manager.spawn(ctx, SpawnSubagentInput(task="轮询", max_steps=6, reasoning_effort="high"))
            await _wait_until(lambda: rec.state == "completed")
            assert rec.steps == 8 and rec.report == "越过阈值后自然完成"
            assert rec.step_notice_sent is True
            assert all(b.get("tools") for b in bodies)
            assert all(b.get("reasoning") == {"effort": "high"} for b in bodies)
            step_wakes = [w for w in wakes if w[1] == "step_limit"]
            assert len(step_wakes) == 1
            assert "已达步数阈值（仍在运行）" in step_wakes[0][3]
            assert "系统未强制终止" in step_wakes[0][3]
            assert "步数：6/6" in step_wakes[0][3]
            assert step_wakes[0][0].endswith(":step_limit")
            all_text = json.dumps(bodies, ensure_ascii=False)
            assert "循环提醒" not in all_text and "循环警告" not in all_text
            assert "已达步数上限" not in all_text
            assert rec.model is not None
            assert rec.model.action_state == {"subagent_id": rec.id, "step": 8, "max_steps": 6}

            # 2. 刚好在第 max_steps 步完成：不误报 step_limit 提醒
            mode, call_idx = "exact_steps", 0
            wakes.clear()
            rec_ex = manager.spawn(ctx, SpawnSubagentInput(task="卡线", max_steps=3))
            await _wait_until(lambda: rec_ex.state == "completed")
            assert rec_ex.steps == 3 and rec_ex.step_notice_sent is False
            assert [w[1] for w in wakes] == ["completed"]

            # 3. max_steps=0 & timeout_seconds=0 关闭提醒
            mode, call_idx = "unlimited", 0
            wakes.clear()
            rec_u = manager.spawn(ctx, SpawnSubagentInput(task="关闭提醒", max_steps=0, timeout_seconds=0))
            await _wait_until(lambda: rec_u.state == "completed")
            assert rec_u.steps == 4 and rec_u.report == "不提醒完成"
            assert rec_u.timeout_watch_handle is None
            assert [w[1] for w in wakes] == ["completed"]

            # 4. 连续 10 次相同失败调用仍触发熔断拦截
            mode, call_idx = "err_loop", 0
            bodies.clear()
            rec_e = manager.spawn(ctx, SpawnSubagentInput(task="连续失败", max_steps=20))
            await _wait_until(lambda: rec_e.state == "completed")
            assert "RepeatedToolCallBlocked" in json.dumps(bodies[-1], ensure_ascii=False)

            # 5. 超时提醒不终止健康长任务；运行中 send_message 可重设或关闭下次提醒
            mode, call_idx = "timeout", 0
            wakes.clear()
            slow_started.clear()
            release_slow.clear()
            slow_cancelled = False
            rec_t = manager.spawn(ctx, SpawnSubagentInput(task="慢任务", max_steps=5, timeout_seconds=0))
            await asyncio.wait_for(slow_started.wait(), 2.0)
            steered = await manager.send_message(
                rec_t.id, "先按短周期提醒一次", source="main_agent", scope=scope, extra_steps=4
            )
            assert steered["mode"] == "steered" and steered["max_steps"] == rec_t.steps + 4
            rec_t.timeout_seconds = 0.06
            manager._arm_timeout_watch(rec_t, rec_t.run_generation, 0.06)
            await _wait_until(lambda: any(w[1] == "timeout" for w in wakes))
            assert rec_t.state == "running" and rec_t.timeout_notice_sent is True
            assert slow_cancelled is False
            timeout_wakes = [w for w in wakes if w[1] == "timeout"]
            assert len(timeout_wakes) == 1
            assert "已超时限阈值（仍在运行）" in timeout_wakes[0][3]
            assert "当前工具：slow_op" in timeout_wakes[0][3]
            assert "系统未强制终止" in timeout_wakes[0][3]
            # 运行中通过 send_message 重设 timeout_seconds=0.06 会再提醒一次，传 0 则关闭
            await manager.send_message(rec_t.id, "关闭提醒", source="main_agent", scope=scope, extra_steps=0, timeout_seconds=0)
            assert rec_t.max_steps == 0 and rec_t.timeout_seconds == 0.0
            assert rec_t.timeout_notice_sent is False and rec_t.timeout_watch_handle is None
            await manager.send_message(rec_t.id, "再给 0.06s 检查", source="main_agent", scope=scope, timeout_seconds=0.06)
            await _wait_until(lambda: sum(1 for w in wakes if w[1] == "timeout") == 2)
            # 放行慢任务，确认未被打断且正常完成
            release_slow.set()
            await _wait_until(lambda: rec_t.state == "completed")
            assert rec_t.report == "慢任务健康完成" and slow_cancelled is False

            # 6. 收到超时提醒后主控可在回调内直接 cancel（无自取消/互等死锁）
            mode, call_idx = "timeout", 0
            wakes.clear()
            slow_started.clear()
            release_slow.clear()
            slow_cancelled = False
            rec_kill = manager.spawn(ctx, SpawnSubagentInput(task="需终止慢任务", timeout_seconds=0))
            await asyncio.wait_for(slow_started.wait(), 2.0)
            cancel_on_timeout_id = rec_kill.id
            await manager.send_message(rec_kill.id, "检查点", source="main_agent", scope=scope, timeout_seconds=0.05)
            await _wait_until(lambda: rec_kill.state == "cancelled")
            assert rec_kill.error == "主控裁决停止" and slow_cancelled is True
        finally:
            cancel_on_timeout_id = None
            release_slow.set()
            await manager.close()


async def test_lossless_report_pagination_spill_and_finished_count_trim(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    registry = ToolRegistry(lambda: store.settings)

    long_task = "T" * 4_500
    long_report = "".join(f"[{i:05d}]" for i in range(10_000))  # 70,000 chars

    def transport_fn(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=answer("chat_completions", long_report))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    spill = OutputSpillStore()
    ctx = ToolContext(scope=scope, turn_id="t-rep", napcat=Bot(), spill_store=spill)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_fn)) as client:
        manager = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            max_retained=2,
        )
        for t in subagent_tools(manager):
            registry.add(t)
        try:
            rec = manager.spawn(ctx, SpawnSubagentInput(title="长报告", task=long_task))
            await _wait_until(lambda: rec.state == "completed")
            assert not hasattr(rec, "measure")

            # format_wakeup 在 completed 与 timeout 下均使用完整 DEFAULT_REPORT_LIMIT 并带续读 offset
            wake_ok = format_wakeup(rec, "completed")
            wake_to = format_wakeup(rec, "timeout")
            assert f"report_offset={DEFAULT_REPORT_LIMIT}" in wake_ok
            assert f"report_offset={DEFAULT_REPORT_LIMIT}" in wake_to
            assert long_report[:DEFAULT_REPORT_LIMIT] in wake_to

            # subagent__inspect 返回完整 task，支持 report_offset + report_limit 完整拼回，并产出 report_spill_id
            assembled = []
            offset = 0
            first_spill_id = ""
            while True:
                res = await registry.execute(
                    ctx,
                    "subagent__inspect",
                    {"subagent_id": rec.id, "report_offset": offset, "report_limit": 25_000},
                )
                assert res.status == "ok" and isinstance(res.data, dict)
                assert res.data["task"] == long_task
                assembled.append(str(res.data["report_chunk"]))
                if offset == 0:
                    first_spill_id = str(res.data.get("report_spill_id") or "")
                if not res.data["report_has_more"]:
                    assert res.data["report_next_offset"] is None
                    break
                next_off = res.data["report_next_offset"]
                assert isinstance(next_off, int)
                offset = next_off
            assert "".join(assembled) == long_report
            assert first_spill_id
            sp_entry = spill.get(first_spill_id)
            assert sp_entry is not None and sp_entry.content == long_report

            # 已完成记录条数上限淘汰（max_retained=2）
            r2 = manager.spawn(ctx, SpawnSubagentInput(title="二号", task="t2"))
            await _wait_until(lambda: r2.state == "completed")
            r3 = manager.spawn(ctx, SpawnSubagentInput(title="三号", task="t3"))
            await _wait_until(lambda: r3.state == "completed")
            assert rec.id not in manager.records
            assert set(manager.records.keys()) == {r2.id, r3.id}
        finally:
            await manager.close()


async def test_parallel_workspace_cancel_live_napcat_and_reset_cleanup(tmp_path: Path) -> None:
    work_dir = tmp_path / "ws"
    work_dir.mkdir()
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.workspace = WorkspaceSettings(
        enabled=True, root=str(work_dir), command_timeout=10, concurrent_executions=2
    )
    store.settings.groups["a"].policy.categories["workspace"] = True
    store.settings.groups["a"].policy.categories["subagent"] = True

    both_started = asyncio.Event()
    finish_b = asyncio.Event()
    terminated: list[str] = []

    class DualProc:
        def __init__(self, cmd: str) -> None:
            self.cmd = cmd
            self.stopped = asyncio.Event()

        def output(self) -> AsyncIterator[bytes]:
            async def _gen() -> AsyncIterator[bytes]:
                if self.cmd == "cmd_a":
                    yield b"running-a"
                    await self.stopped.wait()
                else:
                    await finish_b.wait()
                    yield b"done-b"

            return _gen()

        async def wait(self) -> int:
            if self.cmd == "cmd_a":
                await self.stopped.wait()
                return -9
            await finish_b.wait()
            return 0

        async def terminate(self) -> None:
            terminated.append(self.cmd)
            self.stopped.set()

    class DualSpawner:
        def __init__(self) -> None:
            self.count = 0

        async def spawn(self, command: str, cwd: Path, env: dict[str, str]) -> RunningProcess:
            self.count += 1
            if self.count >= 2:
                both_started.set()
            return DualProc(command)

    ws_service = WorkspaceService(lambda: store.settings.workspace, spawner=DualSpawner())
    registry = ToolRegistry(lambda: store.settings)
    for t in workspace_tools(ws_service):
        registry.add(t)

    # 验证 _LiveNapCat 动态解析新连接
    calls_log: list[str] = []

    class TaggedBot:
        def __init__(self, label: str) -> None:
            self.label = label

        async def call(
            self, action: str, params: JsonObject, *, timeout: float | None = None
        ) -> JsonValue:
            calls_log.append(f"{self.label}:{action}")
            return {"ok": True}

    active_bot = TaggedBot("old")

    async def ping_napcat(ctx: ToolContext, _args: JsonObject) -> ToolResult:
        await ctx.napcat.call("get_status", {})
        return ToolResult.success({"ok": True})

    registry.add(
        ToolDefinition("qq__ping_status", "ping", "messages", json_binding(schema(Empty), ping_napcat), concurrency_safe=True)
    )

    def transport_fn(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "你是后台子代理" not in str(body["messages"][0]["content"]):
            return httpx.Response(200, json=answer("chat_completions", "done"))
        text = json.dumps(body, ensure_ascii=False)
        if "PING_TEST" in text:
            if len(body["messages"]) <= 3:
                return httpx.Response(200, json=_chat_tool_calls(("p1", "qq__ping_status", {})))
            return httpx.Response(200, json=answer("chat_completions", "ping ok"))
        if len(body["messages"]) <= 3:
            cmd = "cmd_a" if "TASK_A" in text else "cmd_b"
            return httpx.Response(
                200, json=_chat_tool_calls((f"exec-{cmd}", "workspace__exec", {"command": cmd}))
            )
        return httpx.Response(200, json=answer("chat_completions", "命令执行完毕"))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_fn)) as client:
        runtime = AgentRuntime(
            store, registry, FakeHub(), session_factory=lambda *a: ModelSession(*a, client=client)
        )
        manager = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            get_napcat=lambda _bot_id: active_bot,
            on_wake=runtime.wake_subagent,
            on_record=runtime.record,
            get_parent_session_id=runtime.session_id_for,
        )
        runtime.subagents = manager
        for t in subagent_tools(manager):
            registry.add(t)

        await runtime.receive(
            Message(
                scope=scope,
                message_id="init-1",
                sender_id="u1",
                segments=[
                    {"type": "at", "data": {"qq": "bot"}},
                    {"type": "text", "data": {"text": "hi"}},
                ],
            )
        )
        await _wait_until(lambda: scope.key not in runtime.workers)
        ctx = ToolContext(scope=scope, turn_id="t-parent", napcat=active_bot)
        try:
            # 切换连接后应走新连接
            active_bot = TaggedBot("reconnected")
            p_rec = manager.spawn(ctx, SpawnSubagentInput(title="Ping", task="PING_TEST"))
            await _wait_until(lambda: p_rec.state == "completed")
            assert calls_log == ["reconnected:get_status"]

            r_a = await registry.execute(ctx, "subagent__spawn", {"title": "任务A", "task": "TASK_A"})
            r_b = await registry.execute(ctx, "subagent__spawn", {"title": "任务B", "task": "TASK_B"})
            assert r_a.status == "ok" and isinstance(r_a.data, dict)
            assert r_b.status == "ok" and isinstance(r_b.data, dict)
            id_a, id_b = str(r_a.data["subagent_id"]), str(r_b.data["subagent_id"])
            await asyncio.wait_for(both_started.wait(), 2.0)

            cancel_a = await registry.execute(
                ctx, "subagent__cancel", {"subagent_id": id_a, "reason": "跑偏"}
            )
            assert cancel_a.status == "ok" and manager.records[id_a].state == "cancelled"
            assert set(terminated) == {"cmd_a"} and manager.records[id_b].active

            with pytest.raises(SessionBusy):
                await runtime.reset(scope.key, stop=False)
            await runtime.reset(scope.key, stop=True)
            assert manager.list_for_scope(scope.key) == []
            assert "cmd_b" in terminated
        finally:
            finish_b.set()
            await manager.close()
            await runtime.close()
            await ws_service.close()


async def test_subagent_skills_catalog_and_readonly_deferred_tool_isolation(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["skills"] = True
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.save_file(
        "skills/repo-audit.md",
        "---\nname: repo-audit\ndescription: 仓库源码审计规范\n---\n先查分支再读入口。\n",
        expected_sha=None,
    )

    registry = ToolRegistry(lambda: store.settings)
    for t in skill_tools(lambda: store):
        registry.add(t)

    async def dummy(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        return ToolResult.success({"ok": True})

    registry.add(
        ToolDefinition(
            "qq__get_extra_info",
            "扩展只读查询",
            "messages",
            json_binding(schema(Empty), dummy),
            deferred=True,
            concurrency_safe=True,
        )
    )
    registry.add(
        ToolDefinition(
            "qq__ban_extra_user",
            "扩展群管写入",
            "messages",
            json_binding(schema(Empty), dummy),
            deferred=True,
            concurrency_safe=False,
        )
    )

    seen_bodies: list[JsonObject] = []
    step = 0

    def transport_fn(request: httpx.Request) -> httpx.Response:
        nonlocal step
        step += 1
        body = json.loads(request.content)
        seen_bodies.append(body)
        if step == 1 and "qq__search_tools" in _tool_names(body):
            return httpx.Response(200, json=_chat_tool_calls(("s1", "qq__search_tools", {})))
        return httpx.Response(200, json=answer("chat_completions", "检索完成"))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_fn)) as client:
        manager = SubagentManager(
            lambda: store, registry, session_factory=lambda *a: ModelSession(*a, client=client)
        )
        for t in subagent_tools(manager):
            registry.add(t)
        try:
            res = await registry.execute(ctx, "subagent__spawn", {"task": "查工具和技能"})
            assert res.status == "ok"
            await _wait_until(lambda: not manager.has_active(scope.key))
            assert "可用技能目录" in json.dumps(seen_bodies[0], ensure_ascii=False)
            assert "repo-audit" in json.dumps(seen_bodies[0], ensure_ascii=False)
            first_tools = _tool_names(seen_bodies[0])
            assert "qq__ban_extra_user" not in first_tools
            if "qq__get_extra_info" not in first_tools:
                second_json = json.dumps(seen_bodies[1], ensure_ascii=False)
                assert "qq__get_extra_info" in second_json
                assert "qq__ban_extra_user" not in second_json
        finally:
            await manager.close()


def test_subagent_web_api_detail_version_send_and_cancel(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.path.write_text(
        tomlkit.dumps(store.settings.model_dump(mode="json", exclude_none=True)),
        encoding="utf-8",
    )
    store.reload()

    app = create_app(store.path, connect_mcp=False)
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    step_no = 0

    def transport_fn(_request: httpx.Request) -> httpx.Response:
        nonlocal step_no
        step_no += 1
        text = "初轮结论" if step_no == 1 else "管理员续跑结论"
        return httpx.Response(200, json=answer("chat_completions", text))

    with TestClient(app) as client:
        mock_http = httpx.AsyncClient(transport=httpx.MockTransport(transport_fn))
        app.state.runtime.session_factory = lambda *a: ModelSession(*a, client=mock_http)
        sub_ctx = ToolContext(scope=scope, turn_id="t-web", napcat=Bot())

        async def _spawn_and_wait() -> str:
            rec = app.state.subagents.spawn(
                sub_ctx, SpawnSubagentInput(title="控制台观测", task="测试 WebUI 接口")
            )
            if rec.task_handle is not None:
                await rec.task_handle
            return rec.id

        sub_id = client.portal.call(_spawn_and_wait) if client.portal else ""
        assert sub_id.startswith("sub_")
        assert any(item["subagent_id"] == sub_id for item in app.state.subagents.snapshot())

        detail = client.get("/api/subagents/detail", params={"id": sub_id}).json()
        assert detail["subagent_id"] == sub_id
        assert detail["parent_subagent_id"] == "" and detail["depth"] == 0
        assert detail["state"] == "completed" and detail["report"] == "初轮结论"
        assert REMOVED_SUMMARY_KEYS.isdisjoint(detail.keys())
        assert "checkpoints" not in detail and "blackboard" not in detail
        kinds = [entry["kind"] for entry in detail["entries"]]
        assert {"system", "task", "assistant"} <= set(kinds)

        cached = client.get(
            "/api/subagents/detail", params={"id": sub_id, "since": detail["version"]}
        ).json()
        assert cached["entries"] is None

        resumed = client.post(
            "/api/subagents/send",
            json={"subagent_id": sub_id, "message": "核对细节", "extra_steps": 8},
        )
        assert resumed.status_code == 200 and resumed.json()["mode"] == "resumed"

        async def _wait_resumed() -> None:
            rec = app.state.subagents.records[sub_id]
            if rec.task_handle is not None:
                await rec.task_handle

        if client.portal:
            client.portal.call(_wait_resumed)

        after = client.get("/api/subagents/detail", params={"id": sub_id}).json()
        assert after["state"] == "completed" and after["report"] == "管理员续跑结论"
        assert any(e["kind"] == "steer" and e.get("resume") is True for e in after["entries"])

        assert client.get("/api/subagents/detail", params={"id": "sub_missing"}).status_code == 404
        assert (
            client.post("/api/subagents/cancel", json={"subagent_id": "sub_missing"}).status_code
            == 404
        )
        assert (
            client.post(
                "/api/subagents/send", json={"subagent_id": "sub_missing", "message": "hi"}
            ).status_code
            == 404
        )
        if client.portal:
            client.portal.call(mock_http.aclose)


async def test_nested_child_notifications_and_fallback_to_main_wake(
    tmp_path: Path,
) -> None:
    from qq_agent_harness.subagent import SubagentRecord

    store = make_store(tmp_path)
    registry = ToolRegistry(lambda: store.settings)
    wakes: list[tuple[str, str, str]] = []

    async def on_wake(_scope, _sid, _eid, etype: str, title: str, text: str) -> bool:
        wakes.append((etype, title, text))
        return True

    mgr = SubagentManager(lambda: store, registry, on_wake=on_wake)
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    now = time.time()

    def make_rec(sub_id: str, title: str, state: str, *, parent_id: str = "", depth: int = 0) -> SubagentRecord:
        return SubagentRecord(
            id=sub_id,
            scope=scope,
            parent_session_id="sess_main",
            title=title,
            task=title,
            context_hint="",
            model=None,
            state=state,  # type: ignore[arg-type]
            created_at=now,
            started_at=now,
            updated_at=now,
            last_activity_at=now,
            max_steps=10,
            timeout_seconds=300.0,
            parent_subagent_id=parent_id,
            depth=depth,
            report=f"{title}完成",
        )

    # 1. 父任务已请求取消时，子任务完成必须回退唤醒主会话而非写入即将清空的 parent.inbox
    p_cancel = make_rec("sub_p_cancel", "待取消父任务", "running")
    p_cancel.cancel_requested = True
    c_cancel = make_rec("sub_c_cancel", "取消期子任务", "completed", parent_id=p_cancel.id, depth=1)
    mgr.records[p_cancel.id] = p_cancel
    mgr.records[c_cancel.id] = c_cancel
    await mgr._on_terminal(c_cancel)
    assert list(p_cancel.inbox) == []
    assert any(title == "取消期子任务" and "父任务：sub_p_cancel" in text for _, title, text in wakes)

    # 2. 活跃父任务优先收到子任务的超时/步数提醒（写入 parent.inbox，不直接骚扰主会话）
    p_live = make_rec("sub_p_live", "活跃父任务", "running")
    c_live = make_rec("sub_c_live", "长耗时子任务", "running", parent_id=p_live.id, depth=1)
    mgr.records[p_live.id] = p_live
    mgr.records[c_live.id] = c_live
    before_wakes = len(wakes)
    await mgr._notify_controller(c_live, "timeout")
    assert len(wakes) == before_wakes
    assert len(p_live.inbox) == 1 and "已超时限阈值（仍在运行）" in p_live.inbox[0][2]

    # 3. 父任务终止前滞留在 inbox 中的子任务完成回执与活跃子任务提醒不丢失（同行 steer 与已取消子任务不误转发）
    p_drop = make_rec("sub_p_drop", "中断父任务", "cancelled")
    c_drop = make_rec("sub_c_drop", "滞留子任务", "completed", parent_id=p_drop.id, depth=1)
    c_warn = make_rec("sub_c_warn", "滞留提醒子任务", "running", parent_id=p_drop.id, depth=1)
    c_dead = make_rec("sub_c_dead", "已取消提醒子任务", "cancelled", parent_id=p_drop.id, depth=1)
    peer = make_rec("sub_peer", "同行任务", "completed")
    mgr.records[p_drop.id] = p_drop
    mgr.records[c_drop.id] = c_drop
    mgr.records[c_warn.id] = c_warn
    mgr.records[c_dead.id] = c_dead
    mgr.records[peer.id] = peer
    await mgr._on_terminal(
        p_drop,
        unconsumed_children=(
            (c_drop.id, f"[子代理 {c_drop.id}（滞留子任务）已完成]\n汇报内容：\n滞留结果"),
            (c_warn.id, f"[子代理 {c_warn.id}（滞留提醒子任务）已超时限阈值（仍在运行）]\n状态：running"),
            (c_dead.id, f"[子代理 {c_dead.id}（已取消提醒子任务）已超时限阈值（仍在运行）]\n状态：running"),
            (peer.id, "普通同行提示"),
        ),
    )
    assert any(et == "completed" and title == "滞留子任务" and "滞留结果" in text for et, title, text in wakes)
    assert any(et == "timeout" and title == "滞留提醒子任务" for et, title, text in wakes)
    assert not any(title == "已取消提醒子任务" for _, title, _ in wakes)
    assert not any(title == "同行任务" for _, title, _ in wakes)
