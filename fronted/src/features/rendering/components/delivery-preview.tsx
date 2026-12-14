"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { Download, Play } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Notice } from "@/components/ui-kit";
import { message } from "@/lib/api/client";
import { authorizePlayback, loadDeliveryBlob } from "../api";
import type { RenderDelivery } from "../types";

function coverFrame(player: HTMLVideoElement) {
  if (!player.videoWidth || !player.videoHeight) return;
  const frame = document.createElement("canvas");
  const scale = Math.min(
    1,
    800 / Math.max(player.videoWidth, player.videoHeight),
  );
  frame.width = Math.round(player.videoWidth * scale);
  frame.height = Math.round(player.videoHeight * scale);
  const context = frame.getContext("2d");
  if (!context) return;
  context.drawImage(player, 0, 0, frame.width, frame.height);
  const pixels = context.getImageData(0, 0, frame.width, frame.height).data;
  let bright = 0;
  for (let i = 0; i < pixels.length; i += 68) {
    if (pixels[i] + pixels[i + 1] + pixels[i + 2] > 90) bright++;
  }
  if (bright > pixels.length / 6800) return frame.toDataURL("image/jpeg", 0.88);
}

export default function DeliveryPreview({
  projectId,
  episodeId,
  delivery,
  onUnavailable,
  labelPrefix = "",
  seekMs,
  onTimeChange,
  panel,
  onStart,
}: {
  projectId: string;
  episodeId: string;
  delivery: RenderDelivery;
  onUnavailable: (cause: unknown) => void;
  labelPrefix?: string;
  seekMs?: { ms: number; request: number };
  onTimeChange?: (ms: number) => void;
  panel?: (download: ReactNode) => ReactNode;
  onStart?: () => void;
}) {
  const video = useRef<HTMLVideoElement>(null);
  const pending = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [started, setStarted] = useState(false);
  const [src, setSrc] = useState("");
  const [cover, setCover] = useState("");
  const [error, setError] = useState("");
  const [request, setRequest] = useState(0);
  const [retry, setRetry] = useState(false);
  const position = useRef(0);
  const triedRenewal = useRef(false);
  const active = (!!panel || started) && !error;
  const { id, sha256, byte_size, episode_id, project_id } = delivery;
  const unavailable = useRef(onUnavailable);
  unavailable.current = onUnavailable;
  useEffect(() => () => pending.current?.abort(), []);
  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    let timer: number;
    async function authorize() {
      try {
        if (episode_id !== episodeId || project_id !== projectId)
          throw new Error("成片与当前剧集不一致");
        const grant = await authorizePlayback(
          { id, sha256, byte_size, episode_id },
          controller.signal,
        );
        if (controller.signal.aborted) return;
        setError("");
        setSrc(grant.src);
        timer = window.setTimeout(authorize, grant.renewAfter);
      } catch (cause) {
        if (controller.signal.aborted) return;
        setSrc("");
        setCover("");
        setError(message(cause));
        unavailable.current(cause);
      }
    }
    timer = window.setTimeout(authorize, 0);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [
    active,
    id,
    sha256,
    byte_size,
    episode_id,
    project_id,
    projectId,
    episodeId,
    request,
  ]);
  useEffect(() => {
    const player = video.current;
    if (player && seekMs && Number.isFinite(player.duration)) {
      player.pause();
      player.currentTime = Math.min(
        seekMs.ms / 1000,
        Math.max(0, player.duration - 0.001),
      );
    }
  }, [seekMs]);
  useEffect(() => {
    const player = video.current;
    return () => {
      if (player) {
        player.pause();
        player.removeAttribute("src");
        player.load();
      }
    };
  }, [src]);
  function takeCover(player: HTMLVideoElement) {
    if (started || !panel || cover || player.seeking) return;
    const picture = coverFrame(player);
    if (picture) setCover(picture);
    else if (player.currentTime < Math.min(player.duration - 0.3, 1.4))
      player.currentTime += 0.25;
  }
  async function download() {
    if (pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    try {
      const media = await loadDeliveryBlob(
        projectId,
        episodeId,
        delivery,
        controller.signal,
      );
      if (controller.signal.aborted) return;
      const anchor = document.createElement("a");
      const url = URL.createObjectURL(media);
      anchor.href = url;
      anchor.download = `episode-${episodeId}-v${delivery.version_no}-${delivery.profile.toLowerCase()}.mp4`;
      anchor.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (cause) {
      if (controller.signal.aborted) return;
      setSrc("");
      setCover("");
      setError(message(cause));
      onUnavailable(cause);
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  const save = (
    <Button
      variant={panel ? "default" : "outline"}
      className={panel ? "h-11 w-full" : "self-start"}
      disabled={busy}
      onClick={() => void download()}
    >
      <Download aria-hidden />
      {busy ? "准备下载中…" : `下载${labelPrefix} MP4`}
    </Button>
  );
  function play() {
    onStart?.();
    if (error) {
      setError("");
      setRequest((i) => i + 1);
      triedRenewal.current = false;
    }
    setStarted(true);
    const player = video.current;
    if (player) {
      if (!seekMs && player.readyState > 0)
        player.currentTime = position.current;
      void player.play().catch(() => {});
    }
  }
  return (
    <section
      aria-label={labelPrefix + "成片预览与下载"}
      className={panel ? "film-viewer" : "flex min-w-0 flex-col gap-3"}
    >
      <div
        className={panel ? "film-screen" : "relative"}
        style={
          panel && cover ? { backgroundImage: "url(" + cover + ")" } : undefined
        }
      >
        {src && (
          <video
            ref={video}
            src={src}
            controls={started}
            playsInline
            preload="metadata"
            autoPlay={started && (!panel || retry)}
            aria-label={
              labelPrefix + "成片版本 " + delivery.version_no + " 预览"
            }
            className={
              panel
                ? "relative size-full object-contain"
                : "max-h-[32rem] w-full rounded-xl bg-black"
            }
            onLoadedMetadata={(event) => {
              const player = event.currentTarget;
              if (seekMs || position.current)
                player.currentTime = Math.max(
                  0,
                  Math.min(
                    seekMs ? seekMs.ms / 1000 : position.current,
                    player.duration - 0.001,
                  ),
                );

              if (started && player.paused) void player.play().catch(() => {});
            }}
            onLoadedData={(event) => takeCover(event.currentTarget)}
            onSeeked={(event) => takeCover(event.currentTarget)}
            onPlaying={() => {
              triedRenewal.current = false;
            }}
            onTimeUpdate={(event) => {
              if (started) {
                position.current = event.currentTarget.currentTime;
                onTimeChange?.(Math.round(position.current * 1000));
              }
            }}
            onError={(event) => {
              if (!event.currentTarget.hasAttribute("src")) return;
              setSrc("");
              if (!triedRenewal.current) {
                triedRenewal.current = true;
                setRetry(true);
                setRequest((i) => i + 1);
              } else {
                setCover("");
                setError("成片暂时无法播放，请检查网络或下载 MP4。");
              }
            }}
          />
        )}
        {panel && (!started || error) && (
          <button
            type="button"
            aria-label="播放成片"
            className="film-play"
            onClick={play}
          >
            <span>
              <Play fill="currentColor" aria-hidden />
            </span>
          </button>
        )}
        {!panel && (!started || error) && (
          <Button
            variant="outline"
            aria-label={"读取" + labelPrefix + "成片预览"}
            onClick={play}
          >
            <Play />
            播放成片
          </Button>
        )}
        {active && !src && !error && (
          <span role="status" className={panel ? "film-loading" : "text-sm"}>
            正在加载…
          </span>
        )}
      </div>
      {panel ? panel(save) : save}
      {error && (
        <div className="col-span-full p-3">
          <Notice tone="error">{error}</Notice>
        </div>
      )}
    </section>
  );
}
