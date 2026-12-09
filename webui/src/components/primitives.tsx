import {
  cloneElement,
  isValidElement,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import type {
  ButtonHTMLAttributes,
  CSSProperties,
  FocusEvent,
  MouseEvent,
  PointerEvent,
  ReactElement,
  ReactNode,
  Ref,
  RefObject,
} from "react";
import { createPortal } from "react-dom";
import { ChevronRight, LoaderCircle } from "lucide-react";
import type { LucideIcon } from "lucide-react";
import type { Tone } from "../lib/ui";

/* ---------- 内部通用工具：动效偏好、退场生命周期与浮层定位 ---------- */

type FloatingSide = "top" | "bottom" | "left" | "right";
type FloatingAlign = "start" | "center" | "end";

function prefersReducedMotion(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

/** 保持退出过渡期间 DOM 挂载，并在再次打开时立即可中断恢复。 */
function usePresence(open: boolean, exitMs = 120): { mounted: boolean; closing: boolean } {
  const [rendered, setRendered] = useState(open);
  useEffect(() => {
    if (open) {
      setRendered(true);
      return;
    }
    if (!rendered) return;
    if (exitMs <= 0 || prefersReducedMotion()) {
      setRendered(false);
      return;
    }
    const timer = window.setTimeout(() => setRendered(false), exitMs);
    return () => window.clearTimeout(timer);
  }, [open, rendered, exitMs]);
  const reduced = prefersReducedMotion();
  return {
    mounted: open || (rendered && !reduced),
    closing: !open && rendered && !reduced,
  };
}

function assignRef<T>(ref: Ref<T> | undefined, value: T | null) {
  if (typeof ref === "function") ref(value);
  else if (ref && typeof ref === "object") (ref as { current: T | null }).current = value;
}

function isAnchorVisible(element: Element): boolean {
  const rect = element.getBoundingClientRect();
  if (rect.width === 0 && rect.height === 0) return false;
  if (
    rect.bottom <= 0 ||
    rect.top >= window.innerHeight ||
    rect.right <= 0 ||
    rect.left >= window.innerWidth
  ) {
    return false;
  }
  let parent = element.parentElement;
  while (parent && parent !== document.body && parent !== document.documentElement) {
    const style = getComputedStyle(parent);
    if (/(auto|scroll|hidden|clip)/.test(style.overflow + style.overflowX + style.overflowY)) {
      const pRect = parent.getBoundingClientRect();
      if (
        rect.bottom <= pRect.top + 1 ||
        rect.top >= pRect.bottom - 1 ||
        rect.right <= pRect.left + 1 ||
        rect.left >= pRect.right - 1
      ) {
        return false;
      }
    }
    parent = parent.parentElement;
  }
  return true;
}

interface FloatingPosition {
  top: number;
  left: number;
  side: FloatingSide;
}

function getPortalTarget(anchor: Element | null): HTMLElement {
  return anchor?.closest("dialog") ?? document.body;
}

/** 当 Portal 落在带 backdrop-filter/transform 的 <dialog> 内时，fixed 定位以 dialog 的 padding-box 为参照。 */
function adjustForPortalContainer(
  pos: FloatingPosition,
  container: Element,
): FloatingPosition {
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
    top: Math.round(pos.top - rect.top - bt),
    left: Math.round(pos.left - rect.left - bl),
  };
}

function computeFloatingPosition(
  anchor: DOMRect,
  panelWidth: number,
  panelHeight: number,
  preferredSide: FloatingSide,
  align: FloatingAlign,
  offset: number,
  margin = 8,
): FloatingPosition {
  const vw = window.innerWidth;
  const vh = window.innerHeight;

  const space: Record<FloatingSide, number> = {
    top: anchor.top - margin - offset,
    bottom: vh - anchor.bottom - margin - offset,
    left: anchor.left - margin - offset,
    right: vw - anchor.right - margin - offset,
  };
  const opposite: Record<FloatingSide, FloatingSide> = {
    top: "bottom",
    bottom: "top",
    left: "right",
    right: "left",
  };

  let side = preferredSide;
  const need = side === "top" || side === "bottom" ? panelHeight : panelWidth;
  if (space[side] < need && space[opposite[side]] > space[side]) {
    side = opposite[side];
  }

  let top = 0;
  let left = 0;
  if (side === "top" || side === "bottom") {
    top = side === "bottom" ? anchor.bottom + offset : anchor.top - offset - panelHeight;
    if (align === "start") left = anchor.left;
    else if (align === "end") left = anchor.right - panelWidth;
    else left = anchor.left + (anchor.width - panelWidth) / 2;
  } else {
    left = side === "right" ? anchor.right + offset : anchor.left - offset - panelWidth;
    if (align === "start") top = anchor.top;
    else if (align === "end") top = anchor.bottom - panelHeight;
    else top = anchor.top + (anchor.height - panelHeight) / 2;
  }

  const maxLeft = Math.max(margin, vw - panelWidth - margin);
  const maxTop = Math.max(margin, vh - panelHeight - margin);
  return {
    top: Math.round(Math.min(Math.max(margin, top), maxTop)),
    left: Math.round(Math.min(Math.max(margin, left), maxLeft)),
    side,
  };
}

/* ---------- 按钮、徽标、状态点、开关 ---------- */

type Variant = "primary" | "secondary" | "ghost" | "danger" | "danger-ghost";
export function Button({
  variant = "secondary",
  size = "md",
  icon: Icon,
  loading = false,
  className = "",
  children,
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: Variant;
  size?: "sm" | "md";
  icon?: LucideIcon;
  loading?: boolean;
}) {
  return (
    <button
      type="button"
      {...props}
      className={["btn", "btn-" + variant, size === "sm" ? "btn-sm" : "", className]
        .filter(Boolean)
        .join(" ")}
      aria-busy={loading || undefined}
    >
      {loading ? (
        <LoaderCircle className="spin" size={16} aria-hidden="true" />
      ) : (
        Icon && <Icon size={16} aria-hidden="true" />
      )}
      {children}
    </button>
  );
}

export function IconButton({
  icon: Icon,
  label,
  size = "md",
  className = "",
  tone,
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & {
  icon: LucideIcon;
  label: string;
  size?: "sm" | "md";
  tone?: "danger";
}) {
  return (
    <button
      type="button"
      {...props}
      aria-label={label}
      title={props.title ?? label}
      className={[
        "icon-btn",
        size === "sm" ? "icon-btn-sm" : "",
        tone ? "icon-btn-" + tone : "",
        className,
      ]
        .filter(Boolean)
        .join(" ")}
    >
      <Icon size={size === "sm" ? 15 : 17} aria-hidden="true" />
    </button>
  );
}

export function Badge({
  tone = "neutral",
  children,
  title,
}: {
  tone?: Tone;
  children: ReactNode;
  title?: string;
}) {
  return (
    <span className={"badge badge-" + tone} title={title}>
      {children}
    </span>
  );
}

export function StatusDot({ tone = "neutral", label }: { tone?: Tone; label?: string }) {
  return (
    <span
      className={"dot dot-" + tone}
      role={label ? "img" : undefined}
      aria-label={label}
      aria-hidden={label ? undefined : true}
    />
  );
}

export function Switch({
  checked,
  onChange,
  label,
  disabled = false,
  id,
}: {
  checked: boolean;
  onChange: (next: boolean) => void;
  label: string;
  disabled?: boolean;
  id?: string;
}) {
  return (
    <button
      id={id}
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      className="switch"
      onClick={() => onChange(!checked)}
    >
      <span className="switch-thumb" />
    </button>
  );
}

/* ---------- 分段选择器（带滑动指示块与键盘无障碍） ---------- */

interface IndicatorBox {
  left: number;
  top: number;
  width: number;
  height: number;
}

export function Segmented<T extends string>({
  value,
  options,
  onChange,
  label,
  size = "md",
  id,
  className = "",
}: {
  value: T;
  options: readonly { value: T; label: string; count?: number }[];
  onChange: (next: T) => void;
  label: string;
  size?: "sm" | "md";
  id?: string;
  className?: string;
}) {
  const baseId = useId();
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const [thumb, setThumb] = useState<IndicatorBox | null>(null);
  const [animated, setAnimated] = useState(false);

  const activeIndex = options.findIndex((option) => option.value === value);
  const focusableIndex = activeIndex >= 0 ? activeIndex : 0;

  const measure = useCallback(() => {
    const activeEl = activeIndex >= 0 ? buttonRefs.current[activeIndex] : null;
    if (!activeEl || activeEl.offsetWidth === 0) {
      setThumb(null);
      return;
    }
    const next: IndicatorBox = {
      left: activeEl.offsetLeft,
      top: activeEl.offsetTop,
      width: activeEl.offsetWidth,
      height: activeEl.offsetHeight,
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
    const activeEl = activeIndex >= 0 ? buttonRefs.current[activeIndex] : null;
    if (activeEl) observer.observe(activeEl);
    return () => observer.disconnect();
  }, [measure, activeIndex]);

  const selectByIndex = (nextIndex: number) => {
    if (!options.length) return;
    const clamped = ((nextIndex % options.length) + options.length) % options.length;
    const next = options[clamped];
    if (!next) return;
    if (!animated) setAnimated(true);
    onChange(next.value);
    buttonRefs.current[clamped]?.focus();
  };

  return (
    <div
      ref={rootRef}
      id={id}
      className={[
        "segmented",
        size === "sm" ? "segmented-sm" : "",
        thumb ? "has-thumb" : "",
        className,
      ]
        .filter(Boolean)
        .join(" ")}
      role="radiogroup"
      aria-label={label}
      onKeyDown={(event) => {
        if (!options.length) return;
        const current = activeIndex >= 0 ? activeIndex : 0;
        if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
          event.preventDefault();
          selectByIndex(current - 1);
        } else if (event.key === "ArrowRight" || event.key === "ArrowDown") {
          event.preventDefault();
          selectByIndex(current + 1);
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
        const isActive = option.value === value;
        return (
          <button
            key={option.value}
            id={baseId + "-" + index}
            ref={(el) => {
              buttonRefs.current[index] = el;
            }}
            type="button"
            role="radio"
            aria-checked={isActive}
            tabIndex={index === focusableIndex ? 0 : -1}
            className={isActive ? "active" : ""}
            onClick={() => {
              if (!animated) setAnimated(true);
              onChange(option.value);
            }}
          >
            {option.label}
            {option.count !== undefined && <span className="count">{option.count}</span>}
          </button>
        );
      })}
    </div>
  );
}

/* ---------- 标签页（带平滑滑动指示条与键盘导航） ---------- */

export interface TabItem<T extends string> {
  id: T;
  label: string;
  count?: string | number;
}
export function Tabs<T extends string>({
  items,
  value,
  onChange,
  label,
  vertical = false,
  className = "",
}: {
  items: readonly TabItem<T>[];
  value: T;
  onChange: (next: T) => void;
  label: string;
  vertical?: boolean;
  className?: string;
}) {
  const base = useId();
  const rootRef = useRef<HTMLDivElement>(null);
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const [indicator, setIndicator] = useState<IndicatorBox | null>(null);
  const [animated, setAnimated] = useState(false);

  const activeIndex = items.findIndex((item) => item.id === value);
  const focusableIndex = activeIndex >= 0 ? activeIndex : 0;

  const measure = useCallback(() => {
    const activeEl = activeIndex >= 0 ? tabRefs.current[activeIndex] : null;
    if (!activeEl || activeEl.offsetWidth === 0) {
      setIndicator(null);
      return;
    }
    const next: IndicatorBox = {
      left: activeEl.offsetLeft,
      top: activeEl.offsetTop,
      width: activeEl.offsetWidth,
      height: activeEl.offsetHeight,
    };
    setIndicator((prev) => {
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
  }, [measure, items, vertical]);

  useEffect(() => {
    const root = rootRef.current;
    if (!root || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(root);
    const activeEl = activeIndex >= 0 ? tabRefs.current[activeIndex] : null;
    if (activeEl) observer.observe(activeEl);
    return () => observer.disconnect();
  }, [measure, activeIndex]);

  const selectByIndex = (nextIndex: number) => {
    if (!items.length) return;
    const clamped = ((nextIndex % items.length) + items.length) % items.length;
    const next = items[clamped];
    if (!next) return;
    if (!animated) setAnimated(true);
    onChange(next.id);
    tabRefs.current[clamped]?.focus();
  };

  return (
    <div
      ref={rootRef}
      className={[
        "tabs",
        vertical ? "tabs-vertical" : "",
        indicator ? "has-indicator" : "",
        className,
      ]
        .filter(Boolean)
        .join(" ")}
      role="tablist"
      aria-label={label}
      aria-orientation={vertical ? "vertical" : "horizontal"}
      onKeyDown={(event) => {
        if (!items.length) return;
        const current = activeIndex >= 0 ? activeIndex : 0;
        const keys = vertical ? ["ArrowUp", "ArrowDown"] : ["ArrowLeft", "ArrowRight"];
        if (event.key === keys[0]) {
          event.preventDefault();
          selectByIndex(current - 1);
        } else if (event.key === keys[1]) {
          event.preventDefault();
          selectByIndex(current + 1);
        } else if (event.key === "Home") {
          event.preventDefault();
          selectByIndex(0);
        } else if (event.key === "End") {
          event.preventDefault();
          selectByIndex(items.length - 1);
        }
      }}
    >
      {items.map((item, index) => {
        const isActive = item.id === value;
        return (
          <button
            key={item.id}
            id={base + item.id}
            ref={(el) => {
              tabRefs.current[index] = el;
            }}
            type="button"
            role="tab"
            aria-selected={isActive}
            tabIndex={index === focusableIndex ? 0 : -1}
            className={isActive ? "active" : ""}
            onClick={() => {
              if (!animated) setAnimated(true);
              onChange(item.id);
            }}
          >
            {item.label}
            {item.count !== undefined && <span className="tab-count">{item.count}</span>}
          </button>
        );
      })}
      {indicator && (
        <span
          aria-hidden="true"
          className={"tabs-indicator" + (animated ? " is-animated" : "")}
          style={
            vertical
              ? {
                  height: indicator.height,
                  transform: `translate3d(0, ${indicator.top}px, 0)`,
                }
              : {
                  width: indicator.width,
                  transform: `translate3d(${indicator.left}px, 0, 0)`,
                }
          }
        />
      )}
    </div>
  );
}

/* ---------- Portal Tooltip（悬停 / focus-visible，零延迟支持） ---------- */

interface TooltipChildProps {
  ref?: Ref<HTMLElement>;
  onMouseEnter?: (event: MouseEvent<HTMLElement>) => void;
  onMouseLeave?: (event: MouseEvent<HTMLElement>) => void;
  onFocus?: (event: FocusEvent<HTMLElement>) => void;
  onBlur?: (event: FocusEvent<HTMLElement>) => void;
  onPointerDown?: (event: PointerEvent<HTMLElement>) => void;
  "aria-describedby"?: string;
}

export interface TooltipProps {
  content: ReactNode;
  shortcut?: string;
  side?: FloatingSide;
  offset?: number;
  delayMs?: number;
  disabled?: boolean;
  children: ReactElement;
}

export function Tooltip({
  content,
  shortcut,
  side = "top",
  offset = 8,
  delayMs = 0,
  disabled = false,
  children,
}: TooltipProps) {
  const tooltipId = useId();
  const anchorRef = useRef<HTMLElement | null>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const timerRef = useRef<number | null>(null);
  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState<FloatingPosition | null>(null);

  const hasContent = content !== null && content !== undefined && content !== "" && content !== false;
  const activeOpen = open && !disabled && hasContent;
  const { mounted, closing } = usePresence(activeOpen, 120);

  const clearTimer = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const hide = useCallback(() => {
    clearTimer();
    setOpen(false);
  }, [clearTimer]);

  const show = useCallback(() => {
    if (disabled || !hasContent) return;
    clearTimer();
    if (delayMs <= 0) {
      setOpen(true);
    } else {
      timerRef.current = window.setTimeout(() => {
        timerRef.current = null;
        setOpen(true);
      }, delayMs);
    }
  }, [disabled, hasContent, delayMs, clearTimer]);

  useEffect(() => {
    if (disabled || !hasContent) hide();
  }, [disabled, hasContent, hide]);

  useEffect(() => clearTimer, [clearTimer]);

  useLayoutEffect(() => {
    if (!activeOpen) return;
    const place = () => {
      const anchor = anchorRef.current;
      const panel = panelRef.current;
      if (!anchor || !panel) return;
      const rect = anchor.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) {
        setOpen(false);
        return;
      }
      const portalTarget = getPortalTarget(anchor);
      setPos(
        adjustForPortalContainer(
          computeFloatingPosition(
            rect,
            panel.offsetWidth,
            panel.offsetHeight,
            side,
            "center",
            offset,
            8,
          ),
          portalTarget,
        ),
      );
    };
    const onScroll = () => {
      const anchor = anchorRef.current;
      if (!anchor || !isAnchorVisible(anchor)) {
        setOpen(false);
        return;
      }
      place();
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    place();
    window.addEventListener("resize", place);
    document.addEventListener("scroll", onScroll, true);
    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      window.removeEventListener("resize", place);
      document.removeEventListener("scroll", onScroll, true);
      document.removeEventListener("keydown", onKeyDown, true);
    };
  }, [activeOpen, side, offset, content, shortcut]);

  useEffect(() => {
    if (!mounted) setPos(null);
  }, [mounted]);

  if (!isValidElement(children)) return children;

  const child = children as ReactElement<TooltipChildProps>;
  const childProps = child.props;
  const existingDescribedBy = childProps["aria-describedby"];
  const describedBy = activeOpen
    ? existingDescribedBy
      ? `${existingDescribedBy} ${tooltipId}`
      : tooltipId
    : existingDescribedBy;

  const mergedChild = cloneElement(child, {
    ref: (node: HTMLElement | null) => {
      anchorRef.current = node;
      assignRef(childProps.ref, node);
    },
    "aria-describedby": describedBy,
    onMouseEnter: (event: MouseEvent<HTMLElement>) => {
      childProps.onMouseEnter?.(event);
      show();
    },
    onMouseLeave: (event: MouseEvent<HTMLElement>) => {
      childProps.onMouseLeave?.(event);
      hide();
    },
    onFocus: (event: FocusEvent<HTMLElement>) => {
      childProps.onFocus?.(event);
      if (event.currentTarget.matches(":focus-visible")) show();
    },
    onBlur: (event: FocusEvent<HTMLElement>) => {
      childProps.onBlur?.(event);
      hide();
    },
    onPointerDown: (event: PointerEvent<HTMLElement>) => {
      childProps.onPointerDown?.(event);
      hide();
    },
  });

  return (
    <>
      {mergedChild}
      {mounted &&
        typeof document !== "undefined" &&
        createPortal(
          <div
            ref={panelRef}
            id={tooltipId}
            role="tooltip"
            data-side={pos?.side ?? side}
            className={[
              "tooltip",
              pos ? "" : "tooltip-positioning",
              closing ? "is-closing" : "",
            ]
              .filter(Boolean)
              .join(" ")}
            style={pos ? { top: pos.top, left: pos.left } : undefined}
          >
            <span className="tooltip-content">{content}</span>
            {shortcut && <kbd className="tooltip-kbd">{shortcut}</kbd>}
          </div>,
          getPortalTarget(anchorRef.current),
        )}
    </>
  );
}

/* ---------- Portal Popover（视口翻转/贴边、滚出关闭、平滑退场） ---------- */

export interface PopoverProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  trigger: ReactNode;
  children: ReactNode;
  align?: FloatingAlign;
  side?: FloatingSide;
  offset?: number;
  className?: string;
  anchorClassName?: string;
  width?: number | "auto";
  label?: string;
}

export function Popover({
  open,
  onOpenChange,
  trigger,
  children,
  align = "end",
  side = "bottom",
  offset = 6,
  className = "",
  anchorClassName = "",
  width,
  label,
}: PopoverProps) {
  const anchorRef = useRef<HTMLDivElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const [pos, setPos] = useState<FloatingPosition | null>(null);
  const { mounted, closing } = usePresence(open, 120);

  useLayoutEffect(() => {
    if (!open) return;
    const place = () => {
      const anchor = anchorRef.current;
      const panel = panelRef.current;
      if (!anchor || !panel) return;
      const rect = anchor.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) return;
      const portalTarget = getPortalTarget(anchor);
      setPos(
        adjustForPortalContainer(
          computeFloatingPosition(
            rect,
            panel.offsetWidth,
            panel.offsetHeight,
            side,
            align,
            offset,
            8,
          ),
          portalTarget,
        ),
      );
    };
    const onScroll = (event: Event) => {
      if (event.target instanceof Node && panelRef.current?.contains(event.target)) return;
      const anchor = anchorRef.current;
      if (!anchor || !isAnchorVisible(anchor)) {
        onOpenChange(false);
        return;
      }
      place();
    };
    place();
    const observer =
      typeof ResizeObserver !== "undefined" ? new ResizeObserver(place) : null;
    if (observer && panelRef.current) observer.observe(panelRef.current);
    if (observer && anchorRef.current) observer.observe(anchorRef.current);
    window.addEventListener("resize", place);
    document.addEventListener("scroll", onScroll, true);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", place);
      document.removeEventListener("scroll", onScroll, true);
    };
  }, [open, side, align, offset, width, onOpenChange]);

  useEffect(() => {
    if (!mounted) setPos(null);
  }, [mounted]);

  useEffect(() => {
    if (!open) return;
    const onOutside = (event: Event) => {
      if (
        event.target instanceof Node &&
        !anchorRef.current?.contains(event.target) &&
        !panelRef.current?.contains(event.target)
      ) {
        onOpenChange(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.isComposing && !event.defaultPrevented) {
        event.stopPropagation();
        onOpenChange(false);
        anchorRef.current
          ?.querySelector<HTMLElement>("button, a, [tabindex]:not([tabindex='-1'])")
          ?.focus();
      }
    };
    document.addEventListener("pointerdown", onOutside);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onOutside);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open, onOpenChange]);

  const panelStyle: CSSProperties = {
    ...(pos ? { top: pos.top, left: pos.left } : {}),
    ...(width === "auto"
      ? { width: "auto" }
      : typeof width === "number"
        ? { width }
        : {}),
  };

  return (
    <div
      ref={anchorRef}
      className={["popover-anchor", anchorClassName].filter(Boolean).join(" ")}
    >
      {trigger}
      {mounted &&
        typeof document !== "undefined" &&
        createPortal(
          <div
            ref={panelRef}
            role="dialog"
            aria-label={label}
            data-side={pos?.side ?? side}
            className={[
              "popover-panel",
              pos ? "" : "popover-positioning",
              closing ? "is-closing" : "",
              className,
            ]
              .filter(Boolean)
              .join(" ")}
            style={panelStyle}
          >
            {children}
          </div>,
          getPortalTarget(anchorRef.current),
        )}
    </div>
  );
}

/* ---------- 多段占比可视化条（SegmentedBar） ---------- */

export type SegmentedBarTone =
  | "accent"
  | "info"
  | "success"
  | "warning"
  | "danger"
  | "muted"
  | "purple";

export interface SegmentedBarSegment {
  key: string;
  label: string;
  value: number;
  tone?: SegmentedBarTone;
  color?: string;
  striped?: boolean;
  detail?: string;
}

export interface SegmentedBarProps {
  segments: readonly SegmentedBarSegment[];
  max: number;
  marker?: number;
  markerLabel?: string;
  height?: number;
  className?: string;
  ariaLabel?: string;
}

export function SegmentedBar({
  segments,
  max,
  marker,
  markerLabel,
  height = 6,
  className = "",
  ariaLabel,
}: SegmentedBarProps) {
  const safeMax = Number.isFinite(max) && max > 0 ? max : 0;
  const visible = segments.filter((seg) => Number.isFinite(seg.value) && seg.value > 0);
  const total = visible.reduce((sum, seg) => sum + seg.value, 0);
  const denom = Math.max(safeMax, total);
  const markerRatio =
    marker !== undefined && Number.isFinite(marker) && safeMax > 0
      ? Math.min(1, Math.max(0, marker / denom))
      : null;

  return (
    <div
      className={["segmented-bar", className].filter(Boolean).join(" ")}
      style={{ "--bar-h": `${height}px` } as CSSProperties}
      role="meter"
      aria-label={ariaLabel}
      aria-valuemin={0}
      aria-valuemax={safeMax}
      aria-valuenow={Math.min(total, safeMax)}
    >
      <div className="segmented-bar-track">
        {denom > 0 &&
          visible.map((seg) => {
            const pct = (seg.value / denom) * 100;
            const tip = seg.detail ? `${seg.label} · ${seg.detail}` : seg.label;
            const barEl = (
              <span
                className={[
                  "segmented-bar-seg",
                  "seg-tone-" + (seg.tone ?? "accent"),
                  seg.striped ? "is-striped" : "",
                ]
                  .filter(Boolean)
                  .join(" ")}
                style={{
                  width: `${pct}%`,
                  ...(seg.color ? { backgroundColor: seg.color } : {}),
                }}
              />
            );
            return tip ? (
              <Tooltip key={seg.key} content={tip} side="top" delayMs={80}>
                {barEl}
              </Tooltip>
            ) : (
              <span
                key={seg.key}
                className={[
                  "segmented-bar-seg",
                  "seg-tone-" + (seg.tone ?? "accent"),
                  seg.striped ? "is-striped" : "",
                ]
                  .filter(Boolean)
                  .join(" ")}
                style={{
                  width: `${pct}%`,
                  ...(seg.color ? { backgroundColor: seg.color } : {}),
                }}
              />
            );
          })}
      </div>
      {markerRatio !== null &&
        (markerLabel ? (
          <Tooltip content={markerLabel} side="top" delayMs={0}>
            <span
              className="segmented-bar-marker is-labeled"
              style={{ left: `${markerRatio * 100}%` }}
              tabIndex={0}
              role="note"
              aria-label={markerLabel}
            />
          </Tooltip>
        ) : (
          <span
            className="segmented-bar-marker"
            style={{ left: `${markerRatio * 100}%` }}
            aria-hidden="true"
          />
        ))}
    </div>
  );
}

/* ---------- 紧凑指标徽标（MetricChip） ---------- */

export type MetricChipDot = "ok" | "warn" | "bad" | "idle" | "busy";
export type MetricChipTone =
  | "neutral"
  | "accent"
  | "success"
  | "warning"
  | "danger"
  | "muted";

export interface MetricChipProps {
  icon?: ReactNode;
  dot?: MetricChipDot;
  label?: string;
  value: ReactNode;
  tone?: MetricChipTone;
  title?: string;
  onClick?: () => void;
  className?: string;
}

export function MetricChip({
  icon,
  dot,
  label,
  value,
  tone = "neutral",
  title,
  onClick,
  className = "",
}: MetricChipProps) {
  const classes = [
    "metric-chip",
    "metric-chip-" + tone,
    onClick ? "is-interactive" : "",
    className,
  ]
    .filter(Boolean)
    .join(" ");

  const inner = (
    <>
      {dot && <span className={"metric-chip-dot dot-state-" + dot} aria-hidden="true" />}
      {icon && (
        <span className="metric-chip-icon" aria-hidden="true">
          {icon}
        </span>
      )}
      {label && <span className="metric-chip-label">{label}</span>}
      <span className="metric-chip-value num">{value}</span>
    </>
  );

  if (onClick) {
    return (
      <button type="button" className={classes} title={title} onClick={onClick}>
        {inner}
      </button>
    );
  }
  return (
    <span className={classes} title={title}>
      {inner}
    </span>
  );
}

/* ---------- 平滑折叠容器（Disclosure：grid-template-rows 0fr -> 1fr，支持可中断惰性挂载） ---------- */

const DISCLOSURE_EXIT_MS = 260;

/**
 * 折叠面板挂载与动效生命周期：
 * - lazy=false：始终保留子节点，直接同步开关态；
 * - lazy=true：折叠态卸载子节点，展开时先以 0fr 挂载再于下一帧平滑展开，
 *   收起时等 grid-template-rows 过渡完成后卸载，且中途再次展开可立即可中断反转。
 */
export function useCollapsiblePresence(
  open: boolean,
  lazy = true,
  exitMs = DISCLOSURE_EXIT_MS,
): {
  mounted: boolean;
  visualOpen: boolean;
  panelRef: RefObject<HTMLDivElement | null>;
} {
  const panelRef = useRef<HTMLDivElement>(null);
  const [mounted, setMounted] = useState(() => !lazy || open);
  const [visualOpen, setVisualOpen] = useState(open);
  const mountedRef = useRef(mounted);
  const visualOpenRef = useRef(visualOpen);
  mountedRef.current = mounted;
  visualOpenRef.current = visualOpen;

  useEffect(() => {
    if (!lazy) {
      setMounted(true);
      setVisualOpen(open);
      return;
    }

    if (open) {
      if (prefersReducedMotion() || mountedRef.current) {
        setMounted(true);
        setVisualOpen(true);
        return;
      }
      setMounted(true);
      let raf2 = 0;
      const raf1 = requestAnimationFrame(() => {
        raf2 = requestAnimationFrame(() => {
          setVisualOpen(true);
        });
      });
      return () => {
        cancelAnimationFrame(raf1);
        cancelAnimationFrame(raf2);
      };
    }

    setVisualOpen(false);
    if (!mountedRef.current) return;
    if (!visualOpenRef.current || prefersReducedMotion() || exitMs <= 0) {
      setMounted(false);
      return;
    }

    const panel = panelRef.current;
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      window.clearTimeout(timer);
      panel?.removeEventListener("transitionend", onTransitionEnd);
      setMounted(false);
    };
    const onTransitionEnd = (event: TransitionEvent) => {
      if (event.target === panel && event.propertyName === "grid-template-rows") {
        finish();
      }
    };
    panel?.addEventListener("transitionend", onTransitionEnd);
    const timer = window.setTimeout(finish, exitMs);
    return () => {
      done = true;
      window.clearTimeout(timer);
      panel?.removeEventListener("transitionend", onTransitionEnd);
    };
  }, [open, lazy, exitMs]);

  return {
    mounted: !lazy || mounted,
    visualOpen: !lazy ? open : visualOpen,
    panelRef,
  };
}

