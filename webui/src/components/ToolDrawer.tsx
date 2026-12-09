import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  ArrowUpRight,
  Check,
  ChevronDown,
  ChevronUp,
  CircleAlert,
  Plus,
  Sparkles,
  Trash2,
} from "lucide-react";
import { change, changeMany, useConfig } from "../lib/config";
import { accessScope, conversationRoute, groupTitle } from "../lib/conversations";
import { toolScopes } from "../lib/labels";
import { linkHandler } from "../lib/navigation";
import { applicable, evaluate, overrideOf } from "../lib/permissions";
import type { Override } from "../lib/permissions";
import { useGroupNames } from "../lib/resource";
import { getAt, object } from "../lib/types";
import type { Json, ObjectValue, Path, Tool } from "../lib/types";
import { fieldId } from "../schema/fields";
import { Dialog } from "./Dialog";
import { NumberInput, TagInput } from "./form";
import {
  Badge,
  Banner,
  Button,
  Segmented,
  StatusDot,
  Switch,
  Tooltip,
} from "./primitives";
import { CopyButton, QQAvatar, SaveStatus } from "./shell";
import "../styles/tools.css";

const typeNames: Record<string, string> = {
  string: "文本",
  integer: "整数",
  number: "数字",
  boolean: "布尔",
  object: "对象",
  array: "列表",
  null: "空",
};

/** 解析 pydantic 生成的本地引用（#/$defs/…）。 */
function resolve(schema: ObjectValue, root: ObjectValue): ObjectValue {
  const ref = schema.$ref;
  return typeof ref === "string" && ref.startsWith("#/$defs/")
    ? { ...object(object(root.$defs)[ref.slice(8)]), ...schema }
    : schema;
}

function variantsOf(schema: ObjectValue) {
  return [schema.anyOf, schema.oneOf].find(Array.isArray);
}

function choicesOf(
  raw: ObjectValue,
  root: ObjectValue,
  references = new Set<string>(),
  depth = 0,
): Json[] | undefined {
  if (depth >= 32) return undefined;
  const reference = typeof raw.$ref === "string" ? raw.$ref : "";
  if (reference && references.has(reference)) return undefined;
  const next = reference ? new Set([...references, reference]) : references;
  const schema = resolve(raw, root);
  if (schema.const !== undefined) return [schema.const];
  if (Array.isArray(schema.enum)) return schema.enum;
  const variants = variantsOf(schema);
  if (!variants) return undefined;
  const values = new Map<string, Json>();
  for (const variant of variants) {
    const branch = resolve(object(variant), root);
    if (branch.type === "null") continue;
    const choices = choicesOf(branch, root, next, depth + 1);
    // 含开放类型的联合并不是有限枚举，不把其中一支误报为全部可选值。
    if (!choices) return undefined;
    for (const value of choices) values.set(JSON.stringify(value), value);
  }
  return values.size ? [...values.values()] : undefined;
}

function inferJsonType(value: Json): string | null {
  if (value === null) return null;
  if (Array.isArray(value)) return "array";
  if (typeof value === "number") return Number.isInteger(value) ? "integer" : "number";
  if (typeof value === "string") return "string";
  if (typeof value === "boolean") return "boolean";
  if (typeof value === "object") return "object";
  return null;
}

/** 收集参数 Schema 的基础数据类型集合，用于决定行内规则编辑器展示哪些约束项。 */
function collectTypes(
  raw: ObjectValue,
  root: ObjectValue,
  references = new Set<string>(),
  depth = 0,
  out = new Set<string>(),
): Set<string> {
  if (depth >= 32) return out;
  const reference = typeof raw.$ref === "string" ? raw.$ref : "";
  if (reference && references.has(reference)) return out;
  const next = reference ? new Set([...references, reference]) : references;
  const schema = resolve(raw, root);

  if (schema.const !== undefined) {
    const inferred = inferJsonType(schema.const);
    if (inferred) out.add(inferred);
  }
  if (Array.isArray(schema.enum)) {
    for (const item of schema.enum) {
      const inferred = inferJsonType(item);
      if (inferred) out.add(inferred);
    }
  }
  const variants = variantsOf(schema);
  if (variants) {
    for (const variant of variants) {
      collectTypes(object(variant), root, next, depth + 1, out);
    }
  }
  const type = schema.type;
  if (Array.isArray(type)) {
    for (const item of type) {
      if (typeof item === "string" && item !== "null") out.add(item);
    }
  } else if (typeof type === "string" && type !== "null") {
    out.add(type);
  }
  return out;
}

function typeLabel(
  raw: ObjectValue,
  root: ObjectValue,
  references = new Set<string>(),
  depth = 0,
): string {
  if (depth >= 32) return "复杂类型";
  const reference = typeof raw.$ref === "string" ? raw.$ref : "";
  if (reference && references.has(reference)) return "递归结构";
  const next = reference ? new Set([...references, reference]) : references;
  const schema = resolve(raw, root);
  if (schema.const !== undefined) return "固定值";
  if (Array.isArray(schema.enum)) return "可选值";
  // 可省略的参数常写成“类型或 null”，只展示实际类型。
  const variants = variantsOf(schema);
  if (variants)
    return (
      [
        ...new Set(
          variants.map((item) => typeLabel(object(item), root, next, depth + 1)),
        ),
      ]
        .filter((item) => item !== "空")
        .join(" 或 ") || "空"
    );
  const type = schema.type;
  if (Array.isArray(type))
    return (
      type
        .filter((item) => item !== "null")
        .map((item) => typeNames[String(item)] ?? String(item))
        .join(" 或 ") || "空"
    );
  if (type === "array") {
    const items = object(schema.items);
    return Object.keys(items).length
      ? typeLabel(items, root, next, depth + 1) + "列表"
      : "列表";
  }
  return typeof type === "string" ? (typeNames[type] ?? type) : "任意";
}

