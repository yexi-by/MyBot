"""持久化共享工作区（Workspace）行为验证：路径边界、软链接、增量配额、多模态读取、行号分页、搜索与受控子进程。"""

import asyncio
import base64
import json
import os
import shutil
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_mybot_core import make_store
from test_napcat import Bot

from mybot.contracts import ConversationScope, ToolContext
from mybot.registry import ToolRegistry
from mybot.settings import WorkspaceSettings
from mybot.spill import _is_standard_media_list
from mybot.web import create_app
from mybot.workspace import (
    ExecuteRequest,
    Workspace,
    WorkspaceService,
    WorkspaceUnavailable,
)
from mybot.workspace import build_tools as workspace_tools
from mybot.workspace import storage as storage_mod
from mybot.workspace.executor import LocalSpawner, RunningProcess, build_clean_env


def _setup_workspace_registry(
    tmp_path: Path, settings: WorkspaceSettings
) -> tuple[WorkspaceService, ToolRegistry, ToolContext]:
    service = WorkspaceService(lambda: settings)
    scope = ConversationScope(bot_id="10001", kind="group", peer_id="20002")
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    store = make_store(cfg_dir)
    store.settings.workspace = settings
    store.settings.groups["20002"] = store.settings.groups["a"].model_copy(deep=True)
    store.settings.groups["20002"].policy.categories["workspace"] = True
    reg = ToolRegistry(lambda: store.settings)
    for tool in workspace_tools(service):
        reg.add(tool)
    ctx = ToolContext(scope=scope, turn_id="t-ws", napcat=Bot())
    return service, reg, ctx


def test_workspace_path_boundaries_internal_symlinks_and_colon_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_dir = tmp_path / "workspace"
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    ws = Workspace(ws_dir)
    ws.prepare()
    ws.ensure_distinct_from(cfg_dir)

    # 拒绝工作区与配置目录重叠或互为父子目录
    with pytest.raises(WorkspaceUnavailable):
        Workspace(cfg_dir).ensure_distinct_from(cfg_dir)
    with pytest.raises(WorkspaceUnavailable):
        Workspace(cfg_dir / "sub").ensure_distinct_from(cfg_dir)
    with pytest.raises(WorkspaceUnavailable):
        Workspace(tmp_path).ensure_distinct_from(cfg_dir)

    # 拒绝父目录穿越、绝对路径、反斜杠与空字节
    for invalid in ("../secret.txt", "/etc/passwd", "a\\b.txt", "a\x00b.txt", "a/../.."):
        with pytest.raises(ValueError):
            ws.path(invalid)

    # Windows 禁用 `:` 等非法字符；Linux/POSIX 允许文件名含 `:`（如 ISO 时间戳日志）
    with monkeypatch.context() as mp:
        mp.setattr(storage_mod.os, "name", "nt")
        with pytest.raises(ValueError):
            ws.path("C:test.txt")
        with pytest.raises(ValueError):
            ws.path("logs/2026-12-04T10:00:00.log")
    with monkeypatch.context() as mp:
        mp.setattr(storage_mod.os, "name", "posix")
        colon_path = ws.path("logs/2026-12-04T10:00:00.log")
        assert colon_path.name == "2026-12-04T10:00:00.log"

    # 合法包含双点的文件名可正常读写
    ws.write("notes/v1..v2.md", b"diff ok")
    assert ws.read("notes/v1..v2.md", 1024) == b"diff ok"

    # 若平台支持创建符号链接：允许指向工作区内部的软链接，拒绝逃逸到外部的软链接
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    escape_link = ws_dir / "escape_link.txt"
    internal_target = ws_dir / "singing" / ".python" / "python3.12"
    internal_target.parent.mkdir(parents=True, exist_ok=True)
    internal_target.write_bytes(b"py312-binary")
    internal_link = ws_dir / "singing" / "venv" / "bin" / "python"
    internal_link.parent.mkdir(parents=True, exist_ok=True)
    try:
        escape_link.symlink_to(outside)
        internal_link.symlink_to(internal_target)
    except OSError:
        pass
    else:
        with pytest.raises(ValueError, match="外部"):
            ws.read("escape_link.txt", 1024)
        assert ws.read("singing/venv/bin/python", 1024) == b"py312-binary"
        # 删除符号链接本身不删除其指向的目标文件
        ws.delete("singing/venv/bin/python")
        assert not internal_link.is_symlink()
        assert internal_target.exists()
        # 逃逸软链接本身可被删除清理
        ws.delete("escape_link.txt")
        assert not escape_link.is_symlink()
        assert outside.exists()


async def test_workspace_soft_budget_blocks_writes_but_allows_exec_with_warning(
    tmp_path: Path,
) -> None:
    ws_dir = tmp_path / "ws"
    settings = WorkspaceSettings(enabled=True, root=str(ws_dir), max_bytes=1_000_000)
    service = WorkspaceService(lambda: settings)

    # 写入接近上限的数据
    payload = "a" * 900_000
    await service.write_file("big.txt", payload)
    # 再次写入超出 1 MB 软上限时拒绝
    with pytest.raises(WorkspaceUnavailable, match="预算上限"):
        await service.write_file("extra.txt", "b" * 200_000)

    # 超配额时仍允许 workspace__exec 运行（带清晰告警），方便执行清理命令
    settings.max_bytes = 500_000
    exec_res = await service.execute(
        ExecuteRequest(command='python -c "import pathlib; pathlib.Path(\'big.txt\').unlink(); print(\'cleaned\')"')
    )
    assert exec_res["status"] == "ok"
    assert "cleaned" in str(exec_res["output"])
    assert "超出空间预算上限" in str(exec_res.get("warning", ""))
    assert not (ws_dir / "big.txt").exists()

    # 命令清理释放空间后，下一次写入会触发脏标记复核并成功
    await service.write_file("after_clean.txt", "ok")
    assert (await service.read_text("after_clean.txt", 0, 32))["content"] == "ok"
    total_files = (await service.files())["total"]
    assert isinstance(total_files, int) and total_files >= 1
    await service.delete_path("after_clean.txt")
    assert not (ws_dir / "after_clean.txt").exists()


