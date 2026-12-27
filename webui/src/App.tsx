import { Suspense, lazy, useEffect, useState } from "react";
import { CircleAlert, KeyRound, LogOut, Menu, Monitor, Moon, Search, Settings, Sun, X } from "lucide-react";
import { CommandPalette } from "./components/CommandPalette";
import { ContentBoundary } from "./components/ContentBoundary";
import { GlobalDialog, Toasts } from "./components/Overlays";
import { ConflictDialog, GlobalBanners, PowerOverlay, QQAvatar } from "./components/shell";
import { Button, EmptyState, IconButton, Popover, Spinner, StatusDot, Tooltip } from "./components/primitives";
import { errorMessage, loginConsole, logoutConsole, refreshAuthGate, useAuthGate } from "./lib/api";
import { getConfig, loadConfig, pollConfig, save, useConfig } from "./lib/config";
import { linkHandler, navigate, useLocation, useUnsavedChanges } from "./lib/navigation";
import { accountResource, runtimeResource, useResource } from "./lib/resource";
import { isSubagentActive } from "./lib/sessions";
import { setSkin, setTheme, skinLabels, themeLabels, useSkin, useTheme } from "./lib/theme";
import type { Skin, Theme } from "./lib/theme";
import {
  activeSaver,
  isMacPlatform,
  modKeyLabel,
  setConflictDialog,
  setNav,
  setPalette,
  toast,
  useMediaQuery,
  useUi,
} from "./lib/ui";
import { ConversationsPage } from "./pages/Conversations";
import { OverviewPage } from "./pages/Overview";
import { PromptsPage } from "./pages/Prompts";
import { ProvidersPage } from "./pages/Providers";
import { SessionsPage } from "./pages/Sessions";
import { SettingsPage } from "./pages/Settings";
import { ToolsPage } from "./pages/Tools";
import { WorkspacePage } from "./pages/Workspace";
import { navItems, parseRoute } from "./routes";
import type { Route } from "./routes";

const MemoryPage = lazy(() => import("./pages/Memory"));

function isTyping(target: EventTarget | null) {
  return (
    target instanceof HTMLElement &&
    (target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName))
  );
}

async function saveConfigNow() {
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
  if (await save()) toast("已保存", "success");
  else {
    const after = getConfig();
    if (after.issues.length) toast("有 " + after.issues.length + " 处需要修正后才能保存", "danger");
  }
}

function Logo() {
  return (
    <svg className="logo" viewBox="0 0 24 24" aria-hidden="true">
      <rect width="24" height="24" rx="7" fill="currentColor" />
      <path
        d="M6.5 8a2 2 0 0 1 2-2h7a2 2 0 0 1 2 2v4.5a2 2 0 0 1-2 2h-4L8.5 17v-2.5a2 2 0 0 1-2-2Z"
        fill="none"
        stroke="#fff"
        strokeWidth="1.8"
        strokeLinejoin="round"
      />
    </svg>
  );
}

const themeIcons = { system: Monitor, light: Sun, dark: Moon };
const themeOptions: Theme[] = ["light", "dark", "system"];
const skinOptions: Skin[] = ["clean", "gradient"];

function AppearancePanel() {
  const theme = useTheme();
  const skin = useSkin();
  return (
    <div className="theme-popover">
      <div className="theme-popover-group">
        <span className="theme-popover-label">外观主题</span>
        <div className="theme-mode-grid">
          {themeOptions.map((value) => {
            const Icon = themeIcons[value];
            const active = theme === value;
            return (
              <button
                key={value}
                type="button"
                className={"theme-mode-btn" + (active ? " active" : "")}
                aria-pressed={active}
                onClick={() => setTheme(value)}
              >
                <Icon size={16} aria-hidden="true" />
                <span>{themeLabels[value]}</span>
              </button>
            );
          })}
        </div>
      </div>
      <div className="theme-popover-group">
        <span className="theme-popover-label">界面皮肤</span>
        <div className="theme-skin-grid">
          {skinOptions.map((value) => {
            const active = skin === value;
            return (
              <button
                key={value}
                type="button"
                className={"theme-skin-btn" + (active ? " active" : "")}
                aria-pressed={active}
                onClick={() => setSkin(value)}
              >
                <span className={"theme-skin-swatch is-" + value} aria-hidden="true" />
                <span>{skinLabels[value]}</span>
              </button>
            );
          })}
        </div>
      </div>
    </div>
  );
}

