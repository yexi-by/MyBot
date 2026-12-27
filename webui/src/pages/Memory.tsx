import { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Brain,
  Check,
  CircleAlert,
  FilePlus,
  LoaderCircle,
  MessageSquareText,
  PencilLine,
  Plus,
  RotateCw,
  Tag,
  Trash2,
  TriangleAlert,
  User,
  Users,
} from "lucide-react";
import { Dialog } from "../components/Dialog";
import { ConflictCompare } from "../components/FileEditor";
import {
  Badge,
  Banner,
  Button,
  EmptyState,
  IconButton,
  Segmented,
  Spinner,
} from "../components/primitives";
import {
  DetailHeader,
  DetailPane,
  MasterDetail,
  QQAvatar,
  SearchInput,
} from "../components/shell";
import { ApiError, del, errorMessage, get, put } from "../lib/api";
import { groupTitle } from "../lib/conversations";
import { formatClock, formatNumber } from "../lib/format";
import { linkHandler, navigate } from "../lib/navigation";
import { useGroupNames } from "../lib/resource";
import type {
  MemoryCategory,
  MemoryEntriesEnvelope,
  MemoryEntryDetail,
  MemoryEntrySummary,
  MemoryScopeSummary,
  MemoryScopesEnvelope,
} from "../lib/types";
import { confirm, setActiveSaver, toast, useMediaQuery } from "../lib/ui";

const CodeEditor = lazy(() => import("../components/CodeEditor"));
const MarkdownPreview = lazy(() => import("../components/MarkdownPreview"));

const enc = encodeURIComponent;

type EditorMode = "edit" | "split" | "preview";

const categoryLabels: Record<MemoryCategory, string> = {
  fact: "事实",
  preference: "偏好",
  event: "事件",
  project: "项目",
  person: "人物",
  general: "通用",
};

const categoryOptions: { value: MemoryCategory; label: string }[] = [
  { value: "fact", label: "事实" },
  { value: "preference", label: "偏好" },
  { value: "event", label: "事件" },
  { value: "project", label: "项目" },
  { value: "person", label: "人物" },
  { value: "general", label: "通用" },
];

const editorModesAll: { value: EditorMode; label: string }[] = [
  { value: "edit", label: "编辑" },
  { value: "split", label: "分栏" },
  { value: "preview", label: "预览" },
];
const editorModesNarrow: { value: EditorMode; label: string }[] = [
  { value: "edit", label: "编辑" },
  { value: "preview", label: "预览" },
];

function memoryRoute(kind: "group" | "private", peer: string, id = "") {
  const params = new URLSearchParams({ kind, peer });
  if (id) params.set("id", id);
  return "/memory?" + params.toString();
}

function authorLabel(author: string): string {
  if (author === "main") return "主代理";
  if (author === "operator") return "管理员";
  if (author.startsWith("subagent:")) return "子代理 " + author.slice("subagent:".length);
  return author || "未知";
}

