"use client";

import { Check, Download } from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Notice } from "@/components/ui-kit";
import VoicePicker from "@/features/audio/components/voice-picker";
import ImpactButton from "@/features/dependencies/components/impact-button";
import useRenderDetail from "@/features/rendering/hooks/use-render-detail";
import { onServiceSaved } from "@/features/settings/service-settings-api";
import { api, ApiError, message } from "@/lib/api/client";
import {
  episodePath,
  isResourceId,
  productionDeliveryPath,
  productionTaskPath,
} from "@/lib/routes";
import {
  artCorrectionErrors,
  directorSceneErrors,
  runErrorMessage,
} from "@/lib/run-errors";

type ShortDramaIssue = {
  phase: string;
  code: string;
  detail?: string | null;
  service_kind: string | null;
  supplier: string | null;
  model: string | null;
  task?: { id: string; family: "WORKFLOW" | "GENERATION" };
};

type ShortDramaPreflight = {
  issues: ShortDramaIssue[];
  needed_voices: { speaker: string; character_asset_id: string | null }[];
  blocked_voices: { speaker: string; reason: string }[];
};

type Props = {
  episodeId: string;
  projectId: string;
  scriptId: string;
  version: number;
  awaitingApproval: boolean;
  unsavedScript: boolean;
  disabled: boolean;
  onStarted: () => Promise<void>;
  onUnavailable: (cause: unknown) => void;
};

