"use client";

import { RemoveMedia } from "@/features/assets/components/media-trash";
import {
  useCallback,
  type ReactNode,
  useEffect,
  useRef,
  useState,
} from "react";
import { useSearchParams } from "next/navigation";
import { isResourceId } from "@/lib/routes";
import { Button } from "@/components/ui/button";
import { Notice } from "@/components/ui-kit";
import { ApiError, message } from "@/lib/api/client";
import type { Episode } from "@/types/api";
import { asMachineReport, renderingApi } from "../api";
import type { HumanReview, RenderDelivery } from "../types";
import useRenderList from "../hooks/use-render-list";
import useRenderDetail from "../hooks/use-render-detail";
import useRenderMutation from "../hooks/use-render-mutation";
import DeliveryPreview from "./delivery-preview";
import RenderReport from "./render-report";
import RenderReviewActions from "./render-review-actions";
import { bytes, date, renderLabel } from "./render-format";

const idOf = (row: { id: string }) => row.id;
export default function DeliveryHistory({
  episode,
  owner,
  writable,
  unavailable,
  refresh,
  settingsButton,
  onEmpty,
  onRemoved,
}: {
  settingsButton: ReactNode;
  onEmpty: (empty: boolean) => void;
  onRemoved: () => void;
  episode: Episode;
  owner: boolean;
  writable: boolean;
  unavailable: (cause: unknown) => void;
  refresh: number;
}) {
  const fetchPage = useCallback(
    (cursor: string | undefined, signal: AbortSignal) =>
      renderingApi.listDeliveries(episode.id, cursor, signal),
    [episode.id],
  );
  const rows = useRenderList<RenderDelivery, string>(
    episode.id,
    fetchPage,
    idOf,
    unavailable,
    true,
  );
  const requested = useSearchParams().get("delivery");
  const requestedId = requested && isResourceId(requested) ? requested : "";
  const [selection, setSelection] = useState({
    request: requestedId,
    id: requestedId,
  });
  const selectedId =
    selection.request === requestedId ? selection.id : requestedId;
  const setSelectedId = (id: string) =>
    setSelection({ request: requestedId, id });
  const selected = selectedId
    ? rows.rows.find((row) => row.id === selectedId)
    : rows.rows[0];
  useEffect(() => {
    if (refresh) void rows.load();
  }, [refresh, rows.load]);
  useEffect(() => {
    if (!rows.loading && !rows.error) onEmpty(!selectedId && !rows.rows.length);
  }, [rows.loading, rows.error, rows.rows.length, selectedId, onEmpty]);
  const currentId = selectedId || selected?.id;
  const versions = (rows.rows.length > 1 ||
    rows.hasMore ||
    (currentId && !selected)) && (
    <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
      <span className="text-muted-foreground">版本</span>
      <select
        aria-label="切换成片版本"
        className="min-w-0 max-w-full cursor-pointer rounded-md border bg-card p-2 text-sm"
        value={currentId}
        onChange={(event) => setSelectedId(event.target.value)}
      >
        {currentId && !selected && <option value={currentId}>当前成片</option>}
        {rows.rows.map((item) => (
          <option key={item.id} value={item.id}>
            v{item.version_no} · {renderLabel(item.acceptance.phase)}
            {item.stale ? " · 已失效" : ""}
          </option>
        ))}
      </select>
      {rows.hasMore && (
        <Button
          variant="ghost"
          size="sm"
          disabled={rows.loading}
          onClick={() => void rows.load(true)}
        >
          加载更多成片
        </Button>
      )}
    </div>
  );
  return (
    <section aria-label="成片历史" className="film-history min-w-0">
      {rows.error && <Notice tone="error">{rows.error}</Notice>}
      {rows.loading && !currentId && <p role="status">正在读取成片…</p>}
      {currentId && (
        <DeliveryDetail
          key={currentId}
          episode={episode}
          artifactId={currentId}
          owner={owner}
          writable={writable}
          unavailable={unavailable}
          refresh={refresh}
          versions={versions}
          settingsButton={settingsButton}
          onStart={() => setSelectedId(currentId)}
          onRemoved={async () => {
            const next = rows.rows.find((item) => item.id !== currentId);
            if (requestedId) {
              const url = new URL(window.location.href);
              url.searchParams.delete("delivery");
              window.history.replaceState(null, "", url);
            }
            rows.clear();
            onRemoved();
            setSelectedId(next?.id ?? "");
            await rows.load();
          }}
        />
      )}
    </section>
  );
}

