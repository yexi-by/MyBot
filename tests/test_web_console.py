"""Web 控制台精简 API 契约测试：移除工作流与闲时压缩接口，透出嵌套子代理字段。"""

from fastapi.testclient import TestClient
from test_harness_core import make_store

from qq_agent_harness.contracts import JsonObject
from qq_agent_harness.web import create_app

DEPRECATED_SUBAGENT_KEYS = (
    "profile",
    "workflow_id",
    "node_key",
    "depends_on",
    "check_in_seconds",
    "retained_bytes",
    "progress",
    "artifacts",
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


def test_runtime_and_subagent_detail_project_nested_fields(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    app = create_app(store.path, connect_mcp=False)

    root_payload: JsonObject = {
        "subagent_id": "sub_root",
        "scope_key": "bot:group:10001",
        "title": "顶层任务",
        "parent_subagent_id": "",
        "depth": 0,
        "state": "running",
        "step": 2,
        "max_steps": 80,
        "profile": "engineer",
        "workflow_id": "wf_legacy",
        "stall_warning": True,
        "retained_bytes": 1024,
        "artifacts": [{"kind": "file", "path": "a.txt"}],
    }
    child_payload: JsonObject = {
        "subagent_id": "sub_child",
        "scope_key": "bot:group:10001",
        "title": "嵌套子任务",
        "parent_subagent_id": "sub_root",
        "depth": 1,
        "state": "completed",
        "step": 4,
        "max_steps": 0,
        "checkpoints": [{"stage": "done"}],
        "blackboard": {"entries": []},
    }
    legacy_payload: JsonObject = {
        "subagent_id": "sub_legacy",
        "scope_key": "bot:group:10001",
        "title": "缺省层级任务",
        "state": "completed",
        "step": 1,
        "max_steps": 50,
    }

    monkeypatch.setattr(
        app.state.subagents,
        "snapshot",
        lambda: [root_payload, child_payload, legacy_payload],
    )
    monkeypatch.setattr(
        app.state.subagents,
        "inspect_detail",
        lambda sub_id, since=None: (
            {**child_payload, "task": "子任务", "version": 1, "entries": []}
            if sub_id == "sub_child"
            else None
        ),
    )

    with TestClient(app) as client:
        runtime_resp = client.get("/api/runtime")
        assert runtime_resp.status_code == 200
        runtime = runtime_resp.json()
        assert "workflows" not in runtime
        subs = runtime["subagents"]
        assert len(subs) == 3
        for item in subs:
            for key in DEPRECATED_SUBAGENT_KEYS:
                assert key not in item
        assert subs[0]["parent_subagent_id"] == "" and subs[0]["depth"] == 0
        assert subs[1]["parent_subagent_id"] == "sub_root" and subs[1]["depth"] == 1
        assert subs[2]["parent_subagent_id"] == "" and subs[2]["depth"] == 0

        detail_resp = client.get("/api/subagents/detail", params={"id": "sub_child"})
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        assert detail["parent_subagent_id"] == "sub_root"
        assert detail["depth"] == 1
        for key in DEPRECATED_SUBAGENT_KEYS:
            assert key not in detail

        assert client.get("/api/subagents/detail", params={"id": "sub_missing"}).status_code == 404
