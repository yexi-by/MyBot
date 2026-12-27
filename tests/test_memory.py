"""阶段二回归测试：长期记忆群/私聊隔离、FTS5 中英文检索与重建、工作区保护、消息归档与 WebUI 接口。"""

from __future__ import annotations

import time
from pathlib import Path

import tomlkit
from fastapi.testclient import TestClient
from test_mybot_core import FakeConnection, FakeHub, make_store

from mybot.contracts import ConversationScope, JsonObject, JsonValue, Message, ToolContext
from mybot.memory import MemoryService
from mybot.memory import build_tools as memory_tools
from mybot.napcat.tools import build_tools as napcat_tools
from mybot.registry import ToolRegistry
from mybot.runtime import AgentRuntime
from mybot.web import create_app
from mybot.workspace import WorkspaceService
from mybot.workspace import build_tools as workspace_tools


def _enable_memory_and_workspace(tmp_path: Path):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    store = make_store(cfg_dir)
    store.settings.workspace.enabled = True
    store.settings.workspace.root = str(ws_dir)
    store.settings.memory.enabled = True
    store.settings.groups["a"].policy.categories["memory"] = True
    store.settings.groups["a"].policy.categories["workspace"] = True
    store.settings.groups["b"] = store.settings.groups["a"].model_copy(deep=True)
    store.settings.private.enabled = True
    store.settings.private.policy.categories["memory"] = True
    return store, ws_dir


async def test_memory_scope_isolation_and_cross_scope_policy(tmp_path: Path) -> None:
    store, ws_dir = _enable_memory_and_workspace(tmp_path)
    service = MemoryService(
        lambda: store.settings,
        workspace_root_fn=lambda: ws_dir,
        config_root=store.root,
    )
    registry = ToolRegistry(lambda: store.settings)
    for tool in memory_tools(service):
        registry.add(tool)

    scope_a = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    scope_b = ConversationScope(bot_id="bot", kind="group", peer_id="b")
    scope_p1 = ConversationScope(bot_id="bot", kind="private", peer_id="1001")
    scope_p2 = ConversationScope(bot_id="bot", kind="private", peer_id="1002")

    ctx_a = ToolContext(scope_a, "t-a", FakeConnection())
    ctx_b = ToolContext(scope_b, "t-b", FakeConnection())
    ctx_p1 = ToolContext(scope_p1, "t-p1", FakeConnection())
    ctx_p2 = ToolContext(scope_p2, "t-p2", FakeConnection())

    # 群 A 写入记忆
    w_a = await registry.execute(
        ctx_a,
        "memory__write",
        {
            "id": "group-a-secret",
            "title": "群A部署约定",
            "category": "project",
            "tags": ["部署", "docker"],
            "content": "群A服务器地址为 internal-a，每周五发版。",
            "source_message_ids": ["m-100"],
        },
    )
    assert w_a.status == "ok"

    # 私聊 1001 写入偏好
    w_p1 = await registry.execute(
        ctx_p1,
        "memory__write",
        {
            "id": "p1-pref",
            "title": "饮品偏好",
            "category": "preference",
            "tags": ["茶"],
            "content": "喜欢无糖乌龙茶。",
        },
    )
    assert w_p1.status == "ok"

    # 群 B 检索不到群 A 的任何记忆
    s_b = await registry.execute(ctx_b, "memory__search", {"query": "发版"})
    assert s_b.status == "ok" and isinstance(s_b.data, dict)
    assert s_b.data["total"] == 0

    # 私聊 1002 检索不到私聊 1001 的记忆
    s_p2 = await registry.execute(ctx_p2, "memory__search", {"query": "乌龙茶"})
    assert s_p2.status == "ok" and isinstance(s_p2.data, dict)
    assert s_p2.data["total"] == 0

    # 未开 cross_groups 时，群 B 尝试跨群读取群 A 记忆被严格拒绝
    cross_denied = await registry.execute(
        ctx_b, "memory__search", {"query": "发版", "target_group_id": "a"}
    )
    assert cross_denied.status == "error" and cross_denied.error_type == "PermissionDenied"

    # 开启 cross_groups=["a"] 后允许群 B 读取群 A
    store.settings.groups["b"].policy.cross_groups = ["a"]
    cross_ok = await registry.execute(
        ctx_b, "memory__search", {"query": "发版", "target_group_id": "a"}
    )
    assert cross_ok.status == "ok" and isinstance(cross_ok.data, dict)
    assert cross_ok.data["total"] == 1


