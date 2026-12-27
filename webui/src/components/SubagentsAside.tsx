import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Bot,
  ChevronRight,
  CircleStop,
  CornerDownRight,
  LoaderCircle,
  PanelRightClose,
  PanelRightOpen,
  Terminal,
  X,
} from "lucide-react";
import { scopeLabel } from "../lib/conversations";
import { formatBytes, formatDuration, formatRelative, parseScopeKey } from "../lib/format";
import { subagentState, turnState } from "../lib/labels";
import { linkHandler } from "../lib/navigation";
import { useGroupNames } from "../lib/resource";
import {
  formatSubagentSteps,
  isSubagentActive,
  isSubagentExecuting,
  sendSubagentInstruction,
  sessionRoute,
  stopSubagent,
  subagentRoute,
  useInlineConfirm,
  useToolCatalog,
} from "../lib/sessions";
import type { RuntimeEnvelope, SubagentSummary } from "../lib/types";
import type { Tone } from "../lib/ui";
import { Badge, Button, IconButton, Meter, Segmented, Spinner, StatusDot, Tooltip } from "./primitives";
import { QQAvatar } from "./shell";

type AgentFilter = "all" | "active" | "done";

interface SubagentTreeNode {
  item: SubagentSummary;
  children: SubagentTreeNode[];
  hasActive: boolean;
  /** 仅用于统计后代总数（含嵌套多层）。 */
  descendantCount: number;
}

const MAX_INDENT_LEVEL = 3;

const stateTone = (state: string): Tone =>
  state === "running"
    ? "accent"
    : state === "compacting" || state === "retrying" || state === "waiting_input"
      ? "warning"
      : "neutral";

/** 按 parent_subagent_id 构建嵌套树；缺失父节点自动提升为根，并防御循环引用。 */
function buildSubagentTrees(items: SubagentSummary[]): SubagentTreeNode[] {
  const inScope = new Map(items.map((item) => [item.subagent_id, item]));
  const childrenMap = new Map<string, SubagentSummary[]>();
  const roots: SubagentSummary[] = [];

  for (const item of items) {
    const parentId = item.parent_subagent_id || "";
    if (parentId && parentId !== item.subagent_id && inScope.has(parentId)) {
      const siblings = childrenMap.get(parentId);
      if (siblings) siblings.push(item);
      else childrenMap.set(parentId, [item]);
    } else {
      roots.push(item);
    }
  }

  for (const siblings of childrenMap.values()) {
    siblings.sort((a, b) => a.created_at - b.created_at);
  }

  const visited = new Set<string>();
  const build = (item: SubagentSummary): SubagentTreeNode => {
    visited.add(item.subagent_id);
    const childItems = childrenMap.get(item.subagent_id) ?? [];
    const children: SubagentTreeNode[] = [];
    for (const child of childItems) {
      if (!visited.has(child.subagent_id)) children.push(build(child));
    }
    const selfActive = isSubagentActive(item.state);
    return {
      item,
      children,
      hasActive: selfActive || children.some((child) => child.hasActive),
      descendantCount: children.reduce((sum, child) => sum + 1 + child.descendantCount, 0),
    };
  };

  const trees = roots.filter((item) => !visited.has(item.subagent_id)).map(build);
  for (const item of items) {
    if (!visited.has(item.subagent_id)) trees.push(build(item));
  }
  return trees;
}

function countNodes(nodes: SubagentTreeNode[]): number {
  return nodes.reduce((sum, node) => sum + 1 + node.descendantCount, 0);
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
      className={"btn btn-secondary btn-sm aside-toggle-btn" + (open && docked ? " is-open" : "")}
      aria-expanded={open}
      title={open ? "收起右侧子代理面板" : "展开右侧子代理面板"}
      onClick={onToggle}
    >
      <Icon size={15} aria-hidden="true" />
      <span>子代理</span>
      {activeCount > 0 ? (
        <span className="aside-toggle-pill is-busy num">{activeCount}</span>
      ) : totalCount > 0 ? (
        <span className="aside-toggle-pill num">{totalCount}</span>
      ) : null}
    </button>
  );
}

