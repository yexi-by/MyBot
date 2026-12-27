"""按群授权的完整工具定义与执行共用同一目录；扩展工具仅在总量超阈值时走静态代理。"""

import asyncio
import copy
import re
from collections.abc import Callable, Mapping
from dataclasses import replace

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as SchemaError
from pydantic import ValidationError

from .contracts import (
    ConversationScope,
    JsonObject,
    JsonValue,
    ToolContext,
    ToolDefinition,
    ToolResult,
    check_tool_schema,
    provider_schema,
    sanitize_error_text,
)
from .settings import MyBotSettings, Policy
from .spill import DEFAULT_SPILL_READ_LIMIT, MAX_SPILL_READ_LIMIT

_SEARCH_TOOL_NAME = "qq__search_tools"
_CALL_TOOL_NAME = "qq__call_tool"
_READ_SPILL_TOOL_NAME = "qq__read_spill"
META_TOOL_NAMES = frozenset({_SEARCH_TOOL_NAME, _CALL_TOOL_NAME, _READ_SPILL_TOOL_NAME})
_DEFER_FOLD_THRESHOLD = 32
_MAX_FULL_SCHEMAS_PER_SEARCH = 32
_MAX_INLINE_SCHEMAS_EMPTY_QUERY = 32

_SEARCH_TOOL_DEFINITION: JsonObject = {
    "name": _SEARCH_TOOL_NAME,
    "description": (
        "搜索未在顶层直接展示的扩展工具（如群管禁言/踢人/设管理员、发群公告、群待办、"
        "群相册、群文件管理、加群审批、账号资料，以及按需延迟加载的 MCP 工具）。"
        "返回匹配工具的参数定义，随后通过 qq__call_tool 调用；留空列出扩展工具索引。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "搜索关键词（如“禁言”“公告”“scrape”）；留空返回可用扩展工具目录",
            },
            "category": {
                "type": "string",
                "description": "按分类筛选（如 members、groups、notices、files、albums、contacts、account、utilities、system、mcp.<服务名>）",
            },
        },
        "additionalProperties": False,
    },
}

_CALL_TOOL_DEFINITION: JsonObject = {
    "name": _CALL_TOOL_NAME,
    "description": (
        "调用通过 qq__search_tools 查找到的扩展工具或延迟 MCP 工具。"
        "不会改动顶层工具列表，支持只读并发与完整权限校验。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "minLength": 1,
                "description": "目标工具完整名称（如 qq__set_group_ban 或 mcp__firecrawl__firecrawl_search）",
            },
            "arguments": {
                "type": "object",
                "description": "传给目标工具的 JSON 参数对象；无参数时可传 {} 或省略",
            },
        },
        "required": ["name"],
        "additionalProperties": False,
    },
}

_READ_SPILL_TOOL_DEFINITION: JsonObject = {
    "name": _READ_SPILL_TOOL_NAME,
    "description": "按字符偏移分段读取此前超长被截断转存的完整工具输出（传入回执中的 spill_id）。",
    "parameters": {
        "type": "object",
        "properties": {
            "spill_id": {
                "type": "string",
                "minLength": 1,
                "description": "截断回执中返回的 spill_id",
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "description": "起始字符偏移，默认 0",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_SPILL_READ_LIMIT,
                "description": f"本次读取的最大字符数（1–{MAX_SPILL_READ_LIMIT}，默认 {DEFAULT_SPILL_READ_LIMIT}）",
            },
        },
        "required": ["spill_id"],
        "additionalProperties": False,
    },
}

def _make_meta_validator(definition: JsonObject) -> Draft202012Validator:
    params = definition["parameters"]
    assert isinstance(params, dict)
    return Draft202012Validator(params)


_META_VALIDATORS: dict[str, Draft202012Validator] = {
    _SEARCH_TOOL_NAME: _make_meta_validator(_SEARCH_TOOL_DEFINITION),
    _CALL_TOOL_NAME: _make_meta_validator(_CALL_TOOL_DEFINITION),
    _READ_SPILL_TOOL_NAME: _make_meta_validator(_READ_SPILL_TOOL_DEFINITION),
}

