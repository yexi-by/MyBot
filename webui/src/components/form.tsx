import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { ReactNode } from "react";
import { createPortal } from "react-dom";
import { Check, CircleHelp, Dices, Eye, EyeOff, Plus, X } from "lucide-react";
import { ApiError, errorMessage, get } from "../lib/api";
import { change, changeMany, useConfig } from "../lib/config";
import {
  formatBytes,
  formatCompactTokens,
  formatDuration,
  formatNumber,
} from "../lib/format";
import { equal, getAt, object } from "../lib/types";
import type { Json, Path } from "../lib/types";
import { confirm } from "../lib/ui";
import { fieldId, reasoningEffortOptions } from "../schema/fields";
import type {
  FieldDef,
  Option,
  OptionalZeroConfig,
  PresetOption,
  SectionDef,
} from "../schema/fields";
import { Combobox } from "./Combobox";
import {
  Badge,
  Disclosure,
  IconButton,
  Segmented,
  Switch,
  Tooltip,
} from "./primitives";
import { CopyButton } from "./shell";

/* ---------- 内部通用辅助：Portal 定位与数值/时长格式化 ---------- */

/** Portal 落在带 backdrop-filter/transform 的 <dialog> 内时，fixed 定位以 dialog padding-box 为参照。 */
function adjustPosForDialog(
  pos: { left: number; top: number; width: number; maxHeight: number },
  container: Element,
) {
  if (container === document.body) return pos;
  const style = getComputedStyle(container) as CSSStyleDeclaration & {
    webkitBackdropFilter?: string;
  };
  const createsContainingBlock =
    (style.backdropFilter && style.backdropFilter !== "none") ||
    (style.webkitBackdropFilter && style.webkitBackdropFilter !== "none") ||
    style.transform !== "none" ||
    style.filter !== "none" ||
    style.perspective !== "none" ||
    style.contain.includes("paint") ||
    style.contain.includes("layout");
  if (!createsContainingBlock) return pos;
  const rect = container.getBoundingClientRect();
  const bl = parseFloat(style.borderLeftWidth) || 0;
  const bt = parseFloat(style.borderTopWidth) || 0;
  return {
    ...pos,
    left: Math.round(pos.left - rect.left - bl),
    top: Math.round(pos.top - rect.top - bt),
  };
}

const parseNumber = (text: string) =>
  text.trim() === "" ? null : Number(text.trim());

/** 将秒数实时换算为高可读中文时长（≥ 60 秒时展示，如 2700 -> 45 分钟，90 -> 1 分 30 秒）。 */
function formatFriendlyDuration(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 60) return "";
  const total = Math.round(seconds);
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (days > 0) {
    const parts = [`${days} 天`];
    if (hours > 0) parts.push(`${hours} 小时`);
    if (minutes > 0 && hours === 0) parts.push(`${minutes} 分`);
    return parts.join(" ");
  }
  if (hours > 0) {
    const parts = [`${hours} 小时`];
    if (minutes > 0) parts.push(`${minutes} 分`);
    if (secs > 0 && minutes === 0) parts.push(`${secs} 秒`);
    return parts.join(" ");
  }
  if (secs > 0) return `${minutes} 分 ${secs} 秒`;
  return `${minutes} 分钟`;
}

function formatUnitNumber(value: number): string {
  if (!Number.isFinite(value)) return "";
  if (value === 0) return "0";
  const fixed = value.toFixed(6).replace(/(\.\d*?[1-9])0+$|\.0+$/, "$1");
  return fixed === "-0" ? "0" : fixed;
}

/**
 * 数值草稿 Hook：允许退格清空重打而不瞬间写回 null 触发报错；
 * 仅在输入合法数值或失焦时写回，外部值变化（放弃/撤销/切路由）时自动同步。
 */
function useNumericDraft(
  value: Json | undefined,
  onChange: (value: Json) => void,
) {
  const numeric =
    typeof value === "number" && Number.isFinite(value) ? value : null;
  const shown = numeric !== null ? String(numeric) : "";
  const [text, setText] = useState(shown);
  const lastExternal = useRef<number | null>(numeric);
  const focused = useRef(false);

  useEffect(() => {
    const changedExternally = numeric !== lastExternal.current;
    lastExternal.current = numeric;
    setText((current) => {
      if (changedExternally) return shown;
      if (!focused.current) return shown;
      return current;
    });
  }, [numeric, shown]);

  const handleChange = (raw: string) => {
    setText(raw);
    const parsed = parseNumber(raw);
    if (parsed !== null && Number.isFinite(parsed)) {
      lastExternal.current = parsed;
      if (parsed !== numeric) onChange(parsed);
    }
  };

  const handleFocus = () => {
    focused.current = true;
  };

  const handleBlur = () => {
    focused.current = false;
    const parsed = parseNumber(text);
    if (parsed === null || !Number.isFinite(parsed)) {
      if (numeric !== null) {
        lastExternal.current = null;
        onChange(null);
      } else if (text.trim() !== "") {
        setText("");
      }
      return;
    }
    const normalized = String(parsed);
    setText(normalized);
    lastExternal.current = parsed;
    if (parsed !== numeric) onChange(parsed);
  };

  const selectPreset = (presetValue: number) => {
    setText(String(presetValue));
    lastExternal.current = presetValue;
    if (presetValue !== numeric) onChange(presetValue);
  };

  const parsedLive = parseNumber(text);
  const liveNumber =
    parsedLive !== null && Number.isFinite(parsedLive) ? parsedLive : numeric;

  return {
    text,
    numeric,
    liveNumber,
    handleChange,
    handleFocus,
    handleBlur,
    selectPreset,
  };
}

/* ---------- 问号提示与区块头 ---------- */

function HelpTip({ content, label }: { content: ReactNode; label: string }) {
  return (
    <Tooltip content={content} side="top" delayMs={0}>
      <button
        type="button"
        className="help-tip"
        aria-label={label + "说明"}
      >
        <CircleHelp size={14} aria-hidden="true" />
      </button>
    </Tooltip>
  );
}

/** 表单区块头：标题旁可选挂 ? 说明图标与重启生效标识，减少大段灰色副标题噪音。 */
export function SectionHeader({
  title,
  description,
  tooltip,
  restart = false,
  actions,
}: {
  title: ReactNode;
  description?: ReactNode;
  tooltip?: ReactNode;
  restart?: boolean;
  actions?: ReactNode;
}) {
  const tipLabel = typeof title === "string" ? title : "区块";
  return (
    <header className="section-header">
      <div className="grow">
        <div className="section-title-row">
          <h2>{title}</h2>
          {tooltip && <HelpTip content={tooltip} label={tipLabel} />}
          {restart && <span className="field-tag">重启生效</span>}
        </div>
        {description && <p>{description}</p>}
      </div>
      {actions}
    </header>
  );
}

/** 设置行：左侧名称、按需 ? 提示与精简风险提示，右侧控件与错误；窄屏时上下排列。 */
export function FieldShell({
  id,
  label,
  summary,
  tooltip,
  help,
  error,
  dirty = false,
  restart = false,
  keyPath,
  children,
}: {
  id: string;
  label: string;
  summary?: ReactNode;
  tooltip?: ReactNode;
  help?: ReactNode;
  error?: string;
  dirty?: boolean;
  restart?: boolean;
  keyPath?: string;
  children: ReactNode;
}) {
  const note = help ?? summary;
  return (
    <div className={"field" + (error ? " is-invalid" : "")}>
      <div className="field-text">
        <div className="field-head">
          <label className="field-label" htmlFor={id} title={keyPath}>
            {label}
          </label>
          {tooltip && <HelpTip content={tooltip} label={label} />}
          {dirty && (
            <span className="field-dirty" title="尚未保存">
              <span className="sr-only">尚未保存</span>
            </span>
          )}
          {restart && <span className="field-tag">重启生效</span>}
        </div>
        {note && (
          <p className={"field-help" + (!help && summary ? " field-summary" : "")}>
            {note}
          </p>
        )}
      </div>
      <div className="field-control">
        {children}
        {error && (
          <p className="field-error" role="alert">
            {error}
          </p>
        )}
      </div>
    </div>
  );
}

/* ---------- 文本与密钥输入 ---------- */

export function TextInput({
  id,
  value,
  onChange,
  placeholder,
  nullable = false,
  invalid = false,
  mono = false,
}: {
  id: string;
  value: Json | undefined;
  onChange: (value: Json) => void;
  placeholder?: string;
  nullable?: boolean;
  invalid?: boolean;
  mono?: boolean;
}) {
  return (
    <input
      id={id}
      className={"input" + (mono ? " mono" : "")}
      value={typeof value === "string" ? value : ""}
      placeholder={placeholder}
      aria-invalid={invalid || undefined}
      autoComplete="off"
      spellCheck={false}
      onChange={(event) =>
        onChange(nullable && !event.target.value ? null : event.target.value)
      }
    />
  );
}