export default function ShortDramaStart({
  episodeId,
  projectId,
  scriptId,
  version,
  awaitingApproval,
  unsavedScript,
  disabled,
  onStarted,
  onUnavailable,
}: Props) {
  const [rights, setRights] = useState(false);
  const [pending, setPending] = useState(false);
  const [retryError, setRetryError] = useState("");
  const intent = useRef<{ body: string; key: string } | null>(null);
  const preflightPath = `/episodes/${episodeId}/short-drama/preflight?script_version_id=${encodeURIComponent(scriptId)}`;
  const readPreflight = useCallback(
    (signal: AbortSignal) =>
      api<ShortDramaPreflight>(preflightPath, { signal, cache: "no-store" }),
    [preflightPath],
  );
  const preflight = useRenderDetail(
    preflightPath,
    readPreflight,
    onUnavailable,
  );
  const refreshPreflight = preflight.refresh;
  useEffect(
    () =>
      onServiceSaved((kind) => {
        if (kind === "speech") refreshPreflight();
      }),
    [refreshPreflight],
  );
  const readiness = preflight.data;
  const controlsLocked = disabled || pending || !!intent.current;
  const ready =
    !controlsLocked &&
    !unsavedScript &&
    !!readiness &&
    !preflight.loading &&
    readiness.issues.length === 0 &&
    readiness.blocked_voices.length === 0 &&
    rights;

  async function start(impactDigest?: string) {
    if (pending || (!intent.current && !ready)) return false;
    intent.current ??= {
      key: crypto.randomUUID(),
      body: JSON.stringify({
        script_version_id: scriptId,
        impact_digest: impactDigest,
        generated_media_rights_confirmed: rights,
      }),
    };
    setPending(true);
    setRetryError("");
    try {
      await api(`/episodes/${episodeId}/short-drama`, {
        method: "POST",
        body: intent.current.body,
        headers: { "Idempotency-Key": intent.current.key },
      });
      await onStarted();
      intent.current = null;
    } catch (cause) {
      if (
        cause instanceof ApiError &&
        cause.status < 500 &&
        cause.status !== 408
      ) {
        intent.current = null;
        void preflight.load();
        throw cause;
      }
      setRetryError(message(cause));
    } finally {
      setPending(false);
    }
  }

  return (
    <section
      aria-label="短剧制作"
      className="flex min-w-0 flex-col gap-3 border-t pt-4"
    >
      <div className="flex flex-col gap-1">
        <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
          <h3>一键生成视频</h3>
          <span className="text-xs tabular-nums text-muted-foreground">
            剧本第 {version} 版
          </span>
        </div>
        <p className="max-w-prose text-sm text-muted-foreground">
          确认后将在后台自动完成美术、分镜、配音、镜头视频与成片合成，关闭页面也会继续。
        </p>
      </div>
      {unsavedScript && <Notice>请先保存剧本修改，再确认制作。</Notice>}
      {preflight.loading && (
        <p role="status" className="text-sm text-muted-foreground">
          正在核对制作准备…
        </p>
      )}
      {preflight.error && <Notice tone="error">{preflight.error}</Notice>}
      {readiness?.issues.map((issue) => (
        <ShortDramaPreflightNotice
          key={JSON.stringify([
            issue.phase,
            issue.code,
            issue.service_kind,
            issue.supplier,
            issue.model,
          ])}
          issue={issue}
        />
      ))}
      {(preflight.error || !!readiness?.issues.length) && (
        <Button
          variant="outline"
          size="sm"
          className="self-start"
          disabled={controlsLocked || preflight.loading}
          onClick={() => void preflight.load()}
        >
          重新检查制作准备
        </Button>
      )}
      {readiness?.blocked_voices.map(({ speaker, reason }) => (
        <Notice key={`${speaker}:${reason}`} tone="error">
          {speaker} · {reason}
        </Notice>
      ))}
      {!!readiness?.needed_voices.length &&
        !readiness.issues.length &&
        !readiness.blocked_voices.length && (
          <p className="text-xs leading-relaxed text-muted-foreground">
            制作时会为未选音色的角色和旁白自动分配。
          </p>
        )}
      {!!readiness?.needed_voices.length && (
        <details className="studio-disclosure studio-disclosure-inline">
          <summary>手动选择音色</summary>
          <div className="flex flex-col gap-2">
            {readiness.needed_voices.map(({ speaker, character_asset_id }) => {
              const scope = JSON.stringify([
                projectId,
                scriptId,
                speaker,
                character_asset_id,
              ]);
              return (
                <VoicePicker
                  key={scope}
                  projectId={projectId}
                  speaker={speaker}
                  characterId={character_asset_id}
                  saveOnly
                  scope={scope}
                  writable={!controlsLocked}
                  onSelected={preflight.refresh}
                  unavailable={onUnavailable}
                />
              );
            })}
          </div>
        </details>
      )}
      <label className="flex cursor-pointer items-start gap-2 rounded-lg bg-muted px-3 py-2 text-sm leading-relaxed text-foreground pointer-coarse:min-h-11">
        <input
          type="checkbox"
          className="mt-1 size-4 shrink-0 accent-primary"
          checked={rights}
          onChange={(event) => setRights(event.target.checked)}
          disabled={controlsLocked}
        />
        我确认本次生成的画面和配音具备用于此短剧的授权。
      </label>
      {retryError && <Notice tone="error">{retryError}</Notice>}
      {intent.current ? (
        <Button
          disabled={pending}
          onClick={() =>
            void start().catch((error) => setRetryError(message(error)))
          }
        >
          {pending ? "正在提交…" : "核对并重试本次提交"}
        </Button>
      ) : (
        <ImpactButton
          endpoint={
            awaitingApproval
              ? `/episodes/${episodeId}/scripts/${scriptId}/dependency-impact`
              : undefined
          }
          disabled={!ready}
          onConfirm={start}
          confirmedLabel="确认影响并生成视频"
          impactNote="确认后会开始后台制作。"
        >
          确认剧本并生成视频
        </ImpactButton>
      )}
    </section>
  );
}

const phaseLabel: Record<string, string> = {
  PLANNING: "正在规划制作",
  ART: "正在设计角色、场景与道具",
  STORYBOARD: "正在编排分镜",
  AUDIO: "正在处理对白和音效",
  SHOTS: "正在生成并检查镜头",
  RENDERING: "正在渲染成片",
  RECONCILING: "正在等待模型结果",
  DELIVERED: "成片已生成",
  PREVIEW: "预览已生成",
};