_SYNONYMS: dict[str, tuple[str, ...]] = {
    "mute": ("ban", "禁言"),
    "unmute": ("ban", "禁言"),
    "silence": ("ban", "禁言"),
    "gag": ("ban", "禁言"),
    "recall": ("delete", "撤回"),
    "revoke": ("delete", "撤回"),
    "unsend": ("delete", "撤回"),
    "withdraw": ("delete", "撤回"),
    "react": ("emoji_like", "emoji", "表情回应", "贴表情"),
    "reaction": ("emoji_like", "emoji", "表情回应"),
    "pin": ("essence", "精华"),
    "unpin": ("essence", "精华"),
    "announce": ("notice", "公告"),
    "announcement": ("notice", "公告"),
    "bulletin": ("notice", "公告"),
    "remove": ("delete", "kick", "删", "踢"),
    "admin": ("admin", "管理员"),
    "title": ("special_title", "头衔"),
    "nickname": ("card", "名片", "昵称"),
    "nick": ("card", "名片", "昵称"),
    "photo": ("album", "image", "相册", "图"),
    "approve": ("add_request", "审批", "同意"),
    "reject": ("add_request", "拒绝", "审批"),
    "voice": ("ai_record", "ai_characters", "record", "语音"),
    "tts": ("ai_record", "ai_characters", "语音"),
    "profile": ("stranger", "info", "资料"),
    "禁言": ("ban",),
    "解禁": ("ban",),
    "撤回": ("delete",),
    "贴表情": ("emoji_like",),
    "回应": ("emoji_like",),
    "置顶": ("essence",),
    "精华": ("essence",),
    "群公告": ("notice",),
    "头衔": ("special_title",),
    "群名片": ("card",),
}


def _short_desc(text: str, limit: int = 140) -> str:
    cleaned = " ".join(text.split())
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "…"


def _ascii_stems(term: str) -> list[str]:
    if not term.isascii() or len(term) < 4:
        return []
    stems: list[str] = []
    if term.endswith("ies") and len(term) > 4:
        stems.append(term[:-3] + "y")
    for suffix in ("ing", "ed", "es", "s"):
        if term.endswith(suffix) and len(term) - len(suffix) >= 3:
            base = term[: -len(suffix)]
            stems.append(base)
            if suffix in ("ing", "ed"):
                stems.append(base + "e")
                if len(base) >= 4 and base[-1] == base[-2]:
                    stems.append(base[:-1])
    return list(dict.fromkeys(stems))


def _match_score(haystack: str, raw_query: str, terms: list[str]) -> int:
    score = 0
    if raw_query in haystack:
        score += 100
    for term in terms:
        if term in haystack:
            score += 25
            continue
        sub_tokens = [part for part in re.split(r"[_\-./]+", term) if part]
        if len(sub_tokens) > 1 and all(part in haystack for part in sub_tokens):
            score += 20
            continue
        matched_alias = False
        candidates = [term, *_ascii_stems(term)]
        for stem in candidates[1:]:
            if stem in haystack:
                score += 18
                matched_alias = True
                break
        if not matched_alias:
            for cand in candidates:
                aliases = _SYNONYMS.get(cand)
                if aliases and any(alias in haystack for alias in aliases):
                    score += 15
                    matched_alias = True
                    break
        if matched_alias:
            continue
        if len(term) >= 4 and term.isascii():
            # 英文较长词支持前缀子串匹配（如 notif -> notice/notify）。
            prefix = term[: max(4, len(term) - 2)]
            if prefix in haystack:
                score += 8
        elif len(term) >= 3:
            for index in range(len(term) - 1):
                piece = term[index : index + 2]
                if not piece.isascii() and piece in haystack:
                    score += 5
    return score


def _format_schema_error(error: SchemaError) -> tuple[str, JsonObject]:
    raw_msg = error.message
    if isinstance(error.instance, str) and len(error.instance) > 64:
        raw_msg = raw_msg.replace(repr(error.instance), f"<str len={len(error.instance)}>")
    detail = sanitize_error_text(raw_msg)
    path_parts = [str(part) for part in error.absolute_path]
    field_path = ".".join(path_parts)
    message = f"参数校验失败（{field_path}）：{detail}" if field_path else f"参数校验失败：{detail}"
    problem: JsonObject = {
        "path": [part for part in path_parts],
        "validator": str(error.validator),
        "message": detail,
    }
    return message, problem