function CreateMemoryDialog({
  open,
  scopeKind,
  peerId,
  onClose,
  onCreated,
}: {
  open: boolean;
  scopeKind: "group" | "private";
  peerId: string;
  onClose: () => void;
  onCreated: (entry: MemoryEntryDetail) => void;
}) {
  const [title, setTitle] = useState("");
  const [category, setCategory] = useState<MemoryCategory>("fact");
  const [tagsText, setTagsText] = useState("");
  const [content, setContent] = useState("");
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (open) {
      setTitle("");
      setCategory("fact");
      setTagsText("");
      setContent("");
      setSubmitting(false);
    }
  }, [open]);

  const submit = async () => {
    if (!title.trim() || !content.trim() || submitting) return;
    setSubmitting(true);
    const tags = tagsText
      .split(/[,，、\s]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    try {
      const created = await put<MemoryEntryDetail>("/api/memory/entry", {
        scope_kind: scopeKind,
        peer_id: peerId,
        title: title.trim(),
        category,
        tags,
        content: content.trim(),
        sha: null,
      });
      toast("已新建记忆「" + created.title + "」", "success");
      onCreated(created);
      onClose();
    } catch (reason) {
      toast("创建记忆失败：" + errorMessage(reason), "danger");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog
      open={open}
      size="md"
      title="新建长期记忆"
      description={`${scopeKind === "group" ? "群聊" : "私聊"} ${peerId}`}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose} disabled={submitting}>
            取消
          </Button>
          <Button
            variant="primary"
            loading={submitting}
            disabled={!title.trim() || !content.trim()}
            onClick={() => void submit()}
          >
            创建
          </Button>
        </>
      }
    >
      <div className="prompt-create-form">
        <label className="prompt-create-field">
          <span className="field-label">标题</span>
          <input
            className="input"
            value={title}
            placeholder="例如：群主偏好与开发约定"
            data-autofocus
            onChange={(e) => setTitle(e.target.value)}
          />
        </label>
        <div className="prompt-create-field">
          <span className="field-label">分类</span>
          <Segmented
            size="sm"
            label="记忆分类"
            value={category}
            options={categoryOptions}
            onChange={setCategory}
          />
        </div>
        <label className="prompt-create-field">
          <span className="field-label">标签（逗号或空格分隔）</span>
          <input
            className="input"
            value={tagsText}
            placeholder="例如：偏好, 部署, 项目"
            onChange={(e) => setTagsText(e.target.value)}
          />
        </label>
        <label className="prompt-create-field">
          <span className="field-label">正文（支持 Markdown）</span>
          <textarea
            className="input textarea-input"
            rows={6}
            value={content}
            placeholder="记录重要事实、偏好、项目上下文或背景结论…"
            onChange={(e) => setContent(e.target.value)}
          />
        </label>
      </div>
    </Dialog>
  );
}

function AddScopeDialog({
  open,
  onClose,
  onConfirm,
}: {
  open: boolean;
  onClose: () => void;
  onConfirm: (kind: "group" | "private", peerId: string) => void;
}) {
  const [kind, setKind] = useState<"group" | "private">("private");
  const [peerId, setPeerId] = useState("");

  useEffect(() => {
    if (open) {
      setKind("private");
      setPeerId("");
    }
  }, [open]);

  const trimmed = peerId.trim();
  const valid = /^[A-Za-z0-9_-]{1,64}$/.test(trimmed);

  const submit = () => {
    if (!valid) return;
    onConfirm(kind, trimmed);
    onClose();
  };

  return (
    <Dialog
      open={open}
      size="sm"
      title="打开指定会话记忆"
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>取消</Button>
          <Button variant="primary" disabled={!valid} onClick={submit}>
            打开
          </Button>
        </>
      }
    >
      <div className="prompt-create-form">
        <div className="prompt-create-field">
          <span className="field-label">会话类型</span>
          <Segmented
            label="会话类型"
            value={kind}
            options={[
              { value: "group", label: "群聊" },
              { value: "private", label: "私聊" },
            ]}
            onChange={setKind}
          />
        </div>
        <label className="prompt-create-field">
          <span className="field-label">{kind === "group" ? "群号" : "用户 QQ 号"}</span>
          <input
            className="input mono"
            value={peerId}
            placeholder={kind === "group" ? "例如 123456789" : "例如 10001"}
            data-autofocus
            onChange={(e) => setPeerId(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && valid) {
                e.preventDefault();
                submit();
              }
            }}
          />
        </label>
      </div>
    </Dialog>
  );
}

