import {
  BookOpen,
  Check,
  ChevronDown,
  CircleAlert,
  Cpu,
  FileCode2,
  FilePlus,
  FileText,
  History,
  LoaderCircle,
  PencilLine,
  Plus,
  RotateCcw,
  RotateCw,
  Sparkles,
  Trash2,
  TriangleAlert,
  UserRound,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Dialog } from "../components/Dialog";
import { ConflictCompare, FileEditor } from "../components/FileEditor";
import {
  Badge,
  Banner,
  Button,
  EmptyState,
  IconButton,
  Popover,
  Segmented,
  Spinner,
  StatusDot,
} from "../components/primitives";
import {
  DetailHeader,
  DetailPane,
  MasterDetail,
  QQAvatar,
  SearchInput,
} from "../components/shell";
import { ApiError, del, errorMessage, get, post, put } from "../lib/api";
import { useConfig } from "../lib/config";
import { formatClock, formatNumber } from "../lib/format";
import { promptUsage } from "../lib/models";
import type { PromptUse } from "../lib/models";
import { linkHandler, navigate } from "../lib/navigation";
import { filesResource, useGroupNames, useResource } from "../lib/resource";
import type {
  DeletedSkillItem,
  SkillDetail,
  SkillItem,
  SkillVersionContent,
  SkillVersionMeta,
  SkillsEnvelope,
} from "../lib/types";
import { confirm, setActiveSaver, toast, useMediaQuery } from "../lib/ui";
import { conversationEntries } from "../schema/fields";

const CodeEditor = lazy(() => import("../components/CodeEditor"));
const MarkdownPreview = lazy(() => import("../components/MarkdownPreview"));

const enc = encodeURIComponent;
const isText = (path: string) => /\.(md|txt)$/i.test(path);
const isSkillFile = (path: string) => /^skills\/([^/]+\.md|[^/]+\/SKILL\.md)$/i.test(path);

type NewFileKind = "persona" | "knowledge" | "skill" | "learned_skill";
type EditorMode = "edit" | "split" | "preview";

const editorModesAll: { value: EditorMode; label: string }[] = [
  { value: "edit", label: "编辑" },
  { value: "split", label: "分栏" },
  { value: "preview", label: "预览" },
];
const editorModesNarrow: { value: EditorMode; label: string }[] = [
  { value: "edit", label: "编辑" },
  { value: "preview", label: "预览" },
];

const versionActionLabels: Record<string, string> = {
  update: "修订前快照",
  merge: "合并前快照",
  merged_into: "已合并归档",
  delete: "删除前快照",
  before_rollback: "回滚前备份",
};

const newFileMeta: Record<NewFileKind, { placeholder: string; hint: string }> = {
  persona: {
    placeholder: "例如 persona-cat 或 personas/main",
    hint: "自动补齐 .md 后缀，支持用 / 建子目录",
  },
  knowledge: {
    placeholder: "例如 faq 或 knowledge/rules",
    hint: "自动补齐 .md 后缀，可按主题放在子目录中",
  },
  skill: {
    placeholder: "例如 gif-check",
    hint: "存入 config/skills/ 作为维护者只读预设技能",
  },
  learned_skill: {
    placeholder: "例如 ffmpeg-audio-fix",
    hint: "存入 workspace/skills/ 作为模型可维护自建技能（支持版本回滚）",
  },
};

function learnedSkillRoute(name: string) {
  return "/prompts?skill=" + enc(name) + "&source=learned";
}

function resolvePromptPath(kind: NewFileKind, rawName: string): string {
  const cleaned = rawName.trim();
  if (!cleaned) return "";
  if (kind === "learned_skill") return cleaned;
  let path = cleaned;
  if (kind === "skill" && !/^skills\//i.test(path)) {
    path = "skills/" + path;
  }
  if (!path.endsWith("/") && !/\.(md|txt)$/i.test(path)) {
    path += ".md";
  }
  return path;
}

