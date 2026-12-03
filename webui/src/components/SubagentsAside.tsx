import { useEffect, useMemo, useState } from "react";
import {
  Bot,
  ChevronDown,
  ChevronUp,
  CircleStop,
  GitBranch,
  PanelRightClose,
  PanelRightOpen,
  Send,
  Terminal,
  X,
} from "lucide-react";
import { scopeLabel } from "../lib/conversations";
import { formatBytes, formatDuration, formatRelative, parseScopeKey } from "../lib/format";
import { subagentProfileLabel, subagentState, turnState, workflowState } from "../lib/labels";
import { linkHandler } from "../lib/navigation";
import { toolsResource, useGroupNames, useResource } from "../lib/resource";
import {
  isSubagentActive,
  isSubagentExecuting,
  pretty,
  sendWorkflowInstruction,
  sessionRoute,
  stopSubagent,
  stopWorkflow,
  subagentRoute,
  useWorkflowDetail,
} from "../lib/sessions";
import type {
  BlackboardSnapshot,
  RuntimeEnvelope,
  SubagentSummary,
  WorkflowNodeSummary,
  WorkflowSummary,
} from "../lib/types";
import type { Tone } from "../lib/ui";
import { Badge, Button, IconButton, Meter, Segmented, Spinner, StatusDot } from "./primitives";
import { QQAvatar } from "./shell";

type AgentFilter = "all" | "active" | "done";

const stateTone = (state: string): Tone =>
  state === "running" ? "accent" : state === "compacting" || state === "retrying" ? "warning" : "neutral";

const failurePolicyLabels: Record<string, string> = {
  fail_fast_dependents: "失败跳过下游",
  abort_all: "失败中止全部",
  continue_partial: "容错继续汇总",
};

const wakePolicyLabels: Record<string, string> = {
  on_complete: "收敛后单次唤醒",
  on_failure_or_complete: "失败或收敛时唤醒",
  each_node: "逐节点唤醒",
  silent: "静默不唤醒",
};

function useToolTitleMap() {
  const { data } = useResource(toolsResource);
  return useMemo(() => {
    const map = new Map<string, string>();
    for (const item of data?.tools ?? []) map.set(item.name, item.title);
    return map;
  }, [data]);
}

/** 详情页顶栏按钮：展开/收起右侧子代理常驻面板，带实时运行数提醒。 */
export function SubagentRailToggle({
  open,
  docked,
  activeCount,
  totalCount,
  onToggle,
}: {
  open: boolean;
  docked: boolean;
  activeCount: number;
  totalCount: number;
  onToggle: () => void;
}) {
  const Icon = open && docked ? PanelRightClose : PanelRightOpen;
  return (
    <button
      type="button"
      className={"btn btn-secondary aside-toggle-btn" + (open && docked ? " is-open" : "")}
      aria-expanded={open}
      title={open ? "收起右侧子代理面板" : "展开右侧子代理面板"}
      onClick={onToggle}
    >
      <Icon size={16} aria-hidden="true" />
      <span>子代理</span>
      {activeCount > 0 ? (
        <span className="aside-toggle-pill is-busy num">{activeCount}</span>
      ) : totalCount > 0 ? (
        <span className="aside-toggle-pill num">{totalCount}</span>
      ) : null}
    </button>
  );
}