async def test_workspace_usage_cache_avoids_repeated_walks_and_cleanup_keeps_singing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_dir = tmp_path / "ws_cache"
    settings = WorkspaceSettings(enabled=True, root=str(ws_dir), max_bytes=10_000_000)
    service = WorkspaceService(lambda: settings)

    scan_calls = 0
    real_scan = storage_mod._dir_size_fast

    def counting_scan(root: Path) -> int:
        nonlocal scan_calls
        scan_calls += 1
        return real_scan(root)

    monkeypatch.setattr(storage_mod, "_dir_size_fast", counting_scan)

    # 预置 singing/ 目录与临时文件
    await service.write_file("singing/models/voice.txt", "model-data")
    await service.write_file("singing/venv/bin/py.txt", "venv-data")
    await service.write_file("notes/a.txt", "hello")
    await service.write_file("notes/b.txt", "world")
    await service.delete_path("notes/a.txt")
    await service.execute(ExecuteRequest(command='python -c "print(1)"'))
    await service.write_file("notes/c.txt", "again")
    # 多次小文件写入、删除与命令执行仅触发 1 次初始全树扫描
    assert scan_calls == 1

    (ws_dir / ".tmp" / "t.tmp").write_text("x", encoding="utf-8")
    (ws_dir / ".outputs" / "o.log").write_text("x", encoding="utf-8")
    (ws_dir / ".scratch" / "s.dat").write_text("x", encoding="utf-8")
    (ws_dir / ".cache" / "c.bin").write_text("x", encoding="utf-8")

    await service.cleanup("temp", [], confirmed=True)
    await service.cleanup("cache", [], confirmed=True)
    assert (ws_dir / "singing/models/voice.txt").exists()
    assert (ws_dir / "singing/venv/bin/py.txt").exists()
    assert (ws_dir / "notes/b.txt").exists()
    assert list((ws_dir / ".tmp").iterdir()) == []
    assert list((ws_dir / ".outputs").iterdir()) == []
    assert list((ws_dir / ".scratch").iterdir()) == []
    assert list((ws_dir / ".cache").iterdir()) == []


