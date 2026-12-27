"""NapCat 能力目录与类型化内置工具。发送只有一个入口，读写来源由可信上下文绑定。"""

import base64
import hashlib
import mimetypes
import re
import time
from collections.abc import Callable
from dataclasses import KW_ONLY, dataclass
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, JsonValue

from ..contracts import (
    JsonObject,
    Message,
    ToolBinding,
    ToolContext,
    ToolDefinition,
    ToolResult,
    model_binding,
)
from ..settings import NapCatSettings
from . import arguments as a
from .arguments import BEIJING, parse_history_time
from .connection import (
    NapCatError,
    NapCatUnavailable,
    message_view,
    object_value,
    scoped_history,
    scoped_message,
)
from .media import MEDIA_SEGMENT_TYPES, MediaReader, detect_image_format, detect_video_format
from .media_sources import non_message_segment

BASELINE_VERSION = "v4.18.41"
BASELINE_COMMIT = "859eb530c5801577633c2c3ae871d23586edf281"

# 控制台展示的能力分类名称，按展示顺序排列；权限配置和模型侧仍使用分类 ID。
CATEGORY_LABELS = {
    "messages": "消息",
    "media": "媒体",
    "members": "群成员",
    "groups": "群聊",
    "notices": "群公告与待办",
    "files": "群文件",
    "albums": "群相册",
    "contacts": "好友与资料",
    "account": "机器人账号",
    "utilities": "实用工具",
}

_GROUP_INFO_ACTIONS: dict[str, str] = {
    "basic": "get_group_info",
    "full": "get_group_detail_info",
    "raw_ex": "get_group_info_ex",
}
_FRIEND_LIST_ACTIONS: dict[str, str] = {
    "all": "get_friend_list",
    "by_category": "get_friends_with_category",
    "unidirectional": "get_unidirectional_friend_list",
}
_TODO_ACTIONS: dict[str, str] = {
    "set": "set_group_todo",
    "complete": "complete_group_todo",
    "cancel": "cancel_group_todo",
}
_READONLY_PREFIXES = ("get_", "_get_", "nc_get_", "fetch_", "check_")


@dataclass(frozen=True)
class ActionSpec:
    action: str
    summary: str
    model: type[BaseModel]
    category: str
    _: KW_ONLY
    scope: Literal["both", "group", "private", "account"] = "group"
    deferred: bool = True
    message_bound: bool = False
    inject_peer: bool = True
    filter_groups: bool = False
    tool_name: str | None = None
    title: str = ""

    @property
    def name(self) -> str:
        return self.tool_name or ("qq__" + self.action.lstrip("_."))


