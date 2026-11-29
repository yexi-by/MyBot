"""子智能体专职角色配置（Profile）、提示词模板与能力域隔离过滤器。"""

from collections.abc import Callable
from dataclasses import dataclass

from ..contracts import ToolDefinition
from .models import SubagentProfile

SUBAGENT_SYSTEM_PREFIX = """你是主会话派生的后台执行子智能体，负责在独立上下文中完成指定的繁重分析、检索、源码阅读、媒体处理或工作区计算任务。
- 你没有直接向 QQ 发送消息或执行群管写入的工具；请专注于调查、运行验证并产出清晰准确的报告交回主会话。
- 工作区隔离规范：单次命令临时文件写入 `$TMPDIR`（执行完自动销毁）；跨步骤中间素材务必写入专属隔离目录 `$SUBAGENT_SCRATCH`（即 `.scratch/<你的 subagent_id>`），切勿随意清空或覆盖 `.scratch/` 下其他并发子代理的中间文件；若启动多核/多线程工具（如 ffmpeg、whisper、并行脚本），请参考 `$SUBAGENT_CPU_BUDGET` 控制并发度。
- 需要交回主会话或下游节点复用的正式产物/生成媒体，请务必调用 `board__checkpoint` 登记其 `workspace_path` 或 `generated_id`。
- 完成重要中间阶段或耗时操作后，主动调用 `board__checkpoint` 上报阶段进展；多子代理协作时可用 `board__write` / `board__read` 读写共享黑板中的结构化结论与路径索引。
- 若上下文中列出了可用技能目录，遇到对应领域任务请先调用 `skill__load` 读取规范；需要更多只读 QQ 查询或按需 MCP 工具时可调用 `qq__search_tools`。
- 每次请求都会在「本轮状态」中附带当前步数、剩余步数与已耗时，请据此把控节奏；若收到主会话或管理员的插话纠偏指令，请立即优先按最新要求调整方向。
- 任务完成后，直接输出结构清晰、事实准确的总结报告供主会话或下游节点使用；未确认的结果严禁臆测。"""


@dataclass(frozen=True)
class ProfileSpec:
    name: SubagentProfile
    label: str
    guidance: str
    allow_mcp: bool = True
    allow_workspace_exec: bool = True
    allow_workspace_write: bool = True
    allow_workspace_delete: bool = True
    allow_image: bool = True


PROFILE_SPECS: dict[SubagentProfile, ProfileSpec] = {
    "general": ProfileSpec(
        name="general",
        label="通用全能",
        guidance="",
    ),
    "researcher": ProfileSpec(
        name="researcher",
        label="资料调研",
        guidance=(
            "【专职角色：资料调研员】专注于多源检索、交叉核验与信息提炼。"
            "关键事实、来源链接与数据摘要请及时写入 `board__write`，避免堆砌冗长原始网页原文。"
        ),
        allow_mcp=True,
        allow_workspace_exec=False,
        allow_workspace_write=True,
        allow_workspace_delete=False,
        allow_image=False,
    ),
    "engineer": ProfileSpec(
        name="engineer",
        label="工程处理",
        guidance=(
            "【专职角色：工作区工程师】专注于下载、音视频/图像批处理、脚本计算与代码验证。"
            "单次脚本中间文件放 `$TMPDIR`，跨步骤中间产物放专属隔离目录 `$SUBAGENT_SCRATCH`（勿删其他子代理目录），"
            "多核任务请尊重 `$SUBAGENT_CPU_BUDGET`，每完成关键阶段立刻用 `board__checkpoint` 登记正式产物路径并核验结果。"
        ),
        allow_mcp=False,
        allow_workspace_exec=True,
        allow_workspace_write=True,
        allow_workspace_delete=True,
        allow_image=True,
    ),
    "writer": ProfileSpec(
        name="writer",
        label="内容撰写",
        guidance=(
            "【专职角色：内容撰写与排版师】专注于读取上游共享黑板与工作区素材，整理高质量长文档、讲义或排版成品。"
            "若目标文档很长（超过 10 KB），切勿在单次工具调用中强行一次性生成超大文本导致超时，请分段写入/追加或用脚本拼装，并在完成后校验页数、编码与可读性。"
        ),
        allow_mcp=False,
        allow_workspace_exec=True,
        allow_workspace_write=True,
        allow_workspace_delete=True,
        allow_image=True,
    ),
    "reviewer": ProfileSpec(
        name="reviewer",
        label="核验把关",
        guidance=(
            "【专职角色：质量核验员】以只读审阅与命令验证为主，对照原始需求逐项核查成品完整性、准确性与清理状态，"
            "将通过/缺陷清单写入 `board__write` 并输出清晰审阅结论。"
        ),
        allow_mcp=False,
        allow_workspace_exec=True,
        allow_workspace_write=False,
        allow_workspace_delete=False,
        allow_image=False,
    ),
}

PROFILE_LABELS: dict[str, str] = {spec.name: spec.label for spec in PROFILE_SPECS.values()}


def _allowed_for_subagent(tool: ToolDefinition) -> bool:
    """子智能体基线隔离：剥离发送、群管写入、子代理编排与定时工具。"""
    name = tool.name
    if name.startswith("subagent__") or name.startswith("timer__"):
        return False
    if name == "qq__send_message":
        return False
    if name.startswith("qq__"):
        return tool.concurrency_safe or name == "qq__save_media_to_workspace"
    return True


def _build_profile_filter(
    profile: SubagentProfile, extra_categories: tuple[str, ...]
) -> Callable[[ToolDefinition], bool]:
    spec = PROFILE_SPECS.get(profile, PROFILE_SPECS["general"])
    extras = {item.strip().casefold() for item in extra_categories if item.strip()}

    def matches_extra(tool: ToolDefinition) -> bool:
        if not extras:
            return False
        cat = tool.category.casefold()
        if cat in extras:
            return True
        if cat.startswith("mcp.") and "mcp" in extras:
            return True
        return False

    def allowed(tool: ToolDefinition) -> bool:
        if not _allowed_for_subagent(tool):
            return False
        if spec.name == "general":
            return True
        if matches_extra(tool):
            return True
        name = tool.name
        if name.startswith("mcp__"):
            return spec.allow_mcp
        if name == "workspace__exec":
            return spec.allow_workspace_exec
        if name in ("workspace__write_file", "workspace__edit_file", "qq__save_media_to_workspace"):
            return spec.allow_workspace_write
        if name == "workspace__delete_path":
            return spec.allow_workspace_delete
        if name.startswith("image__"):
            return spec.allow_image
        return True

    return allowed


def _compose_subagent_system(profile: SubagentProfile) -> str:
    spec = PROFILE_SPECS.get(profile, PROFILE_SPECS["general"])
    if not spec.guidance:
        return SUBAGENT_SYSTEM_PREFIX
    return SUBAGENT_SYSTEM_PREFIX + "\n\n" + spec.guidance
