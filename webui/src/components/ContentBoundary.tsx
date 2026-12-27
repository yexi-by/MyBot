import { Component } from "react";
import type { ReactNode } from "react";
import { CircleAlert } from "lucide-react";
import { useConfig } from "../lib/config";
import { Button, EmptyState } from "./primitives";

// 保留原始异常交给最近的 React 边界，避免自动刷新打断其他区域的编辑。
const importErrors = new WeakSet<Error>();
window.addEventListener("vite:preloadError", ({ payload }) => {
  if (payload instanceof Error) importErrors.add(payload);
});

interface ContentProps {
  label: string;
  dirty?: boolean;
}

type Failure = "load" | "render";

function ContentError({ label, dirty, failure }: ContentProps & { failure: Failure }) {
  const config = useConfig();
  const pending = dirty || config.saving || config.changed.length > 0;
  return (
    <div className="content-error" role="alert">
      <EmptyState
        compact
        icon={CircleAlert}
        title={label + (failure === "load" ? "加载失败" : "显示异常")}
        action={
          <Button disabled={pending} onClick={() => window.location.reload()}>
            刷新页面
          </Button>
        }
      >
        {failure === "load" && "控制台可能已更新。"}
        {pending ? "请先保存修改，再刷新页面。" : "请刷新页面重试。"}
      </EmptyState>
    </div>
  );
}

export class ContentBoundary extends Component<ContentProps & { children: ReactNode }> {
  state: { failure: Failure | null } = { failure: null };

  static getDerivedStateFromError(error: unknown) {
    return { failure: error instanceof Error && importErrors.has(error) ? "load" : "render" };
  }

  render() {
    const { label, dirty, children } = this.props;
    if (!this.state.failure) return children;
    return <ContentError label={label} dirty={dirty} failure={this.state.failure} />;
  }
}