# 只有明确列在目录中的业务动作可被调用；不能从模型输入选择原始 action。
ACTION_SPECS = (
    # --- 机器人账号 ---
    ActionSpec("get_login_info", "查询机器人账号的 QQ 号与昵称", a.Empty, "account", scope="account"),
    ActionSpec("get_status", "查询 QQ 在线状态", a.Empty, "account", scope="account"),
    ActionSpec("get_group_list", "获取机器人加入的群列表", a.Fresh, "account", scope="account"),
    ActionSpec("get_online_clients", "查看当前账号同时在线的设备列表", a.Empty, "account", scope="account"),
    ActionSpec("set_self_longnick", "修改机器人个性签名", a.LongNick, "account", scope="account"),
    ActionSpec("set_online_status", "修改机器人在线状态", a.OnlineStatus, "account", scope="account"),
    ActionSpec("set_diy_online_status", "修改机器人自定义在线状态", a.DiyStatus, "account", scope="account"),
    ActionSpec("set_qq_profile", "修改机器人昵称、个人介绍或性别", a.QQProfile, "account", scope="account"),
    ActionSpec(
        "fetch_custom_face",
        "查询账号收藏表情的图片链接；detail=true 时附带 resId（删除收藏表情时需要）",
        a.CustomFace,
        "account",
        scope="account",
        title="浏览收藏表情",
    ),
    ActionSpec("delete_custom_face", "按 resId 删除收藏表情", a.DeleteFaces, "account", scope="account"),
    ActionSpec("get_collection_list", "查看账号 QQ 收藏列表", a.Collection, "account", scope="account"),
    ActionSpec("create_collection", "新增一条 QQ 收藏", a.CreateCollection, "account", scope="account"),
    ActionSpec("get_profile_like", "查看谁给机器人资料卡点了赞", a.Signed, "account", scope="account"),
    ActionSpec("_mark_all_as_read", "将账号下所有会话标为已读", a.Empty, "account", scope="account"),
    # --- 好友与资料 ---
    ActionSpec(
        "get_friend_list",
        "获取好友列表（mode=all 全部好友、by_category 按分组整理、unidirectional 单向好友）",
        a.FriendList,
        "contacts",
        scope="account",
        title="获取好友列表",
    ),
    ActionSpec("get_recent_contact", "获取最近联系人列表", a.Count, "contacts", scope="account"),
    ActionSpec("send_like", "给指定 QQ 号的资料卡点赞", a.Like, "contacts", scope="account"),
    ActionSpec("set_friend_remark", "修改好友备注", a.FriendRemark, "contacts", scope="account"),
    ActionSpec("delete_friend", "删除指定好友", a.User, "contacts", scope="account"),
    ActionSpec("set_friend_add_request", "同意或拒绝好友申请", a.FriendRequest, "contacts", scope="account"),
    ActionSpec(
        "get_doubt_friends_add_request", "查看被过滤的可疑好友申请", a.Empty, "contacts", scope="account"
    ),
    ActionSpec(
        "set_doubt_friends_add_request", "同意被过滤的可疑好友申请", a.DoubtRequest, "contacts", scope="account"
    ),
    # --- 群成员 ---
    ActionSpec(
        "get_group_member_list",
        "按身份、昵称、群名片、QQ 号或头衔查找群成员（已知 QQ 号时可用 qq__get_group_member_info）",
        a.GroupMemberList,
        "members",
        deferred=False,
        title="查找群成员",
    ),
    ActionSpec(
        "get_group_member_info",
        "查询指定群成员的群名片、头衔、身份、入群与最后发言时间，可选附带 QQ 公开资料和在线状态",
        a.MemberInfo,
        "members",
        deferred=False,
        title="查询成员资料",
    ),
    ActionSpec(
        "get_stranger_info",
        "查询指定 QQ 号的公开资料（昵称、个性签名、注册时间、等级、性别与地区）",
        a.UserFresh,
        "members",
        scope="account",
        deferred=False,
        title="查询 QQ 公开资料",
    ),
    ActionSpec("nc_get_user_status", "查询指定 QQ 号的在线状态", a.User, "members", scope="account"),
    # --- 群聊 ---
    ActionSpec(
        "get_group_info",
        "查询当前群资料（detail=basic 基本资料、full 含群介绍与加群问题、raw_ex 原始扩展协议字段）",
        a.GroupInfo,
        "groups",
        deferred=False,
        title="查询群资料",
    ),
    ActionSpec("get_group_share_link", "获取当前群的分享链接", a.Empty, "groups"),
    ActionSpec("get_group_honor_info", "查看群荣誉榜单（龙王、群聊之火等）", a.Honor, "groups"),
    ActionSpec("get_group_at_all_remain", "查看今日剩余 @全体成员 次数", a.Empty, "groups"),
    ActionSpec("get_group_shut_list", "查看当前群被禁言成员列表", a.Empty, "groups"),
    ActionSpec("get_group_signed_list", "查看当前群今日已打卡成员", a.Empty, "groups"),
    ActionSpec(
        "get_group_system_msg",
        "查看当前群的加群申请与邀请通知",
        a.Empty,
        "groups",
        inject_peer=False,
        filter_groups=True,
    ),
    ActionSpec(
        "get_group_ignored_notifies",
        "查看当前群已忽略的系统通知（only_add_requests=true 时仅看被忽略的加群申请）",
        a.IgnoredNotifies,
        "groups",
        inject_peer=False,
        filter_groups=True,
        title="读取被忽略的群通知",
    ),
    ActionSpec("set_group_ban", "禁言或解除禁言群成员", a.MemberBan, "groups"),
    ActionSpec("set_group_whole_ban", "开启或关闭全员禁言", a.Enabled, "groups"),
    ActionSpec(
        "set_group_kick",
        "将单个或批量成员移出当前群（传 user_id 或 user_ids）",
        a.MemberKick,
        "groups",
        title="移出群成员",
    ),
    ActionSpec("set_group_admin", "设置或取消群管理员", a.MemberAdmin, "groups"),
    ActionSpec("set_group_card", "修改群成员的群名片", a.MemberCard, "groups"),
    ActionSpec("set_group_special_title", "修改群成员的专属头衔", a.MemberTitle, "groups"),
    ActionSpec("set_group_name", "修改当前群名称", a.GroupName, "groups"),
    ActionSpec("set_group_remark", "修改当前群的本地备注", a.GroupRemark, "groups"),
    ActionSpec("set_group_leave", "退出或解散当前群", a.GroupLeave, "groups"),
    ActionSpec("set_group_sign", "在当前群签到打卡", a.Empty, "groups"),
    ActionSpec("set_group_add_option", "设置群加群方式与验证问题", a.GroupAddOption, "groups"),
    ActionSpec(
        "set_group_member_invite_policy", "设置群成员邀请他人入群的规则", a.InvitePolicy, "groups"
    ),
    ActionSpec(
        "set_group_member_permissions", "设置群内相册上传、临时会话等权限开关", a.MemberPermissions, "groups"
    ),
    ActionSpec(
        "set_group_new_member_history_visibility",
        "设置新入群成员是否可查看近期历史消息",
        a.HistoryVisibility,
        "groups",
    ),
    # --- 消息 ---
    ActionSpec(
        "get_essence_msg_list",
        "查看群精华消息列表",
        a.Empty,
        "messages",
        deferred=False,
    ),
    ActionSpec(
        "set_essence_msg",
        "设置或取消群消息的精华标记（set=true 设为精华，set=false 取消）",
        a.EssenceMessage,
        "messages",
        message_bound=True,
        inject_peer=False,
        title="设置或取消精华消息",
    ),
    ActionSpec(
        "delete_msg",
        "撤回当前会话中的指定消息",
        a.MessageId,
        "messages",
        scope="both",
        deferred=False,
        message_bound=True,
        inject_peer=False,
    ),
    ActionSpec(
        "set_msg_emoji_like",
        "给消息添加或取消贴表情回应（set=true 添加，set=false 取消）",
        a.Reaction,
        "messages",
        scope="both",
        deferred=False,
        message_bound=True,
        inject_peer=False,
        title="添加或取消表情回应",
    ),
    ActionSpec(
        "get_emoji_likes",
        "查看消息指定表情回应的用户列表（支持群聊与私聊；传入 cookie 可分页拉取）",
        a.ReactionList,
        "messages",
        scope="both",
        message_bound=True,
        inject_peer=False,
        title="读取指定表情回应者",
    ),
    ActionSpec(
        "mark_msg_as_read",
        "将当前会话的指定消息标为已读",
        a.MessageId,
        "messages",
        scope="both",
        message_bound=True,
        inject_peer=False,
    ),
    ActionSpec(
        "set_input_status",
        "在私聊窗口显示“对方正在输入…”状态",
        a.InputStatus,
        "messages",
        scope="private",
    ),
    # --- 群公告与待办 ---
    ActionSpec(
        "_get_group_notice",
        "查看群公告列表",
        a.Empty,
        "notices",
        deferred=False,
    ),
    ActionSpec("_send_group_notice", "发布群公告", a.GroupNotice, "notices"),
    ActionSpec("_del_group_notice", "删除指定群公告", a.NoticeId, "notices"),
    ActionSpec(
        "set_group_todo",
        "管理群待办（action=set 设为待办、complete 标为已完成、cancel 取消待办）",
        a.GroupTodo,
        "notices",
        message_bound=True,
        tool_name="qq__manage_group_todo",
        title="管理群待办",
    ),
    # --- 群文件 ---
    ActionSpec("get_group_file_system_info", "查询群文件空间用量与文件总数", a.Empty, "files"),
    ActionSpec(
        "get_group_root_files",
        "查看群文件根目录下的文件与文件夹",
        a.Empty,
        "files",
        deferred=False,
    ),
    ActionSpec("get_group_files_by_folder", "查看指定群文件夹内的文件列表", a.Folder, "files"),
    ActionSpec("get_group_file_url", "获取群文件的下载链接", a.FileId, "files"),
    ActionSpec("create_group_file_folder", "在群文件中新建文件夹", a.FolderCreate, "files"),
    ActionSpec("delete_group_file", "删除指定的群文件", a.GroupFile, "files"),
    ActionSpec("delete_group_folder", "删除指定的群文件夹", a.Folder, "files"),
    ActionSpec("move_group_file", "移动群文件到指定目录", a.MoveFile, "files"),
    ActionSpec("rename_group_file", "重命名群文件", a.RenameFile, "files"),
    # --- 媒体 ---
    ActionSpec(
        "get_ai_characters",
        "查询 QQ 群 AI 语音的角色声线 ID，拿到 character 后可在 qq__send_message 中发 ai_voice",
        a.AICharacters,
        "media",
        deferred=False,
        title="查询 AI 语音角色",
    ),
    ActionSpec(
        "get_ai_record",
        "生成 QQ AI 语音音频资源（仅在需要读取音频数据时使用；直接发送 QQ AI 语音请用 qq__send_message 的 ai_voice）",
        a.AIRecord,
        "media",
        title="生成 AI 语音资源",
    ),
    # --- 群相册 ---
    ActionSpec("get_qun_album_list", "查看群相册列表", a.Empty, "albums"),
    ActionSpec("get_group_album_media_list", "查看指定群相册内的照片与视频", a.AlbumMedia, "albums"),
    ActionSpec(
        "set_group_album_media_like",
        "给群相册照片或视频点赞或取消点赞（set=true 点赞，set=false 取消）",
        a.AlbumLike,
        "albums",
        title="点赞或取消点赞群相册媒体",
    ),
    ActionSpec("del_group_album_media", "删除群相册中的照片或视频", a.AlbumDelete, "albums"),
    ActionSpec("do_group_album_comment", "评论群相册中的照片或视频", a.AlbumComment, "albums"),
    # --- 实用工具 ---
    ActionSpec(
        "check_url_safely", "查询 QQ 对指定链接的安全风险评级", a.CheckUrl, "utilities", scope="account"
    ),
)


