import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  AlertTriangle,
  ArrowDown,
  ArrowRight,
  ArrowUp,
  ChevronDown,
  CircleAlert,
  CircleCheck,
  Copy,
  Cpu,
  FileText,
  Info,
  ListChecks,
  MessagesSquare,
  Plus,
  RefreshCw,
  Trash2,
  Undo2,
  User,
  Wrench,
  X,
} from "lucide-react";
import { Combobox } from "../components/Combobox";
import { Dialog } from "../components/Dialog";
import {
  ConfigField,
  ConfigSection,
  ModelPicker,
  ProviderSelect,
  ReasoningEffortControl,
  SectionHeader,
  TokenInput,
} from "../components/form";
import { Menu } from "../components/Menu";
import { PermissionEditor } from "../components/PermissionEditor";
import {
  Badge,
  Banner,
  Button,
  EmptyState,
  IconButton,
  MetricChip,
  StatusDot,
  Switch,
  Tabs,
  Tooltip,
} from "../components/primitives";
import {
  CopyButton,
  DetailHeader,
  DetailPane,
  MasterDetail,
  QQAvatar,
  SaveStatus,
  SearchInput,
} from "../components/shell";
import { change, changeMany, undoLastSave, useConfig } from "../lib/config";
import { conversationRoute, groupTitle } from "../lib/conversations";
import { formatCompactTokens, formatDuration, formatNumber } from "../lib/format";
import { circuitReason } from "../lib/labels";
import {
  conversationChanges,
  conversationCopyParts,
  conversationRefs,
  hasSessionModel,
} from "../lib/models";
import type { ConversationRef } from "../lib/models";
import { linkHandler, navigate, prefersReducedMotion, useLocation } from "../lib/navigation";
import { countAllowedTools } from "../lib/permissions";
import {
  filesResource,
  groupsResource,
  reloadGroups,
  runtimeResource,
  toolsResource,
  useGroupNames,
  useResource,
} from "../lib/resource";
import { getAt, object } from "../lib/types";
import type { Json, ObjectValue, Path, ProvidersHealth, Tool } from "../lib/types";
import { confirm, toast, useMediaQuery, useUi } from "../lib/ui";
import type { Tone } from "../lib/ui";
import type { Route } from "../routes";
import {
  contextSection,
  conversationEntries,
  defaultConversation,
  defaultModelChoice,
  fieldId,
  limitsSection,
  promptsSection,
  sessionModelSection,
  subagentModelSection,
  subagentSection,
  wakeSection,
} from "../schema/fields";
import type { FieldDef, PresetOption, SectionDef } from "../schema/fields";

type ConversationRoute = Extract<Route, { page: "conversations" }>;
type ConvTab = "general" | "permissions" | "context";
type ListFilter = "all" | "enabled" | "abnormal";

interface UndoToastState {
  id: number;
  message: string;
  tone: "success" | "neutral";
  restoreRoute?: string;
}

const groupIdPattern = /^\d{5,15}$/;
const allCopyParts = () => conversationCopyParts.map((part) => part.id);
const refKey = (ref: ConversationRef) => ref.base.join(":");

const fallbackTokenPresets: PresetOption[] = [
  { label: "128K", value: 128_000 },
  { label: "200K", value: 200_000 },
  { label: "400K", value: 400_000 },
  { label: "1M", value: 1_000_000 },
];

const fallbackProviderDef: FieldDef = {
  key: "provider",
  label: "备用服务商",
  type: "provider",
  placeholder: "选择服务商",
};

const pathMatches = (path: Path, prefix: Path) =>
  prefix.length <= path.length &&
  prefix.every((part, idx) => String(path[idx]) === String(part));

const pathOverlaps = (a: Path, b: Path) => pathMatches(a, b) || pathMatches(b, a);

function shortModel(name: string): string {
  const trimmed = name.trim();
  if (!trimmed) return "";
  const slash = trimmed.lastIndexOf("/");
  return slash >= 0 && slash < trimmed.length - 1 ? trimmed.slice(slash + 1) : trimmed;
}

/** 会话当前选择的模型名称，用于列表和选择器中的说明。 */
function modelName(config: ObjectValue, base: Path) {
  const name = getAt(config, [...base, "model", "name"]);
  return typeof name === "string" && name.trim() ? name.trim() : "未选模型";
}

function fallbackCount(conversation: ObjectValue): number {
  const raw = conversation.fallback_models;
  return Array.isArray(raw) ? raw.length : 0;
}

/** 将会话下的配置路径映射到所属 Tab，用于顶部 Tab 改动蓝点与错误红点聚合。 */
function tabForSubpath(sub: Path): ConvTab | null {
  if (!sub.length) return "general";
  const head = String(sub[0]);
  if (head === "enabled") return null;
  if (
    head === "keywords" ||
    head === "persona_file" ||
    head === "knowledge_files" ||
    head === "model" ||
    head === "fallback_models"
  ) {
    return "general";
  }
  if (head === "policy") {
    const second = sub.length > 1 ? String(sub[1]) : "";
    if (second === "allow_at_all" || second === "cross_private" || second === "cross_groups") {
      return "general";
    }
    return "permissions";
  }
  if (head === "context" || head === "subagent") {
    return "context";
  }
  return "general";
}

/* ---------- 故障转移链路实时健康判定 ---------- */

interface ChainNodeHealth {
  tone: Tone;
  tag: string;
  detail: string;
}

function evaluateNodeHealth(
  health: ProvidersHealth | undefined,
  provider: string,
  model: string,
  providersConfig: ObjectValue,
): ChainNodeHealth {
  const trimmedProv = provider.trim();
  const trimmedModel = model.trim();
  if (!trimmedProv || !trimmedModel) {
    return { tone: "neutral", tag: "", detail: "尚未选择完整模型" };
  }
  if (!Object.hasOwn(providersConfig, trimmedProv)) {
    return {
      tone: "danger",
      tag: "服务商缺失",
      detail: `服务商「${trimmedProv}」不存在，请重新选择`,
    };
  }
  const modelHealth = health?.models?.find(
    (entry) => entry.provider === trimmedProv && entry.model === trimmedModel,
  );
  if (modelHealth && (modelHealth.state === "open" || modelHealth.cooldown_remaining > 0)) {
    const cd =
      modelHealth.cooldown_remaining > 0
        ? formatDuration(modelHealth.cooldown_remaining, { compact: true })
        : "";
    const reasonText = circuitReason(modelHealth.reason);
    const isOpen = modelHealth.state === "open";
    return {
      tone: isOpen ? "danger" : "warning",
      tag: isOpen ? (cd ? `熔断 ${cd}` : "熔断") : `冷却 ${cd}`,
      detail: [
        `${trimmedProv} / ${trimmedModel}`,
        isOpen ? "熔断中" : "冷却中",
        reasonText ? `原因：${reasonText}` : "",
        cd ? `剩余 ${cd}` : "",
        modelHealth.consecutive_failures > 0
          ? `连续失败 ${modelHealth.consecutive_failures} 次`
          : "",
      ]
        .filter(Boolean)
        .join(" · "),
    };
  }
  const endpointHealth = health?.endpoints?.[trimmedProv];
  if (endpointHealth && endpointHealth.cooldown_remaining > 0) {
    const cd = formatDuration(endpointHealth.cooldown_remaining, { compact: true });
    return {
      tone: "warning",
      tag: `渠道冷却 ${cd}`,
      detail: `${trimmedProv} / ${trimmedModel} · 服务商渠道冷却中（剩余 ${cd}）`,
    };
  }
  return {
    tone: "success",
    tag: "",
    detail: `${trimmedProv} / ${trimmedModel} · 运行正常`,
  };
}

interface ChainNodeItem {
  key: string;
  role: string;
  provider: string;
  model: string;
  effort: string;
  budget: number;
}

