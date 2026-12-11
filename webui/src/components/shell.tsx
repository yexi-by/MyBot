import { useEffect, useRef, useState } from "react";
import type { ReactNode, Ref } from "react";
import {
  ArrowLeft,
  Check,
  CircleAlert,
  Copy,
  LoaderCircle,
  PencilLine,
  PowerOff,
  RotateCw,
  Search,
  TriangleAlert,
  UserRound,
  Users,
  WifiOff,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import {
  changeMany,
  changedPaths,
  discardConflict,
  getConfig,
  overwriteConflict,
  save,
  useConfig,
} from "../lib/config";
import { errorMessage } from "../lib/api";
import { formatClock } from "../lib/format";
import { restartSections } from "../lib/labels";
import { navigate, prefersReducedMotion, useLocation } from "../lib/navigation";
import { dismissPower, restartMyBot, usePower } from "../lib/power";
import { equal } from "../lib/types";
import type { Json, Path } from "../lib/types";
import { confirm, setConflictDialog, toast, useUi } from "../lib/ui";
import type { Tone } from "../lib/ui";
import { focusField, parseRoute } from "../routes";
import { fieldLabel } from "../schema/fields";
import { Dialog } from "./Dialog";
import { Banner, Button, IconButton, Popover } from "./primitives";

export { Popover };

const qqIdPattern = /^\d{5,15}$/;

/**
 * QQ 原生圆形头像：支持个人 QQ 头像（q1.qlogo.cn）、QQ 群头像（p.qlogo.cn）及功能图标占位。
 * 浏览器以 no-referrer 直接加载；加载前、失败或无号码时显示首字或图标。
 */
export function QQAvatar({
  kind = "user",
  id = "",
  name = "",
  icon: Icon,
  size = "lg",
  tone,
}: {
  kind?: "user" | "group" | "icon";
  id?: string;
  name?: string;
  icon?: LucideIcon;
  size?: "sm" | "md" | "lg";
  tone?: Tone;
}) {
  const [failed, setFailed] = useState(false);
  const cleanId = id.trim();
  useEffect(() => {
    setFailed(false);
  }, [kind, cleanId]);

  const validId = (kind === "user" || kind === "group") && qqIdPattern.test(cleanId);
  const src = !validId
    ? ""
    : kind === "group"
      ? "https://p.qlogo.cn/gh/" + encodeURIComponent(cleanId) + "/" + encodeURIComponent(cleanId) + "/100"
      : "https://q1.qlogo.cn/g?b=qq&nk=" + encodeURIComponent(cleanId) + "&s=100";

  const stripped = name.replace(/^(群\s+|私聊\s*·?\s*)/, "").trim();
  const initial = stripped && !/^\d+$/.test(stripped) ? Array.from(stripped)[0] : "";
  const FallbackIcon = Icon ?? (kind === "group" ? Users : UserRound);
  const iconSize = size === "sm" ? 15 : size === "md" ? 18 : 20;

  return (
    <span className={["avatar", "avatar-" + size, tone ? "avatar-tone-" + tone : ""].filter(Boolean).join(" ")}>
      {Icon ? (
        <Icon size={iconSize} aria-hidden="true" />
      ) : initial ? (
        <span aria-hidden="true">{initial}</span>
      ) : (
        <FallbackIcon size={iconSize} aria-hidden="true" />
      )}
      {src && !failed && (
        <img
          src={src}
          alt=""
          referrerPolicy="no-referrer"
          decoding="async"
          loading="lazy"
          onError={() => setFailed(true)}
        />
      )}
    </span>
  );
}

/** 复制到剪贴板；局域网 HTTP 页面没有 Clipboard API 时退回到选区复制。 */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* 退回到下面的方式 */
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.opacity = "0";
  (document.querySelector("dialog[open]") ?? document.body).appendChild(area);
  area.select();
  let copied = false;
  try {
    copied = document.execCommand("copy");
  } catch {
    copied = false;
  }
  area.remove();
  return copied;
}

export function CopyButton({ text, label, size = "sm" }: { text: string; label: string; size?: "sm" | "md" }) {
  return (
    <IconButton
      icon={Copy}
      size={size}
      label={label}
      onClick={async () => {
        if (await copyText(text)) toast("已复制", "success");
        else toast("复制失败，请手动选择文本复制", "danger");
      }}
    />
  );
}

