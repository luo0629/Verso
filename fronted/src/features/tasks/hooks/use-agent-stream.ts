"use client";

import { useEffect, useRef, useState } from "react";
import { api, ApiError, apiEventStream, json, message } from "@/lib/api/client";
import { readEventStream, type StreamEvent } from "@/lib/api/event-stream";
import type { Run } from "@/types/api";

const roles = {
  producer: "制片",
  screenwriter: "编剧",
  director: "导演",
  art_director: "美术指导",
  continuity_reviewer: "连续性审查",
};

type Role = keyof typeof roles;
type Activity = {
  agent?: Role;
  delegates: { id: string; agent: Role; state: string }[];
  tools: { id: string; agent: Role; name: string; status: string }[];
  deltas: number;
  usage: {
    input: number;
    output: number;
    cacheRead: number;
    cacheWrite: number;
  };
  acknowledgements: { id: string; agent: Role }[];
};

const initial: Activity = {
  delegates: [],
  tools: [],
  deltas: 0,
  usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
  acknowledgements: [],
};

function isRole(value: unknown): value is Role {
  return typeof value === "string" && Object.hasOwn(roles, value);
}

function tokens(value: unknown) {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
    ? value
    : 0;
}

function update(state: Activity, frame: StreamEvent, runId: string): Activity {
  let data: Record<string, unknown>;
  try {
    data = JSON.parse(frame.data);
  } catch {
    return state;
  }
  if (!data || !isRole(data.agent) || typeof data.runId !== "string")
    return state;
  const agent = data.agent;
  const id = frame.id ?? crypto.randomUUID();
  const child = data.runId !== runId;
  const next = child ? { ...state } : { ...state, agent };
  switch (frame.event) {
    case "agent.started":
      if (child) {
        next.delegates = [
          { id: data.runId, agent, state: "执行中" },
          ...state.delegates.filter((item) => item.id !== data.runId),
        ].slice(0, 6);
      }
      break;
    case "agent.delegated":
      if (isRole(data.childAgent) && typeof data.childRunId === "string") {
        next.delegates = [
          { id: data.childRunId, agent: data.childAgent, state: "已委派" },
          ...state.delegates.filter((item) => item.id !== data.childRunId),
        ].slice(0, 6);
      }
      break;
    case "agent.tool.started":
    case "agent.tool.finished":
      if (typeof data.name !== "string") return state;
      next.tools = [
        {
          id,
          agent,
          name: data.name,
          status:
            frame.event === "agent.tool.started"
              ? "开始"
              : data.isError
                ? "失败"
                : "完成",
        },
        ...state.tools,
      ].slice(0, 6);
      break;
    case "agent.delta":
      next.deltas++;
      break;
    case "agent.usage": {
      if (data.replay || !data.usage || typeof data.usage !== "object")
        return state;
      const usage = data.usage as Record<string, unknown>;
      next.usage = {
        input: state.usage.input + tokens(usage.input),
        output: state.usage.output + tokens(usage.output),
        cacheRead: state.usage.cacheRead + tokens(usage.cacheRead),
        cacheWrite: state.usage.cacheWrite + tokens(usage.cacheWrite),
      };
      break;
    }
    case "agent.steering":
      next.acknowledgements = [{ id, agent }, ...state.acknowledgements].slice(
        0,
        3,
      );
      break;
    case "agent.completed":
    case "agent.stopped":
    case "agent.waiting_external":
    case "agent.waiting_human":
      if (child) {
        const label =
          frame.event === "agent.completed"
            ? "已完成"
            : frame.event === "agent.stopped"
              ? "已停止"
              : "等待中";
        next.delegates = state.delegates.map((item) =>
          item.id === data.runId ? { ...item, state: label } : item,
        );
      } else next.agent = undefined;
      break;
    default:
      return state;
  }
  return next;
}

export function useAgentStream({ id, status }: Pick<Run, "id" | "status">) {
  const active = status === "RUNNING" || status === "QUEUED";
  const [activity, setActivity] = useState(initial);
  const [connection, setConnection] = useState("连接中");
  const [sending, setSending] = useState(false);
  const [feedback, setFeedback] = useState({ error: "", queued: false });
  const controller = useRef<AbortController | null>(null);

  useEffect(() => {
    if (!active) return;
    const abort = new AbortController();
    controller.current = abort;
    const { signal } = abort;
    let cursor = "";
    let delay = 1000;
    let timer: ReturnType<typeof setTimeout>;
    setActivity(initial);
    setSending(false);
    setFeedback({ error: "", queued: false });
    setConnection("连接中");
    async function connect() {
      try {
        const response = await apiEventStream(
          `/runs/${id}/agent-stream`,
          cursor,
          signal,
        );
        if (!signal.aborted) setConnection("已连接");
        await readEventStream(response, signal, (frame) => {
          if (frame.id) cursor = frame.id;
          delay = 1000;
          setActivity((current) => update(current, frame, id));
        });
      } catch (error) {
        if (signal.aborted) return;
        if (
          error instanceof ApiError &&
          [401, 403, 404].includes(error.status)
        ) {
          setConnection("无法访问活动流");
          return;
        }
      }
      if (signal.aborted) return;
      setConnection("重新连接中");
      timer = setTimeout(connect, delay);
      delay = Math.min(delay * 2, 15000);
    }
    void connect();
    return () => {
      clearTimeout(timer);
      abort.abort();
      controller.current = null;
    };
  }, [id, active]);

  async function sendSteer(text: string) {
    const signal = controller.current?.signal;
    if (!active || !signal || sending || !text.trim()) return false;
    setSending(true);
    setFeedback({ error: "", queued: false });
    try {
      const result = await api<{ queued: boolean }>(`/runs/${id}/steer`, {
        ...json("POST", { text: text.trim() }),
        signal,
      });
      if (signal.aborted) return false;
      if (!result.queued) throw new Error("指导未加入队列，请重试。");
      setFeedback({ error: "", queued: true });
      return true;
    } catch (error) {
      if (!signal.aborted)
        setFeedback({
          error:
            error instanceof ApiError && error.status === 409
              ? "当前没有执行中的智能体，请稍后再试。"
              : message(error),
          queued: false,
        });
      return false;
    } finally {
      if (!signal.aborted) setSending(false);
    }
  }
  return { activity, connection, sending, feedback, sendSteer };
}

export { roles };
