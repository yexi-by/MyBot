"""双源按需技能（preset 预设 + learned 自建）扫描、加载、自主沉淀与可逆版本快照回滚。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import Field, field_validator

from .configuration import ConfigStore, ConflictError, checksum
from .contracts import (
    JsonObject,
    JsonValue,
    Model,
    ToolContext,
    ToolDefinition,
    ToolResult,
    model_binding,
)
from .napcat.arguments import BEIJING
from .workspace.storage import check_relative_path

logger = logging.getLogger(__name__)

CATEGORY_LABELS = {"skills": "技能规范"}
SKILL_TOOL_NAME = "skill__load"
SKILL_LIST_TOOL_NAME = "skill__list"
SKILL_SAVE_TOOL_NAME = "skill__save"
SKILL_DELETE_TOOL_NAME = "skill__delete"
SkillSource = Literal["preset", "learned"]
MAX_SKILL_HISTORY = 20

_BLOCK_HEADER_RE = re.compile(r"^([>|])([1-9]?)([+-]?)(?:\s+#.*)?$")
_KEY_LINE_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:(.*)$")
_INVALID_SKILL_NAME_RE = re.compile(r'[/\\:*?"<>|\x00\r\n]')
_SAFE_VERSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_SKILL_LOCK = threading.RLock()


@dataclass(frozen=True)
class SkillSummary:
    name: str
    description: str
    relative_path: str
    source: SkillSource = "preset"
    updated_at: float = 0.0
    files: tuple[str, ...] = ()


class LoadSkillInput(Model):
    name: str = Field(
        min_length=1,
        max_length=120,
        description="要加载的技能名称（来自可用技能目录或 skill__list）",
    )
    file: str | None = Field(
        default=None,
        max_length=256,
        description="可选：读取目录型技能下的附属参考文件或脚本相对路径",
    )


class ListSkillsInput(Model):
    query: str = Field(
        default="",
        max_length=200,
        description="按技能名称、说明或附属文件名过滤关键词；留空返回全部可用技能",
    )
    source: Literal["all", "preset", "learned"] = Field(
        default="all",
        description="按来源筛选：all 全部、preset 维护者预设、learned 模型自建",
    )


class SaveSkillInput(Model):
    name: str = Field(
        min_length=1,
        max_length=80,
        description="自建技能名称（禁止与维护者预设技能同名，不含路径分隔符）",
    )
    description: str = Field(
        min_length=1,
        max_length=400,
        description="简明说明该技能的适用场景与核心价值",
    )
    instructions: str = Field(
        min_length=1,
        max_length=80_000,
        description="完整 Markdown 操作流程、排错方法与使用说明正文（无需重复写 frontmatter）",
    )
    files: dict[str, str] | None = Field(
        default=None,
        description="可选：写入或更新该技能目录下的附属脚本/参考文档（相对 POSIX 路径 -> UTF-8 文本内容）",
    )
    remove_files: list[str] = Field(
        default_factory=list,
        max_length=32,
        description="可选：更新时一并删除的旧附属文件相对路径列表",
    )
    merge_from: list[str] = Field(
        default_factory=list,
        max_length=16,
        description="可选：将若干旧自建技能合并到当前技能，保存成功后自动为旧技能留档快照并移除",
    )
    reason: str = Field(
        default="",
        max_length=300,
        description="本次创建、修订或合并的简要原因（记录在版本历史中）",
    )

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return validate_skill_name(value)


class DeleteSkillInput(Model):
    name: str = Field(
        min_length=1,
        max_length=80,
        description="要删除的自建技能名称（不能删除维护者预设技能；删除前自动留快照）",
    )
    reason: str = Field(
        default="",
        max_length=300,
        description="删除原因说明（记录在版本快照中，便于 WebUI 找回）",
    )

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return validate_skill_name(value)


def validate_skill_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("技能名称不能为空")
    if len(cleaned) > 80:
        raise ValueError("技能名称长度不能超过 80 字符")
    if cleaned.startswith(".") or ".." in cleaned or _INVALID_SKILL_NAME_RE.search(cleaned):
        raise ValueError("技能名称不能以 . 开头或包含路径分隔符与非法字符")
    return cleaned


def _validate_sub_file(sub_file: str) -> str:
    cleaned = sub_file.strip()
    check_relative_path(cleaned)
    posix = PurePosixPath(cleaned)
    if any(part.startswith(".") for part in posix.parts):
        raise ValueError("技能附属文件路径不能包含以 . 开头的隐藏段")
    if posix.as_posix().upper() == "SKILL.MD":
        raise ValueError("附属文件路径不能为 SKILL.md，请通过 instructions 更新主文档")
    return posix.as_posix()


def _strip_quotes(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1].strip()
    return text


def _fold_block_lines(lines: list[str]) -> str:
    paragraphs: list[str] = []
    current: list[str] = []
    for line in lines:
        if not line:
            if current:
                paragraphs.append(" ".join(current))
                current = []
            paragraphs.append("")
        elif line[0].isspace():
            if current:
                paragraphs.append(" ".join(current))
                current = []
            paragraphs.append(line)
        else:
            current.append(line)
    if current:
        paragraphs.append(" ".join(current))
    result_parts: list[str] = []
    idx = 0
    while idx < len(paragraphs):
        if paragraphs[idx] == "":
            blanks = 0
            while idx < len(paragraphs) and paragraphs[idx] == "":
                blanks += 1
                idx += 1
            if result_parts and idx < len(paragraphs):
                result_parts.append("\n" * (blanks + 1))
        else:
            if result_parts and not result_parts[-1].endswith("\n"):
                result_parts.append("\n")
            result_parts.append(paragraphs[idx])
            idx += 1
    return "".join(result_parts)


def _parse_frontmatter(header_lines: list[str]) -> dict[str, str]:
    """解析精简 YAML frontmatter，支持 `>` / `|` 多行块标量与缩进续行。"""
    fields: dict[str, str] = {}
    idx = 0
    total = len(header_lines)
    while idx < total:
        raw = header_lines[idx].rstrip("\r\n")
        stripped = raw.strip()
        idx += 1
        if not stripped or stripped.startswith("#") or raw[0].isspace():
            continue
        match = _KEY_LINE_RE.match(raw)
        if not match:
            continue
        key = match.group(1).strip().lower()
        rest = match.group(2).strip()
        block_match = _BLOCK_HEADER_RE.match(rest)
        if block_match:
            style, indent_hint, chomp = block_match.groups()
            block_raw: list[str] = []
            while idx < total:
                nxt = header_lines[idx].rstrip("\r\n")
                if nxt.strip() == "":
                    block_raw.append("")
                    idx += 1
                    continue
                if nxt[0].isspace():
                    block_raw.append(nxt)
                    idx += 1
                    continue
                break
            non_empty_indents = [len(line) - len(line.lstrip(" ")) for line in block_raw if line]
            indent = (
                int(indent_hint)
                if indent_hint
                else (min(non_empty_indents) if non_empty_indents else 0)
            )
            dedented = [
                line[indent:] if len(line) >= indent else line.lstrip(" ") for line in block_raw
            ]
            while chomp != "+" and dedented and dedented[-1] == "":
                dedented.pop()
            value = _fold_block_lines(dedented) if style == ">" else "\n".join(dedented)
            fields[key] = value.strip() if chomp != "+" else value.rstrip(" ")
            continue

        parts = [rest] if rest else []
        while idx < total:
            nxt = header_lines[idx].rstrip("\r\n")
            if nxt.strip() == "":
                if parts and parts[0][:1] in ("'", '"') and not parts[-1].endswith(parts[0][0]):
                    parts.append("")
                    idx += 1
                    continue
                break
            if nxt[0].isspace():
                parts.append(nxt.strip())
                idx += 1
                continue
            break
        joined = " ".join(part for part in parts if part != "")
        fields[key] = _strip_quotes(joined)
    return fields


def parse_skill_header(content: str, fallback_name: str) -> tuple[str, str, str]:
    """提取可选 YAML frontmatter 中的 name / description 及正文。"""
    normalized = content.lstrip("\ufeff")
    name = fallback_name
    description = ""
    body = normalized
    if normalized.startswith("---\n") or normalized.startswith("---\r\n"):
        lines = normalized.splitlines(keepends=True)
        end_idx: int | None = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            meta = _parse_frontmatter(lines[1:end_idx])
            if meta.get("name"):
                name = meta["name"]
            if meta.get("description"):
                description = meta["description"]
            body = "".join(lines[end_idx + 1 :]).lstrip("\r\n")
    if not description:
        for line in body.splitlines():
            clean = line.strip().lstrip("#").strip()
            if clean:
                description = clean[:160]
                break
    return name, description or "专项操作规范", body


def render_skill_markdown(name: str, description: str, instructions: str) -> str:
    clean_desc = " ".join(description.strip().split())
    clean_body = instructions.replace("\r\n", "\n").strip("\n")
    return (
        "---\n"
        f"name: {json.dumps(name, ensure_ascii=False)}\n"
        f"description: {json.dumps(clean_desc, ensure_ascii=False)}\n"
        "---\n\n"
        f"{clean_body}\n"
    )


def _list_skill_files(skill_dir: Path) -> list[str]:
    """列出目录型技能下可供按需读取的附属参考文件或脚本（不跟随符号链接）。"""
    files: list[str] = []
    stack: list[Path] = [skill_dir]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink() or entry.name.startswith("."):
                continue
            if entry.is_dir():
                stack.append(entry)
            elif entry.is_file():
                rel = entry.relative_to(skill_dir).as_posix()
                if rel.upper() != "SKILL.MD":
                    files.append(rel)
    return sorted(files)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".skill-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _resolve_root_file(root: Path, relative: str, *, forbid_path: Path | None = None) -> Path:
    check_relative_path(relative)
    posix = PurePosixPath(relative)
    probe = root
    for part in posix.parts:
        probe = probe / part
        if probe.is_symlink():
            raise ValueError("技能文件不允许跟随符号链接")
    resolved = probe.resolve()
    root_resolved = root.resolve()
    if (
        not resolved.is_relative_to(root_resolved)
        or resolved == root_resolved
        or (forbid_path is not None and resolved == forbid_path.resolve())
    ):
        raise ValueError("技能文件路径超出允许目录范围")
    return resolved


def _resolve_skill_reference(
    base_root: Path,
    skill_rel: str,
    sub_file: str,
    *,
    forbid_path: Path | None = None,
) -> tuple[str, Path]:
    if "\\" in sub_file or "\x00" in sub_file or ":" in sub_file or sub_file.startswith("/"):
        raise ValueError("附属文件路径必须是技能目录内的相对 POSIX 路径")
    sub_posix = PurePosixPath(sub_file)
    if sub_posix.is_absolute() or ".." in sub_posix.parts or not sub_posix.parts:
        raise ValueError("附属文件路径不能越出技能目录")
    skill_dir_rel = PurePosixPath(skill_rel).parent
    target_rel = (skill_dir_rel / sub_posix).as_posix()
    resolved = _resolve_root_file(base_root, target_rel, forbid_path=forbid_path)
    skills_root = (base_root / "skills").resolve()
    skill_dir_resolved = (base_root / skill_dir_rel).resolve()
    if (
        not resolved.is_relative_to(skills_root)
        or not resolved.is_relative_to(skill_dir_resolved)
        or resolved == skill_dir_resolved
    ):
        raise ValueError("附属文件路径超出允许的技能目录范围")
    return target_rel, resolved


def _scan_skills_root(
    base_root: Path,
    *,
    source: SkillSource,
    max_bytes: int,
    forbid_path: Path | None = None,
) -> list[SkillSummary]:
    skills_dir = base_root / "skills"
    if not skills_dir.is_dir() or skills_dir.is_symlink():
        return []
    candidates: list[Path] = []
    try:
        entries = sorted(skills_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in entries:
        if entry.is_symlink() or entry.name.startswith("."):
            if entry.is_symlink():
                logger.warning("skill_skipped_symlink: %s (%s)", entry.name, source)
            continue
        if entry.is_file() and entry.suffix.lower() == ".md":
            candidates.append(entry)
        elif entry.is_dir():
            skill_md = entry / "SKILL.md"
            if skill_md.is_symlink():
                logger.warning("skill_skipped_symlink: %s/SKILL.md (%s)", entry.name, source)
            elif skill_md.is_file():
                candidates.append(skill_md)

    found: dict[str, SkillSummary] = {}
    for path in candidates:
        rel = path.relative_to(base_root).as_posix()
        try:
            resolved = _resolve_root_file(base_root, rel, forbid_path=forbid_path)
            raw = resolved.read_bytes()
            if len(raw) > max_bytes:
                logger.warning("skill_skipped_too_large: %s (%d bytes)", rel, len(raw))
                continue
            text = raw.decode("utf-8-sig")
            mtime = resolved.stat().st_mtime
        except (ValueError, OSError, UnicodeError) as exc:
            logger.warning("skill_skipped_invalid: %s (%s)", rel, type(exc).__name__)
            continue
        is_dir_skill = path.name.upper() == "SKILL.MD"
        fallback = path.parent.name if is_dir_skill else path.stem
        name, description, _ = parse_skill_header(text, fallback)
        if not name:
            logger.warning("skill_skipped_empty_name: %s", rel)
            continue
        key = name.casefold()
        if key in found:
            logger.warning(
                "skill_skipped_duplicate: %s (%s 已由 %s 注册)",
                rel,
                name,
                found[key].relative_path,
            )
            continue
        files = tuple(_list_skill_files(resolved.parent)) if is_dir_skill else ()
        found[key] = SkillSummary(
            name=name,
            description=description,
            relative_path=rel,
            source=source,
            updated_at=mtime,
            files=files,
        )
    return [found[k] for k in sorted(found)]


def discover_skills(
    store: ConfigStore,
    *,
    workspace_root: Path | None = None,
) -> list[SkillSummary]:
    """双源扫描：先扫 config/skills（preset 权威优先），再扫 workspace/skills（learned 自建）。"""
    max_bytes = store.settings.runtime.config_text_max_bytes
    preset_items = _scan_skills_root(
        store.root, source="preset", max_bytes=max_bytes, forbid_path=store.path
    )
    merged: dict[str, SkillSummary] = {item.name.casefold(): item for item in preset_items}

    if workspace_root is not None:
        learned_items = _scan_skills_root(workspace_root, source="learned", max_bytes=max_bytes)
        for item in learned_items:
            key = item.name.casefold()
            if key in merged:
                logger.warning(
                    "learned_skill_shadowed_by_preset: %s (%s 被预设技能 %s 屏蔽)",
                    item.name,
                    item.relative_path,
                    merged[key].relative_path,
                )
                continue
            merged[key] = item

    return sorted(merged.values(), key=lambda s: (0 if s.source == "preset" else 1, s.name.casefold()))


# ---------- 自建技能版本快照与回滚 ----------


def _history_skill_dir(workspace_root: Path, name: str) -> Path:
    safe_name = validate_skill_name(name)
    hist_root = workspace_root / ".skill_history"
    target = hist_root / safe_name
    for probe in (workspace_root, hist_root, target):
        if probe.is_symlink():
            raise ValueError("技能快照目录不允许符号链接")
    if not target.resolve().is_relative_to(workspace_root.resolve()):
        raise ValueError("技能快照目录越界")
    return target


def _ensure_safe_learned_dir(workspace_root: Path, name: str) -> Path:
    """校验并准备 workspace/skills/<name> 目录，严格拦截目录与主文档符号链接逃逸。"""
    safe_name = validate_skill_name(name)
    ws_resolved = workspace_root.resolve()
    skills_root = workspace_root / "skills"
    target_dir = skills_root / safe_name
    for probe in (workspace_root, skills_root, target_dir):
        if probe.is_symlink():
            raise ValueError("自建技能目录不允许使用符号链接")
    if skills_root.exists() and not skills_root.is_dir():
        raise ValueError("workspace/skills 必须为普通目录")
    if target_dir.exists() and not target_dir.is_dir():
        raise ValueError(f"自建技能路径冲突（已存在同名文件）：{safe_name}")
    skills_resolved = skills_root.resolve()
    target_resolved = target_dir.resolve()
    if (
        not skills_resolved.is_relative_to(ws_resolved)
        or not target_resolved.is_relative_to(skills_resolved)
        or target_resolved == skills_resolved
    ):
        raise ValueError("自建技能目录超出工作区允许范围")
    skill_md = target_dir / "SKILL.md"
    if skill_md.is_symlink():
        raise ValueError("技能主文档不允许使用符号链接")
    return target_dir


def _snapshot_learned_skill(
    workspace_root: Path,
    skill_summary: SkillSummary,
    *,
    action: str,
    reason: str = "",
    author: str = "main",
) -> str:
    """在更新、合并或删除自建技能前对其完整目录内容做轻量快照，并滚动清理旧版本。"""
    source_path = _resolve_root_file(workspace_root, skill_summary.relative_path)
    is_dir_skill = PurePosixPath(skill_summary.relative_path).name.upper() == "SKILL.MD"
    now = time.time()
    stamp = datetime.fromtimestamp(now, BEIJING).strftime("%Y%m%dT%H%M%SZ")
    version_id = f"{stamp}_{uuid.uuid4().hex[:6]}"
    hist_dir = _history_skill_dir(workspace_root, skill_summary.name)
    ver_dir = hist_dir / version_id
    content_dir = ver_dir / "content"
    content_dir.mkdir(parents=True, exist_ok=True)

    saved_files: list[str] = []
    if is_dir_skill:
        src_dir = source_path.parent
        _atomic_write_bytes(content_dir / "SKILL.md", source_path.read_bytes())
        saved_files.append("SKILL.md")
        for rel in _list_skill_files(src_dir):
            sub_src = _resolve_root_file(src_dir, rel)
            _atomic_write_bytes(content_dir / rel, sub_src.read_bytes())
            saved_files.append(rel)
    else:
        _atomic_write_bytes(content_dir / "SKILL.md", source_path.read_bytes())
        saved_files.append("SKILL.md")

    meta: JsonObject = {
        "version_id": version_id,
        "name": skill_summary.name,
        "description": skill_summary.description,
        "action": action,
        "reason": reason.strip()[:300],
        "author": author[:64] or "main",
        "created_at": round(now, 3),
        "created_iso": datetime.fromtimestamp(now, BEIJING).isoformat(timespec="seconds"),
        "files": [f for f in saved_files],
        "is_dir_skill": True,
    }
    _atomic_write_bytes(
        ver_dir / "meta.json",
        json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"),
    )
    _prune_skill_history(hist_dir)
    return version_id


def _prune_skill_history(hist_dir: Path, max_versions: int = MAX_SKILL_HISTORY) -> None:
    if not hist_dir.is_dir() or hist_dir.is_symlink():
        return
    versions: list[tuple[float, Path]] = []
    for entry in hist_dir.iterdir():
        if not entry.is_dir() or entry.is_symlink():
            continue
        meta_path = entry / "meta.json"
        created_at = entry.stat().st_mtime
        if meta_path.is_file():
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("created_at"), (int, float)):
                    created_at = float(data["created_at"])
            except (OSError, ValueError):
                pass
        versions.append((created_at, entry))
    if len(versions) <= max_versions:
        return
    versions.sort(key=lambda pair: pair[0])
    for _, old_dir in versions[: len(versions) - max_versions]:
        shutil.rmtree(old_dir, ignore_errors=True)


def list_skill_versions(workspace_root: Path | None, name: str) -> list[JsonObject]:
    if workspace_root is None:
        return []
    with _SKILL_LOCK:
        hist_dir = _history_skill_dir(workspace_root, name)
        if not hist_dir.is_dir():
            return []
        items: list[tuple[float, JsonObject]] = []
        for entry in hist_dir.iterdir():
            if not entry.is_dir() or entry.is_symlink():
                continue
            meta_path = entry / "meta.json"
            if not meta_path.is_file() or meta_path.is_symlink():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            ts = float(meta.get("created_at") or entry.stat().st_mtime)
            items.append((ts, meta))
        items.sort(key=lambda pair: -pair[0])
        return [obj for _, obj in items]


def read_skill_version(
    workspace_root: Path,
    name: str,
    version_id: str,
    *,
    file: str | None = None,
) -> JsonObject:
    cleaned_ver = version_id.strip()
    if not _SAFE_VERSION_ID_RE.fullmatch(cleaned_ver):
        raise ValueError("无效的历史版本 ID")
    with _SKILL_LOCK:
        hist_dir = _history_skill_dir(workspace_root, name)
        ver_dir = hist_dir / cleaned_ver
        if not ver_dir.is_dir() or ver_dir.is_symlink():
            raise FileNotFoundError("未找到指定的技能历史版本")
        meta_path = ver_dir / "meta.json"
        meta: JsonObject = {}
        if meta_path.is_file():
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        content_dir = ver_dir / "content"
        target_rel = "SKILL.md" if not file or not file.strip() else _validate_sub_file(file)
        target_path = _resolve_root_file(content_dir, target_rel)
        if not target_path.is_file():
            raise FileNotFoundError(f"历史版本中不存在文件：{target_rel}")
        text = target_path.read_text(encoding="utf-8-sig")
        return {
            **meta,
            "version_id": cleaned_ver,
            "file": target_rel,
            "content": text,
        }


def _find_skill_by_name(
    catalog: Sequence[SkillSummary], target_name: str
) -> SkillSummary | None:
    cleaned = target_name.strip()
    return next(
        (
            item
            for item in catalog
            if item.name == cleaned or item.name.casefold() == cleaned.casefold()
        ),
        None,
    )


def _remove_learned_skill_disk(workspace_root: Path, skill: SkillSummary) -> None:
    resolved = _resolve_root_file(workspace_root, skill.relative_path)
    is_dir_skill = PurePosixPath(skill.relative_path).name.upper() == "SKILL.MD"
    if is_dir_skill:
        shutil.rmtree(resolved.parent, ignore_errors=False)
    else:
        resolved.unlink(missing_ok=True)


def save_learned_skill(
    store: ConfigStore,
    workspace_root: Path,
    *,
    name: str,
    description: str,
    instructions: str,
    files: Mapping[str, str] | None = None,
    remove_files: Sequence[str] = (),
    merge_from: Sequence[str] = (),
    reason: str = "",
    author: str = "main",
    raw_override: str | None = None,
    expected_sha: str | None = None,
    require_sha: bool = False,
) -> JsonObject:
    """创建、修订或合并工作区自建技能；严禁覆盖预设技能，修改/合并前自动留档快照。"""
    cleaned_name = validate_skill_name(name)
    max_bytes = store.settings.runtime.config_text_max_bytes
    with _SKILL_LOCK:
        catalog = discover_skills(store, workspace_root=workspace_root)
        existing = _find_skill_by_name(catalog, cleaned_name)
        if existing is not None and existing.source == "preset":
            raise ValueError(f"技能「{existing.name}」为维护者预设技能，禁止修改或覆盖")
        effective_name = existing.name if existing is not None else cleaned_name

        # 校验被合并技能均存在且均为 learned。
        merge_targets: list[SkillSummary] = []
        seen_merge: set[str] = set()
        for raw_m in merge_from:
            mname = validate_skill_name(raw_m)
            key = mname.casefold()
            if key == effective_name.casefold() or key in seen_merge:
                continue
            found = _find_skill_by_name(catalog, mname)
            if found is None:
                raise ValueError(f"待合并的自建技能不存在：{mname}")
            if found.source == "preset":
                raise ValueError(f"不能合并并删除维护者预设技能：{found.name}")
            seen_merge.add(key)
            merge_targets.append(found)

        # 乐观锁校验（供 WebUI 使用）
        if require_sha:
            if expected_sha is None:
                if existing is not None:
                    old_bytes = _resolve_root_file(workspace_root, existing.relative_path).read_bytes()
                    raise ConflictError(checksum(old_bytes))
            else:
                if existing is None:
                    raise ConflictError("")
                old_bytes = _resolve_root_file(workspace_root, existing.relative_path).read_bytes()
                if checksum(old_bytes) != expected_sha:
                    raise ConflictError(checksum(old_bytes))

        # 准备主文档内容并校验大小
        if raw_override is not None:
            parsed_name, parsed_desc, parsed_body = parse_skill_header(raw_override, effective_name)
            validate_skill_name(parsed_name)
            if parsed_name.casefold() != effective_name.casefold():
                raise ValueError(
                    f"frontmatter 中的技能名称「{parsed_name}」必须与当前技能名称「{effective_name}」一致"
                )
            md_content = raw_override if raw_override.endswith("\n") else raw_override + "\n"
            effective_desc = parsed_desc
            _ = parsed_body
        else:
            md_content = render_skill_markdown(effective_name, description, instructions)
            effective_desc = " ".join(description.strip().split())

        md_bytes = md_content.encode("utf-8")
        if len(md_bytes) > max_bytes:
            raise ValueError("技能主文档超过文本大小上限")

        validated_files: dict[str, bytes] = {}
        if files:
            for rel_sub, content_str in files.items():
                clean_sub = _validate_sub_file(rel_sub)
                raw_sub = content_str.encode("utf-8")
                if len(raw_sub) > max_bytes:
                    raise ValueError(f"附属文件 {clean_sub} 超过文本大小上限")
                validated_files[clean_sub] = raw_sub

        validated_removes = [_validate_sub_file(r) for r in remove_files]

        snapshot_id = ""
        if existing is not None:
            # 先校验目标目录安全性，避免落盘前出现符号链接逃逸。
            was_dir = PurePosixPath(existing.relative_path).name.upper() == "SKILL.MD"
            if was_dir:
                target_dir = _resolve_root_file(workspace_root, existing.relative_path).parent
                if target_dir.is_symlink() or (target_dir / "SKILL.md").is_symlink():
                    raise ValueError("自建技能目录或主文档不允许使用符号链接")
            else:
                target_dir = _ensure_safe_learned_dir(workspace_root, effective_name)
            snapshot_id = _snapshot_learned_skill(
                workspace_root,
                existing,
                action="merge" if merge_targets else "update",
                reason=reason or ("合并并更新技能" if merge_targets else "修订技能"),
                author=author,
            )
            # 若原先是单文件 skills/<name>.md，统一迁移到目录型 skills/<name>/SKILL.md 以支持附属脚本。
            if not was_dir:
                _remove_learned_skill_disk(workspace_root, existing)
        else:
            target_dir = _ensure_safe_learned_dir(workspace_root, effective_name)

        target_dir.mkdir(parents=True, exist_ok=True)
        skill_md_path = target_dir / "SKILL.md"
        if skill_md_path.is_symlink():
            raise ValueError("技能主文档不允许使用符号链接")
        _atomic_write_bytes(skill_md_path, md_bytes)

        for rel_rm in validated_removes:
            rm_path = _resolve_root_file(target_dir, rel_rm)
            if rm_path.is_file():
                rm_path.unlink()

        for rel_sub, raw_sub in validated_files.items():
            sub_path = _resolve_root_file(target_dir, rel_sub)
            _atomic_write_bytes(sub_path, raw_sub)

        merged_records: list[JsonValue] = []
        for old_skill in merge_targets:
            old_ver = _snapshot_learned_skill(
                workspace_root,
                old_skill,
                action="merged_into",
                reason=reason or f"已合并至 {effective_name}",
                author=author,
            )
            _remove_learned_skill_disk(workspace_root, old_skill)
            merged_records.append({"name": old_skill.name, "snapshot_version_id": old_ver})

        rel_saved = skill_md_path.relative_to(workspace_root).as_posix()
        cur_files = _list_skill_files(target_dir)
        result: JsonObject = {
            "action": "updated" if existing is not None else "created",
            "name": effective_name,
            "source": "learned",
            "description": effective_desc,
            "path": rel_saved,
            "workspace_dir": target_dir.relative_to(workspace_root).as_posix(),
            "files": [f for f in cur_files],
            "sha": checksum(md_bytes),
        }
        if snapshot_id:
            result["previous_version_id"] = snapshot_id
        if merged_records:
            result["merged_from"] = merged_records
        return result


def delete_learned_skill(
    store: ConfigStore,
    workspace_root: Path,
    *,
    name: str,
    reason: str = "",
    author: str = "main",
) -> JsonObject:
    cleaned_name = validate_skill_name(name)
    with _SKILL_LOCK:
        catalog = discover_skills(store, workspace_root=workspace_root)
        target = _find_skill_by_name(catalog, cleaned_name)
        if target is None:
            raise FileNotFoundError(f"未找到自建技能：{cleaned_name}")
        if target.source == "preset":
            raise ValueError(f"技能「{target.name}」为维护者预设技能，禁止删除")
        version_id = _snapshot_learned_skill(
            workspace_root,
            target,
            action="delete",
            reason=reason or "删除自建技能",
            author=author,
        )
        _remove_learned_skill_disk(workspace_root, target)
        return {
            "deleted": True,
            "name": target.name,
            "source": "learned",
            "snapshot_version_id": version_id,
        }


def rollback_learned_skill(
    store: ConfigStore,
    workspace_root: Path,
    *,
    name: str,
    version_id: str,
    author: str = "operator",
) -> JsonObject:
    """将自建技能回滚到指定历史快照；回滚前对当前版本再留一份快照以保证回滚本身可逆。"""
    cleaned_name = validate_skill_name(name)
    cleaned_ver = version_id.strip()
    if not _SAFE_VERSION_ID_RE.fullmatch(cleaned_ver):
        raise ValueError("无效的历史版本 ID")
    with _SKILL_LOCK:
        catalog = discover_skills(store, workspace_root=workspace_root)
        existing = _find_skill_by_name(catalog, cleaned_name)
        if existing is not None and existing.source == "preset":
            raise ValueError(f"技能「{existing.name}」为维护者预设技能，禁止覆盖")

        hist_dir = _history_skill_dir(workspace_root, cleaned_name)
        ver_dir = hist_dir / cleaned_ver
        content_dir = ver_dir / "content"
        if not content_dir.is_dir() or content_dir.is_symlink():
            raise FileNotFoundError("未找到指定的技能历史版本")

        backup_ver = ""
        if existing is not None:
            effective_name = existing.name
            target_dir = _ensure_safe_learned_dir(workspace_root, effective_name)
            backup_ver = _snapshot_learned_skill(
                workspace_root,
                existing,
                action="before_rollback",
                reason=f"回滚至 {cleaned_ver} 前自动备份",
                author=author,
            )
            _remove_learned_skill_disk(workspace_root, existing)
        else:
            effective_name = cleaned_name
            target_dir = _ensure_safe_learned_dir(workspace_root, effective_name)

        target_dir.mkdir(parents=True, exist_ok=True)
        restored_files: list[str] = []
        for root_str, dirs, files in os.walk(content_dir, followlinks=False):
            cur = Path(root_str)
            dirs[:] = [d for d in sorted(dirs) if not (cur / d).is_symlink() and not d.startswith(".")]
            for fname in sorted(files):
                if fname.startswith("."):
                    continue
                src = cur / fname
                if src.is_symlink() or not src.is_file():
                    continue
                rel = src.relative_to(content_dir).as_posix()
                dest = _resolve_root_file(target_dir, rel)
                _atomic_write_bytes(dest, src.read_bytes())
                restored_files.append(rel)

        skill_md = target_dir / "SKILL.md"
        sha = checksum(skill_md.read_bytes()) if skill_md.is_file() else ""
        return {
            "rolled_back": True,
            "name": effective_name,
            "restored_version_id": cleaned_ver,
            "backup_version_id": backup_ver,
            "files": [f for f in sorted(restored_files) if f.upper() != "SKILL.MD"],
            "sha": sha,
        }


def read_skill_detail_for_web(
    store: ConfigStore,
    workspace_root: Path | None,
    *,
    name: str,
    source: SkillSource | None = None,
    file: str | None = None,
) -> JsonObject:
    cleaned_name = validate_skill_name(name)
    catalog = discover_skills(store, workspace_root=workspace_root)
    matched = next(
        (
            item
            for item in catalog
            if (item.name == cleaned_name or item.name.casefold() == cleaned_name.casefold())
            and (source is None or item.source == source)
        ),
        None,
    )
    if matched is None:
        raise FileNotFoundError(f"未找到技能：{cleaned_name}")
    base_root = store.root if matched.source == "preset" else workspace_root
    if base_root is None:
        raise FileNotFoundError("共享工作区未启用")
    forbid = store.path if matched.source == "preset" else None
    is_dir_skill = PurePosixPath(matched.relative_path).name.upper() == "SKILL.MD"
    versions = list_skill_versions(workspace_root, matched.name) if matched.source == "learned" else []
    sub_file = (file or "").strip()
    if sub_file:
        if not is_dir_skill:
            raise ValueError("单文件技能不包含附属文件")
        target_rel, resolved = _resolve_skill_reference(
            base_root, matched.relative_path, sub_file, forbid_path=forbid
        )
        if not resolved.is_file():
            raise FileNotFoundError(f"附属文件不存在：{sub_file}")
        raw = resolved.read_bytes()
        return {
            "name": matched.name,
            "source": matched.source,
            "description": matched.description,
            "path": target_rel,
            "file": sub_file,
            "files": [f for f in matched.files],
            "content": raw.decode("utf-8-sig"),
            "sha": checksum(raw),
            "updated_at": round(resolved.stat().st_mtime, 3),
            "version_count": len(versions),
        }
    resolved = _resolve_root_file(base_root, matched.relative_path, forbid_path=forbid)
    raw = resolved.read_bytes()
    return {
        "name": matched.name,
        "source": matched.source,
        "description": matched.description,
        "path": matched.relative_path,
        "file": "",
        "files": [f for f in matched.files],
        "content": raw.decode("utf-8-sig"),
        "sha": checksum(raw),
        "updated_at": round(matched.updated_at, 3),
        "version_count": len(versions),
    }


def save_learned_skill_file_for_web(
    store: ConfigStore,
    workspace_root: Path,
    *,
    name: str,
    file: str,
    content: str,
    expected_sha: str | None = None,
    reason: str = "",
    author: str = "operator",
) -> JsonObject:
    """供 WebUI 保存或新建自建技能下的附属脚本/文档（带乐观锁与自动版本快照）。"""
    cleaned_name = validate_skill_name(name)
    clean_sub = _validate_sub_file(file)
    max_bytes = store.settings.runtime.config_text_max_bytes
    raw_bytes = content.encode("utf-8")
    if len(raw_bytes) > max_bytes:
        raise ValueError("技能附属文件超过配置文本大小上限")
    with _SKILL_LOCK:
        catalog = discover_skills(store, workspace_root=workspace_root)
        target = _find_skill_by_name(catalog, cleaned_name)
        if target is None:
            raise FileNotFoundError(f"未找到自建技能：{cleaned_name}")
        if target.source == "preset":
            raise ValueError(f"技能「{target.name}」为维护者预设技能，禁止修改")
        was_dir = PurePosixPath(target.relative_path).name.upper() == "SKILL.MD"
        if was_dir:
            skill_dir = _resolve_root_file(workspace_root, target.relative_path).parent
            if skill_dir.is_symlink():
                raise ValueError("自建技能目录不允许使用符号链接")
            sub_path = _resolve_root_file(skill_dir, clean_sub)
            if expected_sha is None:
                if sub_path.is_file():
                    raise ConflictError(checksum(sub_path.read_bytes()))
            else:
                if not sub_path.is_file():
                    raise ConflictError("")
                old_sha = checksum(sub_path.read_bytes())
                if old_sha != expected_sha:
                    raise ConflictError(old_sha)
            snap_id = _snapshot_learned_skill(
                workspace_root,
                target,
                action="update",
                reason=reason or f"更新附属文件 {clean_sub}",
                author=author,
            )
            _atomic_write_bytes(sub_path, raw_bytes)
        else:
            # 单文件自建技能添加附属文件时自动迁移为目录型技能并保留快照。
            if expected_sha is not None:
                raise ConflictError("")
            skill_dir = _ensure_safe_learned_dir(workspace_root, target.name)
            main_bytes = _resolve_root_file(workspace_root, target.relative_path).read_bytes()
            snap_id = _snapshot_learned_skill(
                workspace_root,
                target,
                action="update",
                reason=reason or f"升级为目录技能并新建附属文件 {clean_sub}",
                author=author,
            )
            _remove_learned_skill_disk(workspace_root, target)
            skill_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_bytes(skill_dir / "SKILL.md", main_bytes)
            sub_path = _resolve_root_file(skill_dir, clean_sub)
            _atomic_write_bytes(sub_path, raw_bytes)
        versions = list_skill_versions(workspace_root, target.name)
        return {
            "name": target.name,
            "source": "learned",
            "description": target.description,
            "file": clean_sub,
            "path": sub_path.relative_to(workspace_root).as_posix(),
            "files": [f for f in _list_skill_files(skill_dir)],
            "content": content,
            "sha": checksum(raw_bytes),
            "updated_at": round(sub_path.stat().st_mtime, 3),
            "version_count": len(versions),
            "previous_version_id": snap_id,
        }


def list_deleted_learned_skills_with_history(
    store: ConfigStore, workspace_root: Path | None
) -> list[JsonObject]:
    """列出已删除但仍保留版本快照的自建技能，便于 WebUI 找回回滚。"""
    if workspace_root is None:
        return []
    hist_root = workspace_root / ".skill_history"
    if not hist_root.is_dir() or hist_root.is_symlink():
        return []
    active_names = {
        item.name.casefold() for item in discover_skills(store, workspace_root=workspace_root)
    }
    archived: list[JsonObject] = []
    for entry in sorted(hist_root.iterdir(), key=lambda p: p.name):
        if (
            not entry.is_dir()
            or entry.is_symlink()
            or entry.name.startswith(".")
            or entry.name.casefold() in active_names
        ):
            continue
        try:
            validate_skill_name(entry.name)
            versions = list_skill_versions(workspace_root, entry.name)
        except ValueError:
            continue
        if not versions:
            continue
        latest = versions[0]
        archived.append(
            {
                "name": str(latest.get("name") or entry.name),
                "description": str(latest.get("description") or "已归档的自建技能"),
                "version_count": len(versions),
                "updated_at": latest.get("created_at") or 0,
                "last_action": str(latest.get("action") or "delete"),
            }
        )
    return archived


# ---------- 面向模型的技能工具 ----------


def build_tools(
    get_store: Callable[[], ConfigStore],
    *,
    workspace_root_fn: Callable[[], Path | None] | None = None,
) -> list[ToolDefinition]:
    def _ws_root() -> Path | None:
        if workspace_root_fn is not None:
            return workspace_root_fn()
        store = get_store()
        if not store.settings.workspace.enabled:
            return None
        candidate = Path(store.settings.workspace.root.strip() or "./workspace")
        if not candidate.is_absolute():
            candidate = store.root.parent / candidate
        return candidate.resolve()

    async def load_skill(context: ToolContext, request: LoadSkillInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        store = get_store()
        ws_root = _ws_root()
        target_name = request.name.strip()
        catalog = await asyncio.to_thread(discover_skills, store, workspace_root=ws_root)
        matched = _find_skill_by_name(catalog, target_name)
        if matched is None:
            return ToolResult.failure(
                "未找到指定技能，请核对可用技能列表或用 skill__list 实时查询",
                "SkillNotFound",
            ).model_copy(
                update={
                    "data": {
                        "available_skills": [
                            {
                                "name": item.name,
                                "source": item.source,
                                "description": item.description,
                            }
                            for item in catalog
                        ]
                    }
                }
            )
        base_root = store.root if matched.source == "preset" else ws_root
        if base_root is None:
            return ToolResult.failure("共享工作区未启用，无法加载自建技能", "WorkspaceUnavailable")
        forbid = store.path if matched.source == "preset" else None
        is_dir_skill = PurePosixPath(matched.relative_path).name.upper() == "SKILL.MD"
        sub_file = request.file.strip() if request.file else ""
        if sub_file:
            if not is_dir_skill:
                return ToolResult.failure(
                    "该技能为单文件技能，没有附属参考文件目录",
                    "InvalidOperation",
                )
            try:
                target_rel, ref_path = _resolve_skill_reference(
                    base_root, matched.relative_path, sub_file, forbid_path=forbid
                )
            except ValueError as exc:
                return ToolResult.failure(str(exc), "InvalidArguments")
            if not ref_path.is_file():
                return ToolResult.failure(
                    f"技能 {matched.name} 下不存在附属文件：{sub_file}",
                    "FileNotFound",
                )
            try:
                raw = ref_path.read_bytes()
                if len(raw) > store.settings.runtime.config_text_max_bytes:
                    return ToolResult.failure(
                        "技能附属文件超过配置文本大小上限",
                        "InvalidOperation",
                    )
                content = raw.decode("utf-8-sig")
            except UnicodeError:
                return ToolResult.failure("技能附属文件不是有效的 UTF-8 文本", "InvalidOperation")
            except OSError as exc:
                return ToolResult.failure(
                    f"读取技能附属文件失败（{type(exc).__name__}）", "SkillReadError"
                )
            payload_sub: JsonObject = {
                "name": matched.name,
                "source": matched.source,
                "file": sub_file,
                "path": target_rel,
                "content": content,
            }
            if matched.source == "learned":
                payload_sub["workspace_path"] = target_rel
            return ToolResult.success(payload_sub)

        try:
            resolved = _resolve_root_file(base_root, matched.relative_path, forbid_path=forbid)
            text = resolved.read_text(encoding="utf-8-sig")
        except (ValueError, UnicodeError) as exc:
            return ToolResult.failure(f"技能文档无法读取：{exc}", "InvalidOperation")
        except OSError as exc:
            return ToolResult.failure(
                f"读取技能文档失败（{type(exc).__name__}）", "SkillReadError"
            )
        _, _, body = parse_skill_header(text, matched.name)
        payload: JsonObject = {
            "name": matched.name,
            "source": matched.source,
            "description": matched.description,
            "path": matched.relative_path,
            "instructions": body.strip() or text.strip(),
        }
        if matched.source == "learned":
            payload["workspace_dir"] = PurePosixPath(matched.relative_path).parent.as_posix()
        if is_dir_skill:
            ref_files = _list_skill_files(resolved.parent)
            if ref_files:
                payload["files"] = [item for item in ref_files]
        return ToolResult.success(payload)

    async def list_skills(context: ToolContext, request: ListSkillsInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        store = get_store()
        ws_root = _ws_root()
        catalog = await asyncio.to_thread(discover_skills, store, workspace_root=ws_root)
        q = request.query.strip().casefold()
        terms = [part for part in q.replace("，", " ").replace(",", " ").split() if part]
        items: list[JsonValue] = []
        for skill in catalog:
            if request.source != "all" and skill.source != request.source:
                continue
            if terms:
                hay = f"{skill.name} {skill.description} {' '.join(skill.files)}".casefold()
                if not all(term in hay for term in terms):
                    continue
            entry: JsonObject = {
                "name": skill.name,
                "source": skill.source,
                "description": skill.description,
                "path": skill.relative_path,
                "files": [f for f in skill.files],
                "updated_at": round(skill.updated_at, 3),
            }
            items.append(entry)
        return ToolResult.success({"skills": items, "total": len(items)})

    async def save_skill(context: ToolContext, request: SaveSkillInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := context.recheck():
            return denied
        store = get_store()
        ws_root = _ws_root()
        if ws_root is None:
            return ToolResult.failure("尚未启用共享工作区，无法沉淀自建技能", "WorkspaceUnavailable")
        author = (
            f"subagent:{context.subagent_id}"
            if context.is_subagent and context.subagent_id
            else "main"
        )
        try:
            data = await asyncio.to_thread(
                save_learned_skill,
                store,
                ws_root,
                name=request.name,
                description=request.description,
                instructions=request.instructions,
                files=request.files,
                remove_files=request.remove_files,
                merge_from=request.merge_from,
                reason=request.reason,
                author=author,
            )
            return ToolResult.success(data)
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")
        except OSError as exc:
            return ToolResult.failure(f"保存自建技能失败（{type(exc).__name__}）", "SkillWriteError")

    async def delete_skill(context: ToolContext, request: DeleteSkillInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := context.recheck():
            return denied
        store = get_store()
        ws_root = _ws_root()
        if ws_root is None:
            return ToolResult.failure("尚未启用共享工作区，无法删除自建技能", "WorkspaceUnavailable")
        author = (
            f"subagent:{context.subagent_id}"
            if context.is_subagent and context.subagent_id
            else "main"
        )
        try:
            data = await asyncio.to_thread(
                delete_learned_skill,
                store,
                ws_root,
                name=request.name,
                reason=request.reason,
                author=author,
            )
            return ToolResult.success(data)
        except FileNotFoundError as exc:
            return ToolResult.failure(str(exc), "SkillNotFound")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidOperation")
        except OSError as exc:
            return ToolResult.failure(f"删除自建技能失败（{type(exc).__name__}）", "SkillWriteError")

    return [
        ToolDefinition(
            SKILL_TOOL_NAME,
            "按名称读取预设或自建专项技能文档（操作步骤、脚本模板与排错经验）；目录型技能可传 file 读取附属参考文件或脚本。",
            "skills",
            model_binding(LoadSkillInput, load_skill),
            concurrency_safe=True,
            title="读取技能规范",
        ),
        ToolDefinition(
            SKILL_LIST_TOOL_NAME,
            "实时扫描并列出全部维护者预设技能与工作区自建技能（支持按关键词与来源筛选），热会话可即时发现新增技能。",
            "skills",
            model_binding(ListSkillsInput, list_skills),
            concurrency_safe=True,
            title="列出可用技能",
        ),
        ToolDefinition(
            SKILL_SAVE_TOOL_NAME,
            "在共享工作区 skills/ 下创建、更新或合并模型自建技能（支持附带可复用脚本与参考文档）；禁止覆盖维护者预设技能，修改前自动保存历史版本快照。",
            "skills",
            model_binding(SaveSkillInput, save_skill),
            requires=("workspace__write_file",),
            title="沉淀或修订自建技能",
        ),
        ToolDefinition(
            SKILL_DELETE_TOOL_NAME,
            "删除过时或不再需要的自建技能（禁止删除维护者预设技能；删除前自动留存历史快照可在控制台回滚找回）。",
            "skills",
            model_binding(DeleteSkillInput, delete_skill),
            requires=("workspace__write_file",),
            title="删除自建技能",
        ),
    ]