/** 放弃当前草稿中尚未保存的配置修改，恢复到上次成功保存（或外部最新）的基线。 */
export function discardUnsavedChanges(): boolean {
  const current = getConfig();
  if (current.conflict) {
    discardConflict();
    return true;
  }
  if (!current.changed.length) return false;
  const keys = [...new Set([...Object.keys(current.base), ...Object.keys(current.draft)])];
  const entries: [Path, Json | undefined][] = keys
    .filter((key) => !equal(current.base[key], current.draft[key]))
    .map((key) => [
      [key],
      Object.hasOwn(current.base, key) ? structuredClone(current.base[key]) : undefined,
    ]);
  if (!entries.length) return false;
  changeMany(entries);
  return true;
}

function statusOf(state: ReturnType<typeof useConfig>): {
  tone: string;
  icon: LucideIcon;
  text: string;
  spin?: boolean;
} {
  if (state.conflict) return { tone: "warning", icon: TriangleAlert, text: "外部已修改" };
  if (state.issues.length)
    return { tone: "danger", icon: CircleAlert, text: state.issues.length + " 处待修正" };
  if (state.offline) return { tone: "warning", icon: WifiOff, text: "连接中断" };
  if (state.saving) return { tone: "neutral", icon: LoaderCircle, text: "保存中…", spin: true };
  if (state.error) return { tone: "danger", icon: CircleAlert, text: "保存失败" };
  if (state.changed.length)
    return { tone: "neutral", icon: PencilLine, text: "未保存 " + state.changed.length + " 项" };
  return { tone: "success", icon: Check, text: "已保存" };
}

