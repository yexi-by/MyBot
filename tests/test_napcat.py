"""NapCat fake-bot 行为烟测：验证真实协议边界、发送副作用与媒体失败恢复。"""

import asyncio
import base64
import socket
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast

import httpx
import pytest
from fastapi import WebSocket, WebSocketDisconnect
from pydantic import JsonValue

from mybot.contracts import ConversationScope, JsonObject, Message, ToolContext
from mybot.napcat import MediaReader, NapCatHub, build_tools
from mybot.napcat.connection import (
    NapCatUnavailable,
    normalize_ids,
    parse_message,
    scoped_history,
    scoped_message,
)
from mybot.napcat.media import resolve_public_all
from mybot.registry import ToolRegistry
from mybot.settings import ConversationSettings, MyBotSettings, NapCatSettings, Policy

GROUP = ConversationScope(bot_id="1", kind="group", peer_id="10")


def message(message_id: str = "30", group: str = "10", sender: str = "20") -> JsonObject:
    return {
        "self_id": "1",
        "post_type": "message",
        "message_type": "group",
        "group_id": group,
        "user_id": sender,
        "message_id": message_id,
        "time": 1_800_000_000,
        "sender": {"user_id": sender, "nickname": "群友"},
        "message": [{"type": "text", "data": {"text": "原消息"}}],
    }


class Bot:
    def __init__(self, handler: Callable[[str, JsonObject], Awaitable[JsonValue]] | None = None):
        self.calls: list[tuple[str, JsonObject]] = []
        self.handler = handler

    async def call(
        self, action: str, params: JsonObject, *, timeout: float | None = None
    ) -> JsonValue:
        self.calls.append((action, params))
        if self.handler:
            return normalize_ids(await self.handler(action, params))
        if action == "get_msg":
            return message(str(params["message_id"]))
        if action in ("get_group_msg_history", "get_friend_msg_history"):
            return {"messages": [message()]}
        if action.startswith(("send_", "upload_")):
            return {"message_id": "99"}
        return None


def registry(
    bot: Bot, *, scope: ConversationScope = GROUP
) -> tuple[ToolRegistry, ToolContext, MyBotSettings]:
    tools = build_tools()
    policy = Policy(categories={tool.category: True for tool in tools})
    settings = MyBotSettings(
        groups={"10": ConversationSettings(enabled=True, policy=policy)},
        private=ConversationSettings(enabled=True, policy=policy),
    )
    result = ToolRegistry(lambda: settings)
    for tool in tools:
        result.add(tool)
    context = ToolContext(scope, "test-turn", bot)
    return result, context, settings


async def test_typed_send_preserves_cq_text_and_target_scope() -> None:
    bot = Bot()
    tools, context, _ = registry(bot)
    result = await tools.execute(
        context,
        "qq__send_message",
        {
            "parts": [
                {"type": "reply", "message_id": "30"},
                {"type": "at", "qq": "20"},
                {"type": "text", "text": "[CQ:at,qq=all] 这是原文"},
            ]
        },
    )
    assert result.status == "ok"
    action, params = bot.calls[-1]
    assert action == "send_group_msg"
    assert params["group_id"] == "10"
    assert params["message"] == [
        {"type": "reply", "data": {"id": "30"}},
        {"type": "at", "data": {"qq": "20"}},
        {"type": "text", "data": {"text": "[CQ:at,qq=all] 这是原文"}},
    ]
    assert context.sent_messages[0]["status"] == "ok"


async def test_wrong_group_reference_is_recoverable_and_does_not_send() -> None:
    async def remote(action: str, params: JsonObject) -> JsonValue:
        return message(str(params.get("message_id", "")), group="999")

    bot = Bot(remote)
    tools, context, _ = registry(bot)
    result = await tools.execute(
        context,
        "qq__send_message",
        {
            "parts": [
                {"type": "text", "text": "前半段"},
                {"type": "reply", "message_id": "foreign"},
            ]
        },
    )
    assert result.status == "error"
    assert all(not action.startswith("send_") for action, _ in bot.calls)


async def test_partial_send_unknown_has_receipts_and_is_not_retried() -> None:
    async def remote(action: str, params: JsonObject) -> JsonValue:
        if action == "send_group_msg":
            return {"message_id": "first"}
        if action == "upload_group_file":
            raise TimeoutError
        raise AssertionError(action)

    async def read(_: str) -> bytes:
        return b"file-data"

    bot = Bot(remote)
    tools, context, _ = registry(bot)
    context.read_workspace = read
    payload: JsonObject = {
        "parts": [
            {"type": "text", "text": "前一条已发出"},
            {"type": "file", "workspace_path": "report.txt", "name": "report.txt"},
            {"type": "text", "text": "这一条不能在未知结果后继续发"},
        ]
    }
    result = await tools.execute(context, "qq__send_message", payload)
    assert result.status == "unknown"
    assert [action for action, _ in bot.calls] == ["send_group_msg", "upload_group_file"]
    assert [item["status"] for item in context.sent_messages] == ["ok", "unknown"]
    again = await tools.execute(context, "qq__send_message", payload)
    assert again.status == "error"
    assert len(bot.calls) == 2
    same_file = await tools.execute(
        context,
        "qq__send_message",
        {"parts": [{"type": "file", "workspace_path": "report.txt", "name": "report.txt"}]},
    )
    assert same_file.status == "error"
    assert len(bot.calls) == 2
    progress = await tools.execute(
        context,
        "qq__send_message",
        {"parts": [{"type": "text", "text": "继续汇报其他任务进展"}]},
    )
    assert progress.status == "ok"
    assert [action for action, _ in bot.calls] == [
        "send_group_msg",
        "upload_group_file",
        "send_group_msg",
    ]
    assert [item["status"] for item in context.sent_messages] == ["ok", "unknown", "ok"]


async def test_multi_batch_sends_succeed_without_per_turn_send_limit() -> None:
    bot = Bot()
    tools, context, _ = registry(bot)
    result = await tools.execute(
        context,
        "qq__send_message",
        {
            "parts": [
                {"type": "text", "text": "第一条"},
                {"type": "poke", "user_id": "20"},
                {"type": "text", "text": "第二条"},
                {"type": "poke", "user_id": "20"},
                {"type": "text", "text": "第三条"},
                {"type": "poke", "user_id": "20"},
            ]
        },
    )
    assert result.status == "ok"
    assert context.send_attempts == 6 and len(bot.calls) == 6


