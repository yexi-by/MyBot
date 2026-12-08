import { useEffect, useMemo, useRef, useState } from "react";
import type { CSSProperties } from "react";
import {
  AlertTriangle,
  ArrowUpRight,
  ChevronRight,
  CircleAlert,
  ListChecks,
  RotateCcw,
  Shield,
  ShieldCheck,
  ShieldOff,
  SlidersHorizontal,
  Sparkles,
} from "lucide-react";
import { change, useConfig } from "../lib/config";
import { linkHandler } from "../lib/navigation";
import { applicable, evaluate, overrideOf } from "../lib/permissions";
import type { AccessBlocker, Override } from "../lib/permissions";
import { toolsResource, useResource } from "../lib/resource";
import { getAt, object } from "../lib/types";
import type { ObjectValue, Path, Tool } from "../lib/types";
import { Menu } from "./Menu";
import type { MenuItem } from "./Menu";
import {
  Badge,
  Banner,
  Button,
  EmptyState,
  IconButton,
  Segmented,
  Spinner,
  Switch,
  Tooltip,
} from "./primitives";
import { SearchInput } from "./shell";
import { ToolDrawer } from "./ToolDrawer";

type Filter = "all" | "allowed" | "custom";

const overrides: { value: Override; label: string }[] = [
  { value: "inherit", label: "跟随" },
  { value: "allow", label: "允许" },
  { value: "deny", label: "禁止" },
];

const pathStartsWith = (path: Path, prefix: Path) =>
  prefix.length <= path.length &&
  prefix.every((part, idx) => String(path[idx]) === String(part));

function matches(tool: Tool, categoryLabel: string, text: string) {
  if (!text) return true;
  return (
    tool.title +
    " " +
    tool.name +
    " " +
    (tool.description ?? "") +
    " " +
    categoryLabel
  )
    .toLowerCase()
    .includes(text);
}

