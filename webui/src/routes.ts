import {
  Brain,
  FileText,
  FolderOpen,
  LayoutDashboard,
  MessagesSquare,
  ScrollText,
  Settings,
  Sparkles,
  Wrench,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { navigate, prefersReducedMotion } from "./lib/navigation";
import type { Path } from "./lib/types";
import { fieldId, routeForPath } from "./schema/fields";

export type SettingsSection =
  | "napcat"
  | "runtime"
  | "server"
  | "config-file"
  | "appearance"
  | "service";
export const settingsSections: { id: SettingsSection; label: string }[] = [
  { id: "napcat", label: "NapCat 接入" },
  { id: "runtime", label: "运行限制" },
  { id: "server", label: "控制台服务" },
  { id: "config-file", label: "配置文件" },
  { id: "appearance", label: "外观" },
  { id: "service", label: "服务控制" },
];

export type Route =
  | { page: "overview" }
  | { page: "sessions"; key: string; subagent?: string }
  | {
      page: "conversations";
      kind: "group" | "private" | null;
      id: string;
    }
  | { page: "providers"; id: string }
  | { page: "prompts"; path: string; skill?: string; source?: "preset" | "learned" }
  | { page: "memory"; kind: "group" | "private" | ""; peer: string; id: string }
  | { page: "tools"; view: "catalog" | "image" | "video" | "mcp" | "napcat"; id: string; tool: string }
  | { page: "workspace"; view: "overview" | "settings" }
  | { page: "settings"; section: SettingsSection }
  | { page: "missing" };

const decode = (value: string | undefined) => {
  try {
    return decodeURIComponent(value ?? "");
  } catch {
    return "";
  }
};

export function parseRoute(location: string): Route {
  const url = new URL(location, window.location.origin);
  const parts = url.pathname.split("/").filter(Boolean);
  const query = url.searchParams;
  const [head, second, third, fourth] = parts;
  if (!head) return { page: "overview" };
  // 会话键形如 `机器人:group:群号`，整体编码为一段路径；子代理挂载在 `/sessions/<key>/subagents/<id>`。
  if (head === "sessions") {
    if (parts.length <= 2) return { page: "sessions", key: decode(second) };
    if (parts.length === 4 && third === "subagents" && second && fourth)
      return { page: "sessions", key: decode(second), subagent: decode(fourth) };
  }
  if (head === "conversations") {
    if (second === "private" && parts.length === 2)
      return { page: "conversations", kind: "private", id: "" };
    if (second === "group" && third && parts.length === 3)
      return { page: "conversations", kind: "group", id: decode(third) };
    if (!second) return { page: "conversations", kind: null, id: "" };
  }
  if (head === "providers" && parts.length <= 2) return { page: "providers", id: decode(second) };
  if (head === "prompts" && parts.length === 1) {
    const rawSource = query.get("source");
    const source = rawSource === "learned" || rawSource === "preset" ? rawSource : undefined;
    return {
      page: "prompts",
      path: query.get("path") ?? "",
      skill: query.get("skill") ?? "",
      source,
    };
  }
  if (head === "memory" && parts.length === 1) {
    const rawKind = query.get("kind");
    const kind = rawKind === "group" || rawKind === "private" ? rawKind : "";
    return {
      page: "memory",
      kind,
      peer: query.get("peer") ?? "",
      id: query.get("id") ?? "",
    };
  }
  if (head === "tools") {
    const tool = query.get("tool") ?? "";
    if (!second) return { page: "tools", view: "catalog", id: "", tool };
    if (second === "image" && parts.length === 2)
      return { page: "tools", view: "image", id: "", tool };
    if (second === "video" && parts.length === 2)
      return { page: "tools", view: "video", id: "", tool };
    if (second === "mcp" && parts.length <= 3)
      return { page: "tools", view: "mcp", id: decode(third), tool };
    if (second === "napcat" && parts.length === 2)
      return { page: "tools", view: "napcat", id: "", tool };
  }
  if (head === "workspace") {
    if (!second) return { page: "workspace", view: "overview" };
    if (second === "settings" && parts.length === 2) return { page: "workspace", view: "settings" };
  }
  if (head === "settings") {
    const section = settingsSections.find((item) => item.id === (second ?? "napcat"));
    if (section && parts.length <= 2) return { page: "settings", section: section.id };
  }
  return { page: "missing" };
}

export interface NavItem {
  path: string;
  label: string;
  icon: LucideIcon;
  page: Route["page"];
}
export const navItems: NavItem[] = [
  { path: "/", label: "概览", icon: LayoutDashboard, page: "overview" },
  { path: "/sessions", label: "实时会话", icon: ScrollText, page: "sessions" },
  { path: "/conversations", label: "群与私聊", icon: MessagesSquare, page: "conversations" },
  { path: "/providers", label: "服务商", icon: Sparkles, page: "providers" },
  { path: "/prompts", label: "提示词", icon: FileText, page: "prompts" },
  { path: "/memory", label: "长期记忆", icon: Brain, page: "memory" },
  { path: "/tools", label: "工具", icon: Wrench, page: "tools" },
  { path: "/workspace", label: "工作区", icon: FolderOpen, page: "workspace" },
  { path: "/settings", label: "设置", icon: Settings, page: "settings" },
];

/** 跳到字段所在页面并聚焦；用于错误列表、保存记录和命令面板。 */
export async function focusField(path: Path) {
  if (!(await navigate(routeForPath(path)))) return;
  const id = fieldId(path);
  // 页面切换后等字段渲染出来再定位，最多等待约 1 秒。
  for (let attempt = 0; attempt < 20; attempt++) {
    const element =
      document.getElementById(id) ??
      (path.length > 1 ? document.getElementById(fieldId(path.slice(0, -1))) : null);
    if (element) {
      element.scrollIntoView({
        behavior: prefersReducedMotion() ? "instant" : "smooth",
        block: "center",
      });
      element.focus({ preventScroll: true });
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
}