async def test_workspace_read_media_detects_formats_and_enforces_limits(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws_media"
    settings = WorkspaceSettings(
        enabled=True, root=str(ws_dir), transfer_max_bytes=1024
    )
    _, reg, ctx = _setup_workspace_registry(tmp_path, settings)
    ws_dir.mkdir(parents=True, exist_ok=True)

    samples = [
        ("art/plot.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "image", "image/png"),
        ("art/photo.bin", b"\xff\xd8\xff\xe0" + b"\x00" * 16, "image", "image/jpeg"),
        ("art/pic.webp", b"RIFF\x10\x00\x00\x00WEBP" + b"\x00" * 8, "image", "image/webp"),
        ("singing/song.wav", b"RIFF\x24\x00\x00\x00WAVEfmt ", "audio", "audio/wav"),
        ("singing/song.mp3", b"ID3\x03\x00\x00\x00\x00\x00\x00", "audio", "audio/mpeg"),
        ("singing/raw_frame.mp3", b"\xff\xfb\x90\x00" + b"\x00" * 8, "audio", "audio/mpeg"),
        ("singing/lossless.flac", b"fLaC\x00\x00\x00\x22", "audio", "audio/flac"),
        ("singing/voice.ogg", b"OggS\x00\x02", "audio", "audio/ogg"),
        ("video/clip.mp4", b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00", "video", "video/mp4"),
        ("docs/report.pdf", b"%PDF-1.7\n%mock\n", "file", "application/pdf"),
    ]
    for rel, raw, expected_type, expected_mime in samples:
        target = ws_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        res = await reg.execute(ctx, "workspace__read_media", {"path": rel})
        assert res.status == "ok" and isinstance(res.data, dict)
        media_list = res.data["media"]
        assert _is_standard_media_list(media_list)
        assert isinstance(media_list, list) and len(media_list) == 1
        item = media_list[0]
        assert isinstance(item, dict)
        assert item["type"] == expected_type
        assert item["mime_type"] == expected_mime
        assert item["size"] == len(raw)
        assert item["name"] == Path(rel).name
        assert item["source"] == "workspace"
        assert base64.b64decode(str(item["base64"])) == raw

    # 空文件与超限文件返回清晰错误
    (ws_dir / "empty.wav").write_bytes(b"")
    empty_res = await reg.execute(ctx, "workspace__read_media", {"path": "empty.wav"})
    assert empty_res.status == "error" and empty_res.error_type == "InvalidOperation"

    (ws_dir / "huge.wav").write_bytes(b"RIFF\x24\x00\x00\x00WAVE" + b"\x00" * 2048)
    huge_res = await reg.execute(ctx, "workspace__read_media", {"path": "huge.wav"})
    assert huge_res.status == "error" and huge_res.error_type == "InvalidOperation"

    # 越界路径被拦截
    escape_res = await reg.execute(ctx, "workspace__read_media", {"path": "../secret.png"})
    assert escape_res.status == "error" and escape_res.error_type == "InvalidArguments"


async def test_workspace_read_file_line_pagination_and_lossy_utf8(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws_read"
    settings = WorkspaceSettings(enabled=True, root=str(ws_dir))
    _, reg, ctx = _setup_workspace_registry(tmp_path, settings)
    ws_dir.mkdir(parents=True, exist_ok=True)

    (ws_dir / "lines.txt").write_text(
        "line1\nline2\nline3\nline4\nline5\n", encoding="utf-8", newline="\n"
    )
    page1 = await reg.execute(
        ctx, "workspace__read_file", {"path": "lines.txt", "start_line": 2, "end_line": 3}
    )
    assert page1.status == "ok" and isinstance(page1.data, dict)
    assert page1.data["content"] == "line2\nline3\n"
    assert page1.data["start_line"] == 2
    assert page1.data["end_line"] == 3
    assert page1.data["total_lines"] == 5
    assert page1.data["next_line"] == 4
    assert page1.data["truncated"] is False

    # end_line < start_line 报错
    bad_range = await reg.execute(
        ctx, "workspace__read_file", {"path": "lines.txt", "start_line": 4, "end_line": 2}
    )
    assert bad_range.status == "error" and bad_range.error_type == "InvalidArguments"

    # 非 UTF-8（GBK）与多字节中间 offset 容错解码，不直接抛错
    (ws_dir / "gbk.txt").write_bytes("中文日志".encode("gbk"))
    gbk_res = await reg.execute(ctx, "workspace__read_file", {"path": "gbk.txt"})
    assert gbk_res.status == "ok" and isinstance(gbk_res.data, dict)
    assert gbk_res.data.get("encoding_fallback") is True
    assert "\ufffd" in str(gbk_res.data["content"])

    (ws_dir / "utf8.txt").write_text("你好世界", encoding="utf-8")
    mid_res = await reg.execute(
        ctx, "workspace__read_file", {"path": "utf8.txt", "offset": 1, "limit": 64}
    )
    assert mid_res.status == "ok" and isinstance(mid_res.data, dict)
    assert mid_res.data.get("encoding_fallback") is True
    assert "好世界" in str(mid_res.data["content"])

    # 正常 UTF-8 分页切到多字节边界时仍保持无损对齐
    clean_res = await reg.execute(
        ctx, "workspace__read_file", {"path": "utf8.txt", "offset": 0, "limit": 5}
    )
    assert clean_res.status == "ok" and isinstance(clean_res.data, dict)
    assert clean_res.data["content"] == "你"
    assert clean_res.data["next_offset"] == 3
    assert "encoding_fallback" not in clean_res.data


@pytest.mark.parametrize("use_rg", [True, False])
async def test_workspace_search_early_stop_long_line_and_large_file_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_rg: bool
) -> None:
    if use_rg and shutil.which("rg") is None:
        pytest.skip("当前环境未安装 rg")
    if not use_rg:
        monkeypatch.setattr(storage_mod.shutil, "which", lambda _name: None)
    monkeypatch.setattr(storage_mod, "MAX_SEARCH_FILE_BYTES", 2048)

    ws_dir = tmp_path / f"ws_search_{use_rg}"
    ws = Workspace(ws_dir)
    ws.prepare()
    # 长行：600 字符应完整保留（旧版 240 截断），1200 字符在 1000 处截断
    long_600 = "NEEDLE_" + "x" * 593
    long_1200 = "NEEDLE_" + "y" * 1193
    ws.write("src/long.txt", (long_600 + "\n" + long_1200 + "\n").encode("utf-8"))
    ws.write("src/many.txt", ("hit line\n" * 20).encode("utf-8"))
    ws.write("src/oversized.txt", ("OVERSIZED_ONLY " + "hit " * 800).encode("utf-8"))
    ws.write("singing/venv/lib.py", b"hit inside venv\n")

    if use_rg:

        def _forbid_walk(*_args: object, **_kwargs: object) -> object:
            raise AssertionError("rg 路径不应额外执行全树 os.walk")

        monkeypatch.setattr(storage_mod.os, "walk", _forbid_walk)

    long_res = ws.search("NEEDLE_")
    matches = long_res["matches"]
    assert isinstance(matches, list) and len(matches) == 2
    texts = sorted((str(m["text"]) for m in matches if isinstance(m, dict)), key=len)
    assert len(texts[0]) == 600
    assert len(texts[1]) == 1001 and texts[1].endswith("…")
    if use_rg:
        assert long_res.get("engine") == "rg"
        assert long_res.get("max_file_bytes") == 2048
        assert "skipped_large_files" not in long_res
        assert "2048" in str(long_res.get("note", ""))
    else:
        assert long_res.get("skipped_large_files") == 1
        assert "src/oversized.txt" in (long_res.get("skipped_large_samples") or [])  # type: ignore[operator]
        assert "跳过 1 个" in str(long_res.get("note", ""))

    # 超大文件均被跳过（rg 由 --max-filesize 控制，Python 路径由 stat 过滤）
    assert ws.search("OVERSIZED_ONLY")["total"] == 0

    # 达到 max_results 立即早停并标记 truncated=True，且跳过 venv/
    capped = ws.search("hit", max_results=5)
    capped_matches = capped["matches"]
    assert isinstance(capped_matches, list) and len(capped_matches) == 5
    assert capped["truncated"] is True
    assert all("venv" not in str(m["path"]) for m in capped_matches if isinstance(m, dict))


async def test_real_local_subprocess_clean_env_split_streams_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 注入敏感凭据与允许透传的环境配置
    monkeypatch.setenv("MYBOT_TEST_SECRET_TOKEN", "SUPER_SECRET_SENTINEL_999")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-do-not-leak-1234567890")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:1080")
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/certs/ca-bundle.crt")
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))

    ws_dir = tmp_path / "real_ws"
    settings = WorkspaceSettings(
        enabled=True,
        root=str(ws_dir),
        command_timeout=10.0,
        output_limit=65_536,
    )
    service, reg, ctx = _setup_workspace_registry(tmp_path, settings)

    # build_clean_env 不再包含 PYTHONSAFEPATH / UV_PYTHON_DOWNLOADS，且保留安全透传变量
    built_env = build_clean_env(ws_dir, ws_dir / ".tmp")
    assert "PYTHONSAFEPATH" not in built_env
    assert "UV_PYTHON_DOWNLOADS" not in built_env
    assert built_env["ALL_PROXY"] == "socks5://127.0.0.1:1080"
    assert built_env["SSL_CERT_FILE"] == "/etc/ssl/certs/ca-bundle.crt"
    assert built_env["TZ"] == "Asia/Shanghai"
    assert built_env["TERM"] == "xterm-256color"
    assert built_env["XDG_CONFIG_HOME"] == str(tmp_path / "xdg_cfg")
    assert built_env["XDG_DATA_HOME"] == str(tmp_path / "xdg_data")
    assert "MYBOT_TEST_SECRET_TOKEN" not in built_env
    assert "OPENAI_API_KEY" not in built_env

    # 动态修改 concurrent_executions 不再触发 restart_required；修改 root 才触发
    assert service.restart_required is False
    settings.concurrent_executions = 8
    assert service.restart_required is False
    settings.root = str(tmp_path / "other_ws")
    assert service.restart_required is True
    settings.root = str(ws_dir)

    # 1. 同目录 Python 模块 import 可用（移除 PYTHONSAFEPATH 后），且 stdout/stderr 拆分不互相污染
    await service.write_file("local_helper.py", "VALUE = 42\n")
    script = (
        "import json, os, pathlib, sys, tempfile, local_helper; "
        "tmp = pathlib.Path(tempfile.gettempdir()); "
        "(tmp / 'scratch.tmp').write_text('ephemeral', encoding='utf-8'); "
        "pathlib.Path('hello.txt').write_text('persisted-ok', encoding='utf-8'); "
        "print('WARN: deprecating soon', file=sys.stderr); "
        "print(json.dumps({"
        "'secret': os.environ.get('MYBOT_TEST_SECRET_TOKEN'), "
        "'api_key': os.environ.get('OPENAI_API_KEY'), "
        "'proxy': os.environ.get('ALL_PROXY'), "
        "'helper': local_helper.VALUE"
        "}))"
    )
    exec_res = await reg.execute(
        ctx,
        "workspace__exec",
        {"command": f'python -c "{script}"'},
    )
    assert exec_res.status == "ok" and isinstance(exec_res.data, dict)
    assert exec_res.data["exit_code"] == 0
    parsed = json.loads(str(exec_res.data["output"]).strip())
    assert parsed == {
        "secret": None,
        "api_key": None,
        "proxy": "socks5://127.0.0.1:1080",
        "helper": 42,
    }
    assert "WARN: deprecating soon" in str(exec_res.data["stderr"])
    assert "SUPER_SECRET_SENTINEL_999" not in str(exec_res.data)
    assert (ws_dir / "hello.txt").read_text(encoding="utf-8") == "persisted-ok"
    assert list((ws_dir / ".tmp").glob("exec-*")) == []

    # 2. 非零退出码返回 NonZeroExit 错误且保留输出与退出码
    fail_res = await reg.execute(
        ctx,
        "workspace__exec",
        {"command": "python -c \"import sys; print('boom'); print('err-detail', file=sys.stderr); sys.exit(7)\""},
    )
    assert fail_res.status == "error" and fail_res.error_type == "NonZeroExit"
    assert isinstance(fail_res.data, dict) and fail_res.data["exit_code"] == 7
    assert "boom" in str(fail_res.data["output"])
    assert "err-detail" in str(fail_res.data["stderr"])

    # 3. 真实子进程超时强杀整棵进程树并回收锁
    timeout_res = await reg.execute(
        ctx,
        "workspace__exec",
        {"command": 'python -c "import time; time.sleep(30)"', "timeout": 0.4},
    )
    assert timeout_res.status == "error" and timeout_res.error_type == "CommandTimeout"
    assert not service.is_busy
    assert list((ws_dir / ".tmp").glob("exec-*")) == []