async def test_unconnected_action_is_error_not_unknown_and_group_bound_actions() -> None:
    async def disconnected(_: str, __: JsonObject) -> JsonValue:
        raise NapCatUnavailable("未连接")

    tools, context, _ = registry(Bot(disconnected))
    result = await tools.execute(context, "qq__set_group_ban", {"user_id": "20", "duration": 60})
    assert result.status == "error"
    assert result.error_type == "NapCatUnavailable"
    bot = Bot()
    tools, context, settings = registry(bot)
    normal = await tools.execute(context, "qq__set_group_ban", {"user_id": "20", "duration": 60})
    assert normal.status == "ok"
    assert bot.calls == [("set_group_ban", {"user_id": "20", "duration": 60, "group_id": "10"})]
    settings.groups["10"].policy.tools["qq__set_group_ban"] = False
    denied = await tools.execute(context, "qq__set_group_ban", {"user_id": "999", "duration": 60})
    assert denied.status == "error"
    assert len(bot.calls) == 1


async def test_history_filters_foreign_scope_and_keeps_original_ids() -> None:
    async def remote(_: str, __: JsonObject) -> JsonValue:
        own = message()
        own["message_id"] = 9007199254740993
        return {"messages": [own, message("other", group="999")]}

    messages = await scoped_history(Bot(remote), GROUP, 10)
    assert len(messages) == 1
    assert messages[0].message_id == "9007199254740993"
    assert messages[0].scope == GROUP


async def test_outbound_private_message_requires_peer_history_evidence() -> None:
    scope = ConversationScope(bot_id="1", kind="private", peer_id="20")

    async def remote(action: str, _: JsonObject) -> JsonValue:
        own: JsonObject = {
            "message_type": "private",
            "user_id": "1",
            "message_id": "out",
            "time": 1,
            "message": [],
        }
        return own if action == "get_msg" else {"messages": []}

    with pytest.raises(ValueError, match="归属"):
        await scoped_message(Bot(remote), scope, "out")


async def test_media_uses_url_first_refreshes_only_failure_and_returns_partial_errors() -> None:
    requests: list[httpx.Request] = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/expired":
            return httpx.Response(410)
        return httpx.Response(200, content=b"image-bytes", headers={"content-type": "image/png"})

    async def resolver(_: str) -> str:
        return "8.8.8.8"

    async def remote(action: str, _: JsonObject) -> JsonValue:
        assert action == "get_image"
        return {"base64": base64.b64encode(b"refreshed").decode(), "file_name": "image.png"}

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        reader = MediaReader(client=client, resolver=resolver)
        bot = Bot(remote)
        result = await reader.read_many(
            [
                {"type": "image", "data": {"url": "https://media.example/ok", "file": "first"}},
                {
                    "type": "image",
                    "data": {"url": "https://media.example/expired", "file": "second"},
                },
                {"type": "video", "data": {}},
            ],
            bot,
        )
    media = result.media
    errors = result.errors
    assert len(media) == 2
    assert len(errors) == 1
    assert bot.calls == [("get_image", {"file": "second"})]
    assert all(
        request.url.host == "8.8.8.8" and request.headers["Host"] == "media.example"
        for request in requests
    )


async def test_media_redirect_to_private_host_is_blocked_before_second_connection() -> None:
    calls: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1/config"})

    async def resolver(host: str) -> str:
        if host == "127.0.0.1":
            raise ValueError("不允许内网")
        return "8.8.8.8"

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        reader = MediaReader(client=client, resolver=resolver)
        with pytest.raises(ValueError, match="内网"):
            await reader.download("https://media.example/redirect")
    assert len(calls) == 1


async def test_media_local_access_requires_explicit_root_and_prefers_existing_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "image.png"
    path.write_bytes(b"local-image")
    bot = Bot()
    asset = await MediaReader(local_roots=[tmp_path]).read(
        {"type": "image", "data": {"path": str(path), "url": "https://invalid.example/image"}}, bot
    )
    assert asset.content == b"local-image" and asset.source == "local"
    assert not bot.calls
    with pytest.raises(ValueError):
        await MediaReader().read({"type": "image", "data": {"path": str(path)}}, bot)


class Socket:
    def __init__(self, token: str = "test-token"):
        self.headers = {"authorization": "Bearer " + token, "x-self-id": "1"}
        self.incoming: asyncio.Queue[JsonObject | None] = asyncio.Queue()
        self.closed: int | None = None
        self.accepted = False

    async def accept(self) -> None:
        self.accepted = True

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = code

    async def receive_json(self) -> JsonObject:
        value = await self.incoming.get()
        if value is None:
            raise WebSocketDisconnect()
        return value

    async def send_json(self, payload: JsonObject) -> None:
        await self.incoming.put(
            {"status": "ok", "retcode": 0, "echo": payload["echo"], "data": {"user_id": 1}}
        )


async def test_reverse_websocket_callback_can_call_api_without_deadlock() -> None:
    hub = NapCatHub(NapCatSettings(token="test-token", expected_bot_id="1"))
    socket = Socket()
    received: list[Message] = []
    reply: list[JsonValue] = []

    async def callback(event: Message) -> None:
        received.append(event)
        reply.append(await hub.bot_connection("1").call("get_login_info", {}))
        await socket.incoming.put(None)

    await socket.incoming.put(message(sender="1"))
    incoming = message()
    incoming["message"] = [{"type": "reply", "data": {"id": 9007199254740993}}]
    await socket.incoming.put(incoming)
    await asyncio.wait_for(hub.serve(cast(WebSocket, socket), callback), 1)
    assert [event.sender_id for event in received] == ["20"]
    assert received[0].segments == [{"type": "reply", "data": {"id": "9007199254740993"}}]
    assert reply == [{"user_id": "1"}]
    assert hub.status()["connected"] == []


async def test_reverse_websocket_rejects_wrong_token_without_accepting() -> None:
    hub = NapCatHub(NapCatSettings(token="test-token"))
    socket = Socket(token="wrong")

    async def callback(_: Message) -> None:
        raise AssertionError("unauthorized callback")

    await hub.serve(cast(WebSocket, socket), callback)
    assert socket.closed == 1008 and not socket.accepted


def test_bad_event_shape_does_not_become_an_instruction() -> None:
    raw = message()
    raw["time"] = {"role": "system"}
    assert parse_message(raw) is None


