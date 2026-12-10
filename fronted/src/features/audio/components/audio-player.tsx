"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Notice } from "@/components/ui-kit";
import { message } from "@/lib/api/client";
import { loadAudio } from "../api";

export default function AudioPlayer({
  projectId,
  fileId,
  unavailable,
  expectedSha256,
  expectedVersionId,
  labelPrefix = "本句",
  autoLoad = false,
}: {
  projectId: string;
  fileId: string;
  unavailable: (cause: unknown) => void;
  expectedSha256?: string;
  expectedVersionId?: string;
  labelPrefix?: string;
  autoLoad?: boolean;
}) {
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(autoLoad);
  const [error, setError] = useState("");
  const pending = useRef<AbortController | null>(null);
  const preview = useRef("");
  const attachAudio = useCallback((element: HTMLAudioElement | null) => {
    if (element) return () => element.pause();
  }, []);
  const revokePreview = useCallback(() => {
    if (preview.current) URL.revokeObjectURL(preview.current);
    preview.current = "";
  }, []);
  const load = useCallback(async () => {
    if (pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setError("");
    revokePreview();
    setUrl("");
    try {
      const blob = await loadAudio(
        projectId,
        fileId,
        controller.signal,
        expectedSha256,
        expectedVersionId,
      );
      if (controller.signal.aborted) return;
      preview.current = URL.createObjectURL(blob);
      setUrl(preview.current);
    } catch (cause) {
      if (!controller.signal.aborted) {
        setError(message(cause));
        unavailable(cause);
      }
    } finally {
      if (pending.current === controller) {
        pending.current = null;
        if (!controller.signal.aborted) setBusy(false);
      }
    }
  }, [
    projectId,
    fileId,
    expectedSha256,
    expectedVersionId,
    unavailable,
    revokePreview,
  ]);
  useEffect(() => {
    if (autoLoad) void load();
    return () => {
      pending.current?.abort();
      pending.current = null;
      revokePreview();
    };
  }, [autoLoad, load, revokePreview]);
  return (
    <section
      aria-label={`${labelPrefix}音频试听`}
      className="flex min-w-0 flex-col gap-3 rounded-xl border bg-muted/40 p-4"
    >
      {autoLoad && busy && (
        <p role="status" className="text-xs text-muted-foreground">
          正在读取试听…
        </p>
      )}
      {error && <Notice tone="error">{error}</Notice>}
      {url && (
        <audio
          ref={attachAudio}
          src={url}
          controls
          preload="metadata"
          aria-label={`${labelPrefix}音频播放器`}
          className="w-full min-w-0"
          onError={() => {
            if (preview.current !== url) return;
            revokePreview();
            setUrl("");
            setError(`浏览器无法解码${labelPrefix}音频，请检查格式后重试。`);
          }}
        />
      )}
      {(!autoLoad || (!busy && (url || error))) && (
        <Button
          variant="outline"
          className="self-start"
          disabled={busy}
          onClick={() => void load()}
        >
          {busy
            ? "正在读取音频…"
            : url
              ? `重新读取${labelPrefix}音频`
              : autoLoad && error
                ? "重试"
                : `读取${labelPrefix}试听`}
        </Button>
      )}
    </section>
  );
}
