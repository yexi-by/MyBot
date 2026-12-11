"""仅本轮使用的多媒体读取；本地受限路径、HTTP、NapCat 刷新依次尝试。"""

import asyncio
import base64
import ipaddress
import logging
import mimetypes
import re
import socket
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx

from ..contracts import JsonObject, NapCatConnection
from ..settings import NapCatSettings
from .connection import NapCatError, object_value
from .media_sources import qq_media_url

logger = logging.getLogger(__name__)

_CONNECT_TIMEOUT_CAP = 10.0
_MAX_ADDRESS_ATTEMPTS = 4
_TRANSCODE_AUDIO_EXTS = (".amr", ".silk", ".slk")
_DIRECT_AUDIO_EXTS = (".mp3", ".wav", ".ogg", ".opus", ".flac", ".m4a", ".aac", ".webm")
_MFACE_EMOJI_ID = re.compile(r"^[0-9a-fA-F]{4,64}$")

MEDIA_SEGMENT_TYPES = ("image", "record", "video", "file", "mface", "marketface")
MediaKind = Literal["image", "record", "video", "file"]
Resolver = Callable[[str], Awaitable[str | Sequence[str]]]


_ISO_NON_VIDEO_BRANDS = frozenset({
    b"avif",
    b"avis",
    b"heic",
    b"heix",
    b"hevc",
    b"hevx",
    b"mif1",
    b"msf1",
    b"M4A ",
    b"M4B ",
    b"M4P ",
})


def detect_image_format(content: bytes) -> tuple[str, str]:
    """按图片文件头识别 MIME 类型与扩展名，拒绝非图片数据。"""
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", "gif"
    if len(content) >= 12 and content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp", "webp"
    raise ValueError("仅支持 PNG、JPEG、GIF 或 WebP 格式的有效图片")


def detect_video_format(content: bytes) -> tuple[str, str]:
    """按视频文件头识别 MIME 类型与扩展名，拒绝 HTML 错误页或非视频数据。"""
    if len(content) >= 12 and content[4:8] == b"ftyp":
        brand = content[8:12]
        if brand in _ISO_NON_VIDEO_BRANDS:
            raise ValueError("仅支持 MP4、MOV、WebM、MKV、AVI 或 FLV 格式的有效视频")
        if brand == b"qt  ":
            return "video/quicktime", "mov"
        if brand.startswith(b"3g"):
            return "video/3gpp", "3gp"
        return "video/mp4", "mp4"
    if len(content) >= 4 and content.startswith(b"\x1a\x45\xdf\xa3"):
        head = content[:64].lower()
        if b"webm" in head:
            return "video/webm", "webm"
        return "video/x-matroska", "mkv"
    if len(content) >= 12 and content.startswith(b"RIFF") and content[8:12] == b"AVI ":
        return "video/x-msvideo", "avi"
    if len(content) >= 4 and content.startswith(b"FLV\x01"):
        return "video/x-flv", "flv"
    if len(content) >= 16 and content.startswith(b"OggS") and b"theora" in content[:128]:
        return "video/ogg", "ogv"
    raise ValueError("仅支持 MP4、MOV、WebM、MKV、AVI 或 FLV 格式的有效视频")


def _try_image_format(content: bytes) -> tuple[str, str] | None:
    try:
        return detect_image_format(content)
    except ValueError:
        return None


def _interleave_families(addresses: Sequence[str]) -> tuple[str, ...]:
    """按首个解析结果的地址族交错排列，建连失败时可立即切换到另一地址族。"""
    unique = list(dict.fromkeys(addresses))
    if len(unique) <= 1:
        return tuple(unique)
    first_version = ipaddress.ip_address(unique[0]).version
    primary = [addr for addr in unique if ipaddress.ip_address(addr).version == first_version]
    secondary = [addr for addr in unique if ipaddress.ip_address(addr).version != first_version]
    ordered: list[str] = []
    for index in range(max(len(primary), len(secondary))):
        if index < len(primary):
            ordered.append(primary[index])
        if index < len(secondary):
            ordered.append(secondary[index])
    return tuple(ordered)