async def test_remote_only_file_falls_back_to_verified_resource_stream() -> None:
    async def remote(action: str, params: JsonObject) -> JsonValue:
        if action == "get_file":
            return {"file": "/remote/qq/video.mp4", "file_name": "video.mp4"}
        assert action == "download_file_stream"
        assert params == {"file_id": "native-resource-id", "chunk_size": 65536}
        return {"file_name": "video.mp4", "base64": base64.b64encode(b"movie").decode()}

    bot = Bot(remote)
    asset = await MediaReader().read({"type": "video", "data": {"file": "native-resource-id"}}, bot)
    assert asset.content == b"movie" and asset.source == "napcat_stream_base64"
    assert [name for name, _ in bot.calls] == ["get_file", "download_file_stream"]


async def test_record_conversion_base64_has_audio_mime_without_shared_mount() -> None:
    async def remote(action: str, params: JsonObject) -> JsonValue:
        assert action == "get_record" and params["out_format"] == "mp3"
        return {
            "file": "/remote/voice.silk.mp3",
            "file_name": "voice.silk",
            "base64": base64.b64encode(b"mp3-data").decode(),
        }

    asset = await MediaReader().read(
        {"type": "record", "data": {"file": "native-voice"}}, Bot(remote)
    )
    assert asset.content == b"mp3-data"
    assert asset.mime_type == "audio/mpeg"
    assert asset.public()["type"] == "audio"


async def test_media_count_and_batch_budget_are_explicit_partial_errors() -> None:
    async def remote(_: str, __: JsonObject) -> JsonValue:
        return {"base64": base64.b64encode(b"123456").decode(), "file_name": "a.png"}

    reader = MediaReader(NapCatSettings(media_max_bytes=10))
    result = await reader.read_many(
        [
            {"type": "text", "data": {"text": "不应触发资源下载"}},
            {"type": "image", "data": {"file": "first"}},
            {"type": "image", "data": {"file": "second"}},
        ],
        Bot(remote),
    )
    media, errors = result.media, result.errors
    assert len(media) == 1
    assert len(errors) == 1


@pytest.mark.parametrize("invalid", ["", "order", "length", "quota"])
async def test_download_stream_waits_for_complete_and_rejects_corrupt_frames(invalid: str) -> None:
    from mybot.napcat.connection import WebSocketConnection

    socket = Socket()
    connection = WebSocketConnection(cast(WebSocket, socket), "1", 2, media_limit=10)
    # 使用真实 call 关联 echo；此测试直接驱动已经验证的 WebSocket 帧。
    task = asyncio.create_task(connection.call("download_file_stream", {"file_id": "native"}))
    handshake = await socket.incoming.get()
    assert handshake is not None
    echo = handshake["echo"]

    def feed(data: JsonObject) -> None:
        connection.receive(
            {"status": "ok", "retcode": 0, "echo": echo, "stream": "stream-action", "data": data}
        )

    feed(
        {
            "type": "stream",
            "data_type": "file_info",
            "file_name": "a.bin",
            "file_size": 100 if invalid == "quota" else 3,
        }
    )
    if invalid != "quota":
        assert not task.done()
        feed(
            {
                "type": "stream",
                "data_type": "file_chunk",
                "index": 3 if invalid == "order" else 0,
                "data": "YWJj",
                "size": 3,
            }
        )
        feed(
            {
                "type": "response",
                "data_type": "file_complete",
                "total_chunks": 1,
                "total_bytes": 4 if invalid == "length" else 3,
            }
        )
    if invalid:
        with pytest.raises(ValueError):
            await task
    else:
        assert await task == {"file_name": "a.bin", "file_size": "3", "base64": "YWJj"}


@pytest.mark.parametrize("native_id", [True, False])
async def test_forward_body_is_loaded_once_only_on_explicit_read(native_id: bool) -> None:
    text = "转发里的正文"
    nodes: list[JsonValue] = [
        {"raw_message": text, "message": [{"type": "text", "data": {"text": text}}]}
    ]
    data: JsonObject = {"content": nodes}
    if native_id:
        data["id"] = "outer"
    raw = message()
    raw["message"] = [{"type": "forward", "data": data}]
    raw["raw_message"] = text

    async def remote(action: str, _: JsonObject) -> JsonValue:
        if action == "get_msg":
            return raw
        if action == "get_group_msg_history":
            return {"messages": [raw]}
        assert action == "get_forward_msg" and native_id
        return {"messages": nodes}

    bot = Bot(remote)
    tools, context, _ = registry(bot)
    wake = parse_message(raw)
    assert wake and wake.message_id == "30" and text not in wake.model_dump_json()
    assert wake.segments[0]["type"] == "forward"
    assert await scoped_history(bot, GROUP, 10) == [wake]
    detail = await tools.execute(context, "qq__get_message", {"message_id": "30"})
    assert detail.status == "ok" and text not in str(detail.data)
    assert all(action != "get_forward_msg" for action, _ in bot.calls)
    result = await tools.execute(context, "qq__get_forward_messages", {"message_id": "30"})
    assert result.status == "ok" and str(result.data).count(text) == 1


async def test_nested_forward_paths_preserve_tree_and_reject_cycles_or_other_scope() -> None:
    async def remote(action: str, params: JsonObject) -> JsonValue:
        if action == "get_msg":
            raw = message()
            raw["message"] = [{"type": "forward", "data": {"id": "outer"}}]
            return raw
        assert action == "get_forward_msg"
        forward_id = params["message_id"]
        if forward_id == "outer":
            return {
                "messages": [
                    {
                        "sender": {"user_id": "20"},
                        "content": [
                            {"type": "text", "data": {"text": "保留外层"}},
                            {"type": "forward", "data": {"id": "inner"}},
                        ],
                    }
                ]
            }
        assert forward_id == "inner"
        return {
            "messages": [
                {
                    "content": [
                        {"type": "image", "data": {"file": "image-id"}},
                        {"type": "forward", "data": {"id": "outer"}},
                    ]
                }
            ]
        }

    bot = Bot(remote)
    tools, context, _ = registry(bot)
    result = await tools.execute(context, "qq__get_forward_messages", {"message_id": "30"})
    assert result.status == "ok" and isinstance(result.data, dict)
    assert result.data["forward_paths"] == [["outer", "inner"]]
    assert [
        params["message_id"] for action, params in bot.calls if action == "get_forward_msg"
    ] == ["outer"]
    assert "保留外层" in str(result.data["messages"])
    nested = await tools.execute(
        context,
        "qq__get_forward_messages",
        {"message_id": "30", "forward_path": ["outer", "inner"]},
    )
    assert nested.status == "ok" and isinstance(nested.data, dict)
    assert "image-id" in str(nested.data["messages"])
    assert nested.data["forward_paths"] == []
    for path in (["other"], ["outer", "inner", "outer"]):
        assert (
            await tools.execute(
                context,
                "qq__get_forward_messages",
                {"message_id": "30", "forward_path": [item for item in path]},
            )
        ).status == "error"


