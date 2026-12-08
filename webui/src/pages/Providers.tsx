import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import {
  Check,
  CircleAlert,
  Copy,
  CopyPlus,
  Eye,
  EyeOff,
  MessagesSquare,
  PlugZap,
  Plus,
  RefreshCw,
  RotateCcw,
  Sparkles,
  Trash2,
} from "lucide-react";
import { Dialog } from "../components/Dialog";
import { ConfigSection } from "../components/form";
import { Menu } from "../components/Menu";
import {
  Badge,
  Button,
  EmptyState,
  IconButton,
  MetricChip,
  Segmented,
  SegmentedBar,
  StatusDot,
} from "../components/primitives";
import type { MetricChipDot, SegmentedBarSegment } from "../components/primitives";
import {
  copyText,
  DetailHeader,
  DetailPane,
  MasterDetail,
  QQAvatar,
  SearchInput,
} from "../components/shell";
import { ApiError, errorMessage, get } from "../lib/api";
import { change, getConfig, save, useConfig } from "../lib/config";
import {
  formatCooldown,
  formatDateTimeShort,
  formatDuration,
  formatNumber,
} from "../lib/format";
import { circuitReason } from "../lib/labels";
import { providerUsage } from "../lib/models";
import type { ProviderUse } from "../lib/models";
import { linkHandler, navigate, useLocation } from "../lib/navigation";
import { runtimeResource, useGroupNames, useResource } from "../lib/resource";
import { resetProviderHealth } from "../lib/sessions";
import { equal, getAt, list, object } from "../lib/types";
import type {
  Json,
  ModelCircuitHealth,
  ObjectValue,
  ProviderEndpointHealth,
  ProvidersHealth,
} from "../lib/types";
import { confirm, prompt, toast, useMediaQuery } from "../lib/ui";
import type { Tone } from "../lib/ui";
import { defaultProvider, providerApiSection, providerRequestSection } from "../schema/fields";
import "../styles/providers-settings.css";

const idPattern = /^[A-Za-z0-9_-]{1,64}$/;
const enc = encodeURIComponent;
const MODEL_PAGE_LIMIT = 80;

type ProviderProtocol = "responses" | "chat_completions";

interface ProviderHealthSummary {
  endpointKey: string;
  endpoint: ProviderEndpointHealth | null;
  models: ModelCircuitHealth[];
  openModels: ModelCircuitHealth[];
  coolingModels: ModelCircuitHealth[];
  abnormalModels: ModelCircuitHealth[];
  cooldownRemaining: number;
  hasUrl: boolean;
  hasKey: boolean;
  hasConcurrency: boolean;
  tone: Tone;
  chipDot: MetricChipDot;
  label: string;
}

interface ProbeState {
  ok: boolean;
  count?: number;
  latencyMs: number;
  error?: string;
}

interface ModelBinding {
  role: "主" | "备" | "子代理";
  tone: Tone;
  model: string;
}

function validateId(existing: Record<string, unknown>) {
  return (value: string) => {
    const trimmed = value.trim();
    if (!idPattern.test(trimmed)) return "只能使用字母、数字、短横线和下划线，最多 64 个字符";
    if (Object.hasOwn(existing, trimmed)) return "已有同名的服务商";
    return "";
  };
}

/** 接口地址的主机名，用作列表副标题。 */
function host(url: Json | undefined) {
  const text = typeof url === "string" ? url.trim() : "";
  try {
    return new URL(text).host;
  } catch {
    return text;
  }
}