def filtered_groups(value: JsonValue, group_id: str) -> JsonValue:
    """按 group_id 过滤群系统通知结构，保留命中元素的完整字段。"""
    if isinstance(value, list):
        return [
            item
            for item in value
            if isinstance(item, dict) and str(item.get("group_id", "")) == group_id
        ]
    if isinstance(value, dict):
        if "group_id" in value:
            return value if str(value.get("group_id", "")) == group_id else None
        return {
            key: filtered_groups(item, group_id)
            for key, item in value.items()
            if isinstance(item, (list, dict))
        }
    return None


async def invoke(
    context: ToolContext,
    action: str,
    params: JsonObject,
    *,
    count_send: bool = False,
) -> ToolResult:
    if context.cancelled():
        return ToolResult(status="cancelled", message="当前轮次已取消，动作未提交")
    denied = context.recheck()
    if denied is not None:
        return denied
    if count_send:
        context.send_attempts += 1
    try:
        data = await context.napcat.call(action, params)
        return ToolResult.success(data)
    except NapCatError as exc:
        if count_send and re.search(
            r"Timeout: NTEvent\s+serviceAndMethod:NodeIKernelMsgService/sendMsg\s+"
            r"ListenerName:NodeIKernelMsgListener/onMsgInfoListUpdate\b",
            str(exc),
        ):
            # 上游已调用 sendMsg，只是没等到匹配的成功通知，不能断言未送达。
            return ToolResult(
                status="unknown",
                error_type=f"NapCat:{exc.code}",
                message="消息发送请求已提交，但等待回执超时；送达状态未确认，请勿重复发送。",
            )
        return ToolResult.failure(str(exc), f"NapCat:{exc.code}")
    except NapCatUnavailable as exc:
        if not exc.submitted and count_send:
            context.send_attempts -= 1
        return ToolResult(
            status="unknown" if count_send and exc.submitted else "error",
            error_type="NapCatUnavailable",
            message=str(exc),
        )
    except (TimeoutError, ConnectionError) as exc:
        return ToolResult(
            status="unknown" if count_send else "error",
            error_type=type(exc).__name__,
            message="消息发送已提交但未收到回执，请勿直接重发。"
            if count_send
            else "NapCat 连接失败或响应超时",
        )


MEMBER_FIELDS = (
    "user_id",
    "nickname",
    "card",
    "role",
    "title",
    "sex",
    "age",
    "area",
    "level",
    "join_time",
    "last_sent_time",
    "title_expire_time",
    "shut_up_timestamp",
)


def member_page(value: JsonValue, request: a.GroupMemberList) -> JsonObject:
    if not isinstance(value, list):
        raise ValueError("NapCat 未返回有效的群成员列表")
    members = [item for item in value if isinstance(item, dict)]
    query = (request.query or "").strip().casefold()
    matched = [
        member
        for member in members
        if (request.role is None or member.get("role") == request.role)
        and (
            not query
            or any(
                query in str(member.get(field, "")).casefold()
                for field in ("nickname", "card", "user_id", "title")
            )
        )
    ]
    page = matched[request.offset : request.offset + request.limit]
    end = request.offset + len(page)
    return {
        "total": len(members),
        "matched": len(matched),
        "items": [{key: member[key] for key in MEMBER_FIELDS if key in member} for member in page],
        "next_offset": end if end < len(matched) else None,
    }


def group_summary(value: JsonValue, group_id: str) -> JsonObject:
    if not isinstance(value, dict):
        raise ValueError("NapCat 未返回有效的群资料")
    fields = {
        "group_name": ("group_name", "groupName"),
        "member_count": ("member_count", "memberNum"),
        "max_member_count": ("max_member_count", "maxMemberNum"),
        "group_memo": ("group_memo", "groupMemo"),
        "group_remark": ("group_remark",),
        "group_all_shut": ("group_all_shut",),
        "group_question": ("group_question", "groupQuestion"),
        "group_create_time": ("group_create_time", "groupCreateTime"),
        "group_class": ("group_class", "groupClassExt"),
    }
    result: JsonObject = {"group_id": group_id, "owner_id": None}
    for key, aliases in fields.items():
        for alias in aliases:
            item = value.get(alias)
            if isinstance(item, (str, int, float, bool)):
                result[key] = item
                break
    for alias in ("owner_id", "ownerUin", "group_owner"):
        owner = value.get(alias)
        if (
            isinstance(owner, (str, int))
            and not isinstance(owner, bool)
            and str(owner).isdigit()
            and int(owner) > 0
        ):
            result["owner_id"] = str(owner)
            break
    return result


async def additional_query(
    context: ToolContext, action: str, arguments: JsonObject, params: JsonObject
) -> ToolResult:
    denied = context.check_tool("qq__" + action, arguments)
    if denied is not None:
        return denied
    return await invoke(context, action, params)


async def complete_group_owner(context: ToolContext, summary: JsonObject) -> ToolResult | None:
    if summary.get("owner_id"):
        return None
    request = a.GroupMemberList(role="owner", limit=1)
    response = await additional_query(
        context,
        "get_group_member_list",
        request.model_dump(mode="json"),
        {"group_id": context.target.peer_id, "no_cache": request.no_cache},
    )
    if response.status == "cancelled":
        return response
    if response.status != "ok":
        summary["owner_lookup"] = {"status": response.status, "error_type": response.error_type}
        return None
    if not isinstance(response.data, list):
        summary["owner_lookup"] = {"status": "error", "error_type": "InvalidResponse"}
        return None
    page = member_page(response.data, request)
    members = page["items"]
    if isinstance(members, list) and members and isinstance(members[0], dict):
        owner = members[0].get("user_id")
        if (
            isinstance(owner, (str, int))
            and not isinstance(owner, bool)
            and str(owner).isdigit()
            and int(owner) > 0
        ):
            summary["owner_id"] = str(owner)
    if not summary["owner_id"]:
        summary["owner_lookup"] = {"status": "unavailable"}
    return None


