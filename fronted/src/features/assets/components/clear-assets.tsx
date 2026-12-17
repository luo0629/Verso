"use client";

import { useState } from "react";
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
  by_type: Record<VisualAssetType, number>;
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

function breakdown(counts: ClearAssetsPreview["by_type"]) {
  return (Object.keys(directoryKinds) as VisualAssetType[])
    .filter((kind) => counts[kind] > 0)
    .map((kind) => `${directoryKinds[kind]} ${counts[kind]}`)
    .join("、");
}

export function clearAssetsSummary({
  archived_count,
  locked_count,
}: ClearAssetsResult) {
  if (!archived_count) return "没有可清空的未归档资产。";
  const kept = locked_count ? `（保留 ${locked_count} 项已锁定资产）` : "";
  return `已清空 ${archived_count} 项视觉资产${kept}。`;
}

export default function ClearAssets({
  projectId,
  disabled,
  showStatus = true,
  onCleared,
}: {
  projectId: string;
  disabled?: boolean;
  showStatus?: boolean;
  onCleared?: (result: ClearAssetsResult) => void | Promise<void>;
}) {
  const [preview, setPreview] = useState<ClearAssetsPreview | null>(null);
  const [working, setWorking] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const path = `/projects/${projectId}/assets/archive-all`;

  async function clear(confirmed: boolean) {
    setWorking(true);
    setError("");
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
      setError(message(cause));
    } finally {
      setWorking(false);
    }
  }

  return (
    <>
      <Button
        variant="outline"
        size="sm"
        className="h-8 gap-1.5 px-3 hover:border-destructive/25 hover:bg-destructive/5 hover:text-destructive pointer-coarse:min-h-11"
        disabled={disabled || working}
        onClick={() => void clear(false)}
      >
        <ArchiveX aria-hidden="true" />
        {working ? "正在清空…" : "一键清空资产"}
      </Button>
      {showStatus && status && (
        <p role="status" className="text-xs leading-5 font-medium text-success">
          {status}
        </p>
      )}
      {error && (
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
                ? "清空项目未归档视觉资产？"
                : "没有可清空的未归档资产"}
            </DialogTitle>
            <DialogDescription>
              {preview.archivable_count
                ? `将批量归档当前项目的 ${preview.archivable_count} 项未归档视觉资产（${breakdown(preview.by_type)}）。归档后，美术设计和自动制作不会再沿用这些旧资产；历史版本与引用记录会保留，必要时仍可在视觉资产页单独恢复。`
                : "当前项目没有未归档的视觉资产需要清空。"}
              {preview.locked_count > 0 && (
                <span className="mt-2 block">
                  {preview.archivable_count ? "其中" : "另有"}{" "}
                  {preview.locked_count} 项已锁定资产将保留不变。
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
