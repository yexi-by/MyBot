"""工作区文件边界与空间计量；限制在工作区根目录内，允许指向内部的合法符号链接。"""

import base64
import errno
import fnmatch
import json
import mimetypes
import os
import re
import shutil
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal

from ..contracts import JSON_OBJECT, JsonObject, JsonValue

CleanupMode = Literal["temp", "cache", "selected", "all"]
MediaKind = Literal["image", "audio", "video", "file"]
FileSortField = Literal["name", "mtime", "size"]
SortOrder = Literal["asc", "desc"]
UsageBucket = Literal["user_bytes", "cache_bytes", "temp_bytes"]

SYSTEM_DIRS = frozenset(
    {".cache", ".tmp", ".outputs", ".scratch", ".home", ".venv", ".pydeps", ".memory", ".skill_history"}
)
RESERVED_ROOTS = frozenset(
    {".home", ".cache", ".tmp", ".outputs", ".scratch", ".memory", ".skill_history"}
)
_AUTO_PREPARE_ROOTS = frozenset({".home", ".cache", ".tmp", ".outputs", ".scratch"})
_PROTECTED_INTERNAL_ROOTS = frozenset({".memory", ".skill_history"})
_CLEANUP_ALL_EXEMPT = frozenset({".memory", ".skill_history", "skills"})
_CACHE_DIRS = frozenset({".cache"})
_TEMP_DIRS = frozenset({".tmp", ".outputs", ".scratch"})
PREVIEW_MAX_TEXT_BYTES = 512 * 1024
PREVIEW_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_PREVIEW_SAMPLE_BYTES = 8_192
_ALLOWED_TEXT_CONTROL_BYTES = frozenset({7, 8, 9, 10, 11, 12, 13, 27})
_PREVIEW_SVG_EXTS = frozenset({".svg", ".svgz"})
_PREVIEW_BINARY_EXTS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".bmp",
        ".ico",
        ".tif",
        ".tiff",
        ".avif",
        ".heic",
        ".pdf",
        ".mp3",
        ".wav",
        ".flac",
        ".ogg",
        ".ogv",
        ".m4a",
        ".aac",
        ".aiff",
        ".mid",
        ".midi",
        ".mp4",
        ".webm",
        ".weba",
        ".mkv",
        ".mov",
        ".avi",
        ".flv",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".whl",
        ".pyc",
        ".pyo",
        ".so",
        ".dll",
        ".exe",
        ".dylib",
        ".wasm",
        ".bin",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".ttf",
        ".otf",
        ".woff",
        ".woff2",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
    }
)
_PREVIEW_TEXT_EXTS = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".rst",
        ".adoc",
        ".json",
        ".jsonl",
        ".ndjson",
        ".jsonc",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".env",
        ".properties",
        ".csv",
        ".tsv",
        ".log",
        ".out",
        ".err",
        ".py",
        ".pyi",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".jsx",
        ".css",
        ".scss",
        ".sass",
        ".less",
        ".html",
        ".htm",
        ".xml",
        ".sql",
        ".graphql",
        ".gql",
        ".proto",
        ".sh",
        ".bash",
        ".zsh",
        ".fish",
        ".ps1",
        ".bat",
        ".cmd",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".cxx",
        ".hpp",
        ".hh",
        ".rs",
        ".go",
        ".java",
        ".kt",
        ".kts",
        ".scala",
        ".cs",
        ".rb",
        ".php",
        ".pl",
        ".lua",
        ".r",
        ".swift",
        ".dart",
        ".zig",
        ".tex",
        ".bib",
        ".diff",
        ".patch",
        ".srt",
        ".vtt",
        ".ass",
        ".lrc",
    }
)
_PREVIEW_TEXT_NAMES = frozenset(
    {
        "README",
        "LICENSE",
        "CHANGELOG",
        "NOTICE",
        "AUTHORS",
        "Makefile",
        "Dockerfile",
        "Containerfile",
        "Procfile",
        ".gitignore",
        ".gitattributes",
        ".editorconfig",
        ".dockerignore",
        ".env",
    }
)
SKIP_SEARCH_DIRS = frozenset(
    {
        ".cache",
        ".tmp",
        ".outputs",
        ".home",
        ".venv",
        "venv",
        ".pydeps",
        ".memory",
        ".skill_history",
        ".git",
        "node_modules",
        "__pycache__",
    }
)
MAX_OUTPUT_FILES = 32
MAX_SEARCH_FILE_BYTES = 10_000_000
MAX_SEARCH_LINE_CHARS = 1_000
USAGE_CACHE_TTL = 60.0
_DIRTY_STATUS_TTL = 5.0
_WINDOWS_FORBIDDEN_CHARS = frozenset(':<>\"|?*')
_MAX_SKIPPED_SAMPLES = 10


class WorkspaceUnavailable(RuntimeError):
    """工作区目录不可用或达到配置的空间上限。"""


class PreviewUnsupportedError(Exception):
    """目标文件类型不支持在线只读预览（如二进制文件或 SVG）。"""


class PreviewTooLargeError(Exception):
    """目标媒体文件超过在线预览大小上限。"""


@dataclass(frozen=True, slots=True)
class FilePreview:
    kind: Literal["text", "image"]
    media_type: str
    total_bytes: int
    path: Path
    stat_result: os.stat_result
    content: bytes | None = None
    truncated: bool = False
    encoding_fallback: bool = False


@dataclass(frozen=True, slots=True)
class _FileEntry:
    path: str
    name: str
    size: int
    mtime: float
    mtime_ns: int
    is_dir: bool
    is_symlink: bool
    is_system: bool


def is_protected_internal(relative: str) -> bool:
    parts = PurePosixPath(relative).parts
    return bool(parts) and parts[0] in _PROTECTED_INTERNAL_ROOTS


def reject_protected_internal(relative: str) -> None:
    if is_protected_internal(relative):
        raise ValueError("长期记忆与技能快照内部目录受保护，请使用专用 memory__* 或 skill__* 工具访问")


_is_protected_internal = is_protected_internal
_reject_protected_internal = reject_protected_internal


