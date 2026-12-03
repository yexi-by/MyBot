"""多子代理 DAG 工作流编排、公平并发调度、角色隔离、共享黑板、优雅超时、MCP 懒加载与核心引擎测试。"""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import tomlkit
from fastapi.testclient import TestClient
from pydantic import JsonValue, ValidationError
from test_harness_core import Empty, FakeHub, make_store
from test_napcat import Bot
from test_provider_context import answer

from qq_agent_harness.blackboard import (
    MAX_BLACKBOARD_ENTRIES,
    MAX_BLACKBOARD_VALUE_BYTES,
    ArtifactInput,
    ArtifactRef,
    ProgressCheckpoint,
    SharedBlackboard,
)
from qq_agent_harness.configuration import ConfigStore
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
from qq_agent_harness.settings import MCPSettings, ModelChoice, ProviderSettings
from qq_agent_harness.subagent import (
    SubagentManager,
    SubagentNotFound,
)
from qq_agent_harness.subagent import (
    build_tools as subagent_tools,
)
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


async def test_diamond_dag_parallel_fanout_handoff_and_single_fanin_wake(tmp_path: Path) -> None:
    """菱形 DAG：download -> 并行 [asr, slides] -> write，验证真并行、黑板协作、上游交接与单次聚合唤醒。"""
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.settings.groups["a"].policy.categories["messages"] = True

    registry = ToolRegistry(lambda: store.settings)
    parallel_entered: set[str] = set()
    both_parallel_active = asyncio.Event()
    release_parallel = asyncio.Event()

    async def gate_tool(_ctx: ToolContext, args: _GateArg) -> ToolResult:
        parallel_entered.add(args.tag)
        if {"asr", "slides"}.issubset(parallel_entered):
            both_parallel_active.set()
            release_parallel.set()
        await asyncio.wait_for(release_parallel.wait(), timeout=2.0)
        return ToolResult.success({"tag": args.tag, "ok": True})

    registry.add(
        ToolDefinition(
            "work__gate",
            "并行同步闸门",
            "messages",
            model_binding(_GateArg, gate_tool),
            concurrency_safe=True,
        )
    )

    seen_write_payload: dict[str, Any] = {}
    node_steps: dict[str, int] = {}

    def transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payload = _extract_task_payload(body)
        node_key = str(payload.get("节点标识") or "")
        step = node_steps.get(node_key, 0) + 1
        node_steps[node_key] = step

        if node_key == "download":
            if step == 1:
                return httpx.Response(
                    200,
                    json=_chat_tool_calls(
                        (
                            "dl_cp",
                            "board__checkpoint",
                            {
                                "stage": "视频下载完成",
                                "percent": 100,
                                "summary": "已下载 lecture.mp4 与 audio.wav",
                                "artifacts": [
                                    {
                                        "path": "notes/raw/lecture.mp4",
                                        "kind": "file",
                                        "description": "讲座原视频",
                                    }
                                ],
                            },
                        ),
                        (
                            "dl_wb",
                            "board__write",
                            {
                                "key": "media.meta",
                                "value": {"duration_sec": 5340, "audio": "notes/raw/audio.wav"},
                                "summary": "音视频元信息",
                                "tags": ["media"],
                            },
                        ),
                    ),
                )
            return httpx.Response(200, json=answer("chat_completions", "下载完成：notes/raw/audio.wav"))

        if node_key in ("asr", "slides"):
            if step == 1:
                return httpx.Response(
                    200,
                    json=_chat_tool_calls(
                        (f"{node_key}_g", "work__gate", {"tag": node_key}),
                        (
                            f"{node_key}_wb",
                            "board__write",
                            {
                                "key": f"{node_key}.result",
                                "value": {"output": f"notes/{node_key}.md"},
                                "summary": f"{node_key} 产物",
                            },
                        ),
                    ),
                )
            return httpx.Response(
                200, json=answer("chat_completions", f"{node_key} 阶段完成：notes/{node_key}.md")
            )

        if node_key == "write":
            if step == 1:
                seen_write_payload.update(payload)
                return httpx.Response(
                    200,
                    json=_chat_tool_calls(
                        ("wr_rb", "board__read", {"key": "media.meta"}),
                        (
                            "wr_cp",
                            "board__checkpoint",
                            {
                                "stage": "成稿输出",
                                "percent": 100,
                                "summary": "已综合转写与课件输出讲义 PDF",
                                "artifacts": [
                                    {
                                        "path": "notes/handout.pdf",
                                        "kind": "document",
                                        "description": "最终讲义 PDF",
                                    }
                                ],
                            },
                        ),
                    ),
                )
            # 确认第二轮请求中包含从黑板读到的 duration_sec: 5340
            raw_text = request.content.decode("utf-8")
            assert "5340" in raw_text
            return httpx.Response(
                200, json=answer("chat_completions", "最终交付：notes/handout.pdf 已就绪")
            )

        raise AssertionError(f"意外的节点请求: {node_key}")

    wakes: list[tuple[str, str, str]] = []

    async def on_wake(
        _scope: ConversationScope,
        _parent_sid: str,
        _event_id: str,
        event_type: str,
        title: str,
        text: str,
    ) -> bool:
        wakes.append((event_type, title, text))
        return True

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *args: ModelSession(*args, client=client),
            on_wake=on_wake,
        )
        for tool in subagent_tools(mgr):
            registry.add(tool)
        try:
            res = await registry.execute(
                ctx,
                "subagent__orchestrate",
                {
                    "title": "B站讲座笔记流水线",
                    "description": "所有产物写入 notes/ 目录",
                    "max_parallel": 2,
                    "wake_policy": "on_complete",
                    "nodes": [
                        {"key": "download", "title": "下载素材", "task": "下载视频和音频", "profile": "engineer"},
                        {
                            "key": "asr",
                            "title": "语音转写",
                            "task": "提取字幕",
                            "profile": "engineer",
                            "depends_on": ["download"],
                        },
                        {
                            "key": "slides",
                            "title": "课件抽帧",
                            "task": "提取 PPT",
                            "profile": "engineer",
                            "depends_on": ["download"],
                        },
                        {
                            "key": "write",
                            "title": "讲义撰写",
                            "task": "融合转写与课件成稿",
                            "profile": "writer",
                            "depends_on": ["asr", "slides"],
                        },
                    ],
                },
            )
            assert res.status == "ok" and isinstance(res.data, dict)
            wf_id = str(res.data["workflow_id"])

            await _wait_until(lambda: not mgr.has_active(scope.key))
            assert both_parallel_active.is_set(), "asr 与 slides 必须真正并行执行"

            wf = mgr.workflows[wf_id]
            assert wf.state == "completed"
            assert all(r.state == "completed" for r in wf.node_records(mgr.records))

            # 上游交接包含 asr 与 slides 两个直接上游，且附带共享黑板索引
            upstream = seen_write_payload.get("上游依赖成果")
            assert isinstance(upstream, list) and len(upstream) == 2
            upstream_keys = {item["key"] for item in upstream}
            assert upstream_keys == {"asr", "slides"}
            board_idx = seen_write_payload.get("共享黑板索引")
            assert isinstance(board_idx, dict)
            assert any(e["key"] == "media.meta" for e in board_idx["entries"])

            # 单次 Fan-In 唤醒，无中间节点唤醒风暴
            assert len(wakes) == 1
            event_type, title, wake_text = wakes[0]
            assert event_type == "completed"
            assert "B站讲座笔记流水线" in title
            assert "4/4 完成" in wake_text
            assert "notes/handout.pdf" in wake_text
            assert "最终交付：notes/handout.pdf 已就绪" in wake_text

            # subagent__inspect(workflow_id=...) 与 subagent__list() 返回完整拓扑与黑板
            insp = await registry.execute(ctx, "subagent__inspect", {"workflow_id": wf_id})
            assert insp.status == "ok" and isinstance(insp.data, dict)
            assert insp.data["state"] == "completed"
            assert insp.data["artifact_count"] == 2
            assert insp.data["blackboard_entries"] == 3

            listed = await registry.execute(ctx, "subagent__list", {"include_finished": True})
            assert listed.status == "ok" and isinstance(listed.data, dict)
            assert isinstance(listed.data["workflows"], list) and len(listed.data["workflows"]) == 1
            assert isinstance(listed.data["subagents"], list) and len(listed.data["subagents"]) == 4

            # 对已完成工作流调用 cancel 不得篡改已完成状态
            cancel_done = await registry.execute(ctx, "subagent__cancel", {"workflow_id": wf_id})
            assert cancel_done.status == "ok" and isinstance(cancel_done.data, dict)
            assert cancel_done.data["cancelled"] is False
            assert cancel_done.data["state"] == "completed"
            assert wf.state == "completed"
        finally:
            await mgr.close()