/** 页头的保存状态；点开查看待修正字段、未保存内容、放弃修改与最近保存记录。 */
export function SaveStatus({ onDiscard }: { onDiscard?: () => void } = {}) {
  const state = useConfig();
  const [open, setOpen] = useState(false);
  if (!state.loaded) return null;
  const status = statusOf(state);
  const Icon = status.icon;
  const unsaved = [...new Set(state.changed.map((path) => fieldLabel(state.draft, path)))];
  const handleDiscard = () => {
    setOpen(false);
    if (onDiscard) {
      onDiscard();
      return;
    }
    if (discardUnsavedChanges()) toast("已放弃未保存修改");
  };
  return (
    <Popover
      open={open}
      onOpenChange={setOpen}
      label="保存状态"
      side="bottom"
      align="end"
      width={340}
      trigger={
        <button
          type="button"
          className={"save-status save-" + status.tone}
          aria-haspopup="dialog"
          aria-expanded={state.conflict ? undefined : open}
          onClick={() => (state.conflict ? setConflictDialog(true) : setOpen(!open))}
        >
          <Icon size={15} className={status.spin ? "spin" : undefined} aria-hidden="true" />
          <span>{status.text}</span>
        </button>
      }
    >
      <div className="save-panel">
        {state.issues.length > 0 && (
          <section>
            <h3>修正后即可保存</h3>
            <ul className="save-list">
              {state.issues.map((issue, index) => (
                <li key={index}>
                  <button
                    type="button"
                    className="link-button"
                    onClick={() => {
                      setOpen(false);
                      void focusField(issue.path);
                    }}
                  >
                    {fieldLabel(state.draft, issue.path)}
                  </button>
                  <span className="danger-text">{issue.message}</span>
                </li>
              ))}
            </ul>
            {state.changed.length > 0 && !state.saving && (
              <Button size="sm" variant="danger-ghost" onClick={handleDiscard}>
                放弃修改
              </Button>
            )}
          </section>
        )}
        {state.error && !state.issues.length && (
          <section>
            <h3>{state.offline ? "连接中断" : "保存失败"}</h3>
            <p className="secondary">{state.error}</p>
            <div className="row wrap">
              {!state.offline && (
                <Button size="sm" onClick={() => void save()}>
                  重试
                </Button>
              )}
              {state.changed.length > 0 && !state.saving && (
                <Button size="sm" variant="danger-ghost" onClick={handleDiscard}>
                  放弃修改
                </Button>
              )}
            </div>
          </section>
        )}
        {unsaved.length > 0 && !state.issues.length && (
          <section>
            <h3>未保存（{unsaved.length} 项）</h3>
            <p className="secondary">{unsaved.join("、")}</p>
            {!state.saving && (
              <div className="row wrap">
                {!state.offline && (
                  <Button size="sm" onClick={() => void save()}>
                    立即保存
                  </Button>
                )}
                <Button size="sm" variant="danger-ghost" onClick={handleDiscard}>
                  放弃修改
                </Button>
              </div>
            )}
          </section>
        )}
        <section>
          <h3>最近保存</h3>
          {state.history.length ? (
            <ul className="save-history">
              {state.history.map((record) => (
                <li key={record.at}>
                  <span className="muted num">{formatClock(record.at / 1000)}</span>
                  <span>{record.fields.length ? record.fields.join("、") : record.title}</span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="muted">停止编辑约 1 秒后自动保存。</p>
          )}
        </section>
      </div>
    </Popover>
  );
}

/** 查找元素所在的详情滚动容器（优先 .detail-body，窄屏或未溢出时回退 null 表示窗口滚动）。 */
export function getDetailScroller(from: Element | null): HTMLElement | null {
  const body = from?.closest<HTMLElement>(".detail-body");
  if (body && body.scrollHeight > body.clientHeight + 4) {
    const overflowY = getComputedStyle(body).overflowY;
    if (overflowY === "auto" || overflowY === "scroll") return body;
  }
  return null;
}

/** 详情区三段骨架：固定顶栏 + 可选固定槽（遥测/筛选）+ 独立滚动体（或撑满视口）。 */
export function DetailPane({
  header,
  pinned,
  pinnedFlush = false,
  children,
  scroll = "auto",
  wide = false,
  stack = false,
  className = "",
  bodyClassName = "",
  bodyRef,
}: {
  header?: ReactNode;
  pinned?: ReactNode;
  pinnedFlush?: boolean;
  children: ReactNode;
  scroll?: "auto" | "fill";
  wide?: boolean;
  stack?: boolean;
  className?: string;
  bodyClassName?: string;
  bodyRef?: Ref<HTMLDivElement>;
}) {
  return (
    <div className={["detail", className].filter(Boolean).join(" ")}>
      {header && <div className="detail-sticky">{header}</div>}
      {pinned && (
        <div className={["detail-pinned", pinnedFlush ? "is-flush" : ""].filter(Boolean).join(" ")}>
          {pinned}
        </div>
      )}
      <div
        ref={bodyRef}
        className={[
          "detail-body",
          stack ? "stack" : "",
          scroll === "fill" ? "is-fill" : "",
          wide ? "is-wide" : "",
          bodyClassName,
        ]
          .filter(Boolean)
          .join(" ")}
      >
        {children}
      </div>
    </div>
  );
}

/** 主从视图中详情区的标题行；窄屏时带返回列表的按钮。 */
export function DetailHeader({
  title,
  subtitle,
  badges,
  actions,
  avatar,
  save = false,
  back,
}: {
  title: ReactNode;
  subtitle?: ReactNode;
  badges?: ReactNode;
  actions?: ReactNode;
  avatar?: ReactNode;
  save?: boolean;
  back?: { to: string; label: string };
}) {
  return (
    <header className="detail-header">
      {back && (
        <button type="button" className="md-back" onClick={() => void navigate(back.to)}>
          <ArrowLeft size={16} aria-hidden="true" />
          {back.label}
        </button>
      )}
      {avatar && <div className="detail-avatar">{avatar}</div>}
      <div className="detail-heading">
        <div className="detail-title">
          <h2>{title}</h2>
          {badges}
        </div>
        {subtitle && <div className="detail-subtitle">{subtitle}</div>}
      </div>
      {(save || actions) && (
        <div className="detail-actions">
          {save && <SaveStatus />}
          {actions}
        </div>
      )}
    </header>
  );
}

export function MasterDetail({
  list,
  children,
  aside,
  asideOpen = false,
  asideLabel = "侧边面板",
  onCloseAside,
  hasDetail,
  label,
  mode = "split",
}: {
  list: ReactNode;
  children: ReactNode;
  aside?: ReactNode;
  asideOpen?: boolean;
  asideLabel?: string;
  onCloseAside?: () => void;
  hasDetail: boolean;
  label: string;
  mode?: "split" | "section" | "dashboard";
}) {
  const detailRef = useRef<HTMLDivElement>(null);
  const pathname = useLocation().split("?")[0];
  useEffect(() => {
    detailRef.current?.querySelector<HTMLElement>(".detail-body")?.scrollTo({ top: 0 });
  }, [pathname]);
  return (
    <div
      className={[
        "master-detail",
        "mode-" + mode,
        hasDetail ? "has-detail" : "",
        aside ? "has-aside" : "",
        aside && !asideOpen ? "aside-closed" : "",
      ]
        .filter(Boolean)
        .join(" ")}
    >
      <nav className="md-list" aria-label={label}>
        {list}
      </nav>
      <div className="md-detail" ref={detailRef}>
        {children}
      </div>
      {aside && (
        <>
          <div className="aside-scrim" aria-hidden="true" onClick={onCloseAside} />
          <aside
            className="md-aside"
            aria-label={asideLabel}
            aria-hidden={!asideOpen || undefined}
            inert={!asideOpen ? true : undefined}
          >
            <div className="md-aside-inner">{aside}</div>
          </aside>
        </>
      )}
    </div>
  );
}

export function SearchInput({
  value,
  onChange,
  placeholder,
  label,
  pageSearch = true,
}: {
  value: string;
  onChange: (value: string) => void;
  placeholder: string;
  label: string;
  pageSearch?: boolean;
}) {
  return (
    <label className="search-input">
      <Search size={15} aria-hidden="true" />
      <input
        type="search"
        value={value}
        placeholder={placeholder}
        aria-label={label}
        data-page-search={pageSearch || undefined}
        autoComplete="off"
        spellCheck={false}
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Escape" && value) {
            event.stopPropagation();
            onChange("");
          }
        }}
      />
    </label>
  );
}

