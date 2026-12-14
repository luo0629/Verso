"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import Link from "next/link";
import { Button } from "@/components/ui/button";
import { Notice } from "@/components/ui-kit";
import { ApiError, apiEventStream } from "@/lib/api/client";
import { readEventStream } from "@/lib/api/event-stream";

export type ProjectEventTopic =
  "project" | "run" | "run-content" | "generation" | "render" | "asset";
export type ProjectEventUpdate = {
  topics: ReadonlySet<ProjectEventTopic> | null;
};

type Listener = (update: ProjectEventUpdate) => void;
type Status = "connecting" | "connected" | "reconnecting";
const EventContext = createContext<{
  status: Status;
  subscribe: (listener: Listener) => () => void;
  reconnect: () => void;
} | null>(null);
const cursorPattern = /^v1:[aw]:[0-9a-f-]{36}:[1-9][0-9]{0,15}$/;

const outageNoticeMs = 15000;
const fallbackPollMs = 30000;

function eventTopic(event: string): ProjectEventTopic {
  if (
    event === "run.completed" ||
    event === "review.required" ||
    event === "review.completed"
  )
    return "run-content";
  const [domain] = event.split(".");
  switch (domain) {
    case "run":
    case "review":
      return "run";
    case "generation":
    case "render":
    case "asset":
      return domain;
    default:
      return "project";
  }
}

function wait(milliseconds: number, signal: AbortSignal) {
  return new Promise<void>((resolve) => {
    const done = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    };
    const timer = setTimeout(done, milliseconds);
    signal.addEventListener("abort", done, { once: true });
    if (signal.aborted) done();
  });
}