function validatePromptPath(
  kind: NewFileKind,
  rawName: string,
  existing: readonly string[],
  existingSkillNames: readonly string[],
): { resolved: string; error: string } {
  const trimmed = rawName.trim();
  if (!trimmed) return { resolved: "", error: "请输入名称" };
  if (kind === "learned_skill") {
    if (trimmed.startsWith(".") || trimmed.includes("..") || /[/\\:*?"<>|]/.test(trimmed)) {
      return { resolved: "", error: "自建技能名称不能以 . 开头或包含路径分隔符与非法字符" };
    }
    if (existingSkillNames.some((n) => n.toLowerCase() === trimmed.toLowerCase())) {
      return { resolved: trimmed, error: "已有同名技能（含预设或自建）" };
    }
    return { resolved: trimmed, error: "" };
  }
  if (trimmed.startsWith("/") || trimmed.includes(":") || trimmed.includes("\\")) {
    return { resolved: "", error: "只能使用相对路径，不能包含 / 开头、冒号或反斜杠" };
  }
  const rawParts = trimmed.split("/");
  if (rawParts.some((part) => !part || part === "." || part === "..")) {
    return { resolved: "", error: "路径不能包含空目录段、. 或 .." };
  }
  const resolved = resolvePromptPath(kind, trimmed);
  const parts = resolved.split("/");
  const leaf = parts.at(-1) ?? "";
  const stem = leaf.replace(/\.(md|txt)$/i, "");
  if (!stem || !/^[^/]+\.(md|txt)$/i.test(leaf)) {
    return { resolved: "", error: "请输入有效的文件名" };
  }
  if (kind === "skill" && !isSkillFile(resolved)) {
    return {
      resolved,
      error: "预设技能须为 skills/<名称>.md 或 skills/<目录>/SKILL.md",
    };
  }
  if (existing.includes(resolved)) {
    return { resolved, error: "已有同名文件" };
  }
  return { resolved, error: "" };
}

function CreatePromptDialog({
  open,
  existing,
  existingSkillNames,
  workspaceEnabled,
  onClose,
  onSkillsChanged,
}: {
  open: boolean;
  existing: readonly string[];
  existingSkillNames: readonly string[];
  workspaceEnabled: boolean;
  onClose: () => void;
  onSkillsChanged: () => void;
}) {
  const [kind, setKind] = useState<NewFileKind>("persona");
  const [name, setName] = useState("");
  const [touched, setTouched] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  const kindOptions: { value: NewFileKind; label: string }[] = useMemo(
    () => [
      { value: "persona", label: "人格" },
      { value: "knowledge", label: "知识库" },
      { value: "skill", label: "预设技能" },
      ...(workspaceEnabled ? [{ value: "learned_skill" as const, label: "自建技能" }] : []),
    ],
    [workspaceEnabled],
  );

  useEffect(() => {
    if (open) {
      setKind("persona");
      setName("");
      setTouched(false);
      setSubmitting(false);
    }
  }, [open]);

  const { resolved, error } = useMemo(
    () => validatePromptPath(kind, name, existing, existingSkillNames),
    [kind, name, existing, existingSkillNames],
  );
  const meta = newFileMeta[kind];

  const submit = async () => {
    setTouched(true);
    if (!resolved || error || submitting) return;
    setSubmitting(true);
    if (kind === "learned_skill") {
      const initial = `---\nname: ${JSON.stringify(resolved)}\ndescription: "简明描述该自建技能的适用场景与经验"\n---\n\n在这里编写操作流程、排错步骤与脚本用法。\n`;
      try {
        await put("/api/skills/learned", {
          name: resolved,
          content: initial,
          sha: null,
          reason: "在控制台新建自建技能",
        });
      } catch (reason) {
        setSubmitting(false);
        toast("创建自建技能失败：" + errorMessage(reason), "danger");
        return;
      }
      onSkillsChanged();
      onClose();
      void navigate(learnedSkillRoute(resolved));
      toast("已创建自建技能 " + resolved, "success");
      return;
    }
    const stem = (resolved.split("/").at(-1) ?? "skill").replace(/\.(md|txt)$/i, "");
    const skillName =
      stem.toLowerCase() === "skill" ? (resolved.split("/").at(-2) ?? "my-skill") : stem;
    const initialContent =
      kind === "skill" || isSkillFile(resolved)
        ? `---\nname: ${skillName}\ndescription: 简明描述该技能适用场景\n---\n\n在这里编写详细操作规范。\n`
        : "";
    try {
      await put("/api/files", { path: resolved, content: initialContent, sha: null });
    } catch (reason) {
      setSubmitting(false);
      toast(
        reason instanceof ApiError && reason.status === 409
          ? "已有同名文件"
          : "创建失败：" + errorMessage(reason),
        "danger",
      );
      return;
    }
    await filesResource.refresh();
    onSkillsChanged();
    onClose();
    void navigate("/prompts?path=" + enc(resolved));
    toast("已创建 " + resolved, "success");
  };

  return (
    <Dialog
      open={open}
      size="sm"
      title="新建文件或技能"
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose} disabled={submitting}>
            取消
          </Button>
          <Button
            variant="primary"
            loading={submitting}
            disabled={touched && !!error}
            onClick={() => void submit()}
          >
            创建
          </Button>
        </>
      }
    >
      <div className="prompt-create-form">
        <div className="prompt-create-field">
          <span className="field-label">类型</span>
          <Segmented
            label="文件类型"
            value={kind}
            options={kindOptions}
            onChange={(next) => {
              setKind(next);
              setTouched(false);
            }}
          />
        </div>
        <label className="prompt-create-field">
          <span className="field-label">{kind === "learned_skill" ? "技能名称" : "文件名"}</span>
          <input
            className="input mono"
            value={name}
            placeholder={meta.placeholder}
            aria-invalid={touched && !!error}
            autoComplete="off"
            spellCheck={false}
            data-autofocus
            onChange={(event) => setName(event.target.value)}
            onBlur={() => setTouched(true)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                event.preventDefault();
                void submit();
              }
            }}
          />
          {touched && error ? (
            <span className="field-error" role="alert">
              {error}
            </span>
          ) : (
            <span className="prompt-create-hint">
              {resolved ? (
                <>
                  将创建{" "}
                  <code className="mono">
                    {kind === "learned_skill"
                      ? `workspace/skills/${resolved}/SKILL.md`
                      : resolved}
                  </code>
                </>
              ) : (
                meta.hint
              )}
            </span>
          )}
        </label>
      </div>
    </Dialog>
  );
}

/* ---------- 自建技能历史版本抽屉/弹窗（支持行级 Diff 与一键可逆回滚） ---------- */

