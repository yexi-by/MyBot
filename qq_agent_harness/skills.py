"""配置目录内的按需技能（Skill）扫描与加载；纯文本驱动，不执行任意代码。"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from pydantic import Field

from .configuration import ConfigStore
from .contracts import JsonObject, Model, ToolContext, ToolDefinition, ToolResult, model_binding

logger = logging.getLogger(__name__)

CATEGORY_LABELS = {"skills": "技能规范"}
SKILL_TOOL_NAME = "skill__load"
_BLOCK_HEADER_RE = re.compile(r"^([>|])([1-9]?)([+-]?)(?:\s+#.*)?$")
_KEY_LINE_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:(.*)$")


@dataclass(frozen=True)
class SkillSummary:
    name: str
    description: str
    relative_path: str


class LoadSkillInput(Model):
    name: str = Field(
        min_length=1,
        max_length=120,
        description="要加载的技能名称（来自上下文中的可用技能目录）",
    )
    file: str | None = Field(
        default=None,
        max_length=256,
        description="可选：读取目录型技能（skills/<name>/）下的附属参考文件相对路径",
    )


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
            indent = int(indent_hint) if indent_hint else (min(non_empty_indents) if non_empty_indents else 0)
            dedented = [line[indent:] if len(line) >= indent else line.lstrip(" ") for line in block_raw]
            while chomp != "+" and dedented and dedented[-1] == "":
                dedented.pop()
            value = _fold_block_lines(dedented) if style == ">" else "\n".join(dedented)
            fields[key] = value.strip() if chomp != "+" else value.rstrip(" ")
            continue

        # 收集后续缩进续行（纯文本多行或跨行引号标量）。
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


def _list_skill_files(skill_dir: Path) -> list[str]:
    """列出目录型技能下可供按需读取的附属参考文件（不跟随符号链接）。"""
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


def _resolve_skill_reference(store: ConfigStore, skill_rel: str, sub_file: str) -> tuple[str, Path]:
    if "\\" in sub_file or "\x00" in sub_file or ":" in sub_file or sub_file.startswith("/"):
        raise ValueError("附属文件路径必须是技能目录内的相对 POSIX 路径")
    sub_posix = PurePosixPath(sub_file)
    if sub_posix.is_absolute() or ".." in sub_posix.parts or not sub_posix.parts:
        raise ValueError("附属文件路径不能越出技能目录")
    skill_dir_rel = PurePosixPath(skill_rel).parent
    target_rel = (skill_dir_rel / sub_posix).as_posix()
    resolved = store.resolve_file(target_rel)
    skills_root = (store.root / "skills").resolve()
    skill_dir_resolved = (store.root / skill_dir_rel).resolve()
    if (
        resolved == store.path
        or not resolved.is_relative_to(skills_root)
        or not resolved.is_relative_to(skill_dir_resolved)
        or resolved == skill_dir_resolved
    ):
        raise ValueError("附属文件路径超出允许的技能目录范围")
    probe = store.root / skill_dir_rel
    for part in sub_posix.parts:
        probe = probe / part
        if probe.is_symlink():
            raise ValueError("技能附属文件不允许跟随符号链接")
    return target_rel, resolved


def discover_skills(store: ConfigStore) -> list[SkillSummary]:
    """扫描配置目录 skills/ 下的 Markdown 技能文档，不跟随符号链接。"""
    skills_dir = store.root / "skills"
    if not skills_dir.is_dir() or skills_dir.is_symlink():
        return []
    found: dict[str, SkillSummary] = {}
    candidates: list[Path] = []
    for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink():
            logger.warning("skill_skipped_symlink: %s", entry.name)
            continue
        if entry.is_file() and entry.suffix.lower() == ".md":
            candidates.append(entry)
        elif entry.is_dir():
            skill_md = entry / "SKILL.md"
            if skill_md.is_symlink():
                logger.warning("skill_skipped_symlink: %s/SKILL.md", entry.name)
            elif skill_md.is_file():
                candidates.append(skill_md)
    for path in candidates:
        rel = path.relative_to(store.root).as_posix()
        try:
            resolved = store.resolve_file(rel)
            if resolved == store.path:
                logger.warning("skill_skipped_config_path: %s", rel)
                continue
            raw = resolved.read_bytes()
            if len(raw) > store.settings.runtime.config_text_max_bytes:
                logger.warning(
                    "skill_skipped_too_large: %s (%d bytes)",
                    rel,
                    len(raw),
                )
                continue
            text = raw.decode("utf-8-sig")
        except (ValueError, OSError, UnicodeError) as exc:
            logger.warning("skill_skipped_invalid: %s (%s)", rel, type(exc).__name__)
            continue
        fallback = path.parent.name if path.name.upper() == "SKILL.MD" else path.stem
        name, description, _ = parse_skill_header(text, fallback)
        if not name:
            logger.warning("skill_skipped_empty_name: %s", rel)
            continue
        if name in found:
            logger.warning(
                "skill_skipped_duplicate: %s (%s 已由 %s 注册)",
                rel,
                name,
                found[name].relative_path,
            )
            continue
        found[name] = SkillSummary(name=name, description=description, relative_path=rel)
    return [found[key] for key in sorted(found)]


def build_tools(get_store: Callable[[], ConfigStore]) -> list[ToolDefinition]:
    async def load_skill(context: ToolContext, request: LoadSkillInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        store = get_store()
        target_name = request.name.strip()
        catalog = discover_skills(store)
        matched = next(
            (
                item
                for item in catalog
                if item.name == target_name or item.name.casefold() == target_name.casefold()
            ),
            None,
        )
        if matched is None:
            return ToolResult.failure(
                "未找到指定技能，请核对可用技能列表",
                "SkillNotFound",
            ).model_copy(
                update={
                    "data": {
                        "available_skills": [
                            {"name": item.name, "description": item.description} for item in catalog
                        ]
                    }
                }
            )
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
                    store, matched.relative_path, sub_file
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
            return ToolResult.success(
                {
                    "name": matched.name,
                    "file": sub_file,
                    "path": target_rel,
                    "content": content,
                }
            )

        resolved = store.resolve_file(matched.relative_path)
        text = resolved.read_text(encoding="utf-8-sig")
        _, _, body = parse_skill_header(text, matched.name)
        payload: JsonObject = {
            "name": matched.name,
            "description": matched.description,
            "path": matched.relative_path,
            "instructions": body.strip() or text.strip(),
        }
        if is_dir_skill:
            ref_files = _list_skill_files(resolved.parent)
            if ref_files:
                payload["files"] = [item for item in ref_files]
        return ToolResult.success(payload)

    return [
        ToolDefinition(
            SKILL_TOOL_NAME,
            "按名称读取专项技能文档（操作步骤、脚本模板与约定）；目录型技能可传 file 读取附属参考文件。",
            "skills",
            model_binding(LoadSkillInput, load_skill),
            concurrency_safe=True,
            title="读取技能规范",
        )
    ]
