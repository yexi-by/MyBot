"""按群聊与私聊严格隔离的长期记忆（Markdown 真相源 + SQLite FTS5）与本地历史消息归档检索。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .configuration import ConflictError, checksum
from .contracts import (
    ConversationScope,
    JsonObject,
    JsonValue,
    Message,
    Model,
    ToolContext,
    ToolDefinition,
    ToolResult,
    model_binding,
)
from .napcat.arguments import BEIJING, parse_history_time
from .settings import MyBotSettings

logger = logging.getLogger(__name__)

CATEGORY_LABELS = {"memory": "长期记忆"}
MemoryCategory = Literal["fact", "preference", "event", "project", "person", "general"]
ScopeKind = Literal["group", "private"]

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
_SAFE_PEER_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TERM_SPLIT_RE = re.compile(r"[\s,，、;；]+")
_SLUG_INVALID_RE = re.compile(r"[^A-Za-z0-9_-]+")
_VALID_CATEGORIES: frozenset[str] = frozenset(
    {"fact", "preference", "event", "project", "person", "general"}
)
_PRUNE_INTERVAL_WRITES = 200
_MAX_SNIPPET_CHARS = 220


class MemoryUnavailable(RuntimeError):
    """长期记忆存储目录不可用或未启用。"""


@dataclass(frozen=True)
class MemoryEntry:
    id: str
    scope_kind: ScopeKind
    peer_id: str
    title: str
    category: MemoryCategory
    tags: tuple[str, ...]
    body: str
    created_at: float
    updated_at: float
    created_iso: str
    updated_iso: str
    source_message_ids: tuple[str, ...]
    author: str
    sha: str = ""
    raw: str = ""

    def summary(self, *, snippet: str = "") -> JsonObject:
        item: JsonObject = {
            "id": self.id,
            "scope_kind": self.scope_kind,
            "peer_id": self.peer_id,
            "title": self.title,
            "category": self.category,
            "tags": [t for t in self.tags],
            "created_at": self.created_iso,
            "updated_at": self.updated_iso,
            "updated_ts": round(self.updated_at, 3),
            "source_message_ids": [mid for mid in self.source_message_ids],
            "author": self.author,
        }
        if snippet:
            item["snippet"] = snippet
        return item

    def full(self) -> JsonObject:
        return {
            **self.summary(),
            "content": self.body,
            "sha": self.sha,
        }


def _now_iso(ts: float | None = None) -> tuple[float, str]:
    stamp = time.time() if ts is None else ts
    return stamp, datetime.fromtimestamp(stamp, BEIJING).isoformat(timespec="seconds")


def _parse_iso_ts(raw: str, fallback: float) -> float:
    text = raw.strip()
    if not text:
        return fallback
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return fallback
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BEIJING)
    return parsed.timestamp()


def _validate_scope_parts(scope_kind: str, peer_id: str) -> tuple[ScopeKind, str]:
    if scope_kind not in ("group", "private"):
        raise ValueError("scope_kind 必须为 group 或 private")
    cleaned_peer = peer_id.strip()
    if not cleaned_peer or not _SAFE_PEER_RE.fullmatch(cleaned_peer):
        raise ValueError("无效的会话标识（仅允许字母、数字、下划线与连字符）")
    return ("group" if scope_kind == "group" else "private"), cleaned_peer


def _validate_entry_id(entry_id: str) -> str:
    cleaned = entry_id.strip()
    if not cleaned or not _SAFE_ID_RE.fullmatch(cleaned):
        raise ValueError("记忆 ID 仅允许字母、数字开头，且只能包含字母、数字、下划线与连字符（1–80 字符）")
    return cleaned


def _slugify_id(title: str) -> str:
    ascii_part = _SLUG_INVALID_RE.sub("-", title.strip().lower()).strip("-_")
    if ascii_part and _SAFE_ID_RE.fullmatch(ascii_part[:48]):
        return f"{ascii_part[:40]}-{uuid.uuid4().hex[:6]}"
    return f"mem_{uuid.uuid4().hex[:10]}"


def _clean_str_list(values: Sequence[str], *, limit: int = 30, max_item_len: int = 64) -> tuple[str, ...]:
    out: list[str] = []
    for raw in values:
        item = raw.strip()[:max_item_len]
        if item and item not in out:
            out.append(item)
            if len(out) >= limit:
                break
    return tuple(out)


def _normalize_category(value: str | None) -> MemoryCategory:
    cleaned = (value or "general").strip().lower()
    if cleaned in _VALID_CATEGORIES:
        return cleaned  # type: ignore[return-value]
    return "general"


def _parse_fm_value(raw: str) -> object:
    text = raw.strip()
    if not text:
        return ""
    if text.startswith(("[", '"', "{")):
        try:
            return json.loads(text)
        except ValueError:
            pass
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def render_memory_markdown(
    *,
    entry_id: str,
    title: str,
    category: MemoryCategory,
    tags: Sequence[str],
    created_iso: str,
    updated_iso: str,
    source_message_ids: Sequence[str],
    author: str,
    body: str,
) -> str:
    header_lines = [
        "---",
        f"id: {json.dumps(entry_id, ensure_ascii=False)}",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"category: {json.dumps(category, ensure_ascii=False)}",
        f"tags: {json.dumps(list(tags), ensure_ascii=False)}",
        f"created_at: {json.dumps(created_iso, ensure_ascii=False)}",
        f"updated_at: {json.dumps(updated_iso, ensure_ascii=False)}",
        f"source_message_ids: {json.dumps(list(source_message_ids), ensure_ascii=False)}",
        f"author: {json.dumps(author, ensure_ascii=False)}",
        "---",
        "",
    ]
    cleaned_body = body.replace("\r\n", "\n").strip("\n")
    return "\n".join(header_lines) + (cleaned_body + "\n" if cleaned_body else "")


def parse_memory_markdown(
    content: str,
    *,
    scope_kind: ScopeKind,
    peer_id: str,
    fallback_id: str,
    mtime: float,
    sha: str = "",
) -> MemoryEntry:
    normalized = content.lstrip("\ufeff").replace("\r\n", "\n")
    meta: dict[str, object] = {}
    body = normalized
    if normalized.startswith("---\n"):
        lines = normalized.splitlines(keepends=True)
        end_idx: int | None = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            for line in lines[1:end_idx]:
                if ":" not in line or line.lstrip().startswith("#"):
                    continue
                k, _, v = line.partition(":")
                key = k.strip().lower()
                if key:
                    meta[key] = _parse_fm_value(v)
            body = "".join(lines[end_idx + 1 :]).lstrip("\n")

    raw_id = str(meta.get("id") or fallback_id).strip()
    entry_id = raw_id if _SAFE_ID_RE.fullmatch(raw_id) else fallback_id
    title = str(meta.get("title") or "").strip()
    if not title:
        for ln in body.splitlines():
            clean = ln.strip().lstrip("#").strip()
            if clean:
                title = clean[:120]
                break
    if not title:
        title = entry_id

    category = _normalize_category(str(meta.get("category") or "general"))

    raw_tags = meta.get("tags")
    if isinstance(raw_tags, list):
        tags = _clean_str_list([str(t) for t in raw_tags])
    elif isinstance(raw_tags, str) and raw_tags.strip():
        stripped_tags = raw_tags.strip()
        if stripped_tags.startswith("[") and stripped_tags.endswith("]"):
            stripped_tags = stripped_tags[1:-1]
        tags = _clean_str_list([p.strip("\"'") for p in _TERM_SPLIT_RE.split(stripped_tags) if p.strip("\"'")])
    else:
        tags = ()

    raw_mids = meta.get("source_message_ids")
    if isinstance(raw_mids, list):
        source_mids = _clean_str_list([str(m) for m in raw_mids], limit=50, max_item_len=128)
    elif isinstance(raw_mids, str) and raw_mids.strip():
        stripped_mids = raw_mids.strip()
        if stripped_mids.startswith("[") and stripped_mids.endswith("]"):
            stripped_mids = stripped_mids[1:-1]
        source_mids = _clean_str_list(
            [p.strip("\"'") for p in _TERM_SPLIT_RE.split(stripped_mids) if p.strip("\"'")],
            limit=50,
            max_item_len=128,
        )
    else:
        source_mids = ()

    default_ts, default_iso = _now_iso(mtime)
    created_iso = str(meta.get("created_at") or "").strip() or default_iso
    updated_iso = str(meta.get("updated_at") or "").strip() or created_iso
    created_at = _parse_iso_ts(created_iso, default_ts)
    updated_at = _parse_iso_ts(updated_iso, created_at)
    author = str(meta.get("author") or "main").strip()[:64] or "main"

    return MemoryEntry(
        id=entry_id,
        scope_kind=scope_kind,
        peer_id=peer_id,
        title=title[:160],
        category=category,
        tags=tags,
        body=body.strip("\n"),
        created_at=created_at,
        updated_at=updated_at,
        created_iso=created_iso,
        updated_iso=updated_iso,
        source_message_ids=source_mids,
        author=author,
        sha=sha,
        raw=normalized,
    )


def _atomic_write_text(path: Path, text: str) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = text.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".mem-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return raw


def _split_terms(query: str) -> list[str]:
    return [part for part in _TERM_SPLIT_RE.split(query.strip()) if part]


def _fts_query(terms: Sequence[str]) -> str:
    return " ".join('"' + term.replace('"', '""') + '"' for term in terms)


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _db_footprint_bytes(db_path: Path) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = db_path if not suffix else db_path.with_name(db_path.name + suffix)
        try:
            if candidate.is_file():
                total += candidate.stat().st_size
        except OSError:
            continue
    return total


def _make_snippet(text: str, terms: Sequence[str], limit: int = _MAX_SNIPPET_CHARS) -> str:
    compact = " ".join(text.split())
    if not compact:
        return ""
    if not terms or len(compact) <= limit:
        return compact if len(compact) <= limit else compact[:limit] + "…"
    lower = compact.casefold()
    pos = -1
    for term in terms:
        idx = lower.find(term.casefold())
        if idx != -1 and (pos == -1 or idx < pos):
            pos = idx
    if pos == -1:
        return compact[:limit] + "…"
    half = limit // 2
    start = max(0, pos - half // 2)
    end = min(len(compact), start + limit)
    if end - start < limit and start > 0:
        start = max(0, end - limit)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(compact) else ""
    return f"{prefix}{compact[start:end]}{suffix}"


def _extract_message_summary(message: Message) -> tuple[str, str, str]:
    """提取纯文本、首个引用消息 ID 与轻量媒体类型摘要（绝不存储 base64 大载荷）。"""
    text_parts: list[str] = []
    media_parts: list[str] = []
    reply_to_id = ""
    for seg in message.segments:
        seg_type = str(seg.get("type") or "")
        data = seg.get("data")
        seg_data = data if isinstance(data, dict) else {}
        if seg_type == "text":
            txt = str(seg_data.get("text") or "")
            if txt:
                text_parts.append(txt)
        elif seg_type == "at":
            qq = str(seg_data.get("qq") or "")
            name = str(seg_data.get("name") or "")
            if qq == "all":
                text_parts.append("@全体成员")
            elif name or qq:
                text_parts.append(f"@{name or qq}")
        elif seg_type == "reply":
            rid = str(seg_data.get("id") or seg_data.get("message_id") or "").strip()
            if rid and not reply_to_id:
                reply_to_id = rid
        elif seg_type == "image":
            summary = str(seg_data.get("summary") or "").strip()
            media_parts.append(f"[图片:{summary[:40]}]" if summary else "[图片]")
        elif seg_type == "mface":
            summary = str(seg_data.get("summary") or "").strip()
            media_parts.append(f"[商城表情:{summary[:40]}]" if summary else "[商城表情]")
        elif seg_type == "record":
            media_parts.append("[语音]")
        elif seg_type == "video":
            media_parts.append("[视频]")
        elif seg_type == "file":
            fname = str(seg_data.get("name") or seg_data.get("file") or "").strip()
            # 防止把 base64:// 或超长 URL 写进摘要。
            if fname.startswith(("base64://", "data:", "http://", "https://")):
                fname = ""
            media_parts.append(f"[文件:{fname[:80]}]" if fname else "[文件]")
        elif seg_type == "forward":
            media_parts.append("[合并转发]")
        elif seg_type in ("json", "xml"):
            media_parts.append("[卡片]")
        elif seg_type == "face":
            media_parts.append("[表情]")
        elif seg_type == "markdown":
            content = str(seg_data.get("content") or "").strip()
            if content:
                text_parts.append(content[:500])
    plain_text = " ".join(p.strip() for p in text_parts if p.strip()).strip()
    media_summary = " ".join(media_parts[:16])
    return plain_text, reply_to_id, media_summary


def _format_beijing(ts: int) -> str:
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, BEIJING).strftime("%Y-%m-%d %H:%M:%S")


class MemoryService:
    """群聊/私聊隔离长期记忆与本地历史消息归档核心服务。"""

    def __init__(
        self,
        get_settings: Callable[[], MyBotSettings],
        *,
        workspace_root_fn: Callable[[], Path | None] | None = None,
        config_root: Path | None = None,
    ) -> None:
        self.get_settings = get_settings
        self.workspace_root_fn = workspace_root_fn
        self.config_root = config_root.resolve() if config_root is not None else None
        self._lock = threading.RLock()
        self._writes_since_prune = 0
        self._use_trigram = True

    def is_available(self) -> tuple[bool, str]:
        settings = self.get_settings()
        if not settings.memory.enabled:
            return False, "尚未启用长期记忆功能"
        if not settings.memory.root.strip() and not settings.workspace.enabled:
            return False, "尚未启用共享工作区且未配置独立记忆目录（memory.root）"
        try:
            self.root()
        except MemoryUnavailable as exc:
            return False, str(exc)
        return True, ""

    def root(self) -> Path:
        settings = self.get_settings()
        if not settings.memory.enabled:
            raise MemoryUnavailable("长期记忆功能未启用")
        raw_root = settings.memory.root.strip()
        if raw_root:
            candidate = Path(raw_root)
            if not candidate.is_absolute() and self.config_root is not None:
                candidate = self.config_root.parent / candidate
            resolved = candidate.resolve()
        else:
            if not settings.workspace.enabled:
                raise MemoryUnavailable("尚未启用共享工作区且未配置独立记忆目录（memory.root）")
            ws_root = self.workspace_root_fn() if self.workspace_root_fn is not None else None
            if ws_root is None:
                candidate = Path(settings.workspace.root.strip() or "./workspace")
                if not candidate.is_absolute() and self.config_root is not None:
                    candidate = self.config_root.parent / candidate
                ws_root = candidate.resolve()
            resolved = (ws_root / ".memory").resolve()
        if self.config_root is not None and (
            resolved == self.config_root
            or resolved.is_relative_to(self.config_root)
            or self.config_root.is_relative_to(resolved)
        ):
            raise MemoryUnavailable("记忆目录不能与配置目录重叠或互相包含")
        return resolved

    def _scope_dir(self, root: Path, scope_kind: ScopeKind, peer_id: str) -> Path:
        base = root / "scopes" / scope_kind
        target = base / peer_id
        for probe in (root, root / "scopes", base, target):
            if probe.is_symlink():
                raise ValueError("记忆目录路径不允许包含符号链接")
        resolved = target.resolve()
        if not resolved.is_relative_to(root.resolve()):
            raise ValueError("记忆路径越界")
        return target

    def _entry_path(self, root: Path, scope_kind: ScopeKind, peer_id: str, entry_id: str) -> Path:
        scope_dir = self._scope_dir(root, scope_kind, peer_id)
        file_path = scope_dir / f"{entry_id}.md"
        if file_path.is_symlink():
            raise ValueError("记忆文件不允许使用符号链接")
        if not file_path.resolve().is_relative_to(scope_dir.resolve()):
            raise ValueError("记忆文件路径越界")
        return file_path

    def _db_path(self, root: Path) -> Path:
        return root / "index.sqlite3"

    @contextmanager
    def _connect(self, *, ensure_indexed: bool = True) -> Iterator[sqlite3.Connection]:
        root = self.root()
        root.mkdir(parents=True, exist_ok=True)
        db_path = self._db_path(root)
        is_new_db = not db_path.exists()
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            self._ensure_schema(conn)
            if ensure_indexed and (is_new_db or self._needs_memory_rebuild(conn, root)):
                self._rebuild_memory_index_locked(conn, root)
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS memory_entries (
                scope_kind TEXT NOT NULL,
                peer_id TEXT NOT NULL,
                id TEXT NOT NULL,
                title TEXT NOT NULL,
                category TEXT NOT NULL,
                tags_json TEXT NOT NULL,
                body TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                created_iso TEXT NOT NULL,
                updated_iso TEXT NOT NULL,
                source_message_ids_json TEXT NOT NULL,
                author TEXT NOT NULL,
                PRIMARY KEY (scope_kind, peer_id, id)
            );
            CREATE INDEX IF NOT EXISTS idx_memory_scope_updated
                ON memory_entries (scope_kind, peer_id, updated_at DESC);
            CREATE TABLE IF NOT EXISTS message_archive (
                bot_id TEXT NOT NULL,
                scope_kind TEXT NOT NULL,
                peer_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                sender_id TEXT NOT NULL,
                sender_name TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                plain_text TEXT NOT NULL,
                reply_to_id TEXT NOT NULL,
                media_summary TEXT NOT NULL,
                PRIMARY KEY (bot_id, scope_kind, peer_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_archive_scope_time
                ON message_archive (bot_id, scope_kind, peer_id, timestamp DESC);
            CREATE INDEX IF NOT EXISTS idx_archive_scope_sender_time
                ON message_archive (bot_id, scope_kind, peer_id, sender_id, timestamp DESC);
            """
        )
        try:
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    scope_kind UNINDEXED,
                    peer_id UNINDEXED,
                    entry_id UNINDEXED,
                    title,
                    tags,
                    body,
                    tokenize='trigram'
                )
                """
            )
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS message_archive_fts USING fts5(
                    bot_id UNINDEXED,
                    scope_kind UNINDEXED,
                    peer_id UNINDEXED,
                    message_id UNINDEXED,
                    sender_name,
                    plain_text,
                    media_summary,
                    tokenize='trigram'
                )
                """
            )
            self._use_trigram = True
        except sqlite3.OperationalError:
            self._use_trigram = False
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    scope_kind UNINDEXED,
                    peer_id UNINDEXED,
                    entry_id UNINDEXED,
                    title,
                    tags,
                    body
                )
                """
            )
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS message_archive_fts USING fts5(
                    bot_id UNINDEXED,
                    scope_kind UNINDEXED,
                    peer_id UNINDEXED,
                    message_id UNINDEXED,
                    sender_name,
                    plain_text,
                    media_summary
                )
                """
            )

    def _needs_memory_rebuild(self, conn: sqlite3.Connection, root: Path) -> bool:
        row = conn.execute("SELECT value FROM meta WHERE key = 'memory_indexed'").fetchone()
        if row is not None and row["value"] == "1":
            return False
        scopes_dir = root / "scopes"
        return scopes_dir.is_dir()

    def _upsert_memory_row(self, conn: sqlite3.Connection, entry: MemoryEntry) -> None:
        conn.execute(
            """
            INSERT INTO memory_entries (
                scope_kind, peer_id, id, title, category, tags_json, body,
                created_at, updated_at, created_iso, updated_iso, source_message_ids_json, author
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope_kind, peer_id, id) DO UPDATE SET
                title=excluded.title,
                category=excluded.category,
                tags_json=excluded.tags_json,
                body=excluded.body,
                created_at=excluded.created_at,
                updated_at=excluded.updated_at,
                created_iso=excluded.created_iso,
                updated_iso=excluded.updated_iso,
                source_message_ids_json=excluded.source_message_ids_json,
                author=excluded.author
            """,
            (
                entry.scope_kind,
                entry.peer_id,
                entry.id,
                entry.title,
                entry.category,
                json.dumps(list(entry.tags), ensure_ascii=False),
                entry.body,
                entry.created_at,
                entry.updated_at,
                entry.created_iso,
                entry.updated_iso,
                json.dumps(list(entry.source_message_ids), ensure_ascii=False),
                entry.author,
            ),
        )
        conn.execute(
            "DELETE FROM memory_fts WHERE scope_kind = ? AND peer_id = ? AND entry_id = ?",
            (entry.scope_kind, entry.peer_id, entry.id),
        )
        conn.execute(
            """
            INSERT INTO memory_fts (scope_kind, peer_id, entry_id, title, tags, body)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                entry.scope_kind,
                entry.peer_id,
                entry.id,
                entry.title,
                " ".join(entry.tags),
                entry.body,
            ),
        )

    def _delete_memory_row(
        self, conn: sqlite3.Connection, scope_kind: ScopeKind, peer_id: str, entry_id: str
    ) -> None:
        conn.execute(
            "DELETE FROM memory_entries WHERE scope_kind = ? AND peer_id = ? AND id = ?",
            (scope_kind, peer_id, entry_id),
        )
        conn.execute(
            "DELETE FROM memory_fts WHERE scope_kind = ? AND peer_id = ? AND entry_id = ?",
            (scope_kind, peer_id, entry_id),
        )

    def _rebuild_memory_index_locked(self, conn: sqlite3.Connection, root: Path) -> int:
        conn.execute("DELETE FROM memory_entries")
        conn.execute("DELETE FROM memory_fts")
        count = 0
        scopes_dir = root / "scopes"
        if scopes_dir.is_dir() and not scopes_dir.is_symlink():
            for kind_name in ("group", "private"):
                kind_dir = scopes_dir / kind_name
                if not kind_dir.is_dir() or kind_dir.is_symlink():
                    continue
                sk: ScopeKind = "group" if kind_name == "group" else "private"
                for peer_dir in sorted(kind_dir.iterdir(), key=lambda p: p.name):
                    if not peer_dir.is_dir() or peer_dir.is_symlink():
                        continue
                    if not _SAFE_PEER_RE.fullmatch(peer_dir.name):
                        continue
                    for md_file in sorted(peer_dir.iterdir(), key=lambda p: p.name):
                        if (
                            not md_file.is_file()
                            or md_file.is_symlink()
                            or md_file.suffix.lower() != ".md"
                        ):
                            continue
                        if not _SAFE_ID_RE.fullmatch(md_file.stem):
                            continue
                        try:
                            raw = md_file.read_bytes()
                            st = md_file.stat()
                            entry = parse_memory_markdown(
                                raw.decode("utf-8-sig"),
                                scope_kind=sk,
                                peer_id=peer_dir.name,
                                fallback_id=md_file.stem,
                                mtime=st.st_mtime,
                                sha=checksum(raw),
                            )
                        except (OSError, UnicodeError, ValueError) as exc:
                            logger.warning(
                                "memory_rebuild_skipped path=%s error=%s",
                                md_file.name,
                                type(exc).__name__,
                            )
                            continue
                        self._upsert_memory_row(conn, entry)
                        count += 1
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('memory_indexed', '1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'"
        )
        return count

    def rebuild_memory_index(self) -> int:
        with self._lock, self._connect(ensure_indexed=False) as conn:
            return self._rebuild_memory_index_locked(conn, self.root())

    def _read_disk_entry(
        self, root: Path, scope_kind: ScopeKind, peer_id: str, entry_id: str
    ) -> MemoryEntry | None:
        path = self._entry_path(root, scope_kind, peer_id, entry_id)
        if not path.is_file():
            return None
        raw = path.read_bytes()
        st = path.stat()
        return parse_memory_markdown(
            raw.decode("utf-8-sig"),
            scope_kind=scope_kind,
            peer_id=peer_id,
            fallback_id=entry_id,
            mtime=st.st_mtime,
            sha=checksum(raw),
        )

    def _row_to_entry(self, row: sqlite3.Row) -> MemoryEntry:
        try:
            tags_raw = json.loads(str(row["tags_json"]))
            tags = tuple(str(t) for t in tags_raw) if isinstance(tags_raw, list) else ()
        except ValueError:
            tags = ()
        try:
            mids_raw = json.loads(str(row["source_message_ids_json"]))
            mids = tuple(str(m) for m in mids_raw) if isinstance(mids_raw, list) else ()
        except ValueError:
            mids = ()
        sk: ScopeKind = "group" if str(row["scope_kind"]) == "group" else "private"
        return MemoryEntry(
            id=str(row["id"]),
            scope_kind=sk,
            peer_id=str(row["peer_id"]),
            title=str(row["title"]),
            category=_normalize_category(str(row["category"])),
            tags=tags,
            body=str(row["body"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            created_iso=str(row["created_iso"]),
            updated_iso=str(row["updated_iso"]),
            source_message_ids=mids,
            author=str(row["author"]),
        )

    def search_memories(
        self,
        scope_kind: str,
        peer_id: str,
        *,
        query: str = "",
        category: str | None = None,
        tags: Sequence[str] = (),
        start_time: str | None = None,
        end_time: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> JsonObject:
        sk, pid = _validate_scope_parts(scope_kind, peer_id)
        safe_limit = max(1, min(limit, 100))
        safe_offset = max(0, offset)
        terms = _split_terms(query)
        req_tags = [t.strip().casefold() for t in tags if t.strip()]
        cat_filter: MemoryCategory | None = None
        if category and category.strip():
            cleaned_cat = category.strip().lower()
            if cleaned_cat not in _VALID_CATEGORIES:
                raise ValueError(
                    f"无效的记忆分类：{category}（支持 fact / preference / event / project / person / general）"
                )
            cat_filter = cleaned_cat  # type: ignore[assignment]
        start_ts = parse_history_time(start_time, is_end=False) if start_time else None
        end_ts = parse_history_time(end_time, is_end=True) if end_time else None

        with self._lock, self._connect() as conn:
            use_fts = bool(terms) and (
                (self._use_trigram and all(len(t) >= 3 for t in terms))
                or (not self._use_trigram and all(t.isascii() and len(t) >= 2 for t in terms))
            )
            rows: list[sqlite3.Row] = []
            if use_fts:
                where = ["f.scope_kind = ?", "f.peer_id = ?", "memory_fts MATCH ?"]
                params: list[object] = [sk, pid, _fts_query(terms)]
                if cat_filter:
                    where.append("e.category = ?")
                    params.append(cat_filter)
                if start_ts is not None:
                    where.append("e.updated_at >= ?")
                    params.append(start_ts)
                if end_ts is not None:
                    where.append("e.updated_at <= ?")
                    params.append(end_ts)
                sql = (
                    "SELECT e.* FROM memory_fts f "
                    "JOIN memory_entries e "
                    "  ON e.scope_kind = f.scope_kind AND e.peer_id = f.peer_id AND e.id = f.entry_id "
                    f"WHERE {' AND '.join(where)} "
                    "ORDER BY bm25(memory_fts, 0.0, 0.0, 0.0, 3.0, 2.0, 1.0), e.updated_at DESC"
                )
                try:
                    rows = list(conn.execute(sql, params).fetchall())
                except sqlite3.OperationalError:
                    rows = []
            if not use_fts or (terms and not rows):
                where = ["scope_kind = ?", "peer_id = ?"]
                params = [sk, pid]
                if cat_filter:
                    where.append("category = ?")
                    params.append(cat_filter)
                if start_ts is not None:
                    where.append("updated_at >= ?")
                    params.append(start_ts)
                if end_ts is not None:
                    where.append("updated_at <= ?")
                    params.append(end_ts)
                for term in terms:
                    like = f"%{_escape_like(term.casefold())}%"
                    where.append(
                        "(LOWER(title) LIKE ? ESCAPE '\\' "
                        "OR LOWER(tags_json) LIKE ? ESCAPE '\\' "
                        "OR LOWER(body) LIKE ? ESCAPE '\\')"
                    )
                    params.extend([like, like, like])
                sql = (
                    f"SELECT * FROM memory_entries WHERE {' AND '.join(where)} "
                    "ORDER BY updated_at DESC"
                )
                rows = list(conn.execute(sql, params).fetchall())

        entries = [self._row_to_entry(r) for r in rows]
        if req_tags:
            entries = [
                e
                for e in entries
                if all(
                    any(req in t.casefold() for t in e.tags) for req in req_tags
                )
            ]
        if terms and not use_fts:
            def _rank(entry: MemoryEntry) -> tuple[int, float]:
                score = 0
                lt = entry.title.casefold()
                ltags = " ".join(entry.tags).casefold()
                for t in terms:
                    tl = t.casefold()
                    if tl in lt:
                        score += 10
                    if tl in ltags:
                        score += 5
                return (-score, -entry.updated_at)

            entries.sort(key=_rank)

        total = len(entries)
        page = entries[safe_offset : safe_offset + safe_limit]
        next_offset = safe_offset + len(page) if safe_offset + len(page) < total else None
        return {
            "scope_kind": sk,
            "peer_id": pid,
            "items": [
                e.summary(snippet=_make_snippet(e.body or e.title, terms))
                for e in page
            ],
            "total": total,
            "next_offset": next_offset,
        }

    def read_memories(self, scope_kind: str, peer_id: str, ids: Sequence[str]) -> JsonObject:
        sk, pid = _validate_scope_parts(scope_kind, peer_id)
        cleaned_ids = [_validate_entry_id(eid) for eid in ids]
        items: list[JsonValue] = []
        missing: list[JsonValue] = []
        with self._lock:
            root = self.root()
            for eid in cleaned_ids:
                entry = self._read_disk_entry(root, sk, pid, eid)
                if entry is None:
                    missing.append(eid)
                else:
                    items.append(entry.full())
        return {"scope_kind": sk, "peer_id": pid, "items": items, "missing": missing}

    def read_entry_for_web(self, scope_kind: str, peer_id: str, entry_id: str) -> JsonObject:
        sk, pid = _validate_scope_parts(scope_kind, peer_id)
        eid = _validate_entry_id(entry_id)
        with self._lock:
            entry = self._read_disk_entry(self.root(), sk, pid, eid)
            if entry is None:
                raise FileNotFoundError(eid)
            return {
                **entry.full(),
                "raw": entry.raw,
            }

    def write_memory(
        self,
        scope_kind: str,
        peer_id: str,
        *,
        entry_id: str | None = None,
        title: str | None = None,
        content: str | None = None,
        old_string: str | None = None,
        new_string: str | None = None,
        category: MemoryCategory | None = None,
        tags: Sequence[str] | None = None,
        source_message_ids: Sequence[str] | None = None,
        author: str = "main",
        expected_sha: str | None = None,
        require_sha: bool = False,
        replace_source_ids: bool = False,
    ) -> JsonObject:
        sk, pid = _validate_scope_parts(scope_kind, peer_id)
        with self._lock:
            root = self.root()
            max_entries = self.get_settings().memory.max_entries_per_scope
            existing: MemoryEntry | None = None
            if entry_id is not None and entry_id.strip():
                eid = _validate_entry_id(entry_id)
                existing = self._read_disk_entry(root, sk, pid, eid)
            else:
                if not title or not title.strip():
                    raise ValueError("新建记忆必须提供 title")
                eid = _slugify_id(title)

            if require_sha:
                if expected_sha is None:
                    if existing is not None:
                        raise ConflictError(existing.sha)
                else:
                    if existing is None:
                        raise ConflictError("")
                    if existing.sha != expected_sha:
                        raise ConflictError(existing.sha)

            if existing is None:
                scope_dir = self._scope_dir(root, sk, pid)
                if scope_dir.is_dir():
                    cur_count = sum(
                        1
                        for p in scope_dir.iterdir()
                        if p.is_file() and not p.is_symlink() and p.suffix.lower() == ".md"
                    )
                    if cur_count >= max_entries:
                        raise ValueError(
                            f"当前会话长期记忆条目已达上限（{max_entries} 条），请先清理或合并旧记忆"
                        )
                if old_string is not None:
                    raise ValueError("目标记忆不存在，无法使用 old_string 局部修订")
                if content is None or not content.strip():
                    raise ValueError("新建记忆必须提供非空 content")
                final_title = (title or "").strip() or eid
                final_body = content.replace("\r\n", "\n").strip("\n")
                final_cat = _normalize_category(category)
                final_tags = _clean_str_list(tags or ())
                final_mids = _clean_str_list(source_message_ids or (), limit=50, max_item_len=128)
                now_ts, now_iso = _now_iso()
                created_ts, created_iso = now_ts, now_iso
                action = "created"
            else:
                final_title = (title.strip() if title and title.strip() else existing.title)
                final_cat = _normalize_category(category) if category is not None else existing.category
                final_tags = _clean_str_list(tags) if tags is not None else existing.tags
                if source_message_ids is not None:
                    if replace_source_ids:
                        final_mids = _clean_str_list(source_message_ids, limit=50, max_item_len=128)
                    else:
                        final_mids = _clean_str_list(
                            [*existing.source_message_ids, *source_message_ids],
                            limit=50,
                            max_item_len=128,
                        )
                else:
                    final_mids = existing.source_message_ids
                if old_string is not None:
                    if not old_string:
                        raise ValueError("old_string 不能为空")
                    if new_string is None:
                        raise ValueError("使用 old_string 局部修订时必须提供 new_string")
                    occurrences = existing.body.count(old_string)
                    if occurrences == 0:
                        raise ValueError("原记忆正文中未找到指定的 old_string")
                    if occurrences > 1:
                        raise ValueError(
                            f"old_string 在原记忆中出现了 {occurrences} 次，请补充更多上下文使其唯一"
                        )
                    final_body = existing.body.replace(old_string, new_string, 1).strip("\n")
                elif content is not None:
                    final_body = content.replace("\r\n", "\n").strip("\n")
                else:
                    final_body = existing.body
                now_ts, now_iso = _now_iso()
                created_ts, created_iso = existing.created_at, existing.created_iso
                action = "updated"

            md_text = render_memory_markdown(
                entry_id=eid,
                title=final_title[:160],
                category=final_cat,
                tags=final_tags,
                created_iso=created_iso,
                updated_iso=now_iso,
                source_message_ids=final_mids,
                author=author[:64] or "main",
                body=final_body,
            )
            file_path = self._entry_path(root, sk, pid, eid)
            raw = _atomic_write_text(file_path, md_text)
            entry = MemoryEntry(
                id=eid,
                scope_kind=sk,
                peer_id=pid,
                title=final_title[:160],
                category=final_cat,
                tags=final_tags,
                body=final_body,
                created_at=created_ts,
                updated_at=now_ts,
                created_iso=created_iso,
                updated_iso=now_iso,
                source_message_ids=final_mids,
                author=author[:64] or "main",
                sha=checksum(raw),
                raw=md_text,
            )
            with self._connect() as conn:
                self._upsert_memory_row(conn, entry)
            return {
                "action": action,
                **entry.full(),
            }

    def save_raw_markdown_for_web(
        self,
        scope_kind: str,
        peer_id: str,
        *,
        entry_id: str,
        raw_content: str,
        expected_sha: str | None,
    ) -> JsonObject:
        """供 WebUI 直接保存完整 Markdown 记忆文件（带乐观锁），自动规范化并同步索引。"""
        sk, pid = _validate_scope_parts(scope_kind, peer_id)
        eid = _validate_entry_id(entry_id)
        with self._lock:
            root = self.root()
            existing = self._read_disk_entry(root, sk, pid, eid)
            if expected_sha is None:
                if existing is not None:
                    raise ConflictError(existing.sha)
                max_entries = self.get_settings().memory.max_entries_per_scope
                scope_dir = self._scope_dir(root, sk, pid)
                if scope_dir.is_dir():
                    cur_count = sum(
                        1
                        for p in scope_dir.iterdir()
                        if p.is_file() and not p.is_symlink() and p.suffix.lower() == ".md"
                    )
                    if cur_count >= max_entries:
                        raise ValueError(f"当前会话长期记忆条目已达上限（{max_entries} 条）")
            else:
                if existing is None:
                    raise ConflictError("")
                if existing.sha != expected_sha:
                    raise ConflictError(existing.sha)
            now_ts, now_iso = _now_iso()
            parsed = parse_memory_markdown(
                raw_content,
                scope_kind=sk,
                peer_id=pid,
                fallback_id=eid,
                mtime=now_ts,
            )
            normalized_md = render_memory_markdown(
                entry_id=eid,
                title=parsed.title,
                category=parsed.category,
                tags=parsed.tags,
                created_iso=existing.created_iso if existing else parsed.created_iso,
                updated_iso=now_iso,
                source_message_ids=parsed.source_message_ids,
                author="operator",
                body=parsed.body,
            )
            file_path = self._entry_path(root, sk, pid, eid)
            raw = _atomic_write_text(file_path, normalized_md)
            entry = parse_memory_markdown(
                normalized_md,
                scope_kind=sk,
                peer_id=pid,
                fallback_id=eid,
                mtime=now_ts,
                sha=checksum(raw),
            )
            with self._connect() as conn:
                self._upsert_memory_row(conn, entry)
            return {**entry.full(), "raw": entry.raw}

    def delete_memory(self, scope_kind: str, peer_id: str, entry_id: str) -> JsonObject:
        sk, pid = _validate_scope_parts(scope_kind, peer_id)
        eid = _validate_entry_id(entry_id)
        with self._lock:
            root = self.root()
            path = self._entry_path(root, sk, pid, eid)
            existed = path.is_file()
            if existed:
                path.unlink()
            with self._connect() as conn:
                self._delete_memory_row(conn, sk, pid, eid)
            return {"deleted": existed, "id": eid, "scope_kind": sk, "peer_id": pid}

    def list_scopes(self, configured_groups: Sequence[str] = ()) -> list[JsonObject]:
        """汇总所有已存在记忆的群/私聊范围与已配置群列表。"""
        with self._lock:
            counts: dict[tuple[ScopeKind, str], tuple[int, float]] = {}
            with self._connect() as conn:
                for row in conn.execute(
                    """
                    SELECT scope_kind, peer_id, COUNT(*) AS cnt, MAX(updated_at) AS latest
                    FROM memory_entries
                    GROUP BY scope_kind, peer_id
                    """
                ).fetchall():
                    sk: ScopeKind = "group" if str(row["scope_kind"]) == "group" else "private"
                    counts[(sk, str(row["peer_id"]))] = (
                        int(row["cnt"]),
                        float(row["latest"] or 0.0),
                    )
            for gid in configured_groups:
                if _SAFE_PEER_RE.fullmatch(gid) and ("group", gid) not in counts:
                    counts[("group", gid)] = (0, 0.0)
            items: list[tuple[int, float, str, JsonObject]] = []
            for (sk, pid), (cnt, latest) in counts.items():
                items.append(
                    (
                        0 if sk == "group" else 1,
                        -latest,
                        pid,
                        {
                            "scope_kind": sk,
                            "peer_id": pid,
                            "count": cnt,
                            "updated_at": round(latest, 3) if latest > 0 else 0.0,
                        },
                    )
                )
            items.sort(key=lambda item: (item[0], item[1], item[2]))
            return [obj for _, _, _, obj in items]

    # ---------- 历史消息旁路归档与本地检索 ----------

    def archive_messages(self, messages: Sequence[Message]) -> int:
        if not messages:
            return 0
        settings = self.get_settings()
        if not settings.memory.enabled or not settings.memory.archive_messages:
            return 0
        rows_to_insert: list[tuple[str, str, str, str, str, str, int, str, str, str]] = []
        for msg in messages:
            if not msg.message_id or msg.message_id.startswith(("timer:", "subagent:")):
                continue
            if not settings.conversation(msg.scope).enabled:
                continue
            plain_text, reply_to_id, media_summary = _extract_message_summary(msg)
            rows_to_insert.append(
                (
                    msg.scope.bot_id,
                    msg.scope.kind,
                    msg.scope.peer_id,
                    msg.message_id,
                    msg.sender_id,
                    msg.sender_name,
                    int(msg.time or time.time()),
                    plain_text,
                    reply_to_id,
                    media_summary,
                )
            )
        if not rows_to_insert:
            return 0
        inserted = 0
        try:
            with self._lock, self._connect() as conn:
                for row in rows_to_insert:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO message_archive (
                            bot_id, scope_kind, peer_id, message_id,
                            sender_id, sender_name, timestamp, plain_text, reply_to_id, media_summary
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        row,
                    )
                    if cur.rowcount > 0:
                        inserted += 1
                        conn.execute(
                            """
                            INSERT INTO message_archive_fts (
                                bot_id, scope_kind, peer_id, message_id,
                                sender_name, plain_text, media_summary
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (row[0], row[1], row[2], row[3], row[5], row[7], row[9]),
                        )
                self._writes_since_prune += inserted
                if self._writes_since_prune >= _PRUNE_INTERVAL_WRITES:
                    self._writes_since_prune = 0
                    self._prune_archive_locked(conn)
        except (MemoryUnavailable, OSError, sqlite3.Error) as exc:
            logger.debug("message_archive_skipped: %s", type(exc).__name__)
            return 0
        return inserted

    def prune_archive(self) -> int:
        with self._lock, self._connect() as conn:
            return self._prune_archive_locked(conn)

    def _prune_archive_locked(self, conn: sqlite3.Connection) -> int:
        mem_cfg = self.get_settings().memory
        removed = 0
        cutoff = int(time.time()) - mem_cfg.archive_max_days * 86_400
        old_rows = conn.execute(
            "SELECT bot_id, scope_kind, peer_id, message_id FROM message_archive WHERE timestamp < ?",
            (cutoff,),
        ).fetchall()
        if old_rows:
            for r in old_rows:
                conn.execute(
                    "DELETE FROM message_archive_fts WHERE bot_id=? AND scope_kind=? AND peer_id=? AND message_id=?",
                    (r["bot_id"], r["scope_kind"], r["peer_id"], r["message_id"]),
                )
            conn.execute("DELETE FROM message_archive WHERE timestamp < ?", (cutoff,))
            removed += len(old_rows)

        db_path = self._db_path(self.root())
        max_bytes = mem_cfg.archive_max_bytes
        if _db_footprint_bytes(db_path) > max_bytes:
            conn.commit()
            with suppress(sqlite3.Error):
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            # 超出容量上限时按超限比例分批淘汰最旧归档，并在每轮提交后执行 VACUUM + checkpoint 真正回收磁盘页。
            for _ in range(6):
                cur_bytes = _db_footprint_bytes(db_path)
                if cur_bytes <= max_bytes:
                    break
                total_row = conn.execute("SELECT COUNT(*) AS cnt FROM message_archive").fetchone()
                total_cnt = int(total_row["cnt"]) if total_row else 0
                if total_cnt <= 0:
                    break
                oversize_ratio = 1.0 - (max_bytes * 0.85) / cur_bytes
                drop_ratio = min(0.6, max(0.15, oversize_ratio))
                drop_cnt = min(total_cnt, max(1, int(total_cnt * drop_ratio)))
                victims = conn.execute(
                    """
                    SELECT bot_id, scope_kind, peer_id, message_id
                    FROM message_archive
                    ORDER BY timestamp ASC
                    LIMIT ?
                    """,
                    (drop_cnt,),
                ).fetchall()
                if not victims:
                    break
                for r in victims:
                    conn.execute(
                        "DELETE FROM message_archive_fts WHERE bot_id=? AND scope_kind=? AND peer_id=? AND message_id=?",
                        (r["bot_id"], r["scope_kind"], r["peer_id"], r["message_id"]),
                    )
                    conn.execute(
                        "DELETE FROM message_archive WHERE bot_id=? AND scope_kind=? AND peer_id=? AND message_id=?",
                        (r["bot_id"], r["scope_kind"], r["peer_id"], r["message_id"]),
                    )
                removed += len(victims)
                conn.commit()
                with suppress(sqlite3.Error):
                    conn.execute("VACUUM")
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                if _db_footprint_bytes(db_path) >= cur_bytes:
                    break
        return removed

    def lookup_message_sender(self, scope: ConversationScope, message_id: str) -> str | None:
        settings = self.get_settings()
        if not settings.memory.enabled or not settings.memory.archive_messages:
            return None
        try:
            with self._lock, self._connect(ensure_indexed=False) as conn:
                row = conn.execute(
                    """
                    SELECT sender_id FROM message_archive
                    WHERE bot_id = ? AND scope_kind = ? AND peer_id = ? AND message_id = ?
                    """,
                    (scope.bot_id, scope.kind, scope.peer_id, message_id),
                ).fetchone()
                return str(row["sender_id"]) if row is not None else None
        except (MemoryUnavailable, OSError, sqlite3.Error):
            return None

    def search_history(
        self,
        scope: ConversationScope,
        *,
        query: str = "",
        sender_id: str | None = None,
        sender_name: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> JsonObject:
        safe_limit = max(1, min(limit, 100))
        safe_offset = max(0, offset)
        terms = _split_terms(query)
        start_ts = int(parse_history_time(start_time, is_end=False)) if start_time else None
        end_ts = int(parse_history_time(end_time, is_end=True)) if end_time else None
        sid_filter = sender_id.strip() if sender_id and sender_id.strip() else None
        sname_filter = sender_name.strip().casefold() if sender_name and sender_name.strip() else None

        with self._lock, self._connect(ensure_indexed=False) as conn:
            use_fts = bool(terms) and (
                (self._use_trigram and all(len(t) >= 3 for t in terms))
                or (not self._use_trigram and all(t.isascii() and len(t) >= 2 for t in terms))
            )
            rows: list[sqlite3.Row] = []
            if use_fts:
                where = [
                    "f.bot_id = ?",
                    "f.scope_kind = ?",
                    "f.peer_id = ?",
                    "message_archive_fts MATCH ?",
                ]
                params: list[object] = [
                    scope.bot_id,
                    scope.kind,
                    scope.peer_id,
                    _fts_query(terms),
                ]
                if sid_filter:
                    where.append("m.sender_id = ?")
                    params.append(sid_filter)
                if sname_filter:
                    where.append("LOWER(m.sender_name) LIKE ? ESCAPE '\\'")
                    params.append(f"%{_escape_like(sname_filter)}%")
                if start_ts is not None:
                    where.append("m.timestamp >= ?")
                    params.append(start_ts)
                if end_ts is not None:
                    where.append("m.timestamp <= ?")
                    params.append(end_ts)
                sql = (
                    "SELECT m.* FROM message_archive_fts f "
                    "JOIN message_archive m "
                    "  ON m.bot_id = f.bot_id AND m.scope_kind = f.scope_kind "
                    " AND m.peer_id = f.peer_id AND m.message_id = f.message_id "
                    f"WHERE {' AND '.join(where)} "
                    "ORDER BY m.timestamp DESC"
                )
                try:
                    rows = list(conn.execute(sql, params).fetchall())
                except sqlite3.OperationalError:
                    rows = []
            if not use_fts or (terms and not rows):
                where = ["bot_id = ?", "scope_kind = ?", "peer_id = ?"]
                params = [scope.bot_id, scope.kind, scope.peer_id]
                if sid_filter:
                    where.append("sender_id = ?")
                    params.append(sid_filter)
                if sname_filter:
                    where.append("LOWER(sender_name) LIKE ? ESCAPE '\\'")
                    params.append(f"%{_escape_like(sname_filter)}%")
                if start_ts is not None:
                    where.append("timestamp >= ?")
                    params.append(start_ts)
                if end_ts is not None:
                    where.append("timestamp <= ?")
                    params.append(end_ts)
                for term in terms:
                    like = f"%{_escape_like(term.casefold())}%"
                    where.append(
                        "(LOWER(plain_text) LIKE ? ESCAPE '\\' "
                        "OR LOWER(sender_name) LIKE ? ESCAPE '\\' "
                        "OR LOWER(media_summary) LIKE ? ESCAPE '\\')"
                    )
                    params.extend([like, like, like])
                sql = (
                    f"SELECT * FROM message_archive WHERE {' AND '.join(where)} "
                    "ORDER BY timestamp DESC"
                )
                rows = list(conn.execute(sql, params).fetchall())

        total = len(rows)
        page = rows[safe_offset : safe_offset + safe_limit]
        next_offset = safe_offset + len(page) if safe_offset + len(page) < total else None
        items: list[JsonValue] = []
        for r in page:
            ts = int(r["timestamp"])
            plain = str(r["plain_text"])
            media_sum = str(r["media_summary"])
            entry: JsonObject = {
                "message_id": str(r["message_id"]),
                "sender_id": str(r["sender_id"]),
                "sender_name": str(r["sender_name"]),
                "time": ts,
                "time_text": _format_beijing(ts),
                "text": _make_snippet(plain, terms, limit=400),
            }
            if reply_id := str(r["reply_to_id"]):
                entry["reply_to_id"] = reply_id
            if media_sum:
                entry["media_summary"] = media_sum
            items.append(entry)
        return {
            "items": items,
            "total": total,
            "next_offset": next_offset,
            "hint": "可凭 message_id 调用 qq__get_message、qq__read_media 或 qq__get_history(before_message_id=...) 追溯原始消息与上下文。",
        }


# ---------- 工具输入模型与注册 ----------


class SearchMemoryInput(Model):
    query: str = Field(
        default="",
        max_length=500,
        description="搜索关键词（支持中英文；留空按更新时间列出近期记忆）",
    )
    category: MemoryCategory | None = Field(
        default=None,
        description="按类别筛选：fact / preference / event / project / person / general",
    )
    tags: list[str] = Field(default_factory=list, max_length=12, description="按标签筛选（需同时命中）")
    start_time: str | None = Field(
        default=None,
        min_length=1,
        description="更新时间下限（支持 YYYY-MM-DD、YYYY-MM-DD HH:MM:SS 或 ISO 8601，默认北京时间）",
    )
    end_time: str | None = Field(
        default=None,
        min_length=1,
        description="更新时间上限（纯日期包含当天全天）",
    )
    limit: int = Field(default=20, ge=1, le=100, description="单页返回条数")
    offset: int = Field(default=0, ge=0, description="分页偏移")

    @model_validator(mode="after")
    def _check_time_range(self) -> SearchMemoryInput:
        start = parse_history_time(self.start_time, is_end=False) if self.start_time else None
        end = parse_history_time(self.end_time, is_end=True) if self.end_time else None
        if start is not None and end is not None and end < start:
            raise ValueError("结束时间不能早于开始时间")
        return self


class ReadMemoryInput(Model):
    ids: list[str] = Field(
        min_length=1,
        max_length=20,
        description="要读取完整正文的记忆 ID 列表（来自 memory__search）",
    )

    @field_validator("ids")
    @classmethod
    def _check_ids(cls, values: list[str]) -> list[str]:
        return [_validate_entry_id(v) for v in values]


class WriteMemoryInput(Model):
    id: str | None = Field(
        default=None,
        max_length=80,
        description="记忆 ID；留空表示新建并自动生成 ID，传入已有 ID 表示修订该记忆",
    )
    title: str | None = Field(default=None, max_length=160, description="记忆标题（新建时必填）")
    content: str | None = Field(
        default=None,
        max_length=60_000,
        description="完整 Markdown 正文（新建时必填；修订时可整文覆盖，与 old_string/new_string 二选一）",
    )
    old_string: str | None = Field(
        default=None,
        min_length=1,
        description="局部修订已有记忆时要替换的原始精确片段",
    )
    new_string: str | None = Field(
        default=None,
        description="局部修订替换后的新片段",
    )
    category: MemoryCategory | None = Field(
        default=None,
        description="记忆类别：fact / preference / event / project / person / general",
    )
    tags: list[str] | None = Field(
        default=None,
        max_length=30,
        description="标签列表（如人名、项目名、主题词）",
    )
    source_message_ids: list[str] | None = Field(
        default=None,
        max_length=50,
        description="关联的原始 QQ 消息 ID 列表（修订时自动追加去重）",
    )

    @model_validator(mode="after")
    def _check_write(self) -> WriteMemoryInput:
        if self.id is not None and self.id.strip():
            _validate_entry_id(self.id)
        if self.old_string is not None and self.content is not None:
            raise ValueError("content 与 old_string/new_string 局部修订不能同时指定")
        if self.old_string is not None and self.new_string is None:
            raise ValueError("提供 old_string 时必须同时提供 new_string")
        if self.new_string is not None and self.old_string is None:
            raise ValueError("提供 new_string 时必须同时提供 old_string")
        return self


class DeleteMemoryInput(Model):
    id: str = Field(min_length=1, max_length=80, description="要遗忘删除的记忆 ID")

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        return _validate_entry_id(value)


class SearchHistoryInput(Model):
    query: str = Field(
        default="",
        max_length=500,
        description="按消息正文、发送者昵称或媒体摘要检索关键词（留空则按时间倒序列出）",
    )
    sender_id: str | None = Field(default=None, min_length=1, description="按发送者 QQ 号精确筛选")
    sender_name: str | None = Field(default=None, min_length=1, description="按发送者昵称/群名片模糊筛选")
    start_time: str | None = Field(
        default=None,
        min_length=1,
        description="起始时间（支持 YYYY-MM-DD、YYYY-MM-DD HH:MM:SS 或 ISO 8601，默认北京时间）",
    )
    end_time: str | None = Field(
        default=None,
        min_length=1,
        description="结束时间（纯日期包含当天全天）",
    )
    limit: int = Field(default=20, ge=1, le=100, description="单页返回条数")
    offset: int = Field(default=0, ge=0, description="分页偏移")

    @model_validator(mode="after")
    def _check_range(self) -> SearchHistoryInput:
        start = parse_history_time(self.start_time, is_end=False) if self.start_time else None
        end = parse_history_time(self.end_time, is_end=True) if self.end_time else None
        if start is not None and end is not None and end < start:
            raise ValueError("结束时间不能早于开始时间")
        return self


def build_tools(service: MemoryService) -> list[ToolDefinition]:
    async def search_mem(ctx: ToolContext, req: SearchMemoryInput) -> ToolResult:
        if ctx.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        try:
            data = await asyncio.to_thread(
                service.search_memories,
                ctx.target.kind,
                ctx.target.peer_id,
                query=req.query,
                category=req.category,
                tags=req.tags,
                start_time=req.start_time,
                end_time=req.end_time,
                limit=req.limit,
                offset=req.offset,
            )
            return ToolResult.success(data)
        except MemoryUnavailable as exc:
            return ToolResult.failure(str(exc), "MemoryUnavailable")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")

    async def read_mem(ctx: ToolContext, req: ReadMemoryInput) -> ToolResult:
        if ctx.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        try:
            data = await asyncio.to_thread(
                service.read_memories, ctx.target.kind, ctx.target.peer_id, req.ids
            )
            return ToolResult.success(data)
        except MemoryUnavailable as exc:
            return ToolResult.failure(str(exc), "MemoryUnavailable")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")

    async def write_mem(ctx: ToolContext, req: WriteMemoryInput) -> ToolResult:
        if ctx.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := ctx.recheck():
            return denied
        author = f"subagent:{ctx.subagent_id}" if ctx.is_subagent and ctx.subagent_id else "main"
        try:
            data = await asyncio.to_thread(
                service.write_memory,
                ctx.target.kind,
                ctx.target.peer_id,
                entry_id=req.id,
                title=req.title,
                content=req.content,
                old_string=req.old_string,
                new_string=req.new_string,
                category=req.category,
                tags=req.tags,
                source_message_ids=req.source_message_ids,
                author=author,
            )
            return ToolResult.success(data)
        except MemoryUnavailable as exc:
            return ToolResult.failure(str(exc), "MemoryUnavailable")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")

    async def delete_mem(ctx: ToolContext, req: DeleteMemoryInput) -> ToolResult:
        if ctx.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := ctx.recheck():
            return denied
        try:
            data = await asyncio.to_thread(
                service.delete_memory, ctx.target.kind, ctx.target.peer_id, req.id
            )
            return ToolResult.success(data)
        except MemoryUnavailable as exc:
            return ToolResult.failure(str(exc), "MemoryUnavailable")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")

    async def search_hist(ctx: ToolContext, req: SearchHistoryInput) -> ToolResult:
        if ctx.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        try:
            data = await asyncio.to_thread(
                service.search_history,
                ctx.target,
                query=req.query,
                sender_id=req.sender_id,
                sender_name=req.sender_name,
                start_time=req.start_time,
                end_time=req.end_time,
                limit=req.limit,
                offset=req.offset,
            )
            return ToolResult.success(data)
        except MemoryUnavailable as exc:
            return ToolResult.failure(str(exc), "MemoryUnavailable")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")

    return [
        ToolDefinition(
            "memory__search",
            "按关键词、分类、标签或时间范围检索当前会话的长期记忆，返回精简摘要与 ID，保持上下文轻量。",
            "memory",
            model_binding(SearchMemoryInput, search_mem),
            cross_scope=True,
            concurrency_safe=True,
            title="检索长期记忆",
        ),
        ToolDefinition(
            "memory__read",
            "按记忆 ID 列表读取一条或多条完整的长期记忆正文与来源消息 ID。",
            "memory",
            model_binding(ReadMemoryInput, read_mem),
            cross_scope=True,
            concurrency_safe=True,
            title="读取长期记忆",
        ),
        ToolDefinition(
            "memory__write",
            "创建或修订当前会话的长期记忆（重要事实、人物偏好、群内事件、项目经历等），支持整文覆盖或 old_string/new_string 局部修订。",
            "memory",
            model_binding(WriteMemoryInput, write_mem),
            cross_scope=True,
            title="记录或修订长期记忆",
        ),
        ToolDefinition(
            "memory__delete",
            "按记忆 ID 遗忘并删除不再有效或过时的长期记忆。",
            "memory",
            model_binding(DeleteMemoryInput, delete_mem),
            cross_scope=True,
            title="删除长期记忆",
        ),
        ToolDefinition(
            "qq__search_history",
            "按关键词、发送者或北京时间范围检索本地归档的历史聊天记录，返回 message_id 与摘要，可衔接 qq__get_message / qq__read_media 追溯原文。",
            "messages",
            model_binding(SearchHistoryInput, search_hist),
            cross_scope=True,
            concurrency_safe=True,
            title="搜索历史消息",
        ),
    ]