/** 对象或对象联合（如消息片段）合并为一个对象：属性取并集，各变体都必填才算必填，常量合并为可选值。 */
function objectShape(raw: ObjectValue, root: ObjectValue): ObjectValue | null {
  const schema = resolve(raw, root);
  const variants = variantsOf(schema);
  const objects = (
    variants ? variants.map((item) => resolve(object(item), root)) : [schema]
  ).filter(
    (item) => item.type === "object" && Object.keys(object(item.properties)).length > 0,
  );
  if (objects.length <= 1) return objects[0] ?? null;
  const properties: ObjectValue = {};
  for (const variant of objects)
    for (const [name, value] of Object.entries(object(variant.properties))) {
      const property = resolve(object(value), root);
      const choices = choicesOf(property, root);
      const existing =
        properties[name] === undefined ? undefined : object(properties[name]);
      if (existing && !(choices && Array.isArray(existing.enum))) continue;
      const merged: ObjectValue = { ...(existing ?? property) };
      if (choices) {
        merged.enum = [
          ...new Set([
            ...(existing && Array.isArray(existing.enum) ? existing.enum : []),
            ...choices,
          ]),
        ];
        delete merged.const;
      }
      properties[name] = merged;
    }
  const required = objects
    .map((item) => (Array.isArray(item.required) ? item.required.map(String) : []))
    .reduce((all, names) => all.filter((name) => names.includes(name)));
  return { type: "object", properties, required };
}

interface ParameterRow {
  path: string;
  type: string;
  required: boolean;
  description: string;
  values: Json[];
  depth: number;
  types: Set<string>;
}

/** 由 JSON Schema 展开参数表；参数限制的路径与后端一致：点号分隔，列表元素用 *。 */
function parameterRows(
  shape: ObjectValue,
  root: ObjectValue,
  prefix = "",
  depth = 0,
): ParameterRow[] {
  const required = Array.isArray(shape.required) ? shape.required.map(String) : [];
  const rows: ParameterRow[] = [];
  for (const [name, raw] of Object.entries(object(shape.properties))) {
    const property = resolve(object(raw), root);
    const path = prefix ? prefix + "." + name : name;
    rows.push({
      path,
      type: typeLabel(property, root),
      required: required.includes(name),
      description: typeof property.description === "string" ? property.description : "",
      values: choicesOf(property, root) ?? [],
      depth,
      types: collectTypes(property, root),
    });
    if (depth >= 2) continue;
    const list = property.type === "array";
    const nested = objectShape(list ? object(property.items) : property, root);
    if (nested)
      rows.push(...parameterRows(nested, root, list ? path + ".*" : path, depth + 1));
  }
  return rows;
}

type RuleKey = "minimum" | "maximum" | "max_length" | "allowed";

interface RuleCapabilities {
  showMinMax: boolean;
  showMaxLength: boolean;
  lengthUnit: string;
  enumChoices: Json[];
  useCapsules: boolean;
  allowedPlaceholder: string;
  isBooleanOnly: boolean;
}

function capabilitiesOf(
  row: ParameterRow | undefined,
  rule: ObjectValue,
): RuleCapabilities {
  const hasExistingMinMax =
    rule.minimum !== undefined || rule.maximum !== undefined;
  const hasExistingMaxLen = rule.max_length !== undefined;

  if (!row) {
    return {
      showMinMax: true,
      showMaxLength: true,
      lengthUnit: "项/字",
      enumChoices: [],
      useCapsules: false,
      allowedPlaceholder: "回车添加允许值",
      isBooleanOnly: false,
    };
  }

  const types = row.types;
  const hasNumeric = types.has("integer") || types.has("number");
  const hasString = types.has("string");
  const hasArray = types.has("array");
  const hasObject = types.has("object");
  const hasBool = types.has("boolean");
  const isUnknown = types.size === 0 && row.values.length === 0;
  const isBooleanOnly = types.size === 1 && hasBool && row.values.length === 0;
  const hasFiniteEnum = row.values.length > 0;
  const enumChoices: Json[] = hasFiniteEnum
    ? row.values
    : isBooleanOnly
      ? [true, false]
      : [];

  const showMinMax = hasNumeric || isUnknown || hasExistingMinMax;
  const showMaxLength = isBooleanOnly
    ? hasExistingMaxLen
    : hasFiniteEnum && !hasArray && !hasObject
      ? hasExistingMaxLen
      : hasString || hasArray || hasObject || isUnknown || hasExistingMaxLen;

  const lengthUnit =
    hasString && !hasArray && !hasObject
      ? "字"
      : (hasArray || hasObject) && !hasString
        ? "项"
        : "项/字";

  return {
    showMinMax,
    showMaxLength,
    lengthUnit,
    enumChoices,
    useCapsules: enumChoices.length > 0,
    allowedPlaceholder: hasNumeric && !hasString ? "回车添加数值" : "回车添加允许值",
    isBooleanOnly,
  };
}