const automaticStages = [
  ["PLANNING", "规划"],
  ["ART", "美术"],
  ["STORYBOARD", "分镜"],
  ["AUDIO", "配音"],
  ["SHOTS", "镜头视频"],
  ["RENDERING", "成片合成"],
] as const;

const issuePhaseLabel: Record<string, string> = {
  PLANNING: "制作规划",
  ART: "美术设计",
  STORYBOARD: "分镜编排",
  AUDIO: "对白和音效",
  SHOTS: "镜头制作",
  RENDERING: "成片渲染",
};

const issueServiceLabel: Record<string, string> = {
  TEXT: "文字模型",
  IMAGE: "图像模型",
  VIDEO: "视频模型",
  SPEECH: "配音模型",
  REVIEW: "质检模型",
};

const configurationCodes = new Set([
  "SHORT_DRAMA_TEXT_SERVICE_REQUIRED",
  "SHORT_DRAMA_SPEECH_SERVICE_REQUIRED",
  "SHORT_DRAMA_TEXT_CAPABILITY_REQUIRED",
  "SHORT_DRAMA_REVIEW_CAPABILITY_REQUIRED",
  "AUDIO_PERFORMANCE_UNSUPPORTED",
  "AUDIO_VOICE_CATALOG_UNAVAILABLE",
  "AUDIO_VOICE_CATALOG_QUERY_FAILED",
  "GATEWAY_CAPABILITY_REJECTED",
  "SHORT_DRAMA_VISUAL_SERVICE_REQUIRED",
  "SHORT_DRAMA_FIRST_FRAME_UNSUPPORTED",
  "SHORT_DRAMA_VIDEO_FORMAT_UNSUPPORTED",
  "PROVIDER_SIZE_UNSUPPORTED",
  "PROVIDER_REFERENCES_UNSUPPORTED",
  "PROVIDER_PARAMETERS_UNSUPPORTED",
  "PROVIDER_TASK_UNSUPPORTED",
  "VIDEO_OUTPUT_MISMATCH",
  "SERVICE_INCOMPLETE",
  "SERVICE_KEY_UNAVAILABLE",
  "GATEWAY_PROVIDER_AUTHENTICATION_FAILED",
  "GATEWAY_PROVIDER_ACCESS_DENIED",
  "PROVIDER_REJECTED",
  "INPUT_INVALID",
]);

