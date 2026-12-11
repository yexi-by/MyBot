import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import {
  ArrowUpRight,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  CircleAlert,
  CircleHelp,
  ExternalLink,
  Film,
  Image as ImageIcon,
  ListChecks,
  Play,
  Plug,
  Plus,
  Square,
  Star,
  Trash2,
  TriangleAlert,
  Wrench,
  X,
} from "lucide-react";
import { ConfigSection, SectionHeader } from "../components/form";
import { Menu } from "../components/Menu";
import {
  Badge,
  Banner,
  Button,
  Disclosure,
  EmptyState,
  IconButton,
  MetricChip,
  Segmented,
  SegmentedBar,
  Spinner,
  StatusDot,
  Switch,
  Tabs,
  Tooltip,
} from "../components/primitives";
import type { SegmentedBarSegment, SegmentedBarTone } from "../components/primitives";
import {
  DetailHeader,
  DetailPane,
  MasterDetail,
  Popover,
  QQAvatar,
  SearchInput,
} from "../components/shell";
import { ToolDrawer } from "../components/ToolDrawer";
import { errorMessage, post } from "../lib/api";
import { change, getConfig, save, useConfig } from "../lib/config";
import { accessScope } from "../lib/conversations";
import { formatBytes } from "../lib/format";
import { coverageState, mcpState, toolScopes } from "../lib/labels";
import { linkHandler, navigate, useLocation } from "../lib/navigation";
import { applicable, evaluate } from "../lib/permissions";
import {
  accessResource,
  coverageResource,
  runtimeResource,
  toolsResource,
  useGroupNames,
  useResource,
} from "../lib/resource";
import { getAt, object } from "../lib/types";
import type { ObjectValue, Tool } from "../lib/types";
import { confirm, prompt, toast, useMediaQuery } from "../lib/ui";
import type { Route } from "../routes";
import {
  defaultMcp,
  imageConnectionSection,
  imageRequestSection,
  mcpConnectionSection,
  mcpSecretsSection,
  videoConnectionSection,
  videoRequestSection,
} from "../schema/fields";
import "../styles/tools.css";

type ToolsRoute = Extract<Route, { page: "tools" }>;
const enc = encodeURIComponent;

type Kind = "all" | "open" | "closed";
const FIRST_PAGE = 40;
const NEXT_PAGE = 60;

/** 提取工具用途的一句话中文摘要，用于主列副行，避免与标题完全重复。 */
function summarizeToolDescription(description: string, title: string): string {
  const firstLine =
    description
      .split(/\r?\n/)
      .map((line) => line.trim())
      .find(Boolean) ?? "";
  if (!firstLine) return "";
  const stopIdx = firstLine.indexOf("。");
  const summary =
    stopIdx >= 8 ? firstLine.slice(0, stopIdx + 1) : firstLine;
  const normalizedTitle = title.trim().replace(/[。.]$/, "");
  const normalizedSummary = summary.replace(/[。.]$/, "");
  if (normalizedSummary === normalizedTitle) return "";
  return summary;
}

interface EnabledScopeEntry {
  key: string;
  kind: "group" | "private";
  id: string;
  config: ObjectValue;
}

/** 收集草稿中所有已启用会话，用于实时计算工具开放范围（零等待延迟）。 */
function useEnabledScopes(draft: ObjectValue): EnabledScopeEntry[] {
  return useMemo(() => {
    const items: EnabledScopeEntry[] = [];
    for (const [id, raw] of Object.entries(object(draft.groups))) {
      const cfg = object(raw);
      if (cfg.enabled === true) {
        items.push({ key: "group:" + id, kind: "group", id, config: cfg });
      }
    }
    const priv = object(draft.private);
    if (priv.enabled === true) {
      items.push({ key: "private", kind: "private", id: "", config: priv });
    }
    return items;
  }, [draft.groups, draft.private]);
}

function buildCatalogUrl(category: string, tool: string): string {
  const params = new URLSearchParams();
  if (category) params.set("category", category);
  if (tool) params.set("tool", tool);
  const qs = params.toString();
  return qs ? "/tools?" + qs : "/tools";
}

/** “已开放于”列的状态点 + 比例胶囊，支持悬停与点击展开会话列表 Popover。 */
function ScopeRatioPopover({
  tool,
  openScopes,
  applicableCount,
  onOpenDrawer,
}: {
  tool: Tool;
  openScopes: string[];
  applicableCount: number;
  onOpenDrawer: () => void;
}) {
  const groups = useGroupNames();
  const [open, setOpen] = useState(false);
  const pinnedRef = useRef(false);
  const closeTimerRef = useRef<number | null>(null);

  const clearTimer = () => {
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  };

  useEffect(() => clearTimer, []);

  const openOnHover = () => {
    clearTimer();
    setOpen(true);
  };

  const scheduleHoverClose = () => {
    if (pinnedRef.current) return;
    clearTimer();
    closeTimerRef.current = window.setTimeout(() => {
      closeTimerRef.current = null;
      if (!pinnedRef.current) setOpen(false);
    }, 140);
  };

  const handleOpenChange = (next: boolean) => {
    clearTimer();
    if (!next) pinnedRef.current = false;
    setOpen(next);
  };

  const openCount = openScopes.length;
  const openToAll = applicableCount >= 1 && openCount >= applicableCount;
  const toneClass = openToAll
    ? " is-all"
    : openCount > 0
      ? " is-partial"
      : " is-closed";
  const dotTone = openToAll ? "success" : openCount > 0 ? "accent" : "neutral";
  const pillLabel =
    applicableCount === 0
      ? openCount > 0
        ? `${openCount} 个会话`
        : "未开放"
      : openCount === 0
        ? "未开放"
        : `${openCount}/${applicableCount} 会话`;

  return (
    <Popover
      open={open}
      onOpenChange={handleOpenChange}
      label={tool.title + " 已开放会话"}
      side="bottom"
      align="end"
      width={260}
      trigger={
        <button
          type="button"
          className={"tools-scope-pill" + toneClass}
          aria-haspopup="dialog"
          aria-expanded={open}
          onMouseEnter={openOnHover}
          onMouseLeave={scheduleHoverClose}
          onClick={(event) => {
            event.stopPropagation();
            clearTimer();
            if (open && pinnedRef.current) {
              pinnedRef.current = false;
              setOpen(false);
            } else {
              pinnedRef.current = true;
              setOpen(true);
            }
          }}
        >
          <StatusDot tone={dotTone} />
          <span>{pillLabel}</span>
        </button>
      }
    >
      <div
        className="tools-scope-pop"
        onMouseEnter={openOnHover}
        onMouseLeave={scheduleHoverClose}
        onClick={(event) => event.stopPropagation()}
      >
        <div className="tools-scope-pop-head">
          <span>
            {openCount > 0
              ? openToAll
                ? `已向全部 ${applicableCount} 个适用会话开放`
                : `已开放于 ${openCount} / ${applicableCount} 个会话`
              : "尚未向任何会话开放"}
          </span>
        </div>

        {openCount > 0 ? (
          <div className="tools-scope-pop-list">
            {openScopes.map((key) => {
              const scope = accessScope(key, groups);
              const isGroup = key.startsWith("group:");
              const id = isGroup ? key.slice(6) : "";
              return (
                <a
                  key={key}
                  className="tools-scope-pop-item"
                  href={scope.route}
                  onClick={linkHandler(scope.route, () => handleOpenChange(false))}
                >
                  <QQAvatar
                    kind={isGroup ? "group" : "user"}
                    id={id}
                    name={scope.label}
                    size="sm"
                  />
                  <span className="truncate grow">{scope.label}</span>
                  <ArrowUpRight size={13} className="muted" aria-hidden="true" />
                </a>
              );
            })}
          </div>
        ) : (
          <p className="muted tiny">点击下方按钮可在抽屉中直接勾选会话开放。</p>
        )}

        <div className="tools-scope-pop-foot">
          <span className="muted tiny">{toolScopes[tool.scope]}</span>
          <button
            type="button"
            className="link-button tiny"
            onClick={() => {
              handleOpenChange(false);
              onOpenDrawer();
            }}
          >
            在抽屉中授权 →
          </button>
        </div>
      </div>
    </Popover>
  );
}