function formatJsonValue(value: Json): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

interface RuleSummaryBadge {
  text: string;
  detail: string;
}

function summarizeRule(rule: ObjectValue, lengthUnit: string): RuleSummaryBadge[] {
  const items: RuleSummaryBadge[] = [];
  const hasMin = typeof rule.minimum === "number" && Number.isFinite(rule.minimum);
  const hasMax = typeof rule.maximum === "number" && Number.isFinite(rule.maximum);
  if (hasMin && hasMax) {
    items.push({
      text: `${rule.minimum} ~ ${rule.maximum}`,
      detail: `数值范围：${rule.minimum} 至 ${rule.maximum}`,
    });
  } else if (hasMin) {
    items.push({ text: `≥ ${rule.minimum}`, detail: `最小值：${rule.minimum}` });
  } else if (hasMax) {
    items.push({ text: `≤ ${rule.maximum}`, detail: `最大值：${rule.maximum}` });
  }
  if (typeof rule.max_length === "number" && Number.isFinite(rule.max_length)) {
    const unit = lengthUnit === "项/字" ? "" : " " + lengthUnit;
    items.push({
      text: `≤ ${rule.max_length}${unit}`,
      detail: `最大长度：${rule.max_length} ${lengthUnit}`,
    });
  }
  if (Array.isArray(rule.allowed) && rule.allowed.length > 0) {
    const labels = rule.allowed.map(formatJsonValue);
    if (labels.length === 1 && labels[0].length <= 14) {
      items.push({ text: `仅 ${labels[0]}`, detail: `只允许：${labels[0]}` });
    } else {
      items.push({
        text: `限 ${labels.length} 个值`,
        detail: `只允许：${labels.join("、")}`,
      });
    }
  }
  return items;
}

function hasRuleContent(rule: ObjectValue): boolean {
  return (
    rule.minimum !== undefined ||
    rule.maximum !== undefined ||
    rule.max_length !== undefined ||
    (Array.isArray(rule.allowed) && rule.allowed.length > 0)
  );
}

/** 顶部可展开的工具用途说明（默认最多 3 行）。 */
function ToolTopDescription({ toolName, text }: { toolName: string; text: string }) {
  const [expanded, setExpanded] = useState(false);
  const [overflows, setOverflows] = useState(false);
  const textRef = useRef<HTMLParagraphElement>(null);

  useEffect(() => {
    setExpanded(false);
  }, [toolName]);

  useLayoutEffect(() => {
    const el = textRef.current;
    if (!el || expanded) return;
    const check = () => {
      setOverflows(el.scrollHeight > el.clientHeight + 2);
    };
    check();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(check);
    observer.observe(el);
    return () => observer.disconnect();
  }, [text, expanded]);

  if (!text.trim()) return null;

  return (
    <div className="td-desc-card">
      <p
        ref={textRef}
        className={"td-desc-text" + (!expanded ? " is-clamped" : "")}
      >
        {text}
      </p>
      {(overflows || expanded) && (
        <button
          type="button"
          className="td-desc-toggle"
          onClick={() => setExpanded((prev) => !prev)}
        >
          {expanded ? (
            <>
              收起说明
              <ChevronUp size={13} aria-hidden="true" />
            </>
          ) : (
            <>
              展开完整说明
              <ChevronDown size={13} aria-hidden="true" />
            </>
          )}
        </button>
      )}
    </div>
  );
}