/** 卡片内紧凑停止按钮：内联 3 秒二次确认 + 局部 loading 状态。 */
function AsideStopButton({
  subagentId,
  title,
  onStopped,
}: {
  subagentId: string;
  title: string;
  onStopped?: () => void;
}) {
  const { armed, busy, trigger, cancel } = useInlineConfirm(async () => {
    await stopSubagent(subagentId, title, { skipConfirm: true });
    onStopped?.();
  });

  if (busy) {
    return (
      <span
        className="aside-card-action aside-stop-busy"
        role="status"
        aria-label={`正在停止 ${title}`}
      >
        <LoaderCircle size={14} className="spin" aria-hidden="true" />
      </span>
    );
  }

  if (armed) {
    return (
      <button
        type="button"
        className="aside-card-action aside-stop-confirm"
        aria-label={`确认停止子代理：${title}`}
        onBlur={cancel}
        onKeyDown={(event) => {
          if (event.key === "Escape") {
            event.stopPropagation();
            cancel();
          }
        }}
        onClick={(event) => {
          event.stopPropagation();
          trigger();
        }}
      >
        确认停止
      </button>
    );
  }

  return (
    <Tooltip content="停止子代理" side="top" delayMs={150}>
      <button
        type="button"
        className="icon-btn icon-btn-sm icon-btn-danger aside-card-action"
        aria-label={"停止子代理：" + title}
        onClick={(event) => {
          event.stopPropagation();
          trigger();
        }}
      >
        <CircleStop size={15} aria-hidden="true" />
      </button>
    </Tooltip>
  );
}

