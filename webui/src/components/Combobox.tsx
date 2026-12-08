import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { CSSProperties, KeyboardEvent } from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown, RefreshCw, Search, X } from "lucide-react";

export interface ComboboxOption {
  value: string;
  label: string;
  description?: string;
}

export interface ComboboxProps {
  id?: string;
  label: string;
  value: string;
  options: readonly ComboboxOption[];
  onChange: (value: string) => void;
  disabled?: boolean;
  editable?: boolean;
  /** 非编辑模式下显式控制清空按钮；未指定时在存在空值候选项且当前非空时自动启用。 */
  clearable?: boolean;
  placeholder?: string;
  className?: string;
  loading?: boolean;
  error?: string;
  emptyText?: string;
  /** 可编辑模式下输入内容没有匹配候选时的提示。 */
  freeTextHint?: string;
  listLabel?: string;
  onRefresh?: () => void;
  refreshLabel?: string;
  invalid?: boolean;
}

interface Position {
  left: number;
  top: number;
  width: number;
  height: number;
}

function highlighted(label: string, query: string) {
  const start = label.toLocaleLowerCase().indexOf(query.toLocaleLowerCase());
  if (!query || start < 0) return label;
  return (
    <>
      {label.slice(0, start)}
      <mark>{label.slice(start, start + query.length)}</mark>
      {label.slice(start + query.length)}
    </>
  );
}

