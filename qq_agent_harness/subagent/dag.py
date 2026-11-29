"""DAG 拓扑排序、上游成果交接、续跑依赖复活与主会话唤醒报文格式化。"""

import time
from collections import OrderedDict

from ..contracts import JsonObject, JsonValue
from .models import (
    MAX_INLINE_REPORT_CHARS,
    MAX_UPSTREAM_REPORT_CHARS,
    SubagentRecord,
    WorkflowNodeInput,
    WorkflowRecord,
    _truncate_text,
)
from .profiles import PROFILE_LABELS


def _topological_order(nodes: list[WorkflowNodeInput]) -> list[WorkflowNodeInput]:
    """Kahn 拓扑排序：校验唯一键、合法依赖及无环性，并保持同层声明顺序。"""
    by_key: dict[str, WorkflowNodeInput] = {}
    order_index: dict[str, int] = {}
    for index, node in enumerate(nodes):
        if node.key in by_key:
            raise ValueError(f"工作流存在重复节点 key：{node.key}")
        by_key[node.key] = node
        order_index[node.key] = index

    in_degree: dict[str, int] = {node.key: 0 for node in nodes}
    dependents: dict[str, list[str]] = {node.key: [] for node in nodes}
    for node in nodes:
        seen_deps: set[str] = set()
        for dep in node.depends_on:
            if dep == node.key:
                raise ValueError(f"节点 {node.key} 不能依赖自身")
            if dep not in by_key:
                raise ValueError(f"节点 {node.key} 引用了不存在的上游依赖：{dep}")
            if dep in seen_deps:
                continue
            seen_deps.add(dep)
            in_degree[node.key] += 1
            dependents[dep].append(node.key)

    ready = [node.key for node in nodes if in_degree[node.key] == 0]
    ordered: list[WorkflowNodeInput] = []
    while ready:
        current = ready.pop(0)
        ordered.append(by_key[current])
        for child in dependents[current]:
            in_degree[child] -= 1
            if in_degree[child] == 0:
                ready.append(child)
        ready.sort(key=lambda key: order_index[key])

    if len(ordered) != len(nodes):
        cycle_nodes = [key for key, deg in in_degree.items() if deg > 0]
        raise ValueError(f"工作流依赖图存在循环，涉及节点：{', '.join(cycle_nodes)}")
    return ordered


def build_upstream_handoff(
    record: SubagentRecord, records: OrderedDict[str, SubagentRecord]
) -> list[JsonValue]:
    handoff: list[JsonValue] = []
    for dep_id in record.depends_on_ids:
        dep = records.get(dep_id)
        if dep is None:
            continue
        item: JsonObject = {
            "key": dep.node_key or dep.id,
            "subagent_id": dep.id,
            "title": dep.title,
            "profile": dep.profile,
            "state": dep.state,
        }
        if dep.error:
            item["error"] = dep.error
        if dep.report.strip():
            item["report"] = _truncate_text(dep.report.strip(), MAX_UPSTREAM_REPORT_CHARS)
        if dep.artifacts:
            item["artifacts"] = [art.public() for art in dep.artifacts]
        if dep.generated_ids:
            item["generated_ids"] = [gid for gid in dep.generated_ids]
        if latest := dep.latest_checkpoint:
            item["latest_checkpoint"] = latest.public()
        handoff.append(item)
    return handoff


def revive_dependents_after_resume(
    record: SubagentRecord,
    records: OrderedDict[str, SubagentRecord],
    workflows: OrderedDict[str, WorkflowRecord],
) -> int:
    """节点被续跑时，自动重新打开所属工作流并复活所有同会话尚未运行过的下游 skipped 节点。"""
    now = time.time()
    revived_ids: set[str] = {record.id}
    revived_count = 0
    changed = True
    while changed:
        changed = False
        for child in records.values():
            if child.id in revived_ids or child.scope != record.scope:
                continue
            if child.state != "skipped" or child.model is not None:
                continue
            if not any(dep_id in revived_ids for dep_id in child.depends_on_ids):
                continue
            if (
                child.workflow_id
                and child.workflow_id != record.workflow_id
                and (other_wf := workflows.get(child.workflow_id)) is not None
                and other_wf.cancel_requested
            ):
                continue
            child.state = "waiting"
            child.error = ""
            child.finished_at = None
            child.updated_at = now
            revived_ids.add(child.id)
            revived_count += 1
            changed = True
    if record.workflow_id and (wf := workflows.get(record.workflow_id)) is not None:
        if wf.state != "running":
            wf.state = "running"
            wf.cancel_requested = False
            wf.finished_at = None
            wf.updated_at = now
            wf.run_generation += 1
    return revived_count


