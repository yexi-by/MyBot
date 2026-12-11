"""明确的 NapCat 工具参数模型，不向模型开放原始 action 或任意参数字典。"""

import re
from datetime import date, datetime, time, timedelta, timezone
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import Field, model_validator

from ..contracts import Model

BEIJING = timezone(timedelta(hours=8))
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

Id = Annotated[str, Field(min_length=1, description="QQ/NapCat 原生标识，按字符串填写")]


def parse_history_time(raw: str, *, is_end: bool = False) -> float:
    """解析历史消息时间参数，支持 YYYY-MM-DD、YYYY-MM-DD HH:MM:SS 与 ISO 8601。"""
    text = raw.strip()
    if not text:
        raise ValueError("时间参数不能为空")
    if _DATE_ONLY.fullmatch(text):
        try:
            day = date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError("日期无效，请使用 YYYY-MM-DD 格式") from exc
        boundary = time.max if is_end else time.min
        return datetime.combine(day, boundary, tzinfo=BEIJING).timestamp()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("时间格式无效，请使用 YYYY-MM-DD、YYYY-MM-DD HH:MM:SS 或 ISO 8601") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BEIJING)
    return parsed.timestamp()


class Empty(Model):
    pass


class Fresh(Model):
    no_cache: bool = Field(default=False, description="是否刷新远端缓存")


class FriendList(Fresh):
    mode: Literal["all", "by_category", "unidirectional"] = Field(
        default="all",
        description="all 全部好友、by_category 按分组整理、unidirectional 单向好友",
    )


class GroupInfo(Model):
    detail: Literal["basic", "full", "raw_ex"] = Field(
        default="basic",
        description="资料详细度：basic 基本资料、full 含群介绍与加群问题、raw_ex 原始扩展协议字段",
    )


class IgnoredNotifies(Model):
    only_add_requests: bool = Field(
        default=False,
        description="true 仅查看已忽略的加群申请，false 查看全部已忽略系统通知",
    )


class User(Model):
    user_id: Id = Field(description="目标用户 QQ 号")


class UserFresh(User):
    no_cache: bool = Field(default=False, description="是否跳过缓存直接拉取最新数据")


class MemberInfo(UserFresh):
    include_profile: bool = Field(default=False, description="是否同时查询 QQ 公开资料")
    include_status: bool = Field(default=False, description="是否同时查询在线状态")


class GroupMemberList(Fresh):
    role: Literal["owner", "admin", "member"] | None = Field(
        default=None, description="按群主、管理员或普通成员身份筛选"
    )
    query: str | None = Field(
        default=None, max_length=500, description="按昵称、群名片、QQ 号或头衔模糊搜索"
    )
    limit: int = Field(default=50, ge=1, le=5000, description="本页成员数，最多 5000")
    offset: int = Field(default=0, ge=0, description="筛选后列表的分页起点")


class MemberBan(User):
    duration: int = Field(default=60, ge=0, description="禁言秒数，0 为解除禁言")


class MemberKick(Model):
    user_id: Id | None = Field(
        default=None, description="单个待移出成员的 QQ 号（与 user_ids 二选一）"
    )
    user_ids: list[Id] | None = Field(
        default=None,
        min_length=1,
        description="批量移出成员的 QQ 号列表（与 user_id 二选一）",
    )
    reject_add_request: bool = Field(default=False, description="是否拒绝后续加群申请")

    @model_validator(mode="after")
    def one_target(self) -> MemberKick:
        if bool(self.user_id) == bool(self.user_ids):
            raise ValueError("必须且只能指定 user_id 或 user_ids 之一")
        return self


class Enabled(Model):
    enable: bool = Field(description="开启或关闭该能力")


class MemberAdmin(User):
    enable: bool = Field(description="设置或取消 QQ 平台的群管理员身份")


class MemberCard(User):
    card: str = Field(description="新群名片，空字符串恢复默认")


class MemberTitle(User):
    special_title: str = Field(description="群专属头衔")


class GroupName(Model):
    group_name: str = Field(min_length=1, description="新的群名称")


class GroupRemark(Model):
    remark: str = Field(description="机器人账号对当前群的备注")


class GroupLeave(Model):
    is_dismiss: bool = Field(default=False, description="机器人是群主时是否解散群；否则仅退出")


