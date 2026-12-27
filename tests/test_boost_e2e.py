"""阶段四端到端联合场景验证：主子代理协作 + 无损交接 + 双向澄清 + 长期记忆 + 历史检索 + 自建技能。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import httpx
from test_mybot_core import FakeHub, make_store
from test_provider_context import answer

from mybot.contracts import ConversationScope, JsonObject, JsonValue, Message
from mybot.memory import MemoryService
from mybot.memory import build_tools as memory_tools
from mybot.napcat.tools import build_tools as napcat_tools
from mybot.providers import ModelSession
from mybot.registry import ToolRegistry
from mybot.runtime import AgentRuntime
from mybot.settings import ModelChoice, ProviderSettings
from mybot.skills import build_tools as skill_tools
from mybot.subagent import SubagentManager
from mybot.subagent import build_tools as subagent_tools
from mybot.workspace import WorkspaceService
from mybot.workspace import build_tools as workspace_tools


def _tool_calls(*calls: tuple[str, str, JsonObject]) -> JsonObject:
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


async def test_boost_full_e2e_collaboration_memory_and_learned_skills(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    store = make_store(cfg_dir)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.providers["eng"] = ProviderSettings(
        protocol="chat_completions", base_url="https://eng.example/v1", stream=False
    )
    store.settings.workspace.enabled = True
    store.settings.workspace.root = str(ws_dir)
    store.settings.memory.enabled = True

    conv_a = store.settings.groups["a"]
    conv_a.policy.categories.update(
        {"messages": True, "memory": True, "skills": True, "subagent": True, "workspace": True}
    )
    conv_a.subagent.model = ModelChoice(
        provider="eng", name="codex-eng", reasoning_effort="high", modalities=["text", "image"]
    )
    conv_a.subagent.capability_note = "专长 Python 工程实现、脚本调试与验证"
    store.settings.groups["b"] = conv_a.model_copy(deep=True)

    # 预设一条不可覆盖的维护者技能
    store.save_file(
        "skills/official-policy/SKILL.md",
        "---\nname: official-policy\ndescription: 官方只读规范\n---\n不可修改。\n",
        expected_sha=None,
    )

    ws_service = WorkspaceService(lambda: store.settings.workspace, config_root=store.root)
    mem_service = MemoryService(
        lambda: store.settings,
        workspace_root_fn=lambda: ws_dir,
        config_root=store.root,
    )
    # 预先给群 A 和群 B 各写一条长期记忆以验证隔离性
    mem_service.write_memory(
        "group",
        "a",
        entry_id="a-env",
        title="群A运行环境",
        category="project",
        tags=["python", "规范"],
        content="群A脚本统一使用 Python 3.14。",
    )
    mem_service.write_memory(
        "group",
        "b",
        entry_id="b-secret",
        title="群B机密信息",
        category="fact",
        tags=["机密"],
        content="群B专属密码 XYZ-999。",
    )

    now_ts = int(time.time())
    scope_a = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    sent_texts: list[str] = []
    msg_store: dict[str, JsonObject] = {
        "m1": {
            "message_id": "m1",
            "message_type": "group",
            "group_id": "a",
            "sender": {"user_id": "u1", "nickname": "小王"},
            "time": now_ts - 120,
            "message": [{"type": "text", "data": {"text": "我们需要一个数据导出工具"}}],
        },
        "m2": {
            "message_id": "m2",
            "message_type": "group",
            "group_id": "a",
            "sender": {"user_id": "u1", "nickname": "小王"},
            "time": now_ts - 10,
            "message": [
                {"type": "reply", "data": {"id": "m1"}},
                {"type": "at", "data": {"qq": "bot"}},
                {"type": "text", "data": {"text": "请帮我写这个导出脚本并整理成复用模板"}},
            ],
        },
    }

    class _E2EConn:
        async def call(
            self, action: str, params: JsonObject, *, timeout: float | None = None
        ) -> JsonValue:
            _ = timeout
            if action == "get_msg":
                mid = str(params.get("message_id", ""))
                return msg_store[mid]
            if action == "send_group_msg":
                segs = params.get("message")
                pieces: list[str] = []
                for s in segs if isinstance(segs, list) else []:
                    if isinstance(s, dict) and s.get("type") == "text":
                        sdata = s.get("data")
                        if isinstance(sdata, dict):
                            pieces.append(str(sdata.get("text", "")))
                sent_texts.append("".join(pieces))
                mid = f"bot-sent-{len(sent_texts)}"
                return {"message_id": mid}
            return {}

    conn = _E2EConn()
    hub = FakeHub()
    hub.bot_connection = lambda _bot_id: conn  # type: ignore[method-assign]

    registry = ToolRegistry(lambda: store.settings)
    runtime: AgentRuntime | None = None
    for t in napcat_tools(
        store.settings.napcat,
        on_sent=lambda msg: runtime._schedule_archive([msg]) if runtime is not None else None,
    ):
        registry.add(t)
    for t in memory_tools(mem_service):
        registry.add(t)
    for t in workspace_tools(ws_service):
        registry.add(t)
    for t in skill_tools(lambda: store, workspace_root_fn=lambda: ws_dir):
        registry.add(t)

    main_systems: list[str] = []
    sub_models_seen: list[str] = []
    sub_step = 0
    sub_id_holder: list[str] = []
    final_done = asyncio.Event()
    need_input_sent = asyncio.Event()

    def transport_fn(request: httpx.Request) -> httpx.Response:
        nonlocal sub_step
        body = json.loads(request.content)
        sys_text = str(body["messages"][0]["content"])
        model_name = str(body["model"])
        dump = json.dumps(body, ensure_ascii=False)

        # ---- 独立工程模型子代理执行链 ----
        if "你是后台子代理" in sys_text:
            sub_models_seen.append(model_name)
            sub_step += 1
            if sub_step == 1:
                # 确认收到无损交接的引用原消息，并先检索群 A 记忆（且查不到群 B 机密）
                assert "我们需要一个数据导出工具" in dump
                assert "proj/exporter" in dump
                return httpx.Response(
                    200,
                    json=_tool_calls(
                        ("s-mem", "memory__search", {"query": "Python"}),
                        ("s-sec", "memory__search", {"query": "XYZ-999"}),
                    ),
                )
            if sub_step == 2:
                # 确认读到了群 A 记忆且未泄露群 B 记忆，然后向父代理请求澄清并挂起
                assert "Python 3.14" in dump
                assert "XYZ-999" not in dump.split("s-sec")[-1] or '"total": 0' in dump
                return httpx.Response(
                    200,
                    json=_tool_calls(
                        (
                            "s-ask",
                            "subagent__notify_parent",
                            {
                                "message": "请向群友确认导出格式：JSON 还是 CSV？",
                                "wait_for_reply": True,
                                "artifacts": ["proj/exporter/draft.py"],
                            },
                        )
                    ),
                )
            if sub_step == 3:
                # 收到主代理回复后，沉淀新自建技能（含脚本）+ 写入本群长期记忆
                assert "确认使用 JSON 格式" in dump
                return httpx.Response(
                    200,
                    json=_tool_calls(
                        (
                            "s-skill",
                            "skill__save",
                            {
                                "name": "json-exporter",
                                "description": "JSON 数据导出模板与校验脚本",
                                "instructions": "使用 scripts/export_json.py 导出并校验 UTF-8 JSON。",
                                "files": {
                                    "scripts/export_json.py": "import json\nprint(json.dumps({'ok': True}))\n"
                                },
                                "reason": "沉淀导出工具经验",
                            },
                        ),
                        (
                            "s-mwrite",
                            "memory__write",
                            {
                                "id": "a-export-pref",
                                "title": "群A导出格式偏好",
                                "category": "preference",
                                "tags": ["导出", "JSON"],
                                "content": "小王确认群A数据导出统一使用 JSON 格式。",
                                "source_message_ids": ["m2", "m3"],
                            },
                        ),
                    ),
                )
            return httpx.Response(
                200,
                json=answer("chat_completions", "已完成 JSON 导出脚本、自建技能 json-exporter 与群记忆更新。"),
            )

        # ---- 主代理执行链 ----
        main_systems.append(sys_text)
        # 1. 第 1 轮：感知工程子代理能力 -> 无损委派
        if "请帮我写这个导出脚本" in dump and "m-spawn" not in dump:
            assert "codex-eng" in sys_text and "专长 Python 工程实现" in sys_text
            return httpx.Response(
                200,
                json=_tool_calls(
                    (
                        "m-spawn",
                        "subagent__spawn",
                        {
                            "title": "开发导出脚本",
                            "task": "实现导出工具并沉淀可复用模板",
                            "work_dir": "proj/exporter",
                            "message_ids": ["m2"],
                            "include_reply_chain": True,
                        },
                    )
                ),
            )
        # 2. 收到子代理 need_input 澄清请求 -> 发 QQ 向群友确认
        if "请向群友确认导出格式" in dump and "需要确认导出格式" not in dump:
            need_input_sent.set()
            return httpx.Response(
                200,
                json=_tool_calls(
                    (
                        "m-ask-user",
                        "qq__send_message",
                        {"parts": [{"type": "text", "text": "需要确认导出格式：JSON 还是 CSV？"}]},
                    )
                ),
            )
        # 3. 群友回复“用 JSON” -> 用 subagent__send 回复挂起中的子代理
        if "我们统一用 JSON 导出" in dump and "m-reply-sub" not in dump:
            return httpx.Response(
                200,
                json=_tool_calls(
                    (
                        "m-reply-sub",
                        "subagent__send",
                        {
                            "subagent_id": sub_id_holder[0],
                            "message": "群友已确认使用 JSON 格式",
                            "message_ids": ["m3"],
                        },
                    )
                ),
            )
        # 4. 子代理完成后唤醒主代理 -> 交付群友
        if "已完成 JSON 导出脚本" in dump and "全部搞定" not in dump:
            return httpx.Response(
                200,
                json=_tool_calls(
                    (
                        "m-deliver",
                        "qq__send_message",
                        {"parts": [{"type": "text", "text": "全部搞定，已按 JSON 完成导出脚本！"}]},
                    )
                ),
            )
        # 5. 后续新轮次：主代理按需用 skill__list / skill__load / memory__search / qq__search_history 复用经验
        if "复查一下导出规范和历史记录" in dump:
            if "s-recheck-skill" not in dump:
                return httpx.Response(
                    200,
                    json=_tool_calls(
                        ("s-recheck-skill", "skill__list", {"source": "learned"}),
                        ("s-recheck-load", "skill__load", {"name": "json-exporter"}),
                        ("s-recheck-mem", "memory__search", {"query": "JSON"}),
                        ("s-recheck-hist", "qq__search_history", {"query": "导出"}),
                    ),
                )
            if "m-final-ok" not in dump:
                assert "export_json.py" in dump
                assert "群A导出格式偏好" in dump
                assert "m2" in dump or "m3" in dump
                final_done.set()
                return httpx.Response(
                    200,
                    json=_tool_calls(
                        (
                            "m-final-ok",
                            "qq__send_message",
                            {"parts": [{"type": "text", "text": "已核对自建技能、群记忆与历史记录，一切就绪。"}]},
                        )
                    ),
                )
            return httpx.Response(200, json=answer("chat_completions", "已完成复查交付。"))
        return httpx.Response(200, json=answer("chat_completions", "本轮不发言。"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_fn)) as client:
        runtime = AgentRuntime(
            store,
            registry,
            hub,
            session_factory=lambda *a: ModelSession(*a, client=client),
        )
        runtime.memory = mem_service
        runtime.workspace_root_fn = lambda: ws_dir
        manager = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            get_napcat=hub.bot_connection,
            on_wake=runtime.wake_subagent,
            on_record=runtime.record,
            on_media=runtime.attach_generated_media,
            get_parent_session_id=runtime.session_id_for,
            get_parent_cache_session_id=runtime.cache_session_id_for,
            workspace_root_fn=lambda: ws_dir,
        )
        runtime.subagents = manager
        for t in subagent_tools(manager):
            registry.add(t)

        try:
            # 1. 收到 m2（带引用 m1），启动主会话 -> 派生工程子代理 -> 子代理挂起请求澄清 -> 主代理发问
            msg_m2 = Message(
                scope=scope_a,
                message_id="m2",
                sender_id="u1",
                sender_name="小王",
                time=now_ts - 10,
                segments=[
                    {"type": "reply", "data": {"id": "m1"}},
                    {"type": "at", "data": {"qq": "bot"}},
                    {"type": "text", "data": {"text": "请帮我写这个导出脚本并整理成复用模板"}},
                ],
            )
            await runtime.receive(msg_m2)
            await asyncio.wait_for(need_input_sent.wait(), timeout=5.0)
            # 等待主代理发完询问消息
            for _ in range(50):
                if any("需要确认导出格式" in t for t in sent_texts) and scope_a.key not in runtime.workers:
                    break
                await asyncio.sleep(0.05)

            assert len(manager.records) == 1
            sub_rec = next(iter(manager.records.values()))
            sub_id_holder.append(sub_rec.id)
            assert sub_rec.state == "waiting_input"
            assert all(m == "codex-eng" for m in sub_models_seen)

            # 2. 群友回复 m3 确认使用 JSON -> 主代理调 subagent__send -> 子代理原上下文续跑沉淀技能与记忆 -> 完成后唤醒主代理交付
            msg_m3 = Message(
                scope=scope_a,
                message_id="m3",
                sender_id="u1",
                sender_name="小王",
                time=now_ts,
                segments=[
                    {"type": "at", "data": {"qq": "bot"}},
                    {"type": "text", "data": {"text": "我们统一用 JSON 导出"}},
                ],
            )
            msg_store["m3"] = {
                "message_id": "m3",
                "message_type": "group",
                "group_id": "a",
                "sender": {"user_id": "u1", "nickname": "小王"},
                "time": now_ts,
                "message": [seg for seg in msg_m3.segments],
            }
            await runtime.receive(msg_m3)
            for _ in range(80):
                if any("全部搞定" in t for t in sent_texts) and scope_a.key not in runtime.workers:
                    break
                await asyncio.sleep(0.05)

            assert sub_rec.state == "completed"
            assert any("全部搞定" in t for t in sent_texts)

            # 等待后台旁路消息归档全部落库
            if runtime._archive_tasks:
                await asyncio.gather(*list(runtime._archive_tasks))

            # 3. 同一热会话新一轮：验证主代理能按需检索新技能、新记忆与历史消息，且热会话 system 字节级稳定！
            msg_m4 = Message(
                scope=scope_a,
                message_id="m4",
                sender_id="u1",
                sender_name="小王",
                time=now_ts + 5,
                segments=[
                    {"type": "at", "data": {"qq": "bot"}},
                    {"type": "text", "data": {"text": "复查一下导出规范和历史记录"}},
                ],
            )
            await runtime.receive(msg_m4)
            await asyncio.wait_for(final_done.wait(), timeout=5.0)
            if task := runtime.workers.get(scope_a.key):
                await task

            assert any("已核对自建技能" in t for t in sent_texts)
            # 热会话期间所有轮次的 system 提示词必须严格一致（KV 前缀缓存稳定）
            assert len(set(main_systems)) == 1
        finally:
            await manager.close()
            await runtime.close()
            await ws_service.close()