def check_relative_path(relative: str, *, allow_empty: bool = False) -> str:
    """校验工作区相对 POSIX 路径；Linux 允许文件名含 `:`，仅 Windows 禁用非法字符。"""
    if not relative:
        if allow_empty:
            return ""
        raise ValueError("工作区路径不能为空")
    if "\\" in relative or "\x00" in relative:
        raise ValueError("工作区路径必须为相对 POSIX 路径")
    if os.name == "nt" and any(ch in _WINDOWS_FORBIDDEN_CHARS for ch in relative):
        raise ValueError("工作区路径包含 Windows 非法字符")
    posix = PurePosixPath(relative)
    if posix.is_absolute() or ".." in posix.parts:
        raise ValueError("路径不能逃逸共享工作区")
    return relative


def trim_utf8_end(data: bytes) -> bytes:
    """剔除字节串末尾被截断的不完整 UTF-8 多字节序列。"""
    length = len(data)
    if length == 0:
        return data
    # 仅检查末尾 1–4 字节，避免前面夹杂非 UTF-8 字节时误判末尾截断的多字节字符。
    index = length - 1
    min_index = max(0, length - 4)
    while index >= min_index and (data[index] & 0xC0) == 0x80:
        index -= 1
    if index < min_index:
        return data
    lead = data[index]
    if 0xC2 <= lead <= 0xDF:
        expected = 2
    elif 0xE0 <= lead <= 0xEF:
        expected = 3
    elif 0xF0 <= lead <= 0xF4:
        expected = 4
    else:
        return data
    return data[:index] if (length - index) < expected else data


def trim_utf8_start(data: bytes) -> bytes:
    """剔除字节串开头孤立的 UTF-8 续字节。"""
    index = 0
    limit = min(len(data), 4)
    while index < limit and (data[index] & 0xC0) == 0x80:
        index += 1
    return data[index:]


def _handle_remove_readonly(
    func: Callable[..., object], path: str, exc: BaseException
) -> None:
    if isinstance(exc, FileNotFoundError):
        return
    if isinstance(exc, PermissionError):
        target = Path(path)
        try:
            os.chmod(target.parent, stat.S_IRWXU)
        except OSError:
            pass
        try:
            if not target.is_symlink():
                os.chmod(target, stat.S_IRWXU)
            func(path)
            return
        except FileNotFoundError:
            return
    raise exc


def _remove_tree(target: Path) -> None:
    if target.is_symlink() or not target.is_dir():
        target.unlink(missing_ok=True)
        return
    shutil.rmtree(target, onexc=_handle_remove_readonly)