/** 行内参数规则编辑器：根据参数类型动态渲染适用约束。 */
function InlineRuleEditor({
  path,
  row,
  rule,
  rulesPath,
  issue,
  isCustom = false,
  onUpdate,
  onRemove,
  onCollapse,
}: {
  path: string;
  row: ParameterRow | undefined;
  rule: ObjectValue;
  rulesPath: Path;
  issue: string | undefined;
  isCustom?: boolean;
  onUpdate: (path: string, key: RuleKey, value: Json | undefined) => void;
  onRemove: (path: string) => void;
  onCollapse: () => void;
}) {
  const caps = capabilitiesOf(row, rule);
  const id = (key: string) => fieldId([...rulesPath, path, key]);
  const allowedList = Array.isArray(rule.allowed) ? rule.allowed : [];
  const active = hasRuleContent(rule);

  // 若配置里手写了 schema 枚举之外的值，也一并保留展示，方便用户移除。
  const extraChoices = caps.useCapsules
    ? allowedList.filter(
        (val) =>
          !caps.enumChoices.some(
            (choice) => JSON.stringify(choice) === JSON.stringify(val),
          ),
      )
    : [];
  const allCapsules = [...caps.enumChoices, ...extraChoices];

  const toggleCapsule = (val: Json) => {
    const key = JSON.stringify(val);
    const exists = allowedList.some((item) => JSON.stringify(item) === key);
    const next = exists
      ? allowedList.filter((item) => JSON.stringify(item) !== key)
      : [...allowedList, val];
    onUpdate(path, "allowed", next.length ? next : undefined);
  };

  return (
    <div className="td-rule-editor">
      <div className="td-rule-fields">
        {caps.showMinMax && (
          <>
            <div className="td-rule-field">
              <label className="td-rule-label" htmlFor={id("minimum")}>
                最小值
              </label>
              <NumberInput
                id={id("minimum")}
                value={rule.minimum}
                nullable
                placeholder="不限"
                onChange={(value) => onUpdate(path, "minimum", value)}
              />
            </div>
            <div className="td-rule-field">
              <label className="td-rule-label" htmlFor={id("maximum")}>
                最大值
              </label>
              <NumberInput
                id={id("maximum")}
                value={rule.maximum}
                nullable
                placeholder="不限"
                onChange={(value) => onUpdate(path, "maximum", value)}
              />
            </div>
          </>
        )}

        {caps.showMaxLength && (
          <div className="td-rule-field">
            <label className="td-rule-label" htmlFor={id("max_length")}>
              最大长度
            </label>
            <NumberInput
              id={id("max_length")}
              value={rule.max_length}
              nullable
              placeholder="不限"
              unit={caps.lengthUnit}
              onChange={(value) => onUpdate(path, "max_length", value)}
            />
          </div>
        )}

        <div className="td-rule-field is-full">
          <label className="td-rule-label" htmlFor={caps.useCapsules ? undefined : id("allowed")}>
            {caps.isBooleanOnly ? "允许的布尔值" : "只允许这些值"}
          </label>
          {caps.useCapsules ? (
            <>
              <div className="td-enum-pills" role="group" aria-label={path + " 允许的值"}>
                {allCapsules.map((choice) => {
                  const key = JSON.stringify(choice);
                  const selected = allowedList.some(
                    (item) => JSON.stringify(item) === key,
                  );
                  return (
                    <button
                      key={key}
                      type="button"
                      className={"td-enum-pill" + (selected ? " is-selected" : "")}
                      aria-pressed={selected}
                      onClick={() => toggleCapsule(choice)}
                    >
                      {selected && <Check size={12} aria-hidden="true" />}
                      <span>{formatJsonValue(choice)}</span>
                    </button>
                  );
                })}
              </div>
              <span className="muted tiny">
                {allowedList.length > 0
                  ? `已限制为 ${allowedList.length} 个值，再次点击取消勾选`
                  : "未勾选表示不限制（允许全部可选值）"}
              </span>
            </>
          ) : (
            <TagInput
              id={id("allowed")}
              value={rule.allowed}
              typed
              placeholder={caps.allowedPlaceholder}
              onChange={(value) => onUpdate(path, "allowed", value)}
            />
          )}
        </div>
      </div>

      {issue && (
        <p className="field-error" role="alert">
          {issue}
        </p>
      )}

      <div className="td-rule-foot">
        <span className="muted tiny">
          {!caps.useCapsules ? "数字与 true/false 自动保留原类型" : ""}
        </span>
        <div className="row">
          {(active || isCustom) && (
            <Button
              size="sm"
              variant="danger-ghost"
              icon={Trash2}
              onClick={() => onRemove(path)}
            >
              {active ? "清除限制" : "删除路径"}
            </Button>
          )}
          <Button size="sm" variant="ghost" onClick={onCollapse}>
            收起
          </Button>
        </div>
      </div>
    </div>
  );
}