function AsideSubagentCard({
  scopeKey,
  item,
  selected,
  nested,
  detachedParent,
  childCount,
  collapsed,
  onToggleCollapse,
  toolTitles,
  onNavigate,
  onSubagentChanged,
}: {
  scopeKey: string;
  item: SubagentSummary;
  selected: boolean;
  nested: boolean;
  /** 父节点被当前筛选隐藏或已被回收时，用于补充轻量父级引用。 */
  detachedParent?: { id: string; title?: string };
  childCount: number;
  collapsed: boolean;
  onToggleCollapse?: () => void;
  toolTitles: Map<string, string>;
  onNavigate?: () => void;
  onSubagentChanged?: () => void;
}) {
  const st = subagentState(item.state);
  const active = isSubagentActive(item.state);
  const executing = isSubagentExecuting(item.state);
  const href = subagentRoute(scopeKey, item.subagent_id);
  const retryCount = item.retry_count ?? 0;
  const consecRetries = item.consecutive_retries ?? 0;
  const showMeter = executing && item.max_steps > 0;
  const thresholdNotified = executing && Boolean(item.timeout_notice_sent || item.step_notice_sent);
  const meterTone: Tone =
    item.state === "failed"
      ? "danger"
      : item.state === "retrying" || thresholdNotified
        ? "warning"
        : item.state === "completed"
          ? "success"
          : "accent";
  const errorText =
    item.error ||
    (item.state === "retrying" || consecRetries > 0 ? item.last_request_error || "" : "");
  const parentHref = detachedParent?.title ? subagentRoute(scopeKey, detachedParent.id) : "";

  // 常态运行中已有左侧亮条与呼吸状态点表达，不再叠加多余的「运行中」文字 Badge。
  const showStateBadge = item.state !== "running" && item.state !== "completed";
  const currentToolLabel = item.current_tool
    ? toolTitles.get(item.current_tool) ?? item.current_tool
    : "";
  const isWaitingInput = item.state === "waiting_input";
  const [replyOpen, setReplyOpen] = useState(false);
  const [replyText, setReplyText] = useState("");
  const [replying, setReplying] = useState(false);

  const submitQuickReply = async () => {
    const trimmed = replyText.trim();
    if (!trimmed || replying) return;
    setReplying(true);
    try {
      const res = await sendSubagentInstruction(item.subagent_id, trimmed);
      if (res) {
        setReplyText("");
        setReplyOpen(false);
        onSubagentChanged?.();
      }
    } finally {
      setReplying(false);
    }
  };

  return (
    <div
      className={
        "aside-card aside-sub-card" +
        (nested ? " is-nested" : "") +
        (selected ? " is-selected" : "") +
        (executing ? " is-running tone-" + st.tone : "")
      }
    >
      {detachedParent && (
        <div className="aside-parent-ref tiny muted">
          <CornerDownRight size={11} aria-hidden="true" />
          <span className="nowrap">上级</span>
          {parentHref ? (
            <a
              href={parentHref}
              onClick={linkHandler(parentHref, onNavigate)}
              className="aside-parent-link truncate"
            >
              {detachedParent.title}
            </a>
          ) : (
            <span className="mono truncate">{detachedParent.id}</span>
          )}
        </div>
      )}

      {/* 跳转热区仅限上半部（标题 + 步数耗时行），保证下方命令输出与错误文本可自由划选复制。 */}
      <div className="aside-sub-hit">
        <div className="aside-sub-head">
          <Tooltip content={st.text} side="top" delayMs={200}>
            <span className={"aside-dot-wrap tone-" + st.tone + (executing ? " is-pulsing" : "")}>
              <StatusDot tone={st.tone} />
            </span>
          </Tooltip>
          <a
            href={href}
            onClick={linkHandler(href, onNavigate)}
            className="aside-card-link"
            aria-current={selected ? "page" : undefined}
          >
            {item.title}
          </a>
          <div className="aside-head-controls">
            {childCount > 0 && onToggleCollapse && (
              <button
                type="button"
                className={"aside-branch-toggle num" + (collapsed ? " is-collapsed" : "")}
                aria-expanded={!collapsed}
                aria-label={collapsed ? `展开 ${childCount} 个下级子代理` : `收起 ${childCount} 个下级子代理`}
                onClick={(event) => {
                  event.stopPropagation();
                  onToggleCollapse();
                }}
              >
                <ChevronRight size={13} aria-hidden="true" />
                <span>{childCount}</span>
              </button>
            )}
            {active && (
              <AsideStopButton
                subagentId={item.subagent_id}
                title={item.title}
                onStopped={onSubagentChanged}
              />
            )}
          </div>
        </div>

        <div className="aside-sub-meta tiny muted num">
          <span>{formatSubagentSteps(item.step, item.max_steps)}</span>
          <span>·</span>
          <span>{formatDuration(item.elapsed_seconds, { compact: true })}</span>
          {executing && item.idle_seconds >= 15 && (
            <>
              <span>·</span>
              <span>静默 {formatDuration(item.idle_seconds, { compact: true })}</span>
            </>
          )}
          {showStateBadge && <Badge tone={st.tone}>{st.text}</Badge>}
          {executing && item.timeout_notice_sent && <Badge tone="warning">超时提醒</Badge>}
          {executing && item.step_notice_sent && <Badge tone="warning">步数提醒</Badge>}
          {item.depth > 0 && <span className="aside-tag aside-depth-tag">L{item.depth}</span>}
          {item.work_dir && (
            <span className="aside-tag mono truncate" title={`工作目录：${item.work_dir}`}>
              {item.work_dir}
            </span>
          )}
          {(consecRetries > 0 || retryCount > 0) && (
            <Badge tone="warning">
              {consecRetries > 0 ? `连试 ${consecRetries}` : `重试 ${retryCount}`}
            </Badge>
          )}
          {item.pending_steers > 0 && <Badge tone="accent">纠偏 {item.pending_steers}</Badge>}
          {!active && item.can_resume && <span className="aside-tag">可续跑</span>}
        </div>

        {showMeter && (
          <div className="aside-sub-meter">
            <Meter
              label={item.title + " 进度"}
              value={item.step}
              max={Math.max(1, item.max_steps)}
              tone={meterTone}
            />
          </div>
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
        <div className="aside-live-tool tiny muted" title={item.current_tool || undefined}>
          <span className="aside-live-arrow" aria-hidden="true">
            ▸
          </span>
          <span className="truncate">{currentToolLabel || "模型推理中"}</span>
        </div>
      ) : null}

      {isWaitingInput && (
        <div
          className="aside-waiting-box"
          onClick={(event) => event.stopPropagation()}
        >
          {item.waiting_question && (
            <p className="aside-waiting-question tiny">{item.waiting_question}</p>
          )}
          {replyOpen ? (
            <div className="aside-waiting-reply">
              <input
                className="input input-sm"
                value={replyText}
                disabled={replying}
                placeholder="输入回复并恢复子代理…"
                onChange={(event) => setReplyText(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                    event.preventDefault();
                    void submitQuickReply();
                  } else if (event.key === "Escape") {
                    event.stopPropagation();
                    setReplyOpen(false);
                  }
                }}
              />
              <Button
                size="sm"
                variant="primary"
                loading={replying}
                disabled={!replyText.trim()}
                onClick={() => void submitQuickReply()}
              >
                回复
              </Button>
            </div>
          ) : (
            <Button
              size="sm"
              variant="secondary"
              onClick={() => setReplyOpen(true)}
            >
              一键回复
            </Button>
          )}
        </div>
      )}

      {errorText && (
        <p className={"aside-sub-error tiny" + (item.state === "failed" ? " is-danger" : "")}>
          {errorText}
        </p>
      )}
    </div>
  );
}

