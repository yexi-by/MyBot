import { useMemo } from "react";
import { Sparkles } from "lucide-react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

const BLOCK_HEADER_RE = /^([>|])([1-9]?)([+-]?)(?:\s+#.*)?$/;
const KEY_LINE_RE = /^([A-Za-z0-9_-]+)\s*:(.*)$/;

function stripQuotes(value: string): string {
  const text = value.trim();
  if (
    text.length >= 2 &&
    text[0] === text[text.length - 1] &&
    (text[0] === "'" || text[0] === '"')
  ) {
    return text.slice(1, -1).trim();
  }
  return text;
}

function foldBlockLines(lines: string[]): string {
  const paragraphs: string[] = [];
  let current: string[] = [];
  for (const line of lines) {
    if (!line) {
      if (current.length) {
        paragraphs.push(current.join(" "));
        current = [];
      }
      paragraphs.push("");
    } else if (/^\s/.test(line)) {
      if (current.length) {
        paragraphs.push(current.join(" "));
        current = [];
      }
      paragraphs.push(line);
    } else {
      current.push(line);
    }
  }
  if (current.length) paragraphs.push(current.join(" "));

  const result: string[] = [];
  let idx = 0;
  while (idx < paragraphs.length) {
    if (paragraphs[idx] === "") {
      let blanks = 0;
      while (idx < paragraphs.length && paragraphs[idx] === "") {
        blanks++;
        idx++;
      }
      if (result.length && idx < paragraphs.length) {
        result.push("\n".repeat(blanks + 1));
      }
    } else {
      if (result.length && !result[result.length - 1].endsWith("\n")) {
        result.push("\n");
      }
      result.push(paragraphs[idx]);
      idx++;
    }
  }
  return result.join("");
}

function parseFrontmatterLines(headerLines: string[]): [string, string][] {
  const entries: [string, string][] = [];
  const indexByKey = new Map<string, number>();
  const setEntry = (key: string, value: string) => {
    const existing = indexByKey.get(key);
    if (existing !== undefined) entries[existing] = [key, value];
    else {
      indexByKey.set(key, entries.length);
      entries.push([key, value]);
    }
  };

  let idx = 0;
  const total = headerLines.length;
  while (idx < total) {
    const raw = headerLines[idx].replace(/\r$/, "");
    const stripped = raw.trim();
    idx++;
    if (!stripped || stripped.startsWith("#") || /^\s/.test(raw)) continue;
    const match = KEY_LINE_RE.exec(raw);
    if (!match) continue;
    const key = match[1].trim().toLowerCase();
    const rest = match[2].trim();
    const blockMatch = BLOCK_HEADER_RE.exec(rest);
    if (blockMatch) {
      const [, style, indentHint, chomp] = blockMatch;
      const blockRaw: string[] = [];
      while (idx < total) {
        const next = headerLines[idx].replace(/\r$/, "");
        if (next.trim() === "") {
          blockRaw.push("");
          idx++;
          continue;
        }
        if (/^\s/.test(next)) {
          blockRaw.push(next);
          idx++;
          continue;
        }
        break;
      }
      const indents = blockRaw
        .filter((line) => line.length > 0)
        .map((line) => line.length - line.replace(/^ +/, "").length);
      const indent = indentHint
        ? Number(indentHint)
        : indents.length
          ? Math.min(...indents)
          : 0;
      const dedented = blockRaw.map((line) =>
        line.length >= indent ? line.slice(indent) : line.replace(/^ +/, ""),
      );
      while (chomp !== "+" && dedented.length && dedented[dedented.length - 1] === "") {
        dedented.pop();
      }
      const value = style === ">" ? foldBlockLines(dedented) : dedented.join("\n");
      setEntry(key, chomp !== "+" ? value.trim() : value.replace(/ +$/, ""));
      continue;
    }

    const parts = rest ? [rest] : [];
    while (idx < total) {
      const next = headerLines[idx].replace(/\r$/, "");
      if (next.trim() === "") {
        const firstQuote = parts[0]?.[0];
        if (
          parts.length &&
          (firstQuote === "'" || firstQuote === '"') &&
          !parts[parts.length - 1].endsWith(firstQuote)
        ) {
          parts.push("");
          idx++;
          continue;
        }
        break;
      }
      if (/^\s/.test(next)) {
        parts.push(next.trim());
        idx++;
        continue;
      }
      break;
    }
    const joined = parts.filter((part) => part !== "").join(" ");
    setEntry(key, stripQuotes(joined));
  }
  return entries;
}

interface ParsedMarkdown {
  frontmatter: [string, string][] | null;
  body: string;
}

function splitFrontmatter(content: string): ParsedMarkdown {
  const normalized = content.replace(/^\ufeff/, "");
  if (!normalized.startsWith("---\n") && !normalized.startsWith("---\r\n")) {
    return { frontmatter: null, body: normalized };
  }
  const lines = normalized.split("\n");
  let endIdx = -1;
  for (let i = 1; i < lines.length; i++) {
    if (lines[i].replace(/\r$/, "").trim() === "---") {
      endIdx = i;
      break;
    }
  }
  if (endIdx < 0) return { frontmatter: null, body: normalized };
  const entries = parseFrontmatterLines(lines.slice(1, endIdx));
  if (!entries.length) return { frontmatter: null, body: normalized };
  const body = lines
    .slice(endIdx + 1)
    .join("\n")
    .replace(/^(?:\r?\n)+/, "");
  return { frontmatter: entries, body };
}

export default function MarkdownPreview({ content }: { content: string }) {
  const parsed = useMemo(() => splitFrontmatter(content), [content]);
  const metaMap = useMemo(() => {
    if (!parsed.frontmatter) return null;
    return new Map(parsed.frontmatter);
  }, [parsed.frontmatter]);

  const skillName = metaMap?.get("name") ?? "";
  const skillDescription = metaMap?.get("description") ?? "";
  const extraEntries = useMemo(
    () =>
      (parsed.frontmatter ?? []).filter(
        ([key, val]) => key !== "name" && key !== "description" && val !== "",
      ),
    [parsed.frontmatter],
  );
  const isSkillCard = Boolean(skillName || skillDescription);

  return (
    <div className="markdown-preview">
      {parsed.frontmatter && (
        <aside className="md-frontmatter-card" aria-label="技能索引信息">
          <div className="md-frontmatter-head">
            <span className="md-frontmatter-tag">
              <Sparkles size={13} aria-hidden="true" />
              <span>{isSkillCard ? "技能索引" : "文档元信息"}</span>
            </span>
            {skillName && <strong className="md-frontmatter-name">{skillName}</strong>}
          </div>
          {skillDescription && <p className="md-frontmatter-desc">{skillDescription}</p>}
          {extraEntries.length > 0 && (
            <dl className="md-frontmatter-extra">
              {extraEntries.map(([key, value]) => (
                <div key={key} className="md-frontmatter-kv">
                  <dt className="mono">{key}</dt>
                  <dd>{value}</dd>
                </div>
              ))}
            </dl>
          )}
        </aside>
      )}
      <ReactMarkdown remarkPlugins={[remarkGfm]}>{parsed.body}</ReactMarkdown>
    </div>
  );
}