function routeHasInlineSave(location: string): boolean {
  const route = parseRoute(location);
  if (route.page === "conversations") return route.kind !== null;
  if (route.page === "providers") return Boolean(route.id);
  if (route.page === "tools")
    return (
      route.view === "image" ||
      route.view === "video" ||
      (route.view === "mcp" && Boolean(route.id))
    );
  if (route.page === "settings")
    return route.section === "napcat" || route.section === "runtime" || route.section === "server";
  return false;
}

export function GlobalBanners() {
  const state = useConfig();
  const location = useLocation();
  const meta = state.meta;
  // 配置文件页自身会说明错误，不重复显示。
  const repairing = location.startsWith("/settings/config-file");
  const sections = meta.restart_sections;
  const hasInlineSave = routeHasInlineSave(location);

  const confirmDiscard = async () => {
    const accepted = await confirm({
      title: "放弃未保存修改？",
      message: "将丢弃当前尚未保存的配置更改，恢复到上次成功保存的内容。",
      confirmLabel: "放弃修改",
      danger: true,
    });
    if (accepted && discardUnsavedChanges()) toast("已放弃未保存修改");
  };

  const banners: ReactNode[] = [];
  if (state.offline) {
    banners.push(
      <Banner key="offline" tone="danger" icon={WifiOff} title="无法连接控制台服务">
        正在自动重试；恢复后会继续保存未保存的修改。
      </Banner>,
    );
  } else if (state.repairPath && !repairing) {
    banners.push(
      <Banner
        key="repair"
        tone="danger"
        icon={CircleAlert}
        title="配置文件无效"
        actions={
          <Button size="sm" onClick={() => void navigate("/settings/config-file")}>
            修复配置文件
          </Button>
        }
      >
        {state.error || "配置文件不符合要求"}
      </Banner>,
    );
  } else if (state.loaded && !hasInlineSave) {
    if (state.conflict) {
      banners.push(
        <Banner
          key="conflict"
          tone="warning"
          icon={TriangleAlert}
          title="配置文件已被外部修改"
          actions={
            <Button size="sm" onClick={() => setConflictDialog(true)}>
              处理冲突
            </Button>
          }
        >
          自动保存已暂停，你的未保存修改仍保留。
        </Banner>,
      );
    } else if (state.issues.length > 0) {
      const first = state.issues[0];
      banners.push(
        <Banner
          key="issues"
          tone="danger"
          icon={CircleAlert}
          title={`有 ${state.issues.length} 处配置待修正`}
          actions={
            <>
              <Button size="sm" onClick={() => void focusField(first.path)}>
                前往修正
              </Button>
              {state.changed.length > 0 && (
                <Button size="sm" variant="danger-ghost" onClick={() => void confirmDiscard()}>
                  放弃修改
                </Button>
              )}
            </>
          }
        >
          {fieldLabel(state.draft, first.path)}：{first.message}
        </Banner>,
      );
    } else if (state.error) {
      banners.push(
        <Banner
          key="save-error"
          tone="danger"
          icon={CircleAlert}
          title="配置保存失败"
          actions={
            <>
              <Button size="sm" onClick={() => void save()}>
                重试保存
              </Button>
              {state.changed.length > 0 && (
                <Button size="sm" variant="danger-ghost" onClick={() => void confirmDiscard()}>
                  放弃修改
                </Button>
              )}
            </>
          }
        >
          {state.error}
        </Banner>,
      );
    }
  }
  if (state.loaded && sections.length > 0) {
    banners.push(
      <Banner
        key="restart"
        tone="warning"
        icon={RotateCw}
        title="部分修改需要重启后生效"
        actions={
          <Button size="sm" onClick={() => void restartMyBot()}>
            重启 MyBot
          </Button>
        }
      >
        {sections.map((name) => restartSections[name] ?? name).join("、")}
      </Banner>,
    );
  }

  const open = banners.length > 0;
  const lastBanners = useRef<ReactNode[]>([]);
  const [, setTick] = useState(0);
  if (open) lastBanners.current = banners;
  useEffect(() => {
    if (open) return;
    if (!lastBanners.current.length) return;
    if (prefersReducedMotion()) {
      lastBanners.current = [];
      setTick((value) => value + 1);
      return;
    }
    const timer = setTimeout(() => {
      lastBanners.current = [];
      setTick((value) => value + 1);
    }, 210);
    return () => clearTimeout(timer);
  }, [open]);

  const rendered = open ? banners : lastBanners.current;
  return (
    <div
      className={"global-banners-wrap" + (open ? " is-open" : "")}
      aria-hidden={!open || undefined}
      inert={!open ? true : undefined}
    >
      <div className="global-banners-inner">
        <div className="global-banners">{rendered}</div>
      </div>
    </div>
  );
}