class GroupAddOption(Model):
    add_type: int = Field(description="QQ 平台加群方式编号")
    group_question: str | None = Field(default=None, description="加群问题")
    group_answer: str | None = Field(default=None, description="加群答案")


class InvitePolicy(Model):
    policy: Literal["disabled", "require_approval", "no_approval", "no_approval_under_100"] = Field(
        description="QQ 群成员邀请策略"
    )


class MemberPermissions(Model):
    allow_member_upload_album: bool | None = Field(
        default=None, description="QQ 平台是否允许成员上传相册"
    )
    allow_member_temporary_session: bool | None = Field(
        default=None, description="QQ 平台是否允许成员临时会话"
    )
    allow_member_create_group: bool | None = Field(
        default=None, description="QQ 平台是否允许成员创建新群"
    )


class HistoryVisibility(Model):
    visible: bool = Field(description="是否允许新群成员查看近期历史")


class Honor(Model):
    type: Literal["talkative", "performer", "legend", "strong_newbie", "emotion", "all"] = Field(
        default="all", description="荣誉类别"
    )


class MessageId(Model):
    message_id: Id = Field(description="当前会话中的消息 ID")


class EssenceMessage(MessageId):
    set: bool = Field(default=True, description="true 设为精华，false 取消精华")


class Reaction(MessageId):
    emoji_id: Id = Field(description="QQ 表情 ID")
    set: bool = Field(default=True, description="添加或取消表情回应")


class ReactionList(MessageId):
    emoji_id: Id = Field(description="需要查看的表情 ID")
    emoji_type: str = Field(default="1", description="QQ 表情类别")
    count: int = Field(default=50, ge=1, description="最多返回回应者数量")
    cookie: str | None = Field(
        default=None,
        description="分页标记（传空字符串启用分页首页或传入上次返回的标记续页，不是登录 Cookie）",
    )


class CreateCollection(Model):
    rawData: str = Field(min_length=1, description="要保存到 QQ 收藏的内容")
    brief: str = Field(min_length=1, description="收藏标题")


class DeleteFaces(Model):
    res_id: list[Id] = Field(min_length=1, description="表情详情返回的 resId 列表")


class DoubtRequest(Model):
    flag: Id = Field(description="可疑好友申请标识")
    approve: Literal[True] = Field(default=True, description="此 NapCat 接口仅支持接受申请")


class AlbumTarget(Model):
    album_id: Id = Field(description="当前群相册 ID")
    batch_id: Id = Field(description="相册上传批次 ID")
    lloc: str | None = Field(default=None, description="单个媒体 ID；省略时针对整个批次")


class AlbumLike(AlbumTarget):
    set: bool = Field(default=True, description="true 点赞，false 取消点赞")


class AlbumDelete(Model):
    album_id: Id = Field(description="当前群相册 ID")
    lloc: Id = Field(description="要删除的媒体 ID")


class AlbumComment(AlbumTarget):
    content: str = Field(min_length=1, description="相册评论正文")


class History(Model):
    count: int = Field(default=30, ge=1, description="最大获取条数")
    before_message_id: str | None = Field(default=None, description="从该消息 ID 之前继续向前翻页")
    minutes: int | None = Field(default=None, ge=1, description="只保留最近多少分钟内的消息")
    start_time: str | None = Field(
        default=None,
        min_length=1,
        description="起始时间（支持 YYYY-MM-DD、YYYY-MM-DD HH:MM:SS 或 ISO 8601，无时区按北京时间；可单独填写）",
    )
    end_time: str | None = Field(
        default=None,
        min_length=1,
        description="结束时间（支持 YYYY-MM-DD、YYYY-MM-DD HH:MM:SS 或 ISO 8601，无时区按北京时间；纯日期含当天全天；可单独填写）",
    )

    @model_validator(mode="after")
    def validate_range(self) -> History:
        if self.minutes is not None and (self.start_time or self.end_time):
            raise ValueError("minutes 与 start_time/end_time 只能选择一种")
        start = parse_history_time(self.start_time, is_end=False) if self.start_time else None
        end = parse_history_time(self.end_time, is_end=True) if self.end_time else None
        if start is not None and end is not None and end < start:
            raise ValueError("结束时间不能早于开始时间")
        return self


