"use client";

import { useEffect, useRef } from "react";

import type { Episode } from "@/types/api";
import NarrativeInputs from "./narrative-inputs";
import {
  isNarrativeRequest,
  narrativeRequestProblem,
  type NarrativeRequest,
} from "../script-narrative";
import {
  Field,
  FieldGroup,
  FieldLabel,
  FieldDescription,
  FieldSet,
  FieldLegend,
} from "@/components/ui/field";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";

export type CreationOptions = {
  narrative?: NarrativeRequest | null;
  professional: boolean;
  performance?: boolean;
  professionalDirector?: boolean;
  directorReview?: boolean;
  artCollaboration?: boolean;
  review: boolean;
};
export const initialCreationOptions: CreationOptions = {
  professional: false,
  professionalDirector: false,
  directorReview: false,
  artCollaboration: false,
  review: false,
};
const automaticRevisionRounds = 3;

export function validCreationOptions(value: CreationOptions) {
  return (
    !value.professional ||
    !value.narrative ||
    (!value.professionalDirector && !narrativeRequestProblem(value.narrative))
  );
}
export function creationPayload(value: CreationOptions, directorOnly = false) {
  return value.professional
    ? {
        professional: true,
        ...(directorOnly && value.performance
          ? {
              performance: true,
              director_revision_rounds: automaticRevisionRounds,
            }
          : {}),
        ...(value.narrative ? { narrative: value.narrative } : {}),
        ...(value.professionalDirector ? { professional_director: true } : {}),
        ...((directorOnly
          ? value.review
          : value.professionalDirector && value.directorReview) &&
        value.artCollaboration
          ? { director_art_collaboration: true }
          : {}),
        ...(value.review
          ? directorOnly
            ? { director_revision_rounds: automaticRevisionRounds }
            : { revision_rounds: automaticRevisionRounds }
          : {}),
        ...(value.professionalDirector && value.directorReview
          ? {
              director_revision_rounds: automaticRevisionRounds,
            }
          : {}),
      }
    : {};
}
export function isCreationOptions(value: unknown): value is CreationOptions {
  if (!value || typeof value !== "object") return false;
  const row = value as Record<string, unknown>;
  return (
    typeof row.professional === "boolean" &&
    (row.performance === undefined || typeof row.performance === "boolean") &&
    (row.narrative === undefined ||
      row.narrative === null ||
      isNarrativeRequest(row.narrative)) &&
    (row.professionalDirector === undefined ||
      typeof row.professionalDirector === "boolean") &&
    (row.artCollaboration === undefined ||
      typeof row.artCollaboration === "boolean") &&
    (row.directorReview === undefined ||
      typeof row.directorReview === "boolean") &&
    typeof row.review === "boolean"
  );
}
export default function CreationOptionsFields({
  value,
  onChange,
  disabled,
  allowReview = true,
  rewrite = false,
  allowDirector = false,
  editableDraft = false,
  directorOnly = false,
  narrativeEpisode,
  performanceSourceSchema,
}: {
  value: CreationOptions;
  onChange: (value: CreationOptions) => void;
  disabled: boolean;
  allowReview?: boolean;
  rewrite?: boolean;
  allowDirector?: boolean;
  editableDraft?: boolean;
  directorOnly?: boolean;
  narrativeEpisode?: Episode;
  performanceSourceSchema?: string;
}) {
  const advanced = useRef<HTMLDetailsElement>(null);
  const performanceAvailable = performanceSourceSchema === "3.0";
  const addsReview = allowReview && !rewrite;
  const planningOnly = addsReview && value.professional && !value.review;
  const artAvailable =
    (directorOnly && value.review) ||
    (allowDirector && value.professionalDirector && value.directorReview);
  const advancedActive =
    planningOnly ||
    (value.professional &&
      Boolean(
        (directorOnly && value.performance) ||
        (allowDirector && value.professionalDirector) ||
        (artAvailable && value.artCollaboration) ||
        (!directorOnly && narrativeEpisode && value.narrative),
      ));
  const modeLabel = directorOnly ? "分镜方式" : "创作方式";

  useEffect(() => {
    if (advancedActive && advanced.current) advanced.current.open = true;
  }, [advancedActive]);

  return (
    <FieldSet className="min-w-0 gap-2" disabled={disabled}>
      <FieldLegend variant="label">{modeLabel}</FieldLegend>
      <ToggleGroup
        className="max-w-full flex-wrap bg-secondary/50 p-1"
        type="single"
        spacing={1}
        aria-label={modeLabel}
        disabled={disabled}
        value={value.professional ? "refined" : "quick"}
        onValueChange={(mode) => {
          if (!mode) return;
          const refined = mode === "refined";
          onChange({
            ...value,
            professional: refined,
            ...(refined ? {} : { performance: false }),
            professionalDirector: refined && value.professionalDirector,
            review: refined && (addsReview || rewrite),
          });
        }}
      >
        <ToggleGroupItem
          className="pointer-coarse:min-h-11 data-[state=on]:bg-card data-[state=on]:font-semibold"
          value="quick"
        >
          {directorOnly ? "快速分镜" : rewrite ? "快速改写" : "快速起稿"}
        </ToggleGroupItem>
        <ToggleGroupItem
          className="pointer-coarse:min-h-11 data-[state=on]:bg-card data-[state=on]:font-semibold"
          value="refined"
        >
          {directorOnly ? "精修分镜" : rewrite ? "精修改写" : "精修创作"}
        </ToggleGroupItem>
      </ToggleGroup>
      <FieldDescription className="max-w-prose">
        {!value.professional
          ? directorOnly
            ? "直接从当前剧本生成分镜。"
            : rewrite
              ? "按你的要求直接改写。"
              : "直接生成剧本初稿。"
          : planningOnly || (!addsReview && !rewrite)
            ? directorOnly
              ? "先规划镜头，再逐场处理，关键问题会请你决定。"
              : "先规划内容，再分段完成，关键问题会请你决定。"
            : directorOnly
              ? "检查对白、镜头顺序和时长，最多自动修订 3 次。"
              : rewrite
                ? "按你的要求改写并检查剧情连贯性，最多自动修订 3 次。"
                : "检查剧情连贯性并优化细节，最多自动修订 3 次。"}
        {value.professional &&
          (editableDraft ? "完成后可编辑剧本。" : "完成后仍须审核。")}
      </FieldDescription>

      {(addsReview || directorOnly || allowDirector || narrativeEpisode) && (
        <details
          ref={advanced}
          className="studio-disclosure studio-disclosure-inline mt-1"
        >
          <summary>高级编排选项</summary>
          <FieldGroup className="gap-4 pt-1">
            {addsReview && (
              <div>
                <label className="flex min-h-8 items-center gap-2 text-sm pointer-coarse:min-h-11">
                  <input
                    type="checkbox"
                    className="size-4 shrink-0 accent-primary"
                    checked={planningOnly}
                    onChange={(event) =>
                      onChange({
                        ...value,
                        professional: true,
                        review: !event.target.checked,
                      })
                    }
                  />
                  {directorOnly
                    ? "调查、规划与逐场景拆镜"
                    : "调查、规划与分段创作"}
                </label>
                <FieldDescription>
                  {directorOnly
                    ? "逐场景生成分镜，完成后由你审核。"
                    : editableDraft
                      ? "只规划和生成初稿，完成后可编辑。"
                      : "只规划和生成初稿，完成后由你审核。"}
                </FieldDescription>
              </div>
            )}
            {!value.professional && !addsReview && (
              <FieldDescription>
                {directorOnly
                  ? "选择精修分镜后，可设置分镜合同。"
                  : "选择精修后，可调整编排设置。"}
              </FieldDescription>
            )}
            {value.professional && !directorOnly && narrativeEpisode && (
              <NarrativeInputs
                episode={narrativeEpisode}
                value={value.narrative ?? null}
                onChange={(narrative) =>
                  onChange({
                    ...value,
                    narrative,
                    ...(narrative
                      ? { professionalDirector: false, directorReview: false }
                      : {}),
                  })
                }
                disabled={disabled}
              />
            )}
            {directorOnly && value.professional && (
              <Field>
                <FieldLabel>导演分镜合同</FieldLabel>
                <ToggleGroup
                  type="single"
                  variant="outline"
                  className="max-w-full flex-wrap"
                  aria-label="导演分镜合同"
                  value={value.performance ? "performance" : "standard"}
                  onValueChange={(mode) => {
                    if (
                      mode &&
                      (mode !== "performance" || performanceAvailable)
                    )
                      onChange({
                        ...value,
                        performance: mode === "performance",
                      });
                  }}
                >
                  <ToggleGroupItem value="standard">
                    常规文字分镜
                  </ToggleGroupItem>
                  <ToggleGroupItem
                    value="performance"
                    disabled={!performanceAvailable}
                  >
                    表演与动态分镜
                  </ToggleGroupItem>
                </ToggleGroup>
                <FieldDescription>
                  {!performanceAvailable
                    ? "表演与动态分镜需要已批准的剧情 3.0 剧本。请先将当前剧本另存升级并批准。"
                    : value.performance
                      ? "记录人物动作和互动，标记台词及口型。需要调整时会请你确认。"
                      : "按场景整理镜头、画面和对白。"}
                </FieldDescription>
              </Field>
            )}
            {value.professional && (
              <>
                {allowDirector && (
                  <Field>
                    <FieldLabel>剧本批准后的分镜方式</FieldLabel>
                    <ToggleGroup
                      type="single"
                      variant="outline"
                      className="max-w-full flex-wrap"
                      aria-label="剧本批准后的分镜方式"
                      value={
                        value.professionalDirector
                          ? value.directorReview
                            ? "checked"
                            : "professional"
                          : "standard"
                      }
                      onValueChange={(mode) => {
                        if (mode)
                          onChange({
                            ...value,
                            professionalDirector: mode !== "standard",
                            directorReview: mode === "checked",
                          });
                      }}
                    >
                      <ToggleGroupItem value="standard">
                        直接拆镜
                      </ToggleGroupItem>
                      <ToggleGroupItem
                        value="professional"
                        disabled={!!value.narrative}
                      >
                        调查、规划与逐场景拆镜
                      </ToggleGroupItem>
                      <ToggleGroupItem
                        value="checked"
                        disabled={!!value.narrative}
                      >
                        拆镜、检查与局部修订
                      </ToggleGroupItem>
                    </ToggleGroup>
                    <FieldDescription>
                      {value.narrative
                        ? "使用全剧故事设定时，剧本批准后可直接拆镜。"
                        : value.directorReview
                          ? "剧本批准后自动检查和修订分镜，最多修订 3 次。"
                          : "先审核剧本，再审核完整分镜。"}
                    </FieldDescription>
                  </Field>
                )}
                {artAvailable && (
                  <Field>
                    <FieldLabel>美术意见</FieldLabel>
                    <ToggleGroup
                      type="single"
                      variant="outline"
                      className="max-w-full flex-wrap"
                      aria-label="美术意见"
                      value={value.artCollaboration ? "consult" : "independent"}
                      onValueChange={(mode) => {
                        if (mode)
                          onChange({
                            ...value,
                            artCollaboration: mode === "consult",
                          });
                      }}
                    >
                      <ToggleGroupItem value="independent">
                        导演独立完成
                      </ToggleGroupItem>
                      <ToggleGroupItem value="consult">
                        按需征询美术
                      </ToggleGroupItem>
                    </ToggleGroup>
                    <FieldDescription>
                      导演可以就当前分镜征询一次美术意见。变更由你批准。
                    </FieldDescription>
                  </Field>
                )}
              </>
            )}
          </FieldGroup>
        </details>
      )}
    </FieldSet>
  );
}
