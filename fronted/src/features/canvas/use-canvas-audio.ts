import { useCallback, useEffect, useRef, useState } from "react";
import { loadAudio } from "@/features/audio/api";
import { message } from "@/lib/api/client";
import type { GraphNode } from "@/types/api";
import { canvasAudioSource } from "./audio-source";

export function useCanvasAudio(
  projectId: string,
  visibleNodes: GraphNode[],
  onUnavailable: (cause: unknown) => void,
) {
  const [playingNodeId, setPlayingNodeId] = useState<string>();
  const [loadingAudioId, setLoadingAudioId] = useState<string>();
  const [audioError, setAudioError] = useState<{ id: string; text: string }>();
  const audio = useRef<HTMLAudioElement | null>(null);
  const active = useRef<{
    id: string;
    projectId: string;
    source: NonNullable<ReturnType<typeof canvasAudioSource>>;
    controller: AbortController;
    url: string;
    starting: boolean;
  } | null>(null);

  const release = useCallback(() => {
    const track = active.current;
    active.current = null;
    track?.controller.abort();
    const element = audio.current;
    audio.current = null;
    if (element) {
      element.onplaying = null;
      element.onpause = null;
      element.onended = null;
      element.onerror = null;
      element.pause();
      element.removeAttribute("src");
      element.load();
    }
    if (track?.url) URL.revokeObjectURL(track.url);
  }, []);

  useEffect(() => release, [release]);
  useEffect(() => {
    const track = active.current;
    if (!track) return;
    const node = visibleNodes.find((item) => item.id === track.id);
    const source = node && canvasAudioSource(projectId, node);
    if (
      track.projectId !== projectId ||
      source?.fileId !== track.source.fileId ||
      source.expectedVersionId !== track.source.expectedVersionId ||
      source.expectedSha256 !== track.source.expectedSha256
    ) {
      release();
      setLoadingAudioId(undefined);
      setPlayingNodeId(undefined);
    }
  }, [projectId, release, visibleNodes]);

  async function toggle(node: GraphNode) {
    const source = canvasAudioSource(projectId, node);
    setAudioError(undefined);
    if (!source) {
      setAudioError({ id: node.id, text: "此版本暂无可验证的试听音频。" });
      return;
    }

    let track = active.current;
    let element = audio.current;
    if (track?.id === node.id && element) {
      if (track.starting) return;
      if (!element.paused) {
        element.pause();
        setPlayingNodeId(undefined);
        return;
      }
    } else {
      release();
      setPlayingNodeId(undefined);
      track = {
        id: node.id,
        projectId,
        source,
        controller: new AbortController(),
        url: "",
        starting: false,
      };
      element = new Audio();
      active.current = track;
      audio.current = element;
      element.onplaying = () => setPlayingNodeId(node.id);
      element.onpause = () => setPlayingNodeId(undefined);
      element.onended = () => {
        release();
        setPlayingNodeId(undefined);
        setLoadingAudioId(undefined);
      };
      element.onerror = () => {
        release();
        setPlayingNodeId(undefined);
        setLoadingAudioId(undefined);
        setAudioError({ id: node.id, text: "浏览器无法解码此音频，请重试。" });
      };
    }

    track.starting = true;
    const { signal } = track.controller;
    try {
      if (!track.url) {
        setLoadingAudioId(node.id);
        const blob = await loadAudio(
          projectId,
          source.fileId,
          signal,
          source.expectedSha256,
          source.expectedVersionId,
        );
        if (signal.aborted) return;
        track.url = URL.createObjectURL(blob);
        element.src = track.url;
      }
      await element.play();
    } catch (cause) {
      if (signal.aborted) return;
      if (cause instanceof DOMException && cause.name === "NotAllowedError") {
        setAudioError({ id: node.id, text: "音频已读取，请再次点击播放。" });
      } else {
        release();
        setLoadingAudioId(undefined);
        setAudioError({ id: node.id, text: message(cause) });
        onUnavailable(cause);
      }
    } finally {
      if (active.current === track) {
        track.starting = false;
        setLoadingAudioId(undefined);
      }
    }
  }

  return { playingNodeId, loadingAudioId, audioError, toggle };
}
