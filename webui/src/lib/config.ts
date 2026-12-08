import { useSyncExternalStore } from "react";
import { ApiError, errorMessage, get, isOffline, put } from "./api";
import { equal, getAt, setAt } from "./types";
import type {
  ConfigEnvelope,
  Issue,
  Json,
  Meta,
  ObjectValue,
  Path,
  SaveRecord,
} from "./types";
import { fieldLabel, validateClient } from "../schema/fields";

/**
 * 配置草稿与自动保存。编辑停止约 0.9 秒后写回；维护最近一次落盘前快照支持撤销；
 * 外部修改时保留本地编辑，由用户在“覆盖 / 丢弃 / 继续编辑”中选择，继续编辑期间暂停自动保存。
 */
export interface ConfigState {
  loaded: boolean;
  loading: boolean;
  draft: ObjectValue;
  base: ObjectValue;
  sha: string;
  meta: Meta;
  saving: boolean;
  error: string;
  issues: Issue[];
  conflict: ConfigEnvelope | null;
  changed: Path[];
  history: SaveRecord[];
  repairPath: string;
  offline: boolean;
  /** 是否存在可撤销的最近一次落盘前快照。 */
  canUndo: boolean;
  /** 最近一次落盘涉及的字段摘要。 */
  undoFields: string[];
}
interface UndoSnapshot {
  config: ObjectValue;
  fields: string[];
  at: number;
}
let state: ConfigState = {
  loaded: false,
  loading: false,
  draft: {},
  base: {},
  sha: "",
  meta: {
    boot_id: "",
    revision: 0,
    config_file: "",
    restart_required: false,
    restart_sections: [],
  },
  saving: false,
  error: "",
  issues: [],
  conflict: null,
  changed: [],
  history: [],
  repairPath: "",
  offline: false,
  canUndo: false,
  undoFields: [],
};
const listeners = new Set<() => void>();
let timer: ReturnType<typeof setTimeout> | undefined;
let lastSavedSnapshot: UndoSnapshot | null = null;
let inFlightSave: Promise<boolean> | null = null;

function clearUndoSnapshot() {
  lastSavedSnapshot = null;
}

function undoPatch(): Pick<ConfigState, "canUndo" | "undoFields"> {
  const available = lastSavedSnapshot !== null && !state.conflict;
  return {
    canUndo: available,
    undoFields: available ? (lastSavedSnapshot?.fields ?? []) : [],
  };
}

function emit(update: Partial<ConfigState>) {
  state = { ...state, ...update };
  listeners.forEach((listener) => listener());
}
function diff(a: Json | undefined, b: Json | undefined, path: Path = []): Path[] {
  if (equal(a, b)) return [];
  if (
    a &&
    b &&
    typeof a === "object" &&
    typeof b === "object" &&
    !Array.isArray(a) &&
    !Array.isArray(b)
  )
    return [...new Set([...Object.keys(a), ...Object.keys(b)])].flatMap((key) =>
      diff(a[key], b[key], [...path, key]),
    );
  return [path];
}
function schedule() {
  clearTimeout(timer);
  if (!state.conflict && state.changed.length && !state.issues.length && !state.offline)
    timer = setTimeout(() => void save(), 900);
}

export function useConfig(): ConfigState {
  return useSyncExternalStore(
    (callback) => {
      listeners.add(callback);
      return () => listeners.delete(callback);
    },
    () => state,
  );
}
export function getConfig(): ConfigState {
  return state;
}

/** 是否可以执行撤销（包含刚落盘的快照或尚未落盘的草稿更改）。 */
export function canUndo(): boolean {
  if (!state.loaded || state.conflict) return false;
  return lastSavedSnapshot !== null || state.changed.length > 0;
}

export async function loadConfig() {
  emit({ loading: true });
  try {
    const data = await get<ConfigEnvelope>("/api/config");
    clearUndoSnapshot();
    emit({
      loaded: true,
      loading: false,
      draft: data.config,
      base: structuredClone(data.config),
      sha: data.sha,
      meta: data.meta,
      changed: [],
      issues: validateClient(data.config),
      conflict: null,
      repairPath: "",
      error: "",
      offline: false,
      canUndo: false,
      undoFields: [],
    });
  } catch (error) {
    const repair = error instanceof ApiError && typeof error.payload.repair_path === "string";
    emit({
      loading: false,
      error: repair ? invalidReason(error) : errorMessage(error),
      offline: isOffline(error),
      repairPath: repair ? String(error.payload.repair_path) : "",
    });
  }
}