async def _resolve_addresses(host: str, *, allow_private: bool) -> tuple[str, ...]:
    try:
        records = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError("媒体服务器域名无法解析") from exc
    addresses = list(dict.fromkeys(str(record[4][0]) for record in records))
    if not addresses or (
        not allow_private
        and any(not ipaddress.ip_address(address).is_global for address in addresses)
    ):
        raise ValueError("媒体 URL 不允许访问本机、内网或保留地址")
    return _interleave_families(addresses)


async def resolve_public_all(host: str) -> tuple[str, ...]:
    return await _resolve_addresses(host, allow_private=False)


async def resolve_any_all(host: str) -> tuple[str, ...]:
    return await _resolve_addresses(host, allow_private=True)


async def resolve_public(host: str) -> str:
    return (await resolve_public_all(host))[0]


def _check_proxy_host(host: str, *, allow_private: bool) -> None:
    """走代理时不做本地 DNS 解析，但仍拦截显式的本机与内网字面 IP。"""
    if allow_private:
        return
    lowered = host.strip().rstrip(".").casefold()
    if lowered == "localhost" or lowered.endswith(".localhost"):
        raise ValueError("媒体 URL 不允许访问本机、内网或保留地址")
    try:
        address = ipaddress.ip_address(lowered.strip("[]"))
    except ValueError:
        return
    if not address.is_global:
        raise ValueError("媒体 URL 不允许访问本机、内网或保留地址")