async def test_workspace_prespawn_inspect_and_cancel_with_single_table(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws_gap"
    ws_dir.mkdir()
    entered = threading.Event()
    release = threading.Event()
    spawned = False

    class GuardSpawner:
        async def spawn(self, command: str, cwd: Path, env: dict[str, str]) -> RunningProcess:
            nonlocal spawned
            _ = (command, cwd, env)
            spawned = True
            raise AssertionError("取消后不应 spawn")

    svc = WorkspaceService(
        lambda: WorkspaceSettings(enabled=True, root=str(ws_dir), command_timeout=15.0),
        spawner=GuardSpawner(),
    )
    ws = svc._prepared_workspace()
    orig_create = ws.create_exec_tmp

    def slow_create(execution_id: str) -> Path:
        entered.set()
        release.wait(timeout=3.0)
        return orig_create(execution_id)

    ws.create_exec_tmp = slow_create  # type: ignore[method-assign]
    task = asyncio.create_task(
        svc.execute(ExecuteRequest(command="echo slow", owner="sub_prep", priority=1))
    )
    async with asyncio.timeout(2.0):
        while not entered.is_set():
            await asyncio.sleep(0.01)

    live = svc.inspect_active("sub_prep")
    assert len(live) == 1 and live[0]["state"] == "running"
    cancel_res = await svc.cancel("sub_prep")
    assert cancel_res["cancelled"] is True
    release.set()
    res = await task
    assert res["status"] == "cancelled"
    assert spawned is False
    assert not svc.is_busy and not svc.waiting


def test_web_workspace_endpoints_status_files_and_cleanup(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    ws_dir = tmp_path / "ws_web"
    cfg_dir.mkdir()
    store = make_store(cfg_dir)
    data = store.settings.model_dump(mode="json")
    data["workspace"]["enabled"] = True
    data["workspace"]["root"] = str(ws_dir)
    store.save(data, store.last_sha)

    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "report.md").write_text("# Report\n", encoding="utf-8")
    (ws_dir / ".cache").mkdir(exist_ok=True)
    (ws_dir / ".cache" / "wheel.bin").write_bytes(b"123456")

    app = create_app(store.path, connect_mcp=False)
    with TestClient(app) as client:
        st = client.get("/api/workspace/status")
        assert st.status_code == 200
        st_json = st.json()
        assert st_json["enabled"] is True and st_json["available"] is True
        assert os.path.normcase(st_json["root"]) == os.path.normcase(str(ws_dir.resolve()))
        assert isinstance(st_json["used_bytes"], int) and st_json["used_bytes"] >= 6

        listing = client.get("/api/workspace/files").json()
        names = {item["name"]: item for item in listing["files"]}
        assert "report.md" in names and names["report.md"]["is_system"] is False
        assert ".cache" in names and names[".cache"]["is_system"] is True

        # 未确认时拒绝清理
        unconfirmed = client.post(
            "/api/workspace/cleanup", json={"mode": "cache", "confirmed": False}
        )
        assert unconfirmed.status_code == 400

        # 清理缓存保留用户文件
        cleaned = client.post("/api/workspace/cleanup", json={"mode": "cache", "confirmed": True})
        assert cleaned.status_code == 200
        assert (ws_dir / "report.md").exists()
        assert list((ws_dir / ".cache").iterdir()) == []


async def test_workspace_posix_spawner_omits_uvloop_incompatible_uid_kwargs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mybot.workspace import executor as executor_mod

    captured: list[tuple[tuple[object, ...], dict[str, Any]]] = []

    class FakeProc:
        stdout = None
        stderr = None
        returncode = 0
        pid = 12345

        async def wait(self) -> int:
            return 0

    async def fake_exec(*args: object, **kwargs: Any) -> FakeProc:
        captured.append((args, kwargs))
        return FakeProc()

    with monkeypatch.context() as mp:
        mp.setattr(executor_mod.os, "name", "posix")
        mp.setattr(asyncio, "create_subprocess_exec", fake_exec)
        await LocalSpawner().spawn("echo ok", tmp_path, {"PATH": "/usr/bin"})

    assert len(captured) == 1
    spawn_kwargs = captured[0][1]
    assert spawn_kwargs["start_new_session"] is True
    assert spawn_kwargs["stdout"] == asyncio.subprocess.PIPE
    assert spawn_kwargs["stderr"] == asyncio.subprocess.PIPE
    # uvloop 的 subprocess_exec 不支持 user/group/extra_groups，单 UID 模式下严禁传入。
    for forbidden in ("user", "group", "extra_groups"):
        assert forbidden not in spawn_kwargs


async def test_workspace_windows_path_preserves_host_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mybot.workspace import executor as executor_mod

    custom_tool_dir = str(tmp_path / "custom_tools")
    with monkeypatch.context() as mp:
        mp.setattr(executor_mod.os, "name", "nt")
        mp.setenv("PATH", custom_tool_dir + os.pathsep + os.environ.get("PATH", ""))
        env = build_clean_env(tmp_path, tmp_path / ".tmp")
    assert custom_tool_dir in env["PATH"].split(os.pathsep)


async def test_workspace_spill_sink_batches_disk_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mybot.workspace import executor as executor_mod

    write_calls = 0

    class CountingFile:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def write(self, data: bytes) -> int:
            nonlocal write_calls
            write_calls += 1
            return self._inner.write(data)

        def close(self) -> None:
            self._inner.close()

    class ChunkyProc:
        def output(self) -> AsyncIterator[bytes]:
            async def _gen() -> AsyncIterator[bytes]:
                for _ in range(20):
                    yield b"x" * 16_384

            return _gen()

        async def wait(self) -> int:
            return 0

        async def terminate(self) -> None:
            return None

    class ChunkySpawner:
        async def spawn(self, command: str, cwd: Path, env: dict[str, str]) -> RunningProcess:
            _ = (command, cwd, env)
            return ChunkyProc()

    ws_dir = tmp_path / "ws_batch"
    svc = WorkspaceService(
        lambda: WorkspaceSettings(enabled=True, root=str(ws_dir), output_limit=4096),
        spawner=ChunkySpawner(),
    )
    ws = svc._prepared_workspace()
    orig_open = ws.open_exclusive_binary
    monkeypatch.setattr(ws, "open_exclusive_binary", lambda rel: CountingFile(orig_open(rel)))
    monkeypatch.setattr(executor_mod, "_SPILL_FLUSH_BYTES", 262_144)

    res = await svc.execute(ExecuteRequest(command="big"))
    assert res["status"] == "ok" and res["truncated"] is True
    # 20 * 16KB = 320KB，按 256KB 批量落盘仅需 2 次 write，而非 20 次
    assert write_calls <= 3
    out_file = ws_dir / str(res["output_path"])
    assert out_file.stat().st_size == 20 * 16_384


def test_workspace_delete_blocks_reserved_root_via_internal_symlink(tmp_path: Path) -> None:
    import os
    import subprocess

    ws_dir = tmp_path / "ws_symlink_del"
    ws = WorkspaceService(
        lambda: WorkspaceSettings(enabled=True, root=str(ws_dir))
    )._prepared_workspace()
    marker = ws.root / ".home" / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    link_root = ws.root / "link_root"
    link_home = ws.root / "link_home"
    used_junction = False
    try:
        link_root.symlink_to(".", target_is_directory=True)
        link_home.symlink_to(".home", target_is_directory=True)
    except OSError:
        if os.name != "nt":
            pytest.skip("当前环境不允许创建符号链接")
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_root), str(ws.root)],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            pytest.skip("当前环境不允许创建符号链接或目录联接")
        used_junction = True

    try:
        with pytest.raises(ValueError, match="保留"):
            ws.delete("link_root/.home", recursive=True)
        assert marker.exists()

        if not used_junction:
            # 删除指向保留目录的叶子软链接本身时，仅解除软链接不删真实目录
            removed = ws.delete("link_home")
            assert removed["removed"] == "link_home"
            assert not link_home.exists()
            assert marker.exists()
    finally:
        if used_junction and link_root.exists():
            link_root.rmdir()