/** 合并的参数与参数限制区块（有会话上下文时支持行内添加/编辑规则）。 */
function MergedParameters({
  tool,
  rows,
  policyPath,
}: {
  tool: Tool;
  rows: ParameterRow[];
  policyPath: Path | null;
}) {
  const state = useConfig();
  const editable = policyPath !== null;
  const rulesPath = useMemo(
    () => (policyPath ? [...policyPath, "parameters", tool.name] : []),
    [policyPath, tool.name],
  );
  const rules = editable ? object(getAt(state.draft, rulesPath)) : {};

  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const [addingCustom, setAddingCustom] = useState(false);
  const [customPath, setCustomPath] = useState("");

  // 切换工具时重置展开态。
  useEffect(() => {
    setExpanded(new Set());
    setAddingCustom(false);
    setCustomPath("");
  }, [tool.name]);

  // 有校验错误的参数自动展开，避免报错藏在折叠区。
  const issueByParam = useMemo(() => {
    const map = new Map<string, string>();
    if (!editable) return map;
    const prefix = rulesPath.join("\u0000") + "\u0000";
    for (const issue of state.issues) {
      const joined = issue.path.join("\u0000");
      if (joined.startsWith(prefix)) {
        const param = String(issue.path[rulesPath.length] ?? "");
        if (param && !map.has(param)) map.set(param, issue.message);
      }
    }
    return map;
  }, [editable, rulesPath, state.issues]);

  useEffect(() => {
    if (issueByParam.size === 0) return;
    setExpanded((prev) => {
      let changed = false;
      const next = new Set(prev);
      for (const key of issueByParam.keys()) {
        if (!next.has(key)) {
          next.add(key);
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [issueByParam]);

  const rowPaths = useMemo(() => new Set(rows.map((row) => row.path)), [rows]);
  const extraPaths = editable
    ? Object.keys(rules).filter((path) => !rowPaths.has(path))
    : [];

  const activeRuleCount = editable
    ? Object.values(rules).filter((raw) => hasRuleContent(object(raw))).length
    : 0;

  const toggleExpand = (path: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });
  };

  const updateRule = (path: string, key: RuleKey, value: Json | undefined) => {
    if (!editable) return;
    const nextRule: ObjectValue = { ...object(rules[path]) };
    const empty =
      value === null ||
      value === undefined ||
      (Array.isArray(value) && value.length === 0);
    if (empty) delete nextRule[key];
    else nextRule[key] = value;

    if (Object.keys(nextRule).length === 0) {
      const nextAll = { ...rules };
      delete nextAll[path];
      change(rulesPath, Object.keys(nextAll).length ? nextAll : undefined);
    } else {
      change([...rulesPath, path], nextRule);
    }
  };

  const removeRule = (path: string) => {
    if (!editable) return;
    const nextAll = { ...rules };
    delete nextAll[path];
    change(rulesPath, Object.keys(nextAll).length ? nextAll : undefined);
    setExpanded((prev) => {
      if (!prev.has(path)) return prev;
      const next = new Set(prev);
      next.delete(path);
      return next;
    });
  };

  const addCustomRule = () => {
    const trimmed = customPath.trim();
    if (!trimmed || !editable) return;
    if (!rowPaths.has(trimmed) && !Object.hasOwn(rules, trimmed)) {
      change([...rulesPath, trimmed], {});
    }
    setExpanded((prev) => new Set(prev).add(trimmed));
    setCustomPath("");
    setAddingCustom(false);
  };

  const hasAnyItem = rows.length > 0 || extraPaths.length > 0;

  return (
    <section className="drawer-section">
      <div className="td-section-head">
        <div className="td-section-title">
          <h3>{editable ? "参数与限制" : "参数"}</h3>
          <Badge tone="neutral">{rows.length}</Badge>
          {editable && activeRuleCount > 0 && (
            <Badge tone="accent">已限 {activeRuleCount} 项</Badge>
          )}
        </div>
        {editable && (
          <div className="td-section-actions">
            <Button
              size="sm"
              variant="ghost"
              icon={Plus}
              onClick={() => setAddingCustom((prev) => !prev)}
            >
              自定义路径
            </Button>
          </div>
        )}
      </div>

      {editable && addingCustom && (
        <div className="td-custom-add">
          <input
            className="input mono"
            value={customPath}
            placeholder="输入参数路径（列表元素用 *，如 segments.*.type）"
            aria-label="自定义参数路径"
            onChange={(event) => setCustomPath(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                addCustomRule();
              }
            }}
          />
          <Button
            size="sm"
            variant="primary"
            disabled={!customPath.trim()}
            onClick={addCustomRule}
          >
            添加
          </Button>
        </div>
      )}

      {hasAnyItem ? (
        <div className="td-param-list">
          {rows.map((row) => {
            const rule = editable ? object(rules[row.path]) : {};
            const caps = capabilitiesOf(row, rule);
            const badges = editable ? summarizeRule(rule, caps.lengthUnit) : [];
            const issue = issueByParam.get(row.path);
            const isOpen = editable && expanded.has(row.path);
            const hasRule = badges.length > 0;
            const summaryTip = issue
              ? issue
              : hasRule
                ? badges.map((b) => b.detail).join("；") + "（点击编辑）"
                : "为此参数添加调用限制";

            return (
              <div
                key={row.path}
                className={
                  "td-param-item" +
                  (isOpen ? " is-expanded" : "") +
                  (issue ? " is-invalid" : "")
                }
              >
                <div
                  className={"td-param-row" + (editable ? " is-interactive" : "")}
                  onClick={editable ? () => toggleExpand(row.path) : undefined}
                >
                  <div
                    className="td-param-main"
                    style={row.depth > 0 ? { paddingLeft: row.depth * 14 } : undefined}
                  >
                    <div className="td-param-head">
                      <code className="td-param-path">{row.path}</code>
                      <span className="td-param-type">{row.type}</span>
                      {row.required && <span className="td-param-req">必填</span>}
                    </div>
                    {row.description && (
                      <p className="td-param-desc">{row.description}</p>
                    )}
                    {row.values.length > 0 && !isOpen && (
                      <div className="td-param-schema-vals">
                        <span className="muted">可选</span>
                        {row.values.map((value) => (
                          <code key={JSON.stringify(value)}>
                            {formatJsonValue(value)}
                          </code>
                        ))}
                      </div>
                    )}
                  </div>

                  {editable && (
                    <div className="td-param-tail">
                      <Tooltip content={summaryTip} side="top" delayMs={80}>
                        <button
                          type="button"
                          className={
                            "td-rule-trigger" +
                            (issue ? " has-error" : hasRule ? " has-rule" : "") +
                            (isOpen ? " is-open" : "")
                          }
                          aria-expanded={isOpen}
                          onClick={(event) => {
                            event.stopPropagation();
                            toggleExpand(row.path);
                          }}
                        >
                          {issue ? (
                            <>
                              <CircleAlert size={12} aria-hidden="true" />
                              <span>待修正</span>
                            </>
                          ) : hasRule ? (
                            <span>{badges.map((b) => b.text).join(" · ")}</span>
                          ) : (
                            <>
                              <Plus size={12} aria-hidden="true" />
                              <span>限制</span>
                            </>
                          )}
                          <ChevronDown
                            size={12}
                            className="td-rule-chevron"
                            aria-hidden="true"
                          />
                        </button>
                      </Tooltip>
                    </div>
                  )}
                </div>

                {editable && (
                  <div
                    className="td-rule-panel"
                    aria-hidden={!isOpen || undefined}
                    inert={!isOpen ? true : undefined}
                  >
                    <div className="td-rule-panel-inner">
                      <InlineRuleEditor
                        path={row.path}
                        row={row}
                        rule={rule}
                        rulesPath={rulesPath}
                        issue={issue}
                        onUpdate={updateRule}
                        onRemove={removeRule}
                        onCollapse={() => toggleExpand(row.path)}
                      />
                    </div>
                  </div>
                )}
              </div>
            );
          })}

          {extraPaths.map((path) => {
            const rule = object(rules[path]);
            const badges = summarizeRule(rule, "项/字");
            const issue = issueByParam.get(path);
            const isOpen = expanded.has(path);

            return (
              <div
                key={path}
                className={
                  "td-param-item" +
                  (isOpen ? " is-expanded" : "") +
                  (issue ? " is-invalid" : "")
                }
              >
                <div
                  className="td-param-row is-interactive"
                  onClick={() => toggleExpand(path)}
                >
                  <div className="td-param-main">
                    <div className="td-param-head">
                      <code className="td-param-path">{path}</code>
                      <span className="td-param-type">自定义路径</span>
                    </div>
                  </div>
                  <div className="td-param-tail">
                    <button
                      type="button"
                      className={
                        "td-rule-trigger" +
                        (issue ? " has-error" : badges.length ? " has-rule" : "") +
                        (isOpen ? " is-open" : "")
                      }
                      aria-expanded={isOpen}
                      onClick={(event) => {
                        event.stopPropagation();
                        toggleExpand(path);
                      }}
                    >
                      <span>
                        {issue
                          ? "待修正"
                          : badges.length
                            ? badges.map((b) => b.text).join(" · ")
                            : "配置中"}
                      </span>
                      <ChevronDown
                        size={12}
                        className="td-rule-chevron"
                        aria-hidden="true"
                      />
                    </button>
                  </div>
                </div>
                <div
                  className="td-rule-panel"
                  aria-hidden={!isOpen || undefined}
                  inert={!isOpen ? true : undefined}
                >
                  <div className="td-rule-panel-inner">
                    <InlineRuleEditor
                      path={path}
                      row={undefined}
                      rule={rule}
                      rulesPath={rulesPath}
                      issue={issue}
                      isCustom
                      onUpdate={updateRule}
                      onRemove={removeRule}
                      onCollapse={() => toggleExpand(path)}
                    />
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      ) : (
        <p className="muted small">这个工具没有参数。</p>
      )}
    </section>
  );
}

interface EnabledConversation {
  key: string;
  kind: "group" | "private";
  id: string;
  label: string;
  route: string;
  base: Path;
  config: ObjectValue;
}

/** 全局工具目录模式下的快捷会话授权列表：直接勾选已启用会话的开关。 */
function GlobalScopeAuthorization({
  tool,
  catalog,
  openIn,
  onClose,
}: {
  tool: Tool;
  catalog: Map<string, Tool>;
  openIn?: string[];
  onClose: () => void;
}) {
  const state = useConfig();
  const groups = useGroupNames();

  const enabledList = useMemo<EnabledConversation[]>(() => {
    const items: EnabledConversation[] = [];
    for (const [id, raw] of Object.entries(object(state.draft.groups))) {
      const cfg = object(raw);
      if (cfg.enabled === true) {
        items.push({
          key: "group:" + id,
          kind: "group",
          id,
          label: groupTitle(id, groups),
          route: conversationRoute("group", id),
          base: ["groups", id],
          config: cfg,
        });
      }
    }
    const priv = object(state.draft.private);
    if (priv.enabled === true) {
      items.push({
        key: "private",
        kind: "private",
        id: "",
        label: "私聊",
        route: conversationRoute("private", ""),
        base: ["private"],
        config: priv,
      });
    }
    return items;
  }, [state.draft.groups, state.draft.private, groups]);

  // 配置尚未加载完时回退只读芯片。
  if (!state.loaded) {
    if (!openIn) return null;
    return (
      <section className="drawer-section">
        <h3>已开放于</h3>
        {openIn.length ? (
          <ul className="chips">
            {openIn.map((key) => {
              const scope = accessScope(key, groups);
              return (
                <li key={key}>
                  <a
                    className="chip"
                    href={scope.route}
                    onClick={linkHandler(scope.route, onClose)}
                  >
                    {scope.label}
                  </a>
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="muted small">还没有会话可以调用这个工具。</p>
        )}
      </section>
    );
  }

  const applicableScopes = enabledList.filter((item) => applicable(tool, item.kind));
  const inapplicableCount = enabledList.length - applicableScopes.length;

  const evaluated = applicableScopes.map((item) => ({
    scope: item,
    access: evaluate(state.draft, item.config, item.kind, tool, catalog),
    override: overrideOf(object(item.config.policy), tool.name),
  }));

  const globalBlocker = evaluated.find(
    (entry) =>
      entry.access.blocker && entry.access.blocker.kind !== "requires",
  )?.access.blocker;
  const globalBlockerReason = globalBlocker
    ? evaluated.find((entry) => entry.access.blocker === globalBlocker)?.access.reason
    : "";

  const openCount = evaluated.filter((entry) => entry.access.policyAllowed).length;
  const allOpen =
    applicableScopes.length > 0 && openCount === applicableScopes.length;

  const toggleOne = (scope: EnabledConversation, next: boolean) => {
    const policy = object(scope.config.policy);
    const catAllowed = object(policy.categories)[tool.category] === true;
    const value: Json | undefined = next
      ? catAllowed
        ? undefined
        : true
      : catAllowed
        ? false
        : undefined;
    change([...scope.base, "policy", "tools", tool.name], value);
  };

  const toggleAll = (next: boolean) => {
    const updates: [Path, Json | undefined][] = applicableScopes.map((scope) => {
      const policy = object(scope.config.policy);
      const catAllowed = object(policy.categories)[tool.category] === true;
      const value: Json | undefined = next
        ? catAllowed
          ? undefined
          : true
        : catAllowed
          ? false
          : undefined;
      return [[...scope.base, "policy", "tools", tool.name], value];
    });
    if (updates.length) changeMany(updates);
  };

  return (
    <section className="drawer-section">
      <div className="td-section-head">
        <div className="td-section-title">
          <h3>会话授权</h3>
          <Badge tone={openCount > 0 ? "success" : "neutral"}>
            {openCount} / {applicableScopes.length}
          </Badge>
        </div>
        {applicableScopes.length >= 2 && (
          <Button
            size="sm"
            variant="ghost"
            onClick={() => toggleAll(!allOpen)}
          >
            {allOpen ? "全部关闭" : "全部开放"}
          </Button>
        )}
      </div>

      {globalBlocker && globalBlocker.kind !== "requires" && (
        <Banner
          tone="warning"
          icon={CircleAlert}
          title={globalBlockerReason}
          actions={
            <a
              className="btn btn-sm btn-secondary"
              href={globalBlocker.route}
              onClick={linkHandler(globalBlocker.route, onClose)}
            >
              {globalBlocker.actionLabel}
            </a>
          }
        >
          启用对应全局能力后，下方会话授权将立即生效。
        </Banner>
      )}

      {applicableScopes.length > 0 ? (
        <div className="td-scope-list">
          {evaluated.map(({ scope, access, override }) => {
            const requiresBlocker =
              access.policyAllowed &&
              !access.allowed &&
              access.blocker?.kind === "requires"
                ? access.blocker
                : null;
            const subTone = access.allowed
              ? " is-ok"
              : access.policyAllowed && !access.allowed
                ? " is-warn"
                : "";
            const subText = access.allowed
              ? override === "allow"
                ? "已开放（单独允许）"
                : "已开放（跟随分类）"
              : access.policyAllowed
                ? access.reason
                : override === "deny"
                  ? "未开放（单独禁止）"
                  : "未开放";

            return (
              <div className="td-scope-row" key={scope.key}>
                <QQAvatar
                  kind={scope.kind === "group" ? "group" : "user"}
                  id={scope.id}
                  name={scope.label}
                  size="sm"
                />
                <div className="td-scope-info">
                  <div className="td-scope-name-line">
                    <span className="td-scope-name">{scope.label}</span>
                  </div>
                  <div className={"td-scope-sub" + subTone}>
                    <span>{subText}</span>
                    {requiresBlocker && requiresBlocker.missingTools.length > 0 && (
                      <button
                        type="button"
                        className="td-fix-btn"
                        onClick={() => {
                          changeMany(
                            requiresBlocker.missingTools.map((name) => [
                              [...scope.base, "policy", "tools", name],
                              true,
                            ]),
                          );
                        }}
                      >
                        <Sparkles size={11} aria-hidden="true" />
                        一键开放前置
                      </button>
                    )}
                  </div>
                </div>
                <div className="td-scope-controls">
                  <Tooltip content="前往会话配置参数限制" side="top">
                    <a
                      className="td-scope-jump"
                      href={scope.route}
                      aria-label={`前往 ${scope.label}`}
                      onClick={linkHandler(scope.route, onClose)}
                    >
                      <ArrowUpRight size={15} aria-hidden="true" />
                    </a>
                  </Tooltip>
                  <Switch
                    checked={access.policyAllowed}
                    label={`向 ${scope.label} 开放 ${tool.title}`}
                    onChange={(next) => toggleOne(scope, next)}
                  />
                </div>
              </div>
            );
          })}
        </div>
      ) : (
        <p className="muted small">
          {enabledList.length === 0 ? (
            <>
              暂无已启用的会话，可先前往{" "}
              <a href="/conversations" onClick={linkHandler("/conversations", onClose)}>
                群与私聊
              </a>{" "}
              启用会话。
            </>
          ) : (
            `已启用的 ${enabledList.length} 个会话均不适用于此工具（${toolScopes[tool.scope]}）。`
          )}
        </p>
      )}

      {applicableScopes.length > 0 && inapplicableCount > 0 && (
        <p className="muted tiny">
          另有 {inapplicableCount} 个已启用会话不适用于此工具（{toolScopes[tool.scope]}）。
        </p>
      )}
    </section>
  );
}

const overrides: { value: Override; label: string }[] = [
  { value: "inherit", label: "跟随分类" },
  { value: "allow", label: "允许" },
  { value: "deny", label: "禁止" },
];

/** 工具详情抽屉：顶部说明、会话授权（单会话或全局批量）、合并的参数与行内规则编辑、底栏保存状态。 */
export function ToolDrawer({
  tool,
  categoryLabel,
  onClose,
  context,
  openIn,
  catalog,
}: {
  tool: Tool | null;
  categoryLabel: string;
  onClose: () => void;
  context?: { base: Path; kind: "group" | "private" };
  openIn?: string[];
  catalog: Map<string, Tool>;
}) {
  const state = useConfig();
  const rows = useMemo(
    () => (tool ? parameterRows(tool.parameters, tool.parameters) : []),
    [tool],
  );
  const conversation = context ? object(getAt(state.draft, context.base)) : {};
  const policyPath = context ? [...context.base, "policy"] : null;
  const access =
    tool && context
      ? evaluate(state.draft, conversation, context.kind, tool, catalog)
      : null;

  const ruleCount = useMemo(() => {
    if (!tool || !policyPath) return 0;
    const raw = object(getAt(state.draft, [...policyPath, "parameters", tool.name]));
    return Object.values(raw).filter((item) => hasRuleContent(object(item))).length;
  }, [tool, policyPath, state.draft]);

  const footerMeta = tool
    ? context
      ? ruleCount > 0
        ? `已生效 ${ruleCount} 项参数限制`
        : "点击参数行可添加调用限制"
      : "开关变更自动保存"
    : "";

  return (
    <Dialog
      open={!!tool}
      variant="drawer"
      size="lg"
      className="td-drawer"
      title={tool?.title ?? ""}
      description={
        tool && (
          <span className="td-id-row">
            <code>{tool.name}</code>
            <CopyButton text={tool.name} label="复制工具名" />
          </span>
        )
      }
      footer={
        tool && (
          <div className="td-footer">
            {footerMeta && (
              <span className="td-footer-meta muted tiny">{footerMeta}</span>
            )}
            <span className="grow" />
            <SaveStatus />
            <Button size="sm" onClick={onClose}>
              关闭
            </Button>
          </div>
        )
      }
      onClose={onClose}
      initialFocus={false}
    >
      {tool && (
        <>
          <div className="td-meta-row">
            <Badge>{categoryLabel}</Badge>
            <Badge>{toolScopes[tool.scope]}</Badge>
            {!!tool.requires?.length && (
              <Badge tone="warning">
                依赖 {tool.requires.map((name) => catalog.get(name)?.title ?? name).join("、")}
              </Badge>
            )}
          </div>

          <ToolTopDescription toolName={tool.name} text={tool.description} />

          {context && access && policyPath && (
            <section className="drawer-section">
              <h3>在此会话中</h3>
              <div className="td-context-box">
                <div className="td-context-row">
                  <Segmented
                    label="工具权限"
                    value={overrideOf(object(conversation.policy), tool.name)}
                    options={overrides}
                    onChange={(value) =>
                      change(
                        [...policyPath, "tools", tool.name],
                        value === "inherit" ? undefined : value === "allow",
                      )
                    }
                  />
                  <span className={"perm-effect" + (access.allowed ? " on" : "")}>
                    <StatusDot
                      tone={
                        access.allowed
                          ? access.inactive
                            ? "accent"
                            : "success"
                          : access.policyAllowed
                            ? "warning"
                            : "neutral"
                      }
                    />
                    {access.allowed
                      ? access.inactive
                        ? "启用会话后可调用"
                        : "可以调用"
                      : access.reason}
                  </span>
                </div>

                {!access.allowed &&
                  access.policyAllowed &&
                  access.blocker &&
                  (() => {
                    const blocker = access.blocker;
                    return (
                      <div className="td-blocker-inline">
                        <span className="td-blocker-msg">
                          <CircleAlert size={14} aria-hidden="true" />
                          {access.reason}
                        </span>
                        {blocker.kind === "requires" &&
                        blocker.missingTools.length > 0 ? (
                          <button
                            type="button"
                            className="td-fix-btn"
                            onClick={() =>
                              changeMany(
                                blocker.missingTools.map((name) => [
                                  [...policyPath, "tools", name],
                                  true,
                                ]),
                              )
                            }
                          >
                            <Sparkles size={12} aria-hidden="true" />
                            一键开放前置
                          </button>
                        ) : blocker.kind !== "requires" ? (
                          <a
                            className="td-fix-btn"
                            href={blocker.route}
                            onClick={linkHandler(blocker.route, onClose)}
                          >
                            {blocker.actionLabel}
                            <ArrowUpRight size={12} aria-hidden="true" />
                          </a>
                        ) : null}
                      </div>
                    );
                  })()}
              </div>
            </section>
          )}

          {!context && (
            <GlobalScopeAuthorization
              tool={tool}
              catalog={catalog}
              openIn={openIn}
              onClose={onClose}
            />
          )}

          <MergedParameters tool={tool} rows={rows} policyPath={policyPath} />
        </>
      )}
    </Dialog>
  );
}
