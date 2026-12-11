import { object } from "./types";
import type { ObjectValue, Tool } from "./types";

export type Override = "inherit" | "allow" | "deny";

export type AccessBlocker =
  | { kind: "workspace"; route: string; actionLabel: string }
  | { kind: "image"; route: string; actionLabel: string }
  | { kind: "video"; route: string; actionLabel: string }
  | {
      kind: "requires";
      toolName: string;
      toolTitle: string;
      /** 一键修复时需同步开放的前置工具列表（已过滤非本会话适用项）。 */
      missingTools: string[];
    };

export interface Access {
  /** 在策略与前置条件下该工具是否可调用（不受会话启用开关遮蔽）。 */
  allowed: boolean;
  reason: string;
  /** 仅看本会话策略（分类开关或单项覆写）是否允许该工具。 */
  policyAllowed: boolean;
  /** 所属会话尚未启用；策略已正常预览，启用会话后生效。 */
  inactive: boolean;
  /** 阻止调用的全局能力或前置工具信息（用于展示完整说明与一键修复）。 */
  blocker?: AccessBlocker;
}

export function overrideOf(policy: ObjectValue, name: string): Override {
  const value = object(policy.tools)[name];
  return value === true ? "allow" : value === false ? "deny" : "inherit";
}

function globalBlocker(
  config: ObjectValue,
  tool: Tool,
): { reason: string; blocker: AccessBlocker } | null {
  if (tool.name.startsWith("workspace__") && object(config.workspace).enabled !== true) {
    return {
      reason: "共享工作区未启用",
      blocker: {
        kind: "workspace",
        route: "/workspace/settings",
        actionLabel: "前往工作区设置",
      },
    };
  }
  if (tool.name.startsWith("image__")) {
    const image = object(config.image);
    if (image.enabled !== true) {
      return {
        reason: "尚未启用图像生成",
        blocker: {
          kind: "image",
          route: "/tools/image",
          actionLabel: "前往生图设置",
        },
      };
    }
    if (
      typeof image.base_url !== "string" ||
      !image.base_url.trim() ||
      typeof image.model !== "string" ||
      !image.model.trim()
    ) {
      return {
        reason: "图像生成尚未配置接口地址或模型",
        blocker: {
          kind: "image",
          route: "/tools/image",
          actionLabel: "前往生图设置",
        },
      };
    }
  }
  if (tool.name.startsWith("video__")) {
    const video = object(config.video);
    if (video.enabled !== true) {
      return {
        reason: "尚未启用视频生成",
        blocker: {
          kind: "video",
          route: "/tools/video",
          actionLabel: "前往视频设置",
        },
      };
    }
    if (
      typeof video.base_url !== "string" ||
      !video.base_url.trim() ||
      typeof video.model !== "string" ||
      !video.model.trim()
    ) {
      return {
        reason: "视频生成尚未配置接口地址或模型",
        blocker: {
          kind: "video",
          route: "/tools/video",
          actionLabel: "前往视频设置",
        },
      };
    }
  }
  return null;
}

/** 递归收集需要同步开放的缺失前置工具，避免只修一层后仍被更底层依赖阻塞。 */
function collectMissingPrerequisites(
  config: ObjectValue,
  conversation: ObjectValue,
  kind: "group" | "private",
  tool: Tool,
  catalog: Map<string, Tool>,
  visited: Set<string>,
  result: string[],
) {
  for (const name of tool.requires ?? []) {
    if (visited.has(name)) continue;
    visited.add(name);
    const prerequisite = catalog.get(name);
    if (!prerequisite || !applicable(prerequisite, kind)) continue;
    const access = evaluateInternal(config, conversation, kind, prerequisite, catalog, new Set(visited));
    if (!access.allowed) {
      if (!access.policyAllowed && !globalBlocker(config, prerequisite)) {
        result.push(name);
      }
      collectMissingPrerequisites(config, conversation, kind, prerequisite, catalog, visited, result);
    }
  }
}