/** 导航轨顶部的机器人账号：头像、昵称与连接状态，点击进入 NapCat 设置。 */
function SidebarAccount({ mobile }: { mobile: boolean }) {
  const runtime = useResource(runtimeResource, 10_000).data;
  const account = useResource(accountResource, 60_000).data;
  const known = runtime !== null;
  const bots = runtime?.napcat.connected ?? [];
  const expected = runtime?.napcat.expected_bot_id ?? "";
  // 与后端相同：优先显示配置的账号，否则取第一个在线连接。
  const bot = bots.includes(expected) ? expected : (bots[0] ?? "");
  const loaded = account?.bot_id;
  useEffect(() => {
    // 机器人上线或换号后立即读取昵称，不等下一次轮询。
    if (known && loaded !== undefined && loaded !== bot) void accountResource.refresh();
  }, [known, bot, loaded]);
  const nickname = loaded === bot ? (account?.nickname ?? "") : "";
  const status = !known ? "QQ 状态未知" : bots.length ? "QQ 已连接" : "QQ 未连接";
  const title = nickname || status;
  const detailText = bots.length
    ? status + " · " + (bots.length > 1 ? bot + " 等 " + bots.length + " 个账号" : bot)
    : status;
  return (
    <Tooltip
      side="right"
      offset={16}
      delayMs={0}
      disabled={mobile}
      content={
        <span className="rail-tooltip">
          <span className="rail-tooltip-title">{title}</span>
          {detailText !== title && <span className="rail-tooltip-sub">{detailText}</span>}
          <span className="rail-tooltip-hint">点击配置 NapCat</span>
        </span>
      }
    >
      <a
        className="sidebar-account"
        href="/settings/napcat"
        aria-label={(nickname ? nickname + "，" : "") + status + "，点击配置 NapCat"}
        onClick={linkHandler("/settings/napcat", () => setNav(false))}
      >
        <span className="sidebar-avatar">
          <QQAvatar key={bot} kind="user" id={bot} name={nickname} size="md" />
          <StatusDot tone={bots.length ? "success" : known ? "warning" : "neutral"} />
        </span>
        <span className="sidebar-account-text">
          <span className="sidebar-account-name">{nickname || status}</span>
          {bot && (
            <span className="muted num">{bots.length > 1 ? bot + " 等 " + bots.length + " 个账号" : bot}</span>
          )}
        </span>
      </a>
    </Tooltip>
  );
}

function Sidebar({ route }: { route: Route }) {
  const theme = useTheme();
  const auth = useAuthGate();
  const runtime = useResource(runtimeResource, 10_000).data;
  const mobile = useMediaQuery("(max-width: 767px)");
  const [themeOpen, setThemeOpen] = useState(false);
  const busyTurns =
    (runtime?.turns.length ?? 0) +
    (runtime?.subagents?.filter((item) => isSubagentActive(item.state)).length ?? 0);
  const ThemeIcon = themeIcons[theme];
  const mainNav = navItems.filter((item) => item.page !== "settings");
  const settingsActive = route.page === "settings";
  const searchShortcut = isMacPlatform() ? modKeyLabel() + "K" : modKeyLabel() + " K";
  return (
    <aside className="sidebar" aria-label="主导航">
      <div className="sidebar-head">
        <SidebarAccount mobile={mobile} />
        <IconButton className="sidebar-close" icon={X} label="关闭导航" onClick={() => setNav(false)} />
      </div>
      <nav className="nav">
        {mainNav.map((item) => {
          const Icon = item.icon;
          const active = route.page === item.page;
          const badge = item.page === "sessions" && busyTurns > 0 ? busyTurns : 0;
          return (
            <Tooltip
              key={item.path}
              content={badge > 0 ? item.label + " · " + badge + " 进行中" : item.label}
              side="right"
              offset={16}
              delayMs={0}
              disabled={mobile}
            >
              <a
                href={item.path}
                className={"nav-item" + (active ? " active" : "")}
                aria-current={active ? "page" : undefined}
                aria-label={item.label}
                onClick={linkHandler(item.path, () => setNav(false))}
              >
                <Icon size={20} aria-hidden="true" />
                <span className="nav-label">{item.label}</span>
                {badge > 0 && <span className="nav-badge num">{badge > 99 ? "99+" : badge}</span>}
              </a>
            </Tooltip>
          );
        })}
      </nav>
      <div className="sidebar-foot">
        <Tooltip content="搜索或跳转" shortcut={searchShortcut} side="right" offset={16} delayMs={0} disabled={mobile}>
          <button
            type="button"
            className="nav-item sidebar-search"
            onClick={() => {
              setNav(false);
              setPalette(true);
            }}
            aria-label="搜索或跳转"
          >
            <Search size={19} aria-hidden="true" />
            <span className="nav-label">搜索或跳转</span>
            <kbd>{searchShortcut}</kbd>
          </button>
        </Tooltip>
        <Popover
          open={themeOpen}
          onOpenChange={setThemeOpen}
          side={mobile ? "top" : "right"}
          align={mobile ? "start" : "end"}
          offset={mobile ? 8 : 16}
          width={248}
          label="外观与皮肤"
          trigger={
            <Tooltip
              content={"外观 · " + themeLabels[theme]}
              side="right"
              offset={16}
              delayMs={0}
              disabled={mobile || themeOpen}
            >
              <button
                type="button"
                className={"nav-item" + (themeOpen ? " active" : "")}
                aria-label={"外观与皮肤（当前：" + themeLabels[theme] + "）"}
                aria-haspopup="dialog"
                aria-expanded={themeOpen}
                onClick={() => setThemeOpen((open) => !open)}
              >
                <ThemeIcon size={19} aria-hidden="true" />
                <span className="nav-label">{"外观：" + themeLabels[theme]}</span>
              </button>
            </Tooltip>
          }
        >
          <AppearancePanel />
        </Popover>
        <Tooltip content="设置" side="right" offset={16} delayMs={0} disabled={mobile}>
          <a
            href="/settings"
            className={"nav-item" + (settingsActive ? " active" : "")}
            aria-current={settingsActive ? "page" : undefined}
            aria-label="设置"
            onClick={linkHandler("/settings", () => setNav(false))}
          >
            <Settings size={19} aria-hidden="true" />
            <span className="nav-label">设置</span>
          </a>
        </Tooltip>
        {auth.protected && (
          <Tooltip content="锁定并退出登录" side="right" offset={16} delayMs={0} disabled={mobile}>
            <button
              type="button"
              className="nav-item"
              aria-label="锁定退出"
              onClick={() => void logoutConsole()}
            >
              <LogOut size={19} aria-hidden="true" />
              <span className="nav-label">锁定退出</span>
            </button>
          </Tooltip>
        )}
      </div>
    </aside>
  );
}

