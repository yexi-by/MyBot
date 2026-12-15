"""多协议视频生成工具、参考图角色、续写闭环、同源下载与控制台流式预览测试。"""

import base64
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import cast

import httpx
import pytest
from fastapi.testclient import TestClient
from test_napcat import GROUP, Bot

from mybot.contracts import (
    ConversationScope,
    GeneratedMedia,
    JsonObject,
    ToolContext,
)
from mybot.napcat import MediaReader
from mybot.napcat import build_tools as build_qq_tools
from mybot.napcat.media import detect_video_format
from mybot.registry import ToolRegistry
from mybot.settings import (
    ConversationSettings,
    MyBotSettings,
    Policy,
    VideoSettings,
    WorkspaceSettings,
)
from mybot.video import CATEGORY_LABELS as VIDEO_CATEGORIES
from mybot.video import VideoProgress, preview_video
from mybot.video import build_tools as build_video_tools
from mybot.web import create_app
from mybot.workspace import WorkspaceService
from mybot.workspace import build_tools as build_workspace_tools

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a3ioAAAAASUVORK5CYII="
)
MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 32
WEBM = b"\x1a\x45\xdf\xa3\x93\x42\x82\x88webm\x42\x87\x81\x02" + b"\x00" * 16


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


async def public_ip(_: str) -> str:
    return "8.8.8.8"


def setup_video_test(
    bot: Bot | None = None,
    *,
    video: VideoSettings | None = None,
    scope: ConversationScope = GROUP,
    reader: MediaReader | None = None,
    client: httpx.AsyncClient | None = None,
    workspace_root: Path | None = None,
) -> tuple[ToolRegistry, ToolContext, MyBotSettings, Bot]:
    active_bot = bot or Bot()
    ws_settings = WorkspaceSettings(
        enabled=True, root=str(workspace_root) if workspace_root else "./workspace"
    )
    settings = MyBotSettings(
        video=video
        or VideoSettings(
            enabled=True,
            protocol="flow_jobs",
            base_url="http://192.168.31.158:38000/v1",
            api_key="sk-video-secret-token",
            model="veo-3.1-lite",
            poll_interval=0.5,
            max_retries=0,
        ),
        workspace=ws_settings,
    )
    qq_tools = build_qq_tools()
    ws_service = WorkspaceService(lambda: settings.workspace)
    ws_tools = build_workspace_tools(ws_service)
    vid_tools = build_video_tools(
        lambda: settings.video,
        reader=reader or MediaReader(resolver=public_ip),
        client=client,
    )
    all_tools = [*qq_tools, *ws_tools, *vid_tools]
    policy = Policy(categories={tool.category: True for tool in all_tools})
    settings.groups["10"] = ConversationSettings(enabled=True, policy=policy)
    settings.private = ConversationSettings(enabled=True, policy=policy)

    reg = ToolRegistry(lambda: settings)
    reg.describe_categories(VIDEO_CATEGORIES)
    for tool in all_tools:
        reg.add(tool)
    context = ToolContext(scope, "test-turn", active_bot)
    if workspace_root is not None:
        context.read_workspace = ws_service.read_file
        context.write_workspace = ws_service.write_bytes
    return reg, context, settings, active_bot


def test_detect_video_format_magic_headers() -> None:
    assert detect_video_format(MP4) == ("video/mp4", "mp4")
    assert detect_video_format(WEBM) == ("video/webm", "webm")
    assert detect_video_format(b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00") == (
        "video/quicktime",
        "mov",
    )
    with pytest.raises(ValueError, match="有效视频"):
        detect_video_format(b"<html>502 Bad Gateway</html>")
    with pytest.raises(ValueError, match="有效视频"):
        detect_video_format(b"\x00\x00\x00\x18ftypavif\x00\x00\x00\x00")


async def test_video_tool_visibility_requires_enabled_service_and_policy() -> None:
    reg, context, settings, _ = setup_video_test(
        video=VideoSettings(
            enabled=False,
            base_url="http://192.168.31.158:38000/v1",
            model="veo-3.1-lite",
        )
    )
    assert "video__generate" not in reg.available(context.scope)
    denied = await reg.execute(context, "video__generate", {"prompt": "一只奔跑的橘猫"})
    assert denied.error_type == "PermissionDenied"

    settings.video.enabled = True
    settings.video.model = ""
    assert "video__generate" not in reg.available(context.scope)

    settings.video.model = "veo-3.1-lite"
    assert "video__generate" in reg.available(context.scope)

    settings.groups["10"].policy.categories["video"] = False
    assert "video__generate" not in reg.available(context.scope)