async def test_memory_crud_fts5_zh_en_and_index_rebuild(tmp_path: Path) -> None:
    store, ws_dir = _enable_memory_and_workspace(tmp_path)
    service = MemoryService(
        lambda: store.settings,
        workspace_root_fn=lambda: ws_dir,
        config_root=store.root,
    )
    registry = ToolRegistry(lambda: store.settings)
    for tool in memory_tools(service):
        registry.add(tool)
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope, "t-1", FakeConnection())

    # 创建中英文混合记忆
    created = await registry.execute(
        ctx,
        "memory__write",
        {
            "id": "cat-note",
            "title": "橘猫饲养记录",
            "category": "fact",
            "tags": ["猫", "pet"],
            "content": "群主养了一只橘猫，名字叫 Mochi，使用 FastAPI 写监控。",
            "source_message_ids": ["msg-1"],
        },
    )
    assert created.status == "ok"

    # 局部修订并追加 source_message_ids（自动去重合并）
    edited = await registry.execute(
        ctx,
        "memory__write",
        {
            "id": "cat-note",
            "old_string": "使用 FastAPI 写监控",
            "new_string": "使用 FastAPI 和 SQLite 写宠物监控",
            "source_message_ids": ["msg-1", "msg-2"],
        },
    )
    assert edited.status == "ok" and isinstance(edited.data, dict)
    assert edited.data["source_message_ids"] == ["msg-1", "msg-2"]

    # 1 字中文、2 字中文、长中文短语与英文均能精准命中
    for kw in ("猫", "橘猫", "宠物监控", "FastAPI", "Mochi"):
        res = await registry.execute(ctx, "memory__search", {"query": kw})
        assert res.status == "ok" and isinstance(res.data, dict)
        assert res.data["total"] == 1, f"关键词 {kw!r} 未命中"

    # 读取全文
    read_res = await registry.execute(ctx, "memory__read", {"ids": ["cat-note", "non-exist"]})
    assert read_res.status == "ok" and isinstance(read_res.data, dict)
    read_items = read_res.data["items"]
    assert isinstance(read_items, list) and len(read_items) == 1
    assert read_res.data["missing"] == ["non-exist"]

    # 物理删除 SQLite 索引文件，验证自动从 Markdown 真相源重建
    db_file = ws_dir / ".memory" / "index.sqlite3"
    assert db_file.is_file()
    db_file.unlink()
    assert not db_file.exists()

    after_rebuild = await registry.execute(ctx, "memory__search", {"query": "宠物监控"})
    assert after_rebuild.status == "ok" and isinstance(after_rebuild.data, dict)
    assert after_rebuild.data["total"] == 1
    assert db_file.is_file()

    # 删除记忆后检索归零
    del_res = await registry.execute(ctx, "memory__delete", {"id": "cat-note"})
    assert del_res.status == "ok" and isinstance(del_res.data, dict)
    assert del_res.data["deleted"] is True
    empty_res = await registry.execute(ctx, "memory__search", {"query": "宠物监控"})
    assert empty_res.status == "ok" and isinstance(empty_res.data, dict)
    assert empty_res.data["total"] == 0


