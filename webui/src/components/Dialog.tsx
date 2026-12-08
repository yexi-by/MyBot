import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { X } from "lucide-react";
import { prefersReducedMotion } from "../lib/navigation";
import { IconButton } from "./primitives";

const CLOSE_MS = 120;

function restoreFocus(previous: HTMLElement | null) {
  if (previous && previous.isConnected) {
    previous.focus({ preventScroll: true });
    return;
  }
  document.getElementById("main")?.focus({ preventScroll: true });
}

/** 基于原生 dialog 的模态框；variant="drawer" 时从右侧滑出。 */
export function Dialog({
  open,
  title,
  description,
  children,
  footer,
  onClose,
  size = "md",
  variant = "modal",
  className = "",
  initialFocus = true,
}: {
  open: boolean;
  title: ReactNode;
  description?: ReactNode;
  children?: ReactNode;
  footer?: ReactNode;
  onClose: () => void;
  size?: "sm" | "md" | "lg";
  variant?: "modal" | "drawer";
  className?: string;
  initialFocus?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const previousFocus = useRef<HTMLElement | null>(null);
  const closeTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const [closing, setClosing] = useState(false);

  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (open) {
      clearTimeout(closeTimer.current);
      closeTimer.current = undefined;
      setClosing(false);
      if (!dialog.open) {
        previousFocus.current =
          document.activeElement instanceof HTMLElement ? document.activeElement : null;
        dialog.showModal();
        if (initialFocus)
          requestAnimationFrame(() =>
            dialog
              .querySelector<HTMLElement>(
                "[data-autofocus], input:not([type=checkbox]):not([disabled]), textarea",
              )
              ?.focus(),
          );
      }
      return;
    }
    if (!dialog.open) return;
    const finishClose = () => {
      closeTimer.current = undefined;
      if (dialog.open) dialog.close();
      setClosing(false);
      const prev = previousFocus.current;
      previousFocus.current = null;
      restoreFocus(prev);
    };
    if (prefersReducedMotion()) {
      finishClose();
      return;
    }
    setClosing(true);
    closeTimer.current = setTimeout(finishClose, CLOSE_MS);
    return () => {
      clearTimeout(closeTimer.current);
      closeTimer.current = undefined;
    };
  }, [open, initialFocus]);

  const showContent = open || closing;

  return (
    <dialog
      ref={ref}
      className={[
        "dialog",
        "dialog-" + variant,
        "dialog-" + size,
        closing ? "is-closing" : "",
        className,
      ]
        .filter(Boolean)
        .join(" ")}
      onCancel={(event) => {
        event.preventDefault();
        if (!closing) onClose();
      }}
      onMouseDown={(event) => {
        // 只在遮罩上按下时关闭，避免在输入框里拖选文字时误关。
        if (closing) return;
        if (event.target === event.currentTarget) {
          const rect = event.currentTarget.getBoundingClientRect();
          if (
            event.clientX < rect.left ||
            event.clientX > rect.right ||
            event.clientY < rect.top ||
            event.clientY > rect.bottom
          )
            onClose();
        }
      }}
    >
      {showContent && (
        <>
          <header className="dialog-header">
            <div className="grow">
              <h2>{title}</h2>
              {description && <p className="dialog-description">{description}</p>}
            </div>
            <IconButton icon={X} label="关闭" onClick={() => !closing && onClose()} />
          </header>
          {children !== undefined && <div className="dialog-body">{children}</div>}
          {footer && <footer className="dialog-footer">{footer}</footer>}
        </>
      )}
    </dialog>
  );
}
