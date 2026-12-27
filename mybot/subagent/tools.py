"""面向主会话与子代理暴露的 `subagent__*` 协作工具集。"""

from ..contracts import ToolContext, ToolDefinition, ToolResult, model_binding
from ..session_view import scrub
from ..spill import OutputSpillStore
from .manager import SubagentManager
from .models import (
    CancelSubagentInput,
    InspectSubagentInput,
    ListSubagentsInput,
    NotifyParentInput,
    SendSubagentInput,
    SpawnSubagentInput,
    SubagentBusyError,
    SubagentNotFound,
)


def build_tools(manager: SubagentManager) -> list[ToolDefinition]:
    async def spawn_tool(ctx: ToolContext, req: SpawnSubagentInput) -> ToolResult:
        if ctx.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := ctx.recheck():
            return denied
        try:
            rec = await manager.spawn_async(ctx, req)
        except SubagentBusyError as exc:
            return ToolResult.failure(str(exc), "SubagentBusy")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")
        return ToolResult.success({
            "subagent_id": rec.id, "parent_subagent_id": rec.parent_subagent_id,
            "depth": rec.depth, "title": rec.title, "state": rec.state,
            "work_dir": rec.work_dir,
            "handed_off_messages": len(rec.handoff_messages),
            "handed_off_workspace_paths": [p for p in rec.handoff_workspace_paths],
            "handed_off_generated_ids": [g.id for g in rec.handoff_generated],
            "max_steps": rec.max_steps, "timeout_seconds": rec.timeout_seconds,
        })

    async def list_tool(ctx: ToolContext, req: ListSubagentsInput) -> ToolResult:
        if ctx.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        items = manager.list_for_scope(ctx.scope.key, include_finished=req.include_finished)
        return ToolResult.success({"subagents": items, "active": manager.active_count(ctx.scope.key), "total": len(items)})

    async def inspect_tool(ctx: ToolContext, req: InspectSubagentInput) -> ToolResult:
        if ctx.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        store = ctx.spill_store if isinstance(ctx.spill_store, OutputSpillStore) else None
        try:
            data = manager.inspect_for_agent(
                req.subagent_id.strip(), ctx.scope,
                tail=req.tail, offset=req.offset, include_report=req.include_report,
                report_offset=req.report_offset, report_limit=req.report_limit, spill_store=store,
            )
        except SubagentNotFound as exc:
            return ToolResult.failure(str(exc), "SubagentNotFound")
        return ToolResult.success(scrub(data))

    async def send_tool(ctx: ToolContext, req: SendSubagentInput) -> ToolResult:
        if ctx.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := ctx.recheck():
            return denied
        try:
            data = await manager.send_message(
                req.subagent_id.strip(), req.message,
                source="subagent" if ctx.is_subagent else "main_agent",
                sender_id=ctx.subagent_id if ctx.is_subagent else "",
                scope=ctx.scope, extra_steps=req.extra_steps, timeout_seconds=req.timeout_seconds,
                context=ctx,
                message_ids=req.message_ids,
                include_reply_chain=req.include_reply_chain,
                workspace_paths=req.workspace_paths,
                generated_ids=req.generated_ids,
            )
        except SubagentNotFound as exc:
            return ToolResult.failure(str(exc), "SubagentNotFound")
        except SubagentBusyError as exc:
            return ToolResult.failure(str(exc), "SubagentBusy")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")
        return ToolResult.success(data)

    async def notify_parent_tool(ctx: ToolContext, req: NotifyParentInput) -> ToolResult:
        if ctx.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if not ctx.is_subagent or not ctx.subagent_id:
            return ToolResult.failure("仅后台子代理可调用 subagent__notify_parent", "InvalidOperation")
        if denied := ctx.recheck():
            return denied
        try:
            data = await manager.notify_parent(
                ctx.subagent_id,
                req.message,
                wait_for_reply=req.wait_for_reply,
                artifacts=req.artifacts,
            )
        except SubagentNotFound as exc:
            return ToolResult.failure(str(exc), "SubagentNotFound")
        except SubagentBusyError as exc:
            return ToolResult.failure(str(exc), "SubagentBusy")
        except ValueError as exc:
            return ToolResult.failure(str(exc), "InvalidArguments")
        return ToolResult.success(data)

    async def cancel_tool(ctx: ToolContext, req: CancelSubagentInput) -> ToolResult:
        if ctx.cancelled():
            return ToolResult(status="cancelled", message="当前轮次已停止")
        if denied := ctx.recheck():
            return denied
        sub_id = req.subagent_id.strip()
        if ctx.is_subagent:
            target = manager.records.get(sub_id)
            if target is not None and target.scope == ctx.scope and not manager.is_descendant(sub_id, ctx.subagent_id):
                return ToolResult.failure("子代理仅允许取消自己派生的子任务", "PermissionDenied")
        cancelled = await manager.cancel(
            sub_id, scope=ctx.scope, reason=req.reason,
            source="subagent" if ctx.is_subagent else "main_agent",
        )
        if not cancelled:
            return ToolResult.failure("未找到属于当前会话且处于运行或排队状态的该子代理", "SubagentNotFound")
        return ToolResult.success({"subagent_id": sub_id, "cancelled": True, "state": "cancelled"})

    return [
        ToolDefinition(
            "subagent__spawn",
            "在后台启动独立上下文的子代理，立即返回 subagent_id；支持通过 message_ids/workspace_paths/generated_ids/work_dir 无损交接上下文与附件。完成后自动回传结果。",
            "subagent", model_binding(SpawnSubagentInput, spawn_tool), title="启动后台子代理",
        ),
        ToolDefinition(
            "subagent__list", "查看当前会话活跃及近期结束的子代理列表（含工作目录、产物与待澄清状态）。",
            "subagent", model_binding(ListSubagentsInput, list_tool), concurrency_safe=True, title="查看子代理列表",
        ),
        ToolDefinition(
            "subagent__inspect", "查看指定子代理的轨迹、实时命令输出与完整报告（支持 report_offset/report_limit 分段回读）。",
            "subagent", model_binding(InspectSubagentInput, inspect_tool), concurrency_safe=True, title="查看子代理详情",
        ),
        ToolDefinition(
            "subagent__send",
            "向同会话子代理发消息：等待回复（waiting_input）时回复并在原上下文无缝续跑；运行中在工具批结束后注入；已结束时在原上下文续跑。可附带 message_ids/workspace_paths/generated_ids。",
            "subagent", model_binding(SendSubagentInput, send_tool), title="发送消息或续跑子代理",
        ),
        ToolDefinition(
            "subagent__notify_parent",
            "子代理主动向父代理汇报阶段进展或请求澄清：wait_for_reply=false 异步汇报并继续执行；wait_for_reply=true 暂停并释放并发槽位，等待父代理用 subagent__send 回复后原上下文续跑。",
            "subagent", model_binding(NotifyParentInput, notify_parent_tool), title="向父代理汇报或请求澄清",
        ),
        ToolDefinition(
            "subagent__cancel", "停止运行、等待回复或排队中的子代理（子代理仅可取消自己派生的子任务）。",
            "subagent", model_binding(CancelSubagentInput, cancel_tool), title="停止子代理",
        ),
    ]