export interface DisclosureProps {
  open?: boolean;
  defaultOpen?: boolean;
  onOpenChange?: (open: boolean) => void;
  summary: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  /** 折叠态卸载子节点，仅在展开及收起退场动画期间挂载 DOM。 */
  lazy?: boolean;
  variant?: "card" | "row" | "subtle";
  className?: string;
  summaryClassName?: string;
  bodyClassName?: string;
}

export function Disclosure({
  open,
  defaultOpen = false,
  onOpenChange,
  summary,
  actions,
  children,
  lazy = false,
  variant = "row",
  className = "",
  summaryClassName = "",
  bodyClassName = "",
}: DisclosureProps) {
  const bodyId = useId();
  const [internalOpen, setInternalOpen] = useState(defaultOpen);
  const isControlled = open !== undefined;
  const isOpen = isControlled ? open : internalOpen;
  const { mounted, visualOpen, panelRef } = useCollapsiblePresence(isOpen, lazy);

  const toggle = () => {
    const next = !isOpen;
    if (!isControlled) setInternalOpen(next);
    onOpenChange?.(next);
  };

  return (
    <div
      className={[
        "disclosure",
        "disclosure-" + variant,
        visualOpen ? "is-open" : "",
        className,
      ]
        .filter(Boolean)
        .join(" ")}
    >
      <div className={["disclosure-head", summaryClassName].filter(Boolean).join(" ")}>
        <button
          type="button"
          className="disclosure-trigger"
          aria-expanded={isOpen}
          aria-controls={bodyId}
          onClick={toggle}
        >
          <ChevronRight size={15} className="disclosure-chevron" aria-hidden="true" />
          <span className="disclosure-summary">{summary}</span>
        </button>
        {actions && <div className="disclosure-actions">{actions}</div>}
      </div>
      <div
        ref={panelRef}
        id={bodyId}
        className="disclosure-panel"
        aria-hidden={!visualOpen || undefined}
        inert={!isOpen ? true : undefined}
      >
        <div className="disclosure-panel-inner">
          {mounted && (
            <div className={["disclosure-body", bodyClassName].filter(Boolean).join(" ")}>
              {children}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

/* ---------- 空状态、单色进度条、横幅、加载、快捷键 ---------- */

export function EmptyState({
  icon: Icon,
  title,
  children,
  action,
  compact = false,
}: {
  icon?: LucideIcon;
  title: string;
  children?: ReactNode;
  action?: ReactNode;
  compact?: boolean;
}) {
  return (
    <div className={"empty" + (compact ? " empty-compact" : "")}>
      {Icon && (
        <span className="empty-icon">
          <Icon size={20} aria-hidden="true" />
        </span>
      )}
      <h3>{title}</h3>
      {children && <p>{children}</p>}
      {action && <div className="empty-action">{action}</div>}
    </div>
  );
}

export function Meter({
  value,
  max,
  marker,
  tone = "accent",
  label,
}: {
  value: number;
  max: number;
  marker?: number;
  tone?: Tone;
  label: string;
}) {
  const ratio = max > 0 ? Math.min(1, Math.max(0, value / max)) : 0;
  return (
    <div
      className={"meter meter-" + tone}
      role="meter"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={max}
      aria-valuenow={Math.min(value, max)}
    >
      <span className="meter-fill" style={{ width: ratio * 100 + "%" }} />
      {marker !== undefined && max > 0 && (
        <span
          className="meter-marker"
          style={{ left: Math.min(1, Math.max(0, marker / max)) * 100 + "%" }}
        />
      )}
    </div>
  );
}

export function Banner({
  tone = "accent",
  icon: Icon,
  title,
  children,
  actions,
}: {
  tone?: Tone;
  icon?: LucideIcon;
  title?: string;
  children?: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <div className={"banner banner-" + tone} role={tone === "danger" ? "alert" : "status"}>
      {Icon && <Icon className="banner-icon" size={17} aria-hidden="true" />}
      <div className="banner-text">
        {title && <strong>{title}</strong>}
        {children && <span>{children}</span>}
      </div>
      {actions && <div className="banner-actions">{actions}</div>}
    </div>
  );
}

export function Spinner({ label = "正在加载" }: { label?: string }) {
  return (
    <span className="spinner" role="status">
      <LoaderCircle className="spin" size={16} aria-hidden="true" />
      <span>{label}</span>
    </span>
  );
}

export function Kbd({ children }: { children: ReactNode }) {
  return <kbd>{children}</kbd>;
}