async def complete_member(
    context: ToolContext, result: ToolResult, request: a.MemberInfo
) -> ToolResult:
    if not isinstance(result.data, dict):
        raise ValueError("NapCat 未返回有效的群成员资料")
    member = {key: result.data[key] for key in MEMBER_FIELDS if key in result.data}
    member["avatar"] = {"tool": "qq__read_media", "user_id": request.user_id}
    queries: tuple[tuple[bool, str, str, JsonObject], ...] = (
        (
            request.include_profile,
            "get_stranger_info",
            "profile",
            {"user_id": request.user_id, "no_cache": request.no_cache},
        ),
        (request.include_status, "nc_get_user_status", "status", {"user_id": request.user_id}),
    )
    for include, action, field, params in queries:
        if not include:
            continue
        response = await additional_query(context, action, params, params)
        if response.status == "cancelled":
            return response
        if response.status == "ok":
            member[field] = response.data
        else:
            member[field + "_error"] = {
                "status": response.status,
                "error_type": response.error_type,
            }
    result.data = member
    return result


def _resolve_dispatch(
    spec: ActionSpec, context: ToolContext, request: BaseModel
) -> tuple[str, JsonObject]:
    """将合并工具的参数映射为对应的上游 OneBot action 与请求体。"""
    params: JsonObject = request.model_dump(mode="json", exclude_none=True)
    action = spec.action
    if isinstance(request, a.GroupMemberList):
        params = {"no_cache": request.no_cache}
    elif isinstance(request, a.MemberInfo):
        params = {"user_id": request.user_id, "no_cache": request.no_cache}
    elif isinstance(request, a.GroupInfo):
        action = _GROUP_INFO_ACTIONS[request.detail]
        params = {}
    elif isinstance(request, a.FriendList):
        action = _FRIEND_LIST_ACTIONS[request.mode]
        params = {"no_cache": request.no_cache} if request.mode == "all" else {}
    elif isinstance(request, a.IgnoredNotifies):
        action = "get_group_ignore_add_request" if request.only_add_requests else "get_group_ignored_notifies"
        params = {}
    elif isinstance(request, a.MemberKick):
        if request.user_ids is not None:
            action = "set_group_kick_members"
            params = {
                "user_id": list(request.user_ids),
                "reject_add_request": request.reject_add_request,
            }
        else:
            assert request.user_id is not None
            action = "set_group_kick"
            params = {
                "user_id": request.user_id,
                "reject_add_request": request.reject_add_request,
            }
    elif isinstance(request, a.EssenceMessage):
        action = "set_essence_msg" if request.set else "delete_essence_msg"
        params = {"message_id": request.message_id}
    elif isinstance(request, a.CustomFace):
        action = "fetch_custom_face_detail" if request.detail else "fetch_custom_face"
        params = {"count": request.count}
    elif isinstance(request, a.GroupTodo):
        action = _TODO_ACTIONS[request.action]
        params = {"message_id": request.message_id}
    elif isinstance(request, a.AlbumLike):
        action = "set_group_album_media_like" if request.set else "cancel_group_album_media_like"
        params.pop("set", None)
    elif isinstance(request, a.ReactionList):
        if request.cookie is not None or context.target.kind == "private":
            action = "fetch_emoji_like"
            params = {
                "message_id": request.message_id,
                "emojiId": request.emoji_id,
                "emojiType": request.emoji_type,
                "count": request.count,
                "cookie": request.cookie or "",
            }
        else:
            action = "get_emoji_likes"
            params = {
                "group_id": context.target.peer_id,
                "message_id": request.message_id,
                "emoji_id": request.emoji_id,
                "emoji_type": request.emoji_type,
                "count": request.count,
            }
    return action, params


def action_tool(spec: ActionSpec) -> ToolDefinition:
    async def handle(context: ToolContext, request: BaseModel) -> ToolResult:
        action, params = _resolve_dispatch(spec, context, request)
        if spec.message_bound:
            await scoped_message(context.napcat, context.target, str(params["message_id"]))
        if spec.inject_peer:
            if spec.scope == "group":
                params["group_id"] = context.target.peer_id
            elif spec.scope == "private":
                params["user_id"] = context.target.peer_id
        result = await invoke(context, action, params)
        if result.status == "ok" and spec.filter_groups:
            result.data = filtered_groups(result.data, context.target.peer_id)
        if result.status != "ok":
            return result
        if isinstance(request, a.GroupMemberList):
            result.data = member_page(result.data, request)
        elif action in ("get_group_info", "get_group_detail_info"):
            result.data = group_summary(result.data, context.target.peer_id)
            interrupted = await complete_group_owner(context, result.data)
            if interrupted:
                return interrupted
            avatar: JsonObject = {"tool": "qq__read_media", "group_avatar": True}
            if context.target != context.scope:
                avatar["target_group_id"] = context.target.peer_id
            result.data["avatar"] = avatar
        elif isinstance(request, a.MemberInfo):
            return await complete_member(context, result, request)
        return result

    return ToolDefinition(
        spec.name,
        spec.summary,
        spec.category,
        model_binding(spec.model, handle),
        scope=spec.scope,
        cross_scope=spec.scope in ("both", "group", "private"),
        title=spec.title or spec.summary,
        deferred=spec.deferred,
        concurrency_safe=spec.action.startswith(_READONLY_PREFIXES),
    )


def forward_ids(value: JsonValue) -> list[str]:
    found: list[str] = []
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(reversed(item))
        elif isinstance(item, dict):
            data = item.get("data")
            if item.get("type") == "forward" and isinstance(data, dict) and data.get("id"):
                identifier = str(data["id"])
                if identifier not in found:
                    found.append(identifier)
            else:
                pending.extend(reversed(list(item.values())))
    return found


