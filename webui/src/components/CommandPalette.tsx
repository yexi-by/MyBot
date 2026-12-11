import { useEffect, useMemo, useRef, useState } from "react";
import type { MutableRefObject } from "react";
import {
  Bot,
  CornerDownLeft,
  FileText,
  Hash,
  Monitor,
  Moon,
  Plug,
  RotateCw,
  Save,
  ScrollText,
  Search,
  SlidersHorizontal,
  Sparkles,
  Sun,
  User,
  Wrench,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { getConfig, save, useConfig } from "../lib/config";
import { groupTitle, scopeLabel } from "../lib/conversations";
import { subagentState, turnState } from "../lib/labels";
import { navigate, prefersReducedMotion } from "../lib/navigation";
import { restartMyBot } from "../lib/power";
import {
  filesResource,
  runtimeResource,
  toolsResource,
  useGroupNames,
  useResource,
} from "../lib/resource";
import { formatSubagentSteps, sessionRoute, subagentRoute } from "../lib/sessions";
import { setSkin, setTheme } from "../lib/theme";
import { object } from "../lib/types";
import type { Path } from "../lib/types";
import { isMacPlatform, modKeyLabel, setConflictDialog, setPalette, toast, useUi } from "../lib/ui";
import { focusField, navItems, settingsSections } from "../routes";
import { fieldInstances } from "../schema/fields";

interface Command {
  id: string;
  group: string;
  title: string;
  detail?: string;
  keywords?: string;
  icon: LucideIcon;
  run: () => void;
}

const go = (path: string) => () => void navigate(path);
const enc = encodeURIComponent;

function useCommands(): Command[] {
  const state = useConfig();
  const groups = useGroupNames();
  const tools = useResource(toolsResource).data;
  const files = useResource(filesResource).data;
  const runtime = useResource(runtimeResource).data;
  const sessions = runtime?.sessions;
  const subagents = runtime?.subagents;
  return useMemo(() => {
    const config = state.draft;
    const list: Command[] = [];
    for (const item of navItems)
      list.push({
        id: "page:" + item.path,
        group: "页面",
        title: item.label,
        keywords:
          item.page === "sessions"
            ? "上下文 sessions"
            : item.page === "conversations"
              ? "会话 conversations"
              : undefined,
        icon: item.icon,
        run: go(item.path),
      });
    list.push(
      { id: "page:image", group: "页面", title: "图像生成设置", detail: "工具", icon: Sparkles, run: go("/tools/image") },
      { id: "page:video", group: "页面", title: "视频生成设置", detail: "工具", icon: Sparkles, run: go("/tools/video") },
      { id: "page:mcp", group: "页面", title: "MCP 服务", detail: "工具", icon: Plug, run: go("/tools/mcp") },
      { id: "page:napcat", group: "页面", title: "NapCat 覆盖清单", detail: "工具", icon: Wrench, run: go("/tools/napcat") },
      { id: "page:workspace-settings", group: "页面", title: "工作区设置", detail: "工作区", icon: SlidersHorizontal, run: go("/workspace/settings") },
    );
    for (const section of settingsSections)
      list.push({
        id: "settings:" + section.id,
        group: "页面",
        title: section.label,
        detail: "设置",
        icon: SlidersHorizontal,
        run: go("/settings/" + section.id),
      });
    list.push({
      id: "conversation:private",
      group: "群与私聊",
      title: "私聊",
      detail: object(config.private).enabled === true ? "已启用" : "未启用",
      keywords: "会话 私聊 private",
      icon: User,
      run: go("/conversations/private"),
    });
    for (const id of Object.keys(object(config.groups)))
      list.push({
        id: "conversation:" + id,
        group: "群与私聊",
        title: groupTitle(id, groups),
        detail: id + (object(object(config.groups)[id]).enabled === true ? " · 已启用" : " · 未启用"),
        keywords: "会话 群 " + id,
        icon: Hash,
        run: go("/conversations/group/" + enc(id)),
      });
    for (const session of sessions ?? [])
      list.push({
        id: "session:" + session.scope_key,
        group: "实时会话",
        title: scopeLabel(session.scope_key, groups),
        detail: session.cleared
          ? "已重置"
          : "第 " + session.turns + " 轮 · " + turnState(session.state).text,
        keywords: "上下文 " + session.scope_key,
        icon: ScrollText,
        run: go(sessionRoute(session.scope_key)),
      });
    for (const sub of subagents ?? [])
      list.push({
        id: "subagent:" + sub.subagent_id,
        group: "后台子代理",
        title: sub.title,
        detail:
          scopeLabel(sub.scope_key, groups) +
          " · " +
          subagentState(sub.state).text +
          " · " +
          formatSubagentSteps(sub.step, sub.max_steps),
        keywords: sub.subagent_id + " " + sub.scope_key,
        icon: Bot,
        run: go(subagentRoute(sub.scope_key, sub.subagent_id)),
      });
    for (const [id, value] of Object.entries(object(config.providers)))
      list.push({
        id: "provider:" + id,
        group: "服务商",
        title: id,
        detail: String(object(value).base_url || "未填写接口地址"),
        icon: Sparkles,
        run: go("/providers/" + enc(id)),
      });
    for (const id of Object.keys(object(config.mcp)))
      list.push({ id: "mcp:" + id, group: "MCP 服务", title: id, icon: Plug, run: go("/tools/mcp/" + enc(id)) });
    for (const tool of tools?.tools ?? [])
      list.push({
        id: "tool:" + tool.name,
        group: "工具",
        title: tool.title,
        detail: tool.name,
        icon: Wrench,
        run: go("/tools?tool=" + enc(tool.name)),
      });
    for (const file of files ?? [])
      list.push({
        id: "file:" + file,
        group: "文件",
        title: file,
        icon: FileText,
        run: go(file.toLowerCase().endsWith(".toml") ? "/settings/config-file" : "/prompts?path=" + enc(file)),
      });
    for (const item of fieldInstances(config)) {
      const path: Path = item.path;
      list.push({
        id: "field:" + path.join("."),
        group: "设置项",
        title: item.field.label,
        detail: item.section.title + " · " + path.join("."),
        icon: SlidersHorizontal,
        run: () => void focusField(path),
      });
    }
    list.push(
      {
        id: "action:save",
        group: "操作",
        title: "立即保存配置",
        detail: isMacPlatform() ? modKeyLabel() + "S" : modKeyLabel() + "+S",
        keywords: "save ctrl+s cmd+s",
        icon: Save,
        run: () =>
          void (async () => {
            const before = getConfig();
            if (!before.loaded) return;
            if (before.conflict) {
              setConflictDialog(true);
              return;
            }
            if (!before.changed.length) {
              toast("没有需要保存的修改");
              return;
            }
            if (await save()) toast("配置已保存", "success");
            else {
              const after = getConfig();
              if (after.issues.length) toast("有 " + after.issues.length + " 处需要修正后才能保存", "danger");
            }
          })(),
      },
      { id: "action:add-group", group: "操作", title: "添加群", icon: Hash, run: go("/conversations?add=1") },
      { id: "action:add-provider", group: "操作", title: "添加服务商", icon: Sparkles, run: go("/providers?add=1") },
      { id: "action:light", group: "操作", title: "切换到浅色主题", keywords: "theme", icon: Sun, run: () => setTheme("light") },
      { id: "action:dark", group: "操作", title: "切换到深色主题", keywords: "theme", icon: Moon, run: () => setTheme("dark") },
      { id: "action:system", group: "操作", title: "主题跟随系统", keywords: "theme", icon: Monitor, run: () => setTheme("system") },
      { id: "action:skin-clean", group: "操作", title: "切换到纯净默认风格", keywords: "skin ntqq", icon: Monitor, run: () => setSkin("clean") },
      { id: "action:skin-gradient", group: "操作", title: "切换到清透微渐变风格", keywords: "skin gradient ntqq", icon: Sparkles, run: () => setSkin("gradient") },
      { id: "action:restart", group: "操作", title: "重启 MyBot", keywords: "restart mybot", icon: RotateCw, run: () => void restartMyBot() },
    );
    return list;
  }, [state.draft, groups, tools, files, sessions, subagents]);
}

const defaultGroups = new Set(["页面", "操作"]);
const CLOSE_MS = 120;

/** Ctrl/⌘+K 打开；方向键与 Home/End 选择，回车执行，Esc 或点击外部关闭。 */
export function CommandPalette() {
  const { palette: open } = useUi();
  const dialog = useRef<HTMLDialogElement>(null);
  const previousFocus = useRef<HTMLElement | null>(null);
  const composingRef = useRef(false);
  const ranCommandRef = useRef(false);
  const closeTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const [closing, setClosing] = useState(false);

  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    if (open) {
      clearTimeout(closeTimer.current);
      closeTimer.current = undefined;
      composingRef.current = false;
      ranCommandRef.current = false;
      setClosing(false);
      if (!element.open) {
        previousFocus.current =
          document.activeElement instanceof HTMLElement ? document.activeElement : null;
        element.showModal();
      }
      return;
    }
    if (!element.open) return;
    const finishClose = () => {
      closeTimer.current = undefined;
      if (element.open) element.close();
      setClosing(false);
      const prev = previousFocus.current;
      previousFocus.current = null;
      if (!ranCommandRef.current) {
        if (prev && prev.isConnected) prev.focus({ preventScroll: true });
        else document.getElementById("main")?.focus({ preventScroll: true });
      }
      ranCommandRef.current = false;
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
  }, [open]);

  return (
    <dialog
      ref={dialog}
      className={"dialog palette" + (closing ? " is-closing" : "")}
      aria-label="命令面板"
      onCancel={(event) => {
        event.preventDefault();
        if (closing || composingRef.current) return;
        setPalette(false);
      }}
      onClose={() => {
        if (open) setPalette(false);
      }}
      onMouseDown={(event) => {
        if (closing) return;
        if (event.target === event.currentTarget) {
          const rect = event.currentTarget.getBoundingClientRect();
          if (
            event.clientX < rect.left ||
            event.clientX > rect.right ||
            event.clientY < rect.top ||
            event.clientY > rect.bottom
          )
            setPalette(false);
        }
      }}
    >
      {/* 只在打开或退场期间挂载，避免启动时就读取工具目录和文件列表。 */}
      {(open || closing) && (
        <PaletteBody
          composingRef={composingRef}
          onRunCommand={() => {
            ranCommandRef.current = true;
          }}
        />
      )}
    </dialog>
  );
}

