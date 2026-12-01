import { conversationEntries } from "../schema/fields";
import { conversationRoute, groupTitle } from "./conversations";
import { getAt, object } from "./types";
import type { GroupInfo, Json, ObjectValue, Path } from "./types";

/** 可在会话之间复制或批量应用的配置模块；默认全选。 */
export interface ConversationCopyPart {
  id: string;
  label: string;
  description: string;
}

export const conversationCopyParts: ConversationCopyPart[] = [
  {
    id: "wake_limits",
    label: "唤醒与跨会话",
    description: "唤醒关键词、允许 @全体成员、跨会话私聊与可操作群",
  },
  {
    id: "prompts",
    label: "提示词与知识库",
    description: "人格提示词文件与知识库文件列表",
  },
  {
    id: "model",
    label: "会话模型与回落链",
    description: "主模型、备用回落模型链、思考等级、上下文预算与输入类型",
  },
  {
    id: "context",
    label: "上下文与闲时压缩",
    description: "压缩触发/目标比例、工具溢写上限、冷缓存瘦身与闲时深度压缩",
  },
  {
    id: "subagent",
    label: "子代理调度与模型",
    description: "子代理并发上限、默认步数/超时、停滞阈值及独立子代理模型链",
  },
  {
    id: "permissions",
    label: "能力权限与参数限制",
    description: "能力分类开关、单项工具授权与工具参数限制",
  },
];

/** 把来源会话中所选模块的配置写到各目标会话。 */
export function conversationChanges(
  source: ObjectValue,
  sourceBase: Path,
  targets: Path[],
  parts: string[],
): [Path, Json][] {
  const changes: [Path, Json][] = [];
  const pushAll = (relative: Path) => {
    const value = getAt(source, relative);
    if (value === undefined) return;
    for (const target of targets) {
      changes.push([[...target, ...relative], structuredClone(value)]);
    }
  };

  if (parts.includes("wake_limits")) {
    const policy = object(source.policy);
    for (const target of targets) {
      if (sourceBase[0] === "groups" && target[0] === "groups") {
        if (source.keywords !== undefined) {
          changes.push([[...target, "keywords"], structuredClone(source.keywords)]);
        }
        if (policy.allow_at_all !== undefined) {
          changes.push([[...target, "policy", "allow_at_all"], Boolean(policy.allow_at_all)]);
        }
      }
      if (policy.cross_private !== undefined) {
        changes.push([[...target, "policy", "cross_private"], Boolean(policy.cross_private)]);
      }
      if (Array.isArray(policy.cross_groups)) {
        const ownGroup = target[0] === "groups" ? String(target[1]) : "";
        const crossGroups = policy.cross_groups.map(String).filter((item) => item !== ownGroup);
        changes.push([[...target, "policy", "cross_groups"], crossGroups]);
      }
    }
  }

  if (parts.includes("prompts")) {
    pushAll(["persona_file"]);
    pushAll(["knowledge_files"]);
  }

  if (parts.includes("model")) {
    pushAll(["model"]);
    pushAll(["fallback_models"]);
  }

  if (parts.includes("context")) {
    pushAll(["context"]);
  }

  if (parts.includes("subagent")) {
    pushAll(["subagent"]);
  }

  if (parts.includes("permissions")) {
    pushAll(["policy", "categories"]);
    pushAll(["policy", "tools"]);
    pushAll(["policy", "parameters"]);
  }

  return changes;
}

/** 会话是否选好了会话模型；与服务端一致：服务商存在且模型名称非空。 */
export function hasSessionModel(config: ObjectValue, conversation: ObjectValue): boolean {
  const model = object(conversation.model);
  return (
    typeof model.provider === "string" &&
    Object.hasOwn(object(config.providers), model.provider) &&
    typeof model.name === "string" &&
    model.name.trim() !== ""
  );
}

export interface ConversationRef {
  base: Path;
  kind: "group" | "private";
  id: string;
  label: string;
  route: string;
}

/** 配置中的全部会话，带显示名和会话页地址。 */
export function conversationRefs(
  config: ObjectValue,
  groups: Map<string, GroupInfo>,
): ConversationRef[] {
  return conversationEntries(config).map(([base]) => {
    const kind = base[0] === "private" ? "private" : "group";
    const id = kind === "group" ? String(base[1]) : "";
    return {
      base,
      kind,
      id,
      label: kind === "private" ? "私聊" : groupTitle(id, groups),
      route: conversationRoute(kind, id),
    };
  });
}

export interface ProviderUse extends ConversationRef {
  parts: string[];
}

function listUsesProvider(raw: Json | undefined, provider: string): boolean {
  return Array.isArray(raw) && raw.some((item) => object(item).provider === provider);
}

/** 引用某个服务商的会话，以及引用它的具体位置。 */
export function providerUsage(
  config: ObjectValue,
  provider: string,
  groups: Map<string, GroupInfo>,
): ProviderUse[] {
  const uses: ProviderUse[] = [];
  for (const ref of conversationRefs(config, groups)) {
    const conversation = getAt(config, ref.base);
    const parts = [
      ...(getAt(conversation, ["model", "provider"]) === provider ? ["会话模型"] : []),
      ...(listUsesProvider(getAt(conversation, ["fallback_models"]), provider)
        ? ["回落模型"]
        : []),
      ...(getAt(conversation, ["context", "idle_compaction", "model", "provider"]) === provider ||
      listUsesProvider(
        getAt(conversation, ["context", "idle_compaction", "fallback_models"]),
        provider,
      )
        ? ["压缩模型"]
        : []),
      ...(getAt(conversation, ["subagent", "model", "provider"]) === provider ||
      listUsesProvider(getAt(conversation, ["subagent", "fallback_models"]), provider)
        ? ["子代理模型"]
        : []),
    ];
    if (parts.length) uses.push({ ...ref, parts });
  }
  return uses;
}

/** 引用某个提示词或知识库文件的会话。 */
export function promptUsage(
  config: ObjectValue,
  filePath: string,
  groups: Map<string, GroupInfo>,
): ProviderUse[] {
  const uses: ProviderUse[] = [];
  for (const ref of conversationRefs(config, groups)) {
    const conversation = object(getAt(config, ref.base));
    const knowledge = Array.isArray(conversation.knowledge_files)
      ? conversation.knowledge_files.map(String)
      : [];
    const parts = [
      ...(conversation.persona_file === filePath ? ["人格"] : []),
      ...(knowledge.includes(filePath) ? ["知识库"] : []),
    ];
    if (parts.length) uses.push({ ...ref, parts });
  }
  return uses;
}