async def test_workspace_tools_and_cleanup_protect_memory_and_skill_history(tmp_path: Path) -> None:
    store, ws_dir = _enable_memory_and_workspace(tmp_path)
    ws_service = WorkspaceService(lambda: store.settings.workspace, config_root=store.root)
    mem_service = MemoryService(
        lambda: store.settings,
        workspace_root_fn=lambda: ws_service.workspace().root,
        config_root=store.root,
    )
    mem_service.write_memory(
        "group",
        "a",
        entry_id="keep-me",
        title="不能被工作区误删",
        content="重要记忆内容",
    )
    # 同时准备 .skill_history、skills 与普通文件
    ws_root = ws_service.workspace().root
    (ws_root / ".skill_history" / "demo").mkdir(parents=True, exist_ok=True)
    (ws_root / ".skill_history" / "demo" / "snap.txt").write_text("snap", encoding="utf-8")
    (ws_root / "skills" / "demo").mkdir(parents=True, exist_ok=True)
    (ws_root / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nbody\n", encoding="utf-8")
    (ws_root / "temp_build.txt").write_text("remove me", encoding="utf-8")

    registry = ToolRegistry(lambda: store.settings)
    for t in workspace_tools(ws_service):
        registry.add(t)
    ctx = ToolContext(
        ConversationScope(bot_id="bot", kind="group", peer_id="a"), "t-ws", FakeConnection()
    )

    # workspace__* 文件工具禁止读、写、改、列、搜、删 .memory 与 .skill_history
    blocked_calls: tuple[tuple[str, JsonObject], ...] = (
        ("workspace__read_file", {"path": ".memory/scopes/group/a/keep-me.md"}),
        ("workspace__write_file", {"path": ".memory/hack.md", "content": "x", "overwrite": True}),
        ("workspace__delete_path", {"path": ".memory", "recursive": True}),
        ("workspace__delete_path", {"path": ".skill_history/demo/snap.txt"}),
        ("workspace__list_files", {"path": ".memory"}),
        ("workspace__search_files", {"path": ".memory", "query": "重要"}),
    )
    for tool_name, args in blocked_calls:
        res = await registry.execute(ctx, tool_name, args)
        assert res.status == "error", f"{tool_name}({args}) 应当被拒绝"

    # 根目录全工作区搜索（即使 include_hidden=True 或显式传 glob=".memory/**"）也不能泄露 .memory 与 .skill_history
    search_all = await registry.execute(
        ctx, "workspace__search_files", {"query": "重要记忆内容", "include_hidden": True}
    )
    assert search_all.status == "ok" and isinstance(search_all.data, dict)
    assert search_all.data["total"] == 0

    search_glob_bypass = await registry.execute(
        ctx,
        "workspace__search_files",
        {"query": "重要记忆内容", "glob": ".memory/**", "include_hidden": True},
    )
    assert search_glob_bypass.status == "ok" and isinstance(search_glob_bypass.data, dict)
    assert search_glob_bypass.data["total"] == 0

    # workspace__exec 也禁止把 .memory / .skill_history 设为 cwd
    exec_blocked = await registry.execute(
        ctx, "workspace__exec", {"command": "echo hi", "cwd": ".memory"}
    )
    assert exec_blocked.status == "error"

    # 若工作区内出现指向 .memory 的符号链接，list_files 与 cleanup("selected") 均须拦截
    link = ws_root / "link_to_mem"
    try:
        link.symlink_to(ws_root / ".memory" / "scopes" / "group" / "a", target_is_directory=True)
    except OSError:
        pass
    else:
        list_via_link = await registry.execute(ctx, "workspace__list_files", {"path": "link_to_mem"})
        assert list_via_link.status == "error"
        import pytest

        with pytest.raises(ValueError):
            await ws_service.cleanup("selected", ["link_to_mem/keep-me.md"], confirmed=True)
        link.unlink()

    # cleanup("all") 清除普通文件，豁免 .memory、.skill_history 和 skills
    await ws_service.cleanup("all", [], confirmed=True)
    assert not (ws_root / "temp_build.txt").exists()
    assert (ws_root / ".memory" / "scopes" / "group" / "a" / "keep-me.md").is_file()
    assert (ws_root / ".skill_history" / "demo" / "snap.txt").is_file()
    assert (ws_root / "skills" / "demo" / "SKILL.md").is_file()
    await ws_service.close()


async def test_message_archive_search_history_and_should_wake_local_hit(tmp_path: Path) -> None:
    store, ws_dir = _enable_memory_and_workspace(tmp_path)
    mem_service = MemoryService(
        lambda: store.settings,
        workspace_root_fn=lambda: ws_dir,
        config_root=store.root,
    )
    registry = ToolRegistry(lambda: store.settings)
    for t in memory_tools(mem_service):
        registry.add(t)

    get_msg_calls: list[str] = []

    class _TrackingConn:
        async def call(
            self, action: str, params: JsonObject, *, timeout: float | None = None
        ) -> JsonValue:
            _ = timeout
            if action == "get_msg":
                get_msg_calls.append(str(params.get("message_id", "")))
                return {}
            if action == "send_group_msg":
                return {"message_id": "bot-msg-99"}
            return {}

    conn = _TrackingConn()

    def _on_sent(msg: Message) -> None:
        mem_service.archive_messages([msg])

    for t in napcat_tools(store.settings.napcat, on_sent=_on_sent):
        registry.add(t)

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    hub = FakeHub()
    hub.bot_connection = lambda _bot_id: conn  # type: ignore[method-assign]
    runtime = AgentRuntime(store, registry, hub)
    runtime.memory = mem_service

    # 1. 归档普通群消息（含图片大 base64 字段，验证归档不落 base64 只落摘要）
    now_ts = int(time.time())
    incoming = Message(
        scope=scope,
        message_id="u-msg-1",
        sender_id="10086",
        sender_name="阿强",
        time=now_ts - 60,
        segments=[
            {"type": "text", "data": {"text": "今晚八点开会讨论部署方案"}},
            {"type": "image", "data": {"file": "base64://AAAABBBBCCCC", "summary": "架构图"}},
        ],
    )
    assert mem_service.archive_messages([incoming]) == 1

    # 2. 机器人调用 qq__send_message 发送消息 -> 回执自动补录归档
    ctx = ToolContext(scope, "t-send", conn)
    send_res = await registry.execute(
        ctx,
        "qq__send_message",
        {"parts": [{"type": "text", "text": "收到，我会提前准备好部署清单"}]},
    )
    assert send_res.status == "ok"

    # 3. qq__search_history 按关键词 / 发送者 / 时间范围检索
    q_kw = await registry.execute(ctx, "qq__search_history", {"query": "部署方案"})
    assert q_kw.status == "ok" and isinstance(q_kw.data, dict)
    assert q_kw.data["total"] == 1
    kw_items = q_kw.data["items"]
    assert isinstance(kw_items, list) and len(kw_items) == 1
    hit = kw_items[0]
    assert isinstance(hit, dict)
    assert hit["message_id"] == "u-msg-1"
    assert "架构图" in str(hit.get("media_summary", ""))
    assert "AAAABBBB" not in str(hit)

    q_sender = await registry.execute(ctx, "qq__search_history", {"sender_id": "bot"})
    assert q_sender.status == "ok" and isinstance(q_sender.data, dict)
    assert q_sender.data["total"] == 1
    sender_items = q_sender.data["items"]
    assert isinstance(sender_items, list) and isinstance(sender_items[0], dict)
    assert sender_items[0]["message_id"] == "bot-msg-99"

    # 4. should_wake 引用机器人归档消息时，直接命中本地归档返回 True，零次调用 NapCat get_msg！
    reply_to_bot = Message(
        scope=scope,
        message_id="u-msg-2",
        sender_id="10086",
        sender_name="阿强",
        time=now_ts,
        segments=[
            {"type": "reply", "data": {"id": "bot-msg-99"}},
            {"type": "text", "data": {"text": "辛苦啦"}},
        ],
    )
    assert await runtime.should_wake(reply_to_bot) is True
    assert get_msg_calls == []

    # 引用非机器人归档消息时，本地判定直接跳过，也不调用 get_msg
    reply_to_user = Message(
        scope=scope,
        message_id="u-msg-3",
        sender_id="10087",
        sender_name="阿珍",
        time=now_ts,
        segments=[
            {"type": "reply", "data": {"id": "u-msg-1"}},
            {"type": "text", "data": {"text": "我准时到"}},
        ],
    )
    assert await runtime.should_wake(reply_to_user) is False
    assert get_msg_calls == []


def test_memory_web_api_crud_and_optimistic_lock_409(tmp_path: Path) -> None:
    store, _ws_dir = _enable_memory_and_workspace(tmp_path)
    store.path.write_text(
        tomlkit.dumps(store.settings.model_dump(mode="json", exclude_none=True)),
        encoding="utf-8",
    )
    store.reload()

    app = create_app(store.path, connect_mcp=False)
    with TestClient(app) as client:
        scopes_resp = client.get("/api/memory/scopes")
        assert scopes_resp.status_code == 200
        assert scopes_resp.json()["available"] is True

        # 新建记忆
        created = client.put(
            "/api/memory/entry",
            json={
                "scope_kind": "group",
                "peer_id": "a",
                "title": "控制台记忆测试",
                "category": "event",
                "tags": ["测试", "web"],
                "content": "初始正文内容",
                "sha": None,
            },
        )
        assert created.status_code == 200
        entry = created.json()
        eid = entry["id"]
        sha1 = entry["sha"]
        assert entry["title"] == "控制台记忆测试"

        # 列表搜索命中
        listed = client.get(
            "/api/memory/entries",
            params={"scope_kind": "group", "peer_id": "a", "query": "控制台"},
        )
        assert listed.status_code == 200 and listed.json()["total"] == 1

        # 正常乐观锁保存原始 Markdown
        updated = client.put(
            "/api/memory/entry",
            json={
                "scope_kind": "group",
                "peer_id": "a",
                "id": eid,
                "raw": entry["raw"].replace("初始正文内容", "修订后的正文内容"),
                "sha": sha1,
            },
        )
        assert updated.status_code == 200
        sha2 = updated.json()["sha"]
        assert sha2 != sha1

        # 使用旧 sha 保存触发 409 冲突
        conflict = client.put(
            "/api/memory/entry",
            json={
                "scope_kind": "group",
                "peer_id": "a",
                "id": eid,
                "raw": entry["raw"],
                "sha": sha1,
            },
        )
        assert conflict.status_code == 409
        assert conflict.json()["sha"] == sha2

        # 删除后查不到
        deleted = client.delete(
            "/api/memory/entry",
            params={"scope_kind": "group", "peer_id": "a", "id": eid},
        )
        assert deleted.status_code == 200 and deleted.json()["deleted"] is True
        assert (
            client.get(
                "/api/memory/entry",
                params={"scope_kind": "group", "peer_id": "a", "id": eid},
            ).status_code
            == 404
        )


async def test_memory_standalone_root_without_workspace_and_archive_prune(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    mem_dir = tmp_path / "isolated_memory"
    store = make_store(cfg_dir)
    store.settings.workspace.enabled = False
    store.settings.memory.enabled = True
    store.settings.memory.root = str(mem_dir)
    store.settings.memory.archive_max_days = 7
    store.settings.groups["a"].policy.categories["memory"] = True

    service = MemoryService(lambda: store.settings, config_root=store.root)
    registry = ToolRegistry(lambda: store.settings)
    for t in memory_tools(service):
        registry.add(t)

    scope = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    ctx = ToolContext(scope, "t-iso", FakeConnection())

    # 即使未启用共享工作区，只要配置了独立 memory.root 即可正常使用记忆与归档检索
    w = await registry.execute(
        ctx, "memory__write", {"title": "独立目录测试", "content": "物理隔离生效"}
    )
    assert w.status == "ok"
    assert (mem_dir / "scopes" / "group" / "a").is_dir()

    # 归档 1 条超过 7 天的旧消息和 1 条新消息，验证 prune_archive 自动淘汰过期记录
    now = int(time.time())
    old_msg = Message(
        scope=scope,
        message_id="old-1",
        sender_id="u1",
        sender_name="旧人",
        time=now - 10 * 86_400,
        segments=[{"type": "text", "data": {"text": "十天前的旧消息"}}],
    )
    new_msg = Message(
        scope=scope,
        message_id="new-1",
        sender_id="u1",
        sender_name="新人",
        time=now - 60,
        segments=[{"type": "text", "data": {"text": "刚刚的新消息"}}],
    )
    assert service.archive_messages([old_msg, new_msg]) == 2
    removed = service.prune_archive()
    assert removed == 1

    res = await registry.execute(ctx, "qq__search_history", {"query": "消息"})
    assert res.status == "ok" and isinstance(res.data, dict)
    assert res.data["total"] == 1
    items = res.data["items"]
    assert isinstance(items, list) and isinstance(items[0], dict)
    assert items[0]["message_id"] == "new-1"


async def test_memory_bm25_title_weight_like_escaping_yaml_tags_and_archive_disk_reclaim(
    tmp_path: Path,
) -> None:
    import asyncio

    from mybot.memory import _db_footprint_bytes

    store, ws_dir = _enable_memory_and_workspace(tmp_path)
    store.settings.memory.archive_max_bytes = 1_000_000
    service = MemoryService(
        lambda: store.settings,
        workspace_root_fn=lambda: ws_dir,
        config_root=store.root,
    )

    # 1. FTS5 bm25 权重必须准确落在 title(3.0) > body(1.0) 列，而非 UNINDEXED 前三列
    for i in range(5):
        service.write_memory("group", "a", entry_id=f"pad-{i}", title=f"杂项 {i}", content="日常记录")
    service.write_memory(
        "group", "a", entry_id="in-body", title="普通笔记", content="SQLite SQLite 参数说明"
    )
    service.write_memory("group", "a", entry_id="in-title", title="SQLite", content="常规条目")
    ranked = service.search_memories("group", "a", query="SQLite")["items"]
    assert isinstance(ranked, list) and len(ranked) == 2
    assert isinstance(ranked[0], dict) and ranked[0]["id"] == "in-title"

    # 2. 短关键词 LIKE 回退必须转义 % 与 _，不误命中通配结果
    service.write_memory("group", "a", entry_id="pct-ok", title="折扣 5%", content="限时 5%")
    service.write_memory("group", "a", entry_id="pct-no", title="编号 599", content="型号 599")
    service.write_memory("group", "a", entry_id="us-ok", title="前缀 a_", content="a_1")
    service.write_memory("group", "a", entry_id="us-no", title="前缀 ab", content="ab1")
    pct_hits = service.search_memories("group", "a", query="5%")["items"]
    us_hits = service.search_memories("group", "a", query="a_")["items"]
    assert isinstance(pct_hits, list) and [i["id"] for i in pct_hits if isinstance(i, dict)] == ["pct-ok"]
    assert isinstance(us_hits, list) and [i["id"] for i in us_hits if isinstance(i, dict)] == ["us-ok"]

    # 3. YAML 非引号流式列表 tags: [偏好, 部署] 正确解析
    yaml_saved = service.save_raw_markdown_for_web(
        "group",
        "a",
        entry_id="yaml-flow",
        raw_content="---\ntitle: 流式标签测试\ntags: [偏好, 部署]\n---\n内容\n",
        expected_sha=None,
    )
    assert yaml_saved["tags"] == ["偏好", "部署"]

    # 4. 多群并发归档超 archive_max_bytes 后真正通过 VACUUM 回收磁盘占用，且再次 prune 不误删剩余新记录
    now = int(time.time())
    scope_a = ConversationScope(bot_id="bot", kind="group", peer_id="a")
    scope_b = ConversationScope(bot_id="bot", kind="group", peer_id="b")

    def _batch(scope: ConversationScope, prefix: str, count: int) -> list[Message]:
        return [
            Message(
                scope=scope,
                message_id=f"{prefix}-{i}",
                sender_id="u1",
                sender_name="并发成员",
                time=now + i,
                segments=[{"type": "text", "data": {"text": f"{prefix}-{i} " + ("数据块" * 120)}}],
            )
            for i in range(count)
        ]

    await asyncio.gather(
        asyncio.to_thread(service.archive_messages, _batch(scope_a, "ga", 350)),
        asyncio.to_thread(service.archive_messages, _batch(scope_b, "gb", 350)),
        asyncio.to_thread(service.search_memories, "group", "a", query="SQLite"),
    )
    service.prune_archive()
    db_path = service.root() / "index.sqlite3"
    footprint = _db_footprint_bytes(db_path)
    assert footprint <= store.settings.memory.archive_max_bytes
    # 再次清理不应继续误删健康数据
    assert service.prune_archive() == 0
    # 仍有最新归档可检索
    hist_a = service.search_history(scope_a, query="数据块")
    hist_b = service.search_history(scope_b, query="数据块")
    total_a, total_b = hist_a["total"], hist_b["total"]
    assert isinstance(total_a, int) and isinstance(total_b, int) and total_a + total_b > 0
