"use client";

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type RefObject,
} from "react";
import { api, ApiError, json, message } from "@/lib/api/client";
import type { VideoCandidate } from "@/features/video/types";
import {
  MEDIA_PAGE_SIZE,
  MEDIA_TERMINAL_STATUSES,
  MEDIA_UNKNOWN_STATUSES,
  type MediaAction,
  type MediaActionPayload,
  type MediaAttempt,
  type MediaCall,
  type MediaDeadLetter,
  type MediaDetail,
  type MediaJob,
  type MediaJobDetail,
  type MediaLane,
  type MediaQueue,
  type MediaSchedule,
  type MediaVideoCandidate,
  type ResolvePayload,
} from "../media-types";

type RawAttempt = Omit<MediaAttempt, "batchSize" | "outputHandles"> & {
  input_snapshot_json?: {
    context?: {
      generation?: {
        batch_size?: unknown;
        output_spec?: {
          width?: unknown;
          height?: unknown;
          duration_seconds?: unknown;
          frame_rate?: unknown;
          fps?: unknown;
        };
      };
      continuity_revision?: unknown;
    };
  };
  result_json?: { output_handles?: unknown } | null;
};
type PendingReplay = {
  projectId: string;
  sourceJobId: string;
  key: string;
  expected_revision: number;
  reason: string;
};
const active = (job: MediaJob) => !MEDIA_TERMINAL_STATUSES.includes(job.status);

type ReadResult = "idle" | "active" | "retry";
type ReadSnapshot<T> = { key: string; value: T | null; error: string };

const readDenied = (cause: unknown) =>
  cause instanceof ApiError && [401, 403, 404].includes(cause.status);
const temporaryReadFailure = (cause: unknown) =>
  cause instanceof ApiError
    ? cause.status === 429 || cause.status >= 500
    : cause instanceof TypeError;

function readFailure<T>(
  previous: ReadSnapshot<T> | null,
  key: string,
  cause: unknown,
): ReadSnapshot<T> {
  return {
    key,
    value:
      previous?.key === key && temporaryReadFailure(cause)
        ? previous.value
        : null,
    error: message(cause),
  };
}

function useReadCycle(
  read: () => Promise<ReadResult>,
  controller: RefObject<AbortController | null>,
  trigger: RefObject<(() => void) | null>,
) {
  useEffect(() => {
    let stopped = false;
    let reading = false;
    let pending = false;
    let failures = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;

    function schedule(delay: number) {
      timer = setTimeout(refresh, delay);
    }

    async function tick() {
      clearTimeout(timer);
      if (reading) {
        pending = true;
        return;
      }
      if (document.hidden) {
        schedule(5000);
        return;
      }
      reading = true;
      const result = await read();
      reading = false;
      if (stopped) return;
      if (result === "retry") {
        schedule(Math.min(30000, 3000 * 2 ** Math.min(failures++, 4)));
      } else {
        failures = 0;
        if (pending) schedule(150);
        else if (result === "active") schedule(3000);
      }
      pending = false;
    }

    function refresh() {
      void tick();
    }

    trigger.current = refresh;
    refresh();
    return () => {
      stopped = true;
      trigger.current = null;
      clearTimeout(timer);
      controller.current?.abort();
    };
  }, [read, controller, trigger]);
}

const boundedOffset = (value: number, size: number) =>
  Number.isSafeInteger(value) && value >= 0
    ? Math.floor(value / size) * size
    : 0;

const positiveNumber = (value: unknown) =>
  typeof value === "number" && Number.isFinite(value) && value > 0
    ? value
    : null;