export default function ProjectEvents({
  projectId,
  onProjectChange,
  children,
}: {
  projectId: string;
  onProjectChange: () => Promise<unknown>;
  children: ReactNode;
}) {
  const [status, setStatus] = useState<Status>("connecting");
  const [denied, setDenied] = useState(false);
  const [generation, setGeneration] = useState(0);
  const listeners = useRef(new Set<Listener>());
  const cursor = useRef({ projectId, id: "" });
  const projectChange = useRef(onProjectChange);
  projectChange.current = onProjectChange;
  const subscribe = useCallback((listener: Listener) => {
    listeners.current.add(listener);
    return () => {
      listeners.current.delete(listener);
    };
  }, []);
  const reconnect = useCallback(() => setGeneration((value) => value + 1), []);

  useEffect(() => {
    const abort = new AbortController();
    if (cursor.current.projectId !== projectId)
      cursor.current = { projectId, id: "" };
    const streamCursor = cursor.current;
    let notification: ReturnType<typeof setTimeout> | undefined;
    let outage: ReturnType<typeof setTimeout> | undefined;
    let fallback: ReturnType<typeof setInterval> | undefined;
    let ready = false;
    let delayed = false;
    let repairCursor = false;
    let failures = 0;
    let retry = 1000;
    const seen = new Set<string>();
    let projectDirty = false;
    let projectRefreshing = false;
    async function reloadProject() {
      if (!projectDirty || projectRefreshing || abort.signal.aborted) return;
      projectDirty = false;
      projectRefreshing = true;
      try {
        await projectChange.current();
      } catch {
        // The authoritative query owns its error state.
      } finally {
        projectRefreshing = false;
        // Keep one pending invalidation, rather than queueing every event.
        if (projectDirty) void reloadProject();
      }
    }
    const pendingTopics = new Set<ProjectEventTopic>();
    let syncAll = false;
    const notify = (topic: ProjectEventTopic | null) => {
      if (abort.signal.aborted) return;
      if (topic) {
        pendingTopics.add(topic);
        if (topic === "run-content") pendingTopics.add("run");
      } else syncAll = true;
      projectDirty ||= topic === null || topic === "project";
      if (notification !== undefined) return;
      notification = setTimeout(() => {
        notification = undefined;
        const topics = syncAll ? null : new Set(pendingTopics);
        pendingTopics.clear();
        syncAll = false;
        if (!abort.signal.aborted) {
          listeners.current.forEach((listener) => listener({ topics }));
          void reloadProject();
        }
      }, 150);
    };
    const pollFallback = () => {
      if (!document.hidden) notify(null);
    };
    function startOutage() {
      if (outage !== undefined || delayed) return;
      outage = setTimeout(() => {
        outage = undefined;
        delayed = true;
        setStatus("reconnecting");
        pollFallback();
        fallback = setInterval(pollFallback, fallbackPollMs);
      }, outageNoticeMs);
    }
    function stopOutage() {
      clearTimeout(outage);
      clearInterval(fallback);
      outage = fallback = undefined;
      delayed = false;
    }
    async function connect() {
      setDenied(false);
      setStatus("connecting");
      startOutage();
      while (!abort.signal.aborted) {
        const connectedAt = Date.now();
        const requestedId = streamCursor.id;
        let graceful = false;
        try {
          const response = await apiEventStream(
            `/projects/${projectId}/events/stream`,
            requestedId,
            abort.signal,
          );
          if (abort.signal.aborted) {
            await response.body?.cancel();
            return;
          }
          await readEventStream(response, abort.signal, (event) => {
            if (abort.signal.aborted) return;
            if (event.retry !== undefined)
              retry = Math.max(1000, Math.min(event.retry, 30000));
            const data = JSON.parse(event.data);
            if (event.event === "stream.error") {
              const status = Number(data.status);
              throw new ApiError(
                Number.isInteger(status) ? status : 503,
                "EVENT_STREAM_INTERRUPTED",
                "实时更新连接已中断。",
              );
            }
            if (event.event === "stream.reconnect") {
              graceful = true;
              return;
            }
            if (data.project_id !== projectId)
              throw new Error("实时更新不属于当前项目。");
            if (event.id !== undefined) {
              if (event.id && !cursorPattern.test(event.id))
                throw new Error("实时更新续传标记无效。");
              streamCursor.id = event.id;
            }
            if (event.event === "stream.ready") {
              // Reset may be interrupted after the server clears the cursor.
              const resetting = !!requestedId && event.id === "";
              const missedTail = !requestedId && !!event.id;
              if (resetting) seen.clear();
              if (
                !ready ||
                delayed ||
                repairCursor ||
                resetting ||
                missedTail
              ) {
                notify(null);
              }
              repairCursor = false;
              ready = true;
              stopOutage();
              setStatus("connected");
              return;
            }
            if (event.event === "stream.reset") {
              streamCursor.id = "";
              seen.clear();
              notify(null);
              return;
            }
            if (
              !event.id ||
              !["a", "w"].includes(data.source) ||
              typeof data.source_id !== "string"
            )
              throw new Error("实时更新内容无效。");
            failures = 0;
            const identity = `${data.source}:${data.source_id}`;
            if (seen.has(identity)) return;
            seen.add(identity);
            if (seen.size > 512) {
              const oldest = seen.values().next().value;
              if (oldest !== undefined) seen.delete(oldest);
            }
            notify(eventTopic(event.event));
          });
        } catch (error) {
          if (abort.signal.aborted) return;
          if (error instanceof ApiError && [403, 404].includes(error.status)) {
            stopOutage();
            clearTimeout(notification);
            setDenied(true);
            projectDirty = true;
            void reloadProject();
            return;
          }
          if (
            error instanceof ApiError &&
            error.code === "EVENT_CURSOR_INVALID"
          ) {
            streamCursor.id = "";
            seen.clear();
            repairCursor = true;
          }
        }
        if (abort.signal.aborted) return;
        startOutage();
        if (graceful || Date.now() - connectedAt >= 10000) failures = 0;
        await wait(
          Math.min(30000, retry * 2 ** Math.min(failures, 5)),
          abort.signal,
        );
        failures++;
      }
    }
    const visible = () => {
      if (delayed) pollFallback();
    };
    document.addEventListener("visibilitychange", visible);
    void connect();
    return () => {
      abort.abort();
      clearTimeout(notification);
      stopOutage();
      document.removeEventListener("visibilitychange", visible);
    };
  }, [projectId, generation]);

  if (denied)
    return (
      <main className="mx-auto flex max-w-xl flex-col gap-4 p-6">
        <Notice tone="error">
          当前项目不可访问，请检查权限或重新选择项目。
        </Notice>
        <Link href="/" className="text-primary underline">
          返回我的项目
        </Link>
      </main>
    );
  return (
    <EventContext.Provider value={{ status, subscribe, reconnect }}>
      {children}
    </EventContext.Provider>
  );
}

export function useProjectEvents(
  onChange: Listener,
  topics?: readonly ProjectEventTopic[],
) {
  const context = useContext(EventContext);
  const latest = useRef({ onChange, topics });
  latest.current = { onChange, topics };
  const subscribe = context?.subscribe;
  useEffect(
    () =>
      subscribe?.((update) => {
        const { onChange, topics } = latest.current;
        const changed = update.topics;
        if (!changed || !topics || topics.some((topic) => changed.has(topic))) {
          onChange(update);
        }
      }),
    [subscribe],
  );
  return context?.status ?? "reconnecting";
}

export function ProjectStreamStatus() {
  const context = useContext(EventContext);
  if (!context) return null;
  return (
    <div
      aria-label="实时更新连接"
      className="flex min-w-0 max-w-full flex-wrap items-center gap-2 text-xs text-muted-foreground"
    >
      <span role="status">
        {context.status === "connected"
          ? "实时更新已连接"
          : context.status === "connecting"
            ? "正在连接实时更新…"
            : "更新暂时延迟，正在自动重连。"}
      </span>
      {context.status === "reconnecting" && (
        <Button variant="ghost" size="sm" onClick={context.reconnect}>
          重新连接
        </Button>
      )}
    </div>
  );
}
