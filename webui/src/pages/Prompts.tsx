import {
  BookOpen,
  ChevronDown,
  FilePlus,
  FileText,
  Sparkles,
  UserRound,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Dialog } from "../components/Dialog";
import { FileEditor } from "../components/FileEditor";
import {
  Badge,
  Button,
  EmptyState,
  IconButton,
  Popover,
  Segmented,
  StatusDot,
} from "../components/primitives";
import {
  DetailHeader,
  DetailPane,
  MasterDetail,
  QQAvatar,
  SearchInput,
} from "../components/shell";
import { ApiError, errorMessage, put } from "../lib/api";
import { useConfig } from "../lib/config";
import { promptUsage } from "../lib/models";
import type { PromptUse } from "../lib/models";
import { linkHandler, navigate } from "../lib/navigation";
import { filesResource, useGroupNames, useResource } from "../lib/resource";
import { toast, useMediaQuery } from "../lib/ui";
import { conversationEntries } from "../schema/fields";

const enc = encodeURIComponent;
const isText = (path: string) => /\.(md|txt)$/i.test(path);
const isSkillFile = (path: string) => /^skills\/([^/]+\.md|[^/]+\/SKILL\.md)$/i.test(path);

type NewFileKind = "persona" | "knowledge" | "skill";

const newFileKindOptions: { value: NewFileKind; label: string }[] = [
  { value: "persona", label: "人格" },
  { value: "knowledge", label: "知识库" },
  { value: "skill", label: "技能" },
];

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
    hint: "自动存入 skills/ 目录并生成 Frontmatter 索引模板",
  },
};

function resolvePromptPath(kind: NewFileKind, rawName: string): string {
  const cleaned = rawName.trim();
  if (!cleaned) return "";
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
): { resolved: string; error: string } {
  const trimmed = rawName.trim();
  if (!trimmed) return { resolved: "", error: "请输入文件名" };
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
      error: "技能须为 skills/<名称>.md 或 skills/<目录>/SKILL.md",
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
  onClose,
}: {
  open: boolean;
  existing: readonly string[];
  onClose: () => void;
}) {
  const [kind, setKind] = useState<NewFileKind>("persona");
  const [name, setName] = useState("");
  const [touched, setTouched] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (open) {
      setKind("persona");
      setName("");
      setTouched(false);
      setSubmitting(false);
    }
  }, [open]);

  const { resolved, error } = useMemo(
    () => validatePromptPath(kind, name, existing),
    [kind, name, existing],
  );
  const meta = newFileMeta[kind];

  const submit = async () => {
    setTouched(true);
    if (!resolved || error || submitting) return;
    setSubmitting(true);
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
    onClose();
    void navigate("/prompts?path=" + enc(resolved));
    toast("已创建 " + resolved, "success");
  };

  return (
    <Dialog
      open={open}
      size="sm"
      title="新建文件"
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
          <span className="field-label">文件类型</span>
          <Segmented
            label="文件类型"
            value={kind}
            options={newFileKindOptions}
            onChange={(next) => {
              setKind(next);
              setTouched(false);
            }}
          />
        </div>
        <label className="prompt-create-field">
          <span className="field-label">文件名</span>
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
                  将创建 <code className="mono">{resolved}</code>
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
  missing = false,
}: {
  path: string;
  selected: boolean;
  icon: LucideIcon;
  sub?: string;
  count?: number;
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

export function PromptsPage({ path }: { path: string }) {
  const state = useConfig();
  const groups = useGroupNames();
  const files = useResource(filesResource);
  const wide = useMediaQuery("(min-width: 768px)");
  const [query, setQuery] = useState("");
  const [createOpen, setCreateOpen] = useState(false);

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

  const text = query.trim().toLowerCase();
  const visibleFiles = allFiles.filter((file) => !text || file.toLowerCase().includes(text));
  const skillFiles = visibleFiles.filter((file) => isSkillFile(file));
  const inUseFiles = visibleFiles.filter(
    (file) => !isSkillFile(file) && (usageMap.get(file)?.length ?? 0) > 0,
  );
  const unusedFiles = visibleFiles.filter(
    (file) => !isSkillFile(file) && (usageMap.get(file)?.length ?? 0) === 0,
  );
  const defaultFile =
    allFiles.find((file) => (usageMap.get(file)?.length ?? 0) > 0) ?? allFiles[0] ?? "";
  const selected = path || (wide ? defaultFile : "");
  const selectedIsSkill = selected ? isSkillFile(selected) : false;
  const selectedMissing = selected ? isMissing(selected) : false;
  const uses = selected
    ? (usageMap.get(selected) ?? promptUsage(state.draft, selected, groups))
    : [];
  const usedAsPersona = uses.some((use) => use.parts.includes("人格"));
  const usedAsKnowledge = uses.some((use) => use.parts.includes("知识库"));
  const onNew = () => setCreateOpen(true);

  return (
    <>
      <MasterDetail
        label="提示词文件"
        hasDetail={!!path}
        list={
          <>
            <div className="md-list-head">
              <div className="md-list-search-row">
                <SearchInput
                  value={query}
                  onChange={setQuery}
                  placeholder="搜索文件名"
                  label="搜索提示词文件"
                />
                <IconButton
                  icon={FilePlus}
                  label="新建文件"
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
              <li className="md-section">技能规范 · {skillFiles.length}</li>
              {skillFiles.length ? (
                skillFiles.map((file) => (
                  <FileItem
                    key={file}
                    path={file}
                    selected={selected === file}
                    icon={Sparkles}
                    missing={isMissing(file)}
                  />
                ))
              ) : (
                <li className="md-empty muted">暂无技能文件</li>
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
        {selected ? (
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
                    {selectedIsSkill && <Badge tone="accent">技能规范</Badge>}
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
                title="提示词"
                actions={
                  <Button size="sm" icon={FilePlus} onClick={onNew}>
                    新建文件
                  </Button>
                }
              />
            }
          >
            <EmptyState
              icon={FileText}
              title="选择一个文件"
              action={
                <Button icon={FilePlus} onClick={onNew}>
                  新建文件
                </Button>
              }
            >
              在左侧选择人格、知识库或技能文件开始编辑。
            </EmptyState>
          </DetailPane>
        )}
      </MasterDetail>
      <CreatePromptDialog
        open={createOpen}
        existing={files.data ?? []}
        onClose={() => setCreateOpen(false)}
      />
    </>
  );
}
