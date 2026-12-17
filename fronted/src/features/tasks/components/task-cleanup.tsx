"use client";

import { useState, type ReactNode } from "react";
import { Eraser, History } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogTitle,
  DialogDescription,
} from "@/components/ui/dialog";
import { Notice } from "@/components/ui-kit";
import { api, json, message } from "@/lib/api/client";

export type HistoryFilter = { media: string; runs: string };

type Preview = {
  runs: number;
  media: number;
  submitted_media_count: number;
  token: string;
};

export default function TaskCleanup({
  episodeId,
  disabled,
  filtered,
  onChange,
  children,
}: {
  episodeId: string;
  disabled: boolean;
  filtered: boolean;
  onChange: (cutoff: string) => void;
  children: ReactNode;
}) {
  const [preview, setPreview] = useState<Preview | null>(null);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");
  const path = `/episodes/${episodeId}/task-cleanup`;

  async function clear(confirmed?: Preview) {
    setWorking(true);
    setError("");
    try {
      const plan =
        confirmed ?? (await api<Preview>(path, { cache: "no-store" }));
      if (!confirmed && (plan.runs || plan.media)) {
        setPreview(plan);
        return;
      }
      const result = await api<{ history_after: string }>(
        path,
        json("POST", {
          token: plan.token,
          cancel_pending: !!confirmed,
        }),
      );
      setPreview(null);
      onChange(result.history_after);
    } catch (cause) {
      setPreview(null);
      setError(message(cause));
    } finally {
      setWorking(false);
    }
  }

  return (
    <div role="group" aria-label="媒体任务操作" className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2">
        {children}
        <Button
          variant="outline"
          size="sm"
          className="h-8 gap-1.5 px-3 hover:border-destructive/25 hover:bg-destructive/5 hover:text-destructive pointer-coarse:min-h-11"
          disabled={disabled || working}
          onClick={() => void clear()}
        >
          <Eraser aria-hidden="true" />
          {working ? "正在清理…" : "一键清理历史任务"}
        </Button>
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs leading-5 text-muted-foreground">
        <p role="status">
          {filtered ? (
            <span className="font-medium text-success">历史任务已清理。</span>
          ) : (
            "清理本集创作记录和全项目媒体记录。"
          )}
        </p>
        {filtered && (
          <Button
            variant="ghost"
            size="sm"
            className="h-6 gap-1 px-1.5 text-xs text-muted-foreground pointer-coarse:min-h-11"
            disabled={disabled || working}
            onClick={() => onChange("")}
          >
            <History aria-hidden="true" />
            查看清理前记录
          </Button>
        )}
      </div>
      {error && <Notice tone="error">{error}</Notice>}
      <Dialog
        open={!!preview}
        onOpenChange={(open) => {
          if (!open && !working) setPreview(null);
        }}
      >
        <DialogContent>
          <DialogTitle>取消未完成任务并清理记录？</DialogTitle>
          <DialogDescription>
            本集有 {preview?.runs} 个未完成的创作任务，项目有 {preview?.media}{" "}
            个未完成的媒体任务。确认后，Verso
            会在本地取消这些任务并清理记录，你可以立即重新开始。
            {preview && preview.submitted_media_count > 0 && (
              <span className="mt-2 block">
                其中 {preview.submitted_media_count}{" "}
                个媒体任务可能已发给模型服务，仍可能完成或扣费。重新生成可能再次计费。
              </span>
            )}
          </DialogDescription>
          <div className="flex justify-end gap-2">
            <Button
              variant="outline"
              disabled={working}
              onClick={() => setPreview(null)}
            >
              返回
            </Button>
            <Button
              variant="destructive"
              disabled={working || disabled}
              onClick={() => preview && void clear(preview)}
            >
              取消并清理
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </div>
  );
}