def _validate_meta_args(
    tool_name: str,
    arguments: JsonObject,
    *,
    nullable_keys: frozenset[str] = frozenset(),
    non_blank_keys: tuple[str, ...] = (),
) -> tuple[JsonObject, ToolResult | None]:
    cleaned: JsonObject = {
        k: v for k, v in arguments.items() if not (v is None and k in nullable_keys)
    }
    try:
        _META_VALIDATORS[tool_name].validate(cleaned)
    except SchemaError as error:
        message, problem = _format_schema_error(error)
        return cleaned, ToolResult(
            status="error",
            error_type="InvalidArguments",
            message=message,
            data={"tool": tool_name, "problems": [problem]},
        )
    for key in non_blank_keys:
        val = cleaned.get(key)
        if not isinstance(val, str) or not val.strip():
            return cleaned, ToolResult(
                status="error",
                error_type="InvalidArguments",
                message=f"参数校验失败（{key}）：不能为空白字符串",
                data={
                    "tool": tool_name,
                    "problems": [{"path": [key], "validator": "minLength", "message": "不能为空白"}],
                },
            )
    return cleaned, None


def values_at(value: JsonValue, parts: list[str]) -> list[JsonValue]:
    if not parts:
        return [value]
    head, *tail = parts
    if head == "*" and isinstance(value, (list, dict)):
        items = value if isinstance(value, list) else value.values()
        return [result for item in items for result in values_at(item, tail)]
    if isinstance(value, dict) and head in value:
        return values_at(value[head], tail)
    if isinstance(value, list) and head.isdigit() and int(head) < len(value):
        return values_at(value[int(head)], tail)
    return []


def has_at_all(value: JsonValue) -> bool:
    if isinstance(value, dict):
        if value.get("type") == "at" or value.get("kind") == "at":
            data = value.get("data", value)
            if (
                isinstance(data, dict)
                and str(data.get("qq", data.get("user_id", ""))).strip().casefold() == "all"
            ):
                return True
        return any(has_at_all(item) for item in value.values())
    return isinstance(value, list) and any(has_at_all(item) for item in value)