export function TextareaInput({
  id,
  value,
  onChange,
  placeholder,
  nullable = false,
  invalid = false,
  rows = 3,
}: {
  id: string;
  value: Json | undefined;
  onChange: (value: Json) => void;
  placeholder?: string;
  nullable?: boolean;
  invalid?: boolean;
  rows?: number;
}) {
  return (
    <textarea
      id={id}
      className="input textarea-input"
      rows={rows}
      value={typeof value === "string" ? value : ""}
      placeholder={placeholder}
      aria-invalid={invalid || undefined}
      autoComplete="off"
      onChange={(event) =>
        onChange(nullable && !event.target.value ? null : event.target.value)
      }
    />
  );
}

function randomSecret() {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  return btoa(String.fromCharCode(...bytes))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

export function SecretInput({
  id,
  value,
  onChange,
  generate = false,
  invalid = false,
  label,
}: {
  id: string;
  value: Json | undefined;
  onChange: (value: Json) => void;
  generate?: boolean;
  invalid?: boolean;
  label: string;
}) {
  const [visible, setVisible] = useState(false);
  const current = typeof value === "string" ? value : "";
  return (
    <div className="input-group">
      <input
        id={id}
        className="input mono"
        type={visible ? "text" : "password"}
        value={current}
        aria-invalid={invalid || undefined}
        autoComplete="new-password"
        spellCheck={false}
        onChange={(event) => onChange(event.target.value)}
      />
      <IconButton
        icon={visible ? EyeOff : Eye}
        label={visible ? "隐藏" + label : "显示" + label}
        onClick={() => setVisible(!visible)}
      />
      {current.length > 0 && (
        <CopyButton text={current} label={"复制" + label} size="md" />
      )}
      {generate && (
        <IconButton
          icon={Dices}
          label={"随机生成" + label}
          onClick={async () => {
            if (
              current &&
              !(await confirm({
                title: "生成新的" + label,
                message:
                  "原有" + label + "会被替换，另一端也需要改成新值才能继续连接。",
                confirmLabel: "生成并替换",
                danger: true,
              }))
            )
              return;
            onChange(randomSecret());
            setVisible(true);
          }}
        />
      )}
    </div>
  );
}

/* ---------- 数值、时长、Token 与可选关闭（填 0）语义控件 ---------- */

export function NumberInput({
  id,
  value,
  onChange,
  unit,
  nullable = false,
  invalid = false,
  disabled = false,
  placeholder,
  onFocusChange,
}: {
  id: string;
  value: Json | undefined;
  onChange: (value: Json) => void;
  unit?: string;
  nullable?: boolean;
  invalid?: boolean;
  disabled?: boolean;
  placeholder?: string;
  onFocusChange?: (focused: boolean) => void;
}) {
  const draft = useNumericDraft(value, onChange);
  return (
    <div className={"input-group narrow" + (unit ? " has-suffix" : "")}>
      <input
        id={id}
        className="input num"
        inputMode="decimal"
        value={draft.text}
        disabled={disabled}
        placeholder={placeholder ?? (nullable ? "不限" : undefined)}
        aria-invalid={invalid || undefined}
        autoComplete="off"
        onFocus={() => {
          draft.handleFocus();
          onFocusChange?.(true);
        }}
        onBlur={() => {
          draft.handleBlur();
          onFocusChange?.(false);
        }}
        onChange={(event) => draft.handleChange(event.target.value)}
      />
      {unit && <span className="input-suffix">{unit}</span>}
    </div>
  );
}

/** 秒数时长输入：右侧实时换算友好时长（如 2700 -> = 45 分钟），支持快捷预设胶囊。 */
export function DurationInput({
  id,
  value,
  onChange,
  presets,
  nullable = false,
  invalid = false,
  disabled = false,
  placeholder,
  onFocusChange,
}: {
  id: string;
  value: Json | undefined;
  onChange: (value: Json) => void;
  presets?: readonly PresetOption[];
  nullable?: boolean;
  invalid?: boolean;
  disabled?: boolean;
  placeholder?: string;
  onFocusChange?: (focused: boolean) => void;
}) {
  const draft = useNumericDraft(value, onChange);
  const friendly =
    draft.liveNumber !== null ? formatFriendlyDuration(draft.liveNumber) : "";
  return (
    <div className="semantic-input">
      <div className="semantic-input-row">
        <div className="input-group narrow has-suffix">
          <input
            id={id}
            className="input num"
            inputMode="decimal"
            value={draft.text}
            disabled={disabled}
            placeholder={placeholder ?? (nullable ? "不限" : undefined)}
            aria-invalid={invalid || undefined}
            autoComplete="off"
            onFocus={() => {
              draft.handleFocus();
              onFocusChange?.(true);
            }}
            onBlur={() => {
              draft.handleBlur();
              onFocusChange?.(false);
            }}
            onChange={(event) => draft.handleChange(event.target.value)}
          />
          <span className="input-suffix">秒</span>
        </div>
        {friendly && !disabled && (
          <span className="input-readout num" aria-live="polite">
            = {friendly}
          </span>
        )}
      </div>
      {presets && presets.length > 0 && !disabled && (
        <div className="preset-pills" role="group" aria-label="常用时长预设">
          {presets.map((preset) => (
            <button
              key={preset.value}
              type="button"
              className={
                "preset-pill num" +
                (draft.liveNumber === preset.value ? " active" : "")
              }
              onPointerDown={(event) => event.preventDefault()}
              onClick={() => draft.selectPreset(preset.value)}
            >
              {preset.label}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

/** 大额 Token / 字符数量输入：右侧实时短显（如 400K / 1M），支持快捷预设胶囊。 */
export function TokenInput({
  id,
  value,
  onChange,
  unit = "token",
  presets,
  nullable = false,
  invalid = false,
  disabled = false,
  placeholder,
  onFocusChange,
}: {
  id: string;
  value: Json | undefined;
  onChange: (value: Json) => void;
  unit?: string;
  presets?: readonly PresetOption[];
  nullable?: boolean;
  invalid?: boolean;
  disabled?: boolean;
  placeholder?: string;
  onFocusChange?: (focused: boolean) => void;
}) {
  const draft = useNumericDraft(value, onChange);
  const compact =
    draft.liveNumber !== null && draft.liveNumber >= 1000
      ? formatCompactTokens(draft.liveNumber)
      : "";
  return (
    <div className="semantic-input">
      <div className="semantic-input-row">
        <div className="input-group narrow has-suffix">
          <input
            id={id}
            className="input num"
            inputMode="numeric"
            value={draft.text}
            disabled={disabled}
            placeholder={placeholder ?? (nullable ? "不限" : undefined)}
            aria-invalid={invalid || undefined}
            autoComplete="off"
            onFocus={() => {
              draft.handleFocus();
              onFocusChange?.(true);
            }}
            onBlur={() => {
              draft.handleBlur();
              onFocusChange?.(false);
            }}
            onChange={(event) => draft.handleChange(event.target.value)}
          />
          <span className="input-suffix">{unit}</span>
        </div>
        {compact && !disabled && (
          <span className="input-readout num" aria-live="polite">
            = {compact}
          </span>
        )}
      </div>
      {presets && presets.length > 0 && !disabled && (
        <div className="preset-pills" role="group" aria-label="常用预算预设">
          {presets.map((preset) => (
            <button
              key={preset.value}
              type="button"
              className={
                "preset-pill num" +
                (draft.liveNumber === preset.value ? " active" : "")
              }
              onPointerDown={(event) => event.preventDefault()}
              onClick={() => draft.selectPreset(preset.value)}
            >
              {preset.label}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

/**
 * 可选开关数字控件（由 optionalZero 驱动）：
 * 关闭时写 0 并弱化数值区，打开时自动填入合理默认 defaultOn（或记忆上次非零值）。
 */
export function OptionalNumberInput({
  id,
  label,
  value,
  onChange,
  kind = "number",
  optionalZero,
  unit,
  presets,
  invalid = false,
  placeholder,
}: {
  id: string;
  label: string;
  value: Json | undefined;
  onChange: (value: Json) => void;
  kind?: "number" | "duration" | "tokens";
  optionalZero: OptionalZeroConfig;
  unit?: string;
  presets?: readonly PresetOption[];
  invalid?: boolean;
  placeholder?: string;
}) {
  const numeric =
    typeof value === "number" && Number.isFinite(value) ? value : null;
  const [innerFocused, setInnerFocused] = useState(false);
  const lastOnRef = useRef<number>(
    numeric !== null && numeric > 0 ? numeric : optionalZero.defaultOn,
  );
  useEffect(() => {
    if (numeric !== null && numeric > 0) lastOnRef.current = numeric;
  }, [numeric]);

  const isOff = numeric === 0 && !innerFocused;
  const offLabel = optionalZero.offLabel ?? "关闭";

  const toggle = (enabled: boolean) => {
    setInnerFocused(false);
    if (!enabled) {
      onChange(0);
    } else {
      const next =
        lastOnRef.current > 0 ? lastOnRef.current : optionalZero.defaultOn;
      onChange(next);
    }
  };

  const innerId = isOff ? id + "-value" : id;
  const displayValue = isOff ? lastOnRef.current : value;

  return (
    <div className={"optional-num" + (isOff ? " is-off" : "")}>
      <div className="optional-num-toggle">
        <Switch
          id={isOff ? id : undefined}
          checked={!isOff}
          label={label + (isOff ? "（当前：" + offLabel + "）" : "")}
          onChange={toggle}
        />
        {isOff && <span className="optional-num-badge">{offLabel}</span>}
      </div>
      <div className="optional-num-body" aria-hidden={isOff || undefined}>
        {kind === "duration" ? (
          <DurationInput
            id={innerId}
            value={displayValue}
            onChange={onChange}
            presets={presets}
            invalid={!isOff && invalid}
            disabled={isOff}
            placeholder={placeholder}
            onFocusChange={setInnerFocused}
          />
        ) : kind === "tokens" ? (
          <TokenInput
            id={innerId}
            value={displayValue}
            onChange={onChange}
            unit={unit}
            presets={presets}
            invalid={!isOff && invalid}
            disabled={isOff}
            placeholder={placeholder}
            onFocusChange={setInnerFocused}
          />
        ) : (
          <NumberInput
            id={innerId}
            value={displayValue}
            onChange={onChange}
            unit={unit}
            invalid={!isOff && invalid}
            disabled={isOff}
            placeholder={placeholder}
            onFocusChange={setInnerFocused}
          />
        )}
      </div>
    </div>
  );
}

/* ---------- 字节输入（单位切换守恒换算 + 外部值变更同步单位） ---------- */

const byteUnits = {
  decimal: [
    { label: "KB", size: 1e3 },
    { label: "MB", size: 1e6 },
    { label: "GB", size: 1e9 },
    { label: "TB", size: 1e12 },
  ],
  binary: [
    { label: "KiB", size: 1024 },
    { label: "MiB", size: 1024 ** 2 },
    { label: "GiB", size: 1024 ** 3 },
    { label: "TiB", size: 1024 ** 4 },
  ],
};
function pickUnit(value: number, family: "decimal" | "binary") {
  const units = byteUnits[family];
  for (let i = units.length - 1; i > 0; i--)
    if (value >= units[i].size) return i;
  return 0;
}

/** 字节值以 KB/MB/GB 等单位编辑，保存时仍为整数字节；切换单位按字节守恒换算。 */
export function ByteInput({
  id,
  value,
  onChange,
  family = "decimal",
  invalid = false,
  label,
}: {
  id: string;
  value: Json | undefined;
  onChange: (value: Json) => void;
  family?: "decimal" | "binary";
  invalid?: boolean;
  label: string;
}) {
  const bytes =
    typeof value === "number" && Number.isFinite(value) ? value : null;
  const units = byteUnits[family];
  const [unit, setUnit] = useState(() => pickUnit(bytes ?? 0, family));
  const [text, setText] = useState(() =>
    bytes === null ? "" : formatUnitNumber(bytes / units[unit].size),
  );
  const lastCommittedRef = useRef<number | null>(bytes);
  const lastFamilyRef = useRef(family);
  const focusedRef = useRef(false);

  useEffect(() => {
    const familyChanged = family !== lastFamilyRef.current;
    const bytesChangedExternally = bytes !== lastCommittedRef.current;
    lastFamilyRef.current = family;
    lastCommittedRef.current = bytes;
    if (familyChanged || bytesChangedExternally) {
      const nextUnit = pickUnit(bytes ?? 0, family);
      setUnit(nextUnit);
      setText(
        bytes === null ? "" : formatUnitNumber(bytes / byteUnits[family][nextUnit].size),
      );
      return;
    }
    if (!focusedRef.current) {
      setText(bytes === null ? "" : formatUnitNumber(bytes / units[unit].size));
    }
  }, [bytes, family, unit, units]);

  const commit = (raw: string, index: number, allowNull: boolean) => {
    const parsed = parseNumber(raw);
    if (parsed === null || !Number.isFinite(parsed)) {
      if (allowNull && bytes !== null) {
        lastCommittedRef.current = null;
        onChange(null);
      }
      return;
    }
    const nextBytes = Math.round(parsed * units[index].size);
    lastCommittedRef.current = nextBytes;
    if (nextBytes !== bytes) onChange(nextBytes);
  };

  return (
    <div className="input-group narrow">
      <input
        id={id}
        className="input num"
        inputMode="decimal"
        value={text}
        aria-invalid={invalid || undefined}
        autoComplete="off"
        onFocus={() => {
          focusedRef.current = true;
        }}
        onBlur={() => {
          focusedRef.current = false;
          commit(text, unit, true);
        }}
        onChange={(event) => {
          const raw = event.target.value;
          setText(raw);
          commit(raw, unit, false);
        }}
      />
      <Combobox
        className="unit-select"
        label={label + "单位"}
        value={String(unit)}
        options={units.map((item, index) => ({
          value: String(index),
          label: item.label,
        }))}
        onChange={(next) => {
          const nextIndex = Number(next);
          if (!Number.isInteger(nextIndex) || !units[nextIndex]) return;
          setUnit(nextIndex);
          // 切换单位按当前字节值守恒换算展示数字，绝不放大或缩小真实字节数。
          const currentBytes =
            bytes !== null
              ? bytes
              : (() => {
                  const parsed = parseNumber(text);
                  return parsed !== null && Number.isFinite(parsed)
                    ? Math.round(parsed * units[unit].size)
                    : null;
                })();
          if (currentBytes !== null) {
            setText(formatUnitNumber(currentBytes / units[nextIndex].size));
          }
        }}
      />
    </div>
  );
}

/* ---------- 阶梯分段控件（含思考等级专用组件） ---------- */

interface ThumbBox {
  left: number;
  top: number;
  width: number;
  height: number;
}

function StepSegmented({
  id,
  label,
  value,
  options,
  onChange,
  nullable = false,
  invalid = false,
}: {
  id?: string;
  label: string;
  value: Json | undefined;
  options: readonly Option[];
  onChange: (value: Json) => void;
  nullable?: boolean;
  invalid?: boolean;
}) {
  const baseId = useId();
  const rootRef = useRef<HTMLDivElement>(null);
  const btnRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const [thumb, setThumb] = useState<ThumbBox | null>(null);
  const [animated, setAnimated] = useState(false);

  const current = typeof value === "string" ? value : "";
  const activeIndex = options.findIndex((option) => option.value === current);
  const focusableIndex = activeIndex >= 0 ? activeIndex : 0;

  const measure = useCallback(() => {
    const el = activeIndex >= 0 ? btnRefs.current[activeIndex] : null;
    if (!el || el.offsetWidth === 0) {
      setThumb(null);
      return;
    }
    const next: ThumbBox = {
      left: el.offsetLeft,
      top: el.offsetTop,
      width: el.offsetWidth,
      height: el.offsetHeight,
    };
    setThumb((prev) => {
      if (
        prev &&
        prev.left === next.left &&
        prev.top === next.top &&
        prev.width === next.width &&
        prev.height === next.height
      ) {
        return prev;
      }
      if (prev && !animated) setAnimated(true);
      return next;
    });
  }, [activeIndex, animated]);

  useLayoutEffect(() => {
    measure();
  }, [measure, options]);

  useEffect(() => {
    const root = rootRef.current;
    if (!root || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(root);
    const activeEl = activeIndex >= 0 ? btnRefs.current[activeIndex] : null;
    if (activeEl) observer.observe(activeEl);
    return () => observer.disconnect();
  }, [measure, activeIndex]);

  const commit = (raw: string) => {
    if (!animated) setAnimated(true);
    onChange(nullable && raw === "" ? null : raw);
  };

  const selectByIndex = (nextIndex: number) => {
    if (!options.length) return;
    const clamped =
      ((nextIndex % options.length) + options.length) % options.length;
    const target = options[clamped];
    if (!target) return;
    commit(target.value);
    btnRefs.current[clamped]?.focus();
  };

  return (
    <div
      ref={rootRef}
      id={id}
      className={[
        "segmented",
        "segmented-sm",
        "step-segmented",
        thumb ? "has-thumb" : "",
        invalid ? "is-invalid" : "",
      ]
        .filter(Boolean)
        .join(" ")}
      role="radiogroup"
      aria-label={label}
      aria-invalid={invalid || undefined}
      onKeyDown={(event) => {
        if (!options.length) return;
        const curr = activeIndex >= 0 ? activeIndex : 0;
        if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
          event.preventDefault();
          selectByIndex(curr - 1);
        } else if (event.key === "ArrowRight" || event.key === "ArrowDown") {
          event.preventDefault();
          selectByIndex(curr + 1);
        } else if (event.key === "Home") {
          event.preventDefault();
          selectByIndex(0);
        } else if (event.key === "End") {
          event.preventDefault();
          selectByIndex(options.length - 1);
        }
      }}
    >
      {thumb && (
        <span
          aria-hidden="true"
          className={"segmented-thumb" + (animated ? " is-animated" : "")}
          style={{
            width: thumb.width,
            height: thumb.height,
            transform: `translate3d(${thumb.left}px, ${thumb.top}px, 0)`,
          }}
        />
      )}
      {options.map((option, index) => {
        const isActive = option.value === current;
        const button = (
          <button
            key={option.value}
            id={baseId + "-" + index}
            ref={(el) => {
              btnRefs.current[index] = el;
            }}
            type="button"
            role="radio"
            aria-checked={isActive}
            tabIndex={index === focusableIndex ? 0 : -1}
            className={isActive ? "active" : ""}
            onClick={() => commit(option.value)}
          >
            {option.label}
          </button>
        );
        return option.tooltip ? (
          <Tooltip
            key={option.value}
            content={option.tooltip}
            side="top"
            delayMs={80}
          >
            {button}
          </Tooltip>
        ) : (
          button
        );
      })}
    </div>
  );
}

/** 思考等级紧凑中文阶梯分段控件（原生值放 hover 提示，供主模型与回落链复用）。 */
export function ReasoningEffortControl({
  id,
  value,
  onChange,
  invalid = false,
}: {
  id?: string;
  value: Json | undefined;
  onChange: (value: Json) => void;
  invalid?: boolean;
}) {
  return (
    <StepSegmented
      id={id}
      label="思考等级"
      value={value}
      options={reasoningEffortOptions}
      onChange={onChange}
      nullable
      invalid={invalid}
    />
  );
}

/* ---------- 上下文阈值分布可视化轨道（ContextThresholdBar） ---------- */

export interface ContextThresholdBarProps {
  /** 模型总上下文预算（token）；未提供或 ≤ 0 时仅展示百分比。 */
  maxTokens?: number;
  /** 压缩目标比例（默认 35）。 */
  targetPercent: number;
  /** 瘦身免压缩回落线（默认 45）。 */
  pruneReliefPercent: number;
  /** 临期预压缩触发比例（默认 60）。 */
  preExpiryPercent?: number | null;
  /** 临期预压缩是否开启（pre_expiry_compact_seconds > 0）。 */
  preExpiryEnabled?: boolean;
  /** 压缩触发比例（默认 80）。 */
  triggerPercent: number;
  /** 紧凑模式，供卡片内或窄容器复用。 */
  compact?: boolean;
  className?: string;
}

const clampPct = (n: number) =>
  Number.isFinite(n) ? Math.min(100, Math.max(0, n)) : 0;

/** 0–100% 彩色分段刻度轨道，直观标出目标 / 瘦身 / 临期 / 触发四条阈值与对应实际 token 数。 */
export function ContextThresholdBar({
  maxTokens = 0,
  targetPercent,
  pruneReliefPercent,
  preExpiryPercent = 60,
  preExpiryEnabled = true,
  triggerPercent,
  compact = false,
  className = "",
}: ContextThresholdBarProps) {
  const target = clampPct(targetPercent);
  const prune = clampPct(pruneReliefPercent);
  const preExpiry =
    preExpiryPercent !== null && preExpiryPercent !== undefined
      ? clampPct(preExpiryPercent)
      : null;
  const trigger = clampPct(triggerPercent);
  const invalidOrder = target >= trigger;
  const hasBudget = Number.isFinite(maxTokens) && maxTokens > 0;

  const tokenText = (pct: number) =>
    hasBudget ? formatCompactTokens(Math.floor((maxTokens * pct) / 100)) : "";

  // 计算不重叠的着色区间（依次为安全保留区 / 瘦身回落区 / 临期缓冲区 / 预警区 / 触发压缩区）
  const p1 = Math.min(target, trigger);
  const p2 = Math.max(p1, Math.min(prune, trigger));
  const p3 =
    preExpiryEnabled && preExpiry !== null
      ? Math.max(p2, Math.min(preExpiry, trigger))
      : p2;
  const p4 = Math.max(p3, trigger);

  const zones = [
    { key: "target", from: 0, to: p1, cls: "ctx-zone-target" },
    { key: "prune", from: p1, to: p2, cls: "ctx-zone-prune" },
    { key: "pre", from: p2, to: p3, cls: "ctx-zone-pre" },
    { key: "warn", from: p3, to: p4, cls: "ctx-zone-warn" },
    { key: "trigger", from: p4, to: 100, cls: "ctx-zone-trigger" },
  ].filter((z) => z.to > z.from);

  const markers = [
    {
      key: "target",
      label: "目标",
      pct: target,
      tone: "target",
      enabled: true,
      tip: `压缩目标 ${target}%${hasBudget ? " · " + tokenText(target) + " token" : ""}（压缩后尽量保留到该水位以下）`,
    },
    {
      key: "prune",
      label: "瘦身",
      pct: prune,
      tone: "prune",
      enabled: true,
      tip: `瘦身免压缩回落线 ${prune}%${hasBudget ? " · " + tokenText(prune) + " token" : ""}（无损瘦身可压回此线以下时免去摘要）`,
    },
    ...(preExpiry !== null
      ? [
          {
            key: "pre",
            label: "临期",
            pct: preExpiry,
            tone: "pre",
            enabled: preExpiryEnabled,
            tip: preExpiryEnabled
              ? `临期预压缩触发 ${preExpiry}%${hasBudget ? " · " + tokenText(preExpiry) + " token" : ""}（空闲达等待时长时自动预压缩）`
              : `临期预压缩当前已关闭（预设触发线 ${preExpiry}%）`,
          },
        ]
      : []),
    {
      key: "trigger",
      label: "触发",
      pct: trigger,
      tone: "trigger",
      enabled: true,
      tip: `压缩触发 ${trigger}%${hasBudget ? " · " + tokenText(trigger) + " token" : ""}（达到该水位立即触发轮内摘要压缩）`,
    },
  ];

  return (
    <div
      className={[
        "ctx-bar",
        compact ? "ctx-bar-compact" : "",
        invalidOrder ? "is-invalid" : "",
        className,
      ]
        .filter(Boolean)
        .join(" ")}
      role="region"
      aria-label="上下文压缩阈值分布"
    >
      <div className="ctx-bar-head">
        <span className="ctx-bar-title">上下文阈值刻度</span>
        <span className="ctx-bar-meta num">
          {invalidOrder ? (
            <span className="danger-text">目标比例须小于触发比例</span>
          ) : hasBudget ? (
            <>预算 {formatCompactTokens(maxTokens)} token</>
          ) : (
            "0% — 100%"
          )}
        </span>
      </div>

      <div className="ctx-bar-track-wrap">
        <div className="ctx-bar-track" aria-hidden="true">
          {zones.map((zone) => (
            <span
              key={zone.key}
              className={"ctx-bar-zone " + zone.cls}
              style={{
                left: `${zone.from}%`,
                width: `${zone.to - zone.from}%`,
              }}
            />
          ))}
        </div>
        {markers.map((marker) => (
          <Tooltip key={marker.key} content={marker.tip} side="top" delayMs={0}>
            <span
              className={[
                "ctx-bar-tick",
                "ctx-tone-" + marker.tone,
                !marker.enabled ? "is-muted" : "",
              ]
                .filter(Boolean)
                .join(" ")}
              style={{ left: `${marker.pct}%` }}
              tabIndex={0}
              role="note"
              aria-label={marker.tip}
            />
          </Tooltip>
        ))}
      </div>

      <div className="ctx-bar-legend">
        {markers.map((marker) => (
          <Tooltip key={marker.key} content={marker.tip} side="top" delayMs={80}>
            <span
              className={
                "ctx-legend-item" + (!marker.enabled ? " is-muted" : "")
              }
            >
              <span
                className={"ctx-legend-dot ctx-tone-" + marker.tone}
                aria-hidden="true"
              />
              <span className="ctx-legend-name">{marker.label}</span>
              <span className="ctx-legend-val num">
                {marker.enabled ? (
                  <>
                    {marker.pct}%
                    {hasBudget && (
                      <span className="ctx-legend-tok">
                        {" "}
                        · {tokenText(marker.pct)}
                      </span>
                    )}
                  </>
                ) : (
                  "已关闭"
                )}
              </span>
            </span>
          </Tooltip>
        ))}
      </div>
    </div>
  );
}

/* ---------- 标签输入（修复非前缀高亮 Enter、逗号开关、无失焦误写、Portal 定位） ---------- */

function display(item: Json) {
  return typeof item === "string" ? item : JSON.stringify(item);
}

export function TagInput({
  id,
  value,
  onChange,
  placeholder = "输入后按回车添加",
  typed = false,
  splitComma = true,
  suggestions = [],
  describe,
  invalid = false,
}: {
  id: string;
  value: Json | undefined;
  onChange: (value: Json) => void;
  placeholder?: string;
  typed?: boolean;
  /** 是否按中英文逗号自动切分；命令参数（args）传 false 避免拆分 --tools=a,b。 */
  splitComma?: boolean;
  suggestions?: Option[];
  describe?: (item: Json) => string | undefined;
  invalid?: boolean;
}) {
  const entries = Array.isArray(value) ? value : [];
  const [input, setInput] = useState("");
  const [focused, setFocused] = useState(false);
  const [dismissed, setDismissed] = useState(false);
  const [active, setActive] = useState(0);
  const [popupPos, setPopupPos] = useState<{
    left: number;
    top: number;
    width: number;
    maxHeight: number;
  } | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const popupRef = useRef<HTMLUListElement>(null);
  const listId = useId();

  const parse = (source: string): Json => {
    if (!typed) return source;
    try {
      return JSON.parse(source) as Json;
    } catch {
      return source;
    }
  };
  const add = (sources: string[]) => {
    const next = [...entries];
    for (const source of sources.map((item) => item.trim()).filter(Boolean)) {
      const item = parse(source);
      if (
        !next.some((entry) => JSON.stringify(entry) === JSON.stringify(item))
      )
        next.push(item);
    }
    if (next.length !== entries.length) onChange(next);
    setInput("");
    setActive(0);
    setDismissed(false);
  };

  const query = input.trim().toLowerCase();
  const matches = useMemo(
    () =>
      suggestions
        .filter(
          (option) => !entries.some((entry) => display(entry) === option.value),
        )
        .filter(
          (option) =>
            !query ||
            option.value.toLowerCase().includes(query) ||
            option.label.toLowerCase().includes(query),
        )
        .slice(0, 12),
    [suggestions, entries, query],
  );

  const safeActive =
    matches.length > 0 ? Math.min(active, matches.length - 1) : -1;
  const open = focused && !dismissed && matches.length > 0;

  useLayoutEffect(() => {
    if (!open) {
      setPopupPos(null);
      return;
    }
    let frame = 0;
    const place = () => {
      const anchor = rootRef.current;
      const panel = popupRef.current;
      if (!anchor || !panel) return;
      const rect = anchor.getBoundingClientRect();
      const viewport = window.visualViewport;
      const viewLeft = viewport?.offsetLeft ?? 0;
      const viewTop = viewport?.offsetTop ?? 0;
      const viewWidth = viewport?.width ?? document.documentElement.clientWidth;
      const viewHeight = viewport?.height ?? window.innerHeight;
      if (
        rect.bottom <= viewTop ||
        rect.top >= viewTop + viewHeight ||
        rect.right <= viewLeft ||
        rect.left >= viewLeft + viewWidth
      ) {
        setFocused(false);
        return;
      }
      const margin = 10;
      const gap = 6;
      const width = Math.min(
        Math.max(rect.width, 240),
        Math.min(440, viewWidth - margin * 2),
      );
      const above = Math.max(0, rect.top - viewTop - margin - gap);
      const below = Math.max(
        0,
        viewTop + viewHeight - rect.bottom - margin - gap,
      );
      const desired = Math.min(280, panel.scrollHeight + 2 || 200);
      const upwards = below < desired && above > below;
      const maxHeight = Math.min(280, upwards ? above : below);
      const left = Math.max(
        viewLeft + margin,
        Math.min(rect.left, viewLeft + viewWidth - width - margin),
      );
      const top = upwards
        ? rect.top - gap - Math.min(desired, maxHeight)
        : rect.bottom + gap;
      const portalTarget = anchor.closest("dialog") ?? document.body;
      const next = adjustPosForDialog(
        { left, top, width, maxHeight },
        portalTarget,
      );
      setPopupPos((curr) =>
        curr &&
        curr.left === next.left &&
        curr.top === next.top &&
        curr.width === next.width &&
        curr.maxHeight === next.maxHeight
          ? curr
          : next,
      );
    };
    const schedule = (event?: Event) => {
      if (
        event?.target instanceof Node &&
        popupRef.current?.contains(event.target)
      )
        return;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(place);
    };
    place();
    const observer = new ResizeObserver(() => schedule());
    if (rootRef.current) observer.observe(rootRef.current);
    if (popupRef.current) observer.observe(popupRef.current);
    window.addEventListener("resize", schedule);
    document.addEventListener("scroll", schedule, true);
    window.visualViewport?.addEventListener("resize", schedule);
    window.visualViewport?.addEventListener("scroll", schedule);
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      window.removeEventListener("resize", schedule);
      document.removeEventListener("scroll", schedule, true);
      window.visualViewport?.removeEventListener("resize", schedule);
      window.visualViewport?.removeEventListener("scroll", schedule);
    };
  }, [open, matches.length]);

  const splitPattern = splitComma ? /[\n,，]/ : /\n/;

  return (
    <div
      ref={rootRef}
      className={"tag-input" + (invalid ? " is-invalid" : "")}
    >
      {entries.map((item, index) => {
        const note = describe?.(item);
        return (
          <span className="tag" key={display(item) + index}>
            <span className="tag-text">{display(item)}</span>
            {note && <span className="tag-note">{note}</span>}
            <button
              type="button"
              aria-label={"移除 " + display(item)}
              onClick={() => onChange(entries.filter((_, i) => i !== index))}
            >
              <X size={12} aria-hidden="true" />
            </button>
          </span>
        );
      })}
      <span className="tag-entry">
        <input
          id={id}
          value={input}
          placeholder={entries.length ? "" : placeholder}
          autoComplete="off"
          spellCheck={false}
          role="combobox"
          aria-expanded={open}
          aria-controls={open ? listId : undefined}
          aria-activedescendant={
            open && safeActive >= 0 ? listId + "-" + safeActive : undefined
          }
          aria-autocomplete="list"
          onFocus={() => {
            setFocused(true);
            setDismissed(false);
          }}
          onBlur={() => {
            // 失焦仅关闭候选弹层，绝不静默把未确认残词写入配置。
            setFocused(false);
          }}
          onChange={(event) => {
            setActive(0);
            setDismissed(false);
            const text = event.target.value;
            if (splitPattern.test(text)) add(text.split(splitPattern));
            else setInput(text);
          }}
          onKeyDown={(event) => {
            if (event.nativeEvent.isComposing) return;
            if (event.key === "Enter") {
              event.preventDefault();
              if (open && safeActive >= 0 && matches[safeActive]) {
                add([matches[safeActive].value]);
              } else if (input.trim()) {
                add([input]);
              }
            } else if (event.key === "Backspace" && !input && entries.length) {
              onChange(entries.slice(0, -1));
            } else if (
              open &&
              (event.key === "ArrowDown" || event.key === "ArrowUp")
            ) {
              event.preventDefault();
              const step = event.key === "ArrowDown" ? 1 : -1;
              setActive((current) => {
                const baseIdx = Math.min(current, matches.length - 1);
                return (baseIdx + step + matches.length) % matches.length;
              });
            } else if (event.key === "Escape" && open) {
              event.preventDefault();
              event.stopPropagation();
              setDismissed(true);
            }
          }}
        />
      </span>
      {open &&
        typeof document !== "undefined" &&
        createPortal(
          <ul
            ref={popupRef}
            className={
              "tag-suggestions" + (!popupPos ? " positioning" : "")
            }
            id={listId}
            role="listbox"
            style={
              popupPos
                ? {
                    left: popupPos.left,
                    top: popupPos.top,
                    width: popupPos.width,
                    maxHeight: popupPos.maxHeight,
                  }
                : undefined
            }
          >
            {matches.map((option, index) => (
              <li
                key={option.value}
                id={listId + "-" + index}
                role="option"
                aria-selected={index === safeActive}
                className={index === safeActive ? "active" : ""}
                onPointerDown={(event) => event.preventDefault()}
                onPointerMove={() => setActive(index)}
                onClick={() => add([option.value])}
              >
                <span className="mono">{option.value}</span>
                {option.label !== option.value && (
                  <span className="muted">{option.label}</span>
                )}
              </li>
            ))}
          </ul>,
          rootRef.current?.closest("dialog") ?? document.body,
        )}
    </div>
  );
}

/* ---------- 键值对输入（按 Key 名智能默认掩码 + 单行独立眼睛 + 支持编辑已有 Key） ---------- */

const reservedKeys = ["__proto__", "constructor", "prototype"];
const sensitiveKeyPattern = /key|token|secret|auth|pass/i;
const isSensitiveKey = (name: string) => sensitiveKeyPattern.test(name);

export function KeyValueInput({
  id,
  value,
  onChange,
  keyPlaceholder = "名称",
}: {
  id: string;
  value: Json | undefined;
  onChange: (value: Json) => void;
  keyPlaceholder?: string;
}) {
  const data = object(value);
  const [newKey, setNewKey] = useState("");
  const [newText, setNewText] = useState("");
  const [newMaskOverride, setNewMaskOverride] = useState<boolean | null>(null);
  const [rowVisibility, setRowVisibility] = useState<Record<string, boolean>>(
    {},
  );
  const [keyDrafts, setKeyDrafts] = useState<Record<string, string>>({});
  const [renameError, setRenameError] = useState<Record<string, string>>({});

  const name = newKey.trim();
  const problem = !name
    ? ""
    : reservedKeys.includes(name)
      ? "不能使用这个名称"
      : Object.hasOwn(data, name)
        ? "名称已存在"
        : "";

  const isRowVisible = (entry: string) =>
    Object.hasOwn(rowVisibility, entry)
      ? rowVisibility[entry]
      : !isSensitiveKey(entry);

  const newRowVisible =
    newMaskOverride !== null ? newMaskOverride : !isSensitiveKey(newKey);

  const add = () => {
    if (!name || problem) return;
    const next = { ...data };
    Object.defineProperty(next, name, {
      value: newText,
      enumerable: true,
      writable: true,
      configurable: true,
    });
    onChange(next);
    setNewKey("");
    setNewText("");
    setNewMaskOverride(null);
  };

  const commitRename = (originalKey: string) => {
    if (!Object.hasOwn(keyDrafts, originalKey)) return;
    const trimmed = keyDrafts[originalKey].trim();
    const clearDraft = () => {
      setKeyDrafts((curr) => {
        const next = { ...curr };
        delete next[originalKey];
        return next;
      });
      setRenameError((curr) => {
        if (!Object.hasOwn(curr, originalKey)) return curr;
        const next = { ...curr };
        delete next[originalKey];
        return next;
      });
    };
    if (!trimmed || trimmed === originalKey) {
      clearDraft();
      return;
    }
    if (reservedKeys.includes(trimmed)) {
      setRenameError((curr) => ({ ...curr, [originalKey]: "不能使用这个名称" }));
      return;
    }
    if (Object.hasOwn(data, trimmed)) {
      setRenameError((curr) => ({ ...curr, [originalKey]: "名称已存在" }));
      return;
    }
    // 保持原有字段顺序重建对象
    const next: Record<string, Json> = {};
    for (const [k, v] of Object.entries(data)) {
      const targetKey = k === originalKey ? trimmed : k;
      Object.defineProperty(next, targetKey, {
        value: v,
        enumerable: true,
        writable: true,
        configurable: true,
      });
    }
    setRowVisibility((curr) => {
      if (!Object.hasOwn(curr, originalKey)) return curr;
      const copy = { ...curr };
      delete copy[originalKey];
      return copy;
    });
    clearDraft();
    onChange(next);
  };

  const entries = Object.entries(data);

  return (
    <div className="kv">
      {(entries.length > 0 || newKey.length > 0 || newText.length > 0) && (
        <div className="kv-head">
          <span className="muted tiny">
            {entries.length > 0
              ? `已添加 ${entries.length} 项（含密钥关键字的项默认遮罩）`
              : "输入名称和值后按回车或点右侧添加"}
          </span>
        </div>
      )}
      {entries.map(([entry, item]) => {
        const visible = isRowVisible(entry);
        const draftKey = Object.hasOwn(keyDrafts, entry)
          ? keyDrafts[entry]
          : entry;
        const rowErr = renameError[entry] ?? "";
        return (
          <div className="kv-item" key={entry}>
            <div className="kv-row">
              <input
                className="input mono kv-key-input"
                value={draftKey}
                aria-label={"编辑名称 " + entry}
                aria-invalid={!!rowErr || undefined}
                autoComplete="off"
                spellCheck={false}
                onChange={(event) => {
                  const nextVal = event.target.value;
                  setKeyDrafts((curr) => ({ ...curr, [entry]: nextVal }));
                  const trimmed = nextVal.trim();
                  let err = "";
                  if (trimmed && trimmed !== entry) {
                    if (reservedKeys.includes(trimmed)) err = "不能使用这个名称";
                    else if (Object.hasOwn(data, trimmed)) err = "名称已存在";
                  }
                  setRenameError((curr) => ({ ...curr, [entry]: err }));
                }}
                onBlur={() => commitRename(entry)}
                onKeyDown={(event) => {
                  if (event.key === "Enter") {
                    event.preventDefault();
                    commitRename(entry);
                  } else if (event.key === "Escape") {
                    event.stopPropagation();
                    setKeyDrafts((curr) => {
                      const copy = { ...curr };
                      delete copy[entry];
                      return copy;
                    });
                    setRenameError((curr) => {
                      const copy = { ...curr };
                      delete copy[entry];
                      return copy;
                    });
                  }
                }}
              />
              <input
                className="input mono"
                type={visible ? "text" : "password"}
                aria-label={entry + " 的值"}
                value={typeof item === "string" ? item : JSON.stringify(item)}
                autoComplete="new-password"
                spellCheck={false}
                onChange={(event) =>
                  onChange({ ...data, [entry]: event.target.value })
                }
              />
              <IconButton
                icon={visible ? EyeOff : Eye}
                label={(visible ? "隐藏 " : "显示 ") + entry + " 的值"}
                onClick={() =>
                  setRowVisibility((curr) => ({ ...curr, [entry]: !visible }))
                }
              />
              <IconButton
                icon={X}
                label={"删除 " + entry}
                onClick={() => {
                  const next = { ...data };
                  delete next[entry];
                  onChange(next);
                }}
              />
            </div>
            {rowErr && <p className="field-error">{rowErr}</p>}
          </div>
        );
      })}
      <div className="kv-row kv-new">
        <input
          id={id}
          className="input mono"
          placeholder={keyPlaceholder}
          value={newKey}
          aria-label="新增项名称"
          aria-invalid={!!problem || undefined}
          autoComplete="off"
          spellCheck={false}
          onChange={(event) => setNewKey(event.target.value)}
          onKeyDown={(event) => event.key === "Enter" && add()}
        />
        <input
          className="input mono"
          placeholder="值"
          type={newRowVisible ? "text" : "password"}
          value={newText}
          aria-label="新增项的值"
          autoComplete="new-password"
          spellCheck={false}
          onChange={(event) => setNewText(event.target.value)}
          onKeyDown={(event) => event.key === "Enter" && add()}
        />
        <IconButton
          icon={newRowVisible ? EyeOff : Eye}
          label={newRowVisible ? "遮罩新增值" : "显示新增值"}
          onClick={() => setNewMaskOverride(!newRowVisible)}
        />
        <IconButton
          icon={Plus}
          label="添加"
          onClick={add}
          disabled={!name || !!problem}
        />
      </div>
      {problem && <p className="field-error">{problem}</p>}
    </div>
  );
}

/* ---------- 多选芯片、模型选择器、服务商选择器 ---------- */

export function ChecksInput({
  id,
  value,
  onChange,
  options,
  nullable = false,
}: {
  id: string;
  value: Json | undefined;
  onChange: (value: Json) => void;
  options: Option[];
  nullable?: boolean;
}) {
  const selected = new Set(Array.isArray(value) ? value.map(String) : []);
  return (
    <div className="checks" id={id} role="group">
      {options.map((option) => {
        const on = selected.has(option.value);
        return (
          <button
            key={option.value}
            type="button"
            className={"check-chip" + (on ? " on" : "")}
            aria-pressed={on}
            onClick={() => {
              const next = new Set(selected);
              if (on) next.delete(option.value);
              else next.add(option.value);
              const ordered = options
                .map((item) => item.value)
                .filter((item) => next.has(item));
              onChange(nullable && ordered.length === 0 ? null : ordered);
            }}
          >
            {on && <Check size={14} aria-hidden="true" />}
            {option.label}
          </button>
        );
      })}
    </div>
  );
}

export function ModelPicker({
  id,
  providerId,
  imageMode = false,
  mediaMode,
  value,
  onChange,
  invalid = false,
}: {
  id: string;
  providerId: string;
  imageMode?: boolean;
  mediaMode?: "image" | "video";
  value: string;
  onChange: (value: Json) => void;
  invalid?: boolean;
}) {
  const saved = useConfig().base;
  const activeMediaMode: "image" | "video" | null =
    mediaMode ?? (imageMode ? "image" : null);
  const canLoad = activeMediaMode
    ? Boolean(String(getAt(saved, [activeMediaMode, "base_url"]) ?? "").trim())
    : Boolean(providerId);
  const [models, setModels] = useState<string[]>([]);
  const [status, setStatus] = useState<{
    tone: "ok" | "error" | "idle";
    text: string;
  }>({
    tone: "idle",
    text: "",
  });
  const [loading, setLoading] = useState(false);
  const ticket = useRef(0);
  const load = async (refresh = false) => {
    const current = ++ticket.current;
    if (!canLoad) {
      setLoading(false);
      return;
    }
    setLoading(true);
    try {
      const endpoint =
        activeMediaMode === "image"
          ? "/api/image/models"
          : activeMediaMode === "video"
            ? "/api/video/models"
            : "/api/providers/" + encodeURIComponent(providerId) + "/models";
      const result = await get<{ models: string[] }>(
        endpoint + (refresh ? "?refresh=true" : ""),
      );
      if (current !== ticket.current) return;
      const sorted = [...new Set(result.models)].sort((a, b) =>
        a.localeCompare(b),
      );
      setModels(sorted);
      setStatus({
        tone: "ok",
        text: sorted.length
          ? "已读取 " + formatNumber(sorted.length) + " 个模型"
          : "接口没有返回模型，可直接输入",
      });
    } catch (error) {
      if (current !== ticket.current) return;
      setStatus({
        tone: "error",
        text:
          error instanceof ApiError && error.status === 404
            ? "服务商保存后才能读取模型列表"
            : "无法读取模型列表：" +
              errorMessage(error) +
              "。仍可直接输入模型名称",
      });
    } finally {
      if (current === ticket.current) setLoading(false);
    }
  };
  // 接口地址、密钥等保存后重新读取（跳过服务端缓存），新建的服务商保存后也会自动读取。
  const savedKey = JSON.stringify(
    activeMediaMode
      ? ["protocol", "base_url", "api_key", "proxy", "timeout"].map((key) =>
          getAt(saved, [activeMediaMode, key]),
        )
      : ["protocol", "base_url", "api_key", "proxy", "timeout"].map((key) =>
          getAt(saved, ["providers", providerId, key]),
        ),
  );
  const targetKey = activeMediaMode ? `__${activeMediaMode}__` : providerId;
  const lastTarget = useRef<string | null>(null);
  useEffect(() => {
    const sameTarget = lastTarget.current === targetKey;
    lastTarget.current = targetKey;
    if (!sameTarget) {
      setModels([]);
      setStatus({ tone: "idle", text: "" });
    }
    void load(sameTarget);
    return () => {
      ticket.current++;
    };
  }, [targetKey, savedKey, canLoad]);
  return (
    <>
      <Combobox
        id={id}
        label="模型名称"
        value={value}
        onChange={onChange}
        options={models.map((model) => ({ value: model, label: model }))}
        editable
        invalid={invalid}
        placeholder="选择或输入模型名称"
        listLabel="接口返回的模型"
        loading={loading}
        emptyText="没有可选模型，可直接输入"
        freeTextHint="没有匹配的模型，将使用输入的名称"
        onRefresh={canLoad ? () => void load(true) : undefined}
        refreshLabel="重新读取模型列表"
      />
      {!canLoad ? (
        <p className="field-status">
          {activeMediaMode
            ? "保存接口地址后可读取模型列表，也可直接输入"
            : "先选择服务商，再从它的模型列表中选择"}
        </p>
      ) : (
        status.text && (
          <p
            className={
              "field-status" + (status.tone === "error" ? " is-error" : "")
            }
          >
            {status.text}
          </p>
        )
      )}
    </>
  );
}

/** 服务商选择：选项来自配置中的服务商；已删除的旧值保留显示，由校验提示重新选择。 */
export function ProviderSelect({
  id,
  def,
  value,
  onChange,
  invalid,
}: {
  id: string;
  def: FieldDef;
  value: string;
  onChange: (value: Json) => void;
  invalid: boolean;
}) {
  const providers = Object.keys(object(useConfig().draft.providers));
  const options = [
    ...(def.emptyLabel !== undefined
      ? [{ value: "", label: def.emptyLabel }]
      : []),
    ...providers.map((name) => ({ value: name, label: name })),
    ...(value && !providers.includes(value)
      ? [{ value, label: value + "（已不存在）" }]
      : []),
  ];
  return (
    <Combobox
      id={id}
      label={def.label}
      value={value}
      invalid={invalid}
      placeholder={def.placeholder}
      options={options}
      emptyText="还没有服务商，请先在服务商页添加"
      onChange={onChange}
    />
  );
}

/* ---------- Schema 绑定字段与区块（含高级折叠区摘要胶囊） ---------- */

const startsWith = (path: Path, prefix: Path) =>
  prefix.length <= path.length &&
  prefix.every((part, index) => String(path[index]) === String(part));

function summarizeFieldValue(def: FieldDef, val: Json | undefined): string {
  if (val === undefined || val === null) return "";
  if (
    typeof val === "number" &&
    val === 0 &&
    def.optionalZero
  ) {
    return def.optionalZero.offLabel ?? "关闭";
  }
  switch (def.type) {
    case "duration":
      return typeof val === "number"
        ? formatDuration(val, { compact: true })
        : String(val);
    case "tokens":
      return typeof val === "number" ? formatCompactTokens(val) : String(val);
    case "bytes":
      return typeof val === "number"
        ? formatBytes(val, def.bytes)
        : String(val);
    case "toggle":
      return val === true ? "开" : "关";
    case "tags":
      return Array.isArray(val) ? `${val.length} 项` : "";
    case "map":
      return `${Object.keys(object(val)).length} 项`;
    case "number":
      return typeof val === "number"
        ? `${val}${def.unit ?? ""}`
        : String(val);
    default: {
      const text = String(val);
      return text.length > 16 ? text.slice(0, 15) + "…" : text;
    }
  }
}

/** 绑定到配置草稿的字段；改动后由自动保存写回。 */
export function ConfigField({
  def,
  base,
  suggestions,
  describe,
  help,
  suppressRestartTag = false,
}: {
  def: FieldDef;
  base: Path;
  suggestions?: Option[];
  describe?: (item: Json) => string | undefined;
  help?: ReactNode;
  /** 整组区块头已标注“重启生效”时隐藏单行重复标识。 */
  suppressRestartTag?: boolean;
}) {
  const state = useConfig();
  const path = [...base, def.key];
  const error = state.issues.find((issue) =>
    startsWith(issue.path, path),
  )?.message;
  // 若被条件隐藏的字段本身存在阻塞保存的校验错误，强制展示以便用户直接定位与修复。
  if (def.hidden?.(state.draft, base) && !error) return null;
  const id = fieldId(path);
  const value = getAt(state.draft, path);
  const dirty = state.changed.some(
    (item) => startsWith(item, path) || startsWith(path, item),
  );
  const update = (next: Json) => change(path, next);
  const shell = (control: ReactNode) => (
    <FieldShell
      id={id}
      label={def.label}
      summary={def.summary}
      tooltip={def.tooltip}
      help={help ?? def.help}
      error={error}
      dirty={dirty}
      restart={def.restart && !suppressRestartTag}
      keyPath={path.join(".")}
    >
      {control}
    </FieldShell>
  );
  switch (def.type) {
    case "toggle":
      return shell(
        <Switch
          id={id}
          checked={value === true}
          label={def.label}
          onChange={update}
        />,
      );
    case "number":
      if (def.optionalZero) {
        return shell(
          <OptionalNumberInput
            id={id}
            label={def.label}
            value={value}
            onChange={update}
            kind="number"
            optionalZero={def.optionalZero}
            unit={def.unit}
            invalid={!!error}
            placeholder={def.placeholder}
          />,
        );
      }
      return shell(
        <NumberInput
          id={id}
          value={value}
          onChange={update}
          unit={def.unit}
          nullable={def.nullable}
          invalid={!!error}
          placeholder={def.placeholder}
        />,
      );
    case "duration":
      if (def.optionalZero) {
        return shell(
          <OptionalNumberInput
            id={id}
            label={def.label}
            value={value}
            onChange={update}
            kind="duration"
            optionalZero={def.optionalZero}
            presets={def.presets}
            invalid={!!error}
            placeholder={def.placeholder}
          />,
        );
      }
      return shell(
        <DurationInput
          id={id}
          value={value}
          onChange={update}
          presets={def.presets}
          nullable={def.nullable}
          invalid={!!error}
          placeholder={def.placeholder}
        />,
      );
    case "tokens":
      if (def.optionalZero) {
        return shell(
          <OptionalNumberInput
            id={id}
            label={def.label}
            value={value}
            onChange={update}
            kind="tokens"
            optionalZero={def.optionalZero}
            unit={def.unit}
            presets={def.presets}
            invalid={!!error}
            placeholder={def.placeholder}
          />,
        );
      }
      return shell(
        <TokenInput
          id={id}
          value={value}
          onChange={update}
          unit={def.unit}
          presets={def.presets}
          nullable={def.nullable}
          invalid={!!error}
          placeholder={def.placeholder}
        />,
      );
    case "bytes":
      return shell(
        <ByteInput
          id={id}
          value={value}
          onChange={update}
          family={def.bytes}
          invalid={!!error}
          label={def.label}
        />,
      );
    case "secret":
      return shell(
        <SecretInput
          id={id}
          value={value}
          onChange={update}
          generate={def.generate}
          invalid={!!error}
          label={def.label}
        />,
      );
    case "select": {
      // 页面可以追加运行时读取的候选项，例如服务商模型或 MCP 工具列表。
      const options = [...(def.options ?? []), ...(suggestions ?? [])];
      return shell(
        <Combobox
          id={id}
          label={def.label}
          value={typeof value === "string" ? value : ""}
          invalid={!!error}
          editable={def.editable}
          placeholder={def.placeholder}
          options={
            def.nullable
              ? [{ value: "", label: def.placeholder ?? "不设置" }, ...options]
              : options
          }
          onChange={(next) => update(def.nullable && next === "" ? null : next)}
        />,
      );
    }
    case "segmented": {
      const options = def.options ?? [];
      if (def.nullable || options.some((item) => Boolean(item.tooltip))) {
        return shell(
          <StepSegmented
            id={id}
            label={def.label}
            value={value}
            options={options}
            onChange={update}
            nullable={def.nullable}
            invalid={!!error}
          />,
        );
      }
      return shell(
        <Segmented
          id={id}
          label={def.label}
          value={typeof value === "string" ? value : ""}
          options={options}
          onChange={update}
        />,
      );
    }
    case "tags":
      return shell(
        <TagInput
          id={id}
          value={value}
          onChange={update}
          placeholder={def.placeholder}
          typed={def.typed}
          splitComma={def.splitComma}
          suggestions={suggestions}
          describe={describe}
          invalid={!!error}
        />,
      );
    case "checks":
      return shell(
        <ChecksInput
          id={id}
          value={value}
          onChange={update}
          options={def.options ?? []}
          nullable={def.nullable}
        />,
      );
    case "map":
      return shell(
        <KeyValueInput
          id={id}
          value={value}
          onChange={update}
          keyPlaceholder={def.placeholder}
        />,
      );
    case "provider":
      return shell(
        <ProviderSelect
          id={id}
          def={def}
          value={typeof value === "string" ? value : ""}
          onChange={(next) => {
            const prev = typeof value === "string" ? value : "";
            const nextStr = typeof next === "string" ? next : "";
            if (nextStr === prev) return;
            // 切换服务商时联动清空同组 model.name（切回空服务商时同步清空 reasoning_effort），防止错配模型被自动热保存。
            const updates: [Path, Json | undefined][] = [[path, nextStr]];
            const groupObj = object(getAt(state.draft, base));
            if ("name" in groupObj) updates.push([[...base, "name"], ""]);
            if (!nextStr && "reasoning_effort" in groupObj)
              updates.push([[...base, "reasoning_effort"], null]);
            changeMany(updates);
          }}
          invalid={!!error}
        />,
      );
    case "model": {
      // 模型列表来自同一组设置里选中的服务商，或独立生图/生视频接口。
      const mode =
        base[0] === "image" ? "image" : base[0] === "video" ? "video" : undefined;
      const provider = getAt(state.draft, [...base, "provider"]);
      return shell(
        <ModelPicker
          id={id}
          providerId={typeof provider === "string" ? provider : ""}
          mediaMode={mode}
          value={typeof value === "string" ? value : ""}
          onChange={update}
          invalid={!!error}
        />,
      );
    }
    case "textarea":
      return shell(
        <TextareaInput
          id={id}
          value={value}
          onChange={update}
          placeholder={def.placeholder}
          nullable={def.nullable}
          invalid={!!error}
        />,
      );
    default:
      return shell(
        <TextInput
          id={id}
          value={value}
          onChange={update}
          placeholder={def.placeholder}
          nullable={def.nullable}
          invalid={!!error}
        />,
      );
  }
}

export function ConfigSection({
  def,
  base,
  actions,
  beforeFields,
  children,
  suggestions,
  describe,
  helpFor,
  plain = false,
}: {
  def: SectionDef;
  base: Path;
  actions?: ReactNode;
  beforeFields?: ReactNode;
  children?: ReactNode;
  suggestions?: Record<string, Option[]>;
  describe?: Record<string, (item: Json) => string | undefined>;
  helpFor?: Record<string, ReactNode>;
  plain?: boolean;
}) {
  const state = useConfig();
  const visible = def.fields.filter((field) => {
    if (!field.hidden?.(state.draft, base)) return true;
    const fieldPath = [...base, field.key];
    return state.issues.some((issue) => startsWith(issue.path, fieldPath));
  });

  const primaryFields = visible.filter((field) => !field.advanced);
  const advancedFields = visible.filter((field) => field.advanced);

  const advancedIssueCount = advancedFields.filter((field) => {
    const fieldPath = [...base, field.key];
    return state.issues.some((issue) => startsWith(issue.path, fieldPath));
  }).length;

  const [advancedOpen, setAdvancedOpen] = useState(advancedIssueCount > 0);
  useEffect(() => {
    if (advancedIssueCount > 0) setAdvancedOpen(true);
  }, [advancedIssueCount]);

  if (!visible.length && !children && !beforeFields) return null;

  const nonDefaultPills = advancedFields
    .filter((field) => {
      if (field.defaultValue === undefined) return false;
      const val = getAt(state.draft, [...base, field.key]);
      return val !== undefined && !equal(val, field.defaultValue);
    })
    .map((field) => ({
      key: field.key,
      label: field.label,
      text: summarizeFieldValue(field, getAt(state.draft, [...base, field.key])),
    }))
    .filter((pill) => pill.text !== "");

  // contextSection 顶部自动集成 ContextThresholdBar，实时表达四条阈值顺序与对应 token 数。
  let autoVisual: ReactNode = null;
  if (def.id === "context" && !beforeFields) {
    const ctxObj = object(getAt(state.draft, base));
    const parentBase = base.slice(0, -1);
    const maxTokensRaw = getAt(state.draft, [
      ...parentBase,
      "model",
      "max_context_tokens",
    ]);
    const maxTokens =
      typeof maxTokensRaw === "number" && Number.isFinite(maxTokensRaw)
        ? maxTokensRaw
        : 0;
    const triggerPct =
      typeof ctxObj.trigger_percent === "number" ? ctxObj.trigger_percent : 80;
    const targetPct =
      typeof ctxObj.target_percent === "number" ? ctxObj.target_percent : 35;
    const prunePct =
      typeof ctxObj.prune_relief_percent === "number"
        ? ctxObj.prune_relief_percent
        : 45;
    const prePct =
      typeof ctxObj.pre_expiry_compact_percent === "number"
        ? ctxObj.pre_expiry_compact_percent
        : 60;
    const preSeconds =
      typeof ctxObj.pre_expiry_compact_seconds === "number"
        ? ctxObj.pre_expiry_compact_seconds
        : 2700;
    autoVisual = (
      <div className="section-visual">
        <ContextThresholdBar
          maxTokens={maxTokens}
          targetPercent={targetPct}
          pruneReliefPercent={prunePct}
          preExpiryPercent={prePct}
          preExpiryEnabled={preSeconds > 0}
          triggerPercent={triggerPct}
        />
      </div>
    );
  }

  return (
    <section
      className={plain ? "form-section plain" : "card form-section"}
      id={"section-" + def.id}
    >
      <SectionHeader
        title={def.title}
        description={def.description}
        tooltip={def.tooltip}
        restart={def.restart}
        actions={actions}
      />
      {beforeFields}
      {autoVisual}
      <div className="form-grid">
        {primaryFields.map((field) => (
          <ConfigField
            key={field.key}
            def={field}
            base={base}
            suggestions={suggestions?.[field.key]}
            describe={describe?.[field.key]}
            help={helpFor?.[field.key]}
            suppressRestartTag={def.restart}
          />
        ))}
        {advancedFields.length > 0 && (
          <Disclosure
            variant="subtle"
            className="form-advanced"
            open={advancedOpen}
            onOpenChange={setAdvancedOpen}
            summary={
              <span className="advanced-summary">
                <span className="advanced-title">高级设置</span>
                <span className="muted tiny num">
                  {advancedFields.length} 项
                </span>
                {advancedIssueCount > 0 && (
                  <Badge tone="danger">{advancedIssueCount} 处待修正</Badge>
                )}
                {!advancedOpen && nonDefaultPills.length > 0 && (
                  <span className="advanced-pills">
                    {nonDefaultPills.slice(0, 3).map((pill) => (
                      <span
                        className="advanced-pill"
                        key={pill.key}
                        title={`${pill.label}：${pill.text}`}
                      >
                        <span className="advanced-pill-key">{pill.label}</span>
                        <span className="advanced-pill-val num">
                          {pill.text}
                        </span>
                      </span>
                    ))}
                    {nonDefaultPills.length > 3 && (
                      <span className="advanced-pill-more num">
                        +{nonDefaultPills.length - 3}
                      </span>
                    )}
                  </span>
                )}
              </span>
            }
          >
            <div className="form-advanced-fields">
              {advancedFields.map((field) => (
                <ConfigField
                  key={field.key}
                  def={field}
                  base={base}
                  suggestions={suggestions?.[field.key]}
                  describe={describe?.[field.key]}
                  help={helpFor?.[field.key]}
                  suppressRestartTag={def.restart}
                />
              ))}
            </div>
          </Disclosure>
        )}
        {children}
      </div>
    </section>
  );
}
