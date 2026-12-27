import { Suspense, lazy, useState } from "react";
import type { ComponentProps } from "react";
import { useUnsavedChanges } from "../lib/navigation";
import { useMediaQuery } from "../lib/ui";
import { ContentBoundary } from "./ContentBoundary";
import { Segmented, Spinner } from "./primitives";

const CodeEditor = lazy(() => import("./CodeEditor"));
const MarkdownPreview = lazy(() => import("./MarkdownPreview"));

type EditorMode = "edit" | "split" | "preview";
const modes = [
  { value: "edit", label: "编辑" },
  { value: "split", label: "分栏" },
  { value: "preview", label: "预览" },
] as const;
const narrowModes = modes.filter(({ value }) => value !== "split");

function readMode(): EditorMode {
  try {
    const value = localStorage.getItem("editor-mode");
    return value === "split" || value === "preview" ? value : "edit";
  } catch {
    return "edit";
  }
}

export function useEditorLayout(markdown: boolean, remember = false) {
  const [selected, select] = useState<EditorMode>(remember ? readMode : "edit");
  const canSplit = useMediaQuery("(min-width: 960px)");
  const mode = !markdown || (!canSplit && selected === "split") ? "edit" : selected;
  const selector = markdown && (
    <Segmented
      size="sm"
      label="编辑器布局"
      value={mode}
      options={canSplit ? modes : narrowModes}
      onChange={(next) => {
        select(next);
        if (!remember) return;
        try {
          localStorage.setItem("editor-mode", next);
        } catch {
          /* 存储受限时保留当前页面的选择。 */
        }
      }}
    />
  );
  return { mode, selector };
}

export function PreviewPane({ content, dirty }: { content: string; dirty?: boolean }) {
  return (
    <ContentBoundary label="Markdown 预览" dirty={dirty}>
      <Suspense fallback={<Spinner label="正在加载预览" />}>
        <MarkdownPreview content={content} />
      </Suspense>
    </ContentBoundary>
  );
}

type EditorPanesProps = Omit<ComponentProps<typeof CodeEditor>, "visible"> & {
  mode: EditorMode;
  dirty: boolean;
};

/** 编辑器与预览分别处理加载失败，切换布局时保留编辑器和上层草稿。 */
export function EditorPanes({ mode, dirty, ...editor }: EditorPanesProps) {
  useUnsavedChanges(dirty);
  const hidden = mode === "preview";
  return (
    <div className={"editor-body mode-" + mode}>
      <div
        className={"editor-pane editor-pane-code" + (hidden ? " is-hidden" : "")}
        aria-hidden={hidden || undefined}
        inert={hidden}
      >
        <ContentBoundary label="编辑器" dirty={dirty}>
          <Suspense fallback={<Spinner label="正在加载编辑器" />}>
            <CodeEditor {...editor} visible={!hidden} />
          </Suspense>
        </ContentBoundary>
      </div>
      {mode !== "edit" && (
        <div className="editor-pane editor-pane-preview">
          <PreviewPane content={editor.value} dirty={dirty} />
        </div>
      )}
    </div>
  );
}