function Catalog({
  selected,
  category,
  onSelectCategory,
  onOpenTool,
}: {
  selected: string;
  category: string;
  onSelectCategory: (next: string) => void;
  onOpenTool: (name: string | null) => void;
}) {
  const state = useConfig();
  const tools = useResource(toolsResource);
  const access = useResource(accessResource);
  const [query, setQuery] = useState("");
  const [kind, setKind] = useState<Kind>("all");
  const [limit, setLimit] = useState(FIRST_PAGE);

  // 配置保存后刷新服务端访问快照。
  useEffect(() => {
    void accessResource.refresh();
  }, [state.sha]);

  const enabledScopes = useEnabledScopes(state.draft);

  // 与能力权限相同，按分类顺序排列。
  const all = useMemo(() => {
    const order = new Map(
      (tools.data?.categories ?? []).map((item, index) => [item.id, index]),
    );
    return (tools.data?.tools ?? [])
      .map((tool, index) => ({ tool, index }))
      .sort(
        (a, b) =>
          (order.get(a.tool.category) ?? order.size) -
            (order.get(b.tool.category) ?? order.size) || a.index - b.index,
      )
      .map((item) => item.tool);
  }, [tools.data]);

  const catalog = useMemo(
    () => new Map((tools.data?.tools ?? []).map((tool) => [tool.name, tool])),
    [tools.data],
  );

  const labels = useMemo(
    () =>
      new Map((tools.data?.categories ?? []).map((item) => [item.id, item.label])),
    [tools.data],
  );

  // 草稿已加载时按实时草稿计算各工具开放会话，抽屉内切换开关后表格即时同步。
  const openIn = useMemo(() => {
    const index = new Map<string, string[]>();
    if (state.loaded && tools.data) {
      for (const tool of all) {
        const scopes: string[] = [];
        for (const entry of enabledScopes) {
          if (evaluate(state.draft, entry.config, entry.kind, tool, catalog).allowed) {
            scopes.push(entry.key);
          }
        }
        if (scopes.length) index.set(tool.name, scopes);
      }
      return index;
    }
    for (const [key, names] of Object.entries(access.data?.scopes ?? {}))
      for (const name of names) index.set(name, [...(index.get(name) ?? []), key]);
    return index;
  }, [state.loaded, state.draft, tools.data, all, enabledScopes, catalog, access.data]);

  const applicableCountOf = (tool: Tool): number =>
    enabledScopes.filter((entry) => applicable(tool, entry.kind)).length;

  // 各分类的工具数与开放数统计（用于顶部横向分类胶囊 + 微型进度条）。
  const categoryStats = useMemo(() => {
    const map = new Map<string, { total: number; open: number }>();
    for (const tool of all) {
      const cur = map.get(tool.category) ?? { total: 0, open: 0 };
      cur.total++;
      if ((openIn.get(tool.name)?.length ?? 0) > 0) cur.open++;
      map.set(tool.category, cur);
    }
    return map;
  }, [all, openIn]);

  if (!tools.data)
    return tools.error ? (
      <Banner tone="danger" icon={CircleAlert} title="无法读取工具目录">
        {tools.error}
      </Banner>
    ) : (
      <Spinner label="正在读取工具目录" />
    );

  const categories = tools.data.categories ?? [];
  const totalOpenAll = all.filter((tool) => (openIn.get(tool.name)?.length ?? 0) > 0).length;

  const text = query.trim().toLowerCase();
  const baseFiltered = all.filter(
    (tool) =>
      (!category || tool.category === category) &&
      (!text ||
        (tool.title + " " + tool.name + " " + tool.description)
          .toLowerCase()
          .includes(text)),
  );
  const openFilteredCount = baseFiltered.filter(
    (tool) => (openIn.get(tool.name)?.length ?? 0) > 0,
  ).length;
  const closedFilteredCount = baseFiltered.length - openFilteredCount;

  const visible = baseFiltered.filter(
    (tool) =>
      (kind !== "open" || (openIn.get(tool.name)?.length ?? 0) > 0) &&
      (kind !== "closed" || !(openIn.get(tool.name)?.length ?? 0)),
  );

  const current: Tool | null = selected ? (catalog.get(selected) ?? null) : null;
  const shown = visible.slice(0, limit);
  const rest = visible.length - shown.length;

  // 按分类对当前页可见工具分组，窄屏也能清晰看到分类归属与每组开放占比。
  const groupedShown: { id: string; label: string; items: Tool[]; groupTotal: number; groupOpen: number }[] = [];
  if (!category) {
    const visibleByCat = new Map<string, { total: number; open: number }>();
    for (const tool of visible) {
      const stat = visibleByCat.get(tool.category) ?? { total: 0, open: 0 };
      stat.total++;
      if ((openIn.get(tool.name)?.length ?? 0) > 0) stat.open++;
      visibleByCat.set(tool.category, stat);
    }
    for (const tool of shown) {
      const last = groupedShown[groupedShown.length - 1];
      if (last && last.id === tool.category) {
        last.items.push(tool);
      } else {
        const stat = visibleByCat.get(tool.category) ?? { total: 1, open: 0 };
        groupedShown.push({
          id: tool.category,
          label: labels.get(tool.category) ?? tool.category,
          items: [tool],
          groupTotal: stat.total,
          groupOpen: stat.open,
        });
      }
    }
  } else if (shown.length > 0) {
    const stat = categoryStats.get(category) ?? { total: visible.length, open: 0 };
    groupedShown.push({
      id: category,
      label: labels.get(category) ?? category,
      items: shown,
      groupTotal: stat.total,
      groupOpen: stat.open,
    });
  }

  return (
    <div className="stack">
      <section className="card">
        <header className="card-header sticky wrap">
          <SearchInput
            value={query}
            onChange={(next) => {
              setQuery(next);
              setLimit(FIRST_PAGE);
            }}
            placeholder="搜索工具名称、ID 或说明"
            label="搜索工具"
          />
          <Segmented
            size="sm"
            label="开放状态"
            value={kind}
            onChange={(next) => {
              setKind(next);
              setLimit(FIRST_PAGE);
            }}
            options={[
              { value: "all", label: "全部", count: baseFiltered.length },
              { value: "open", label: "已开放", count: openFilteredCount },
              { value: "closed", label: "未开放", count: closedFilteredCount },
            ]}
          />
          <span className="grow" />
          <span className="muted small num">
            {visible.length} / {all.length} 个工具
          </span>
        </header>

        {/* 横向分类筛选胶囊条：自带数量与每组开放占比微型进度条 */}
        {categories.length > 1 && (
          <div className="tools-cat-bar" role="tablist" aria-label="工具分类筛选">
            <button
              type="button"
              role="tab"
              aria-selected={!category}
              className={"tools-cat-pill" + (!category ? " active" : "")}
              onClick={() => {
                onSelectCategory("");
                setLimit(FIRST_PAGE);
              }}
            >
              <span className="tools-cat-pill-top">
                <span>全部</span>
                <span className="tools-cat-pill-count">{all.length}</span>
              </span>
              <span className="tools-cat-pill-bar" aria-hidden="true">
                <span
                  className={
                    "tools-cat-pill-fill" +
                    (all.length > 0 && totalOpenAll === all.length ? " is-full" : "")
                  }
                  style={{
                    width: `${all.length > 0 ? (totalOpenAll / all.length) * 100 : 0}%`,
                  }}
                />
              </span>
            </button>

            {categories.map((item) => {
              const stat = categoryStats.get(item.id) ?? { total: 0, open: 0 };
              if (stat.total === 0 && category !== item.id) return null;
              const active = category === item.id;
              const pct = stat.total > 0 ? (stat.open / stat.total) * 100 : 0;
              return (
                <Tooltip
                  key={item.id}
                  content={`${item.label}：已开放 ${stat.open} / ${stat.total} 个工具`}
                  side="top"
                  delayMs={180}
                >
                  <button
                    type="button"
                    role="tab"
                    aria-selected={active}
                    className={"tools-cat-pill" + (active ? " active" : "")}
                    onClick={() => {
                      onSelectCategory(active ? "" : item.id);
                      setLimit(FIRST_PAGE);
                    }}
                  >
                    <span className="tools-cat-pill-top">
                      <span>{item.label}</span>
                      <span className="tools-cat-pill-count">{stat.total}</span>
                    </span>
                    <span className="tools-cat-pill-bar" aria-hidden="true">
                      <span
                        className={
                          "tools-cat-pill-fill" +
                          (stat.total > 0 && stat.open === stat.total ? " is-full" : "")
                        }
                        style={{ width: `${pct}%` }}
                      />
                    </span>
                  </button>
                </Tooltip>
              );
            })}
          </div>
        )}

        {visible.length ? (
          <>
            <div className="table-wrap">
              <table className="table table-hover">
                <thead>
                  <tr>
                    <th>工具</th>
                    <th className="hide-narrow">适用范围</th>
                    <th>已开放于</th>
                  </tr>
                </thead>
                <tbody>
                  {groupedShown.map((group) => {
                    const groupPct =
                      group.groupTotal > 0 ? (group.groupOpen / group.groupTotal) * 100 : 0;
                    const groupFull =
                      group.groupTotal > 0 && group.groupOpen === group.groupTotal;
                    return (
                      <Fragment key={group.id}>
                        {!category && (
                          <tr className="tools-group-row">
                            <td colSpan={3}>
                              <div className="tools-group-head">
                                <span className="tools-group-left">
                                  <span className="tools-group-name">{group.label}</span>
                                  <span className="muted tiny num">
                                    {group.groupTotal} 个
                                  </span>
                                </span>
                                <span className="tools-group-right num">
                                  <span>
                                    已开放 {group.groupOpen}/{group.groupTotal}
                                  </span>
                                  <span className="tools-mini-bar" aria-hidden="true">
                                    <span
                                      className={
                                        "tools-mini-bar-fill" + (groupFull ? " is-full" : "")
                                      }
                                      style={{ width: `${groupPct}%` }}
                                    />
                                  </span>
                                </span>
                              </div>
                            </td>
                          </tr>
                        )}
                        {group.items.map((tool) => {
                          const scopes = openIn.get(tool.name) ?? [];
                          const appCount = applicableCountOf(tool);
                          const summary = summarizeToolDescription(
                            tool.description,
                            tool.title,
                          );
                          return (
                            <tr key={tool.name} onClick={() => onOpenTool(tool.name)}>
                              <td>
                                <div className="tools-cell-head">
                                  <button
                                    type="button"
                                    className="cell-title"
                                    onClick={(event) => {
                                      event.stopPropagation();
                                      onOpenTool(tool.name);
                                    }}
                                  >
                                    {tool.title}
                                  </button>
                                  <code className="tools-id-tag">{tool.name}</code>
                                </div>
                                {summary && (
                                  <div className="tools-cell-desc" title={summary}>
                                    {summary}
                                  </div>
                                )}
                              </td>
                              <td className="hide-narrow secondary nowrap">
                                {toolScopes[tool.scope]}
                              </td>
                              <td>
                                <ScopeRatioPopover
                                  tool={tool}
                                  openScopes={scopes}
                                  applicableCount={appCount}
                                  onOpenDrawer={() => onOpenTool(tool.name)}
                                />
                              </td>
                            </tr>
                          );
                        })}
                      </Fragment>
                    );
                  })}
                </tbody>
              </table>
            </div>
            {(rest > 0 || limit > FIRST_PAGE) && (
              <footer className="card-footer">
                <span className="muted small num">
                  已显示 {shown.length} / {visible.length} 个工具
                </span>
                <span className="grow" />
                {limit > FIRST_PAGE && (
                  <Button
                    size="sm"
                    variant="ghost"
                    icon={ChevronUp}
                    onClick={() => setLimit(FIRST_PAGE)}
                  >
                    收起
                  </Button>
                )}
                {rest > NEXT_PAGE && (
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => setLimit(visible.length)}
                  >
                    显示全部
                  </Button>
                )}
                {rest > 0 && (
                  <Button
                    size="sm"
                    icon={ChevronDown}
                    onClick={() => setLimit((value) => value + NEXT_PAGE)}
                  >
                    再显示 {Math.min(rest, NEXT_PAGE)} 个
                  </Button>
                )}
              </footer>
            )}
          </>
        ) : (
          <EmptyState
            icon={Wrench}
            title="没有符合条件的工具"
            compact
            action={
              category || query || kind !== "all" ? (
                <Button
                  size="sm"
                  onClick={() => {
                    setQuery("");
                    setKind("all");
                    onSelectCategory("");
                    setLimit(FIRST_PAGE);
                  }}
                >
                  重置筛选
                </Button>
              ) : undefined
            }
          >
            调整搜索词或筛选条件后再试。
          </EmptyState>
        )}
      </section>

      <ToolDrawer
        tool={current}
        categoryLabel={
          current ? (labels.get(current.category) ?? current.category) : ""
        }
        onClose={() => onOpenTool(null)}
        openIn={current ? (openIn.get(current.name) ?? []) : undefined}
        catalog={catalog}
      />
    </div>
  );
}