function DeliveryDetail({
  episode,
  artifactId,
  versions,
  settingsButton,
  onStart,
  onRemoved,
  owner,
  writable,
  unavailable,
  refresh,
}: {
  episode: Episode;
  artifactId: string;
  versions: ReactNode;
  settingsButton: ReactNode;
  onStart: () => void;
  onRemoved: () => Promise<void>;
  owner: boolean;
  writable: boolean;
  unavailable: (cause: unknown) => void;
  refresh: number;
}) {
  const fetchDetail = useCallback(
    async (signal: AbortSignal) => {
      const value = await renderingApi.getDelivery(
        episode.id,
        artifactId,
        signal,
      );
      if (
        value.id !== artifactId ||
        value.project_id !== episode.project_id ||
        value.episode_id !== episode.id
      )
        throw new Error("成片与指定项目、剧集或版本不一致。");
      return value;
    },
    [episode.id, episode.project_id, artifactId],
  );
  const detail = useRenderDetail(
    artifactId,
    fetchDetail,
    unavailable,
    true,
    true,
  );
  const fetchReport = useCallback(
    async (signal: AbortSignal) => {
      try {
        return await renderingApi.getReport(episode.id, artifactId, signal);
      } catch (cause) {
        if (cause instanceof ApiError && cause.status === 404)
          throw new ApiError(
            404,
            cause.code,
            "该成片没有可读取的机器报告。历史成片和授权预览仍可查看。",
            cause.requestId,
          );
        throw cause;
      }
    },
    [episode.id, artifactId],
  );
  const reportUnavailable = useCallback(
    (cause: unknown) => {
      if (!(cause instanceof ApiError && cause.status === 404))
        unavailable(cause);
    },
    [unavailable],
  );
  const report = useRenderDetail(
    artifactId,
    fetchReport,
    reportUnavailable,
    false,
  );
  const reportOpened = useRef(false);
  const [review, setReview] = useState<HumanReview | null>(null);
  const [reviewError, setReviewError] = useState("");
  const reviewRead = useRef<AbortController | null>(null);
  const reviewGeneration = useRef(0);
  const mutation = useRenderMutation(
    artifactId,
    writable && owner,
    unavailable,
  );
  const reviewId = detail.data?.acceptance.review_id;
  useEffect(() => {
    const generation = ++reviewGeneration.current;
    reviewRead.current?.abort();
    setReview(null);
    setReviewError("");
    if (!reviewId) return;
    const controller = new AbortController();
    reviewRead.current = controller;
    void renderingApi
      .getHumanReview(reviewId, controller.signal)
      .then((next) => {
        if (
          !controller.signal.aborted &&
          generation === reviewGeneration.current
        )
          setReview(next);
      })
      .catch((cause) => {
        if (
          !controller.signal.aborted &&
          generation === reviewGeneration.current
        ) {
          setReviewError(message(cause));
          unavailable(cause);
        }
      });
    return () => controller.abort();
  }, [reviewId, unavailable]);
  const refreshed = useRef(refresh);
  useEffect(() => {
    if (refresh !== refreshed.current) {
      refreshed.current = refresh;
      detail.refresh();
      if (reportOpened.current) void report.load();
    }
  }, [refresh, detail.refresh, report.load]);
  async function requestWarnings() {
    invalidateReviewRead();
    await mutation.mutate(
      (signal) =>
        renderingApi.requestWarningReview(episode.id, artifactId, signal),
      setReview,
      "交付警告已提交给拥有者，请逐项核对后作出决定。",
    );
  }
  function invalidateReviewRead() {
    ++reviewGeneration.current;
    reviewRead.current?.abort();
    setReviewError("");
  }
  async function decide(decision: "APPROVE" | "REJECT", comment: string) {
    if (!review) return;
    invalidateReviewRead();
    await mutation.mutate(
      async (signal) => {
        await renderingApi.decideReview(review, decision, comment, signal);
        return renderingApi.getHumanReview(review.id, signal);
      },
      setReview,
      "人工决定已保存。请核对决定，再单独恢复交付确认。",
    );
  }
  async function resume() {
    if (!review) return;
    invalidateReviewRead();
    await mutation.mutate(
      async (signal) => {
        await renderingApi.resumeReview(review, signal);
        const [nextReview, nextDetail, nextReport] = await Promise.all([
          renderingApi.getHumanReview(review.id, signal),
          renderingApi.getDelivery(episode.id, artifactId, signal),
          renderingApi.getReport(episode.id, artifactId, signal),
        ]);
        return { nextReview, nextDetail, nextReport };
      },
      (next) => {
        setReview(next.nextReview);
        detail.setData(next.nextDetail);
        report.setData(next.nextReport);
      },
      "交付确认已恢复，当前交付结论已重新读取。",
    );
  }
  const row = detail.data;
  const machine = report.data
    ? asMachineReport(report.data.report.details)
    : null;
  return (
    <section aria-label="当前成片版本" className="flex min-w-0 flex-col gap-4">
      {detail.loading && !row && <p role="status">正在核对精确成片版本…</p>}
      {detail.error && (
        <Notice tone="error">
          {detail.error}
          <Button variant="outline" onClick={() => detail.refresh()}>
            重试读取成片
          </Button>
        </Notice>
      )}
      {row && (
        <>
          <DeliveryPreview
            key={row.id}
            projectId={episode.project_id}
            episodeId={episode.id}
            delivery={row}
            onUnavailable={unavailable}
            onStart={onStart}
            panel={(download) => (
              <aside className="film-panel">
                <div>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <h4
                      className="text-lg font-semibold"
                      aria-label={"成片版本 v" + row.version_no}
                    >
                      {renderLabel(row.profile)} v{row.version_no}
                    </h4>
                    {row.is_delivery && row.acceptance.is_delivery ? (
                      <span className="text-sm font-medium text-success">
                        {row.acceptance.phase === "COMPLETED"
                          ? "✓ 已交付"
                          : renderLabel(row.acceptance.phase)}
                      </span>
                    ) : (
                      <span className="text-xs text-muted-foreground">
                        {row.profile === "PREVIEW"
                          ? "仅供预览"
                          : "尚未满足正式交付条件"}
                      </span>
                    )}
                  </div>
                  <time
                    dateTime={row.created_at}
                    className="mt-1 block text-xs text-muted-foreground"
                  >
                    {date(row.created_at)} 生成
                  </time>
                </div>
                <div className="film-actions grid gap-2">
                  {download}
                  {settingsButton}
                </div>
                <dl className="film-specs">
                  <dt>时长</dt>
                  <dd>
                    {Math.floor(Math.round(row.duration_ms / 1000) / 60)}:
                    {String(Math.round(row.duration_ms / 1000) % 60).padStart(
                      2,
                      "0",
                    )}
                  </dd>
                  <dt>画面</dt>
                  <dd>
                    {row.output.width} × {row.output.height}　{row.output.fps}{" "}
                    fps
                  </dd>
                  <dt>文件大小</dt>
                  <dd>{bytes(row.byte_size)}</dd>
                </dl>
                {versions}
                <div className="mt-auto flex flex-wrap items-center justify-between gap-1 border-t pt-3">
                  {row.report_file_id && (
                    <Button
                      variant="ghost"
                      className="px-1"
                      aria-label="查看报告"
                      disabled={report.loading}
                      aria-expanded={!!report.data}
                      onClick={() => {
                        if (report.data) {
                          reportOpened.current = false;
                          report.setData(null);
                          return;
                        }
                        reportOpened.current = true;
                        void report.load();
                      }}
                    >
                      {report.loading
                        ? "加载中…"
                        : report.data
                          ? "收起详情"
                          : "交付详情"}
                    </Button>
                  )}
                  {owner && writable && (
                    <RemoveMedia
                      projectId={episode.project_id}
                      id={row.asset_version_id}
                      name={
                        "成片 v" +
                        row.version_no +
                        " · " +
                        renderLabel(row.profile)
                      }
                      onChanged={onRemoved}
                    />
                  )}
                </div>
              </aside>
            )}
          />
          {row.stale && (
            <Notice tone="error">
              此成片引用的素材已失效。历史文件保留，需核对上游后重新渲染。
            </Notice>
          )}
          {row.acceptance.blocking_issues.length > 0 && (
            <Notice tone="error">
              <ul className="list-inside list-disc">
                {row.acceptance.blocking_issues.map((issue) => (
                  <li key={issue}>{issue}</li>
                ))}
              </ul>
            </Notice>
          )}
          {report.error && <Notice tone="error">{report.error}</Notice>}
          {report.data && <RenderReport report={report.data} />}
          {machine &&
            machine.warnings.length > 0 &&
            !report.data?.acceptance.warnings_confirmed &&
            owner &&
            writable &&
            !row.stale &&
            !review && (
              <Button
                className="self-start"
                disabled={mutation.busy}
                onClick={() => void requestWarnings()}
              >
                申请交付警告确认
              </Button>
            )}
          {mutation.error && <Notice tone="error">{mutation.error}</Notice>}
          {mutation.notice && <Notice tone="success">{mutation.notice}</Notice>}
          {reviewError && <Notice tone="error">{reviewError}</Notice>}
          {review && (
            <RenderReviewActions
              key={review.id}
              review={review}
              allowed={owner && writable}
              busy={mutation.busy}
              onDecision={decide}
              onResume={resume}
            />
          )}
        </>
      )}
    </section>
  );
}
