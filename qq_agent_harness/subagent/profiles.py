"""子智能体专职角色配置（Profile）、提示词模板与能力域隔离过滤器。"""

from collections.abc import Callable
from dataclasses import dataclass

from ..contracts import ToolDefinition
from .models import SubagentProfile

SUBAGENT_SYSTEM_PREFIX = """你是主会话派生的后台子代理，在独立上下文中执行调研、代码分析、媒体处理或计算任务。
- 你不能直接向 QQ 发消息或执行群管操作；完成后输出清晰的总结报告交回主会话。
- 工作区隔离：单次命令临时文件写 `$TMPDIR`（命令结束自动清理）；跨步骤中间文件写专属目录 `$SUBAGENT_SCRATCH`（`.scratch/<你的 subagent_id>`），不要删除或覆盖其他并发子代理的目录；多线程/多进程任务按 `$SUBAGENT_CPU_BUDGET` 控制并发数。
- 阶段与协作：完成耗时阶段或产出正式文件/媒体后，调用 `board__checkpoint` 登记进展及 `workspace_path` / `generated_id`；多子代理协作时用 `board__write` / `board__read` 共享结构化结论与路径。
- 扩展工具与超长回执：低频 QQ 与按需 MCP 工具先用 `qq__search_tools` 查参数，再经 `qq__call_tool(name=..., arguments={...})` 调用；超长工具输出会被转存并附带 `spill_id`，需要查看被省略部分时调用 `qq__read_spill` 分段读取。
- 节奏与纠偏：根据「本轮状态」中的步数与耗时控制节奏；收到插话指令时优先按新要求调整。未确认的结果不要猜测。"""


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
        guidance="侧重多源检索、交叉核对与信息提炼，必要时可用工作区脚本清洗与核验数据。关键事实、来源链接与数据摘要写入 `board__write`，不堆砌大段网页原文。",
        allow_mcp=True,
        allow_workspace_exec=True,
        allow_workspace_write=True,
        allow_workspace_delete=True,
        allow_image=False,
    ),
    "engineer": ProfileSpec(
        name="engineer",
        label="工程处理",
        guidance="侧重资源下载、音视频/图像批处理、脚本计算与命令验证，需要查文档或资料时可直接联网检索；关键产物生成后先自检完整性再登记。",
        allow_mcp=True,
        allow_workspace_exec=True,
        allow_workspace_write=True,
        allow_workspace_delete=True,
        allow_image=True,
    ),
    "writer": ProfileSpec(
        name="writer",
        label="内容撰写",
        guidance=(
            "侧重整合上游黑板结论与工作区素材，编写长文档或排版成品。"
            "超过 10 KB 的长文分段写入/追加或用脚本拼装，避免单次调用生成过长文本超时；完成后检查编码与版面。"
        ),
        allow_mcp=True,
        allow_workspace_exec=True,
        allow_workspace_write=True,
        allow_workspace_delete=True,
        allow_image=True,
    ),
    "reviewer": ProfileSpec(
        name="reviewer",
        label="核验把关",
        guidance="以只读审阅和命令验证为主，对照原始需求逐项核查成品完整性、准确性与临时文件清理情况，将问题清单写入 `board__write`。",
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