function UnlockScreen() {
  const theme = useTheme();
  const ThemeIcon = themeIcons[theme];
  const [themeOpen, setThemeOpen] = useState(false);
  const [token, setToken] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    const trimmed = token.trim();
    if (!trimmed || submitting) return;
    setSubmitting(true);
    setError("");
    try {
      await loginConsole(trimmed);
      setToken("");
      await loadConfig();
      void runtimeResource.refresh();
    } catch (reason) {
      setError(errorMessage(reason));
    } finally {
      setSubmitting(false);
    }
  };
  return (
    <div className="unlock-screen">
      <form className="card unlock-card" onSubmit={(event) => void submit(event)}>
        <div className="unlock-head">
          <span className="brand">
            <Logo />
            <span className="brand-name">MyBot</span>
          </span>
          <Popover
            open={themeOpen}
            onOpenChange={setThemeOpen}
            side="bottom"
            align="end"
            width={248}
            label="外观与皮肤"
            trigger={
              <IconButton
                icon={ThemeIcon}
                label={"外观与皮肤（当前：" + themeLabels[theme] + "）"}
                aria-haspopup="dialog"
                aria-expanded={themeOpen}
                onClick={() => setThemeOpen((open) => !open)}
              />
            }
          >
            <AppearancePanel />
          </Popover>
        </div>
        <div className="stack">
          <div>
            <h2>控制台已锁定</h2>
            <p className="muted small">请输入访问口令解锁控制台</p>
          </div>
          <label className="unlock-field">
            <span className="sr-only">访问口令</span>
            <KeyRound size={16} className="muted" aria-hidden="true" />
            <input
              type="password"
              value={token}
              onChange={(event) => setToken(event.target.value)}
              placeholder="输入访问口令"
              autoFocus
              autoComplete="current-password"
            />
          </label>
          {error && (
            <p className="danger-text small" role="alert">
              {error}
            </p>
          )}
          <Button type="submit" variant="primary" loading={submitting} disabled={!token.trim()}>
            解锁控制台
          </Button>
        </div>
      </form>
    </div>
  );
}

function TopBar() {
  return (
    <header className="topbar">
      <IconButton icon={Menu} label="打开导航" onClick={() => setNav(true)} />
      <a className="brand topbar-title" href="/" onClick={linkHandler("/")}>
        <Logo />
        <span className="brand-name">MyBot</span>
      </a>
      <IconButton icon={Search} label="搜索或跳转" onClick={() => setPalette(true)} />
    </header>
  );
}

