import { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import {
  Check,
  CircleAlert,
  Copy,
  FileText,
  LoaderCircle,
  PencilLine,
  RotateCw,
  TriangleAlert,
} from "lucide-react";
import { ApiError, errorMessage, get, isOffline, put } from "../lib/api";
import { pollConfig, recordSave } from "../lib/config";
import { formatClock, formatNumber } from "../lib/format";
import { setNavigationGuard } from "../lib/navigation";
import type { FileEnvelope } from "../lib/types";
import {
  confirm,
  isMacPlatform,
  modKeyLabel,
  setActiveSaver,
  toast,
  useMediaQuery,
} from "../lib/ui";
import { Dialog } from "./Dialog";
import { Banner, Button, EmptyState, Segmented, Spinner, Tooltip } from "./primitives";
import { CopyButton, copyText } from "./shell";

const CodeEditor = lazy(() => import("./CodeEditor"));
const MarkdownPreview = lazy(() => import("./MarkdownPreview"));

type Mode = "edit" | "split" | "preview";
const allModes: { value: Mode; label: string }[] = [
  { value: "edit", label: "编辑" },
  { value: "split", label: "分栏" },
  { value: "preview", label: "预览" },
];
const narrowModes: { value: Mode; label: string }[] = [
  { value: "edit", label: "编辑" },
  { value: "preview", label: "预览" },
];

function readMode(): Mode {
  try {
    const value = localStorage.getItem("editor-mode");
    return value === "split" || value === "preview" ? value : "edit";
  } catch {
    return "edit";
  }
}

const fileUrl = (path: string) => "/api/files?path=" + encodeURIComponent(path);

interface CompareLine {
  no: number;
  text: string;
  changed: boolean;
}

const MAX_DIFF_LINES = 1500;
const MAX_LCS_CELLS = 1_500_000;

function buildDiffPair(
  localText: string,
  externalText: string,
): {
  local: { lines: CompareLine[]; changedCount: number };
  external: { lines: CompareLine[]; changedCount: number };
} {
  const a = localText ? localText.split("\n") : [];
  const b = externalText ? externalText.split("\n") : [];
  if (a.length > MAX_DIFF_LINES || b.length > MAX_DIFF_LINES) {
    return {
      local: {
        lines: a.map((text, index) => ({ no: index + 1, text, changed: false })),
        changedCount: 0,
      },
      external: {
        lines: b.map((text, index) => ({ no: index + 1, text, changed: false })),
        changedCount: 0,
      },
    };
  }

  let prefix = 0;
  const minLen = Math.min(a.length, b.length);
  while (prefix < minLen && a[prefix] === b[prefix]) prefix++;

  let suffix = 0;
  while (
    suffix < minLen - prefix &&
    a[a.length - 1 - suffix] === b[b.length - 1 - suffix]
  ) {
    suffix++;
  }

  const aMatched = new Uint8Array(a.length);
  const bMatched = new Uint8Array(b.length);
  for (let i = 0; i < prefix; i++) {
    aMatched[i] = 1;
    bMatched[i] = 1;
  }
  for (let i = 0; i < suffix; i++) {
    aMatched[a.length - 1 - i] = 1;
    bMatched[b.length - 1 - i] = 1;
  }

  const m = a.length - prefix - suffix;
  const n = b.length - prefix - suffix;
  if (m > 0 && n > 0) {
    if (m * n <= MAX_LCS_CELLS) {
      const cols = n + 1;
      const dp = new Int32Array((m + 1) * cols);
      for (let i = m - 1; i >= 0; i--) {
        const ai = a[prefix + i];
        const row = i * cols;
        const nextRow = (i + 1) * cols;
        for (let j = n - 1; j >= 0; j--) {
          if (ai === b[prefix + j]) {
            dp[row + j] = dp[nextRow + j + 1] + 1;
          } else {
            const down = dp[nextRow + j];
            const right = dp[row + j + 1];
            dp[row + j] = down >= right ? down : right;
          }
        }
      }
      let i = 0;
      let j = 0;
      while (i < m && j < n) {
        if (a[prefix + i] === b[prefix + j]) {
          aMatched[prefix + i] = 1;
          bMatched[prefix + j] = 1;
          i++;
          j++;
        } else if (dp[(i + 1) * cols + j] >= dp[i * cols + j + 1]) {
          i++;
        } else {
          j++;
        }
      }
    } else {
      const bCounts = new Map<string, number>();
      for (let j = 0; j < n; j++) {
        const line = b[prefix + j];
        bCounts.set(line, (bCounts.get(line) ?? 0) + 1);
      }
      for (let i = 0; i < m; i++) {
        const line = a[prefix + i];
        const rem = bCounts.get(line) ?? 0;
        if (rem > 0) {
          bCounts.set(line, rem - 1);
          aMatched[prefix + i] = 1;
        }
      }
      const aCounts = new Map<string, number>();
      for (let i = 0; i < m; i++) {
        const line = a[prefix + i];
        aCounts.set(line, (aCounts.get(line) ?? 0) + 1);
      }
      for (let j = 0; j < n; j++) {
        const line = b[prefix + j];
        const rem = aCounts.get(line) ?? 0;
        if (rem > 0) {
          aCounts.set(line, rem - 1);
          bMatched[prefix + j] = 1;
        }
      }
    }
  }

  let localChanged = 0;
  const localLines = a.map((text, index) => {
    const changed = aMatched[index] === 0;
    if (changed) localChanged++;
    return { no: index + 1, text, changed };
  });
  let externalChanged = 0;
  const externalLines = b.map((text, index) => {
    const changed = bMatched[index] === 0;
    if (changed) externalChanged++;
    return { no: index + 1, text, changed };
  });
  return {
    local: { lines: localLines, changedCount: localChanged },
    external: { lines: externalLines, changedCount: externalChanged },
  };
}

export function ConflictCompare({
  localContent,
  externalContent,
  localLabel = "本地内容",
  externalLabel = "外部最新",
}: {
  localContent: string;
  externalContent: string;
  localLabel?: string;
  externalLabel?: string;
}) {
  const { local, external } = useMemo(
    () => buildDiffPair(localContent, externalContent),
    [localContent, externalContent],
  );

  return (
    <div className="conflict-compare">
      <section className="conflict-pane is-local" aria-label={localLabel}>
        <header className="conflict-pane-head">
          <span className="conflict-pane-title">{localLabel}</span>
          <span className="conflict-pane-meta num">
            {formatNumber(local.lines.length)} 行 · {formatNumber(localContent.length)} 字符
            {local.changedCount > 0 ? ` · ${formatNumber(local.changedCount)} 行差异` : ""}
          </span>
          <CopyButton text={localContent} label={"复制" + localLabel} size="sm" />
        </header>
        <div className="conflict-pane-body mono">
          {local.lines.length ? (
            local.lines.map((line) => (
              <div
                key={line.no}
                className={"conflict-line" + (line.changed ? " is-changed" : "")}
              >
                <span className="conflict-lineno num">{line.no}</span>
                <span className="conflict-code">{line.text || " "}</span>
              </div>
            ))
          ) : (
            <div className="conflict-empty muted">（空文件）</div>
          )}
        </div>
      </section>
      <section className="conflict-pane is-external" aria-label={externalLabel}>
        <header className="conflict-pane-head">
          <span className="conflict-pane-title">{externalLabel}</span>
          <span className="conflict-pane-meta num">
            {formatNumber(external.lines.length)} 行 · {formatNumber(externalContent.length)} 字符
            {external.changedCount > 0 ? ` · ${formatNumber(external.changedCount)} 行差异` : ""}
          </span>
          <CopyButton text={externalContent} label={"复制" + externalLabel} size="sm" />
        </header>
        <div className="conflict-pane-body mono">
          {external.lines.length ? (
            external.lines.map((line) => (
              <div
                key={line.no}
                className={"conflict-line" + (line.changed ? " is-changed" : "")}
              >
                <span className="conflict-lineno num">{line.no}</span>
                <span className="conflict-code">{line.text || " "}</span>
              </div>
            ))
          ) : (
            <div className="conflict-empty muted">（空文件）</div>
          )}
        </div>
      </section>
    </div>
  );
}

/**
 * 配置目录中的文本文件编辑器：停止输入 1 秒后自动保存，
 * 每 5 秒检查外部修改；冲突时暂停保存并提供本地与外部对照预览。
 */
export function FileEditor({
  path,
  kind,
  toolbar,
  note,
  showPath = true,
}: {
  path: string;
  kind: "markdown" | "text" | "toml";
  toolbar?: ReactNode;
  note?: ReactNode;
  /** 页面标题已显示路径时隐藏工具栏里的路径。 */
  showPath?: boolean;
}) {
  const [remote, setRemote] = useState<FileEnvelope | null>(null);
  const [content, setContent] = useState("");
  const [loadError, setLoadError] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");
  const [conflict, setConflict] = useState<FileEnvelope | null>(null);
  const [conflictOpen, setConflictOpen] = useState(false);
  const [savedAt, setSavedAt] = useState(0);
  const [mode, setMode] = useState<Mode>(readMode);
  const [copied, setCopied] = useState(false);
  const copyTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const failed = useRef<{ content: string; retryable: boolean } | null>(null);
  const retryDelay = useRef(1000);
  const latest = useRef({ remote, content, conflict, saving });
  latest.current = { remote, content, conflict, saving };
  const dirty = remote !== null && content !== remote.content;
  const canSplit = useMediaQuery("(min-width: 960px)");

  useEffect(() => () => clearTimeout(copyTimer.current), []);

  useEffect(() => {
    let cancelled = false;
    setRemote(null);
    setContent("");
    setLoadError("");
    setSaveError("");
    setConflict(null);
    setConflictOpen(false);
    failed.current = null;
    retryDelay.current = 1000;
    get<FileEnvelope>(fileUrl(path)).then(
      (data) => {
        if (cancelled) return;
        setRemote(data);
        setContent(data.content);
      },
      (error: unknown) => {
        if (!cancelled)
          setLoadError(
            error instanceof ApiError && error.status === 404
              ? "文件不存在，可能已被移动或删除"
              : errorMessage(error),
          );
      },
    );
    return () => {
      cancelled = true;
    };
  }, [path]);

  const showConflict = useCallback(async () => {
    try {
      const fresh = await get<FileEnvelope>(fileUrl(path));
      if (fresh.content === latest.current.content) {
        setRemote(fresh);
        setConflict(null);
        failed.current = null;
        setSaveError("");
        return true;
      }
      setConflict(fresh);
      setConflictOpen(true);
    } catch (error) {
      setSaveError("读取最新内容失败：" + errorMessage(error));
    }
    return false;
  }, [path]);

  const write = useCallback(
    async (text: string, sha: string): Promise<boolean> => {
      setSaving(true);
      setSaveError("");
      try {
        const data = await put<FileEnvelope>("/api/files", { path, content: text, sha });
        setRemote(data);
        setConflict(null);
        failed.current = null;
        retryDelay.current = 1000;
        setSavedAt(Date.now());
        recordSave(path, []);
        if (kind === "toml") void pollConfig();
        return true;
      } catch (error) {
        if (error instanceof ApiError && error.status === 409) return await showConflict();
        else {
          const retryable =
            isOffline(error) ||
            (error instanceof ApiError &&
              (error.status >= 500 || error.status === 408 || error.status === 429));
          failed.current = { content: text, retryable };
          retryDelay.current = Math.min(30_000, retryDelay.current * 2);
          setSaveError(errorMessage(error));
        }
        return false;
      } finally {
        setSaving(false);
      }
    },
    [path, kind, showConflict],
  );

  const saveNow = useCallback(async (): Promise<boolean> => {
    const current = latest.current;
    if (!current.remote || current.conflict || current.saving) return false;
    if (current.content === current.remote.content) return true;
    return write(current.content, current.remote.sha);
  }, [write]);

  const retrySave = useCallback(async () => {
    failed.current = null;
    retryDelay.current = 1000;
    const ok = await saveNow();
    if (ok) toast("已保存 " + path, "success");
  }, [path, saveNow]);

  useEffect(() => {
    if (
      !dirty ||
      conflict ||
      saving ||
      (content === failed.current?.content && !failed.current.retryable)
    )
      return;
    const timer = setTimeout(
      () => void saveNow(),
      content === failed.current?.content ? retryDelay.current : 1000,
    );
    return () => clearTimeout(timer);
  }, [content, dirty, conflict, saving, saveNow]);

  const loaded = remote !== null;
  useEffect(() => {
    if (!loaded) return;
    const timer = setInterval(async () => {
      const current = latest.current;
      if (document.hidden || !current.remote || current.saving) return;
      try {
        const fresh = await get<FileEnvelope>(fileUrl(path));
        if (fresh.sha === (current.conflict ?? current.remote).sha) return;
        if (current.conflict) setConflict(fresh);
        else if (current.content === current.remote.content) {
          setRemote(fresh);
          setContent(fresh.content);
        } else {
          setConflict(fresh);
          setConflictOpen(true);
        }
      } catch {
        /* 断连由全局横幅提示；文件被删除时下次保存会报错 */
      }
    }, 5000);
    return () => clearInterval(timer);
  }, [path, loaded]);

  useEffect(() => {
    setActiveSaver(() => {
      const current = latest.current;
      if (current.conflict) {
        setConflictOpen(true);
        return;
      }
      void saveNow().then((ok) => {
        if (ok) toast("已保存 " + path, "success");
      });
    });
    setNavigationGuard(async () => {
      const current = latest.current;
      if (!current.remote || current.content === current.remote.content) return true;
      if (!current.conflict && (await saveNow())) return true;
      return confirm({
        title: "放弃未保存的修改？",
        message: current.conflict
          ? "文件已被外部修改，你的内容还没有保存。离开前可以先复制本地内容。"
          : "文件没有保存成功，离开后这些修改会丢失。",
        confirmLabel: "放弃并离开",
        danger: true,
      });
    });
    const unload = (event: BeforeUnloadEvent) => {
      const current = latest.current;
      if (current.remote && current.content !== current.remote.content) event.preventDefault();
    };
    window.addEventListener("beforeunload", unload);
    return () => {
      setActiveSaver(null);
      setNavigationGuard(null);
      window.removeEventListener("beforeunload", unload);
    };
  }, [path, saveNow]);

  const handleCopyAll = useCallback(async () => {
    if (await copyText(latest.current.content)) {
      setCopied(true);
      clearTimeout(copyTimer.current);
      copyTimer.current = setTimeout(() => setCopied(false), 1600);
      toast("已复制全文", "success");
    } else {
      toast("复制失败，请在编辑器中全选后手动复制", "danger");
    }
  }, []);

  if (loadError)
    return (
      <div className="file-editor">
        <EmptyState icon={CircleAlert} title="无法打开文件">
          {loadError}
        </EmptyState>
      </div>
    );

  const saveShortcut = isMacPlatform() ? modKeyLabel() + "S" : modKeyLabel() + "+S";
  const status = !remote
    ? {
        icon: LoaderCircle,
        text: "正在读取…",
        tone: "neutral",
        spin: true,
        action: null as (() => void) | null,
        tip: "",
        shortcut: undefined as string | undefined,
      }
    : saving
      ? {
          icon: LoaderCircle,
          text: "保存中…",
          tone: "neutral",
          spin: true,
          action: null,
          tip: "",
          shortcut: undefined,
        }
      : conflict
        ? {
            icon: TriangleAlert,
            text: "外部已修改",
            tone: "warning",
            spin: false,
            action: () => setConflictOpen(true),
            tip: "点击对照本地与外部内容并处理冲突",
            shortcut: undefined,
          }
        : saveError
          ? {
              icon: RotateCw,
              text: "保存失败 · 重试",
              tone: "danger",
              spin: false,
              action: () => void retrySave(),
              tip: "点击重试保存",
              shortcut: saveShortcut,
            }
          : dirty
            ? {
                icon: PencilLine,
                text: "未保存",
                tone: "dirty",
                spin: false,
                action: () =>
                  void saveNow().then((ok) => {
                    if (ok) toast("已保存 " + path, "success");
                  }),
                tip: "点击立即保存",
                shortcut: saveShortcut,
              }
            : {
                icon: Check,
                text: savedAt ? "已保存 " + formatClock(savedAt / 1000) : "已保存",
                tone: "success",
                spin: false,
                action: null,
                tip: "停止编辑约 1 秒后自动保存",
                shortcut: undefined,
              };

  const StatusIcon = status.icon;
  const markdownMode = kind === "markdown";
  const effectiveMode: Mode = !canSplit && mode === "split" ? "edit" : mode;
  const view: Mode = markdownMode ? effectiveMode : "edit";
  const lines = content ? content.split("\n").length : 0;

  const statusPill = status.action ? (
    <Tooltip content={status.tip} shortcut={status.shortcut} side="bottom" delayMs={120}>
      <button
        type="button"
        className={"save-status save-" + status.tone}
        onClick={status.action}
      >
        <StatusIcon size={14} className={status.spin ? "spin" : undefined} aria-hidden="true" />
        <span>{status.text}</span>
      </button>
    </Tooltip>
  ) : (
    <Tooltip content={status.tip} side="bottom" delayMs={250} disabled={!status.tip}>
      <span className={"save-status save-" + status.tone} role="status">
        <StatusIcon size={14} className={status.spin ? "spin" : undefined} aria-hidden="true" />
        <span>{status.text}</span>
      </span>
    </Tooltip>
  );

  return (
    <div className="file-editor">
      <div className="editor-toolbar">
        <div className="editor-file">
          {showPath ? (
            <>
              <FileText size={16} aria-hidden="true" />
              <span className="mono truncate" title={path}>
                {path}
              </span>
            </>
          ) : (
            <>
              <span className="editor-meta-stats num">
                {formatNumber(content.length)} 字符 · {formatNumber(lines)} 行
              </span>
              <Button
                size="sm"
                variant="ghost"
                icon={copied ? Check : Copy}
                disabled={!remote}
                onClick={() => void handleCopyAll()}
              >
                {copied ? "已复制" : "复制全文"}
              </Button>
            </>
          )}
          {toolbar}
        </div>
        <div className="editor-toolbar-right">
          {statusPill}
          {markdownMode && (
            <Segmented
              size="sm"
              label="编辑器布局"
              value={effectiveMode}
              options={canSplit ? allModes : narrowModes}
              onChange={(next) => {
                setMode(next);
                try {
                  localStorage.setItem("editor-mode", next);
                } catch {
                  /* 忽略 */
                }
              }}
            />
          )}
        </div>
      </div>
      {conflict && !conflictOpen && (
        <Banner
          tone="warning"
          icon={TriangleAlert}
          title="文件已被外部修改"
          actions={
            <Button size="sm" onClick={() => setConflictOpen(true)}>
              对照与处理
            </Button>
          }
        >
          自动保存已暂停。
        </Banner>
      )}
      {saveError && (
        <Banner
          tone="danger"
          icon={CircleAlert}
          title="保存失败"
          actions={
            <Button size="sm" loading={saving} onClick={() => void retrySave()}>
              重试保存
            </Button>
          }
        >
          {saveError}
        </Banner>
      )}
      <div className={"editor-body mode-" + view}>
        {!remote ? (
          <div className="editor-loading">
            <Spinner label="正在读取文件" />
          </div>
        ) : (
          <>
            <div
              className={
                "editor-pane editor-pane-code" + (view === "preview" ? " is-hidden" : "")
              }
              aria-hidden={view === "preview" || undefined}
              inert={view === "preview" ? true : undefined}
            >
              <Suspense fallback={<Spinner label="正在加载编辑器" />}>
                <CodeEditor
                  key={path}
                  value={content}
                  onChange={setContent}
                  markdownMode={markdownMode}
                  label={path + " 的内容"}
                  visible={view !== "preview"}
                />
              </Suspense>
            </div>
            {view !== "edit" && (
              <div className="editor-pane editor-pane-preview">
                <Suspense fallback={<Spinner label="正在加载预览" />}>
                  <MarkdownPreview content={content} />
                </Suspense>
              </div>
            )}
          </>
        )}
      </div>
      {(showPath || note) && (
        <div className="editor-footer">
          {showPath ? (
            <span className="num">
              {formatNumber(content.length)} 字符 · {formatNumber(lines)} 行
            </span>
          ) : (
            <span className="editor-shortcut-hint">{saveShortcut} 立即保存</span>
          )}
          {note && <span className="grow editor-note">{note}</span>}
        </div>
      )}
      <Dialog
        open={conflictOpen && !!conflict}
        size="lg"
        title="文件已被外部修改"
        description={path + " 在编辑期间发生了外部变更，自动保存已暂停。请对照两侧内容后决定保留哪一份。"}
        onClose={() => setConflictOpen(false)}
        footer={
          <>
            <Button onClick={() => setConflictOpen(false)} data-autofocus>
              继续编辑
            </Button>
            <Button
              variant="danger-ghost"
              disabled={saving}
              onClick={() => {
                if (!conflict) return;
                setRemote(conflict);
                setContent(conflict.content);
                setConflict(null);
                setConflictOpen(false);
                toast("已加载外部最新内容");
              }}
            >
              放弃我的修改
            </Button>
            <Button
              variant="primary"
              loading={saving}
              onClick={async () => {
                if (!conflict) return;
                if (await write(latest.current.content, conflict.sha)) {
                  setConflictOpen(false);
                  toast("已用本地内容覆盖", "success");
                }
              }}
            >
              用我的内容覆盖
            </Button>
          </>
        }
      >
        {conflict && (
          <ConflictCompare localContent={content} externalContent={conflict.content} />
        )}
      </Dialog>
    </div>
  );
}