async def test_flow_jobs_reports_remaining_cooldown_without_resubmission() -> None:
    attempts = 0

    def serve(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            429,
            headers={"Retry-After": "305"},
            json={"error": {"code": "ACCOUNT_COOLING", "message": "账号冷却中"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        reg, context, settings, _ = setup_video_test(client=client)
        settings.video.max_retries = 3
        settings.video.timeout = 2
        result = await reg.execute(context, "video__generate", {"prompt": "湖面日出"})
    assert result.status == "error" and attempts == 1
    assert result.message and "账号冷却中" in result.message and "305 秒" in result.message


async def test_flow_jobs_sse_role_ordering_extend_and_qq_send() -> None:
    submitted_bodies: list[JsonObject] = []

    def serve(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/jobs":
            body = cast(JsonObject, json.loads(request.content.decode("utf-8")))
            submitted_bodies.append(body)
            job_id = f"job-{len(submitted_bodies)}"
            return httpx.Response(
                202,
                json={
                    "id": job_id,
                    "kind": "video",
                    "model": "veo-3.1-lite",
                    "status": "queued",
                    "progress": 0,
                    "stage": "queued",
                },
            )
        if request.method == "GET" and request.url.path.endswith("/events"):
            job_id = request.url.path.split("/")[-2]
            sse_lines = [
                f"data: {json.dumps({'job_id': job_id, 'status': 'polling', 'progress': 45, 'stage': 'polling', 'message': '渲染中'})}\n\n".encode(),
                f"data: {json.dumps({'job_id': job_id, 'status': 'completed', 'progress': 100, 'stage': 'completed', 'message': '完成', 'media_id': f'm-{job_id}', 'media_url': f'/media/m-{job_id}'})}\n\n".encode(),
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_ChunkStream(sse_lines),
            )
        if request.method == "GET" and request.url.path.startswith("/v1/jobs/"):
            job_id = request.url.path.split("/")[-1]
            return httpx.Response(
                200,
                json={
                    "id": job_id,
                    "model": "veo-3.1-lite",
                    "status": "completed",
                    "progress": 100,
                    "media_id": f"m-{job_id}",
                    "media_url": f"/media/m-{job_id}",
                    "result": {
                        "media_id": f"m-{job_id}",
                        "upstream_media_id": f"flow-upstream-{job_id}",
                        "media_url": f"/media/m-{job_id}",
                    },
                },
            )
        if request.method == "GET" and request.url.path.startswith("/media/"):
            return httpx.Response(200, headers={"content-type": "video/mp4"}, content=MP4)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http_client:
        reg, context, _settings, bot = setup_video_test(client=http_client)
        context.generated_media["gen_start"] = GeneratedMedia("gen_start", PNG, "image/png")
        context.generated_media["gen_end"] = GeneratedMedia("gen_end", PNG + b"\x01", "image/png")

        # 故意先传 end_frame 再传 start_frame，验证排序为 start_frame -> end_frame
        res = await reg.execute(
            context,
            "video__generate",
            {
                "prompt": "镜头从日出过渡到星空",
                "images": [
                    {"generated_id": "gen_end", "role": "end_frame"},
                    {"generated_id": "gen_start", "role": "start_frame"},
                ],
                "mode": "start_end",
                "aspect_ratio": "16:9",
                "resolution": "1080p",
                "duration": 6,
            },
        )
        assert res.status == "ok" and isinstance(res.data, dict)
        video_info = cast(JsonObject, res.data["video"])
        gen_id = str(video_info["generated_id"])
        assert video_info["mime_type"] == "video/mp4"
        assert video_info["upstream_media_id"] == "flow-upstream-job-1"

        first_refs = cast(list[JsonObject], submitted_bodies[0]["reference_images"])
        assert [r["role"] for r in first_refs] == ["start_frame", "end_frame"]
        assert base64.b64decode(str(first_refs[0]["data_base64"])) == PNG
        assert submitted_bodies[0]["duration_secs"] == 6
        assert submitted_bodies[0]["resolution"] == "1080p"
        assert submitted_bodies[0]["video_mode"] == "start_end"

        # 直接用 generated_id 通过 qq__send_message 发送视频
        sent = await reg.execute(
            context,
            "qq__send_message",
            {"parts": [{"type": "video", "generated_id": gen_id}]},
        )
        assert sent.status == "ok"
        assert bot.calls[0][0] == "send_group_msg"

        # 用刚生成的 generated_id 续写视频，验证自动换算出 upstream_media_id
        ext_res = await reg.execute(
            context,
            "video__generate",
            {
                "prompt": "继续推进镜头进入银河",
                "mode": "extend",
                "source_video_id": gen_id,
            },
        )
        assert ext_res.status == "ok" and isinstance(ext_res.data, dict)
        assert ext_res.data["mode"] == "extend"
        assert submitted_bodies[1]["source_video_media_id"] == "flow-upstream-job-1"
        assert submitted_bodies[1]["video_mode"] == "extend"


async def test_flow_jobs_sse_fallback_to_polling_and_workspace_save(tmp_path: Path) -> None:
    submit_count = 0
    poll_count = 0

    def serve(request: httpx.Request) -> httpx.Response:
        nonlocal submit_count, poll_count
        if request.method == "POST" and request.url.path == "/v1/jobs":
            submit_count += 1
            return httpx.Response(202, json={"id": "job-poll", "status": "queued", "progress": 0})
        if request.url.path == "/v1/jobs/job-poll/events":
            return httpx.Response(404, json={"error": {"message": "sse disabled"}})
        if request.url.path == "/v1/jobs/job-poll":
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(502, text="temporary gateway error")
            if poll_count == 2:
                return httpx.Response(
                    200, json={"id": "job-poll", "status": "polling", "progress": 60}
                )
            return httpx.Response(
                200,
                json={
                    "id": "job-poll",
                    "status": "completed",
                    "progress": 100,
                    "media_id": "m-poll",
                    "media_url": "http://192.168.31.158:38000/media/m-poll",
                },
            )
        if request.url.path == "/media/m-poll":
            return httpx.Response(200, headers={"content-type": "video/mp4"}, content=MP4)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http_client:
        reg, context, settings, _ = setup_video_test(
            video=VideoSettings(
                enabled=True,
                protocol="flow_jobs",
                base_url="http://192.168.31.158:38000/v1",
                api_key="sk-secret",
                model="omni-1.2-flash",
                poll_interval=0.5,
            ),
            client=http_client,
            workspace_root=tmp_path,
        )
        # 缩短测试中轮询等待，仍走完整降级与 502 重试分支
        settings.video = VideoSettings.model_construct(
            **{**settings.video.model_dump(), "poll_interval": 0.01}
        )
        res = await reg.execute(
            context,
            "video__generate",
            {"prompt": "雨中漫步", "workspace_path": "exports/rain.mp4"},
        )
    assert res.status == "ok" and isinstance(res.data, dict)
    assert submit_count == 1
    assert poll_count == 3
    assert (tmp_path / "exports" / "rain.mp4").read_bytes() == MP4
    assert cast(JsonObject, res.data["video"])["workspace_path"] == "exports/rain.mp4"


async def test_chat_completions_sse_stream_and_error_redaction() -> None:
    progress_events: list[VideoProgress] = []

    def serve_ok(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            assert body["stream"] is True
            assert body["duration_secs"] == 8
            chunks = [
                b": keepalive\n\n",
                f"data: {json.dumps({'model': 'veo-3.1-lite', 'choices': [{'delta': {'reasoning_content': '[30% polling] 渲染中\\n'}}]})}\n\n".encode(),
                f"data: {json.dumps({'model': 'veo-3.1-lite', 'choices': [{'delta': {'content': 'https://video.example/media/clip-1.mp4'}}]})}\n\n".encode(),
                b"data: [DONE]\n\n",
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_ChunkStream(chunks),
            )
        if request.method == "GET" and request.url.path == "/media/clip-1.mp4":
            return httpx.Response(200, headers={"content-type": "video/mp4"}, content=MP4)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    cfg = VideoSettings(
        enabled=True,
        protocol="chat_completions",
        base_url="https://video.example/v1",
        api_key="sk-top-secret-key-999",
        model="veo-3.1-lite",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve_ok)) as http_client:
        out = await preview_video(
            cfg,
            "海边日落",
            duration=8,
            client=http_client,
            on_progress=progress_events.append,
        )
    assert not isinstance(out, type(None)) and hasattr(out, "content")
    assert out.content == MP4  # type: ignore[union-attr]
    assert any(p.progress == 30 and p.stage == "polling" for p in progress_events)

    # 流式返回 HTTP 200 但内容为错误文本且回显密钥：必须判失败并脱敏
    def serve_stream_err(request: httpx.Request) -> httpx.Response:
        chunks = [
            f"data: {json.dumps({'model': 'veo-3.1-lite', 'choices': [{'delta': {'content': '生成失败（SAFETY）：拒绝 sk-top-secret-key-999'}}]})}\n\n".encode(),
            b"data: [DONE]\n\n",
        ]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_ChunkStream(chunks),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve_stream_err)) as http_client:
        failed = await preview_video(cfg, "测试报错", client=http_client)
    assert getattr(failed, "status", None) == "error"
    msg = getattr(failed, "message", "")
    assert "SAFETY" in msg
    assert "sk-top-secret-key-999" not in msg
    assert "[REDACTED]" in msg


async def test_openai_videos_multipart_redirect_strips_auth_and_remix() -> None:
    seen_requests: list[httpx.Request] = []
    cdn_headers: dict[str, str] = {}
    polls = 0

    def serve_api(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        seen_requests.append(request)
        if request.method == "POST" and request.url.path == "/v1/videos":
            return httpx.Response(
                200,
                json={"id": "video_abc123", "model": "sora-2", "status": "queued", "progress": 0},
            )
        if request.method == "GET" and request.url.path == "/v1/videos/video_abc123":
            polls += 1
            if polls == 1:
                return httpx.Response(
                    200,
                    json={
                        "id": "video_abc123",
                        "model": "sora-2",
                        "status": "in_progress",
                        "progress": 50,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "id": "video_abc123",
                    "model": "sora-2",
                    "status": "completed",
                    "progress": 100,
                },
            )
        if request.method == "GET" and request.url.path == "/v1/videos/video_abc123/content":
            assert request.headers["authorization"] == "Bearer sk-openai-vid-secret"
            return httpx.Response(
                302,
                headers={"location": "https://cdn.example/signed/output.mp4"},
            )
        if request.method == "POST" and request.url.path == "/v1/videos/video_abc123/remix":
            return httpx.Response(
                200,
                json={
                    "id": "video_remix456",
                    "model": "sora-2",
                    "status": "completed",
                    "progress": 100,
                    "url": "https://cdn.example/signed/remix.mp4",
                },
            )
        raise AssertionError(f"unexpected api request: {request.method} {request.url}")

    def serve_cdn(request: httpx.Request) -> httpx.Response:
        cdn_headers.update(dict(request.headers))
        return httpx.Response(200, headers={"content-type": "video/mp4"}, content=MP4)

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(serve_api)) as api_client,
        httpx.AsyncClient(transport=httpx.MockTransport(serve_cdn)) as cdn_client,
    ):
        reader = MediaReader(client=cdn_client, resolver=public_ip)
        reg, context, settings, _ = setup_video_test(
            video=VideoSettings(
                enabled=True,
                protocol="openai_videos",
                base_url="https://api.openai.com/v1",
                api_key="sk-openai-vid-secret",
                model="sora-2",
                poll_interval=0.5,
            ),
            reader=reader,
            client=api_client,
        )
        settings.video = VideoSettings.model_construct(
            **{**settings.video.model_dump(), "poll_interval": 0.01}
        )
        context.generated_media["gen_img1"] = GeneratedMedia("gen_img1", PNG, "image/png")
        context.generated_media["gen_img2"] = GeneratedMedia("gen_img2", PNG, "image/png")

        res = await reg.execute(
            context,
            "video__generate",
            {
                "prompt": "让画面缓缓动起来",
                "images": [{"generated_id": "gen_img1"}, {"generated_id": "gen_img2"}],
                "aspect_ratio": "16:9",
                "resolution": "1080p",
                "duration": 8,
            },
        )
        assert res.status == "ok" and isinstance(res.data, dict)
        # multipart 上传验证 + 忽略多余参考图的告警
        assert "multipart/form-data" in seen_requests[0].headers.get("content-type", "")
        assert b'name="seconds"' in seen_requests[0].content and b"8" in seen_requests[0].content
        assert b'name="size"' in seen_requests[0].content and b"1792x1024" in seen_requests[0].content
        assert b'name="input_reference"' in seen_requests[0].content
        assert res.data.get("warnings")
        # 跨源重定向到 CDN 时绝不透传 Authorization
        assert "authorization" not in {k.lower() for k in cdn_headers}

        gen_id = str(cast(JsonObject, res.data["video"])["generated_id"])
        remix = await reg.execute(
            context,
            "video__generate",
            {"prompt": "改为赛博朋克夜景", "mode": "extend", "source_video_id": gen_id},
        )
        assert remix.status == "ok" and isinstance(remix.data, dict)
        assert remix.data["mode"] == "extend"


async def test_video_generation_respects_cancellation() -> None:
    cancelled = False

    def serve(request: httpx.Request) -> httpx.Response:
        nonlocal cancelled
        if request.method == "POST" and request.url.path == "/v1/jobs":
            return httpx.Response(202, json={"id": "job-cancel", "status": "queued", "progress": 0})
        if request.url.path.endswith("/events"):
            return httpx.Response(404)
        if request.url.path == "/v1/jobs/job-cancel":
            cancelled = True
            return httpx.Response(
                200, json={"id": "job-cancel", "status": "polling", "progress": 10}
            )
        raise AssertionError(f"unexpected: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http_client:
        reg, context, _, _ = setup_video_test(client=http_client)
        context.cancelled = lambda: cancelled
        res = await reg.execute(context, "video__generate", {"prompt": "慢动作浪花"})
    assert res.status == "cancelled"


def test_web_video_models_and_preview_sse_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    persona = tmp_path / "persona.md"
    persona.write_text("你是测试助手", encoding="utf-8")
    cfg_path = tmp_path / "mybot.toml"
    cfg_path.write_text(
        """
[server]
auth_token = ""

[private]
enabled = false
persona_file = "persona.md"

[video]
enabled = false
protocol = "flow_jobs"
base_url = "http://192.168.31.158:38000/v1"
api_key = "sk-web-video"
model = "veo-3.1-lite"
poll_interval = 0.5
""".strip(),
        encoding="utf-8",
    )

    real_async_client = httpx.AsyncClient

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "nano-banana-3", "kind": "image"},
                        {"id": "veo-3.1-lite", "kind": "video"},
                        {"id": "omni-1.2-flash", "kind": "video"},
                    ]
                },
            )
        if request.method == "POST" and request.url.path == "/v1/jobs":
            return httpx.Response(
                202,
                json={
                    "id": "job-web",
                    "model": "veo-3.1-lite",
                    "status": "completed",
                    "progress": 100,
                    "media_id": "m-web",
                    "media_url": "/media/m-web",
                },
            )
        if request.url.path == "/media/m-web":
            return httpx.Response(200, headers={"content-type": "video/mp4"}, content=MP4)
        raise AssertionError(f"unexpected: {request.method} {request.url}")

    def patched_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(serve)
        kwargs.pop("proxy", None)
        return real_async_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", patched_client)

    app = create_app(cfg_path, connect_mcp=False)
    with TestClient(app) as client:
        # 1. 模型列表接口自动过滤 kind=video
        models_resp = client.get("/api/video/models")
        assert models_resp.status_code == 200
        assert models_resp.json()["models"] == ["veo-3.1-lite", "omni-1.2-flash"]

        # 2. 流式测试生视频（不要求 enabled=true）
        preview_resp = client.post(
            "/api/video/preview",
            json={"prompt": "一只在窗台伸懒腰的橘猫", "aspect_ratio": "16:9", "duration": 4},
        )
        assert preview_resp.status_code == 200
        assert "text/event-stream" in preview_resp.headers["content-type"]

        events: list[tuple[str, JsonObject]] = []
        for block in preview_resp.text.strip().split("\n\n"):
            ev_name = ""
            ev_data = ""
            for line in block.splitlines():
                if line.startswith("event:"):
                    ev_name = line[6:].strip()
                elif line.startswith("data:"):
                    ev_data = line[5:].strip()
            if ev_name and ev_data:
                events.append((ev_name, cast(JsonObject, json.loads(ev_data))))

        assert any(name == "progress" for name, _ in events)
        done_payload = next(data for name, data in events if name == "done")
        video_url = str(done_payload["video_url"])
        assert done_payload["mime_type"] == "video/mp4"
        assert done_payload["size"] == len(MP4)

        # 3. 完整下载与 Range 区间播放
        full_video = client.get(video_url)
        assert full_video.status_code == 200
        assert full_video.content == MP4
        assert full_video.headers["accept-ranges"] == "bytes"

        partial = client.get(video_url, headers={"Range": "bytes=0-15"})
        assert partial.status_code == 206
        assert partial.content == MP4[:16]
        assert partial.headers["content-range"] == f"bytes 0-15/{len(MP4)}"
