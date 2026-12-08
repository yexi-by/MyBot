import { useEffect, useRef, useState } from "react";
import { CircleAlert, CircleCheck, Info, X } from "lucide-react";
import { prefersReducedMotion } from "../lib/navigation";
import { dismissToast, settleDialog, useUi } from "../lib/ui";
import type { ConfirmRequest, PromptRequest, Toast } from "../lib/ui";
import { Dialog } from "./Dialog";
import { Button, IconButton } from "./primitives";

const TOAST_EXIT_MS = 120;

/** 由 lib/ui 的 confirm / prompt 驱动的全局对话框。 */
export function GlobalDialog() {
  const { dialog } = useUi();
  const [value, setValue] = useState("");
  const [touched, setTouched] = useState(false);
  // 退场动效期间保留上一帧内容，避免文字瞬间清空。
  const lastDialogRef = useRef<ConfirmRequest | PromptRequest | null>(null);
  if (dialog) lastDialogRef.current = dialog;
  const shown = dialog ?? lastDialogRef.current;

  useEffect(() => {
    setValue(dialog?.kind === "prompt" ? dialog.initial : "");
    setTouched(false);
  }, [dialog]);

  const error = shown?.kind === "prompt" ? shown.validate(value.trim()) : "";
  const submit = () => {
    if (!dialog) return;
    if (dialog.kind === "confirm") settleDialog(true);
    else {
      setTouched(true);
      if (value.trim() && !error) settleDialog(value.trim());
    }
  };
  return (
    <Dialog
      open={!!dialog}
      size="sm"
      title={shown?.title ?? ""}
      onClose={() => settleDialog(null)}
      footer={
        <>
          {/* 危险操作默认聚焦“取消”，避免回车误确认。 */}
          <Button
            onClick={() => settleDialog(null)}
            data-autofocus={shown?.kind === "confirm" && shown.danger ? true : undefined}
          >
            取消
          </Button>
          <Button
            variant={shown?.kind === "confirm" && shown.danger ? "danger" : "primary"}
            onClick={submit}
            data-autofocus={shown?.kind === "confirm" && !shown.danger ? true : undefined}
          >
            {shown?.confirmLabel}
          </Button>
        </>
      }
    >
      {shown?.message && <p className="dialog-message">{shown.message}</p>}
      {shown?.kind === "prompt" && (
        <label className="field">
          <span className="field-label">{shown.label}</span>
          <input
            className="input"
            value={value}
            placeholder={shown.placeholder}
            aria-invalid={touched && !!error}
            onChange={(event) => setValue(event.target.value)}
            onBlur={() => setTouched(true)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                event.preventDefault();
                submit();
              }
            }}
          />
          {touched && error && <span className="field-error">{error}</span>}
        </label>
      )}
    </Dialog>
  );
}

type RenderedToast = Toast & { closing?: boolean };

const icons = { success: CircleCheck, danger: CircleAlert, neutral: Info };
export function Toasts() {
  const { toasts } = useUi();
  const [rendered, setRendered] = useState<RenderedToast[]>(() => toasts);
  const exitTimers = useRef(new Map<number, ReturnType<typeof setTimeout>>());

  useEffect(() => {
    const activeIds = new Set(toasts.map((item) => item.id));
    const reduced = prefersReducedMotion();
    setRendered((prev) => {
      const next: RenderedToast[] = [];
      const seen = new Set<number>();
      for (const item of prev) {
        if (activeIds.has(item.id)) {
          const fresh = toasts.find((entry) => entry.id === item.id) ?? item;
          next.push({ ...fresh, closing: false });
          seen.add(item.id);
        } else if (!reduced) {
          next.push({ ...item, closing: true });
          seen.add(item.id);
          if (!exitTimers.current.has(item.id)) {
            const timer = setTimeout(() => {
              exitTimers.current.delete(item.id);
              setRendered((list) => list.filter((entry) => entry.id !== item.id));
            }, TOAST_EXIT_MS);
            exitTimers.current.set(item.id, timer);
          }
        }
      }
      for (const item of toasts) {
        if (!seen.has(item.id)) next.push(item);
      }
      return next;
    });
  }, [toasts]);

  useEffect(() => {
    const timers = exitTimers.current;
    return () => {
      timers.forEach((timer) => clearTimeout(timer));
      timers.clear();
    };
  }, []);

  return (
    <div className="toasts" aria-live="polite">
      {rendered.map((item) => {
        const Icon = icons[item.tone];
        return (
          <div
            key={item.id}
            className={"toast toast-" + item.tone + (item.closing ? " is-closing" : "")}
            role="status"
          >
            <Icon size={16} aria-hidden="true" />
            <span className="grow">{item.message}</span>
            <IconButton
              icon={X}
              size="sm"
              label="关闭通知"
              disabled={item.closing}
              onClick={() => dismissToast(item.id)}
            />
          </div>
        );
      })}
    </div>
  );
}