function CompactBlackboard({ board }: { board: BlackboardSnapshot | null | undefined }) {
  if (!board || (board.entries.length === 0 && board.artifacts.length === 0)) return null;
  return (
    <div className="aside-wf-board">
      {board.artifacts.length > 0 && (
        <ul className="aside-wf-artifacts">
          {board.artifacts.map((art, idx) => (
            <li key={`${art.path || art.generated_id}:${idx}`} className="aside-wf-artifact">
              <Badge>{art.kind}</Badge>
              <span className="mono tiny truncate" title={art.path || art.generated_id}>
                {art.path || art.generated_id}
              </span>
            </li>
          ))}
        </ul>
      )}
      {board.entries.length > 0 && (
        <details className="entry-details">
          <summary>工作流黑板（{board.entries.length} 项）</summary>
          <ul className="checkpoint-list">
            {board.entries.map((entry) => (
              <li key={entry.key} className="checkpoint-item">
                <div className="checkpoint-head">
                  <span className="mono tiny">{entry.key}</span>
                  <span className="tiny muted num">
                    v{entry.version} · {formatBytes(entry.size_bytes)}
                  </span>
                </div>
                {entry.summary && <p className="tiny secondary">{entry.summary}</p>}
                {entry.value !== undefined && (
                  <pre className="entry-pre board-entry-value">{pretty(entry.value)}</pre>
                )}
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

function AsideSubagentCard({
  scopeKey,
  item,
  selected,
  toolTitles,
  onNavigate,
}: {
  scopeKey: string;
  item: SubagentSummary;
  selected: boolean;
  toolTitles: Map<string, string>;
  onNavigate?: () => void;
}) {
  const st = subagentState(item.state);
  const active = isSubagentActive(item.state);
  const executing = isSubagentExecuting(item.state);
  const href = subagentRoute(scopeKey, item.subagent_id);
  const retryCount = item.retry_count ?? 0;
  const consecRetries = item.consecutive_retries ?? 0;
  const hasPercent = typeof item.progress?.percent === "number";
  const showMeter = executing || hasPercent;
  const meterValue = hasPercent ? item.progress!.percent! : item.step;
  const meterMax = hasPercent ? 100 : Math.max(1, item.max_steps);
  const meterTone: Tone =
    item.state === "failed"
      ? "danger"
      : item.state === "retrying" || item.state === "timeout" || item.state === "step_limit"
        ? "warning"
        : item.state === "completed"
          ? "success"
          : "accent";
  const errorText =
    item.error ||
    (item.state === "retrying" || consecRetries > 0 ? item.last_request_error || "" : "");

  return (
    <li
      className={
        "aside-card aside-sub-card" +
        (selected ? " is-selected" : "") +
        (executing ? " is-running tone-" + st.tone : "")
      }
    >
      <div className="aside-sub-head">
        <span className={"aside-dot-wrap tone-" + st.tone + (executing ? " is-pulsing" : "")}>
          <StatusDot tone={st.tone} />
        </span>
        <a
          href={href}
          onClick={linkHandler(href, onNavigate)}
          className="aside-card-link"
          aria-current={selected ? "page" : undefined}
        >
          {item.title}
        </a>
        {active && (
          <IconButton
            size="sm"
            tone="danger"
            icon={CircleStop}
            label={"停止子代理：" + item.title}
            className="aside-card-action"
            onClick={(event) => {
              event.stopPropagation();
              void stopSubagent(item.subagent_id, item.title);
            }}
          />
        )}
      </div>

      <div className="aside-sub-badges">
        <Badge tone={st.tone}>{st.text}</Badge>
        {item.profile && item.profile !== "general" && (
          <Badge>{subagentProfileLabel(item.profile)}</Badge>
        )}
        {(consecRetries > 0 || retryCount > 0) && (
          <Badge tone="warning">
            {consecRetries > 0 ? `连续重试 ${consecRetries}` : `重试 ${retryCount}`}
          </Badge>
        )}
        {item.pending_steers > 0 && <Badge tone="accent">待纠偏 {item.pending_steers}</Badge>}
        {!active && item.can_resume && <span className="aside-tag">可续跑</span>}
      </div>

      {showMeter && (
        <div className="aside-sub-meter">
          <Meter
            label={item.title + " 进度"}
            value={meterValue}
            max={meterMax}
            tone={meterTone}
          />
        </div>
      )}

      <div className="aside-sub-meta tiny muted num">
        <span>
          {item.step}/{item.max_steps} 步
        </span>
        <span>·</span>
        <span>{formatDuration(item.elapsed_seconds)}</span>
        {executing && item.idle_seconds >= 15 && (
          <>
            <span>·</span>
            <span>静默 {formatDuration(item.idle_seconds)}</span>
          </>
        )}
        {hasPercent && (
          <>
            <span>·</span>
            <span>{item.progress!.percent}%</span>
          </>
        )}
        {(item.artifacts?.length ?? 0) > 0 && (
          <>
            <span>·</span>
            <span>{item.artifacts!.length} 工件</span>
          </>
        )}
      </div>

      {item.live_execution ? (
        <div className="aside-live-cmd">
          <Terminal size={12} aria-hidden="true" />
          <code className="truncate" title={item.live_execution.command_preview}>
            {item.live_execution.state === "queued" ? "[排队] " : ""}
            {item.live_execution.command_preview}
          </code>
          <span className="tiny muted num nowrap">
            {item.live_execution.state === "queued"
              ? "等待槽位"
              : formatBytes(item.live_execution.output_bytes)}
          </span>
        </div>
      ) : executing ? (
        <div className="aside-live-tool tiny muted">
          <span className="aside-live-arrow" aria-hidden="true">
            ▸
          </span>
          <span className="truncate">
            {item.current_tool
              ? toolTitles.get(item.current_tool) ?? item.current_tool
              : "模型推理中"}
          </span>
          {item.progress?.stage && (
            <span className="aside-stage-pill truncate">{item.progress.stage}</span>
          )}
        </div>
      ) : item.progress?.stage ? (
        <p className="aside-sub-note tiny muted">
          {item.progress.stage}
          {item.progress.summary ? " · " + item.progress.summary : ""}
        </p>
      ) : null}

      {errorText && (
        <p className={"aside-sub-error tiny" + (item.state === "failed" ? " is-danger" : "")}>
          {errorText}
        </p>
      )}
    </li>
  );
}

function AsideWorkflowNodeRow({
  scopeKey,
  node,
  liveSummary,
  selected,
  toolTitles,
  onNavigate,
}: {
  scopeKey: string;
  node: WorkflowNodeSummary;
  liveSummary?: SubagentSummary;
  selected: boolean;
  toolTitles: Map<string, string>;
  onNavigate?: () => void;
}) {
  const nst = subagentState(node.state);
  const active = isSubagentActive(node.state);
  const executing = isSubagentExecuting(node.state);
  const href = subagentRoute(scopeKey, node.subagent_id);
  const liveExec = liveSummary?.live_execution ?? null;
  const currentTool = liveSummary?.current_tool || node.current_tool;
  const errorText =
    node.error ||
    (node.state === "retrying" || (node.consecutive_retries ?? 0) > 0
      ? node.last_request_error || ""
      : "");

  return (
    <li className={"aside-wf-node" + (selected ? " is-selected" : "")}>
      <div className="aside-wf-node-head">
        <span className={"aside-dot-wrap tone-" + nst.tone + (executing ? " is-pulsing" : "")}>
          <StatusDot tone={nst.tone} />
        </span>
        <a
          href={href}
          onClick={linkHandler(href, onNavigate)}
          className="aside-wf-node-link"
          aria-current={selected ? "page" : undefined}
        >
          <span className="mono aside-wf-node-key">{node.key}</span>
          <span className="truncate">{node.title}</span>
        </a>
        {active && (
          <IconButton
            size="sm"
            tone="danger"
            icon={CircleStop}
            label={"停止节点：" + node.title}
            className="aside-card-action"
            onClick={(event) => {
              event.stopPropagation();
              void stopSubagent(node.subagent_id, node.title);
            }}
          />
        )}
      </div>
      <div className="aside-wf-node-meta tiny muted num">
        <span className={"aside-wf-node-state tone-" + nst.tone}>{nst.text}</span>
        <span>·</span>
        <span>
          {node.step}/{node.max_steps} 步
        </span>
        {node.elapsed_seconds > 0 && (
          <>
            <span>·</span>
            <span>{formatDuration(node.elapsed_seconds)}</span>
          </>
        )}
        {node.depends_on.length > 0 && (
          <span className="truncate" title={"依赖 " + node.depends_on.join(", ")}>
            ← {node.depends_on.join(", ")}
          </span>
        )}
      </div>
      {liveExec ? (
        <div className="aside-live-cmd">
          <Terminal size={11} aria-hidden="true" />
          <code className="truncate" title={liveExec.command_preview}>
            {liveExec.state === "queued" ? "[排队] " : ""}
            {liveExec.command_preview}
          </code>
          <span className="tiny muted num nowrap">
            {liveExec.state === "queued" ? "排队" : formatBytes(liveExec.output_bytes)}
          </span>
        </div>
      ) : executing && currentTool ? (
        <div className="aside-live-tool tiny muted">
          <span className="aside-live-arrow" aria-hidden="true">
            ▸
          </span>
          <span className="truncate">{toolTitles.get(currentTool) ?? currentTool}</span>
        </div>
      ) : node.stage ? (
        <p className="aside-sub-note tiny muted">
          {node.stage}
          {node.percent !== undefined ? ` · ${node.percent}%` : ""}
        </p>
      ) : null}
      {errorText && (
        <p className={"aside-sub-error tiny" + (node.state === "failed" ? " is-danger" : "")}>
          {errorText}
        </p>
      )}
    </li>
  );
}

function AsideWorkflowCard({
  scopeKey,
  wf,
  activeSubagentId,
  subagentsById,
  toolTitles,
  onNavigate,
}: {
  scopeKey: string;
  wf: WorkflowSummary;
  activeSubagentId?: string;
  subagentsById: Map<string, SubagentSummary>;
  toolTitles: Map<string, string>;
  onNavigate?: () => void;
}) {
  const st = workflowState(wf.state);
  const running = wf.state === "running";
  const [expanded, setExpanded] = useState(false);
  const [showBroadcast, setShowBroadcast] = useState(false);
  const [steerText, setSteerText] = useState("");
  const [sending, setSending] = useState(false);

  const signal = `${wf.state}:${wf.updated_at}:${wf.counts.completed}:${wf.blackboard_entries}:${wf.artifact_count}`;
  const { detail, loading, error, refresh } = useWorkflowDetail(
    expanded ? wf.workflow_id : null,
    signal,
  );

  const meterTone: Tone =
    wf.state === "failed"
      ? "danger"
      : wf.state === "partial"
        ? "warning"
        : wf.state === "completed"
          ? "success"
          : "accent";

  const submitBroadcast = async () => {
    const trimmed = steerText.trim();
    if (!trimmed || sending) return;
    setSending(true);
    try {
      const result = await sendWorkflowInstruction(wf.workflow_id, trimmed);
      if (result) {
        setSteerText("");
        setShowBroadcast(false);
        if (expanded) refresh();
      }
    } finally {
      setSending(false);
    }
  };

  return (
    <li className={"aside-card aside-wf-card" + (running ? " is-running" : "")}>
      <div className="aside-wf-head">
        <GitBranch size={14} className="aside-wf-icon" aria-hidden="true" />
        <span className="aside-wf-title">{wf.title}</span>
        <Badge tone={st.tone}>{st.text}</Badge>
      </div>

      <div className="aside-wf-progress">
        <Meter
          label={wf.title + " 完成进度"}
          value={wf.counts.completed}
          max={Math.max(1, wf.counts.total)}
          tone={meterTone}
        />
        <div className="aside-sub-meta tiny muted num">
          <span>
            {wf.counts.completed}/{wf.counts.total} 节点
          </span>
          <span>·</span>
          <span>{formatDuration(wf.elapsed_seconds)}</span>
          {wf.artifact_count > 0 && (
            <>
              <span>·</span>
              <span>{wf.artifact_count} 工件</span>
            </>
          )}
          {wf.blackboard_entries > 0 && (
            <>
              <span>·</span>
              <span>黑板 {wf.blackboard_entries}</span>
            </>
          )}
        </div>
      </div>

      <ul className="aside-wf-nodes">
        {wf.nodes.map((node) => (
          <AsideWorkflowNodeRow
            key={node.subagent_id}
            scopeKey={scopeKey}
            node={node}
            liveSummary={subagentsById.get(node.subagent_id)}
            selected={activeSubagentId === node.subagent_id}
            toolTitles={toolTitles}
            onNavigate={onNavigate}
          />
        ))}
      </ul>

      <div className="aside-wf-actions">
        <Button
          size="sm"
          variant="ghost"
          icon={expanded ? ChevronUp : ChevronDown}
          onClick={() => setExpanded((v) => !v)}
        >
          {expanded ? "收起详情" : "策略与黑板"}
        </Button>
        <span className="grow" />
        {running && (
          <>
            <IconButton
              size="sm"
              icon={Send}
              label="向工作流全部活跃节点广播纠偏"
              onClick={() => setShowBroadcast((v) => !v)}
            />
            <IconButton
              size="sm"
              tone="danger"
              icon={CircleStop}
              label={"停止工作流：" + wf.title}
              onClick={() => void stopWorkflow(wf.workflow_id, wf.title)}
            />
          </>
        )}
      </div>

      {running && showBroadcast && (
        <div className="aside-wf-broadcast">
          <textarea
            className="subagent-control-input aside-wf-textarea"
            rows={2}
            value={steerText}
            disabled={sending}
            placeholder="广播纠偏指令给全部活跃/等待节点（Ctrl+Enter 发送）…"
            onChange={(event) => setSteerText(event.target.value)}
            onKeyDown={(event) => {
              if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
                event.preventDefault();
                void submitBroadcast();
              }
            }}
          />
          <div className="aside-wf-broadcast-foot">
            <Button size="sm" variant="ghost" disabled={sending} onClick={() => setShowBroadcast(false)}>
              取消
            </Button>
            <Button
              size="sm"
              variant="primary"
              icon={Send}
              loading={sending}
              disabled={!steerText.trim()}
              onClick={() => void submitBroadcast()}
            >
              广播
            </Button>
          </div>
        </div>
      )}

      {expanded && (
        <div className="aside-wf-detail">
          {loading && !detail ? (
            <div className="workflow-detail-loading">
              <Spinner label="加载详情…" />
            </div>
          ) : error && !detail ? (
            <p className="danger-text tiny" role="alert">
              读取失败：{error}
            </p>
          ) : detail ? (
            <>
              {detail.description && <p className="tiny secondary">{detail.description}</p>}
              <div className="chips">
                <span className="chip">
                  {failurePolicyLabels[detail.failure_policy] ?? detail.failure_policy}
                </span>
                <span className="chip">
                  {wakePolicyLabels[detail.wake_policy] ?? detail.wake_policy}
                </span>
                <span className="chip num">并行 {detail.max_parallel}</span>
              </div>
              <CompactBlackboard board={detail.blackboard} />
            </>
          ) : (
            <p className="tiny muted">该工作流详情已被回收。</p>
          )}
        </div>
      )}
    </li>
  );
}

/**
 * 会话页右侧常驻子代理与工作流面板：
 * 支持在主会话与任意后台子代理 / DAG 节点之间一键切换，实时展示步数、工具与终端输出。
 */
export function SubagentsAside({
  scopeKey,
  activeSubagentId,
  runtime,
  loading = false,
  docked,
  onClose,
  onNavigate,
}: {
  scopeKey: string;
  activeSubagentId?: string;
  runtime: RuntimeEnvelope | null;
  loading?: boolean;
  docked: boolean;
  onClose: () => void;
  onNavigate?: () => void;
}) {
  const groups = useGroupNames();
  const toolTitles = useToolTitleMap();
  const [filter, setFilter] = useState<AgentFilter>("all");

  useEffect(() => {
    setFilter("all");
  }, [scopeKey]);

  const scope = parseScopeKey(scopeKey);
  const sessionTitle = scopeLabel(scopeKey, groups);
  const sessionSummary = runtime?.sessions.find((item) => item.scope_key === scopeKey);
  const activeTurn = runtime?.turns.find((item) => item.scope_key === scopeKey);

  const scopeSubagents = useMemo(
    () => (runtime?.subagents ?? []).filter((item) => item.scope_key === scopeKey),
    [runtime?.subagents, scopeKey],
  );
  const scopeWorkflows = useMemo(
    () => (runtime?.workflows ?? []).filter((item) => item.scope_key === scopeKey),
    [runtime?.workflows, scopeKey],
  );
  const subagentsById = useMemo(
    () => new Map(scopeSubagents.map((item) => [item.subagent_id, item])),
    [scopeSubagents],
  );
  const workflowNodeIds = useMemo(() => {
    const ids = new Set<string>();
    for (const wf of scopeWorkflows) {
      for (const node of wf.nodes) ids.add(node.subagent_id);
    }
    return ids;
  }, [scopeWorkflows]);

  const activeCount = scopeSubagents.filter((item) => isSubagentActive(item.state)).length;
  const finishedCount = scopeSubagents.length - activeCount;
  const effectiveFilter: AgentFilter =
    (filter === "active" && activeCount === 0) || (filter === "done" && finishedCount === 0)
      ? "all"
      : filter;

  const visibleWorkflows = useMemo(() => {
    if (effectiveFilter === "all") return scopeWorkflows;
    if (effectiveFilter === "active") return scopeWorkflows.filter((wf) => wf.state === "running");
    return scopeWorkflows.filter((wf) => wf.state !== "running");
  }, [scopeWorkflows, effectiveFilter]);

  const standaloneSubagents = useMemo(
    () => scopeSubagents.filter((item) => !workflowNodeIds.has(item.subagent_id)),
    [scopeSubagents, workflowNodeIds],
  );
  const activeStandalone = useMemo(
    () =>
      effectiveFilter === "done"
        ? []
        : standaloneSubagents.filter((item) => isSubagentActive(item.state)),
    [standaloneSubagents, effectiveFilter],
  );
  const finishedStandalone = useMemo(
    () =>
      effectiveFilter === "active"
        ? []
        : standaloneSubagents.filter((item) => !isSubagentActive(item.state)),
    [standaloneSubagents, effectiveFilter],
  );

  const otherActiveSubagents = useMemo(
    () =>
      (runtime?.subagents ?? []).filter(
        (item) => item.scope_key !== scopeKey && isSubagentActive(item.state),
      ),
    [runtime?.subagents, scopeKey],
  );

  const mainState = sessionSummary?.state ?? activeTurn?.state ?? "idle";
  const mainIdle = Boolean(sessionSummary?.idle ?? activeTurn?.idle);
  const mainStateInfo = turnState(mainState, mainIdle);
  const mainHref = sessionRoute(scopeKey);
  const mainSelected = !activeSubagentId;

  return (
    <>
      <header className="aside-head">
        <div className="aside-head-title">
          <Bot size={16} className="aside-head-icon" aria-hidden="true" />
          <h3>子代理</h3>
          {activeCount > 0 ? (
            <Badge tone="accent">{activeCount} 运行中</Badge>
          ) : scopeSubagents.length > 0 ? (
            <span className="count">{scopeSubagents.length}</span>
          ) : null}
        </div>
        <IconButton
          size="sm"
          icon={docked ? PanelRightClose : X}
          label={docked ? "收起右侧子代理面板" : "关闭子代理面板"}
          onClick={onClose}
        />
      </header>

      <div className="aside-body">
        <section className="aside-section" aria-label="主会话">
          <div className="aside-section-label">主会话</div>
          <a
            href={mainHref}
            onClick={linkHandler(mainHref, onNavigate)}
            className={"aside-card aside-main-card" + (mainSelected ? " is-selected" : "")}
            aria-current={mainSelected ? "page" : undefined}
          >
            <QQAvatar
              kind={scope?.kind === "private" ? "user" : "group"}
              id={scope?.peer ?? ""}
              name={sessionTitle}
              size="sm"
            />
            <div className="aside-main-text">
              <div className="aside-main-top">
                <span className="truncate aside-main-name">{sessionTitle}</span>
                <Badge tone={stateTone(mainState)}>{mainStateInfo.text}</Badge>
              </div>
              <div className="tiny muted num truncate">
                {sessionSummary ? (
                  <>
                    第 {sessionSummary.turns} 轮
                    {sessionSummary.pending > 0 ? ` · 排队 ${sessionSummary.pending}` : ""}
                    {sessionSummary.updated_at > 0
                      ? ` · ${formatRelative(sessionSummary.updated_at)}`
                      : ""}
                  </>
                ) : activeTurn ? (
                  "正在建立会话"
                ) : (
                  "暂无保留上下文"
                )}
              </div>
            </div>
          </a>
        </section>

        {activeCount > 0 && finishedCount > 0 && (
          <div className="aside-filter">
            <Segmented
              size="sm"
              label="按状态筛选子代理"
              value={effectiveFilter}
              onChange={setFilter}
              options={[
                { value: "all", label: "全部", count: scopeSubagents.length },
                { value: "active", label: "运行中", count: activeCount },
                { value: "done", label: "已结束", count: finishedCount },
              ]}
            />
          </div>
        )}

        {visibleWorkflows.length > 0 && (
          <section className="aside-section" aria-label="多子代理工作流">
            <div className="aside-section-label">
              <span>工作流</span>
              <span className="num">{visibleWorkflows.length}</span>
            </div>
            <ul className="aside-card-list">
              {visibleWorkflows.map((wf) => (
                <AsideWorkflowCard
                  key={wf.workflow_id}
                  scopeKey={scopeKey}
                  wf={wf}
                  activeSubagentId={activeSubagentId}
                  subagentsById={subagentsById}
                  toolTitles={toolTitles}
                  onNavigate={onNavigate}
                />
              ))}
            </ul>
          </section>
        )}

        {activeStandalone.length > 0 && (
          <section className="aside-section" aria-label="运行中的子代理">
            <div className="aside-section-label">
              <span>运行中</span>
              <span className="num">{activeStandalone.length}</span>
            </div>
            <ul className="aside-card-list">
              {activeStandalone.map((item) => (
                <AsideSubagentCard
                  key={item.subagent_id}
                  scopeKey={scopeKey}
                  item={item}
                  selected={activeSubagentId === item.subagent_id}
                  toolTitles={toolTitles}
                  onNavigate={onNavigate}
                />
              ))}
            </ul>
          </section>
        )}

        {finishedStandalone.length > 0 && (
          <section className="aside-section" aria-label="最近子代理记录">
            <div className="aside-section-label">
              <span>最近记录</span>
              <span className="num">{finishedStandalone.length}</span>
            </div>
            <ul className="aside-card-list">
              {finishedStandalone.map((item) => (
                <AsideSubagentCard
                  key={item.subagent_id}
                  scopeKey={scopeKey}
                  item={item}
                  selected={activeSubagentId === item.subagent_id}
                  toolTitles={toolTitles}
                  onNavigate={onNavigate}
                />
              ))}
            </ul>
          </section>
        )}

        {scopeWorkflows.length === 0 && scopeSubagents.length === 0 && (
          loading ? (
            <div className="aside-empty">
              <Spinner label="正在加载子代理…" />
            </div>
          ) : (
            <div className="aside-empty">
              <span className="aside-empty-icon">
                <Bot size={18} aria-hidden="true" />
              </span>
              <p className="aside-empty-title">暂无后台子代理</p>
              <p className="tiny muted">
                主会话派发后台任务或多代理工作流后，会在这里实时显示进度、工具与终端输出。
              </p>
            </div>
          )
        )}

        {otherActiveSubagents.length > 0 && (
          <section className="aside-section aside-section-other" aria-label="其他会话运行中的子代理">
            <div className="aside-section-label">
              <span>其他会话运行中</span>
              <span className="num">{otherActiveSubagents.length}</span>
            </div>
            <ul className="aside-card-list">
              {otherActiveSubagents.map((item) => {
                const st = subagentState(item.state);
                const executing = isSubagentExecuting(item.state);
                const href = subagentRoute(item.scope_key, item.subagent_id);
                return (
                  <li key={item.subagent_id} className="aside-card aside-other-card">
                    <div className="aside-sub-head">
                      <span
                        className={"aside-dot-wrap tone-" + st.tone + (executing ? " is-pulsing" : "")}
                      >
                        <StatusDot tone={st.tone} />
                      </span>
                      <a
                        href={href}
                        onClick={linkHandler(href, onNavigate)}
                        className="aside-card-link"
                      >
                        {item.title}
                      </a>
                    </div>
                    <div className="aside-sub-meta tiny muted num">
                      <span className="truncate">{scopeLabel(item.scope_key, groups)}</span>
                      <span>·</span>
                      <span>
                        {item.step}/{item.max_steps} 步
                      </span>
                      <span>·</span>
                      <span>{formatDuration(item.elapsed_seconds)}</span>
                    </div>
                  </li>
                );
              })}
            </ul>
          </section>
        )}
      </div>
    </>
  );
}
