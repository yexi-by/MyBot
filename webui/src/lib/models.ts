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
    description: "关键词、@全体与跨群范围",
  },
  {
    id: "prompts",
    label: "提示词与知识库",
    description: "人格文件与注入资料列表",
  },
  {
    id: "model",
    label: "会话模型与回落链",
    description: "主备模型、思考等级与预算",
  },
  {
    id: "context",
    label: "上下文与缓存",
    description: "压缩阈值、转存与瘦身",
  },
  {
    id: "subagent",
    label: "子代理调度与模型",
    description: "并发深度、提醒与独立模型",
  },
  {
    id: "permissions",
    label: "能力权限与参数限制",
    description: "分类开关、单项覆写与约束",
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
  /** 该会话引用此服务商的具体模型名称（多模型时以 “, ” 拼接，未填模型名时为空串）。 */
  model: string;
  /** 去重后的具体模型名称列表。 */
  models: string[];
}

export interface PromptUse extends ConversationRef {
  parts: string[];
}

function listModelsForProvider(raw: Json | undefined, provider: string): { matched: boolean; models: string[] } {
  if (!Array.isArray(raw)) return { matched: false, models: [] };
  let matched = false;
  const models: string[] = [];
  for (const item of raw) {
    const entry = object(item);
    if (entry.provider === provider) {
      matched = true;
      if (typeof entry.name === "string" && entry.name.trim()) {
        models.push(entry.name.trim());
      }
    }
  }
  return { matched, models };
}

/** 引用某个服务商的会话，以及引用它的具体位置和模型名。 */
export function providerUsage(
  config: ObjectValue,
  provider: string,
  groups: Map<string, GroupInfo>,
): ProviderUse[] {
  const uses: ProviderUse[] = [];
  for (const ref of conversationRefs(config, groups)) {
    const conversation = getAt(config, ref.base);
    const parts: string[] = [];
    const modelSet = new Set<string>();
    const addModel = (raw: Json | undefined) => {
      if (typeof raw === "string" && raw.trim()) modelSet.add(raw.trim());
    };

    if (getAt(conversation, ["model", "provider"]) === provider) {
      parts.push("会话模型");
      addModel(getAt(conversation, ["model", "name"]));
    }

    const fb = listModelsForProvider(getAt(conversation, ["fallback_models"]), provider);
    if (fb.matched) {
      parts.push("回落模型");
      fb.models.forEach((name) => modelSet.add(name));
    }

    const subMainMatched = getAt(conversation, ["subagent", "model", "provider"]) === provider;
    const subFb = listModelsForProvider(getAt(conversation, ["subagent", "fallback_models"]), provider);
    if (subMainMatched || subFb.matched) {
      parts.push("子代理模型");
      if (subMainMatched) addModel(getAt(conversation, ["subagent", "model", "name"]));
      subFb.models.forEach((name) => modelSet.add(name));
    }

    if (parts.length) {
      const models = [...modelSet];
      uses.push({ ...ref, parts, model: models.join(", "), models });
    }
  }
  return uses;
}

/** 引用某个提示词或知识库文件的会话。 */
export function promptUsage(
  config: ObjectValue,
  filePath: string,
  groups: Map<string, GroupInfo>,
): PromptUse[] {
  const uses: PromptUse[] = [];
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