function summarize(labels: string[]) {
  const unique = [...new Set(labels)];
  return unique.length > 8 ? unique.slice(0, 8).join("、") + " 等 " + unique.length + " 项" : unique.join("、");
}

/** 配置冲突的三个出口：覆盖、丢弃、继续编辑。 */
export function ConflictDialog() {
  const state = useConfig();
  const ui = useUi();
  const [busy, setBusy] = useState(false);
  const latest = state.conflict;
  const close = () => setConflictDialog(false);
  const local = summarize(state.changed.map((path) => fieldLabel(state.draft, path)));
  const external = latest
    ? summarize(changedPaths(state.base, latest.config).map((path) => fieldLabel(latest.config, path)))
    : "";
  return (
    <Dialog
      open={ui.conflict && !!latest}
      title="配置文件已被外部修改"
      description="编辑期间配置文件被其他程序或手动修改，自动保存已暂停。"
      onClose={close}
      footer={
        <>
          <Button onClick={close} data-autofocus>
            继续编辑
          </Button>
          <Button
            variant="danger-ghost"
            disabled={busy}
            onClick={() => {
              discardConflict();
              close();
              toast("已加载最新配置，你的修改已放弃");
            }}
          >
            放弃我的修改
          </Button>
          <Button
            variant="primary"
            loading={busy}
            onClick={async () => {
              setBusy(true);
              try {
                if (await overwriteConflict()) toast("已保存你的修改", "success");
                close();
              } catch (error) {
                toast("无法读取最新配置：" + errorMessage(error), "danger");
              } finally {
                setBusy(false);
              }
            }}
          >
            用我的修改覆盖
          </Button>
        </>
      }
    >
      <dl className="conflict-summary">
        <dt>你尚未保存的修改</dt>
        <dd>{local || "无"}</dd>
        <dt>外部修改的内容</dt>
        <dd>{external || "无法识别具体字段（可能只改动了注释或格式）"}</dd>
      </dl>
      <p className="muted small">
        覆盖会以最新文件为基础写入你改过的字段，其余外部修改保留；同一字段以你的修改为准。选择继续编辑会暂停自动保存，之后可从页头的保存状态再次处理。
      </p>
    </Dialog>
  );
}

export function PowerOverlay() {
  const power = usePower();
  if (power.phase === "idle") return null;
  return (
    <div className="power-overlay" role="alertdialog" aria-modal="true" aria-live="assertive">
      <div className="power-card">
        {power.phase === "restarting" ? (
          <>
            <LoaderCircle className="spin" size={28} aria-hidden="true" />
            <h2>正在重启 MyBot…</h2>
            <p>服务恢复后会自动重新加载数据。</p>
          </>
        ) : power.phase === "stopped" ? (
          <>
            <PowerOff size={28} aria-hidden="true" />
            <h2>MyBot 已关闭</h2>
            <p>需要在服务器上重新启动容器后，才能继续使用控制台。</p>
          </>
        ) : (
          <>
            <CircleAlert size={28} className="danger-text" aria-hidden="true" />
            <h2>重启没有完成</h2>
            <p>{power.message}</p>
            <div className="row">
              <Button onClick={dismissPower}>关闭提示</Button>
              <Button variant="primary" onClick={() => window.location.reload()}>
                重新加载页面
              </Button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