/** Portal 落在带 backdrop-filter/transform 的 <dialog> 内时，fixed 定位以 dialog padding-box 为原点。 */
function adjustForDialogContainer(pos: Position, container: Element): Position {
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

/** 固定选项与自由输入共用主题弹层；editable 模式将搜索草稿与写回解耦，避免输入半截词触发自动保存。 */
export function Combobox({
  id,
  label,
  value,
  options,
  onChange,
  disabled = false,
  editable = false,
  clearable,
  placeholder = "请选择",
  className = "",
  loading = false,
  error = "",
  emptyText = "没有可选项",
  freeTextHint = "没有匹配项，将使用输入的内容",
  listLabel,
  onRefresh,
  refreshLabel = "刷新列表",
  invalid = false,
}: ComboboxProps) {
  const generatedId = useId(),
    controlId = id || generatedId,
    listId = generatedId + "-list",
    statusId = generatedId + "-status";
  const root = useRef<HTMLSpanElement>(null),
    control = useRef<HTMLInputElement | HTMLButtonElement>(null),
    popup = useRef<HTMLDivElement>(null),
    list = useRef<HTMLDivElement>(null),
    popupSearchRef = useRef<HTMLInputElement>(null),
    search = useRef({ text: "", at: 0 });
  const [open, setOpen] = useState(false),
    [draftText, setDraftText] = useState(value),
    [filter, setFilter] = useState(""),
    [active, setActive] = useState<string | null>(null),
    [position, setPosition] = useState<Position | null>(null);

  const draftRef = useRef(value);
  const committedRef = useRef(value);
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;

  useEffect(() => {
    setDraftText(value);
    draftRef.current = value;
    committedRef.current = value;
  }, [value]);

  const showPopupSearch = !editable && options.length >= 8;
  const query = filter.trim();
  const visible = useMemo(() => {
    if ((!editable && !showPopupSearch) || !query) return options;
    const lowered = query.toLocaleLowerCase();
    return options.filter(
      (option) =>
        option.label.toLocaleLowerCase().includes(lowered) ||
        option.value.toLocaleLowerCase().includes(lowered) ||
        (option.description?.toLocaleLowerCase().includes(lowered) ?? false),
    );
  }, [editable, showPopupSearch, options, query]);

  const activeIndex = visible.findIndex((option) => option.value === active),
    selected = options.find((option) => option.value === value),
    expanded = open && !disabled;

  const hasEmptyOption = useMemo(
    () => options.some((option) => option.value === ""),
    [options],
  );
  const showClear =
    !disabled &&
    (editable
      ? draftText.length > 0
      : value !== "" &&
        (clearable === true || (clearable !== false && hasEmptyOption)));

  const status = loading
    ? "正在读取…"
    : error ||
      (!visible.length
        ? query && options.length
          ? editable
            ? freeTextHint
            : "没有匹配项"
          : emptyText
        : "");

  const close = useCallback(() => {
    setOpen(false);
    setFilter("");
    search.current = { text: "", at: 0 };
  }, []);

  const commitDraft = useCallback(() => {
    if (!editable) return;
    const next = draftRef.current;
    if (next !== committedRef.current) {
      committedRef.current = next;
      onChangeRef.current(next);
    }
  }, [editable]);

  const cancelDraft = useCallback(() => {
    if (!editable) return;
    const original = committedRef.current;
    setDraftText(original);
    draftRef.current = original;
  }, [editable]);

  const show = useCallback(
    (edge?: "first" | "last") => {
      if (disabled || control.current?.matches(":disabled")) return;
      setFilter("");
      setActive(
        selected?.value ??
          (editable && !edge
            ? null
            : (options.at(edge === "last" ? -1 : 0)?.value ?? null)),
      );
      setOpen(true);
    },
    [disabled, editable, options, selected?.value],
  );

  const choose = useCallback(
    (next: string) => {
      if (disabled || control.current?.matches(":disabled")) return;
      setDraftText(next);
      draftRef.current = next;
      close();
      control.current?.focus({ preventScroll: true });
      if (next !== committedRef.current) {
        committedRef.current = next;
        onChangeRef.current(next);
      }
    },
    [close, disabled],
  );

  const clearValue = () => {
    if (disabled) return;
    setFilter("");
    setActive(null);
    if (editable) {
      setDraftText("");
      draftRef.current = "";
      setOpen(true);
      control.current?.focus({ preventScroll: true });
    } else {
      if ("" !== committedRef.current) {
        committedRef.current = "";
        onChangeRef.current("");
      }
      setOpen(true);
      if (!showPopupSearch) control.current?.focus({ preventScroll: true });
    }
  };

  useEffect(() => {
    if (disabled) setOpen(false);
  }, [disabled]);

  useEffect(() => {
    if (expanded && showPopupSearch) {
      const frame = requestAnimationFrame(() => {
        popupSearchRef.current?.focus({ preventScroll: true });
      });
      return () => cancelAnimationFrame(frame);
    }
  }, [expanded, showPopupSearch]);

  useLayoutEffect(() => {
    if (!expanded) {
      setPosition(null);
      return;
    }
    let frame = 0;
    const place = () => {
      const anchor = root.current,
        panel = popup.current;
      if (!anchor || !panel) return;
      const rect = anchor.getBoundingClientRect(),
        viewport = window.visualViewport;
      const viewLeft = viewport?.offsetLeft ?? 0,
        viewTop = viewport?.offsetTop ?? 0;
      const viewWidth = viewport?.width ?? document.documentElement.clientWidth;
      const viewHeight = viewport?.height ?? window.innerHeight;
      if (
        rect.bottom <= viewTop ||
        rect.top >= viewTop + viewHeight ||
        rect.right <= viewLeft ||
        rect.left >= viewLeft + viewWidth
      ) {
        close();
        return;
      }
      const margin = 10,
        gap = 6;
      const hasDesc = options.some((option) => Boolean(option.description));
      const minW = editable ? 280 : hasDesc ? 300 : showPopupSearch ? 240 : 180;
      const width = Math.min(Math.max(rect.width, minW), viewWidth - margin * 2);
      const above = Math.max(0, rect.top - viewTop - margin - gap);
      const below = Math.max(0, viewTop + viewHeight - rect.bottom - margin - gap);
      const headHeight =
        panel.querySelector<HTMLElement>(".choice-head")?.offsetHeight ?? 0;
      const searchHeight =
        panel.querySelector<HTMLElement>(".choice-search")?.offsetHeight ?? 0;
      const statusHeight =
        panel.querySelector<HTMLElement>(".choice-status")?.offsetHeight ?? 0;
      const desired = Math.min(
        380,
        (list.current?.scrollHeight ?? 0) +
          headHeight +
          searchHeight +
          statusHeight +
          2,
      );
      const upwards = below < desired && above > below;
      const height = Math.min(380, upwards ? above : below);
      const portalTarget = anchor.closest("dialog") ?? document.body;
      const next = adjustForDialogContainer(
        {
          left: Math.max(
            viewLeft + margin,
            Math.min(rect.left, viewLeft + viewWidth - width - margin),
          ),
          top: upwards
            ? rect.top - gap - Math.min(desired, height)
            : rect.bottom + gap,
          width,
          height,
        },
        portalTarget,
      );
      setPosition((current) =>
        current &&
        Object.keys(next).every(
          (key) =>
            current[key as keyof Position] === next[key as keyof Position],
        )
          ? current
          : next,
      );
    };
    const schedule = (event?: Event) => {
      if (
        event?.target instanceof Node &&
        popup.current?.contains(event.target)
      )
        return;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(place);
    };
    const outside = (event: Event) => {
      if (
        event.target instanceof Node &&
        !root.current?.contains(event.target) &&
        !popup.current?.contains(event.target)
      ) {
        if (editable) commitDraft();
        close();
      }
    };
    place();
    const observer = new ResizeObserver(() => schedule());
    if (root.current) observer.observe(root.current);
    if (popup.current) observer.observe(popup.current);
    window.addEventListener("resize", schedule);
    document.addEventListener("scroll", schedule, true);
    window.visualViewport?.addEventListener("resize", schedule);
    window.visualViewport?.addEventListener("scroll", schedule);
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      window.removeEventListener("resize", schedule);
      document.removeEventListener("scroll", schedule, true);
      window.visualViewport?.removeEventListener("resize", schedule);
      window.visualViewport?.removeEventListener("scroll", schedule);
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
    };
  }, [
    expanded,
    editable,
    showPopupSearch,
    options,
    visible.length,
    status,
    close,
    commitDraft,
  ]);

  useLayoutEffect(() => {
    if (!expanded || activeIndex < 0) return;
    const item = list.current?.children[activeIndex] as HTMLElement | undefined;
    const container = list.current;
    if (!item || !container) return;
    // 只滚动候选列表，避免 scrollIntoView 同时带动配置页。
    const itemRect = item.getBoundingClientRect(),
      listRect = container.getBoundingClientRect();
    if (itemRect.top < listRect.top)
      container.scrollTop -= listRect.top - itemRect.top;
    else if (itemRect.bottom > listRect.bottom)
      container.scrollTop += itemRect.bottom - listRect.bottom;
  }, [expanded, activeIndex, position]);

  const moveActive = (delta: number) => {
    if (!visible.length) {
      setActive(null);
      return;
    }
    const next =
      activeIndex < 0
        ? delta < 0
          ? visible.length - 1
          : 0
        : Math.max(0, Math.min(visible.length - 1, activeIndex + delta));
    setActive(visible[next]?.value ?? null);
  };

  const keyDown = (
    event: KeyboardEvent<HTMLInputElement | HTMLButtonElement>,
  ) => {
    if (disabled || event.nativeEvent.isComposing) return;
    if (event.key === "Tab") {
      if (editable) commitDraft();
      close();
      return;
    }
    if (event.key === "Escape") {
      if (expanded || (editable && draftRef.current !== committedRef.current)) {
        event.preventDefault();
        event.stopPropagation();
        cancelDraft();
        close();
      }
      return;
    }
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      event.stopPropagation();
      if (!expanded) show(event.key === "ArrowUp" ? "last" : "first");
      else moveActive(event.key === "ArrowDown" ? 1 : -1);
      return;
    }
    if (!editable && (event.key === "Home" || event.key === "End")) {
      event.preventDefault();
      setOpen(true);
      setActive(options.at(event.key === "End" ? -1 : 0)?.value ?? null);
      return;
    }
    if (event.key === "Enter" || (!editable && event.key === " ")) {
      event.preventDefault();
      event.stopPropagation();
      if (!expanded) {
        if (editable && draftRef.current !== committedRef.current) commitDraft();
        else show();
      } else if (activeIndex >= 0) {
        choose(visible[activeIndex].value);
      } else if (editable) {
        commitDraft();
        close();
      } else {
        close();
      }
      return;
    }
    if (!editable && event.key.length === 1) {
      event.preventDefault();
      event.stopPropagation();
      const now = Date.now(),
        char = event.key.toLocaleLowerCase();
      const previous = now - search.current.at < 750 ? search.current.text : "";
      const text =
        previous && [...previous].every((item) => item === char)
          ? char
          : previous + char;
      search.current = { text, at: now };
      const currentIndex =
        expanded && activeIndex >= 0
          ? activeIndex
          : options.findIndex((option) => option.value === value);
      const start = text.length === 1 ? currentIndex + 1 : 0;
      const ordered = [...options.slice(start), ...options.slice(0, start)];
      const match = ordered.find((option) =>
        option.label.toLocaleLowerCase().startsWith(text),
      );
      if (match) {
        setActive(match.value);
        setOpen(true);
      }
    }
  };

  const popupSearchKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.nativeEvent.isComposing) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close();
      control.current?.focus({ preventScroll: true });
      return;
    }
    if (event.key === "Tab") {
      close();
      return;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      moveActive(event.key === "ArrowDown" ? 1 : -1);
      return;
    }
    if (event.key === "Enter") {
      event.preventDefault();
      if (activeIndex >= 0) choose(visible[activeIndex].value);
      else if (visible.length === 1) choose(visible[0].value);
    }
  };

  const aria = {
    id: controlId,
    role: "combobox",
    "aria-label": label,
    "aria-expanded": expanded,
    "aria-controls": expanded ? listId : undefined,
    "aria-haspopup": "listbox" as const,
    "aria-activedescendant":
      expanded && activeIndex >= 0 ? listId + "-" + activeIndex : undefined,
    "aria-describedby": expanded && status ? statusId : undefined,
    "aria-invalid": invalid || undefined,
    disabled,
    onKeyDown: keyDown,
  };
  const popupStyle = position
    ? ({
        "--choice-left": position.left + "px",
        "--choice-top": position.top + "px",
        "--choice-width": position.width + "px",
        "--choice-height": position.height + "px",
      } as CSSProperties)
    : undefined;

  const editableActionCount = 1 + (onRefresh ? 1 : 0) + (showClear ? 1 : 0);

  return (
    <span
      ref={root}
      className={"choice " + (editable ? "choice-editable " : "") + className}
    >
      {editable ? (
        <>
          <input
            {...aria}
            ref={(element) => {
              control.current = element;
            }}
            className={
              "choice-input" +
              (editableActionCount >= 3
                ? " has-actions-3"
                : editableActionCount === 2
                  ? " has-refresh"
                  : "")
            }
            value={draftText}
            placeholder={placeholder}
            autoComplete="off"
            spellCheck={false}
            aria-autocomplete="list"
            onFocus={() => {
              if (!expanded) show();
            }}
            onClick={() => {
              if (!expanded) show();
            }}
            onBlur={(event) => {
              const related = event.relatedTarget;
              if (
                related instanceof Node &&
                (root.current?.contains(related) ||
                  popup.current?.contains(related))
              )
                return;
              commitDraft();
              close();
            }}
            onChange={(event) => {
              const next = event.target.value;
              setDraftText(next);
              draftRef.current = next;
              setFilter(next);
              setActive(null);
              setOpen(true);
            }}
          />
          <span className="choice-actions">
            {showClear && (
              <button
                type="button"
                className="choice-icon choice-clear"
                tabIndex={-1}
                aria-label={"清空" + label}
                title="清空"
                onPointerDown={(event) => event.preventDefault()}
                onClick={clearValue}
              >
                <X size={14} aria-hidden="true" />
              </button>
            )}
            {onRefresh && (
              <button
                type="button"
                className={"choice-icon" + (loading ? " is-loading" : "")}
                aria-label={refreshLabel}
                title={refreshLabel}
                disabled={disabled || loading}
                onPointerDown={(event) => event.preventDefault()}
                onClick={() => {
                  show();
                  onRefresh();
                  control.current?.focus({ preventScroll: true });
                }}
              >
                <RefreshCw size={15} aria-hidden="true" />
              </button>
            )}
            <button
              type="button"
              className="choice-icon"
              tabIndex={-1}
              aria-label={expanded ? "收起候选列表" : "展开候选列表"}
              disabled={disabled}
              onPointerDown={(event) => event.preventDefault()}
              onClick={() => {
                if (expanded) close();
                else {
                  control.current?.focus({ preventScroll: true });
                  show();
                }
              }}
            >
              <ChevronDown
                size={16}
                className={"choice-chevron" + (expanded ? " open" : "")}
                aria-hidden="true"
              />
            </button>
          </span>
        </>
      ) : (
        <>
          <button
            {...aria}
            type="button"
            className={"choice-trigger" + (showClear ? " has-clear" : "")}
            ref={(element) => {
              control.current = element;
            }}
            onClick={() => (expanded ? close() : show())}
          >
            <span
              className={
                "choice-value" + (!selected && !value ? " placeholder" : "")
              }
            >
              {selected?.label ?? (value || placeholder)}
            </span>
            <ChevronDown
              size={16}
              className={"choice-chevron" + (expanded ? " open" : "")}
              aria-hidden="true"
            />
          </button>
          {showClear && (
            <button
              type="button"
              className="choice-icon choice-trigger-clear"
              tabIndex={-1}
              aria-label={"清空" + label}
              title="清空"
              onPointerDown={(event) => event.preventDefault()}
              onClick={clearValue}
            >
              <X size={14} aria-hidden="true" />
            </button>
          )}
        </>
      )}
      {expanded &&
        createPortal(
          <div
            ref={popup}
            className={
              "choice-popup" +
              (editable ? " choice-models" : "") +
              (!position ? " positioning" : "")
            }
            style={popupStyle}
          >
            {(listLabel || editable) && (
              <div className="choice-head">
                <span>{listLabel || label}</span>
                <span className="num">
                  {query
                    ? visible.length + " / " + options.length
                    : options.length + " 项"}
                </span>
              </div>
            )}
            {showPopupSearch && (
              <div className="choice-search">
                <Search size={14} aria-hidden="true" />
                <input
                  ref={popupSearchRef}
                  type="text"
                  value={filter}
                  placeholder="搜索选项…"
                  aria-label={"搜索" + label}
                  autoComplete="off"
                  spellCheck={false}
                  onChange={(event) => {
                    setFilter(event.target.value);
                    setActive(null);
                  }}
                  onKeyDown={popupSearchKeyDown}
                />
                {filter && (
                  <button
                    type="button"
                    className="choice-search-clear"
                    aria-label="清空搜索"
                    onPointerDown={(event) => event.preventDefault()}
                    onClick={() => {
                      setFilter("");
                      setActive(null);
                      popupSearchRef.current?.focus();
                    }}
                  >
                    <X size={13} aria-hidden="true" />
                  </button>
                )}
              </div>
            )}
            <div
              ref={list}
              className="choice-list"
              role="listbox"
              id={listId}
              aria-label={label + "候选"}
              aria-busy={loading}
            >
              {visible.map((option, index) => (
                <div
                  role="option"
                  id={listId + "-" + index}
                  key={option.value}
                  aria-selected={option.value === value}
                  className={
                    "choice-option" +
                    (option.description ? " has-desc" : "") +
                    (index === activeIndex ? " active" : "") +
                    (option.value === value ? " selected" : "")
                  }
                  onPointerDown={(event) => event.preventDefault()}
                  onPointerMove={() => setActive(option.value)}
                  onClick={() => choose(option.value)}
                >
                  <span className="choice-option-text">
                    <span className="choice-option-label">
                      {highlighted(
                        option.label,
                        editable || showPopupSearch ? query : "",
                      )}
                    </span>
                    {option.description && (
                      <span className="choice-option-desc">
                        {highlighted(
                          option.description,
                          editable || showPopupSearch ? query : "",
                        )}
                      </span>
                    )}
                  </span>
                  <span className="choice-check" aria-hidden="true">
                    {option.value === value && <Check size={15} />}
                  </span>
                </div>
              ))}
            </div>
            {status && (
              <p
                id={statusId}
                role="status"
                className={
                  "choice-status" + (error && !loading ? " error" : "")
                }
              >
                {status}
              </p>
            )}
          </div>,
          root.current?.closest("dialog") ?? document.body,
        )}
    </span>
  );
}