const namePattern = /^[A-Za-z0-9_-]{1,64}$/;
async function addServer(existing: Record<string, unknown>) {
  const name = await prompt({
    title: "添加 MCP 服务",
    message: "名称会成为工具名的一部分（mcp__名称__工具），创建后不能修改。",
    label: "服务名称",
    placeholder: "例如 search",
    confirmLabel: "添加",
    validate: (value) =>
      !namePattern.test(value)
        ? "只能使用字母、数字、短横线和下划线，最多 64 个字符"
        : Object.hasOwn(existing, value)
          ? "已有同名服务"
          : "",
  });
  if (!name) return;
  change(["mcp", name], defaultMcp());
  void navigate("/tools/mcp/" + enc(name));
}

function McpDetail({
  name,
  onAdd,
  wide,
  subnav,
}: {
  name: string;
  onAdd: () => void;
  wide: boolean;
  subnav?: ReactNode;
}) {
  const state = useConfig();
  const runtime = useResource(runtimeResource, 5000);
  const tools = useResource(toolsResource);
  const [toolFilter, setToolFilter] = useState("");
  const [drawerToolName, setDrawerToolName] = useState<string | null>(null);

  const base = ["mcp", name];
  const raw = getAt(state.draft, base);
  const prefix = "mcp__" + name + "__";

  const catalog = useMemo(
    () => new Map((tools.data?.tools ?? []).map((tool) => [tool.name, tool])),
    [tools.data],
  );
  const labels = useMemo(
    () =>
      new Map((tools.data?.categories ?? []).map((item) => [item.id, item.label])),
    [tools.data],
  );
  const discoveredTools = useMemo(
    () => (tools.data?.tools ?? []).filter((tool) => tool.category === "mcp." + name),
    [tools.data, name],
  );
  const discovered = useMemo(
    () =>
      discoveredTools.map((tool) => ({
        value: tool.name.startsWith(prefix) ? tool.name.slice(prefix.length) : tool.name,
        label: tool.title,
      })),
    [discoveredTools, prefix],
  );

  if (raw === undefined)
    return (
      <DetailPane
        header={
          <>
            <DetailHeader
              back={{ to: "/tools/mcp", label: "全部 MCP 服务" }}
              title={name}
              save
            />
            {subnav}
          </>
        }
      >
        <EmptyState
          icon={CircleAlert}
          title="MCP 服务不存在"
          action={<Button onClick={() => void navigate("/tools/mcp")}>返回列表</Button>}
        >
          “{name}”可能已被删除。
        </EmptyState>
      </DetailPane>
    );

  const server = object(raw);
  const enabled = server.enabled === true;
  const status = runtime.data?.mcp[name];
  const label = enabled ? mcpState(status?.state) : mcpState("disabled");

  // stdio 副标题完整拼接 command + args，区分多个 npx/uvx 服务。
  const argList = Array.isArray(server.args)
    ? server.args.map((item) => String(item).trim()).filter(Boolean)
    : [];
  const stdioCommand = [String(server.command || "").trim(), ...argList]
    .filter(Boolean)
    .join(" ");
  const mcpSubtitle =
    String(server.transport) === "stdio"
      ? stdioCommand || "未填写启动命令"
      : String(server.url || "").trim() || "未填写服务地址";

  const eagerToolsList = Array.isArray(server.eager_tools)
    ? server.eager_tools.map((item) => String(item))
    : [];
  const eagerToolsSet = new Set(eagerToolsList);

  const toggleEagerTool = (rawName: string) => {
    const next = eagerToolsSet.has(rawName)
      ? eagerToolsList.filter((item) => item !== rawName)
      : [...eagerToolsList, rawName];
    change([...base, "eager_tools"], next);
  };

  const excludedTools = status?.excluded_tools ?? [];
  const totalLoaded = status?.tools ?? discoveredTools.length;
  const deferredCount = Math.min(totalLoaded, Math.max(0, status?.deferred_tools ?? 0));
  const eagerCount = Math.max(0, totalLoaded - deferredCount);
  const excludedCount = excludedTools.length;
  const healthTotal = eagerCount + deferredCount + excludedCount;

  const deferThreshold =
    typeof server.defer_threshold === "number" ? server.defer_threshold : 40;

  const healthSegments: SegmentedBarSegment[] = [
    {
      key: "eager",
      label: "常驻加载",
      value: eagerCount,
      tone: "success",
      detail: `${eagerCount} 个`,
    },
    {
      key: "deferred",
      label: "按需懒加载",
      value: deferredCount,
      tone: "accent",
      detail: `${deferredCount} 个`,
    },
    {
      key: "excluded",
      label: "未加载",
      value: excludedCount,
      tone: "warning",
      detail: `${excludedCount} 个`,
    },
  ];

  const filterText = toolFilter.trim().toLowerCase();
  const filteredDiscovered = discoveredTools.filter((tool) => {
    if (!filterText) return true;
    const rawName = tool.name.startsWith(prefix) ? tool.name.slice(prefix.length) : tool.name;
    return (tool.title + " " + rawName + " " + tool.description)
      .toLowerCase()
      .includes(filterText);
  });

  const showHealthCard =
    status?.state === "connected" ||
    discoveredTools.length > 0 ||
    excludedCount > 0;

  const drawerTool = drawerToolName ? (catalog.get(drawerToolName) ?? null) : null;
  const catalogCategoryUrl = "/tools?category=" + enc("mcp." + name);

  return (
    <DetailPane
      header={
        <>
          <DetailHeader
            back={{ to: "/tools/mcp", label: "全部 MCP 服务" }}
            avatar={<QQAvatar kind="icon" icon={Plug} name={name} size="md" />}
            title={name}
            save
            badges={<Badge tone={label.tone}>{label.text}</Badge>}
            subtitle={
              <span className="tools-mcp-subtitle mono truncate" title={mcpSubtitle}>
                {mcpSubtitle}
              </span>
            }
            actions={
              <>
                {!wide && (
                  <IconButton
                    icon={Plus}
                    label="添加 MCP 服务"
                    onClick={onAdd}
                  />
                )}
                <Tooltip
                  content={
                    enabled
                      ? "停用此 MCP 服务（重启后生效）"
                      : "启用此 MCP 服务（重启后生效）"
                  }
                  side="bottom"
                >
                  <span className="tools-switch-wrap">
                    <Switch
                      checked={enabled}
                      label={enabled ? "停用 " + name : "启用 " + name}
                      onChange={async (next) => {
                        if (
                          !next &&
                          !(await confirm({
                            title: "停用 " + name + "？",
                            message: "重启 MyBot 后，这个服务提供的工具将不再可用。",
                            confirmLabel: "停用",
                            danger: true,
                          }))
                        )
                          return;
                        change([...base, "enabled"], next);
                      }}
                    />
                  </span>
                </Tooltip>
                <Menu
                  items={[
                    {
                      label: "删除",
                      icon: Trash2,
                      danger: true,
                      onSelect: async () => {
                        const accepted = await confirm({
                          title: "删除 MCP 服务 " + name + "？",
                          message:
                            "连接设置、请求头和环境变量会一并删除。会话中针对这些工具的单独设置会保留，但不再生效。",
                          confirmLabel: "删除",
                          danger: true,
                        });
                        if (!accepted) return;
                        change(base, undefined);
                        void navigate("/tools/mcp", { replace: true });
                        toast("已删除 MCP 服务 " + name);
                      },
                    },
                  ]}
                />
              </>
            }
          />
          {subnav}
        </>
      }
      stack
    >
      {status && (status.message || status.error_type) ? (
        <Banner
          tone={
            label.tone === "success"
              ? "success"
              : label.tone === "danger"
                ? "danger"
                : "warning"
          }
          icon={label.tone === "success" ? CheckCircle2 : TriangleAlert}
          title={label.text}
        >
          {status.message || status.error_type}
        </Banner>
      ) : null}

      {/* 工具健康概览卡：双色/三色 SegmentedBar + 可折叠工具清单 */}
      {showHealthCard && (
        <section className="card">
          <SectionHeader
            title={
              <span className="row">
                <span>工具健康概览</span>
                <Badge tone="neutral">已发现 {totalLoaded} 个</Badge>
              </span>
            }
            actions={
              <a
                className="tools-mcp-catalog-link"
                href={catalogCategoryUrl}
                onClick={linkHandler(catalogCategoryUrl)}
              >
                在工具目录中查看
                <ArrowUpRight size={14} aria-hidden="true" />
              </a>
            }
          />
          <div className="tools-mcp-health-body">
            <SegmentedBar
              segments={healthSegments}
              max={healthTotal}
              height={8}
              ariaLabel="MCP 工具加载分布"
            />
            <div className="tools-mcp-legend">
              <span className="tools-legend-item num">
                <span className="tools-legend-dot is-success" aria-hidden="true" />
                <span>常驻 {eagerCount}</span>
              </span>
              <span className="tools-legend-item num">
                <span className="tools-legend-dot is-accent" aria-hidden="true" />
                <span>懒加载 {deferredCount}</span>
              </span>
              {excludedCount > 0 && (
                <span className="tools-legend-item num">
                  <span className="tools-legend-dot is-warning" aria-hidden="true" />
                  <span>未加载 {excludedCount}</span>
                </span>
              )}
              <span className="grow" />
              <span className="muted tiny num">
                懒加载阈值：{deferThreshold === 0 ? "全部常驻" : `${deferThreshold} 个`}
              </span>
            </div>

            {discoveredTools.length > 0 && (
              <Disclosure
                lazy
                variant="subtle"
                className="tools-mcp-disclosure"
                summary={
                  <span className="row">
                    <span className="small">已发现工具清单</span>
                    <span className="muted tiny num">{discoveredTools.length} 个</span>
                    {eagerToolsList.length > 0 && (
                      <Badge tone="warning">已星标常驻 {eagerToolsList.length}</Badge>
                    )}
                  </span>
                }
              >
                {discoveredTools.length > 8 && (
                  <div className="tools-mcp-tool-search">
                    <SearchInput
                      value={toolFilter}
                      onChange={setToolFilter}
                      placeholder="筛选此服务的工具"
                      label="筛选已发现工具"
                      pageSearch={false}
                    />
                  </div>
                )}
                {filteredDiscovered.length > 0 ? (
                  <ul className="tools-mcp-tool-list">
                    {filteredDiscovered.map((tool) => {
                      const rawName = tool.name.startsWith(prefix)
                        ? tool.name.slice(prefix.length)
                        : tool.name;
                      const starred = eagerToolsSet.has(rawName);
                      const summary = summarizeToolDescription(
                        tool.description,
                        tool.title,
                      );
                      return (
                        <li key={tool.name} className="tools-mcp-tool-item">
                          <Tooltip
                            content={
                              starred
                                ? "已设为常驻可见（点击取消，重启后生效）"
                                : "设为常驻可见（触发懒加载时仍直接暴露，重启后生效）"
                            }
                            side="top"
                          >
                            <button
                              type="button"
                              className={"tools-star-btn" + (starred ? " is-starred" : "")}
                              aria-label={
                                starred
                                  ? `取消常驻 ${rawName}`
                                  : `将 ${rawName} 设为常驻`
                              }
                              aria-pressed={starred}
                              onClick={() => toggleEagerTool(rawName)}
                            >
                              <Star
                                size={15}
                                fill={starred ? "currentColor" : "none"}
                                aria-hidden="true"
                              />
                            </button>
                          </Tooltip>
                          <button
                            type="button"
                            className="tools-mcp-tool-main"
                            onClick={() => setDrawerToolName(tool.name)}
                          >
                            <span className="tools-mcp-tool-top">
                              <span className="tools-mcp-tool-title">{tool.title}</span>
                              <code className="tools-id-tag">{rawName}</code>
                            </span>
                            {summary && (
                              <span className="tools-mcp-tool-desc">{summary}</span>
                            )}
                          </button>
                          {starred && <Badge tone="warning">常驻</Badge>}
                        </li>
                      );
                    })}
                  </ul>
                ) : (
                  <p className="muted small">没有匹配的已发现工具。</p>
                )}
              </Disclosure>
            )}
          </div>
        </section>
      )}

      {/* 结构化纵列未加载警告列表，替代原先 Banner 内横排错乱的 <p> */}
      {excludedCount > 0 && (
        <section className="tools-excluded-card" role="status">
          <div className="tools-excluded-head">
            <TriangleAlert size={16} aria-hidden="true" />
            <span>部分工具未加载（{excludedCount} 个）</span>
          </div>
          <ul className="tools-excluded-list">
            {excludedTools.map((item) => (
              <li key={item.name} className="tools-excluded-item">
                <code>{item.name}</code>
                <span className="secondary">{item.reason}</span>
              </li>
            ))}
          </ul>
        </section>
      )}

      <ConfigSection
        def={mcpConnectionSection}
        base={base}
        suggestions={{ eager_tools: discovered }}
      />
      <ConfigSection def={mcpSecretsSection} base={base} />

      <ToolDrawer
        tool={drawerTool}
        categoryLabel={
          drawerTool ? (labels.get(drawerTool.category) ?? drawerTool.category) : ""
        }
        onClose={() => setDrawerToolName(null)}
        catalog={catalog}
      />
    </DetailPane>
  );
}