def _dir_size_fast(root: Path) -> int:
    """基于 os.scandir 迭代统计普通文件总字节数，不跟随符号链接。"""
    total = 0
    stack: list[str] = [str(root)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _usage_bucket(relative: str) -> UsageBucket:
    parts = PurePosixPath(relative).parts
    if not parts:
        return "user_bytes"
    top = parts[0]
    if top in _CACHE_DIRS:
        return "cache_bytes"
    if top in _TEMP_DIRS:
        return "temp_bytes"
    return "user_bytes"


def _scan_usage_breakdown(root: Path) -> tuple[int, dict[str, int]]:
    """按用途分类单次统计工作区占用，复用 _dir_size_fast 且不跟随符号链接。"""
    breakdown: dict[str, int] = {"user_bytes": 0, "cache_bytes": 0, "temp_bytes": 0}
    try:
        with os.scandir(root) as it:
            for entry in it:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        size = _dir_size_fast(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        size = entry.stat(follow_symlinks=False).st_size
                    else:
                        continue
                except OSError:
                    continue
                breakdown[_usage_bucket(entry.name)] += size
    except OSError:
        pass
    total = breakdown["user_bytes"] + breakdown["cache_bytes"] + breakdown["temp_bytes"]
    return total, breakdown


def _detect_preview_image_mime(head: bytes) -> str | None:
    """仅按文件头魔数识别可安全在线预览的常见光栅图片，排除 SVG。"""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def _looks_like_utf8_text(sample: bytes, *, truncated: bool) -> bool:
    if not sample:
        return True
    if b"\x00" in sample:
        return False
    candidate = trim_utf8_end(sample) if truncated else sample
    if not candidate:
        return False
    try:
        candidate.decode("utf-8")
    except UnicodeDecodeError:
        return False
    bad_ctrl = sum(
        1 for byte in candidate if byte < 32 and byte not in _ALLOWED_TEXT_CONTROL_BYTES
    )
    return (bad_ctrl / len(candidate)) <= 0.05


def _resolve_safe(path: Path) -> Path:
    try:
        return path.resolve()
    except (RuntimeError, OSError) as exc:
        if isinstance(exc, OSError) and exc.errno not in (errno.ELOOP, None):
            raise
        raise ValueError("符号链接存在循环引用或无法解析") from None


def detect_media_info(filename: str, content: bytes) -> tuple[MediaKind, str]:
    """按文件头魔数与扩展名识别 MIME 类型及标准媒体类别。"""
    ext = Path(filename).suffix.lower()
    mime: str | None = None
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif content.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif content.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    elif len(content) >= 12 and content[:4] == b"RIFF":
        tag = content[8:12]
        if tag == b"WEBP":
            mime = "image/webp"
        elif tag == b"WAVE":
            mime = "audio/wav"
        elif tag == b"AVI ":
            mime = "video/x-msvideo"
    elif content.startswith(b"BM"):
        mime = "image/bmp"
    elif content.startswith((b"II*\x00", b"MM\x00*")):
        mime = "image/tiff"
    elif content.startswith(b"\x00\x00\x01\x00") and ext == ".ico":
        mime = "image/x-icon"
    elif content.startswith(b"%PDF-"):
        mime = "application/pdf"
    elif content.startswith(b"fLaC"):
        mime = "audio/flac"
    elif content.startswith(b"OggS"):
        mime = "video/ogg" if ext == ".ogv" else "audio/ogg"
    elif content.startswith(b"MThd"):
        mime = "audio/midi"
    elif len(content) >= 12 and content[:4] == b"FORM" and content[8:12] in (b"AIFF", b"AIFC"):
        mime = "audio/aiff"
    elif content.startswith(b"ID3") or (
        len(content) >= 2 and content[0] == 0xFF and content[1] in (0xFB, 0xFA, 0xF3, 0xF2)
    ):
        mime = "audio/mpeg"
    elif len(content) >= 2 and content[0] == 0xFF and content[1] in (0xF1, 0xF9):
        mime = "audio/aac"
    elif len(content) >= 12 and content[4:8] == b"ftyp":
        brand = content[8:12]
        if brand in (b"avif", b"avis"):
            mime = "image/avif"
        elif brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            mime = "image/heic"
        elif brand in (b"M4A ", b"M4B ", b"M4P "):
            mime = "audio/mp4"
        elif brand == b"qt  ":
            mime = "video/quicktime"
        else:
            mime = "audio/mp4" if ext == ".m4a" else "video/mp4"
    elif content.startswith(b"\x1a\x45\xdf\xa3"):
        if ext == ".weba":
            mime = "audio/webm"
        elif ext == ".mkv":
            mime = "video/x-matroska"
        else:
            mime = "video/webm"
    elif content.startswith(b"FLV\x01"):
        mime = "video/x-flv"

    if mime is None:
        guessed, _ = mimetypes.guess_type(filename)
        if guessed == "audio/x-wav":
            mime = "audio/wav"
        elif guessed == "audio/mp3":
            mime = "audio/mpeg"
        else:
            mime = guessed or "application/octet-stream"

    if mime.startswith("image/") and mime != "image/svg+xml":
        return "image", mime
    if mime.startswith("audio/"):
        return "audio", mime
    if mime.startswith("video/"):
        return "video", mime
    return "file", mime


def _rg_text(field: object) -> str:
    if isinstance(field, dict):
        if isinstance(text := field.get("text"), str):
            return text
        if isinstance(encoded := field.get("bytes"), str):
            try:
                return base64.b64decode(encoded).decode("utf-8", errors="replace")
            except ValueError:
                return ""
    return ""


def _clip_line(line: str) -> str:
    return line if len(line) <= MAX_SEARCH_LINE_CHARS else line[:MAX_SEARCH_LINE_CHARS] + "…"


class Workspace:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self._cached_bytes: int | None = None
        self._cached_breakdown: dict[str, int] | None = None
        self._cached_at: float = 0.0
        self._dirty_from_exec: bool = False

    def invalidate_usage(self) -> None:
        self._cached_bytes = None
        self._cached_breakdown = None
        self._dirty_from_exec = False

    def mark_exec_dirty(self) -> None:
        """命令执行结束后仅打脏标记，避免每次 exec 触发全树扫描。"""
        self._dirty_from_exec = True

    def adjust_usage(self, delta: int, relative: str | None = None) -> None:
        if self._cached_bytes is not None:
            self._cached_bytes = max(0, self._cached_bytes + delta)
        if self._cached_breakdown is not None:
            if relative is None:
                self._cached_breakdown = None
            else:
                bucket = _usage_bucket(relative)
                self._cached_breakdown[bucket] = max(0, self._cached_breakdown[bucket] + delta)

    def cached_used_bytes(self) -> int | None:
        if self._cached_bytes is None:
            return None
        if (time.monotonic() - self._cached_at) >= USAGE_CACHE_TTL:
            return None
        return self._cached_bytes

    def ensure_distinct_from(self, config_root: Path | None) -> None:
        if config_root is None:
            return
        cfg = config_root.resolve()
        if self.root == cfg or self.root.is_relative_to(cfg) or cfg.is_relative_to(self.root):
            raise WorkspaceUnavailable("工作区目录不能与配置目录重叠或互相包含")

    def used_bytes(self, *, force: bool = False, refresh_if_exec_dirty: bool = False) -> int:
        now = time.monotonic()
        if not force and self._cached_bytes is not None:
            age = now - self._cached_at
            stale_dirty = refresh_if_exec_dirty and self._dirty_from_exec and age >= _DIRTY_STATUS_TTL
            if age < USAGE_CACHE_TTL and not stale_dirty:
                return self._cached_bytes
        if not self.root.exists():
            self._cached_bytes = 0
            self._cached_breakdown = {"user_bytes": 0, "cache_bytes": 0, "temp_bytes": 0}
            self._cached_at = now
            self._dirty_from_exec = False
            return 0
        total = _dir_size_fast(self.root)
        self._cached_bytes = total
        self._cached_breakdown = None
        self._cached_at = now
        self._dirty_from_exec = False
        return total

    def usage_breakdown(
        self, *, force: bool = False, refresh_if_exec_dirty: bool = False
    ) -> dict[str, int]:
        """返回带缓存的分类空间占用（user_bytes / cache_bytes / temp_bytes），同步刷新总量缓存。"""
        now = time.monotonic()
        if not force and self._cached_breakdown is not None:
            age = now - self._cached_at
            stale_dirty = (
                refresh_if_exec_dirty and self._dirty_from_exec and age >= _DIRTY_STATUS_TTL
            )
            if age < USAGE_CACHE_TTL and not stale_dirty:
                return dict(self._cached_breakdown)
        if not self.root.exists():
            empty = {"user_bytes": 0, "cache_bytes": 0, "temp_bytes": 0}
            self._cached_bytes = 0
            self._cached_breakdown = dict(empty)
            self._cached_at = now
            self._dirty_from_exec = False
            return empty
        total, breakdown = _scan_usage_breakdown(self.root)
        self._cached_bytes = total
        self._cached_breakdown = dict(breakdown)
        self._cached_at = now
        self._dirty_from_exec = False
        return breakdown

    def check_capacity(self, max_bytes: int, incoming_bytes: int = 0) -> int:
        used = self.used_bytes()
        if used + incoming_bytes > max_bytes and self._dirty_from_exec:
            used = self.used_bytes(force=True)
        if used + incoming_bytes > max_bytes:
            raise WorkspaceUnavailable("工作区已达到空间预算上限，请先清理临时文件或无用产物")
        return used

    def path(
        self, relative: str, *, allow_root: bool = False, allow_leaf_symlink: bool = False
    ) -> Path:
        check_relative_path(relative, allow_empty=allow_root)
        parts = PurePosixPath(relative).parts
        target = self.root
        for index, part in enumerate(parts):
            target = target / part
            is_leaf = index == len(parts) - 1
            if target.is_symlink():
                if allow_leaf_symlink and is_leaf:
                    break
                resolved_step = _resolve_safe(target)
                if not resolved_step.is_relative_to(self.root):
                    raise ValueError("符号链接不能指向共享工作区外部")
        if allow_leaf_symlink and target.is_symlink():
            if target == self.root and not allow_root:
                raise ValueError("此操作需要指定工作区内的文件")
            return target
        resolved = _resolve_safe(target)
        if not resolved.is_relative_to(self.root):
            raise ValueError("路径不能逃逸共享工作区")
        if resolved == self.root and not allow_root:
            raise ValueError("此操作需要指定工作区内的文件")
        return target

    def files(
        self,
        relative: str = "",
        offset: int = 0,
        limit: int = 100,
        *,
        sort: FileSortField = "name",
        order: SortOrder | None = None,
        include_system: bool = True,
    ) -> JsonObject:
        if sort not in ("name", "mtime", "size"):
            raise ValueError("不支持的排序字段")
        if order is not None and order not in ("asc", "desc"):
            raise ValueError("不支持的排序方向")
        _reject_protected_internal(relative)
        safe_offset = max(0, offset)
        safe_limit = max(1, limit)
        folder = self.path(relative, allow_root=True)
        resolved_folder = _resolve_safe(folder)
        if resolved_folder != self.root and _is_protected_internal(
            resolved_folder.relative_to(self.root).as_posix()
        ):
            raise ValueError("长期记忆与技能快照内部目录受保护，请使用专用 memory__* 或 skill__* 工具访问")
        if not folder.exists():
            if folder == self.root:
                return {
                    "path": "",
                    "files": [],
                    "total": 0,
                    "next_offset": None,
                    "hidden_system_count": 0,
                }
            raise ValueError("目录不存在")
        if not folder.is_dir():
            raise ValueError("目录不存在")
        is_root = folder == self.root
        rel_prefix = "" if is_root else folder.relative_to(self.root).as_posix()
        dirs: list[_FileEntry] = []
        non_dirs: list[_FileEntry] = []
        hidden_system_count = 0
        with os.scandir(folder) as it:
            for entry in it:
                try:
                    is_symlink = entry.is_symlink()
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                is_dir = not is_symlink and stat.S_ISDIR(st.st_mode)
                is_system = is_root and (entry.name.startswith(".") or entry.name in SYSTEM_DIRS)
                if not include_system and is_system:
                    hidden_system_count += 1
                    continue
                record = _FileEntry(
                    path=entry.name if not rel_prefix else f"{rel_prefix}/{entry.name}",
                    name=entry.name,
                    size=st.st_size,
                    mtime=round(st.st_mtime, 3),
                    mtime_ns=st.st_mtime_ns,
                    is_dir=is_dir,
                    is_symlink=is_symlink,
                    is_system=is_system,
                )
                (dirs if is_dir else non_dirs).append(record)

        effective_order: SortOrder = order or ("asc" if sort == "name" else "desc")
        reverse = effective_order == "desc"

        def _sort_group(group: list[_FileEntry]) -> None:
            if sort == "name":
                group.sort(key=lambda item: (item.name.casefold(), item.name), reverse=reverse)
            elif sort == "mtime":
                group.sort(key=lambda item: (item.name.casefold(), item.name))
                group.sort(key=lambda item: item.mtime_ns, reverse=reverse)
            else:
                group.sort(key=lambda item: (item.name.casefold(), item.name))
                group.sort(key=lambda item: item.size, reverse=reverse)

        _sort_group(dirs)
        _sort_group(non_dirs)
        ordered = dirs + non_dirs
        page = ordered[safe_offset : safe_offset + safe_limit]
        entries: list[JsonObject] = [
            {
                "path": item.path,
                "name": item.name,
                "size": item.size,
                "mtime": item.mtime,
                "is_dir": item.is_dir,
                "is_symlink": item.is_symlink,
                "is_system": item.is_system,
            }
            for item in page
        ]
        next_offset = safe_offset + len(entries) if safe_offset + len(entries) < len(ordered) else None
        return JSON_OBJECT.validate_python(
            {
                "path": rel_prefix,
                "files": entries,
                "total": len(ordered),
                "next_offset": next_offset,
                "hidden_system_count": hidden_system_count,
            }
        )

    def resolve_regular_file(self, relative: str) -> tuple[Path, os.stat_result]:
        """严格校验工作区路径并解析为工作区内的普通文件，拒绝目录、设备与外部符号链接。"""
        _reject_protected_internal(relative)
        path = self.path(relative, allow_root=False, allow_leaf_symlink=False)
        resolved = _resolve_safe(path)
        if not resolved.is_relative_to(self.root) or resolved == self.root:
            raise ValueError("路径不能逃逸共享工作区")
        if _is_protected_internal(resolved.relative_to(self.root).as_posix()):
            raise ValueError("长期记忆与技能快照内部目录受保护，不能通过工作区文件接口访问")
        st = resolved.stat()
        if stat.S_ISDIR(st.st_mode):
            raise ValueError("不能预览或下载目录")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("只能预览或下载普通文件")
        return resolved, st

    def read_preview(
        self,
        relative: str,
        *,
        max_text_bytes: int | None = None,
        max_image_bytes: int | None = None,
    ) -> FilePreview:
        """以只读安全模式读取文本/代码（上限截断）或光栅图片（排除 SVG），供控制台预览。"""
        text_limit = PREVIEW_MAX_TEXT_BYTES if max_text_bytes is None else max_text_bytes
        image_limit = PREVIEW_MAX_IMAGE_BYTES if max_image_bytes is None else max_image_bytes
        resolved, st = self.resolve_regular_file(relative)
        filename = PurePosixPath(relative).name or resolved.name
        ext = Path(filename).suffix.lower()
        total_bytes = st.st_size

        if ext in _PREVIEW_SVG_EXTS:
            raise PreviewUnsupportedError("SVG 文件不支持在线预览，请下载查看")

        with resolved.open("rb") as stream:
            head = stream.read(_PREVIEW_SAMPLE_BYTES)

        image_mime = _detect_preview_image_mime(head)
        if image_mime is not None:
            if total_bytes > image_limit:
                limit_mb = max(1, image_limit // (1024 * 1024))
                raise PreviewTooLargeError(f"图片超过在线预览上限（{limit_mb} MB），请下载查看")
            return FilePreview(
                kind="image",
                media_type=image_mime,
                total_bytes=total_bytes,
                path=resolved,
                stat_result=st,
            )

        if ext in _PREVIEW_BINARY_EXTS:
            raise PreviewUnsupportedError("该文件类型暂不支持在线预览，请下载查看")
        if b"\x00" in head:
            raise PreviewUnsupportedError("二进制文件暂不支持在线预览，请下载查看")

        guessed_mime, _ = mimetypes.guess_type(filename)
        known_text = (
            ext in _PREVIEW_TEXT_EXTS
            or filename in _PREVIEW_TEXT_NAMES
            or (guessed_mime is not None and guessed_mime.startswith("text/"))
        )
        if not known_text and not _looks_like_utf8_text(head, truncated=total_bytes > len(head)):
            raise PreviewUnsupportedError("该文件类型暂不支持在线预览，请下载查看")

        read_cap = max(4, text_limit)
        if total_bytes <= len(head) and total_bytes <= read_cap:
            raw = head
            truncated = False
        else:
            with resolved.open("rb") as stream:
                raw = stream.read(read_cap)
            truncated = total_bytes > len(raw)

        encoding_fallback = False
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            if error.reason == "unexpected end of data" and truncated and error.start > 0:
                raw = raw[: error.start]
                text = raw.decode("utf-8")
            else:
                if truncated:
                    trimmed = trim_utf8_end(raw)
                    if trimmed:
                        raw = trimmed
                text = raw.decode("utf-8", errors="replace")
                encoding_fallback = True

        return FilePreview(
            kind="text",
            media_type="text/plain; charset=utf-8",
            total_bytes=total_bytes,
            path=resolved,
            stat_result=st,
            content=text.encode("utf-8"),
            truncated=truncated,
            encoding_fallback=encoding_fallback,
        )

    def read_text(
        self,
        relative: str,
        offset: int = 0,
        limit: int = 65_536,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> JsonObject:
        _reject_protected_internal(relative)
        path = self.path(relative)
        resolved = _resolve_safe(path)
        if resolved != self.root and _is_protected_internal(resolved.relative_to(self.root).as_posix()):
            raise ValueError("长期记忆与技能快照内部目录受保护，请使用专用工具访问")
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("只能读取普通文件")
        total = st.st_size
        if start_line is not None or end_line is not None:
            return self._read_lines(path, relative, total, limit, start_line, end_line)
        if offset >= total:
            return {
                "path": relative,
                "content": "",
                "offset": offset,
                "total_bytes": total,
                "next_offset": None,
            }
        with path.open("rb") as stream:
            stream.seek(offset)
            content = stream.read(max(4, limit))
        encoding_fallback = False
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as error:
            if (
                error.reason == "unexpected end of data"
                and offset + len(content) < total
                and error.start > 0
            ):
                content = content[: error.start]
                text = content.decode("utf-8")
            else:
                if offset + len(content) < total:
                    trimmed = trim_utf8_end(content)
                    if trimmed:
                        content = trimmed
                text = content.decode("utf-8", errors="replace")
                encoding_fallback = True
        end = offset + len(content)
        result: JsonObject = {
            "path": relative,
            "content": text,
            "offset": offset,
            "total_bytes": total,
            "next_offset": end if end < total else None,
        }
        if encoding_fallback:
            result["encoding_fallback"] = True
        return result

    @staticmethod
    def _read_lines(
        path: Path,
        relative: str,
        total_bytes: int,
        limit: int,
        start_line: int | None,
        end_line: int | None,
    ) -> JsonObject:
        start = start_line if start_line is not None else 1
        if start < 1:
            raise ValueError("start_line 必须大于等于 1")
        if end_line is not None and end_line < start:
            raise ValueError("end_line 不能小于 start_line")
        byte_cap = max(4, limit)
        chunks: list[bytes] = []
        collected = 0
        total_lines = 0
        last_line: int | None = None
        first_omitted: int | None = None
        truncated = False
        with path.open("rb") as stream:
            for lineno, raw_line in enumerate(stream, 1):
                total_lines = lineno
                if lineno < start or (end_line is not None and lineno > end_line) or truncated:
                    continue
                if collected + len(raw_line) > byte_cap:
                    truncated = True
                    if collected == 0:
                        clipped = trim_utf8_end(raw_line[:byte_cap]) or raw_line[:byte_cap]
                        chunks.append(clipped)
                        last_line = lineno
                        first_omitted = lineno + 1
                    else:
                        first_omitted = lineno
                    continue
                chunks.append(raw_line)
                collected += len(raw_line)
                last_line = lineno
        raw = b"".join(chunks)
        encoding_fallback = False
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", errors="replace")
            encoding_fallback = True
        if truncated and first_omitted is not None:
            next_line: int | None = first_omitted if first_omitted <= total_lines else None
        elif end_line is not None and total_lines > end_line:
            next_line = end_line + 1
        else:
            next_line = None
        result: JsonObject = {
            "path": relative,
            "content": text,
            "start_line": start,
            "end_line": last_line,
            "total_lines": total_lines,
            "total_bytes": total_bytes,
            "next_line": next_line,
            "truncated": truncated,
        }
        if encoding_fallback:
            result["encoding_fallback"] = True
        return result

    def read(self, relative: str, max_bytes: int = 50_000_000) -> bytes:
        _reject_protected_internal(relative)
        path = self.path(relative)
        resolved = _resolve_safe(path)
        if resolved != self.root and _is_protected_internal(resolved.relative_to(self.root).as_posix()):
            raise ValueError("长期记忆与技能快照内部目录受保护，请使用专用工具访问")
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError("只能读取普通文件，不能读取管道、设备或目录")
        with path.open("rb") as stream:
            content = stream.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise ValueError("文件超过本次读取上限")
        return content

    def read_media(self, relative: str, max_bytes: int = 100_000_000) -> JsonObject:
        """读取工作区媒体文件并返回与 qq__read_media 一致的标准媒体结构。"""
        content = self.read(relative, max_bytes=max_bytes)
        if not content:
            raise ValueError("媒体文件为空，无法读取")
        filename = PurePosixPath(relative).name or relative
        kind, mime_type = detect_media_info(filename, content)
        return {
            "path": relative,
            "media": [
                {
                    "type": kind,
                    "mime_type": mime_type,
                    "base64": base64.b64encode(content).decode("ascii"),
                    "name": filename,
                    "size": len(content),
                    "source": "workspace",
                }
            ],
        }

    def write(
        self, relative: str, content: bytes, *, overwrite: bool = False, append: bool = False
    ) -> None:
        _reject_protected_internal(relative)
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.path(relative)
        if path.is_symlink() and not overwrite and not append:
            raise FileExistsError(errno.EEXIST, "目标文件已存在", relative)
        target = _resolve_safe(path)
        if not target.is_relative_to(self.root) or target == self.root:
            raise ValueError("路径不能逃逸共享工作区")
        if _is_protected_internal(target.relative_to(self.root).as_posix()):
            raise ValueError("长期记忆与技能快照内部目录受保护，请使用专用工具写入")
        old_size = 0
        if target.exists():
            st = target.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("只能写入普通文件")
            old_size = st.st_size
        self.make_parents(relative)
        flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        flags |= os.O_APPEND if append else os.O_TRUNC if overwrite else os.O_EXCL
        fd = os.open(target, flags, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        delta = len(content) if append else len(content) - old_size
        self.adjust_usage(delta, target.relative_to(self.root).as_posix())

    def open_exclusive_binary(self, relative: str) -> BinaryIO:
        _reject_protected_internal(relative)
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.path(relative)
        if path.is_symlink():
            raise FileExistsError(errno.EEXIST, "目标文件已存在", relative)
        target = _resolve_safe(path)
        if not target.is_relative_to(self.root) or target == self.root:
            raise ValueError("路径不能逃逸共享工作区")
        if _is_protected_internal(target.relative_to(self.root).as_posix()):
            raise ValueError("长期记忆与技能快照内部目录受保护，请使用专用工具写入")
        self.make_parents(relative)
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(target, flags, 0o600)
        try:
            return os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise

    def edit_text(
        self,
        relative: str,
        old_string: str,
        new_string: str,
        *,
        replace_all: bool = False,
        max_bytes: int = 50_000_000,
    ) -> JsonObject:
        if not old_string:
            raise ValueError("old_string 不能为空")
        if old_string == new_string:
            raise ValueError("new_string 与 old_string 相同，未发生修改")
        raw = self.read(relative, max_bytes=max_bytes)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("目标文件不是有效的 UTF-8 文本，无法直接替换") from None
        occurrences = text.count(old_string)
        if occurrences == 0:
            raise ValueError("文件中未找到指定的 old_string，请核对原文与缩进")
        if occurrences > 1 and not replace_all:
            raise ValueError(
                f"old_string 在文件中出现了 {occurrences} 次；请提供更多上下文使其唯一，或设置 replace_all=true"
            )
        updated = (
            text.replace(old_string, new_string)
            if replace_all
            else text.replace(old_string, new_string, 1)
        )
        encoded = updated.encode("utf-8")
        if len(encoded) > max_bytes:
            raise ValueError("修改后的文件超过单次写入预算")
        self.write(relative, encoded, overwrite=True)
        return {
            "path": relative,
            "replacements": occurrences if replace_all else 1,
            "bytes": len(encoded),
        }

    def search(
        self,
        query: str = "",
        *,
        relative: str = "",
        glob_pattern: str = "*",
        regex: bool = False,
        case_sensitive: bool = False,
        include_hidden: bool = False,
        max_results: int = 100,
    ) -> JsonObject:
        _reject_protected_internal(relative)
        base = self.path(relative, allow_root=True)
        base_resolved = _resolve_safe(base)
        if base_resolved != self.root and _is_protected_internal(
            base_resolved.relative_to(self.root).as_posix()
        ):
            raise ValueError("长期记忆与技能快照内部目录受保护，请使用专用工具检索")
        if not base.exists() and base == self.root:
            return {
                "mode": "content" if query else "files",
                "matches": [],
                "total": 0,
                "omitted": 0,
                "truncated": False,
            }
        if not base.is_dir():
            raise ValueError("搜索起始目录不存在")
        cap = max(1, min(max_results, 500))
        pattern_text = glob_pattern.strip() or "*"
        compiled: re.Pattern[str] | None = None
        if query:
            flags = 0 if case_sensitive else re.IGNORECASE
            try:
                compiled = re.compile(query if regex else re.escape(query), flags)
            except re.error as exc:
                raise ValueError(f"正则表达式无效：{exc}") from None
            rg_result = self._search_with_rg(
                base,
                query,
                pattern_text=pattern_text,
                regex=regex,
                case_sensitive=case_sensitive,
                include_hidden=include_hidden,
                cap=cap,
            )
            if rg_result is not None:
                return rg_result
        return self._search_python(
            base,
            compiled,
            pattern_text=pattern_text,
            case_sensitive=case_sensitive,
            include_hidden=include_hidden,
            cap=cap,
        )

    def _search_with_rg(
        self,
        base: Path,
        query: str,
        *,
        pattern_text: str,
        regex: bool,
        case_sensitive: bool,
        include_hidden: bool,
        cap: int,
    ) -> JsonObject | None:
        rg_bin = shutil.which("rg")
        if not rg_bin or pattern_text.startswith("!"):
            return None
        cmd = [
            rg_bin,
            "--json",
            "--no-config",
            "--no-ignore",
            "--no-follow",
            "--max-filesize",
            str(MAX_SEARCH_FILE_BYTES),
            "--case-sensitive" if case_sensitive else "--ignore-case",
        ]
        if not regex:
            cmd.append("--fixed-strings")
        # 先附加用户 glob，再附加负向排除规则，确保受保护目录在 ripgrep 规则求值中始终优先排除。
        if pattern_text != "*":
            cmd.extend(["--glob" if case_sensitive else "--iglob", pattern_text])
        if include_hidden:
            cmd.append("--hidden")
            for protected_dir in sorted(_PROTECTED_INTERNAL_ROOTS):
                cmd.extend(["--glob", f"!{protected_dir}/**", "--glob", f"!**/{protected_dir}/**"])
        else:
            for skip_dir in sorted(SKIP_SEARCH_DIRS):
                cmd.extend(["--glob", f"!{skip_dir}/**", "--glob", f"!**/{skip_dir}/**"])
        cmd.extend(["--", query, "."])

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(base),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return None

        matches: list[JsonValue] = []
        truncated = False
        base_resolved = _resolve_safe(base)
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                try:
                    event = json.loads(raw_line)
                except ValueError:
                    continue
                if event.get("type") != "match":
                    continue
                if len(matches) >= cap:
                    truncated = True
                    proc.terminate()
                    break
                data = event.get("data")
                if not isinstance(data, dict):
                    continue
                rel_text = _rg_text(data.get("path")).replace("\\", "/").removeprefix("./")
                if not rel_text:
                    continue
                rel_root = (base_resolved / rel_text).relative_to(self.root).as_posix()
                if _is_protected_internal(rel_root):
                    continue
                lineno = data.get("line_number")
                line_text = _rg_text(data.get("lines")).rstrip("\r\n")
                matches.append(
                    {
                        "path": rel_root,
                        "line": lineno if isinstance(lineno, int) else 0,
                        "text": _clip_line(line_text),
                    }
                )
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            try:
                returncode = proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                returncode = proc.wait()

        if not truncated and returncode not in (0, 1):
            return None

        payload: JsonObject = {
            "mode": "content",
            "matches": matches,
            "total": len(matches),
            "omitted": 0,
            "truncated": truncated,
            "engine": "rg",
            "max_file_bytes": MAX_SEARCH_FILE_BYTES,
            "note": f"超过 {MAX_SEARCH_FILE_BYTES} 字节的文件已由 rg 自动跳过",
        }
        return JSON_OBJECT.validate_python(payload)

    def _matches_glob(
        self, fname: str, rel_base: str, pattern_text: str, *, case_sensitive: bool
    ) -> bool:
        if "/" in pattern_text:
            return PurePosixPath(rel_base).full_match(pattern_text)
        return fnmatch.fnmatchcase(
            fname if case_sensitive else fname.casefold(),
            pattern_text if case_sensitive else pattern_text.casefold(),
        )

    def _iter_search_files(
        self,
        base_resolved: Path,
        *,
        pattern_text: str,
        case_sensitive: bool,
        include_hidden: bool,
    ):
        for dirpath, dirnames, filenames in os.walk(base_resolved, topdown=True, followlinks=False):
            current_dir = Path(dirpath)
            dirnames[:] = [
                dname
                for dname in sorted(dirnames)
                if not (current_dir / dname).is_symlink()
                and dname not in _PROTECTED_INTERNAL_ROOTS
                and (include_hidden or (not dname.startswith(".") and dname not in SKIP_SEARCH_DIRS))
            ]
            for fname in sorted(filenames):
                if not include_hidden and fname.startswith("."):
                    continue
                fpath = current_dir / fname
                try:
                    st = fpath.lstat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                rel_base = fpath.relative_to(base_resolved).as_posix()
                if self._matches_glob(fname, rel_base, pattern_text, case_sensitive=case_sensitive):
                    yield fpath, st, fpath.relative_to(self.root).as_posix()

    def _search_python(
        self,
        base: Path,
        compiled: re.Pattern[str] | None,
        *,
        pattern_text: str,
        case_sensitive: bool,
        include_hidden: bool,
        cap: int,
    ) -> JsonObject:
        file_candidates: list[tuple[float, str, int]] = []
        content_matches: list[JsonValue] = []
        skipped_large_count = 0
        skipped_large_samples: list[str] = []
        truncated = False

        for fpath, st, rel_root in self._iter_search_files(
            _resolve_safe(base),
            pattern_text=pattern_text,
            case_sensitive=case_sensitive,
            include_hidden=include_hidden,
        ):
            if compiled is None:
                file_candidates.append((st.st_mtime, rel_root, st.st_size))
                continue
            if st.st_size > MAX_SEARCH_FILE_BYTES:
                skipped_large_count += 1
                if len(skipped_large_samples) < _MAX_SKIPPED_SAMPLES:
                    skipped_large_samples.append(rel_root)
                continue
            try:
                with fpath.open("rb") as stream:
                    sample = stream.read(8192)
                    if b"\x00" in sample:
                        continue
                    raw = sample + stream.read(MAX_SEARCH_FILE_BYTES - len(sample))
            except OSError:
                continue
            for lineno, line in enumerate(
                raw.decode("utf-8", errors="replace").splitlines(), 1
            ):
                if compiled.search(line):
                    if len(content_matches) >= cap:
                        truncated = True
                        break
                    content_matches.append(
                        {"path": rel_root, "line": lineno, "text": _clip_line(line)}
                    )
            if truncated:
                break

        if compiled is None:
            file_candidates.sort(key=lambda item: (-item[0], item[1]))
            total_files = len(file_candidates)
            kept = [
                {"path": rel, "size": size, "mtime": round(mtime, 3)}
                for mtime, rel, size in file_candidates[:cap]
            ]
            return JSON_OBJECT.validate_python(
                {
                    "mode": "files",
                    "matches": kept,
                    "total": total_files,
                    "omitted": max(0, total_files - len(kept)),
                    "truncated": total_files > cap,
                }
            )
        payload: JsonObject = {
            "mode": "content",
            "matches": content_matches,
            "total": len(content_matches),
            "omitted": 0,
            "truncated": truncated,
        }
        if skipped_large_count > 0:
            payload["skipped_large_files"] = skipped_large_count
            payload["skipped_large_samples"] = [s for s in skipped_large_samples]
            payload["note"] = (
                f"已跳过 {skipped_large_count} 个超过 {MAX_SEARCH_FILE_BYTES} 字节的超大文件"
            )
        return JSON_OBJECT.validate_python(payload)

    def delete(self, relative: str, *, recursive: bool = False) -> JsonObject:
        _reject_protected_internal(relative)
        normalized = PurePosixPath(relative).as_posix()
        if normalized in RESERVED_ROOTS:
            raise ValueError("不能删除系统保留的基础目录本身")
        target = self.path(relative, allow_root=False, allow_leaf_symlink=True)
        if target.is_symlink():
            target.unlink()
            return {"removed": normalized}
        resolved = _resolve_safe(target)
        rel_resolved = resolved.relative_to(self.root).as_posix() if resolved != self.root else ""
        if resolved == self.root or rel_resolved in RESERVED_ROOTS:
            raise ValueError("不能删除系统保留的基础目录本身")
        if _is_protected_internal(rel_resolved):
            raise ValueError("长期记忆与技能快照内部目录受保护，请使用专用工具删除")
        if not target.exists():
            raise FileNotFoundError(errno.ENOENT, "文件或目录不存在", relative)
        if target.is_dir():
            if not recursive and any(target.iterdir()):
                raise ValueError("目录非空；如需连同内部文件删除请设置 recursive=true")
            _remove_tree(target)
            self.invalidate_usage()
        else:
            old_size = target.lstat().st_size
            target.unlink()
            self.adjust_usage(-old_size, resolved.relative_to(self.root).as_posix())
        return {"removed": normalized}

    def make_parents(self, relative: str) -> None:
        destination = _resolve_safe(self.path(relative))
        parent = self.root
        for component in destination.parent.relative_to(self.root).parts:
            parent = parent / component
            if not parent.exists():
                parent.mkdir(mode=0o700)

    def create_exec_tmp(self, execution_id: str) -> Path:
        self.prepare_dirs()
        target = self.path(f".tmp/exec-{execution_id}")
        target.mkdir(mode=0o700, exist_ok=True)
        return target

    def ensure_subagent_scratch(self, subagent_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_-]", "", subagent_id.strip())[:64]
        if not safe:
            raise ValueError("无效的子代理标识")
        self.prepare_dirs()
        target = self.path(f".scratch/{safe}")
        target.mkdir(mode=0o700, exist_ok=True)
        return target

    def remove_exec_tmp(self, execution_id: str) -> None:
        try:
            target = self.path(f".tmp/exec-{execution_id}", allow_leaf_symlink=True)
        except ValueError:
            return
        if target.is_symlink():
            target.unlink(missing_ok=True)
        elif target.exists():
            shutil.rmtree(target, ignore_errors=True)

    def prune_outputs(self, max_files: int = MAX_OUTPUT_FILES) -> None:
        outputs_dir = self.root / ".outputs"
        if not outputs_dir.is_dir() or outputs_dir.is_symlink():
            return
        entries: list[tuple[float, int, Path]] = []
        for item in outputs_dir.iterdir():
            try:
                st = item.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                entries.append((st.st_mtime, st.st_size, item))
        if len(entries) <= max_files:
            return
        entries.sort(key=lambda item: item[0])
        freed = 0
        for _, size, old_path in entries[: len(entries) - max_files]:
            try:
                old_path.unlink()
                freed += size
            except FileNotFoundError:
                pass
        if freed:
            self.adjust_usage(-freed, ".outputs")

    def cleanup(self, mode: str, paths: list[str]) -> list[str]:
        self.root.mkdir(parents=True, exist_ok=True)
        if mode == "temp":
            targets = [".tmp", ".scratch", ".outputs"]
        elif mode == "cache":
            targets = [".cache"]
        elif mode == "all":
            targets = [p.name for p in self.root.iterdir() if p.name not in _CLEANUP_ALL_EXEMPT]
        elif mode == "selected":
            for path_item in paths:
                _reject_protected_internal(path_item)
            targets = paths
        else:
            raise ValueError("未知清理范围")
        checked = [(name, self.path(name, allow_leaf_symlink=True)) for name in targets]
        if mode == "selected":
            for _name, path in checked:
                if path.is_symlink():
                    continue
                resolved = _resolve_safe(path)
                rel_resolved = (
                    resolved.relative_to(self.root).as_posix() if resolved != self.root else ""
                )
                if resolved == self.root or _is_protected_internal(rel_resolved):
                    raise ValueError("长期记忆与技能快照内部目录受保护，不能通过工作区清理删除")
        removed: list[str] = []
        for name, path in checked:
            if path.is_symlink():
                path.unlink()
                removed.append(name)
                continue
            if not path.exists():
                continue
            _remove_tree(path)
            removed.append(name)
        if mode in ("temp", "cache"):
            self.prepare_dirs()
        self.invalidate_usage()
        return removed

    def prepare_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for relative in _AUTO_PREPARE_ROOTS:
            path = self.path(relative)
            path.mkdir(mode=0o700, exist_ok=True)

    def prepare(self, *, clean_stale_exec_tmp: bool = False) -> None:
        self.prepare_dirs()
        if clean_stale_exec_tmp:
            tmp_root = self.path(".tmp")
            for child in tmp_root.iterdir():
                if child.name.startswith("exec-"):
                    if child.is_symlink():
                        child.unlink(missing_ok=True)
                    elif child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
            self.invalidate_usage()