function AsideSubagentTree({
  nodes,
  level,
  scopeKey,
  activeSubagentId,
  allById,
  collapsedIds,
  onToggleCollapse,
  toolTitles,
  onNavigate,
  onSubagentChanged,
}: {
  nodes: SubagentTreeNode[];
  level: number;
  scopeKey: string;
  activeSubagentId?: string;
  allById: Map<string, SubagentSummary>;
  collapsedIds: Set<string>;
  onToggleCollapse: (id: string) => void;
  toolTitles: Map<string, string>;
  onNavigate?: () => void;
  onSubagentChanged?: () => void;
}) {
  return (
    <ul className={"aside-card-list" + (level > 0 ? " aside-tree-list" : "")}>
      {nodes.map((node) => {
        const { item, children, descendantCount } = node;
        const collapsed = collapsedIds.has(item.subagent_id);
        const parentId = item.parent_subagent_id || "";
        const detachedParent =
          level === 0 && parentId
            ? { id: parentId, title: allById.get(parentId)?.title }
            : undefined;
        const nextLevel = level + 1;
        const indentChildren = nextLevel <= MAX_INDENT_LEVEL;
        return (
          <li key={item.subagent_id} className="aside-tree-item">
            <AsideSubagentCard
              scopeKey={scopeKey}
              item={item}
              selected={activeSubagentId === item.subagent_id}
              nested={level > 0}
              detachedParent={detachedParent}
              childCount={descendantCount}
              collapsed={collapsed}
              onToggleCollapse={
                children.length > 0 ? () => onToggleCollapse(item.subagent_id) : undefined
              }
              toolTitles={toolTitles}
              onNavigate={onNavigate}
              onSubagentChanged={onSubagentChanged}
            />
            {children.length > 0 && (
              <div
                className={
                  "aside-tree-children" +
                  (indentChildren ? " is-indented" : "") +
                  (collapsed ? " is-collapsed" : "")
                }
                aria-hidden={collapsed || undefined}
                inert={collapsed || undefined}
              >
                <div className="aside-tree-children-inner">
                  <AsideSubagentTree
                    nodes={children}
                    level={nextLevel}
                    scopeKey={scopeKey}
                    activeSubagentId={activeSubagentId}
                    allById={allById}
                    collapsedIds={collapsedIds}
                    onToggleCollapse={onToggleCollapse}
                    toolTitles={toolTitles}
                    onNavigate={onNavigate}
                    onSubagentChanged={onSubagentChanged}
                  />
                </div>
              </div>
            )}
          </li>
        );
      })}
    </ul>
  );
}

/**
 * 会话页右侧常驻子代理面板：
 * 桌面端按当前会话是否存在子代理智能显隐、窄屏以抽屉展开，按 parent_subagent_id 展示扁平与嵌套子代理树。
 */