def _make_workspace_app(
    tmp_path: Path, *, enabled: bool = True, auth_token: str = ""
) -> tuple[Path, Any]:
    cfg_dir = tmp_path / "cfg"
    ws_dir = tmp_path / "ws"
    cfg_dir.mkdir(exist_ok=True)
    store = make_store(cfg_dir)
    data = store.settings.model_dump(mode="json")
    data["workspace"]["enabled"] = enabled
    data["workspace"]["root"] = str(ws_dir)
    data["server"]["auth_token"] = auth_token
    store.save(data, store.last_sha)
    ws_dir.mkdir(parents=True, exist_ok=True)
    return ws_dir, create_app(store.path, connect_mcp=False)


def test_web_workspace_files_server_sorting_filtering_and_pagination(tmp_path: Path) -> None:
    ws_dir, app = _make_workspace_app(tmp_path)

    # 额外创建系统隐藏目录与文件，以及多个用户目录和文件
    (ws_dir / ".venv").mkdir()
    (ws_dir / ".env").write_text("KEY=1\n", encoding="utf-8")
    dir_alpha = ws_dir / "alpha"
    dir_zeta = ws_dir / "zeta"
    dir_alpha.mkdir()
    dir_zeta.mkdir()

    f_small = ws_dir / "b_small.txt"
    f_mid = ws_dir / "a_mid.txt"
    f_large = ws_dir / "c_large.txt"
    f_small.write_bytes(b"1" * 10)
    f_mid.write_bytes(b"2" * 100)
    f_large.write_bytes(b"3" * 500)

    # 子目录内的点文件不算工作区根系统项（先建子文件再固定父目录 mtime）
    (dir_alpha / ".local").write_text("ok", encoding="utf-8")
    (dir_alpha / "note.md").write_text("# hi", encoding="utf-8")

    # 设定明确修改时间：dir_alpha(旧) < dir_zeta(新)；f_mid(最旧) < f_large(中) < f_small(最新)
    os.utime(dir_alpha, (1_700_000_100, 1_700_000_100))
    os.utime(dir_zeta, (1_700_000_200, 1_700_000_200))
    os.utime(f_mid, (1_700_000_300, 1_700_000_300))
    os.utime(f_large, (1_700_000_400, 1_700_000_400))
    os.utime(f_small, (1_700_000_500, 1_700_000_500))

    with TestClient(app) as client:
        # 默认向后兼容：include_system=true, sort=name, order=asc
        default_res = client.get("/api/workspace/files").json()
        # 5 个保留系统目录 + .venv + .env = 7 个系统项；2 个用户目录 + 3 个用户文件 = 5 个用户项
        assert default_res["total"] == 12
        assert default_res["hidden_system_count"] == 0
        assert default_res["next_offset"] is None
        default_names = [item["name"] for item in default_res["files"]]
        assert ".cache" in default_names and ".venv" in default_names and ".env" in default_names

        # include_system=false 在服务端先过滤再分页，计数精准且不漏项
        page1 = client.get(
            "/api/workspace/files",
            params={"include_system": "false", "sort": "name", "offset": 0, "limit": 2},
        ).json()
        assert page1["total"] == 5
        assert page1["hidden_system_count"] == 7
        assert page1["next_offset"] == 2
        assert [item["name"] for item in page1["files"]] == ["alpha", "zeta"]

        page2 = client.get(
            "/api/workspace/files",
            params={"include_system": "false", "sort": "name", "offset": 2, "limit": 2},
        ).json()
        assert page2["total"] == 5
        assert page2["hidden_system_count"] == 7
        assert page2["next_offset"] == 4
        assert [item["name"] for item in page2["files"]] == ["a_mid.txt", "b_small.txt"]

        page3 = client.get(
            "/api/workspace/files",
            params={"include_system": "false", "sort": "name", "offset": 4, "limit": 2},
        ).json()
        assert page3["total"] == 5
        assert page3["hidden_system_count"] == 7
        assert page3["next_offset"] is None
        assert [item["name"] for item in page3["files"]] == ["c_large.txt"]

        # sort=name&order=desc：目录仍排在文件之前，各组内倒序
        name_desc = client.get(
            "/api/workspace/files",
            params={"include_system": "false", "sort": "name", "order": "desc"},
        ).json()
        assert [item["name"] for item in name_desc["files"]] == [
            "zeta",
            "alpha",
            "c_large.txt",
            "b_small.txt",
            "a_mid.txt",
        ]

        # sort=mtime 默认降序（最新在前），order=asc 升序（最旧在前），目录始终前置
        mtime_default = client.get(
            "/api/workspace/files",
            params={"include_system": "false", "sort": "mtime"},
        ).json()
        assert [item["name"] for item in mtime_default["files"]] == [
            "zeta",
            "alpha",
            "b_small.txt",
            "c_large.txt",
            "a_mid.txt",
        ]
        mtime_asc = client.get(
            "/api/workspace/files",
            params={"include_system": "false", "sort": "mtime", "order": "asc"},
        ).json()
        assert [item["name"] for item in mtime_asc["files"]] == [
            "alpha",
            "zeta",
            "a_mid.txt",
            "c_large.txt",
            "b_small.txt",
        ]

        # sort=size 默认降序（最大在前），order=asc 升序（最小在前）
        size_default = client.get(
            "/api/workspace/files",
            params={"include_system": "false", "sort": "size"},
        ).json()
        assert [item["name"] for item in size_default["files"][2:]] == [
            "c_large.txt",
            "a_mid.txt",
            "b_small.txt",
        ]
        size_asc = client.get(
            "/api/workspace/files",
            params={"include_system": "false", "sort": "size", "order": "asc"},
        ).json()
        assert [item["name"] for item in size_asc["files"][2:]] == [
            "b_small.txt",
            "a_mid.txt",
            "c_large.txt",
        ]

        # 子目录内不隐藏点文件，hidden_system_count 为 0
        sub_res = client.get(
            "/api/workspace/files",
            params={"path": "alpha", "include_system": "false"},
        ).json()
        assert sub_res["total"] == 2
        assert sub_res["hidden_system_count"] == 0
        assert {item["name"] for item in sub_res["files"]} == {".local", "note.md"}

        # 非法 sort / order 返回 422
        assert client.get("/api/workspace/files", params={"sort": "invalid"}).status_code == 422
        assert client.get("/api/workspace/files", params={"order": "sideways"}).status_code == 422