function publicAttempt(value: RawAttempt): MediaAttempt {
  const generation = value.input_snapshot_json?.context?.generation;
  const batchSize = generation?.batch_size;
  const spec = generation?.output_spec;
  const durationSeconds = positiveNumber(spec?.duration_seconds);
  const handles = value.result_json?.output_handles;
  return {
    id: value.id,
    job_id: value.job_id,
    attempt_no: value.attempt_no,
    input_manifest_id: value.input_manifest_id,
    provider: value.provider,
    model: value.model,
    status: value.status,
    error_code: value.error_code,
    error_category: value.error_category,
    latency_ms: value.latency_ms,
    submitted_at: value.submitted_at,
    finished_at: value.finished_at,
    isContinuityRevision: Boolean(
      value.input_snapshot_json?.context?.continuity_revision,
    ),
    batchSize:
      typeof batchSize === "number" &&
      Number.isInteger(batchSize) &&
      batchSize >= 1 &&
      batchSize <= 64
        ? batchSize
        : null,
    expectedVideo: spec
      ? {
          width: positiveNumber(spec.width),
          height: positiveNumber(spec.height),
          durationMs:
            durationSeconds === null
              ? null
              : Math.round(durationSeconds * 1000),
          frameRate: positiveNumber(spec.frame_rate ?? spec.fps),
        }
      : null,
    outputHandles: Array.isArray(handles)
      ? handles.filter(
          (handle): handle is string =>
            typeof handle === "string" &&
            /^[A-Za-z0-9_.:/-]{1,200}$/.test(handle) &&
            !handle.includes("://"),
        )
      : [],
  };
}

function publicVideoCandidate(value: VideoCandidate): MediaVideoCandidate {
  const check = value.media_check;
  const video = check?.video;
  return {
    id: value.id,
    attemptId: value.attempt_id,
    status: check?.status ?? null,
    errorCode: value.error_code ?? check?.error_code ?? null,
    actual: video
      ? {
          width: video.width,
          height: video.height,
          durationMs: video.duration_ms,
          frameRate: video.frame_rate,
        }
      : null,
  };
}

function replayStorageKey(projectId: string, jobId: string) {
  return `verso:media-replay:${projectId}:${jobId}`;
}
function readReplay(projectId: string, jobId: string): PendingReplay | null {
  const stored = sessionStorage.getItem(replayStorageKey(projectId, jobId));
  if (!stored) return null;
  const value: PendingReplay = JSON.parse(stored);
  if (
    value.projectId !== projectId ||
    value.sourceJobId !== jobId ||
    typeof value.key !== "string" ||
    !/^[!-~]{1,160}$/.test(value.key) ||
    typeof value.reason !== "string" ||
    !value.reason.trim() ||
    value.reason.length > 1000 ||
    !Number.isSafeInteger(value.expected_revision) ||
    value.expected_revision < 0
  )
    throw new Error(
      "未确认的重新发起记录无法读取，请保留此会话并核实任务记录。",
    );
  return value;
}
function clearReplay(value: PendingReplay) {
  const current = readReplay(value.projectId, value.sourceJobId);
  if (current?.key === value.key)
    sessionStorage.removeItem(
      replayStorageKey(value.projectId, value.sourceJobId),
    );
}