/** 可视化故障转移链路图（主模型 → 备1 → 备2），接入 providers_health 实时色点。 */
function ModelFailoverChain({
  nodes,
  health,
  providersConfig,
  canAddFallback,
  onAddFallback,
}: {
  nodes: ChainNodeItem[];
  health: ProvidersHealth | undefined;
  providersConfig: ObjectValue;
  canAddFallback: boolean;
  onAddFallback: () => void;
}) {
  if (!nodes.length) return null;
  const hasFallbacks = nodes.length > 1;
  return (
    <div className="failover-chain" role="region" aria-label="模型故障转移链路">
      <div className="failover-chain-track">
        {nodes.map((node, index) => {
          const status = evaluateNodeHealth(health, node.provider, node.model, providersConfig);
          const display = shortModel(node.model) || (node.provider ? "未选模型" : "未配置");
          const tipContent = (
            <span className="conv-tip-stack">
              <span>{status.detail}</span>
              {(node.effort || node.budget > 0) && (
                <span className="conv-tip-meta">
                  {[
                    node.effort ? `思考 ${node.effort}` : "",
                    node.budget > 0 ? `预算 ${formatCompactTokens(node.budget)}` : "",
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </span>
              )}
            </span>
          );
          return (
            <span className="failover-step" key={node.key}>
              {index > 0 && (
                <ArrowRight size={13} className="failover-arrow" aria-hidden="true" />
              )}
              <Tooltip content={tipContent} side="top">
                <span
                  className={
                    "failover-node tone-" +
                    status.tone +
                    (index === 0 ? " is-primary" : "")
                  }
                >
                  <StatusDot tone={status.tone} />
                  <span className="failover-role">{node.role}</span>
                  <span className="failover-name mono truncate">{display}</span>
                  {status.tag && <span className="failover-tag num">{status.tag}</span>}
                </span>
              </Tooltip>
            </span>
          );
        })}
        {!hasFallbacks && canAddFallback && (
          <span className="failover-step">
            <ArrowRight size={13} className="failover-arrow" aria-hidden="true" />
            <button type="button" className="failover-add-pill" onClick={onAddFallback}>
              <Plus size={12} aria-hidden="true" />
              添加备用
            </button>
          </span>
        )}
      </div>
    </div>
  );
}

/* ---------- 紧凑整合卡：主模型 + 备用回落链 ---------- */

function ModelAndFallbackCard({
  sectionDef,
  modelBase,
  fallbackBase,
  title,
  tooltip,
  helpFor,
  health,
  isSubagent = false,
  topNotice,
  showFallbackArea = true,
}: {
  sectionDef: SectionDef;
  modelBase: Path;
  fallbackBase: Path;
  title: string;
  tooltip: string;
  helpFor?: Record<string, React.ReactNode>;
  health: ProvidersHealth | undefined;
  isSubagent?: boolean;
  topNotice?: React.ReactNode;
  showFallbackArea?: boolean;
}) {
  const state = useConfig();
  const providersConfig = object(state.draft.providers);
  const providerNames = Object.keys(providersConfig);

  const primary = object(getAt(state.draft, modelBase));
  const primaryProvider = typeof primary.provider === "string" ? primary.provider : "";
  const primaryName = typeof primary.name === "string" ? primary.name : "";
  const primaryEffort =
    typeof primary.reasoning_effort === "string" ? primary.reasoning_effort : "";
  const primaryBudget =
    typeof primary.max_context_tokens === "number" ? primary.max_context_tokens : 0;

  const rawFallbacks = getAt(state.draft, fallbackBase);
  const items = Array.isArray(rawFallbacks) ? rawFallbacks.map((item) => object(item)) : [];

  const rowIdsRef = useRef<string[]>([]);
  const nextIdRef = useRef(1);
  if (rowIdsRef.current.length !== items.length) {
    while (rowIdsRef.current.length < items.length) {
      rowIdsRef.current.push("fb-" + nextIdRef.current++);
    }
    if (rowIdsRef.current.length > items.length) {
      rowIdsRef.current.length = items.length;
    }
  }

  const cardDirty = state.changed.some(
    (path) => pathOverlaps(path, modelBase) || pathOverlaps(path, fallbackBase),
  );
  const cardIssues = state.issues.filter(
    (issue) => pathMatches(issue.path, modelBase) || pathMatches(issue.path, fallbackBase),
  );
  const fallbackDirty = state.changed.some((path) => pathOverlaps(path, fallbackBase));
  const fallbackIssueCount = state.issues.filter((issue) =>
    pathMatches(issue.path, fallbackBase),
  ).length;

  const updateList = (next: ObjectValue[]) => change(fallbackBase, next);
  const addItem = () => {
    const firstProvider = primaryProvider || providerNames[0] || "";
    rowIdsRef.current.push("fb-" + nextIdRef.current++);
    updateList([...items, { ...defaultModelChoice(), provider: firstProvider }]);
  };
  const removeItem = (idx: number) => {
    rowIdsRef.current.splice(idx, 1);
    updateList(items.filter((_, i) => i !== idx));
  };
  const moveItem = (idx: number, delta: number) => {
    const target = idx + delta;
    if (target < 0 || target >= items.length) return;
    const [movedId] = rowIdsRef.current.splice(idx, 1);
    rowIdsRef.current.splice(target, 0, movedId);
    const copy = [...items];
    const [picked] = copy.splice(idx, 1);
    copy.splice(target, 0, picked);
    updateList(copy);
  };
  const patchItem = (idx: number, patch: Record<string, Json>) => {
    const copy = items.map((item, i) => (i === idx ? { ...item, ...patch } : item));
    updateList(copy);
  };
  const issueFor = (idx: number, key: string) =>
    state.issues.find((issue) => pathMatches(issue.path, [...fallbackBase, idx, key]))?.message;

  const chainNodes: ChainNodeItem[] = [];
  const showChain = !isSubagent || Boolean(primaryProvider) || items.length > 0;
  if (showChain) {
    chainNodes.push({
      key: "primary",
      role: "主",
      provider: primaryProvider,
      model: primaryName,
      effort: primaryEffort,
      budget: primaryBudget,
    });
    items.forEach((item, idx) => {
      chainNodes.push({
        key: rowIdsRef.current[idx] ?? `fb-${idx}`,
        role: `备 ${idx + 1}`,
        provider: typeof item.provider === "string" ? item.provider : "",
        model: typeof item.name === "string" ? item.name : "",
        effort: typeof item.reasoning_effort === "string" ? item.reasoning_effort : "",
        budget: typeof item.max_context_tokens === "number" ? item.max_context_tokens : 0,
      });
    });
  }

  const canAddFallback = providerNames.length > 0 && (!isSubagent || Boolean(primaryProvider));

  return (
    <section className="card form-section" id={"section-" + sectionDef.id}>
      <SectionHeader
        title={
          <span className="conv-card-title">
            <span>{title}</span>
            {cardDirty && (
              <span className="field-dirty" title="此区块有未保存修改">
                <span className="sr-only">尚未保存</span>
              </span>
            )}
            {cardIssues.length > 0 && (
              <Badge tone="danger">{cardIssues.length} 处待修正</Badge>
            )}
          </span>
        }
        tooltip={tooltip}
      />

      {topNotice && <div className="conv-card-notice">{topNotice}</div>}

      {showChain && (
        <div className="section-visual conv-chain-visual">
          <ModelFailoverChain
            nodes={chainNodes}
            health={health}
            providersConfig={providersConfig}
            canAddFallback={canAddFallback}
            onAddFallback={addItem}
          />
        </div>
      )}

      <div className="form-grid">
        {sectionDef.fields.map((field) => (
          <ConfigField
            key={field.key}
            def={field}
            base={modelBase}
            help={helpFor?.[field.key]}
          />
        ))}
      </div>

      {showFallbackArea && (
        <div className="fallback-section" id={"section-" + fallbackBase.map(String).join("-")}>
          <div className="fallback-section-head">
            <div className="fallback-section-title">
              <h3>备用回落链</h3>
              {items.length > 0 && <Badge tone="neutral">{items.length}</Badge>}
              {fallbackDirty && (
                <span className="field-dirty" title="备用回落链有未保存修改">
                  <span className="sr-only">尚未保存</span>
                </span>
              )}
              {fallbackIssueCount > 0 && (
                <Badge tone="danger">{fallbackIssueCount} 处待修正</Badge>
              )}
              {!items.length && <span className="muted small">未配置</span>}
            </div>
            <Button
              size="sm"
              variant="secondary"
              icon={Plus}
              disabled={!canAddFallback}
              onClick={addItem}
            >
              添加备用
            </Button>
          </div>

          {items.length > 0 && (
            <div className="fallback-list">
              {items.map((item, idx) => {
                const prov = typeof item.provider === "string" ? item.provider : "";
                const name = typeof item.name === "string" ? item.name : "";
                const effort = typeof item.reasoning_effort === "string" ? item.reasoning_effort : "";
                const provErr = issueFor(idx, "provider");
                const nameErr = issueFor(idx, "name");
                const effortErr = issueFor(idx, "reasoning_effort");
                const ctxErr = issueFor(idx, "max_context_tokens");
                const rowDirty = state.changed.some((path) =>
                  pathOverlaps(path, [...fallbackBase, idx]),
                );
                const nodeHealth = evaluateNodeHealth(health, prov, name, providersConfig);
                return (
                  <div
                    key={rowIdsRef.current[idx] ?? idx}
                    className={
                      "fallback-row" +
                      (provErr || nameErr || effortErr || ctxErr ? " is-invalid" : "")
                    }
                  >
                    <div className="fallback-row-head">
                      <span className="fallback-rank num">备 {idx + 1}</span>
                      <Tooltip content={nodeHealth.detail} side="top">
                        <span className="fallback-health">
                          <StatusDot tone={nodeHealth.tone} />
                          {nodeHealth.tag && (
                            <Badge tone={nodeHealth.tone}>{nodeHealth.tag}</Badge>
                          )}
                        </span>
                      </Tooltip>
                      {prov && !name.trim() && <Badge tone="warning">未选模型</Badge>}
                      {rowDirty && (
                        <span className="field-dirty" title="尚未保存">
                          <span className="sr-only">尚未保存</span>
                        </span>
                      )}
                      <span className="grow" />
                      <div className="fallback-row-actions">
                        <IconButton
                          size="sm"
                          icon={ArrowUp}
                          label="上移顺位"
                          disabled={idx === 0}
                          onClick={() => moveItem(idx, -1)}
                        />
                        <IconButton
                          size="sm"
                          icon={ArrowDown}
                          label="下移顺位"
                          disabled={idx === items.length - 1}
                          onClick={() => moveItem(idx, 1)}
                        />
                        <IconButton
                          size="sm"
                          icon={X}
                          tone="danger"
                          label="移除备用模型"
                          onClick={() => removeItem(idx)}
                        />
                      </div>
                    </div>

                    <div className="fallback-row-grid">
                      <div className="fallback-cell">
                        <label
                          className="fallback-label"
                          htmlFor={fieldId([...fallbackBase, idx, "provider"])}
                        >
                          服务商
                        </label>
                        <ProviderSelect
                          id={fieldId([...fallbackBase, idx, "provider"])}
                          def={fallbackProviderDef}
                          value={prov}
                          invalid={!!provErr}
                          onChange={(val) => {
                            const nextProv = typeof val === "string" ? val : "";
                            if (nextProv !== prov) {
                              patchItem(idx, { provider: nextProv, name: "" });
                            }
                          }}
                        />
                        {provErr && <p className="field-error">{provErr}</p>}
                      </div>

                      <div className="fallback-cell">
                        <label
                          className="fallback-label"
                          htmlFor={fieldId([...fallbackBase, idx, "name"])}
                        >
                          模型名称
                        </label>
                        <ModelPicker
                          id={fieldId([...fallbackBase, idx, "name"])}
                          providerId={prov}
                          value={name}
                          invalid={!!nameErr}
                          onChange={(val) =>
                            patchItem(idx, { name: typeof val === "string" ? val : "" })
                          }
                        />
                        {nameErr && <p className="field-error">{nameErr}</p>}
                      </div>

                      <div className="fallback-cell fallback-cell-effort">
                        <label
                          className="fallback-label"
                          htmlFor={fieldId([...fallbackBase, idx, "reasoning_effort"])}
                        >
                          思考等级
                        </label>
                        <ReasoningEffortControl
                          id={fieldId([...fallbackBase, idx, "reasoning_effort"])}
                          value={effort}
                          invalid={!!effortErr}
                          onChange={(val) => patchItem(idx, { reasoning_effort: val || null })}
                        />
                        {effortErr && <p className="field-error">{effortErr}</p>}
                      </div>

                      <div className="fallback-cell">
                        <label
                          className="fallback-label"
                          htmlFor={fieldId([...fallbackBase, idx, "max_context_tokens"])}
                        >
                          上下文预算
                        </label>
                        <TokenInput
                          id={fieldId([...fallbackBase, idx, "max_context_tokens"])}
                          value={item.max_context_tokens}
                          unit="token"
                          presets={fallbackTokenPresets}
                          invalid={!!ctxErr}
                          onChange={(val) => patchItem(idx, { max_context_tokens: val })}
                        />
                        {ctxErr && <p className="field-error">{ctxErr}</p>}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}
    </section>
  );
}

/* ---------- 带「撤销」按钮的专属操作通知条 ---------- */

function UndoToastOverlay({
  item,
  onDismiss,
}: {
  item: UndoToastState | null;
  onDismiss: () => void;
}) {
  const ui = useUi();
  const [undoing, setUndoing] = useState(false);
  const [closing, setClosing] = useState(false);
  const lastRef = useRef<UndoToastState | null>(null);
  if (item) lastRef.current = item;

  useEffect(() => {
    if (!item) {
      if (!lastRef.current) return;
      if (prefersReducedMotion()) {
        lastRef.current = null;
        setClosing(false);
        return;
      }
      setClosing(true);
      const timer = setTimeout(() => {
        lastRef.current = null;
        setClosing(false);
      }, 120);
      return () => clearTimeout(timer);
    }
    setClosing(false);
    setUndoing(false);
    const timer = setTimeout(onDismiss, 8000);
    return () => clearTimeout(timer);
  }, [item, onDismiss]);

  const shown = item ?? (closing ? lastRef.current : null);
  if (!shown || typeof document === "undefined") return null;

  const Icon = shown.tone === "success" ? CircleCheck : Info;
  const bottomOffset = 16 + ui.toasts.length * 56;

  const handleUndo = async () => {
    if (undoing) return;
    setUndoing(true);
    const restoreRoute = shown.restoreRoute;
    const ok = await undoLastSave();
    setUndoing(false);
    onDismiss();
    if (ok) {
      if (restoreRoute) void navigate(restoreRoute, { replace: true });
      toast("已撤销刚才的更改", "success");
    } else {
      toast("当前无法撤销", "danger");
    }
  };

  return createPortal(
    <div
      className="conv-undo-toasts"
      style={{ bottom: `${bottomOffset}px` }}
      aria-live="polite"
    >
      <div
        className={"toast toast-" + shown.tone + (closing ? " is-closing" : "")}
        role="status"
      >
        <Icon size={16} aria-hidden="true" />
        <span className="grow">{shown.message}</span>
        <Button
          size="sm"
          variant="ghost"
          icon={Undo2}
          loading={undoing}
          disabled={closing}
          className="conv-undo-btn"
          onClick={() => void handleUndo()}
        >
          撤销
        </Button>
        <IconButton
          icon={X}
          size="sm"
          label="关闭通知"
          disabled={closing || undoing}
          onClick={onDismiss}
        />
      </div>
    </div>,
    document.body,
  );
}

/* ---------- 弹窗：添加群（安全默认停用 + 模板摘要 + NapCat 批量多选） ---------- */

function AddGroupDialog({
  open,
  onClose,
  onUndoToast,
  tools,
  catalog,
}: {
  open: boolean;
  onClose: () => void;
  onUndoToast: (message: string, tone?: "success" | "neutral", restoreRoute?: string) => void;
  tools: readonly Tool[];
  catalog: Map<string, Tool>;
}) {
  const state = useConfig();
  const groups = useGroupNames();
  const directory = useResource(groupsResource, open ? 60_000 : 0);
  const [input, setInput] = useState("");
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());
  const [enable, setEnable] = useState(false);
  const [loading, setLoading] = useState(false);
  const [templateSource, setTemplateSource] = useState("");

  const sources = conversationRefs(state.draft, groups);
  const readySources = sources.filter((ref) =>
    hasSessionModel(state.draft, object(getAt(state.draft, ref.base))),
  );

  useEffect(() => {
    if (open) {
      setInput("");
      setSelectedIds(new Set());
      // 安全默认：新群添加后先保持停用，方便检查模型与权限后再上线。
      setEnable(false);
      const preferred = readySources[0] ?? sources[0];
      setTemplateSource(preferred ? refKey(preferred) : "");
    }
  }, [open]);

  const configured = object(state.draft.groups);
  const online = Boolean(directory.data?.available);
  const trimmed = input.trim();
  const text = trimmed.toLowerCase();

  const candidates = useMemo(
    () =>
      (directory.data?.groups ?? []).filter(
        (group) =>
          !Object.hasOwn(configured, group.group_id) &&
          (!text || (group.group_name + " " + group.group_id).toLowerCase().includes(text)),
      ),
    [directory.data?.groups, configured, text],
  );

  const candidateIds = useMemo(
    () => new Set((directory.data?.groups ?? []).map((g) => g.group_id)),
    [directory.data?.groups],
  );

  // 离线模式或顶部手输多个群号（支持逗号/空格/换行分隔）。
  const parsedManual = useMemo(() => {
    if (!trimmed) return { valid: [] as string[], invalid: "", duplicate: "" };
    const tokens = trimmed.split(/[\s,，;；]+/).filter(Boolean);
    const valid: string[] = [];
    let invalid = "";
    let duplicate = "";
    for (const token of tokens) {
      if (!groupIdPattern.test(token)) {
        if (!invalid) invalid = token;
      } else if (Object.hasOwn(configured, token)) {
        if (!duplicate) duplicate = token;
      } else if (!valid.includes(token)) {
        valid.push(token);
      }
    }
    return { valid, invalid, duplicate };
  }, [trimmed, configured]);

  const singleManualCandidate =
    groupIdPattern.test(trimmed) && !Object.hasOwn(configured, trimmed) ? trimmed : "";
  const inputError = !online
    ? parsedManual.invalid
      ? `群号「${parsedManual.invalid}」格式有误，应为 5 到 15 位数字`
      : parsedManual.duplicate && !parsedManual.valid.length
        ? `群 ${parsedManual.duplicate} 已在列表中`
        : ""
    : trimmed && Object.hasOwn(configured, trimmed)
      ? `群 ${trimmed} 已在列表中`
      : "";

  const toggleId = (groupId: string, checked?: boolean) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      const on = checked ?? !next.has(groupId);
      if (on) next.add(groupId);
      else next.delete(groupId);
      return next;
    });
  };

  const toggleVisible = () => {
    const visibleIds = candidates.slice(0, 100).map((g) => g.group_id);
    const allChecked = visibleIds.length > 0 && visibleIds.every((gid) => selectedIds.has(gid));
    setSelectedIds((prev) => {
      const next = new Set(prev);
      for (const gid of visibleIds) {
        if (allChecked) next.delete(gid);
        else next.add(gid);
      }
      return next;
    });
  };

  // 手动加入但不在 NapCat 列表里的群号芯片
  const manualChips = [...selectedIds].filter((gid) => !candidateIds.has(gid));

  // 最终待添加的群号列表
  const pendingIds = useMemo(() => {
    const ids = new Set(selectedIds);
    if (!online) {
      for (const gid of parsedManual.valid) ids.add(gid);
    } else if (
      singleManualCandidate &&
      !ids.has(singleManualCandidate) &&
      (!candidates.length || !selectedIds.size)
    ) {
      ids.add(singleManualCandidate);
    }
    return [...ids];
  }, [selectedIds, online, parsedManual.valid, singleManualCandidate, candidates.length]);

  const templateRef = sources.find((ref) => refKey(ref) === templateSource);
  const templateSummary = useMemo(() => {
    if (!templateRef) return null;
    const conv = object(getAt(state.draft, templateRef.base));
    const mName = shortModel(modelName(state.draft, templateRef.base));
    const fb = fallbackCount(conv);
    const stats = countAllowedTools(state.draft, conv, templateRef.kind, tools, catalog);
    return { model: mName || "未选模型", fallbacks: fb, allowed: stats.allowed, total: stats.total };
  }, [templateRef, state.draft, tools, catalog]);

  const submit = (overrideIds?: string[]) => {
    const ids = (overrideIds ?? pendingIds).filter(
      (gid) => groupIdPattern.test(gid) && !Object.hasOwn(configured, gid),
    );
    if (!ids.length) return;
    const entries: [Path, Json][] = [];
    for (const gid of ids) {
      const base: Path = ["groups", gid];
      entries.push([base, { ...defaultConversation(), enabled: enable }]);
      if (templateRef) {
        entries.push(
          ...conversationChanges(
            object(getAt(state.draft, templateRef.base)),
            templateRef.base,
            [base],
            allCopyParts(),
          ),
        );
      }
    }
    changeMany(entries);
    onClose();
    void navigate(conversationRoute("group", ids[0]));
    onUndoToast(
      ids.length > 1
        ? `已添加 ${ids.length} 个群${enable ? "（已启用）" : "（待启用）"}`
        : `已添加群 ${ids[0]}${enable ? "，已启用" : "，当前未启用"}`,
      "success",
    );
  };

  const visibleSlice = candidates.slice(0, 100);
  const allVisibleSelected =
    visibleSlice.length > 0 && visibleSlice.every((group) => selectedIds.has(group.group_id));

  return (
    <Dialog
      open={open}
      title="添加群"
      description={
        online
          ? "勾选要接入的群（支持批量），或直接在顶部输入群号。"
          : "输入 5–15 位群号添加（多个群号可用逗号或空格分隔）。"
      }
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>取消</Button>
          <Button
            variant="primary"
            disabled={!pendingIds.length || (!!inputError && !selectedIds.size)}
            onClick={() => submit()}
          >
            {pendingIds.length > 1 ? `批量添加 ${pendingIds.length} 个群` : "添加群"}
          </Button>
        </>
      }
    >
      <div className="stack">
        {/* 顶部复合输入 / 搜索 + NapCat 在线多选目录前置 */}
        <section className="picker">
          <div className="picker-head">
            <span className="field-label grow">
              {online ? "选择或输入群号" : "群号"}
              {selectedIds.size > 0 && (
                <span className="conv-selected-count num">已选 {selectedIds.size}</span>
              )}
            </span>
            {online && visibleSlice.length > 0 && (
              <Button size="sm" variant="ghost" onClick={toggleVisible}>
                {allVisibleSelected ? "取消全选" : "全选当前"}
              </Button>
            )}
            {selectedIds.size > 0 && (
              <Button size="sm" variant="ghost" onClick={() => setSelectedIds(new Set())}>
                清空
              </Button>
            )}
            <Button
              size="sm"
              variant="ghost"
              icon={RefreshCw}
              loading={loading}
              onClick={async () => {
                setLoading(true);
                await reloadGroups();
                setLoading(false);
              }}
            >
              刷新
            </Button>
          </div>

          <div className="conv-add-input-row">
            <input
              className="input mono"
              value={input}
              placeholder={
                online
                  ? "按群名/群号筛选，或直接输入群号后回车加入"
                  : "例如 123456789（支持逗号或空格分隔多个）"
              }
              aria-label="筛选或输入群号"
              aria-invalid={!!inputError || undefined}
              autoComplete="off"
              onChange={(event) => setInput(event.target.value)}
              onKeyDown={(event) => {
                if (event.key !== "Enter") return;
                event.preventDefault();
                if (online && singleManualCandidate) {
                  toggleId(singleManualCandidate, true);
                  setInput("");
                } else if (!online && pendingIds.length && !inputError) {
                  submit();
                }
              }}
            />
            {online && singleManualCandidate && !selectedIds.has(singleManualCandidate) && (
              <Button
                size="sm"
                icon={Plus}
                onClick={() => {
                  toggleId(singleManualCandidate, true);
                  setInput("");
                }}
              >
                加入 {singleManualCandidate}
              </Button>
            )}
          </div>
          {inputError && <span className="field-error">{inputError}</span>}

          {manualChips.length > 0 && (
            <div className="conv-manual-chips">
              {manualChips.map((gid) => (
                <span className="tag" key={gid}>
                  <span className="tag-text mono">{gid}</span>
                  <button
                    type="button"
                    aria-label={"移除群号 " + gid}
                    onClick={() => toggleId(gid, false)}
                  >
                    <X size={12} aria-hidden="true" />
                  </button>
                </span>
              ))}
            </div>
          )}

          {online ? (
            <ul className="picker-list">
              {visibleSlice.length ? (
                visibleSlice.map((group) => {
                  const checked = selectedIds.has(group.group_id);
                  return (
                    <li key={group.group_id}>
                      <label className={"picker-item picker-group-check" + (checked ? " selected" : "")}>
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={(event) => toggleId(group.group_id, event.target.checked)}
                        />
                        <QQAvatar
                          kind="group"
                          id={group.group_id}
                          name={group.group_name || group.group_id}
                          size="sm"
                        />
                        <span className="picker-group-info">
                          <span className="truncate">{group.group_name || "未命名群"}</span>
                          <span className="muted mono tiny">{group.group_id}</span>
                        </span>
                        {group.member_count !== null && (
                          <span className="muted tiny num">
                            {formatNumber(group.member_count)} 人
                          </span>
                        )}
                      </label>
                    </li>
                  );
                })
              ) : (
                <li className="muted small picker-empty">
                  {text
                    ? singleManualCandidate
                      ? "列表中没有这个群，点击右侧按钮或回车即可直接添加"
                      : "没有匹配的群"
                    : "机器人已加入的群都已在配置列表中"}
                </li>
              )}
            </ul>
          ) : (
            <p className="muted small">
              {directory.data?.reason || directory.error || "正在读取群列表…"}
              {directory.data && !directory.data.available && "，可直接输入群号添加。"}
            </p>
          )}
        </section>

        {/* 复制模板与摘要胶囊 */}
        <div className="field-stacked">
          <span className="field-label">初始配置模板</span>
          <Combobox
            label="初始配置模板"
            value={templateSource}
            onChange={setTemplateSource}
            options={[
              { value: "", label: "不复制，使用默认初始配置" },
              ...sources.map((ref) => {
                const conv = object(getAt(state.draft, ref.base));
                const stats = countAllowedTools(state.draft, conv, ref.kind, tools, catalog);
                return {
                  value: refKey(ref),
                  label: "复制自 " + ref.label,
                  description: `${shortModel(modelName(state.draft, ref.base)) || "未选模型"} · 开放 ${stats.allowed} 个工具`,
                };
              }),
            ]}
          />
          {templateSummary && (
            <div className="conv-template-summary">
              <MetricChip
                icon={<Cpu size={12} />}
                value={
                  templateSummary.fallbacks > 0
                    ? `${templateSummary.model} +${templateSummary.fallbacks}`
                    : templateSummary.model
                }
                tone="neutral"
                title="模板会话的主模型与备用数量"
              />
              <MetricChip
                icon={<Wrench size={12} />}
                value={`开放 ${templateSummary.allowed}/${templateSummary.total} 工具`}
                tone={templateSummary.allowed > 0 ? "accent" : "neutral"}
                title="模板会话中策略开放的工具数"
              />
            </div>
          )}
        </div>

        {/* 安全默认停用开关 */}
        <label className="check-row conv-add-enable">
          <input
            type="checkbox"
            checked={enable}
            onChange={(event) => setEnable(event.target.checked)}
          />
          <span>
            <span>添加后立即启用</span>
            <span className="muted tiny"> · 默认停用，建议先核对模型与权限</span>
          </span>
        </label>
      </div>
    </Dialog>
  );
}

/* ---------- 模块勾选卡片（紧凑 2 列、不折行） ---------- */

function ConversationPartsPicker({
  value,
  onChange,
}: {
  value: string[];
  onChange: (next: string[]) => void;
}) {
  const allChecked = value.length === conversationCopyParts.length;
  return (
    <fieldset className="conv-parts">
      <legend className="row">
        <span className="field-label grow">包含的配置模块</span>
        <Button
          size="sm"
          variant="ghost"
          onClick={() => onChange(allChecked ? [] : allCopyParts())}
        >
          {allChecked ? "取消全选" : "全选"}
        </Button>
      </legend>
      <div className="conv-part-grid">
        {conversationCopyParts.map((part) => {
          const checked = value.includes(part.id);
          return (
            <label
              className={"conv-part-card" + (checked ? " is-checked" : "")}
              key={part.id}
            >
              <input
                type="checkbox"
                checked={checked}
                onChange={(event) =>
                  onChange(
                    event.target.checked
                      ? [...value, part.id]
                      : value.filter((item) => item !== part.id),
                  )
                }
              />
              <span className="conv-part-text">
                <span className="conv-part-title truncate">{part.label}</span>
                <span className="conv-part-desc truncate">{part.description}</span>
              </span>
            </label>
          );
        })}
      </div>
    </fieldset>
  );
}

/** 把当前会话所选模块的配置一次应用到多个会话。 */
function ApplyConversationDialog({
  open,
  onClose,
  source,
  onUndoToast,
  tools,
  catalog,
}: {
  open: boolean;
  onClose: () => void;
  source: ConversationRef;
  onUndoToast: (message: string, tone?: "success" | "neutral") => void;
  tools: readonly Tool[];
  catalog: Map<string, Tool>;
}) {
  const state = useConfig();
  const groups = useGroupNames();
  const [parts, setParts] = useState<string[]>(allCopyParts);
  const [targets, setTargets] = useState<Set<string>>(() => new Set());
  const [query, setQuery] = useState("");
  useEffect(() => {
    if (open) {
      setParts(allCopyParts());
      setTargets(new Set());
      setQuery("");
    }
  }, [open]);

  const refs = conversationRefs(state.draft, groups).filter(
    (ref) => refKey(ref) !== refKey(source),
  );
  const text = query.trim().toLowerCase();
  const visible = refs.filter(
    (ref) => !text || (ref.label + " " + ref.id).toLowerCase().includes(text),
  );
  const allSelected = visible.length > 0 && visible.every((ref) => targets.has(refKey(ref)));
  const toggle = (keys: string[], on: boolean) => {
    const next = new Set(targets);
    for (const key of keys) {
      if (on) next.add(key);
      else next.delete(key);
    }
    setTargets(next);
  };
  const apply = () => {
    const chosen = refs.filter((ref) => targets.has(refKey(ref)));
    changeMany(
      conversationChanges(
        object(getAt(state.draft, source.base)),
        source.base,
        chosen.map((ref) => ref.base),
        parts,
      ),
    );
    onClose();
    onUndoToast(`已将「${source.label}」的 ${parts.length} 项模块应用到 ${chosen.length} 个会话`, "success");
  };

  return (
    <Dialog
      open={open}
      title="应用到其他会话"
      description={`将「${source.label}」勾选的模块覆写到选中的目标会话。`}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>取消</Button>
          <Button variant="primary" disabled={!targets.size || !parts.length} onClick={apply}>
            {targets.size ? "应用到 " + targets.size + " 个会话" : "应用"}
          </Button>
        </>
      }
    >
      <div className="stack">
        <ConversationPartsPicker value={parts} onChange={setParts} />
        <section className="picker">
          <div className="picker-head">
            <span className="field-label grow">目标会话</span>
            <Button
              size="sm"
              variant="ghost"
              disabled={!visible.length}
              onClick={() => toggle(visible.map(refKey), !allSelected)}
            >
              {allSelected ? "取消全选" : "全选"}
            </Button>
          </div>
          {refs.length > 6 && (
            <SearchInput
              value={query}
              onChange={setQuery}
              placeholder="按群名或群号筛选"
              label="筛选会话"
              pageSearch={false}
            />
          )}
          <ul className="picker-list">
            {visible.length ? (
              visible.map((ref) => {
                const conv = object(getAt(state.draft, ref.base));
                const mShort = shortModel(modelName(state.draft, ref.base)) || "未选模型";
                const stats = countAllowedTools(state.draft, conv, ref.kind, tools, catalog);
                const checked = targets.has(refKey(ref));
                return (
                  <li key={refKey(ref)}>
                    <label className={"picker-item picker-check" + (checked ? " selected" : "")}>
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={(event) => toggle([refKey(ref)], event.target.checked)}
                      />
                      <span className="conv-target-label truncate">
                        <span>{ref.label}</span>
                        {conv.enabled !== true && <span className="muted tiny">（未启用）</span>}
                      </span>
                      <span className="conv-target-meta muted tiny">
                        <span className="mono truncate">{mShort}</span>
                        <span>·</span>
                        <span className="num">{stats.allowed} 工具</span>
                      </span>
                    </label>
                  </li>
                );
              })
            ) : (
              <li className="muted small picker-empty">
                {text ? "没有匹配的会话" : "没有其他会话"}
              </li>
            )}
          </ul>
        </section>
      </div>
    </Dialog>
  );
}

/** 从其他会话复制所选模块的配置到当前会话。 */
function CopyConversationDialog({
  open,
  onClose,
  target,
  onUndoToast,
  tools,
  catalog,
}: {
  open: boolean;
  onClose: () => void;
  target: ConversationRef;
  onUndoToast: (message: string, tone?: "success" | "neutral") => void;
  tools: readonly Tool[];
  catalog: Map<string, Tool>;
}) {
  const state = useConfig();
  const groups = useGroupNames();
  const [source, setSource] = useState("");
  const [parts, setParts] = useState<string[]>(allCopyParts);
  useEffect(() => {
    if (open) {
      setSource("");
      setParts(allCopyParts());
    }
  }, [open]);

  const refs = conversationRefs(state.draft, groups).filter(
    (ref) => refKey(ref) !== refKey(target),
  );
  const chosen = refs.find((ref) => refKey(ref) === source);
  const chosenSummary = useMemo(() => {
    if (!chosen) return null;
    const conv = object(getAt(state.draft, chosen.base));
    const stats = countAllowedTools(state.draft, conv, chosen.kind, tools, catalog);
    return {
      model: shortModel(modelName(state.draft, chosen.base)) || "未选模型",
      fallbacks: fallbackCount(conv),
      allowed: stats.allowed,
      total: stats.total,
    };
  }, [chosen, state.draft, tools, catalog]);

  return (
    <Dialog
      open={open}
      title="从其他会话复制"
      description={`用所选会话的模块配置替换「${target.label}」对应设置。`}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>取消</Button>
          <Button
            variant="primary"
            disabled={!chosen || !parts.length}
            onClick={() => {
              if (!chosen) return;
              changeMany(
                conversationChanges(
                  object(getAt(state.draft, chosen.base)),
                  chosen.base,
                  [target.base],
                  parts,
                ),
              );
              onClose();
              onUndoToast(`已从「${chosen.label}」复制 ${parts.length} 项模块`, "success");
            }}
          >
            复制并替换
          </Button>
        </>
      }
    >
      <div className="stack">
        <div className="field-stacked">
          <span className="field-label">复制来源</span>
          <Combobox
            label="复制来源"
            value={source}
            placeholder="选择会话"
            options={refs.map((ref) => {
              const conv = object(getAt(state.draft, ref.base));
              const stats = countAllowedTools(state.draft, conv, ref.kind, tools, catalog);
              const fb = fallbackCount(conv);
              const mShort = shortModel(modelName(state.draft, ref.base)) || "未选模型";
              return {
                value: refKey(ref),
                label: ref.label,
                description: `${mShort}${fb > 0 ? ` +${fb}` : ""} · 开放 ${stats.allowed} 个工具`,
              };
            })}
            onChange={setSource}
          />
          {chosenSummary && (
            <div className="conv-template-summary">
              <MetricChip
                icon={<Cpu size={12} />}
                value={
                  chosenSummary.fallbacks > 0
                    ? `${chosenSummary.model} +${chosenSummary.fallbacks}`
                    : chosenSummary.model
                }
                tone="neutral"
              />
              <MetricChip
                icon={<Wrench size={12} />}
                value={`开放 ${chosenSummary.allowed}/${chosenSummary.total} 工具`}
                tone="accent"
              />
            </div>
          )}
        </div>
        <ConversationPartsPicker value={parts} onChange={setParts} />
      </div>
    </Dialog>
  );
}

/* ---------- 左侧群与私聊列表 ---------- */

function conversationStatus(config: ObjectValue, conversation: ObjectValue) {
  if (conversation.enabled !== true) return { tone: "neutral", label: "未启用" } as const;
  if (!hasSessionModel(config, conversation))
    return { tone: "warning", label: "已启用，未选模型" } as const;
  return { tone: "success", label: "已启用" } as const;
}

interface ListEntry {
  kind: "private" | "group";
  id: string;
  base: Path;
  route: string;
  title: string;
  searchText: string;
  enabled: boolean;
  missingModel: boolean;
  issueCount: number;
  isDirty: boolean;
  abnormal: boolean;
  modelShort: string;
  fallbacks: number;
  allowedTools: number;
  status: { tone: Tone; label: string };
}

function ConversationList({
  activeRoute,
  onAdd,
  tools,
  catalog,
}: {
  activeRoute: ConversationRoute;
  onAdd: () => void;
  tools: readonly Tool[];
  catalog: Map<string, Tool>;
}) {
  const state = useConfig();
  const groups = useGroupNames();
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<ListFilter>("all");

  const configured = object(state.draft.groups);

  const buildEntry = (kind: "private" | "group", id: string): ListEntry => {
    const base: Path = kind === "private" ? ["private"] : ["groups", id];
    const conv = object(getAt(state.draft, base));
    const enabled = conv.enabled === true;
    const missingModel = !hasSessionModel(state.draft, conv);
    const issueCount = state.issues.filter((issue) => pathMatches(issue.path, base)).length;
    const isDirty = state.changed.some((path) => pathOverlaps(path, base));
    const abnormal = issueCount > 0 || (enabled && missingModel);
    const title = kind === "private" ? "私聊" : groupTitle(id, groups);
    const rawModel = modelName(state.draft, base);
    const modelShort = rawModel === "未选模型" ? rawModel : shortModel(rawModel);
    const stats = tools.length
      ? countAllowedTools(state.draft, conv, kind, tools, catalog)
      : { allowed: 0, total: 0 };

    return {
      kind,
      id,
      base,
      route: conversationRoute(kind, id),
      title,
      searchText:
        kind === "private"
          ? "私聊 private"
          : `${id} ${groups.get(id)?.group_name ?? ""} ${title}`.toLowerCase(),
      enabled,
      missingModel,
      issueCount,
      isDirty,
      abnormal,
      modelShort,
      fallbacks: fallbackCount(conv),
      allowedTools: stats.allowed,
      status: conversationStatus(state.draft, conv),
    };
  };

  const privateEntry = buildEntry("private", "");
  const groupEntries = Object.keys(configured).map((id) => buildEntry("group", id));
  const allEntries = [privateEntry, ...groupEntries];

  const enabledTotal = allEntries.filter((entry) => entry.enabled).length;
  const abnormalTotal = allEntries.filter((entry) => entry.abnormal).length;

  const text = query.trim().toLowerCase();
  const matchFilter = (entry: ListEntry) => {
    if (text && !entry.searchText.includes(text)) return false;
    if (filter === "enabled") return entry.enabled;
    if (filter === "abnormal") return entry.abnormal;
    return true;
  };

  const showPrivate = matchFilter(privateEntry);
  const visibleGroups = groupEntries.filter(matchFilter);

  const renderItem = (entry: ListEntry) => {
    const active =
      entry.kind === "private"
        ? activeRoute.kind === "private"
        : activeRoute.kind === "group" && activeRoute.id === entry.id;
    const subParts: string[] = [
      entry.modelShort + (entry.fallbacks > 0 ? ` +${entry.fallbacks}` : ""),
      ...(tools.length > 0 ? [`${entry.allowedTools} 工具`] : []),
    ];
    const rowTitle =
      entry.kind === "group"
        ? `${entry.title}（${entry.id}）· ${modelName(state.draft, entry.base)}`
        : `私聊 · ${modelName(state.draft, entry.base)}`;

    return (
      <li key={entry.kind === "private" ? "__private__" : entry.id}>
        <a
          href={entry.route}
          title={rowTitle}
          className={[
            "md-item",
            "conv-list-item",
            active ? "active" : "",
            !entry.enabled ? "is-disabled" : "",
            entry.issueCount > 0 ? "is-error" : entry.abnormal ? "is-warn" : "",
          ]
            .filter(Boolean)
            .join(" ")}
          aria-current={active ? "page" : undefined}
          onClick={linkHandler(entry.route)}
        >
          <QQAvatar
            kind={entry.kind === "private" ? "icon" : "group"}
            id={entry.id}
            icon={entry.kind === "private" ? User : undefined}
            name={entry.title}
            size="lg"
          />
          <span className="md-item-text">
            <span className="qq-item-top">
              <span className="md-item-title">{entry.title}</span>
              <span className="qq-item-badges">
                {entry.isDirty && (
                  <span className="conv-dirty-dot" title="有未保存修改" aria-label="有未保存修改" />
                )}
                {entry.issueCount > 0 ? (
                  <span
                    className="conv-err-pill num"
                    title={`${entry.issueCount} 处配置校验错误`}
                  >
                    {entry.issueCount}
                  </span>
                ) : entry.abnormal ? (
                  <span className="conv-warn-pill" title="已启用但未选模型">
                    缺模型
                  </span>
                ) : (
                  <StatusDot tone={entry.status.tone} label={entry.status.label} />
                )}
              </span>
            </span>
            <span className="qq-item-bottom">
              <span className="md-item-sub num">{subParts.join(" · ")}</span>
            </span>
          </span>
        </a>
      </li>
    );
  };

  return (
    <>
      <div className="md-list-head">
        <div className="md-list-search-row">
          <SearchInput
            value={query}
            onChange={setQuery}
            placeholder="搜索群名或群号"
            label="搜索会话"
          />
          <IconButton icon={Plus} label="添加群" className="md-add-btn" onClick={onAdd} />
        </div>
        <div className="conv-list-filters" role="group" aria-label="按状态筛选会话">
          <button
            type="button"
            className={"conv-filter-pill" + (filter === "all" ? " active" : "")}
            aria-pressed={filter === "all"}
            onClick={() => setFilter("all")}
          >
            全部
            <span className="num">{allEntries.length}</span>
          </button>
          <button
            type="button"
            className={"conv-filter-pill" + (filter === "enabled" ? " active" : "")}
            aria-pressed={filter === "enabled"}
            onClick={() => setFilter("enabled")}
          >
            启用
            <span className="num">{enabledTotal}</span>
          </button>
          <button
            type="button"
            className={
              "conv-filter-pill" +
              (filter === "abnormal" ? " active" : "") +
              (abnormalTotal > 0 ? " has-alert" : "")
            }
            aria-pressed={filter === "abnormal"}
            onClick={() => setFilter("abnormal")}
          >
            异常
            <span className="num">{abnormalTotal}</span>
          </button>
        </div>
      </div>

      <ul className="md-items">
        {showPrivate && renderItem(privateEntry)}
        {visibleGroups.length > 0 && (
          <li className="md-section">
            群 · {visibleGroups.length}
            {visibleGroups.length !== groupEntries.length ? ` / ${groupEntries.length}` : ""}
          </li>
        )}
        {visibleGroups.map(renderItem)}
        {!groupEntries.length && !text && filter === "all" && (
          <li className="md-empty">
            <p>还没有添加群。</p>
            <Button size="sm" icon={Plus} onClick={onAdd}>
              添加群
            </Button>
          </li>
        )}
        {(text || filter !== "all") && !visibleGroups.length && !showPrivate && (
          <li className="md-empty muted">
            <span>{filter === "abnormal" && !text ? "所有会话配置正常" : "没有匹配的会话"}</span>
            {(text || filter !== "all") && (
              <Button
                size="sm"
                variant="ghost"
                onClick={() => {
                  setQuery("");
                  setFilter("all");
                }}
              >
                查看全部
              </Button>
            )}
          </li>
        )}
      </ul>
    </>
  );
}

/* ---------- 右侧详情页（3 Tab 分组 + 单行紧凑顶栏） ---------- */

function ConversationDetail({
  route,
  activeTab,
  onTabChange,
  onUndoToast,
  tools,
  catalog,
}: {
  route: ConversationRoute;
  activeTab: ConvTab;
  onTabChange: (tab: ConvTab) => void;
  onUndoToast: (message: string, tone?: "success" | "neutral", restoreRoute?: string) => void;
  tools: readonly Tool[];
  catalog: Map<string, Tool>;
}) {
  const state = useConfig();
  const groups = useGroupNames();
  const files = useResource(filesResource, 30_000);
  const runtime = useResource(runtimeResource, 10_000);
  const [copying, setCopying] = useState(false);
  const [applying, setApplying] = useState(false);

  const kind = route.kind!;
  const base: Path = kind === "private" ? ["private"] : ["groups", route.id];
  const raw = getAt(state.draft, base);
  const back = { to: "/conversations", label: "全部会话" };

  const groupSuggestions = useMemo(
    () =>
      [...groups.values()]
        .filter((group) => !(kind === "group" && group.group_id === route.id))
        .map((group) => ({ value: group.group_id, label: group.group_name || group.group_id })),
    [groups, kind, route.id],
  );
  const fileOptions = useMemo(() => {
    const names = new Set<string>();
    for (const file of files.data ?? []) {
      if (/\.(md|txt)$/i.test(file)) names.add(file);
    }
    for (const [, conv] of conversationEntries(state.draft)) {
      if (typeof conv.persona_file === "string" && conv.persona_file.trim())
        names.add(conv.persona_file.trim());
      if (Array.isArray(conv.knowledge_files))
        for (const item of conv.knowledge_files)
          if (typeof item === "string" && item.trim()) names.add(item.trim());
    }
    return [...names]
      .sort((a, b) => a.localeCompare(b))
      .map((path) => ({ value: path, label: path }));
  }, [files.data, state.draft]);

  if (raw === undefined) {
    return (
      <DetailPane header={<DetailHeader back={back} title={route.id} save />}>
        <EmptyState
          icon={CircleAlert}
          title="这个群不在配置中"
          action={<Button onClick={() => void navigate("/conversations")}>返回会话列表</Button>}
        >
          群 {route.id} 可能已被删除，或者配置文件被外部修改。
        </EmptyState>
      </DetailPane>
    );
  }

  const conversation = object(raw);
  const enabled = conversation.enabled === true;
  const info = kind === "group" ? groups.get(route.id) : undefined;
  const title = kind === "private" ? "私聊" : groupTitle(route.id, groups);
  const label = kind === "private" ? "私聊" : "群 " + route.id;
  const model = object(conversation.model);
  const ctxCfg = object(conversation.context);
  const triggerPct = typeof ctxCfg.trigger_percent === "number" ? ctxCfg.trigger_percent : 80;
  const targetPct = typeof ctxCfg.target_percent === "number" ? ctxCfg.target_percent : 35;
  const subagentCfg = object(conversation.subagent);
  const subagentModel = object(subagentCfg.model);
  const subagentFallbacks = Array.isArray(subagentCfg.fallback_models)
    ? subagentCfg.fallback_models
    : [];
  const hasProviders = Object.keys(object(state.draft.providers)).length > 0;
  const budget = typeof model.max_context_tokens === "number" ? model.max_context_tokens : 0;
  const personaFile =
    typeof conversation.persona_file === "string" && conversation.persona_file.trim()
      ? conversation.persona_file.trim()
      : "persona.md";

  const toolStats = tools.length
    ? countAllowedTools(state.draft, conversation, kind, tools, catalog)
    : { allowed: 0, total: 0 };

  // 聚合各 Tab 下的未保存改动（蓝点）与校验错误数（红点计数）
  const tabDirty: Record<ConvTab, boolean> = { general: false, permissions: false, context: false };
  const tabIssues: Record<ConvTab, number> = { general: 0, permissions: 0, context: 0 };

  for (const path of state.changed) {
    if (!pathMatches(path, base)) continue;
    const tab = tabForSubpath(path.slice(base.length));
    if (tab) tabDirty[tab] = true;
  }
  for (const issue of state.issues) {
    if (!pathMatches(issue.path, base)) continue;
    const tab = tabForSubpath(issue.path.slice(base.length));
    if (tab) tabIssues[tab]++;
  }

  // 唤醒与跨会话合并卡的脏状态与错误统计
  const wakePolicyPaths: Path[] = [
    ...(kind === "group" ? [[...base, "keywords"], [...base, "policy", "allow_at_all"]] : []),
    [...base, "policy", "cross_private"],
    [...base, "policy", "cross_groups"],
  ];
  const wakeCardDirty = state.changed.some((path) =>
    wakePolicyPaths.some((target) => pathOverlaps(path, target)),
  );
  const wakeCardIssues = state.issues.filter((issue) =>
    wakePolicyPaths.some((target) => pathMatches(issue.path, target)),
  ).length;

  const setEnabled = async (next: boolean) => {
    if (
      !next &&
      !(await confirm({
        title: "停用" + (kind === "private" ? "私聊" : title) + "？",
        message:
          "停用后 Agent 不再响应" +
          (kind === "private" ? "任何私聊消息" : "该群消息") +
          "，已配置的模型与权限会保留。",
        confirmLabel: "停用",
        danger: true,
      }))
    ) {
      return;
    }
    change([...base, "enabled"], next);
  };

  const handleDeleteGroup = async () => {
    if (kind !== "group") return;
    const accepted = await confirm({
      title: `删除${title}？`,
      message: "Agent 将不再响应此群，其模型、提示词、能力权限和参数限制会一并移除（可立即撤销）。",
      confirmLabel: "删除",
      danger: true,
    });
    if (!accepted) return;

    const groupIds = Object.keys(object(state.draft.groups));
    const idx = groupIds.indexOf(route.id);
    const remaining = groupIds.filter((gid) => gid !== route.id);
    const nextId = remaining[idx] ?? remaining[idx - 1] ?? null;
    const nextRoute = nextId
      ? conversationRoute("group", nextId)
      : conversationRoute("private", "");
    const deletedRoute = conversationRoute("group", route.id);

    change(base, undefined);
    void navigate(nextRoute, { replace: true });
    onUndoToast(`已删除${title}`, "neutral", deletedRoute);
  };

  const self: ConversationRef = {
    base,
    kind,
    id: route.id,
    label: kind === "private" ? "私聊" : title,
    route: conversationRoute(kind, route.id),
  };
  const hasOtherConversations =
    kind === "group" || Object.keys(object(state.draft.groups)).length > 0;

  const tabClassName = [
    "conv-tabs",
    tabDirty.general ? "dirty-tab-1" : "",
    tabDirty.permissions ? "dirty-tab-2" : "",
    tabDirty.context ? "dirty-tab-3" : "",
    tabIssues.general > 0 ? "err-tab-1" : "",
    tabIssues.permissions > 0 ? "err-tab-2" : "",
    tabIssues.context > 0 ? "err-tab-3" : "",
  ]
    .filter(Boolean)
    .join(" ");

  const hasSubagentOrphanFallbacks = !subagentModel.provider && subagentFallbacks.length > 0;
  const hasSubagentIncompleteModel =
    Boolean(subagentModel.provider) &&
    (typeof subagentModel.name !== "string" || !subagentModel.name.trim());

  return (
    <>
      <DetailPane
        className="conv-detail-pane"
        stack
        pinnedFlush
        header={
          <DetailHeader
            back={back}
            avatar={
              <QQAvatar
                kind={kind === "private" ? "icon" : "group"}
                id={route.id}
                icon={kind === "private" ? User : undefined}
                name={title}
                size="md"
              />
            }
            title={title}
            subtitle={
              kind === "group" ? (
                <span className="row conv-header-sub">
                  <span className="mono">{route.id}</span>
                  <CopyButton text={route.id} label="复制群号" />
                  {info?.member_count != null && (
                    <span className="muted num">
                      {formatNumber(info.member_count)}
                      {info.max_member_count ? " / " + formatNumber(info.max_member_count) : ""} 人
                    </span>
                  )}
                </span>
              ) : (
                "所有私聊共用此策略"
              )
            }
            actions={
              <>
                <label className="switch-label conv-enable-toggle">
                  <span>{enabled ? "已启用" : "未启用"}</span>
                  <Switch
                    checked={enabled}
                    label={"启用" + label}
                    onChange={(next) => void setEnabled(next)}
                  />
                </label>
                <SaveStatus />
                <Menu
                  label="更多操作"
                  trigger={({ onClick, "aria-expanded": open }) => (
                    <Button
                      size="sm"
                      variant="secondary"
                      aria-haspopup="menu"
                      aria-expanded={open}
                      className="conv-more-btn"
                      onClick={onClick}
                    >
                      更多操作
                      <ChevronDown size={14} aria-hidden="true" />
                    </Button>
                  )}
                  items={[
                    {
                      label: "从其他会话复制",
                      icon: Copy,
                      disabled: !hasOtherConversations,
                      onSelect: () => setCopying(true),
                    },
                    {
                      label: "应用到其他会话",
                      icon: ListChecks,
                      disabled: !hasOtherConversations,
                      onSelect: () => setApplying(true),
                    },
                    ...(kind === "group"
                      ? [
                          {
                            label: "删除群",
                            icon: Trash2,
                            danger: true,
                            onSelect: () => void handleDeleteGroup(),
                          },
                        ]
                      : []),
                  ]}
                />
              </>
            }
          />
        }
        pinned={
          <div className="conv-tabs-bar">
            <Tabs<ConvTab>
              label="会话配置分组"
              value={activeTab}
              onChange={onTabChange}
              className={tabClassName}
              items={[
                {
                  id: "general",
                  label: "基础与模型",
                  count: tabIssues.general > 0 ? tabIssues.general : undefined,
                },
                {
                  id: "permissions",
                  label: "能力权限",
                  count:
                    tabIssues.permissions > 0
                      ? tabIssues.permissions
                      : toolStats.total > 0
                        ? `${toolStats.allowed}/${toolStats.total}`
                        : undefined,
                },
                {
                  id: "context",
                  label: "上下文与子代理",
                  count: tabIssues.context > 0 ? tabIssues.context : undefined,
                },
              ]}
            />
          </div>
        }
      >
        {activeTab === "general" && (
          <>
            {!enabled && (
              <Banner
                tone="warning"
                icon={CircleAlert}
                actions={
                  <Button size="sm" variant="primary" onClick={() => void setEnabled(true)}>
                    立即启用
                  </Button>
                }
              >
                {kind === "private"
                  ? "私聊未启用，当前调整会在启用后生效。"
                  : "此群未启用，当前调整会在启用后生效。"}
              </Banner>
            )}
            {!hasProviders ? (
              <Banner
                tone="danger"
                icon={CircleAlert}
                actions={
                  <Button
                    size="sm"
                    variant="primary"
                    onClick={() => void navigate("/providers?add=1")}
                  >
                    添加服务商
                  </Button>
                }
              >
                还没有服务商，请先添加服务商再为该会话选择模型。
              </Banner>
            ) : (
              !hasSessionModel(state.draft, conversation) && (
                <Banner tone={enabled ? "danger" : "warning"} icon={CircleAlert}>
                  尚未选好会话模型，Agent 不会回复此会话。
                </Banner>
              )
            )}

            {/* 合并紧凑卡：唤醒与跨会话（消除私聊多处重复说明） */}
            <section className="card form-section" id="section-wake">
              <SectionHeader
                title={
                  <span className="conv-card-title">
                    <span>{kind === "group" ? "唤醒与跨会话" : "跨会话范围"}</span>
                    {wakeCardDirty && (
                      <span className="field-dirty" title="此区块有未保存修改">
                        <span className="sr-only">尚未保存</span>
                      </span>
                    )}
                    {wakeCardIssues > 0 && (
                      <Badge tone="danger">{wakeCardIssues} 处待修正</Badge>
                    )}
                  </span>
                }
                tooltip={
                  kind === "group"
                    ? "配置群消息唤醒关键词、@全体开关以及允许跨会话操作的目标范围。"
                    : "私聊消息默认均会唤醒 Agent；此处配置允许跨会话主动操作的目标范围。"
                }
              />
              <div className="form-grid">
                {kind === "group" &&
                  wakeSection.fields.map((field) => (
                    <ConfigField key={field.key} def={field} base={base} />
                  ))}
                {limitsSection.fields.map((field) => (
                  <ConfigField
                    key={field.key}
                    def={field}
                    base={[...base, "policy"]}
                    suggestions={
                      field.key === "cross_groups" ? groupSuggestions : undefined
                    }
                    describe={
                      field.key === "cross_groups"
                        ? (item) => groups.get(String(item))?.group_name || undefined
                        : undefined
                    }
                  />
                ))}
              </div>
            </section>

            {/* 提示词与知识库 */}
            <ConfigSection
              def={promptsSection}
              base={base}
              suggestions={{
                persona_file: fileOptions,
                knowledge_files: fileOptions,
              }}
              actions={
                <Button
                  size="sm"
                  variant="ghost"
                  icon={FileText}
                  onClick={() =>
                    void navigate("/prompts?path=" + encodeURIComponent(personaFile))
                  }
                >
                  编辑提示词文件
                </Button>
              }
            />

            {/* 主模型与备用回落链整合卡 */}
            <ModelAndFallbackCard
              sectionDef={sessionModelSection}
              modelBase={[...base, "model"]}
              fallbackBase={[...base, "fallback_models"]}
              title="会话模型与故障转移"
              tooltip="该会话首选的主模型与备用回落链；主模型触发配额耗尽、熔断或重试耗尽时按顺序自动无缝切换。"
              health={runtime.data?.providers_health}
              helpFor={{
                max_context_tokens: budget
                  ? "约 " +
                    formatCompactTokens(Math.floor((budget * triggerPct) / 100)) +
                    `（${triggerPct}%）触发压缩，目标压回 ` +
                    formatCompactTokens(Math.floor((budget * targetPct) / 100)) +
                    `（${targetPct}%）。`
                  : undefined,
              }}
            />
          </>
        )}

        {activeTab === "permissions" && <PermissionEditor base={base} kind={kind} />}

        {activeTab === "context" && (
          <>
            <ConfigSection def={contextSection} base={[...base, "context"]} />
            <ConfigSection def={subagentSection} base={[...base, "subagent"]} />
            <ModelAndFallbackCard
              sectionDef={subagentModelSection}
              modelBase={[...base, "subagent", "model"]}
              fallbackBase={[...base, "subagent", "fallback_models"]}
              title="子代理模型与回落链"
              tooltip="可选为后台子代理单独指定模型与备用回落链；服务商留空则沿用会话主模型。"
              health={runtime.data?.providers_health}
              isSubagent
              showFallbackArea={Boolean(subagentModel.provider) || subagentFallbacks.length > 0}
              topNotice={
                hasSubagentOrphanFallbacks ? (
                  <Banner
                    tone="warning"
                    icon={AlertTriangle}
                    actions={
                      <Button
                        size="sm"
                        variant="secondary"
                        icon={Trash2}
                        onClick={() => change([...base, "subagent", "fallback_models"], [])}
                      >
                        一键清空
                      </Button>
                    }
                  >
                    子代理主模型当前「沿用会话模型」，残留的 {subagentFallbacks.length}{" "}
                    条子代理回落模型不会生效。
                  </Banner>
                ) : hasSubagentIncompleteModel ? (
                  <Banner tone="warning" icon={CircleAlert}>
                    子代理模型尚未填写模型名称，后台子代理将暂时沿用会话模型。
                  </Banner>
                ) : undefined
              }
            />
          </>
        )}
      </DetailPane>

      <ApplyConversationDialog
        open={applying}
        onClose={() => setApplying(false)}
        source={self}
        onUndoToast={onUndoToast}
        tools={tools}
        catalog={catalog}
      />
      <CopyConversationDialog
        open={copying}
        onClose={() => setCopying(false)}
        target={self}
        onUndoToast={onUndoToast}
        tools={tools}
        catalog={catalog}
      />
    </>
  );
}

/* ---------- 入口页（桌面端默认自动选中首个已启用群 / 私聊） ---------- */

export function ConversationsPage({ route }: { route: ConversationRoute }) {
  const state = useConfig();
  const toolsState = useResource(toolsResource);
  const wide = useMediaQuery("(min-width: 768px)");
  const location = useLocation();
  const [adding, setAdding] = useState(false);
  const [activeTab, setActiveTab] = useState<ConvTab>("general");
  const [undoToast, setUndoToast] = useState<UndoToastState | null>(null);
  const undoIdRef = useRef(0);

  const tools = toolsState.data?.tools ?? [];
  const catalog = useMemo(() => new Map(tools.map((tool) => [tool.name, tool])), [tools]);

  const showUndoToast = useCallback(
    (message: string, tone: "success" | "neutral" = "success", restoreRoute?: string) => {
      setUndoToast({ id: ++undoIdRef.current, message, tone, restoreRoute });
    },
    [],
  );
  const dismissUndoToast = useCallback(() => setUndoToast(null), []);

  const configured = object(state.draft.groups);
  const groupIds = Object.keys(configured);
  const preferredGroup =
    groupIds.find((id) => object(configured[id]).enabled === true) ?? groupIds[0] ?? null;
  const defaultDesktopRoute: ConversationRoute = preferredGroup
    ? { page: "conversations", kind: "group", id: preferredGroup }
    : { page: "conversations", kind: "private", id: "" };

  const hasAddParam = new URL(location, window.location.origin).searchParams.get("add") === "1";

  // 桌面端根路径 /conversations 自动导航至默认会话，保持地址栏与 GlobalBanners 判定一致。
  useEffect(() => {
    if (hasAddParam) {
      setAdding(true);
      const target = wide
        ? conversationRoute(defaultDesktopRoute.kind!, defaultDesktopRoute.id)
        : "/conversations";
      void navigate(target, { replace: true, keepScroll: true });
      return;
    }
    if (wide && route.kind === null) {
      void navigate(conversationRoute(defaultDesktopRoute.kind!, defaultDesktopRoute.id), {
        replace: true,
        keepScroll: true,
      });
    }
  }, [hasAddParam, wide, route.kind, defaultDesktopRoute.kind, defaultDesktopRoute.id]);

  // 桌面端首帧即刻呈现默认会话，避免空态闪屏。
  const effectiveRoute: ConversationRoute =
    route.kind !== null ? route : wide ? defaultDesktopRoute : route;

  return (
    <>
      <MasterDetail
        label="会话列表"
        hasDetail={route.kind !== null}
        list={
          <ConversationList
            activeRoute={effectiveRoute}
            onAdd={() => setAdding(true)}
            tools={tools}
            catalog={catalog}
          />
        }
      >
        {effectiveRoute.kind ? (
          <ConversationDetail
            key={effectiveRoute.kind + ":" + effectiveRoute.id}
            route={effectiveRoute}
            activeTab={activeTab}
            onTabChange={setActiveTab}
            onUndoToast={showUndoToast}
            tools={tools}
            catalog={catalog}
          />
        ) : (
          <DetailPane
            header={
              <DetailHeader
                title="群与私聊"
                save
                subtitle="选择一个会话查看或调整配置"
                actions={
                  <Button size="sm" icon={Plus} onClick={() => setAdding(true)}>
                    添加群
                  </Button>
                }
              />
            }
          >
            <EmptyState icon={MessagesSquare} title="选择一个会话">
              从列表选择私聊或群，集中配置唤醒、模型、上下文与能力权限。
            </EmptyState>
          </DetailPane>
        )}
      </MasterDetail>

      <AddGroupDialog
        open={adding}
        onClose={() => setAdding(false)}
        onUndoToast={showUndoToast}
        tools={tools}
        catalog={catalog}
      />
      <UndoToastOverlay item={undoToast} onDismiss={dismissUndoToast} />
    </>
  );
}