const errorLabel: Record<string, string> = {
  ACCOUNT_BALANCE_INSUFFICIENT: "账户余额不足",
  SHORT_DRAMA_TEXT_SERVICE_REQUIRED: "请配置用于制作规划和分镜的文字模型。",
  SHORT_DRAMA_SPEECH_SERVICE_REQUIRED: "请配置用于合成对白的配音模型。",
  SHORT_DRAMA_TEXT_CAPABILITY_REQUIRED:
    "当前文字模型缺少制作编排所需的工具调用或结构化输出能力。请选择兼容的文字模型。",
  SHORT_DRAMA_REVIEW_CAPABILITY_REQUIRED:
    "当前文字模型无法满足镜头质检的图片输入要求。请选择能分析镜头图片的文字模型。",
  AUDIO_PERFORMANCE_UNSUPPORTED:
    "当前配音模型不支持对白所需的表演设置。请调整配音设置或更换配音模型。",
  AUDIO_VOICE_CATALOG_UNAVAILABLE:
    "当前配音服务未返回该模型的可用音色。请核对服务地址和模型 ID。",
  AUDIO_VOICE_CATALOG_QUERY_FAILED:
    "查询当前模型的音色失败，请检查供应商配置后重试。",
  SHORT_DRAMA_VOICE_SELECTION_INVALID:
    "自动分配返回了无效音色。请手选音色后重新制作。",
  INPUT_INVALID: "模型不接受本步骤的输入。请检查模型名称和可用的生成参数。",
  PROVIDER_REJECTED:
    "供应商拒绝了请求。请核对模型是否可用，以及该模型接受的输入。",
  PROVIDER_UNAVAILABLE: "当前供应商不可用，请检查服务地址或稍后查看原任务。",
  PROVIDER_FAILED: "供应商未返回符合本步骤要求的结果。请核对模型能力和原任务。",
  GATEWAY_CAPABILITY_REJECTED:
    "当前模型不支持这一步需要的输入或输出。请选择兼容模型。",
  SHORT_DRAMA_VIDEO_FORMAT_UNSUPPORTED:
    "当前视频模型不支持本镜头需要的输出规格。请更换视频模型。",
  PROVIDER_SIZE_UNSUPPORTED:
    "当前模型不支持所需的画面尺寸。请调整项目输出规格或更换模型。",
  PROVIDER_REFERENCES_UNSUPPORTED:
    "当前模型不支持参考素材输入。请选择支持本镜头参考素材的模型。",
  PROVIDER_PARAMETERS_UNSUPPORTED:
    "当前模型不支持本任务的生成参数。请调整设置或更换模型。",
  PROVIDER_TASK_UNSUPPORTED: "当前模型不支持本步骤的生成操作。请选择兼容模型。",
  SERVICE_INCOMPLETE: "当前模型服务配置不完整。请检查供应商、模型和 API Key。",
  SERVICE_KEY_UNAVAILABLE:
    "当前服务的 API Key 不可用。请检查模型服务中的密钥配置。",
  SHORT_DRAMA_VOICE_REQUIRED: "剧本角色缺少可用的已批准声音。",
  SHORT_DRAMA_SFX_REQUIRED: "分镜所需的音效缺少已选用、已授权的素材。",
  ART_REVIEW_NOT_READY:
    "美术提案尚未满足送审条件。请核对待确认的问题和所选方案。",
  ART_COMPARISON_REQUIRED: "美术提案缺少有效的方案比较记录。",
  ART_CLARIFICATION_REQUIRED: "美术设计还有待确认的问题。请核对美术任务记录。",
  ART_EVIDENCE_REQUIRED: "美术方案缺少必要的视觉规范、能力记录或参考素材。",
  ART_EVIDENCE_INVALID: "美术方案引用的资料与本次调查记录不一致。",
  ART_DELIVERY_INVALID: "美术任务的交付记录无法核对。",
  ART_REUSE_STALE: "沿用的美术设计或参考资料已变化。请核对当前版本。",
  ART_PROPOSAL_BASE_STALE: "美术方案所用的底稿已变化。请核对当前版本。",
  ART_REUSE_INCOMPLETE: "现有美术设计未覆盖本次制作需要的内容。",
  SHORT_DRAMA_ART_PROTECTED: "美术设计涉及已批准或锁定的资产。",
  SHORT_DRAMA_ART_CHANGED: "原美术提案或审核已变化。请核对当前版本。",
  SHORT_DRAMA_INPUT_CHANGED: "定稿剧本或制作规格发生变化。",
  SHORT_DRAMA_VISUAL_SERVICE_REQUIRED: "请配置此制作环节所需的模型。",
  SHORT_DRAMA_FIRST_FRAME_UNSUPPORTED:
    "当前视频模型不支持使用镜头照片作为首帧。请选择支持首帧输入的视频模型。",
  SHORT_DRAMA_PERFORMANCE_REVIEW_REQUIRED:
    "当前分镜的动态表演或口型需要人工核验。",
  SHORT_DRAMA_VISUAL_HUMAN_REQUIRED: "部分镜头未达到自动交付的质量要求。",
  SHORT_DRAMA_VISUAL_RESULT_UNKNOWN: "供应商的生成结果需要核对。",
  SHORT_DRAMA_TTS_UNCERTAIN: "供应商的配音结果需要核对。",
  SHORT_DRAMA_AUDIO_DURATION: "部分配音超过了对应镜头的时长。",
  SHORT_DRAMA_EXPORT_WARNINGS: "成片有待核查的渲染警告。",
};

type MediaProcessing = {
  kind: "IMAGE" | "AUDIO" | "VIDEO";
  state: "QUEUED" | "VALIDATING" | "RETRY_WAIT" | "FAILED";
  retry_count: number;
};

