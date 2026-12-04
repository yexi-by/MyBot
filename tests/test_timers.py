"""定时唤醒服务（TimerManager 与 timer__* 工具）回归测试。"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from test_harness_core import make_store
from test_napcat import Bot

from qq_agent_harness.contracts import ConversationScope, ToolContext
from qq_agent_harness.registry import ToolRegistry
from qq_agent_harness.timers import (
    MAX_NOTE_LENGTH,
    MAX_SCOPE_TIMERS,
    TimerManager,
    build_tools,
)


def _setup(tmp_path: Path, on_fire) -> tuple[TimerManager, ToolRegistry, ToolContext, ToolContext]:
    store = make_store(tmp_path)
    store.settings.groups["a"].policy.categories["timer"] = True
    store.settings.groups["b"].policy.categories["timer"] = True
    registry = ToolRegistry(lambda: store.settings)
    manager = TimerManager(on_fire)
    for tool in build_tools(manager):
        registry.add(tool)
    ctx_a = ToolContext(
        scope=ConversationScope(bot_id="bot", kind="group", peer_id="a"),
        turn_id="ta",
        napcat=Bot(),
    )
    ctx_b = ToolContext(
        scope=ConversationScope(bot_id="bot", kind="group", peer_id="b"),
        turn_id="tb",
        napcat=Bot(),
    )
    return manager, registry, ctx_a, ctx_b


async def test_timer_schedule_list_cancel_and_fire(tmp_path: Path) -> None:
    fired: list[tuple[str, str, str]] = []
    fired_event = asyncio.Event()

    async def on_fire(scope: ConversationScope, tid: str, note: str) -> None:
        fired.append((scope.key, tid, note))
        fired_event.set()

    manager, registry, ctx_a, ctx_b = _setup(tmp_path, on_fire)
    try:
        res = await registry.execute(ctx_a, "timer__schedule", {"delay_seconds": 60, "note": "喝水"})
        assert res.status == "ok" and isinstance(res.data, dict)
        tid = str(res.data["timer_id"])

        listed = await registry.execute(ctx_a, "timer__list", {})
        assert listed.status == "ok" and isinstance(listed.data, dict) and listed.data["total"] == 1

        # 跨会话不可取消
        other = await registry.execute(ctx_b, "timer__cancel", {"timer_id": tid})
        assert other.status == "error" and other.error_type == "TimerNotFound"

        ok = await registry.execute(ctx_a, "timer__cancel", {"timer_id": tid})
        assert ok.status == "ok" and manager.list_for_scope(ctx_a.scope) == []

        # 短延时直接触发
        entry = manager.schedule(ctx_a.scope, 0.03, "立即提醒")
        await asyncio.wait_for(fired_event.wait(), 1.5)
        assert fired == [(ctx_a.scope.key, entry.id, "立即提醒")]
    finally:
        await manager.close()


async def test_timer_due_at_iso8601_modes_and_validation(tmp_path: Path) -> None:
    async def noop(_s: ConversationScope, _tid: str, _note: str) -> None:
        return None

    manager, registry, ctx_a, _ = _setup(tmp_path, noop)
    try:
        # 1. UTC Z 格式
        future_utc = (datetime.now(UTC) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
        r_utc = await registry.execute(ctx_a, "timer__schedule", {"due_at": future_utc, "note": "utc"})
        assert r_utc.status == "ok" and isinstance(r_utc.data, dict)
        utc_delay = r_utc.data["delay_seconds"]
        assert isinstance(utc_delay, (int, float)) and 590 <= utc_delay <= 610

        # 2. 显式时区偏移
        tz8 = timezone(timedelta(hours=8))
        future_tz8 = (datetime.now(tz8) + timedelta(minutes=5)).isoformat()
        r_tz8 = await registry.execute(ctx_a, "timer__schedule", {"due_at": future_tz8, "note": "tz8"})
        assert r_tz8.status == "ok" and isinstance(r_tz8.data, dict)
        tz8_delay = r_tz8.data["delay_seconds"]
        assert isinstance(tz8_delay, (int, float)) and 290 <= tz8_delay <= 310

        # 3. 无时区本地时间
        future_naive = (datetime.now() + timedelta(minutes=3)).replace(microsecond=0).isoformat()
        r_naive = await registry.execute(ctx_a, "timer__schedule", {"due_at": future_naive, "note": "local"})
        assert r_naive.status == "ok"

        # 4. 二选一校验：同时传或都不传均报错
        both = await registry.execute(
            ctx_a, "timer__schedule", {"delay_seconds": 60, "due_at": future_utc, "note": "x"}
        )
        assert both.status == "error"
        neither = await registry.execute(ctx_a, "timer__schedule", {"note": "x"})
        assert neither.status == "error"

        # 5. 非法格式 / 已过期 / 超出 7 天 -> 捕获 ValueError 返回 failure
        bad_fmt = await registry.execute(ctx_a, "timer__schedule", {"due_at": "not-a-date", "note": "x"})
        assert bad_fmt.status == "error" and bad_fmt.error_type == "InvalidArguments"

        past = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
        bad_past = await registry.execute(ctx_a, "timer__schedule", {"due_at": past, "note": "x"})
        assert bad_past.status == "error" and bad_past.error_type == "InvalidArguments"

        too_far = (datetime.now(UTC) + timedelta(days=8)).isoformat()
        bad_far = await registry.execute(ctx_a, "timer__schedule", {"due_at": too_far, "note": "x"})
        assert bad_far.status == "error" and bad_far.error_type == "InvalidArguments"
    finally:
        await manager.close()


async def test_timer_note_length_4000_and_error_handling(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    boom_called = asyncio.Event()

    async def failing_fire(_s: ConversationScope, _tid: str, _note: str) -> None:
        boom_called.set()
        raise RuntimeError("boom in callback")

    manager, registry, ctx_a, _ = _setup(tmp_path, failing_fire)
    try:
        # 4000 字允许，4001 字拒绝，纯空格返回 failure
        assert MAX_NOTE_LENGTH == 4000
        long_note = "提醒" * 2000
        ok = await registry.execute(ctx_a, "timer__schedule", {"delay_seconds": 120, "note": long_note})
        assert ok.status == "ok" and isinstance(ok.data, dict) and len(str(ok.data["note"])) == 4000

        too_long = await registry.execute(
            ctx_a, "timer__schedule", {"delay_seconds": 120, "note": "a" * 4001}
        )
        assert too_long.status == "error"

        blank = await registry.execute(ctx_a, "timer__schedule", {"delay_seconds": 120, "note": "   "})
        assert blank.status == "error" and blank.error_type == "InvalidArguments"

        # 超过单会话上限返回 ToolResult.failure，不抛未捕获 ValueError
        for i in range(MAX_SCOPE_TIMERS - 1):
            r = await registry.execute(ctx_a, "timer__schedule", {"delay_seconds": 300, "note": f"n{i}"})
            assert r.status == "ok"
        overflow = await registry.execute(ctx_a, "timer__schedule", {"delay_seconds": 300, "note": "overflow"})
        assert overflow.status == "error" and overflow.error_type == "InvalidArguments"

        # 清空一个后触发 on_fire 异常，runner 捕获并记日志
        first_id = next(iter(manager.timers))
        manager.cancel(first_id)
        with caplog.at_level(logging.ERROR, logger="qq_agent_harness.timers"):
            entry = manager.schedule(ctx_a.scope, 0.02, "trigger-fail")
            await asyncio.wait_for(boom_called.wait(), 1.5)
            await entry.task  # 不应向外抛出 RuntimeError
        assert any("timer_fire_failed" in rec.message for rec in caplog.records)

        # 关闭后再调用 schedule_tool 返回 failure
        await manager.close()
        closed_res = await registry.execute(ctx_a, "timer__schedule", {"delay_seconds": 60, "note": "after"})
        assert closed_res.status == "error" and closed_res.error_type == "InvalidArguments"
    finally:
        await manager.close()