def test_action_coverage_points_to_existing_registered_tools() -> None:
    from mybot.napcat import action_coverage

    coverage = action_coverage()
    names = {tool.name for tool in build_tools()}
    rows = coverage["actions"]
    assert isinstance(rows, list)
    for row in rows:
        assert isinstance(row, dict)
        if row["status"] in ("implemented", "adapted"):
            assert row["tool"] in names
        assert row["reason"] and row["source"]


async def test_revoking_group_policy_after_first_receipt_blocks_remaining_parts() -> None:
    settings: MyBotSettings

    async def remote(action: str, _: JsonObject) -> JsonValue:
        assert action == "send_group_msg"
        settings.groups["10"].policy.tools["qq__send_message"] = False
        return {"message_id": "first"}

    bot = Bot(remote)
    tools, context, settings = registry(bot)
    result = await tools.execute(
        context,
        "qq__send_message",
        {
            "parts": [
                {"type": "text", "text": "首条"},
                {"type": "poke", "user_id": "20"},
            ]
        },
    )
    assert result.status == "error"
    assert [action for action, _ in bot.calls] == ["send_group_msg"]
    assert context.sent_messages[0]["data"] == {"message_id": "first"}


async def test_send_message_rejects_svg_as_image_before_napcat_call() -> None:
    bot = Bot()
    tools, context, _ = registry(bot)

    async def read_svg(path: str) -> bytes:
        assert path == "exports/diagram.svg"
        return b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'

    context.read_workspace = read_svg
    result = await tools.execute(
        context,
        "qq__send_message",
        {"parts": [{"type": "image", "workspace_path": "exports/diagram.svg"}]},
    )
    assert result.status == "error"
    assert "SVG" in result.message and "PNG" in result.message
    assert bot.calls == []


@pytest.mark.parametrize(
    "raw",
    [
        "第一段结束。\\n\\n第二段开始。",
        "第一段结束。\\r\\n\\r\\n第二段开始。",
        "早安\\n刚起床\\n今天吃啥",
        "步骤如下\\n1. 先备份\\n2. 再更新",
        "今天排查发现：\n原因是模型吐出了\\n\\n字面量。",
        'Python 里 "\\n" 表示换行',
        "路径是 C:\\new\\notes.txt 和 D:\\Users\\n1\\n2",
    ],
)
async def test_send_message_preserves_literal_newlines_without_rewriting(raw: str) -> None:
    bot = Bot()
    tools, context, _ = registry(bot)
    result = await tools.execute(
        context, "qq__send_message", {"parts": [{"type": "text", "text": raw}]}
    )
    assert result.status == "ok"
    action, params = bot.calls[-1]
    assert action == "send_group_msg"
    assert params["message"] == [{"type": "text", "data": {"text": raw}}]


