"use client";

import { type Ref, useImperativeHandle, useState } from "react";
import { ArchiveX } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogTitle,
  DialogDescription,
} from "@/components/ui/dialog";
import { Notice } from "@/components/ui-kit";
import { api, message } from "@/lib/api/client";
import type { VisualAssetType } from "@/types/api";

export type ClearAssetsPreview = {
  archivable_count: number;
  locked_count: number;
  by_type: Record<keyof typeof clearableKinds, number>;
};

export type ClearAssetsResult = {
  archived_count: number;
  locked_count: number;
};

export const directoryKinds: Record<VisualAssetType, string> = {
  CHARACTER: "角色",
  SCENE: "场景",
  PROP: "道具",
  STYLE: "风格",
};

const clearableKinds = {
  ...directoryKinds,
  SHOT_IMAGE: "镜头图",
  IMAGE: "图片",
  VIDEO: "视频",
  AUDIO: "配音",
  SUBTITLE: "字幕",
  STORYBOARD: "旧分镜",
};

function breakdown(counts: ClearAssetsPreview["by_type"]) {
  return (Object.keys(clearableKinds) as (keyof typeof clearableKinds)[])
    .filter((kind) => counts[kind] > 0)
    .map((kind) => `${clearableKinds[kind]} ${counts[kind]}`)
    .join("、");
}

export function clearAssetsSummary({
  archived_count,
  locked_count,
}: ClearAssetsResult) {
  if (!archived_count) return "没有可清空的历史资产。";
  const kept = locked_count ? `（保留 ${locked_count} 项已锁定资产）` : "";
  return `已清空 ${archived_count} 项资产与历史媒体${kept}。`;
}

export type ClearAssetsHandle = { open: () => void };

export default function ClearAssets({
  actionRef,
  hideTrigger = false,
  projectId,
  disabled,
  showStatus = true,
  onCleared,
  onError,
}: {
  actionRef?: Ref<ClearAssetsHandle>;
  hideTrigger?: boolean;
  projectId: string;
  disabled?: boolean;
  showStatus?: boolean;
  onError?: (message: string) => void;
  onCleared?: (result: ClearAssetsResult) => void | Promise<void>;
}) {
  const [preview, setPreview] = useState<ClearAssetsPreview | null>(null);
  const [working, setWorking] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const path = `/projects/${projectId}/assets/archive-all`;

  const reportError = onError ?? setError;

  async function clear(confirmed: boolean) {
    setWorking(true);
    reportError("");
    setStatus("");
    try {
      if (!confirmed) {
        setPreview(await api<ClearAssetsPreview>(path, { cache: "no-store" }));
        return;
      }
      const result = await api<ClearAssetsResult>(path, { method: "POST" });
      setPreview(null);
      setStatus(clearAssetsSummary(result));
      await onCleared?.(result);
    } catch (cause) {
      setPreview(null);
      reportError(message(cause));
    } finally {
      setWorking(false);
    }
  }

  function openDialog() {
    if (!disabled && !working) void clear(false);
  }
  useImperativeHandle(actionRef, () => ({ open: openDialog }));

  return (
    <>
      {!hideTrigger && (
        <Button
          variant="outline"
          size="sm"
          className="h-8 gap-1.5 px-3 hover:border-destructive/25 hover:bg-destructive/5 hover:text-destructive pointer-coarse:min-h-11"
          disabled={disabled || working}
          onClick={openDialog}
        >
          <ArchiveX aria-hidden="true" />
          {working ? "正在清空…" : "一键清空资产"}
        </Button>
      )}
      {showStatus && status && (
        <p role="status" className="text-xs leading-5 font-medium text-success">
          {status}
        </p>
      )}
      {!onError && error && (
        <Notice tone="error" className="w-full">
          {error}
        </Notice>
      )}
      <Dialog
        open={!!preview}
        onOpenChange={(open) => {
          if (!open && !working) setPreview(null);
        }}
      >
        {preview && (
          <DialogContent>
            <DialogTitle>
              {preview.archivable_count
                ? "清空项目历史资产与媒体？"
                : "没有可清空的历史资产"}
            </DialogTitle>
            <DialogDescription>
              {preview.archivable_count
                ? `将清空当前项目的 ${preview.archivable_count} 项未锁定资产与历史媒体（${breakdown(preview.by_type)}），归档并移入回收站。清空后画布、视觉资产目录和下一次制作都会恢复干净；剧本、最新版分镜与镜头、成片与已锁定资产不受影响。如需释放磁盘空间，可在回收站中彻底清理存储文件。`
                : "当前项目没有可移入回收站的未锁定资产或历史媒体。"}
              {preview.locked_count > 0 && (
                <span className="mt-2 block">
                  另有 {preview.locked_count} 项已锁定资产将保留不变。
                </span>
              )}
            </DialogDescription>
            <div className="flex justify-end gap-2">
              <Button
                variant="outline"
                disabled={working}
                onClick={() => setPreview(null)}
              >
                {preview.archivable_count ? "取消" : "知道了"}
              </Button>
              {preview.archivable_count > 0 && (
                <Button
                  variant="destructive"
                  disabled={working || disabled}
                  onClick={() => void clear(true)}
                >
                  确认清空资产
                </Button>
              )}
            </div>
          </DialogContent>
        )}
      </Dialog>
    </>
  );
}