const mediaLabels = {
  IMAGE: "图片",
  AUDIO: "配音",
  VIDEO: "视频",
} as const;

function ShortDramaPreflightNotice({ issue }: { issue: ShortDramaIssue }) {
  const step = issuePhaseLabel[issue.phase] ?? issue.phase;
  const service = issue.service_kind
    ? (issueServiceLabel[issue.service_kind] ?? issue.service_kind)
    : null;
  const context = [step, service, issue.supplier, issue.model]
    .filter(Boolean)
    .join(" · ");
  const label = errorLabel[issue.code] ?? runErrorMessage(issue.code);
  const detail = issue.detail?.trim();
  const withoutEnding = (value: string) =>
    value.replace(/[\s。！？.!?]+$/u, "");
  const showDetail = detail && withoutEnding(detail) !== withoutEnding(label);
  return (
    <Notice tone="error" className="short-drama-diagnostic">
      <span className="short-drama-diagnostic-context">{context}</span>
      <span aria-hidden="true"> · </span>
      <span>{label}</span>
      {showDetail && (
        <>
          <span aria-hidden="true"> · </span>
          <span className="short-drama-diagnostic-detail">{detail}</span>
        </>
      )}
      {issue.code === "ACCOUNT_BALANCE_INSUFFICIENT" && (
        <>
          <span aria-hidden="true"> · </span>
          <span className="short-drama-diagnostic-hint">
            请核对供应商账户余额。
          </span>
        </>
      )}
      {configurationCodes.has(issue.code) && (
        <>
          <span aria-hidden="true"> · </span>
          <span className="short-drama-diagnostic-hint">
            打开页面右上角的「模型服务配置」。
          </span>
        </>
      )}
    </Notice>
  );
}

const shortDramaStageErrors = new Set([
  "SHORT_DRAMA_SPECIALIST_BLOCKED",
  "GATEWAY_PROVIDER_ACCESS_DENIED",
  "GATEWAY_PROVIDER_AUTHENTICATION_FAILED",
  "GATEWAY_QUOTA_EXHAUSTED",
  "GATEWAY_PROVIDER_RATE_LIMITED",
  "GATEWAY_RECONCILIATION_REQUIRED",
  "ACCOUNT_BALANCE_INSUFFICIENT",
  "SHORT_DRAMA_TTS_FAILED",
  "SHORT_DRAMA_TTS_UNCERTAIN",
  "AUDIO_RESULT_NOT_READY",
]);

const shotFailureLabels: Record<string, string> = {
  SHORT_DRAMA_VISUAL_RETRY_EXHAUSTED: "自动重绘后，画面仍未通过检查。",
  SHORT_DRAMA_VISUAL_REVIEW_FAILED:
    "画面与设定存在严重差异，已停止使用该素材。",
  SHORT_DRAMA_VISUAL_SCOPE: "角色或镜头素材与本次制作的授权不一致。",
  SHORT_DRAMA_REVIEW_SCOPE: "审查记录与当前画面不匹配。",
  SHORT_DRAMA_FRAME_INVALID: "镜头首帧未通过素材检查。",
  SHORT_DRAMA_FIRST_FRAME_UNSUPPORTED: "当前视频模型无法使用首帧图。",
  INTERNAL_ERROR: "处理镜头素材时发生内部错误。",
};

function shotFailure(code: string, detail?: string | null) {
  if (
    (code === "SHORT_DRAMA_VISUAL_RETRY_EXHAUSTED" ||
      code === "SHORT_DRAMA_VISUAL_REVIEW_FAILED") &&
    detail?.trim()
  ) {
    return detail.trim().replace(/。?$/u, "。");
  }
  return shotFailureLabels[code] ?? errorLabel[code];
}

type Progress = {
  run_id: string;
  script_version_id?: string;
  status: string;
  phase: string;
  issue: Pick<ShortDramaIssue, "phase" | "task" | "code" | "detail"> | null;
  created_at: string;
  media_processing?: MediaProcessing | null;
  delivery_id?: string;
  preview_id?: string;
  fallback_shots?: number[];
  render_progress?: number;
  stopped_phase?: string;
  error_code?: string | null;
  art_outcome?: "REUSED" | null;
};