function MemoryEditorPane({
  scopeKind,
  peerId,
  entryId,
  onSaved,
  onDeleted,
}: {
  scopeKind: "group" | "private";
  peerId: string;
  entryId: string;
  onSaved: () => void;
  onDeleted: () => void;
}) {
  const [detail, setDetail] = useState<MemoryEntryDetail | null>(null);
  const [rawText, setRawText] = useState("");
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");
  const [savedAt, setSavedAt] = useState(0);
  const [conflict, setConflict] = useState<MemoryEntryDetail | null>(null);
  const [conflictOpen, setConflictOpen] = useState(false);
  const [mode, setMode] = useState<EditorMode>("edit");
  const canSplit = useMediaQuery("(min-width: 960px)");

  const latest = useRef({ detail, rawText, saving, conflict });
  latest.current = { detail, rawText, saving, conflict };

  const loadEntry = useCallback(async () => {
    setLoading(true);
    setLoadError("");
    setSaveError("");
    setConflict(null);
    setConflictOpen(false);
    try {
      const data = await get<MemoryEntryDetail>(
        `/api/memory/entry?scope_kind=${enc(scopeKind)}&peer_id=${enc(peerId)}&id=${enc(entryId)}`,
      );
      setDetail(data);
      setRawText(data.raw);
    } catch (error) {
      setDetail(null);
      setLoadError(
        error instanceof ApiError && error.status === 404
          ? "该记忆不存在或已被删除"
          : errorMessage(error),
      );
    } finally {
      setLoading(false);
    }
  }, [scopeKind, peerId, entryId]);

  useEffect(() => {
    void loadEntry();
  }, [loadEntry]);

  const dirty = detail !== null && rawText !== detail.raw;

  const writeRaw = useCallback(
    async (text: string, expectedSha: string): Promise<boolean> => {
      setSaving(true);
      setSaveError("");
      try {
        const updated = await put<MemoryEntryDetail>("/api/memory/entry", {
          scope_kind: scopeKind,
          peer_id: peerId,
          id: entryId,
          raw: text,
          sha: expectedSha,
        });
        setDetail(updated);
        setRawText(updated.raw);
        setConflict(null);
        setConflictOpen(false);
        setSavedAt(Date.now());
        onSaved();
        return true;
      } catch (error) {
        if (error instanceof ApiError && error.status === 409) {
          try {
            const fresh = await get<MemoryEntryDetail>(
              `/api/memory/entry?scope_kind=${enc(scopeKind)}&peer_id=${enc(peerId)}&id=${enc(entryId)}`,
            );
            setConflict(fresh);
            setConflictOpen(true);
          } catch (inner) {
            setSaveError("检测到外部修改，但读取最新内容失败：" + errorMessage(inner));
          }
        } else {
          setSaveError(errorMessage(error));
        }
        return false;
      } finally {
        setSaving(false);
      }
    },
    [scopeKind, peerId, entryId, onSaved],
  );

  const saveNow = useCallback(async () => {
    const cur = latest.current;
    if (!cur.detail || cur.saving || cur.conflict) return false;
    if (cur.rawText === cur.detail.raw) return true;
    return writeRaw(cur.rawText, cur.detail.sha);
  }, [writeRaw]);

  useEffect(() => {
    setActiveSaver(() => {
      if (latest.current.conflict) {
        setConflictOpen(true);
        return;
      }
      void saveNow().then((ok) => {
        if (ok) toast("已保存记忆", "success");
      });
    });
    return () => setActiveSaver(null);
  }, [saveNow]);

  const handleDelete = async () => {
    if (!detail) return;
    const accepted = await confirm({
      title: `删除记忆「${detail.title}」？`,
      message: "删除后会立即从该会话的 Markdown 记忆目录与检索索引中移除。",
      confirmLabel: "删除记忆",
      danger: true,
    });
    if (!accepted) return;
    try {
      await del(
        `/api/memory/entry?scope_kind=${enc(scopeKind)}&peer_id=${enc(peerId)}&id=${enc(entryId)}`,
      );
      toast("已删除记忆", "success");
      onDeleted();
    } catch (error) {
      toast("删除失败：" + errorMessage(error), "danger");
    }
  };

  if (loading) {
    return (
      <div className="editor-loading">
        <Spinner label="正在读取记忆…" />
      </div>
    );
  }
  if (loadError || !detail) {
    return (
      <EmptyState
        icon={CircleAlert}
        title="无法读取记忆"
        action={<Button onClick={() => void loadEntry()}>重试</Button>}
      >
        {loadError}
      </EmptyState>
    );
  }

  const effectiveMode: EditorMode = !canSplit && mode === "split" ? "edit" : mode;

  return (
    <DetailPane
      className="detail-editor"
      scroll="fill"
      header={
        <DetailHeader
          back={{ to: memoryRoute(scopeKind, peerId), label: "返回列表" }}
          avatar={<QQAvatar kind="icon" icon={Brain} name={detail.title} size="md" />}
          title={detail.title}
          subtitle={
            <div className="memory-meta-bar">
              <span className="mono tiny muted">{detail.id}</span>
              <span className="muted">·</span>
              <span className="tiny muted">维护者：{authorLabel(detail.author)}</span>
              {detail.tags.length > 0 && (
                <span className="chips">
                  {detail.tags.map((tag) => (
                    <span key={tag} className="chip">
                      <Tag size={11} aria-hidden="true" />
                      <span style={{ marginLeft: 4 }}>{tag}</span>
                    </span>
                  ))}
                </span>
              )}
              {detail.source_message_ids.length > 0 && (
                <span className="chips">
                  {detail.source_message_ids.map((mid) => (
                    <span key={mid} className="chip mono" title="来源 QQ 消息 ID">
                      <MessageSquareText size={11} aria-hidden="true" />
                      <span style={{ marginLeft: 4 }}>#{mid}</span>
                    </span>
                  ))}
                </span>
              )}
            </div>
          }
          badges={<Badge tone="accent">{categoryLabels[detail.category]}</Badge>}
          actions={
            <div className="row">
              <Button
                size="sm"
                variant="primary"
                loading={saving}
                disabled={!dirty || Boolean(conflict)}
                onClick={() =>
                  void saveNow().then((ok) => {
                    if (ok) toast("已保存记忆", "success");
                  })
                }
              >
                保存
              </Button>
              <Button
                size="sm"
                variant="danger-ghost"
                icon={Trash2}
                onClick={() => void handleDelete()}
              >
                删除
              </Button>
            </div>
          }
        />
      }
    >
      <div className="file-editor">
        <div className="editor-toolbar">
          <div className="editor-file">
            <span className="editor-meta-stats num">
              {formatNumber(rawText.length)} 字符 · 更新于 {detail.updated_at}
            </span>
          </div>
          <div className="editor-toolbar-right">
            {saving ? (
              <span className="save-status save-neutral">
                <LoaderCircle size={14} className="spin" aria-hidden="true" />
                <span>保存中…</span>
              </span>
            ) : conflict ? (
              <button
                type="button"
                className="save-status save-warning"
                onClick={() => setConflictOpen(true)}
              >
                <TriangleAlert size={14} aria-hidden="true" />
                <span>外部已修改</span>
              </button>
            ) : saveError ? (
              <button
                type="button"
                className="save-status save-danger"
                onClick={() => void saveNow()}
              >
                <RotateCw size={14} aria-hidden="true" />
                <span>保存失败 · 重试</span>
              </button>
            ) : dirty ? (
              <span className="save-status save-dirty">
                <PencilLine size={14} aria-hidden="true" />
                <span>未保存</span>
              </span>
            ) : (
              <span className="save-status save-success">
                <Check size={14} aria-hidden="true" />
                <span>{savedAt ? "已保存 " + formatClock(savedAt / 1000) : "已同步"}</span>
              </span>
            )}
            <Segmented
              size="sm"
              label="编辑器布局"
              value={effectiveMode}
              options={canSplit ? editorModesAll : editorModesNarrow}
              onChange={setMode}
            />
          </div>
        </div>
        {saveError && (
          <Banner tone="danger" icon={CircleAlert} title="保存失败">
            {saveError}
          </Banner>
        )}
        <div className={"editor-body mode-" + effectiveMode}>
          <div
            className={
              "editor-pane editor-pane-code" +
              (effectiveMode === "preview" ? " is-hidden" : "")
            }
          >
            <Suspense fallback={<Spinner label="正在加载编辑器" />}>
              <CodeEditor
                key={`${scopeKind}:${peerId}:${entryId}`}
                value={rawText}
                onChange={setRawText}
                markdownMode
                label={detail.title + " 记忆内容"}
                visible={effectiveMode !== "preview"}
              />
            </Suspense>
          </div>
          {effectiveMode !== "edit" && (
            <div className="editor-pane editor-pane-preview">
              <Suspense fallback={<Spinner label="正在加载预览" />}>
                <MarkdownPreview content={rawText} />
              </Suspense>
            </div>
          )}
        </div>
      </div>

      <Dialog
        open={conflictOpen && Boolean(conflict)}
        size="lg"
        title="记忆已被外部修改"
        description="模型或其他端刚更新了该条记忆，请对照两侧内容后决定保留哪一份。"
        onClose={() => setConflictOpen(false)}
        footer={
          <>
            <Button onClick={() => setConflictOpen(false)}>继续编辑</Button>
            <Button
              variant="danger-ghost"
              onClick={() => {
                if (!conflict) return;
                setDetail(conflict);
                setRawText(conflict.raw);
                setConflict(null);
                setConflictOpen(false);
                toast("已加载最新内容");
              }}
            >
              放弃本地修改
            </Button>
            <Button
              variant="primary"
              loading={saving}
              onClick={async () => {
                if (!conflict) return;
                if (await writeRaw(latest.current.rawText, conflict.sha)) {
                  toast("已用本地内容覆盖", "success");
                }
              }}
            >
              用本地内容覆盖
            </Button>
          </>
        }
      >
        {conflict && (
          <ConflictCompare
            localContent={rawText}
            externalContent={conflict.raw}
            localLabel="当前编辑内容"
            externalLabel="磁盘最新版本"
          />
        )}
      </Dialog>
    </DetailPane>
  );
}

