"""Round 2 架构重构与缺陷闭环测试：
1. 纠偏入队不误刷新 last_activity_at（单子代理与工作流广播）
2. 步骤内非并发顺序工具调用的纠偏让出与安全闭合
3. 子代理模型重试结构化日志、consecutive_retries / last_request_error 追踪与唤醒可见性
4. workspace__exec 实时输出观测（含脱敏）、主会话前景防饿死优先级与 SUBAGENT_SCRATCH / CPU 预算隔离
5. 服务商端点级共享 429 冷却、请求优先级并发控制与闲时压缩背压/重试封顶
6. qq_agent_harness.subagent 子包模块化与完整向后兼容导出
7. 控制台 Web API 工作流详情/广播纠偏与子代理实时命令/重试字段契约
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_harness_core import Empty, FakeHub, make_store
from test_napcat import Bot
from test_provider_context import answer
from test_runtime_sessions import message, wake

from qq_agent_harness.contracts import (
    ConversationScope,
    JsonObject,
    Model,
    ToolContext,
    ToolDefinition,
    ToolResult,
    json_binding,
    model_binding,
    schema,
)
from qq_agent_harness.diagnostics import DiagnosticFormatter
from qq_agent_harness.engine import ExecutionHooks, LoopGuard, execute_tool_calls
from qq_agent_harness.providers import (
    IDLE_COMPACTION_MAX_RETRIES,
    ModelSession,
    ProviderCoordinator,
    ToolCall,
)
from qq_agent_harness.registry import ToolRegistry
from qq_agent_harness.runtime import AgentRuntime
from qq_agent_harness.settings import (
    IdleCompactionSettings,
    ModelChoice,
    ModelEndpoint,
    ProviderSettings,
    WorkspaceSettings,
)
from qq_agent_harness.subagent import (
    CATEGORY_LABELS,
    MAX_MAX_STEPS,
    MAX_TIMEOUT_SECONDS,
    MIN_MAX_STEPS,
    MIN_TIMEOUT_SECONDS,
    PROFILE_SPECS,
    SUBAGENT_SYSTEM_PREFIX,
    OrchestrateWorkflowInput,
    SpawnSubagentInput,
    SubagentBusyError,
    SubagentManager,
    SubagentNotFound,
    SubagentRecord,
    WorkflowRecord,
    _build_profile_filter,
    _topological_order,
)
from qq_agent_harness.subagent import (
    build_tools as subagent_tools,
)
from qq_agent_harness.web import create_app
from qq_agent_harness.workspace import ExecuteRequest, WorkspaceService
from qq_agent_harness.workspace import build_tools as workspace_tools
from qq_agent_harness.workspace.executor import RunningProcess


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


async def _wait_until(predicate, *, timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError("等待条件超时")
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------
# 1. Steer enqueue must NOT refresh last_activity_at
# ---------------------------------------------------------------------------


async def test_steer_enqueue_does_not_reset_last_activity_or_defeat_stall_watchdog(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    registry = ToolRegistry(lambda: store.settings)

    stuck_entered = asyncio.Event()
    release_stuck = asyncio.Event()

    async def stuck_tool(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        stuck_entered.set()
        await release_stuck.wait()
        return ToolResult.success({"done": True})

    registry.add(
        ToolDefinition("work__stuck", "阻塞工具", "messages", json_binding(schema(Empty), stuck_tool))
    )

    step = 0

    def transport(_request: httpx.Request) -> httpx.Response:
        nonlocal step
        step += 1
        if step == 1:
            return httpx.Response(200, json=_chat_tool_calls(("c1", "work__stuck", {})))
        return httpx.Response(200, json=answer("chat_completions", "已完成"))

    wakes: list[tuple[str, str]] = []

    async def on_wake(_s, _sid, _eid, etype: str, _title: str, text: str) -> bool:
        wakes.append((etype, text))
        return True

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t-1", napcat=Bot())

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *args: ModelSession(*args, client=client),
            on_wake=on_wake,
            stall_notice_seconds=0.12,
            watchdog_poll_seconds=0.03,
        )
        try:
            rec = mgr.spawn(ctx, SpawnSubagentInput(task="测试卡死告警", title="卡死检测"))
            await asyncio.wait_for(stuck_entered.wait(), 2.0)

            # 模拟已经静默 60 秒
            aged = time.time() - 60.0
            rec.last_activity_at = aged
            rec.last_stall_notice_at = aged

            # 向运行中的子代理写入纠偏指令，绝不能刷新 last_activity_at
            await mgr.send_message(rec.id, "加快进度", source="main_agent")
            assert rec.last_activity_at == aged
            assert rec.idle_seconds() >= 59.0
            assert len(rec.inbox) == 1

            # 看门狗仍然能够正常触发 stall_warning
            await _wait_until(lambda: any(et == "stall_warning" for et, _ in wakes), timeout=2.0)

            # 解除阻塞后，子代理真正消费 inbox 才刷新 last_activity_at
            release_stuck.set()
            await _wait_until(lambda: not mgr.has_active(scope.key))
            assert rec.last_activity_at > aged
            assert rec.state == "completed"
        finally:
            await mgr.close()


async def test_workflow_broadcast_steer_does_not_refresh_last_activity_at(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    registry = ToolRegistry(lambda: store.settings)

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        entered.set()
        await release.wait()
        return ToolResult.success({"ok": True})

    registry.add(
        ToolDefinition("work__slow", "慢工具", "messages", json_binding(schema(Empty), slow))
    )

    calls = 0

    def transport(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, json=_chat_tool_calls(("c1", "work__slow", {})))
        return httpx.Response(200, json=answer("chat_completions", "节点完成"))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t-wf", napcat=Bot())

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        try:
            wf = mgr.orchestrate(
                ctx,
                OrchestrateWorkflowInput.model_validate(
                    {
                        "title": "广播不刷新测试",
                        "nodes": [
                            {"key": "a", "task": "先执行"},
                            {"key": "b", "task": "后执行", "depends_on": ["a"]},
                        ],
                    }
                ),
            )
            node_a = mgr.records[wf.key_to_id["a"]]
            node_b = mgr.records[wf.key_to_id["b"]]
            await asyncio.wait_for(entered.wait(), 2.0)

            old_a = time.time() - 120.0
            old_b = time.time() - 120.0
            node_a.last_activity_at = old_a
            node_b.last_activity_at = old_b

            await mgr.broadcast_workflow_steer(wf.id, "统一收敛", source="operator")
            assert node_a.last_activity_at == old_a
            assert node_b.last_activity_at == old_b
            assert len(node_a.inbox) == 1 and len(node_b.inbox) == 1

            release.set()
            await _wait_until(lambda: not wf.active)
            assert wf.state == "completed"
        finally:
            await mgr.close()


# ---------------------------------------------------------------------------
# 2. Mid-step steer yield across sequential non-concurrent tool calls
# ---------------------------------------------------------------------------


class _LabelArg(Model):
    label: str


async def test_execute_tool_calls_yields_between_sequential_calls_and_respects_cancel(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    registry = ToolRegistry(lambda: store.settings)
    ran: list[str] = []
    should_yield = False

    async def exclusive(_ctx: ToolContext, args: _LabelArg) -> ToolResult:
        nonlocal should_yield
        ran.append(args.label)
        if args.label == "first":
            should_yield = True
        return ToolResult.success({"ran": args.label})

    async def readonly(_ctx: ToolContext, args: _LabelArg) -> ToolResult:
        nonlocal should_yield
        ran.append(args.label)
        should_yield = True
        return ToolResult.success({"read": args.label})

    registry.add(
        ToolDefinition("work__ex", "独占", "messages", model_binding(_LabelArg, exclusive))
    )
    registry.add(
        ToolDefinition(
            "work__ro",
            "只读",
            "messages",
            model_binding(_LabelArg, readonly),
            concurrency_safe=True,
        )
    )

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t-yield", napcat=Bot())

    # 2A: 顺序独占调用中途触发 should_yield，未开始调用闭合为 cancelled
    recorded: list[tuple[str, ToolResult]] = []
    guard = LoopGuard(reminder_thresholds=(3,), block_threshold=5, block_errors_only=False)
    hooks = ExecutionHooks(
        is_cancelled=lambda: False,
        on_result=lambda call, res, _ms: (recorded.append((call.id, res)), None)[1],
        should_yield=lambda: should_yield,
    )
    calls = [
        ToolCall("c1", "work__ex", {"label": "first"}),
        ToolCall("c2", "work__ex", {"label": "second"}),
        ToolCall("c3", "work__ex", {"label": "third"}),
    ]
    await execute_tool_calls(calls, registry=registry, context=ctx, loop_guard=guard, hooks=hooks)
    assert ran == ["first"]
    assert [cid for cid, _ in recorded] == ["c1", "c2", "c3"]
    assert recorded[0][1].status == "ok"
    assert recorded[1][1].status == "cancelled"
    assert "收到新纠偏指令" in recorded[1][1].message
    assert recorded[2][1].status == "cancelled"

    # 2B: 并行只读批次结束后触发 should_yield，紧随其后的独占调用不启动
    ran.clear()
    recorded.clear()
    should_yield = False
    calls2 = [
        ToolCall("r1", "work__ro", {"label": "r1"}),
        ToolCall("r2", "work__ro", {"label": "r2"}),
        ToolCall("e3", "work__ex", {"label": "e3"}),
    ]
    await execute_tool_calls(calls2, registry=registry, context=ctx, loop_guard=guard, hooks=hooks)
    assert sorted(ran) == ["r1", "r2"]
    assert recorded[2][0] == "e3" and recorded[2][1].status == "cancelled"

    # 2C: cancel 优先级高于 should_yield（raise_on_cancel=True 时仍抛 CancelledError）
    should_yield = True
    cancel_hooks = ExecutionHooks(
        is_cancelled=lambda: True,
        on_result=lambda _c, _r, _ms: None,
        should_yield=lambda: True,
        raise_on_cancel=True,
    )
    with pytest.raises(asyncio.CancelledError):
        await execute_tool_calls(
            [ToolCall("x1", "work__ex", {"label": "x1"})],
            registry=registry,
            context=ctx,
            loop_guard=guard,
            hooks=cancel_hooks,
        )


async def test_subagent_mid_step_steer_preempts_remaining_sequential_tools(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    registry = ToolRegistry(lambda: store.settings)

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    executed_labels: list[str] = []

    async def heavy(_ctx: ToolContext, args: _LabelArg) -> ToolResult:
        executed_labels.append(args.label)
        if args.label == "heavy_1":
            first_started.set()
            await release_first.wait()
        return ToolResult.success({"label": args.label})

    registry.add(
        ToolDefinition("work__heavy", "耗时独占", "messages", model_binding(_LabelArg, heavy))
    )

    seen_bodies: list[JsonObject] = []

    def transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            return httpx.Response(
                200,
                json=_chat_tool_calls(
                    ("call-1", "work__heavy", {"label": "heavy_1"}),
                    ("call-2", "work__heavy", {"label": "heavy_2"}),
                    ("call-3", "work__heavy", {"label": "heavy_3"}),
                ),
            )
        return httpx.Response(200, json=answer("chat_completions", "已按最新纠偏立即响应"))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t-preempt", napcat=Bot())

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        try:
            rec = mgr.spawn(ctx, SpawnSubagentInput(task="执行三步重操作", title="顺序抢占测试"))
            await asyncio.wait_for(first_started.wait(), 2.0)

            await mgr.send_message(rec.id, "停止后续步骤，立刻改查目录 B", source="main_agent")
            release_first.set()
            await _wait_until(lambda: not mgr.has_active(scope.key))

            # heavy_2 与 heavy_3 绝未启动
            assert executed_labels == ["heavy_1"]
            assert rec.state == "completed"
            assert rec.report == "已按最新纠偏立即响应"
            assert rec.last_tool == "work__heavy"

            # 第 2 步请求体中，3 个 tool_call ID 全部合法闭合，且紧跟实时纠偏指令
            assert len(seen_bodies) == 2
            msgs = seen_bodies[1]["messages"]
            assert isinstance(msgs, list)
            tool_msgs = [m for m in msgs if isinstance(m, dict) and m.get("role") == "tool"]
            assert [m["tool_call_id"] for m in tool_msgs] == ["call-1", "call-2", "call-3"]
            assert json.loads(str(tool_msgs[0]["content"]))["status"] == "ok"
            c2_payload = json.loads(str(tool_msgs[1]["content"]))
            c3_payload = json.loads(str(tool_msgs[2]["content"]))
            assert c2_payload["status"] == "cancelled" and "收到新纠偏指令" in c2_payload["message"]
            assert c3_payload["status"] == "cancelled" and "收到新纠偏指令" in c3_payload["message"]
            assert "停止后续步骤，立刻改查目录 B" in json.dumps(msgs, ensure_ascii=False)
        finally:
            await mgr.close()


# ---------------------------------------------------------------------------
# 3. Subagent model retry/error observability (logs, summary, action_summary, wakeup)
# ---------------------------------------------------------------------------


async def test_subagent_retry_logging_and_observability_across_attempt_and_recovery(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.providers["test"].max_retries = 3
    store.settings.groups["a"].policy.categories["subagent"] = True
    registry = ToolRegistry(lambda: store.settings)

    attempt2_started = asyncio.Event()
    release_attempt2 = asyncio.Event()
    calls = 0

    async def transport(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "0.02"},
                json={"error": {"message": "SECRET_UPSTREAM_BODY", "code": "rate_limit_exceeded"}},
            )
        if calls == 2:
            attempt2_started.set()
            await release_attempt2.wait()
            return httpx.Response(200, json=answer("chat_completions", "重试后恢复完成"))
        return httpx.Response(200, json=answer("chat_completions", "ok"))

    wakes: list[tuple[str, str]] = []

    async def on_wake(_s, _sid, _eid, etype: str, _title: str, text: str) -> bool:
        wakes.append((etype, text))
        return True

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t-retry", napcat=Bot())
    caplog.set_level(logging.INFO, logger="qq_agent_harness.subagent")

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *args: ModelSession(*args, client=client),
            on_wake=on_wake,
            stall_notice_seconds=0.1,
            watchdog_poll_seconds=0.03,
        )
        try:
            wf = mgr.orchestrate(
                ctx,
                OrchestrateWorkflowInput.model_validate(
                    {
                        "title": "重试可观测工作流",
                        "nodes": [{"key": "n1", "task": "触发一次 429 重试", "profile": "researcher"}],
                    }
                ),
            )
            rec = mgr.records[wf.key_to_id["n1"]]
            await asyncio.wait_for(attempt2_started.wait(), 3.0)

            # attempt 已将 state 翻回 running，但 retry_count / consecutive_retries / last_request_error 必须仍清晰可见
            assert rec.state == "running"
            assert rec.retry_count == 1
            assert rec.consecutive_retries == 1
            assert "429" in rec.last_request_error

            summary = rec.summary()
            assert summary["retry_count"] == 1
            assert summary["consecutive_retries"] == 1
            assert "429" in str(summary["last_request_error"])

            act = mgr.action_summary(scope)
            assert len(act) == 1 and isinstance(act[0], dict)
            assert act[0]["retry_count"] == 1
            assert act[0]["consecutive_retries"] == 1
            assert "429" in str(act[0]["last_request_error"])

            # 等待停滞巡检触发，确认唤醒文本暴露重试次数与最近错误
            await _wait_until(lambda: any(et == "stall_warning" for et, _ in wakes), timeout=2.5)
            stall_text = next(txt for et, txt in wakes if et == "stall_warning")
            assert "模型重试：累计 1 次" in stall_text
            assert "当前连续重试 1 次" in stall_text
            assert "429" in stall_text

            release_attempt2.set()
            await _wait_until(lambda: not wf.active)
            assert rec.state == "completed"
            assert rec.retry_count == 1
            assert rec.consecutive_retries == 0
            assert "429" in rec.last_request_error

            # 验证容器结构化日志字段完整且不含上游原文泄露
            formatter = DiagnosticFormatter()
            model_logs = [
                json.loads(formatter.format(entry))
                for entry in caplog.records
                if entry.getMessage().startswith("model_request_")
            ]
            assert [item["message"] for item in model_logs] == [
                "model_request_retry",
                "model_request_attempt",
                "model_request_recovered",
            ]
            retry_log = model_logs[0]
            assert retry_log["subagent_id"] == rec.id
            assert retry_log["workflow_id"] == wf.id
            assert retry_log["scope_key"] == scope.key
            assert retry_log["request_kind"] == "subagent"
            assert retry_log["http_status"] == 429
            assert retry_log["error_type"] == "rate_limit_exceeded"
            assert retry_log["retry"] == 1
            assert retry_log["max_retries"] == 3
            assert retry_log["attempt"] == 2
            assert retry_log["delay_seconds"] == pytest.approx(0.02)
            assert "SECRET_UPSTREAM_BODY" not in json.dumps(model_logs)
        finally:
            await mgr.close()


# ---------------------------------------------------------------------------
# 4. Live workspace__exec observability, main-session priority, & scratch isolation
# ---------------------------------------------------------------------------


async def test_workspace_live_exec_inspection_scrubbed_in_subagent_inspect_and_wakeup(
    tmp_path: Path,
) -> None:
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.workspace = WorkspaceSettings(enabled=True, root=str(ws_dir), command_timeout=15)
    store.settings.groups["a"].policy.categories["workspace"] = True
    store.settings.groups["a"].policy.categories["subagent"] = True

    output_emitted = asyncio.Event()
    release_proc = asyncio.Event()

    class StreamingProc:
        def __init__(self) -> None:
            self.stopped = asyncio.Event()

        def output(self) -> AsyncIterator[bytes]:
            async def _gen() -> AsyncIterator[bytes]:
                yield "进度：已完成 42% 中文日志\n".encode()
                yield b"payload=base64://SENSITIVE_INLINE_TOKEN_99999\n"
                output_emitted.set()
                await asyncio.wait(
                    {
                        asyncio.create_task(release_proc.wait()),
                        asyncio.create_task(self.stopped.wait()),
                    },
                    return_when=asyncio.FIRST_COMPLETED,
                )
                yield b"done\n"

            return _gen()

        async def wait(self) -> int:
            await asyncio.wait(
                {
                    asyncio.create_task(release_proc.wait()),
                    asyncio.create_task(self.stopped.wait()),
                },
                return_when=asyncio.FIRST_COMPLETED,
            )
            return 0

        async def terminate(self) -> None:
            self.stopped.set()

    class StreamingSpawner:
        async def spawn(self, command: str, cwd: Path, env: dict[str, str]) -> RunningProcess:
            _ = (command, cwd, env)
            return StreamingProc()

    ws_service = WorkspaceService(lambda: store.settings.workspace, spawner=StreamingSpawner())
    registry = ToolRegistry(lambda: store.settings)
    for t in workspace_tools(ws_service):
        registry.add(t)

    step = 0

    def transport(_request: httpx.Request) -> httpx.Response:
        nonlocal step
        step += 1
        if step == 1:
            return httpx.Response(
                200,
                json=_chat_tool_calls(
                    ("ex-1", "workspace__exec", {"command": "python transcribe.py --lang zh"})
                ),
            )
        return httpx.Response(200, json=answer("chat_completions", "转写已完成"))

    wakes: list[tuple[str, str]] = []

    async def on_wake(_s, _sid, _eid, etype: str, _title: str, text: str) -> bool:
        wakes.append((etype, text))
        return True

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t-live", napcat=Bot())

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *args: ModelSession(*args, client=client),
            on_wake=on_wake,
            workspace_inspector=ws_service,
            stall_notice_seconds=0.1,
            watchdog_poll_seconds=0.03,
        )
        for t in subagent_tools(mgr):
            registry.add(t)
        try:
            rec = mgr.spawn(ctx, SpawnSubagentInput(task="运行长命令", title="实时观测"))
            await asyncio.wait_for(output_emitted.wait(), 3.0)
            await asyncio.sleep(0.02)

            # 1. WorkspaceService.inspect_active 直接可读
            active = ws_service.inspect_active(rec.id)
            assert len(active) == 1
            assert active[0]["state"] == "running"
            assert "transcribe.py" in str(active[0]["command_preview"])
            assert "已完成 42%" in str(active[0]["output_tail"])

            # 2. subagent__inspect 与 inspect_detail 均暴露脱敏后的 live_execution
            insp = await registry.execute(ctx, "subagent__inspect", {"subagent_id": rec.id})
            assert insp.status == "ok" and isinstance(insp.data, dict)
            live = insp.data.get("live_execution")
            assert isinstance(live, dict)
            assert "transcribe.py" in str(live["command_preview"])
            assert "已完成 42%" in str(live["output_tail"])
            assert "SENSITIVE_INLINE_TOKEN_99999" not in json.dumps(insp.data)
            assert "base64://[内嵌数据已省略]" in str(live["output_tail"])

            detail = mgr.inspect_detail(rec.id)
            assert detail is not None and isinstance(detail.get("live_execution"), dict)
            assert "SENSITIVE_INLINE_TOKEN_99999" not in json.dumps(detail)

            # 3. 停滞巡检唤醒中也包含实时命令预览与输出尾部
            await _wait_until(lambda: any(et == "stall_warning" for et, _ in wakes), timeout=2.5)
            stall_text = next(txt for et, txt in wakes if et == "stall_warning")
            assert "transcribe.py" in stall_text
            assert "已完成 42%" in stall_text
            assert "SENSITIVE_INLINE_TOKEN_99999" not in stall_text

            release_proc.set()
            await _wait_until(lambda: not mgr.has_active(scope.key))
            assert ws_service.inspect_active(rec.id) == []
            final_detail = mgr.inspect_detail(rec.id)
            assert final_detail is not None and final_detail["live_execution"] is None
        finally:
            await mgr.close()
            await ws_service.close()


async def test_workspace_main_session_priority_queue_and_starvation_protection(
    tmp_path: Path,
) -> None:
    # 场景 A: concurrent_executions=1 -> 前景主会话 (priority=0) 严格插队到排队子代理 (priority=1) 之前
    order_a: list[str] = []
    gates_a: dict[str, asyncio.Event] = {}
    started_a: dict[str, asyncio.Event] = {}

    class GateProc:
        def __init__(self, cmd: str, gates: dict[str, asyncio.Event]) -> None:
            self.cmd = cmd
            self.gates = gates
            self.stopped = asyncio.Event()

        def output(self) -> AsyncIterator[bytes]:
            async def _gen() -> AsyncIterator[bytes]:
                yield self.cmd.encode()

            return _gen()

        async def wait(self) -> int:
            gate = self.gates.setdefault(self.cmd, asyncio.Event())
            await asyncio.wait(
                {asyncio.create_task(gate.wait()), asyncio.create_task(self.stopped.wait())},
                return_when=asyncio.FIRST_COMPLETED,
            )
            return 0

        async def terminate(self) -> None:
            self.stopped.set()

    class OrderSpawner:
        def __init__(
            self,
            order: list[str],
            gates: dict[str, asyncio.Event],
            started: dict[str, asyncio.Event],
        ) -> None:
            self.order = order
            self.gates = gates
            self.started = started

        async def spawn(self, command: str, cwd: Path, env: dict[str, str]) -> RunningProcess:
            _ = (cwd, env)
            self.order.append(command)
            self.started.setdefault(command, asyncio.Event()).set()
            return GateProc(command, self.gates)

    ws1_dir = tmp_path / "ws1"
    ws1_dir.mkdir()
    settings1 = WorkspaceSettings(enabled=True, root=str(ws1_dir), concurrent_executions=1)
    svc1 = WorkspaceService(lambda: settings1, spawner=OrderSpawner(order_a, gates_a, started_a))

    t_sub1 = asyncio.create_task(
        svc1.execute(ExecuteRequest(command="sub1", owner="s1", priority=1))
    )
    await asyncio.wait_for(started_a.setdefault("sub1", asyncio.Event()).wait(), 2.0)

    t_sub2 = asyncio.create_task(
        svc1.execute(ExecuteRequest(command="sub2", owner="s2", priority=1))
    )
    t_sub3 = asyncio.create_task(
        svc1.execute(ExecuteRequest(command="sub3", owner="s3", priority=1))
    )
    await _wait_until(lambda: len(svc1.waiting) == 2)

    t_main = asyncio.create_task(
        svc1.execute(ExecuteRequest(command="main_cmd", owner="m1", priority=0))
    )
    await _wait_until(lambda: len(svc1.waiting) == 3)

    # 取消一个排队子代理不应破坏优先队列
    await svc1.cancel("s3")
    assert (await t_sub3)["status"] == "cancelled"

    # 放行 sub1 后，main_cmd 必须抢在 sub2 前面执行
    gates_a.setdefault("sub1", asyncio.Event()).set()
    await asyncio.wait_for(started_a.setdefault("main_cmd", asyncio.Event()).wait(), 2.0)
    assert order_a == ["sub1", "main_cmd"]
    gates_a.setdefault("main_cmd", asyncio.Event()).set()
    gates_a.setdefault("sub2", asyncio.Event()).set()
    await asyncio.gather(t_sub1, t_main, t_sub2)
    assert order_a == ["sub1", "main_cmd", "sub2"]
    assert not svc1.is_busy and not svc1.waiting

    # 场景 B: concurrent_executions=2 被 2 个长耗时子代理占满时，主会话交互命令立刻获分配前景槽位，不被饿死
    order_b: list[str] = []
    gates_b: dict[str, asyncio.Event] = {}
    started_b: dict[str, asyncio.Event] = {}
    ws2_dir = tmp_path / "ws2"
    ws2_dir.mkdir()
    settings2 = WorkspaceSettings(enabled=True, root=str(ws2_dir), concurrent_executions=2)
    svc2 = WorkspaceService(lambda: settings2, spawner=OrderSpawner(order_b, gates_b, started_b))

    b_sub1 = asyncio.create_task(
        svc2.execute(ExecuteRequest(command="bg1", owner="bg1", priority=1))
    )
    b_sub2 = asyncio.create_task(
        svc2.execute(ExecuteRequest(command="bg2", owner="bg2", priority=1))
    )
    await asyncio.wait_for(started_b.setdefault("bg1", asyncio.Event()).wait(), 2.0)
    await asyncio.wait_for(started_b.setdefault("bg2", asyncio.Event()).wait(), 2.0)

    # 第 3 个后台子代理必须进入等待队列，且 inspect_active 可见其排队状态
    b_sub3 = asyncio.create_task(
        svc2.execute(ExecuteRequest(command="bg3 --heavy", owner="bg3", priority=1))
    )
    await _wait_until(lambda: len(svc2.waiting) == 1)
    queued_info = svc2.inspect_active("bg3")
    assert len(queued_info) == 1
    assert queued_info[0]["state"] == "queued"
    assert "bg3 --heavy" in str(queued_info[0]["command_preview"])

    # 此时主会话发起前景命令，即使 bg1 和 bg2 仍未结束也立刻获得执行，不被饿死
    gates_b.setdefault("fg_now", asyncio.Event()).set()
    fg_res = await asyncio.wait_for(
        svc2.execute(ExecuteRequest(command="fg_now", owner="fg1", priority=0)),
        timeout=2.0,
    )
    assert fg_res["status"] == "ok"
    assert "fg_now" in order_b and "bg3 --heavy" not in order_b

    gates_b.setdefault("bg1", asyncio.Event()).set()
    gates_b.setdefault("bg2", asyncio.Event()).set()
    gates_b.setdefault("bg3 --heavy", asyncio.Event()).set()
    await asyncio.gather(b_sub1, b_sub2, b_sub3)
    assert not svc2.is_busy and not svc2.waiting


async def test_workspace_subagent_scratch_and_cpu_budget_isolation(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws_iso"
    cfg_dir = tmp_path / "cfg_iso"
    cfg_dir.mkdir()
    store = make_store(cfg_dir)
    settings = WorkspaceSettings(
        enabled=True,
        root=str(ws_dir),
        concurrent_executions=2,
        command_timeout=15.0,
    )
    store.settings.workspace = settings
    store.settings.groups["a"].policy.categories["workspace"] = True
    svc = WorkspaceService(lambda: store.settings.workspace)
    registry = ToolRegistry(lambda: store.settings)
    for t in workspace_tools(svc):
        registry.add(t)

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx_sub1 = ToolContext(
        scope=scope, turn_id="sub_alpha", napcat=Bot(), is_subagent=True, subagent_id="sub_alpha"
    )
    ctx_sub2 = ToolContext(
        scope=scope, turn_id="sub_beta", napcat=Bot(), is_subagent=True, subagent_id="sub_beta"
    )
    ctx_main = ToolContext(scope=scope, turn_id="turn-main", napcat=Bot(), is_subagent=False)

    probe_py = (
        "import json, os, pathlib; "
        "sc = os.environ.get('SUBAGENT_SCRATCH'); "
        "sc and (pathlib.Path(sc) / 'marker.txt').write_text(os.environ.get('SUBAGENT_ID', ''), encoding='utf-8'); "
        "print(json.dumps({"
        "'id': os.environ.get('SUBAGENT_ID'), "
        "'scratch': sc, "
        "'cpu': os.environ.get('SUBAGENT_CPU_BUDGET')"
        "}))"
    )
    res1 = await registry.execute(ctx_sub1, "workspace__exec", {"command": f'python -c "{probe_py}"'})
    res2 = await registry.execute(ctx_sub2, "workspace__exec", {"command": f'python -c "{probe_py}"'})
    res_m = await registry.execute(ctx_main, "workspace__exec", {"command": f'python -c "{probe_py}"'})

    assert res1.status == "ok" and isinstance(res1.data, dict)
    assert res2.status == "ok" and isinstance(res2.data, dict)
    assert res_m.status == "ok" and isinstance(res_m.data, dict)

    out1 = json.loads(str(res1.data["output"]).strip())
    out2 = json.loads(str(res2.data["output"]).strip())
    out_m = json.loads(str(res_m.data["output"]).strip())

    assert out1["id"] == "sub_alpha"
    assert out2["id"] == "sub_beta"
    assert Path(out1["scratch"]) == (ws_dir / ".scratch" / "sub_alpha").resolve()
    assert Path(out2["scratch"]) == (ws_dir / ".scratch" / "sub_beta").resolve()
    assert (ws_dir / ".scratch" / "sub_alpha" / "marker.txt").read_text(encoding="utf-8") == "sub_alpha"
    assert (ws_dir / ".scratch" / "sub_beta" / "marker.txt").read_text(encoding="utf-8") == "sub_beta"
    assert int(out1["cpu"]) >= 1 and int(out2["cpu"]) >= 1

    assert out_m["id"] is None
    assert out_m["scratch"] is None
    assert out_m["cpu"] is None
    assert "$SUBAGENT_SCRATCH" in SUBAGENT_SYSTEM_PREFIX
    assert "$SUBAGENT_CPU_BUDGET" in SUBAGENT_SYSTEM_PREFIX


# ---------------------------------------------------------------------------
# 5. Provider shared 429 cooldown, priority concurrency limiting, & idle_compaction backpressure
# ---------------------------------------------------------------------------


async def test_provider_coordinator_shared_429_cooldown_and_endpoint_isolation() -> None:
    coord = ProviderCoordinator()
    timestamps: dict[str, list[float]] = {"a": [], "b": [], "other": []}
    a_attempts = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal a_attempts
        host = request.url.host
        now = time.monotonic()
        if host == "other.example":
            timestamps["other"].append(now)
            return httpx.Response(200, json=answer("responses", "OTHER_OK"))
        body = request.content.decode("utf-8")
        if "SESSION_A" in body:
            a_attempts += 1
            timestamps["a"].append(now)
            if a_attempts == 1:
                return httpx.Response(429, headers={"Retry-After": "0.25"})
            return httpx.Response(200, json=answer("responses", "A_OK"))
        timestamps["b"].append(now)
        return httpx.Response(200, json=answer("responses", "B_OK"))

    ep_shared = ModelEndpoint(base_url="https://shared.example/v1", model="m1", max_retries=2)
    ep_other = ModelEndpoint(base_url="https://other.example/v1", model="m2", max_retries=0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        sess_a = ModelSession(ep_shared, "sys", "SESSION_A", client=client, coordinator=coord)
        sess_b = ModelSession(
            ep_shared,
            "sys",
            "SESSION_B",
            client=client,
            coordinator=coord,
            default_request_kind="subagent",
        )
        sess_other = ModelSession(ep_other, "sys", "OTHER", client=client, coordinator=coord)

        t0 = time.monotonic()
        task_a = asyncio.create_task(sess_a.step([]))
        await _wait_until(lambda: coord.is_cooling_down(ep_shared), timeout=2.0)

        # 不同端点不受共享冷却影响，立即完成
        other_reply = await sess_other.step([])
        assert other_reply.text == "OTHER_OK"
        assert timestamps["other"][0] - t0 < 0.15

        # 同端点兄弟会话 B 必须等待共享 429 冷却结束后才发出请求
        reply_b = await sess_b.step([])
        reply_a = await task_a
        assert reply_a.text == "A_OK" and reply_b.text == "B_OK"
        assert timestamps["b"][0] - timestamps["a"][0] >= 0.20


async def test_provider_coordinator_priority_concurrency_and_cancel_safety() -> None:
    coord = ProviderCoordinator()
    cfg = ProviderSettings(
        base_url="https://limited.example/v1",
        max_concurrent_requests=1,
    )
    order: list[str] = []
    holder_entered = asyncio.Event()
    release_holder = asyncio.Event()

    async def hold() -> None:
        async with coord.acquire(cfg, "model"):
            holder_entered.set()
            await release_holder.wait()

    async def worker(kind: str) -> None:
        async with coord.acquire(cfg, kind):  # type: ignore[arg-type]
            order.append(kind)

    t_hold = asyncio.create_task(hold())
    await asyncio.wait_for(holder_entered.wait(), 2.0)

    # 逆序入队，验证释放槽位后严格按 model > subagent > compaction > idle_compaction 唤醒
    t_idle = asyncio.create_task(worker("idle_compaction"))
    t_comp = asyncio.create_task(worker("compaction"))
    t_sub = asyncio.create_task(worker("subagent"))
    t_cancel = asyncio.create_task(worker("subagent"))
    t_model = asyncio.create_task(worker("model"))
    await _wait_until(
        lambda: int(coord.status()["endpoints"][coord.endpoint_key(cfg)]["queued"]) == 5  # type: ignore[index]
    )

    # 取消其中一个排队等待者，不能泄漏槽位
    t_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_cancel

    release_holder.set()
    await asyncio.gather(t_hold, t_idle, t_comp, t_sub, t_model)
    assert order == ["model", "subagent", "compaction", "idle_compaction"]
    assert coord.status()["endpoints"][coord.endpoint_key(cfg)]["active"] == 0  # type: ignore[index]


async def test_idle_compaction_defers_during_429_cooldown_and_caps_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].max_retries = 10
    store.settings.groups["a"].context.idle_compaction = IdleCompactionSettings(
        enabled=True, after_minutes=5, min_tokens=0, keep_recent_turns=0, model=ModelChoice()
    )
    monkeypatch.setattr("qq_agent_harness.providers.retry_delay", lambda *_: 0)

    summary_attempts = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal summary_attempts
        body = json.loads(request.content)
        if "tools" not in body:
            summary_attempts += 1
            return httpx.Response(429)
        return httpx.Response(200, json=answer("responses", "TURN_OK"))

    key = "bot:group:a"
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runtime = AgentRuntime(
            store,
            ToolRegistry(lambda: store.settings),
            FakeHub(),
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        try:
            await wake(runtime, message("hello", "a", "group", "member"))
            ended = runtime.sessions[key].updated_at
            endpoint = store.settings.compaction_endpoint(runtime.sessions[key].scope)
            assert endpoint is not None

            # 1. 目标服务商处于 429 冷却期：compact_idle_sessions 延后且不标记已完成压缩
            runtime.provider_coordinator.record_rate_limit(endpoint, 30.0)
            assert runtime.compact_idle_sessions(now=ended + 600) == []
            assert runtime.sessions[key].idle_compacted_turn == 0
            assert summary_attempts == 0

            # 2. 冷却结束后放行闲时压缩；尽管 provider.max_retries=10，闲时压缩重试被封顶在 IDLE_COMPACTION_MAX_RETRIES
            runtime.provider_coordinator.record_success(endpoint, time.monotonic() + 1.0)
            assert runtime.compact_idle_sessions(now=ended + 600) == [key]
            await asyncio.gather(*list(runtime.workers.values()))
            assert summary_attempts == IDLE_COMPACTION_MAX_RETRIES + 1
            assert summary_attempts < 11
        finally:
            await runtime.close()


# ---------------------------------------------------------------------------
# 6. Subagent package modularization & backward-compatible exports
# ---------------------------------------------------------------------------


def test_subagent_package_structure_and_backward_compatible_exports() -> None:
    import qq_agent_harness.subagent as subagent_pkg
    from qq_agent_harness.subagent import dag, manager, models, profiles, runner, tools

    assert hasattr(subagent_pkg, "__path__")
    assert SubagentManager is manager.SubagentManager
    assert SubagentRecord is models.SubagentRecord
    assert WorkflowRecord is models.WorkflowRecord
    assert SpawnSubagentInput is models.SpawnSubagentInput
    assert OrchestrateWorkflowInput is models.OrchestrateWorkflowInput
    assert SubagentNotFound is models.SubagentNotFound
    assert SubagentBusyError is models.SubagentBusyError
    assert CATEGORY_LABELS is models.CATEGORY_LABELS
    assert (MIN_MAX_STEPS, MAX_MAX_STEPS) == (models.MIN_MAX_STEPS, models.MAX_MAX_STEPS)
    assert (MIN_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS) == (
        models.MIN_TIMEOUT_SECONDS,
        models.MAX_TIMEOUT_SECONDS,
    )
    assert SUBAGENT_SYSTEM_PREFIX is profiles.SUBAGENT_SYSTEM_PREFIX
    assert PROFILE_SPECS is profiles.PROFILE_SPECS
    assert _build_profile_filter is profiles._build_profile_filter
    assert _topological_order is dag._topological_order
    assert subagent_tools is tools.build_tools
    assert callable(runner.run_subagent)


# ---------------------------------------------------------------------------
# 7. Web API closure for workflow detail / broadcast steer & subagent retry/live fields
# ---------------------------------------------------------------------------


def test_web_api_workflow_detail_broadcast_and_subagent_observability_fields(
    tmp_path: Path,
) -> None:
    cfg_dir = tmp_path / "cfg_web"
    cfg_dir.mkdir()
    store = make_store(cfg_dir)
    data = store.settings.model_dump(mode="json")
    data["groups"]["a"]["policy"]["categories"]["subagent"] = True
    data["providers"]["test"]["protocol"] = "chat_completions"
    data["providers"]["test"]["stream"] = False
    store.save(data, store.last_sha)

    app = create_app(store.path, connect_mcp=False)
    # 确认 create_app 已将共享 ProviderCoordinator 与 WorkspaceService 接入 SubagentManager
    assert app.state.subagents.provider_coordinator is app.state.runtime.provider_coordinator
    assert app.state.subagents.workspace_inspector is app.state.workspace

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow(_ctx: ToolContext, _args: JsonObject) -> ToolResult:
        entered.set()
        await release.wait()
        return ToolResult.success({"ok": True})

    app.state.registry.add(
        ToolDefinition("work__hold", "挂起", "messages", json_binding(schema(Empty), slow))
    )

    with TestClient(app) as client:
        scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
        ctx = ToolContext(scope=scope, turn_id="t-web", napcat=Bot())

        calls = 0

        def transport(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(
                    200,
                    json=_chat_tool_calls(
                        (
                            "b1",
                            "board__write",
                            {"key": "plan", "value": {"step": 1, "items": ["x", "y"]}, "summary": "初始计划"},
                        ),
                        ("h1", "work__hold", {}),
                    ),
                )
            return httpx.Response(200, json=answer("chat_completions", "全部完成"))

        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        app.state.runtime.session_factory = lambda *args, **kwargs: ModelSession(
            *args, client=mock_client, **kwargs
        )

        # 通过 manager.orchestrate 启动两节点工作流（在事件循环内调用）
        async def _start() -> str:
            wf = app.state.subagents.orchestrate(
                ctx,
                OrchestrateWorkflowInput.model_validate(
                    {
                        "title": "前端详情验证流",
                        "description": "验证 /api/workflows/detail 与 /api/workflows/send",
                        "nodes": [
                            {"key": "fetch", "task": "写入黑板并等待"},
                            {"key": "summarize", "task": "汇总", "depends_on": ["fetch"]},
                        ],
                    }
                ),
            )
            await asyncio.wait_for(entered.wait(), 3.0)
            return wf.id

        assert client.portal is not None
        wf_id = client.portal.call(_start)
        fetch_id = app.state.subagents.workflows[wf_id].key_to_id["fetch"]

        # GET /api/workflows/detail 返回完整黑板值与节点依赖边
        wf_detail_resp = client.get(f"/api/workflows/detail?id={wf_id}")
        assert wf_detail_resp.status_code == 200
        wf_detail = wf_detail_resp.json()
        assert wf_detail["workflow_id"] == wf_id
        by_key = {node["key"]: node for node in wf_detail["nodes"]}
        assert by_key["summarize"]["depends_on"] == ["fetch"]
        entries = wf_detail["blackboard"]["entries"]
        assert len(entries) == 1
        assert entries[0]["key"] == "plan"
        assert entries[0]["value"] == {"step": 1, "items": ["x", "y"]}

        # POST /api/workflows/send 广播纠偏
        steer_resp = client.post(
            "/api/workflows/send", json={"workflow_id": wf_id, "message": "保持简洁输出"}
        )
        assert steer_resp.status_code == 200
        assert steer_resp.json()["mode"] == "broadcast_steered"
        assert fetch_id in steer_resp.json()["affected_subagents"]

        # GET /api/subagents/detail 包含重试与实时执行字段契约
        sub_detail_resp = client.get(f"/api/subagents/detail?id={fetch_id}")
        assert sub_detail_resp.status_code == 200
        sub_detail = sub_detail_resp.json()
        assert "retry_count" in sub_detail
        assert "consecutive_retries" in sub_detail
        assert "last_request_error" in sub_detail
        assert "live_execution" in sub_detail

        async def _finish() -> None:
            release.set()
            await _wait_until(lambda: not app.state.subagents.workflows[wf_id].active, timeout=4.0)
            await mock_client.aclose()

        client.portal.call(_finish)


def test_head_tail_retainer_tail_text_handles_multibyte_utf8_boundaries() -> None:
    from qq_agent_harness.workspace import HeadTailRetainer

    retainer = HeadTailRetainer(limit=64)
    # 写入多段 3 字节中文字符，刻意让截取窗口落在多字节字符中间
    retainer.push("中文测试日志行一二三四五六七八九十".encode())
    retainer.push("尾段标记_OK".encode())
    excerpt = retainer.tail_text(max_bytes=10)
    assert "\ufffd" not in excerpt
    assert excerpt.endswith("OK")


async def test_subagent_terminal_model_failure_emits_error_log_and_records_last_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = make_store(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.providers["test"].max_retries = 0
    store.settings.groups["a"].policy.categories["subagent"] = True
    registry = ToolRegistry(lambda: store.settings)

    def transport(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "PRIVATE_503_MSG"}})

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t-fail", napcat=Bot())
    caplog.set_level(logging.INFO, logger="qq_agent_harness.subagent")

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *args: ModelSession(*args, client=client),
        )
        try:
            rec = mgr.spawn(ctx, SpawnSubagentInput(task="触发终态失败", title="终态失败日志"))
            await _wait_until(lambda: not mgr.has_active(scope.key))
            assert rec.state == "failed"
            assert "503" in rec.last_request_error
            failed_logs = [
                json.loads(DiagnosticFormatter().format(entry))
                for entry in caplog.records
                if entry.getMessage() == "model_request_failed"
            ]
            assert len(failed_logs) == 1
            assert failed_logs[0]["level"] == "ERROR"
            assert failed_logs[0]["subagent_id"] == rec.id
            assert failed_logs[0]["http_status"] == 503
            assert failed_logs[0]["request_kind"] == "subagent"
            assert "PRIVATE_503_MSG" not in json.dumps(failed_logs)
        finally:
            await mgr.close()


# ---------------------------------------------------------------------------
# 8. Regression tests for review-discovered bugs & boundary conditions
# ---------------------------------------------------------------------------


async def test_provider_coordinator_dynamic_limit_changes_and_sync_limits() -> None:
    coord = ProviderCoordinator()
    url = "https://dynamic-limit.example/v1"
    cfg1 = ProviderSettings(base_url=url, max_concurrent_requests=1)
    cfg4 = ProviderSettings(base_url=url, max_concurrent_requests=4)
    cfg0 = ProviderSettings(base_url=url, max_concurrent_requests=0)
    key = coord.endpoint_key(cfg1)

    # 8A: 4 -> 1 收紧并发上限时，释放者不能沿用旧 limit=4 越界唤醒等待者
    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    third_entered = asyncio.Event()

    async def hold4(idx: int) -> None:
        async with coord.acquire(cfg4, "model"):
            entered[idx].set()
            await release[idx].wait()

    async def wait1() -> None:
        async with coord.acquire(cfg1, "subagent"):
            third_entered.set()

    t0 = asyncio.create_task(hold4(0))
    t1 = asyncio.create_task(hold4(1))
    await asyncio.wait_for(entered[0].wait(), 2.0)
    await asyncio.wait_for(entered[1].wait(), 2.0)

    t2 = asyncio.create_task(wait1())
    await _wait_until(lambda: int(coord.status()["endpoints"][key]["queued"]) == 1)  # type: ignore[index]

    # 释放 1 个在途槽位后仍有 1 个活跃请求，受新上限 1 约束，t2 不应被提前唤醒
    release[0].set()
    await t0
    await asyncio.sleep(0.03)
    assert not third_entered.is_set()
    assert coord.status()["endpoints"][key]["active"] == 1  # type: ignore[index]

    # 释放第 2 个槽位后，active 归零才唤醒 t2
    release[1].set()
    await asyncio.gather(t1, t2)
    assert third_entered.is_set()
    assert coord.status()["endpoints"][key]["active"] == 0  # type: ignore[index]

    # 8B: 1 -> 4 放宽上限（经 sync_limits）时立即唤醒新增额度内的排队请求
    h_entered = asyncio.Event()
    h_release = asyncio.Event()
    woken: list[int] = []
    woken_events = [asyncio.Event() for _ in range(3)]
    woken_release = asyncio.Event()

    async def hold1() -> None:
        async with coord.acquire(cfg1, "model"):
            h_entered.set()
            await h_release.wait()

    async def queued_worker(idx: int) -> None:
        async with coord.acquire(cfg1, "subagent"):
            woken.append(idx)
            woken_events[idx].set()
            await woken_release.wait()

    th = asyncio.create_task(hold1())
    await asyncio.wait_for(h_entered.wait(), 2.0)
    tw = [asyncio.create_task(queued_worker(i)) for i in range(3)]
    await _wait_until(lambda: int(coord.status()["endpoints"][key]["queued"]) == 3)  # type: ignore[index]

    coord.sync_limits([cfg4])
    await asyncio.wait_for(asyncio.gather(*(ev.wait() for ev in woken_events)), 2.0)
    assert sorted(woken) == [0, 1, 2]
    assert coord.status()["endpoints"][key]["active"] == 4  # type: ignore[index]

    h_release.set()
    woken_release.set()
    await asyncio.gather(th, *tw)
    assert coord.status()["endpoints"][key]["active"] == 0  # type: ignore[index]

    # 8C: 1 -> 0（取消限制）时立即释放所有排队等待者且无计数泄漏
    h2_entered = asyncio.Event()
    h2_release = asyncio.Event()
    u_done = [asyncio.Event(), asyncio.Event()]

    async def hold1_again() -> None:
        async with coord.acquire(cfg1, "model"):
            h2_entered.set()
            await h2_release.wait()

    async def wait_unlim(idx: int) -> None:
        async with coord.acquire(cfg1, "subagent"):
            u_done[idx].set()

    th2 = asyncio.create_task(hold1_again())
    await asyncio.wait_for(h2_entered.wait(), 2.0)
    tu0 = asyncio.create_task(wait_unlim(0))
    tu1 = asyncio.create_task(wait_unlim(1))
    await _wait_until(lambda: int(coord.status()["endpoints"][key]["queued"]) == 2)  # type: ignore[index]

    coord.sync_limits([cfg0])
    await asyncio.wait_for(asyncio.gather(u_done[0].wait(), u_done[1].wait()), 2.0)
    h2_release.set()
    await asyncio.gather(th2, tu0, tu1)
    assert coord.status()["endpoints"][key]["active"] == 0  # type: ignore[index]
    assert coord.status()["endpoints"][key]["queued"] == 0  # type: ignore[index]


async def test_model_session_429_retry_honors_longer_shared_cooldown() -> None:
    coord = ProviderCoordinator()
    ep = ModelEndpoint(base_url="https://shared-delay.example/v1", model="m1", max_retries=1)
    calls = 0
    retry_events: list[tuple[str, float]] = []

    def transport(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            # 模拟兄弟会话刚为同端点写入更长的共享 429 冷却（0.30s），而当前响应 Retry-After 仅 0.02s
            coord.record_rate_limit(ep, 0.30)
            return httpx.Response(429, headers={"Retry-After": "0.02"})
        return httpx.Response(200, json=answer("responses", "RECOVERED"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        sess = ModelSession(ep, "sys", "hello", client=client, coordinator=coord)
        sess.on_request_event = lambda ev: retry_events.append(
            (str(ev["phase"]), float(ev["delay_seconds"]))  # type: ignore[arg-type]
        )
        t0 = time.monotonic()
        reply = await sess.step([])
        elapsed = time.monotonic() - t0

    assert reply.text == "RECOVERED"
    assert elapsed >= 0.24
    retry_delays = [d for phase, d in retry_events if phase == "retry"]
    assert len(retry_delays) == 1
    assert retry_delays[0] >= 0.24


async def test_workspace_exec_clamps_cpu_budget_on_high_core_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_dir = tmp_path / "ws_cores"
    cfg_dir = tmp_path / "cfg_cores"
    cfg_dir.mkdir()
    store = make_store(cfg_dir)
    store.settings.workspace = WorkspaceSettings(
        enabled=True, root=str(ws_dir), concurrent_executions=1, command_timeout=15.0
    )
    store.settings.groups["a"].policy.categories["workspace"] = True
    svc = WorkspaceService(lambda: store.settings.workspace)
    registry = ToolRegistry(lambda: store.settings)
    for t in workspace_tools(svc):
        registry.add(t)

    monkeypatch.setattr("qq_agent_harness.workspace.tools.os.cpu_count", lambda: 128)
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(
        scope=scope, turn_id="sub_bigbox", napcat=Bot(), is_subagent=True, subagent_id="sub_bigbox"
    )
    res = await registry.execute(
        ctx,
        "workspace__exec",
        {"command": 'python -c "import os; print(os.environ.get(\'SUBAGENT_CPU_BUDGET\'))"'},
    )
    assert res.status == "ok" and isinstance(res.data, dict)
    assert str(res.data["output"]).strip() == "64"


async def test_workspace_prespawn_cancel_and_inspect_gap_closed(tmp_path: Path) -> None:
    import threading

    ws_dir = tmp_path / "ws_gap"
    ws_dir.mkdir()
    scan_entered = threading.Event()
    release_scan = threading.Event()
    spawned = False

    class GuardSpawner:
        async def spawn(self, command: str, cwd: Path, env: dict[str, str]) -> RunningProcess:
            nonlocal spawned
            _ = (command, cwd, env)
            spawned = True

            class _Proc:
                def output(self) -> AsyncIterator[bytes]:
                    async def _gen() -> AsyncIterator[bytes]:
                        yield b"should_not_run"

                    return _gen()

                async def wait(self) -> int:
                    return 0

                async def terminate(self) -> None:
                    return None

            return _Proc()

    svc = WorkspaceService(
        lambda: WorkspaceSettings(enabled=True, root=str(ws_dir), command_timeout=15.0),
        spawner=GuardSpawner(),
    )
    ws = svc._prepared_workspace()
    orig_check = ws.check_capacity

    def slow_check(max_bytes: int, incoming_bytes: int = 0) -> int:
        scan_entered.set()
        release_scan.wait(timeout=3.0)
        return orig_check(max_bytes, incoming_bytes)

    ws.check_capacity = slow_check  # type: ignore[method-assign]

    task = asyncio.create_task(
        svc.execute(ExecuteRequest(command="echo slow_prep", owner="sub_prep", priority=1))
    )
    await _wait_until(scan_entered.is_set, timeout=2.0)

    # 即使尚未注册 self.active，inspect_active 仍能看到命令，cancel 也能立即命中并阻止 spawn
    live = svc.inspect_active("sub_prep")
    assert len(live) == 1
    assert live[0]["state"] == "running"
    assert "echo slow_prep" in str(live[0]["command_preview"])

    cancel_res = await svc.cancel("sub_prep")
    assert cancel_res["cancelled"] is True
    release_scan.set()
    exec_res = await task
    assert exec_res["status"] == "cancelled"
    assert spawned is False
    assert not svc.is_busy and not svc.waiting


async def test_workspace_spilled_output_live_tail_and_invalid_prefix_utf8_trim(
    tmp_path: Path,
) -> None:
    from qq_agent_harness.workspace.executor import HeadTailRetainer, _trim_utf8_end

    # 1. 前部存在非法字节时，_trim_utf8_end 仍须准确剔除尾部被截断的多字节 UTF-8 序列
    mixed = b"ok\xffmid" + "汉".encode()[:2]
    assert _trim_utf8_end(mixed) == b"ok\xffmid"

    # 2. 溢出 .outputs/*.log（spilled=True）时，运行中 inspect_active 的 tail_text 与最终 render 一致
    ws_dir = tmp_path / "ws_spill"
    ws_dir.mkdir()
    spilled_ready = asyncio.Event()
    release_proc = asyncio.Event()

    class SpillProc:
        def __init__(self) -> None:
            self.stopped = asyncio.Event()

        def output(self) -> AsyncIterator[bytes]:
            async def _gen() -> AsyncIterator[bytes]:
                yield ("头部数据_" * 40 + "\n").encode()
                yield ("中间超长输出_" * 60 + "\n").encode()
                yield "实时尾段标记_中文_END_42\n".encode()
                spilled_ready.set()
                await asyncio.wait(
                    {
                        asyncio.create_task(release_proc.wait()),
                        asyncio.create_task(self.stopped.wait()),
                    },
                    return_when=asyncio.FIRST_COMPLETED,
                )

            return _gen()

        async def wait(self) -> int:
            await asyncio.wait(
                {
                    asyncio.create_task(release_proc.wait()),
                    asyncio.create_task(self.stopped.wait()),
                },
                return_when=asyncio.FIRST_COMPLETED,
            )
            return 0

        async def terminate(self) -> None:
            self.stopped.set()

    class SpillSpawner:
        async def spawn(self, command: str, cwd: Path, env: dict[str, str]) -> RunningProcess:
            _ = (command, cwd, env)
            return SpillProc()

    svc = WorkspaceService(
        lambda: WorkspaceSettings(
            enabled=True, root=str(ws_dir), output_limit=256, command_timeout=15.0
        ),
        spawner=SpillSpawner(),
    )
    task = asyncio.create_task(
        svc.execute(ExecuteRequest(command="python gen_big_log.py", owner="sub_spill"))
    )
    await asyncio.wait_for(spilled_ready.wait(), 2.0)
    await asyncio.sleep(0.02)

    live = svc.inspect_active("sub_spill", tail_bytes=80)
    assert len(live) == 1
    assert int(live[0]["output_bytes"]) > 256  # type: ignore[arg-type]
    live_tail = str(live[0]["output_tail"])
    assert "实时尾段标记_中文_END_42" in live_tail
    assert "\ufffd" not in live_tail

    release_proc.set()
    res = await task
    assert res["status"] == "ok"
    assert res["truncated"] is True
    assert res["output_path"] is not None
    assert "实时尾段标记_中文_END_42" in str(res["output"])
    assert (ws_dir / str(res["output_path"])).is_file()
    ret = HeadTailRetainer(limit=32)
    ret.push(b"abc\xff" + "测".encode()[:1])
    assert ret.tail_text(32) == "abc\ufffd"


async def test_execute_tool_calls_yield_before_first_mixed_batch_and_cancel_precedence(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    registry = ToolRegistry(lambda: store.settings)
    ran: list[str] = []
    yield_now = False

    async def ro(_ctx: ToolContext, args: _LabelArg) -> ToolResult:
        ran.append(f"ro:{args.label}")
        return ToolResult.success({"label": args.label})

    async def ex(_ctx: ToolContext, args: _LabelArg) -> ToolResult:
        nonlocal yield_now
        ran.append(f"ex:{args.label}")
        if args.label == "e1":
            yield_now = True
        return ToolResult.success({"label": args.label})

    registry.add(
        ToolDefinition("t__ro", "只读", "messages", model_binding(_LabelArg, ro), concurrency_safe=True)
    )
    registry.add(ToolDefinition("t__ex", "独占", "messages", model_binding(_LabelArg, ex)))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope=scope, turn_id="t-edge", napcat=Bot())
    guard = LoopGuard(reminder_thresholds=(3,), block_threshold=5, block_errors_only=False)

    # 1. 首条调用尚未开始前即触发 should_yield：全部调用不启动且按原顺序闭合
    yield_now = True
    got: list[tuple[str, ToolResult]] = []
    hooks = ExecutionHooks(
        is_cancelled=lambda: False,
        on_result=lambda c, r, _ms: (got.append((c.id, r)), None)[1],
        should_yield=lambda: yield_now,
    )
    await execute_tool_calls(
        [
            ToolCall("c1", "t__ro", {"label": "r1"}),
            ToolCall("c2", "t__ex", {"label": "e1"}),
        ],
        registry=registry,
        context=ctx,
        loop_guard=guard,
        hooks=hooks,
    )
    assert ran == []
    assert [cid for cid, _ in got] == ["c1", "c2"]
    assert all(r.status == "cancelled" and "收到新纠偏指令" in r.message for _, r in got)

    # 2. 复杂混合批次 [read, read, exec, read, exec]：在中间 exec 后触发 yield，后续 read/exec 全部跳过闭合
    yield_now = False
    got.clear()
    ran.clear()
    await execute_tool_calls(
        [
            ToolCall("m1", "t__ro", {"label": "r1"}),
            ToolCall("m2", "t__ro", {"label": "r2"}),
            ToolCall("m3", "t__ex", {"label": "e1"}),
            ToolCall("m4", "t__ro", {"label": "r3"}),
            ToolCall("m5", "t__ex", {"label": "e2"}),
        ],
        registry=registry,
        context=ctx,
        loop_guard=guard,
        hooks=hooks,
    )
    assert set(ran[:2]) == {"ro:r1", "ro:r2"}
    assert ran[2:] == ["ex:e1"]
    assert [cid for cid, _ in got] == ["m1", "m2", "m3", "m4", "m5"]
    assert [r.status for _, r in got] == ["ok", "ok", "ok", "cancelled", "cancelled"]

    # 3. raise_on_cancel=False 时，is_cancelled=True 优先于 should_yield=True（不误报纠偏让出）
    got.clear()
    ran.clear()
    ctx_cancelled = ToolContext(scope=scope, turn_id="t-cancel", napcat=Bot(), cancelled=lambda: True)

    async def cancel_aware(_ctx: ToolContext, _args: _LabelArg) -> ToolResult:
        if _ctx.cancelled():
            return ToolResult(status="cancelled", message="轮次已取消")
        return ToolResult.success({})

    registry.add(
        ToolDefinition("t__ca", "可取消", "messages", model_binding(_LabelArg, cancel_aware))
    )
    hooks_no_raise = ExecutionHooks(
        is_cancelled=ctx_cancelled.cancelled,
        on_result=lambda c, r, _ms: (got.append((c.id, r)), None)[1],
        should_yield=lambda: True,
        raise_on_cancel=False,
    )
    await execute_tool_calls(
        [ToolCall("k1", "t__ca", {"label": "x"})],
        registry=registry,
        context=ctx_cancelled,
        loop_guard=guard,
        hooks=hooks_no_raise,
    )
    assert len(got) == 1
    assert got[0][1].status == "cancelled"
    assert got[0][1].message == "本轮已停止"
    assert "收到新纠偏指令" not in got[0][1].message


def test_subagent_compaction_retry_preserves_compacting_state_and_wakeup_shows_pending_steers(
    tmp_path: Path,
) -> None:
    from qq_agent_harness.subagent.dag import format_wakeup
    from qq_agent_harness.subagent.runner import wire_session_events

    store = make_store(tmp_path)
    registry = ToolRegistry(lambda: store.settings)
    mgr = SubagentManager(lambda: store, registry)
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    now = time.time()
    rec = SubagentRecord(
        id="sub_comp1",
        scope=scope,
        parent_session_id="",
        title="压缩重试测试",
        task="task",
        context_hint="",
        model=None,
        state="compacting",
        created_at=now,
        started_at=now,
        updated_at=now,
        last_activity_at=now - 30.0,
        max_steps=10,
        timeout_seconds=300.0,
        check_in_seconds=None,
    )
    ep = ModelEndpoint(base_url="https://example.invalid/v1", model="m1")
    sess = ModelSession(ep, "sys", "task")
    wire_session_events(mgr, rec, sess)
    assert sess.on_request_event is not None

    sess.on_request_event(
        {
            "phase": "retry",
            "request_kind": "compaction",
            "attempt": 2,
            "retry": 1,
            "max_retries": 3,
            "delay_seconds": 1.0,
            "http_status": 429,
            "error_type": "http_error",
            "reason": "模型接口返回 HTTP 429",
        }
    )
    assert rec.state == "retrying"
    assert rec.consecutive_retries == 1

    sess.on_request_event(
        {
            "phase": "attempt",
            "request_kind": "compaction",
            "attempt": 2,
            "retry": 1,
            "max_retries": 3,
            "delay_seconds": 0,
            "http_status": 0,
            "error_type": "",
            "reason": "",
        }
    )
    assert rec.state == "compacting"
    assert rec.consecutive_retries == 1

    sess.on_request_event(
        {
            "phase": "recovered",
            "request_kind": "compaction",
            "attempt": 2,
            "retry": 1,
            "max_retries": 3,
            "delay_seconds": 0,
            "http_status": 0,
            "error_type": "",
            "reason": "",
        }
    )
    assert rec.state == "compacting"
    assert rec.consecutive_retries == 0

    rec.inbox.append(("main_agent", "尽快汇总"))
    wakeup_text = format_wakeup(rec, "stall_warning")
    assert "待消费纠偏：1 条" in wakeup_text
    assert "模型重试：累计 1 次" in wakeup_text


def test_put_api_config_syncs_provider_concurrency_limits(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg_sync"
    cfg_dir.mkdir()
    store = make_store(cfg_dir)
    data = store.settings.model_dump(mode="json")
    data["providers"]["test"]["max_concurrent_requests"] = 1
    store.save(data, store.last_sha)

    app = create_app(store.path, connect_mcp=False)
    with TestClient(app) as client:
        coord = app.state.runtime.provider_coordinator
        provider = app.state.store.settings.providers["test"]
        key = coord.endpoint_key(provider)
        assert client.portal is not None

        holder_in = asyncio.Event()
        holder_release = asyncio.Event()
        waiter_woken = asyncio.Event()

        async def _setup_waiter() -> tuple[asyncio.Task[None], asyncio.Task[None]]:
            async def hold() -> None:
                async with coord.acquire(provider, "model"):
                    holder_in.set()
                    await holder_release.wait()

            async def wait_next() -> None:
                async with coord.acquire(provider, "subagent"):
                    waiter_woken.set()

            t_hold = asyncio.create_task(hold())
            await asyncio.wait_for(holder_in.wait(), 2.0)
            t_wait = asyncio.create_task(wait_next())
            await _wait_until(lambda: int(coord.status()["endpoints"][key]["queued"]) == 1)
            return t_hold, t_wait

        t_hold, t_wait = client.portal.call(_setup_waiter)

        # 通过控制台 PUT /api/config 将 max_concurrent_requests 从 1 调大到 3，排队请求应立即被唤醒
        cfg_resp = client.get("/api/config")
        assert cfg_resp.status_code == 200
        env = cfg_resp.json()
        env["config"]["providers"]["test"]["max_concurrent_requests"] = 3
        put_resp = client.put(
            "/api/config", json={"config": env["config"], "sha": env["sha"]}
        )
        assert put_resp.status_code == 200

        async def _verify_and_cleanup() -> None:
            await asyncio.wait_for(waiter_woken.wait(), 2.0)
            holder_release.set()
            await asyncio.gather(t_hold, t_wait)

        client.portal.call(_verify_and_cleanup)
        assert coord.status()["endpoints"][key]["limit"] == 3  # type: ignore[index]
        assert coord.status()["endpoints"][key]["active"] == 0  # type: ignore[index]


