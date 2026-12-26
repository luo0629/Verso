"use client";

import { PagePanel } from "@/components/ui-kit";
import {
  EmptyState,
  StatusBadge,
  Notice,
  FormLabel,
} from "@/components/ui-kit";
import { Textarea } from "@/components/ui/textarea";
import { Button } from "@/components/ui/button";
import { useCallback, useEffect, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import { isResourceId } from "@/lib/routes";
import usePagedList from "@/hooks/use-paged-list";
import { useProjectEvents } from "@/features/projects/project-events";
import ListPagination from "@/components/shared/list-pagination";
import { api, json, message } from "@/lib/api/client";
import { eventTypeText } from "@/lib/status";
import { runErrorMessage } from "@/lib/run-errors";
import type { Run } from "@/types/api";
import CharacterMatching from "@/features/story/components/character-matching";
import ImpactButton from "@/features/dependencies/components/impact-button";
import ScreenwriterProgress from "@/features/tasks/components/screenwriter-progress";
import { NarrativeApproval } from "@/features/editor/components/script-narrative";
import {
  StoryboardPerformanceApproval,
  type PerformanceReviewInput,
} from "@/features/editor/components/performance-review";
import ArtProgress from "./art-progress";
import MediaTasks from "./media-tasks";
import { useAuth } from "@/features/auth/auth-context";
import type { HistoryFilter } from "./task-cleanup";
import ProducerStart from "./producer-start";
import ProducerProgress from "./producer-progress";
import AgentLivePanel from "./agent-live-panel";

type Act = (action: () => Promise<unknown>) => Promise<boolean>;
function reviewVersionId(run: Run) {
  return run.pending_review && "version_id" in run.pending_review
    ? run.pending_review.version_id
    : "";
}
type TaskProps = {
  projectId: string;
  episodeId: string;
  runs: Run[];
  pagination: React.ReactNode;
  owner: boolean;
  writable: boolean;
  busy: boolean;
  act: Act;
  reload: () => Promise<void>;
};

export function useTaskHistory({
  projectId,
  episodeId,
  reload,
}: Pick<TaskProps, "projectId" | "episodeId" | "reload">) {
  const { user } = useAuth();
  const mediaKey = `verso:media-history:${user.id}:${projectId}`;
  const runsKey = `verso:run-history:${user.id}:${episodeId}`;
  const [history, setHistory] = useState<HistoryFilter | null>(null);
  const [storageError, setStorageError] = useState("");
  useEffect(() => {
    function read() {
      try {
        setHistory({
          media: localStorage.getItem(mediaKey) ?? "",
          runs: localStorage.getItem(runsKey) ?? "",
        });
      } catch {
        setHistory({ media: "", runs: "" });
        setStorageError("浏览器禁止保存清理时间，筛选仅在当前页面生效。");
      }
    }
    read();
    window.addEventListener("storage", read);
    return () => window.removeEventListener("storage", read);
  }, [mediaKey, runsKey]);

  function changeHistory(cutoff: string) {
    const url = new URL(window.location.href);
    url.searchParams.delete("generation_job");
    url.searchParams.delete("run");
    window.history.replaceState(null, "", url);
    try {
      for (const key of [mediaKey, runsKey]) {
        if (cutoff) localStorage.setItem(key, cutoff);
        else localStorage.removeItem(key);
      }
    } catch {
      setStorageError("浏览器禁止保存清理时间，筛选仅在当前页面生效。");
    }
    setHistory({ media: cutoff, runs: cutoff });
    void reload().catch((cause: unknown) => setStorageError(message(cause)));
  }
  return { history, changeHistory, storageError };
}

export default function Tasks({
  taskHistory,
  ...props
}: TaskProps & { taskHistory: ReturnType<typeof useTaskHistory> }) {
  const { history, changeHistory, storageError } = taskHistory;
  if (!history) return null;
  return (
    <>
      {storageError && <Notice tone="error">{storageError}</Notice>}
      <TaskList
        key={`${props.episodeId}:${history.runs}:${history.media}`}
        {...props}
        history={history}
        onHistoryChange={changeHistory}
      />
    </>
  );
}

function TaskList({
  projectId,
  episodeId,
  runs: allRuns,
  owner,
  writable,
  busy,
  act,
  reload,
  pagination,
  history,
  onHistoryChange,
}: TaskProps & {
  history: HistoryFilter;
  onHistoryChange: (cutoff: string) => void;
}) {
  // The canvas still needs the original workflow list and evidence.
  const recent = usePagedList<Run>(
    `/episodes/${episodeId}/runs?history_after=${encodeURIComponent(history.runs)}`,
  );
  const refreshRecent = recent.reload;
  useEffect(() => {
    if (history.runs) void refreshRecent().catch(() => undefined);
  }, [history.runs, allRuns, refreshRecent]);
  const runs = history.runs ? recent.rows : allRuns;
  const [eventRun, setEventRun] = useState("");
  const [historyOpen, setHistoryOpen] = useState(false);
  const [reviewInputs, setReviewInputs] = useState<
    Record<string, PerformanceReviewInput>
  >({});
  const [storyboardSchemas, setStoryboardSchemas] = useState<
    Record<string, boolean>
  >({});
  const storyboardReady = useCallback(
    (id: string, supportsIntent: boolean) =>
      setStoryboardSchemas((schemas) => ({ ...schemas, [id]: supportsIntent })),
    [],
  );
  const [readyCandidates, setReadyCandidates] = useState<string[]>([]);
  const candidateReady = useCallback(
    (id: string) =>
      setReadyCandidates((ids) => (ids.includes(id) ? ids : [...ids, id])),
    [],
  );
  const requestedRun = useSearchParams().get("run");
  const pinScope = `${episodeId}:${requestedRun ?? ""}`;
  const currentPinScope = useRef(pinScope);
  currentPinScope.current = pinScope;
  const [pinned, setPinned] = useState<Run | null>(null);
  const [pinError, setPinError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    setPinned(null);
    setPinError("");
    if (requestedRun && isResourceId(requestedRun))
      void api<Run>(`/runs/${requestedRun}`, { signal: controller.signal })
        .then((row) => {
          if (controller.signal.aborted) return;
          if (row.id !== requestedRun || row.episode_id !== episodeId)
            throw new Error("任务不属于当前剧集。");
          setPinned(row);
        })
        .catch((error: unknown) => {
          if (!controller.signal.aborted) setPinError(message(error));
        });
    return () => controller.abort();
  }, [requestedRun, episodeId]);
  const visibleRuns =
    pinned &&
    pinned.id === requestedRun &&
    pinned.episode_id === episodeId &&
    !runs.some((row) => row.id === pinned.id)
      ? [pinned, ...runs]
      : runs;
  const primaryRuns = visibleRuns.filter(
    (run, index) =>
      index === 0 ||
      run.id === requestedRun ||
      ["QUEUED", "RUNNING", "WAITING_REVIEW"].includes(run.status),
  );
  const primaryIds = new Set(primaryRuns.map((run) => run.id));
  const historyRuns = visibleRuns.filter((run) => !primaryIds.has(run.id));
  const activeCount = primaryRuns.filter(
    (run) => run.status === "QUEUED" || run.status === "RUNNING",
  ).length;
  const reviewCount = primaryRuns.filter(
    (run) => run.status === "WAITING_REVIEW",
  ).length;
  useEffect(() => {
    setHistoryOpen(false);
    setEventRun("");
  }, [episodeId]);
  async function action(
    run: Run,
    command: string,
    decision?: string,
    impact_digest?: string,
  ) {
    if (run.workflow_type === "producer" || run.automatic_production_id)
      return false;
    const versionId = reviewVersionId(run);
    const input = reviewInputs[versionId] ?? { intentOnly: false, comment: "" };
    const payload =
      command === "resume"
        ? {
            ...run.pending_review,
            decision,
            comment: input.comment,
            ...(decision === "APPROVE" &&
            run.pending_review?.resource_type === "storyboard" &&
            storyboardSchemas[versionId] === true &&
            input.intentOnly
              ? { performance_intent_only: true }
              : {}),
            expected_revision: run.revision,
            impact_digest,
          }
        : undefined;
    return act(async () => {
      await api(`/runs/${run.id}/${command}`, {
        ...json("POST", payload),
        ...(command === "restart"
          ? { headers: { "Idempotency-Key": crypto.randomUUID() } }
          : {}),
      });
      await reload();
      if (pinned?.id === run.id) {
        setPinned(null);
        try {
          const latest = await api<Run>(`/runs/${run.id}`);
          if (
            currentPinScope.current === pinScope &&
            latest.id === run.id &&
            latest.episode_id === episodeId
          )
            setPinned(latest);
        } catch (cause) {
          if (currentPinScope.current === pinScope)
            setPinError(
              `操作已保存；指定任务刷新失败，请重新打开：${message(cause)}`,
            );
        }
      }
      setReviewInputs((inputs) => ({
        ...inputs,
        [versionId]: { intentOnly: false, comment: "" },
      }));
    });
  }
  function renderRunCard(run: Run, featured = false) {
    return (
      <article
        className="task"
        data-status={run.status}
        data-workflow={run.workflow_type}
        key={run.id}
        id={`run-${run.id}`}
        aria-label={requestedRun === run.id ? "所选创作任务" : undefined}
      >
        <div className="task-heading flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 flex-col gap-1.5">
            <div className="flex flex-wrap items-center gap-2">
              <strong>
                {run.workflow_type === "producer"
                  ? run.automatic_production_id
                    ? "短剧自动制作"
                    : "Producer 生产协作"
                  : run.workflow_type === "continuity_review"
                    ? "画面连续性审查"
                    : run.workflow_type === "art_proposal"
                      ? "美术提案生成"
                      : ["script_rewrite", "script_rewrite_draft"].includes(
                            run.workflow_type,
                          )
                        ? "剧本局部改写"
                        : run.workflow_type === "script_draft"
                          ? "剧本草稿"
                          : run.workflow_type === "story_outline"
                            ? "分集大纲"
                            : run.workflow_type === "story_analysis"
                              ? "故事提炼"
                              : run.workflow_type === "storyboard"
                                ? "分镜创作"
                                : "剧本与分镜创作"}
              </strong>
              {featured && historyRuns.length > 0 && (
                <span className="text-xs text-muted-foreground">最新一次</span>
              )}
            </div>
            <p className="muted text-xs text-muted-foreground">
              {new Date(run.created_at).toLocaleString("zh-CN")}
            </p>
          </div>
          <StatusBadge status={run.status} />
        </div>
        {(run.status === "QUEUED" || run.status === "RUNNING") && (
          <AgentLivePanel
            run={run}
            writable={writable && (!run.automatic_production_id || owner)}
          />
        )}
        {run.workflow_type === "producer" && (
          <ProducerProgress
            projectId={projectId}
            run={run}
            writable={writable && (!run.automatic_production_id || owner)}
            busy={busy}
            reload={reload}
          />
        )}
        {[
          "screenwriter/1.0",
          "screenwriter-outline/1.0",
          "screenwriter/2.0",
          "screenwriter-rewrite/1.0",
          "screenwriter-series/1.0",
          "screenwriter-series-rewrite/1.0",
          "production/1.0",
          "production/2.0",
          "production/3.0",
          "production/4.0",
          "production/5.0",
          "production/6.0",
        ].includes(run.workflow_version ?? "") && (
          <ScreenwriterProgress
            run={run}
            writable={writable && !run.automatic_production_id}
            busy={busy}
            act={act}
            reload={reload}
          />
        )}
        {[
          "director/1.0",
          "director/2.0",
          "director/3.0",
          "director/4.0",
          "production/1.0",
          "production/2.0",
          "production/3.0",
          "production/4.0",
          "production/5.0",
          "production/6.0",
        ].includes(run.workflow_version ?? "") && (
          <ScreenwriterProgress
            agent="director"
            run={run}
            writable={writable && !run.automatic_production_id}
            busy={busy}
            act={act}
            reload={reload}
          />
        )}
        {run.workflow_type === "art_proposal" && (
          <ArtProgress
            run={run}
            writable={writable && !run.automatic_production_id}
            busy={busy}
            act={act}
            reload={reload}
          />
        )}
        {run.error_code &&
          !["art_proposal", "producer"].includes(run.workflow_type) && (
            <Notice tone="error" className="error" role="alert">
              {runErrorMessage(run.error_code)}
            </Notice>
          )}
        {run.automatic_production_id && run.pending_review && (
          <p className="text-sm text-muted-foreground">
            本环节由短剧制作流程处理。
          </p>
        )}
        {!run.automatic_production_id &&
          run.pending_review &&
          ["script", "storyboard"].includes(run.pending_review.resource_type) &&
          "version_id" in run.pending_review && (
            <p>
              等待审核：
              {run.pending_review.resource_type === "script" ? "剧本" : "分镜"}
              版本
            </p>
          )}
        {owner &&
          writable &&
          !run.automatic_production_id &&
          run.pending_review &&
          ["script", "storyboard"].includes(run.pending_review.resource_type) &&
          "version_id" in run.pending_review && (
            <>
              {run.pending_review.resource_type === "script" && (
                <NarrativeApproval
                  key={run.pending_review.version_id}
                  episodeId={run.episode_id}
                  versionId={run.pending_review.version_id}
                  onReady={candidateReady}
                />
              )}
              {run.pending_review.resource_type === "storyboard" && (
                <StoryboardPerformanceApproval
                  key={run.pending_review.version_id}
                  episodeId={run.episode_id}
                  versionId={run.pending_review.version_id}
                  value={
                    reviewInputs[run.pending_review.version_id] ?? {
                      intentOnly: false,
                      comment: "",
                    }
                  }
                  disabled={busy}
                  onReady={storyboardReady}
                  onChange={(value) =>
                    setReviewInputs((inputs) => ({
                      ...inputs,
                      [reviewVersionId(run)]: value,
                    }))
                  }
                />
              )}
              <FormLabel>
                {reviewInputs[run.pending_review.version_id]?.intentOnly
                  ? "表演意图确认理由（必填）"
                  : "审核意见"}
                <Textarea
                  value={
                    reviewInputs[run.pending_review.version_id]?.comment ?? ""
                  }
                  onChange={(event) => {
                    const versionId = reviewVersionId(run);
                    const comment = event.target.value;
                    setReviewInputs((inputs) => ({
                      ...inputs,
                      [versionId]: {
                        intentOnly: inputs[versionId]?.intentOnly ?? false,
                        comment,
                      },
                    }));
                  }}
                  maxLength={2000}
                  placeholder="记录这次创作决定的原因"
                />
              </FormLabel>
              <div className="button-row flex flex-wrap items-center gap-2">
                <ImpactButton
                  variant="default"
                  size="lg"
                  className=""
                  disabled={
                    busy ||
                    (run.pending_review.resource_type === "storyboard" &&
                      (storyboardSchemas[run.pending_review.version_id] ===
                        undefined ||
                        (reviewInputs[run.pending_review.version_id]
                          ?.intentOnly === true &&
                          !reviewInputs[
                            run.pending_review.version_id
                          ]?.comment.trim()))) ||
                    (run.pending_review.resource_type === "script" &&
                      !readyCandidates.includes(run.pending_review.version_id))
                  }
                  endpoint={`/episodes/${run.episode_id}/${run.pending_review.resource_type}s/${run.pending_review.version_id}/dependency-impact`}
                  onConfirm={(digest) =>
                    action(run, "resume", "APPROVE", digest)
                  }
                >
                  {reviewInputs[run.pending_review.version_id]?.intentOnly
                    ? "仅确认表演意图并继续"
                    : "批准并继续"}
                </ImpactButton>
                <Button
                  variant="outline"
                  size="lg"
                  disabled={busy}
                  onClick={() => void action(run, "resume", "REJECT")}
                >
                  驳回该版本
                </Button>
              </div>
            </>
          )}
        {!run.automatic_production_id &&
          run.pending_review?.resource_type === "continuity_review" && (
            <p className="text-sm text-muted-foreground">
              {run.pending_review.destination === "REVISION_REQUIRED"
                ? "画面需要局部修订，请在素材审查页处理。"
                : run.pending_review.destination === "READY_FOR_REVIEW"
                  ? "审查已完成，等待人工批准并选用素材。"
                  : "审查已暂停，请在素材审查页处理人工决定。"}
            </p>
          )}
        {run.pending_review?.resource_type === "script" && (
          <CharacterMatching
            episodeId={run.episode_id}
            sourceType="scripts"
            versionId={run.pending_review.version_id}
            writable={writable}
            busy={busy}
          />
        )}
        <div className="button-row flex flex-wrap items-center gap-2">
          {writable &&
            !run.automatic_production_id &&
            run.workflow_type !== "producer" &&
            ["QUEUED", "WAITING_REVIEW"].includes(run.status) && (
              <Button
                variant="outline"
                size="lg"
                disabled={busy}
                onClick={() => {
                  if (window.confirm("取消此任务？已有版本会保留。"))
                    void action(run, "cancel");
                }}
              >
                取消任务
              </Button>
            )}
          {writable &&
            !run.automatic_production_id &&
            run.status === "FAILED" &&
            !["art_proposal", "producer"].includes(run.workflow_type) && (
              <Button
                variant="outline"
                size="lg"
                disabled={busy}
                onClick={() => void action(run, "retry")}
              >
                重试任务
              </Button>
            )}
          {writable &&
            !run.automatic_production_id &&
            run.workflow_type !== "producer" &&
            run.status === "FAILED" && (
              <Button
                variant="outline"
                size="lg"
                disabled={busy}
                onClick={() => void action(run, "restart")}
              >
                使用当前配置重新发起
              </Button>
            )}
          <Button
            variant="outline"
            size="lg"
            disabled={busy}
            onClick={() => setEventRun(run.id)}
          >
            查看执行记录
          </Button>
        </div>
        {writable &&
          !run.automatic_production_id &&
          run.workflow_type !== "producer" &&
          run.status === "FAILED" && (
            <p className="text-xs text-muted-foreground">
              重试沿用原配置；重新发起会保留原业务输入，使用当前账号配置创建新任务。原调用结果未知时须先核验。
            </p>
          )}
      </article>
    );
  }
  return (
    <div className="tasks">
      <PagePanel
        className="tasks-overview"
        title="创作任务与审核"
        description="默认展示最新一次及进行中的任务；历史记录可按需展开查阅。"
        drawing="review"
      >
        <ul className="task-summary" aria-label="已载入任务状态">
          <li data-status="RUNNING">
            进行中 <strong>{activeCount}</strong>
          </li>
          <li data-status="WAITING_REVIEW">
            待你审核 <strong>{reviewCount}</strong>
          </li>
          <li>
            已载入 <strong>{visibleRuns.length}</strong>
          </li>
        </ul>
        {pinError && <Notice tone="error">{pinError}</Notice>}
        {visibleRuns.length === 0 ? (
          <EmptyState className="empty compact rounded-lg border bg-muted/20 py-10">
            <h3>{history.runs ? "暂无新的创作任务" : "还没有创作任务"}</h3>
            {!history.runs && (
              <p>回到创作画布，在故事起点写下灵感并生成剧本。</p>
            )}
          </EmptyState>
        ) : (
          <div className="flex min-w-0 flex-col gap-3">
            <div
              className={
                primaryRuns.length > 1
                  ? "task-list task-list-multiple"
                  : "task-list"
              }
            >
              {primaryRuns.map((run, index) => renderRunCard(run, index === 0))}
            </div>
            {historyRuns.length > 0 && (
              <details
                className="studio-disclosure studio-disclosure-inline"
                open={historyOpen}
                onToggle={(event) => setHistoryOpen(event.currentTarget.open)}
              >
                <summary>查看更早的历史任务（{historyRuns.length} 条）</summary>
                {historyOpen && (
                  <div
                    className="task-list task-history task-scrollport"
                    role="group"
                    aria-label="历史创作任务"
                    tabIndex={0}
                  >
                    {historyRuns.map((run) => renderRunCard(run, false))}
                  </div>
                )}
              </details>
            )}
          </div>
        )}
        {history.runs ? (
          <ListPagination {...recent} label="任务" count={runs.length} />
        ) : (
          pagination
        )}
        {eventRun && (
          <EventHistory
            key={eventRun}
            runId={eventRun}
            close={() => setEventRun("")}
          />
        )}
      </PagePanel>
      <MediaTasks
        key={`${projectId}:${episodeId}`}
        history={history}
        onHistoryChange={onHistoryChange}
        projectId={projectId}
        episodeId={episodeId}
        owner={owner}
        writable={writable}
        busy={busy}
      />
      <details className="studio-disclosure studio-disclosure-inline tasks-advanced">
        <summary>高级：手动交互式制片</summary>
        <div>
          <ProducerStart
            projectId={projectId}
            episodeId={episodeId}
            writable={writable}
            busy={busy}
            reload={reload}
          />
        </div>
      </details>
    </div>
  );
}