function sourceLink(base: string, source: string | undefined) {
  if (!source) return "";
  const match = /^(https:\/\/github\.com\/[^/]+\/[^/]+)\/tree\/([^/]+)\//.exec(base);
  return match ? match[1] + "/blob/" + match[2] + "/" + source : "";
}

const COVERAGE_TONES: Record<string, SegmentedBarTone> = {
  implemented: "success",
  adapted: "accent",
  alias: "info",
  internal: "purple",
  excluded: "muted",
};

function coverageBarTone(status: string): SegmentedBarTone {
  return COVERAGE_TONES[status] ?? "warning";
}

function Coverage() {
  const coverage = useResource(coverageResource);
  const tools = useResource(toolsResource);
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState("all");
  const [limit, setLimit] = useState(FIRST_PAGE);
  const [aliasesOpen, setAliasesOpen] = useState(false);

  const titles = useMemo(
    () => new Map((tools.data?.tools ?? []).map((tool) => [tool.name, tool.title])),
    [tools.data],
  );
  const data = coverage.data;

  if (!data)
    return coverage.error ? (
      <Banner tone="danger" icon={CircleAlert} title="无法读取覆盖清单">
        {coverage.error}
      </Banner>
    ) : (
      <Spinner label="正在读取覆盖清单" />
    );

  const counts = new Map<string, number>();
  for (const action of data.actions) {
    counts.set(action.status, (counts.get(action.status) ?? 0) + 1);
  }

  const orderedKnown = ["implemented", "adapted", "alias", "internal", "excluded"];
  const statuses = [
    ...orderedKnown.filter((value) => (counts.get(value) ?? 0) > 0),
    ...[...counts.keys()].filter((value) => !orderedKnown.includes(value)),
  ];

  const total = data.actions.length;
  const coveredCount =
    (counts.get("implemented") ?? 0) +
    (counts.get("adapted") ?? 0) +
    (counts.get("alias") ?? 0);
  const coveragePct = total > 0 ? Math.round((coveredCount / total) * 100) : 0;

  const segments: SegmentedBarSegment[] = statuses.map((value) => {
    const count = counts.get(value) ?? 0;
    const pct = total > 0 ? Math.round((count / total) * 100) : 0;
    return {
      key: value,
      label: coverageState(value).text,
      value: count,
      tone: coverageBarTone(value),
      detail: `${count} 个（${pct}%）`,
    };
  });

  const text = query.trim().toLowerCase();
  const visible = data.actions.filter(
    (action) =>
      (status === "all" || action.status === status) &&
      (!text ||
        (
          action.action +
          " " +
          (action.tool ?? "") +
          " " +
          (action.tool ? (titles.get(action.tool) ?? "") : "") +
          " " +
          action.reason
        )
          .toLowerCase()
          .includes(text)),
  );
  const shown = visible.slice(0, limit);
  const rest = visible.length - shown.length;

  return (
    <div className="stack">
      {/* 紧凑覆盖概览顶卡：版本徽标 + 彩色堆叠覆盖率条 + 可点击筛选图例 + 别名说明 Popover */}
      <section className="card tools-cov-card">
        <div className="tools-cov-top">
          <div className="tools-cov-title">
            <Badge tone="accent">NapCat {data.version}</Badge>
            <code className="tools-cov-commit">{data.commit.slice(0, 7)}</code>
            <span className="tools-cov-pct num">{coveragePct}%</span>
            <span className="muted small num">
              工具覆盖（{coveredCount} / {total}）
            </span>
          </div>
          <div className="tools-cov-links">
            {data.aliases && (
              <Popover
                open={aliasesOpen}
                onOpenChange={setAliasesOpen}
                label="别名动作说明"
                side="bottom"
                align="end"
                width={320}
                trigger={
                  <button
                    type="button"
                    className="tools-cov-help-btn"
                    aria-expanded={aliasesOpen}
                    onClick={() => setAliasesOpen((prev) => !prev)}
                  >
                    <CircleHelp size={14} aria-hidden="true" />
                    <span>别名说明</span>
                  </button>
                }
              >
                <div className="tools-cov-pop">
                  <strong>异步与限流别名</strong>
                  <p>{data.aliases}</p>
                </div>
              </Popover>
            )}
            <a
              href={data.source_url}
              target="_blank"
              rel="noreferrer"
              className="tools-cov-help-btn"
            >
              <span>上游源码</span>
              <ExternalLink size={13} aria-hidden="true" />
            </a>
          </div>
        </div>

        <SegmentedBar
          segments={segments}
          max={total}
          height={10}
          ariaLabel="NapCat OneBot 动作覆盖分布"
        />

        <div className="tools-cov-legend" role="group" aria-label="按覆盖状态筛选">
          <button
            type="button"
            className={"tools-cov-filter-btn" + (status === "all" ? " active" : "")}
            aria-pressed={status === "all"}
            onClick={() => {
              setStatus("all");
              setLimit(FIRST_PAGE);
            }}
          >
            <span>全部</span>
            <span className="tools-cov-filter-count">{total}</span>
          </button>

          {statuses.map((value) => {
            const count = counts.get(value) ?? 0;
            const active = status === value;
            const dotTone = coverageBarTone(value);
            return (
              <button
                key={value}
                type="button"
                className={"tools-cov-filter-btn" + (active ? " active" : "")}
                aria-pressed={active}
                onClick={() => {
                  setStatus(active ? "all" : value);
                  setLimit(FIRST_PAGE);
                }}
              >
                <span
                  className={"tools-legend-dot is-" + dotTone}
                  aria-hidden="true"
                />
                <span>{coverageState(value).text}</span>
                <span className="tools-cov-filter-count">{count}</span>
              </button>
            );
          })}
        </div>
      </section>

      <section className="card">
        <header className="card-header sticky wrap">
          <SearchInput
            value={query}
            onChange={(next) => {
              setQuery(next);
              setLimit(FIRST_PAGE);
            }}
            placeholder="搜索动作、工具名或说明"
            label="搜索覆盖清单"
          />
          {status !== "all" && (
            <button
              type="button"
              className="tools-active-filter"
              onClick={() => {
                setStatus("all");
                setLimit(FIRST_PAGE);
              }}
            >
              <span>状态：{coverageState(status).text}</span>
              <X size={13} aria-hidden="true" />
            </button>
          )}
          <span className="grow" />
          <span className="muted small num">
            {visible.length} / {total} 个动作
          </span>
        </header>
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>动作</th>
                <th>状态</th>
                <th>对应工具</th>
                <th className="hide-narrow">说明</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((action) => {
                const state = coverageState(action.status);
                const link = sourceLink(data.source_url, action.source);
                return (
                  <tr key={action.action}>
                    <td className="nowrap">
                      {link ? (
                        <a
                          href={link}
                          target="_blank"
                          rel="noreferrer"
                          className="mono plain-link"
                          title="查看上游源码"
                        >
                          {action.action}
                        </a>
                      ) : (
                        <span className="mono">{action.action}</span>
                      )}
                    </td>
                    <td>
                      <Badge tone={state.tone}>{state.text}</Badge>
                    </td>
                    <td>
                      {action.tool ? (
                        <a
                          href={"/tools?tool=" + enc(action.tool)}
                          onClick={linkHandler("/tools?tool=" + enc(action.tool))}
                        >
                          {titles.get(action.tool) ?? action.tool}
                        </a>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    <td className="hide-narrow secondary">
                      {action.tool && action.reason === titles.get(action.tool)
                        ? ""
                        : action.reason}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        {!visible.length && <p className="table-empty muted">没有符合条件的动作</p>}
        {(rest > 0 || limit > FIRST_PAGE) && (
          <footer className="card-footer">
            <span className="muted small num">
              已显示 {shown.length} / {visible.length} 个动作
            </span>
            <span className="grow" />
            {limit > FIRST_PAGE && (
              <Button
                size="sm"
                variant="ghost"
                icon={ChevronUp}
                onClick={() => setLimit(FIRST_PAGE)}
              >
                收起
              </Button>
            )}
            {rest > NEXT_PAGE && (
              <Button
                size="sm"
                variant="ghost"
                onClick={() => setLimit(visible.length)}
              >
                显示全部
              </Button>
            )}
            {rest > 0 && (
              <Button
                size="sm"
                icon={ChevronDown}
                onClick={() => setLimit((value) => value + NEXT_PAGE)}
              >
                再显示 {Math.min(rest, NEXT_PAGE)} 个
              </Button>
            )}
          </footer>
        )}
      </section>
    </div>
  );
}

interface ImageProtocolMeta {
  label: string;
  defaultSuffix: string;
  generatePath: string;
  editPath: string;
  auth: string;
}

const IMAGE_PROTOCOL_META: Record<string, ImageProtocolMeta> = {
  openai_images: {
    label: "OpenAI Images",
    defaultSuffix: "/v1",
    generatePath: "/images/generations",
    editPath: "/images/edits（multipart）",
    auth: "Bearer",
  },
  chat_completions: {
    label: "Chat Completions",
    defaultSuffix: "/v1",
    generatePath: "/chat/completions",
    editPath: "/chat/completions",
    auth: "Bearer",
  },
  responses: {
    label: "OpenAI Responses",
    defaultSuffix: "/v1",
    generatePath: "/responses",
    editPath: "/responses",
    auth: "Bearer",
  },
  gemini: {
    label: "Google Gemini 原生",
    defaultSuffix: "/v1beta",
    generatePath: "/models/{model}:generateContent",
    editPath: "/models/{model}:generateContent",
    auth: "x-goog-api-key",
  },
  xai_images: {
    label: "xAI Images",
    defaultSuffix: "/v1",
    generatePath: "/images/generations",
    editPath: "/images/edits（JSON）",
    auth: "Bearer",
  },
  ark_images: {
    label: "火山方舟 Ark",
    defaultSuffix: "/api/v3",
    generatePath: "/images/generations",
    editPath: "/images/generations",
    auth: "Bearer",
  },
  dashscope: {
    label: "阿里百炼 DashScope",
    defaultSuffix: "/api/v1",
    generatePath: "/services/aigc/multimodal-generation/generation",
    editPath: "/services/aigc/multimodal-generation/generation",
    auth: "Bearer",
  },
};

function resolveImageBasePreview(baseUrl: string, protocol: string): string {
  const stripped = baseUrl.trim().replace(/\/+$/, "");
  if (!stripped) return "";
  try {
    const parsed = new URL(stripped);
    if (parsed.pathname === "" || parsed.pathname === "/") {
      const suffix = IMAGE_PROTOCOL_META[protocol]?.defaultSuffix ?? "/v1";
      return stripped + suffix;
    }
  } catch {
    return stripped;
  }
  return stripped;
}

interface ImagePreviewResponse {
  mime_type: string;
  size: number;
  protocol: string;
  endpoint: string;
  elapsed_ms: number;
  data_url: string;
  revised_prompt?: string;
}

const ASPECT_RATIO_PRESETS: readonly {
  value: string;
  label: string;
  w?: number;
  h?: number;
}[] = [
  { value: "", label: "默认" },
  { value: "1:1", label: "1:1", w: 10, h: 10 },
  { value: "16:9", label: "16:9", w: 14, h: 8 },
  { value: "3:4", label: "3:4", w: 9, h: 12 },
  { value: "9:16", label: "9:16", w: 8, h: 14 },
];

/** 按已保存的设置测试生图接口；有未保存的图像生成修改时先保存。 */
async function saveImageSettings(): Promise<boolean> {
  return !getConfig().changed.some((path) => path[0] === "image") || (await save());
}

function ImagePreviewCard({ ready }: { ready: boolean }) {
  const [testPrompt, setTestPrompt] = useState(
    "一只戴着草帽的橘猫，简约清新插画风格",
  );
  const [aspectRatio, setAspectRatio] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<ImagePreviewResponse | null>(null);

  const canRun = ready && !busy && Boolean(testPrompt.trim());

  const runPreview = async () => {
    if (!canRun) return;
    setBusy(true);
    setError("");
    try {
      if (!(await saveImageSettings())) {
        setError("请先修正并保存图像生成设置");
        return;
      }
      const payload: Record<string, string> = { prompt: testPrompt.trim() };
      if (aspectRatio.trim()) payload.aspect_ratio = aspectRatio.trim();
      const response = await post<ImagePreviewResponse>(
        "/api/image/preview",
        payload,
      );
      setResult(response);
    } catch (failure) {
      setResult(null);
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="card" id="section-image-preview">
      <SectionHeader
        title="测试生图"
        tooltip="按已保存的配置发起一次测试文生图（不要求先启用，不发送到 QQ，不写入工作区），用于验证地址、密钥、模型与协议是否匹配。"
      />
      <div className="tools-img-test-body">
        <div className="tools-img-prompt-row">
          <input
            id="image-preview-prompt"
            className="input"
            value={testPrompt}
            maxLength={500}
            placeholder="输入测试提示词（最多 500 字）"
            aria-label="测试提示词"
            onChange={(event) => setTestPrompt(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && canRun) {
                event.preventDefault();
                void runPreview();
              }
            }}
          />
          <Button
            variant="primary"
            icon={Play}
            loading={busy}
            disabled={!canRun}
            onClick={() => void runPreview()}
          >
            {busy ? "生图中…" : "测试生图"}
          </Button>
        </div>

        <div className="tools-img-ratio-row">
          <div className="tools-ratio-group" role="radiogroup" aria-label="宽高比预设">
            {ASPECT_RATIO_PRESETS.map((preset) => {
              const active = aspectRatio === preset.value;
              return (
                <button
                  key={preset.value || "default"}
                  type="button"
                  role="radio"
                  aria-checked={active}
                  className={"tools-ratio-pill" + (active ? " active" : "")}
                  onClick={() => setAspectRatio(preset.value)}
                >
                  {preset.w && preset.h && (
                    <span
                      className="tools-ratio-glyph"
                      style={{ width: preset.w, height: preset.h }}
                      aria-hidden="true"
                    />
                  )}
                  <span>{preset.label}</span>
                </button>
              );
            })}
          </div>
          {!ready && (
            <span className="muted tiny">请先填写接口地址与模型名称</span>
          )}
        </div>

        {error && (
          <Banner tone="danger" icon={CircleAlert}>
            {error}
          </Banner>
        )}

        {result && (
          <div className="tools-img-result">
            <div className="tools-img-result-bar">
              <Badge tone="success">测试成功</Badge>
              <MetricChip
                label="耗时"
                value={
                  result.elapsed_ms >= 1000
                    ? `${(result.elapsed_ms / 1000).toFixed(1)}s`
                    : `${result.elapsed_ms} ms`
                }
              />
              <MetricChip label="体积" value={formatBytes(result.size)} />
              <MetricChip
                value={result.mime_type.replace(/^image\//, "").toUpperCase()}
              />
              <MetricChip value={result.protocol} tone="muted" />
            </div>
            <div className="tools-img-result-frame">
              <img src={result.data_url} alt="测试生图结果预览" />
            </div>
            {result.revised_prompt && (
              <p className="muted small">润色提示词：{result.revised_prompt}</p>
            )}
          </div>
        )}
      </div>
    </section>
  );
}

function ImageGeneration() {
  const state = useConfig();
  const image = object(state.draft.image);
  const enabled = image.enabled === true;
  const protocol =
    typeof image.protocol === "string" && image.protocol in IMAGE_PROTOCOL_META
      ? image.protocol
      : "openai_images";
  const baseUrl = typeof image.base_url === "string" ? image.base_url.trim() : "";
  const model = typeof image.model === "string" ? image.model.trim() : "";
  const hasEndpoint = baseUrl !== "" && model !== "";
  const meta = IMAGE_PROTOCOL_META[protocol];
  const resolvedBase = resolveImageBasePreview(baseUrl, protocol);
  const cleanModel = model.replace(/^models\//, "") || "{model}";
  const generateUrl =
    protocol === "dashscope" && resolvedBase.endsWith(meta.generatePath)
      ? resolvedBase
      : (resolvedBase || "<接口地址>") +
        (protocol === "gemini"
          ? "/models/" + cleanModel + ":generateContent"
          : meta.generatePath);

  return (
    <div className="stack">
      {enabled && !hasEndpoint && (
        <Banner tone="warning" icon={CircleAlert}>
          请填写生图接口地址和模型名称，否则 Agent 无法调用生图工具。
        </Banner>
      )}
      <ConfigSection def={imageConnectionSection} base={["image"]}>
        <div className="tools-img-endpoint-bar" id="image-endpoint-preview">
          <span className="tools-img-endpoint-label">请求预览</span>
          <Badge tone="accent">POST</Badge>
          <code className="tools-img-endpoint-url" title={generateUrl}>
            {generateUrl}
          </code>
          <span className="tools-img-endpoint-meta">
            <span>鉴权 {meta.auth}</span>
            {meta.editPath !== meta.generatePath && (
              <span>· 改图 {meta.editPath}</span>
            )}
          </span>
        </div>
      </ConfigSection>
      <ConfigSection def={imageRequestSection} base={["image"]} />
      <ImagePreviewCard ready={hasEndpoint} />
    </div>
  );
}

interface VideoProtocolMeta {
  label: string;
  defaultSuffix: string;
  submitPath: string;
  statusPath: string;
  auth: string;
}

const VIDEO_PROTOCOL_META: Record<string, VideoProtocolMeta> = {
  flow_jobs: {
    label: "Flow Jobs",
    defaultSuffix: "/v1",
    submitPath: "/jobs",
    statusPath: "/jobs/{id}/events（SSE / 轮询）",
    auth: "Bearer",
  },
  chat_completions: {
    label: "Chat Completions",
    defaultSuffix: "/v1",
    submitPath: "/chat/completions",
    statusPath: "SSE 流式推送",
    auth: "Bearer",
  },
  openai_videos: {
    label: "OpenAI Videos",
    defaultSuffix: "/v1",
    submitPath: "/videos",
    statusPath: "/videos/{id} → /content",
    auth: "Bearer",
  },
};

function resolveVideoBasePreview(baseUrl: string, protocol: string): string {
  const stripped = baseUrl.trim().replace(/\/+$/, "");
  if (!stripped) return "";
  try {
    const parsed = new URL(stripped);
    if (parsed.pathname === "" || parsed.pathname === "/") {
      const suffix = VIDEO_PROTOCOL_META[protocol]?.defaultSuffix ?? "/v1";
      return stripped + suffix;
    }
  } catch {
    return stripped;
  }
  return stripped;
}

interface VideoPreviewProgress {
  stage: string;
  status: string;
  message: string;
  progress?: number;
  elapsed_ms: number;
  job_id?: string;
}

interface VideoPreviewResponse {
  preview_id: string;
  video_url: string;
  mime_type: string;
  size: number;
  protocol: string;
  endpoint: string;
  elapsed_ms: number;
  resolved_model: string;
  job_id?: string;
}

const VIDEO_ASPECT_PRESETS: readonly {
  value: string;
  label: string;
  w?: number;
  h?: number;
}[] = [
  { value: "", label: "默认" },
  { value: "16:9", label: "16:9", w: 14, h: 8 },
  { value: "9:16", label: "9:16", w: 8, h: 14 },
];

const VIDEO_DURATION_PRESETS: readonly { value: number | null; label: string }[] = [
  { value: null, label: "默认" },
  { value: 4, label: "4s" },
  { value: 6, label: "6s" },
  { value: 8, label: "8s" },
];

function formatPreviewDuration(ms: number): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  if (totalSec < 60) return `${(ms / 1000).toFixed(ms < 10_000 ? 1 : 0)}s`;
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${mins}m ${String(secs).padStart(2, "0")}s`;
}

/** 按已保存的设置测试生视频接口；有未保存的视频生成修改时先保存。 */
async function saveVideoSettings(): Promise<boolean> {
  return !getConfig().changed.some((path) => path[0] === "video") || (await save());
}

function VideoPreviewCard({ ready }: { ready: boolean }) {
  const [testPrompt, setTestPrompt] = useState(
    "一只橘猫在阳光洒满的窗台伸懒腰，镜头缓慢推进，电影质感",
  );
  const [aspectRatio, setAspectRatio] = useState("");
  const [duration, setDuration] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [elapsedMs, setElapsedMs] = useState(0);
  const [progress, setProgress] = useState<VideoPreviewProgress | null>(null);
  const [error, setError] = useState("");
  const [result, setResult] = useState<VideoPreviewResponse | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (!busy) return;
    const started = Date.now();
    setElapsedMs(0);
    const timer = window.setInterval(() => {
      setElapsedMs(Date.now() - started);
    }, 500);
    return () => window.clearInterval(timer);
  }, [busy]);

  const canRun = ready && !busy && Boolean(testPrompt.trim());

  const stopPreview = () => {
    abortRef.current?.abort();
    abortRef.current = null;
    setBusy(false);
    setProgress(null);
  };

  const runPreview = async () => {
    if (!canRun) return;
    setBusy(true);
    setError("");
    setResult(null);
    setProgress({
      stage: "submitting",
      status: "queued",
      message: "正在连接视频生成接口…",
      elapsed_ms: 0,
    });
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      if (!(await saveVideoSettings())) {
        setError("请先修正并保存视频生成设置");
        return;
      }
      const payload: Record<string, string | number> = {
        prompt: testPrompt.trim(),
      };
      if (aspectRatio.trim()) payload.aspect_ratio = aspectRatio.trim();
      if (duration !== null) payload.duration = duration;

      const response = await fetch("/api/video/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });

      if (!response.ok) {
        const body = (await response.json().catch(() => ({}))) as Record<
          string,
          unknown
        >;
        const detail =
          typeof body.detail === "string"
            ? body.detail
            : `测试请求失败（HTTP ${response.status}）`;
        setError(detail);
        return;
      }

      if (!response.body) {
        setError("服务未返回流式响应体");
        return;
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let finished = false;

      const handleBlock = (rawBlock: string) => {
        const lines = rawBlock.split(/\r?\n/);
        let eventName = "message";
        const dataLines: string[] = [];
        for (const line of lines) {
          if (!line || line.startsWith(":")) continue;
          if (line.startsWith("event:")) {
            eventName = line.slice(6).trim();
          } else if (line.startsWith("data:")) {
            dataLines.push(line.slice(5).trim());
          }
        }
        if (!dataLines.length) return;
        let parsed: Record<string, unknown>;
        try {
          parsed = JSON.parse(dataLines.join("\n")) as Record<string, unknown>;
        } catch {
          return;
        }
        if (eventName === "progress") {
          setProgress(parsed as unknown as VideoPreviewProgress);
        } else if (eventName === "done") {
          finished = true;
          setResult(parsed as unknown as VideoPreviewResponse);
        } else if (eventName === "error") {
          finished = true;
          setError(
            typeof parsed.detail === "string" ? parsed.detail : "测试生视频失败",
          );
        }
      };

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const blocks = buffer.split(/\r?\n\r?\n/);
        buffer = blocks.pop() ?? "";
        for (const block of blocks) {
          handleBlock(block);
        }
      }
      if (buffer.trim()) {
        handleBlock(buffer);
      }
      if (!finished && !controller.signal.aborted) {
        setError("测试视频流意外中断，未收到最终结果");
      }
    } catch (failure) {
      if (controller.signal.aborted) return;
      setResult(null);
      setError(errorMessage(failure));
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
      }
      setBusy(false);
    }
  };

  const hasPct =
    progress !== null &&
    typeof progress.progress === "number" &&
    Number.isFinite(progress.progress);
  const clampedPct = hasPct
    ? Math.max(0, Math.min(100, Math.round(progress.progress!)))
    : null;

  return (
    <section className="card" id="section-video-preview">
      <SectionHeader
        title="测试生视频"
        tooltip="按已保存的配置发起一次测试文生视频（不要求先启用，不发送到 QQ，不写入工作区），实时回传生成进度并在完成后直接播放预览。"
      />
      <div className="tools-img-test-body">
        <div className="tools-img-prompt-row">
          <input
            id="video-preview-prompt"
            className="input"
            value={testPrompt}
            maxLength={500}
            disabled={busy}
            placeholder="输入视频测试提示词（最多 500 字）"
            aria-label="测试提示词"
            onChange={(event) => setTestPrompt(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && canRun) {
                event.preventDefault();
                void runPreview();
              }
            }}
          />
          {busy ? (
            <Button
              variant="danger"
              icon={Square}
              onClick={stopPreview}
            >
              停止测试
            </Button>
          ) : (
            <Button
              variant="primary"
              icon={Play}
              disabled={!canRun}
              onClick={() => void runPreview()}
            >
              测试生视频
            </Button>
          )}
        </div>

        <div className="tools-img-ratio-row">
          <div className="tools-video-presets">
            <div
              className="tools-ratio-group"
              role="radiogroup"
              aria-label="画面比例预设"
            >
              {VIDEO_ASPECT_PRESETS.map((preset) => {
                const active = aspectRatio === preset.value;
                return (
                  <button
                    key={preset.value || "default"}
                    type="button"
                    role="radio"
                    aria-checked={active}
                    disabled={busy}
                    className={"tools-ratio-pill" + (active ? " active" : "")}
                    onClick={() => setAspectRatio(preset.value)}
                  >
                    {preset.w && preset.h && (
                      <span
                        className="tools-ratio-glyph"
                        style={{ width: preset.w, height: preset.h }}
                        aria-hidden="true"
                      />
                    )}
                    <span>{preset.label}</span>
                  </button>
                );
              })}
            </div>
            <div
              className="tools-ratio-group"
              role="radiogroup"
              aria-label="视频时长预设"
            >
              {VIDEO_DURATION_PRESETS.map((preset) => {
                const active = duration === preset.value;
                return (
                  <button
                    key={preset.label}
                    type="button"
                    role="radio"
                    aria-checked={active}
                    disabled={busy}
                    className={"tools-ratio-pill" + (active ? " active" : "")}
                    onClick={() => setDuration(preset.value)}
                  >
                    <span>{preset.label}</span>
                  </button>
                );
              })}
            </div>
          </div>
          {!ready && (
            <span className="muted tiny">请先填写接口地址与模型名称</span>
          )}
        </div>

        {busy && progress && (
          <div className="tools-video-progress" role="status" aria-live="polite">
            <div className="tools-video-progress-head">
              <span className="tools-video-progress-msg">
                <Spinner />
                <span>{progress.message}</span>
              </span>
              <span className="tools-video-progress-meta num">
                {clampedPct !== null ? `${clampedPct}% · ` : ""}
                {formatPreviewDuration(Math.max(elapsedMs, progress.elapsed_ms))}
              </span>
            </div>
            <div className="tools-video-progress-bar">
              <span
                className={
                  "tools-video-progress-fill" +
                  (clampedPct === null ? " is-indeterminate" : "")
                }
                style={
                  clampedPct !== null ? { width: `${clampedPct}%` } : undefined
                }
              />
            </div>
          </div>
        )}

        {error && (
          <Banner tone="danger" icon={CircleAlert}>
            {error}
          </Banner>
        )}

        {result && (
          <div className="tools-img-result">
            <div className="tools-img-result-bar">
              <Badge tone="success">测试成功</Badge>
              <MetricChip
                label="耗时"
                value={formatPreviewDuration(result.elapsed_ms)}
              />
              <MetricChip label="体积" value={formatBytes(result.size)} />
              <MetricChip
                value={result.mime_type.replace(/^video\//, "").toUpperCase()}
              />
              <MetricChip value={result.protocol} tone="muted" />
              <MetricChip value={result.resolved_model} tone="muted" />
            </div>
            <div className="tools-img-result-frame">
              <video
                key={result.preview_id}
                src={result.video_url}
                controls
                playsInline
                preload="metadata"
              />
            </div>
          </div>
        )}
      </div>
    </section>
  );
}

function VideoGeneration() {
  const state = useConfig();
  const video = object(state.draft.video);
  const enabled = video.enabled === true;
  const protocol =
    typeof video.protocol === "string" && video.protocol in VIDEO_PROTOCOL_META
      ? video.protocol
      : "flow_jobs";
  const baseUrl =
    typeof video.base_url === "string" ? video.base_url.trim() : "";
  const model = typeof video.model === "string" ? video.model.trim() : "";
  const hasEndpoint = baseUrl !== "" && model !== "";
  const meta = VIDEO_PROTOCOL_META[protocol];
  const resolvedBase = resolveVideoBasePreview(baseUrl, protocol);
  const submitUrl = (resolvedBase || "<接口地址>") + meta.submitPath;

  return (
    <div className="stack">
      {enabled && !hasEndpoint && (
        <Banner tone="warning" icon={CircleAlert}>
          请填写视频生成接口地址和模型名称，否则 Agent 无法调用视频生成工具。
        </Banner>
      )}
      <ConfigSection def={videoConnectionSection} base={["video"]}>
        <div className="tools-img-endpoint-bar" id="video-endpoint-preview">
          <span className="tools-img-endpoint-label">请求预览</span>
          <Badge tone="accent">POST</Badge>
          <code className="tools-img-endpoint-url" title={submitUrl}>
            {submitUrl}
          </code>
          <span className="tools-img-endpoint-meta">
            <span>鉴权 {meta.auth}</span>
            <span>· 进度 {meta.statusPath}</span>
          </span>
        </div>
      </ConfigSection>
      <ConfigSection def={videoRequestSection} base={["video"]} />
      <VideoPreviewCard ready={hasEndpoint} />
    </div>
  );
}

export function ToolsPage({ route }: { route: ToolsRoute }) {
  const state = useConfig();
  const location = useLocation();
  const runtime = useResource(runtimeResource, 5000);
  const tools = useResource(toolsResource);
  const coverage = useResource(coverageResource);
  const wide = useMediaQuery("(min-width: 768px)");

  const servers = object(state.draft.mcp);
  const names = Object.keys(servers);
  const image = object(state.draft.image);
  const imageEnabled = image.enabled === true;
  const imageModel = typeof image.model === "string" ? image.model.trim() : "";
  const imageBaseUrl = typeof image.base_url === "string" ? image.base_url.trim() : "";
  const imageReady = imageBaseUrl !== "" && imageModel !== "";
  const imageProtocol =
    typeof image.protocol === "string" && image.protocol in IMAGE_PROTOCOL_META
      ? image.protocol
      : "openai_images";
  const imageProtocolLabel = IMAGE_PROTOCOL_META[imageProtocol].label;

  const video = object(state.draft.video);
  const videoEnabled = video.enabled === true;
  const videoModel = typeof video.model === "string" ? video.model.trim() : "";
  const videoBaseUrl =
    typeof video.base_url === "string" ? video.base_url.trim() : "";
  const videoReady = videoBaseUrl !== "" && videoModel !== "";
  const videoProtocol =
    typeof video.protocol === "string" && video.protocol in VIDEO_PROTOCOL_META
      ? video.protocol
      : "flow_jobs";
  const videoProtocolLabel = VIDEO_PROTOCOL_META[videoProtocol].label;

  const shownMcp =
    route.view === "mcp" ? route.id || (wide ? (names[0] ?? "") : "") : "";
  const onAddMcp = () => void addServer(servers);

  // 从 URL 读取 ?category= 参数，支持从 MCP 详情页直跳 `/tools?category=mcp.<name>`。
  const urlCategory = useMemo(() => {
    const query = location.split("?")[1] ?? "";
    return new URLSearchParams(query).get("category") ?? "";
  }, [location]);

  // 目录摘要指标（用于侧栏副标题与目录顶栏 MetricChip）。
  const enabledScopes = useEnabledScopes(state.draft);
  const catalogStats = useMemo(() => {
    const list = tools.data?.tools ?? [];
    const map = new Map(list.map((tool) => [tool.name, tool]));
    let builtin = 0;
    let mcpCount = 0;
    let open = 0;
    for (const tool of list) {
      if (tool.category.startsWith("mcp.")) mcpCount++;
      else builtin++;
      if (
        state.loaded &&
        enabledScopes.some(
          (entry) => evaluate(state.draft, entry.config, entry.kind, tool, map).allowed,
        )
      ) {
        open++;
      }
    }
    return { total: list.length, builtin, mcp: mcpCount, open };
  }, [tools.data, state.loaded, state.draft, enabledScopes]);

  // NapCat 覆盖率摘要（用于侧栏与顶栏 MetricChip）。
  const coverageStats = useMemo(() => {
    const actions = coverage.data?.actions ?? [];
    const total = actions.length;
    const covered = actions.filter(
      (a) => a.status === "implemented" || a.status === "adapted" || a.status === "alias",
    ).length;
    const pct = total > 0 ? Math.round((covered / total) * 100) : 0;
    return { total, covered, pct, version: coverage.data?.version ?? "" };
  }, [coverage.data]);

  const builtinViews = [
    {
      id: "catalog" as const,
      to: "/tools",
      label: "工具目录",
      sub: tools.data
        ? `${catalogStats.total} 个工具 · 已开放 ${catalogStats.open}`
        : "全部工具与开放状态",
      icon: Wrench,
      status: null,
    },
    {
      id: "image" as const,
      to: "/tools/image",
      label: "图像生成",
      sub: imageModel || "未配置",
      icon: ImageIcon,
      status: imageEnabled
        ? imageReady
          ? ("success" as const)
          : ("warning" as const)
        : ("neutral" as const),
    },
    {
      id: "video" as const,
      to: "/tools/video",
      label: "视频生成",
      sub: videoModel || "未配置",
      icon: Film,
      status: videoEnabled
        ? videoReady
          ? ("success" as const)
          : ("warning" as const)
        : ("neutral" as const),
    },
    {
      id: "napcat" as const,
      to: "/tools/napcat",
      label: "NapCat 覆盖",
      sub: coverage.data
        ? `${coverageStats.pct}% · ${coverageStats.covered}/${coverageStats.total}`
        : "OneBot 动作覆盖清单",
      icon: ListChecks,
      status: null,
    },
  ];
  const currentBuiltin = builtinViews.find((item) => item.id === route.view);

  const mobileTabs = (
    <div className="mobile-subnav">
      <Tabs
        label="工具页面"
        value={route.view}
        onChange={(view) =>
          void navigate(view === "catalog" ? "/tools" : "/tools/" + view)
        }
        items={[
          { id: "catalog", label: "工具目录" },
          {
            id: "image",
            label: "图像生成",
            count: imageEnabled ? "已启用" : undefined,
          },
          {
            id: "video",
            label: "视频生成",
            count: videoEnabled ? "已启用" : undefined,
          },
          { id: "mcp", label: "MCP 服务", count: names.length || undefined },
          { id: "napcat", label: "NapCat 覆盖" },
        ]}
      />
    </div>
  );

  // 动态顶栏 MetricChip 副标题条，按当前子页精准展示核心指标。
  const builtinHeaderSubtitle =
    route.view === "catalog" ? (
      <div className="tools-header-metrics">
        <MetricChip label="内置" value={tools.data ? catalogStats.builtin : "—"} />
        <MetricChip
          label="MCP"
          value={tools.data ? catalogStats.mcp : "—"}
          tone={catalogStats.mcp > 0 ? "accent" : "neutral"}
        />
        <MetricChip
          dot={catalogStats.open > 0 ? "ok" : "idle"}
          label="已开放"
          value={tools.data ? catalogStats.open : "—"}
          tone={catalogStats.open > 0 ? "success" : "neutral"}
        />
      </div>
    ) : route.view === "image" ? (
      <div className="tools-header-metrics">
        <MetricChip
          dot={imageEnabled ? (imageReady ? "ok" : "warn") : "idle"}
          value={imageEnabled ? (imageReady ? "已启用" : "待补全") : "未启用"}
          tone={imageEnabled ? (imageReady ? "success" : "warning") : "neutral"}
        />
        <MetricChip label="协议" value={imageProtocolLabel} />
        <MetricChip
          label="模型"
          value={imageModel || "未配置"}
          tone={imageModel ? "neutral" : "muted"}
        />
      </div>
    ) : route.view === "video" ? (
      <div className="tools-header-metrics">
        <MetricChip
          dot={videoEnabled ? (videoReady ? "ok" : "warn") : "idle"}
          value={videoEnabled ? (videoReady ? "已启用" : "待补全") : "未启用"}
          tone={videoEnabled ? (videoReady ? "success" : "warning") : "neutral"}
        />
        <MetricChip label="协议" value={videoProtocolLabel} />
        <MetricChip
          label="模型"
          value={videoModel || "未配置"}
          tone={videoModel ? "neutral" : "muted"}
        />
      </div>
    ) : (
      <div className="tools-header-metrics">
        <MetricChip
          label="NapCat"
          value={coverageStats.version || "加载中…"}
          tone={coverageStats.version ? "neutral" : "muted"}
        />
        {coverage.data && (
          <MetricChip
            dot="ok"
            label="覆盖率"
            value={`${coverageStats.pct}% (${coverageStats.covered}/${coverageStats.total})`}
            tone="success"
          />
        )}
      </div>
    );

  return (
    <MasterDetail
      label="工具与服务"
      mode={route.view === "mcp" && names.length > 0 ? "split" : "section"}
      hasDetail={route.view !== "mcp" || !!route.id || !names.length}
      list={
        <>
          <div className="md-list-head">
            <div className="md-list-search-row">
              <span className="md-pane-title">工具与服务</span>
              <IconButton
                icon={Plus}
                label="添加 MCP 服务"
                className="md-add-btn"
                onClick={onAddMcp}
              />
            </div>
          </div>
          <ul className="md-items">
            <li className="md-section">内置模块</li>
            {builtinViews.map((item) => {
              const active = route.view === item.id;
              return (
                <li key={item.id}>
                  <a
                    href={item.to}
                    className={"md-item" + (active ? " active" : "")}
                    aria-current={active ? "page" : undefined}
                    onClick={linkHandler(item.to)}
                  >
                    <QQAvatar
                      kind="icon"
                      icon={item.icon}
                      name={item.label}
                      size="lg"
                    />
                    <span className="md-item-text">
                      <span className="qq-item-top">
                        <span className="md-item-title">{item.label}</span>
                        {item.status && <StatusDot tone={item.status} />}
                      </span>
                      <span className="qq-item-bottom">
                        <span
                          className={
                            "md-item-sub" +
                            ((item.id === "image" && imageModel) ||
                            (item.id === "video" && videoModel)
                              ? " mono"
                              : "")
                          }
                        >
                          {item.sub}
                        </span>
                      </span>
                    </span>
                  </a>
                </li>
              );
            })}
            <li className="md-section">MCP 服务 · {names.length}</li>
            {names.map((name) => {
              const enabled = object(servers[name]).enabled === true;
              const status = runtime.data?.mcp[name];
              const label = enabled
                ? mcpState(status?.state)
                : mcpState("disabled");
              const to = "/tools/mcp/" + enc(name);
              const active = route.view === "mcp" && shownMcp === name;
              return (
                <li key={name}>
                  <a
                    href={to}
                    className={"md-item" + (active ? " active" : "")}
                    aria-current={active ? "page" : undefined}
                    onClick={linkHandler(to)}
                  >
                    <QQAvatar kind="icon" icon={Plug} name={name} size="lg" />
                    <span className="md-item-text">
                      <span className="qq-item-top">
                        <span className="md-item-title">{name}</span>
                        <StatusDot tone={label.tone} label={label.text} />
                      </span>
                      <span className="qq-item-bottom">
                        <span className="md-item-sub">
                          {label.text}
                          {status?.state === "connected" &&
                          status.tools !== undefined
                            ? " · " + status.tools + " 个工具"
                            : ""}
                        </span>
                      </span>
                    </span>
                  </a>
                </li>
              );
            })}
            {!names.length && (
              <li className="md-empty">
                <p>还没有 MCP 服务。</p>
                <Button size="sm" icon={Plus} onClick={onAddMcp}>
                  添加 MCP 服务
                </Button>
              </li>
            )}
          </ul>
        </>
      }
    >
      {route.view === "mcp" ? (
        shownMcp ? (
          <McpDetail
            key={shownMcp}
            name={shownMcp}
            onAdd={onAddMcp}
            wide={wide}
            subnav={mobileTabs}
          />
        ) : (
          <DetailPane
            header={
              <>
                <DetailHeader
                  avatar={
                    <QQAvatar kind="icon" icon={Plug} name="MCP" size="md" />
                  }
                  title="MCP 服务"
                  save
                  subtitle={
                    <div className="tools-header-metrics">
                      <MetricChip label="已配置" value="0 个服务" tone="muted" />
                    </div>
                  }
                  actions={
                    !wide ? (
                      <Button size="sm" icon={Plus} onClick={onAddMcp}>
                        添加 MCP 服务
                      </Button>
                    ) : undefined
                  }
                />
                {mobileTabs}
              </>
            }
          >
            <EmptyState
              icon={Plug}
              title="还没有 MCP 服务"
              action={
                <Button variant="primary" icon={Plus} onClick={onAddMcp}>
                  添加 MCP 服务
                </Button>
              }
            >
              MCP 服务可以为 Agent 提供额外的工具，例如搜索或文档查询。添加后需要重启 MyBot 才会连接。
            </EmptyState>
          </DetailPane>
        )
      ) : (
        <DetailPane
          header={
            <>
              <DetailHeader
                avatar={
                  <QQAvatar
                    kind="icon"
                    icon={currentBuiltin?.icon ?? Wrench}
                    name={currentBuiltin?.label ?? "工具"}
                    size="md"
                  />
                }
                title={currentBuiltin?.label ?? "工具"}
                save={
                  route.view === "image" ||
                  route.view === "video" ||
                  route.view === "catalog"
                }
                subtitle={builtinHeaderSubtitle}
              />
              {mobileTabs}
            </>
          }
          stack
        >
          {route.view === "catalog" ? (
            <Catalog
              selected={route.tool}
              category={urlCategory}
              onSelectCategory={(next) =>
                void navigate(buildCatalogUrl(next, route.tool), {
                  replace: true,
                  keepScroll: true,
                })
              }
              onOpenTool={(name) =>
                void navigate(buildCatalogUrl(urlCategory, name ?? ""), {
                  replace: true,
                  keepScroll: true,
                })
              }
            />
          ) : route.view === "image" ? (
            <ImageGeneration />
          ) : route.view === "video" ? (
            <VideoGeneration />
          ) : (
            <Coverage />
          )}
        </DetailPane>
      )}
    </MasterDetail>
  );
}
