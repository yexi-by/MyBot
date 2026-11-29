"""面向主会话模型暴露的子代理与工作流编排工具定义。"""

from ..contracts import JsonObject, ToolContext, ToolDefinition, ToolResult, model_binding
from ..session_view import scrub
from .manager import SubagentManager
from .models import (
    CancelSubagentInput,
    InspectSubagentInput,
    ListSubagentsInput,
    OrchestrateWorkflowInput,
    SendSubagentInput,
    SpawnSubagentInput,
    SubagentBusyError,
    SubagentNotFound,
)


def build_tools(manager: SubagentManager) -> list[ToolDefinition]:
    async def spawn_tool(context: ToolContext, request: SpawnSubagentInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := context.recheck():
            return denied
        try:
            record = manager.spawn(context, request)
        except SubagentBusyError as exc:
            return ToolResult.failure(str(exc), "SubagentBusy")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")
        return ToolResult.success(
            {
                "subagent_id": record.id,
                "title": record.title,
                "profile": record.profile,
                "state": record.state,
                "max_steps": record.max_steps,
                "timeout_seconds": record.timeout_seconds,
                "depends_on": [d for d in record.depends_on_ids],
                "notice": (
                    "子代理已登记并等待前置依赖完成后自动启动；"
                    if record.state == "waiting"
                    else "当前并发名额已满，子代理已进入公平排队队列，空出槽位后将自动启动；"
                    if record.state == "queued"
                    else "子代理已在后台异步启动；"
                )
                + "如果当前还有其他事情（如先回复群友或继续派发子任务）可继续执行，没有其他事情可直接结束本轮挂起等待。"
                "挂起期间群友 @ 你仍会正常响应，子代理完成后系统会自动唤醒你并带回结果。",
            }
        )

    async def orchestrate_tool(
        context: ToolContext, request: OrchestrateWorkflowInput
    ) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := context.recheck():
            return denied
        try:
            wf = manager.orchestrate(context, request)
        except SubagentBusyError as exc:
            return ToolResult.failure(str(exc), "SubagentBusy")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")
        return ToolResult.success(
            {
                **wf.summary(manager.records),
                "notice": (
                    f"多子代理工作流「{wf.title}」（{wf.id}）已启动，共编排 {len(wf.node_keys)} 个节点。"
                    "编排器会自动按依赖图并行推进并在节点间交接工件与共享黑板；"
                    "你可先简短告知群友已受理，随后结束本轮挂起等待，系统将在全部收敛后单次聚合唤醒你。"
                ),
            }
        )

    async def list_tool(context: ToolContext, request: ListSubagentsInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        items = manager.list_for_scope(context.scope.key, include_finished=request.include_finished)
        workflows = manager.list_workflows_for_scope(
            context.scope.key, include_finished=request.include_finished
        )
        payload: JsonObject = {
            "subagents": items,
            "workflows": workflows,
            "active": manager.active_count(context.scope.key),
            "total": len(items),
        }
        if board := manager.blackboard_for_scope(context.scope.key):
            payload["blackboard"] = board
        return ToolResult.success(payload)

    async def inspect_tool(context: ToolContext, request: InspectSubagentInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        try:
            if request.workflow_id.strip():
                data = manager.inspect_workflow_for_agent(
                    request.workflow_id.strip(), context.scope
                )
            else:
                data = manager.inspect_for_agent(
                    request.subagent_id.strip(),
                    context.scope,
                    tail=request.tail,
                    offset=request.offset,
                    include_report=request.include_report,
                    report_offset=request.report_offset,
                )
        except SubagentNotFound as exc:
            return ToolResult.failure(str(exc), "SubagentNotFound")
        return ToolResult.success(scrub(data))

    async def send_tool(context: ToolContext, request: SendSubagentInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := context.recheck():
            return denied
        try:
            if request.workflow_id.strip():
                data = await manager.broadcast_workflow_steer(
                    request.workflow_id.strip(),
                    request.message,
                    source="main_agent",
                    scope=context.scope,
                )
            else:
                data = await manager.send_message(
                    request.subagent_id.strip(),
                    request.message,
                    source="main_agent",
                    scope=context.scope,
                    extra_steps=request.extra_steps,
                    timeout_seconds=request.timeout_seconds,
                )
        except SubagentNotFound as exc:
            return ToolResult.failure(str(exc), "SubagentNotFound")
        except SubagentBusyError as exc:
            return ToolResult.failure(str(exc), "SubagentBusy")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")
        return ToolResult.success(data)

    async def cancel_tool(context: ToolContext, request: CancelSubagentInput) -> ToolResult:
        if context.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := context.recheck():
            return denied
        if request.workflow_id.strip():
            try:
                data = await manager.cancel_workflow(
                    request.workflow_id.strip(),
                    scope=context.scope,
                    reason=request.reason,
                    source="main_agent",
                )
            except SubagentNotFound as exc:
                return ToolResult.failure(str(exc), "SubagentNotFound")
            return ToolResult.success(data)
        sub_id = request.subagent_id.strip()
        cancelled = await manager.cancel(
            sub_id, scope=context.scope, reason=request.reason, source="main_agent"
        )
        if not cancelled:
            return ToolResult.failure(
                "未找到属于当前会话且处于运行或排队状态的该子代理（可能已结束、已取消或不存在）",
                "SubagentNotFound",
            )
        return ToolResult.success({"subagent_id": sub_id, "cancelled": True, "state": "cancelled"})

    return [
        ToolDefinition(
            "subagent__spawn",
            (
                "异步启动一个独立上下文的后台子智能体（支持专职角色 profile、前置依赖 depends_on、"
                "独立思考等级与公平排队调度），立即返回 subagent_id 而不阻塞当前对话。"
                "启动后可继续处理其他事项，无其他事项时直接结束本轮挂起，完成后系统会自动唤醒你。"
            ),
            "subagent",
            model_binding(SpawnSubagentInput, spawn_tool),
            title="启动后台子代理",
        ),
        ToolDefinition(
            "subagent__orchestrate",
            (
                "一次性编排多子代理有向无环图（DAG）工作流：支持并行扇出、多阶段依赖汇合、"
                "专职角色分工（researcher/engineer/writer/reviewer）、共享黑板与工件自动交接，"
                "并在整个工作流收敛后单次聚合唤醒主会话，适合复杂长流程或多路并行调研。"
            ),
            "subagent",
            model_binding(OrchestrateWorkflowInput, orchestrate_tool),
            title="编排多子代理工作流",
        ),
        ToolDefinition(
            "subagent__list",
            "查看当前会话下活跃及近期结束的后台子代理、多子代理工作流进度、已登记工件与共享黑板摘要。",
            "subagent",
            model_binding(ListSubagentsInput, list_tool),
            concurrency_safe=True,
            title="查看子代理与工作流",
        ),
        ToolDefinition(
            "subagent__inspect",
            "只读查看指定子代理的会话轨迹、实时运行命令输出尾部、阶段检查点与分段报告，或查看指定工作流的完整节点图与共享黑板内容。",
            "subagent",
            model_binding(InspectSubagentInput, inspect_tool),
            concurrency_safe=True,
            title="阅读子代理或工作流详情",
        ),
        ToolDefinition(
            "subagent__send",
            "向子代理或工作流发送指示：运行中实时注入纠偏指令；对已结束/超时子代理调用将在原上下文续跑并自动恢复被跳过的下游工作流节点。",
            "subagent",
            model_binding(SendSubagentInput, send_tool),
            title="纠偏或续跑子代理",
        ),
        ToolDefinition(
            "subagent__cancel",
            "立即停止当前会话下指定运行/排队中的子代理，或整体停止一个多子代理工作流及其关联工作区命令。",
            "subagent",
            model_binding(CancelSubagentInput, cancel_tool),
            title="停止子代理或工作流",
        ),
    ]
