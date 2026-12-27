import { useSyncExternalStore } from "react";
import type {
  AuthStatus,
  Json,
  WorkspaceFilePreview,
  WorkspaceFilesEnvelope,
  WorkspaceFileSort,
  WorkspaceSortOrder,
} from "./types";

export class ApiError extends Error {
  constructor(
    public status: number,
    public payload: Record<string, unknown>,
    message: string,
  ) {
    super(message);
  }
}

export interface AuthGateState {
  checked: boolean;
  protected: boolean;
  locked: boolean;
}

let authGate: AuthGateState = {
  checked: false,
  protected: false,
  locked: false,
};
const authListeners = new Set<() => void>();
function emitAuth(next: Partial<AuthGateState>) {
  authGate = { ...authGate, ...next };
  authListeners.forEach((fn) => fn());
}
export function useAuthGate(): AuthGateState {
  return useSyncExternalStore(
    (cb) => {
      authListeners.add(cb);
      return () => authListeners.delete(cb);
    },
    () => authGate,
  );
}

type Data = Record<string, unknown>;
const record = (value: unknown): value is Data =>
  value !== null && typeof value === "object" && !Array.isArray(value);
const text = (value: unknown) => typeof value === "string";
const arrayOf = (value: unknown, check: (entry: unknown) => boolean) =>
  Array.isArray(value) && value.every(check);

// 只校验页面直接依赖的字段，用于尽早发现前后端版本不一致。
const shapes: [RegExp, (value: Data) => boolean][] = [
  [
    /^\/api\/auth\/status$/,
    (v) => typeof v.protected === "boolean" && typeof v.authenticated === "boolean",
  ],
  [
    /^\/api\/config$/,
    (v) =>
      record(v.config) &&
      text(v.sha) &&
      record(v.meta) &&
      text(v.meta.boot_id) &&
      typeof v.meta.revision === "number" &&
      text(v.meta.config_file) &&
      Array.isArray(v.meta.restart_sections),
  ],
  [/^\/api\/files\/list$/, (v) => arrayOf(v.files, text)],
  [/^\/api\/files$/, (v) => text(v.path) && text(v.content) && text(v.sha)],
  [
    /^\/api\/tools$/,
    (v) =>
      arrayOf(v.categories, (c) => record(c) && text(c.id) && text(c.label)) &&
      arrayOf(
        v.tools,
        (t) =>
          record(t) &&
          text(t.name) &&
          text(t.title) &&
          text(t.description) &&
          text(t.category) &&
          record(t.parameters) &&
          text(t.scope),
      ),
  ],
  [
    /^\/api\/tools\/access$/,
    (v) =>
      record(v.scopes) &&
      Object.values(v.scopes).every((names) => arrayOf(names, text)),
  ],
  [
    /^\/api\/runtime$/,
    (v) =>
      typeof v.started_at === "number" &&
      record(v.napcat) &&
      arrayOf(v.napcat.connected, text) &&
      arrayOf(v.turns, record) &&
      arrayOf(v.sessions, record) &&
      record(v.capacity) &&
      arrayOf(v.activity, record) &&
      record(v.mcp),
  ],
  [
    /^\/api\/sessions\/detail$/,
    (v) =>
      text(v.scope_key) &&
      text(v.session_id) &&
      typeof v.version === "number" &&
      (v.entries === null || arrayOf(v.entries, (entry) => record(entry) && text(entry.kind))),
  ],
  [
    /^\/api\/napcat\/groups$/,
    (v) =>
      typeof v.available === "boolean" &&
      arrayOf(v.groups, (g) => record(g) && text(g.group_id)),
  ],
  [/^\/api\/napcat\/account$/, (v) => text(v.bot_id) && text(v.nickname)],
  [
    /^\/api\/workspace\/status$/,
    (v) =>
      typeof v.available === "boolean" &&
      typeof v.busy === "boolean" &&
      text(v.root) &&
      typeof v.max_bytes === "number" &&
      (v.used_bytes === null || typeof v.used_bytes === "number") &&
      (v.breakdown === undefined ||
        (record(v.breakdown) &&
          typeof v.breakdown.user_bytes === "number" &&
          typeof v.breakdown.cache_bytes === "number" &&
          typeof v.breakdown.temp_bytes === "number")),
  ],
  [
    /^\/api\/workspace\/files$/,
    (v) =>
      text(v.path) &&
      typeof v.total === "number" &&
      (v.next_offset === null || typeof v.next_offset === "number") &&
      (v.hidden_system_count === undefined || typeof v.hidden_system_count === "number") &&
      arrayOf(
        v.files,
        (f) =>
          record(f) &&
          text(f.path) &&
          text(f.name) &&
          typeof f.size === "number" &&
          typeof f.is_dir === "boolean",
      ),
  ],
  [
    /^\/api\/napcat\/coverage$/,
    (v) =>
      text(v.version) &&
      text(v.source_url) &&
      arrayOf(
        v.actions,
        (a) => record(a) && text(a.action) && text(a.status) && text(a.reason),
      ),
  ],
  [/^\/api\/providers\/[^/]+\/models$/, (v) => arrayOf(v.models, text)],
];