class Forward(MessageId):
    forward_path: list[str] = Field(
        default_factory=list,
        description="嵌套转发路径，使用返回的 forward_paths；省略时读取外层转发",
    )
    offset: int = Field(default=0, ge=0, description="分页起点")
    limit: int = Field(default=100, ge=1, description="本次读取条数；有 next_offset 时可继续")


class ReadMedia(Model):
    message_id: Id | None = Field(
        default=None, description="当前会话中的消息 ID；读取消息或合并转发附件时填写"
    )
    user_id: str | None = Field(
        default=None, pattern=r"^[1-9][0-9]*$", description="读取此 QQ 号的公开头像"
    )
    group_avatar: bool = Field(default=False, description="读取当前目标群的头像")
    media_url: str | None = Field(
        default=None,
        min_length=1,
        description="QQ 官方图床 URL，仅允许 qpic.cn、qlogo.cn、nt.qq.com.cn、gxh.vip.qq.com、i.gtimg.cn 及其子域名",
    )
    forward_path: list[str] = Field(
        default_factory=list,
        description="消息内嵌套转发路径，使用返回的 forward_paths；只适用于 message_id 来源",
    )
    offset: int = Field(default=0, ge=0, description="媒体分页起点")
    indexes: list[int] | None = Field(
        default=None, description="媒体段的零起点索引；先选取指定索引，不受前页数量限制"
    )
    include_forwards: bool = Field(default=True, description="是否展开当前消息中合并转发的媒体")
    limit: int = Field(default=20, ge=1, description="未指定 indexes 时读取的媒体数量")

    @model_validator(mode="after")
    def one_source(self) -> ReadMedia:
        if (
            sum(
                (bool(self.message_id), bool(self.user_id), self.group_avatar, bool(self.media_url))
            )
            != 1
        ):
            raise ValueError(
                "必须且只能指定 message_id、user_id、group_avatar 或 media_url 一种来源"
            )
        if self.forward_path and self.message_id is None:
            raise ValueError("forward_path 只能与 message_id 一起使用")
        return self


class SaveMedia(ReadMedia):
    destination: str = Field(
        default="",
        description="工作区相对路径；单媒体时为文件路径，多媒体时为目录（以 / 结尾）或自动编号前缀；留空存入 .scratch/",
    )
    destinations: list[str] | None = Field(
        default=None,
        min_length=1,
        description="批量保存时与每个选中媒体一一对应的工作区相对路径（与 destination 互斥）",
    )
    overwrite: bool = Field(
        default=False,
        description="显式指定目标路径且同名文件已存在时，是否覆盖已有文件",
    )

    @model_validator(mode="after")
    def check_destinations(self) -> SaveMedia:
        if self.destination.strip() and self.destinations is not None:
            raise ValueError("destination 与 destinations 不能同时指定")
        if self.destinations is not None and any(not item.strip() for item in self.destinations):
            raise ValueError("destinations 中不能包含空路径")
        return self


class Folder(Model):
    folder_id: Id = Field(description="当前群文件夹 ID")


class FolderCreate(Model):
    name: str = Field(min_length=1, description="新文件夹名称")


class FileId(Model):
    file_id: Id = Field(description="当前群文件 ID")


class GroupFile(Model):
    file_id: Id = Field(description="当前群文件 ID")
    busid: int = Field(default=102, ge=0, description="群文件业务标识，使用文件列表返回的 busid")


class MoveFile(Model):
    file_id: Id = Field(description="当前群文件 ID")
    current_parent_directory: str = Field(default="/", description="当前父目录 ID")
    target_parent_directory: str = Field(description="目标目录 ID")


class RenameFile(Model):
    file_id: Id = Field(description="当前群文件 ID")
    current_parent_directory: str = Field(default="/", description="当前父目录 ID")
    new_name: str = Field(min_length=1, description="新的文件名称")


class GroupNotice(Model):
    content: str = Field(min_length=1, description="公告正文")
    pinned: int = Field(default=0, ge=0, le=1, description="是否置顶，0 或 1")
    type: int = Field(default=1, ge=0, le=1, description="公告类型")


class NoticeId(Model):
    notice_id: Id = Field(description="当前群公告 ID")


class Like(User):
    times: int = Field(default=1, ge=1, description="点赞次数")


class FriendRemark(User):
    remark: str = Field(description="好友备注")


class FriendRequest(Model):
    flag: Id = Field(description="好友申请事件中返回的标识")
    approve: bool = Field(description="同意或拒绝")
    remark: str = Field(default="", description="同意后的备注")


