import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Bot,
  ChevronRight,
  CircleStop,
  CornerDownRight,
  PanelRightClose,
  PanelRightOpen,
  Terminal,
  X,
} from "lucide-react";
import { scopeLabel } from "../lib/conversations";
import { formatBytes, formatDuration, formatRelative, parseScopeKey } from "../lib/format";
import { subagentState, turnState } from "../lib/labels";
import { linkHandler } from "../lib/navigation";
import { toolsResource, useGroupNames, useResource } from "../lib/resource";
import {
  formatSubagentSteps,
  isSubagentActive,
  isSubagentExecuting,
  sessionRoute,
  stopSubagent,
  subagentRoute,
} from "../lib/sessions";
import type { RuntimeEnvelope, SubagentSummary } from "../lib/types";
import type { Tone } from "../lib/ui";
import { Badge, IconButton, Meter, Segmented, Spinner, StatusDot } from "./primitives";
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
  state === "running" ? "accent" : state === "compacting" || state === "retrying" ? "warning" : "neutral";

function useToolTitleMap() {
  const { data } = useResource(toolsResource);
  return useMemo(() => {
    const map = new Map<string, string>();
    for (const item of data?.tools ?? []) map.set(item.name, item.title);
    return map;
  }, [data]);
}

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
  // 若存在孤立环引用，兜底补齐为顶层节点避免条目丢失。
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
        {executing && item.timeout_notice_sent && <Badge tone="warning">超时已提醒</Badge>}
        {executing && item.step_notice_sent && <Badge tone="warning">步数已提醒</Badge>}
        {item.depth > 0 && <span className="aside-tag aside-depth-tag num">L{item.depth}</span>}
        {(consecRetries > 0 || retryCount > 0) && (
          <Badge tone="warning">
            {consecRetries > 0 ? `连续重试 ${consecRetries}` : `重试 ${retryCount}`}
          </Badge>
        )}
        {item.pending_steers > 0 && <Badge tone="accent">待纠偏 {item.pending_steers}</Badge>}
        {!active && item.can_resume && <span className="aside-tag">可续跑</span>}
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
            <ChevronRight size={12} aria-hidden="true" />
            <span>{childCount} 子</span>
          </button>
        )}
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

      <div className="aside-sub-meta tiny muted num">
        <span>{formatSubagentSteps(item.step, item.max_steps)}</span>
        <span>·</span>
        <span>{formatDuration(item.elapsed_seconds)}</span>
        {executing && item.idle_seconds >= 15 && (
          <>
            <span>·</span>
            <span>静默 {formatDuration(item.idle_seconds)}</span>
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
        </div>
      ) : null}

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
 * 桌面端以 3 栏常驻、窄屏以抽屉展开，按 parent_subagent_id 展示扁平与嵌套子代理树。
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
  const effectiveFilter: AgentFilter =
    (filter === "active" && activeCount === 0) || (filter === "done" && finishedCount === 0)
      ? "all"
      : filter;

  const { activeTrees, finishedTrees } = useMemo(() => {
    if (effectiveFilter === "active") {
      return {
        activeTrees: buildSubagentTrees(
          scopeSubagents.filter((item) => isSubagentActive(item.state)),
        ),
        finishedTrees: [] as SubagentTreeNode[],
      };
    }
    if (effectiveFilter === "done") {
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
  }, [scopeSubagents, effectiveFilter]);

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
            />
          </section>
        )}

        {scopeSubagents.length === 0 &&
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
                      <span>{formatSubagentSteps(item.step, item.max_steps)}</span>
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
