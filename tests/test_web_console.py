"""Web 控制台精简 API 契约测试：移除工作流与闲时压缩接口，透出嵌套子代理字段。"""

from fastapi.testclient import TestClient
from test_mybot_core import make_store

from mybot.contracts import ConversationScope
from mybot.subagent import SubagentRecord
from mybot.web import create_app

DEPRECATED_SUBAGENT_KEYS = (
    "profile",
    "workflow_id",
    "node_key",
    "depends_on",
    "check_in_seconds",
    "retained_bytes",
    "progress",
    "checkpoints",
    "blackboard",
    "stall_warning",
)


def test_removed_workflow_and_compact_routes_absent(tmp_path):
    store = make_store(tmp_path)
    app = create_app(store.path, connect_mcp=False)
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/api/workflows/detail" not in paths
    assert "/api/workflows/cancel" not in paths
    assert "/api/workflows/send" not in paths
    assert "/api/sessions/compact" not in paths
    with TestClient(app) as client:
        assert client.get("/api/workflows/detail", params={"id": "wf_1"}).status_code == 404
        # GET /{route:path} SPA 兜底路由会让未知 POST /api/* 返回 405
        assert client.post("/api/workflows/cancel", json={"workflow_id": "wf_1"}).status_code in (
            404,
            405,
        )
        assert client.post(
            "/api/workflows/send", json={"workflow_id": "wf_1", "message": "hi"}
        ).status_code in (404, 405)
        assert client.post(
            "/api/sessions/compact", json={"scope_key": "bot:private:p"}
        ).status_code in (404, 405)


def test_runtime_and_subagent_detail_project_nested_fields(tmp_path):
    store = make_store(tmp_path)
    app = create_app(store.path, connect_mcp=False)
    scope = ConversationScope(bot_id="bot", kind="group", peer_id="10001")
    root = SubagentRecord(
        id="sub_root",
        scope=scope,
        parent_session_id="sess_1",
        title="顶层任务",
        task="执行顶层分析",
        context_hint="",
        model=None,
        state="running",
        created_at=100.0,
        started_at=100.0,
        updated_at=101.0,
        last_activity_at=101.0,
        max_steps=80,
        timeout_seconds=1800.0,
        steps=2,
        total_steps=2,
    )
    child = SubagentRecord(
        id="sub_child",
        scope=scope,
        parent_session_id="sess_1",
        title="嵌套子任务",
        task="子任务",
        context_hint="",
        model=None,
        state="completed",
        created_at=102.0,
        started_at=102.0,
        updated_at=105.0,
        last_activity_at=105.0,
        max_steps=0,
        timeout_seconds=1800.0,
        parent_subagent_id="sub_root",
        depth=1,
        steps=4,
        total_steps=4,
        report="已完成子任务",
    )
    app.state.subagents.records[root.id] = root
    app.state.subagents.records[child.id] = child

    with TestClient(app) as client:
        runtime_resp = client.get("/api/runtime")
        assert runtime_resp.status_code == 200
        runtime = runtime_resp.json()
        assert "workflows" not in runtime
        subs = {item["subagent_id"]: item for item in runtime["subagents"]}
        assert set(subs) == {"sub_root", "sub_child"}
        for item in subs.values():
            for key in DEPRECATED_SUBAGENT_KEYS:
                assert key not in item
        assert subs["sub_root"]["parent_subagent_id"] == "" and subs["sub_root"]["depth"] == 0
        assert subs["sub_child"]["parent_subagent_id"] == "sub_root" and subs["sub_child"]["depth"] == 1

        detail_resp = client.get("/api/subagents/detail", params={"id": "sub_child"})
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        assert detail["parent_subagent_id"] == "sub_root"
        assert detail["depth"] == 1
        assert detail["report"] == "已完成子任务"
        for key in DEPRECATED_SUBAGENT_KEYS:
            assert key not in detail
        for key in DEPRECATED_SUBAGENT_KEYS:
            assert key not in detail

        assert client.get("/api/subagents/detail", params={"id": "sub_missing"}).status_code == 404


def test_large_api_response_is_gzip_compressed(tmp_path):
    store = make_store(tmp_path)
    app = create_app(store.path, connect_mcp=False)
    with TestClient(app) as client:
        tools_resp = client.get("/api/tools", headers={"Accept-Encoding": "gzip"})
        assert tools_resp.status_code == 200
        assert tools_resp.headers.get("content-encoding") == "gzip"
        assert len(tools_resp.json()["tools"]) > 0

        health_resp = client.get("/api/health", headers={"Accept-Encoding": "gzip"})
        assert health_resp.status_code == 200
        assert "content-encoding" not in health_resp.headers
        assert health_resp.json()["ok"] is True


def test_webui_revalidates_entry_and_caches_versioned_assets(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    entry = '<script type="module" src="/assets/index-12345678.js"></script>'
    (dist / "index.html").write_text(entry, encoding="utf-8")
    (assets / "index-12345678.js").write_text("export {}", encoding="utf-8")
    monkeypatch.setenv("MYBOT_WEBUI_DIST", str(dist))

    with TestClient(create_app(store.path, connect_mcp=False)) as client:
        for route in ("/", "/index.html", "/prompts?path=persona.md", "/settings/config-file"):
            response = client.get(route)
            assert response.status_code == 200
            assert response.text == entry
            assert response.headers["cache-control"] == "no-cache"

        script = client.get("/assets/index-12345678.js")
        assert script.status_code == 200
        assert "immutable" in script.headers["cache-control"]
        missing = client.get("/assets/CodeEditor-old.js")
        assert missing.status_code == 404
        assert "immutable" not in missing.headers.get("cache-control", "")