export default function MemoryPage({
  kind,
  peer,
  id,
}: {
  kind: "group" | "private" | "";
  peer: string;
  id: string;
}) {
  const groups = useGroupNames();
  const wide = useMediaQuery("(min-width: 768px)");
  const [scopesData, setScopesData] = useState<MemoryScopesEnvelope | null>(null);
  const [scopesLoading, setScopesLoading] = useState(true);
  const [scopesError, setScopesError] = useState("");
  const [customScopes, setCustomScopes] = useState<MemoryScopeSummary[]>([]);

  const [entriesData, setEntriesData] = useState<MemoryEntriesEnvelope | null>(null);
  const [entriesLoading, setEntriesLoading] = useState(false);
  const [query, setQuery] = useState("");
  const [categoryFilter, setCategoryFilter] = useState<string>("");
  const [createOpen, setCreateOpen] = useState(false);
  const [addScopeOpen, setAddScopeOpen] = useState(false);
  const [refreshTick, setRefreshTick] = useState(0);

  const loadScopes = useCallback(async () => {
    setScopesLoading(true);
    setScopesError("");
    try {
      const data = await get<MemoryScopesEnvelope>("/api/memory/scopes");
      setScopesData(data);
    } catch (error) {
      setScopesError(errorMessage(error));
    } finally {
      setScopesLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadScopes();
  }, [loadScopes, refreshTick]);

  const allScopes = useMemo(() => {
    const base = scopesData?.scopes ?? [];
    const seen = new Set(base.map((s) => `${s.scope_kind}:${s.peer_id}`));
    const merged = [...base];
    for (const extra of customScopes) {
      const k = `${extra.scope_kind}:${extra.peer_id}`;
      if (!seen.has(k)) {
        seen.add(k);
        merged.push(extra);
      }
    }
    if (kind && peer && !seen.has(`${kind}:${peer}`)) {
      merged.push({ scope_kind: kind, peer_id: peer, count: 0, updated_at: 0 });
    }
    return merged;
  }, [scopesData, customScopes, kind, peer]);

  const activeKind: "group" | "private" | "" =
    kind || (allScopes[0]?.scope_kind ?? "");
  const activePeer = peer || (allScopes[0]?.peer_id ?? "");

  // 切换会话范围时立即清空旧会话列表缓存，避免 debounce 期间用上一会话的 entryId 触发 404。
  useEffect(() => {
    setEntriesData((prev) =>
      prev && (prev.scope_kind !== activeKind || prev.peer_id !== activePeer) ? null : prev,
    );
  }, [activeKind, activePeer]);

  const loadEntries = useCallback(async () => {
    if (!activeKind || !activePeer || scopesData?.available === false) {
      setEntriesData(null);
      return;
    }
    const reqKind = activeKind;
    const reqPeer = activePeer;
    setEntriesLoading(true);
    try {
      const params = new URLSearchParams({
        scope_kind: reqKind,
        peer_id: reqPeer,
        limit: "100",
      });
      if (query.trim()) params.set("query", query.trim());
      if (categoryFilter) params.set("category", categoryFilter);
      const data = await get<MemoryEntriesEnvelope>("/api/memory/entries?" + params.toString());
      setEntriesData(data);
    } catch (error) {
      toast("加载记忆列表失败：" + errorMessage(error), "danger");
    } finally {
      setEntriesLoading(false);
    }
  }, [activeKind, activePeer, query, categoryFilter, scopesData?.available]);

  useEffect(() => {
    const timer = setTimeout(() => void loadEntries(), 120);
    return () => clearTimeout(timer);
  }, [loadEntries, refreshTick]);

  const groupScopes = allScopes.filter((s) => s.scope_kind === "group");
  const privateScopes = allScopes.filter((s) => s.scope_kind === "private");
  const entries =
    entriesData && entriesData.scope_kind === activeKind && entriesData.peer_id === activePeer
      ? entriesData.items
      : [];
  const selectedId = id || (wide ? (entries[0]?.id ?? "") : "");

  if (scopesLoading && !scopesData) {
    return (
      <div className="page-center">
        <Spinner label="正在加载长期记忆…" />
      </div>
    );
  }

  if (scopesError) {
    return (
      <div className="page-center">
        <EmptyState
          icon={CircleAlert}
          title="无法读取长期记忆"
          action={<Button onClick={() => void loadScopes()}>重试</Button>}
        >
          {scopesError}
        </EmptyState>
      </div>
    );
  }

  if (scopesData && !scopesData.available) {
    return (
      <div className="page-center">
        <EmptyState
          icon={Brain}
          title="长期记忆暂未就绪"
          action={
            <Button variant="primary" onClick={() => void navigate("/settings/runtime")}>
              前往配置长期记忆
            </Button>
          }
        >
          {scopesData.reason || "请启用长期记忆并启用共享工作区，或指定独立记忆目录。"}
        </EmptyState>
      </div>
    );
  }

  const scopeTitle = (item: MemoryScopeSummary) =>
    item.scope_kind === "group" ? groupTitle(item.peer_id, groups) : `私聊 ${item.peer_id}`;

  return (
    <>
      <MasterDetail
        label="长期记忆列表"
        hasDetail={Boolean(id)}
        list={
          <>
            <div className="md-list-head">
              <div className="memory-scope-strip">
                <div className="memory-scope-strip-head">
                  <span className="tiny muted">按会话隔离</span>
                  <IconButton
                    size="sm"
                    icon={Plus}
                    label="打开指定群或私聊"
                    onClick={() => setAddScopeOpen(true)}
                  />
                </div>
                <div className="memory-scope-pills">
                  {groupScopes.map((item) => {
                    const active = activeKind === "group" && activePeer === item.peer_id;
                    const to = memoryRoute("group", item.peer_id);
                    return (
                      <a
                        key={`g:${item.peer_id}`}
                        href={to}
                        className={"memory-scope-pill" + (active ? " active" : "")}
                        onClick={linkHandler(to)}
                      >
                        <Users size={12} aria-hidden="true" />
                        <span className="truncate">{scopeTitle(item)}</span>
                        {item.count > 0 && <span className="num muted">{item.count}</span>}
                      </a>
                    );
                  })}
                  {privateScopes.map((item) => {
                    const active = activeKind === "private" && activePeer === item.peer_id;
                    const to = memoryRoute("private", item.peer_id);
                    return (
                      <a
                        key={`p:${item.peer_id}`}
                        href={to}
                        className={"memory-scope-pill" + (active ? " active" : "")}
                        onClick={linkHandler(to)}
                      >
                        <User size={12} aria-hidden="true" />
                        <span className="truncate">{item.peer_id}</span>
                        {item.count > 0 && <span className="num muted">{item.count}</span>}
                      </a>
                    );
                  })}
                </div>
              </div>
              <div className="md-list-search-row">
                <SearchInput
                  value={query}
                  onChange={setQuery}
                  placeholder="搜索记忆关键词或标签"
                  label="搜索长期记忆"
                />
                <IconButton
                  icon={FilePlus}
                  label="新建记忆"
                  className="md-add-btn"
                  disabled={!activeKind || !activePeer}
                  onClick={() => setCreateOpen(true)}
                />
              </div>
              <div className="memory-cat-filter">
                <button
                  type="button"
                  className={"preset-pill" + (!categoryFilter ? " active" : "")}
                  onClick={() => setCategoryFilter("")}
                >
                  全部
                </button>
                {categoryOptions.map((opt) => (
                  <button
                    key={opt.value}
                    type="button"
                    className={"preset-pill" + (categoryFilter === opt.value ? " active" : "")}
                    onClick={() =>
                      setCategoryFilter((cur) => (cur === opt.value ? "" : opt.value))
                    }
                  >
                    {opt.label}
                  </button>
                ))}
              </div>
            </div>

            <ul className="md-items">
              {entriesLoading && !entries.length ? (
                <li className="md-empty muted">正在搜索…</li>
              ) : entries.length ? (
                entries.map((entry: MemoryEntrySummary) => {
                  const selected = selectedId === entry.id;
                  const to = memoryRoute(entry.scope_kind, entry.peer_id, entry.id);
                  return (
                    <li key={entry.id} className="md-item-row">
                      <a
                        href={to}
                        className={"md-item" + (selected ? " active" : "")}
                        aria-current={selected ? "page" : undefined}
                        onClick={linkHandler(to)}
                      >
                        <QQAvatar kind="icon" icon={Brain} name={entry.title} size="md" />
                        <span className="md-item-text">
                          <span className="qq-item-top">
                            <span className="md-item-title">{entry.title}</span>
                            <span className="qq-item-badges">
                              <Badge tone="neutral">{categoryLabels[entry.category]}</Badge>
                            </span>
                          </span>
                          <span className="qq-item-bottom">
                            <span className="md-item-sub">
                              {entry.snippet || entry.tags.join(" · ") || entry.updated_at}
                            </span>
                          </span>
                        </span>
                      </a>
                    </li>
                  );
                })
              ) : (
                <li className="md-empty muted">
                  {activePeer ? "当前会话暂无匹配记忆" : "请选择或添加一个群/私聊范围"}
                </li>
              )}
            </ul>
          </>
        }
      >
        {activeKind && activePeer && selectedId ? (
          <MemoryEditorPane
            key={`${activeKind}:${activePeer}:${selectedId}`}
            scopeKind={activeKind}
            peerId={activePeer}
            entryId={selectedId}
            onSaved={() => setRefreshTick((n) => n + 1)}
            onDeleted={() => {
              setRefreshTick((n) => n + 1);
              void navigate(memoryRoute(activeKind, activePeer), { replace: true });
            }}
          />
        ) : (
          <DetailPane
            header={
              <DetailHeader
                title="长期记忆"
                actions={
                  activeKind && activePeer ? (
                    <Button size="sm" icon={FilePlus} onClick={() => setCreateOpen(true)}>
                      新建记忆
                    </Button>
                  ) : undefined
                }
              />
            }
          >
            <EmptyState
              icon={Brain}
              title={activePeer ? "选择或新建一条长期记忆" : "尚未选择会话范围"}
              action={
                activeKind && activePeer ? (
                  <Button icon={FilePlus} onClick={() => setCreateOpen(true)}>
                    新建记忆
                  </Button>
                ) : (
                  <Button icon={Plus} onClick={() => setAddScopeOpen(true)}>
                    打开群或私聊
                  </Button>
                )
              }
            >
              每个群聊与私聊拥有独立隔离的 Markdown 记忆目录与全文索引，支持在线查看、编辑与删除。
            </EmptyState>
          </DetailPane>
        )}
      </MasterDetail>

      {activeKind && activePeer && (
        <CreateMemoryDialog
          open={createOpen}
          scopeKind={activeKind}
          peerId={activePeer}
          onClose={() => setCreateOpen(false)}
          onCreated={(entry) => {
            setRefreshTick((n) => n + 1);
            void navigate(memoryRoute(entry.scope_kind, entry.peer_id, entry.id));
          }}
        />
      )}
      <AddScopeDialog
        open={addScopeOpen}
        onClose={() => setAddScopeOpen(false)}
        onConfirm={(k, p) => {
          setCustomScopes((prev) =>
            prev.some((s) => s.scope_kind === k && s.peer_id === p)
              ? prev
              : [...prev, { scope_kind: k, peer_id: p, count: 0, updated_at: 0 }],
          );
          void navigate(memoryRoute(k, p));
        }}
      />
    </>
  );
}
