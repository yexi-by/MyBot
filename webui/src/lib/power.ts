import { useSyncExternalStore } from "react";
import { errorMessage, post, request } from "./api";
import { loadConfig } from "./config";
import { confirm, toast } from "./ui";

export type PowerPhase = "idle" | "restarting" | "stopped" | "failed";
interface PowerState {
  phase: PowerPhase;
  message: string;
}
let state: PowerState = { phase: "idle", message: "" };
const listeners = new Set<() => void>();
function emit(next: PowerState) {
  state = next;
  listeners.forEach((listener) => listener());
}
export function usePower(): PowerState {
  return useSyncExternalStore(
    (callback) => {
      listeners.add(callback);
      return () => listeners.delete(callback);
    },
    () => state,
  );
}

async function bootId(): Promise<string | null> {
  try {
    return (await request<{ boot_id: string }>("/api/health")).boot_id;
  } catch {
    return null;
  }
}

/** 请求重启并等待新进程（boot_id 改变）就绪，最多 90 秒。 */
export async function restartMyBot(): Promise<void> {
  const accepted = await confirm({
    title: "重启服务？",
    message: "• 中断进行中的对话\n• 清空保留的会话上下文\n• 预计数秒内自动恢复",
    confirmLabel: "重启",
    danger: true,
  });
  if (!accepted) return;
  const before = await bootId();
  try {
    await post("/api/system/restart");
  } catch (error) {
    toast("无法重启：" + errorMessage(error), "danger");
    return;
  }
  emit({ phase: "restarting", message: "" });
  const deadline = Date.now() + 90_000;
  while (Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    const current = await bootId();
    if (current && current !== before) {
      emit({ phase: "idle", message: "" });
      await loadConfig();
      toast("MyBot 已重启", "success");
      return;
    }
  }
  emit({
    phase: "failed",
    message: "90 秒内服务没有恢复。请在服务器上查看容器状态和日志。",
  });
}

export async function shutdownMyBot(): Promise<void> {
  const accepted = await confirm({
    title: "关闭服务？",
    message: "• Agent 立即停止响应消息\n• 控制台同步断开访问\n• 需在服务器重启容器恢复",
    confirmLabel: "关闭服务",
    danger: true,
  });
  if (!accepted) return;
  try {
    await post("/api/system/shutdown");
  } catch (error) {
    toast("无法关闭：" + errorMessage(error), "danger");
    return;
  }
  emit({ phase: "stopped", message: "" });
}

export function dismissPower() {
  emit({ phase: "idle", message: "" });
}