async def test_dag_static_validation_rejects_cycles_and_invalid_graphs(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.groups["a"].policy.categories["subagent"] = True
    registry = ToolRegistry(lambda: store.settings)
    mgr = SubagentManager(lambda: store, registry)
    for tool in subagent_tools(mgr):
        registry.add(tool)
    ctx = ToolContext(
        scope=ConversationScope(bot_id="bot", kind="group", peer_id="a"),
        turn_id="t1",
        napcat=Bot(),
    )

    invalid_cases: list[tuple[list[JsonValue], str]] = [
        # 自依赖
        ([{"key": "a", "task": "self", "depends_on": ["a"]}], "不能依赖自身"),
        # 三节点环
        (
            [
                {"key": "a", "task": "a", "depends_on": ["c"]},
                {"key": "b", "task": "b", "depends_on": ["a"]},
                {"key": "c", "task": "c", "depends_on": ["b"]},
            ],
            "存在循环",
        ),
        # 未知依赖
        ([{"key": "a", "task": "a", "depends_on": ["ghost"]}], "不存在的上游依赖"),
        # 重复 key
        ([{"key": "a", "task": "1"}, {"key": "a", "task": "2"}], "重复"),
        # 非法 key
        ([{"key": "_bad", "task": "1"}], "字母或数字开头"),
    ]
    try:
        for nodes, expected_msg in invalid_cases:
            res = await registry.execute(
                ctx,
                "subagent__orchestrate",
                {"title": "非法图", "nodes": nodes},
            )
            assert res.status == "error"
            assert res.error_type == "InvalidArguments"
            if expected_msg not in res.message:
                assert isinstance(res.data, dict) and res.data.get("problems")
        assert len(mgr.workflows) == 0
        assert len(mgr.records) == 0
    finally:
        await mgr.close()


async def test_dag_failure_policies_and_resume_revives_skipped_dependents(tmp_path: Path) -> None:
    """验证 fail_fast_dependents + 续跑复活下游、abort_all、continue_partial 三种失败传播策略。"""
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.providers["test"].max_retries = 0
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.settings.groups["a"].policy.categories["messages"] = True

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())

    # --- 1. fail_fast_dependents + 续跑失败节点后自动复活下游 b, c ---
    registry1 = ToolRegistry(lambda: store.settings)
    fail_a_once = True

    def transport1(request: httpx.Request) -> httpx.Response:
        nonlocal fail_a_once
        body = json.loads(request.content)
        payload = _extract_task_payload(body)
        key = str(payload.get("节点标识") or "")
        if key == "a" and fail_a_once:
            fail_a_once = False
            return httpx.Response(500, json={"error": {"message": "temporary upstream crash"}})
        return httpx.Response(200, json=answer("chat_completions", f"{key} 成功完成"))

    wakes1: list[tuple[str, str]] = []

    async def on_wake1(
        _s: ConversationScope, _sid: str, _eid: str, etype: str, _t: str, text: str
    ) -> bool:
        wakes1.append((etype, text))
        return True

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport1)) as client:
        mgr1 = SubagentManager(
            lambda: store,
            registry1,
            session_factory=lambda *args: ModelSession(*args, client=client),
            on_wake=on_wake1,
        )
        for tool in subagent_tools(mgr1):
            registry1.add(tool)
        try:
            res = await registry1.execute(
                ctx,
                "subagent__orchestrate",
                {
                    "title": "失败恢复验证",
                    "failure_policy": "fail_fast_dependents",
                    "wake_policy": "on_complete",
                    "nodes": [
                        {"key": "a", "task": "步骤A"},
                        {"key": "b", "task": "步骤B", "depends_on": ["a"]},
                        {"key": "c", "task": "步骤C", "depends_on": ["b"]},
                        {"key": "d", "task": "独立分支D"},
                    ],
                },
            )
            assert res.status == "ok" and isinstance(res.data, dict)
            wf_id = str(res.data["workflow_id"])
            await _wait_until(lambda: not mgr1.has_active(scope.key))

            wf = mgr1.workflows[wf_id]
            assert wf.state == "partial"
            a_id = wf.key_to_id["a"]
            b_id = wf.key_to_id["b"]
            c_id = wf.key_to_id["c"]
            d_id = wf.key_to_id["d"]
            assert mgr1.records[a_id].state == "failed"
            assert mgr1.records[b_id].state == "skipped"
            assert mgr1.records[c_id].state == "skipped"
            assert mgr1.records[d_id].state == "completed"
            assert len(wakes1) == 1

            # 续跑节点 a：工作流应重新打开，并自动复活 b 与 c
            resumed = await registry1.execute(
                ctx,
                "subagent__send",
                {"subagent_id": a_id, "message": "重试步骤A"},
            )
            assert resumed.status == "ok" and isinstance(resumed.data, dict)
            assert resumed.data["revived_dependents"] == 2
            await _wait_until(lambda: not mgr1.has_active(scope.key))

            assert wf.state == "completed"
            assert mgr1.records[a_id].state == "completed"
            assert mgr1.records[b_id].state == "completed"
            assert mgr1.records[c_id].state == "completed"
            assert len(wakes1) == 2
            assert "4/4 完成" in wakes1[-1][1]
        finally:
            await mgr1.close()

    # --- 2. abort_all：一个节点失败立刻取消正在运行的兄弟节点并跳过下游 ---
    registry2 = ToolRegistry(lambda: store.settings)
    slow_started = asyncio.Event()
    never_release = asyncio.Event()

    async def slow_tool(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        slow_started.set()
        await never_release.wait()
        return ToolResult.success()

    registry2.add(
        ToolDefinition("work__slow", "慢操作", "messages", json_binding(schema(Empty), slow_tool))
    )

    async def async_transport2(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payload = _extract_task_payload(body)
        key = str(payload.get("节点标识") or "")
        if key == "slow":
            return httpx.Response(200, json=_chat_tool_calls(("s1", "work__slow", {})))
        if key == "boom":
            await asyncio.wait_for(slow_started.wait(), timeout=2.0)
            return httpx.Response(500, json={"error": {"message": "fatal boom"}})
        return httpx.Response(200, json=answer("chat_completions", "ok"))

    wakes2: list[str] = []

    async def on_wake2(
        _s: ConversationScope, _sid: str, _eid: str, etype: str, _t: str, _text: str
    ) -> bool:
        wakes2.append(etype)
        return True

    async with httpx.AsyncClient(transport=httpx.MockTransport(async_transport2)) as client:
        mgr2 = SubagentManager(
            lambda: store,
            registry2,
            session_factory=lambda *args: ModelSession(*args, client=client),
            on_wake=on_wake2,
        )
        for tool in subagent_tools(mgr2):
            registry2.add(tool)
        try:
            res = await registry2.execute(
                ctx,
                "subagent__orchestrate",
                {
                    "title": "快速中止验证",
                    "failure_policy": "abort_all",
                    "max_parallel": 2,
                    "nodes": [
                        {"key": "slow", "task": "慢节点"},
                        {"key": "boom", "task": "失败节点"},
                        {"key": "after", "task": "后续节点", "depends_on": ["slow"]},
                    ],
                },
            )
            assert res.status == "ok" and isinstance(res.data, dict)
            wf_id = str(res.data["workflow_id"])
            await _wait_until(lambda: not mgr2.has_active(scope.key))
            wf = mgr2.workflows[wf_id]
            assert wf.state == "failed"
            assert mgr2.records[wf.key_to_id["boom"]].state == "failed"
            assert mgr2.records[wf.key_to_id["slow"]].state == "cancelled"
            assert mgr2.records[wf.key_to_id["after"]].state == "skipped"
            assert wakes2 == ["failed"]
        finally:
            await mgr2.close()

    # --- 3. continue_partial：上游部分失败时下游仍携残缺上游信息继续汇总 ---
    registry3 = ToolRegistry(lambda: store.settings)
    synth_upstream: list[Any] = []

    def transport3(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payload = _extract_task_payload(body)
        key = str(payload.get("节点标识") or "")
        if key == "bad":
            return httpx.Response(500, json={"error": {"message": "source unavailable"}})
        if key == "synth":
            up = payload.get("上游依赖成果")
            if isinstance(up, list):
                synth_upstream.extend(up)
            return httpx.Response(200, json=answer("chat_completions", "已基于可用源完成降级汇总"))
        return httpx.Response(200, json=answer("chat_completions", "good 数据就绪"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport3)) as client:
        mgr3 = SubagentManager(
            lambda: store,
            registry3,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        for tool in subagent_tools(mgr3):
            registry3.add(tool)
        try:
            res = await registry3.execute(
                ctx,
                "subagent__orchestrate",
                {
                    "title": "容错汇总验证",
                    "failure_policy": "continue_partial",
                    "nodes": [
                        {"key": "bad", "task": "不稳定源"},
                        {"key": "good", "task": "稳定源"},
                        {"key": "synth", "task": "汇总", "depends_on": ["bad", "good"]},
                    ],
                },
            )
            assert res.status == "ok" and isinstance(res.data, dict)
            wf_id = str(res.data["workflow_id"])
            await _wait_until(lambda: not mgr3.has_active(scope.key))
            wf = mgr3.workflows[wf_id]
            assert wf.state == "partial"
            assert mgr3.records[wf.key_to_id["bad"]].state == "failed"
            assert mgr3.records[wf.key_to_id["good"]].state == "completed"
            assert mgr3.records[wf.key_to_id["synth"]].state == "completed"
            assert len(synth_upstream) == 2
            bad_item = next(x for x in synth_upstream if x["key"] == "bad")
            assert bad_item["state"] == "failed"
            assert bad_item.get("error")
        finally:
            await mgr3.close()


async def test_fair_concurrency_queue_scheduler_and_queued_resume_cancel(tmp_path: Path) -> None:
    """验证超出单会话 max_active 时进入 queued 队列而非拒收、按槽位释放自动推进，且续跑也遵守并发额度。"""
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.settings.groups["a"].policy.categories["messages"] = True
    store.settings.groups["a"].subagent.max_active = 2

    registry = ToolRegistry(lambda: store.settings)
    gates: dict[str, asyncio.Event] = {}
    entered: dict[str, asyncio.Event] = {}

    async def hold_tool(_ctx: ToolContext, args: _GateArg) -> ToolResult:
        entered.setdefault(args.tag, asyncio.Event()).set()
        await gates.setdefault(args.tag, asyncio.Event()).wait()
        return ToolResult.success({"released": args.tag})

    registry.add(
        ToolDefinition(
            "work__hold",
            "挂起控制",
            "messages",
            model_binding(_GateArg, hold_tool),
            concurrency_safe=True,
        )
    )

    step_counts: dict[str, int] = {}

    def transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payload = _extract_task_payload(body)
        key = str(payload.get("节点标识") or payload.get("任务标题") or "solo")
        step_counts[key] = step_counts.get(key, 0) + 1
        if step_counts[key] == 1:
            return httpx.Response(200, json=_chat_tool_calls((f"c_{key}", "work__hold", {"tag": key})))
        return httpx.Response(200, json=answer("chat_completions", f"{key} 完成"))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        for tool in subagent_tools(mgr):
            registry.add(tool)
        try:
            res = await registry.execute(
                ctx,
                "subagent__orchestrate",
                {
                    "title": "四任务排队调度",
                    "max_parallel": 4,
                    "nodes": [
                        {"key": "n1", "task": "任务1"},
                        {"key": "n2", "task": "任务2"},
                        {"key": "n3", "task": "任务3"},
                        {"key": "n4", "task": "任务4"},
                    ],
                },
            )
            assert res.status == "ok" and isinstance(res.data, dict)
            wf = mgr.workflows[str(res.data["workflow_id"])]
            ids = wf.key_to_id
            # 槽位只有 2 个：n1, n2 立即运行，n3, n4 进入 queued 而非报错拒收
            assert mgr.records[ids["n1"]].state == "running"
            assert mgr.records[ids["n2"]].state == "running"
            assert mgr.records[ids["n3"]].state == "queued"
            assert mgr.records[ids["n4"]].state == "queued"

            await asyncio.wait_for(entered.setdefault("n1", asyncio.Event()).wait(), timeout=2.0)
            await asyncio.wait_for(entered.setdefault("n2", asyncio.Event()).wait(), timeout=2.0)

            # 在排队状态取消 n4
            cancelled_n4 = await mgr.cancel(ids["n4"], reason="不再需要 n4")
            assert cancelled_n4 is True
            assert mgr.records[ids["n4"]].state == "cancelled"

            # 释放 n1 后，n3 自动晋升为 running
            gates.setdefault("n1", asyncio.Event()).set()
            await _wait_until(lambda: mgr.records[ids["n1"]].state == "completed")
            await asyncio.wait_for(entered.setdefault("n3", asyncio.Event()).wait(), timeout=2.0)
            assert mgr.records[ids["n3"]].state == "running"

            # 此时 n2, n3 占满全部 2 个槽位；续跑已完成的 n1 应进入 queued 而非超额并发
            resumed = await mgr.send_message(ids["n1"], "补充检查", source="main_agent")
            assert resumed["mode"] == "resumed"
            assert resumed["state"] == "queued"
            assert mgr.records[ids["n1"]].state == "queued"

            # 在 queued 状态下取消已续跑的 n1，验证不会损坏 ModelSession 协议轮次
            assert await mgr.cancel(ids["n1"], reason="取消排队续跑") is True
            assert mgr.records[ids["n1"]].state == "cancelled"

            # 释放 n2, n3，整个工作流收敛
            gates.setdefault("n2", asyncio.Event()).set()
            gates.setdefault("n3", asyncio.Event()).set()
            await _wait_until(lambda: not mgr.has_active(scope.key))
            assert mgr.records[ids["n2"]].state == "completed"
            assert mgr.records[ids["n3"]].state == "completed"
        finally:
            await mgr.close()


async def test_profiles_capability_isolation_and_dedicated_subagent_model_routing(
    tmp_path: Path,
) -> None:
    """验证各 SubagentProfile 工具面隔离、tool_categories 扩展、独立子代理模型与 reasoning_effort 覆盖。"""
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.providers["fast"] = ProviderSettings(
        protocol="chat_completions",
        base_url="https://fast.invalid/v1",
        api_key="fast-key",
        stream=False,
    )
    store.settings.workspace.enabled = True
    store.settings.groups["a"].subagent.model = ModelChoice(
        provider="fast", name="fast-sub-model", reasoning_effort="low"
    )
    store.settings.groups["a"].policy.categories.update(
        {"subagent": True, "workspace": True, "messages": True, "mcp.firecrawl": True}
    )

    # 校验 missing_providers() 能捕获不存在的子代理 provider
    broken = store.settings.model_copy(deep=True)
    broken.groups["a"].subagent.model.provider = "ghost-provider"
    assert ["groups", "a", "subagent", "model", "provider"] in broken.missing_providers()

    registry = ToolRegistry(lambda: store.settings)

    async def noop(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        return ToolResult.success()

    for name, cat in (
        ("workspace__read_file", "workspace"),
        ("workspace__write_file", "workspace"),
        ("workspace__edit_file", "workspace"),
        ("workspace__delete_path", "workspace"),
        ("workspace__exec", "workspace"),
        ("mcp__firecrawl__scrape", "mcp.firecrawl"),
        ("qq__get_history", "messages"),
    ):
        registry.add(ToolDefinition(name, name, cat, json_binding(schema(Empty), noop)))

    captured: dict[str, tuple[str, JsonObject]] = {}

    def transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payload = _extract_task_payload(body)
        title = str(payload.get("任务标题") or "")
        captured[title] = (str(request.url), body)
        return httpx.Response(200, json=answer("chat_completions", f"{title} ok"))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        for tool in subagent_tools(mgr):
            registry.add(tool)
        try:
            cases: list[JsonObject] = [
                {"title": "p_eng", "task": "跑脚本", "profile": "engineer"},
                {
                    "title": "p_eng_ext",
                    "task": "抓网页并跑脚本",
                    "profile": "engineer",
                    "tool_categories": ["mcp.firecrawl"],
                    "reasoning_effort": "high",
                },
                {"title": "p_res", "task": "检索调研", "profile": "researcher"},
                {"title": "p_rev", "task": "只读核验", "profile": "reviewer"},
            ]
            for args in cases:
                res = await registry.execute(ctx, "subagent__spawn", args)
                assert res.status == "ok"
            await _wait_until(lambda: not mgr.has_active(scope.key))

            def tool_names(body: JsonObject) -> set[str]:
                tools = body.get("tools")
                assert isinstance(tools, list)
                return {
                    str(fn["name"])
                    for t in tools
                    if isinstance(t, dict) and isinstance(fn := t.get("function"), dict)
                }

            # 全部路由到独立 subagent 模型
            for title, (url, body) in captured.items():
                assert "fast.invalid" in url, f"{title} 应路由到 fast provider"
                assert body["model"] == "fast-sub-model"

            # 默认 effort 来自 subagent.model（low），p_eng_ext 覆盖为 high
            assert captured["p_eng"][1]["reasoning_effort"] == "low"
            assert captured["p_eng_ext"][1]["reasoning_effort"] == "high"

            eng_tools = tool_names(captured["p_eng"][1])
            assert "workspace__exec" in eng_tools
            assert "board__checkpoint" in eng_tools
            assert "mcp__firecrawl__scrape" in eng_tools

            eng_ext_tools = tool_names(captured["p_eng_ext"][1])
            assert "mcp__firecrawl__scrape" in eng_ext_tools
            assert "workspace__exec" in eng_ext_tools

            res_tools = tool_names(captured["p_res"][1])
            assert "mcp__firecrawl__scrape" in res_tools
            assert "workspace__read_file" in res_tools
            assert "workspace__exec" in res_tools
            assert "workspace__delete_path" in res_tools

            rev_tools = tool_names(captured["p_rev"][1])
            assert "workspace__read_file" in rev_tools
            assert "workspace__exec" in rev_tools
            assert "mcp__firecrawl__scrape" not in rev_tools
            assert "workspace__write_file" not in rev_tools
            assert "workspace__edit_file" not in rev_tools
            assert "workspace__delete_path" not in rev_tools
        finally:
            await mgr.close()


async def test_blackboard_bounds_and_web_workflow_api(tmp_path: Path) -> None:
    """验证共享黑板容量/校验/脱敏边界，以及 /api/workflows/{detail,send,cancel} Web 控制台接口。"""
    board = SharedBlackboard()
    with pytest.raises(ValueError, match="key"):
        board.write("..invalid", {"x": 1})
    with pytest.raises(ValueError, match="过大"):
        board.write("huge", "X" * (MAX_BLACKBOARD_VALUE_BYTES + 10))

    # 写入敏感内联 data URL 应被脱敏，写入超过条目上限时按 LRU 淘汰最旧条目
    board.write("secret.img", {"url": "data:image/png;base64,TOP_SECRET_BLOB"}, tags=["media"])
    read_secret = board.read("secret.img")
    assert read_secret["found"] is True
    assert "TOP_SECRET_BLOB" not in json.dumps(read_secret)

    for i in range(MAX_BLACKBOARD_ENTRIES + 5):
        board.write(f"k.{i}", {"i": i}, tags=["batch"])
    assert len(board.entries) <= MAX_BLACKBOARD_ENTRIES
    assert "secret.img" not in board.entries

    # Web API 端到端测试：/api/runtime, /api/workflows/detail, /api/workflows/send, /api/workflows/cancel
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.settings.groups["a"].policy.categories["messages"] = True
    store.path.write_text(
        tomlkit.dumps(store.settings.model_dump(mode="json", exclude_none=True)),
        encoding="utf-8",
    )
    store.reload()

    app = create_app(store.path, connect_mcp=False)
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())

    entered = asyncio.Event()
    never = asyncio.Event()

    async def block_tool(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        entered.set()
        await never.wait()
        return ToolResult.success()

    def transport(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_chat_tool_calls(("b1", "work__block", {})))

    with TestClient(app) as web_client:
        mock_http = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        app.state.registry.add(
            ToolDefinition("work__block", "阻塞", "messages", json_binding(schema(Empty), block_tool))
        )
        app.state.subagents.session_factory = lambda *args: ModelSession(*args, client=mock_http)

        async def _start_wf() -> str:
            res = await app.state.registry.execute(
                ctx,
                "subagent__orchestrate",
                {
                    "title": "控制台 API 工作流",
                    "nodes": [
                        {"key": "step1", "task": "执行第一步"},
                        {"key": "step2", "task": "执行第二步", "depends_on": ["step1"]},
                    ],
                },
            )
            assert res.status == "ok" and isinstance(res.data, dict)
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            return str(res.data["workflow_id"])

        assert web_client.portal is not None
        wf_id = web_client.portal.call(_start_wf)

        rt = web_client.get("/api/runtime")
        assert rt.status_code == 200
        rt_json = rt.json()
        assert any(w["workflow_id"] == wf_id for w in rt_json["workflows"])

        missing = web_client.get("/api/workflows/detail", params={"id": "wf_nope"})
        assert missing.status_code == 404

        detail = web_client.get("/api/workflows/detail", params={"id": wf_id})
        assert detail.status_code == 200
        assert detail.json()["workflow_id"] == wf_id
        assert len(detail.json()["nodes"]) == 2

        # 空白广播指令返回 400
        bad_send = web_client.post(
            "/api/workflows/send",
            json={"workflow_id": wf_id, "message": "   "},
        )
        assert bad_send.status_code == 400

        sent = web_client.post(
            "/api/workflows/send",
            json={"workflow_id": wf_id, "message": "全体加速收尾"},
        )
        assert sent.status_code == 200
        assert sent.json()["mode"] == "broadcast_steered"
        assert len(sent.json()["affected_subagents"]) == 2

        stopped = web_client.post(
            "/api/workflows/cancel",
            json={"workflow_id": wf_id, "reason": "管理员终止"},
        )
        assert stopped.status_code == 200
        assert stopped.json()["cancelled"] is True
        assert app.state.subagents.workflows[wf_id].state == "cancelled"

        # 重复停止已结束工作流幂等返回 cancelled=False
        stopped_again = web_client.post(
            "/api/workflows/cancel",
            json={"workflow_id": wf_id},
        )
        assert stopped_again.status_code == 200
        assert stopped_again.json()["cancelled"] is False

        # 示例配置文件能够无错加载并包含新默认项
        example_cfg = ConfigStore(Path("config.example/harness.toml"))
        assert example_cfg.settings.runtime.max_active_subagents == 24
        assert example_cfg.settings.private.subagent.max_active == 8

        # 已收敛的工作流再广播纠偏返回 409
        sent_again = web_client.post(
            "/api/workflows/send",
            json={"workflow_id": wf_id, "message": "晚了"},
        )
        assert sent_again.status_code == 409

        with pytest.raises(SubagentNotFound):
            web_client.portal.call(app.state.subagents.cancel_workflow, "wf_missing")
        web_client.portal.call(mock_http.aclose)


async def test_direct_spawn_depends_on_and_silent_predecessor_failure_wake(tmp_path: Path) -> None:
    """验证独立 subagent__spawn(depends_on=...) 的链式交接、静默前置失败通知与跨会话依赖拒绝。"""
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.providers["test"].max_retries = 0
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.settings.groups["b"] = store.settings.groups["a"].model_copy(deep=True)

    registry = ToolRegistry(lambda: store.settings)
    child_payload: dict[str, Any] = {}

    def transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payload = _extract_task_payload(body)
        title = str(payload.get("任务标题") or "")
        if title == "p_fail":
            return httpx.Response(500, json={"error": {"message": "upstream failed"}})
        if title == "c_ok":
            child_payload.update(payload)
            return httpx.Response(200, json=answer("chat_completions", "下游 c_ok 完成"))
        return httpx.Response(200, json=answer("chat_completions", "上游 p_ok 产物报告"))

    wakes: list[tuple[str, str]] = []

    async def on_wake(
        _s: ConversationScope, _sid: str, _eid: str, etype: str, _t: str, text: str
    ) -> bool:
        wakes.append((etype, text))
        return True

    scope_a = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    scope_b = ConversationScope(bot_id="bot", kind="group", peer_id="b")
    ctx_a = ToolContext(scope=scope_a, turn_id="t1", napcat=Bot())
    ctx_b = ToolContext(scope=scope_b, turn_id="t2", napcat=Bot())

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *args: ModelSession(*args, client=client),
            on_wake=on_wake,
        )
        for tool in subagent_tools(mgr):
            registry.add(tool)
        try:
            # 1. 成功链路：p_ok (silent) -> c_ok (on_complete)
            p1 = await registry.execute(
                ctx_a,
                "subagent__spawn",
                {"title": "p_ok", "task": "准备素材", "wake_policy": "silent"},
            )
            assert p1.status == "ok" and isinstance(p1.data, dict)
            p1_id = str(p1.data["subagent_id"])

            # 跨会话引用 p1_id 必须拒绝
            cross = await registry.execute(
                ctx_b,
                "subagent__spawn",
                {"title": "bad_cross", "task": "偷窥", "depends_on": [p1_id]},
            )
            assert cross.status == "error"

            c1 = await registry.execute(
                ctx_a,
                "subagent__spawn",
                {"title": "c_ok", "task": "使用素材", "depends_on": [p1_id]},
            )
            assert c1.status == "ok" and isinstance(c1.data, dict)
            await _wait_until(lambda: not mgr.has_active(scope_a.key))

            assert len(wakes) == 1
            assert wakes[0][0] == "completed"
            assert "下游 c_ok 完成" in wakes[0][1]
            upstream = child_payload.get("上游依赖成果")
            assert isinstance(upstream, list) and "上游 p_ok 产物报告" in str(upstream[0]["report"])

            # 2. 失败链路：p_fail (silent) 失败后，依赖它的 c_wait 变为 skipped 并唤醒主会话避免失联
            p2 = await registry.execute(
                ctx_a,
                "subagent__spawn",
                {"title": "p_fail", "task": "会失败", "wake_policy": "silent"},
            )
            assert p2.status == "ok" and isinstance(p2.data, dict)
            p2_id = str(p2.data["subagent_id"])
            c2 = await registry.execute(
                ctx_a,
                "subagent__spawn",
                {"title": "c_wait", "task": "等失败前置", "depends_on": [p2_id]},
            )
            assert c2.status == "ok" and isinstance(c2.data, dict)
            c2_id = str(c2.data["subagent_id"])
            await _wait_until(lambda: not mgr.has_active(scope_a.key))

            assert mgr.records[p2_id].state == "failed"
            assert mgr.records[c2_id].state == "skipped"
            assert wakes[-1][0] == "skipped"
            assert "前置依赖失败已跳过" in wakes[-1][1]
        finally:
            await mgr.close()


async def test_two_phase_graceful_timeout_streaming_heartbeat_and_boundary_elapsed(
    tmp_path: Path,
) -> None:
    """验证流式心跳刷新 idle_seconds、两阶段优雅超时保底交接报告与准确 boundary 耗时。"""
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.settings.groups["a"].policy.categories["messages"] = True

    # 1. SSE 流式输出期间触发 on_activity 心跳回调
    class _SlowSSEStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            chunks = [
                'data: {"choices":[{"delta":{"role":"assistant","content":"第一段"}}]}\n\n',
                'data: {"choices":[{"delta":{"content":"第二段"}}]}\n\n',
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
                "data: [DONE]\n\n",
            ]
            for chunk in chunks:
                yield chunk.encode("utf-8")
                await asyncio.sleep(0.01)

    heartbeats = 0

    def sse_transport(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_SlowSSEStream(),
        )

    store.settings.providers["test"].stream = True
    endpoint = store.settings.session_endpoint(
        ConversationScope(bot_id="bot", kind="group", peer_id="a")
    )
    assert endpoint is not None
    async with httpx.AsyncClient(transport=httpx.MockTransport(sse_transport)) as client:
        session = ModelSession(endpoint, "sys", "hi", client=client)

        def on_act() -> None:
            nonlocal heartbeats
            heartbeats += 1

        session.on_activity = on_act
        reply = await session.step([])
        assert reply.text == "第一段第二段"
        assert heartbeats >= 1
        session.end_turn("completed")
        assert session.on_activity is None

    # 2. 两阶段优雅超时（timeout_seconds >= 60）：临近上限时无工具收尾保底，并更新最终 boundary elapsed_seconds
    store.settings.providers["test"].stream = False
    registry = ToolRegistry(lambda: store.settings)
    mgr_ref: list[SubagentManager] = []

    async def shift_clock_tool(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        # 模拟本步工具耗时 112 秒（总超时 120 秒 -> 已进入软收尾窗口）
        mgr = mgr_ref[0]
        rec = next(iter(mgr.records.values()))
        rec.started_at = time.time() - 112.0
        return ToolResult.success({"step_done": True})

    registry.add(
        ToolDefinition(
            "work__long",
            "长耗时步骤",
            "messages",
            json_binding(schema(Empty), shift_clock_tool),
        )
    )

    calls_seen: list[JsonObject] = []

    def soft_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls_seen.append(body)
        if len(calls_seen) == 1:
            return httpx.Response(200, json=_chat_tool_calls(("t1", "work__long", {})))
        # 第二次请求必须是无工具收尾调用
        assert body.get("tools") == []
        return httpx.Response(
            200, json=answer("chat_completions", "超时前保底交接：已完成阶段1，产物在 notes/part1.md")
        )

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())
    wakes: list[tuple[str, str]] = []

    async def on_wake(
        _s: ConversationScope, _sid: str, _eid: str, etype: str, _t: str, text: str
    ) -> bool:
        wakes.append((etype, text))
        return True

    async with httpx.AsyncClient(transport=httpx.MockTransport(soft_transport)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *args: ModelSession(*args, client=client),
            on_wake=on_wake,
        )
        mgr_ref.append(mgr)
        for tool in subagent_tools(mgr):
            registry.add(tool)
        try:
            res = await registry.execute(
                ctx,
                "subagent__spawn",
                {"title": "优雅超时测试", "task": "长流水线", "timeout_seconds": 120.0},
            )
            assert res.status == "ok" and isinstance(res.data, dict)
            sub_id = str(res.data["subagent_id"])
            await _wait_until(lambda: not mgr.has_active(scope.key))

            rec = mgr.records[sub_id]
            assert rec.state == "timeout"
            assert "notes/part1.md" in rec.report
            assert wakes[-1][0] == "timeout"
            assert "超时前保底交接" in wakes[-1][1]

            # 校验 boundary 记录中的 elapsed_seconds 已在收尾前刷新，不再残留旧值
            detail = mgr.inspect_detail(sub_id)
            assert detail is not None
            entries = detail["entries"]
            assert isinstance(entries, list)
            boundaries = [e for e in entries if isinstance(e, dict) and e.get("kind") == "boundary"]
            assert boundaries
            elapsed_val = boundaries[-1]["elapsed_seconds"]
            assert isinstance(elapsed_val, (int, float))
            assert float(elapsed_val) >= 110.0
        finally:
            await mgr.close()


async def test_mcp_auto_defer_threshold_eager_tools_and_runtime_background_hint(
    tmp_path: Path,
) -> None:
    """验证 MCP 工具超过 defer_threshold 自动按需懒加载、eager_tools 常驻、qq__search_tools 发现与运行态目录注入。"""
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
                    "tools": [_FakeMcpTool(f"tool_{i}") for i in range(15)],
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
    assert manager.statuses["firecrawl"]["deferred_tools"] == 14

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())
    defs = registry.definitions(ctx)
    names = {str(d["name"]) for d in defs}
    assert "mcp__firecrawl__tool_0" in names
    assert "qq__search_tools" in names
    assert "qq__call_tool" in names
    assert "mcp__firecrawl__tool_1" not in names
    assert registry.deferred_mcp_summary(scope) == [("firecrawl", 14)]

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
    """验证 MediaPart 缺省文件名自动推导，以及 engine.py 重复 call_id 拦截、非法 JSON 与中断标志保留。"""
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


async def test_workflow_policy_immediate_cancel_and_queued_resume_closure(tmp_path: Path) -> None:
    """验证工作流独立权限判定、瞬时取消推进 DAG 不挂死，以及排队续跑被策略取消时正确闭合模型轮次。"""
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())

    # 1. 仅开放 subagent__orchestrate 而禁用 subagent__spawn 时，工作流必须正常运行完成
    p1 = tmp_path / "p1"
    p1.mkdir()
    store1 = make_store(p1)
    store1.settings.providers["test"].protocol = "chat_completions"
    store1.settings.providers["test"].stream = False
    store1.settings.groups["a"].policy.categories["subagent"] = True
    store1.settings.groups["a"].policy.tools["subagent__spawn"] = False
    reg1 = ToolRegistry(lambda: store1.settings)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json=answer("chat_completions", "wf ok"))
        )
    ) as client:
        mgr1 = SubagentManager(
            lambda: store1,
            reg1,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        for tool in subagent_tools(mgr1):
            reg1.add(tool)
        try:
            res = await reg1.execute(
                ctx,
                "subagent__orchestrate",
                {"title": "仅编排权限测试", "nodes": [{"key": "n1", "task": "执行任务"}]},
            )
            assert res.status == "ok" and isinstance(res.data, dict)
            wf_id = str(res.data["workflow_id"])
            await _wait_until(lambda: not mgr1.has_active(scope.key))
            assert mgr1.workflows[wf_id].state == "completed"
            assert mgr1.records[mgr1.workflows[wf_id].key_to_id["n1"]].state == "completed"
        finally:
            await mgr1.close()

    # 2. 刚启动（尚未进入 _run 协程体）即被取消时，必须推进下游跳过并收敛工作流，不遗留 task_handle
    p2 = tmp_path / "p2"
    p2.mkdir()
    store2 = make_store(p2)
    store2.settings.providers["test"].protocol = "chat_completions"
    store2.settings.providers["test"].stream = False
    store2.settings.groups["a"].policy.categories["subagent"] = True
    reg2 = ToolRegistry(lambda: store2.settings)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json=answer("chat_completions", "ok"))
        )
    ) as client:
        mgr2 = SubagentManager(
            lambda: store2,
            reg2,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        for tool in subagent_tools(mgr2):
            reg2.add(tool)
        try:
            res = await reg2.execute(
                ctx,
                "subagent__orchestrate",
                {
                    "title": "瞬时取消测试",
                    "nodes": [
                        {"key": "a", "task": "根任务"},
                        {"key": "b", "task": "下游任务", "depends_on": ["a"]},
                    ],
                },
            )
            assert res.status == "ok" and isinstance(res.data, dict)
            wf = mgr2.workflows[str(res.data["workflow_id"])]
            a_rec = mgr2.records[wf.key_to_id["a"]]
            b_rec = mgr2.records[wf.key_to_id["b"]]
            assert await mgr2.cancel(a_rec.id, reason="立刻取消") is True
            assert a_rec.state == "cancelled"
            assert a_rec.task_handle is None
            assert b_rec.state == "skipped"
            assert wf.state == "failed"
        finally:
            await mgr2.close()

    # 3. 排队中的续跑子代理因会话禁用在 _schedule() 被取消时，必须闭合 ModelSession 轮次并允许后续再次续跑
    p3 = tmp_path / "p3"
    p3.mkdir()
    store3 = make_store(p3)
    store3.settings.providers["test"].protocol = "chat_completions"
    store3.settings.providers["test"].stream = False
    store3.settings.groups["a"].policy.categories["subagent"] = True
    store3.settings.groups["a"].policy.categories["messages"] = True
    store3.settings.groups["a"].subagent.max_active = 1
    reg3 = ToolRegistry(lambda: store3.settings)

    hold = asyncio.Event()
    entered = asyncio.Event()

    async def slow_tool(_c: ToolContext, _a: JsonObject) -> ToolResult:
        entered.set()
        await hold.wait()
        return ToolResult.success()

    reg3.add(
        ToolDefinition("work__slow", "慢工具", "messages", json_binding(schema(Empty), slow_tool))
    )

    def transport3(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        has_tool = any(m.get("role") == "tool" for m in body["messages"])
        if not has_tool and "SLOW" in request.content.decode("utf-8"):
            return httpx.Response(200, json=_chat_tool_calls(("c1", "work__slow", {})))
        return httpx.Response(200, json=answer("chat_completions", "done"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport3)) as client:
        mgr3 = SubagentManager(
            lambda: store3,
            reg3,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        for tool in subagent_tools(mgr3):
            reg3.add(tool)
        try:
            r1 = await reg3.execute(ctx, "subagent__spawn", {"title": "fast", "task": "FAST"})
            assert r1.status == "ok" and isinstance(r1.data, dict)
            sid1 = str(r1.data["subagent_id"])
            await _wait_until(lambda: mgr3.records[sid1].state == "completed")

            r2 = await reg3.execute(ctx, "subagent__spawn", {"title": "slow", "task": "SLOW"})
            assert r2.status == "ok"
            await asyncio.wait_for(entered.wait(), timeout=2.0)

            resumed = await mgr3.send_message(sid1, "排队续跑", source="main_agent")
            assert resumed["state"] == "queued"
            # 会话禁用后释放槽位 -> _schedule 必须闭合 sid1 已打开的轮次
            store3.settings.groups["a"].enabled = False
            hold.set()
            await _wait_until(lambda: not mgr3.has_active(scope.key))
            rec1 = mgr3.records[sid1]
            assert rec1.state == "cancelled"
            assert rec1.model is not None
            last_note = rec1.model.note(rec1.model.items[-1])
            assert last_note is not None and last_note.kind == "boundary"

            # 重新启用会话后仍能干净续跑，不会出现未闭合协议错误
            store3.settings.groups["a"].enabled = True
            resumed2 = await mgr3.send_message(sid1, "恢复后续跑", source="main_agent")
            assert resumed2["mode"] == "resumed"
            await _wait_until(lambda: not mgr3.has_active(scope.key))
            assert rec1.state == "completed"
        finally:
            await mgr3.close()


async def test_abort_all_race_and_concurrent_resume_while_workflow_running(
    tmp_path: Path,
) -> None:
    """验证 abort_all 竞态不误启下游节点，以及工作流仍在运行期间续跑失败分支不双唤醒、正确复活下游并最终收敛。"""
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())

    # 1. abort_all 竞态：A 已标记 failed 时，先执行 _on_node_terminal(B) 不得启动仅依赖 B 的 C
    p1 = tmp_path / "r1"
    p1.mkdir()
    store1 = make_store(p1)
    store1.settings.providers["test"].protocol = "chat_completions"
    store1.settings.providers["test"].stream = False
    store1.settings.groups["a"].policy.categories["subagent"] = True
    reg1 = ToolRegistry(lambda: store1.settings)
    launched_keys: list[str] = []

    def transport1(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payload = _extract_task_payload(body)
        launched_keys.append(str(payload.get("节点标识") or ""))
        return httpx.Response(200, json=answer("chat_completions", "ok"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport1)) as client:
        mgr1 = SubagentManager(
            lambda: store1,
            reg1,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        for tool in subagent_tools(mgr1):
            reg1.add(tool)
        try:
            res = await reg1.execute(
                ctx,
                "subagent__orchestrate",
                {
                    "title": "abort_all 竞态测试",
                    "failure_policy": "abort_all",
                    "max_parallel": 2,
                    "nodes": [
                        {"key": "a", "task": "A"},
                        {"key": "b", "task": "B"},
                        {"key": "c", "task": "C", "depends_on": ["b"]},
                    ],
                },
            )
            assert res.status == "ok" and isinstance(res.data, dict)
            wf = mgr1.workflows[str(res.data["workflow_id"])]
            rec_a = mgr1.records[wf.key_to_id["a"]]
            rec_b = mgr1.records[wf.key_to_id["b"]]
            rec_c = mgr1.records[wf.key_to_id["c"]]
            await mgr1.cancel(rec_a.id, trigger_progression=False)
            await mgr1.cancel(rec_b.id, trigger_progression=False)
            rec_a.state = "failed"
            rec_b.state = "completed"
            await mgr1._on_node_terminal(rec_b)
            await asyncio.sleep(0.05)
            assert rec_c.state == "skipped"
            assert "c" not in launched_keys
            assert wf.state == "partial"
        finally:
            await mgr1.close()

    # 2. 工作流仍处于 running（慢分支 d 未结束）期间续跑已失败分支 a，验证复活 b、无早熟收敛与无双次完成唤醒
    p2 = tmp_path / "r2"
    p2.mkdir()
    store2 = make_store(p2)
    store2.settings.providers["test"].protocol = "chat_completions"
    store2.settings.providers["test"].stream = False
    store2.settings.providers["test"].max_retries = 0
    store2.settings.groups["a"].policy.categories["subagent"] = True
    store2.settings.groups["a"].policy.categories["messages"] = True
    reg2 = ToolRegistry(lambda: store2.settings)

    gates: dict[str, asyncio.Event] = {}
    entered: dict[str, asyncio.Event] = {}

    async def hold_branch(_c: ToolContext, args: _GateArg) -> ToolResult:
        entered.setdefault(args.tag, asyncio.Event()).set()
        await gates.setdefault(args.tag, asyncio.Event()).wait()
        return ToolResult.success({"tag": args.tag})

    reg2.add(
        ToolDefinition(
            "work__branch",
            "分支同步",
            "messages",
            model_binding(_GateArg, hold_branch),
            concurrency_safe=True,
        )
    )

    fail_a_once = True

    def transport2(request: httpx.Request) -> httpx.Response:
        nonlocal fail_a_once
        body = json.loads(request.content)
        payload = _extract_task_payload(body)
        key = str(payload.get("节点标识") or "")
        has_tool = any(m.get("role") == "tool" for m in body["messages"])
        if key == "a":
            if fail_a_once:
                fail_a_once = False
                return httpx.Response(500, json={"error": {"message": "a transient fail"}})
            if not has_tool:
                return httpx.Response(
                    200, json=_chat_tool_calls(("a_hold", "work__branch", {"tag": "a_retry"}))
                )
            return httpx.Response(200, json=answer("chat_completions", "a 续跑成功"))
        if key == "d" and not has_tool:
            return httpx.Response(
                200, json=_chat_tool_calls(("d_hold", "work__branch", {"tag": "d"}))
            )
        return httpx.Response(200, json=answer("chat_completions", f"{key} 完成"))

    wakes: list[tuple[str, str]] = []

    async def on_wake(
        _s: ConversationScope, _sid: str, _eid: str, etype: str, title: str, _text: str
    ) -> bool:
        wakes.append((etype, title))
        return True

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport2)) as client:
        mgr2 = SubagentManager(
            lambda: store2,
            reg2,
            session_factory=lambda *args: ModelSession(*args, client=client),
            on_wake=on_wake,
        )
        for tool in subagent_tools(mgr2):
            reg2.add(tool)
        try:
            res = await reg2.execute(
                ctx,
                "subagent__orchestrate",
                {
                    "title": "并发分支交错续跑",
                    "failure_policy": "fail_fast_dependents",
                    "wake_policy": "on_failure_or_complete",
                    "max_parallel": 3,
                    "nodes": [
                        {"key": "a", "task": "分支A"},
                        {"key": "b", "task": "下游B", "depends_on": ["a"]},
                        {"key": "d", "task": "慢分支D"},
                    ],
                },
            )
            assert res.status == "ok" and isinstance(res.data, dict)
            wf = mgr2.workflows[str(res.data["workflow_id"])]
            a_id, b_id, d_id = wf.key_to_id["a"], wf.key_to_id["b"], wf.key_to_id["d"]

            await asyncio.wait_for(entered.setdefault("d", asyncio.Event()).wait(), timeout=2.0)
            await _wait_until(lambda: mgr2.records[b_id].state == "skipped")
            assert wf.state == "running"
            assert any(et == "failed" for et, _ in wakes)

            # 在 d 仍运行时续跑 a -> b 复活为 waiting，工作流保持 running
            resumed = await mgr2.send_message(a_id, "重试分支A", source="main_agent")
            assert resumed["revived_dependents"] == 1
            assert mgr2.records[b_id].state == "waiting"
            await asyncio.wait_for(
                entered.setdefault("a_retry", asyncio.Event()).wait(), timeout=2.0
            )

            # 先让慢分支 d 结束，再让 a 续跑结束 -> b 自动运行 -> 工作流仅触发一次最终完成唤醒
            gates.setdefault("d", asyncio.Event()).set()
            await _wait_until(lambda: mgr2.records[d_id].state == "completed")
            assert wf.state == "running"

            gates.setdefault("a_retry", asyncio.Event()).set()
            await _wait_until(lambda: not mgr2.has_active(scope.key))
            assert wf.state == "completed"
            assert mgr2.records[a_id].state == "completed"
            assert mgr2.records[b_id].state == "completed"
            completed_wakes = [w for w in wakes if w[0] == "completed"]
            assert len(completed_wakes) == 1
        finally:
            await mgr2.close()


async def test_cross_scope_fair_scheduling_clear_scope_and_config_hot_schedule(
    tmp_path: Path,
) -> None:
    """验证全局槽位跨会话公平调度（防饥饿）、clear_scope 立即释放槽位以及 PUT /api/config 扩容立即拉起排队任务。"""
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.runtime.max_active_subagents = 2
    store.settings.groups["a"].policy.categories["subagent"] = True
    store.settings.groups["a"].policy.categories["messages"] = True
    store.settings.groups["b"] = store.settings.groups["a"].model_copy(deep=True)
    reg = ToolRegistry(lambda: store.settings)

    gates: dict[str, asyncio.Event] = {}
    entered: dict[str, asyncio.Event] = {}

    async def gate_tool(_c: ToolContext, args: _GateArg) -> ToolResult:
        entered.setdefault(args.tag, asyncio.Event()).set()
        await gates.setdefault(args.tag, asyncio.Event()).wait()
        return ToolResult.success({"tag": args.tag})

    reg.add(
        ToolDefinition(
            "work__gate",
            "闸门",
            "messages",
            model_binding(_GateArg, gate_tool),
            concurrency_safe=True,
        )
    )

    def transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        has_tool = any(m.get("role") == "tool" for m in body["messages"])
        if not has_tool:
            payload = _extract_task_payload(body)
            tag = str(payload.get("节点标识") or payload.get("任务标题") or "x")
            return httpx.Response(
                200, json=_chat_tool_calls((f"g_{tag}", "work__gate", {"tag": tag}))
            )
        return httpx.Response(200, json=answer("chat_completions", "ok"))

    scope_a = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    scope_b = ConversationScope(bot_id="bot", kind="group", peer_id="b")
    ctx_a = ToolContext(scope=scope_a, turn_id="ta", napcat=Bot())
    ctx_b = ToolContext(scope=scope_b, turn_id="tb", napcat=Bot())

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        mgr = SubagentManager(
            lambda: store,
            reg,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        for tool in subagent_tools(mgr):
            reg.add(tool)
        try:
            ra = await reg.execute(
                ctx_a,
                "subagent__orchestrate",
                {
                    "title": "群A大作业",
                    "max_parallel": 4,
                    "nodes": [
                        {"key": "a1", "task": "a1"},
                        {"key": "a2", "task": "a2"},
                        {"key": "a3", "task": "a3"},
                        {"key": "a4", "task": "a4"},
                    ],
                },
            )
            rb1 = await reg.execute(ctx_b, "subagent__spawn", {"title": "b1", "task": "b1"})
            rb2 = await reg.execute(ctx_b, "subagent__spawn", {"title": "b2", "task": "b2"})
            assert ra.status == "ok" and isinstance(ra.data, dict)
            assert rb1.status == "ok" and isinstance(rb1.data, dict)
            assert rb2.status == "ok" and isinstance(rb2.data, dict)
            wf_a = mgr.workflows[str(ra.data["workflow_id"])]
            b1_id = str(rb1.data["subagent_id"])
            b2_id = str(rb2.data["subagent_id"])

            await asyncio.wait_for(entered.setdefault("a1", asyncio.Event()).wait(), timeout=2.0)
            await asyncio.wait_for(entered.setdefault("a2", asyncio.Event()).wait(), timeout=2.0)
            assert mgr.records[b1_id].state == "queued"

            # a1 完成后：群 A 仍有 1 个在跑（a2），群 B 有 0 个在跑 -> 公平调度必须优先拉起 b1 而非 a3！
            gates.setdefault("a1", asyncio.Event()).set()
            await asyncio.wait_for(entered.setdefault("b1", asyncio.Event()).wait(), timeout=2.0)
            assert mgr.records[b1_id].state == "running"
            assert mgr.records[wf_a.key_to_id["a3"]].state == "queued"

            # 复位群 A（clear_scope）立刻释放 a2 槽位并拉起群 B 排队的 b2
            await mgr.clear_scope(scope_a.key)
            await asyncio.wait_for(entered.setdefault("b2", asyncio.Event()).wait(), timeout=2.0)
            assert mgr.records[b2_id].state == "running"

            gates.setdefault("b1", asyncio.Event()).set()
            gates.setdefault("b2", asyncio.Event()).set()
            await _wait_until(lambda: not mgr.has_active(scope_b.key))
        finally:
            await mgr.close()

    # PUT /api/config 提高全局并发上限后立刻拉起排队任务，同时保留旧版 TOML 注释
    web_dir = tmp_path / "web_cfg"
    web_dir.mkdir()
    (web_dir / "persona.md").write_text("测试人格", encoding="utf-8")
    cfg_path = web_dir / "harness.toml"
    cfg_path.write_text(
        """# 顶部注释保留
[server]
host = "127.0.0.1"
port = 6055

[runtime]
# 运行配置注释保留
concurrent_conversations = 4
max_active_subagents = 1

[providers.test]
protocol = "chat_completions"
base_url = "https://example.invalid/v1"
api_key = "k"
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


async def test_standalone_revival_trim_protection_responses_soft_timeout_and_security_guards(
    tmp_path: Path,
) -> None:
    """验证独立依赖复活、_trim 前置保护、续跑防陈旧报告泄漏、Responses 软超时收尾边界及安全/引擎不变量。"""
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t1", napcat=Bot())

    # 1. 独立 depends_on 失败后续跑复活 + _trim 不得回收等待中子代理的前置记录
    p1 = tmp_path / "s1"
    p1.mkdir()
    store1 = make_store(p1)
    store1.settings.providers["test"].protocol = "chat_completions"
    store1.settings.providers["test"].stream = False
    store1.settings.providers["test"].max_retries = 0
    store1.settings.groups["a"].policy.categories["subagent"] = True
    store1.settings.groups["a"].policy.categories["messages"] = True
    reg1 = ToolRegistry(lambda: store1.settings)

    q_hold = asyncio.Event()
    q_ent = asyncio.Event()

    async def qslow(_c: ToolContext, _a: JsonObject) -> ToolResult:
        q_ent.set()
        await q_hold.wait()
        return ToolResult.success()

    reg1.add(
        ToolDefinition("work__qslow", "慢任务", "messages", json_binding(schema(Empty), qslow))
    )

    fail_p_once = True

    def transport1(request: httpx.Request) -> httpx.Response:
        nonlocal fail_p_once
        body = json.loads(request.content)
        txt = request.content.decode("utf-8")
        has_tool = any(m.get("role") == "tool" for m in body["messages"])
        if "P_FAIL" in txt and fail_p_once:
            fail_p_once = False
            return httpx.Response(500, json={"error": {"message": "p fail"}})
        if "Q_SLOW" in txt and not has_tool:
            return httpx.Response(200, json=_chat_tool_calls(("q1", "work__qslow", {})))
        return httpx.Response(200, json=answer("chat_completions", "ok"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport1)) as client:
        mgr1 = SubagentManager(
            lambda: store1,
            reg1,
            session_factory=lambda *args: ModelSession(*args, client=client),
            max_retained=3,
        )
        for tool in subagent_tools(mgr1):
            reg1.add(tool)
        try:
            # 1a. 独立依赖链复活
            p_res = await reg1.execute(ctx, "subagent__spawn", {"title": "P", "task": "P_FAIL"})
            assert p_res.status == "ok" and isinstance(p_res.data, dict)
            p_id = str(p_res.data["subagent_id"])
            c_res = await reg1.execute(
                ctx,
                "subagent__spawn",
                {"title": "C", "task": "C_AFTER", "depends_on": [p_id]},
            )
            assert c_res.status == "ok" and isinstance(c_res.data, dict)
            c_id = str(c_res.data["subagent_id"])
            await _wait_until(lambda: not mgr1.has_active(scope.key))
            assert mgr1.records[p_id].state == "failed"
            assert mgr1.records[c_id].state == "skipped"

            resumed = await reg1.execute(
                ctx, "subagent__send", {"subagent_id": p_id, "message": "重试P"}
            )
            assert resumed.status == "ok" and isinstance(resumed.data, dict)
            assert resumed.data["revived_dependents"] == 1
            await _wait_until(lambda: not mgr1.has_active(scope.key))
            assert mgr1.records[p_id].state == "completed"
            assert mgr1.records[c_id].state == "completed"

            # 1b. _trim 保护等待中独立子代理的已完成前置
            rp = await reg1.execute(ctx, "subagent__spawn", {"title": "Pre", "task": "PRE"})
            assert rp.status == "ok" and isinstance(rp.data, dict)
            pre_id = str(rp.data["subagent_id"])
            await _wait_until(lambda: mgr1.records[pre_id].state == "completed")

            rq = await reg1.execute(ctx, "subagent__spawn", {"title": "Q", "task": "Q_SLOW"})
            assert rq.status == "ok" and isinstance(rq.data, dict)
            q_id = str(rq.data["subagent_id"])
            await asyncio.wait_for(q_ent.wait(), timeout=2.0)

            rc = await reg1.execute(
                ctx,
                "subagent__spawn",
                {"title": "Join", "task": "JOIN", "depends_on": [pre_id, q_id]},
            )
            assert rc.status == "ok" and isinstance(rc.data, dict)
            join_id = str(rc.data["subagent_id"])
            # 生成额外完成任务触发 _trim（max_retained=3）
            await reg1.execute(ctx, "subagent__spawn", {"title": "F1", "task": "F1"})
            await reg1.execute(ctx, "subagent__spawn", {"title": "F2", "task": "F2"})
            await _wait_until(lambda: pre_id in mgr1.records)
            q_hold.set()
            await _wait_until(lambda: not mgr1.has_active(scope.key))
            assert mgr1.records[join_id].state == "completed"
        finally:
            await mgr1.close()

    # 2. Responses 协议软超时：模型在 tools=[] 下仍返回 function_call 无正文 -> 诚实报错、闭合协议且可正常续跑；
    #    同时验证续跑失败不泄漏上一轮陈旧 report
    p2 = tmp_path / "s2"
    p2.mkdir()
    store2 = make_store(p2)
    store2.settings.providers["test"].protocol = "responses"
    store2.settings.providers["test"].stream = False
    store2.settings.providers["test"].max_retries = 0
    store2.settings.groups["a"].policy.categories["subagent"] = True
    store2.settings.groups["a"].policy.categories["messages"] = True
    reg2 = ToolRegistry(lambda: store2.settings)
    mgr2_ref: list[SubagentManager] = []

    async def shift_clock(_c: ToolContext, _a: JsonObject) -> ToolResult:
        rec = next(iter(mgr2_ref[0].records.values()))
        rec.started_at = time.time() - 115.0
        return ToolResult.success({"ok": True})

    reg2.add(
        ToolDefinition("work__tick", "计时", "messages", json_binding(schema(Empty), shift_clock))
    )

    resp_step = 0

    def responses_transport(_request: httpx.Request) -> httpx.Response:
        nonlocal resp_step
        resp_step += 1
        if resp_step == 1:
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "fc_1",
                            "name": "work__tick",
                            "arguments": "{}",
                        }
                    ],
                },
            )
        if resp_step == 2:
            # 软收尾阶段（tools=[]）模型幻觉返回了一个未执行的 function_call 且无正文
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "fc_ghost",
                            "name": "work__tick",
                            "arguments": "{}",
                        }
                    ],
                },
            )
        if resp_step == 3:
            # 续跑成功
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "TURN2_REPORT_ONLY"}],
                        }
                    ],
                },
            )
        # 第三轮续跑直接失败 -> 不得把 TURN2_REPORT_ONLY 当成本轮收尾汇报
        return httpx.Response(500, json={"error": {"message": "turn3 crash"}})

    wakes2: list[tuple[str, str]] = []

    async def on_wake2(
        _s: ConversationScope, _sid: str, _eid: str, etype: str, _t: str, text: str
    ) -> bool:
        wakes2.append((etype, text))
        return True

    async with httpx.AsyncClient(transport=httpx.MockTransport(responses_transport)) as client:
        mgr2 = SubagentManager(
            lambda: store2,
            reg2,
            session_factory=lambda *args: ModelSession(*args, client=client),
            on_wake=on_wake2,
        )
        mgr2_ref.append(mgr2)
        for tool in subagent_tools(mgr2):
            reg2.add(tool)
        try:
            r = await reg2.execute(
                ctx,
                "subagent__spawn",
                {"title": "Responses软超时", "task": "测试", "timeout_seconds": 120.0},
            )
            assert r.status == "ok" and isinstance(r.data, dict)
            sid = str(r.data["subagent_id"])
            await _wait_until(lambda: not mgr2.has_active(scope.key))
            rec = mgr2.records[sid]
            assert rec.state == "timeout"
            assert rec.report == ""
            assert "未返回正文" in rec.error

            # 即使软收尾阶段模型幻觉了 function_call，协议已闭合，续跑必须成功
            res2 = await reg2.execute(
                ctx, "subagent__send", {"subagent_id": sid, "message": "继续收尾"}
            )
            assert res2.status == "ok"
            await _wait_until(lambda: not mgr2.has_active(scope.key))
            assert rec.state == "completed"
            assert rec.report == "TURN2_REPORT_ONLY"

            # 第三轮失败时不得携带第二轮陈旧报告
            res3 = await reg2.execute(
                ctx, "subagent__send", {"subagent_id": sid, "message": "再查一步"}
            )
            assert res3.status == "ok"
            await _wait_until(lambda: not mgr2.has_active(scope.key))
            assert rec.state == "failed"
            assert rec.report == ""
            assert "TURN2_REPORT_ONLY" not in wakes2[-1][1]
        finally:
            await mgr2.close()

    # 3. 安全、配置继承、黑板脱敏、MCP 去重计数与引擎不变量
    store1.settings.groups["a"].model.reasoning_effort = "high"
    store1.settings.groups["a"].subagent.model = ModelChoice(
        provider="", name="", reasoning_effort="low"
    )
    ep_inherit = store1.settings.subagent_endpoint(scope)
    assert ep_inherit is not None and ep_inherit.reasoning_effort == "high"
    ep_override = store1.settings.subagent_endpoint(scope, reasoning_effort="low")
    assert ep_override is not None and ep_override.reasoning_effort == "low"

    for bad_path in ("../../config/harness.toml", "/etc/passwd", "a\\b.txt", "C:foo.txt"):
        with pytest.raises(ValidationError):
            ArtifactInput.model_validate({"path": bad_path})
    ok_art = ArtifactInput.model_validate({"path": "notes/ok.pdf"})
    assert ok_art.path == "notes/ok.pdf"

    art_pub = ArtifactRef(
        path="notes/a.png",
        generated_id="",
        kind="image",
        description="含 data:image/png;base64,SECRET_ART_DATA",
        producer_id="s1",
        producer_title="t",
        created_at=1.0,
    ).public()
    assert "SECRET_ART_DATA" not in json.dumps(art_pub)
    cp_pub = ProgressCheckpoint(
        stage="阶段",
        percent=50,
        summary="base64://SECRET_CP_BLOB",
        next_step="下一步",
        at=1.0,
    ).public()
    assert "SECRET_CP_BLOB" not in json.dumps(cp_pub)

    # reviewer 角色同样屏蔽 qq__save_media_to_workspace
    from qq_agent_harness.subagent import _build_profile_filter

    rev_filter = _build_profile_filter("reviewer", ())
    save_tool = ToolDefinition(
        "qq__save_media_to_workspace",
        "保存媒体",
        "messages",
        json_binding(schema(Empty), qslow),
    )
    assert rev_filter(save_tool) is False

    # engine.py：同批重复 call_id 不得并发绕过幂等检查，且自定义 local_tools 不依赖 "board__" 前缀
    reg_eng = ToolRegistry(lambda: store1.settings)
    seen_calls: list[JsonObject] = []

    async def read_once(_c: ToolContext, args: _GateArg) -> ToolResult:
        seen_calls.append({"tag": args.tag})
        return ToolResult.success({"tag": args.tag})

    reg_eng.add(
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
        registry=reg_eng,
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