export function change(path: Path, value: Json | undefined) {
  changeMany([[path, value]]);
}

/** 一次写入多个字段，合并为一次校验和自动保存。 */
export function changeMany(entries: [Path, Json | undefined][]) {
  let draft = state.draft;
  for (const [path, value] of entries) draft = setAt(draft, path, value);
  emit({
    draft,
    changed: diff(state.base, draft),
    issues: validateClient(draft),
    error: state.conflict ? state.error : "",
  });
  schedule();
}

/** 配置无效（422）时的具体原因，最多列出两条。 */
function invalidReason(error: ApiError): string {
  const issues = serverIssues(error.payload);
  if (!issues.length) return error.message;
  return issues
    .slice(0, 2)
    .map((issue) => (issue.path.length ? issue.path.join(".") + "：" : "") + issue.message)
    .join("；");
}

function serverIssues(payload: Record<string, unknown>): Issue[] {
  const raw = payload.issues;
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((item): item is Record<string, unknown> => !!item && typeof item === "object")
    .map((entry) => ({
      path: Array.isArray(entry.path)
        ? (entry.path.filter(
            (part) => typeof part === "string" || typeof part === "number",
          ) as Path)
        : [],
      message: String(entry.message ?? "配置不符合要求"),
    }));
}

async function saveInternal(options?: {
  isUndo?: boolean;
  undoFields?: string[];
}): Promise<boolean> {
  clearTimeout(timer);
  if (!state.loaded || state.saving || state.conflict) return false;
  const issues = validateClient(state.draft);
  if (issues.length) {
    emit({ issues });
    return false;
  }
  if (!state.changed.length) return true;
  const previousBase = structuredClone(state.base);
  const submitted = structuredClone(state.draft);
  const fields =
    options?.undoFields ??
    [...new Set(state.changed.map((path) => fieldLabel(submitted, path)))];
  emit({ saving: true, error: "", issues: [] });
  const request = (async () => {
    try {
      const data = await put<ConfigEnvelope>("/api/config", {
        config: submitted,
        sha: state.sha,
      });
      if (options?.isUndo) {
        clearUndoSnapshot();
      } else {
        lastSavedSnapshot = { config: previousBase, fields, at: Date.now() };
      }
      // 请求期间若又有新编辑，保留草稿并在下一次自动保存中提交，同时保留跨页校验可见性。
      const draft = equal(submitted, state.draft) ? data.config : state.draft;
      emit({
        saving: false,
        offline: false,
        base: structuredClone(data.config),
        draft,
        sha: data.sha,
        meta: data.meta,
        changed: diff(data.config, draft),
        issues: validateClient(draft),
        ...undoPatch(),
        history: [
          { at: Date.now(), title: options?.isUndo ? "撤销配置" : "配置", fields },
          ...state.history,
        ].slice(0, 20),
      });
      schedule();
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        clearUndoSnapshot();
        try {
          const latest = await get<ConfigEnvelope>("/api/config");
          emit({
            saving: false,
            conflict: latest,
            canUndo: false,
            undoFields: [],
            error: "配置文件已被外部修改，你的编辑仍保留",
          });
        } catch (refresh) {
          emit({
            saving: false,
            canUndo: false,
            undoFields: [],
            error: "读取最新配置失败：" + errorMessage(refresh),
          });
        }
      } else {
        const nextIssues = error instanceof ApiError ? serverIssues(error.payload) : [];
        emit({
          saving: false,
          offline: isOffline(error),
          error: isOffline(error)
            ? "无法连接控制台服务，恢复后会自动保存"
            : nextIssues.length
              ? "服务端拒绝了这次保存，请修正标出的字段"
              : "保存失败：" + errorMessage(error),
          issues: nextIssues.length ? nextIssues : validateClient(state.draft),
        });
      }
      return false;
    }
  })();
  inFlightSave = request;
  try {
    return await request;
  } finally {
    if (inFlightSave === request) inFlightSave = null;
  }
}

export async function save(): Promise<boolean> {
  return saveInternal();
}

/**
 * 放弃尚未保存的本地修改，恢复到上次成功保存（或外部最新）的基线。
 * 与 shell.tsx 的 SaveStatus / GlobalBanners 协同工作。
 */