export default function useMediaTasks({
  projectId,
  scopeKey,
  historyAfter,
  writable,
  owner,
}: {
  projectId: string;
  scopeKey: string;
  historyAfter?: string;
  writable: boolean;
  owner: boolean;
}) {
  const scope = `${projectId}:${scopeKey}`;
  const [listResult, setListResult] = useState<ReadSnapshot<MediaJob[]> | null>(
    null,
  );
  const [loading, setLoading] = useState(false);
  const [offset, updateOffset] = useState(0);
  const [queueResult, setQueueResult] =
    useState<ReadSnapshot<MediaQueue> | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<MediaDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [detailFresh, setDetailFresh] = useState(false);
  const [attemptOffset, updateAttemptOffset] = useState(0);
  const [callOffset, updateCallOffset] = useState(0);
  const [mutating, setMutating] = useState(false);
  const [notice, setNotice] = useState("");
  const [pendingReplay, setPendingReplay] = useState<PendingReplay | null>(
    null,
  );
  const live = useRef(false);
  const currentScope = useRef(scope);
  const currentListKey = useRef("");
  const currentDetailKey = useRef("");
  const currentSelection = useRef(selectedId);
  const permissions = useRef({ writable, owner });
  const mutatingNow = useRef(false);
  const listRead = useRef<AbortController | null>(null);
  const detailRead = useRef<AbortController | null>(null);
  const refreshList = useRef<(() => void) | null>(null);
  const refreshDetail = useRef<(() => void) | null>(null);
  const command = useRef<AbortController | null>(null);
  const epoch = useRef(0);
  const revisions = useRef(new Map<string, MediaJob>());
  const currentDetail = useRef(detail);
  const savedDetailKey = useRef("");
  const fresh = useRef(detailFresh);
  const queueKey = JSON.stringify([scope, historyAfter]);
  const listKey = JSON.stringify([queueKey, offset]);
  const detailKey = JSON.stringify([
    scope,
    selectedId,
    attemptOffset,
    callOffset,
  ]);
  currentScope.current = scope;
  currentListKey.current = listKey;
  currentDetailKey.current = detailKey;
  currentSelection.current = selectedId;
  permissions.current = { writable, owner };
  currentDetail.current = detail;
  fresh.current = detailFresh;

  const remember = useCallback((job: MediaJob) => {
    const known = revisions.current.get(job.id);
    if (known && known.revision > job.revision) return known;
    revisions.current.set(job.id, job);
    return job;
  }, []);

  const clearProtectedData = useCallback(() => {
    listRead.current?.abort();
    detailRead.current?.abort();
    revisions.current.clear();
    setListResult(null);
    setQueueResult(null);
    setDetail(null);
    currentDetail.current = null;
    savedDetailKey.current = "";
    setDetailFresh(false);
    fresh.current = false;
  }, []);

  const updateListJob = useCallback((job: MediaJob) => {
    setListResult((current) =>
      current?.value && current.key === currentListKey.current
        ? {
            ...current,
            value: current.value.map((row) => (row.id === job.id ? job : row)),
          }
        : current,
    );
  }, []);

  useEffect(() => {
    live.current = true;
    revisions.current.clear();
    setListResult(null);
    setQueueResult(null);
    setSelectedId(null);
    setDetail(null);
    savedDetailKey.current = "";
    setDetailFresh(false);
    updateOffset(0);
    updateAttemptOffset(0);
    updateCallOffset(0);
    setNotice("");
    setPendingReplay(null);
    setMutating(false);
    mutatingNow.current = false;
    return () => {
      live.current = false;
      epoch.current++;
      listRead.current?.abort();
      detailRead.current?.abort();
      command.current?.abort();
    };
  }, [scope]);

  const loadList = useCallback(async (): Promise<ReadResult> => {
    if (!projectId || mutatingNow.current) return "idle";
    const controller = new AbortController();
    listRead.current = controller;
    const started = epoch.current;
    const valid = () =>
      live.current &&
      currentScope.current === scope &&
      currentListKey.current === listKey &&
      !controller.signal.aborted &&
      started === epoch.current;
    setLoading(true);
    const base = `/projects/${projectId}/generation-jobs`;
    const filter = historyAfter
      ? `history_after=${encodeURIComponent(historyAfter)}`
      : "";
    try {
      const [result, queueRead] = await Promise.allSettled([
        api<MediaJob[]>(
          `${base}?limit=${MEDIA_PAGE_SIZE}&offset=${offset}${filter ? `&${filter}` : ""}`,
          {
            signal: controller.signal,
          },
        ),
        api<MediaQueue>(`${base}/queue${filter ? `?${filter}` : ""}`, {
          signal: controller.signal,
        }),
      ]);
      if (!valid()) return "idle";
      const denied = [result, queueRead].find(
        (item) => item.status === "rejected" && readDenied(item.reason),
      );
      if (denied?.status === "rejected") {
        clearProtectedData();
        setListResult(readFailure(null, listKey, denied.reason));
        setSelectedId(null);
        currentSelection.current = null;
        setPendingReplay(null);
        return "idle";
      }
      const rows =
        result.status === "fulfilled" ? result.value.map(remember) : null;
      if (rows) {
        setListResult({ key: listKey, value: rows, error: "" });
        const opened = currentDetail.current;
        if (
          opened &&
          rows.some(
            (row) =>
              row.id === opened.job.id && row.revision > opened.job.revision,
          )
        ) {
          setDetailFresh(false);
          fresh.current = false;
          refreshDetail.current?.();
        }
      } else if (result.status === "rejected") {
        setListResult((previous) =>
          readFailure(previous, listKey, result.reason),
        );
      }
      if (queueRead.status === "fulfilled") {
        setQueueResult({ key: queueKey, value: queueRead.value, error: "" });
      } else {
        setQueueResult((previous) =>
          readFailure(previous, queueKey, queueRead.reason),
        );
      }
      if (
        [result, queueRead].some(
          (item) =>
            item.status === "rejected" && temporaryReadFailure(item.reason),
        )
      )
        return "retry";
      const queueActive =
        queueRead.status === "fulfilled" &&
        queueRead.value.lanes.some(
          (lane) =>
            lane.ready +
              lane.backoff +
              lane.waiting_permit +
              lane.executing +
              lane.unknown >
            0,
        );
      return rows?.some(active) || queueActive ? "active" : "idle";
    } catch (cause) {
      if (!valid()) return "idle";
      setListResult((previous) => readFailure(previous, listKey, cause));
      return temporaryReadFailure(cause) ? "retry" : "idle";
    } finally {
      if (listRead.current === controller) {
        listRead.current = null;
        if (live.current && currentScope.current === scope) setLoading(false);
      }
    }
  }, [
    projectId,
    scope,
    listKey,
    queueKey,
    offset,
    remember,
    historyAfter,
    clearProtectedData,
  ]);

  useReadCycle(loadList, listRead, refreshList);

  const loadDetail = useCallback(async (): Promise<ReadResult> => {
    if (
      !selectedId ||
      currentSelection.current !== selectedId ||
      mutatingNow.current
    )
      return "idle";
    const controller = new AbortController();
    detailRead.current = controller;
    const started = epoch.current;
    const valid = () =>
      live.current &&
      currentScope.current === scope &&
      currentSelection.current === selectedId &&
      currentDetailKey.current === detailKey &&
      !controller.signal.aborted &&
      started === epoch.current;
    const base = `/projects/${projectId}/generation-jobs/${selectedId}`;
    const read = <T>(path: string) =>
      api<T>(path, { signal: controller.signal });
    setDetailLoading(true);
    try {
      const job = await read<MediaJobDetail>(base);
      if (!valid()) return "idle";
      if (job.id !== selectedId || job.project_id !== projectId)
        throw new Error("任务不属于当前项目，请刷新后重试。");
      const errors: Record<string, string> = {};
      let temporaryFailure = false;
      const part = async <T>(name: string, path: string, fallback: T) => {
        try {
          return await read<T>(path);
        } catch (cause) {
          if (cause instanceof ApiError && [401, 403].includes(cause.status))
            throw cause;
          temporaryFailure ||= temporaryReadFailure(cause);
          errors[name] = message(cause);
          return fallback;
        }
      };
      const [
        attemptRows,
        latestRows,
        scheduleRaw,
        deadRaw,
        lane,
        calls,
        candidates,
      ] = await Promise.all([
        part<RawAttempt[]>(
          "attempts",
          `${base}/attempts?limit=20&offset=${attemptOffset}`,
          [],
        ),
        job.attempt_count > 0
          ? part<RawAttempt[]>(
              "latestAttempt",
              `${base}/attempts?limit=1&offset=${Math.max(0, job.attempt_count - 1)}`,
              [],
            )
          : Promise.resolve([] as RawAttempt[]),
        part<
          | (Omit<MediaSchedule, "policy"> & {
              policy_json: Record<string, unknown>;
            })
          | null
        >("schedule", `${base}/schedule`, null),
        part<MediaDeadLetter | null>("deadLetter", `${base}/dead-letter`, null),
        part<MediaLane | null>("lane", `${base}/queue`, null),
        part<MediaCall[]>(
          "calls",
          `${base}/calls?limit=20&offset=${callOffset}`,
          [],
        ),
        job.task_type === "VIDEO" &&
        job.target_type === "VIDEO" &&
        job.status === "SUCCEEDED"
          ? part<VideoCandidate[]>(
              "videoCandidates",
              `${base}/candidates?limit=64`,
              [],
            )
          : Promise.resolve([]),
      ]);
      const after = await read<MediaJobDetail>(base);
      if (!valid()) return "idle";
      const known = remember(after);
      if (
        after.revision !== job.revision ||
        known.revision !== after.revision
      ) {
        setDetailError("任务状态已变化，正在重新读取详情。");
        setDetailFresh(false);
        fresh.current = false;
        return "active";
      }
      if (temporaryFailure && savedDetailKey.current === detailKey) {
        setDetailError("媒体任务详情暂未更新，正在显示上次读取的内容。");
        setDetailFresh(false);
        fresh.current = false;
        return "retry";
      }
      const latestAttempt = latestRows[0] ? publicAttempt(latestRows[0]) : null;
      if (job.attempt_count > 0 && !latestAttempt && !errors.latestAttempt)
        errors.latestAttempt = "尚未取得最新执行记录，请刷新后操作。";
      const policy: MediaSchedule["policy"] = {};
      for (const field of [
        "retry_base_seconds",
        "retry_max_seconds",
      ] as const) {
        const value = scheduleRaw?.policy_json?.[field];
        if (typeof value === "number" && Number.isFinite(value))
          policy[field] = value;
      }
      const schedule: MediaSchedule | null = scheduleRaw
        ? {
            next_attempt_at: scheduleRaw.next_attempt_at,
            blocked_code: scheduleRaw.blocked_code,
            policy,
          }
        : null;
      const deadLetter: MediaDeadLetter | null = deadRaw
        ? {
            id: deadRaw.id,
            attempt_id: deadRaw.attempt_id,
            reason: deadRaw.reason,
            error_code: deadRaw.error_code,
            category: deadRaw.category,
          }
        : null;
      const next: MediaDetail = {
        job: after,
        attempts: attemptRows.map(publicAttempt),
        latestAttempt,
        batchSize: latestAttempt?.batchSize ?? null,
        schedule,
        deadLetter,
        lane: lane
          ? {
              job_id: lane.job_id,
              lane: lane.lane,
              origin: lane.origin,
              policy_version: lane.policy_version,
            }
          : null,
        calls,
        videoCandidates: candidates
          .filter(
            (row) =>
              row.media_kind === "VIDEO" &&
              row.project_id === projectId &&
              row.job_id === job.id,
          )
          .map(publicVideoCandidate),
        errors,
      };
      setDetail(next);
      currentDetail.current = next;
      savedDetailKey.current = detailKey;
      setDetailError("");
      const ready = !errors.latestAttempt && !errors.attempts;
      setDetailFresh(ready);
      fresh.current = ready;
      updateListJob(known);
      if (temporaryFailure) return "retry";
      const importing = ["QUEUED", "VALIDATING", "RETRY_WAIT"].includes(
        after.local_import?.state ?? "",
      );
      return active(after) || importing ? "active" : "idle";
    } catch (cause) {
      if (!valid()) return "idle";
      const retry = temporaryReadFailure(cause);
      setDetailError(
        retry && savedDetailKey.current === detailKey
          ? "媒体任务详情暂未更新，正在显示上次读取的内容。"
          : message(cause),
      );
      setDetailFresh(false);
      fresh.current = false;
      if (readDenied(cause)) clearProtectedData();
      return retry ? "retry" : "idle";
    } finally {
      if (detailRead.current === controller) {
        detailRead.current = null;
        if (live.current && currentScope.current === scope)
          setDetailLoading(false);
      }
    }
  }, [
    projectId,
    scope,
    selectedId,
    attemptOffset,
    callOffset,
    detailKey,
    remember,
    clearProtectedData,
    updateListJob,
  ]);

  useReadCycle(loadDetail, detailRead, refreshDetail);

  const refreshInBackground = useCallback(() => {
    refreshList.current?.();
    refreshDetail.current?.();
  }, []);

  const refresh = useCallback(() => {
    setDetailFresh(false);
    fresh.current = false;
    refreshInBackground();
  }, [refreshInBackground]);

  const selectJob = useCallback(
    (id: string | null) => {
      detailRead.current?.abort();
      setSelectedId(id);
      currentSelection.current = id;
      setDetail(null);
      currentDetail.current = null;
      savedDetailKey.current = "";
      setDetailFresh(false);
      fresh.current = false;
      setDetailError("");
      setNotice("");
      updateAttemptOffset(0);
      updateCallOffset(0);
      try {
        setPendingReplay(id ? readReplay(projectId, id) : null);
      } catch {
        setPendingReplay(null);
        setNotice(
          "无法读取浏览器中的未确认命令。重新发起已暂停，请检查会话存储后重试。",
        );
      }
    },
    [projectId],
  );

  const mutate = useCallback(
    async (action: MediaAction, payload?: MediaActionPayload) => {
      const value = currentDetail.current;
      if (
        mutatingNow.current ||
        !value ||
        !fresh.current ||
        !permissions.current.writable
      )
        return false;
      const { job, latestAttempt } = value;
      if (currentSelection.current !== job.id || currentScope.current !== scope)
        return false;
      const unknown = MEDIA_UNKNOWN_STATUSES.includes(job.status);
      const allowed =
        action === "retry"
          ? !job.automatic_production &&
            job.status === "FAILED" &&
            !job.cancel_requested_at &&
            latestAttempt?.status === "FAILED" &&
            !!latestAttempt.finished_at
          : action === "cancel"
            ? !["SUCCEEDED", "CANCELLED", "CANCEL_REQUESTED"].includes(
                job.status,
              ) && !job.cancel_requested_at
            : action === "reconcile"
              ? unknown
              : action === "resolve"
                ? permissions.current.owner &&
                  unknown &&
                  !!latestAttempt &&
                  !latestAttempt.finished_at
                : permissions.current.owner &&
                  !job.automatic_production &&
                  !latestAttempt?.isContinuityRevision &&
                  !!value.deadLetter &&
                  ["FAILED", "CANCELLED"].includes(job.status);
      if (!allowed) {
        setNotice("当前权限或任务状态不允许此操作，请刷新任务。");
        return false;
      }
      let replay: PendingReplay | null = null;
      let replayWasPending = false;
      let body: Record<string, unknown> = { expected_revision: job.revision };
      try {
        if (action === "resolve") {
          const resolution = payload as ResolvePayload | undefined;
          if (
            !resolution?.confirmed ||
            !resolution.evidence_reference ||
            !resolution.receipt
          )
            throw new Error("请填写证据和明确的供应商结果并确认。");
          body = { ...resolution, expected_revision: job.revision };
        }
        if (action === "replay") {
          const reason = payload && "reason" in payload ? payload.reason : "";
          if (!reason.trim() || reason.length > 1000)
            throw new Error("请填写 1–1000 字的重新发起原因。");
          replay = readReplay(projectId, job.id);
          replayWasPending = replay !== null;
          if (replay && replay.reason !== reason)
            throw new Error(
              "上次重新发起结果尚未确认，请沿用原原因重试，以核实同一个新任务。",
            );
          replay ??= {
            projectId,
            sourceJobId: job.id,
            key: crypto.randomUUID(),
            expected_revision: job.revision,
            reason,
          };
          sessionStorage.setItem(
            replayStorageKey(projectId, job.id),
            JSON.stringify(replay),
          );
          setPendingReplay(replay);
          body = {
            expected_revision: replay.expected_revision,
            reason: replay.reason,
          };
        }
      } catch (cause) {
        setNotice(
          action === "replay" &&
            !(cause instanceof Error && cause.message.includes("原因"))
            ? "浏览器无法保存或读取未确认的重新发起命令，请检查会话存储后重试。"
            : message(cause),
        );
        return false;
      }
      mutatingNow.current = true;
      setMutating(true);
      setNotice("");
      setDetailFresh(false);
      fresh.current = false;
      epoch.current++;
      listRead.current?.abort();
      detailRead.current?.abort();
      const controller = new AbortController();
      command.current = controller;
      const valid = () =>
        live.current &&
        currentScope.current === scope &&
        currentSelection.current === job.id;
      try {
        const result = await api<MediaJob>(
          `/projects/${projectId}/generation-jobs/${job.id}/${action}`,
          {
            ...json("POST", body),
            signal: controller.signal,
            ...(replay ? { headers: { "Idempotency-Key": replay.key } } : {}),
          },
        );
        if (replay) {
          clearReplay(replay);
          if (valid()) setPendingReplay(null);
        }
        if (!valid() || controller.signal.aborted) return false;
        remember(result);
        const status = result.status_label || result.status;
        setNotice(
          action === "replay"
            ? `已创建新任务，状态：${status}。原任务历史保留。`
            : action === "cancel"
              ? result.status === "CANCELLED"
                ? "任务已取消。"
                : `已记录取消请求，当前状态：${status}。外部调用可能仍需核验。`
              : action === "retry"
                ? result.status === "FAILED"
                  ? "任务仍为失败，未确认重新排队。请查看调度阻塞与死信原因。"
                  : `重试请求已处理，当前状态：${status}。`
                : `供应商结果已核验，当前状态：${status}。`,
        );
        if (action === "replay") {
          setSelectedId(result.id);
          currentSelection.current = result.id;
          setDetail(null);
          currentDetail.current = null;
          savedDetailKey.current = "";
          updateOffset(0);
          updateAttemptOffset(0);
          updateCallOffset(0);
        } else {
          updateListJob(result);
        }
        return true;
      } catch (cause) {
        // Only a definitive rejection of the very first request proves no replay
        // was created. A later denial cannot disprove an earlier lost response.
        const replayRejected =
          replay !== null &&
          !replayWasPending &&
          cause instanceof ApiError &&
          cause.status >= 400 &&
          cause.status < 500;
        if (replayRejected && replay) {
          try {
            clearReplay(replay);
            if (valid()) setPendingReplay(null);
          } catch {
            // Retain the durable command if storage is temporarily unavailable.
          }
        }
        if (!valid() || controller.signal.aborted) return false;
        if (readDenied(cause)) clearProtectedData();
        setNotice(
          cause instanceof ApiError && cause.status === 409
            ? `${message(cause)}。正在刷新权威状态，请核对后再操作。`
            : replayRejected
              ? `${message(cause)}。本次重新发起已被拒绝，请核对原因后修改并重试。`
              : replay
                ? `${message(cause)}。重新发起结果尚未确认；再次提交同一原因会沿用原命令，避免创建重复任务。`
                : `${message(cause)}。正在刷新任务，请核对服务端结果后再操作。`,
        );
        return false;
      } finally {
        const ownsCommand = command.current === controller;
        if (ownsCommand) {
          command.current = null;
          mutatingNow.current = false;
        }
        if (ownsCommand && live.current && currentScope.current === scope) {
          setMutating(false);
          refreshInBackground();
        }
      }
    },
    [
      projectId,
      scope,
      remember,
      clearProtectedData,
      updateListJob,
      refreshInBackground,
    ],
  );

  const list = listResult?.key === listKey ? listResult : null;
  const queue = queueResult?.key === queueKey ? queueResult : null;
  return {
    jobs: list?.value ?? [],
    loading,
    listReady: list?.value != null,
    error: list?.error ?? "",
    offset,
    hasMore: list?.value?.length === MEDIA_PAGE_SIZE,
    queue: queue?.value ?? null,
    queueError: queue?.error ?? "",
    selectedId,
    selectJob,
    detail,
    detailLoading,
    detailError,
    detailFresh,
    refresh,
    refreshInBackground,
    mutate,
    mutating,
    notice,
    pendingReplay,
    setOffset: (value: number) => {
      selectJob(null);
      updateOffset(boundedOffset(value, MEDIA_PAGE_SIZE));
    },
    attemptOffset,
    setAttemptOffset: (value: number) => {
      setDetailFresh(false);
      fresh.current = false;
      updateAttemptOffset(boundedOffset(value, MEDIA_PAGE_SIZE));
    },
    callOffset,
    setCallOffset: (value: number) => {
      setDetailFresh(false);
      fresh.current = false;
      updateCallOffset(boundedOffset(value, MEDIA_PAGE_SIZE));
    },
  };
}