function check(url: string, payload: unknown) {
  const path = new URL(url, window.location.origin).pathname;
  const shape = shapes.find(([pattern]) => pattern.test(path));
  if (shape && !(record(payload) && shape[1](payload)))
    throw new ApiError(
      -1,
      {},
      "服务返回的数据与当前页面不匹配。请刷新页面；仍出现时，请确认前后端是同一版本。",
    );
}

export async function request<T>(url: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(url, {
      ...init,
      headers: { "Content-Type": "application/json", ...init?.headers },
    });
  } catch {
    throw new ApiError(0, {}, "无法连接控制台服务，请确认服务正在运行");
  }
  const payload: unknown = await response.json().catch(() => ({}));
  if (!response.ok) {
    const data = record(payload) ? payload : {};
    if (response.status === 401 && data.auth_required === true) {
      emitAuth({ checked: true, protected: true, locked: true });
    }
    const detail =
      typeof data.detail === "string"
        ? data.detail
        : typeof data.message === "string"
          ? data.message
          : "请求失败（HTTP " + response.status + "）";
    throw new ApiError(response.status, data, detail);
  }
  check(url, payload);
  return payload as T;
}

export const get = <T>(url: string) => request<T>(url);
export const post = <T>(url: string, body: Json = {}) =>
  request<T>(url, { method: "POST", body: JSON.stringify(body) });
export const put = <T>(url: string, body: Json) =>
  request<T>(url, { method: "PUT", body: JSON.stringify(body) });
export const del = <T>(url: string) => request<T>(url, { method: "DELETE" });

export interface WorkspaceFilesQuery {
  path?: string;
  offset?: number;
  limit?: number;
  sort?: WorkspaceFileSort;
  order?: WorkspaceSortOrder;
  includeSystem?: boolean;
}

export function fetchWorkspaceFiles(
  query: WorkspaceFilesQuery = {},
): Promise<WorkspaceFilesEnvelope> {
  const params = new URLSearchParams();
  params.set("path", query.path ?? "");
  if (query.offset !== undefined) params.set("offset", String(query.offset));
  if (query.limit !== undefined) params.set("limit", String(query.limit));
  if (query.sort !== undefined) params.set("sort", query.sort);
  if (query.order !== undefined) params.set("order", query.order);
  if (query.includeSystem !== undefined)
    params.set("include_system", String(query.includeSystem));
  return get<WorkspaceFilesEnvelope>("/api/workspace/files?" + params.toString());
}

export function workspaceFileUrl(path: string, download = false): string {
  const params = new URLSearchParams({ path });
  if (download) params.set("download", "true");
  return "/api/workspace/file?" + params.toString();
}

export async function fetchWorkspaceFilePreview(
  path: string,
  signal?: AbortSignal,
): Promise<WorkspaceFilePreview> {
  let response: Response;
  try {
    response = await fetch(workspaceFileUrl(path, false), { signal });
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new ApiError(0, {}, "无法连接控制台服务，请确认服务正在运行");
  }
  if (!response.ok) {
    const payload: unknown = await response.json().catch(() => ({}));
    const data = record(payload) ? payload : {};
    if (response.status === 401 && data.auth_required === true) {
      emitAuth({ checked: true, protected: true, locked: true });
    }
    const detail =
      typeof data.detail === "string"
        ? data.detail
        : typeof data.message === "string"
          ? data.message
          : "请求失败（HTTP " + response.status + "）";
    throw new ApiError(response.status, data, detail);
  }
  const kindHeader = response.headers.get("X-Workspace-Preview-Kind");
  const totalHeader = Number(response.headers.get("X-Workspace-Total-Bytes"));
  const mediaType = response.headers.get("Content-Type") ?? "";
  if (kindHeader === "image" || mediaType.startsWith("image/")) {
    const blob = await response.blob();
    return {
      kind: "image",
      blob,
      totalBytes: Number.isFinite(totalHeader) ? totalHeader : blob.size,
      mediaType: mediaType || blob.type || "image/*",
    };
  }
  const content = await response.text();
  const truncated = response.headers.get("X-Workspace-Truncated") === "true";
  const encodingFallback =
    response.headers.get("X-Workspace-Encoding-Fallback") === "true";
  return {
    kind: "text",
    content,
    totalBytes: Number.isFinite(totalHeader)
      ? totalHeader
      : new TextEncoder().encode(content).byteLength,
    truncated,
    encodingFallback,
    mediaType: mediaType || "text/plain; charset=utf-8",
  };
}

export async function refreshAuthGate(): Promise<AuthGateState> {
  try {
    const status = await get<AuthStatus>("/api/auth/status");
    emitAuth({
      checked: true,
      protected: status.protected,
      locked: status.protected && !status.authenticated,
    });
  } catch {
    emitAuth({ checked: true });
  }
  return authGate;
}

export async function loginConsole(token: string): Promise<void> {
  const res = await post<AuthStatus>("/api/auth/login", { token });
  emitAuth({
    checked: true,
    protected: res.protected,
    locked: false,
  });
}

export async function logoutConsole(): Promise<void> {
  await post<{ authenticated: boolean }>("/api/auth/logout");
  const status = await get<AuthStatus>("/api/auth/status");
  emitAuth({
    checked: true,
    protected: status.protected,
    locked: status.protected && !status.authenticated,
  });
}

export function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}
export function isOffline(error: unknown): boolean {
  return error instanceof ApiError && error.status === 0;
}