def test_web_workspace_status_breakdown_caching_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_dir, app = _make_workspace_app(tmp_path)
    (ws_dir / "docs").mkdir()
    (ws_dir / "docs" / "readme.md").write_bytes(b"u" * 120)
    (ws_dir / "top.txt").write_bytes(b"t" * 30)
    (ws_dir / ".cache").mkdir()
    (ws_dir / ".cache" / "pkg.whl").write_bytes(b"c" * 200)
    (ws_dir / ".tmp").mkdir()
    (ws_dir / ".tmp" / "work.tmp").write_bytes(b"1" * 40)
    (ws_dir / ".outputs").mkdir()
    (ws_dir / ".outputs" / "exec.log").write_bytes(b"2" * 60)
    (ws_dir / ".scratch").mkdir()
    (ws_dir / ".scratch" / "frame.raw").write_bytes(b"3" * 50)

    scan_calls = 0
    real_scan = storage_mod._scan_usage_breakdown

    def counting_breakdown(root: Path) -> tuple[int, dict[str, int]]:
        nonlocal scan_calls
        scan_calls += 1
        return real_scan(root)

    monkeypatch.setattr(storage_mod, "_scan_usage_breakdown", counting_breakdown)

    with TestClient(app) as client:
        st1 = client.get("/api/workspace/status").json()
        assert st1["available"] is True
        assert st1["breakdown"] == {
            "user_bytes": 150,
            "cache_bytes": 200,
            "temp_bytes": 150,
        }
        assert st1["used_bytes"] == 500
        assert scan_calls == 1

        # TTL 内再次查询直接命中缓存，不重复扫描磁盘
        st2 = client.get("/api/workspace/status").json()
        assert st2["breakdown"] == st1["breakdown"]
        assert scan_calls == 1

        # 通过 Workspace 写入/删除会同步增量更新缓存分类计数
        ws = app.state.workspace.workspace()
        ws.write("docs/extra.txt", b"x" * 25)
        ws.write(".cache/more.bin", b"y" * 10)
        ws.delete("top.txt")
        st3 = client.get("/api/workspace/status").json()
        assert st3["breakdown"] == {
            "user_bytes": 145,
            "cache_bytes": 210,
            "temp_bytes": 150,
        }
        assert st3["used_bytes"] == 505
        assert scan_calls == 1

        # 清理缓存后仅 cache_bytes 归零，响应附带最新 breakdown
        cleaned_cache = client.post(
            "/api/workspace/cleanup", json={"mode": "cache", "confirmed": True}
        ).json()
        assert cleaned_cache["breakdown"] == {
            "user_bytes": 145,
            "cache_bytes": 0,
            "temp_bytes": 150,
        }
        assert cleaned_cache["used_bytes"] == 295

        # 清理临时文件后 temp_bytes 归零，user_bytes 保持不变
        cleaned_temp = client.post(
            "/api/workspace/cleanup", json={"mode": "temp", "confirmed": True}
        ).json()
        assert cleaned_temp["breakdown"] == {
            "user_bytes": 145,
            "cache_bytes": 0,
            "temp_bytes": 0,
        }
        assert cleaned_temp["used_bytes"] == 145