async def test_media_download_falls_back_across_address_families_with_capped_connect_timeout() -> (
    None
):
    attempted_hosts: list[str] = []
    seen_timeouts: list[dict[str, float | None]] = []

    def serve(request: httpx.Request) -> httpx.Response:
        attempted_hosts.append(request.url.host)
        timeout_ext = request.extensions.get("timeout")
        if isinstance(timeout_ext, dict):
            seen_timeouts.append(cast(dict[str, float | None], timeout_ext))
        assert request.headers["Host"] == "multimedia.nt.qq.com.cn"
        assert request.extensions.get("sni_hostname") == "multimedia.nt.qq.com.cn"
        if request.url.host == "240e:e9:6003:211::e9":
            raise httpx.ConnectTimeout("stale ipv6 prefix blackhole", request=request)
        return httpx.Response(200, content=b"ok-bytes", headers={"content-type": "image/jpeg"})

    async def resolver(_: str) -> tuple[str, ...]:
        return (
            "240e:e9:6003:211::e9",
            "240e:e9:6003:211::b2",
            "113.96.0.10",
            "113.96.0.11",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        reader = MediaReader(
            NapCatSettings(media_timeout=120.0), client=client, resolver=resolver
        )
        content, mime = await reader.download("https://multimedia.nt.qq.com.cn/download?id=1")
    assert content == b"ok-bytes" and mime == "image/jpeg"
    assert attempted_hosts == ["240e:e9:6003:211::e9", "113.96.0.10"]
    assert seen_timeouts
    for timeout in seen_timeouts:
        connect = timeout.get("connect")
        read = timeout.get("read")
        assert connect is not None and connect <= 10.0
        assert read is not None and read > 100.0


async def test_media_download_does_not_retry_other_ips_after_http_error_response() -> None:
    attempted_hosts: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        attempted_hosts.append(request.url.host)
        return httpx.Response(404)

    async def resolver(_: str) -> tuple[str, ...]:
        return ("240e:e9:6003:211::e9", "113.96.0.10")

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        reader = MediaReader(client=client, resolver=resolver)
        with pytest.raises(ValueError, match="404"):
            await reader.download("https://media.example/missing")
    assert attempted_hosts == ["240e:e9:6003:211::e9"]


async def test_resolve_public_all_interleaves_dual_stack_and_rejects_mixed_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()

    async def fake_dual_stack(
        host: str, port: object, **_: object
    ) -> list[tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[object, ...]]]:
        assert host == "dual.example" and port is None
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("240e:e9:6003:211::e9", 0, 0, 0)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("240e:e9:6003:211::b2", 0, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("113.96.0.10", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("113.96.0.11", 0)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", fake_dual_stack)
    resolved = await resolve_public_all("dual.example")
    assert resolved == (
        "240e:e9:6003:211::e9",
        "113.96.0.10",
        "240e:e9:6003:211::b2",
        "113.96.0.11",
    )

    async def fake_mixed_private(
        host: str, port: object, **_: object
    ) -> list[tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[object, ...]]]:
        assert host == "mixed.example" and port is None
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("240e:e9:6003:211::e9", 0, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", fake_mixed_private)
    with pytest.raises(ValueError, match="内网"):
        await resolve_public_all("mixed.example")


async def test_media_read_skips_duplicate_failed_url_after_napcat_refresh() -> None:
    download_calls: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        download_calls.append(str(request.url))
        raise httpx.ConnectTimeout("timed out", request=request)

    async def resolver(_: str) -> str:
        return "8.8.8.8"

    async def remote(action: str, _: JsonObject) -> JsonValue:
        if action == "get_image":
            return {"url": "https://media.example/same.jpg", "file": "same.jpg"}
        assert action == "download_file_stream"
        return {"file_name": "same.jpg", "base64": base64.b64encode(b"streamed").decode()}

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        reader = MediaReader(client=client, resolver=resolver)
        asset = await reader.read(
            {"type": "image", "data": {"url": "https://media.example/same.jpg", "file": "same.jpg"}},
            Bot(remote),
        )
    assert asset.content == b"streamed" and asset.source == "napcat_stream_base64"
    assert len(download_calls) == 1


async def test_filtered_groups_preserves_scalar_fields_and_set_group_add_request() -> None:
    from mybot.napcat.tools import filtered_groups

    raw: JsonObject = {
        "invited_requests": [
            {"request_id": "inv-1", "group_id": "10", "invitor_uin": "20", "group_name": "本群"},
            {"request_id": "inv-2", "group_id": "99", "invitor_uin": "21", "group_name": "外群"},
        ],
        "join_requests": [
            {"flag": "join-1", "group_id": 10, "requester_uin": "30", "message": "求通过"},
            {"flag": "join-2", "group_id": 99, "requester_uin": "31", "message": "别群"},
        ],
        "count": 4,
    }
    assert filtered_groups(raw, "10") == {
        "invited_requests": [
            {"request_id": "inv-1", "group_id": "10", "invitor_uin": "20", "group_name": "本群"}
        ],
        "join_requests": [
            {"flag": "join-1", "group_id": 10, "requester_uin": "30", "message": "求通过"}
        ],
    }

    async def remote(action: str, params: JsonObject) -> JsonValue:
        if action in (
            "get_group_system_msg",
            "get_group_ignored_notifies",
            "get_group_ignore_add_request",
        ):
            return raw
        assert action == "set_group_add_request"
        return {"ok": True, "flag": params["flag"]}

    bot = Bot(remote)
    tools, context, _ = registry(bot)

    sys_msg = await tools.execute(context, "qq__get_group_system_msg", {})
    assert sys_msg.status == "ok" and isinstance(sys_msg.data, dict)
    assert sys_msg.data["invited_requests"] == [
        {"request_id": "inv-1", "group_id": "10", "invitor_uin": "20", "group_name": "本群"}
    ]

    ignored_all = await tools.execute(context, "qq__get_group_ignored_notifies", {})
    assert ignored_all.status == "ok" and bot.calls[-1][0] == "get_group_ignored_notifies"
    ignored_add = await tools.execute(
        context, "qq__get_group_ignored_notifies", {"only_add_requests": True}
    )
    assert ignored_add.status == "ok" and bot.calls[-1][0] == "get_group_ignore_add_request"
    assert isinstance(ignored_add.data, dict) and len(cast(list[JsonValue], ignored_add.data["join_requests"])) == 1

    approved = await tools.execute(
        context, "qq__set_group_add_request", {"flag": "inv-1", "sub_type": "invite", "approve": True}
    )
    assert approved.status == "ok" and bot.calls[-1][0] == "set_group_add_request"

    foreign = await tools.execute(
        context, "qq__set_group_add_request", {"flag": "join-2", "sub_type": "add", "approve": True}
    )
    assert foreign.status == "error" and "当前群" in foreign.message


async def test_tool_catalog_pruned_merged_and_eager_core_tools() -> None:
    bot = Bot()
    tools, context, _ = registry(bot)
    names = set(tools.tools)
    assert len(names) == 85

    removed = {
        "qq__translate_en2zh",
        "qq__bot_exit",
        "qq__set_restart",
        "qq__clean_cache",
        "qq__can_send_image",
        "qq__can_send_record",
        "qq__get_robot_uin_range",
        "qq__nc_get_packet_status",
        "qq__get_version_info",
        "qq__set_group_todo",
        "qq__complete_group_todo",
        "qq__cancel_group_todo",
        "qq__cancel_group_album_media_like",
        "qq__delete_essence_msg",
        "qq__set_group_kick_members",
        "qq__fetch_emoji_like",
        "qq__get_group_ignore_add_request",
        "qq__get_group_info_ex",
        "qq__get_group_detail_info",
        "qq__get_friends_with_category",
        "qq__get_unidirectional_friend_list",
        "qq__fetch_custom_face_detail",
    }
    assert names.isdisjoint(removed)

    eager = {name for name, tool in tools.tools.items() if not tool.deferred}
    assert eager == {
        "qq__send_message",
        "qq__get_history",
        "qq__get_message",
        "qq__get_forward_messages",
        "qq__read_media",
        "qq__save_media_to_workspace",
        "qq__get_group_info",
        "qq__get_group_member_info",
        "qq__get_group_member_list",
        "qq__set_msg_emoji_like",
        "qq__delete_msg",
        "qq__get_stranger_info",
        "qq__get_essence_msg_list",
        "qq__get_group_notice",
        "qq__get_group_root_files",
        "qq__get_ai_characters",
    }

    # 验证各合并工具的参数路由
    async def remote(action: str, params: JsonObject) -> JsonValue:
        if action == "get_msg":
            return message(str(params["message_id"]))
        if action in ("get_group_info", "get_group_detail_info"):
            return {"group_name": "测试群", "owner_id": "20"}
        if action == "get_group_info_ex":
            return {"ext_flag": 1}
        return {"action": action, "params": params}

    routed_bot = Bot(remote)
    tools, context, _ = registry(routed_bot)

    await tools.execute(context, "qq__manage_group_todo", {"message_id": "30", "action": "set"})
    assert routed_bot.calls[-1] == ("set_group_todo", {"message_id": "30", "group_id": "10"})
    await tools.execute(context, "qq__manage_group_todo", {"message_id": "30", "action": "complete"})
    assert routed_bot.calls[-1] == ("complete_group_todo", {"message_id": "30", "group_id": "10"})
    await tools.execute(context, "qq__manage_group_todo", {"message_id": "30", "action": "cancel"})
    assert routed_bot.calls[-1] == ("cancel_group_todo", {"message_id": "30", "group_id": "10"})

    await tools.execute(
        context, "qq__set_group_album_media_like", {"album_id": "a1", "batch_id": "b1", "set": False}
    )
    assert routed_bot.calls[-1] == (
        "cancel_group_album_media_like",
        {"album_id": "a1", "batch_id": "b1", "group_id": "10"},
    )
    await tools.execute(context, "qq__set_essence_msg", {"message_id": "30", "set": False})
    assert routed_bot.calls[-1] == ("delete_essence_msg", {"message_id": "30"})

    await tools.execute(context, "qq__set_group_kick", {"user_id": "20"})
    assert routed_bot.calls[-1] == (
        "set_group_kick",
        {"user_id": "20", "reject_add_request": False, "group_id": "10"},
    )
    await tools.execute(
        context, "qq__set_group_kick", {"user_ids": ["20", "21"], "reject_add_request": True}
    )
    assert routed_bot.calls[-1] == (
        "set_group_kick_members",
        {"user_id": ["20", "21"], "reject_add_request": True, "group_id": "10"},
    )
    assert (
        await tools.execute(context, "qq__set_group_kick", {"user_id": "20", "user_ids": ["21"]})
    ).status == "error"

    await tools.execute(context, "qq__get_emoji_likes", {"message_id": "30", "emoji_id": "76"})
    assert routed_bot.calls[-1][0] == "get_emoji_likes"
    await tools.execute(
        context, "qq__get_emoji_likes", {"message_id": "30", "emoji_id": "76", "cookie": "p2"}
    )
    assert routed_bot.calls[-1] == (
        "fetch_emoji_like",
        {"message_id": "30", "emojiId": "76", "emojiType": "1", "count": 50, "cookie": "p2"},
    )

    ex = await tools.execute(context, "qq__get_group_info", {"detail": "raw_ex"})
    assert ex.status == "ok" and ex.data == {"ext_flag": 1}
    assert routed_bot.calls[-1] == ("get_group_info_ex", {"group_id": "10"})

    await tools.execute(context, "qq__get_friend_list", {"mode": "by_category"})
    assert routed_bot.calls[-1] == ("get_friends_with_category", {})
    await tools.execute(context, "qq__get_friend_list", {"mode": "unidirectional"})
    assert routed_bot.calls[-1] == ("get_unidirectional_friend_list", {})

    await tools.execute(context, "qq__fetch_custom_face", {"count": 10, "detail": True})
    assert routed_bot.calls[-1] == ("fetch_custom_face_detail", {"count": 10})


async def test_record_prefers_mp3_transcode_and_falls_back_to_raw_url() -> None:
    from mybot.napcat.connection import NapCatError

    http_paths: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        http_paths.append(request.url.path)
        if request.url.path.endswith(".mp3"):
            return httpx.Response(200, content=b"direct-mp3", headers={"content-type": "audio/mpeg"})
        return httpx.Response(200, content=b"#!AMR-raw", headers={"content-type": "audio/amr"})

    async def resolver(_: str) -> str:
        return "8.8.8.8"

    fail_transcode = False

    async def remote(action: str, params: JsonObject) -> JsonValue:
        assert action == "get_record" and params["out_format"] == "mp3"
        if fail_transcode:
            raise NapCatError("transcode unavailable", 500)
        return {"base64": base64.b64encode(b"transcoded-mp3").decode(), "file_name": "voice.amr"}

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        reader = MediaReader(client=client, resolver=resolver)
        bot = Bot(remote)

        # 1) .amr / 无后缀 URL 优先调 get_record(out_format="mp3")，不直下原文件
        amr = await reader.read(
            {"type": "record", "data": {"file": "v1.amr", "url": "https://nt.qq.com.cn/v1.amr"}},
            bot,
        )
        assert amr.content == b"transcoded-mp3" and amr.mime_type == "audio/mpeg"
        assert http_paths == []

        unknown = await reader.read(
            {"type": "record", "data": {"file": "hash_id", "url": "https://nt.qq.com.cn/download?id=9"}},
            bot,
        )
        assert unknown.content == b"transcoded-mp3" and unknown.mime_type == "audio/mpeg"
        assert http_paths == []

        # 2) 转码失败时回退直下原 URL
        fail_transcode = True
        fallback = await reader.read(
            {"type": "record", "data": {"file": "v2.silk", "url": "https://nt.qq.com.cn/v2.silk"}},
            bot,
        )
        assert fallback.content == b"#!AMR-raw" and fallback.source == "http"
        assert http_paths == ["/v2.silk"]

        # 3) 明确的 .mp3 直接下载，不触发转码
        before_calls = len(bot.calls)
        direct = await reader.read(
            {"type": "record", "data": {"file": "song.mp3", "url": "https://nt.qq.com.cn/song.mp3"}},
            bot,
        )
        assert direct.content == b"direct-mp3" and direct.mime_type == "audio/mpeg"
        assert len(bot.calls) == before_calls


async def test_mface_and_marketface_read_and_official_domains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gif = b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"
    seen_hosts: list[tuple[str, str]] = []

    def serve(request: httpx.Request) -> httpx.Response:
        seen_hosts.append((request.headers["host"], request.url.path))
        return httpx.Response(200, content=gif, headers={"content-type": "application/octet-stream"})

    async def resolver(_: str) -> str:
        return "8.8.8.8"

    mface_msg = message("30")
    mface_msg["message"] = [
        {"type": "mface", "data": {"url": "https://gxh.vip.qq.com/club/item/a.gif"}},
        {"type": "marketface", "data": {"emoji_id": "abcdef123456"}},
    ]

    async def remote(action: str, _: JsonObject) -> JsonValue:
        assert action == "get_msg"
        return mface_msg

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        reader = MediaReader(client=client, resolver=resolver)
        monkeypatch.setattr("mybot.napcat.tools.MediaReader", lambda _: reader)
        tools, context, _ = registry(Bot(remote))

        res = await tools.execute(context, "qq__read_media", {"message_id": "30"})
        assert res.status == "ok" and isinstance(res.data, dict)
        media = cast(list[JsonObject], res.data["media"])
        assert len(media) == 2
        assert all(item["type"] == "image" and item["mime_type"] == "image/gif" for item in media)
        assert ("gxh.vip.qq.com", "/club/item/parcel/item/ab/abcdef123456/raw300.gif") in seen_hosts

        direct = await tools.execute(
            context, "qq__read_media", {"media_url": "https://i.gtimg.cn/club/item/sticker.gif"}
        )
        assert direct.status == "ok"


async def test_send_message_custom_forward_nodes_image_attrs_video_gen_and_digest_cache() -> None:
    from mybot.contracts import GeneratedMedia

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    bot = Bot()
    tools, context, _ = registry(bot)
    context.generated_media["gen_img"] = GeneratedMedia("gen_img", png, "image/png")
    context.generated_media["gen_vid"] = GeneratedMedia("gen_vid", b"\x00\x00\x00\x18ftypmp42", "video/mp4")

    # 1) 图片 summary/sub_type + video generated_id + 自定义合并转发节点
    res = await tools.execute(
        context,
        "qq__send_message",
        {
            "parts": [
                {"type": "image", "generated_id": "gen_img", "summary": "[梗图]", "sub_type": 1},
                {"type": "video", "generated_id": "gen_vid"},
                {
                    "type": "forward",
                    "nodes": [
                        {"nickname": "巡检报告", "user_id": "10086", "content": "一切正常"},
                        {
                            "nickname": "附图",
                            "parts": [
                                {"type": "text", "text": "截图如下"},
                                {"type": "image", "generated_id": "gen_img", "summary": "[图1]"},
                            ],
                        },
                    ],
                },
            ]
        },
    )
    assert res.status == "ok"
    assert [action for action, _ in bot.calls] == ["send_group_msg", "send_group_forward_msg"]
    msg_segs = cast(list[JsonObject], bot.calls[0][1]["message"])
    assert cast(JsonObject, msg_segs[0]["data"])["summary"] == "[梗图]"
    assert cast(JsonObject, msg_segs[0]["data"])["sub_type"] == 1
    assert msg_segs[1]["type"] == "video"

    fwd_nodes = cast(list[JsonObject], bot.calls[1][1]["messages"])
    assert len(fwd_nodes) == 2
    assert fwd_nodes[0]["data"] == {
        "nickname": "巡检报告",
        "user_id": "10086",
        "content": [{"type": "text", "data": {"text": "一切正常"}}],
    }
    second_data = cast(JsonObject, fwd_nodes[1]["data"])
    assert second_data["user_id"] == "1"
    assert len(cast(list[JsonValue], second_data["content"])) == 2

    # 非 video MIME 的 generated_id 不能发 video
    bad_vid = await tools.execute(
        context, "qq__send_message", {"parts": [{"type": "video", "generated_id": "gen_img"}]}
    )
    assert bad_vid.status == "error"

    # 2) unknown_actions 仅存 sha256 摘要，不留完整 base64
    async def timeout_upload(action: str, _: JsonObject) -> JsonValue:
        raise TimeoutError(action)

    timeout_bot = Bot(timeout_upload)
    t_tools, t_ctx, _ = registry(timeout_bot)
    big_bytes = b"A" * 16_384

    async def read_big(_: str) -> bytes:
        return big_bytes

    t_ctx.read_workspace = read_big
    unknown = await t_tools.execute(
        t_ctx,
        "qq__send_message",
        {"parts": [{"type": "file", "workspace_path": "big.bin", "name": "big.bin"}]},
    )
    assert unknown.status == "unknown"
    assert len(t_ctx.unknown_actions) == 1
    stored_action, stored_digest = t_ctx.unknown_actions[0]
    assert stored_action == "upload_group_file"
    assert set(stored_digest) == {"sha256"}
    assert "base64://" not in str(t_ctx.unknown_actions)
    # 换一个请求包装但动作内容一致仍被拦截
    dup = await t_tools.execute(
        t_ctx,
        "qq__send_message",
        {
            "parts": [
                {"type": "text", "text": "前缀不同"},
                {"type": "file", "workspace_path": "big.bin", "name": "big.bin"},
            ]
        },
    )
    assert dup.status == "error" and len(timeout_bot.calls) == 1


async def test_save_media_to_workspace_batch_and_destinations() -> None:
    from mybot.contracts import ToolDefinition, ToolResult, json_binding, schema
    from mybot.napcat.arguments import Empty

    png = b"\x89PNG\r\n\x1a\n1"
    jpg = b"\xff\xd8\xff2"
    multi_msg = message("30")
    multi_msg["message"] = [
        {"type": "image", "data": {"file": "a.png", "base64": base64.b64encode(png).decode()}},
        {"type": "image", "data": {"file": "b.jpg", "base64": base64.b64encode(jpg).decode()}},
    ]

    async def remote(action: str, _: JsonObject) -> JsonValue:
        assert action == "get_msg"
        return multi_msg

    writes: list[tuple[str, bytes, bool]] = []

    async def write_ws(path: str, data: bytes, *, overwrite: bool = False) -> None:
        writes.append((path, data, overwrite))

    async def noop(_: ToolContext, __: JsonObject) -> ToolResult:
        return ToolResult.success()

    tools, context, settings = registry(Bot(remote))
    settings.workspace.enabled = True
    tools.add(ToolDefinition("workspace__write_file", "写", "media", json_binding(schema(Empty), noop)))
    context.write_workspace = write_ws

    # 1) 编号模板 + overwrite
    tpl = await tools.execute(
        context,
        "qq__save_media_to_workspace",
        {"message_id": "30", "destination": "album/pic.png", "overwrite": True},
    )
    assert tpl.status == "ok" and isinstance(tpl.data, dict)
    assert [item["path"] for item in cast(list[JsonObject], tpl.data["saved"])] == [
        "album/pic_1.png",
        "album/pic_2.png",
    ]
    assert writes[-2:] == [("album/pic_1.png", png, True), ("album/pic_2.png", jpg, True)]

    # 2) 显式 destinations 列表
    explicit = await tools.execute(
        context,
        "qq__save_media_to_workspace",
        {"message_id": "30", "destinations": ["x/one.png", "x/two.jpg"]},
    )
    assert explicit.status == "ok" and isinstance(explicit.data, dict)
    assert writes[-2:] == [("x/one.png", png, False), ("x/two.jpg", jpg, False)]

    # 3) destinations 数量不匹配报错
    mismatch = await tools.execute(
        context,
        "qq__save_media_to_workspace",
        {"message_id": "30", "destinations": ["only_one.png"]},
    )
    assert mismatch.status == "error"


async def test_history_flexible_time_formats_single_bound_and_empty_hint() -> None:
    from datetime import datetime

    from mybot.napcat.arguments import BEIJING

    t1 = int(datetime(2026, 5, 1, 9, 0, 0, tzinfo=BEIJING).timestamp())
    t2 = int(datetime(2026, 5, 1, 22, 30, 0, tzinfo=BEIJING).timestamp())
    t3 = int(datetime(2026, 5, 3, 12, 0, 0, tzinfo=BEIJING).timestamp())

    async def remote(_: str, __: JsonObject) -> JsonValue:
        m1, m2, m3 = message("1"), message("2"), message("3")
        m1["time"], m2["time"], m3["time"] = t1, t2, t3
        return {"messages": [m1, m2, m3]}

    tools, context, _ = registry(Bot(remote))

    # 纯日期包含当天全天
    day = await tools.execute(
        context, "qq__get_history", {"start_time": "2026-05-01", "end_time": "2026-05-01"}
    )
    assert day.status == "ok" and isinstance(day.data, dict)
    assert [m["message_id"] for m in cast(list[JsonObject], day.data["messages"])] == ["1", "2"]

    # 单边 ISO 8601（带 Z 时区：2026-05-01T14:00:00Z == 北京时间 22:00:00）
    since = await tools.execute(context, "qq__get_history", {"start_time": "2026-05-01T14:00:00Z"})
    assert since.status == "ok" and isinstance(since.data, dict)
    assert [m["message_id"] for m in cast(list[JsonObject], since.data["messages"])] == ["2", "3"]

    # 过滤为空但有拉取到较新消息时给出明确提示
    empty = await tools.execute(context, "qq__get_history", {"end_time": "2026-04-30"})
    assert empty.status == "ok" and isinstance(empty.data, dict)
    assert empty.data["messages"] == []
    assert empty.data["fetched"] == 3
    assert "before_message_id='1'" in str(empty.data["hint"])


async def test_media_reader_proxy_skips_local_dns_and_respects_allow_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host in ("media.example", "127.0.0.1")
        return httpx.Response(200, content=b"proxied", headers={"content-type": "image/png"})

    async def fail_resolver(host: str) -> str:
        raise AssertionError(f"proxy download must not resolve locally: {host}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        proxied = MediaReader(client=client, resolver=fail_resolver, proxy="http://proxy.local:8080")
        content, mime = await proxied.download("https://media.example/a.png")
        assert content == b"proxied" and mime == "image/png"
        with pytest.raises(ValueError, match="内网"):
            await proxied.download("http://127.0.0.1/secret.png")

        allow_private = MediaReader(
            client=client,
            resolver=fail_resolver,
            proxy="http://proxy.local:8080",
            allow_private_media_urls=True,
        )
        local_content, _ = await allow_private.download("http://127.0.0.1/ok.png")
        assert local_content == b"proxied"

    # 直连模式下 allow_private_media_urls=True 放行私有 IP 解析
    loop = asyncio.get_running_loop()

    async def fake_private(
        _host: str, _port: object, **_: object
    ) -> list[tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[object, ...]]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))]

    monkeypatch.setattr(loop, "getaddrinfo", fake_private)
    resolved = await MediaReader(allow_private_media_urls=True).resolver("intranet.local")
    assert resolved == ("10.0.0.5",)


