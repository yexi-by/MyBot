"""runtime-core 减法重构、多模态协议、热路径优化与强模型松绑的专项回归测试。"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

import httpx
import pytest
from test_provider_context import answer, call_answer

from mybot.configuration import ConfigStore
from mybot.context import (
    COLD_PRUNE_PREVIEW_CHARS,
    ContextLedger,
    MediaInput,
    ToolCall,
    estimate_tokens,
)
from mybot.contracts import ConversationScope, JsonObject, ToolResult
from mybot.diagnostics import remote_error_metadata, sanitize_error_message
from mybot.engine import LoopGuard
from mybot.prompts import SYSTEM_RULES
from mybot.providers import (
    DEFAULT_MEDIA_LIMIT,
    CompactionError,
    ModelSession,
    ProviderError,
    _has_mp3_audio_frames,
    _transcode_audio_to_mp3,
)
from mybot.resilience import (
    CircuitOpenError,
    ProviderCoordinator,
    classify_provider_error,
    permanent_request_error,
)
from mybot.runtime import ConversationSession
from mybot.settings import (
    ContextSettings,
    MCPSettings,
    ModelChoice,
    ModelEndpoint,
    MyBotSettings,
    NapCatSettings,
    ProviderSettings,
    SubagentSettings,
)
from mybot.spill import (
    DEFAULT_SPILL_READ_LIMIT,
    MAX_SPILL_READ_LIMIT,
    OutputSpillStore,
    gate_tool_output,
)


def test_settings_defaults_legacy_ignore_and_modalities_override(tmp_path: Path) -> None:
    (tmp_path / "persona.md").write_text("你是简洁高效的助手。", encoding="utf-8")
    (tmp_path / "knowledge.md").write_text("知识库", encoding="utf-8")
    cfg_path = tmp_path / "mybot.toml"
    cfg_path.write_text(
        """
[providers.p1]
protocol = "responses"
base_url = "https://api.example.com/v1"
api_key = "k"

[private]
enabled = true
persona_file = "persona.md"
knowledge_files = ["knowledge.md"]
fallback_models = [
  { provider = "p1", name = "fb-inherit" },
  { provider = "p1", name = "fb-override", modalities = ["text", "image", "audio", "file"] },
]

[private.model]
provider = "p1"
name = "main-model"
modalities = ["text", "image", "file"]

[private.context]
tool_output_max_chars = 120000
trigger_percent = 85
target_percent = 40

[private.context.idle_compaction]
enabled = true
after_minutes = 60
min_tokens = 10000
keep_recent_turns = 2
fallback_models = []

[private.context.idle_compaction.model]
provider = "deleted_provider"
name = "legacy-model"

