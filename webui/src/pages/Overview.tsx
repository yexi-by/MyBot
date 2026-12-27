import { useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import {
  Activity as ActivityIcon,
  Bell,
  Bot,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  CircleAlert,
  CircleHelp,
  CircleStop,
  Clock,
  FolderOpen,
  Gauge,
  HardDrive,
  MessageSquare,
  MessagesSquare,
  Plug,
  Radio,
  Recycle,
  RefreshCw,
  RotateCcw,
  Settings2,
  Shrink,
  Sparkles,
  Trash2,
  TriangleAlert,
  Wrench,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import {
  Badge,
  Banner,
  Button,
  IconButton,
  MetricChip,
  Segmented,
  SegmentedBar,
  Tooltip,
} from "../components/primitives";
import type { SegmentedBarSegment, SegmentedBarTone } from "../components/primitives";
import { DetailHeader, DetailPane, QQAvatar, SearchInput } from "../components/shell";
import { errorMessage, post } from "../lib/api";
import { useConfig } from "../lib/config";
import { scopeLabel } from "../lib/conversations";
import {
  dayKey,
  formatBytes,
  formatClock,
  formatCompactTokens,
  formatDateTimeShort,
  formatDay,
  formatDuration,
  formatNumber,
  formatRelative,
  parseScopeKey,
} from "../lib/format";
import {
  activityKind,
  circuitReason,
  mcpState,
  resultStatus,
  subagentState,
  turnState,
  usageSources,
} from "../lib/labels";
import { conversationRefs, hasSessionModel } from "../lib/models";
import { linkHandler, navigate } from "../lib/navigation";
import {
  accountResource,
  runtimeResource,
  toolsResource,
  useGroupNames,
  useResource,
  workspaceResource,
} from "../lib/resource";
import {
  cacheHitStats,
  formatSubagentSteps,
  isBusy,
  isSubagentActive,
  isSubagentExecuting,
  resetProviderHealth,
  sessionRoute,
  shortModelName,
  stopSubagent,
  stopTurn,
  subagentRoute,
} from "../lib/sessions";
import { getAt, object } from "../lib/types";
import type {
  Activity,
  McpStatus,
  ModelCircuitHealth,
  ProviderEndpointHealth,
  ProvidersHealth,
  RetainedSession,
  RuntimeEnvelope,
  SubagentSummary,
  TimerItem,
  Turn,
  TurnContext,
  WorkspaceStatus,
} from "../lib/types";
import { toast } from "../lib/ui";
import type { Tone } from "../lib/ui";
import "../styles/overview.css";

interface WorkspaceBreakdown {
  user_bytes: number;
  cache_bytes: number;
  temp_bytes: number;
}

type WorkspaceStatusCompat = WorkspaceStatus & {
  breakdown?: WorkspaceBreakdown;
};

/** NapCat 反向 WebSocket 地址。生产环境由后端提供页面，与当前地址同源；Vite 开发时改用后端端口。 */
export function napcatAddress(port?: unknown) {
  const host =
    import.meta.env.DEV && typeof port === "number"
      ? window.location.hostname + ":" + port
      : window.location.host;
  return (window.location.protocol === "https:" ? "wss://" : "ws://") + host + "/napcat/ws";
}

function formatCompactSeconds(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return "0s";
  if (seconds < 60) return `${Math.ceil(seconds)}s`;
  return formatDuration(seconds, { compact: true });
}

function formatStartStamp(epochSeconds: number): string {
  return new Date(epochSeconds * 1000).toLocaleString("zh-CN", {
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

/** 仅在存在倒计时或活跃任务时启用 1s 心跳，空闲零开销。 */
function useLiveNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    setNow(Date.now());
    if (!active) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) setNow(Date.now());
    }, 1000);
    const onVisible = () => {
      if (!document.hidden) setNow(Date.now());
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [active]);
  return now;
}

function HelpTip({ text }: { text: string }) {
  return (
    <Tooltip content={text} side="top">
      <button type="button" className="help-tip" aria-label={text}>
        <CircleHelp size={14} aria-hidden="true" />
      </button>
    </Tooltip>
  );
}

/* ---------- 顶部 5 列可视化 KPI 条 ---------- */

function mcpStatusVisual(
  enabled: boolean,
  status?: McpStatus,
): { tone: Tone; label: string; rank: number } {
  if (!enabled) return { tone: "neutral", label: "已停用", rank: 4 };
  const st = status?.state;
  if (st === "connected") return { tone: "success", label: "已连接", rank: 3 };
  if (st === "connecting") return { tone: "accent", label: "连接中", rank: 2 };
  if (st === "reconnecting") return { tone: "warning", label: "重连中", rank: 1 };
  if (st === "pending_restart") return { tone: "warning", label: "待重启", rank: 1 };
  if (st === "stopped" || st === "disabled") return { tone: "neutral", label: mcpState(st).text, rank: 4 };
  if (status?.error_type || st === "error" || st === "failed") {
    return { tone: "danger", label: "异常", rank: 0 };
  }
  return { tone: status ? "danger" : "neutral", label: status ? mcpState(st).text : "等待状态", rank: status ? 0 : 4 };
}

function KpiStrip({
  runtime,
  workspace,
  workspaceEnabled,
}: {
  runtime: RuntimeEnvelope | null;
  workspace: WorkspaceStatus | null;
  workspaceEnabled: boolean;
}) {
  const { draft } = useConfig();
  const names = useGroupNames();
  const account = useResource(accountResource, 60_000).data;

  // 1. QQ 接入
  const napcat = object(draft.napcat);
  const hasToken = Boolean(String(napcat.token || "").trim());
  const bots = runtime?.napcat.connected ?? [];
  const expectedBot = runtime?.napcat.expected_bot_id ?? "";
  const primaryBot = bots.includes(expectedBot) ? expectedBot : (bots[0] ?? "");
  const loadedBot = account?.bot_id;
  useEffect(() => {
    if (runtime !== null && loadedBot !== undefined && loadedBot !== primaryBot) {
      void accountResource.refresh();
    }
  }, [runtime, primaryBot, loadedBot]);
  const nickname = loadedBot === primaryBot ? (account?.nickname ?? "") : "";
  const wsAddr = napcatAddress(object(draft.server).port);

  // 2. 群与私聊就绪度
  const providers = Object.keys(object(draft.providers));
  const groups = Object.values(object(draft.groups)).map(object);
  const enabledGroups = groups.filter((group) => group.enabled === true).length;
  const privateEnabled = object(draft.private).enabled === true;
  const allRefs = conversationRefs(draft, names);
  const enabledRefs = allRefs.filter((ref) => object(getAt(draft, ref.base)).enabled === true);
  const missingRefs = enabledRefs.filter((ref) => !hasSessionModel(draft, object(getAt(draft, ref.base))));
  const readyCount = enabledRefs.length - missingRefs.length;
  const totalScopes = Math.max(allRefs.length, 1);
  const activeModels = [
    ...new Set(
      enabledRefs
        .map((ref) => String(getAt(draft, [...ref.base, "model", "name"]) ?? "").trim())
        .filter(Boolean),
    ),
  ];
  const convSegments: SegmentedBarSegment[] = [];
  if (readyCount > 0) {
    convSegments.push({
      key: "ready",
      label: "已就绪",
      value: readyCount,
      tone: "success",
      detail: `${readyCount} 个会话`,
    });
  }
  if (missingRefs.length > 0) {
    convSegments.push({
      key: "missing",
      label: "缺少模型",
      value: missingRefs.length,
      tone: "danger",
      detail: missingRefs.map((ref) => ref.label).join("、"),
    });
  }

  // 3. 会话与内存容量
  const cap = runtime?.capacity;
  const sessionRatio = cap && cap.max_sessions > 0 ? cap.sessions / cap.max_sessions : 0;
  const bytesRatio = cap && cap.max_bytes > 0 ? cap.bytes / cap.max_bytes : 0;
  const peakCapRatio = Math.max(sessionRatio, bytesRatio);

  // 4. 共享工作区（兼容后端可选 breakdown）
  const wsCompat = workspace as WorkspaceStatusCompat | null;
  const rawBreakdown = wsCompat?.breakdown;
  const breakdown =
    rawBreakdown &&
    typeof rawBreakdown.user_bytes === "number" &&
    typeof rawBreakdown.cache_bytes === "number" &&
    typeof rawBreakdown.temp_bytes === "number"
      ? rawBreakdown
      : null;
  const wsUsed = workspace?.used_bytes ?? 0;
  const wsMax = workspace?.max_bytes ?? 0;
  const wsRatio = wsMax > 0 ? Math.min(1, wsUsed / wsMax) : 0;
  const wsPct = wsMax > 0 ? Math.min(100, Math.round((wsUsed / wsMax) * 100)) : 0;
  const wsSegments: SegmentedBarSegment[] = [];
  if (workspaceEnabled && workspace?.available && wsMax > 0) {
    if (breakdown) {
      if (breakdown.user_bytes > 0) {
        wsSegments.push({
          key: "user",
          label: "用户文件",
          value: breakdown.user_bytes,
          tone: "accent",
          detail: formatBytes(breakdown.user_bytes),
        });
      }
      if (breakdown.cache_bytes > 0) {
        wsSegments.push({
          key: "cache",
          label: "依赖缓存",
          value: breakdown.cache_bytes,
          tone: "purple",
          detail: formatBytes(breakdown.cache_bytes),
        });
      }
      if (breakdown.temp_bytes > 0) {
        wsSegments.push({
          key: "temp",
          label: "临时与日志",
          value: breakdown.temp_bytes,
          tone: "warning",
          detail: formatBytes(breakdown.temp_bytes),
        });
      }
    } else if (wsUsed > 0) {
      wsSegments.push({
        key: "used",
        label: "已用空间",
        value: wsUsed,
        tone: workspace.over_limit ? "danger" : wsRatio >= 0.85 ? "warning" : "accent",
        detail: formatBytes(wsUsed),
      });
    }
  }

  // 5. MCP 服务状态点阵 / 微型胶囊
  const mcpEntries = Object.entries(object(draft.mcp)).map(([name, raw]) => {
    const enabled = object(raw).enabled === true;
    const status = runtime?.mcp[name];
    const visual = mcpStatusVisual(enabled, status);
    return { name, enabled, status, visual };
  });
  mcpEntries.sort((a, b) => a.visual.rank - b.visual.rank || a.name.localeCompare(b.name));
  const enabledMcp = mcpEntries.filter((item) => item.enabled);
  const connectedMcp = enabledMcp.filter((item) => item.status?.state === "connected");
  const errorMcp = enabledMcp.filter((item) => item.visual.tone === "danger");
  const reconnectingMcp = enabledMcp.filter((item) => item.visual.tone === "warning");
  const totalMcpTools = connectedMcp.reduce((sum, item) => sum + (item.status?.tools ?? 0), 0);

  return (
    <section className="ov-kpi-strip" aria-label="系统关键状态">
      {/* KPI 1：QQ 接入 */}
      <a
        className={"ov-kpi" + (!bots.length && runtime ? " is-warning" : "")}
        href="/settings/napcat"
        onClick={linkHandler("/settings/napcat")}
      >
        <div className="ov-kpi-head">
          <span className="ov-kpi-label">
            <Radio size={13} aria-hidden="true" />
            QQ 接入
          </span>
          <span className="ov-kpi-head-right">
            {bots.length > 0 ? (
              <Badge tone="success">在线</Badge>
            ) : !runtime ? (
              <Badge tone="neutral">连接中</Badge>
            ) : !hasToken ? (
              <Badge tone="warning">未设密钥</Badge>
            ) : (
              <Badge tone="warning">等待连接</Badge>
            )}
            <ChevronRight size={13} className="ov-kpi-arrow" aria-hidden="true" />
          </span>
        </div>

        <div className="ov-kpi-main">
          {bots.length > 0 ? (
            <div className="ov-qq-row">
              <span className="ov-qq-avatar">
                <QQAvatar key={primaryBot} kind="user" id={primaryBot} name={nickname} size="md" />
                <span className="ov-breath-dot is-online has-pulse" aria-hidden="true" />
              </span>
              <span className="ov-qq-info">
                <span className="ov-qq-name">{nickname || primaryBot}</span>
                <span className="ov-qq-sub num">
                  {nickname ? `${primaryBot} · ` : ""}
                  已连 {bots.length} 个账号
                </span>
              </span>
            </div>
          ) : !runtime ? (
            <div className="ov-qq-row">
              <QQAvatar kind="icon" icon={Radio} name="QQ 接入" size="md" />
              <span className="ov-qq-info">
                <span className="ov-qq-name">正在同步状态</span>
                <span className="ov-qq-sub">等待控制台运行数据</span>
              </span>
            </div>
          ) : (
            <div className="ov-qq-row">
              <QQAvatar kind="icon" icon={Radio} name="QQ 接入" size="md" tone="warning" />
              <span className="ov-qq-info">
                <span className="ov-qq-name">{!hasToken ? "尚未配置密钥" : "等待 NapCat 接入"}</span>
                <span className={"ov-qq-sub" + (hasToken ? " mono" : "")}>
                  {!hasToken ? "填写连接密钥后即可接入" : wsAddr}
                </span>
              </span>
            </div>
          )}
        </div>

        <div className="ov-kpi-foot">
          {bots.length > 1 ? (
            <Tooltip content={`已连接账号：${bots.join("、")}`} side="bottom">
              <span className="truncate num">在线：{bots.join("、")}</span>
            </Tooltip>
          ) : bots.length === 1 ? (
            <span className="truncate">反向 WS 正常</span>
          ) : !runtime ? (
            <span className="truncate">正在检查接入状态</span>
          ) : (
            <>
              <span className="truncate">{!hasToken ? "前往设置生成密钥" : "检查 NapCat 客户端"}</span>
              <span className="ov-kpi-cta">去配置</span>
            </>
          )}
        </div>
      </a>

      {/* KPI 2：群与私聊就绪度 */}
      <a
        className={"ov-kpi" + (missingRefs.length > 0 ? " is-danger" : "")}
        href="/conversations"
        onClick={linkHandler("/conversations")}
      >
        <div className="ov-kpi-head">
          <span className="ov-kpi-label">
            <MessagesSquare size={13} aria-hidden="true" />
            群与私聊
          </span>
          <span className="ov-kpi-head-right">
            {missingRefs.length > 0 ? (
              <Tooltip content={`缺模型：${missingRefs.map((ref) => ref.label).join("、")}`} side="top">
                <span>
                  <Badge tone="danger">{missingRefs.length} 缺模型</Badge>
                </span>
              </Tooltip>
            ) : enabledRefs.length > 0 ? (
              <Badge tone="success">已就绪</Badge>
            ) : (
              <Badge tone="neutral">未启用</Badge>
            )}
            <ChevronRight size={13} className="ov-kpi-arrow" aria-hidden="true" />
          </span>
        </div>

        <div className="ov-kpi-main">
          <div className="ov-kpi-figure-row">
            <span className="ov-kpi-figure num">
              {enabledGroups}
              <span className="ov-kpi-denom">/ {groups.length} 群</span>
            </span>
            <span className={"ov-ready-pill" + (privateEnabled ? " is-on" : "")}>
              私聊{privateEnabled ? "已开" : "未开"}
            </span>
          </div>
          <SegmentedBar
            segments={convSegments}
            max={totalScopes}
            height={4}
            ariaLabel="群与私聊就绪分布"
          />
        </div>

        <div className="ov-kpi-foot">
          {missingRefs.length > 0 ? (
            <span className="ov-kpi-alert truncate">
              {missingRefs.map((ref) => ref.label).join("、")} 未选模型
            </span>
          ) : !providers.length ? (
            <span className="truncate">尚未配置模型服务商</span>
          ) : activeModels.length === 1 ? (
            <span className="truncate mono" title={activeModels[0]}>
              {shortModelName(activeModels[0])}
            </span>
          ) : activeModels.length > 1 ? (
            <span className="truncate num">{activeModels.length} 个模型在用</span>
          ) : (
            <span className="truncate">前往启用会话策略</span>
          )}
        </div>
      </a>

      {/* KPI 3：会话与内存容量 */}
      <a
        className={
          "ov-kpi" +
          (cap && (peakCapRatio >= 0.9 || cap.rejected_messages > 0)
            ? " is-warning"
            : "")
        }
        href="/settings/runtime"
        onClick={linkHandler("/settings/runtime")}
      >
        <div className="ov-kpi-head">
          <span className="ov-kpi-label">
            <HardDrive size={13} aria-hidden="true" />
            会话容量
          </span>
          <span className="ov-kpi-head-right">
            {cap && cap.rejected_messages > 0 ? (
              <Badge tone="warning">拒收 {cap.rejected_messages}</Badge>
            ) : cap ? (
              <span
                className={
                  "ov-kpi-pct num" +
                  (peakCapRatio >= 0.9 ? " is-danger" : peakCapRatio >= 0.75 ? " is-warn" : "")
                }
              >
                {Math.round(peakCapRatio * 100)}%
              </span>
            ) : null}
            <ChevronRight size={13} className="ov-kpi-arrow" aria-hidden="true" />
          </span>
        </div>

        <div className="ov-cap-bars">
          <div className="ov-cap-row">
            <div className="ov-cap-line">
              <span className="ov-cap-key">会话</span>
              <span className="ov-cap-val num">
                {cap ? (
                  <>
                    {formatNumber(cap.sessions)}
                    <span className="ov-cap-val-muted"> / {formatNumber(cap.max_sessions)}</span>
                  </>
                ) : (
                  "—"
                )}
              </span>
            </div>
            <SegmentedBar
              ariaLabel="已保留会话容量"
              max={cap?.max_sessions || 1}
              height={4}
              segments={
                cap && cap.sessions > 0
                  ? [
                      {
                        key: "sessions",
                        label: "已保留会话",
                        value: cap.sessions,
                        tone: capacityTone(sessionRatio, "accent"),
                        detail: `${cap.sessions} / ${cap.max_sessions}（${Math.round(sessionRatio * 100)}%）`,
                      },
                    ]
                  : []
              }
            />
          </div>

          <div className="ov-cap-row">
            <div className="ov-cap-line">
              <span className="ov-cap-key">内存</span>
              <span className="ov-cap-val num">
                {cap ? (
                  <>
                    {formatBytes(cap.bytes, "binary")}
                    <span className="ov-cap-val-muted"> / {formatBytes(cap.max_bytes, "binary")}</span>
                  </>
                ) : (
                  "—"
                )}
              </span>
            </div>
            <SegmentedBar
              ariaLabel="会话内存容量"
              max={cap?.max_bytes || 1}
              height={4}
              segments={
                cap && cap.bytes > 0
                  ? [
                      {
                        key: "bytes",
                        label: "内存占用",
                        value: cap.bytes,
                        tone: capacityTone(bytesRatio, "info"),
                        detail: `${formatBytes(cap.bytes, "binary")} / ${formatBytes(cap.max_bytes, "binary")}（${Math.round(bytesRatio * 100)}%）`,
                      },
                    ]
                  : []
              }
            />
          </div>
        </div>

        <div className="ov-kpi-foot">
          {cap && cap.rejected_messages > 0 ? (
            <span className="ov-kpi-alert truncate num">已拒收 {cap.rejected_messages} 条唤醒</span>
          ) : cap ? (
            <span className="truncate num">
              会话 {Math.round(sessionRatio * 100)}% · 内存 {Math.round(bytesRatio * 100)}%
            </span>
          ) : (
            <span className="truncate">等待运行数据</span>
          )}
        </div>
      </a>

      {/* KPI 4：共享工作区 */}
      <a
        className={
          "ov-kpi" +
          (workspaceEnabled && workspace && !workspace.available
            ? " is-danger"
            : workspace?.over_limit
              ? " is-warning"
              : "")
        }
        href="/workspace"
        onClick={linkHandler("/workspace")}
      >
        <div className="ov-kpi-head">
          <span className="ov-kpi-label">
            <FolderOpen size={13} aria-hidden="true" />
            共享工作区
          </span>
          <span className="ov-kpi-head-right">
            {!workspaceEnabled ? (
              <Badge tone="neutral">未启用</Badge>
            ) : !workspace ? (
              <Badge tone="neutral">读取中</Badge>
            ) : !workspace.available ? (
              <Badge tone="danger">不可用</Badge>
            ) : workspace.over_limit ? (
              <Badge tone="warning">已满</Badge>
            ) : workspace.busy ? (
              <Badge tone="accent">执行中</Badge>
            ) : (
              <Badge tone="success">可用</Badge>
            )}
            <ChevronRight size={13} className="ov-kpi-arrow" aria-hidden="true" />
          </span>
        </div>

        <div className="ov-kpi-main">
          {workspaceEnabled && workspace?.available ? (
            <>
              <div className="ov-kpi-figure-row">
                <span className="ov-kpi-figure num">
                  {formatBytes(wsUsed)}
                  <span className="ov-kpi-denom">/ {formatBytes(wsMax)}</span>
                </span>
                <span
                  className={
                    "ov-kpi-pct num" +
                    (workspace.over_limit ? " is-danger" : wsRatio >= 0.85 ? " is-warn" : "")
                  }
                >
                  {wsPct}%
                </span>
              </div>
              <SegmentedBar
                segments={wsSegments}
                max={Math.max(wsMax, 1)}
                height={4}
                ariaLabel="共享工作区空间分布"
              />
            </>
          ) : (
            <div className="ov-kpi-figure-row">
              <span className="ov-kpi-figure">
                {!workspaceEnabled ? "未开启" : !workspace ? "—" : "目录异常"}
              </span>
            </div>
          )}
        </div>

        <div className="ov-kpi-foot">
          {!workspaceEnabled ? (
            <span className="truncate">文件读写与命令执行已关闭</span>
          ) : !workspace ? (
            <span className="truncate">正在检查目录容量</span>
          ) : !workspace.available ? (
            <span className="ov-kpi-alert truncate">{workspace.reason || "工作区目录不可用"}</span>
          ) : breakdown && wsUsed > 0 ? (
            <Tooltip
              content={`用户 ${formatBytes(breakdown.user_bytes)} · 缓存 ${formatBytes(breakdown.cache_bytes)} · 临时 ${formatBytes(breakdown.temp_bytes)}`}
              side="bottom"
            >
              <span className="ov-ws-legend num">
                <span className="ov-ws-legend-item">
                  <span className="ov-legend-dot tone-accent" aria-hidden="true" />
                  用户 {formatBytes(breakdown.user_bytes)}
                </span>
                <span className="ov-ws-legend-item">
                  <span className="ov-legend-dot tone-purple" aria-hidden="true" />
                  缓存 {formatBytes(breakdown.cache_bytes)}
                </span>
                {breakdown.temp_bytes > 0 && (
                  <span className="ov-ws-legend-item">
                    <span className="ov-legend-dot tone-warning" aria-hidden="true" />
                    临时 {formatBytes(breakdown.temp_bytes)}
                  </span>
                )}
              </span>
            </Tooltip>
          ) : (
            <span className="truncate num">
              {workspace.busy
                ? "正在执行命令"
                : wsUsed === 0
                  ? `工作区为空 · 上限 ${formatBytes(wsMax)}`
                  : `剩余 ${formatBytes(Math.max(0, wsMax - wsUsed))}`}
            </span>
          )}
        </div>
      </a>

      {/* KPI 5：MCP 服务 */}
      <a
        className={
          "ov-kpi" +
          (errorMcp.length > 0 ? " is-danger" : reconnectingMcp.length > 0 ? " is-warning" : "")
        }
        href="/tools/mcp"
        onClick={linkHandler("/tools/mcp")}
      >
        <div className="ov-kpi-head">
          <span className="ov-kpi-label">
            <Plug size={13} aria-hidden="true" />
            MCP 服务
          </span>
          <span className="ov-kpi-head-right">
            {!mcpEntries.length ? (
              <Badge tone="neutral">未配置</Badge>
            ) : !enabledMcp.length ? (
              <Badge tone="neutral">已停用</Badge>
            ) : errorMcp.length > 0 ? (
              <Badge tone="danger">{errorMcp.length} 异常</Badge>
            ) : reconnectingMcp.length > 0 ? (
              <Badge tone="warning">{reconnectingMcp.length} 重连</Badge>
            ) : (
              <Badge tone="success">正常</Badge>
            )}
            <ChevronRight size={13} className="ov-kpi-arrow" aria-hidden="true" />
          </span>
        </div>

        <div className="ov-kpi-main">
          <div className="ov-kpi-figure-row">
            <span className="ov-kpi-figure num">
              {!mcpEntries.length ? (
                "未配置"
              ) : enabledMcp.length ? (
                <>
                  {connectedMcp.length}
                  <span className="ov-kpi-denom">/ {enabledMcp.length} 已连</span>
                </>
              ) : (
                <>
                  0
                  <span className="ov-kpi-denom">/ {mcpEntries.length} 启用</span>
                </>
              )}
            </span>
            {totalMcpTools > 0 && (
              <span className="ov-kpi-pct num">{totalMcpTools} 工具</span>
            )}
          </div>

          {mcpEntries.length > 0 &&
            (mcpEntries.length <= 6 ? (
              <div className="ov-mcp-pills" aria-label="MCP 服务状态">
                {mcpEntries.map(({ name, status, visual }) => {
                  const toolCount = status?.tools;
                  const tip = (
                    <span className="ov-mcp-tooltip">
                      <span className="ov-mcp-tooltip-head">
                        <span>{name}</span>
                        <span>·</span>
                        <span>{visual.label}</span>
                      </span>
                      {typeof toolCount === "number" && (
                        <span className="ov-mcp-tooltip-sub num">
                          {toolCount} 个工具
                          {status?.deferred_tools ? `（${status.deferred_tools} 懒加载）` : ""}
                        </span>
                      )}
                      {status?.message && visual.tone !== "success" && (
                        <span className="ov-mcp-tooltip-sub">{status.message}</span>
                      )}
                    </span>
                  );
                  return (
                    <Tooltip key={name} content={tip} side="top">
                      <span className={"ov-mcp-pill tone-" + visual.tone}>
                        <span className={"ov-mcp-dot tone-" + visual.tone} aria-hidden="true" />
                        <span className="ov-mcp-pill-name">{name}</span>
                      </span>
                    </Tooltip>
                  );
                })}
              </div>
            ) : (
              <div className="ov-mcp-matrix" aria-label="MCP 服务状态点阵">
                {mcpEntries.map(({ name, status, visual }) => {
                  const toolCount = status?.tools;
                  const tip = (
                    <span className="ov-mcp-tooltip">
                      <span className="ov-mcp-tooltip-head">
                        <span>{name}</span>
                        <span>·</span>
                        <span>{visual.label}</span>
                      </span>
                      {typeof toolCount === "number" && (
                        <span className="ov-mcp-tooltip-sub num">
                          {toolCount} 个工具
                          {status?.deferred_tools ? `（${status.deferred_tools} 懒加载）` : ""}
                        </span>
                      )}
                    </span>
                  );
                  return (
                    <Tooltip key={name} content={tip} side="top">
                      <span
                        className={"ov-mcp-cell tone-" + visual.tone}
                        aria-label={`${name}：${visual.label}`}
                      />
                    </Tooltip>
                  );
                })}
              </div>
            ))}
        </div>

        <div className="ov-kpi-foot">
          {!mcpEntries.length ? (
            <>
              <span className="truncate">可在工具页扩展外部能力</span>
              <span className="ov-kpi-cta">去添加</span>
            </>
          ) : (
            <span className="truncate num">
              {enabledMcp.length < mcpEntries.length
                ? `${mcpEntries.length - enabledMcp.length} 个已停用 · 悬停看详情`
                : "悬停查看各服务工具数"}
            </span>
          )}
        </div>
      </a>
    </section>
  );
}

/* ---------- 升级版双段堆叠 ContextMeter ---------- */

function ContextMeter({
  context,
  showSource = false,
  compact = false,
}: {
  context: TurnContext;
  showSource?: boolean;
  compact?: boolean;
}) {
  const max = context.max_tokens ?? 0;
  const used = context.input_tokens ?? 0;
  if (max <= 0) return null;

  const convTokens = context.conversation_tokens;
  const toolsTokens = context.tools_tokens;
  const triggerTokens = context.trigger_tokens ?? 0;
  const hasBreakdown = convTokens !== undefined || toolsTokens !== undefined;
  const convDisplay = hasBreakdown
    ? (convTokens ?? Math.max(0, used - (toolsTokens ?? 0)))
    : used;
  const toolsDisplay = toolsTokens ?? 0;
  const otherDisplay = hasBreakdown ? Math.max(0, used - convDisplay - toolsDisplay) : 0;

  const pct = Math.min(100, Math.round((used / max) * 100));
  const warn = triggerTokens > 0 ? used >= triggerTokens : used / max >= 0.8;
  const cache = cacheHitStats(context);
  const sourceLabel =
    showSource && context.usage_source
      ? (usageSources[context.usage_source] ?? context.usage_source)
      : "";

  const segments: SegmentedBarSegment[] = [];
  if (convDisplay > 0) {
    segments.push({
      key: "conversation",
      label: "对话上下文",
      value: convDisplay,
      tone: warn ? "warning" : "accent",
      striped: cache.cachedTokens > 0,
      detail:
        cache.cachedTokens > 0
          ? `${formatCompactTokens(convDisplay)}（缓存 ${formatCompactTokens(cache.cachedTokens)}）`
          : formatCompactTokens(convDisplay),
    });
  }
  if (toolsDisplay > 0) {
    segments.push({
      key: "tools",
      label: "工具定义",
      value: toolsDisplay,
      tone: "info",
      detail: formatCompactTokens(toolsDisplay),
    });
  }
  if (otherDisplay > 0) {
    segments.push({
      key: "other",
      label: "其他",
      value: otherDisplay,
      tone: "purple",
      detail: formatCompactTokens(otherDisplay),
    });
  }

  return (
    <div className="ov-ctx">
      <SegmentedBar
        segments={segments}
        max={max}
        marker={triggerTokens > 0 ? triggerTokens : undefined}
        markerLabel={
          triggerTokens > 0 ? `自动压缩线：${formatCompactTokens(triggerTokens)}` : undefined
        }
        height={compact ? 5 : 6}
        ariaLabel="上下文用量"
      />
      <div className="ov-ctx-line">
        <span className={"ov-ctx-reading num" + (warn ? " is-warn" : "")}>
          {formatCompactTokens(used)} / {formatCompactTokens(max)} · {pct}%
        </span>
        <span className="ov-ctx-extras">
          {cache.ratio !== null && (
            <span className="ov-ctx-cache num">缓存 {cache.ratio}%</span>
          )}
          {!compact && context.epoch && context.epoch > 1 && (
            <span className="ov-ctx-tag num" title={`第 ${context.epoch} 轮压缩周期`}>
              E{context.epoch}
            </span>
          )}
          {sourceLabel && (
            <span
              className="ov-ctx-tag"
              title={context.usage_source === "api_calibrated" ? "接口返回的精确用量" : "本地估算值"}
            >
              {sourceLabel}
            </span>
          )}
        </span>
      </div>
    </div>
  );
}

/* ---------- 左侧主宽列：正在运行 ---------- */

function ActiveTurnsCard({ turns, nowMs }: { turns: Turn[]; nowMs: number }) {
  const groups = useGroupNames();
  return (
    <section className="card">
      <header className="card-header ov-card-header">
        <div className="ov-card-title-group grow">
          <h2>正在运行</h2>
          <HelpTip text="当前正在推理或执行工具的会话，停止后会保留上下文与后台子代理。" />
        </div>
        <div className="ov-card-right">
          {turns.length > 0 ? (
            <MetricChip dot="busy" tone="accent" value={`${turns.length} 进行中`} />
          ) : (
            <Badge tone="neutral">空闲</Badge>
          )}
        </div>
      </header>

      {turns.length > 0 ? (
        <ul className="turns">
          {turns.map((turn) => {
            const state = turnState(turn.state);
            const context = turn.context;
            const route = sessionRoute(turn.scope_key);
            const scope = parseScopeKey(turn.scope_key);
            const title = scopeLabel(turn.scope_key, groups);
            return (
              <li className="ov-turn-row" key={turn.scope_key}>
                <QQAvatar
                  kind={scope?.kind === "private" ? "user" : "group"}
                  id={scope?.peer ?? ""}
                  name={title}
                  size="md"
                />
                <div className="turn-main">
                  <div className="turn-title">
                    <a className="ov-row-link" href={route} onClick={linkHandler(route)}>
                      {title}
                    </a>
                    <Badge tone={state.tone}>{state.text}</Badge>
                  </div>
                  <div className="turn-meta muted num">
                    {formatRelative(turn.started_at, nowMs, { compact: true })}
                    {turn.rounds !== undefined ? ` · ${turn.rounds} 次请求` : ""}
                    {context?.compactions ? ` · 压缩 ${context.compactions}` : ""}
                  </div>
                </div>
                {context?.max_tokens ? <ContextMeter context={context} showSource /> : <span />}
                <Button
                  size="sm"
                  variant="ghost"
                  icon={CircleStop}
                  onClick={() => void stopTurn(turn.scope_key)}
                >
                  停止
                </Button>
              </li>
            );
          })}
        </ul>
      ) : (
        <div className="ov-empty-inline">
          <Sparkles size={15} aria-hidden="true" />
          <span>当前空闲</span>
        </div>
      )}
    </section>
  );
}

/* ---------- 左侧主宽列：模型路由健康 ---------- */

const COOLDOWN_BUCKETS = [30, 60, 180, 300, 600, 1800, 3600, 10800, 21600, 43200, 86400];

function cooldownBarCeiling(remaining: number, peak: number): number {
  if (peak > remaining + 1) return peak;
  for (const bucket of COOLDOWN_BUCKETS) {
    if (bucket >= remaining) return bucket;
  }
  return Math.max(remaining, 1);
}

function ConcurrencyGauge({ ep }: { ep: ProviderEndpointHealth }) {
  const unlimited = ep.limit <= 0;
  const max = unlimited ? Math.max(ep.active, 1) : Math.max(ep.limit, ep.active + ep.queued, 1);
  const full = !unlimited && ep.active >= ep.limit;
  const segments: SegmentedBarSegment[] = [];
  if (ep.active > 0) {
    segments.push({
      key: "active",
      label: "在途并发",
      value: ep.active,
      tone: full ? "warning" : "accent",
      detail: unlimited ? `${ep.active} 个请求` : `${ep.active} / ${ep.limit}`,
    });
  }
  if (ep.queued > 0) {
    segments.push({
      key: "queued",
      label: "排队等待",
      value: ep.queued,
      tone: "warning",
      striped: true,
      detail: `${ep.queued} 个请求排队`,
    });
  }
  return (
    <div className="ov-gauge">
      <div className="ov-gauge-head">
        <span className="ov-gauge-left num">
          <span>并发</span>
          <span>
            {ep.active}/{unlimited ? "∞" : ep.limit}
          </span>
          {ep.queued > 0 && <span className="ov-queue-pill num">+{ep.queued} 排队</span>}
        </span>
      </div>
      <SegmentedBar segments={segments} max={max} height={5} ariaLabel="路由并发槽位" />
    </div>
  );
}

function CooldownGauge({
  remaining,
  ceiling,
  resetAt,
  isOpen,
  nowSec,
}: {
  remaining: number;
  ceiling: number;
  resetAt: number | null;
  isOpen: boolean;
  nowSec: number;
}) {
  const tone: SegmentedBarTone = isOpen ? "danger" : "warning";
  return (
    <div className="ov-gauge">
      <div className="ov-gauge-head">
        <span className={"ov-gauge-left num " + (isOpen ? "is-danger" : "is-warning")}>
          冷却 {formatCompactSeconds(remaining)}
        </span>
        {resetAt && resetAt > nowSec && (
          <span className="ov-gauge-right num">恢复 {formatDateTimeShort(resetAt, nowSec * 1000)}</span>
        )}
      </div>
      <SegmentedBar
        segments={[
          {
            key: "cooldown",
            label: isOpen ? "熔断冷却剩余" : "限流短冷却剩余",
            value: remaining,
            tone,
            detail: formatCompactSeconds(remaining),
          },
        ]}
        max={Math.max(ceiling, remaining, 1)}
        height={5}
        ariaLabel="冷却倒计时"
      />
    </div>
  );
}

function ProviderHealthCard({
  health,
  elapsedSinceFetch,
  nowMs,
}: {
  health?: ProvidersHealth;
  elapsedSinceFetch: number;
  nowMs: number;
}) {
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const peakMapRef = useRef<Map<string, number>>(new Map());

  const models = health?.models ?? [];
  const coveredEndpoints = useMemo(() => new Set(models.map((item) => item.endpoint)), [models]);
  const extraEndpoints = useMemo(
    () =>
      Object.entries(health?.endpoints ?? {}).filter(
        ([endpoint, ep]) =>
          !coveredEndpoints.has(endpoint) &&
          (ep.active > 0 || ep.queued > 0 || ep.cooldown_remaining > 0),
      ),
    [health?.endpoints, coveredEndpoints],
  );

  // 记录观测到的冷却峰值，用于冷却倒计时条比例计算。
  const peakMap = peakMapRef.current;
  for (const item of models) {
    const key = [item.provider, item.endpoint, item.protocol ?? "", item.model].join("::");
    if (item.cooldown_remaining > 0) {
      peakMap.set(key, Math.max(peakMap.get(key) ?? 0, item.cooldown_remaining));
    } else {
      peakMap.delete(key);
    }
  }
  for (const [endpoint, ep] of extraEndpoints) {
    const key = "ep::" + endpoint;
    if (ep.cooldown_remaining > 0) {
      peakMap.set(key, Math.max(peakMap.get(key) ?? 0, ep.cooldown_remaining));
    } else {
      peakMap.delete(key);
    }
  }

  if (!models.length && !extraEndpoints.length) return null;

  const nowSec = nowMs / 1000;
  const openCount = models.filter((item) => item.state === "open").length;
  const coolingCount =
    models.filter((item) => item.state === "closed" && item.cooldown_remaining > 0).length +
    extraEndpoints.filter(([, ep]) => ep.cooldown_remaining > 0).length;
  const abnormalCount =
    models.filter(
      (item) =>
        item.state !== "closed" || item.cooldown_remaining > 0 || item.consecutive_failures > 0,
    ).length + extraEndpoints.filter(([, ep]) => ep.cooldown_remaining > 0).length;
  const totalActive = Object.values(health?.endpoints ?? {}).reduce((sum, ep) => sum + ep.active, 0);

  const clearAll = async () => {
    setBusyKey("__all__");
    try {
      await resetProviderHealth({ all: true });
    } finally {
      setBusyKey(null);
    }
  };
  const clearOne = async (rowKey: string, item: ModelCircuitHealth) => {
    setBusyKey(rowKey);
    try {
      await resetProviderHealth({
        provider: item.provider,
        endpoint: item.endpoint,
        protocol: item.protocol ?? "",
        model: item.model,
      });
    } finally {
      setBusyKey(null);
    }
  };
  const clearEndpoint = async (endpoint: string) => {
    const rowKey = "ep::" + endpoint;
    setBusyKey(rowKey);
    try {
      await resetProviderHealth({ endpoint });
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <section className="card">
      <header className="card-header ov-card-header">
        <div className="ov-card-title-group grow">
          <h2>模型路由健康</h2>
          <HelpTip text="按路由追踪并发槽位与限流冷却，异常时自动切回落链，可随时手动重置。" />
        </div>
        <div className="ov-card-right">
          {openCount > 0 && <Badge tone="danger">{openCount} 熔断</Badge>}
          {coolingCount > 0 && <Badge tone="warning">{coolingCount} 冷却</Badge>}
          {totalActive > 0 && <MetricChip dot="busy" tone="accent" label="在途" value={totalActive} />}
          {openCount === 0 && coolingCount === 0 && <Badge tone="success">健康</Badge>}
          {abnormalCount > 0 && (
            <Button
              size="sm"
              variant="ghost"
              icon={RotateCcw}
              loading={busyKey === "__all__"}
              disabled={busyKey !== null}
              onClick={() => void clearAll()}
            >
              全部重置
            </Button>
          )}
        </div>
      </header>

      <ul className="turns">
        {models.map((item) => {
          const rowKey = [item.provider, item.endpoint, item.protocol ?? "", item.model].join("::");
          const effectiveCooldown =
            item.cooldown_remaining > 0
              ? Math.max(0, item.cooldown_remaining - elapsedSinceFetch)
              : 0;
          const abnormal =
            item.state !== "closed" || effectiveCooldown > 0 || item.consecutive_failures > 0;
          const isOpen = item.state === "open";
          const ep = health?.endpoints[item.endpoint];
          const badgeTone: Tone = isOpen
            ? "danger"
            : effectiveCooldown > 0
              ? "warning"
              : "success";
          const badgeText = isOpen ? "熔断" : effectiveCooldown > 0 ? "冷却" : "正常";
          const dotClass = isOpen
            ? "is-danger"
            : effectiveCooldown > 0
              ? "is-warning"
              : ep && ep.active > 0
                ? "is-busy has-pulse"
                : "is-online";
          const reasonLabel = circuitReason(item.reason);
          const peak = peakMap.get(rowKey) ?? item.cooldown_remaining;
          const ceiling = cooldownBarCeiling(effectiveCooldown, peak);

          return (
            <li className="ov-health-row" key={rowKey}>
              <div className="ov-health-id">
                <span className="ov-health-dot-wrap">
                  <span className={"ov-breath-dot " + dotClass} aria-hidden="true" />
                </span>
                <div className="ov-health-text">
                  <div className="ov-health-title">
                    <span className="ov-health-model mono" title={item.model || "*"}>
                      {item.model || "*"}
                    </span>
                    {item.provider && (
                      <a
                        className="ov-provider-link"
                        href={"/providers/" + encodeURIComponent(item.provider)}
                        onClick={linkHandler("/providers/" + encodeURIComponent(item.provider))}
                      >
                        {item.provider}
                      </a>
                    )}
                    <Badge tone={badgeTone}>{badgeText}</Badge>
                    {item.consecutive_failures > 0 && (
                      <span
                        className="ov-fail-pill num"
                        title={`连续失败 ${item.consecutive_failures} 次`}
                      >
                        ×{item.consecutive_failures} 失败
                      </span>
                    )}
                  </div>
                  <div className="ov-health-sub">
                    {reasonLabel && <span>{reasonLabel}</span>}
                    <span className="ov-health-endpoint mono" title={item.endpoint}>
                      {item.endpoint}
                    </span>
                  </div>
                </div>
              </div>

              <div className="ov-health-gauges">
                {ep && <ConcurrencyGauge ep={ep} />}
                {effectiveCooldown > 0 && (
                  <CooldownGauge
                    remaining={effectiveCooldown}
                    ceiling={ceiling}
                    resetAt={item.reset_at}
                    isOpen={isOpen}
                    nowSec={nowSec}
                  />
                )}
              </div>

              <div className="ov-health-action">
                {abnormal && (
                  <Button
                    size="sm"
                    variant="ghost"
                    icon={RotateCcw}
                    loading={busyKey === rowKey}
                    disabled={busyKey !== null}
                    onClick={() => void clearOne(rowKey, item)}
                  >
                    重置冷却
                  </Button>
                )}
              </div>
            </li>
          );
        })}

        {extraEndpoints.map(([endpoint, ep]) => {
          const rowKey = "ep::" + endpoint;
          const effectiveCooldown =
            ep.cooldown_remaining > 0 ? Math.max(0, ep.cooldown_remaining - elapsedSinceFetch) : 0;
          const peak = peakMap.get(rowKey) ?? ep.cooldown_remaining;
          const ceiling = cooldownBarCeiling(effectiveCooldown, peak);
          const dotClass =
            effectiveCooldown > 0 ? "is-warning" : ep.active > 0 ? "is-busy has-pulse" : "is-online";

          return (
            <li className="ov-health-row" key={rowKey}>
              <div className="ov-health-id">
                <span className="ov-health-dot-wrap">
                  <span className={"ov-breath-dot " + dotClass} aria-hidden="true" />
                </span>
                <div className="ov-health-text">
                  <div className="ov-health-title">
                    <span className="ov-health-model mono" title={endpoint}>
                      {endpoint}
                    </span>
                    {effectiveCooldown > 0 && <Badge tone="warning">冷却</Badge>}
                  </div>
                </div>
              </div>

              <div className="ov-health-gauges">
                <ConcurrencyGauge ep={ep} />
                {effectiveCooldown > 0 && (
                  <CooldownGauge
                    remaining={effectiveCooldown}
                    ceiling={ceiling}
                    resetAt={null}
                    isOpen={false}
                    nowSec={nowSec}
                  />
                )}
              </div>

              <div className="ov-health-action">
                {effectiveCooldown > 0 && (
                  <Button
                    size="sm"
                    variant="ghost"
                    icon={RotateCcw}
                    loading={busyKey === rowKey}
                    disabled={busyKey !== null}
                    onClick={() => void clearEndpoint(endpoint)}
                  >
                    重置冷却
                  </Button>
                )}
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

/* ---------- 左侧主宽列：最近活动（吸顶筛选栏） ---------- */

type Filter = "all" | "turn" | "tool" | "problem";
const isProblem = (item: Activity) =>
  item.kind === "error" ||
  item.kind === "overload" ||
  ["error", "unknown", "limit", "timeout"].includes(item.status ?? "");

const FIRST_PAGE = 20;
const NEXT_PAGE = 50;
const kindIcons: Record<string, LucideIcon> = {
  turn: MessageSquare,
  tool: Wrench,
  subagent: Bot,
  model: Sparkles,
  compaction: Shrink,
  session: Recycle,
  reset: RotateCcw,
  config: Settings2,
  error: CircleAlert,
  overload: Gauge,
  wake: Bell,
};
const quietStatuses = new Set(["ok", "completed"]);

function ActivityFeed({ activity }: { activity: Activity[] }) {
  const groups = useGroupNames();
  const tools = useResource(toolsResource).data;
  const [filter, setFilter] = useState<Filter>("all");
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState(FIRST_PAGE);

  const titles = useMemo(
    () => new Map((tools?.tools ?? []).map((tool) => [tool.name, tool.title])),
    [tools],
  );
  const ordered = useMemo(() => [...activity].reverse(), [activity]);

  const settled = useMemo(() => {
    const seen = new Set<string>();
    const result = new Set<string>();
    for (const item of ordered) {
      const key = item.scope_key + "\u0000" + item.kind;
      if (item.status === "running" && seen.has(key)) result.add(item.id);
      seen.add(key);
    }
    return result;
  }, [ordered]);

  const counts = useMemo(
    () => ({
      all: ordered.length,
      turn: ordered.filter(
        (item) => item.kind === "turn" || item.kind === "compaction" || item.kind === "subagent",
      ).length,
      tool: ordered.filter((item) => item.kind === "tool").length,
      problem: ordered.filter(isProblem).length,
    }),
    [ordered],
  );

  const text = query.trim().toLowerCase();
  const visible = ordered.filter((item) => {
    if (
      filter === "turn" &&
      item.kind !== "turn" &&
      item.kind !== "compaction" &&
      item.kind !== "subagent"
    ) {
      return false;
    }
    if (filter === "tool" && item.kind !== "tool") return false;
    if (filter === "problem" && !isProblem(item)) return false;
    if (!text) return true;
    const tool = item.tool ? (titles.get(item.tool) ?? item.tool) + " " + item.tool : "";
    return (item.message + " " + tool + " " + scopeLabel(item.scope_key, groups))
      .toLowerCase()
      .includes(text);
  });

  const shown = visible.slice(0, limit);
  const rest = visible.length - shown.length;
  const rows: ReactNode[] = [];
  let lastDay = "";
  for (const item of shown) {
    const day = dayKey(item.time);
    if (day !== lastDay) {
      lastDay = day;
      rows.push(
        <li key={"day:" + day} className="activity-day">
          {formatDay(item.time)}
        </li>,
      );
    }
    const kind = activityKind(item.kind);
    const KindIcon = kindIcons[item.kind] ?? ActivityIcon;
    const status =
      item.status && !quietStatuses.has(item.status) && !settled.has(item.id)
        ? resultStatus(item.status)
        : null;
    const route = parseScopeKey(item.scope_key) ? sessionRoute(item.scope_key) : "";
    const problem = isProblem(item)
      ? " is-problem tone-" + (kind.tone === "danger" || status?.tone === "danger" ? "danger" : "warning")
      : "";
    rows.push(
      <li key={item.id} className={"activity-row" + problem}>
        <time className="activity-time num muted" title={new Date(item.time * 1000).toLocaleString("zh-CN")}>
          {formatClock(item.time)}
        </time>
        <span className={"activity-kind tone-" + kind.tone}>
          <KindIcon size={13} aria-hidden="true" />
          {kind.text}
        </span>
        <div className="activity-line">
          {item.tool && (
            <span className="activity-tool" title={item.tool}>
              {titles.get(item.tool) ?? item.tool}
            </span>
          )}
          <span className="activity-message">{item.message}</span>
        </div>
        {route ? (
          <a className="activity-scope" href={route} onClick={linkHandler(route)}>
            {scopeLabel(item.scope_key, groups)}
          </a>
        ) : (
          <span className="activity-scope">{item.scope_key}</span>
        )}
        <span className="activity-status">{status && <Badge tone={status.tone}>{status.text}</Badge>}</span>
      </li>,
    );
  }

  return (
    <section className="card ov-activity-card">
      <header className="card-header sticky wrap">
        <h2 className="grow">最近活动</h2>
        <div className="ov-activity-controls">
          <Segmented
            size="sm"
            label="活动类型"
            value={filter}
            onChange={(next) => {
              setFilter(next);
              setLimit(FIRST_PAGE);
            }}
            options={[
              { value: "all", label: "全部", count: counts.all },
              { value: "turn", label: "对话", count: counts.turn },
              { value: "tool", label: "工具", count: counts.tool },
              { value: "problem", label: "异常", count: counts.problem },
            ]}
          />
          <SearchInput
            value={query}
            onChange={(next) => {
              setQuery(next);
              setLimit(FIRST_PAGE);
            }}
            placeholder="搜索活动"
            label="搜索最近活动"
          />
        </div>
      </header>
      {visible.length ? (
        <>
          <ol className="activity">{rows}</ol>
          {(rest > 0 || limit > FIRST_PAGE) && (
            <footer className="card-footer">
              <span className="muted small num">
                已显示 {shown.length} / {visible.length} 条
              </span>
              <span className="grow" />
              {limit > FIRST_PAGE && (
                <Button size="sm" variant="ghost" icon={ChevronUp} onClick={() => setLimit(FIRST_PAGE)}>
                  收起
                </Button>
              )}
              {rest > 0 && (
                <Button size="sm" icon={ChevronDown} onClick={() => setLimit((value) => value + NEXT_PAGE)}>
                  再显示 {Math.min(rest, NEXT_PAGE)} 条
                </Button>
              )}
            </footer>
          )}
        </>
      ) : (
        <div className="ov-empty-inline">
          <ActivityIcon size={15} aria-hidden="true" />
          <span>{ordered.length ? "无匹配活动" : "暂无活动记录"}</span>
        </div>
      )}
    </section>
  );
}

/* ---------- 右侧副列：后台子代理 ---------- */

const SUBAGENT_LIMIT = 8;

function ActiveSubagentsCard({
  subagents,
  nowMs,
}: {
  subagents: SubagentSummary[];
  nowMs: number;
}) {
  const groups = useGroupNames();
  const tools = useResource(toolsResource).data;
  const toolTitles = useMemo(
    () => new Map((tools?.tools ?? []).map((tool) => [tool.name, tool.title])),
    [tools],
  );

  const ordered = useMemo(() => {
    const active: SubagentSummary[] = [];
    const rest: SubagentSummary[] = [];
    for (const item of subagents) {
      if (isSubagentActive(item.state)) active.push(item);
      else rest.push(item);
    }
    return [...active, ...rest];
  }, [subagents]);

  const activeCount = ordered.filter((item) => isSubagentActive(item.state)).length;
  const shown = ordered.slice(0, SUBAGENT_LIMIT);
  const hiddenCount = ordered.length - shown.length;

  return (
    <section className="card">
      <header className="card-header ov-card-header">
        <div className="ov-card-title-group grow">
          <h2>后台子代理</h2>
          <HelpTip text="在独立上下文中异步运行，不阻塞主对话；点击可查看轨迹、纠偏或续跑。" />
        </div>
        <div className="ov-card-right">
          {activeCount > 0 ? (
            <MetricChip dot="busy" tone="accent" value={`${activeCount} 活跃`} />
          ) : ordered.length > 0 ? (
            <Badge tone="neutral">{ordered.length} 条</Badge>
          ) : null}
        </div>
      </header>

      {shown.length > 0 ? (
        <>
          <ul className="turns">
            {shown.map((item) => {
              const st = subagentState(item.state);
              const active = isSubagentActive(item.state);
              const executing = isSubagentExecuting(item.state);
              const route = subagentRoute(item.scope_key, item.subagent_id);
              const scopeTitle = scopeLabel(item.scope_key, groups);
              const dotClass = active
                ? item.state === "retrying" ||
                  item.state === "compacting" ||
                  item.state === "waiting_input"
                  ? "is-warning has-pulse"
                  : "is-busy has-pulse"
                : st.tone === "success"
                  ? "is-online"
                  : st.tone === "danger"
                    ? "is-danger"
                    : "is-neutral";
              const stepTone: SegmentedBarTone =
                item.max_steps > 0 && item.step / item.max_steps >= 0.85
                  ? "warning"
                  : active
                    ? "accent"
                    : st.tone === "danger"
                      ? "danger"
                      : st.tone === "success"
                        ? "success"
                        : "muted";
              const stepBarMax = item.max_steps > 0 ? item.max_steps : Math.max(item.step, 1);
              const toolLabel = item.current_tool
                ? (toolTitles.get(item.current_tool) ?? item.current_tool)
                : "";

              return (
                <li className="ov-sub-row" key={item.subagent_id}>
                  <div className="ov-sub-top">
                    <div className="ov-sub-title-wrap">
                      <span className={"ov-breath-dot " + dotClass} aria-hidden="true" />
                      <a
                        className="ov-sub-link"
                        href={route}
                        title={item.title}
                        onClick={linkHandler(route)}
                      >
                        {item.title}
                      </a>
                      {item.depth > 0 && <span className="ov-depth-tag num">L{item.depth}</span>}
                    </div>
                    <div className="ov-sub-right">
                      <Badge tone={st.tone}>{st.text}</Badge>
                      {active ? (
                        <IconButton
                          size="sm"
                          tone="danger"
                          icon={CircleStop}
                          label={`停止子代理 ${item.title}`}
                          onClick={() => void stopSubagent(item.subagent_id, item.title)}
                        />
                      ) : (
                        <ChevronRight size={14} className="turn-arrow" aria-hidden="true" />
                      )}
                    </div>
                  </div>

                  <div className="ov-sub-bottom">
                    <span className="ov-sub-meta num">
                      {scopeTitle}
                      {" · "}
                      {formatDuration(item.elapsed_seconds, { compact: true })}
                      {executing && toolLabel ? ` · ${toolLabel}` : ""}
                      {executing && item.idle_seconds >= 30
                        ? ` · 静默 ${formatDuration(item.idle_seconds, { compact: true })}`
                        : ""}
                      {!active && item.finished_at
                        ? ` · ${formatRelative(item.finished_at, nowMs, { compact: true })}`
                        : ""}
                    </span>
                    <div className="ov-sub-step">
                      <span className="ov-sub-step-label num">
                        {formatSubagentSteps(item.step, item.max_steps)}
                      </span>
                      <SegmentedBar
                        height={4}
                        max={stepBarMax}
                        ariaLabel="子代理执行步数"
                        segments={
                          item.step > 0
                            ? [
                                {
                                  key: "steps",
                                  label: "已执行步数",
                                  value: item.step,
                                  tone: stepTone,
                                  striped: active && item.max_steps === 0,
                                  detail: formatSubagentSteps(item.step, item.max_steps),
                                },
                              ]
                            : []
                        }
                      />
                    </div>
                  </div>
                </li>
              );
            })}
          </ul>
          {hiddenCount > 0 && (
            <a className="ov-card-more" href="/sessions" onClick={linkHandler("/sessions")}>
              <span className="num">还有 {hiddenCount} 条 · 前往实时会话查看</span>
              <ChevronRight size={14} aria-hidden="true" />
            </a>
          )}
        </>
      ) : (
        <div className="ov-empty-inline">
          <Bot size={15} aria-hidden="true" />
          <span>暂无后台子代理</span>
        </div>
      )}
    </section>
  );
}

/* ---------- 右侧副列：定时提醒（第 3 列倒计时进度条 + 触发时刻） ---------- */

function ActiveTimersCard({
  timers,
  elapsedSinceFetch,
}: {
  timers: TimerItem[];
  elapsedSinceFetch: number;
}) {
  const groups = useGroupNames();
  const [cancellingId, setCancellingId] = useState<string | null>(null);

  const cancel = async (timerId: string) => {
    setCancellingId(timerId);
    try {
      await post("/api/timers/cancel", { timer_id: timerId });
      toast("已取消定时提醒", "success");
      void runtimeResource.refresh();
    } catch (error) {
      toast(errorMessage(error), "danger");
    } finally {
      setCancellingId(null);
    }
  };

  return (
    <section className="card">
      <header className="card-header ov-card-header">
        <div className="ov-card-title-group grow">
          <h2>定时提醒</h2>
          <HelpTip text="到期后自动唤醒对应会话；仅驻留内存，进程重启后清空。" />
        </div>
        <div className="ov-card-right">
          {timers.length > 0 && <Badge tone="accent">{timers.length} 等待</Badge>}
        </div>
      </header>

      {timers.length > 0 ? (
        <ul className="turns">
          {timers.map((item) => {
            const scopeKey = item.scope_key ?? "";
            const title = scopeKey ? scopeLabel(scopeKey, groups) : "会话提醒";
            const route = scopeKey ? sessionRoute(scopeKey) : "/sessions";
            const remaining = Math.max(0, item.remaining_seconds - elapsedSinceFetch);
            const delay = item.delay_seconds > 0 ? item.delay_seconds : Math.max(remaining, 1);
            const progress = Math.min(1, Math.max(0, 1 - remaining / delay));
            const elapsed = delay * progress;
            const soon = remaining <= 30;

            return (
              <li className="ov-timer-row" key={item.timer_id}>
                <QQAvatar kind="icon" icon={Clock} name={title} size="sm" tone={soon ? "warning" : "accent"} />
                <div className="ov-timer-main">
                  <a className="ov-timer-link" href={route} title={title} onClick={linkHandler(route)}>
                    {title}
                  </a>
                  <span className="ov-timer-note" title={item.note}>
                    {item.note || `延迟 ${formatDuration(delay, { compact: true })}`}
                  </span>
                </div>

                <div className="ov-timer-progress">
                  <div className="ov-timer-progress-head">
                    <span className={"ov-timer-rem num" + (soon ? " is-soon" : "")}>
                      {formatCompactSeconds(remaining)}
                    </span>
                    <time
                      className="ov-timer-clock num"
                      title={`触发时间：${formatDateTimeShort(item.due_at)}`}
                    >
                      {formatClock(item.due_at)}
                    </time>
                  </div>
                  <SegmentedBar
                    height={5}
                    max={delay}
                    ariaLabel="定时提醒倒计时进度"
                    segments={[
                      {
                        key: "elapsed",
                        label: "等待进度",
                        value: Math.max(elapsed, delay * 0.02),
                        tone: soon ? "warning" : "accent",
                        detail: `${Math.round(progress * 100)}% · ${formatClock(item.due_at)} 触发`,
                      },
                    ]}
                  />
                </div>

                <IconButton
                  size="sm"
                  tone="danger"
                  icon={Trash2}
                  disabled={cancellingId === item.timer_id}
                  label="取消定时提醒"
                  onClick={() => void cancel(item.timer_id)}
                />
              </li>
            );
          })}
        </ul>
      ) : (
        <div className="ov-empty-inline">
          <Clock size={15} aria-hidden="true" />
          <span>暂无定时提醒</span>
        </div>
      )}
    </section>
  );
}

/* ---------- 右侧副列：已保留会话（Top 5） ---------- */

const SESSION_LIMIT = 5;

function RetainedSessionsCard({
  sessions,
  nowMs,
}: {
  sessions: RetainedSession[];
  nowMs: number;
}) {
  const groups = useGroupNames();
  const topSessions = useMemo(
    () =>
      [...sessions]
        .reverse()
        .sort((a, b) => b.updated_at - a.updated_at)
        .slice(0, SESSION_LIMIT),
    [sessions],
  );

  return (
    <section className="card">
      <header className="card-header ov-card-header">
        <div className="ov-card-title-group grow">
          <h2>已保留会话</h2>
          <HelpTip text="再次唤醒会延续当前上下文；达到保留上限时回收最久未活动会话。" />
        </div>
        <div className="ov-card-right">
          {sessions.length > 0 && (
            <span className="ov-card-meta num">
              {sessions.length > SESSION_LIMIT
                ? `最近 ${SESSION_LIMIT} / 共 ${sessions.length} 个`
                : `共 ${sessions.length} 个`}
            </span>
          )}
          <a className="ov-card-link" href="/sessions" onClick={linkHandler("/sessions")}>
            全部会话
            <ChevronRight size={13} aria-hidden="true" />
          </a>
        </div>
      </header>

      {topSessions.length > 0 ? (
        <>
          <ul className="turns">
            {topSessions.map((session) => {
              const state = turnState(session.state);
              const busy = isBusy(session.state);
              const route = sessionRoute(session.scope_key);
              const scope = parseScopeKey(session.scope_key);
              const title = scopeLabel(session.scope_key, groups);
              return (
                <li className="ov-session-row" key={session.session_id}>
                  <QQAvatar
                    kind={scope?.kind === "private" ? "user" : "group"}
                    id={scope?.peer ?? ""}
                    name={title}
                    size="sm"
                  />
                  <div className="ov-session-body">
                    <div className="ov-session-top">
                      <div className="ov-session-title-wrap">
                        <a className="ov-session-link" href={route} title={title} onClick={linkHandler(route)}>
                          {title}
                        </a>
                        {busy && <Badge tone={state.tone}>{state.text}</Badge>}
                        {(session.active_subagents ?? 0) > 0 && (
                          <Badge tone="accent">{session.active_subagents} 子代理</Badge>
                        )}
                        {session.cleared && <Badge tone="neutral">已重置</Badge>}
                      </div>
                      <span className="ov-session-meta num">
                        {session.cleared ? "待重建" : `${session.turns} 轮`}
                        {session.updated_at > 0
                          ? ` · ${formatRelative(session.updated_at, nowMs, { compact: true })}`
                          : ""}
                      </span>
                    </div>
                    {!session.cleared && session.context.max_tokens ? (
                      <ContextMeter context={session.context} compact />
                    ) : null}
                  </div>
                  <ChevronRight size={14} className="turn-arrow" aria-hidden="true" />
                </li>
              );
            })}
          </ul>
          {sessions.length > SESSION_LIMIT && (
            <a className="ov-card-more" href="/sessions" onClick={linkHandler("/sessions")}>
              <span className="num">查看全部 {sessions.length} 个会话</span>
              <ChevronRight size={14} aria-hidden="true" />
            </a>
          )}
        </>
      ) : (
        <div className="ov-empty-inline">
          <MessageSquare size={15} aria-hidden="true" />
          <span>暂无已保留会话</span>
        </div>
      )}
    </section>
  );
}

/* ---------- 总览页主入口（单工作区 Bento 仪表盘） ---------- */

export function OverviewPage() {
  const { draft } = useConfig();
  const runtime = useResource(runtimeResource, 3000);
  const workspaceEnabled = object(draft.workspace).enabled === true;
  const workspace = useResource(workspaceResource, workspaceEnabled ? 15_000 : 0);
  const [refreshing, setRefreshing] = useState(false);

  const data = runtime.data;
  const turns = data?.turns ?? [];
  const subagents = data?.subagents ?? [];
  const timers = data?.timers ?? [];
  const sessions = data?.sessions ?? [];
  const activity = data?.activity ?? [];
  const activeSubagentsCount = subagents.filter((item) => isSubagentActive(item.state)).length;
  const hasCooldown = Boolean(
    data?.providers_health?.models.some((item) => item.cooldown_remaining > 0) ||
      Object.values(data?.providers_health?.endpoints ?? {}).some((ep) => ep.cooldown_remaining > 0),
  );
  const needsLiveTick = turns.length > 0 || activeSubagentsCount > 0 || timers.length > 0 || hasCooldown;
  const nowMs = useLiveNow(needsLiveTick);

  const elapsedSinceFetch =
    runtime.updatedAt > 0 ? Math.max(0, (nowMs - runtime.updatedAt) / 1000) : 0;

  const uptimeSeconds = data ? Math.max(0, nowMs / 1000 - data.started_at) : null;
  const uptimeCompact =
    uptimeSeconds !== null ? formatDuration(uptimeSeconds, { compact: true }) : "—";
  const uptimeTitle = data ? `启动于 ${formatStartStamp(data.started_at)}` : undefined;

  const handleRefresh = async () => {
    setRefreshing(true);
    try {
      await Promise.all([
        runtimeResource.refresh(),
        workspaceEnabled ? workspaceResource.refresh() : Promise.resolve(),
        accountResource.refresh(),
      ]);
    } finally {
      setRefreshing(false);
    }
  };

  const activeWorkText =
    turns.length > 0 && activeSubagentsCount > 0
      ? `${turns.length} 对话 · ${activeSubagentsCount} 子代理`
      : turns.length > 0
        ? `${turns.length} 对话进行中`
        : activeSubagentsCount > 0
          ? `${activeSubagentsCount} 子代理活跃`
          : "";

  return (
    <DetailPane
      wide
      className="ov-page"
      bodyClassName="ov-body"
      header={
        <DetailHeader
          title="概览"
          badges={
            <div className="ov-header-badges">
              <MetricChip
                dot={data ? (activeWorkText ? "busy" : "ok") : "idle"}
                label="运行"
                value={uptimeCompact}
                title={uptimeTitle}
                tone={data ? "neutral" : "muted"}
              />
              {activeWorkText && (
                <MetricChip
                  dot="busy"
                  tone="accent"
                  value={activeWorkText}
                  onClick={() => void navigate("/sessions")}
                />
              )}
            </div>
          }
          actions={
            <>
              <MetricChip
                className="ov-sync-chip"
                tone="muted"
                label="同步"
                value={runtime.updatedAt ? formatClock(runtime.updatedAt / 1000) : "—"}
                title="每 3 秒自动同步运行状态"
              />
              <Button
                size="sm"
                variant="ghost"
                icon={RefreshCw}
                loading={refreshing}
                onClick={() => void handleRefresh()}
              >
                刷新
              </Button>
            </>
          }
        />
      }
    >
      {runtime.error && !data && (
        <Banner
          tone="danger"
          icon={CircleAlert}
          title="无法读取运行状态"
          actions={
            <Button size="sm" onClick={() => void handleRefresh()}>
              重试
            </Button>
          }
        >
          {runtime.error}
        </Banner>
      )}

      {!!data && (data.capacity.rejected_messages > 0 || data.napcat.dropped_events > 0) && (
        <Banner
          tone="warning"
          icon={TriangleAlert}
          title="本次启动以来队列出现过载"
          actions={
            <Button size="sm" onClick={() => void navigate("/settings/runtime")}>
              调整容量
            </Button>
          }
        >
          接入队列已丢弃 {data.napcat.dropped_events} 条事件，运行队列已拒收{" "}
          {data.capacity.rejected_messages} 条唤醒。
        </Banner>
      )}

      <KpiStrip
        runtime={data}
        workspace={workspace.data}
        workspaceEnabled={workspaceEnabled}
      />

      <div className="ov-bento">
        <div className="ov-col-main">
          <ActiveTurnsCard turns={turns} nowMs={nowMs} />
          <ProviderHealthCard
            health={data?.providers_health}
            elapsedSinceFetch={elapsedSinceFetch}
            nowMs={nowMs}
          />
          <ActivityFeed activity={activity} />
        </div>

        <div className="ov-col-side">
          <ActiveSubagentsCard subagents={subagents} nowMs={nowMs} />
          <ActiveTimersCard timers={timers} elapsedSinceFetch={elapsedSinceFetch} />
          <RetainedSessionsCard sessions={sessions} nowMs={nowMs} />
        </div>
      </div>
    </DetailPane>
  );
}