function PaletteBody({
  composingRef,
  onRunCommand,
}: {
  composingRef: MutableRefObject<boolean>;
  onRunCommand: () => void;
}) {
  const listRef = useRef<HTMLDivElement>(null);
  const composeTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const commands = useCommands();
  const mac = isMacPlatform();
  const modShortcut = mac ? modKeyLabel() + "K" : modKeyLabel() + " K";

  useEffect(() => {
    void filesResource.refresh();
    return () => clearTimeout(composeTimer.current);
  }, []);
  const results = useMemo(() => {
    const text = query.trim().toLowerCase();
    if (!text) return commands.filter((item) => defaultGroups.has(item.group));
    const terms = text.split(/\s+/);
    const counts = new Map<string, number>();
    return commands.filter((item) => {
      const haystack = (item.title + " " + (item.detail ?? "") + " " + (item.keywords ?? "")).toLowerCase();
      if (!terms.every((term) => haystack.includes(term))) return false;
      const count = (counts.get(item.group) ?? 0) + 1;
      counts.set(item.group, count);
      return count <= 8;
    });
  }, [commands, query]);
  useEffect(() => {
    listRef.current
      ?.querySelector<HTMLElement>("[aria-selected=true]")
      ?.scrollIntoView({ block: "nearest" });
  }, [active, results]);
  const run = (command: Command | undefined) => {
    if (!command) return;
    onRunCommand();
    setPalette(false);
    command.run();
  };
  let lastGroup = "";
  return (
    <>
      <div className="palette-search">
        <Search size={17} aria-hidden="true" />
        <input
          autoFocus
          value={query}
          placeholder="搜索页面、会话、工具、设置项…"
          aria-label="搜索命令"
          role="combobox"
          aria-expanded="true"
          aria-controls="palette-list"
          aria-activedescendant={results[active] ? "palette-" + active : undefined}
          autoComplete="off"
          spellCheck={false}
          onCompositionStart={() => {
            clearTimeout(composeTimer.current);
            composingRef.current = true;
          }}
          onCompositionEnd={() => {
            clearTimeout(composeTimer.current);
            composeTimer.current = setTimeout(() => {
              composingRef.current = false;
            }, 0);
          }}
          onChange={(event) => {
            setQuery(event.target.value);
            setActive(0);
          }}
          onKeyDown={(event) => {
            const isComposing =
              event.nativeEvent.isComposing || event.keyCode === 229 || composingRef.current;
            if (isComposing) {
              if (event.key === "Escape") event.stopPropagation();
              return;
            }
            if (event.key === "ArrowDown" || event.key === "ArrowUp") {
              event.preventDefault();
              const step = event.key === "ArrowDown" ? 1 : -1;
              setActive((current) => (results.length ? (current + step + results.length) % results.length : 0));
            } else if (event.key === "Home") {
              event.preventDefault();
              if (results.length) setActive(0);
            } else if (event.key === "End") {
              event.preventDefault();
              if (results.length) setActive(results.length - 1);
            } else if (event.key === "Enter") {
              event.preventDefault();
              run(results[active]);
            }
          }}
        />
        <kbd aria-hidden="true">{modShortcut}</kbd>
      </div>
      <div className="palette-list" id="palette-list" role="listbox" ref={listRef} aria-label="搜索结果">
        {results.length === 0 && <p className="palette-empty">没有匹配的结果</p>}
        {results.map((command, index) => {
          const Icon = command.icon;
          const heading = command.group !== lastGroup ? command.group : "";
          lastGroup = command.group;
          return (
            <div key={command.id} role="presentation">
              {heading && (
                <div className="palette-group" role="presentation">
                  {heading}
                </div>
              )}
              <div
                id={"palette-" + index}
                role="option"
                aria-selected={index === active}
                className={"palette-item" + (index === active ? " active" : "")}
                onPointerMove={() => setActive(index)}
                onClick={() => run(command)}
              >
                <Icon size={16} aria-hidden="true" />
                <span className="palette-title">{command.title}</span>
                {command.detail && <span className="palette-detail">{command.detail}</span>}
                {index === active && <CornerDownLeft size={14} className="palette-enter" aria-hidden="true" />}
              </div>
            </div>
          );
        })}
      </div>
      <footer className="palette-footer">
        <span>
          <kbd>↑</kbd>
          <kbd>↓</kbd> 选择
        </span>
        <span>
          <kbd>Home</kbd>
          <kbd>End</kbd> 首尾
        </span>
        <span>
          <kbd>{mac ? "↩" : "Enter"}</kbd> 打开
        </span>
        <span>
          <kbd>Esc</kbd> 关闭
        </span>
      </footer>
    </>
  );
}