function evaluateInternal(
  config: ObjectValue,
  conversation: ObjectValue,
  kind: "group" | "private",
  tool: Tool,
  catalog: Map<string, Tool>,
  visited: Set<string>,
): Access {
  const inactive = conversation.enabled !== true;

  if (!applicable(tool, kind)) {
    return {
      allowed: false,
      policyAllowed: false,
      inactive,
      reason: kind === "group" ? "不适用于群聊" : "不适用于私聊",
    };
  }

  const policy = object(conversation.policy);
  const override = object(policy.tools)[tool.name];
  const policyAllowed =
    typeof override === "boolean"
      ? override
      : object(policy.categories)[tool.category] === true;

  const global = globalBlocker(config, tool);
  if (global) {
    return {
      allowed: false,
      policyAllowed,
      inactive,
      reason: global.reason,
      blocker: global.blocker,
    };
  }

  if (!policyAllowed) {
    return {
      allowed: false,
      policyAllowed: false,
      inactive,
      reason: "未开放",
    };
  }

  for (const name of tool.requires ?? []) {
    if (visited.has(name)) continue;
    const prerequisite = catalog.get(name);
    const nextVisited = new Set(visited);
    nextVisited.add(tool.name);
    const prereqAccess = prerequisite
      ? evaluateInternal(config, conversation, kind, prerequisite, catalog, nextVisited)
      : null;
    if (!prerequisite || !prereqAccess?.allowed) {
      // 若前置工具本身被全局能力（工作区/生图）阻塞，则直接给出对应全局设置入口。
      if (prereqAccess?.blocker && prereqAccess.blocker.kind !== "requires") {
        return {
          allowed: false,
          policyAllowed: true,
          inactive,
          reason: "前置「" + prerequisite!.title + "」受阻：" + prereqAccess.reason,
          blocker: prereqAccess.blocker,
        };
      }
      const missing: string[] = [];
      collectMissingPrerequisites(
        config,
        conversation,
        kind,
        tool,
        catalog,
        new Set([tool.name]),
        missing,
      );
      return {
        allowed: false,
        policyAllowed: true,
        inactive,
        reason: "需先开放「" + (prerequisite?.title ?? name) + "」",
        blocker: {
          kind: "requires",
          toolName: name,
          toolTitle: prerequisite?.title ?? name,
          missingTools: missing,
        },
      };
    }
  }

  return { allowed: true, policyAllowed: true, inactive, reason: "" };
}

/**
 * 与后端 registry.permitted 对齐的策略预览：
 * 会话未启用时仍完整计算策略允许/受阻状态（通过 inactive 标记「启用后生效」），
 * 方便在启用前预先核对能力权限。实际调用由服务端按已保存配置重新检查。
 */
export function evaluate(
  config: ObjectValue,
  conversation: ObjectValue,
  kind: "group" | "private",
  tool: Tool,
  catalog: Map<string, Tool>,
): Access {
  return evaluateInternal(config, conversation, kind, tool, catalog, new Set());
}

/** 工具是否适用于该类会话；不适用的工具在权限列表中折叠展示。 */
export function applicable(tool: Tool, kind: "group" | "private") {
  return tool.scope === "both" || tool.scope === "account" || tool.scope === kind;
}

/** 计算指定会话在当前草稿下策略可调用的工具数量（供列表与弹窗摘要复用）。 */
export function countAllowedTools(
  config: ObjectValue,
  conversation: ObjectValue,
  kind: "group" | "private",
  tools: readonly Tool[],
  catalog: Map<string, Tool>,
): { allowed: number; total: number } {
  let allowed = 0;
  let total = 0;
  for (const tool of tools) {
    if (!applicable(tool, kind)) continue;
    total++;
    if (evaluate(config, conversation, kind, tool, catalog).allowed) allowed++;
  }
  return { allowed, total };
}
