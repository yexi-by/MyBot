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
                    "等待前置依赖完成后启动；"
                    if record.state == "waiting"
                    else "并发已满，排队等待启动；"
                    if record.state == "queued"
                    else "后台运行中；"
                )
                + "无其他事项可直接结束本轮，完成后自动唤醒。",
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
                "notice": f"工作流「{wf.title}」（{wf.id}，{len(wf.node_keys)} 个节点）已启动；无其他事项可直接结束本轮等待唤醒。",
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
                "在后台启动独立上下文的子代理（可指定角色 profile、前置依赖 depends_on 与思考等级），"
                "立即返回 subagent_id，完成后自动唤醒当前会话。"
            ),
            "subagent",
            model_binding(SpawnSubagentInput, spawn_tool),
            title="启动后台子代理",
        ),
        ToolDefinition(
            "subagent__orchestrate",
            (
                "编排多子代理工作流：按节点依赖并行或串行运行多个专职子代理（researcher/engineer/writer/reviewer），"
                "通过共享黑板传递文件与结论，全部结束后统一唤醒主会话。"
            ),
            "subagent",
            model_binding(OrchestrateWorkflowInput, orchestrate_tool),
            title="编排多子代理工作流",
        ),
        ToolDefinition(
            "subagent__list",
            "查看当前会话活跃及近期结束的子代理、工作流进度、已登记工件与共享黑板摘要。",
            "subagent",
            model_binding(ListSubagentsInput, list_tool),
            concurrency_safe=True,
            title="查看子代理与工作流",
        ),
        ToolDefinition(
            "subagent__inspect",
            "查看指定子代理的会话记录、实时命令输出尾部、检查点与报告，或查看工作流的节点状态与黑板内容。",
            "subagent",
            model_binding(InspectSubagentInput, inspect_tool),
            concurrency_safe=True,
            title="阅读子代理或工作流详情",
        ),
        ToolDefinition(
            "subagent__send",
            "向子代理或工作流发送指示：运行中实时注入纠偏说明；已结束或超时时在原上下文续跑，并自动恢复被跳过的下游节点。",
            "subagent",
            model_binding(SendSubagentInput, send_tool),
            title="纠偏或续跑子代理",
        ),
        ToolDefinition(
            "subagent__cancel",
            "停止指定的运行/排队中子代理，或整体停止一个工作流及其工作区命令。",
            "subagent",
            model_binding(CancelSubagentInput, cancel_tool),
            title="停止子代理或工作流",
        ),
    ]