def format_wakeup(
    record: SubagentRecord,
    event_type: str,
    *,
    live_execution: JsonObject | None = None,
) -> str:
    now = time.time()
    elapsed = record.elapsed(now)
    labels = {
        "completed": "已完成",
        "step_limit": "已达步数上限并汇总",
        "timeout": "运行超时",
        "failed": "运行失败",
        "skipped": "前置依赖失败已跳过",
        "check_in": "定时进度巡检",
        "stall_warning": "停滞告警（疑似卡顿）",
    }
    role_tag = (
        f"·{PROFILE_LABELS.get(record.profile, record.profile)}"
        if record.profile != "general"
        else ""
    )
    wf_tag = f"｜工作流 {record.workflow_id}({record.node_key})" if record.workflow_id else ""
    header = (
        f"[子代理 {record.id}（{record.title}{role_tag}）{labels.get(event_type, event_type)}]"
    )
    meta_parts = [
        f"状态：{record.state}",
        f"步数：{record.steps}/{record.max_steps}（累计 {record.total_steps}）",
        f"耗时：{elapsed} 秒",
    ]
    if wf_tag:
        meta_parts.append(wf_tag.lstrip("｜"))
    if record.retry_count > 0:
        meta_parts.append(f"模型重试：{record.retry_count} 次")
    if record.generated_ids:
        meta_parts.append("生成媒体：" + "、".join(record.generated_ids))
    lines = [header, "｜".join(meta_parts)]
    if latest := record.latest_checkpoint:
        pct = f"（{latest.percent}%）" if latest.percent is not None else ""
        lines.append(f"最新进度：{latest.stage}{pct} — {latest.summary}")
    if record.artifacts:
        art_preview = "；".join(
            (art.path or art.generated_id)
            + (f"（{art.description}）" if art.description else "")
            for art in record.artifacts[:8]
        )
        lines.append(f"已登记工件（{len(record.artifacts)}）：{art_preview}")

    if event_type in ("check_in", "stall_warning"):
        idle = record.idle_seconds(now)
        active_op = record.current_tool or "等待模型响应"
        steer_tag = f"｜待消费纠偏：{len(record.inbox)} 条" if record.inbox else ""
        lines.append(
            f"距上次进展已过 {idle} 秒｜当前执行：{active_op}｜最近工具：{record.last_tool or '无'}{steer_tag}"
        )
        if record.retry_count > 0 or record.last_request_error:
            retry_parts = [f"模型重试：累计 {record.retry_count} 次"]
            if record.consecutive_retries > 0:
                retry_parts.append(f"当前连续重试 {record.consecutive_retries} 次")
            if record.last_request_error:
                retry_parts.append(f"最近错误：{record.last_request_error}")
            lines.append("｜".join(retry_parts))
        if live_execution is not None:
            cmd_preview = str(live_execution.get("command_preview") or "")
            exec_elapsed = live_execution.get("elapsed_seconds")
            exec_state = str(live_execution.get("state") or "running")
            out_tail = str(live_execution.get("output_tail") or "").strip()
            state_txt = "排队中" if exec_state == "queued" else "运行中"
            lines.append(f"工作区命令（{state_txt}，已耗时 {exec_elapsed} 秒）：{cmd_preview}")
            if out_tail:
                tail_excerpt = out_tail[-400:] if len(out_tail) > 400 else out_tail
                lines.append(f"实时输出尾部：\n{tail_excerpt}")
        lines.append(
            "提示：如需排查是否偏离目标或卡死，可调用 `subagent__inspect` 查看其会话，"
            "必要时用 `subagent__send` 纠偏或 `subagent__cancel` 终止；若一切正常且暂无需回复群友，可本轮不发言继续挂起。"
        )
        return "\n".join(lines)
    if event_type in ("timeout", "failed", "skipped"):
        lines.append(f"原因：{record.error or '未知错误'}")
        if record.last_request_error and record.last_request_error not in record.error:
            lines.append(f"最近模型请求错误：{record.last_request_error}")
        if record.report.strip():
            preview = _truncate_text(record.report.strip(), MAX_INLINE_REPORT_CHARS // 2)
            report_heading = "超时前自动收尾汇报" if event_type == "timeout" else "中断前阶段汇报"
            lines.append(f"{report_heading}：\n{preview}")
        lines.append(
            "提示：可调用 `subagent__inspect` 查看中断前已获取的线索，"
            "必要时调用 `subagent__send` 在原上下文中续跑（若属工作流或存在依赖链将自动恢复后续节点），或直接向群友说明当前情况。"
        )
        return "\n".join(lines)

    report = record.report.strip() or "（子代理未输出正文报告）"
    if len(report) > MAX_INLINE_REPORT_CHARS:
        preview = report[:MAX_INLINE_REPORT_CHARS]
        lines.append(f"汇报内容：\n{preview}")
        lines.append(
            f"[报告共 {len(report)} 字，已截断前 {MAX_INLINE_REPORT_CHARS} 字；"
            f'如需后续全文，请调用 subagent__inspect(subagent_id="{record.id}", '
            f"report_offset={MAX_INLINE_REPORT_CHARS})]"
        )
    else:
        lines.append(f"汇报内容：\n{report}")
    if event_type == "step_limit":
        lines.append(
            "提示：子代理已达到本轮步数上限并输出阶段性成果；如需继续深入，可调用 `subagent__send` 在原上下文续跑。"
        )
    return "\n".join(lines)


def format_workflow_wakeup(
    wf: WorkflowRecord, records: OrderedDict[str, SubagentRecord]
) -> str:
    now = time.time()
    state_labels = {
        "completed": "已全部完成",
        "partial": "部分完成（存在失败或跳过节点）",
        "failed": "执行失败",
        "cancelled": "已停止",
    }
    nodes = wf.node_records(records)
    ok_count = sum(1 for n in nodes if n.state in ("completed", "step_limit"))
    fail_count = sum(1 for n in nodes if n.state in ("failed", "timeout", "cancelled"))
    skip_count = sum(1 for n in nodes if n.state == "skipped")
    lines = [
        f"[多子代理工作流 {wf.id}（{wf.title}）{state_labels.get(wf.state, wf.state)}]",
        f"状态：{wf.state}｜节点：{ok_count}/{len(nodes)} 完成"
        + (f"（失败 {fail_count} / 跳过 {skip_count}）" if (fail_count or skip_count) else "")
        + f"｜总耗时：{wf.elapsed(now)} 秒",
        "各节点状态：",
    ]
    all_gen_ids: list[str] = []
    for rec in nodes:
        for gid in rec.generated_ids:
            if gid not in all_gen_ids:
                all_gen_ids.append(gid)
        role = PROFILE_LABELS.get(rec.profile, rec.profile)
        extra = ""
        if rec.error:
            extra = f"｜原因：{rec.error}"
        elif latest := rec.latest_checkpoint:
            extra = f"｜阶段：{latest.stage}"
        if rec.retry_count > 0:
            extra += f"｜重试 {rec.retry_count} 次"
        lines.append(
            f"- [{rec.node_key}] {rec.title}（{role}，{rec.id}）："
            f"{rec.state}｜{rec.steps}/{rec.max_steps} 步｜{rec.elapsed(now)} 秒{extra}"
        )

    if all_gen_ids:
        lines.append("生成媒体：" + "、".join(all_gen_ids))
    if wf.blackboard.artifacts:
        art_lines = [
            f"- {art.path or art.generated_id}（{art.kind}，来自 {art.producer_title}）"
            + (f"：{art.description}" if art.description else "")
            for art in wf.blackboard.artifacts.values()
        ]
        lines.append("已登记工件清单：\n" + "\n".join(art_lines))
    if wf.blackboard.entries:
        key_list = "、".join(
            f"{e.key}（{e.summary[:40]}）" for e in wf.blackboard.entries.values()
        )
        lines.append(f"共享黑板条目（{len(wf.blackboard.entries)}）：{key_list}")

    depended_on: set[str] = {dep_id for rec in nodes for dep_id in rec.depends_on_ids}
    sink_nodes = [
        rec for rec in nodes if rec.id not in depended_on and rec.report.strip()
    ]
    if not sink_nodes:
        sink_nodes = [rec for rec in nodes if rec.report.strip()]
    if sink_nodes:
        per_budget = max(2000, MAX_INLINE_REPORT_CHARS // max(1, len(sink_nodes)))
        lines.append("核心成果汇报：")
        for rec in sink_nodes:
            body = _truncate_text(rec.report.strip(), per_budget)
            lines.append(f"### [{rec.node_key}] {rec.title}\n{body}")

    if wf.state in ("partial", "failed"):
        lines.append(
            "提示：可调用 `subagent__inspect(workflow_id=...)` 查看详情，或对失败/超时节点调用 "
            "`subagent__send(subagent_id=...)` 原上下文续跑，系统将自动恢复后续被跳过的依赖节点。"
        )
    return "\n".join(lines)
