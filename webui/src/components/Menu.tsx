import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { createPortal } from "react-dom";
import { Ellipsis } from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { prefersReducedMotion } from "../lib/navigation";

const CLOSE_MS = 120;

function isAnchorClipped(el: HTMLElement, rect: DOMRect): boolean {
  if (
    (rect.width === 0 && rect.height === 0) ||
    rect.bottom <= 0 ||
    rect.top >= window.innerHeight ||
    rect.right <= 0 ||
    rect.left >= window.innerWidth
  ) {
    return true;
  }
  let parent = el.parentElement;
  while (parent && parent !== document.body) {
    const style = getComputedStyle(parent);
    if (/(auto|scroll|hidden|clip)/.test(style.overflowY + " " + style.overflowX)) {
      const bounds = parent.getBoundingClientRect();
      if (
        rect.bottom <= bounds.top ||
        rect.top >= bounds.bottom ||
        rect.right <= bounds.left ||
        rect.left >= bounds.right
      ) {
        return true;
      }
    }
    parent = parent.parentElement;
  }
  return false;
}

export interface MenuItem {
  label: string;
  icon?: LucideIcon;
  danger?: boolean;
  disabled?: boolean;
  onSelect: () => void;
}

/** 溢出菜单：方向键与 Home/End 移动，回车选择，Esc、点击外部或锚点滚出视口自动关闭。 */
export function Menu({
  items,
  label = "更多操作",
  trigger,
}: {
  items: MenuItem[];
  label?: string;
  trigger?: (props: { onClick: () => void; "aria-expanded": boolean }) => ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const [mounted, setMounted] = useState(false);
  const [closing, setClosing] = useState(false);
  const [active, setActive] = useState(0);
  const [position, setPosition] = useState<{ top: number; left: number } | null>(null);
  const anchor = useRef<HTMLSpanElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const closeTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const id = useId();
  const enabled = items.map((item, index) => (item.disabled ? -1 : index)).filter((i) => i >= 0);

  const beginClose = useCallback((restoreFocus = false) => {
    clearTimeout(closeTimer.current);
    closeTimer.current = undefined;
    setOpen(false);
    if (restoreFocus) anchor.current?.querySelector<HTMLElement>("button")?.focus();
    if (prefersReducedMotion()) {
      setClosing(false);
      setMounted(false);
      setPosition(null);
      return;
    }
    setClosing(true);
    closeTimer.current = setTimeout(() => {
      closeTimer.current = undefined;
      setClosing(false);
      setMounted(false);
      setPosition(null);
    }, CLOSE_MS);
  }, []);

  useEffect(() => {
    return () => {
      clearTimeout(closeTimer.current);
    };
  }, []);

  useLayoutEffect(() => {
    if (!open) return;
    const place = () => {
      const anchorEl = anchor.current;
      if (!anchorEl) return;
      const rect = anchorEl.getBoundingClientRect();
      if (isAnchorClipped(anchorEl, rect)) {
        beginClose(false);
        return;
      }
      const width = panel.current?.offsetWidth ?? 200;
      const height = panel.current?.offsetHeight ?? 0;
      const below = rect.bottom + 4 + height <= window.innerHeight - 8;
      setPosition({
        top: below ? rect.bottom + 4 : Math.max(8, rect.top - 4 - height),
        left: Math.max(8, Math.min(rect.right - width, window.innerWidth - width - 8)),
      });
    };
    place();
    window.addEventListener("resize", place);
    document.addEventListener("scroll", place, true);
    return () => {
      window.removeEventListener("resize", place);
      document.removeEventListener("scroll", place, true);
    };
  }, [open, beginClose]);

  useEffect(() => {
    if (!open) return;
    const outside = (event: Event) => {
      if (
        event.target instanceof Node &&
        !anchor.current?.contains(event.target) &&
        !panel.current?.contains(event.target)
      )
        beginClose(false);
    };
    document.addEventListener("pointerdown", outside);
    requestAnimationFrame(() => panel.current?.focus());
    return () => document.removeEventListener("pointerdown", outside);
  }, [open, beginClose]);

  const toggle = () => {
    if (open) {
      beginClose(false);
      return;
    }
    clearTimeout(closeTimer.current);
    closeTimer.current = undefined;
    setClosing(false);
    setActive(enabled[0] ?? 0);
    setMounted(true);
    setOpen(true);
  };

  const activeId = enabled.includes(active) ? id + "-item-" + active : undefined;

  return (
    <span ref={anchor} className="menu-anchor">
      {trigger ? (
        trigger({ onClick: toggle, "aria-expanded": open })
      ) : (
        <button
          type="button"
          className="icon-btn"
          aria-label={label}
          title={label}
          aria-haspopup="menu"
          aria-expanded={open}
          aria-controls={open ? id : undefined}
          onClick={toggle}
        >
          <Ellipsis size={17} aria-hidden="true" />
        </button>
      )}
      {mounted &&
        createPortal(
          <div
            ref={panel}
            id={id}
            role="menu"
            tabIndex={-1}
            aria-label={label}
            aria-activedescendant={activeId}
            className={[
              "menu",
              !position ? "menu-positioning" : "",
              closing ? "is-closing" : "",
            ]
              .filter(Boolean)
              .join(" ")}
            style={
              position
                ? { top: position.top, left: position.left, pointerEvents: closing ? "none" : undefined }
                : undefined
            }
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                event.preventDefault();
                event.stopPropagation();
                beginClose(true);
              } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
                event.preventDefault();
                if (!enabled.length) return;
                const at = enabled.indexOf(active);
                const step = event.key === "ArrowDown" ? 1 : -1;
                const base = at < 0 ? (step > 0 ? -1 : 0) : at;
                setActive(enabled[(base + step + enabled.length) % enabled.length]);
              } else if (event.key === "Home") {
                event.preventDefault();
                if (enabled.length) setActive(enabled[0]);
              } else if (event.key === "End") {
                event.preventDefault();
                if (enabled.length) setActive(enabled[enabled.length - 1]);
              } else if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                const item = items[active];
                if (item && !item.disabled) {
                  beginClose(true);
                  item.onSelect();
                }
              } else if (event.key === "Tab") beginClose(false);
            }}
          >
            {items.map((item, index) => {
              const Icon = item.icon;
              return (
                <button
                  key={item.label}
                  id={id + "-item-" + index}
                  type="button"
                  role="menuitem"
                  tabIndex={-1}
                  disabled={item.disabled}
                  className={
                    "menu-item" +
                    (index === active ? " active" : "") +
                    (item.danger ? " danger" : "")
                  }
                  onPointerMove={() => !item.disabled && setActive(index)}
                  onClick={() => {
                    beginClose(true);
                    item.onSelect();
                  }}
                >
                  {Icon && <Icon size={15} aria-hidden="true" />}
                  {item.label}
                </button>
              );
            })}
          </div>,
          anchor.current?.closest("dialog") ?? document.body,
        )}
    </span>
  );
}