/** 与后端 sanitize_endpoint_url 保持一致，用于精确匹配 providers_health.endpoints。 */
function sanitizeEndpointUrl(raw: Json | undefined): string {
  const stripped = (typeof raw === "string" ? raw : "").trim().replace(/\/+$/, "");
  if (!stripped) return "";
  try {
    const parsed = new URL(stripped);
    if (!parsed.protocol || !parsed.host) return stripped.split(/[?#]/, 1)[0];
    const path = parsed.pathname.replace(/\/+$/, "") || "/v1";
    return `${parsed.protocol}//${parsed.host}${path}`;
  } catch {
    return stripped.split(/[?#]/, 1)[0];
  }
}

function hasProviderAuth(provider: ObjectValue): boolean {
  if (typeof provider.api_key === "string" && provider.api_key.trim().length > 0) return true;
  const headers = object(provider.headers);
  return Object.entries(headers).some(
    ([key, val]) =>
      key.toLowerCase() === "authorization" &&
      typeof val === "string" &&
      val.trim().length > 0,
  );
}

function formatCompactCooldown(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return "0s";
  if (seconds < 60) return `${Math.ceil(seconds)}s`;
  return formatDuration(seconds, { compact: true });
}

function summarizeProviderHealth(
  id: string,
  provider: ObjectValue,
  health?: ProvidersHealth,
): ProviderHealthSummary {
  const baseUrl = typeof provider.base_url === "string" ? provider.base_url.trim() : "";
  const hasUrl = baseUrl.length > 0;
  const hasKey = hasProviderAuth(provider);
  const endpointKey = sanitizeEndpointUrl(baseUrl);
  const endpoint = endpointKey ? (health?.endpoints[endpointKey] ?? null) : null;
  const allModels = health?.models ?? [];
  const models = allModels.filter((item) =>
    item.provider ? item.provider === id : Boolean(endpointKey) && item.endpoint === endpointKey,
  );
  const openModels = models.filter((item) => item.state === "open");
  const coolingModels = models.filter(
    (item) => item.state === "closed" && item.cooldown_remaining > 0,
  );
  const abnormalModels = models.filter(
    (item) =>
      item.state !== "closed" || item.cooldown_remaining > 0 || item.consecutive_failures > 0,
  );
  const maxModelCooldown = models.reduce(
    (max, item) => Math.max(max, item.cooldown_remaining),
    0,
  );
  const claimedByOther =
    Boolean(endpointKey) &&
    allModels.some((item) => item.endpoint === endpointKey && item.provider && item.provider !== id);
  const endpointOnlyCooldown =
    endpoint && endpoint.cooldown_remaining > 0 && !claimedByOther
      ? endpoint.cooldown_remaining
      : 0;
  const cooldownRemaining = Math.max(maxModelCooldown, endpointOnlyCooldown);
  const hasConcurrency = Boolean(endpoint && (endpoint.active > 0 || endpoint.queued > 0));

  if (openModels.length > 0) {
    return {
      endpointKey,
      endpoint,
      models,
      openModels,
      coolingModels,
      abnormalModels,
      cooldownRemaining,
      hasUrl,
      hasKey,
      hasConcurrency,
      tone: "danger",
      chipDot: "bad",
      label: "熔断中",
    };
  }
  if (cooldownRemaining > 0) {
    return {
      endpointKey,
      endpoint,
      models,
      openModels,
      coolingModels,
      abnormalModels,
      cooldownRemaining,
      hasUrl,
      hasKey,
      hasConcurrency,
      tone: "warning",
      chipDot: "warn",
      label: "冷却中",
    };
  }
  if (!hasUrl || !hasKey) {
    return {
      endpointKey,
      endpoint,
      models,
      openModels,
      coolingModels,
      abnormalModels,
      cooldownRemaining,
      hasUrl,
      hasKey,
      hasConcurrency,
      tone: "neutral",
      chipDot: "idle",
      label: !hasUrl ? "未配地址" : "未配 Key",
    };
  }
  return {
    endpointKey,
    endpoint,
    models,
    openModels,
    coolingModels,
    abnormalModels,
    cooldownRemaining,
    hasUrl,
    hasKey,
    hasConcurrency,
    tone: "success",
    chipDot: "ok",
    label: "健康",
  };
}

/** 根据模型名称归类快捷前缀筛选桶（>12 个模型时显示）。 */
function detectModelFamily(model: string): string {
  const cleaned = model.trim().toLowerCase().replace(/^models\//, "");
  const slash = cleaned.lastIndexOf("/");
  const slug = slash >= 0 && slash < cleaned.length - 1 ? cleaned.slice(slash + 1) : cleaned;
  if (slug.startsWith("gpt") || slug.startsWith("chatgpt")) return "gpt";
  if (slug.startsWith("claude")) return "claude";
  if (slug.startsWith("gemini")) return "gemini";
  if (slug.startsWith("deepseek")) return "deepseek";
  if (slug.startsWith("qwen") || slug.startsWith("qwq")) return "qwen";
  if (slug.startsWith("grok")) return "grok";
  if (slug.startsWith("llama")) return "llama";
  if (slug.startsWith("mistral") || slug.startsWith("mixtral") || slug.startsWith("codestral"))
    return "mistral";
  if (/^o[1-9]($|-)/.test(slug)) return "o系列";
  if (slug.startsWith("glm")) return "glm";
  if (slug.startsWith("kimi") || slug.startsWith("moonshot")) return "kimi";
  if (slug.startsWith("doubao")) return "doubao";
  if (slug.startsWith("minimax")) return "minimax";
  if (slug.includes("embedding") || slug.startsWith("bge-")) return "embedding";
  if (slash > 0) {
    const vendor = cleaned.slice(0, slash).split("-")[0];
    if (vendor.length >= 2) return vendor;
  }
  const token = slug.split(/[-_.:]/, 1)[0] ?? "";
  return token.length >= 2 ? token : "";
}

const preferredFamilyOrder = [
  "gpt",
  "claude",
  "gemini",
  "deepseek",
  "qwen",
  "grok",
  "o系列",
  "llama",
  "mistral",
  "glm",
  "kimi",
];

function buildFamilyFilters(models: string[]): {
  buckets: { key: string; label: string; count: number }[];
  familyOf: Map<string, string>;
} {
  const rawCounts = new Map<string, number>();
  const rawFamily = new Map<string, string>();
  for (const model of models) {
    const fam = detectModelFamily(model);
    rawFamily.set(model, fam);
    if (fam) rawCounts.set(fam, (rawCounts.get(fam) ?? 0) + 1);
  }
  const topFamilies = [...rawCounts.entries()]
    .filter(([, count]) => count >= 2)
    .sort((a, b) => {
      if (b[1] !== a[1]) return b[1] - a[1];
      const ia = preferredFamilyOrder.indexOf(a[0]);
      const ib = preferredFamilyOrder.indexOf(b[0]);
      if (ia !== -1 || ib !== -1) {
        return (ia === -1 ? 999 : ia) - (ib === -1 ? 999 : ib);
      }
      return a[0].localeCompare(b[0]);
    })
    .slice(0, 6)
    .map(([key]) => key);

  const allowed = new Set(topFamilies);
  const familyOf = new Map<string, string>();
  let otherCount = 0;
  for (const model of models) {
    const fam = rawFamily.get(model) ?? "";
    if (allowed.has(fam)) {
      familyOf.set(model, fam);
    } else {
      familyOf.set(model, "__other__");
      otherCount++;
    }
  }

  const buckets: { key: string; label: string; count: number }[] = [
    { key: "__all__", label: "全部", count: models.length },
    ...topFamilies.map((key) => ({ key, label: key, count: rawCounts.get(key) ?? 0 })),
  ];
  if (topFamilies.length > 0 && otherCount > 0) {
    buckets.push({ key: "__other__", label: "其他", count: otherCount });
  }
  return { buckets, familyOf };
}

/** 从配置草稿提取会话对该服务商的具体模型绑定，兼容 providerUsage 的可选 model 字段。 */
function resolveUsageBindings(
  draft: ObjectValue,
  providerId: string,
  use: ProviderUse,
): ModelBinding[] {
  const conv = getAt(draft, use.base);
  const bindings: ModelBinding[] = [];
  const pushUnique = (role: ModelBinding["role"], tone: Tone, rawName: unknown) => {
    const model = typeof rawName === "string" ? rawName.trim() : "";
    if (bindings.some((item) => item.role === role && item.model === model)) return;
    bindings.push({ role, tone, model });
  };

  if (getAt(conv, ["model", "provider"]) === providerId) {
    pushUnique("主", "accent", getAt(conv, ["model", "name"]));
  }
  for (const entry of list(getAt(conv, ["fallback_models"]))) {
    const item = object(entry);
    if (item.provider === providerId) pushUnique("备", "neutral", item.name);
  }
  if (getAt(conv, ["subagent", "model", "provider"]) === providerId) {
    pushUnique("子代理", "warning", getAt(conv, ["subagent", "model", "name"]));
  }
  for (const entry of list(getAt(conv, ["subagent", "fallback_models"]))) {
    const item = object(entry);
    if (item.provider === providerId) pushUnique("子代理", "warning", item.name);
  }

  if (!bindings.length) {
    const fallbackModel = typeof use.model === "string" ? use.model.trim() : "";
    for (const part of use.parts) {
      if (part === "会话模型") pushUnique("主", "accent", fallbackModel);
      else if (part === "回落模型") pushUnique("备", "neutral", fallbackModel);
      else pushUnique("子代理", "warning", fallbackModel);
    }
  }
  return bindings;
}

/** 新建服务商弹窗：一次收集名称、协议、接口地址与可选 API Key，避免空壳落盘即触发失败探测。 */
function AddProviderDialog({
  open,
  existing,
  onClose,
}: {
  open: boolean;
  existing: Record<string, unknown>;
  onClose: () => void;
}) {
  const [name, setName] = useState("");
  const [protocol, setProtocol] = useState<ProviderProtocol>("responses");
  const [baseUrl, setBaseUrl] = useState("https://api.openai.com/v1");
  const [apiKey, setApiKey] = useState("");
  const [showKey, setShowKey] = useState(false);
  const [submitted, setSubmitted] = useState(false);

  useEffect(() => {
    if (!open) return;
    setName("");
    setProtocol("responses");
    setBaseUrl("https://api.openai.com/v1");
    setApiKey("");
    setShowKey(false);
    setSubmitted(false);
  }, [open]);

  const idError = validateId(existing)(name);
  const urlError = !baseUrl.trim() ? "请填写接口地址" : "";
  const canSubmit = !idError && !urlError;

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    setSubmitted(true);
    if (!canSubmit) return;
    const id = name.trim();
    const next: ObjectValue = {
      ...defaultProvider(),
      protocol,
      base_url: baseUrl.trim(),
      api_key: apiKey.trim(),
    };
    change(["providers", id], next);
    const current = getConfig();
    if (!current.conflict && current.issues.length === 0 && !current.saving) {
      void save();
    }
    onClose();
    void navigate("/providers/" + enc(id));
    toast("已添加服务商 " + id, "success");
  };

  return (
    <Dialog
      open={open}
      title="添加服务商"
      description="一次填写连接信息；服务商名称用于在「群与私聊」中选择模型，创建后不能修改。"
      onClose={onClose}
      size="md"
      footer={
        <>
          <Button onClick={onClose}>取消</Button>
          <Button
            type="submit"
            form="add-provider-form"
            variant="primary"
            disabled={submitted && !canSubmit}
          >
            添加服务商
          </Button>
        </>
      }
    >
      <form id="add-provider-form" className="prov-create-form" onSubmit={handleSubmit}>
        <div className="prov-create-field">
          <label className="prov-create-label" htmlFor="add-provider-id">
            服务商名称
          </label>
          <input
            id="add-provider-id"
            className="input mono"
            value={name}
            placeholder="例如 openai、deepseek 或 openrouter"
            aria-invalid={(submitted || name.length > 0) && !!idError ? true : undefined}
            autoComplete="off"
            spellCheck={false}
            data-autofocus
            onChange={(event) => setName(event.target.value)}
          />
          {(submitted || name.length > 0) && idError && (
            <p className="field-error" role="alert">
              {idError}
            </p>
          )}
        </div>

        <div className="prov-create-field">
          <span className="prov-create-label">接口协议</span>
          <Segmented<ProviderProtocol>
            label="接口协议"
            value={protocol}
            onChange={setProtocol}
            options={[
              { value: "responses", label: "Responses" },
              { value: "chat_completions", label: "Chat Completions" },
            ]}
          />
        </div>

        <div className="prov-create-field">
          <label className="prov-create-label" htmlFor="add-provider-url">
            接口地址
          </label>
          <input
            id="add-provider-url"
            className="input mono"
            value={baseUrl}
            placeholder="https://api.openai.com/v1"
            aria-invalid={submitted && !!urlError ? true : undefined}
            autoComplete="off"
            spellCheck={false}
            onChange={(event) => setBaseUrl(event.target.value)}
          />
          {submitted && urlError ? (
            <p className="field-error" role="alert">
              {urlError}
            </p>
          ) : (
            <p className="field-help">OpenAI 兼容接口根地址；仅填域名时自动补齐 /v1。</p>
          )}
        </div>

        <div className="prov-create-field">
          <label className="prov-create-label" htmlFor="add-provider-key">
            API Key
            <span className="prov-create-optional">（可选）</span>
          </label>
          <div className="input-group">
            <input
              id="add-provider-key"
              className="input mono"
              type={showKey ? "text" : "password"}
              value={apiKey}
              placeholder="sk-..."
              autoComplete="new-password"
              spellCheck={false}
              onChange={(event) => setApiKey(event.target.value)}
            />
            <IconButton
              icon={showKey ? EyeOff : Eye}
              label={showKey ? "隐藏 API Key" : "显示 API Key"}
              onClick={() => setShowKey((prev) => !prev)}
            />
          </div>
          <p className="field-help">
            若目标接口需要鉴权，建议在此一并填写；留空创建不会自动触发模型探测，可稍后补全。
          </p>
        </div>
      </form>
    </Dialog>
  );
}

/** 详情顶部的实时健康条：仅异常或有在途并发时展开，常态融入顶栏不占空间。 */
function ProviderHealthBanner({
  id,
  summary,
}: {
  id: string;
  summary: ProviderHealthSummary;
}) {
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const { endpoint, abnormalModels, openModels, cooldownRemaining, hasConcurrency } = summary;
  const hasAbnormal = abnormalModels.length > 0 || cooldownRemaining > 0;
  if (!hasAbnormal && !hasConcurrency) return null;

  const cardTone: "danger" | "warning" | "accent" =
    openModels.length > 0 ? "danger" : cooldownRemaining > 0 ? "warning" : "accent";

  const resetAll = async () => {
    setBusyKey("__provider__");
    try {
      const hasNamedRoutes = summary.models.some((item) => item.provider === id);
      await resetProviderHealth(
        hasNamedRoutes
          ? { provider: id }
          : summary.endpointKey
            ? { endpoint: summary.endpointKey }
            : { provider: id },
      );
    } finally {
      setBusyKey(null);
    }
  };

  const resetModel = async (rowKey: string, item: ModelCircuitHealth) => {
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

  const concurrencySegments: SegmentedBarSegment[] = [];
  if (endpoint && endpoint.active > 0) {
    concurrencySegments.push({
      key: "active",
      label: "在途请求",
      value: endpoint.active,
      tone:
        endpoint.limit > 0 && endpoint.active >= endpoint.limit ? "warning" : "accent",
      detail: `${endpoint.active} 个执行中`,
    });
  }
  if (endpoint && endpoint.queued > 0) {
    concurrencySegments.push({
      key: "queued",
      label: "排队等待",
      value: endpoint.queued,
      tone: "warning",
      striped: true,
      detail: `${endpoint.queued} 个排队中`,
    });
  }
  const concurrencyMax = endpoint
    ? endpoint.limit > 0
      ? endpoint.limit
      : Math.max(endpoint.active + endpoint.queued, 1)
    : 1;

  return (
    <section className={"prov-health-card tone-" + cardTone} aria-label="实时运行健康">
      <div className="prov-health-head">
        <div className="prov-health-summary">
          <StatusDot tone={cardTone} />
          <span>
            {openModels.length > 0
              ? `${openModels.length} 个模型熔断中`
              : cooldownRemaining > 0
                ? `限流冷却中 · 剩余 ${formatCooldown(cooldownRemaining)}`
                : "端点正在处理请求"}
          </span>
          {hasConcurrency && endpoint && (
            <Badge tone="accent">
              并发 {endpoint.active}/{endpoint.limit > 0 ? endpoint.limit : "∞"}
              {endpoint.queued > 0 ? ` · 排队 ${endpoint.queued}` : ""}
            </Badge>
          )}
        </div>
        {hasAbnormal && (
          <Button
            size="sm"
            variant="secondary"
            icon={RotateCcw}
            loading={busyKey === "__provider__"}
            disabled={busyKey !== null}
            onClick={() => void resetAll()}
          >
            重置冷却
          </Button>
        )}
      </div>

      {hasConcurrency && endpoint && (
        <div className="prov-health-concurrency">
          <span className="tiny secondary num">
            在途并发 {endpoint.active} / {endpoint.limit > 0 ? endpoint.limit : "不限"}
            {endpoint.queued > 0 ? `（排队 ${endpoint.queued}）` : ""}
          </span>
          <div className="prov-health-bar-wrap">
            <SegmentedBar
              segments={concurrencySegments}
              max={concurrencyMax}
              height={6}
              ariaLabel="服务商实时并发占用"
            />
          </div>
        </div>
      )}

      {abnormalModels.length > 0 && (
        <ul className="prov-health-models">
          {abnormalModels.map((item) => {
            const rowKey = [item.provider, item.endpoint, item.protocol ?? "", item.model].join(
              "::",
            );
            const tone: Tone =
              item.state === "open"
                ? "danger"
                : item.cooldown_remaining > 0
                  ? "warning"
                  : "neutral";
            const statusText =
              item.state === "open"
                ? "已熔断"
                : item.cooldown_remaining > 0
                  ? "短冷却"
                  : "有失败记录";
            const reasonText = circuitReason(item.reason);
            return (
              <li className="prov-health-model-row" key={rowKey}>
                <div className="prov-health-model-main">
                  <span className="prov-health-model-name mono">{item.model || "*"}</span>
                  <Badge tone={tone}>{statusText}</Badge>
                  {reasonText && <span className="muted">{reasonText}</span>}
                </div>
                <div className="prov-health-model-meta">
                  {item.cooldown_remaining > 0 && (
                    <span className="num">剩余 {formatCooldown(item.cooldown_remaining)}</span>
                  )}
                  {item.reset_at && item.reset_at > Date.now() / 1000 && (
                    <span className="num">预计恢复 {formatDateTimeShort(item.reset_at)}</span>
                  )}
                  {item.consecutive_failures > 0 && (
                    <span className="num">连续失败 {item.consecutive_failures} 次</span>
                  )}
                  <Button
                    size="sm"
                    variant="ghost"
                    icon={RotateCcw}
                    loading={busyKey === rowKey}
                    disabled={busyKey !== null}
                    onClick={() => void resetModel(rowKey, item)}
                  >
                    重置
                  </Button>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

/** 升级版可用模型目录：即时搜索、前缀快捷筛选胶囊、一键复制模型 ID，告别 200px 死滚动框。 */
function ModelCatalog({
  models,
  loading,
  saving,
  error,
  probe,
  draftReady,
  savedReady,
  exists,
  hasUnsaved,
  onTest,
}: {
  models: string[] | null;
  loading: boolean;
  saving: boolean;
  error: string;
  probe: ProbeState | null;
  draftReady: boolean;
  savedReady: boolean;
  exists: boolean;
  hasUnsaved: boolean;
  onTest: () => void;
}) {
  const [search, setSearch] = useState("");
  const [family, setFamily] = useState("__all__");
  const [expanded, setExpanded] = useState(false);
  const [copiedModel, setCopiedModel] = useState("");
  const copyTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  useEffect(() => () => clearTimeout(copyTimer.current), []);

  const catalog = useMemo(() => buildFamilyFilters(models ?? []), [models]);
  const showFamilies = (models?.length ?? 0) > 12 && catalog.buckets.length > 2;

  useEffect(() => {
    if (family !== "__all__" && !catalog.buckets.some((bucket) => bucket.key === family)) {
      setFamily("__all__");
    }
  }, [family, catalog.buckets]);

  const query = search.trim().toLowerCase();
  const filtered = useMemo(() => {
    if (!models) return [];
    return models.filter((model) => {
      if (family !== "__all__" && catalog.familyOf.get(model) !== family) return false;
      if (query && !model.toLowerCase().includes(query)) return false;
      return true;
    });
  }, [models, family, query, catalog.familyOf]);

  const limit = expanded || query.length > 0 ? filtered.length : MODEL_PAGE_LIMIT;
  const shown = filtered.slice(0, limit);
  const rest = filtered.length - shown.length;

  const handleCopy = async (model: string) => {
    if (await copyText(model)) {
      setCopiedModel(model);
      clearTimeout(copyTimer.current);
      copyTimer.current = setTimeout(() => setCopiedModel(""), 1500);
      toast("已复制模型 ID：" + model, "success");
    } else {
      toast("复制失败，请手动复制模型名称", "danger");
    }
  };

  return (
    <section className="card">
      <header className="card-header wrap">
        <div className="prov-catalog-head-meta grow">
          <h2>可用模型</h2>
          {probe &&
            (probe.ok ? (
              <span className="prov-probe-pill is-ok num">
                <Check size={13} aria-hidden="true" />
                连接正常 · {formatNumber(probe.count ?? 0)} 个模型 · {probe.latencyMs}ms
              </span>
            ) : (
              <span className="prov-probe-pill is-error num">
                <CircleAlert size={13} aria-hidden="true" />
                连接失败 · {probe.latencyMs}ms
              </span>
            ))}
        </div>
        <Button
          size="sm"
          variant="ghost"
          icon={RefreshCw}
          loading={loading}
          disabled={!exists && !hasUnsaved}
          onClick={onTest}
        >
          刷新列表
        </Button>
      </header>
      <div className="card-body stack">
        {error ? (
          <p className="field-status is-error" role="alert">
            {error}
          </p>
        ) : models === null ? (
          loading ? (
            <p className="muted small">正在拉取模型列表…</p>
          ) : !savedReady ? (
            <div className="prov-quiet-state">
              <span>
                {draftReady
                  ? saving
                    ? "正在保存配置，保存后将自动拉取模型列表…"
                    : "配置尚未保存，保存后将自动拉取模型列表，或直接点击「测试连接」。"
                  : "填写地址与密钥后可测试连接并拉取模型；若接口无需密钥，可直接点击顶栏「测试连接」。"}
              </span>
            </div>
          ) : (
            <p className="muted small">点击顶栏「测试连接」拉取可用模型列表。</p>
          )
        ) : models.length ? (
          <>
            <div className="prov-catalog-toolbar">
              <div className="prov-catalog-search">
                <SearchInput
                  value={search}
                  onChange={(next) => {
                    setSearch(next);
                    setExpanded(false);
                  }}
                  placeholder={`筛选 ${formatNumber(models.length)} 个模型…`}
                  label="搜索可用模型"
                  pageSearch={false}
                />
              </div>
              <span className="muted tiny">
                点击模型 ID 即可复制，在「群与私聊」中选用模型
              </span>
            </div>

            {showFamilies && (
              <div className="prov-family-pills" role="group" aria-label="按模型前缀筛选">
                {catalog.buckets.map((bucket) => (
                  <button
                    key={bucket.key}
                    type="button"
                    className={"prov-family-pill" + (family === bucket.key ? " active" : "")}
                    aria-pressed={family === bucket.key}
                    onClick={() => {
                      setFamily(bucket.key);
                      setExpanded(false);
                    }}
                  >
                    <span>{bucket.label}</span>
                    <span className="prov-family-count num">{bucket.count}</span>
                  </button>
                ))}
              </div>
            )}

            {shown.length > 0 ? (
              <>
                <div className="prov-model-grid">
                  {shown.map((model) => {
                    const isCopied = copiedModel === model;
                    return (
                      <button
                        type="button"
                        key={model}
                        className={"prov-model-chip mono" + (isCopied ? " is-copied" : "")}
                        title={`点击复制 ${model}`}
                        onClick={() => void handleCopy(model)}
                      >
                        <span className="prov-model-chip-text">{model}</span>
                        {isCopied ? (
                          <Check size={12} className="prov-model-chip-icon" aria-hidden="true" />
                        ) : (
                          <Copy size={12} className="prov-model-chip-icon" aria-hidden="true" />
                        )}
                      </button>
                    );
                  })}
                </div>
                {(rest > 0 || expanded) && (
                  <div className="prov-catalog-foot">
                    <span className="tiny muted num">
                      已显示 {formatNumber(shown.length)} / {formatNumber(filtered.length)} 个模型
                    </span>
                    {rest > 0 ? (
                      <Button size="sm" variant="ghost" onClick={() => setExpanded(true)}>
                        展开其余 {formatNumber(rest)} 个模型
                      </Button>
                    ) : (
                      <Button size="sm" variant="ghost" onClick={() => setExpanded(false)}>
                        收起列表
                      </Button>
                    )}
                  </div>
                )}
              </>
            ) : (
              <p className="muted small">没有匹配当前筛选条件的模型。</p>
            )}
          </>
        ) : (
          <p className="muted small">
            接口没有返回模型列表；可在「群与私聊」中直接输入模型名称。
          </p>
        )}
      </div>
    </section>
  );
}

function UsageCard({
  id,
  draft,
  uses,
}: {
  id: string;
  draft: ObjectValue;
  uses: ProviderUse[];
}) {
  return (
    <section className="card">
      <header className="card-header">
        <h2 className="grow">使用中的会话</h2>
        <span className="muted small num">{uses.length} 个</span>
      </header>
      {uses.length ? (
        <ul className="prov-usage-list">
          {uses.map((use) => {
            const bindings = resolveUsageBindings(draft, id, use);
            return (
              <li className="prov-usage-row" key={use.base.join(":")}>
                <a
                  href={use.route}
                  className="prov-usage-conv"
                  onClick={linkHandler(use.route)}
                >
                  <MessagesSquare size={15} className="muted" aria-hidden="true" />
                  <span>{use.label}</span>
                </a>
                <div className="prov-usage-bindings">
                  {bindings.map((binding, idx) => (
                    <span
                      className="prov-usage-binding"
                      key={`${binding.role}:${binding.model}:${idx}`}
                    >
                      <Badge tone={binding.tone}>{binding.role}</Badge>
                      <span
                        className="prov-usage-model mono"
                        title={binding.model || "未填写模型名称"}
                      >
                        {binding.model || "未指定模型"}
                      </span>
                    </span>
                  ))}
                </div>
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="card-empty">还没有会话使用这个服务商，可在「群与私聊」中选用模型。</p>
      )}
    </section>
  );
}

function ProviderDetail({ id }: { id: string }) {
  const state = useConfig();
  const groups = useGroupNames();
  const runtime = useResource(runtimeResource, 3000);
  const providers = object(state.draft.providers);
  const base = ["providers", id];
  const raw = getAt(state.draft, base);
  const savedRaw = getAt(state.base, base);
  const exists = savedRaw !== undefined;

  const savedProvider = object(savedRaw);
  const savedUrl = typeof savedProvider.base_url === "string" ? savedProvider.base_url.trim() : "";
  const savedReady = exists && savedUrl.length > 0 && hasProviderAuth(savedProvider);
  const savedKey = JSON.stringify(
    ["protocol", "base_url", "api_key", "proxy", "timeout", "headers"].map((key) =>
      getAt(state.base, ["providers", id, key]),
    ),
  );

  const [models, setModels] = useState<string[] | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [probe, setProbe] = useState<ProbeState | null>(null);
  const ticket = useRef(0);
  const loadedOnce = useRef(false);
  const suppressAutoLoadKey = useRef<string | null>(null);

  const fetchModels = useCallback(
    async (refresh: boolean, announce: boolean) => {
      const current = ++ticket.current;
      setLoading(true);
      const startedAt = performance.now();
      try {
        const result = await get<{ models: string[] }>(
          "/api/providers/" + enc(id) + "/models" + (refresh ? "?refresh=true" : ""),
        );
        if (current !== ticket.current) return;
        const latencyMs = Math.max(1, Math.round(performance.now() - startedAt));
        const unique = [...new Set(result.models)].sort((a, b) => a.localeCompare(b));
        setModels(unique);
        setError("");
        setProbe({ ok: true, count: unique.length, latencyMs });
        if (announce) {
          toast(`连接正常 · ${formatNumber(unique.length)} 个模型 · ${latencyMs}ms`, "success");
        }
      } catch (failure) {
        if (current !== ticket.current) return;
        const latencyMs = Math.max(1, Math.round(performance.now() - startedAt));
        const message =
          failure instanceof ApiError && failure.status === 404
            ? "服务商保存后才能测试连接并读取模型列表"
            : "无法读取模型列表：" + errorMessage(failure);
        setModels(null);
        setError(message);
        setProbe({ ok: false, error: message, latencyMs });
        if (announce) toast(message, "danger");
      } finally {
        if (current === ticket.current) setLoading(false);
      }
    },
    [id],
  );

  useEffect(() => {
    if (suppressAutoLoadKey.current !== null && suppressAutoLoadKey.current === savedKey) {
      suppressAutoLoadKey.current = null;
      loadedOnce.current = true;
      return;
    }
    if (!savedReady) {
      ticket.current++;
      setLoading(false);
      setModels(null);
      setError("");
      setProbe(null);
      loadedOnce.current = false;
      return;
    }
    void fetchModels(loadedOnce.current, false);
    loadedOnce.current = true;
    return () => {
      ticket.current++;
    };
  }, [savedKey, savedReady, fetchModels]);

  if (raw === undefined)
    return (
      <DetailPane
        className="provider-detail"
        header={<DetailHeader back={{ to: "/providers", label: "全部服务商" }} title={id} save />}
      >
        <EmptyState
          icon={CircleAlert}
          title="服务商不存在"
          action={<Button onClick={() => void navigate("/providers")}>返回列表</Button>}
        >
          “{id}”可能已被删除或重命名。
        </EmptyState>
      </DetailPane>
    );

  const provider = object(raw);
  const uses = providerUsage(state.draft, id, groups);
  const health = summarizeProviderHealth(id, provider, runtime.data?.providers_health);
  const protocolLabel =
    provider.protocol === "chat_completions" ? "Chat Completions" : "Responses";
  const hasUnsaved = !exists || !equal(savedRaw, raw);
  const draftReady = health.hasUrl && health.hasKey;

  const handleTestConnection = async () => {
    if (!health.hasUrl) {
      toast("请先填写接口地址", "danger");
      return;
    }
    if (hasUnsaved) {
      if (state.conflict) {
        toast("配置文件存在冲突，请先处理冲突后再测试连接", "danger");
        return;
      }
      if (state.issues.length > 0) {
        toast("当前存在待修正的配置项，请先修正后再测试连接", "danger");
        return;
      }
      if (state.saving) {
        toast("配置正在保存中，请稍候再测试");
        return;
      }
      const nextKey = JSON.stringify(
        ["protocol", "base_url", "api_key", "proxy", "timeout", "headers"].map((key) =>
          getAt(state.draft, ["providers", id, key]),
        ),
      );
      suppressAutoLoadKey.current = nextKey;
      const savedOk = await save();
      if (!savedOk) {
        suppressAutoLoadKey.current = null;
        toast("保存配置失败，未能测试连接", "danger");
        return;
      }
    }
    await fetchModels(true, true);
  };

  const healthChipValue =
    health.openModels.length > 0
      ? `${health.openModels.length} 个熔断`
      : health.cooldownRemaining > 0
        ? `冷却 ${formatCompactCooldown(health.cooldownRemaining)}`
        : health.label;
  const healthChipTone =
    health.tone === "danger"
      ? "danger"
      : health.tone === "warning"
        ? "warning"
        : health.tone === "success"
          ? "success"
          : "muted";

  return (
    <DetailPane
      className="provider-detail"
      stack
      header={
        <DetailHeader
          back={{ to: "/providers", label: "全部服务商" }}
          avatar={<QQAvatar kind="icon" icon={Sparkles} name={id} size="md" tone={health.tone} />}
          title={id}
          save
          badges={
            <>
              <Badge tone="neutral">{protocolLabel}</Badge>
              <MetricChip
                dot={health.chipDot}
                value={healthChipValue}
                tone={healthChipTone}
              />
              {uses.length > 0 && (
                <Badge tone="accent">{uses.length} 个会话在用</Badge>
              )}
            </>
          }
          subtitle={
            <span className="prov-header-sub">
              <span className="mono">{host(provider.base_url) || "未填写接口地址"}</span>
              {health.hasConcurrency && health.endpoint && (
                <span className="num">
                  · 并发 {health.endpoint.active}/
                  {health.endpoint.limit > 0 ? health.endpoint.limit : "∞"}
                </span>
              )}
            </span>
          }
          actions={
            <>
              <Button
                size="sm"
                variant="primary"
                icon={PlugZap}
                loading={loading}
                disabled={state.saving || !health.hasUrl}
                onClick={() => void handleTestConnection()}
              >
                测试连接
              </Button>
              <Menu
                items={[
                  {
                    label: "复制为新服务商",
                    icon: CopyPlus,
                    onSelect: async () => {
                      const next = await prompt({
                        title: "复制服务商",
                        message: "复制当前服务商的全部设置，包括 API Key。",
                        label: "新服务商名称",
                        initial: id + "-copy",
                        confirmLabel: "复制",
                        validate: validateId(providers),
                      });
                      if (!next) return;
                      change(["providers", next.trim()], structuredClone(provider));
                      void navigate("/providers/" + enc(next.trim()));
                    },
                  },
                  {
                    label: "删除",
                    icon: Trash2,
                    danger: true,
                    onSelect: async () => {
                      if (uses.length) {
                        toast(
                          "还有 " +
                            uses.length +
                            " 个会话在用这个服务商，请先在「群与私聊」中改选其他服务商",
                          "danger",
                        );
                        return;
                      }
                      const accepted = await confirm({
                        title: "删除服务商 " + id + "？",
                        message: "服务商的地址、密钥和请求设置会一并删除。",
                        confirmLabel: "删除",
                        danger: true,
                      });
                      if (!accepted) return;
                      change(base, undefined);
                      void navigate("/providers", { replace: true });
                      toast("已删除服务商 " + id);
                    },
                  },
                ]}
              />
            </>
          }
        />
      }
    >
      <ProviderHealthBanner id={id} summary={health} />
      <ConfigSection def={providerApiSection} base={base} />
      <ModelCatalog
        models={models}
        loading={loading}
        saving={state.saving}
        error={error}
        probe={probe}
        draftReady={draftReady}
        savedReady={savedReady}
        exists={exists}
        hasUnsaved={hasUnsaved}
        onTest={() => void handleTestConnection()}
      />
      <UsageCard id={id} draft={state.draft} uses={uses} />
      <ConfigSection def={providerRequestSection} base={base} />
    </DetailPane>
  );
}

export function ProvidersPage({ id }: { id: string }) {
  const state = useConfig();
  const groups = useGroupNames();
  const runtime = useResource(runtimeResource, 3000);
  const location = useLocation();
  const wide = useMediaQuery("(min-width: 768px)");
  const [query, setQuery] = useState("");
  const [addOpen, setAddOpen] = useState(false);

  const providers = object(state.draft.providers);
  const ids = Object.keys(providers);
  const text = query.trim().toLowerCase();
  const visible = ids.filter((name) => {
    if (!text) return true;
    const provider = object(providers[name]);
    const proto = provider.protocol === "chat_completions" ? "chat chat_completions" : "resp responses";
    return (name + " " + host(provider.base_url) + " " + proto).toLowerCase().includes(text);
  });

  // 宽屏下未指定时直接显示第一个服务商。
  const shown = id || (wide ? (ids[0] ?? "") : "");

  useEffect(() => {
    if (new URL(location, window.location.origin).searchParams.get("add") === "1") {
      void navigate("/providers", { replace: true });
      setAddOpen(true);
    }
  }, [location]);

  return (
    <>
      <MasterDetail
        label="服务商"
        hasDetail={!!id}
        list={
          <>
            <div className="md-list-head">
              <div className="md-list-search-row">
                <SearchInput
                  value={query}
                  onChange={setQuery}
                  placeholder="搜索服务商"
                  label="搜索服务商"
                />
                <IconButton
                  icon={Plus}
                  label="添加服务商"
                  className="md-add-btn"
                  onClick={() => setAddOpen(true)}
                />
              </div>
            </div>
            <ul className="md-items prov-list-items">
              {visible.map((name) => {
                const provider = object(providers[name]);
                const count = providerUsage(state.draft, name, groups).length;
                const health = summarizeProviderHealth(
                  name,
                  provider,
                  runtime.data?.providers_health,
                );
                const protoShort = provider.protocol === "chat_completions" ? "CHAT" : "RESP";
                const to = "/providers/" + enc(name);
                const stateClass =
                  health.tone === "danger"
                    ? " is-danger"
                    : health.tone === "warning"
                      ? " is-warning"
                      : "";
                return (
                  <li key={name}>
                    <a
                      href={to}
                      className={
                        "prov-list-item" + (shown === name ? " active" : "") + stateClass
                      }
                      aria-current={shown === name ? "page" : undefined}
                      onClick={linkHandler(to)}
                    >
                      <span className="prov-item-top">
                        <span className="prov-item-identity">
                          <StatusDot tone={health.tone} label={health.label} />
                          <span className="prov-item-name">{name}</span>
                        </span>
                        <span className="prov-item-right">
                          <span
                            className="prov-proto-tag"
                            title={
                              protoShort === "CHAT"
                                ? "Chat Completions 协议"
                                : "Responses 协议"
                            }
                          >
                            {protoShort}
                          </span>
                          {count > 0 && (
                            <span
                              className="prov-use-pill num"
                              title={`${count} 个会话在用`}
                            >
                              <MessagesSquare size={11} aria-hidden="true" />
                              {count}
                            </span>
                          )}
                        </span>
                      </span>
                      <span className="prov-item-bottom">
                        <span className="prov-item-host mono">
                          {host(provider.base_url) || "未填写接口地址"}
                        </span>
                        <span className="prov-state-pills">
                          {health.openModels.length > 0 ? (
                            <span className="prov-state-pill tone-danger num">
                              熔断
                              {health.cooldownRemaining > 0
                                ? " " + formatCompactCooldown(health.cooldownRemaining)
                                : ""}
                            </span>
                          ) : health.cooldownRemaining > 0 ? (
                            <span className="prov-state-pill tone-warning num">
                              冷却 {formatCompactCooldown(health.cooldownRemaining)}
                            </span>
                          ) : !health.hasKey && !health.hasConcurrency ? (
                            <span className="prov-state-pill tone-neutral">未配 Key</span>
                          ) : null}
                          {health.hasConcurrency && health.endpoint && (
                            <span
                              className="prov-state-pill tone-accent num"
                              title={
                                health.endpoint.queued > 0
                                  ? `排队 ${health.endpoint.queued} 个请求`
                                  : "当前在途并发请求"
                              }
                            >
                              {health.endpoint.active}/
                              {health.endpoint.limit > 0 ? health.endpoint.limit : "∞"} 并发
                            </span>
                          )}
                        </span>
                      </span>
                    </a>
                  </li>
                );
              })}
              {!ids.length && (
                <li className="md-empty">
                  <p>还没有服务商。</p>
                  <Button size="sm" icon={Plus} onClick={() => setAddOpen(true)}>
                    添加服务商
                  </Button>
                </li>
              )}
              {ids.length > 0 && !visible.length && (
                <li className="md-empty muted">没有匹配的服务商</li>
              )}
            </ul>
          </>
        }
      >
        {shown ? (
          <ProviderDetail key={shown} id={shown} />
        ) : (
          <DetailPane
            className="provider-detail"
            header={
              <DetailHeader
                title="服务商"
                save
                subtitle="服务商只负责连接；在「群与私聊」中选用模型。"
                actions={
                  <Button icon={Plus} onClick={() => setAddOpen(true)}>
                    添加服务商
                  </Button>
                }
              />
            }
          >
            <EmptyState
              icon={Sparkles}
              title="还没有服务商"
              action={
                <Button variant="primary" icon={Plus} onClick={() => setAddOpen(true)}>
                  添加服务商
                </Button>
              }
            >
              添加一个 OpenAI 兼容接口，再在「群与私聊」中选用模型，Agent 才会回复消息。
            </EmptyState>
          </DetailPane>
        )}
      </MasterDetail>

      <AddProviderDialog
        open={addOpen}
        existing={providers}
        onClose={() => setAddOpen(false)}
      />
    </>
  );
}