class GroupRequest(Model):
    flag: Id = Field(description="入群申请/邀请事件返回的标识")
    sub_type: Literal["add", "invite"] = Field(default="add", description="申请类型")
    approve: bool = Field(description="同意或拒绝")
    reason: str = Field(default="", description="拒绝原因")


class Count(Model):
    count: int = Field(default=20, ge=1, description="最多返回数量")


class CustomFace(Count):
    detail: bool = Field(
        default=False,
        description="true 返回含 resId 的详情（删除收藏表情时需要），false 仅返回图片链接",
    )


class LongNick(Model):
    longNick: str = Field(description="机器人账号个性签名")


class OnlineStatus(Model):
    status: int = Field(description="QQ 在线状态编号")
    ext_status: int = Field(default=0, description="扩展状态编号")
    battery_status: int = Field(default=0, ge=0, le=100, description="电量状态")


class DiyStatus(Model):
    face_id: Id = Field(description="状态表情编号")
    face_type: int = Field(default=1, description="表情类别")
    wording: str = Field(description="自定义状态文字")


class InputStatus(Model):
    event_type: int = Field(default=1, ge=0, description="输入状态编号")


class QQProfile(Model):
    nickname: str = Field(min_length=1, description="昵称")
    personal_note: str | None = Field(default=None, description="个人介绍")
    sex: Literal[0, 1, 2] | None = Field(default=None, description="性别，0 未知、1 男、2 女")


class CheckUrl(Model):
    url: str = Field(min_length=1, description="需要由 QQ 判断风险的公网 HTTP/HTTPS URL")


class Collection(Model):
    category: str = Field(default="0", description="收藏分类 ID")
    count: str = Field(
        default="20", pattern="^[1-9][0-9]*$", description="数量，正整数的十进制字符串"
    )


class AICharacters(Model):
    chat_type: int = Field(default=1, ge=1, description="NapCat 语音角色类别，默认 1")


class AIRecord(Model):
    character: str = Field(description="AI 声音角色 ID")
    text: str = Field(min_length=1, description="要生成语音的文字")


class Signed(Model):
    start: int = Field(default=0, ge=0, description="起始位置")
    count: int = Field(default=20, ge=1, description="返回数量")


class AlbumId(Model):
    album_id: Id = Field(description="当前群相册 ID")


class AlbumMedia(AlbumId):
    attach_info: str = Field(default="", description="上次返回的分页标记")


class GroupTodo(MessageId):
    action: Literal["set", "complete", "cancel"] = Field(
        default="set",
        description="操作类型：set 设为待办、complete 标为已完成、cancel 取消待办",
    )


class TextPart(Model):
    type: Literal["text"]
    text: str = Field(
        min_length=1,
        description="纯文本内容（不支持 Markdown 或 CQ 码）",
    )


class AtPart(Model):
    type: Literal["at"]
    qq: Id = Field(description="要 @ 的 QQ 号，全体成员填 all")


class ReplyPart(Model):
    type: Literal["reply"]
    message_id: Id | None = Field(default=None, description="要引用的当前目标会话消息 ID")
    id: Id | None = Field(
        default=None,
        exclude=True,
        description="message_id 的兼容别名（优先填写 message_id）",
    )

    @model_validator(mode="after")
    def resolve_message_id(self) -> ReplyPart:
        if self.message_id and self.id and self.message_id != self.id:
            raise ValueError("reply 片段同时提供 message_id 与 id 时二者必须一致")
        resolved = self.message_id or self.id
        if not resolved:
            raise ValueError("reply 片段必须提供 message_id")
        self.message_id = resolved
        return self


class FacePart(Model):
    type: Literal["face"]
    id: Id = Field(description="QQ 表情 ID")


class PokePart(Model):
    type: Literal["poke"]
    user_id: str | None = Field(default=None, description="群内戳一戳对象；私聊省略表示当前对端")


class AIVoicePart(Model):
    type: Literal["ai_voice"]
    character: Id = Field(
        description="QQ AI 声线角色 ID（可先调用 qq__get_ai_characters 获取）"
    )
    text: str = Field(min_length=1, description="要用 QQ AI 声线读出的文字")