def test_web_workspace_file_preview_download_limits_and_security(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    ws_dir, app = _make_workspace_app(tmp_path)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.txt"
    outside_file.write_text("TOP_SECRET", encoding="utf-8")

    # 1. 准备文本、代码、HTML、GBK、图片、SVG、二进制与超大文本文件
    (ws_dir / "docs").mkdir()
    (ws_dir / "docs" / "报告.md").write_text("# 标题\n正文内容\n", encoding="utf-8", newline="\n")
    (ws_dir / "page.html").write_text("<script>alert(1)</script>", encoding="utf-8", newline="\n")
    (ws_dir / "config.json").write_text('{"ok": true}\n', encoding="utf-8", newline="\n")
    (ws_dir / "gbk.txt").write_bytes("中文日志".encode("gbk"))
    (ws_dir / "README").write_text("plain readme", encoding="utf-8", newline="\n")

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    jpg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
    webp_bytes = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 24
    gif_bytes = b"GIF89a" + b"\x00" * 24
    (ws_dir / "plot.png").write_bytes(png_bytes)
    (ws_dir / "photo.jpg").write_bytes(jpg_bytes)
    (ws_dir / "banner.webp").write_bytes(webp_bytes)
    (ws_dir / "anim.gif").write_bytes(gif_bytes)

    svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    (ws_dir / "icon.svg").write_bytes(svg_bytes)
    (ws_dir / "fake.png").write_bytes(b"<html>not a png</html>")
    (ws_dir / "archive.bin").write_bytes(b"\x00\x01\x02\x03binary")

    # 超过 512 KiB 的多字节 UTF-8 文本，验证截断上限且不破坏末尾 UTF-8 字符
    big_text = ("中文行0123456789\n") * 30_000
    big_raw = big_text.encode("utf-8")
    assert len(big_raw) > storage_mod.PREVIEW_MAX_TEXT_BYTES
    (ws_dir / "huge.log").write_bytes(big_raw)

    with TestClient(app) as client:
        # 文本 / JSON / HTML / 无扩展名文本均以 text/plain; charset=utf-8 + nosniff 安全返回
        md_res = client.get("/api/workspace/file", params={"path": "docs/报告.md"})
        assert md_res.status_code == 200
        assert md_res.headers["content-type"] == "text/plain; charset=utf-8"
        assert md_res.headers["x-content-type-options"] == "nosniff"
        assert md_res.headers["x-workspace-preview-kind"] == "text"
        assert md_res.headers["x-workspace-truncated"] == "false"
        assert md_res.text == "# 标题\n正文内容\n"

        html_res = client.get("/api/workspace/file", params={"path": "page.html"})
        assert html_res.status_code == 200
        assert html_res.headers["content-type"] == "text/plain; charset=utf-8"
        assert html_res.headers["x-content-type-options"] == "nosniff"
        assert html_res.text == "<script>alert(1)</script>"

        assert client.get("/api/workspace/file", params={"path": "config.json"}).status_code == 200
        assert client.get("/api/workspace/file", params={"path": "README"}).text == "plain readme"

        gbk_res = client.get("/api/workspace/file", params={"path": "gbk.txt"})
        assert gbk_res.status_code == 200
        assert gbk_res.headers.get("x-workspace-encoding-fallback") == "true"

        # 超大文本预览截断在 512 KiB 内且末尾 UTF-8 无损；下载模式返回完整字节
        huge_preview = client.get("/api/workspace/file", params={"path": "huge.log"})
        assert huge_preview.status_code == 200
        assert huge_preview.headers["x-workspace-truncated"] == "true"
        assert huge_preview.headers["x-workspace-total-bytes"] == str(len(big_raw))
        assert len(huge_preview.content) <= storage_mod.PREVIEW_MAX_TEXT_BYTES
        assert "\ufffd" not in huge_preview.content.decode("utf-8")

        huge_dl = client.get("/api/workspace/file", params={"path": "huge.log", "download": "true"})
        assert huge_dl.status_code == 200
        assert huge_dl.headers["x-content-type-options"] == "nosniff"
        assert "attachment" in huge_dl.headers["content-disposition"].lower()
        assert huge_dl.content == big_raw

        # 常见光栅图片预览返回真实 image/*，SVG / 伪造图片 / 二进制文件在预览模式被拒绝 (415)
        for name, expected_mime, expected_bytes in (
            ("plot.png", "image/png", png_bytes),
            ("photo.jpg", "image/jpeg", jpg_bytes),
            ("banner.webp", "image/webp", webp_bytes),
            ("anim.gif", "image/gif", gif_bytes),
        ):
            img_res = client.get("/api/workspace/file", params={"path": name})
            assert img_res.status_code == 200
            assert img_res.headers["content-type"] == expected_mime
            assert img_res.headers["x-content-type-options"] == "nosniff"
            assert img_res.headers["x-workspace-preview-kind"] == "image"
            assert img_res.content == expected_bytes

        for blocked in ("icon.svg", "fake.png", "archive.bin"):
            res = client.get("/api/workspace/file", params={"path": blocked})
            assert res.status_code == 415
            assert res.headers["x-content-type-options"] == "nosniff"

        # SVG 与二进制文件在 download=true 下作为附件安全下载
        svg_dl = client.get("/api/workspace/file", params={"path": "icon.svg", "download": "true"})
        assert svg_dl.status_code == 200
        assert svg_dl.headers["content-type"] == "application/octet-stream"
        assert "attachment" in svg_dl.headers["content-disposition"].lower()
        assert svg_dl.headers["x-content-type-options"] == "nosniff"
        assert svg_dl.content == svg_bytes

        # 中文文件名附件下载正确设置 RFC 5987 Content-Disposition
        cn_dl = client.get(
            "/api/workspace/file", params={"path": "docs/报告.md", "download": "true"}
        )
        assert cn_dl.status_code == 200
        assert "attachment" in cn_dl.headers["content-disposition"].lower()
        assert cn_dl.content == "# 标题\n正文内容\n".encode()

        # 超大图片在预览模式返回 413，下载模式仍可完整下载
        with monkeypatch.context() as mp:
            mp.setattr(storage_mod, "PREVIEW_MAX_IMAGE_BYTES", 16)
            too_big = client.get("/api/workspace/file", params={"path": "plot.png"})
            assert too_big.status_code == 413
            assert too_big.headers["x-content-type-options"] == "nosniff"
            ok_dl = client.get(
                "/api/workspace/file", params={"path": "plot.png", "download": "true"}
            )
            assert ok_dl.status_code == 200 and ok_dl.content == png_bytes

        # 缺失文件 404，目录与越界路径 400，空路径 422
        assert client.get("/api/workspace/file", params={"path": "missing.txt"}).status_code == 404
        assert client.get("/api/workspace/file", params={"path": "docs"}).status_code == 400
        assert (
            client.get("/api/workspace/file", params={"path": "docs", "download": "true"}).status_code
            == 400
        )
        assert client.get("/api/workspace/file", params={"path": ""}).status_code == 422
        for bad in ("../outside/secret.txt", "docs/../../outside/secret.txt", "/etc/passwd", "a\\b"):
            assert client.get("/api/workspace/file", params={"path": bad}).status_code == 400
            assert (
                client.get(
                    "/api/workspace/file", params={"path": bad, "download": "true"}
                ).status_code
                == 400
            )

        # 符号链接逃逸拒绝（工作区外部文件/目录），内部合法软链接允许
        escape_file_link = ws_dir / "escape_secret.txt"
        escape_dir_link = ws_dir / "escape_dir"
        internal_link = ws_dir / "internal_readme.txt"
        used_junction = False
        try:
            escape_file_link.symlink_to(outside_file)
            escape_dir_link.symlink_to(outside_dir, target_is_directory=True)
            internal_link.symlink_to(ws_dir / "README")
        except OSError:
            if os.name == "nt":
                proc = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(escape_dir_link), str(outside_dir)],
                    capture_output=True,
                    check=False,
                )
                if proc.returncode == 0:
                    used_junction = True
        try:
            if escape_file_link.is_symlink():
                assert (
                    client.get("/api/workspace/file", params={"path": "escape_secret.txt"}).status_code
                    == 400
                )
                assert (
                    client.get(
                        "/api/workspace/file",
                        params={"path": "escape_secret.txt", "download": "true"},
                    ).status_code
                    == 400
                )
            if escape_dir_link.exists() or escape_dir_link.is_symlink():
                assert (
                    client.get(
                        "/api/workspace/file", params={"path": "escape_dir/secret.txt"}
                    ).status_code
                    == 400
                )
                assert (
                    client.get(
                        "/api/workspace/file",
                        params={"path": "escape_dir/secret.txt", "download": "true"},
                    ).status_code
                    == 400
                )
            if internal_link.is_symlink():
                ok_internal = client.get("/api/workspace/file", params={"path": "internal_readme.txt"})
                assert ok_internal.status_code == 200 and ok_internal.text == "plain readme"
        finally:
            if used_junction and escape_dir_link.exists():
                escape_dir_link.rmdir()


def test_web_workspace_file_requires_console_auth_when_enabled(tmp_path: Path) -> None:
    ws_dir, app = _make_workspace_app(tmp_path, auth_token="secret-console-token")
    (ws_dir / "note.txt").write_text("private", encoding="utf-8")

    with TestClient(app) as client:
        assert client.get("/api/workspace/file", params={"path": "note.txt"}).status_code == 401
        ok = client.get(
            "/api/workspace/file",
            params={"path": "note.txt"},
            headers={"Authorization": "Bearer secret-console-token"},
        )
        assert ok.status_code == 200 and ok.text == "private"