async def _forward_bundle(
    context: ToolContext,
    message: JsonObject,
    *,
    forward_path: list[str] | None = None,
    offset: int = 0,
    limit: int | None = 100,
) -> JsonObject:
    current = message.get("message", [])
    errors: list[JsonValue] = []

    async def load(identifier: str) -> JsonValue:
        try:
            data = object_value(
                await context.napcat.call("get_forward_msg", {"message_id": identifier})
            )
            return data.get("messages", [])
        except (NapCatError, TimeoutError, ConnectionError) as error:
            errors.append(
                {
                    "forward_id": identifier,
                    "error_type": type(error).__name__,
                    "message": "此转发读取失败，可按原路径重新查询",
                }
            )
            return []

    ancestry: list[str] = []
    for identifier in forward_path or []:
        if identifier in ancestry:
            raise ValueError("转发路径存在循环")
        if identifier not in forward_ids(current):
            raise ValueError("转发路径不属于当前消息")
        ancestry.append(identifier)
        current = await load(identifier)
    bundles: list[tuple[list[str], JsonValue]] = []
    if ancestry:
        bundles.append((ancestry, current))
    else:
        for identifier in forward_ids(current):
            bundles.append(([identifier], await load(identifier)))
        # 部分消息只有内联节点，没有可供 get_forward_msg 使用的转发 ID。
        if isinstance(current, list):
            for segment in current:
                if not isinstance(segment, dict) or segment.get("type") != "forward":
                    continue
                data = segment.get("data")
                if (
                    isinstance(data, dict)
                    and not data.get("id")
                    and isinstance(content := data.get("content"), list)
                ):
                    bundles.append(([], content))
    nodes: list[JsonValue] = []
    paths: list[JsonValue] = []
    for parent, values in bundles:
        if isinstance(values, list):
            nodes.extend(values)
        for identifier in forward_ids(values):
            if identifier not in parent:
                paths.append([*parent, identifier])
    page = nodes[offset:] if limit is None else nodes[offset : offset + limit]
    return {
        "messages": page,
        "total": len(nodes),
        "next_offset": offset + len(page) if offset + len(page) < len(nodes) else None,
        "forward_paths": paths,
        "errors": errors,
    }


@dataclass
class MediaSelection:
    segments: list[JsonObject]
    indexes: list[int]
    errors: list[JsonValue]
    total: int
    next_offset: int | None
    forward_paths: JsonValue


async def media_segments(context: ToolContext, request: a.ReadMedia) -> MediaSelection:
    result: list[JsonObject] = []
    errors: list[JsonValue] = []
    paths: JsonValue = []

    def collect(value: JsonValue) -> None:
        pending = [value]
        while pending:
            item = pending.pop()
            if isinstance(item, list):
                pending.extend(reversed(item))
            elif isinstance(item, dict):
                if item.get("type") in MEDIA_SEGMENT_TYPES:
                    result.append(item)
                else:
                    if item.get("type") == "forward":
                        data = item.get("data")
                        # 有原生 ID 的转发通过路径展开，避免同时读取内联副本。
                        if (
                            not request.include_forwards
                            or isinstance(data, dict)
                            and data.get("id")
                        ):
                            continue
                    for key in ("message", "content", "messages", "data"):
                        if key in item:
                            pending.append(item[key])
                            break

    source = non_message_segment(context.target, request)
    if source is not None:
        result.append(source)
    else:
        assert request.message_id is not None
        message = await scoped_message(context.napcat, context.target, request.message_id)
        if not request.forward_path:
            collect(message_view(message).get("message", []))
        if request.include_forwards or request.forward_path:
            bundle = await _forward_bundle(
                context, message, forward_path=request.forward_path, limit=None
            )
            collect(bundle.get("messages"))
            paths = bundle.get("forward_paths", [])
            failures = bundle.get("errors")
            if isinstance(failures, list):
                errors.extend(failures)
    total = len(result)
    indexes = request.indexes
    if indexes is not None:
        if any(index < 0 or index >= total for index in indexes):
            raise ValueError("媒体索引超出当前消息可读取范围")
        next_offset = None
    else:
        indexes = list(range(request.offset, min(total, request.offset + request.limit)))
        end = request.offset + len(indexes)
        next_offset = end if end < total else None
    return MediaSelection(
        [result[index] for index in indexes], indexes, errors, total, next_offset, paths
    )


def _media_ext(mime_type: str, content: bytes) -> str:
    try:
        return detect_image_format(content)[1]
    except ValueError:
        pass
    try:
        return detect_video_format(content)[1]
    except ValueError:
        pass
    guessed = mimetypes.guess_extension(mime_type.split(";")[0].strip()) or ""
    cleaned = guessed.lstrip(".")
    if cleaned == "jpe":
        return "jpg"
    return cleaned if cleaned and cleaned.isalnum() else "bin"


def _numbered_path(template: str, seq: int, ext: str) -> str:
    pure = PurePosixPath(template.replace("\\", "/"))
    stem = pure.stem or "media"
    parent = str(pure.parent)
    prefix = "" if parent in ("", ".") else parent.rstrip("/") + "/"
    suffix = pure.suffix or f".{ext}"
    return f"{prefix}{stem}_{seq}{suffix}"