/** 会话的能力权限：吸顶筛选栏、分类开关与覆写冲突提示、图形化工具行及显式参数限制入口。 */
export function PermissionEditor({ base, kind }: { base: Path; kind: "group" | "private" }) {
  const state = useConfig();
  const tools = useResource(toolsResource);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<Filter>("all");
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const [selected, setSelected] = useState<string | null>(null);
  const headerRef = useRef<HTMLElement>(null);
  const [headerHeight, setHeaderHeight] = useState(54);

  const conversation = object(getAt(state.draft, base));
  const sessionEnabled = conversation.enabled === true;
  const policy = object(conversation.policy);
  const policyPath = [...base, "policy"];
  const all = tools.data?.tools ?? [];
  const catalog = useMemo(
    () => new Map((tools.data?.tools ?? []).map((tool) => [tool.name, tool])),
    [tools.data],
  );
  const labels = useMemo(
    () => new Map((tools.data?.categories ?? []).map((category) => [category.id, category.label])),
    [tools.data],
  );

  // 动态同步吸顶工具栏高度，确保展开态分类头紧贴工具栏下方吸顶。
  useEffect(() => {
    const el = headerRef.current;
    if (!el) return;
    const sync = () => {
      const next = Math.round(el.getBoundingClientRect().height);
      if (next > 0) setHeaderHeight(next);
    };
    sync();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(sync);
    observer.observe(el);
    return () => observer.disconnect();
  }, [tools.data]);

  if (!tools.data)
    return tools.error ? (
      <Banner
        tone="danger"
        icon={CircleAlert}
        title="无法读取工具目录"
        actions={
          <Button size="sm" onClick={() => void toolsResource.refresh()}>
            重试
          </Button>
        }
      >
        {tools.error}
      </Banner>
    ) : (
      <Spinner label="正在读取工具目录" />
    );

  const usable = all.filter((tool) => applicable(tool, kind));
  const hidden = all.length - usable.length;
  const toolOverrides = object(policy.tools);
  const parameterRules = object(policy.parameters);

  const access = new Map(
    usable.map((tool) => [tool.name, evaluate(state.draft, conversation, kind, tool, catalog)]),
  );
  const ruleCountOf = (name: string) => Object.keys(object(parameterRules[name])).length;
  const isCustomTool = (name: string) =>
    Object.hasOwn(toolOverrides, name) || ruleCountOf(name) > 0;

  const allowedCount = usable.filter((tool) => access.get(tool.name)?.allowed).length;
  const customCount = usable.filter((tool) => isCustomTool(tool.name)).length;
  const paramIssueTools = new Set<string>();
  const paramsPrefix: Path = [...policyPath, "parameters"];
  for (const issue of state.issues) {
    if (pathStartsWith(issue.path, paramsPrefix) && issue.path.length > paramsPrefix.length) {
      paramIssueTools.add(String(issue.path[paramsPrefix.length]));
    }
  }

  const text = query.trim().toLowerCase();
  const categories = (tools.data.categories ?? []).map((category) => category.id);
  for (const tool of usable) if (!categories.includes(tool.category)) categories.push(tool.category);

  const setOverrides = (names: string[], value: Override) => {
    const next: ObjectValue = { ...toolOverrides };
    for (const name of names) {
      if (value === "inherit") delete next[name];
      else next[name] = value === "allow";
    }
    change([...policyPath, "tools"], next);
  };

  const toggle = (id: string) =>
    setExpanded((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const narrowed = !!text || filter !== "all";
  const groupsToShow = categories
    .map((id) => {
      const label = labels.get(id) ?? id;
      const members = usable.filter((tool) => tool.category === id);
      const visible = members.filter((tool) => {
        if (!matches(tool, label, text)) return false;
        if (filter === "allowed") return Boolean(access.get(tool.name)?.allowed);
        if (filter === "custom") return isCustomTool(tool.name);
        return true;
      });
      return { id, label, members, visible };
    })
    .filter((group) => group.members.length && (group.visible.length || !narrowed));

  const selectedTool = selected ? (catalog.get(selected) ?? null) : null;
  const allExpanded =
    groupsToShow.length > 0 && groupsToShow.every((group) => expanded.has(group.id));

  return (
    <div
      className="permissions"
      style={{ "--perm-head-h": `${headerHeight}px` } as CSSProperties}
    >
      <div className="perm-list card">
        <header ref={headerRef} className="card-header sticky wrap perm-toolbar">
          <div className="perm-toolbar-title">
            <h2>能力权限</h2>
            {!sessionEnabled && (
              <Tooltip content="当前会话未启用，以下权限配置将在启用会话后生效">
                <span>
                  <Badge tone="warning">启用后生效</Badge>
                </span>
              </Tooltip>
            )}
          </div>
          <SearchInput
            value={query}
            onChange={setQuery}
            placeholder="搜索工具、ID、说明或分类"
            label="搜索工具"
          />
          <Segmented
            size="sm"
            label="筛选工具"
            value={filter}
            onChange={setFilter}
            options={[
              { value: "all", label: "全部", count: usable.length },
              { value: "allowed", label: "可调用", count: allowedCount },
              { value: "custom", label: "已自定义", count: customCount },
            ]}
          />
          <span className="grow" />
          {!narrowed ? (
            <Button
              size="sm"
              variant="ghost"
              onClick={() =>
                setExpanded(allExpanded ? new Set() : new Set(groupsToShow.map((group) => group.id)))
              }
            >
              {allExpanded ? "全部收起" : "全部展开"}
            </Button>
          ) : (
            <Button
              size="sm"
              variant="ghost"
              onClick={() => {
                setQuery("");
                setFilter("all");
              }}
            >
              清除筛选
            </Button>
          )}
        </header>

        {groupsToShow.length === 0 ? (
          <EmptyState icon={ListChecks} title="没有符合条件的工具" compact>
            调整搜索词或筛选条件后再试。
          </EmptyState>
        ) : (
          groupsToShow.map(({ id, label, members, visible }) => {
            const open = narrowed || expanded.has(id);
            const catEnabled = object(policy.categories)[id] === true;
            const allowed = members.filter((tool) => access.get(tool.name)?.allowed).length;
            const blockedCount = members.filter((tool) => {
              const res = access.get(tool.name);
              return Boolean(res && res.policyAllowed && !res.allowed && res.blocker);
            }).length;
            const customTools = members.filter((tool) => Object.hasOwn(toolOverrides, tool.name));
            const conflictTools = members.filter((tool) => {
              const ov = overrideOf(policy, tool.name);
              return (catEnabled && ov === "deny") || (!catEnabled && ov === "allow");
            });
            const categoryRulesCount = members.reduce(
              (sum, tool) => sum + ruleCountOf(tool.name),
              0,
            );
            const categoryHasParamIssue = members.some((tool) => paramIssueTools.has(tool.name));
            const visibleCustom = visible.filter((tool) =>
              Object.hasOwn(toolOverrides, tool.name),
            ).length;

            const allNames = members.map((tool) => tool.name);
            const visibleNames = visible.map((tool) => tool.name);
            const isSubset = narrowed && visible.length < members.length;

            const menuItems: MenuItem[] = isSubset
              ? [
                  {
                    label: `允许当前匹配的 ${visible.length} 项`,
                    icon: ShieldCheck,
                    onSelect: () => setOverrides(visibleNames, "allow"),
                  },
                  {
                    label: `禁止当前匹配的 ${visible.length} 项`,
                    icon: ShieldOff,
                    onSelect: () => setOverrides(visibleNames, "deny"),
                  },
                  {
                    label: `匹配项恢复跟随 (${visibleCustom})`,
                    icon: RotateCcw,
                    disabled: !visibleCustom,
                    onSelect: () => setOverrides(visibleNames, "inherit"),
                  },
                  {
                    label: `本类全部允许 (${members.length})`,
                    icon: ShieldCheck,
                    onSelect: () => setOverrides(allNames, "allow"),
                  },
                  {
                    label: `本类全部禁止 (${members.length})`,
                    icon: ShieldOff,
                    onSelect: () => setOverrides(allNames, "deny"),
                  },
                  {
                    label: `本类全部恢复跟随 (${customTools.length})`,
                    icon: RotateCcw,
                    disabled: !customTools.length,
                    onSelect: () => setOverrides(allNames, "inherit"),
                  },
                ]
              : [
                  {
                    label: `本类全部允许 (${members.length})`,
                    icon: ShieldCheck,
                    onSelect: () => setOverrides(allNames, "allow"),
                  },
                  {
                    label: `本类全部禁止 (${members.length})`,
                    icon: ShieldOff,
                    onSelect: () => setOverrides(allNames, "deny"),
                  },
                  {
                    label: `本类全部恢复跟随 (${customTools.length})`,
                    icon: RotateCcw,
                    disabled: !customTools.length,
                    onSelect: () => setOverrides(allNames, "inherit"),
                  },
                ];

            // 若整类工具均被同一全局开关阻塞（例如共享工作区/图像生成未启用），在展开顶部给出单条温和引导。
            const sharedGlobalBlocker = (() => {
              const first = access.get(members[0]?.name ?? "");
              if (!first?.blocker || first.blocker.kind === "requires") return null;
              const kindOfBlocker = first.blocker.kind;
              const allSame = members.every(
                (tool) => access.get(tool.name)?.blocker?.kind === kindOfBlocker,
              );
              return allSame ? { reason: first.reason, blocker: first.blocker } : null;
            })();

            const pct = members.length ? Math.round((allowed / members.length) * 100) : 0;

            return (
              <section className="perm-category" key={id}>
                <div className={"perm-category-row" + (open ? " is-open" : "")}>
                  <button
                    type="button"
                    className="perm-toggle"
                    aria-expanded={open}
                    onClick={() => toggle(id)}
                    disabled={narrowed}
                  >
                    <ChevronRight
                      size={16}
                      className={"chevron" + (open ? " open" : "")}
                      aria-hidden="true"
                    />
                    <span className="perm-category-name">{label}</span>
                    <span
                      className={
                        "perm-cat-meter" +
                        (!sessionEnabled && allowed > 0 ? " is-inactive" : "") +
                        (blockedCount > 0 ? " has-blocked" : "")
                      }
                      aria-hidden="true"
                    >
                      <span
                        className="perm-cat-meter-fill"
                        style={{ width: `${pct}%` }}
                      />
                    </span>
                    <span
                      className="perm-cat-ratio num"
                      title={
                        isSubset
                          ? `当前匹配 ${visible.length} 项 · 本类可调用 ${allowed}/${members.length}`
                          : `可调用 ${allowed} / ${members.length}`
                      }
                    >
                      {allowed}/{members.length}
                    </span>
                    {isSubset && (
                      <span className="perm-cat-match num muted">匹配 {visible.length}</span>
                    )}
                    {conflictTools.length > 0 && (
                      <Tooltip
                        content={`本类总开关为「${catEnabled ? "开" : "关"}」，但有 ${conflictTools.length} 项工具单独覆写为相反状态`}
                      >
                        <span>
                          <Badge tone="warning">已覆盖 {conflictTools.length} 项</Badge>
                        </span>
                      </Tooltip>
                    )}
                    {conflictTools.length === 0 && customTools.length > 0 && (
                      <Tooltip content={`本类有 ${customTools.length} 项工具做了单项设置`}>
                        <span>
                          <Badge tone="neutral">自定义 {customTools.length}</Badge>
                        </span>
                      </Tooltip>
                    )}
                    {blockedCount > 0 && (
                      <Tooltip content={`本类有 ${blockedCount} 项已授权工具因前置条件受阻`}>
                        <span className="perm-cat-blocked num">
                          <AlertTriangle size={12} aria-hidden="true" />
                          {blockedCount}
                        </span>
                      </Tooltip>
                    )}
                    {categoryRulesCount > 0 && (
                      <Tooltip
                        content={
                          categoryHasParamIssue
                            ? `本类有 ${categoryRulesCount} 项参数限制（含校验错误）`
                            : `本类共配置 ${categoryRulesCount} 项参数限制`
                        }
                      >
                        <span
                          className={
                            "perm-cat-rules num" + (categoryHasParamIssue ? " is-invalid" : "")
                          }
                        >
                          <Shield size={12} aria-hidden="true" />
                          {categoryRulesCount}
                        </span>
                      </Tooltip>
                    )}
                  </button>

                  {customTools.length > 0 && (
                    <Tooltip content={"将「" + label + "」所有单独覆写恢复跟随分类"}>
                      <IconButton
                        size="sm"
                        icon={RotateCcw}
                        label={"恢复" + label + "全部跟随分类"}
                        onClick={() => setOverrides(allNames, "inherit")}
                      />
                    </Tooltip>
                  )}

                  <Menu label={label + "的批量操作"} items={menuItems} />

                  <Switch
                    checked={catEnabled}
                    label={"开放" + label}
                    onChange={(next) => change([...policyPath, "categories", id], next)}
                  />
                </div>

                {open && (
                  <div className="perm-category-body">
                    {sharedGlobalBlocker && (
                      <div className="perm-global-hint">
                        <AlertTriangle size={14} aria-hidden="true" />
                        <span>{sharedGlobalBlocker.reason}，开启全局功能后本类工具才可实际调用。</span>
                        {"route" in sharedGlobalBlocker.blocker && (
                          <a
                            className="perm-fix-link"
                            href={sharedGlobalBlocker.blocker.route}
                            onClick={linkHandler(sharedGlobalBlocker.blocker.route)}
                          >
                            {sharedGlobalBlocker.blocker.actionLabel}
                            <ArrowUpRight size={13} aria-hidden="true" />
                          </a>
                        )}
                      </div>
                    )}
                    <ul className="perm-tools">
                      {visible.map((tool) => {
                        const result = access.get(tool.name)!;
                        const ov = overrideOf(policy, tool.name);
                        const isConflict =
                          (catEnabled && ov === "deny") || (!catEnabled && ov === "allow");
                        const rules = ruleCountOf(tool.name);
                        const hasParamErr = paramIssueTools.has(tool.name);
                        const isBlocked = result.policyAllowed && !result.allowed && !!result.blocker;
                        const dotState = result.allowed
                          ? result.inactive
                            ? "pending"
                            : "allowed"
                          : isBlocked
                            ? "blocked"
                            : "closed";
                        const dotTip =
                          dotState === "allowed"
                            ? "可调用"
                            : dotState === "pending"
                              ? "策略已允许 · 启用会话后生效"
                              : dotState === "blocked"
                                ? "已授权但受阻：" + result.reason
                                : result.reason || "未开放";

                        const blocker: AccessBlocker | undefined = isBlocked
                          ? result.blocker
                          : undefined;

                        return (
                          <li
                            className={
                              "perm-tool" +
                              (isBlocked ? " is-blocked" : "") +
                              (isConflict ? " is-conflict" : "")
                            }
                            key={tool.name}
                          >
                            <Tooltip content={dotTip} side="top">
                              <span
                                className={"perm-dot is-" + dotState}
                                role="img"
                                aria-label={dotTip}
                              />
                            </Tooltip>

                            <div className="perm-tool-body">
                              <button
                                type="button"
                                className="perm-tool-main"
                                onClick={() => setSelected(tool.name)}
                              >
                                <span className="perm-tool-title">{tool.title}</span>
                                <span className="perm-tool-name mono">{tool.name}</span>
                              </button>

                              {isBlocked && blocker && (
                                <div className="perm-blocker-row">
                                  <span className="perm-blocker-text">{result.reason}</span>
                                  {blocker.kind === "requires" &&
                                    blocker.missingTools.length > 0 && (
                                      <button
                                        type="button"
                                        className="perm-fix-btn"
                                        onClick={() => setOverrides(blocker.missingTools, "allow")}
                                      >
                                        <Sparkles size={12} aria-hidden="true" />
                                        一键开放前置
                                        {blocker.missingTools.length > 1
                                          ? ` (${blocker.missingTools.length})`
                                          : ""}
                                      </button>
                                    )}
                                  {blocker.kind !== "requires" && (
                                    <a
                                      className="perm-fix-link"
                                      href={blocker.route}
                                      onClick={linkHandler(blocker.route)}
                                    >
                                      {blocker.actionLabel}
                                      <ArrowUpRight size={12} aria-hidden="true" />
                                    </a>
                                  )}
                                </div>
                              )}
                            </div>

                            <Segmented
                              size="sm"
                              label={tool.title + "的权限"}
                              value={ov}
                              options={overrides}
                              onChange={(value) => setOverrides([tool.name], value)}
                            />

                            <Tooltip
                              content={
                                hasParamErr
                                  ? "参数限制存在校验错误，点击修正"
                                  : rules > 0
                                    ? `已配置 ${rules} 项参数限制 · 点击编辑或查看详情`
                                    : "参数限制与工具详情"
                              }
                              side="top"
                            >
                              <button
                                type="button"
                                className={
                                  "perm-param-btn" +
                                  (rules > 0 ? " has-rules" : "") +
                                  (hasParamErr ? " is-invalid" : "")
                                }
                                aria-label={
                                  tool.title +
                                  (rules > 0 ? `，已配置 ${rules} 项参数限制` : "，参数限制与详情")
                                }
                                onClick={() => setSelected(tool.name)}
                              >
                                <SlidersHorizontal size={15} aria-hidden="true" />
                                {rules > 0 && <span className="perm-param-count num">{rules}</span>}
                              </button>
                            </Tooltip>
                          </li>
                        );
                      })}
                    </ul>
                  </div>
                )}
              </section>
            );
          })
        )}
      </div>
      {hidden > 0 && (
        <p className="muted small">
          另有 {hidden} 个工具只适用于{kind === "private" ? "群聊" : "私聊"}，未在此列出。
        </p>
      )}
      <ToolDrawer
        tool={selectedTool}
        categoryLabel={
          selectedTool ? (labels.get(selectedTool.category) ?? selectedTool.category) : ""
        }
        onClose={() => setSelected(null)}
        context={{ base, kind }}
        catalog={catalog}
      />
    </div>
  );
}