[private.subagent]
default_max_steps = 0
max_depth = 3
stall_notice_seconds = 300.0
""".strip(),
        encoding="utf-8",
    )

    store = ConfigStore(cfg_path)
    scope = ConversationScope(bot_id="b", kind="private", peer_id="u")
    endpoints = store.settings.session_endpoints(scope)
    assert [ep.model for ep in endpoints] == ["main-model", "fb-inherit", "fb-override"]
    assert endpoints[0].modalities == ["text", "image", "file"]
    assert endpoints[1].modalities == ["text", "image", "file"]
    assert endpoints[2].modalities == ["text", "image", "audio", "file"]
    assert endpoints[0].compaction_trigger_percent == 85
    assert endpoints[0].compaction_target_percent == 40
    assert endpoints[0].tool_output_max_chars == 120_000
    assert store.settings.private.subagent.default_max_steps == 0
    assert store.settings.private.subagent.max_depth == 3

    # 默认值与死代码移除校验
    assert ContextSettings().tool_output_max_chars == 100_000
    assert ContextSettings().trigger_percent == 80
    assert ContextSettings().target_percent == 35
    assert SubagentSettings().default_max_steps == 80
    assert SubagentSettings().max_depth == 2
    assert SubagentSettings(max_depth=0).max_depth == 0
    assert MCPSettings().defer_threshold == 40
    assert MCPSettings().proxy == ""
    assert NapCatSettings().proxy == ""
    assert NapCatSettings().allow_private_media_urls is False
    assert ModelChoice().modalities is None
    assert not hasattr(MyBotSettings, "session_endpoint")
    assert not hasattr(MyBotSettings, "compaction_endpoints")
    assert not hasattr(MyBotSettings, "compaction_endpoint")
    assert not hasattr(MyBotSettings, "turn_compaction_endpoints")

    with pytest.raises(ValueError, match="必须小于触发比例"):
        ContextSettings(trigger_percent=60, target_percent=60)


def test_diagnostics_preserves_message_and_redacts_secrets() -> None:
    raw = (
        "auth failed Bearer abcdefgh12345678 key=sk-1234567890abcdef12 "
        "https://user:pass@example.com/v1?api_key=topsecret "
        "data:image/png;base64," + "A" * 40
    )
    cleaned = sanitize_error_message(raw, max_chars=500)
    assert "auth failed" in cleaned
    for leaked in ("abcdefgh12345678", "sk-1234567890abcdef12", "user:pass", "topsecret", "A" * 30):
        assert leaked not in cleaned
    meta = remote_error_metadata(
        {"error": {"code": "invalid_request_error", "param": "input", "message": raw}}
    )
    assert "invalid_request_error" in meta
    assert "字段 input" in meta
    assert "auth failed" in meta
    assert "topsecret" not in meta

    # 统一脱敏回归：普通英文词不被误伤，任意 scheme 凭据、查询参数、KV 密钥与 URL-safe base64 均脱敏
    from mybot.contracts import sanitize_error_text
    from mybot.image import _sanitize_error_message

    prose = _sanitize_error_message("Cannot skip skin sketch via https://u:p@proxy.local/v1")
    assert prose == "Cannot skip skin sketch via https://[REDACTED]@proxy.local/v1"

    mcp_url = sanitize_error_text(
        "POST https://api.example.com/mcp?token=secret12345&key=mykey99999&signature=sig789"
    )
    assert "secret12345" not in mcp_url and "mykey99999" not in mcp_url and "sig789" not in mcp_url
    assert "?token=[REDACTED]&key=[REDACTED]&signature=[REDACTED]" in mcp_url

    socks = sanitize_error_message(
        "proxy error socks5://user:pass@10.0.0.1:1080 token=mysecret1234 "
        "password=pw999 cookie=sid=xyz refresh_token=rt888 AKIAIOSFODNN7EXAMPLE "
        "data:audio/mp3;base64,ab_-1234567890abcdefghijKLMN==",
        max_chars=500,
    )
    for leaked in (
        "user:pass",
        "mysecret1234",
        "pw999",
        "sid=xyz",
        "rt888",
        "AKIAIOSFODNN7EXAMPLE",
        "1234567890abcdefghij",
    ):
        assert leaked not in socks
    assert "socks5://[REDACTED]@10.0.0.1:1080" in socks


def test_resilience_simplified_classification_cooldown_and_semaphore() -> None:
    # 不再依赖脆弱英文自然语言配额词典，普通 429 走短限流
    c_short = classify_provider_error(
        429,
        headers={"Retry-After": "15"},
        payload={"error": {"message": "all available accounts busy"}},
    )
    assert c_short.error_class == "rate_limit_short"
    assert c_short.retryable is True
    assert c_short.retry_after == 15.0
    assert "all available accounts busy" in c_short.message

    # 长 Retry-After / 结构化配额码 / HTTP 402 识别为 quota_exhausted
    assert classify_provider_error(429, headers={"Retry-After": "600"}).error_class == "quota_exhausted"
    assert (
        classify_provider_error(429, payload={"error": {"code": "insufficient_quota"}}).error_class
        == "quota_exhausted"
    )
    assert classify_provider_error(402).error_class == "quota_exhausted"


async def test_coordinator_exact_cooldown_recovery_and_semaphore() -> None:
    coord = ProviderCoordinator()
    ep = ModelEndpoint(
        provider_name="p1",
        protocol="responses",
        base_url="https://api.example.com/v1",
        model="m1",
        max_concurrent_requests=1,
    )
    other_model = ep.model_copy(update={"model": "m2"})
    coord.record_quota_exhausted(ep, reset_seconds=60.0)
    assert not coord.is_available(ep)
    assert coord.is_available(other_model)

    with pytest.raises(CircuitOpenError):
        async with coord.acquire(ep, "model"):
            pass

    # 冷却时间到期后自动恢复，无 half-open 探针锁死
    coord._routes[coord.model_key(ep)].cooldown_until = time.monotonic() - 1.0
    assert coord.is_available(ep)
    async with coord.acquire(ep, "model") as started_at:
        coord.record_success(ep, started_at)

    # asyncio.Semaphore 并发限制
    entered = asyncio.Event()
    release = asyncio.Event()
    active_peak = 0
    active_now = 0

    async def hold() -> None:
        nonlocal active_peak, active_now
        async with coord.acquire(ep, "model"):
            active_now += 1
            active_peak = max(active_peak, active_now)
            entered.set()
            await release.wait()
            active_now -= 1

    t1 = asyncio.create_task(hold())
    await entered.wait()
    t2 = asyncio.create_task(hold())
    await asyncio.sleep(0.02)
    assert active_peak == 1
    assert coord.status()["endpoints"][coord.endpoint_key(ep)]["queued"] == 1  # type: ignore[index]
    release.set()
    await asyncio.gather(t1, t2)
    assert active_peak == 1

    # sync_providers 在连接变更时清除对应路由冷却
    coord.sync_providers({"p1": ProviderSettings(base_url="https://api.example.com/v1", api_key="a")})
    coord.record_quota_exhausted(ep, reset_seconds=60.0)
    coord.sync_providers({"p1": ProviderSettings(base_url="https://api.example.com/v1", api_key="b")})
    assert coord.is_available(ep)


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_multimodal_audio_file_video_and_100mb_limit(
    protocol: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    b64 = base64.b64encode(b"fake-media-bytes").decode("ascii")
    ep = ModelEndpoint(
        protocol=protocol,  # type: ignore[arg-type]
        model="multi",
        modalities=["text", "image", "audio", "video", "file"],
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=call_answer(protocol, "rm")))
    ) as client:
        session = ModelSession(ep, "sys", "wake", client=client)
        assert session.media_limit == DEFAULT_MEDIA_LIMIT == 100_000_000
        # ffmpeg 不可用时 audio/ogg 直接按 ogg 透传
        monkeypatch.setattr("mybot.providers.shutil.which", lambda _: None)
        call = (await session.step([])).calls[0]
        session.result(
            call,
            ToolResult.success(
                {
                    "media": [
                        {"type": "audio", "mime_type": "audio/wav", "base64": b64, "size": 16},
                        {"type": "audio", "mime_type": "audio/ogg", "base64": b64, "size": 16},
                        {
                            "kind": "file",
                            "mime_type": "application/pdf",
                            "base64": b64,
                            "filename": "report.pdf",
                            "size_bytes": 16,
                        },
                        {"type": "video", "mime_type": "video/mp4", "base64": b64, "size": 16},
                    ]
                }
            ),
        )
        session.flush_media()
        media_entry = next(e for e in session.entries if e.kind == "media")
        parts = media_entry.payload["content"]
        assert isinstance(parts, list)
        # audio 均支持双协议 input_audio
        assert parts[1] == {"type": "input_audio", "input_audio": {"data": b64, "format": "wav"}}
        assert parts[2] == {"type": "input_audio", "input_audio": {"data": b64, "format": "ogg"}}
        if protocol == "responses":
            assert parts[3] == {
                "type": "input_file",
                "filename": "report.pdf",
                "file_data": f"data:application/pdf;base64,{b64}",
            }
            assert parts[4] == {
                "type": "input_video",
                "video_url": f"data:video/mp4;base64,{b64}",
            }
        else:
            assert parts[3] == {
                "type": "file",
                "file": {
                    "filename": "report.pdf",
                    "file_data": f"data:application/pdf;base64,{b64}",
                },
            }
            assert parts[4] == {
                "type": "video_url",
                "video_url": {"url": f"data:video/mp4;base64,{b64}"},
            }


_VALID_MOCK_MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x04test\xff\xfb\x90\x00" + b"\x00" * 64
_HEADER_ONLY_MP3 = (
    b"ID3\x04\x00\x00\x00\x00\x01\x06"
    b"TXXX\x00\x00\x00\x12\x00\x00\x03major_brand\x00M4A \x00"
    b"TXXX\x00\x00\x00\x13\x00\x00\x03minor_version\x00512\x00"
    b"TXXX\x00\x00\x00 \x00\x00\x03compatible_brands\x00M4A isomiso2\x00"
    b"TSSE\x00\x00\x00\x0f\x00\x00\x03Lavf59.27.100\x00" + b"\x00" * 10
)
_GOOGLE_INVALID_MEDIA_400: JsonObject = {
    "error": {
        "code": 400,
        "message": "Unable to process input: the file or media data is empty, corrupted, or malformed.",
        "status": "INVALID_ARGUMENT",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "INVALID_MEDIA",
                "domain": "cloudcode-pa.googleapis.com",
                "metadata": {"error_number": "2011"},
            }
        ],
    }
}


def test_audio_transcode_to_mp3_with_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_cmds: list[list[str]] = []
    seen_input_bytes: list[bytes] = []
    seen_temp_paths: list[Path] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen_cmds.append(cmd)
        in_path = Path(cmd[cmd.index("-i") + 1])
        out_path = Path(cmd[-1])
        assert in_path.name != "pipe:0" and out_path.name != "pipe:1"
        assert in_path.is_file()
        seen_input_bytes.append(in_path.read_bytes())
        seen_temp_paths.append(in_path.parent)
        out_path.write_bytes(_VALID_MOCK_MP3)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr("mybot.providers.shutil.which", lambda _: "/usr/bin/ffmpeg")
    monkeypatch.setattr("mybot.providers.subprocess.run", fake_run)
    session = ModelSession(
        ModelEndpoint(protocol="responses", model="m", modalities=["text", "audio"]),
        "sys",
        "wake",
    )
    errs = session.add_media(
        [MediaInput("audio", "audio/amr", base64.b64encode(b"amr-payload").decode("ascii"))]
    )
    assert errs == []
    assert seen_input_bytes == [b"amr-payload"]
    assert "-map" in seen_cmds[0] and "0:a:0" in seen_cmds[0] and "-vn" in seen_cmds[0]
    assert not seen_temp_paths[0].exists()
    media_parts = session.entries[-1].payload["content"]
    assert isinstance(media_parts, list)
    assert media_parts[1] == {
        "type": "input_audio",
        "input_audio": {
            "data": base64.b64encode(_VALID_MOCK_MP3).decode("ascii"),
            "format": "mp3",
        },
    }


def test_audio_transcode_rejects_header_only_mp3_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(_HEADER_ONLY_MP3) == 144
    assert not _has_mp3_audio_frames(b"")
    assert not _has_mp3_audio_frames(_HEADER_ONLY_MP3)
    assert not _has_mp3_audio_frames(_HEADER_ONLY_MP3 + b"TAG" + b"\x00" * 125)
    assert not _has_mp3_audio_frames(b"\xff\xfb\x00\x00" + b"\x00" * 16)
    assert not _has_mp3_audio_frames(b"\xff\xfb\xf0\x00" + b"\x00" * 16)
    assert not _has_mp3_audio_frames(b"\xff\xfd\x90\x00" + b"\x00" * 16)
    assert _has_mp3_audio_frames(_VALID_MOCK_MP3)
    assert _has_mp3_audio_frames(b"\xff\xf3\x64\x00")

    def fake_header_only(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        Path(cmd[-1]).write_bytes(_HEADER_ONLY_MP3)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"partial file")

    monkeypatch.setattr("mybot.providers.shutil.which", lambda _: "/usr/bin/ffmpeg")
    monkeypatch.setattr("mybot.providers.subprocess.run", fake_header_only)

    raw_b64 = base64.b64encode(b"fake-m4a").decode("ascii")
    assert _transcode_audio_to_mp3(raw_b64, "audio/mp4") is None

    ep = ModelEndpoint(protocol="chat_completions", model="m", modalities=["text", "audio"])
    session = ModelSession(ep, "sys", "wake")
    assert session.add_media([MediaInput("audio", "audio/mp4", raw_b64)]) == []
    parts = session.entries[-1].payload["content"]
    assert isinstance(parts, list)
    assert parts[1] == {"type": "input_audio", "input_audio": {"data": raw_b64, "format": "m4a"}}

    amr_errs = session.add_media([MediaInput("audio", "audio/amr", raw_b64)])
    assert len(amr_errs) == 1 and "audio/amr" in amr_errs[0]


def test_real_ffmpeg_transcodes_m4a_with_trailing_moov(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("当前环境未安装 ffmpeg")
    m4a_path = tmp_path / "trailing_moov.m4a"
    proc = subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.3",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(m4a_path),
        ],
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    raw = m4a_path.read_bytes()
    assert raw.find(b"mdat") < raw.find(b"moov")
    converted = _transcode_audio_to_mp3(base64.b64encode(raw).decode("ascii"), "audio/mp4")
    assert converted is not None
    mp3_raw = base64.b64decode(converted)
    assert len(mp3_raw) > 1024 and _has_mp3_audio_frames(mp3_raw)


async def test_audio_transcode_offloaded_to_thread_in_async_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    seen_threads: list[int] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen_threads.append(threading.get_ident())
        Path(cmd[-1]).write_bytes(_VALID_MOCK_MP3)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr("mybot.providers.shutil.which", lambda _: "/usr/bin/ffmpeg")
    monkeypatch.setattr("mybot.providers.subprocess.run", fake_run)

    amr_b64 = base64.b64encode(b"amr").decode("ascii")
    mp3_b64 = base64.b64encode(_VALID_MOCK_MP3).decode("ascii")
    ep = ModelEndpoint(protocol="responses", model="m", modalities=["text", "audio"])

    # 1. 事件循环内误调同步 add_media 不得同步阻塞调用 subprocess.run
    sync_guard_session = ModelSession(ep, "sys", "wake")
    sync_errs = sync_guard_session.add_media([MediaInput("audio", "audio/amr", amr_b64)])
    assert len(sync_errs) == 1
    assert seen_threads == []

    # 2. add_media_async 与 step() 内的 flush_media_async 均经 asyncio.to_thread 转码
    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json=call_answer("responses", "rm") if calls == 1 else answer("responses", "ok"),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        session = ModelSession(ep, "sys", "wake", client=client)
        assert await session.add_media_async([MediaInput("audio", "audio/amr", amr_b64)]) == []
        call = (await session.step([])).calls[0]
        session.result(
            call,
            ToolResult.success(
                {"media": [{"type": "audio", "mime_type": "audio/amr", "base64": amr_b64}]}
            ),
        )
        await session.step([])

    assert len(seen_threads) == 2
    assert all(tid != loop_thread for tid in seen_threads)
    media_entries = [e for e in session.entries if e.kind == "media"]
    assert len(media_entries) == 2
    for entry in media_entries:
        parts = entry.payload["content"]
        assert isinstance(parts, list)
        assert parts[1] == {
            "type": "input_audio",
            "input_audio": {"data": mp3_b64, "format": "mp3"},
        }


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
async def test_invalid_media_unloads_only_unaccepted_media_and_recovers(
    protocol: str,
) -> None:
    good_img_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\ngood").decode("ascii")
    bad_mp3_b64 = base64.b64encode(_HEADER_ONLY_MP3).decode("ascii")
    ep = ModelEndpoint(
        protocol=protocol,  # type: ignore[arg-type]
        model="gemini-4-neon",
        modalities=["text", "image", "audio"],
    )
    bodies: list[dict[str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        bodies.append(body)
        if len(bodies) == 1:
            return httpx.Response(200, json=call_answer(protocol, "read_bad_audio"))
        if len(bodies) == 2:
            assert bad_mp3_b64 in json.dumps(body)
            return httpx.Response(400, json=_GOOGLE_INVALID_MEDIA_400)
        return httpx.Response(200, json=answer(protocol, "recovered"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        session = ModelSession(ep, "sys", "wake", client=client)
        assert await session.add_media_async([MediaInput("image", "image/png", good_img_b64)]) == []
        call = (await session.step([])).calls[0]
        img_bytes = session.media_bytes
        assert img_bytes > 0

        session.result(
            call,
            ToolResult.success(
                {"media": [{"type": "audio", "mime_type": "audio/mpeg", "base64": bad_mp3_b64}]}
            ),
        )
        reply = await session.step([])

    assert reply.text == "recovered"
    assert len(bodies) == 3
    retry_dump = json.dumps(bodies[2], ensure_ascii=False)
    assert good_img_b64 in retry_dump
    assert bad_mp3_b64 not in retry_dump
    assert "未能被模型接口解析，已卸载" in retry_dump
    assert "Unable to process input" in retry_dump
    assert session.media_bytes == img_bytes
    media_entries = [e for e in session.entries if e.kind == "media"]
    assert media_entries[0].accepted and not media_entries[0].pruned
    assert media_entries[1].pruned and media_entries[1].media_bytes == 0


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
async def test_rejected_inputs_leave_accepted_context_and_tool_receipts(protocol: str) -> None:
    ep = ModelEndpoint(protocol=protocol, model="main")  # type: ignore[arg-type]
    bodies: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.dumps(json.loads(req.content), ensure_ascii=False)
        bodies.append(body)
        if "拒绝样本" in body:
            return httpx.Response(400, json={"error": {
                "code": "invalid_prompt",
                "message": "AI Studio rejected current input: prohibited_content",
            }})
        if len(bodies) == 1:
            return httpx.Response(200, json=call_answer(protocol, "tool-id"))
        return httpx.Response(200, json=answer(protocol, "已恢复"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        session = ModelSession(ep, "sys", "已接受的唤醒", client=client)
        session.fallback_endpoints = [ep.model_copy(update={"model": "backup"})]
        call = (await session.step([])).calls[0]
        session.result(call, ToolResult.success({"messages": ["拒绝样本"]}))
        with pytest.raises(ProviderError, match="prohibited_content"):
            await session.step([])
        session.end_turn("error")
        session.begin_turn("拒绝样本唤醒")
        session.add_background("拒绝样本历史", "history")
        with pytest.raises(ProviderError, match="prohibited_content"):
            await session.step([])
        session.end_turn("error")
        session.begin_turn("继续")
        assert (await session.step([])).text == "已恢复"
    assert len(bodies) == 4
    assert "拒绝样本" not in bodies[-1] and "已接受的唤醒" in bodies[-1]
    assert "工具结果正文已移除" in bodies[-1] and bodies[-1].count("tool-id") >= 2
    assert classify_provider_error(400, {}, {"error": {"code": "invalid_prompt"}}).reason != "input_rejected"


async def test_stream_wrapped_content_policy_aborts_without_retry_fallback_or_breaker_trip() -> None:
    policy_payload: JsonObject = {
        "error": {
            "code": "upstream_error",
            "type": "server_error",
            "message": (
                "Internal server error: AI Studio ended generation for content policy: "
                "OTHER: This request was blocked by Gemini's filters."
            ),
        }
    }
    for status in (200, 502):
        classified = classify_provider_error(status, {}, policy_payload)
        assert classified.error_class == "permanent"
        assert classified.reason == "input_rejected"
        assert classified.retryable is False
    assert permanent_request_error(policy_payload) is True

    plain_upstream: JsonObject = {
        "error": {
            "code": "upstream_error",
            "type": "server_error",
            "message": "Internal server error: upstream connection reset",
        }
    }
    transient = classify_provider_error(200, {}, plain_upstream)
    assert transient.error_class == "transient" and transient.retryable is True
    assert permanent_request_error(plain_upstream) is False

    ep = ModelEndpoint(
        provider_name="aistudio2api",
        protocol="chat_completions",
        model="gemini-4-neon",
        stream=True,
        max_retries=2,
    )
    coordinator = ProviderCoordinator()
    seen_models: list[str] = []
    seen_bodies: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        parsed = json.loads(req.content)
        seen_models.append(str(parsed["model"]))
        dumped = json.dumps(parsed, ensure_ascii=False)
        seen_bodies.append(dumped)
        if "触发拦截样本" in dumped:
            sse = f"data: {json.dumps(policy_payload, ensure_ascii=False)}\n\n"
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode("utf-8"),
            )
        chunk = {
            "choices": [
                {"delta": {"content": "正常回复"}, "finish_reason": "stop"},
            ]
        }
        sse = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\ndata: [DONE]\n\n"
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse.encode("utf-8"),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        session = ModelSession(ep, "sys", "已接受的对话", client=client, coordinator=coordinator)
        session.fallback_endpoints = [
            ep.model_copy(update={"model": "gemini-4-carbon"}),
            ep.model_copy(update={"model": "gemini-4-hydrogen"}),
        ]
        assert (await session.step([])).text == "正常回复"
        session.end_turn("completed")

        session.begin_turn("触发拦截样本唤醒")
        session.add_background("触发拦截样本历史", "history")
        with pytest.raises(ProviderError, match="ended generation for content policy"):
            await session.step([])
        session.end_turn("error")

        # 单次拦截不触发同模型重试、不切备选模型、不污染健康状态
        assert seen_models == ["gemini-4-neon", "gemini-4-neon"]
        models_health = coordinator.status()["models"]
        assert isinstance(models_health, list)
        assert all(
            isinstance(item, dict) and item["consecutive_failures"] == 0 and item["state"] == "closed"
            for item in models_health
        )

        # 未接受的拦截批次已清理，后续轮次立即恢复
        session.begin_turn("下一轮正常问题")
        assert (await session.step([])).text == "正常回复"

    assert seen_models == ["gemini-4-neon", "gemini-4-neon", "gemini-4-neon"]
    assert "触发拦截样本" not in seen_bodies[-1]
    assert "已接受的对话" in seen_bodies[-1]


async def test_content_filter_and_compaction_policy_stop_without_fallback() -> None:
    calls: list[str] = []

    def filter_handler(req: httpx.Request) -> httpx.Response:
        parsed = json.loads(req.content)
        calls.append(str(parsed["model"]))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "content_filter", "message": {"role": "assistant", "content": ""}}
                ]
            },
        )

    ep = ModelEndpoint(protocol="chat_completions", model="primary", max_retries=2)
    async with httpx.AsyncClient(transport=httpx.MockTransport(filter_handler)) as client:
        session = ModelSession(ep, "sys", "wake", client=client)
        session.fallback_endpoints = [ep.model_copy(update={"model": "backup"})]
        before = copy.deepcopy(session.items)
        with pytest.raises(ProviderError, match="内容过滤"):
            await session.step([])
        assert calls == ["primary"]
        assert session.items == before

    compaction_calls: list[str] = []

    def compaction_policy_handler(req: httpx.Request) -> httpx.Response:
        parsed = json.loads(req.content)
        compaction_calls.append(str(parsed["model"]))
        return httpx.Response(
            502,
            json={
                "error": {
                    "code": "upstream_error",
                    "type": "server_error",
                    "message": "AI Studio ended generation for content policy: SAFETY: blocked",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(compaction_policy_handler)) as client:
        session = ModelSession(ep, "sys", "第一轮历史", client=client)
        with pytest.raises(CompactionError, match="内容策略中止"):
            await session._summarize_entries(
                list(session.entries[1:]),
                [ep, ep.model_copy(update={"model": "backup-1"}), ep.model_copy(update={"model": "backup-2"})],
            )
    assert compaction_calls == ["primary"]


async def test_invalid_media_classification_and_fallback_behavior() -> None:
    classified = classify_provider_error(400, {}, _GOOGLE_INVALID_MEDIA_400)
    assert classified.error_class == "permanent" and classified.reason == "invalid_media"

    non_media = classify_provider_error(
        400, {}, {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "bad tool schema"}}
    )
    assert non_media.error_class == "permanent" and non_media.reason == "permanent_error"

    bad_mp3_b64 = base64.b64encode(_HEADER_ONLY_MP3).decode("ascii")
    primary = ModelEndpoint(
        provider_name="p1",
        protocol="chat_completions",
        base_url="https://p1.example/v1",
        model="m1",
        max_retries=0,
        modalities=["text", "audio"],
    )
    secondary = ModelEndpoint(
        provider_name="p2",
        protocol="chat_completions",
        base_url="https://p2.example/v1",
        model="m2",
        max_retries=0,
        modalities=["text", "audio"],
    )
    seen: list[tuple[str, bool]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        has_bad = bad_mp3_b64 in req.content.decode("utf-8")
        seen.append((req.url.host, has_bad))
        if has_bad:
            return httpx.Response(400, json=_GOOGLE_INVALID_MEDIA_400)
        return httpx.Response(503, json={"error": {"message": "upstream down"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        session = ModelSession(primary, "sys", "wake", client=client)
        session.fallback_endpoints = [primary, secondary]
        assert await session.add_media_async([MediaInput("audio", "audio/mpeg", bad_mp3_b64)]) == []
        with pytest.raises(ProviderError):
            await session.step([])

    # 主备均先携带原始媒体尝试；全部报 invalid_media 后卸载重试，且即便最终失败也已清理回滚账本中的坏媒体
    assert seen[:3] == [("p1.example", True), ("p2.example", True), ("p2.example", False)]
    media_entries = [e for e in session.entries if e.kind == "media"]
    assert len(media_entries) == 1 and media_entries[0].pruned and session.media_bytes == 0


def test_audio_and_file_token_estimation() -> None:
    # 10 MB WAV 不再被错算成 163,840 tokens
    ten_mb_b64 = "A" * (10 * 1024 * 1024 * 4 // 3)
    wav_tokens = estimate_tokens(
        {"type": "input_audio", "input_audio": {"data": ten_mb_b64, "format": "wav"}}
    )
    assert 2_000 <= wav_tokens <= 6_000

    one_mb_b64 = "A" * (1024 * 1024 * 4 // 3)
    mp3_tokens = estimate_tokens(
        {"type": "input_audio", "input_audio": {"data": one_mb_b64, "format": "mp3"}}
    )
    assert 800 <= mp3_tokens <= 2_000

    tiny_tokens = estimate_tokens(
        {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "mp3"}}
    )
    assert tiny_tokens == 256

    pdf_tokens = estimate_tokens(
        {"type": "input_file", "filename": "a.pdf", "file_data": f"data:application/pdf;base64,{one_mb_b64}"}
    )
    assert 500 <= pdf_tokens <= 2_000


async def test_oversized_error_body_triggers_context_overflow_compaction() -> None:
    normal = 0
    summaries = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal normal, summaries
        body = json.loads(request.content)
        if "tools" not in body:
            summaries += 1
            return httpx.Response(200, json=answer("responses", "精简摘要"))
        normal += 1
        if normal == 1:
            return httpx.Response(
                400,
                json={"error": {"code": "context_length_exceeded", "message": "x" * 70_000}},
            )
        return httpx.Response(200, json=answer("responses", "ok"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = ModelSession(
            ModelEndpoint(protocol="responses", model="test", max_retries=0),
            "sys",
            "wake",
            client=client,
        )
        session.add_background("旧历史" * 400)
        reply = await session.step([])
        assert reply.text == "ok"
        assert summaries == 1 and normal == 2


def test_spill_relaxed_limits_and_cold_trim_behavior() -> None:
    assert DEFAULT_SPILL_READ_LIMIT == 32_000
    assert MAX_SPILL_READ_LIMIT == 128_000
    store = OutputSpillStore()
    long_msg = "M" * 1800
    gated, sid = gate_tool_output(
        "demo", ToolResult(status="ok", data={"x": "a" * 3000}, message=long_msg), max_chars=2000, store=store
    )
    assert sid is not None
    assert gated.message == long_msg  # 2000 以内完整保留

    # cold_trim 预览 2000 字且保留换行与缩进，并豁免 4 个关键只读工具
    assert COLD_PRUNE_PREVIEW_CHARS == 2_000
    ledger = ContextLedger("sys", "turn1")
    multiline = "def foo():\n    line1 = 1\n    line2 = 2\n" + ("    x = 'abc'\n" * 250)
    exempt_tools = ("skill__load", "qq__search_tools", "qq__read_spill", "subagent__inspect")
    calls = [ToolCall(f"c{i}", name, {}) for i, name in enumerate((*exempt_tools, "workspace__read_file"))]
    grp = ledger.register_group(calls)
    for call in calls:
        raw = json.dumps(ToolResult.success({"content": multiline}).model_dump(mode="json"), ensure_ascii=False)
        ledger.append(
            "tool_result",
            {"type": "function_call_output", "call_id": call.id, "output": raw},
            call_id=call.id,
            tool_name=call.name,
            group_id=grp.group_id,
        )
        grp.received.add(call.id)
    ledger.turn = 2
    changed, _, _ = ledger.cold_trim(protocol="responses", spill_store=store)
    assert changed
    by_name = {e.tool_name: e for e in ledger.entries if e.kind == "tool_result"}
    for name in exempt_tools:
        assert by_name[name].pruned is False
    pruned_entry = by_name["workspace__read_file"]
    assert pruned_entry.pruned is True
    parsed = json.loads(str(pruned_entry.payload["output"]))
    assert "\\n    line1 = 1\\n    line2 = 2\\n" in parsed["summary"]
    assert len(parsed["summary"]) >= 1900

    # 字符串/preview 负载保留原始换行与缩进（不再被 split() 压扁为单行）
    ledger_raw = ContextLedger("sys", "turn1")
    g2 = ledger_raw.register_group([ToolCall("c_prev", "workspace__exec", {})])
    raw_prev = json.dumps(
        ToolResult.success({"preview": multiline, "spill_id": "sp_demo"}).model_dump(mode="json"),
        ensure_ascii=False,
    )
    ledger_raw.append(
        "tool_result",
        {"type": "function_call_output", "call_id": "c_prev", "output": raw_prev},
        call_id="c_prev",
        tool_name="workspace__exec",
        group_id=g2.group_id,
    )
    g2.received.add("c_prev")
    ledger_raw.turn = 2
    changed2, _, _ = ledger_raw.cold_trim(protocol="responses", spill_store=store)
    assert changed2
    parsed_prev = json.loads(str(ledger_raw.entries[-1].payload["output"]))
    assert "\n    line1 = 1\n    line2 = 2\n" in parsed_prev["summary"]


async def test_cold_trim_only_triggers_above_40_percent_occupancy() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=answer("responses", "ok")))
    ) as client:
        session = ModelSession(
            ModelEndpoint(protocol="responses", model="test", max_context_tokens=200_000, cache_cold_seconds=10),
            "sys",
            "t1",
            client=client,
        )
        grp = session.ledger.register_group([ToolCall("c1", "workspace__read_file", {})])
        session.ledger.append(
            "tool_result",
            {"type": "function_call_output", "call_id": "c1", "output": "x" * 5000},
            call_id="c1",
            tool_name="workspace__read_file",
            group_id=grp.group_id,
        )
        grp.received.add("c1")
        session.end_turn("completed")
        session.begin_turn("t2")
        session.ledger.last_request_at = time.monotonic() - 100
        await session.step([])
        assert session.ledger.prunes == 0  # 低占用（< 40%）不破坏历史

        # 高占用（> 40%）且缓存已冷时，新轮首步触发 cold_trim
        small_session = ModelSession(
            ModelEndpoint(protocol="responses", model="test", max_context_tokens=4_096, cache_cold_seconds=10),
            "sys",
            "t1",
            client=client,
        )
        g2 = small_session.ledger.register_group([ToolCall("c2", "workspace__read_file", {})])
        small_session.ledger.append(
            "tool_result",
            {"type": "function_call_output", "call_id": "c2", "output": "x" * 7000},
            call_id="c2",
            tool_name="workspace__read_file",
            group_id=g2.group_id,
        )
        g2.received.add("c2")
        small_session.end_turn("completed")
        small_session.begin_turn("t2")
        small_session.ledger.last_request_at = time.monotonic() - 100
        await small_session.step([])
        assert small_session.ledger.prunes == 1


async def test_single_pass_compaction_and_per_endpoint_chunk_budget() -> None:
    summary_calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "tools" not in body:
            summary_calls.append(str(body["input"][1]["content"]))
            # 返回略高于 target(35%) 但低于 before 和 hard_limit 的摘要，验证不再二次摘要
            return httpx.Response(200, json=answer("responses", "摘要" * 1800))
        return httpx.Response(200, json=answer("responses", "ok"))

    primary = ModelEndpoint(
        provider_name="big",
        protocol="responses",
        model="big-model",
        max_context_tokens=16_000,
        compaction_trigger_percent=80,
        compaction_target_percent=20,
    )
    tiny_fb = ModelEndpoint(
        provider_name="tiny",
        protocol="responses",
        model="tiny-model",
        max_context_tokens=4_096,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = ModelSession(primary, "sys", "wake", client=client)
        session.fallback_endpoints = [primary, tiny_fb]
        # ~7000 tokens 的背景（> tiny 4096*0.60=2457，但 < primary 16000*0.60=9600）
        session.add_background("history_word " * 1800)
        await session._compact([], endpoints=[primary, tiny_fb])
    # 按当前实际执行端点 big(16k) 分片 => 仅 1 片，且不触发二次摘要
    assert len(summary_calls) == 1
    assert session.ledger.compactions == 1


async def test_length_truncation_vs_content_filter() -> None:
    # chat_completions length 截断了工具调用 JSON：不抛 ProviderError，标记 truncated=True 且 call.invalid=True
    truncated_resp = {
        "choices": [
            {
                "finish_reason": "length",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-cut",
                            "type": "function",
                            "function": {"name": "workspace__write_file", "arguments": '{"path": "a'},
                        }
                    ],
                },
            }
        ]
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=truncated_resp))
    ) as client:
        s = ModelSession(ModelEndpoint(protocol="chat_completions", model="m"), "sys", "wake", client=client)
        reply = await s.step([])
        assert reply.truncated is True
        assert len(reply.calls) == 1 and reply.calls[0].invalid is True

    # responses content_filter 抛明确过滤错误
    filtered_resp = {
        "status": "incomplete",
        "incomplete_details": {"reason": "content_filter"},
        "output": [],
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=filtered_resp))
    ) as client:
        s = ModelSession(ModelEndpoint(protocol="responses", model="m"), "sys", "wake", client=client)
        with pytest.raises(ProviderError, match="内容过滤"):
            await s.step([])


async def test_no_deepcopy_without_fallback_and_fast_measure(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    real_deepcopy = copy.deepcopy

    def spy_deepcopy(obj, memo=None):
        nonlocal calls
        if isinstance(obj, ContextLedger):
            calls += 1
        return real_deepcopy(obj, memo)

    monkeypatch.setattr("mybot.providers.copy.deepcopy", spy_deepcopy)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=answer("responses", "ok")))
    ) as client:
        s = ModelSession(ModelEndpoint(protocol="responses", model="m"), "sys", "wake", client=client)
        await s.step([])
        assert calls == 0

        retained = ConversationSession(s, ConversationScope(bot_id="b", kind="private", peer_id="u"))

        def forbid_dumps(*_a, **_kw):
            raise AssertionError("measure() 不应调用 json.dumps")

        monkeypatch.setattr("mybot.runtime.json.dumps", forbid_dumps)
        assert retained.measure() > 0


async def test_same_protocol_route_switch_keeps_structured_messages_and_cross_protocol_unwraps() -> None:
    ep_a = ModelEndpoint(provider_name="pa", protocol="chat_completions", model="m-a")
    ep_b = ModelEndpoint(provider_name="pb", protocol="chat_completions", model="m-b")
    ep_r = ModelEndpoint(provider_name="pr", protocol="responses", model="m-r")
    s = ModelSession(ep_a, "sys", "first-wake")
    grp = s.ledger.register_group([ToolCall("c1", "lookup", {"q": "1"})])
    s.ledger.append(
        "output",
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "secret-thought",
            "reasoning_details": [{"sig": "abc"}],
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": '{"q":"1"}'}}
            ],
        },
        group_id=grp.group_id,
    )
    s.ledger.append(
        "tool_result",
        {"role": "tool", "tool_call_id": "c1", "content": '{"status":"ok"}'},
        call_id="c1",
        tool_name="lookup",
        group_id=grp.group_id,
    )
    grp.received.add("c1")
    s.end_turn("completed")

    # 同协议切换：保留原始结构化消息与顺序，不拍扁成 transfer JSON，且剥离跨模型推理字段
    await s.configure(ep_b, "sys")
    assert not any(e.kind == "transfer" for e in s.entries)
    assert [e.kind for e in s.entries] == ["system", "wake", "output", "tool_result"]
    assert "reasoning_content" not in s.entries[2].payload
    assert "reasoning_details" not in s.entries[2].payload

    # 跨协议往返切换：展开既有 transfer，避免多层嵌套套娃
    await s.configure(ep_r, "sys")
    await s.configure(ep_a, "sys")
    transfer_texts = [str(e.payload["content"]) for e in s.entries if e.kind == "transfer"]
    assert len(transfer_texts) == 1
    assert transfer_texts[0].count("此前会话资料（已切换模型）：") == 1


def test_loop_guard_ignores_successful_polling_and_blocks_10th_identical_error() -> None:
    guard = LoopGuard(block_threshold=10)
    call = ToolCall("c1", "subagent__inspect", {"id": "sub1"})
    for _ in range(25):
        assert not guard.is_blocked(call)
        assert guard.observe(call, ToolResult.success({"state": "running"})) is None

    err = ToolResult.failure("bad param", "InvalidArguments")
    for i in range(9):
        assert not guard.is_blocked(call), f"unexpected block at {i + 1}"
        assert guard.observe(call, err) is None
    assert guard.is_blocked(call)

    # 一次成功调用清空错误连击
    assert guard.observe(call, ToolResult.success({"ok": True})) is None
    assert not guard.is_blocked(call)


def test_prompts_remove_orchestrate_hard_push_and_empty_ban() -> None:
    assert "subagent__orchestrate" not in SYSTEM_RULES
    assert "subagent__spawn" in SYSTEM_RULES
    assert "不返回空内容" not in SYSTEM_RULES


async def test_concurrent_quota_exhausted_and_short_rate_limit_fails_over_without_long_sleep() -> None:
    coord = ProviderCoordinator()
    primary = ModelEndpoint(
        provider_name="p1",
        protocol="responses",
        base_url="https://concurrent-quota.example/v1",
        model="m-primary",
        max_retries=2,
        quota_cooldown_seconds=10_800.0,
    )
    fallback = ModelEndpoint(
        provider_name="p2",
        protocol="responses",
        base_url="https://concurrent-fallback.example/v1",
        model="m-fallback",
        max_retries=1,
    )
    both_in_flight = asyncio.Event()
    quota_recorded = asyncio.Event()
    in_flight = 0
    fallback_models: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight
        body = json.loads(request.content)
        model = str(body["model"])
        if model == "m-fallback":
            fallback_models.append(model)
            return httpx.Response(200, json=answer("responses", "OK_FROM_FALLBACK"))
        in_flight += 1
        my_order = in_flight
        if in_flight >= 2:
            both_in_flight.set()
        await asyncio.wait_for(both_in_flight.wait(), 2.0)
        if my_order == 1:
            return httpx.Response(
                402,
                json={"error": {"code": "insufficient_quota", "message": "quota exhausted"}},
            )
        await asyncio.wait_for(quota_recorded.wait(), 2.0)
        return httpx.Response(
            429,
            headers={"Retry-After": "2"},
            json={"error": {"code": "rate_limit_exceeded", "message": "try again soon"}},
        )

    orig_record_quota = coord.record_quota_exhausted

    def spy_record_quota(*args, **kwargs):
        rem = orig_record_quota(*args, **kwargs)
        quota_recorded.set()
        return rem

    coord.record_quota_exhausted = spy_record_quota  # type: ignore[method-assign]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sess_a = ModelSession(primary, "sys", "req-a", client=client, coordinator=coord)
        sess_b = ModelSession(primary, "sys", "req-b", client=client, coordinator=coord)
        sess_a.fallback_endpoints = [primary, fallback]
        sess_b.fallback_endpoints = [primary, fallback]
        t0 = time.monotonic()
        reply_a, reply_b = await asyncio.wait_for(
            asyncio.gather(sess_a.step([]), sess_b.step([])),
            timeout=2.0,
        )
        elapsed = time.monotonic() - t0

    assert reply_a.text == "OK_FROM_FALLBACK"
    assert reply_b.text == "OK_FROM_FALLBACK"
    assert elapsed < 1.5
    assert len(fallback_models) == 2

    # 并发瞬态错误跨阈值不会把 3 小时配额冷却缩短为 30 秒，短限流也不会把 30 秒硬熔断拉长或污染状态
    for _ in range(6):
        coord.record_transient_failure(primary, reason="http_error")
    assert coord.cooldown_remaining(primary) > 10_000.0
    assert coord.is_circuit_open(primary)

    short_ep = ModelEndpoint(
        provider_name="p3",
        protocol="responses",
        base_url="https://short-hard.example/v1",
        model="m-short",
    )
    for _ in range(5):
        coord.record_transient_failure(short_ep, reason="http_error")
    coord._routes[coord.model_key(short_ep)].cooldown_until = time.monotonic() + 5.0
    soft_rem = coord.record_rate_limit(short_ep, 20.0)
    assert soft_rem <= 20.1
    assert coord._routes[coord.model_key(short_ep)].hard_remaining(time.monotonic()) <= 5.5