export function discard(): boolean {
  clearTimeout(timer);
  if (state.conflict) {
    discardConflict();
    return true;
  }
  if (!state.loaded || state.saving) return false;
  if (!state.changed.length && !state.issues.length && !state.error) return false;
  const restored = structuredClone(state.base);
  emit({
    draft: restored,
    changed: [],
    issues: validateClient(restored),
    error: "",
  });
  return true;
}

/**
 * 撤销最近一次变更：
 * - 若当前有尚未落盘的自动保存草稿（例如批量应用/删除群后 900ms 内点击撤销），直接取消定时保存并回退到当前基线；
 * - 若保存正在进行中，等待落盘完成后无缝回滚到落盘前快照；
 * - 若已落盘，则恢复到最近一次落盘前快照并立即保存。
 */
export async function undoLastSave(): Promise<boolean> {
  clearTimeout(timer);
  if (inFlightSave) await inFlightSave;
  if (!state.loaded || state.saving || state.conflict) return false;
  if (state.changed.length > 0) {
    const restored = structuredClone(state.base);
    emit({
      draft: restored,
      changed: [],
      issues: validateClient(restored),
      error: "",
    });
    return true;
  }
  const snap = lastSavedSnapshot;
  if (!snap) return false;
  const restored = structuredClone(snap.config);
  const changed = diff(state.base, restored);
  const issues = validateClient(restored);
  if (issues.length) {
    emit({ draft: restored, changed, issues, error: "" });
    return false;
  }
  if (!changed.length) {
    clearUndoSnapshot();
    emit({ canUndo: false, undoFields: [] });
    return true;
  }
  emit({ draft: restored, changed, issues: [], error: "" });
  return saveInternal({ isUndo: true, undoFields: snap.fields });
}

/**
 * 以最新文件为基础重新应用本地改动的字段后保存：外部修改的其他字段保留，
 * 同一字段以本地内容为准。再次遇到外部修改时仍会提示冲突。
 */
export async function overwriteConflict(): Promise<boolean> {
  if (!state.conflict) return false;
  const latest = await get<ConfigEnvelope>("/api/config");
  let draft = structuredClone(latest.config);
  for (const path of state.changed) draft = setAt(draft, path, getAt(state.draft, path));
  emit({
    sha: latest.sha,
    base: latest.config,
    meta: latest.meta,
    draft,
    changed: diff(latest.config, draft),
    issues: validateClient(draft),
    conflict: null,
    error: "",
  });
  return save();
}

/** 两份配置之间有差异的字段路径。 */
export function changedPaths(a: ObjectValue, b: ObjectValue): Path[] {
  return diff(a, b);
}

export function discardConflict() {
  clearTimeout(timer);
  const latest = state.conflict;
  if (!latest) return;
  clearUndoSnapshot();
  emit({
    draft: latest.config,
    base: structuredClone(latest.config),
    sha: latest.sha,
    meta: latest.meta,
    changed: [],
    issues: validateClient(latest.config),
    conflict: null,
    error: "",
    canUndo: false,
    undoFields: [],
  });
}

export async function pollConfig() {
  if (state.saving || state.loading) return;
  if (!state.loaded) {
    await loadConfig();
    return;
  }
  try {
    const latest = await get<ConfigEnvelope>("/api/config");
    const recovered = state.offline || !!state.repairPath;
    if (recovered) emit({ offline: false, repairPath: "", error: state.conflict ? state.error : "" });
    if (state.conflict) {
      // 冲突期间只跟进最新版本，保证“覆盖”基于真正的当前文件。
      if (latest.sha !== state.conflict.sha) emit({ conflict: latest });
      return;
    }
    if (latest.sha !== state.sha) {
      clearUndoSnapshot();
      if (state.changed.length) {
        clearTimeout(timer);
        emit({
          conflict: latest,
          canUndo: false,
          undoFields: [],
          error: "配置文件已被外部修改，你的编辑仍保留",
        });
      } else
        emit({
          draft: latest.config,
          base: structuredClone(latest.config),
          sha: latest.sha,
          meta: latest.meta,
          issues: validateClient(latest.config),
          canUndo: false,
          undoFields: [],
        });
    } else emit({ meta: latest.meta });
    if (recovered) schedule();
  } catch (error) {
    if (error instanceof ApiError && typeof error.payload.repair_path === "string")
      emit({ error: invalidReason(error), repairPath: error.payload.repair_path });
    else if (isOffline(error)) emit({ offline: true });
  }
}

export function recordSave(title: string, fields: string[]) {
  emit({ history: [{ at: Date.now(), title, fields }, ...state.history].slice(0, 20) });
}