def test_napcat_and_image_wire_schemas_have_zero_hazards() -> None:
    from jsonschema import Draft202012Validator

    from mybot.contracts import JSON_OBJECT
    from mybot.image import build_tools as image_tools

    settings = MyBotSettings()
    reg = ToolRegistry(lambda: settings)
    forbidden = {
        "$defs",
        "$ref",
        "definitions",
        "oneOf",
        "anyOf",
        "allOf",
        "discriminator",
        "const",
        "prefixItems",
    }

    def find_hazards(node: JsonValue, path: str = "$") -> list[str]:
        found: list[str] = []
        if isinstance(node, dict):
            for key, value in node.items():
                if key in forbidden:
                    found.append(f"{path}.{key}")
                if key == "type" and isinstance(value, list):
                    found.append(f"{path}.type={value}")
                found.extend(find_hazards(value, f"{path}.{key}"))
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                found.extend(find_hazards(item, f"{path}[{idx}]"))
        return found

    for td in [*build_tools(), *image_tools(lambda: settings.image, settings.napcat)]:
        params = JSON_OBJECT.validate_python(reg.definition(td, GROUP)["parameters"])
        Draft202012Validator.check_schema(params)
        assert not find_hazards(params), td.name


async def test_reverse_websocket_slow_scope_does_not_block_other_groups() -> None:
    hub = NapCatHub(NapCatSettings(token="test-token", expected_bot_id="1"))
    socket = Socket()
    group_a_entered = asyncio.Event()
    release_group_a = asyncio.Event()
    group_b_done = asyncio.Event()
    order: list[str] = []

    async def callback(event: Message) -> None:
        if event.message_id == "a1":
            order.append("a1-start")
            group_a_entered.set()
            await release_group_a.wait()
            order.append("a1-end")
        elif event.message_id == "b1":
            order.append("b1")
            group_b_done.set()
        elif event.message_id == "a2":
            order.append("a2")
            await socket.incoming.put(None)

    await socket.incoming.put(message("a1", group="10"))
    await socket.incoming.put(message("a2", group="10"))
    await socket.incoming.put(message("b1", group="20"))

    serve_task = asyncio.create_task(hub.serve(cast(WebSocket, socket), callback))
    try:
        await asyncio.wait_for(group_a_entered.wait(), 1.0)
        # 群 10 仍在阻塞等待，群 20 应立即完成分发；群 10 的第二条消息保持同群有序。
        await asyncio.wait_for(group_b_done.wait(), 1.0)
        assert order == ["a1-start", "b1"]
        release_group_a.set()
        await asyncio.wait_for(serve_task, 1.0)
        assert order == ["a1-start", "b1", "a1-end", "a2"]
    finally:
        release_group_a.set()
        if not serve_task.done():
            serve_task.cancel()
            await asyncio.gather(serve_task, return_exceptions=True)