function SkillVersionsDialog({
  open,
  skillName,
  currentContent,
  activeFile,
  onClose,
  onRolledBack,
}: {
  open: boolean;
  skillName: string;
  currentContent: string;
  activeFile: string;
  onClose: () => void;
  onRolledBack: () => void;
}) {
  const [versions, setVersions] = useState<SkillVersionMeta[]>([]);
  const [loading, setLoading] = useState(false);
  const [selectedVer, setSelectedVer] = useState<string>("");
  const [selectedFile, setSelectedFile] = useState<string>("SKILL.md");
  const [verContent, setVerContent] = useState<SkillVersionContent | null>(null);
  const [liveCompareText, setLiveCompareText] = useState<string>("");
  const [verLoading, setVerLoading] = useState(false);
  const [verError, setVerError] = useState("");
  const [rollingBack, setRollingBack] = useState(false);

  const selectedMeta = useMemo(
    () => versions.find((v) => v.version_id === selectedVer) ?? null,
    [versions, selectedVer],
  );
  const activeEditorFile = activeFile || "SKILL.md";

  const loadVersions = useCallback(async () => {
    if (!open || !skillName) return;
    setLoading(true);
    try {
      const data = await get<{ name: string; versions: SkillVersionMeta[] }>(
        `/api/skills/versions?name=${enc(skillName)}`,
      );
      setVersions(data.versions);
      setSelectedVer((prev) =>
        prev && data.versions.some((v) => v.version_id === prev)
          ? prev
          : (data.versions[0]?.version_id ?? ""),
      );
    } catch (error) {
      toast("读取版本历史失败：" + errorMessage(error), "danger");
    } finally {
      setLoading(false);
    }
  }, [open, skillName]);

  useEffect(() => {
    void loadVersions();
  }, [loadVersions]);

  // 切换版本时自动选定该快照内存在的文件（优先匹配当前编辑文件，否则回退 SKILL.md）。
  useEffect(() => {
    if (!selectedMeta) return;
    const files = selectedMeta.files.length ? selectedMeta.files : ["SKILL.md"];
    setSelectedFile((prev) => {
      if (files.includes(prev)) return prev;
      if (files.includes(activeEditorFile)) return activeEditorFile;
      return files[0] ?? "SKILL.md";
    });
  }, [selectedMeta, activeEditorFile]);

  useEffect(() => {
    if (!open || !skillName || !selectedVer || !selectedFile) {
      setVerContent(null);
      return;
    }
    let cancelled = false;
    setVerLoading(true);
    setVerError("");
    const params = new URLSearchParams({ name: skillName, version_id: selectedVer });
    if (selectedFile !== "SKILL.md") params.set("file", selectedFile);
    const versionReq = get<SkillVersionContent>("/api/skills/version?" + params.toString());
    const liveReq: Promise<string> =
      selectedFile === activeEditorFile
        ? Promise.resolve(currentContent)
        : currentContent === ""
          ? Promise.resolve("")
          : get<SkillDetail>(
              "/api/skills/detail?" +
                new URLSearchParams({
                  name: skillName,
                  source: "learned",
                  ...(selectedFile !== "SKILL.md" ? { file: selectedFile } : {}),
                }).toString(),
            )
              .then((d) => d.content)
              .catch(() => "");
    Promise.all([versionReq, liveReq]).then(
      ([data, liveText]) => {
        if (!cancelled) {
          setVerContent(data);
          setLiveCompareText(liveText);
          setVerLoading(false);
        }
      },
      (error: unknown) => {
        if (!cancelled) {
          setVerContent(null);
          setVerError(errorMessage(error));
          setVerLoading(false);
        }
      },
    );
    return () => {
      cancelled = true;
    };
  }, [open, skillName, selectedVer, selectedFile, activeEditorFile, currentContent]);

  const handleRollback = async () => {
    if (!selectedVer || rollingBack) return;
    const accepted = await confirm({
      title: `回滚技能「${skillName}」到此版本？`,
      message: `将恢复快照 ${selectedVer} 的全部文件；当前线上内容会自动先存一份回滚前备份，随时可再撤回。`,
      confirmLabel: "确认回滚",
    });
    if (!accepted) return;
    setRollingBack(true);
    try {
      await post("/api/skills/rollback", { name: skillName, version_id: selectedVer });
      toast(`已将技能「${skillName}」回滚至 ${selectedVer}`, "success");
      onRolledBack();
      onClose();
    } catch (error) {
      toast("回滚失败：" + errorMessage(error), "danger");
    } finally {
      setRollingBack(false);
    }
  };

  return (
    <Dialog
      open={open}
      size="lg"
      title={`历史版本 · ${skillName}`}
      description="每次修订、合并、删除或回滚前均自动保存快照，支持与当前版本行级对照及一键可逆回滚。"
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose} disabled={rollingBack}>
            关闭
          </Button>
          <Button
            variant="primary"
            icon={RotateCcw}
            loading={rollingBack}
            disabled={!selectedVer}
            onClick={() => void handleRollback()}
          >
            回滚到此版本
          </Button>
        </>
      }
    >
      {loading ? (
        <div className="editor-loading">
          <Spinner label="正在加载版本历史…" />
        </div>
      ) : !versions.length ? (
        <EmptyState icon={History} title="暂无历史快照">
          该自建技能尚未产生修订或删除快照；下次保存修改后会自动生成版本记录。
        </EmptyState>
      ) : (
        <div className="skill-versions-layout">
          <ul className="skill-version-list">
            {versions.map((ver) => {
              const active = ver.version_id === selectedVer;
              return (
                <li key={ver.version_id}>
                  <button
                    type="button"
                    className={"skill-version-item" + (active ? " active" : "")}
                    onClick={() => setSelectedVer(ver.version_id)}
                  >
                    <div className="skill-version-top">
                      <span className="mono tiny">{ver.version_id}</span>
                      <Badge tone={ver.action === "delete" ? "warning" : "neutral"}>
                        {versionActionLabels[ver.action] ?? ver.action}
                      </Badge>
                    </div>
                    <div className="tiny muted">
                      {ver.created_iso} · {ver.author} · {ver.files.length} 文件
                    </div>
                    {ver.reason && <div className="skill-version-reason tiny">{ver.reason}</div>}
                  </button>
                </li>
              );
            })}
          </ul>
          <div className="skill-version-diff">
            {selectedMeta && selectedMeta.files.length > 1 && (
              <div className="skill-files-bar" style={{ marginBottom: 8 }}>
                {selectedMeta.files.map((fname) => (
                  <button
                    key={fname}
                    type="button"
                    className={"preset-pill mono" + (selectedFile === fname ? " active" : "")}
                    onClick={() => setSelectedFile(fname)}
                  >
                    {fname}
                  </button>
                ))}
              </div>
            )}
            {verLoading ? (
              <div className="editor-loading">
                <Spinner label="正在读取历史快照内容…" />
              </div>
            ) : verError ? (
              <Banner tone="warning" icon={CircleAlert}>
                {verError}
              </Banner>
            ) : verContent ? (
              <ConflictCompare
                localContent={liveCompareText}
                externalContent={verContent.content}
                localLabel={`当前版本（${verContent.file}）`}
                externalLabel={`历史版本 ${verContent.version_id}（${verContent.file}）`}
              />
            ) : null}
          </div>
        </div>
      )}
    </Dialog>
  );
}

