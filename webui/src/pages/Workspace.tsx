import { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDown,
  ArrowUp,
  Check,
  ChevronRight,
  CircleAlert,
  CircleStop,
  Copy,
  Download,
  Eraser,
  Eye,
  EyeOff,
  File,
  FileArchive,
  FileAudio,
  FileCode,
  FileImage,
  FileJson,
  FileSpreadsheet,
  FileText,
  FileVideo,
  Folder,
  FolderOpen,
  Info,
  RefreshCw,
  Sparkles,
  Trash2,
  TriangleAlert,
  WrapText,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { Dialog } from "../components/Dialog";
import { ConfigSection } from "../components/form";
import { Menu } from "../components/Menu";
import {
  Badge,
  Banner,
  Button,
  EmptyState,
  IconButton,
  Segmented,
  SegmentedBar,
  Spinner,
  Switch,
  Tabs,
  Tooltip,
} from "../components/primitives";
import type { SegmentedBarSegment } from "../components/primitives";
import { DetailHeader, DetailPane, QQAvatar, copyText } from "../components/shell";
import {
  ApiError,
  errorMessage,
  fetchWorkspaceFilePreview,
  fetchWorkspaceFiles,
  post,
  workspaceFileUrl,
} from "../lib/api";
import { change, useConfig } from "../lib/config";
import { formatBytes, formatNumber, formatRelative } from "../lib/format";
import { navigate } from "../lib/navigation";
import { useResource, workspaceResource } from "../lib/resource";
import { object } from "../lib/types";
import type {
  WorkspaceFile,
  WorkspaceFilePreview,
  WorkspaceFileSort,
  WorkspaceSortOrder,
  WorkspaceStatus,
} from "../lib/types";
import { confirm, toast } from "../lib/ui";
import { fieldId, workspaceSection } from "../schema/fields";

const MarkdownPreview = lazy(() => import("../components/MarkdownPreview"));

type CleanupMode = "temp" | "cache" | "selected" | "all";
type FileKind = "dir" | "code" | "data" | "text" | "image" | "audio" | "video" | "archive" | "other";

const CODE_EXTS = new Set([
  "ts", "tsx", "js", "jsx", "mjs", "cjs", "py", "pyi", "rs", "go", "java",
  "kt", "c", "cc", "cpp", "cxx", "h", "hpp", "cs", "rb", "php", "sh", "bash",
  "zsh", "fish", "ps1", "bat", "cmd", "html", "htm", "css", "scss", "sass",
  "less", "vue", "svelte", "sql", "lua", "r", "swift", "dart", "zig", "nim",
  "dockerfile", "makefile",
]);
const DATA_EXTS = new Set(["json", "jsonl", "ndjson", "yaml", "yml", "toml", "ini", "cfg", "conf", "xml", "env", "lock"]);
const SHEET_EXTS = new Set(["csv", "tsv", "xls", "xlsx", "ods"]);
const TEXT_EXTS = new Set(["md", "markdown", "mdx", "txt", "log", "rst", "rtf", "pdf", "tex"]);
const IMAGE_EXTS = new Set(["png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "ico", "avif", "heic", "heif", "tif", "tiff"]);
const AUDIO_EXTS = new Set(["mp3", "wav", "flac", "ogg", "oga", "opus", "m4a", "aac", "mid", "midi", "wma", "aiff"]);
const VIDEO_EXTS = new Set(["mp4", "mov", "mkv", "avi", "webm", "flv", "wmv", "m4v", "ogv"]);
const ARCHIVE_EXTS = new Set(["zip", "tar", "gz", "tgz", "bz2", "xz", "7z", "rar", "zst", "whl", "jar", "war"]);
const TEXT_BASENAMES = new Set(["readme", "license", "copying", "changelog", "dockerfile", "makefile", ".gitignore", ".env"]);

function fileExtension(name: string): string {
  const dot = name.lastIndexOf(".");
  if (dot <= 0 || dot === name.length - 1) return "";
  return name.slice(dot + 1).toLowerCase();
}

function fileIconMeta(file: Pick<WorkspaceFile, "name" | "is_dir">): {
  icon: LucideIcon;
  kind: FileKind;
} {
  if (file.is_dir) return { icon: Folder, kind: "dir" };
  const ext = fileExtension(file.name);
  if (IMAGE_EXTS.has(ext)) return { icon: FileImage, kind: "image" };
  if (AUDIO_EXTS.has(ext)) return { icon: FileAudio, kind: "audio" };
  if (VIDEO_EXTS.has(ext)) return { icon: FileVideo, kind: "video" };
  if (ARCHIVE_EXTS.has(ext)) return { icon: FileArchive, kind: "archive" };
  if (SHEET_EXTS.has(ext)) return { icon: FileSpreadsheet, kind: "data" };
  if (DATA_EXTS.has(ext)) return { icon: FileJson, kind: "data" };
  if (CODE_EXTS.has(ext)) return { icon: FileCode, kind: "code" };
  if (TEXT_EXTS.has(ext) || TEXT_BASENAMES.has(file.name.toLowerCase())) {
    return { icon: FileText, kind: "text" };
  }
  return { icon: File, kind: "other" };
}

function isMarkdownFilename(name: string): boolean {
  const ext = fileExtension(name);
  return ext === "md" || ext === "markdown" || ext === "mdx";
}

function defaultOrderFor(sort: WorkspaceFileSort): WorkspaceSortOrder {
  return sort === "name" ? "asc" : "desc";
}

async function runCleanup(mode: CleanupMode, paths: string[] = []): Promise<boolean> {
  const names = paths.map((item) => item.split("/").pop() || item);
  const copy = {
    temp: {
      title: "清理临时文件与执行日志？",
      message: "删除 .tmp、.scratch 与 .outputs 目录中的临时文件与日志，用户文件和依赖缓存均保留。",
      label: "清理临时与日志",
    },
    cache: {
      title: "清理依赖缓存？",
      message: "删除共享工作区中的依赖缓存（.cache），后续安装依赖可能需要重新下载；代码和产物保留。",
      label: "清理缓存",
    },
    selected: {
      title: paths.length === 1 ? `删除「${names[0]}」？` : `删除 ${paths.length} 项？`,
      message:
        paths.length === 1
          ? "将永久删除该项，所有会话都将无法再读取。"
          : "将永久删除：" +
            names.slice(0, 8).join("、") +
            (names.length > 8 ? ` 等 ${names.length} 项` : "") +
            "。所有会话都将无法再读取这些文件。",
      label: "删除",
    },
    all: {
      title: "清空共享工作区？",
      message: "工作区内的所有文件、目录与缓存都会被永久删除；配置、人格和知识库不受影响。",
      label: "清空工作区",
    },
  }[mode];
  if (
    !(await confirm({
      title: copy.title,
      message: copy.message,
      confirmLabel: copy.label,
      danger: true,
    }))
  ) {
    return false;
  }
  try {
    const updated = await post<WorkspaceStatus>("/api/workspace/cleanup", {
      mode,
      paths,
      confirmed: true,
    });
    if (updated && typeof updated.available === "boolean") {
      workspaceResource.set(updated);
    } else {
      void workspaceResource.refresh();
    }
    toast(
      mode === "temp"
        ? "已清理临时与日志"
        : mode === "cache"
          ? "已清理依赖缓存"
          : mode === "all"
            ? "已清空共享工作区"
            : paths.length === 1
              ? `已删除 ${names[0]}`
              : `已删除 ${paths.length} 项`,
      "success",
    );
    return true;
  } catch (error) {
    toast(errorMessage(error), "danger");
    return false;
  }
}

function FilePreviewDrawer({
  file,
  busy,
  onClose,
  onDelete,
}: {
  file: WorkspaceFile | null;
  busy: boolean;
  onClose: () => void;
  onDelete: (target: WorkspaceFile) => Promise<void>;
}) {
  const lastFileRef = useRef<WorkspaceFile | null>(null);
  if (file) lastFileRef.current = file;
  const shown = file ?? lastFileRef.current;

  const [preview, setPreview] = useState<WorkspaceFilePreview | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<{ status: number; message: string } | null>(null);
  const [imageUrl, setImageUrl] = useState("");
  const [imageDims, setImageDims] = useState<{ w: number; h: number } | null>(null);
  const [wrapLines, setWrapLines] = useState(true);
  const [renderMd, setRenderMd] = useState(false);
  const [copied, setCopied] = useState(false);
  const [reloadNonce, setReloadNonce] = useState(0);
  const copyTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  useEffect(() => () => clearTimeout(copyTimer.current), []);

  useEffect(() => {
    if (!file) return;
    const controller = new AbortController();
    setLoading(true);
    setPreview(null);
    setError(null);
    setImageDims(null);
    setRenderMd(false);
    setCopied(false);

    fetchWorkspaceFilePreview(file.path, controller.signal).then(
      (result) => {
        if (controller.signal.aborted) return;
        setPreview(result);
        setLoading(false);
      },
      (reason: unknown) => {
        if (controller.signal.aborted) return;
        const status = reason instanceof ApiError ? reason.status : -1;
        setError({ status, message: errorMessage(reason) });
        setLoading(false);
      },
    );
    return () => controller.abort();
  }, [file, reloadNonce]);

  useEffect(() => {
    if (preview?.kind !== "image") {
      setImageUrl("");
      return;
    }
    const url = URL.createObjectURL(preview.blob);
    setImageUrl(url);
    return () => {
      URL.revokeObjectURL(url);
    };
  }, [preview]);

  const iconMeta = shown ? fileIconMeta(shown) : null;
  const FileIcon = iconMeta?.icon ?? File;
  const isMd = shown ? isMarkdownFilename(shown.name) : false;
  const downloadHref = shown ? workspaceFileUrl(shown.path, true) : "";
  const totalBytes = preview ? preview.totalBytes : shown?.size;
  const textLines =
    preview?.kind === "text" && preview.content ? preview.content.split("\n").length : 0;

  const handleCopy = async () => {
    if (preview?.kind !== "text") return;
    if (await copyText(preview.content)) {
      setCopied(true);
      clearTimeout(copyTimer.current);
      copyTimer.current = setTimeout(() => setCopied(false), 1600);
      toast("已复制预览内容", "success");
    } else {
      toast("复制失败，请手动选择复制", "danger");
    }
  };

  return (
    <Dialog
      open={!!file}
      variant="drawer"
      size="lg"
      className="ws-preview-drawer"
      initialFocus={false}
      onClose={onClose}
      title={
        shown ? (
          <span className="ws-preview-title">
            <FileIcon
              size={18}
              className={"ws-file-icon kind-" + (iconMeta?.kind ?? "other")}
              aria-hidden="true"
            />
            <span className="truncate">{shown.name}</span>
          </span>
        ) : (
          "文件预览"
        )
      }
      description={
        shown ? (
          <span className="ws-preview-desc">
            <span className="mono truncate" title={shown.path}>
              {shown.path}
            </span>
            <span className="num">
              {formatBytes(totalBytes)}
              {shown.mtime ? " · " + formatRelative(shown.mtime) : ""}
            </span>
          </span>
        ) : undefined
      }
      footer={
        shown && (
          <div className="ws-preview-footer">
            <Button
              variant="danger-ghost"
              size="sm"
              icon={Trash2}
              disabled={busy}
              title={busy ? "命令执行期间不能删除文件" : undefined}
              onClick={() => void onDelete(shown)}
            >
              删除
            </Button>
            <span className="grow" />
            {preview?.kind === "text" && preview.content.length > 0 && (
              <Button
                size="sm"
                icon={copied ? Check : Copy}
                onClick={() => void handleCopy()}
              >
                {copied ? "已复制" : "复制内容"}
              </Button>
            )}
            {error?.status !== 404 && (
              <a
                className="btn btn-primary btn-sm ws-download-link"
                href={downloadHref}
                download={shown.name}
              >
                <Download size={15} aria-hidden="true" />
                下载文件
              </a>
            )}
            <Button size="sm" onClick={onClose}>
              关闭
            </Button>
          </div>
        )
      }
    >
      {loading ? (
        <div className="ws-preview-center">
          <Spinner label="正在读取文件预览…" />
        </div>
      ) : error ? (
        <div className="ws-preview-center">
          {error.status === 413 || error.status === 415 ? (
            <EmptyState
              icon={FileIcon}
              title={
                error.status === 413 ? "图片超出在线预览上限" : "暂不支持在线预览此文件"
              }
              action={
                shown ? (
                  <a
                    className="btn btn-primary ws-download-link"
                    href={downloadHref}
                    download={shown.name}
                  >
                    <Download size={16} aria-hidden="true" />
                    下载文件
                  </a>
                ) : undefined
              }
            >
              {error.message}
            </EmptyState>
          ) : (
            <EmptyState
              icon={CircleAlert}
              title={error.status === 404 ? "文件已不存在" : "无法加载预览"}
              action={
                error.status !== 404 ? (
                  <Button onClick={() => setReloadNonce((n) => n + 1)}>重试</Button>
                ) : undefined
              }
            >
              {error.message}
            </EmptyState>
          )}
        </div>
      ) : preview?.kind === "image" ? (
        <div className="ws-preview-image-wrap">
          <div className="ws-preview-image-stage">
            {imageUrl && (
              <img
                src={imageUrl}
                alt={shown?.name ?? "图片预览"}
                onLoad={(event) => {
                  const img = event.currentTarget;
                  setImageDims({ w: img.naturalWidth, h: img.naturalHeight });
                }}
              />
            )}
          </div>
          <div className="ws-preview-image-meta num muted small">
            <span>{preview.mediaType}</span>
            {imageDims && (
              <>
                <span>·</span>
                <span>
                  {formatNumber(imageDims.w)} × {formatNumber(imageDims.h)} px
                </span>
              </>
            )}
            <span>·</span>
            <span>{formatBytes(preview.totalBytes)}</span>
          </div>
        </div>
      ) : preview?.kind === "text" ? (
        <div className="ws-preview-text-wrap">
          {preview.truncated && (
            <Banner tone="warning" icon={TriangleAlert} title="仅预览前 512 KiB">
              完整文件共 {formatBytes(preview.totalBytes)}，可点击下方「下载文件」获取全文。
            </Banner>
          )}
          {preview.encodingFallback && (
            <Banner tone="neutral" icon={Info}>
              文件包含非 UTF-8 字节，已按容错模式解码显示。
            </Banner>
          )}
          <div className="ws-preview-bar">
            <span className="muted small num">
              {formatNumber(textLines)} 行 · {formatNumber(preview.content.length)} 字符
            </span>
            <span className="grow" />
            {isMd && (
              <Segmented
                size="sm"
                label="文本预览模式"
                value={renderMd ? "rendered" : "source"}
                onChange={(next) => setRenderMd(next === "rendered")}
                options={[
                  { value: "source", label: "原文" },
                  { value: "rendered", label: "渲染" },
                ]}
              />
            )}
            {!renderMd && (
              <Button
                size="sm"
                variant="ghost"
                icon={WrapText}
                className={wrapLines ? "ws-wrap-btn active" : "ws-wrap-btn"}
                aria-pressed={wrapLines}
                onClick={() => setWrapLines((v) => !v)}
              >
                换行
              </Button>
            )}
          </div>
          {preview.content.length === 0 ? (
            <EmptyState icon={FileText} title="空文件" compact>
              文件内容为空（0 B）。
            </EmptyState>
          ) : renderMd ? (
            <div className="ws-preview-md-box">
              <Suspense fallback={<Spinner label="正在渲染 Markdown" />}>
                <MarkdownPreview content={preview.content} />
              </Suspense>
            </div>
          ) : (
            <pre className={"ws-preview-code mono" + (wrapLines ? " is-wrap" : "")}>
              <code>{preview.content}</code>
            </pre>
          )}
        </div>
      ) : null}
    </Dialog>
  );
}

function FilesSection({
  busy,
  refreshSignal,
}: {
  busy: boolean;
  refreshSignal: number;
}) {
  const [path, setPath] = useState("");
  const [files, setFiles] = useState<WorkspaceFile[] | null>(null);
  const [error, setError] = useState("");
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [loading, setLoading] = useState(false);
  const [nextOffset, setNextOffset] = useState<number | null>(null);
  const [total, setTotal] = useState(0);
  const [serverHiddenCount, setServerHiddenCount] = useState(0);
  const [showHidden, setShowHidden] = useState(false);
  const [sortBy, setSortBy] = useState<WorkspaceFileSort>("mtime");
  const [sortOrder, setSortOrder] = useState<WorkspaceSortOrder>("desc");
  const [previewFile, setPreviewFile] = useState<WorkspaceFile | null>(null);
  const lastSelectedCount = useRef(0);
  if (selected.size > 0) lastSelectedCount.current = selected.size;

  const sequence = useRef(0);
  const load = useCallback(
    async (offset = 0) => {
      const requestId = ++sequence.current;
      setLoading(true);
      try {
        const data = await fetchWorkspaceFiles({
          path,
          offset,
          limit: 100,
          sort: sortBy,
          order: sortOrder,
          includeSystem: path === "" ? showHidden : true,
        });
        if (requestId !== sequence.current) return;
        setFiles((current) => (offset ? [...(current ?? []), ...data.files] : data.files));
        if (!offset) {
          const valid = new Set(data.files.map((item) => item.path));
          setSelected((current) =>
            current.size ? new Set([...current].filter((item) => valid.has(item))) : current,
          );
        }
        setNextOffset(data.next_offset);
        setTotal(data.total);
        setServerHiddenCount(data.hidden_system_count ?? 0);
        setError("");
      } catch (reason) {
        if (requestId === sequence.current) setError(errorMessage(reason));
      } finally {
        if (requestId === sequence.current) setLoading(false);
      }
    },
    [path, sortBy, sortOrder, showHidden],
  );

  useEffect(() => {
    setSelected(new Set());
    void load(0);
    return () => {
      sequence.current++;
    };
  }, [load, refreshSignal]);

  const rawFiles = files ?? [];
  const isRoot = path === "";
  const visibleFiles = useMemo(() => {
    if (isRoot || showHidden) return rawFiles;
    return rawFiles.filter((file) => !file.name.startsWith("."));
  }, [rawFiles, isRoot, showHidden]);

  const hiddenCount = isRoot
    ? showHidden
      ? 0
      : serverHiddenCount
    : showHidden
      ? 0
      : rawFiles.length - visibleFiles.length;

  const displayTotal = isRoot
    ? total
    : nextOffset === null
      ? visibleFiles.length
      : Math.max(visibleFiles.length, total - hiddenCount);

  const visiblePaths = useMemo(
    () => new Set(visibleFiles.map((file) => file.path)),
    [visibleFiles],
  );
  useEffect(() => {
    setSelected((current) => {
      if (!current.size) return current;
      const filtered = [...current].filter((item) => visiblePaths.has(item));
      return filtered.length === current.size ? current : new Set(filtered);
    });
  }, [visiblePaths]);

  const parts = path ? path.split("/") : [];
  const allSelected =
    visibleFiles.length > 0 && visibleFiles.every((file) => selected.has(file.path));

  const toggleSelect = (targetPath: string) =>
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(targetPath)) next.delete(targetPath);
      else next.add(targetPath);
      return next;
    });

  const handleSortSelect = (nextSort: WorkspaceFileSort) => {
    if (nextSort === sortBy) return;
    setSortBy(nextSort);
    setSortOrder(defaultOrderFor(nextSort));
  };

  const handleHeaderSort = (field: WorkspaceFileSort) => {
    if (sortBy === field) {
      setSortOrder((prev) => (prev === "asc" ? "desc" : "asc"));
    } else {
      setSortBy(field);
      setSortOrder(defaultOrderFor(field));
    }
  };

  const handleDeletePaths = async (pathsToDelete: string[]) => {
    if (!pathsToDelete.length) return;
    if (await runCleanup("selected", pathsToDelete)) {
      const deletedSet = new Set(pathsToDelete);
      setSelected((current) => {
        const next = new Set([...current].filter((item) => !deletedSet.has(item)));
        return next;
      });
      if (previewFile && deletedSet.has(previewFile.path)) {
        setPreviewFile(null);
      }
      void load(0);
    }
  };

  const SortIndicator = ({ field }: { field: WorkspaceFileSort }) => {
    if (sortBy !== field) return null;
    const Icon = sortOrder === "asc" ? ArrowUp : ArrowDown;
    return <Icon size={12} className="ws-sort-arrow" aria-hidden="true" />;
  };

  return (
    <>
      <section className={"card files-card" + (selected.size > 0 ? " has-selection" : "")}>
        <header className="card-header sticky wrap ws-files-header">
          <nav className="breadcrumb grow" aria-label="当前目录">
            <button
              type="button"
              onClick={() => setPath("")}
              aria-current={!path ? "location" : undefined}
            >
              工作区
            </button>
            {parts.map((part, index) => (
              <span key={index} className="row">
                <ChevronRight size={14} className="muted" aria-hidden="true" />
                <button
                  type="button"
                  onClick={() => setPath(parts.slice(0, index + 1).join("/"))}
                  aria-current={index === parts.length - 1 ? "location" : undefined}
                >
                  {part}
                </button>
              </span>
            ))}
          </nav>
          <div className="ws-files-controls">
            <Tooltip
              content={
                isRoot
                  ? showHidden
                    ? "已显示 .cache、.tmp、.outputs 等系统与隐藏项，点击隐藏"
                    : "点击显示 .cache、.tmp、.outputs 等系统与隐藏项"
                  : showHidden
                    ? "已显示以 . 开头的隐藏项，点击隐藏"
                    : "点击显示以 . 开头的隐藏项"
              }
              side="bottom"
              delayMs={180}
            >
              <button
                type="button"
                className={"ws-hidden-pill" + (showHidden ? " active" : "")}
                aria-pressed={showHidden}
                onClick={() => setShowHidden((v) => !v)}
              >
                {showHidden ? (
                  <Eye size={13} aria-hidden="true" />
                ) : (
                  <EyeOff size={13} aria-hidden="true" />
                )}
                <span>显示隐藏项</span>
                {!showHidden && hiddenCount > 0 && (
                  <span className="ws-hidden-count num">{hiddenCount}</span>
                )}
              </button>
            </Tooltip>
            <Segmented
              size="sm"
              label="文件排序"
              value={sortBy}
              onChange={handleSortSelect}
              options={[
                { value: "mtime", label: "最近修改" },
                { value: "size", label: "大小" },
                { value: "name", label: "名称" },
              ]}
            />
            <IconButton
              icon={RefreshCw}
              size="sm"
              label="刷新文件列表"
              className={loading ? "ws-refresh-spin" : undefined}
              disabled={loading}
              onClick={() => {
                void load(0);
                void workspaceResource.refresh();
              }}
            />
          </div>
        </header>

        {error ? (
          <div className="card-body">
            <Banner
              tone="danger"
              icon={CircleAlert}
              title="无法读取文件列表"
              actions={
                <Button size="sm" onClick={() => void load(0)}>
                  重试
                </Button>
              }
            >
              {error}
            </Banner>
          </div>
        ) : files === null ? (
          <div className="card-body">
            <Spinner label="正在读取文件" />
          </div>
        ) : visibleFiles.length === 0 ? (
          <EmptyState
            icon={FolderOpen}
            title={
              path
                ? hiddenCount > 0
                  ? "仅有隐藏项"
                  : "这个目录是空的"
                : hiddenCount > 0
                  ? "暂无用户文件"
                  : "工作区还是空的"
            }
            compact
            action={
              hiddenCount > 0 ? (
                <Button size="sm" icon={Eye} onClick={() => setShowHidden(true)}>
                  显示隐藏项（{hiddenCount}）
                </Button>
              ) : undefined
            }
          >
            {hiddenCount > 0
              ? isRoot
                ? `当前隐藏了 ${hiddenCount} 个系统目录。`
                : `当前隐藏了 ${hiddenCount} 个隐藏项。`
              : path
                ? ""
                : "Agent 写入的文件、脚本与媒体产物会显示在这里。"}
          </EmptyState>
        ) : (
          <div className="table-wrap">
            <table className="table files">
              <thead>
                <tr>
                  <th className="check-cell">
                    <input
                      type="checkbox"
                      aria-label="全选"
                      checked={allSelected}
                      onChange={() =>
                        setSelected(
                          allSelected ? new Set() : new Set(visibleFiles.map((file) => file.path)),
                        )
                      }
                    />
                  </th>
                  <th aria-sort={sortBy === "name" ? (sortOrder === "asc" ? "ascending" : "descending") : "none"}>
                    <button
                      type="button"
                      className={"ws-th-sort" + (sortBy === "name" ? " active" : "")}
                      onClick={() => handleHeaderSort("name")}
                    >
                      <span>名称</span>
                      <SortIndicator field="name" />
                    </button>
                  </th>
                  <th
                    className="num-cell"
                    aria-sort={sortBy === "mtime" ? (sortOrder === "asc" ? "ascending" : "descending") : "none"}
                  >
                    <button
                      type="button"
                      className={"ws-th-sort is-right" + (sortBy === "mtime" ? " active" : "")}
                      onClick={() => handleHeaderSort("mtime")}
                    >
                      <span>修改时间</span>
                      <SortIndicator field="mtime" />
                    </button>
                  </th>
                  <th
                    className="num-cell"
                    aria-sort={sortBy === "size" ? (sortOrder === "asc" ? "ascending" : "descending") : "none"}
                  >
                    <button
                      type="button"
                      className={"ws-th-sort is-right" + (sortBy === "size" ? " active" : "")}
                      onClick={() => handleHeaderSort("size")}
                    >
                      <span>大小</span>
                      <SortIndicator field="size" />
                    </button>
                  </th>
                  <th className="ws-actions-col">
                    <span className="sr-only">操作</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {visibleFiles.map((file) => {
                  const meta = fileIconMeta(file);
                  const ItemIcon = meta.icon;
                  const isSys = Boolean(file.is_system) || file.name.startsWith(".");
                  return (
                    <tr
                      key={file.path}
                      className={[
                        selected.has(file.path) ? "selected" : "",
                        file.is_dir ? "is-dir" : "is-file",
                        isSys ? "is-system" : "",
                      ]
                        .filter(Boolean)
                        .join(" ")}
                      onClick={(event) => {
                        if ((event.target as HTMLElement).closest("input, button, a")) return;
                        if (file.is_dir) setPath(file.path);
                        else setPreviewFile(file);
                      }}
                    >
                      <td className="check-cell">
                        <input
                          type="checkbox"
                          aria-label={"选择 " + file.name}
                          checked={selected.has(file.path)}
                          onChange={() => toggleSelect(file.path)}
                        />
                      </td>
                      <td>
                        <button
                          type="button"
                          className="file-name"
                          onClick={() => {
                            if (file.is_dir) setPath(file.path);
                            else setPreviewFile(file);
                          }}
                        >
                          <ItemIcon
                            size={16}
                            className={"ws-file-icon kind-" + meta.kind}
                            aria-hidden="true"
                          />
                          <span className="file-name-label">{file.name}</span>
                          {file.is_system && <span className="ws-sys-tag">系统</span>}
                        </button>
                      </td>
                      <td className="num-cell num muted small">
                        {file.mtime ? formatRelative(file.mtime) : "—"}
                      </td>
                      <td className="num-cell num secondary">
                        {file.is_dir ? "—" : formatBytes(file.size)}
                      </td>
                      <td className="ws-row-actions">
                        <span className="ws-row-actions-inner">
                          {!file.is_dir && (
                            <a
                              href={workspaceFileUrl(file.path, true)}
                              download={file.name}
                              className="icon-btn icon-btn-sm"
                              aria-label={"下载 " + file.name}
                              title="下载文件"
                              onClick={(event) => event.stopPropagation()}
                            >
                              <Download size={14} aria-hidden="true" />
                            </a>
                          )}
                          <IconButton
                            icon={Trash2}
                            size="sm"
                            tone="danger"
                            label={"删除 " + file.name}
                            disabled={busy}
                            title={busy ? "命令执行期间不能删除" : "删除"}
                            onClick={(event) => {
                              event.stopPropagation();
                              void handleDeletePaths([file.path]);
                            }}
                          />
                        </span>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        {!error && files !== null && (visibleFiles.length > 0 || hiddenCount > 0) && (
          <footer className="card-footer ws-files-footer">
            <span className="muted small num">
              {nextOffset !== null
                ? `已加载 ${formatNumber(visibleFiles.length)} / 共 ${formatNumber(displayTotal)} 项`
                : `共 ${formatNumber(displayTotal)} 项`}
            </span>
            {!showHidden && hiddenCount > 0 && (
              <button
                type="button"
                className="ws-hidden-hint num"
                onClick={() => setShowHidden(true)}
              >
                {isRoot
                  ? `已隐藏 ${formatNumber(hiddenCount)} 个系统目录`
                  : `已隐藏 ${formatNumber(hiddenCount)} 个隐藏项`}
              </button>
            )}
            <span className="grow" />
            {nextOffset !== null && (
              <Button size="sm" loading={loading} onClick={() => void load(nextOffset)}>
                加载下一页
              </Button>
            )}
          </footer>
        )}
      </section>

      <div
        className={"ws-bulk-bar" + (selected.size > 0 ? " is-visible" : "")}
        role="region"
        aria-label="批量操作"
        aria-hidden={selected.size === 0 || undefined}
        inert={selected.size === 0 ? true : undefined}
      >
        <span className="ws-bulk-count num">
          已选 <strong>{formatNumber(selected.size || lastSelectedCount.current)}</strong> 项
        </span>
        <span className="ws-bulk-sep" aria-hidden="true" />
        <Button size="sm" variant="ghost" onClick={() => setSelected(new Set())}>
          取消全选
        </Button>
        <Button
          size="sm"
          variant="danger"
          icon={Trash2}
          disabled={busy}
          title={busy ? "工作区正在执行命令，请先停止后再批量删除" : undefined}
          onClick={() => void handleDeletePaths([...selected])}
        >
          删除所选
        </Button>
      </div>

      <FilePreviewDrawer
        file={previewFile}
        busy={busy}
        onClose={() => setPreviewFile(null)}
        onDelete={async (target) => {
          await handleDeletePaths([target.path]);
        }}
      />
    </>
  );
}

function StorageCard({
  data,
  onMutated,
}: {
  data: WorkspaceStatus;
  onMutated: () => void;
}) {
  const used = data.used_bytes;
  const maxBytes = data.max_bytes;
  const breakdown = data.breakdown;
  const userBytes = breakdown ? breakdown.user_bytes : null;
  const cacheBytes = breakdown ? breakdown.cache_bytes : null;
  const tempBytes = breakdown ? breakdown.temp_bytes : null;
  const usedTotal = breakdown
    ? breakdown.user_bytes + breakdown.cache_bytes + breakdown.temp_bytes
    : (used ?? 0);
  const ratio = maxBytes > 0 ? usedTotal / maxBytes : 0;
  const pct = Math.round(ratio * 100);
  const remainingBytes = Math.max(0, maxBytes - usedTotal);
  const overBytes = Math.max(0, usedTotal - maxBytes);

  const segments: SegmentedBarSegment[] = breakdown
    ? [
        {
          key: "user",
          label: "用户文件",
          value: breakdown.user_bytes,
          tone: "accent",
          detail: formatBytes(breakdown.user_bytes),
        },
        {
          key: "cache",
          label: "依赖缓存",
          value: breakdown.cache_bytes,
          tone: "purple",
          detail: formatBytes(breakdown.cache_bytes),
        },
        {
          key: "temp",
          label: "临时与日志",
          value: breakdown.temp_bytes,
          tone: "warning",
          detail: formatBytes(breakdown.temp_bytes),
        },
      ]
    : [
        {
          key: "used",
          label: "已用空间",
          value: used ?? 0,
          tone:
            ratio >= 0.9 || data.over_limit
              ? "danger"
              : ratio >= 0.75
                ? "warning"
                : "accent",
          detail: formatBytes(used),
        },
      ];

  const handleCleanupAction = async (mode: "temp" | "cache" | "all") => {
    if (await runCleanup(mode)) onMutated();
  };

  const handleStop = async () => {
    const accepted = await confirm({
      title: "停止正在执行的命令？",
      message: "当前运行的子进程会被终止，已经写入工作区的文件保留。",
      confirmLabel: "停止执行",
      danger: true,
    });
    if (!accepted) return;
    try {
      await post("/api/workspace/cancel");
      toast("已停止执行", "success");
      void workspaceResource.refresh();
    } catch (error) {
      toast(errorMessage(error), "danger");
    }
  };

  const cacheEmpty = cacheBytes !== null && cacheBytes <= 0;
  const tempEmpty = tempBytes !== null && tempBytes <= 0;

  return (
    <section className="card ws-storage-card">
      <header className="card-header wrap">
        <div className="ws-storage-head-left grow">
          <div className="ws-storage-headline">
            <strong className="ws-storage-used num">{formatBytes(used)}</strong>
            <span className="muted num">/ {formatBytes(maxBytes)}</span>
            {used !== null && maxBytes > 0 && (
              <span
                className={
                  "ws-storage-pct num" +
                  (ratio >= 0.9 || data.over_limit
                    ? " is-danger"
                    : ratio >= 0.75
                      ? " is-warning"
                      : "")
                }
              >
                {pct}%
              </span>
            )}
          </div>
          {data.reason && (
            <p className={"small" + (data.over_limit ? " danger-text" : " muted")}>
              {data.reason}
            </p>
          )}
        </div>
        <div className="ws-storage-head-actions">
          {data.busy && (
            <Button size="sm" variant="danger" icon={CircleStop} onClick={() => void handleStop()}>
              停止执行
            </Button>
          )}
          <Menu
            label="更多工作区操作"
            items={[
              {
                label: "清空工作区",
                icon: Trash2,
                danger: true,
                disabled: data.busy,
                onSelect: () => void handleCleanupAction("all"),
              },
            ]}
          />
        </div>
      </header>
      <div className="card-body stack ws-storage-body">
        <SegmentedBar
          ariaLabel="工作区空间分布"
          segments={segments}
          max={maxBytes}
          height={8}
        />
        <div className="ws-storage-legend" aria-label="空间构成图例">
          {breakdown ? (
            <>
              <span className="ws-legend-item">
                <span className="ws-legend-dot is-accent" aria-hidden="true" />
                <span className="ws-legend-label">用户文件</span>
                <span className="ws-legend-val num">{formatBytes(userBytes)}</span>
              </span>
              <span className="ws-legend-item">
                <span className="ws-legend-dot is-purple" aria-hidden="true" />
                <span className="ws-legend-label">依赖缓存</span>
                <span className="ws-legend-val num">{formatBytes(cacheBytes)}</span>
              </span>
              <span className="ws-legend-item">
                <span className="ws-legend-dot is-warning" aria-hidden="true" />
                <span className="ws-legend-label">临时与日志</span>
                <span className="ws-legend-val num">{formatBytes(tempBytes)}</span>
              </span>
              <span className="ws-legend-item">
                <span
                  className={"ws-legend-dot" + (overBytes > 0 ? " is-danger" : " is-free")}
                  aria-hidden="true"
                />
                <span className="ws-legend-label">{overBytes > 0 ? "超出预算" : "剩余"}</span>
                <span className={"ws-legend-val num" + (overBytes > 0 ? " danger-text" : "")}>
                  {formatBytes(overBytes > 0 ? overBytes : remainingBytes)}
                </span>
              </span>
            </>
          ) : (
            <>
              <span className="ws-legend-item">
                <span className="ws-legend-dot is-accent" aria-hidden="true" />
                <span className="ws-legend-label">已用</span>
                <span className="ws-legend-val num">{formatBytes(used)}</span>
              </span>
              <span className="ws-legend-item">
                <span className="ws-legend-dot is-free" aria-hidden="true" />
                <span className="ws-legend-label">剩余</span>
                <span className="ws-legend-val num">{formatBytes(remainingBytes)}</span>
              </span>
            </>
          )}
        </div>
        <div className="ws-storage-actions">
          <Button
            size="sm"
            icon={Eraser}
            disabled={data.busy || cacheEmpty}
            title={
              data.busy
                ? "命令执行期间不能清理缓存"
                : cacheEmpty
                  ? "当前无依赖缓存可清理"
                  : "清理 .cache 目录中的依赖缓存"
            }
            onClick={() => void handleCleanupAction("cache")}
          >
            <span>清理缓存</span>
            {cacheBytes !== null && (
              <span className="ws-clean-bytes num">· {formatBytes(cacheBytes)}</span>
            )}
          </Button>
          <Button
            size="sm"
            icon={Sparkles}
            disabled={data.busy || tempEmpty}
            title={
              data.busy
                ? "命令执行期间不能清理临时文件"
                : tempEmpty
                  ? "当前无临时文件或日志可清理"
                  : "清理 .tmp、.scratch 与 .outputs"
            }
            onClick={() => void handleCleanupAction("temp")}
          >
            <span>清理临时与日志</span>
            {tempBytes !== null && (
              <span className="ws-clean-bytes num">· {formatBytes(tempBytes)}</span>
            )}
          </Button>
          {data.busy && (
            <span className="muted small">命令执行期间暂停批量清理。</span>
          )}
          {!!data.queued && (
            <span className="muted small num">另有 {data.queued} 项命令排队中。</span>
          )}
        </div>
      </div>
    </section>
  );
}

function WorkspaceOverview({
  status,
}: {
  status: ReturnType<typeof useResource<WorkspaceStatus>>;
}) {
  const [refreshSignal, setRefreshSignal] = useState(0);
  const data = status.data;
  if (!data) {
    return status.error ? (
      <Banner tone="danger" icon={CircleAlert} title="无法读取工作区状态">
        {status.error}
      </Banner>
    ) : (
      <Spinner label="正在检查工作区状态" />
    );
  }
  return (
    <div className="stack">
      {data.configuration_notice && (
        <Banner tone="warning" icon={CircleAlert}>
          {data.configuration_notice}
        </Banner>
      )}
      <StorageCard
        data={data}
        onMutated={() => setRefreshSignal((value) => value + 1)}
      />
      <FilesSection busy={data.busy} refreshSignal={refreshSignal} />
    </div>
  );
}

function WorkspaceSettings() {
  const state = useConfig();
  const enabled = object(state.draft.workspace).enabled === true;
  const id = fieldId(["workspace", "enabled"]);
  const hasWorkspaceIssue = state.issues.some((issue) => issue.path[0] === "workspace");
  const [peekDisabled, setPeekDisabled] = useState(false);

  useEffect(() => {
    if (enabled) setPeekDisabled(false);
  }, [enabled]);

  const showFields = enabled || peekDisabled || hasWorkspaceIssue;

  return (
    <section className="card ws-settings-card">
      <header className="card-header ws-settings-head">
        <div className="grow">
          <div className="ws-settings-title-row">
            <h2>共享工作区</h2>
            <Badge tone={enabled ? "success" : "neutral"}>
              {enabled ? "已启用" : "已停用"}
            </Badge>
          </div>
          <p className="card-subtitle">
            启用后，已授权会话可持久化读写工作区文件并执行命令；保存后立即生效。
          </p>
        </div>
        <label className="switch-label" htmlFor={id}>
          <Switch
            id={id}
            checked={enabled}
            label="启用共享工作区"
            onChange={async (next) => {
              if (
                !next &&
                !(await confirm({
                  title: "停用共享工作区？",
                  message: "停用后 Agent 不能再读写工作区或执行命令，已有文件仍会保留在磁盘。",
                  confirmLabel: "停用",
                  danger: true,
                }))
              ) {
                return;
              }
              change(["workspace", "enabled"], next);
            }}
          />
        </label>
      </header>

      {!enabled && (
        <div className="ws-settings-disabled-bar">
          <span className="muted small">
            工作区已停用，以下 {workspaceSection.fields.length} 项目录与执行限制暂不生效，已有文件保留。
          </span>
          {!hasWorkspaceIssue && (
            <Button
              size="sm"
              variant="ghost"
              onClick={() => setPeekDisabled((prev) => !prev)}
            >
              {peekDisabled ? "收起参数" : `查看 ${workspaceSection.fields.length} 项参数`}
            </Button>
          )}
        </div>
      )}

      <div
        className={"ws-settings-collapse" + (showFields ? " is-open" : "")}
        aria-hidden={!showFields || undefined}
        inert={!showFields ? true : undefined}
      >
        <div className="ws-settings-collapse-inner">
          <div className={"ws-settings-fields" + (!enabled ? " is-dimmed" : "")}>
            <ConfigSection def={workspaceSection} base={["workspace"]} plain />
          </div>
        </div>
      </div>
    </section>
  );
}

export function WorkspacePage({ view }: { view: "overview" | "settings" }) {
  const state = useConfig();
  const enabled = object(state.draft.workspace).enabled === true;
  const status = useResource(workspaceResource, enabled ? 15_000 : 0);
  const data = status.data;

  const badge = !enabled
    ? { text: "未启用", tone: "neutral" as const }
    : !data
      ? null
      : !data.available
        ? { text: "不可用", tone: "danger" as const }
        : data.over_limit
          ? { text: "空间已满", tone: "warning" as const }
          : data.busy
            ? {
                text:
                  data.active_count && data.active_count > 1
                    ? `执行中（${data.active_count}）`
                    : "执行中",
                tone: "accent" as const,
              }
            : { text: "可用", tone: "success" as const };

  return (
    <DetailPane
      className="ws-detail-pane"
      stack
      header={
        <DetailHeader
          avatar={<QQAvatar kind="icon" icon={FolderOpen} name="共享工作区" size="md" />}
          title="共享工作区"
          badges={badge ? <Badge tone={badge.tone}>{badge.text}</Badge> : undefined}
          save={view === "settings"}
          subtitle={
            enabled && data?.root ? (
              <span className="mono">{data.root}</span>
            ) : !enabled ? (
              "当前已停用"
            ) : undefined
          }
        />
      }
      pinnedFlush
      pinned={
        <div className="ws-tabs-bar">
          <Tabs
            className="ws-tabs"
            label="工作区页面"
            value={view}
            onChange={(next) =>
              void navigate(next === "settings" ? "/workspace/settings" : "/workspace")
            }
            items={[
              { id: "overview", label: "文件与空间" },
              { id: "settings", label: "工作区设置" },
            ]}
          />
        </div>
      }
    >
      {view === "settings" ? (
        <WorkspaceSettings />
      ) : enabled ? (
        <WorkspaceOverview status={status} />
      ) : (
        <EmptyState
          icon={FolderOpen}
          title="共享工作区未启用"
          action={
            <Button variant="primary" onClick={() => void navigate("/workspace/settings")}>
              前往工作区设置
            </Button>
          }
        >
          在「工作区设置」中开启后，即可在此查看空间占比、浏览与预览工作区文件。
        </EmptyState>
      )}
    </DetailPane>
  );
}
