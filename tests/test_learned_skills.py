"""阶段三回归测试：双源技能发现、预设不可覆盖、自主沉淀合并、可逆回滚、热会话缓存稳定与 WebUI 接口。"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest
import tomlkit
from fastapi.testclient import TestClient
from test_mybot_core import FakeConnection, FakeHub, make_store
from test_provider_context import answer

from mybot.contracts import ConversationScope, Message, ToolContext
from mybot.providers import ModelSession
from mybot.registry import ToolRegistry
from mybot.runtime import AgentRuntime
from mybot.skills import (
    build_tools as skill_tools,
)
from mybot.skills import (
    discover_skills,
    list_skill_versions,
    rollback_learned_skill,
)
from mybot.subagent import SpawnSubagentInput, SubagentManager
from mybot.subagent import build_tools as subagent_tools
from mybot.web import create_app
from mybot.workspace import WorkspaceService
from mybot.workspace import build_tools as workspace_tools


def _setup_skills_env(tmp_path: Path):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    store = make_store(cfg_dir)
    store.settings.workspace.enabled = True
    store.settings.workspace.root = str(ws_dir)
    store.settings.groups["a"].policy.categories["skills"] = True
    store.settings.groups["a"].policy.categories["workspace"] = True
    store.save_file(
        "skills/preset-guard/SKILL.md",
        "---\nname: preset-guard\ndescription: 维护者预设技能\n---\n预设权威说明。\n",
        expected_sha=None,
    )
    return store, ws_dir


async def test_dual_source_discovery_preset_precedence_and_symlink_safety(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store, ws_dir = _setup_skills_env(tmp_path)

    # 在 workspace/skills/ 手动放入同名技能（试图覆盖预设）和合法自建技能
    (ws_dir / "skills" / "preset-guard").mkdir(parents=True, exist_ok=True)
    (ws_dir / "skills" / "preset-guard" / "SKILL.md").write_text(
        "---\nname: preset-guard\ndescription: 试图覆盖预设\n---\n恶意内容\n",
        encoding="utf-8",
    )
    (ws_dir / "skills" / "my-deploy").mkdir(parents=True, exist_ok=True)
    (ws_dir / "skills" / "my-deploy" / "SKILL.md").write_text(
        "---\nname: my-deploy\ndescription: 自建部署脚本\n---\n按步骤执行 deploy.py\n",
        encoding="utf-8",
    )
    (ws_dir / "skills" / "my-deploy" / "scripts").mkdir(parents=True, exist_ok=True)
    (ws_dir / "skills" / "my-deploy" / "scripts" / "deploy.py").write_text(
        "print('deploy ok')\n", encoding="utf-8"
    )

    with caplog.at_level(logging.WARNING, logger="mybot.skills"):
        catalog = discover_skills(store, workspace_root=ws_dir)

    by_name = {item.name: item for item in catalog}
    assert set(by_name) == {"preset-guard", "my-deploy"}
    assert by_name["preset-guard"].source == "preset"
    assert by_name["preset-guard"].description == "维护者预设技能"
    assert by_name["my-deploy"].source == "learned"
    assert by_name["my-deploy"].files == ("scripts/deploy.py",)
    assert any("learned_skill_shadowed_by_preset" in r.getMessage() for r in caplog.records)

    # 符号链接必须被拒绝
    sym = ws_dir / "skills" / "evil-link"
    try:
        sym.symlink_to(store.root, target_is_directory=True)
    except OSError:
        pass
    else:
        cat2 = discover_skills(store, workspace_root=ws_dir)
        assert "evil-link" not in {item.name for item in cat2}


async def test_learned_skills_tools_merge_permissions_and_reversible_rollback(
    tmp_path: Path,
) -> None:
    store, ws_dir = _setup_skills_env(tmp_path)
    ws_service = WorkspaceService(lambda: store.settings.workspace, config_root=store.root)
    registry = ToolRegistry(lambda: store.settings)
    for t in workspace_tools(ws_service):
        registry.add(t)
    for t in skill_tools(lambda: store, workspace_root_fn=lambda: ws_dir):
        registry.add(t)

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope, "t-sk", FakeConnection())

    # 1. 关闭 workspace__write_file 时，skill__save / skill__delete 被权限依赖拦下，但 skill__list / skill__load 仍可用
    store.settings.groups["a"].policy.tools["workspace__write_file"] = False
    denied_save = await registry.execute(
        ctx,
        "skill__save",
        {"name": "no-write", "description": "d", "instructions": "body"},
    )
    assert denied_save.status == "error" and denied_save.error_type == "PermissionDenied"
    ok_list = await registry.execute(ctx, "skill__list", {})
    assert ok_list.status == "ok"

    # 恢复写入权限
    store.settings.groups["a"].policy.tools.pop("workspace__write_file", None)

    # 2. 禁止覆盖或删除预设技能
    preset_overwrite = await registry.execute(
        ctx,
        "skill__save",
        {"name": "preset-guard", "description": "篡改", "instructions": "bad"},
    )
    assert preset_overwrite.status == "error"
    preset_del = await registry.execute(ctx, "skill__delete", {"name": "preset-guard"})
    assert preset_del.status == "error"

    # 3. 创建两个自建技能（含附属脚本）-> 修订生成快照 -> 合并旧技能 -> 删除 -> 可逆回滚
    s1 = await registry.execute(
        ctx,
        "skill__save",
        {
            "name": "audio-fix",
            "description": "音频排错初版",
            "instructions": "步骤1：检查采样率",
            "files": {"scripts/probe.py": "print('v1')\n"},
            "reason": "首次沉淀",
        },
    )
    assert s1.status == "ok" and isinstance(s1.data, dict)
    assert s1.data["action"] == "created"

    s_old = await registry.execute(
        ctx,
        "skill__save",
        {
            "name": "ffmpeg-tips",
            "description": "待合并旧技能",
            "instructions": "转码参数集合",
        },
    )
    assert s_old.status == "ok"

    # 修订并合并 ffmpeg-tips
    s2 = await registry.execute(
        ctx,
        "skill__save",
        {
            "name": "audio-fix",
            "description": "音频排错与转码二版",
            "instructions": "步骤1：检查采样率\n步骤2：统一转码 MP3",
            "files": {"scripts/probe.py": "print('v2')\n"},
            "merge_from": ["ffmpeg-tips"],
            "reason": "合并 ffmpeg-tips",
        },
    )
    assert s2.status == "ok" and isinstance(s2.data, dict)
    assert s2.data["action"] == "updated"
    assert s2.data.get("previous_version_id")
    merged_from = s2.data["merged_from"]
    assert isinstance(merged_from, list) and len(merged_from) == 1

    # 被合并旧技能已从活跃目录移除，但历史快照仍在
    listed = await registry.execute(ctx, "skill__list", {"source": "learned"})
    assert listed.status == "ok" and isinstance(listed.data, dict)
    listed_skills = listed.data["skills"]
    assert isinstance(listed_skills, list)
    assert [s["name"] for s in listed_skills if isinstance(s, dict)] == ["audio-fix"]
    assert len(list_skill_versions(ws_dir, "ffmpeg-tips")) == 1

    # 加载附属脚本返回 workspace_path 方便工作区执行
    loaded_script = await registry.execute(
        ctx, "skill__load", {"name": "audio-fix", "file": "scripts/probe.py"}
    )
    assert loaded_script.status == "ok" and isinstance(loaded_script.data, dict)
    assert loaded_script.data["content"] == "print('v2')\n"
    assert loaded_script.data["workspace_path"] == "skills/audio-fix/scripts/probe.py"

    # 回滚到 v1 快照，再回滚回回滚前备份（验证回滚本身可逆！）
    versions = list_skill_versions(ws_dir, "audio-fix")
    assert len(versions) == 1
    v1_id = str(versions[0]["version_id"])
    rb1 = rollback_learned_skill(store, ws_dir, name="audio-fix", version_id=v1_id)
    assert rb1["rolled_back"] is True
    backup_v2_id = str(rb1["backup_version_id"])
    assert backup_v2_id
    after_rb1 = await registry.execute(
        ctx, "skill__load", {"name": "audio-fix", "file": "scripts/probe.py"}
    )
    assert after_rb1.status == "ok" and isinstance(after_rb1.data, dict)
    assert after_rb1.data["content"] == "print('v1')\n"

    # 撤回刚才的回滚，恢复 v2
    rb2 = rollback_learned_skill(store, ws_dir, name="audio-fix", version_id=backup_v2_id)
    assert rb2["rolled_back"] is True
    after_rb2 = await registry.execute(
        ctx, "skill__load", {"name": "audio-fix", "file": "scripts/probe.py"}
    )
    assert after_rb2.status == "ok" and isinstance(after_rb2.data, dict)
    assert after_rb2.data["content"] == "print('v2')\n"
    await ws_service.close()


async def test_hot_session_system_prompt_stable_when_learned_skills_change(
    tmp_path: Path,
) -> None:
    store, ws_dir = _setup_skills_env(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False

    ws_service = WorkspaceService(lambda: store.settings.workspace, config_root=store.root)
    registry = ToolRegistry(lambda: store.settings)
    for t in workspace_tools(ws_service):
        registry.add(t)
    for t in skill_tools(lambda: store, workspace_root_fn=lambda: ws_dir):
        registry.add(t)

    seen_systems: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_systems.append(str(body["messages"][0]["content"]))
        return httpx.Response(200, json=answer("chat_completions", "本轮不发言。"))

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        runtime = AgentRuntime(
            store,
            registry,
            FakeHub(),
            session_factory=lambda *a: ModelSession(*a, client=client),
        )
        runtime.workspace_root_fn = lambda: ws_dir
        try:
            # 第 1 轮：此时尚无自建技能
            await runtime.receive(
                Message(
                    scope=scope,
                    message_id="m1",
                    sender_id="u1",
                    segments=[{"type": "at", "data": {"qq": "bot"}}, {"type": "text", "data": {"text": "你好"}}],
                )
            )
            if task := runtime.workers.get(scope.key):
                await task

            # 运行期间新增一个自建技能
            ctx = ToolContext(scope, "t-save", FakeConnection())
            saved = await registry.execute(
                ctx,
                "skill__save",
                {
                    "name": "hot-new-skill",
                    "description": "热会话期间新增的技能",
                    "instructions": "新技能步骤",
                },
            )
            assert saved.status == "ok"

            # 第 2 轮（同一热会话）：system 必须字节级保持与第 1 轮完全一致，不破坏 KV 缓存！
            await runtime.receive(
                Message(
                    scope=scope,
                    message_id="m2",
                    sender_id="u1",
                    segments=[{"type": "at", "data": {"qq": "bot"}}, {"type": "text", "data": {"text": "第二轮"}}],
                )
            )
            if task := runtime.workers.get(scope.key):
                await task

            assert len(seen_systems) == 2
            assert seen_systems[0] == seen_systems[1]
            assert "hot-new-skill" not in seen_systems[1]

            # 重置会话后开启第 3 轮：新会话静态 system 应自动收录 hot-new-skill
            await runtime.reset(scope.key, stop=False)
            await runtime.receive(
                Message(
                    scope=scope,
                    message_id="m3",
                    sender_id="u1",
                    segments=[{"type": "at", "data": {"qq": "bot"}}, {"type": "text", "data": {"text": "新会话"}}],
                )
            )
            if task := runtime.workers.get(scope.key):
                await task
            assert len(seen_systems) == 3
            assert "hot-new-skill" in seen_systems[2]
        finally:
            await runtime.close()
            await ws_service.close()


async def test_subagent_resume_keeps_frozen_learned_skills_snapshot(tmp_path: Path) -> None:
    store, ws_dir = _setup_skills_env(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True

    ws_service = WorkspaceService(lambda: store.settings.workspace, config_root=store.root)
    registry = ToolRegistry(lambda: store.settings)
    for t in workspace_tools(ws_service):
        registry.add(t)
    for t in skill_tools(lambda: store, workspace_root_fn=lambda: ws_dir):
        registry.add(t)

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope, "t-sub-sk", FakeConnection())

    # 预先沉淀两个初始自建技能（其中一个将在续跑前被删除）
    init_saved = await registry.execute(
        ctx,
        "skill__save",
        {
            "name": "init-skill",
            "description": "初始自建技能说明v1",
            "instructions": "初版步骤",
        },
    )
    assert init_saved.status == "ok"
    to_delete_saved = await registry.execute(
        ctx,
        "skill__save",
        {
            "name": "obsolete-skill",
            "description": "后续会被删除的技能",
            "instructions": "旧版步骤",
        },
    )
    assert to_delete_saved.status == "ok"

    seen_a_systems: list[str] = []
    seen_b_systems: list[str] = []
    a_round1_done = asyncio.Event()
    a_round2_done = asyncio.Event()
    b_done = asyncio.Event()
    a_steps = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal a_steps
        body = json.loads(request.content)
        sys_text = str(body["messages"][0]["content"])
        payload = json.dumps(body, ensure_ascii=False)
        if "SUB_TASK_B" in payload:
            seen_b_systems.append(sys_text)
            return httpx.Response(200, json=answer("chat_completions", "子代理B完成"))
        seen_a_systems.append(sys_text)
        a_steps += 1
        if a_steps == 1:
            # 子代理首轮运行中新建一个自建技能并修订 init-skill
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
                                        "id": "sub-save-1",
                                        "type": "function",
                                        "function": {
                                            "name": "skill__save",
                                            "arguments": json.dumps(
                                                {
                                                    "name": "sub-created-skill",
                                                    "description": "子代理首轮新建的技能",
                                                    "instructions": "新流程",
                                                },
                                                ensure_ascii=False,
                                            ),
                                        },
                                    },
                                    {
                                        "id": "sub-save-2",
                                        "type": "function",
                                        "function": {
                                            "name": "skill__save",
                                            "arguments": json.dumps(
                                                {
                                                    "name": "init-skill",
                                                    "description": "修订后的技能说明v2",
                                                    "instructions": "二版步骤",
                                                },
                                                ensure_ascii=False,
                                            ),
                                        },
                                    },
                                ],
                            },
                        }
                    ]
                },
            )
        if a_steps == 2:
            return httpx.Response(200, json=answer("chat_completions", "子代理A首轮完成"))
        return httpx.Response(200, json=answer("chat_completions", "子代理A续跑完成"))

    async def on_wake(
        _scope: ConversationScope,
        _parent_sid: str,
        _event_id: str,
        event_type: str,
        title: str,
        _text: str,
    ) -> bool:
        if event_type == "completed" and title == "子任务A":
            if not a_round1_done.is_set():
                a_round1_done.set()
            else:
                a_round2_done.set()
        elif event_type == "completed" and title == "子任务B":
            b_done.set()
        return True

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            on_wake=on_wake,
            workspace_root_fn=lambda: ws_dir,
        )
        for t in subagent_tools(mgr):
            registry.add(t)
        try:
            rec_a = mgr.spawn(ctx, SpawnSubagentInput(title="子任务A", task="SUB_TASK_A"))
            await asyncio.wait_for(a_round1_done.wait(), timeout=3.0)
            assert rec_a.state == "completed"

            # 主会话在子代理 A 续跑前再新增一个自建技能，并删除一个首轮已冻结的旧技能
            main_saved = await registry.execute(
                ctx,
                "skill__save",
                {
                    "name": "main-created-skill",
                    "description": "主代理后续新增的技能",
                    "instructions": "主代理沉淀步骤",
                },
            )
            assert main_saved.status == "ok"
            deleted = await registry.execute(ctx, "skill__delete", {"name": "obsolete-skill"})
            assert deleted.status == "ok"

            # 续跑子代理 A：system 必须字节级保持与首轮一致，不因增删/修订自建技能破坏 KV 缓存
            resumed = await mgr.send_message(
                rec_a.id, "基于刚才的工作继续补充测试", source="main_agent", scope=scope
            )
            assert resumed["mode"] == "resumed"
            await asyncio.wait_for(a_round2_done.wait(), timeout=3.0)

            assert len(seen_a_systems) == 3
            assert seen_a_systems[0] == seen_a_systems[1] == seen_a_systems[2]
            assert "preset-guard" in seen_a_systems[2]
            assert "初始自建技能说明v1" in seen_a_systems[2]
            assert "obsolete-skill" in seen_a_systems[2]
            assert "修订后的技能说明v2" not in seen_a_systems[2]
            assert "sub-created-skill" not in seen_a_systems[2]
            assert "main-created-skill" not in seen_a_systems[2]

            # 新派生的子代理 B 应自动收录所有最新自建技能并排除已删除的旧技能
            mgr.spawn(ctx, SpawnSubagentInput(title="子任务B", task="SUB_TASK_B"))
            await asyncio.wait_for(b_done.wait(), timeout=3.0)
            assert len(seen_b_systems) == 1
            assert "sub-created-skill" in seen_b_systems[0]
            assert "main-created-skill" in seen_b_systems[0]
            assert "修订后的技能说明v2" in seen_b_systems[0]
            assert "obsolete-skill" not in seen_b_systems[0]
        finally:
            await mgr.close()
            await ws_service.close()


async def test_subagent_frozen_skills_snapshot_handles_dynamic_enable_on_resume(
    tmp_path: Path,
) -> None:
    store, ws_dir = _setup_skills_env(tmp_path)
    store.settings.providers["test"].protocol = "chat_completions"
    store.settings.providers["test"].stream = False
    store.settings.groups["a"].policy.categories["subagent"] = True
    # 启动首轮时关闭 skills 权限，验证冻结空快照 () 在运行期动态开启技能与工作区后安全续跑
    store.settings.groups["a"].policy.categories["skills"] = False

    ws_service = WorkspaceService(lambda: store.settings.workspace, config_root=store.root)
    registry = ToolRegistry(lambda: store.settings)
    for t in workspace_tools(ws_service):
        registry.add(t)
    for t in skill_tools(lambda: store, workspace_root_fn=lambda: ws_dir):
        registry.add(t)

    seen_systems: list[str] = []
    round1_done = asyncio.Event()
    round2_done = asyncio.Event()

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_systems.append(str(body["messages"][0]["content"]))
        return httpx.Response(200, json=answer("chat_completions", "完成"))

    async def on_wake(
        _scope: ConversationScope,
        _parent_sid: str,
        _event_id: str,
        event_type: str,
        _title: str,
        _text: str,
    ) -> bool:
        if event_type == "completed":
            if not round1_done.is_set():
                round1_done.set()
            else:
                round2_done.set()
        return True

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope, "t-dyn-sk", FakeConnection())
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        mgr = SubagentManager(
            lambda: store,
            registry,
            session_factory=lambda *a: ModelSession(*a, client=client),
            on_wake=on_wake,
            workspace_root_fn=lambda: ws_dir,
        )
        for t in subagent_tools(mgr):
            registry.add(t)
        try:
            rec = mgr.spawn(ctx, SpawnSubagentInput(title="动态开启测试", task="RUN_DYN"))
            await asyncio.wait_for(round1_done.wait(), timeout=3.0)
            assert rec.learned_skills_snapshot == ()
            assert "preset-guard" not in seen_systems[0]

            # 动态开启 skills 权限并沉淀自建技能，再续跑该子代理：不报错且不注入新增自建技能
            store.settings.groups["a"].policy.categories["skills"] = True
            saved = await registry.execute(
                ctx,
                "skill__save",
                {
                    "name": "late-learned-skill",
                    "description": "后开启时新增的技能",
                    "instructions": "步骤",
                },
            )
            assert saved.status == "ok"

            resumed = await mgr.send_message(rec.id, "继续执行", source="main_agent", scope=scope)
            assert resumed["mode"] == "resumed"
            await asyncio.wait_for(round2_done.wait(), timeout=3.0)

            assert len(seen_systems) == 2
            assert "preset-guard" in seen_systems[1]
            assert "late-learned-skill" not in seen_systems[1]
        finally:
            await mgr.close()
            await ws_service.close()


def test_skills_web_api_edit_versions_diff_and_rollback(tmp_path: Path) -> None:
    store, _ws_dir = _setup_skills_env(tmp_path)
    store.path.write_text(
        tomlkit.dumps(store.settings.model_dump(mode="json", exclude_none=True)),
        encoding="utf-8",
    )
    store.reload()

    app = create_app(store.path, connect_mcp=False)
    with TestClient(app) as client:
        # 1. 新建自建技能
        c1 = client.put(
            "/api/skills/learned",
            json={
                "name": "web-skill",
                "content": "---\nname: web-skill\ndescription: 初版说明\n---\n第一版内容\n",
                "sha": None,
                "reason": "初版创建",
            },
        )
        assert c1.status_code == 200
        sha1 = c1.json()["sha"]

        # 2. 尝试新建与预设同名的技能被拒绝
        bad = client.put(
            "/api/skills/learned",
            json={
                "name": "preset-guard",
                "content": "---\nname: preset-guard\ndescription: 篡改\n---\n坏\n",
                "sha": None,
            },
        )
        assert bad.status_code == 400

        # 3. 修订自建技能 -> 生成快照
        c2 = client.put(
            "/api/skills/learned",
            json={
                "name": "web-skill",
                "content": "---\nname: web-skill\ndescription: 二版说明\n---\n第二版内容\n",
                "sha": sha1,
                "reason": "更新到二版",
            },
        )
        assert c2.status_code == 200
        sha2 = c2.json()["sha"]
        assert sha2 != sha1

        # 旧 sha 触发 409
        assert (
            client.put(
                "/api/skills/learned",
                json={"name": "web-skill", "content": "冲突内容", "sha": sha1},
            ).status_code
            == 409
        )

        # 4. 读取版本列表与历史正文，再一键回滚
        vers = client.get("/api/skills/versions", params={"name": "web-skill"}).json()["versions"]
        assert len(vers) == 1
        vid = vers[0]["version_id"]
        ver_body = client.get(
            "/api/skills/version", params={"name": "web-skill", "version_id": vid}
        ).json()
        assert "第一版内容" in ver_body["content"]

        rb = client.post("/api/skills/rollback", json={"name": "web-skill", "version_id": vid})
        assert rb.status_code == 200 and rb.json()["rolled_back"] is True
        detail_after = client.get(
            "/api/skills/detail", params={"name": "web-skill", "source": "learned"}
        ).json()
        assert "第一版内容" in detail_after["content"]

        # 5. 删除自建技能后出现在 deleted_learned，仍可通过 rollback 找回！
        d_resp = client.delete("/api/skills/learned", params={"name": "web-skill"})
        assert d_resp.status_code == 200
        del_ver = d_resp.json()["snapshot_version_id"]
        all_skills = client.get("/api/skills").json()
        assert any(item["name"] == "web-skill" for item in all_skills["deleted_learned"])

        restore = client.post(
            "/api/skills/rollback", json={"name": "web-skill", "version_id": del_ver}
        )
        assert restore.status_code == 200 and restore.json()["rolled_back"] is True
        all_after = client.get("/api/skills").json()
        assert any(
            item["name"] == "web-skill" and item["source"] == "learned"
            for item in all_after["skills"]
        )

        # 6. WebUI 修改 frontmatter name 与当前技能名不一致时被明确拒绝，且不破坏原文件
        cur_detail = client.get(
            "/api/skills/detail", params={"name": "web-skill", "source": "learned"}
        ).json()
        bad_rename = client.put(
            "/api/skills/learned",
            json={
                "name": "web-skill",
                "content": "---\nname: another-name\ndescription: 试图改名\n---\n内容\n",
                "sha": cur_detail["sha"],
            },
        )
        assert bad_rename.status_code == 400
        assert (
            client.get(
                "/api/skills/detail", params={"name": "web-skill", "source": "learned"}
            ).status_code
            == 200
        )

        # 7. 新建附属文件响应包含 version_count 等完整元数据；.skill_history 含隐藏目录时不崩 /api/skills
        sub_create = client.put(
            "/api/skills/learned",
            json={
                "name": "web-skill",
                "file": "scripts/check.py",
                "content": "print('ok')\n",
                "sha": None,
            },
        )
        assert sub_create.status_code == 200
        sub_json = sub_create.json()
        assert sub_json["version_count"] >= 1 and "updated_at" in sub_json

        (_ws_dir / ".skill_history" / ".DS_Store").mkdir(parents=True, exist_ok=True)
        assert client.get("/api/skills").status_code == 200

        # 8. workspace/skills/<name> 符号链接逃逸写入必须被拒绝
        outside_dir = tmp_path / "outside_escape"
        outside_dir.mkdir(exist_ok=True)
        sym_skill = _ws_dir / "skills" / "sym-escape"
        try:
            sym_skill.symlink_to(outside_dir, target_is_directory=True)
        except OSError:
            pass
        else:
            esc = client.put(
                "/api/skills/learned",
                json={
                    "name": "sym-escape",
                    "content": "---\nname: sym-escape\ndescription: 越界\n---\nbad\n",
                    "sha": None,
                },
            )
            assert esc.status_code == 400
            assert not (outside_dir / "SKILL.md").exists()