def _format_beijing(ts: int) -> str:
    return datetime.fromtimestamp(ts, BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def build_tools(
    settings: NapCatSettings | None = None,
    *,
    on_sent: Callable[[Message], None] | None = None,
) -> list[ToolDefinition]:
    reader = MediaReader(settings)
    tools = [action_tool(spec) for spec in ACTION_SPECS]

    def avatar_tool(group: bool) -> ToolDefinition:
        action = "set_group_portrait" if group else "set_qq_avatar"

        async def avatar(context: ToolContext, source: a.ImageSource) -> ToolResult:
            if source.generated_id:
                generated = context.generated_media.get(source.generated_id)
                if generated is None:
                    raise ValueError("指定的 generated_id 不存在或已过期")
                if not generated.mime_type.startswith("image/"):
                    raise ValueError("指定的 generated_id 不是图片")
                content = generated.content
            elif source.workspace_path:
                if not context.read_workspace:
                    raise ValueError("共享工作区不可用")
                content = await context.read_workspace(source.workspace_path)
            else:
                content, _ = await reader.download(source.url or "")
            if len(content) > reader.settings.media_max_bytes:
                raise ValueError("头像超过媒体大小限制")
            params: JsonObject = {"file": "base64://" + base64.b64encode(content).decode("ascii")}
            if group:
                params["group_id"] = context.target.peer_id
            return await invoke(context, action, params)

        return ToolDefinition(
            "qq__" + action,
            "修改当前群头像（支持工作区文件、公网图片 URL 或 generated_id）。"
            if group
            else "修改机器人账号头像（支持工作区文件、公网图片 URL 或 generated_id）。",
            "groups" if group else "account",
            model_binding(a.ImageSource, avatar),
            scope="group" if group else "account",
            cross_scope=group,
            title="更新当前群头像" if group else "更新机器人头像",
            deferred=True,
        )

    tools.extend((avatar_tool(True), avatar_tool(False)))

    async def history(context: ToolContext, request: a.History) -> ToolResult:
        if request.before_message_id:
            await scoped_message(context.napcat, context.target, request.before_message_id)
        messages = await scoped_history(
            context.napcat, context.target, request.count, request.before_message_id
        )
        start: float | None = None
        end: float | None = None
        if request.minutes is not None:
            start = (datetime.now(BEIJING) - timedelta(minutes=request.minutes)).timestamp()
        if request.start_time:
            start = parse_history_time(request.start_time, is_end=False)
        if request.end_time:
            end = parse_history_time(request.end_time, is_end=True)
        selected = [
            item
            for item in messages
            if (start is None or item.time >= start) and (end is None or item.time <= end)
        ]
        filtered = start is not None or end is not None
        payload: JsonObject = {
            "messages": [item.model_dump(mode="json") for item in selected],
            "complete": False,
            "coverage": "返回近期消息记录",
        }
        if filtered:
            payload["fetched"] = len(messages)
            if not selected:
                if messages:
                    earliest = _format_beijing(messages[0].time)
                    latest = _format_beijing(messages[-1].time)
                    if (end is not None and messages[0].time > end) or (
                        start is not None and messages[0].time > start
                    ):
                        hint = (
                            f"本次仅拉取了 {len(messages)} 条消息（{earliest} ~ {latest}），"
                            f"均晚于目标时间范围；可增大 count 或传入 before_message_id="
                            f"'{messages[0].message_id}' 向前翻页。"
                        )
                    else:
                        hint = (
                            f"本次拉取的 {len(messages)} 条消息（{earliest} ~ {latest}）"
                            f"内无命中目标时间范围的记录；若需更早记录可增大 count 或向前翻页。"
                        )
                else:
                    hint = "当前位置未拉取到任何历史消息。"
                payload["coverage"] = hint
                payload["hint"] = hint
        return ToolResult.success(payload)

    async def get_message(context: ToolContext, request: a.MessageId) -> ToolResult:
        return ToolResult.success(
            message_view(await scoped_message(context.napcat, context.target, request.message_id))
        )

    async def get_forward(context: ToolContext, request: a.Forward) -> ToolResult:
        message = await scoped_message(context.napcat, context.target, request.message_id)
        bundle = await _forward_bundle(
            context,
            message,
            forward_path=request.forward_path,
            offset=request.offset,
            limit=request.limit,
        )
        nodes = bundle["messages"]
        if isinstance(nodes, list):
            bundle["messages"] = [message_view(n) if isinstance(n, dict) else n for n in nodes]
        return ToolResult.success(bundle)

    async def read_media(context: ToolContext, request: a.ReadMedia) -> ToolResult:
        selection = await media_segments(context, request)
        batch = await reader.read_many(selection.segments, context.napcat)
        return ToolResult.success(
            {
                "media": [
                    {"index": selection.indexes[index], **asset.public()}
                    for index, asset in batch.media
                ],
                "errors": [
                    *selection.errors,
                    *(
                        {**error.public(), "index": selection.indexes[error.index]}
                        for error in batch.errors
                    ),
                ],
                "total": selection.total,
                "next_offset": selection.next_offset,
                "forward_paths": selection.forward_paths,
            }
        )

    async def save_media(context: ToolContext, request: a.SaveMedia) -> ToolResult:
        if context.write_workspace is None:
            raise ValueError("共享工作区文件写入服务不可用")
        selection = await media_segments(context, request)
        if not selection.segments:
            raise ValueError("未找到可保存的媒体资源")
        raw_dest = request.destination.strip()
        is_dir_dest = raw_dest.endswith(("/", "\\"))
        dir_prefix = raw_dest.replace("\\", "/").rstrip("/")
        stamp = datetime.now(BEIJING).strftime("%Y%m%d_%H%M%S")

        if len(selection.segments) == 1 and request.destinations is None:
            asset = await reader.read(selection.segments[0], context.napcat)
            if context.cancelled():
                return ToolResult(status="cancelled", message="当前轮次已取消，文件未写入")
            denied = context.recheck()
            if denied is not None:
                return denied
            ext = _media_ext(asset.mime_type, asset.content)
            if not raw_dest:
                dest = f".scratch/media_{stamp}_{uuid4().hex[:8]}.{ext}"
                overwrite = False
            elif is_dir_dest:
                dest = f"{dir_prefix}/media_{stamp}_{uuid4().hex[:8]}.{ext}"
                overwrite = request.overwrite
            else:
                dest = raw_dest
                overwrite = request.overwrite
            await context.save_workspace_bytes(dest, asset.content, overwrite=overwrite)
            return ToolResult.success(
                {"path": dest, "size": len(asset.content), "mime_type": asset.mime_type}
            )

        if request.destinations is not None and len(request.destinations) != len(
            selection.segments
        ):
            raise ValueError("destinations 数量必须与选中的媒体数量一致")
        batch = await reader.read_many(selection.segments, context.napcat)
        saved: list[JsonValue] = []
        batch_errors: list[JsonValue] = [
            *selection.errors,
            *(
                {**error.public(), "index": selection.indexes[error.index]}
                for error in batch.errors
            ),
        ]
        for seq, (pos, asset) in enumerate(batch.media, start=1):
            if context.cancelled():
                return ToolResult(status="cancelled", message="当前轮次已取消，后续文件未写入")
            denied = context.recheck()
            if denied is not None:
                return denied
            ext = _media_ext(asset.mime_type, asset.content)
            if request.destinations is not None:
                dest = request.destinations[pos].strip()
                overwrite = request.overwrite
            elif not raw_dest:
                dest = f".scratch/media_{stamp}_{seq}_{uuid4().hex[:6]}.{ext}"
                overwrite = False
            elif is_dir_dest:
                dest = f"{dir_prefix}/media_{stamp}_{seq}_{uuid4().hex[:6]}.{ext}"
                overwrite = request.overwrite
            else:
                dest = _numbered_path(raw_dest, seq, ext)
                overwrite = request.overwrite
            await context.save_workspace_bytes(dest, asset.content, overwrite=overwrite)
            saved.append(
                {
                    "index": selection.indexes[pos],
                    "path": dest,
                    "size": len(asset.content),
                    "mime_type": asset.mime_type,
                }
            )
        payload: JsonObject = {
            "saved": saved,
            "errors": batch_errors,
            "total": selection.total,
            "next_offset": selection.next_offset,
        }
        if not saved:
            return ToolResult(
                status="error",
                data=payload,
                error_type="MediaReadError",
                message="未能成功读取任何选中的媒体资源",
            )
        return ToolResult.success(payload)

    async def send(context: ToolContext, request: a.SendMessage) -> ToolResult:
        return await send_message(context, request, reader, on_sent=on_sent)

    async def add_request(context: ToolContext, request: a.GroupRequest) -> ToolResult:
        raw = await context.napcat.call("get_group_system_msg", {})
        filtered = filtered_groups(raw, context.target.peer_id)

        def contains(value: JsonValue) -> bool:
            if isinstance(value, list):
                return any(contains(item) for item in value)
            if isinstance(value, dict):
                if str(value.get("request_id", value.get("flag", ""))) == request.flag:
                    return True
                return any(contains(item) for item in value.values())
            return False

        if not contains(filtered):
            raise ValueError("无法确认该入群请求属于当前群")
        return await invoke(
            context,
            "set_group_add_request",
            request.model_dump(mode="json"),
        )

    custom: list[tuple[str, str, str, ToolBinding, str]] = [
        (
            "qq__get_history",
            "读取会话历史",
            "拉取当前会话的近期历史消息，支持向前翻页或按时间范围筛选（支持 YYYY-MM-DD、YYYY-MM-DD HH:MM:SS、ISO 8601 与单边过滤）。",
            model_binding(a.History, history),
            "messages",
        ),
        (
            "qq__get_message",
            "读取单条消息",
            "按 message_id 查询当前会话中的单条消息详情。",
            model_binding(a.MessageId, get_message),
            "messages",
        ),
        (
            "qq__get_forward_messages",
            "展开合并转发",
            "传入外层消息的 message_id 按页读取合并转发正文，使用返回的 forward_paths 继续展开嵌套转发。",
            model_binding(a.Forward, get_forward),
            "messages",
        ),
        (
            "qq__read_media",
            "读取媒体内容",
            "读取消息或合并转发中的图片/商城表情/语音/视频/文件、指定 QQ 号头像、当前群头像或 QQ 官方图床图片（四选一）。",
            model_binding(a.ReadMedia, read_media),
            "media",
        ),
        (
            "qq__send_message",
            "发送消息",
            "向 QQ 发送消息或文件的唯一入口。按 parts 顺序组合纯文本、引用回复、@成员、表情、图片/语音/视频/文件、戳一戳、QQ AI 语音（type=ai_voice）或合并转发（支持 message_ids 与自定义 nodes）；普通语音（record）单独成条。",
            model_binding(a.SendMessage, send),
            "messages",
        ),
    ]
    for name, title, description, binding, category in custom:
        tools.append(
            ToolDefinition(
                name,
                description,
                category,
                binding,
                cross_scope=True,
                concurrency_safe=name != "qq__send_message",
                title=title,
            )
        )
    tools.append(
        ToolDefinition(
            "qq__save_media_to_workspace",
            (
                "将消息附件（支持单次批量保存）、QQ/群头像或官方图床图片保存到工作区"
                "（四选一来源；省略目标路径时自动存入 .scratch/）。"
            ),
            "media",
            model_binding(a.SaveMedia, save_media),
            cross_scope=True,
            requires=("workspace__write_file",),
            title="保存媒体到共享工作区",
        )
    )
    tools.append(
        ToolDefinition(
            "qq__set_group_add_request",
            "同意或拒绝当前群的入群申请与邀请。",
            "groups",
            model_binding(a.GroupRequest, add_request),
            scope="group",
            cross_scope=True,
            title="处理当前群入群申请",
            deferred=True,
        )
    )
    return tools


def _looks_like_svg(content: bytes, path: str | None = None) -> bool:
    if path and path.lower().endswith(".svg"):
        return True
    head = content[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head)


def _action_digest(params: JsonObject) -> JsonObject:
    """流式计算动作参数摘要，避免在 unknown_actions 中保留完整 base64 大对象。"""
    hasher = hashlib.sha256()

    def feed(value: JsonValue) -> None:
        if value is None:
            hasher.update(b"n;")
        elif isinstance(value, bool):
            hasher.update(b"b1;" if value else b"b0;")
        elif isinstance(value, (int, float)):
            hasher.update(f"d:{value!r};".encode())
        elif isinstance(value, str):
            raw = value.encode("utf-8")
            hasher.update(f"s{len(raw)}:".encode())
            hasher.update(raw)
            hasher.update(b";")
        elif isinstance(value, list):
            hasher.update(f"l{len(value)}:[".encode())
            for item in value:
                feed(item)
            hasher.update(b"];")
        elif isinstance(value, dict):
            hasher.update(f"o{len(value)}:{{".encode())
            for key in sorted(value):
                feed(key)
                feed(value[key])
            hasher.update(b"};")

    feed(params)
    return {"sha256": hasher.hexdigest()}


def _safe_archive_segments(raw_segments: object) -> list[JsonObject]:
    """将发送段清洗为无 base64 载荷的轻量消息段，供本地历史归档记录。"""
    if not isinstance(raw_segments, list):
        return []
    cleaned: list[JsonObject] = []
    for seg in raw_segments:
        if not isinstance(seg, dict):
            continue
        seg_type = str(seg.get("type") or "")
        data = seg.get("data")
        seg_data = data if isinstance(data, dict) else {}
        if seg_type in ("text", "at", "reply", "face"):
            cleaned.append({"type": seg_type, "data": dict(seg_data)})
        elif seg_type in ("image", "record", "video", "file"):
            safe_data: JsonObject = {}
            for key in ("summary", "name", "sub_type"):
                if key in seg_data:
                    safe_data[key] = seg_data[key]
            cleaned.append({"type": seg_type, "data": safe_data})
        elif seg_type:
            cleaned.append({"type": seg_type, "data": {}})
    return cleaned


async def send_message(
    context: ToolContext,
    request: a.SendMessage,
    reader: MediaReader,
    *,
    on_sent: Callable[[Message], None] | None = None,
) -> ToolResult:
    request_payload = request.model_dump(mode="json")
    if (context.target.key, request_payload) in context.unknown_sends:
        raise ValueError("该发送请求本轮结果未确认，请先核实聊天记录，勿直接重发同一内容")
    target = context.target
    destination: JsonObject = {"group_id" if target.kind == "group" else "user_id": target.peer_id}
    actions: list[tuple[str, JsonObject]] = []
    segments: list[JsonObject] = []
    total_media_size = 0

    def flush() -> None:
        if segments:
            actions.append(
                (
                    "send_group_msg" if target.kind == "group" else "send_private_msg",
                    {**destination, "message": list(segments)},
                )
            )
            segments.clear()

    async def encode_media(part: a.MediaPart) -> tuple[str, JsonObject]:
        nonlocal total_media_size
        if part.generated_id:
            generated = context.generated_media.get(part.generated_id)
            if generated is None:
                raise ValueError("指定的 generated_id 不存在或已过期")
            expected = {"image": "image/", "record": "audio/", "video": "video/"}.get(part.type)
            if expected and not generated.mime_type.startswith(expected):
                raise ValueError(f"generated_id 的内容不能作为 {part.type} 发送")
            content = generated.content
        elif part.workspace_path:
            if not context.read_workspace:
                raise ValueError("共享工作区不可用")
            content = await context.read_workspace(part.workspace_path)
        else:
            content, _ = await reader.download(part.url or "")
        if part.type == "image" and _looks_like_svg(content, part.workspace_path):
            raise ValueError(
                "QQ 图片消息不支持 SVG 矢量格式；请先在工作区用 cairosvg 或 resvg-py 渲染为 PNG 后再发送，或改用 type='file' 发送 SVG 原文件"
            )
        total_media_size += len(content)
        if total_media_size > reader.settings.media_max_bytes:
            raise ValueError("本次发送的媒体总量超过配置上限")
        encoded = "base64://" + base64.b64encode(content).decode("ascii")
        seg_data: JsonObject = {"file": encoded}
        if part.type == "image":
            if part.summary is not None:
                seg_data["summary"] = part.summary
            if part.sub_type is not None:
                seg_data["sub_type"] = part.sub_type
        return encoded, seg_data

    for part in request.parts:
        if isinstance(part, a.TextPart):
            segments.append({"type": "text", "data": {"text": part.text}})
        elif isinstance(part, a.AtPart):
            if target.kind != "group":
                raise ValueError("私聊不支持艾特消息段")
            segments.append({"type": "at", "data": {"qq": part.qq}})
        elif isinstance(part, a.ReplyPart):
            assert part.message_id is not None
            await scoped_message(context.napcat, target, part.message_id)
            segments.append({"type": "reply", "data": {"id": part.message_id}})
        elif isinstance(part, a.FacePart):
            segments.append({"type": "face", "data": {"id": part.id}})
        elif isinstance(part, a.PokePart):
            flush()
            user_id = part.user_id or (target.peer_id if target.kind == "private" else "")
            if not user_id or (target.kind == "private" and user_id != target.peer_id):
                raise ValueError("戳一戳必须指定当前群成员或当前私聊对端")
            actions.append(
                (
                    "group_poke" if target.kind == "group" else "friend_poke",
                    {**destination, "user_id": user_id},
                )
            )
        elif isinstance(part, a.AIVoicePart):
            if target.kind != "group":
                raise ValueError("QQ AI 语音发送仅适用于群聊")
            flush()
            actions.append(
                (
                    "send_group_ai_record",
                    {**destination, "character": part.character, "text": part.text},
                )
            )
        elif isinstance(part, a.ForwardPart):
            flush()
            nodes: list[JsonValue] = []
            if part.message_ids is not None:
                for message_id in part.message_ids:
                    await scoped_message(context.napcat, context.scope, message_id)
                    nodes.append({"type": "node", "data": {"id": message_id}})
            else:
                assert part.nodes is not None
                for node in part.nodes:
                    node_segments: list[JsonValue] = []
                    if node.content is not None:
                        node_segments.append({"type": "text", "data": {"text": node.content}})
                    else:
                        assert node.parts is not None
                        for sub in node.parts:
                            if isinstance(sub, a.TextPart):
                                node_segments.append({"type": "text", "data": {"text": sub.text}})
                            elif isinstance(sub, a.AtPart):
                                if target.kind != "group":
                                    raise ValueError("私聊不支持艾特消息段")
                                node_segments.append({"type": "at", "data": {"qq": sub.qq}})
                            elif isinstance(sub, a.FacePart):
                                node_segments.append({"type": "face", "data": {"id": sub.id}})
                            else:
                                _, seg_data = await encode_media(sub)
                                node_segments.append({"type": sub.type, "data": seg_data})
                    nodes.append(
                        {
                            "type": "node",
                            "data": {
                                "nickname": node.nickname,
                                "user_id": node.user_id or context.scope.bot_id,
                                "content": node_segments,
                            },
                        }
                    )
            actions.append(
                (
                    "send_group_forward_msg"
                    if target.kind == "group"
                    else "send_private_forward_msg",
                    {**destination, "messages": nodes},
                )
            )
        else:
            encoded, seg_data = await encode_media(part)
            if part.type == "file":
                flush()
                actions.append(
                    (
                        "upload_group_file" if target.kind == "group" else "upload_private_file",
                        {**destination, "file": encoded, "name": part.name or "file"},
                    )
                )
            elif part.type == "record":
                # QQ 语音只能独占一条消息；引用不能单独成条，在提交前拒绝而不是发出空引用。
                if segments and all(segment.get("type") == "reply" for segment in segments):
                    raise ValueError("QQ 语音不能附带引用回复；请去掉 reply，或在语音前补充文字")
                flush()
                actions.append(
                    (
                        "send_group_msg" if target.kind == "group" else "send_private_msg",
                        {**destination, "message": [{"type": "record", "data": {"file": encoded}}]},
                    )
                )
            else:
                segments.append({"type": part.type, "data": seg_data})
    flush()
    digests = [(action, _action_digest(params)) for action, params in actions]
    if any(entry in context.unknown_actions for entry in digests):
        raise ValueError("包含本轮结果未确认的发送内容，请先核实聊天记录，勿直接重发同一内容")
    receipts: list[JsonValue] = []
    for (action, params), digest_entry in zip(actions, digests, strict=True):
        result = await invoke(context, action, params, count_send=True)
        receipt: JsonObject = {"action": action, "status": result.status, "data": result.data}
        receipts.append(receipt)
        if result.status in ("ok", "unknown"):
            context.sent_messages.append(receipt)
        if (
            result.status == "ok"
            and on_sent is not None
            and action in ("send_group_msg", "send_private_msg")
            and isinstance(result.data, dict)
            and isinstance(msg_id := result.data.get("message_id"), (str, int))
        ):
            try:
                on_sent(
                    Message(
                        scope=target,
                        message_id=str(msg_id),
                        sender_id=target.bot_id,
                        sender_name="机器人",
                        time=int(time.time()),
                        segments=_safe_archive_segments(params.get("message")),
                    )
                )
            except Exception:
                pass
        if result.status == "unknown":
            if (context.target.key, request_payload) not in context.unknown_sends:
                context.unknown_sends.append((context.target.key, request_payload))
            if digest_entry not in context.unknown_actions:
                context.unknown_actions.append(digest_entry)
        if result.status != "ok":
            has_success = any(
                isinstance(item, dict) and item.get("status") == "ok" for item in receipts
            )
            return ToolResult(
                status=result.status,
                data={"receipts": receipts},
                error_type=result.error_type,
                message=result.message + (" 已成功的前序部分不要重发。" if has_success else ""),
            )
    return ToolResult.success({"receipts": receipts})