class MediaPart(Model):
    type: Literal["image", "record", "video", "file"]
    workspace_path: str | None = Field(default=None, description="共享工作区内的相对文件路径")
    url: str | None = Field(default=None, description="待发送媒体的公网 HTTP/HTTPS URL")
    generated_id: str | None = Field(
        default=None,
        min_length=1,
        description="会话内生成的媒体 ID（如 image__generate 或 video__generate 返回的 ID）",
    )
    name: str | None = Field(
        default=None,
        description="发送普通文件时显示的文件名；使用 workspace_path 时可省略，默认取原文件名",
    )
    summary: str | None = Field(
        default=None,
        description="图片外显摘要文本（仅 type=image 有效）",
    )
    sub_type: int | None = Field(
        default=None,
        ge=0,
        description="图片子类型，如 0 普通图片、1 动画表情（仅 type=image 有效）",
    )

    @model_validator(mode="after")
    def one_source(self) -> MediaPart:
        if sum((bool(self.workspace_path), bool(self.url), bool(self.generated_id))) != 1:
            raise ValueError("媒体必须且只能指定 workspace_path、url 或 generated_id 一种来源")
        if self.type != "image" and (self.summary is not None or self.sub_type is not None):
            raise ValueError("summary 与 sub_type 仅支持 image 类型")
        if self.type == "file" and not (self.name and self.name.strip()):
            if self.workspace_path:
                derived = PurePosixPath(self.workspace_path.strip().replace("\\", "/")).name
                if derived and derived not in (".", ".."):
                    self.name = derived
            if not (self.name and self.name.strip()):
                raise ValueError("发送文件必须提供 name")
        return self


class ImageSource(Model):
    workspace_path: str | None = Field(default=None, description="共享工作区中的图片相对路径")
    url: str | None = Field(default=None, description="公网 HTTP/HTTPS 图片 URL")
    generated_id: str | None = Field(
        default=None, min_length=1, description="image__generate 生成的图片 ID"
    )

    @model_validator(mode="after")
    def one_source(self) -> ImageSource:
        if sum((bool(self.workspace_path), bool(self.url), bool(self.generated_id))) != 1:
            raise ValueError("图片必须且只能指定 workspace_path、url 或 generated_id 一种来源")
        return self


ForwardContentPart = Annotated[
    TextPart | AtPart | FacePart | MediaPart,
    Field(discriminator="type"),
]


class ForwardNode(Model):
    nickname: str = Field(
        default="消息", min_length=1, description="自定义转发节点显示的发送者昵称"
    )
    user_id: Id | None = Field(
        default=None, description="自定义转发节点显示的 QQ 号；省略时默认当前机器人 QQ 号"
    )
    content: str | None = Field(
        default=None, min_length=1, description="节点纯文本内容（与 parts 二选一）"
    )
    parts: list[ForwardContentPart] | None = Field(
        default=None,
        min_length=1,
        description="节点消息段列表，支持 text/at/face/image/record/video（与 content 二选一）",
    )

    @model_validator(mode="after")
    def one_body(self) -> ForwardNode:
        if bool(self.content) == bool(self.parts):
            raise ValueError("自定义转发节点必须且只能指定 content 或 parts 之一")
        if self.parts and any(isinstance(p, MediaPart) and p.type == "file" for p in self.parts):
            raise ValueError("自定义转发节点不支持 file 类型，请作为顶层消息片段发送")
        return self


class ForwardPart(Model):
    type: Literal["forward"]
    message_ids: list[Id] | None = Field(
        default=None,
        min_length=1,
        description="当前来源会话中要合并转发的消息 ID，按显示顺序（与 nodes 二选一）",
    )
    nodes: list[ForwardNode] | None = Field(
        default=None,
        min_length=1,
        description="自定义合并转发节点列表，适合折叠长报告或多图避免刷屏（与 message_ids 二选一）",
    )

    @model_validator(mode="after")
    def one_source(self) -> ForwardPart:
        if bool(self.message_ids) == bool(self.nodes):
            raise ValueError("forward 片段必须且只能指定 message_ids 或 nodes 之一")
        return self


SendPart = Annotated[
    TextPart | AtPart | ReplyPart | FacePart | PokePart | AIVoicePart | MediaPart | ForwardPart,
    Field(discriminator="type"),
]


class SendMessage(Model):
    parts: list[SendPart] = Field(
        min_length=1,
        description="按顺序排列的消息片段（文本、引用、@、表情、媒体、文件或合并转发）",
    )