export function ShortDramaProgress({
  episodeId,
  projectId,
  refreshRevision,
  historyAfter,
  writable,
}: {
  episodeId: string;
  projectId: string;
  refreshRevision?: number;
  historyAfter?: string;
  writable: boolean;
}) {
  const [progress, setProgress] = useState<Progress | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;
    async function poll() {
      let delay = 5000;
      try {
        const value = await api<Progress | null>(
          `/episodes/${episodeId}/short-drama`,
          { signal: controller.signal, cache: "no-store" },
        );
        if (controller.signal.aborted) return;
        setProgress(value);
        setError("");
        if (!value || !["RUNNING", "QUEUED"].includes(value.status))
          delay = 15000;
      } catch (cause) {
        if (controller.signal.aborted) return;
        setError(message(cause));
        delay = 15000;
      }
      timer = window.setTimeout(() => void poll(), delay);
    }
    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [episodeId, refreshRevision]);

  if (!progress)
    return error ? (
      <Notice tone="error" className="short-drama-diagnostic">
        {error}
      </Notice>
    ) : null;
  if (
    historyAfter &&
    ["CANCELLED", "FAILED", "SUCCEEDED"].includes(progress.status) &&
    Date.parse(progress.created_at) <= Date.parse(historyAfter)
  ) {
    return null;
  }

  const outputId = progress.delivery_id ?? progress.preview_id;
  const delivery =
    outputId &&
    productionDeliveryPath({
      id: outputId,
      episode_id: episodeId,
      project_id: projectId,
    });
  const cancelled = progress.status === "CANCELLED";
  const failed = progress.status === "FAILED" || progress.phase === "FAILED";
  const stopped = cancelled || failed;
  const reconciling = progress.phase === "RECONCILING";
  const media = progress.media_processing;
  const activeMedia =
    !stopped && media && media.state !== "FAILED" ? media : null;
  const activeStageKey = stopped
    ? (progress.stopped_phase ?? progress.issue?.phase ?? progress.phase)
    : reconciling
      ? (progress.issue?.phase ?? "")
      : progress.phase;
  const activeStageIndex = automaticStages.findIndex(
    ([key]) => key === activeStageKey,
  );
  const issueCode = progress.error_code ?? progress.issue?.code ?? "";
  const stageFailure =
    (activeStageKey === "ART" && artCorrectionErrors[issueCode]) ||
    (activeStageKey === "STORYBOARD" &&
      (issueCode === "GATEWAY_INVALID_RESPONSE"
        ? progress.issue?.detail?.trim() || runErrorMessage(issueCode)
        : directorSceneErrors[issueCode])) ||
    (activeStageKey === "SHOTS" &&
      shotFailure(
        issueCode,
        progress.issue?.code === issueCode ? progress.issue.detail : null,
      )) ||
    (shortDramaStageErrors.has(issueCode) ? runErrorMessage(issueCode) : "");
  const allDone =
    progress.phase === "DELIVERED" || progress.phase === "PREVIEW";
  const automaticRetry = !!activeMedia?.retry_count;
  let statusTone = "idle";
  if (stopped) statusTone = "stopped";
  else if (allDone) statusTone = "done";
  else if (automaticRetry) statusTone = "retrying";
  else if (["RUNNING", "QUEUED"].includes(progress.status))
    statusTone = "active";

  let statusLabel = phaseLabel[progress.phase] ?? "正在制作短剧";
  if (cancelled) statusLabel = "制作已取消";
  else if (failed) {
    const stage = issuePhaseLabel[activeStageKey];
    statusLabel = stage ? `制作失败 · ${stage}` : "制作失败";
  } else if (automaticRetry) statusLabel = "正在重新处理";
  else if (activeMedia)
    statusLabel = `正在处理${mediaLabels[activeMedia.kind]}`;

  const scriptPath =
    activeStageKey === "STORYBOARD" &&
    progress.script_version_id &&
    isResourceId(progress.script_version_id)
      ? `${episodePath(projectId, episodeId, "list")}&node=script:${progress.script_version_id}`
      : null;
  const issueTask = progress.issue?.task;
  const failedTaskPath =
    !cancelled && failed
      ? productionTaskPath({
          id: issueTask?.id ?? progress.run_id,
          episode_id: episodeId,
          project_id: projectId,
          family: issueTask?.family ?? "WORKFLOW",
        })
      : null;
  return (
    <section aria-label="短剧制作进度" className="short-drama-progress">
      <div className="short-drama-dock-row">
        <div
          role="status"
          className="short-drama-status"
          data-tone={statusTone}
        >
          <span className="short-drama-status-mark" aria-hidden="true" />
          <strong>{statusLabel}</strong>
          {!stopped &&
            progress.phase === "RENDERING" &&
            typeof progress.render_progress === "number" && (
              <span className="short-drama-percentage">
                {progress.render_progress}%
              </span>
            )}
        </div>
        <ol
          aria-label="自动制作阶段"
          className="short-drama-stages"
          role="list"
        >
          {automaticStages.map(([key, defaultLabel], index) => {
            const reached = !allDone && activeStageIndex === index;
            const reused =
              key === "ART" &&
              progress.art_outcome === "REUSED" &&
              !(stopped && reached);
            const label = reused ? "已沿用现有美术设计" : defaultLabel;
            // Preflight can report a later phase before earlier work has run.
            const done =
              reused || allDone || (!stopped && activeStageIndex > index);
            const state = done
              ? "done"
              : reached
                ? stopped
                  ? "stopped"
                  : "current"
                : "upcoming";
            return (
              <li
                key={key}
                data-state={state}
                aria-current={state === "current" ? "step" : undefined}
              >
                <span aria-hidden="true" className="short-drama-step-mark">
                  {String(index + 1).padStart(2, "0")}
                </span>
                <span>{label}</span>
                {done && (
                  <Check
                    className="short-drama-step-check"
                    aria-hidden="true"
                  />
                )}
                {state === "stopped" && (
                  <span className="short-drama-step-stop" aria-hidden="true" />
                )}
                {done && <span className="sr-only">已完成</span>}
                {state === "stopped" && (
                  <span className="sr-only">
                    {cancelled ? "已取消" : "已停止"}
                  </span>
                )}
              </li>
            );
          })}
        </ol>
        {delivery && (
          <div className="short-drama-dock-actions">
            <Button variant="outline" size="sm" asChild>
              <Link href={delivery}>
                <Download className="size-3.5" aria-hidden="true" />
                {progress.preview_id ? "播放或下载预览" : "播放或下载成片"}
              </Link>
            </Button>
          </div>
        )}
      </div>
      {allDone && !!progress.fallback_shots?.length && (
        <p className="text-sm text-muted-foreground">
          镜头 {progress.fallback_shots.join("、")} 使用了静帧。
          {progress.preview_id
            ? "请在镜头页补拍动态画面后再正式导出。"
            : "可在镜头页单独补拍。"}
        </p>
      )}
      {!cancelled && failed && (writable || failedTaskPath || stageFailure) && (
        <Notice tone="error" className="short-drama-diagnostic">
          {stageFailure && <span>{stageFailure}</span>}
          {writable && (
            <span>
              <Link
                className="short-drama-diagnostic-link"
                href={scriptPath ?? episodePath(projectId, episodeId, "tasks")}
              >
                {scriptPath ? "返回原剧本" : "前往任务与审核"}
              </Link>
              {scriptPath ? "可重新发起制作。" : "，清理历史任务后重新开始。"}
            </span>
          )}
          {writable && failedTaskPath && <span aria-hidden="true"> · </span>}
          {failedTaskPath && (
            <Link className="short-drama-diagnostic-link" href={failedTaskPath}>
              查看原任务
            </Link>
          )}
        </Notice>
      )}
      {error && (
        <Notice tone="error" className="short-drama-diagnostic">
          {error}
        </Notice>
      )}
    </section>
  );
}