/* ---------- 自建技能在线编辑与附属文件管理 ---------- */

function LearnedSkillWorkspace({
  skillName,
  onChanged,
  onDeleted,
}: {
  skillName: string;
  onChanged: () => void;
  onDeleted: () => void;
}) {
  const [activeFile, setActiveFile] = useState("");
  const [detail, setDetail] = useState<SkillDetail | null>(null);
  const [content, setContent] = useState("");
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");
  const [savedAt, setSavedAt] = useState(0);
  const [conflict, setConflict] = useState<SkillDetail | null>(null);
  const [conflictOpen, setConflictOpen] = useState(false);
  const [versionsOpen, setVersionsOpen] = useState(false);
  const [newSubOpen, setNewSubOpen] = useState(false);
  const [newSubPath, setNewSubPath] = useState("");
  const [mode, setMode] = useState<EditorMode>("edit");
  const canSplit = useMediaQuery("(min-width: 960px)");

  const latest = useRef({ detail, content, loading, saving, conflict, activeFile });
  latest.current = { detail, content, loading, saving, conflict, activeFile };
  const loadSeqRef = useRef(0);

  useEffect(() => {
    setActiveFile("");
  }, [skillName]);

  const loadDetail = useCallback(async () => {
    const seq = ++loadSeqRef.current;
    setLoading(true);
    setLoadError("");
    setSaveError("");
    setConflict(null);
    setConflictOpen(false);
    try {
      const params = new URLSearchParams({ name: skillName, source: "learned" });
      if (activeFile) params.set("file", activeFile);
      const data = await get<SkillDetail>("/api/skills/detail?" + params.toString());
      if (seq !== loadSeqRef.current) return;
      setDetail(data);
      setContent(data.content);
    } catch (error) {
      if (seq !== loadSeqRef.current) return;
      setDetail(null);
      setLoadError(errorMessage(error));
    } finally {
      if (seq === loadSeqRef.current) setLoading(false);
    }
  }, [skillName, activeFile]);

  useEffect(() => {
    void loadDetail();
  }, [loadDetail]);

  const syncedToActive = detail !== null && detail.file === activeFile;
  const dirty = syncedToActive && content !== detail.content;

  const switchFile = useCallback(async (nextFile: string) => {
    if (nextFile === latest.current.activeFile) return;
    const cur = latest.current;
    if (cur.detail && cur.detail.file === cur.activeFile && cur.content !== cur.detail.content) {
      const accepted = await confirm({
        title: "放弃未保存的修改？",
        message: `文件 ${cur.activeFile || "SKILL.md"} 有未保存改动，切换文件将丢弃这些修改。`,
        confirmLabel: "放弃并切换",
        danger: true,
      });
      if (!accepted) return;
    }
    setActiveFile(nextFile);
  }, []);

  const writeSkill = useCallback(
    async (text: string, sha: string | null): Promise<boolean> => {
      setSaving(true);
      setSaveError("");
      try {
        const updated = await put<SkillDetail>("/api/skills/learned", {
          name: skillName,
          file: activeFile || null,
          content: text,
          sha,
          reason: activeFile ? `控制台更新附属文件 ${activeFile}` : "控制台修订技能",
        });
        setDetail(updated);
        setContent(updated.content);
        setConflict(null);
        setConflictOpen(false);
        setSavedAt(Date.now());
        onChanged();
        return true;
      } catch (error) {
        if (error instanceof ApiError && error.status === 409) {
          try {
            const params = new URLSearchParams({ name: skillName, source: "learned" });
            if (activeFile) params.set("file", activeFile);
            const fresh = await get<SkillDetail>("/api/skills/detail?" + params.toString());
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
    [skillName, activeFile, onChanged],
  );

  const saveNow = useCallback(async () => {
    const cur = latest.current;
    if (!cur.detail || cur.loading || cur.saving || cur.conflict || cur.detail.file !== cur.activeFile)
      return false;
    if (cur.content === cur.detail.content) return true;
    return writeSkill(cur.content, cur.detail.sha);
  }, [writeSkill]);

  useEffect(() => {
    setActiveSaver(() => {
      if (latest.current.conflict) {
        setConflictOpen(true);
        return;
      }
      void saveNow().then((ok) => {
        if (ok) toast("已保存自建技能", "success");
      });
    });
    return () => setActiveSaver(null);
  }, [saveNow]);

  const handleDelete = async () => {
    const accepted = await confirm({
      title: `删除自建技能「${skillName}」？`,
      message: "删除前会自动留存一份完整历史快照，后续可随时在控制台历史版本中一键回滚找回。",
      confirmLabel: "删除技能",
      danger: true,
    });
    if (!accepted) return;
    try {
      await del(`/api/skills/learned?name=${enc(skillName)}&reason=${enc("在控制台删除")}`);
      toast("已删除自建技能（已留快照）", "success");
      onDeleted();
    } catch (error) {
      toast("删除失败：" + errorMessage(error), "danger");
    }
  };

  const handleCreateSubFile = async () => {
    const cleaned = newSubPath.trim();
    if (!cleaned) return;
    try {
      await put<SkillDetail>("/api/skills/learned", {
        name: skillName,
        file: cleaned,
        content: "",
        sha: null,
        reason: `新建附属文件 ${cleaned}`,
      });
      setNewSubOpen(false);
      setNewSubPath("");
      setActiveFile(cleaned);
      onChanged();
      toast("已新建附属文件 " + cleaned, "success");
    } catch (error) {
      toast("新建附属文件失败：" + errorMessage(error), "danger");
    }
  };

  if (loading && !detail) {
    return (
      <div className="editor-loading">
        <Spinner label="正在加载自建技能…" />
      </div>
    );
  }
  if (loadError || !detail) {
    return (
      <EmptyState
        icon={CircleAlert}
        title="无法加载自建技能"
        action={<Button onClick={() => void loadDetail()}>重试</Button>}
      >
        {loadError}
      </EmptyState>
    );
  }

  const isMarkdown = !activeFile || activeFile.toLowerCase().endsWith(".md");
  const effectiveMode: EditorMode = !isMarkdown
    ? "edit"
    : !canSplit && mode === "split"
      ? "edit"
      : mode;

  return (
    <>
      <DetailPane
        className="detail-editor"
        scroll="fill"
        header={
          <DetailHeader
            back={{ to: "/prompts", label: "全部文件" }}
            avatar={<QQAvatar kind="icon" icon={Cpu} name={detail.name} size="md" />}
            title={detail.name}
            subtitle={
              <div className="skill-files-bar">
                <button
                  type="button"
                  className={"preset-pill mono" + (!activeFile ? " active" : "")}
                  onClick={() => void switchFile("")}
                >
                  SKILL.md
                </button>
                {detail.files.map((sub) => (
                  <button
                    key={sub}
                    type="button"
                    className={"preset-pill mono" + (activeFile === sub ? " active" : "")}
                    onClick={() => void switchFile(sub)}
                  >
                    <FileCode2 size={11} aria-hidden="true" />
                    <span style={{ marginLeft: 4 }}>{sub}</span>
                  </button>
                ))}
                <button
                  type="button"
                  className="preset-pill"
                  onClick={() => setNewSubOpen(true)}
                >
                  <Plus size={11} aria-hidden="true" />
                  <span style={{ marginLeft: 3 }}>附属文件</span>
                </button>
              </div>
            }
            badges={
              <>
                <Badge tone="accent">自建技能</Badge>
                <span className="mono tiny muted">{detail.path}</span>
              </>
            }
            actions={
              <div className="row">
                <Button
                  size="sm"
                  variant="secondary"
                  icon={History}
                  onClick={() => setVersionsOpen(true)}
                >
                  历史版本{detail.version_count ? ` (${detail.version_count})` : ""}
                </Button>
                <Button
                  size="sm"
                  variant="primary"
                  loading={saving}
                  disabled={loading || !dirty || Boolean(conflict)}
                  onClick={() =>
                    void saveNow().then((ok) => {
                      if (ok) toast("已保存并自动归档快照", "success");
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
                {formatNumber(content.length)} 字符 · 保存时自动留版本快照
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
              {isMarkdown && (
                <Segmented
                  size="sm"
                  label="编辑器布局"
                  value={effectiveMode}
                  options={canSplit ? editorModesAll : editorModesNarrow}
                  onChange={setMode}
                />
              )}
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
                  key={`${skillName}:${activeFile}`}
                  value={content}
                  onChange={setContent}
                  markdownMode={isMarkdown}
                  label={`${skillName} ${activeFile || "SKILL.md"}`}
                  visible={effectiveMode !== "preview"}
                />
              </Suspense>
            </div>
            {isMarkdown && effectiveMode !== "edit" && (
              <div className="editor-pane editor-pane-preview">
                <Suspense fallback={<Spinner label="正在加载预览" />}>
                  <MarkdownPreview content={content} />
                </Suspense>
              </div>
            )}
          </div>
        </div>
      </DetailPane>

      <SkillVersionsDialog
        open={versionsOpen}
        skillName={skillName}
        currentContent={content}
        activeFile={activeFile}
        onClose={() => setVersionsOpen(false)}
        onRolledBack={() => {
          setActiveFile("");
          onChanged();
          void loadDetail();
        }}
      />

      <Dialog
        open={newSubOpen}
        size="sm"
        title="新建附属脚本或参考文档"
        description={`将创建在 workspace/skills/${skillName}/ 目录下`}
        onClose={() => setNewSubOpen(false)}
        footer={
          <>
            <Button onClick={() => setNewSubOpen(false)}>取消</Button>
            <Button
              variant="primary"
              disabled={!newSubPath.trim()}
              onClick={() => void handleCreateSubFile()}
            >
              创建
            </Button>
          </>
        }
      >
        <label className="prompt-create-field">
          <span className="field-label">相对路径</span>
          <input
            className="input mono"
            value={newSubPath}
            placeholder="例如 scripts/run.py 或 refs/guide.md"
            data-autofocus
            onChange={(e) => setNewSubPath(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && newSubPath.trim()) {
                e.preventDefault();
                void handleCreateSubFile();
              }
            }}
          />
        </label>
      </Dialog>

      <Dialog
        open={conflictOpen && Boolean(conflict)}
        size="lg"
        title="自建技能已被外部修改"
        description="模型或子代理刚更新了该技能文件，请对照两侧差异后决定保留哪一份。"
        onClose={() => setConflictOpen(false)}
        footer={
          <>
            <Button onClick={() => setConflictOpen(false)}>继续编辑</Button>
            <Button
              variant="danger-ghost"
              onClick={() => {
                if (!conflict) return;
                setDetail(conflict);
                setContent(conflict.content);
                setConflict(null);
                setConflictOpen(false);
                toast("已加载磁盘最新内容");
              }}
            >
              放弃本地修改
            </Button>
            <Button
              variant="primary"
              loading={saving}
              onClick={async () => {
                if (!conflict) return;
                if (await writeSkill(latest.current.content, conflict.sha)) {
                  toast("已覆盖并生成快照", "success");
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
            localContent={content}
            externalContent={conflict.content}
            localLabel="当前编辑内容"
            externalLabel="磁盘最新版本"
          />
        )}
      </Dialog>
    </>
  );
}

function BoundSessionsBar({ uses }: { uses: PromptUse[] }) {
  const [open, setOpen] = useState(false);
  const shown = uses.slice(0, 2);
  const overflow = uses.length - shown.length;

  return (
    <div className="prompt-bindings-row">
      {shown.map((use) => (
        <a
          key={use.base.join(":")}
          href={use.route}
          className="chip prompt-binding-chip"
          title={`${use.label}（${use.parts.join("、")}）`}
          onClick={linkHandler(use.route)}
        >
          <span className="truncate">{use.label}</span>
          <span className="prompt-binding-role">{use.parts.join("/")}</span>
        </a>
      ))}
      {overflow > 0 && (
        <Popover
          open={open}
          onOpenChange={setOpen}
          side="bottom"
          align="start"
          width={280}
          label="已绑定的全部会话"
          trigger={
            <button
              type="button"
              className={"chip prompt-binding-more" + (open ? " is-open" : "")}
              aria-haspopup="dialog"
              aria-expanded={open}
              onClick={() => setOpen((prev) => !prev)}
            >
              <span className="num">+{overflow}</span>
              <ChevronDown size={12} aria-hidden="true" />
            </button>
          }
        >
          <div className="prompt-bindings-pop">
            <div className="prompt-bindings-pop-head">
              <span>已绑定会话</span>
              <span className="muted num">{uses.length}</span>
            </div>
            <ul className="prompt-bindings-pop-list">
              {uses.map((use) => (
                <li key={use.base.join(":")}>
                  <a
                    href={use.route}
                    className="prompt-bindings-pop-item"
                    onClick={linkHandler(use.route, () => setOpen(false))}
                  >
                    <span className="truncate">{use.label}</span>
                    <span className="prompt-bindings-pop-roles">
                      {use.parts.map((part) => (
                        <Badge key={part} tone="neutral">
                          {part}
                        </Badge>
                      ))}
                    </span>
                  </a>
                </li>
              ))}
            </ul>
          </div>
        </Popover>
      )}
    </div>
  );
}

function FileItem({
  path,
  selected,
  icon: Icon,
  sub,
  count,
  badge,
  missing = false,
}: {
  path: string;
  selected: boolean;
  icon: LucideIcon;
  sub?: string;
  count?: number;
  badge?: string;
  missing?: boolean;
}) {
  const to = "/prompts?path=" + enc(path);
  return (
    <li className="md-item-row">
      <a
        href={to}
        className={
          "md-item" + (selected ? " active" : "") + (missing ? " prompt-item-missing" : "")
        }
        aria-current={selected ? "page" : undefined}
        onClick={linkHandler(to)}
      >
        <QQAvatar
          kind="icon"
          icon={Icon}
          name={path}
          size="lg"
          tone={missing ? "danger" : undefined}
        />
        <span className="md-item-text">
          <span className="qq-item-top">
            <span className="md-item-title">{path}</span>
            <span className="qq-item-badges">
              {missing && <StatusDot tone="danger" label="文件缺失" />}
              {missing && <Badge tone="danger">缺失</Badge>}
              {badge && <Badge tone="neutral">{badge}</Badge>}
              {count != null && count > 0 && <span className="qq-pill num">{count}</span>}
            </span>
          </span>
          {sub && (
            <span className="qq-item-bottom">
              <span className="md-item-sub">{sub}</span>
            </span>
          )}
        </span>
      </a>
    </li>
  );
}

export function PromptsPage({
  path,
  skill = "",
  skillSource,
}: {
  path: string;
  skill?: string;
  skillSource?: "preset" | "learned";
}) {
  const state = useConfig();
  const groups = useGroupNames();
  const files = useResource(filesResource);
  const wide = useMediaQuery("(min-width: 768px)");
  const [query, setQuery] = useState("");
  const [createOpen, setCreateOpen] = useState(false);
  const [skillsData, setSkillsData] = useState<SkillsEnvelope | null>(null);
  const [skillsTick, setSkillsTick] = useState(0);
  const [restoreSkillName, setRestoreSkillName] = useState("");

  useEffect(() => {
    let cancelled = false;
    get<SkillsEnvelope>("/api/skills").then(
      (data) => {
        if (!cancelled) setSkillsData(data);
      },
      () => {
        /* 保持静默，文件树仍可用 */
      },
    );
    return () => {
      cancelled = true;
    };
  }, [skillsTick]);

  const diskFiles = useMemo(() => new Set(files.data ?? []), [files.data]);
  const isMissing = (file: string) => files.data !== null && !diskFiles.has(file);

  const allFiles = useMemo(() => {
    const names = new Set<string>((files.data ?? []).filter(isText));
    for (const [, conv] of conversationEntries(state.draft)) {
      if (typeof conv.persona_file === "string" && conv.persona_file.trim())
        names.add(conv.persona_file.trim());
      if (Array.isArray(conv.knowledge_files))
        for (const item of conv.knowledge_files)
          if (typeof item === "string" && item.trim()) names.add(item.trim());
    }
    return [...names].sort((a, b) => a.localeCompare(b));
  }, [files.data, state.draft]);

  const usageMap = useMemo(() => {
    const map = new Map<string, ReturnType<typeof promptUsage>>();
    for (const file of allFiles) {
      map.set(file, promptUsage(state.draft, file, groups));
    }
    return map;
  }, [allFiles, state.draft, groups]);

  const learnedSkills: SkillItem[] = useMemo(
    () => (skillsData?.skills ?? []).filter((s) => s.source === "learned"),
    [skillsData],
  );
  const deletedLearned: DeletedSkillItem[] = useMemo(
    () => skillsData?.deleted_learned ?? [],
    [skillsData],
  );
  const existingSkillNames = useMemo(
    () => (skillsData?.skills ?? []).map((s) => s.name),
    [skillsData],
  );

  const text = query.trim().toLowerCase();
  const visibleFiles = allFiles.filter((file) => !text || file.toLowerCase().includes(text));
  const presetSkillFiles = visibleFiles.filter((file) => isSkillFile(file));
  const inUseFiles = visibleFiles.filter(
    (file) => !isSkillFile(file) && (usageMap.get(file)?.length ?? 0) > 0,
  );
  const unusedFiles = visibleFiles.filter(
    (file) => !isSkillFile(file) && (usageMap.get(file)?.length ?? 0) === 0,
  );
  const visibleLearned = learnedSkills.filter(
    (item) =>
      !text ||
      item.name.toLowerCase().includes(text) ||
      item.description.toLowerCase().includes(text),
  );
  const visibleDeletedLearned = deletedLearned.filter(
    (item) =>
      !text ||
      item.name.toLowerCase().includes(text) ||
      item.description.toLowerCase().includes(text),
  );

  const isViewingLearned = Boolean(skill && skillSource === "learned");
  const defaultFile =
    allFiles.find((file) => (usageMap.get(file)?.length ?? 0) > 0) ?? allFiles[0] ?? "";
  const selected = isViewingLearned ? "" : path || (wide ? defaultFile : "");
  const selectedIsSkill = selected ? isSkillFile(selected) : false;
  const selectedMissing = selected ? isMissing(selected) : false;
  const uses = selected
    ? (usageMap.get(selected) ?? promptUsage(state.draft, selected, groups))
    : [];
  const usedAsPersona = uses.some((use) => use.parts.includes("人格"));
  const usedAsKnowledge = uses.some((use) => use.parts.includes("知识库"));
  const onNew = () => setCreateOpen(true);
  const refreshSkills = () => setSkillsTick((n) => n + 1);

  return (
    <>
      <MasterDetail
        label="提示词与技能文件"
        hasDetail={Boolean(path || isViewingLearned)}
        list={
          <>
            <div className="md-list-head">
              <div className="md-list-search-row">
                <SearchInput
                  value={query}
                  onChange={setQuery}
                  placeholder="搜索文件名或技能"
                  label="搜索提示词与技能"
                />
                <IconButton
                  icon={FilePlus}
                  label="新建文件或技能"
                  className="md-add-btn"
                  onClick={onNew}
                />
              </div>
            </div>
            <ul className="md-items">
              <li className="md-section">会话使用中 · {inUseFiles.length}</li>
              {inUseFiles.length ? (
                inUseFiles.map((file) => {
                  const fileUses = usageMap.get(file) ?? [];
                  const isPersona = fileUses.some((use) => use.parts.includes("人格"));
                  const roles = [
                    ...(isPersona ? ["人格"] : []),
                    ...(fileUses.some((use) => use.parts.includes("知识库")) ? ["知识库"] : []),
                  ].join(" / ");
                  return (
                    <FileItem
                      key={file}
                      path={file}
                      selected={selected === file}
                      icon={isPersona ? UserRound : BookOpen}
                      sub={roles}
                      count={fileUses.length}
                      missing={isMissing(file)}
                    />
                  );
                })
              ) : (
                <li className="md-empty muted">暂无会话绑定文件</li>
              )}

              <li className="md-section">预设技能（config/skills/） · {presetSkillFiles.length}</li>
              {presetSkillFiles.length ? (
                presetSkillFiles.map((file) => (
                  <FileItem
                    key={file}
                    path={file}
                    selected={selected === file}
                    icon={Sparkles}
                    badge="预设"
                    missing={isMissing(file)}
                  />
                ))
              ) : (
                <li className="md-empty muted">暂无预设技能</li>
              )}

              <li className="md-section">
                自建技能（workspace/skills/） · {visibleLearned.length}
              </li>
              {visibleLearned.length ? (
                visibleLearned.map((item) => {
                  const active = isViewingLearned && skill === item.name;
                  const to = learnedSkillRoute(item.name);
                  const subParts = [
                    item.description,
                    item.files.length > 0 ? `${item.files.length} 附属文件` : "",
                  ].filter(Boolean);
                  return (
                    <li key={`learned:${item.name}`} className="md-item-row">
                      <a
                        href={to}
                        className={"md-item" + (active ? " active" : "")}
                        aria-current={active ? "page" : undefined}
                        onClick={linkHandler(to)}
                      >
                        <QQAvatar kind="icon" icon={Cpu} name={item.name} size="lg" />
                        <span className="md-item-text">
                          <span className="qq-item-top">
                            <span className="md-item-title">{item.name}</span>
                            <span className="qq-item-badges">
                              <Badge tone="accent">自建</Badge>
                              {item.version_count > 0 && (
                                <span className="qq-pill num" title="历史快照数">
                                  v{item.version_count}
                                </span>
                              )}
                            </span>
                          </span>
                          <span className="qq-item-bottom">
                            <span className="md-item-sub">{subParts.join(" · ")}</span>
                          </span>
                        </span>
                      </a>
                    </li>
                  );
                })
              ) : (
                <li className="md-empty muted">
                  {skillsData?.workspace_enabled === false
                    ? "启用共享工作区后支持自建技能"
                    : "暂无自建技能"}
                </li>
              )}

              {visibleDeletedLearned.length > 0 && (
                <>
                  <li className="md-section">已归档可恢复快照 · {visibleDeletedLearned.length}</li>
                  {visibleDeletedLearned.map((item) => (
                    <li key={`deleted:${item.name}`} className="md-item-row">
                      <button
                        type="button"
                        className="md-item"
                        style={{ width: "100%", textAlign: "left" }}
                        onClick={() => setRestoreSkillName(item.name)}
                      >
                        <QQAvatar kind="icon" icon={History} name={item.name} size="md" />
                        <span className="md-item-text">
                          <span className="qq-item-top">
                            <span className="md-item-title">{item.name}</span>
                            <Badge tone="warning">可恢复</Badge>
                          </span>
                          <span className="qq-item-bottom">
                            <span className="md-item-sub">
                              {item.version_count} 个历史版本 · 点击查看并回滚
                            </span>
                          </span>
                        </span>
                      </button>
                    </li>
                  ))}
                </>
              )}

              <li className="md-section">未绑定 · {unusedFiles.length}</li>
              {unusedFiles.length ? (
                unusedFiles.map((file) => (
                  <FileItem
                    key={file}
                    path={file}
                    selected={selected === file}
                    icon={FileText}
                    missing={isMissing(file)}
                  />
                ))
              ) : (
                <li className="md-empty muted">暂无未绑定文件</li>
              )}
            </ul>
          </>
        }
      >
        {isViewingLearned ? (
          <LearnedSkillWorkspace
            key={skill}
            skillName={skill}
            onChanged={refreshSkills}
            onDeleted={() => {
              refreshSkills();
              void navigate("/prompts", { replace: true });
            }}
          />
        ) : selected ? (
          <DetailPane
            className="detail-editor"
            scroll="fill"
            header={
              <DetailHeader
                back={{ to: "/prompts", label: "全部文件" }}
                avatar={
                  <QQAvatar
                    kind="icon"
                    icon={
                      selectedIsSkill
                        ? Sparkles
                        : usedAsPersona
                          ? UserRound
                          : usedAsKnowledge
                            ? BookOpen
                            : FileText
                    }
                    name={selected}
                    size="md"
                    tone={selectedMissing ? "danger" : undefined}
                  />
                }
                title={selected}
                subtitle={
                  !selectedIsSkill && uses.length > 0 ? (
                    <BoundSessionsBar key={selected} uses={uses} />
                  ) : undefined
                }
                badges={
                  <>
                    {selectedMissing && <Badge tone="danger">缺失</Badge>}
                    {selectedIsSkill && <Badge tone="accent">预设技能</Badge>}
                    {usedAsPersona && <Badge tone="accent">人格</Badge>}
                    {usedAsKnowledge && <Badge tone="accent">知识库</Badge>}
                    {!selectedIsSkill && !usedAsPersona && !usedAsKnowledge && (
                      <Badge>未绑定</Badge>
                    )}
                  </>
                }
              />
            }
          >
            <FileEditor
              key={selected}
              path={selected}
              showPath={false}
              kind={selected.toLowerCase().endsWith(".md") ? "markdown" : "text"}
              note={
                usedAsPersona ? "保存后下轮生效 · 人格不可为空" : "保存后下轮生效"
              }
            />
          </DetailPane>
        ) : (
          <DetailPane
            header={
              <DetailHeader
                title="提示词与技能"
                actions={
                  <Button size="sm" icon={FilePlus} onClick={onNew}>
                    新建文件或技能
                  </Button>
                }
              />
            }
          >
            <EmptyState
              icon={FileText}
              title="选择一个文件或技能"
              action={
                <Button icon={FilePlus} onClick={onNew}>
                  新建文件或技能
                </Button>
              }
            >
              在左侧选择人格、知识库、预设技能或工作区自建技能开始查看与编辑。
            </EmptyState>
          </DetailPane>
        )}
      </MasterDetail>

      <CreatePromptDialog
        open={createOpen}
        existing={files.data ?? []}
        existingSkillNames={existingSkillNames}
        workspaceEnabled={skillsData?.workspace_enabled ?? false}
        onClose={() => setCreateOpen(false)}
        onSkillsChanged={refreshSkills}
      />

      <SkillVersionsDialog
        open={Boolean(restoreSkillName)}
        skillName={restoreSkillName}
        currentContent=""
        activeFile=""
        onClose={() => setRestoreSkillName("")}
        onRolledBack={() => {
          const target = restoreSkillName;
          setRestoreSkillName("");
          refreshSkills();
          if (target) void navigate(learnedSkillRoute(target));
        }}
      />
    </>
  );
}