type RunEvent = {
  id: string;
  event_type: string;
  created_at: string;
  payload_json: unknown;
};
function EventHistory({ runId, close }: { runId: string; close: () => void }) {
  const events = usePagedList<RunEvent>("/runs/" + runId + "/events");
  const { reload } = events;
  useProjectEvents(() => {
    void reload().catch(() => {});
  }, ["run"]);
  useEffect(() => {
    void reload().catch(() => {});
  }, [reload]);
  return (
    <section
      className="event-panel flex min-w-0 flex-col gap-4 border-t pt-4"
      aria-label="执行记录"
    >
      <div className="section-heading flex flex-wrap items-center justify-between gap-2 border-b pb-3">
        <div className="flex flex-col gap-0.5">
          <h3 className="text-base font-semibold tracking-tight">执行记录</h3>
          <p className="muted text-xs text-muted-foreground">按时间从早到晚</p>
        </div>
        <Button variant="outline" size="sm" onClick={close}>
          收起记录
        </Button>
      </div>
      {events.loaded && !events.rows.length && (
        <p className="hint rounded-xl border border-dashed bg-muted/20 px-4 py-6 text-center text-xs leading-relaxed text-muted-foreground">
          暂无执行记录
        </p>
      )}
      {events.rows.length > 0 && (
        <ol
          className="task-timeline task-scrollport flex flex-col divide-y divide-border"
          tabIndex={0}
        >
          {events.rows.map((event) => {
            const label = eventTypeText(event.event_type);
            const failed =
              event.event_type.includes("failed") ||
              event.event_type.includes("error");
            const finished =
              event.event_type.includes("finished") ||
              event.event_type.includes("succeeded") ||
              event.event_type.includes("approved");
            return (
              <li
                key={event.id}
                className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 py-2.5 text-sm"
              >
                <span
                  className={
                    failed
                      ? "size-2 shrink-0 rounded-full bg-destructive"
                      : finished
                        ? "size-2 shrink-0 rounded-full bg-primary"
                        : "size-2 shrink-0 rounded-full bg-muted-foreground/60"
                  }
                  aria-hidden="true"
                />
                <strong className="font-medium text-foreground">
                  {label}
                  {label !== event.event_type && (
                    <span className="sr-only">（{event.event_type}）</span>
                  )}
                </strong>
                <time className="ms-auto text-xs text-muted-foreground tabular-nums">
                  {new Date(event.created_at).toLocaleTimeString("zh-CN")}
                </time>
              </li>
            );
          })}
        </ol>
      )}
      <ListPagination {...events} label="事件" count={events.rows.length} />
    </section>
  );
}