export function SubagentsAside({
  scopeKey,
  activeSubagentId,
  runtime,
  loading = false,
  docked,
  onClose,
  onNavigate,
  onSubagentChanged,
}: {
  scopeKey: string;
  activeSubagentId?: string;
  runtime: RuntimeEnvelope | null;
  loading?: boolean;
  docked: boolean;
  onClose: () => void;
  onNavigate?: () => void;
  onSubagentChanged?: () => void;
}) {
  const groups = useGroupNames();
  const { titles: toolTitles } = useToolCatalog();
  const [filter, setFilter] = useState<AgentFilter>("all");
  const [collapsedIds, setCollapsedIds] = useState<Set<string>>(() => new Set());

  useEffect(() => {
    setFilter("all");
    setCollapsedIds(new Set());
  }, [scopeKey]);

  const toggleCollapse = useCallback((id: string) => {
    setCollapsedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const scope = parseScopeKey(scopeKey);
  const sessionTitle = scopeLabel(scopeKey, groups);
  const sessionSummary = runtime?.sessions.find((item) => item.scope_key === scopeKey);
  const activeTurn = runtime?.turns.find((item) => item.scope_key === scopeKey);

  const scopeSubagents = useMemo(
    () => (runtime?.subagents ?? []).filter((item) => item.scope_key === scopeKey),
    [runtime?.subagents, scopeKey],
  );
  const allById = useMemo(
    () => new Map(scopeSubagents.map((item) => [item.subagent_id, item])),
    [scopeSubagents],
  );

  const activeCount = scopeSubagents.filter((item) => isSubagentActive(item.state)).length;
  const finishedCount = scopeSubagents.length - activeCount;

  const { activeTrees, finishedTrees } = useMemo(() => {
    if (filter === "active") {
      return {
        activeTrees: buildSubagentTrees(
          scopeSubagents.filter((item) => isSubagentActive(item.state)),
        ),
        finishedTrees: [] as SubagentTreeNode[],
      };
    }
    if (filter === "done") {
      return {
        activeTrees: [] as SubagentTreeNode[],
        finishedTrees: buildSubagentTrees(
          scopeSubagents.filter((item) => !isSubagentActive(item.state)),
        ),
      };
    }
    const trees = buildSubagentTrees(scopeSubagents);
    return {
      activeTrees: trees.filter((node) => node.hasActive),
      finishedTrees: trees.filter((node) => !node.hasActive),
    };
  }, [scopeSubagents, filter]);

  const otherActiveSubagents = useMemo(
    () =>
      (runtime?.subagents ?? []).filter(
        (item) => item.scope_key !== scopeKey && isSubagentActive(item.state),
      ),
    [runtime?.subagents, scopeKey],
  );

  const mainState = sessionSummary?.state ?? activeTurn?.state ?? "idle";
  const mainStateInfo = turnState(mainState);
  const mainHref = sessionRoute(scopeKey);
  const mainSelected = !activeSubagentId;

  const showMainAnchor = scopeSubagents.length > 0 || Boolean(activeSubagentId);
  const showFilter =
    scopeSubagents.length > 0 && ((activeCount > 0 && finishedCount > 0) || filter !== "all");
  const filterEmpty =
    scopeSubagents.length > 0 && activeTrees.length === 0 && finishedTrees.length === 0;
  const promoteOtherActive = scopeSubagents.length === 0 && otherActiveSubagents.length > 0;

  const otherActiveSection =
    otherActiveSubagents.length > 0 ? (
      <section
        className={"aside-section" + (promoteOtherActive ? "" : " aside-section-other")}
        aria-label="其他会话运行中的子代理"
      >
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
                <div className="aside-sub-hit">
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
                    <span>{formatSubagentSteps(item.step, item.max_steps)}</span>
                    <span>·</span>
                    <span>{formatDuration(item.elapsed_seconds, { compact: true })}</span>
                  </div>
                </div>
              </li>
            );
          })}
        </ul>
      </section>
    ) : null;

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
        {showMainAnchor && (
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
                      {sessionSummary.turns} 轮
                      {sessionSummary.pending > 0 ? ` · 排队 ${sessionSummary.pending}` : ""}
                      {sessionSummary.updated_at > 0
                        ? ` · ${formatRelative(sessionSummary.updated_at, Date.now(), { compact: true })}`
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
        )}

        {promoteOtherActive && (
          <>
            {otherActiveSection}
            <p className="aside-empty-inline tiny muted">当前会话暂无后台子代理</p>
          </>
        )}

        {showFilter && (
          <div className="aside-filter">
            <Segmented
              size="sm"
              label="按状态筛选子代理"
              value={filter}
              onChange={setFilter}
              options={[
                { value: "all", label: "全部", count: scopeSubagents.length },
                { value: "active", label: "运行中", count: activeCount },
                { value: "done", label: "已结束", count: finishedCount },
              ]}
            />
          </div>
        )}

        {filterEmpty && (
          <div className="aside-filter-empty">
            <p className="tiny muted">
              {filter === "active" ? "当前没有运行中的子代理" : "当前没有已结束的子代理"}
            </p>
            <Button size="sm" variant="ghost" onClick={() => setFilter("all")}>
              查看全部 {scopeSubagents.length} 条
            </Button>
          </div>
        )}

        {activeTrees.length > 0 && (
          <section className="aside-section" aria-label="运行中的子代理">
            <div className="aside-section-label">
              <span>运行中</span>
              <span className="num">{countNodes(activeTrees)}</span>
            </div>
            <AsideSubagentTree
              nodes={activeTrees}
              level={0}
              scopeKey={scopeKey}
              activeSubagentId={activeSubagentId}
              allById={allById}
              collapsedIds={collapsedIds}
              onToggleCollapse={toggleCollapse}
              toolTitles={toolTitles}
              onNavigate={onNavigate}
              onSubagentChanged={onSubagentChanged}
            />
          </section>
        )}

        {finishedTrees.length > 0 && (
          <section className="aside-section" aria-label="最近子代理记录">
            <div className="aside-section-label">
              <span>最近记录</span>
              <span className="num">{countNodes(finishedTrees)}</span>
            </div>
            <AsideSubagentTree
              nodes={finishedTrees}
              level={0}
              scopeKey={scopeKey}
              activeSubagentId={activeSubagentId}
              allById={allById}
              collapsedIds={collapsedIds}
              onToggleCollapse={toggleCollapse}
              toolTitles={toolTitles}
              onNavigate={onNavigate}
              onSubagentChanged={onSubagentChanged}
            />
          </section>
        )}

        {scopeSubagents.length === 0 &&
          !promoteOtherActive &&
          (loading ? (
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
                主会话派发后台任务后，会在这里实时显示层级、进度与执行状态。
              </p>
            </div>
          ))}

        {!promoteOtherActive && otherActiveSection}
      </div>
    </>
  );
}