class ToolRegistry:
    def __init__(self, settings: Callable[[], MyBotSettings]) -> None:
        self.settings = settings
        self.tools: dict[str, ToolDefinition] = {}
        # 分类 ID 到控制台名称；插入顺序即展示顺序。
        self.category_labels: dict[str, str] = {}

    def add(self, tool: ToolDefinition) -> None:
        if tool.name in self.tools:
            raise ValueError(f"工具名称重复：{tool.name}")
        check_tool_schema(tool.parameters)
        self.tools[tool.name] = tool

    def describe_categories(self, labels: Mapping[str, str]) -> None:
        self.category_labels.update(labels)

    def category_label(self, category: str) -> str:
        if category in self.category_labels:
            return self.category_labels[category]
        if category.startswith("mcp."):
            return "MCP · " + category.removeprefix("mcp.")
        return category

    def remove_prefix(self, prefix: str) -> None:
        for name in list(self.tools):
            if name.startswith(prefix):
                del self.tools[name]

    def policy(self, scope: ConversationScope) -> Policy:
        return self.settings().conversation(scope).policy

    def permitted(
        self,
        scope: ConversationScope,
        tool: ToolDefinition,
        *,
        tool_filter: Callable[[ToolDefinition], bool] | None = None,
    ) -> tuple[bool, str]:
        conversation = self.settings().conversation(scope)
        if not conversation.enabled:
            return False, "当前会话未启用"
        if tool.name.startswith("workspace__") and not self.settings().workspace.enabled:
            return False, "尚未启用共享工作区"
        if tool.name.startswith("memory__"):
            mem = self.settings().memory
            if not mem.enabled:
                return False, "尚未启用长期记忆"
            if not mem.root.strip() and not self.settings().workspace.enabled:
                return False, "尚未启用共享工作区且未配置独立记忆目录"
        if tool.name == "qq__search_history":
            mem = self.settings().memory
            if not mem.enabled or not mem.archive_messages:
                return False, "尚未启用本地历史消息归档检索"
            if not mem.root.strip() and not self.settings().workspace.enabled:
                return False, "尚未启用共享工作区且未配置独立记忆目录"
        if tool.name.startswith("image__"):
            image = self.settings().image
            if not image.enabled:
                return False, "尚未启用图像生成"
            if not image.base_url.strip() or not image.model.strip():
                return False, "图像生成尚未配置接口地址或模型名称"
        if tool.name.startswith("video__"):
            video = self.settings().video
            if not video.enabled:
                return False, "尚未启用视频生成"
            if not video.base_url.strip() or not video.model.strip():
                return False, "视频生成尚未配置接口地址或模型名称"
        if tool.scope not in ("both", "account", scope.kind):
            return False, "工具不适用于当前会话类型"
        policy = conversation.policy
        allowed = policy.tools.get(tool.name, policy.categories.get(tool.category, False))
        for dependency in tool.requires:
            prerequisite = self.tools.get(dependency)
            if prerequisite is None:
                return False, f"还需开放 {dependency}"
            if tool_filter is not None and not tool_filter(prerequisite):
                return False, f"当前执行上下文不允许前置依赖工具 {dependency}"
            if not self.permitted(scope, prerequisite, tool_filter=tool_filter)[0]:
                return False, f"还需开放 {dependency}"
        return allowed, "" if allowed else "当前会话未开放此能力"

    def _permitted_tools(
        self,
        scope: ConversationScope,
        *,
        tool_filter: Callable[[ToolDefinition], bool] | None = None,
    ) -> list[ToolDefinition]:
        return [
            self.tools[name]
            for name in sorted(self.tools)
            if (tool_filter is None or tool_filter(self.tools[name]))
            and self.permitted(scope, self.tools[name], tool_filter=tool_filter)[0]
        ]

    @staticmethod
    def _should_fold_deferred(permitted_tools: list[ToolDefinition]) -> bool:
        """仅当会话允许的工具总数超过阈值时折叠 deferred 工具；小策略直接暴露原生 Schema。"""
        return len(permitted_tools) > _DEFER_FOLD_THRESHOLD and any(
            tool.deferred for tool in permitted_tools
        )

    def definitions(
        self,
        context: ToolContext,
        *,
        tool_filter: Callable[[ToolDefinition], bool] | None = None,
    ) -> list[JsonObject]:
        """返回会话期间严格静态不变的顶层工具定义，保护上游 KV 前缀缓存。"""
        permitted_tools = self._permitted_tools(context.scope, tool_filter=tool_filter)
        fold = self._should_fold_deferred(permitted_tools)
        result: list[JsonObject] = [
            self.definition(tool, context.scope)
            for tool in permitted_tools
            if not (fold and tool.deferred)
        ]
        if fold:
            if _SEARCH_TOOL_NAME not in self.tools:
                result.append(copy.deepcopy(_SEARCH_TOOL_DEFINITION))
            if _CALL_TOOL_NAME not in self.tools:
                result.append(copy.deepcopy(_CALL_TOOL_DEFINITION))
        if (
            context.spill_store is not None
            and self.settings().conversation(context.scope).enabled
            and _READ_SPILL_TOOL_NAME not in self.tools
        ):
            result.append(copy.deepcopy(_READ_SPILL_TOOL_DEFINITION))
        return result

    def is_concurrency_safe(
        self,
        name: str,
        arguments: JsonObject,
        *,
        tool_filter: Callable[[ToolDefinition], bool] | None = None,
    ) -> bool:
        if name in (_SEARCH_TOOL_NAME, _READ_SPILL_TOOL_NAME) and name not in self.tools:
            return True
        if name == _CALL_TOOL_NAME and name not in self.tools:
            cleaned, err = _validate_meta_args(
                _CALL_TOOL_NAME,
                arguments,
                nullable_keys=frozenset({"arguments"}),
                non_blank_keys=("name",),
            )
            if err is not None:
                return False
            name = str(cleaned["name"]).strip()
        tool = self.tools.get(name)
        if tool is None or not tool.concurrency_safe:
            return False
        return tool_filter is None or tool_filter(tool)

    def is_disallowed_by_filter(
        self,
        name: str,
        arguments: JsonObject,
        *,
        tool_filter: Callable[[ToolDefinition], bool] | None = None,
    ) -> bool:
        if tool_filter is None:
            return False
        if name in (_SEARCH_TOOL_NAME, _READ_SPILL_TOOL_NAME) and name not in self.tools:
            return False
        if name == _CALL_TOOL_NAME and name not in self.tools:
            target_name = arguments.get("name")
            if not isinstance(target_name, str) or not target_name.strip():
                return False
            name = target_name.strip()
        tool = self.tools.get(name)
        return tool is not None and not tool_filter(tool)

    def _search_tools(
        self,
        context: ToolContext,
        arguments: JsonObject,
        *,
        tool_filter: Callable[[ToolDefinition], bool] | None = None,
    ) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="本轮已停止")
        cleaned, err = _validate_meta_args(
            _SEARCH_TOOL_NAME,
            arguments,
            nullable_keys=frozenset({"query", "category"}),
        )
        if err is not None:
            return err
        query = str(cleaned.get("query", "")).strip().casefold()
        category = str(cleaned.get("category", "")).strip().casefold()
        terms = [
            part
            for part in query.replace("，", " ").replace(",", " ").replace("、", " ").split()
            if part
        ]
        permitted_tools = self._permitted_tools(context.scope, tool_filter=tool_filter)
        deferred_tools = [tool for tool in permitted_tools if tool.deferred]
        if not query and not category:
            if len(deferred_tools) <= _MAX_INLINE_SCHEMAS_EMPTY_QUERY:
                return ToolResult.success(
                    {
                        "matched": [
                            {
                                **self.definition(tool, context.scope),
                                "title": tool.title or tool.name,
                                "category": tool.category,
                            }
                            for tool in deferred_tools
                        ],
                        "total_matched": len(deferred_tools),
                        "usage": "使用 qq__call_tool(name=..., arguments={...}) 调用以上扩展工具。",
                    }
                )
            return ToolResult.success(
                {
                    "available_tools": [
                        {
                            "name": tool.name,
                            "title": tool.title or tool.name,
                            "category": tool.category,
                            "description": _short_desc(tool.description),
                        }
                        for tool in deferred_tools
                    ],
                    "total_available": len(deferred_tools),
                    "usage": "请传入更具体的 query 关键词查看对应工具完整参数，再用 qq__call_tool 调用。",
                }
            )
        scored: list[tuple[int, ToolDefinition]] = []
        for tool in permitted_tools:
            cat_label = self.category_label(tool.category).casefold()
            if category and category not in tool.category.casefold() and category not in cat_label:
                continue
            if not terms:
                scored.append((10, tool))
                continue
            haystack = (
                f"{tool.name} {tool.title} {tool.description} {tool.category} {cat_label}"
            ).casefold()
            score = _match_score(haystack, query, terms)
            if score > 0:
                scored.append((score, tool))
        scored.sort(key=lambda item: (-item[0], not item[1].deferred, item[1].name))
        matched = [tool for _, tool in scored]
        full_slice = matched[:_MAX_FULL_SCHEMAS_PER_SEARCH]
        overflow = matched[_MAX_FULL_SCHEMAS_PER_SEARCH:]
        payload: JsonObject = {
            "matched": [
                {
                    **self.definition(tool, context.scope),
                    "title": tool.title or tool.name,
                    "category": tool.category,
                    "deferred": tool.deferred,
                }
                for tool in full_slice
            ],
            "total_matched": len(matched),
            "usage": "扩展工具请通过 qq__call_tool(name=..., arguments={...}) 调用。",
        }
        if overflow:
            payload["more_tools"] = [
                {
                    "name": tool.name,
                    "title": tool.title or tool.name,
                    "category": tool.category,
                    "description": _short_desc(tool.description),
                }
                for tool in overflow
            ]
            payload["hint"] = (
                f"共匹配 {len(matched)} 项，已展开前 {len(full_slice)} 项完整参数；"
                "如需其余工具的完整参数，请用更精确的 query 关键词检索。"
            )
        if not matched:
            payload["available_tools"] = [
                {
                    "name": tool.name,
                    "title": tool.title or tool.name,
                    "category": tool.category,
                }
                for tool in deferred_tools
            ]
        return ToolResult.success(payload)

    async def _call_tool(
        self,
        context: ToolContext,
        arguments: JsonObject,
        *,
        tool_filter: Callable[[ToolDefinition], bool] | None = None,
    ) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="本轮已停止")
        cleaned, err = _validate_meta_args(
            _CALL_TOOL_NAME,
            arguments,
            nullable_keys=frozenset({"arguments"}),
            non_blank_keys=("name",),
        )
        if err is not None:
            return err
        target_name = str(cleaned["name"]).strip()
        if target_name in META_TOOL_NAMES and target_name not in self.tools:
            return ToolResult.failure("不能通过 qq__call_tool 递归调用元工具", "InvalidArguments")
        raw_args = cleaned.get("arguments")
        target_args: JsonObject = dict(raw_args) if isinstance(raw_args, dict) else {}
        return await self.execute(context, target_name, target_args, tool_filter=tool_filter)

    def _read_spill(self, context: ToolContext, arguments: JsonObject) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="本轮已停止")
        if not self.settings().conversation(context.scope).enabled:
            return ToolResult.failure("当前会话未启用", "PermissionDenied")
        if context.spill_store is None:
            return ToolResult.failure("当前会话未启用工具输出溢写缓冲", "ToolUnavailable")
        cleaned, err = _validate_meta_args(
            _READ_SPILL_TOOL_NAME,
            arguments,
            non_blank_keys=("spill_id",),
        )
        if err is not None:
            return err
        spill_id = str(cleaned["spill_id"]).strip()
        raw_offset = cleaned.get("offset", 0)
        raw_limit = cleaned.get("limit", DEFAULT_SPILL_READ_LIMIT)
        assert isinstance(raw_offset, int) and isinstance(raw_limit, int)
        chunk = context.spill_store.read(spill_id, offset=raw_offset, limit=raw_limit)
        if chunk is None:
            return ToolResult.failure(
                f"未找到溢写输出 {spill_id}（可能不存在或已因容量回收）",
                "NotFound",
            )
        return ToolResult.success(chunk)

    def definition(self, tool: ToolDefinition, scope: ConversationScope) -> JsonObject:
        parameters = provider_schema(tool.parameters)
        if tool.cross_scope:
            properties = parameters.get("properties")
            if isinstance(properties, dict):
                policy = self.policy(scope)
                if tool.scope in ("both", "group") and policy.cross_groups:
                    properties["target_group_id"] = {
                        "type": "string",
                        "enum": [name for name in sorted(policy.cross_groups)],
                        "description": "跨群目标；省略表示当前会话",
                    }
                if tool.scope in ("both", "private") and policy.cross_private:
                    properties["target_user_id"] = {
                        "type": "string",
                        "minLength": 1,
                        "description": "跨私聊目标 QQ 号；省略表示当前会话",
                    }
        return {"name": tool.name, "description": tool.description, "parameters": parameters}

    def authorize(
        self,
        scope: ConversationScope,
        tool: ToolDefinition,
        args: JsonObject,
        target: ConversationScope | None = None,
    ) -> ToolResult | None:
        permitted, reason = self.permitted(scope, tool)
        if not permitted or tool.name not in self.tools:
            return ToolResult.failure(reason or "工具已经移除", "PermissionDenied")
        target = target or scope
        policy = self.policy(scope)
        if target != scope:
            if target.kind == "group" and target.peer_id not in policy.cross_groups:
                return ToolResult.failure("当前策略未允许此跨群目标", "PermissionDenied")
            if target.kind == "private" and not policy.cross_private:
                return ToolResult.failure("当前策略未允许跨私聊", "PermissionDenied")
        if tool.scope not in ("both", "account", target.kind):
            return ToolResult.failure("工具不适用于目标会话类型", "PermissionDenied")
        name = tool.name
        if name == "qq__send_message" and has_at_all(args) and not policy.allow_at_all:
            return ToolResult.failure("当前群未允许 @全体", "PermissionDenied")
        for path, rule in policy.parameters.get(name, {}).items():
            for value in values_at(args, path.split(".")):
                if rule.allowed is not None and value not in rule.allowed:
                    return ToolResult.failure(f"参数 {path} 不在允许范围", "PermissionDenied")
                if rule.minimum is not None and (
                    not isinstance(value, (int, float))
                    or isinstance(value, bool)
                    or value < rule.minimum
                ):
                    return ToolResult.failure(
                        f"参数 {path} 不能小于 {rule.minimum}", "PermissionDenied"
                    )
                if rule.maximum is not None and (
                    not isinstance(value, (int, float))
                    or isinstance(value, bool)
                    or value > rule.maximum
                ):
                    return ToolResult.failure(
                        f"参数 {path} 不能大于 {rule.maximum}", "PermissionDenied"
                    )
                if rule.max_length is not None and (
                    not isinstance(value, (str, list, dict)) or len(value) > rule.max_length
                ):
                    return ToolResult.failure(
                        f"参数 {path} 长度不能超过 {rule.max_length}", "PermissionDenied"
                    )
        return None

    def invalid_arguments(
        self,
        scope: ConversationScope,
        tool: ToolDefinition,
        message: str,
        problems: JsonValue = None,
    ) -> ToolResult:
        _ = scope
        data: JsonObject = {"tool": tool.name}
        if problems is not None:
            data["problems"] = problems
        return ToolResult(
            status="error",
            error_type="InvalidArguments",
            message=message,
            data=data,
        )

    async def execute(
        self,
        context: ToolContext,
        name: str,
        arguments: JsonObject,
        *,
        tool_filter: Callable[[ToolDefinition], bool] | None = None,
    ) -> ToolResult:
        if name == _SEARCH_TOOL_NAME and name not in self.tools:
            return self._search_tools(context, arguments, tool_filter=tool_filter)
        if name == _CALL_TOOL_NAME and name not in self.tools:
            return await self._call_tool(context, arguments, tool_filter=tool_filter)
        if name == _READ_SPILL_TOOL_NAME and name not in self.tools:
            return self._read_spill(context, arguments)
        tool = self.tools.get(name)
        if not tool:
            return ToolResult.failure("工具不存在，请使用当前提供的工具", "ToolNotFound")
        if tool_filter is not None and not tool_filter(tool):
            return ToolResult.failure(
                "当前执行上下文不允许调用该工具（对外发送或群管请交回主会话执行）",
                "PermissionDenied",
            )
        permitted, reason = self.permitted(context.scope, tool, tool_filter=tool_filter)
        if not permitted:
            return ToolResult.failure(reason, "PermissionDenied")
        if context.cancelled():
            return ToolResult(status="cancelled", message="本轮已停止")
        policy = self.policy(context.scope)
        args = copy.deepcopy(arguments)
        target = context.scope
        if tool.cross_scope:
            group = args.pop("target_group_id", None)
            user = args.pop("target_user_id", None)
            if group and user:
                return ToolResult.failure("不能同时指定群和私聊目标")
            if group:
                if (
                    not isinstance(group, str)
                    or (group != context.scope.peer_id or context.scope.kind != "group")
                    and group not in policy.cross_groups
                ):
                    return ToolResult.failure("当前群策略未允许此跨群目标", "PermissionDenied")
                target = ConversationScope(bot_id=context.scope.bot_id, kind="group", peer_id=group)
            if user:
                if (
                    not isinstance(user, str)
                    or (user != context.scope.peer_id or context.scope.kind != "private")
                    and not policy.cross_private
                ):
                    return ToolResult.failure("当前会话策略未允许跨私聊", "PermissionDenied")
                target = ConversationScope(
                    bot_id=context.scope.bot_id, kind="private", peer_id=user
                )
        if tool.scope not in ("both", "account", target.kind):
            return ToolResult.failure("工具不适用于指定的目标会话类型", "PermissionDenied")
        try:
            prepared = tool.binding.prepare(args)
            args = prepared.arguments
        except SchemaError as error:
            message, problem = _format_schema_error(error)
            return self.invalid_arguments(context.scope, tool, message, [problem])
        except ValidationError as error:
            problems: list[JsonValue] = []
            summaries: list[str] = []
            for item in error.errors(include_input=False, include_url=False):
                loc: list[JsonValue] = [str(part) for part in item["loc"]]
                msg = sanitize_error_text(str(item["msg"]))
                problems.append({"field": loc, "type": item["type"], "message": msg})
                if len(summaries) < 3:
                    prefix = ".".join(str(part) for part in item["loc"])
                    summaries.append(f"{prefix}: {msg}" if prefix else msg)
            summary = "；".join(summaries)
            message = f"参数校验失败：{summary}" if summary else "参数格式无效，请按字段错误修正"
            return self.invalid_arguments(context.scope, tool, message, problems)
        except ValueError as error:
            detail = sanitize_error_text(str(error))
            message = f"参数无效：{detail}" if detail else "参数不符合工具 schema"
            return self.invalid_arguments(context.scope, tool, message)
        denied = self.authorize(context.scope, tool, args, target)
        if denied:
            return denied

        def recheck() -> ToolResult | None:
            if context.cancelled():
                return ToolResult(status="cancelled", message="本轮已停止")
            return self.authorize(context.scope, tool, args, target)

        def check_tool(child_name: str, child_arguments: JsonObject) -> ToolResult | None:
            if denied_parent := recheck():
                return denied_parent
            child = self.tools.get(child_name)
            if child is None:
                return ToolResult.failure("子查询所需工具未开放", "PermissionDenied")
            if tool_filter is not None and not tool_filter(child):
                return ToolResult.failure("当前执行上下文不允许子查询所需工具", "PermissionDenied")
            if not self.permitted(context.scope, child, tool_filter=tool_filter)[0]:
                return ToolResult.failure("子查询所需工具未开放", "PermissionDenied")
            child_args = copy.deepcopy(child_arguments)
            try:
                child_args = child.binding.prepare(child_args).arguments
            except SchemaError as error:
                message, _ = _format_schema_error(error)
                return ToolResult.failure(f"子查询{message}", "InvalidArguments")
            except ValueError as error:
                detail = sanitize_error_text(str(error))
                return ToolResult.failure(
                    f"子查询参数无效：{detail}" if detail else "子查询参数无效",
                    "InvalidArguments",
                )
            return self.authorize(context.scope, child, child_args, target)

        call_context = replace(
            context,
            target_scope=target,
            recheck=recheck,
            check_tool=check_tool,
        )
        try:
            result = await prepared.invoke(call_context)
            context.send_attempts = call_context.send_attempts
        except asyncio.CancelledError:
            context.send_attempts = call_context.send_attempts
            raise
        except ValueError as exc:
            context.send_attempts = call_context.send_attempts
            result = ToolResult.failure(sanitize_error_text(str(exc)), "InvalidArguments")
        except (TimeoutError, ConnectionError, OSError) as exc:
            context.send_attempts = call_context.send_attempts
            exc_name = type(exc).__name__
            result = ToolResult(
                status="error",
                message=f"工具连接中断或请求超时（{exc_name}）",
                error_type="TransportError",
                data={"exception_type": exc_name},
            )
        return result

    def catalog(self, scope: ConversationScope) -> JsonObject:
        tools: list[JsonValue] = []
        for tool in self.tools.values():
            allowed, reason = self.permitted(scope, tool)
            item = tool.public()
            item.update(allowed=allowed, reason=reason)
            tools.append(item)
        present = {t.category for t in self.tools.values()}
        known = [name for name in self.category_labels if name in present]
        ordered = known + sorted(present - set(known))
        return {
            "tools": tools,
            "categories": [{"id": name, "label": self.category_label(name)} for name in ordered],
        }

    def available(self, scope: ConversationScope) -> list[str]:
        """当前配置下该会话可调用的全部工具，按名称稳定排序。"""
        return [name for name, tool in sorted(self.tools.items()) if self.permitted(scope, tool)[0]]

    def deferred_mcp_summary(
        self,
        scope: ConversationScope,
        *,
        tool_filter: Callable[[ToolDefinition], bool] | None = None,
    ) -> list[tuple[str, int]]:
        """汇总当前会话中实际被折叠为静态延迟代理的 MCP 服务名及其工具数量。"""
        permitted_tools = self._permitted_tools(scope, tool_filter=tool_filter)
        if not self._should_fold_deferred(permitted_tools):
            return []
        counts: dict[str, int] = {}
        for tool in permitted_tools:
            if not tool.deferred or not tool.category.startswith("mcp."):
                continue
            server = tool.category.removeprefix("mcp.")
            counts[server] = counts.get(server, 0) + 1
        return sorted(counts.items())

    def deferred_builtin_summary(
        self,
        scope: ConversationScope,
        *,
        tool_filter: Callable[[ToolDefinition], bool] | None = None,
    ) -> list[tuple[str, list[str]]]:
        """按分类汇总当前会话中实际被折叠的内置扩展工具精简名称索引。"""
        permitted_tools = self._permitted_tools(scope, tool_filter=tool_filter)
        if not self._should_fold_deferred(permitted_tools):
            return []
        groups: dict[str, list[str]] = {}
        for tool in permitted_tools:
            if not tool.deferred or tool.category.startswith("mcp."):
                continue
            groups.setdefault(tool.category, []).append(tool.name)
        return sorted(groups.items())