function Unavailable() {
  const state = useConfig();
  if (state.loading || (!state.error && !state.offline))
    return (
      <div className="page-center">
        <Spinner label="正在读取配置…" />
      </div>
    );
  return (
    <div className="page-center">
      <EmptyState
        icon={CircleAlert}
        title={state.offline ? "无法连接控制台服务" : "暂时无法读取配置"}
        action={
          <div className="row">
            <Button onClick={() => void loadConfig()}>重试</Button>
            {state.repairPath && (
              <Button variant="primary" onClick={() => void navigate("/settings/config-file")}>
                修复配置文件
              </Button>
            )}
          </div>
        }
      >
        {state.offline ? "请确认 MyBot 正在运行，页面会自动重试。" : state.error}
      </EmptyState>
    </div>
  );
}

function Page({ route }: { route: Route }) {
  const state = useConfig();
  // 配置文件原文和外观设置不依赖解析后的配置，配置损坏时也要能打开。
  if (route.page === "settings" && (route.section === "config-file" || route.section === "appearance"))
    return <SettingsPage section={route.section} />;
  if (!state.loaded) return <Unavailable />;
  switch (route.page) {
    case "overview":
      return <OverviewPage />;
    case "sessions":
      return <SessionsPage route={route} />;
    case "conversations":
      return <ConversationsPage route={route} />;
    case "providers":
      return <ProvidersPage id={route.id} />;
    case "prompts":
      return (
        <PromptsPage
          path={route.path}
          skill={route.skill}
          skillSource={route.source}
        />
      );
    case "memory":
      return (
        <Suspense
          fallback={
            <div className="page-center">
              <Spinner label="正在加载长期记忆…" />
            </div>
          }
        >
          <MemoryPage kind={route.kind} peer={route.peer} id={route.id} />
        </Suspense>
      );
    case "tools":
      return <ToolsPage route={route} />;
    case "workspace":
      return <WorkspacePage view={route.view} />;
    case "settings":
      return <SettingsPage section={route.section} />;
    default:
      return (
        <div className="page-center">
          <EmptyState
            icon={CircleAlert}
            title="页面不存在"
            action={<Button onClick={() => void navigate("/")}>返回概览</Button>}
          >
            地址可能已经变更，可以用 {isMacPlatform() ? modKeyLabel() + "K" : modKeyLabel() + "+K"} 搜索要找的内容。
          </EmptyState>
        </div>
      );
  }
}

export default function App() {
  const location = useLocation();
  const auth = useAuthGate();
  const state = useConfig();
  const ui = useUi();
  const route = parseRoute(location);
  useUnsavedChanges(state.saving || state.changed.length > 0);

  useEffect(() => {
    void refreshAuthGate().then((gate) => {
      if (!gate.locked) void loadConfig();
    });
  }, []);

  useEffect(() => {
    if (!auth.checked || auth.locked) return;
    const timer = setInterval(() => {
      if (!document.hidden) void pollConfig();
    }, 5000);
    const visible = () => {
      if (!document.hidden) void pollConfig();
    };
    document.addEventListener("visibilitychange", visible);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [auth.checked, auth.locked]);

  useEffect(() => {
    if (state.repairPath) void navigate("/settings/config-file", { replace: true });
  }, [state.repairPath]);

  const conflicted = !!state.conflict;
  useEffect(() => {
    if (conflicted) setConflictDialog(true);
  }, [conflicted]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const mod = event.ctrlKey || event.metaKey;
      const key = event.key.toLowerCase();
      if (mod && key === "k") {
        event.preventDefault();
        setPalette(true);
      } else if (mod && key === "s") {
        event.preventDefault();
        const saver = activeSaver();
        if (saver) saver();
        else void saveConfigNow();
      } else if (key === "/" && !mod && !event.altKey && !isTyping(event.target)) {
        const input = document.querySelector<HTMLInputElement>("[data-page-search]");
        if (input) {
          event.preventDefault();
          input.focus();
          input.select();
        }
      } else if (key === "escape") setNav(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  if (!auth.checked) {
    return (
      <div className="page-center">
        <Spinner label="正在连接控制台…" />
      </div>
    );
  }
  if (auth.locked) {
    return (
      <>
        <UnlockScreen />
        <Toasts />
      </>
    );
  }

  return (
    <div className={"app" + (ui.nav ? " nav-open" : "")}>
      <a className="skip-link" href="#main">
        跳到主要内容
      </a>
      <Sidebar route={route} />
      <div className="nav-scrim" aria-hidden="true" onClick={() => setNav(false)} />
      <div className="main">
        <TopBar />
        <GlobalBanners />
        <main id="main" className="content" tabIndex={-1}>
          <ContentBoundary key={route.page} label="页面">
            <Page route={route} />
          </ContentBoundary>
        </main>
      </div>
      <CommandPalette />
      <ConflictDialog />
      <GlobalDialog />
      <Toasts />
      <PowerOverlay />
    </div>
  );
}
