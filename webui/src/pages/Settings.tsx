import { useMemo, useRef } from "react";
import type { KeyboardEvent, ReactNode } from "react";
import {
  Activity,
  Check,
  CircleAlert,
  FileCode,
  Gauge,
  Palette,
  Power,
  Radio,
  RotateCw,
  Server,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { FileEditor } from "../components/FileEditor";
import { ConfigSection } from "../components/form";
import {
  Badge,
  Banner,
  Button,
  EmptyState,
  MetricChip,
  SegmentedBar,
  StatusDot,
  Tabs,
} from "../components/primitives";
import type { SegmentedBarTone } from "../components/primitives";
import {
  CopyButton,
  DetailHeader,
  DetailPane,
  MasterDetail,
  QQAvatar,
} from "../components/shell";
import { useConfig } from "../lib/config";
import { formatBytes, formatDuration, formatNumber } from "../lib/format";
import { restartSections as restartSectionLabels } from "../lib/labels";
import { linkHandler, navigate } from "../lib/navigation";
import { restartMyBot, shutdownMyBot } from "../lib/power";
import { runtimeResource, useResource } from "../lib/resource";
import { isSubagentActive } from "../lib/sessions";
import { setSkin, setTheme, themeLabels, useSkin, useTheme } from "../lib/theme";
import type { Skin, Theme } from "../lib/theme";
import { object } from "../lib/types";
import type { RuntimeEnvelope } from "../lib/types";
import { useMediaQuery } from "../lib/ui";
import { settingsSections } from "../routes";
import type { SettingsSection } from "../routes";
import { memorySection, napcatSection, runtimeSection, serverSection } from "../schema/fields";
import type { SectionDef } from "../schema/fields";
import { napcatAddress } from "./Overview";
import "../styles/providers-settings.css";

/** 合并后的 NapCat 首卡定义：保留核心连接项在首屏，其余 7 项媒体/超时/队列参数折叠至高级设置。 */
const napcatQuickSection: SectionDef = {
  ...napcatSection,
  title: "快速接入",
  fields: napcatSection.fields.map((field) =>
    field.key === "action_timeout" ? { ...field, advanced: true } : field,
  ),
};

/** 分钟级稳定在线时长，避免 5 秒轮询时秒数跳动造成视觉噪音。 */
function formatStableUptime(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "—";
  if (seconds < 60) return "不足 1 分钟";
  return formatDuration(Math.floor(seconds / 60) * 60);
}

function formatStartTime(epochSeconds: number): string {
  return new Date(epochSeconds * 1000).toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

function capacityTone(ratio: number, normal: SegmentedBarTone): SegmentedBarTone {
  if (ratio >= 0.9) return "danger";
  if (ratio >= 0.75) return "warning";
  return normal;
}

function NapcatSettings({ runtime }: { runtime: RuntimeEnvelope | null }) {
  const state = useConfig();
  const bots = runtime?.napcat.connected ?? [];
  const token = String(object(state.draft.napcat).token || "");
  const address = napcatAddress(object(state.draft.server).port);
  const statusTone = bots.length ? "success" : token ? "warning" : "danger";

  return (
    <ConfigSection
      def={napcatQuickSection}
      base={["napcat"]}
      beforeFields={
        <div className="settings-napcat-connect">
          <div className="settings-napcat-status-row">
            <span className="settings-napcat-status">
              <StatusDot tone={statusTone} />
              <span>反向 WebSocket 接入地址</span>
            </span>
            <span className="tiny muted">
              {bots.length ? "已连接：" + bots.join("、") : "等待接入"}
            </span>
          </div>
          <div className="code-line">
            <code>{address}</code>
            <CopyButton text={address} label="复制连接地址" />
          </div>
          <p className="settings-napcat-guide">
            在 NapCat 网络配置中新建“WebSocket 客户端”，填写上述地址，并将 Token 设为下方“连接密钥”。
          </p>
          {!token && (
            <Banner tone="danger" icon={CircleAlert}>
              还没有设置连接密钥，NapCat 无法接入。可点击下方密钥框右侧的按钮随机生成。
            </Banner>
          )}
        </div>
      }
    />
  );
}

function RuntimeSettings({ runtime }: { runtime: RuntimeEnvelope | null }) {
  const cap = runtime?.capacity;
  const activeTurns = runtime?.turns.length ?? 0;
  const activeSubagents = (runtime?.subagents ?? []).filter((item) =>
    isSubagentActive(item.state),
  ).length;

  const sessionRatio = cap && cap.max_sessions > 0 ? cap.sessions / cap.max_sessions : 0;
  const bytesRatio = cap && cap.max_bytes > 0 ? cap.bytes / cap.max_bytes : 0;

  return (
    <div className="settings-section-headless">
      <ConfigSection
        def={runtimeSection}
        base={["runtime"]}
        beforeFields={
          <div className="settings-capacity-bench" aria-label="实时运行容量基准">
            <div className="settings-capacity-head">
              <span className="settings-capacity-title">当前运行水位</span>
              <div className="settings-capacity-chips">
                <MetricChip
                  dot={activeTurns > 0 ? "busy" : "idle"}
                  label="进行中对话"
                  value={runtime ? formatNumber(activeTurns) : "—"}
                  tone={activeTurns > 0 ? "accent" : "neutral"}
                />
                {activeSubagents > 0 && (
                  <MetricChip
                    dot="busy"
                    label="子代理"
                    value={formatNumber(activeSubagents)}
                    tone="accent"
                  />
                )}
                {cap && cap.rejected_messages > 0 && (
                  <MetricChip
                    dot="warn"
                    label="已拒收唤醒"
                    value={formatNumber(cap.rejected_messages)}
                    tone="warning"
                  />
                )}
              </div>
            </div>

            <div className="settings-capacity-grid">
              <div className="settings-capacity-metric">
                <div className="settings-capacity-row">
                  <span className="settings-capacity-label">已保留会话</span>
                  <span className="settings-capacity-val num">
                    {cap ? (
                      <>
                        {formatNumber(cap.sessions)} / {formatNumber(cap.max_sessions)}
                        <span className="muted"> · {Math.round(sessionRatio * 100)}%</span>
                      </>
                    ) : (
                      "—"
                    )}
                  </span>
                </div>
                <SegmentedBar
                  ariaLabel="已保留会话占比"
                  max={cap?.max_sessions ?? 1}
                  height={6}
                  segments={
                    cap
                      ? [
                          {
                            key: "sessions",
                            label: "已保留会话",
                            value: cap.sessions,
                            tone: capacityTone(sessionRatio, "accent"),
                            detail: `${Math.round(sessionRatio * 100)}%`,
                          },
                        ]
                      : []
                  }
                />
              </div>

              <div className="settings-capacity-metric">
                <div className="settings-capacity-row">
                  <span className="settings-capacity-label">内存占用</span>
                  <span className="settings-capacity-val num">
                    {cap ? (
                      <>
                        {formatBytes(cap.bytes, "binary")} / {formatBytes(cap.max_bytes, "binary")}
                        <span className="muted"> · {Math.round(bytesRatio * 100)}%</span>
                      </>
                    ) : (
                      "—"
                    )}
                  </span>
                </div>
                <SegmentedBar
                  ariaLabel="会话内存预算占用"
                  max={cap?.max_bytes ?? 1}
                  height={6}
                  segments={
                    cap
                      ? [
                          {
                            key: "bytes",
                            label: "会话内存占用",
                            value: cap.bytes,
                            tone: capacityTone(bytesRatio, "info"),
                            detail: `${Math.round(bytesRatio * 100)}%`,
                          },
                        ]
                      : []
                  }
                />
              </div>
            </div>
          </div>
        }
      />
      <ConfigSection def={memorySection} base={["memory"]} />
    </div>
  );
}

function ServerSettings() {
  return (
    <div className="settings-section-headless">
      <ConfigSection def={serverSection} base={["server"]} />
    </div>
  );
}

function ConfigFile() {
  const state = useConfig();
  const path = state.meta.config_file || state.repairPath;
  if (!path)
    return (
      <EmptyState icon={CircleAlert} title="无法确定配置文件">
        控制台服务暂时没有响应，恢复连接后再试。
      </EmptyState>
    );
  return (
    <div className="settings-config-file">
      {state.repairPath && (
        <Banner tone="danger" icon={CircleAlert} title="配置文件无效">
          {state.error || "配置文件不符合要求"}。修复并保存后会自动重新加载，其他页面随之恢复。
        </Banner>
      )}
      <FileEditor
        path={path}
        kind="toml"
        note="保存后立即重新加载；各设置页面的修改均同步到此文件并保留原有注释。"
      />
    </div>
  );
}

/** 缩略窗口结构，用于直观对比浅色/深色与纯净/微渐变质感。 */
function MiniWindowPreview({ className }: { className: string }) {
  return (
    <div className={"ap-window " + className} aria-hidden="true">
      <div className="ap-rail">
        <span className="ap-rail-dot is-accent" />
        <span className="ap-rail-dot" />
        <span className="ap-rail-dot" />
      </div>
      <div className="ap-list">
        <span className="ap-list-item is-active" />
        <span className="ap-list-item" />
        <span className="ap-list-item" />
      </div>
      <div className="ap-canvas">
        <div className="ap-card">
          <span className="ap-line is-accent" />
          <span className="ap-line" />
          <span className="ap-line is-short" />
        </div>
        <div className="ap-card">
          <span className="ap-line" />
          <span className="ap-line is-short" />
        </div>
      </div>
    </div>
  );
}

const themeCards: readonly {
  value: Theme;
  label: string;
  desc: string;
}[] = [
  { value: "system", label: "跟随系统", desc: "随系统深浅色外观自动切换" },
  { value: "light", label: "浅色", desc: "明亮通透，日间清晰易读" },
  { value: "dark", label: "深色", desc: "柔和低眩光，夜间舒适聚焦" },
];

const skinCards: readonly {
  value: Skin;
  label: string;
  desc: string;
}[] = [
  { value: "clean", label: "纯净", desc: "中性灰阶层次与实色卡片，简洁克制" },
  { value: "gradient", label: "微渐变", desc: "清透淡紫薄荷氛围底色，搭配半透明毛玻璃卡片" },
];

function Appearance() {
  const theme = useTheme();
  const skin = useSkin();
  const systemDark = useMediaQuery("(prefers-color-scheme: dark)");
  const isDark = theme === "dark" || (theme === "system" && systemDark);
  const themeRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const skinRefs = useRef<Array<HTMLButtonElement | null>>([]);

  const handleRadioKeyDown = <T extends string>(
    event: KeyboardEvent<HTMLDivElement>,
    items: readonly { value: T }[],
    current: T,
    onSelect: (next: T) => void,
    refs: { current: Array<HTMLButtonElement | null> },
  ) => {
    const index = Math.max(
      0,
      items.findIndex((item) => item.value === current),
    );
    let nextIndex = -1;
    if (event.key === "ArrowRight" || event.key === "ArrowDown") {
      nextIndex = (index + 1) % items.length;
    } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
      nextIndex = (index - 1 + items.length) % items.length;
    } else if (event.key === "Home") {
      nextIndex = 0;
    } else if (event.key === "End") {
      nextIndex = items.length - 1;
    }
    if (nextIndex < 0) return;
    event.preventDefault();
    onSelect(items[nextIndex].value);
    refs.current[nextIndex]?.focus();
  };

  return (
    <div className="stack">
      <section className="card">
        <header className="card-header">
          <h2 className="grow">主题模式</h2>
          <span className="muted tiny">仅保存在当前浏览器</span>
        </header>
        <div className="card-body">
          <div
            className="appearance-grid-3"
            role="radiogroup"
            aria-label="主题模式"
            onKeyDown={(event) =>
              handleRadioKeyDown(event, themeCards, theme, setTheme, themeRefs)
            }
          >
            {themeCards.map((item, index) => {
              const active = theme === item.value;
              return (
                <button
                  key={item.value}
                  ref={(el) => {
                    themeRefs.current[index] = el;
                  }}
                  type="button"
                  role="radio"
                  aria-checked={active}
                  tabIndex={active ? 0 : -1}
                  className={"appearance-card" + (active ? " active" : "")}
                  onClick={() => setTheme(item.value)}
                >
                  <div className="appearance-preview">
                    {item.value === "system" ? (
                      <>
                        <div className="ap-split-half">
                          <MiniWindowPreview className="ap-theme-light" />
                        </div>
                        <div className="ap-split-half is-dark">
                          <MiniWindowPreview className="ap-theme-dark" />
                        </div>
                        <span className="ap-split-divider" aria-hidden="true" />
                      </>
                    ) : (
                      <MiniWindowPreview
                        className={item.value === "dark" ? "ap-theme-dark" : "ap-theme-light"}
                      />
                    )}
                  </div>
                  <div className="appearance-card-foot">
                    <div>
                      <div className="appearance-card-title">{item.label}</div>
                      <p className="appearance-card-desc">{item.desc}</p>
                    </div>
                    <span className="appearance-check" aria-hidden="true">
                      <Check size={11} strokeWidth={3} />
                    </span>
                  </div>
                </button>
              );
            })}
          </div>
        </div>
      </section>

      <section className="card">
        <header className="card-header">
          <h2 className="grow">背景风格</h2>
          <span className="muted tiny">对比底色与卡片质感</span>
        </header>
        <div className="card-body">
          <div
            className="appearance-grid-2"
            role="radiogroup"
            aria-label="背景风格"
            onKeyDown={(event) =>
              handleRadioKeyDown(event, skinCards, skin, setSkin, skinRefs)
            }
          >
            {skinCards.map((item, index) => {
              const active = skin === item.value;
              const previewClass =
                item.value === "gradient"
                  ? isDark
                    ? "ap-theme-dark ap-skin-gradient-dark"
                    : "ap-theme-light ap-skin-gradient-light"
                  : isDark
                    ? "ap-theme-dark"
                    : "ap-theme-light";
              return (
                <button
                  key={item.value}
                  ref={(el) => {
                    skinRefs.current[index] = el;
                  }}
                  type="button"
                  role="radio"
                  aria-checked={active}
                  tabIndex={active ? 0 : -1}
                  className={"appearance-card" + (active ? " active" : "")}
                  onClick={() => setSkin(item.value)}
                >
                  <div className="appearance-preview appearance-preview-skin">
                    <MiniWindowPreview className={previewClass} />
                  </div>
                  <div className="appearance-card-foot">
                    <div>
                      <div className="appearance-card-title">{item.label}</div>
                      <p className="appearance-card-desc">{item.desc}</p>
                    </div>
                    <span className="appearance-check" aria-hidden="true">
                      <Check size={11} strokeWidth={3} />
                    </span>
                  </div>
                </button>
              );
            })}
          </div>
        </div>
      </section>
    </div>
  );
}

function Service({
  runtime,
  runtimeError,
}: {
  runtime: RuntimeEnvelope | null;
  runtimeError: string;
}) {
  const state = useConfig();
  const bots = runtime?.napcat.connected ?? [];
  const activeTurns = runtime?.turns.length ?? 0;
  const activeSubagents = (runtime?.subagents ?? []).filter((item) =>
    isSubagentActive(item.state),
  ).length;
  const pendingRestart = state.meta.restart_sections;
  const uptimeText = runtime
    ? formatStableUptime(Date.now() / 1000 - runtime.started_at)
    : "—";
  const bootId = state.meta.boot_id || "";
  const shortBootId = bootId.length > 12 ? bootId.slice(0, 12) + "…" : bootId || "—";

  return (
    <div className="stack">
      <section className="card">
        <div className="service-hero">
          <div className="service-hero-top">
            <div className="service-hero-title">
              <StatusDot tone={runtime ? "success" : runtimeError ? "danger" : "warning"} />
              <h2>
                {runtime
                  ? "MyBot 运行正常"
                  : runtimeError
                    ? "无法读取服务状态"
                    : "正在连接控制台服务…"}
              </h2>
              {pendingRestart.length > 0 && <Badge tone="warning">有修改待重启生效</Badge>}
            </div>
            <Button
              size="sm"
              variant={pendingRestart.length > 0 ? "primary" : "secondary"}
              icon={RotateCw}
              onClick={() => void restartMyBot()}
            >
              重启服务
            </Button>
          </div>

          {runtimeError && !runtime && (
            <Banner tone="danger" icon={CircleAlert}>
              {runtimeError}
            </Banner>
          )}

          {pendingRestart.length > 0 && (
            <Banner tone="warning" icon={RotateCw} title="以下修改将在重启后生效">
              {pendingRestart
                .map((name) => restartSectionLabels[name] ?? name)
                .join("、")}
            </Banner>
          )}

          <div className="service-stats-grid">
            <div className="service-stat">
              <span className="service-stat-label">在线时长</span>
              <span className="service-stat-value num">{uptimeText}</span>
            </div>
            <div className="service-stat">
              <span className="service-stat-label">启动时间</span>
              <span className="service-stat-value num">
                {runtime ? formatStartTime(runtime.started_at) : "—"}
              </span>
            </div>
            <div className="service-stat">
              <span className="service-stat-label">QQ 连接</span>
              <span className="service-stat-value num">
                {runtime
                  ? bots.length
                    ? `${bots.length} 个在线`
                    : "未连接"
                  : "—"}
              </span>
            </div>
            <div className="service-stat">
              <span className="service-stat-label">活跃任务</span>
              <span className="service-stat-value num">
                {runtime
                  ? activeTurns > 0 || activeSubagents > 0
                    ? `${activeTurns} 对话${activeSubagents > 0 ? ` · ${activeSubagents} 子代理` : ""}`
                    : "空闲"
                  : "—"}
              </span>
            </div>
          </div>
        </div>
      </section>

      <section className="card">
        <header className="card-header">
          <h2>进程控制</h2>
        </header>
        <div className="card-body stack">
          <div className="action-row">
            <div className="grow">
              <h3>重启 MyBot</h3>
              <p className="muted small">
                让 NapCat 接入、MCP 服务等需要重启的修改生效。正在进行的对话会被中断。
              </p>
            </div>
            <Button
              variant={pendingRestart.length > 0 ? "primary" : "secondary"}
              icon={RotateCw}
              onClick={() => void restartMyBot()}
            >
              重启
            </Button>
          </div>
          <div className="action-row">
            <div className="grow">
              <h3>关闭 MyBot</h3>
              <p className="muted small">停止服务进程。关闭后需要在服务器上重新启动容器。</p>
            </div>
            <Button variant="danger-ghost" icon={Power} onClick={() => void shutdownMyBot()}>
              关闭
            </Button>
          </div>
        </div>
      </section>

      <div className="service-meta-strip" aria-label="运行调试元信息">
        <span className="service-meta-item" title={bootId || undefined}>
          <span>启动标识</span>
          <span className="mono">{shortBootId}</span>
          {bootId && <CopyButton text={bootId} label="复制启动标识" size="sm" />}
        </span>
        <span className="service-meta-sep" aria-hidden="true">
          ·
        </span>
        <span className="service-meta-item">
          <span>配置修订</span>
          <span className="num">
            {state.meta.revision ? `#${state.meta.revision}` : "—"}
          </span>
        </span>
        <span className="service-meta-sep" aria-hidden="true">
          ·
        </span>
        <span className="service-meta-item">
          <span>NapCat 适配</span>
          <span className="mono">{runtime?.napcat.baseline_version || "—"}</span>
        </span>
      </div>
    </div>
  );
}

const sectionMeta: Record<SettingsSection, { icon: LucideIcon; sub: string }> = {
  napcat: { icon: Radio, sub: "QQ 反向 WebSocket 地址与连接密钥" },
  runtime: { icon: Gauge, sub: "并发、队列容量与会话保留上限" },
  server: { icon: Server, sub: "监听地址、端口与控制台安全" },
  "config-file": { icon: FileCode, sub: "直接查看与编辑运行配置原文" },
  appearance: { icon: Palette, sub: "浅色/深色主题与背景质感风格" },
  service: { icon: Power, sub: "运行健康状态、重启与关闭进程" },
};

function sectionHasRestartPending(section: SettingsSection, pending: string[]): boolean {
  if (section === "napcat") return pending.includes("napcat");
  if (section === "server") return pending.includes("server");
  if (section === "runtime") return pending.some((name) => name.startsWith("runtime."));
  return false;
}

export function SettingsPage({ section }: { section: SettingsSection }) {
  const state = useConfig();
  const runtimeState = useResource(runtimeResource, 5000);
  const runtime = runtimeState.data;
  const theme = useTheme();
  const skin = useSkin();

  const editable = section === "napcat" || section === "runtime" || section === "server";
  const hasGlobalPendingSave =
    state.changed.length > 0 ||
    state.saving ||
    state.issues.length > 0 ||
    Boolean(state.error) ||
    Boolean(state.conflict) ||
    state.offline;
  const showSave = editable || hasGlobalPendingSave;

  const current = settingsSections.find((item) => item.id === section) ?? settingsSections[0];
  const meta = sectionMeta[section];
  const pendingRestart = state.meta.restart_sections;

  const bots = runtime?.napcat.connected ?? [];
  const napcatToken = String(object(state.draft.napcat).token || "");
  const serverCfg = object(state.draft.server);
  const serverHost = String(serverCfg.host || "0.0.0.0");
  const serverPort = serverCfg.port !== undefined ? String(serverCfg.port) : "6055";
  const hasConsoleAuth = Boolean(String(serverCfg.auth_token || "").trim());

  const { headerBadges, headerSubtitle } = useMemo((): {
    headerBadges: ReactNode;
    headerSubtitle: ReactNode;
  } => {
    switch (section) {
      case "napcat": {
        const tone = bots.length ? "success" : napcatToken ? "warning" : "danger";
        const restartPending = sectionHasRestartPending("napcat", pendingRestart);
        return {
          headerBadges: restartPending ? (
            <Badge tone="warning">待重启生效</Badge>
          ) : null,
          headerSubtitle: (
            <span className="settings-header-meta">
              <StatusDot tone={tone} />
              <span>
                {bots.length
                  ? `已连接 · QQ ${bots.join("、")}`
                  : napcatToken
                    ? "等待 NapCat 反向 WebSocket 接入"
                    : "未设置连接密钥"}
              </span>
            </span>
          ),
        };
      }
      case "runtime": {
        const restartPending = sectionHasRestartPending("runtime", pendingRestart);
        const cap = runtime?.capacity;
        return {
          headerBadges: restartPending ? (
            <Badge tone="warning">部分项待重启</Badge>
          ) : (
            <Badge tone="success">支持热生效</Badge>
          ),
          headerSubtitle: cap ? (
            <span className="settings-header-meta num">
              <span>进行中 {formatNumber(runtime.turns.length)} 对话</span>
              <span>·</span>
              <span>
                保留会话 {formatNumber(cap.sessions)}/{formatNumber(cap.max_sessions)}
              </span>
              <span>·</span>
              <span>内存 {formatBytes(cap.bytes, "binary")}</span>
            </span>
          ) : (
            "控制并发、队列容量与会话内存预算"
          ),
        };
      }
      case "server": {
        const restartPending = sectionHasRestartPending("server", pendingRestart);
        return {
          headerBadges: restartPending ? (
            <Badge tone="warning">待重启生效</Badge>
          ) : (
            <Badge tone="neutral">{hasConsoleAuth ? "已启用口令" : "免密访问"}</Badge>
          ),
          headerSubtitle: (
            <span className="settings-header-meta">
              <span className="mono">
                {serverHost}:{serverPort}
              </span>
              <span>·</span>
              <span>口令修改即时生效，地址与端口需重启</span>
            </span>
          ),
        };
      }
      case "config-file": {
        const configPath = state.meta.config_file || state.repairPath;
        return {
          headerBadges: state.repairPath ? (
            <Badge tone="danger">配置待修复</Badge>
          ) : state.meta.revision > 0 ? (
            <Badge tone="neutral">修订 #{state.meta.revision}</Badge>
          ) : null,
          headerSubtitle: configPath ? (
            <span className="mono">{configPath}</span>
          ) : (
            "直接编辑 TOML 运行配置原文"
          ),
        };
      }
      case "appearance":
        return {
          headerBadges: null,
          headerSubtitle: `当前：${themeLabels[theme]} · ${skin === "gradient" ? "微渐变" : "纯净"}（仅保存在当前浏览器）`,
        };
      case "service": {
        const uptime = runtime
          ? formatStableUptime(Date.now() / 1000 - runtime.started_at)
          : "";
        return {
          headerBadges:
            pendingRestart.length > 0 ? (
              <Badge tone="warning">{pendingRestart.length} 项待重启</Badge>
            ) : runtime ? (
              <Badge tone="success">运行正常</Badge>
            ) : null,
          headerSubtitle: (
            <span className="settings-header-meta">
              <StatusDot
                tone={runtime ? "success" : runtimeState.error ? "danger" : "warning"}
              />
              <span>
                {runtime
                  ? `已持续运行 ${uptime}`
                  : runtimeState.error
                    ? "状态读取异常"
                    : "正在读取服务状态…"}
              </span>
            </span>
          ),
        };
      }
    }
  }, [
    section,
    bots,
    napcatToken,
    pendingRestart,
    runtime,
    runtimeState.error,
    serverHost,
    serverPort,
    hasConsoleAuth,
    state.meta.config_file,
    state.meta.revision,
    state.repairPath,
    theme,
    skin,
  ]);

  const isConfigFile = section === "config-file";

  return (
    <MasterDetail
      label="设置分类"
      mode="section"
      hasDetail
      list={
        <>
          <div className="md-list-head">
            <span className="md-pane-title">系统设置</span>
          </div>
          <ul className="md-items">
            {settingsSections.map((item) => {
              const to = "/settings/" + item.id;
              const active = item.id === section;
              const info = sectionMeta[item.id];
              const itemRestart = sectionHasRestartPending(item.id, pendingRestart);
              const napcatDotTone =
                item.id === "napcat"
                  ? bots.length
                    ? "success"
                    : napcatToken
                      ? "warning"
                      : "danger"
                  : null;
              return (
                <li key={item.id}>
                  <a
                    href={to}
                    className={"md-item" + (active ? " active" : "")}
                    aria-current={active ? "page" : undefined}
                    onClick={linkHandler(to)}
                  >
                    <QQAvatar kind="icon" icon={info.icon} name={item.label} size="lg" />
                    <span className="md-item-text">
                      <span className="qq-item-top">
                        <span className="md-item-title">{item.label}</span>
                        <span className="qq-item-badges">
                          {item.id === "config-file" && state.repairPath && (
                            <StatusDot tone="danger" label="配置待修复" />
                          )}
                          {itemRestart && <StatusDot tone="warning" label="待重启生效" />}
                          {napcatDotTone && !itemRestart && (
                            <StatusDot
                              tone={napcatDotTone}
                              label={bots.length ? "已连接" : "未连接"}
                            />
                          )}
                          {item.id === "service" && pendingRestart.length > 0 && (
                            <Activity size={13} className="muted" aria-hidden="true" />
                          )}
                        </span>
                      </span>
                      <span className="qq-item-bottom">
                        <span className="md-item-sub">{info.sub}</span>
                      </span>
                    </span>
                  </a>
                </li>
              );
            })}
          </ul>
        </>
      }
    >
      <DetailPane
        className="settings-detail"
        scroll={isConfigFile ? "fill" : "auto"}
        stack={!isConfigFile}
        header={
          <>
            <DetailHeader
              avatar={<QQAvatar kind="icon" icon={meta.icon} name={current.label} size="md" />}
              title={current.label}
              save={showSave}
              badges={headerBadges}
              subtitle={headerSubtitle}
            />
            <div className="mobile-subnav">
              <Tabs
                label="设置分类"
                value={section}
                onChange={(next) => void navigate("/settings/" + next)}
                items={settingsSections.map((item) => ({ id: item.id, label: item.label }))}
              />
            </div>
          </>
        }
      >
        {section === "napcat" ? (
          <NapcatSettings runtime={runtime} />
        ) : section === "runtime" ? (
          <RuntimeSettings runtime={runtime} />
        ) : section === "server" ? (
          <ServerSettings />
        ) : section === "config-file" ? (
          <ConfigFile />
        ) : section === "appearance" ? (
          <Appearance />
        ) : (
          <Service runtime={runtime} runtimeError={runtimeState.error} />
        )}
      </DetailPane>
    </MasterDetail>
  );
}