def _extract_path_suffix(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    value = raw.strip()
    if value.startswith("base64://"):
        return ""
    if "://" in value:
        value = urlsplit(value).path
    return Path(value).suffix.casefold()


def _needs_record_transcode(fields: JsonObject) -> bool:
    """QQ 语音若为 .amr/.silk 或无法确认是常见音频格式，优先通过 NapCat 转码为 mp3。"""
    suffixes = [
        suffix
        for key in ("file_name", "path", "file", "url")
        if (suffix := _extract_path_suffix(fields.get(key)))
    ]
    if any(suffix in _TRANSCODE_AUDIO_EXTS for suffix in suffixes):
        return True
    return not any(suffix in _DIRECT_AUDIO_EXTS for suffix in suffixes)


def _refreshable_file_id(fields: JsonObject, *, exclude_urls: bool = False) -> str | None:
    file_id = fields.get("file_id") or fields.get("file")
    if not isinstance(file_id, str) or not file_id or file_id.startswith(("file:", "/", "\\")):
        return None
    if exclude_urls and file_id.startswith(("http://", "https://", "base64://")):
        return None
    return file_id


def _mface_fallback_url(fields: JsonObject) -> str | None:
    emoji_id = fields.get("emoji_id")
    if isinstance(emoji_id, str) and _MFACE_EMOJI_ID.fullmatch(emoji_id):
        return f"https://gxh.vip.qq.com/club/item/parcel/item/{emoji_id[:2]}/{emoji_id}/raw300.gif"
    return None


@dataclass(frozen=True)
class MediaAsset:
    type: MediaKind
    content: bytes
    mime_type: str
    source: str

    def public(self) -> JsonObject:
        return {
            "type": "audio" if self.type == "record" else self.type,
            "mime_type": self.mime_type,
            "base64": base64.b64encode(self.content).decode("ascii"),
            "size": len(self.content),
            "source": self.source,
        }


@dataclass(frozen=True)
class MediaFailure:
    index: int
    error_type: str
    message: str

    def public(self) -> JsonObject:
        return {"index": self.index, "error_type": self.error_type, "message": self.message}


@dataclass
class MediaBatch:
    media: list[tuple[int, MediaAsset]] = field(default_factory=list)
    errors: list[MediaFailure] = field(default_factory=list)


class MediaReader:
    def __init__(
        self,
        settings: NapCatSettings | None = None,
        *,
        local_roots: Sequence[Path] = (),
        client: httpx.AsyncClient | None = None,
        resolver: Resolver | None = None,
        proxy: str | None = None,
        allow_private_media_urls: bool | None = None,
    ):
        self.settings = settings or NapCatSettings()
        self.local_roots = tuple(path.resolve() for path in local_roots)
        self.client = client
        raw_proxy = proxy if proxy is not None else self.settings.proxy
        self.proxy: str | None = raw_proxy.strip() or None
        self.allow_private_media_urls = bool(
            self.settings.allow_private_media_urls
            if allow_private_media_urls is None
            else allow_private_media_urls
        )
        self._custom_resolver = resolver is not None
        self.resolver: Resolver = (
            resolver
            if resolver is not None
            else (resolve_any_all if self.allow_private_media_urls else resolve_public_all)
        )
        self.semaphore = asyncio.Semaphore(self.settings.media_concurrency)

    def _request_timeout(self, remaining: float) -> httpx.Timeout:
        budget = max(remaining, 0.001)
        return httpx.Timeout(budget, connect=min(budget, _CONNECT_TIMEOUT_CAP))

    async def _resolve_candidates(self, host: str, *, allow_private: bool) -> tuple[str, ...]:
        if self._custom_resolver:
            resolved = await self.resolver(host)
        else:
            resolved = await _resolve_addresses(host, allow_private=allow_private)
        raw = (resolved,) if isinstance(resolved, str) else tuple(resolved)
        if not raw:
            raise ValueError("媒体服务器域名无法解析")
        return _interleave_families(raw)[:_MAX_ADDRESS_ATTEMPTS]

    async def _read_stream_response(
        self, response: httpx.Response, *, url: httpx.URL, qq_image: bool
    ) -> tuple[bytes, str] | httpx.URL:
        if response.is_redirect:
            location = response.headers.get("location")
            if not location:
                raise ValueError("媒体重定向缺少目标")
            try:
                return url.join(location)
            except httpx.InvalidURL as exc:
                raise ValueError("媒体重定向 URL 格式无效") from exc
        if response.status_code >= 400:
            raise ValueError(f"媒体 HTTP 下载失败（{response.status_code}）")
        length = response.headers.get("content-length")
        if length:
            if not length.isascii() or not length.isdecimal():
                raise ValueError("媒体 HTTP 长度格式无效")
            if int(length) > self.settings.media_max_bytes:
                raise ValueError("媒体超过配置的体积上限")
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > self.settings.media_max_bytes:
                raise ValueError("媒体超过配置的体积上限")
            chunks.append(chunk)
        content = b"".join(chunks)
        mime = response.headers.get("content-type", "application/octet-stream").split(";")[0].strip()
        if qq_image:
            # QQ 图床可能返回 octet-stream；按图片头识别，拒绝 HTML 错误页与任意文件。
            detected = _try_image_format(content)
            if detected is None:
                raise ValueError("QQ 图床未返回支持的 PNG、JPEG、GIF 或 WebP 图片")
            mime = detected[0]
        return content, mime or "application/octet-stream"

    async def download(
        self,
        source: str,
        *,
        client: httpx.AsyncClient | None = None,
        proxy: str | None = None,
        timeout: float | None = None,
        max_redirects: int = 20,
        allow_private: bool | None = None,
    ) -> tuple[bytes, str]:
        return await self._download(
            source,
            client=client,
            proxy=proxy,
            timeout=timeout,
            max_redirects=max_redirects,
            allow_private=allow_private,
        )

    async def _download(
        self,
        source: str,
        *,
        qq_image: bool = False,
        client: httpx.AsyncClient | None = None,
        proxy: str | None = None,
        timeout: float | None = None,
        max_redirects: int = 20,
        allow_private: bool | None = None,
    ) -> tuple[bytes, str]:
        effective_proxy = (proxy.strip() if isinstance(proxy, str) and proxy.strip() else None) or (
            self.proxy if proxy is None else None
        )
        effective_allow_private = (
            self.allow_private_media_urls if allow_private is None else allow_private
        )
        total_timeout = self.settings.media_timeout if timeout is None else timeout
        deadline = time.monotonic() + total_timeout
        active_client = client or self.client
        own_client = active_client is None
        if active_client is None:
            active_client = httpx.AsyncClient(
                trust_env=False,
                proxy=effective_proxy,
                timeout=self._request_timeout(total_timeout),
            )
        try:
            try:
                url = httpx.URL(source)
            except httpx.InvalidURL as exc:
                raise ValueError("媒体 URL 格式无效") from exc
            for _ in range(max_redirects):
                if qq_image:
                    url = qq_media_url(str(url))
                if (
                    url.scheme not in ("http", "https")
                    or not url.host
                    or url.username
                    or url.password
                ):
                    raise ValueError("媒体必须使用无凭据的 HTTP/HTTPS URL")
                if effective_proxy:
                    # 走代理时 DNS 解析由代理端完成，避免本地解析失败或被污染。
                    _check_proxy_host(url.host, allow_private=effective_allow_private)
                    remaining = deadline - time.monotonic()
                    async with active_client.stream(
                        "GET", url, timeout=self._request_timeout(remaining)
                    ) as response:
                        outcome = await self._read_stream_response(
                            response, url=url, qq_image=qq_image
                        )
                    if isinstance(outcome, httpx.URL):
                        url = outcome
                        continue
                    return outcome

                candidates = await self._resolve_candidates(
                    url.host, allow_private=effective_allow_private
                )
                headers = {"Host": url.netloc.decode("ascii")}
                redirect_target: httpx.URL | None = None
                last_connect_error: Exception | None = None
                for index, ip in enumerate(candidates):
                    remaining = deadline - time.monotonic()
                    if index > 0 and remaining <= 0:
                        if last_connect_error is not None:
                            raise last_connect_error
                        raise httpx.ConnectTimeout("媒体下载建连超过总超时预算")
                    pinned = url.copy_with(host=ip)
                    connected = False
                    try:
                        # 固定已验证的目标 IP，TLS 仍验证原域名，避免校验后再次 DNS 解析。
                        async with active_client.stream(
                            "GET",
                            pinned,
                            headers=headers,
                            timeout=self._request_timeout(remaining),
                            extensions={"sni_hostname": url.host},
                        ) as response:
                            connected = True
                            outcome = await self._read_stream_response(
                                response, url=url, qq_image=qq_image
                            )
                            if isinstance(outcome, httpx.URL):
                                redirect_target = outcome
                                break
                            return outcome
                    except (httpx.ConnectTimeout, httpx.ConnectError, OSError) as exc:
                        last_connect_error = exc
                        if connected or index == len(candidates) - 1:
                            raise
                        continue
                if redirect_target is not None:
                    url = redirect_target
                    continue
            raise ValueError("媒体重定向次数超过限制")
        finally:
            if own_client:
                await active_client.aclose()

    async def _local(self, name: str) -> bytes | None:
        if (
            not self.local_roots
            or not name
            or name.startswith(("http://", "https://", "base64://"))
        ):
            return None
        candidate = Path(name).resolve()
        if not any(candidate.is_relative_to(root) for root in self.local_roots):
            return None

        def read() -> bytes | None:
            if not candidate.is_file():
                return None
            with candidate.open("rb") as stream:
                data = stream.read(self.settings.media_max_bytes + 1)
            if len(data) > self.settings.media_max_bytes:
                raise ValueError("本地媒体超过体积上限")
            return data

        return await asyncio.to_thread(read)

    async def read(self, segment: JsonObject, connection: NapCatConnection) -> MediaAsset:
        async with self.semaphore:
            return await self._read(segment, connection)

    async def _read(self, segment: JsonObject, connection: NapCatConnection) -> MediaAsset:
        raw_kind = segment.get("type")
        if raw_kind not in MEDIA_SEGMENT_TYPES:
            raise ValueError("不支持的媒体消息段类型")
        is_mface = raw_kind in ("mface", "marketface")
        kind: MediaKind = "image" if is_mface else raw_kind  # type: ignore[assignment]
        data = segment.get("data")
        if not isinstance(data, dict):
            raise ValueError("媒体消息段缺少 data")
        if data.get("qq_image") is True:
            url = data.get("url")
            if not isinstance(url, str):
                raise ValueError("QQ 图片缺少 URL")
            try:
                content, mime = await self._download(url, qq_image=True)
            except (httpx.HTTPError, OSError, TimeoutError) as exc:
                # HTTP 异常可携带带签名的图床 URL，不回传原始异常正文。
                raise ValueError("QQ 图片下载连接失败或超时") from exc
            return MediaAsset("image", content, mime, "qq_http")

        original_path = str(data.get("path") or data.get("file") or "")
        has_url = isinstance(data.get("url"), str) and bool(data["url"])
        details = {
            "resource_type": raw_kind,
            "source_path": "<url>" if "://" in original_path else original_path,
            "has_url": has_url,
        }
        failures: list[str] = []
        tried_urls: set[str] = set()

        def normalize_mime(content: bytes, mime: str, *, force_mp3: bool = False) -> str:
            if force_mp3:
                return "audio/mpeg"
            if is_mface and mime == "application/octet-stream":
                if detected := _try_image_format(content):
                    return detected[0]
            return mime

        async def from_fields(
            fields: JsonObject, prefix: str, *, force_mp3: bool = False
        ) -> MediaAsset | None:
            name = str(fields.get("path") or fields.get("file") or "")
            local = await self._local(name)
            if local is not None:
                mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
                return MediaAsset(
                    kind, local, normalize_mime(local, mime, force_mp3=force_mp3), prefix + "local"
                )
            url = fields.get("url") or (name if name.startswith(("https://", "http://")) else None)
            if not url and is_mface and not prefix:
                url = _mface_fallback_url(fields)
            if (
                isinstance(url, str)
                and url.startswith(("http://", "https://"))
                and url not in tried_urls
            ):
                tried_urls.add(url)
                try:
                    content, mime = await self.download(url)
                    return MediaAsset(
                        kind,
                        content,
                        normalize_mime(content, mime, force_mp3=force_mp3),
                        prefix + "http",
                    )
                except (ValueError, httpx.HTTPError, OSError) as exc:
                    failures.append(type(exc).__name__)
            encoded = fields.get("base64") or (
                name.removeprefix("base64://") if name.startswith("base64://") else None
            )
            if isinstance(encoded, str) and encoded:
                if len(encoded) > self.settings.media_max_bytes * 4 // 3 + 16:
                    raise ValueError("NapCat 媒体超过体积上限")
                content = base64.b64decode(encoded, validate=True)
                if len(content) > self.settings.media_max_bytes:
                    raise ValueError("NapCat 媒体超过体积上限")
                mime = (
                    mimetypes.guess_type(str(fields.get("file_name", name)))[0]
                    or "application/octet-stream"
                )
                return MediaAsset(
                    kind,
                    content,
                    normalize_mime(content, mime, force_mp3=force_mp3),
                    prefix + "base64",
                )
            return None

        async def fetch_napcat_refresh(file_id: str) -> MediaAsset | None:
            action = (
                "get_image" if kind == "image" else "get_record" if kind == "record" else "get_file"
            )
            params: JsonObject = {"file": file_id}
            is_record = action == "get_record"
            if is_record:
                params["out_format"] = "mp3"
            refreshed = object_value(
                await connection.call(action, params, timeout=self.settings.media_timeout)
            )
            if is_record:
                # 锁定版本此接口带 out_format 会返回转换后 base64，但 file_name 仍可能是原始 silk。
                refreshed["file_name"] = "audio.mp3"
            return await from_fields(refreshed, "napcat_", force_mp3=is_record)

        async def fetch_napcat_stream(file_id: str) -> MediaAsset | None:
            # 原生资源标识来自已验证消息，不接受模型提供的任意远端路径。
            is_record = kind == "record"
            stream_action = (
                "download_file_record_stream" if is_record else "download_file_stream"
            )
            stream_params: JsonObject = {"file_id": file_id, "chunk_size": 65_536}
            if is_record:
                stream_params["out_format"] = "mp3"
            streamed = object_value(
                await connection.call(
                    stream_action, stream_params, timeout=self.settings.media_timeout
                )
            )
            if is_record:
                streamed["file_name"] = "audio.mp3"
            return await from_fields(streamed, "napcat_stream_", force_mp3=is_record)

        def log_success(asset: MediaAsset) -> MediaAsset:
            logger.info(
                "napcat_media_read",
                extra={
                    **details,
                    "final_source": asset.source,
                    "failure_reason": ",".join(failures) or None,
                },
            )
            return asset

        try:
            # QQ 语音若为 .amr/.silk 或未知格式，优先经 NapCat 转码为 mp3，失败再回退直下原文件。
            prefer_transcode = kind == "record" and _needs_record_transcode(data)
            transcode_id = _refreshable_file_id(data, exclude_urls=True) if prefer_transcode else None
            if transcode_id is not None:
                transcode_errored = False
                try:
                    asset = await fetch_napcat_refresh(transcode_id)
                    if asset is not None:
                        return log_success(asset)
                except (NapCatError, ValueError, OSError, httpx.HTTPError, TimeoutError) as exc:
                    failures.append(type(exc).__name__)
                    transcode_errored = True
                if not transcode_errored:
                    try:
                        asset = await fetch_napcat_stream(transcode_id)
                        if asset is not None:
                            return log_success(asset)
                    except (NapCatError, ValueError, OSError, httpx.HTTPError, TimeoutError) as exc:
                        failures.append(type(exc).__name__)
                fallback = await from_fields(data, "")
                if fallback is not None:
                    return log_success(fallback)
                raise ValueError("QQ 语音转码与原文件回退读取均失败")

            asset = await from_fields(data, "")
            if asset is not None:
                return log_success(asset)
            file_id = _refreshable_file_id(data)
            if file_id is None:
                raise ValueError("媒体缺少可刷新的 NapCat 文件标识")
            asset = await fetch_napcat_refresh(file_id)
            if asset is None:
                asset = await fetch_napcat_stream(file_id)
            if asset is None:
                raise ValueError("NapCat 下载流未返回可读内容；不会把远端路径当作本地路径读取")
            return log_success(asset)
        except (ValueError, OSError, httpx.HTTPError, TimeoutError) as exc:
            reason = ",".join([*failures, type(exc).__name__])
            logger.warning(
                "napcat_media_read_failed",
                extra={**details, "final_source": None, "failure_reason": reason},
            )
            raise

    async def read_many(
        self, segments: Sequence[JsonObject], connection: NapCatConnection
    ) -> MediaBatch:
        selected = [
            (index, segment)
            for index, segment in enumerate(segments)
            if segment.get("type") in MEDIA_SEGMENT_TYPES
        ]
        total_bytes = 0

        async def one(index: int, segment: JsonObject) -> tuple[int, MediaAsset | Exception]:
            nonlocal total_bytes
            try:
                asset = await self.read(segment, connection)
                if total_bytes + len(asset.content) > self.settings.media_max_bytes:
                    raise ValueError("本批媒体总量超过配置上限")
                total_bytes += len(asset.content)
                return index, asset
            except (NapCatError, ValueError, OSError, httpx.HTTPError, TimeoutError) as exc:
                return index, exc

        # gather 的并发由 read() 内配置的 semaphore 限制，单项失败不阻断整批。
        results = await asyncio.gather(*(one(index, segment) for index, segment in selected))
        batch = MediaBatch()
        for index, result in results:
            if isinstance(result, Exception):
                batch.errors.append(MediaFailure(index, type(result).__name__, str(result)))
            else:
                batch.media.append((index, result))
        return batch
