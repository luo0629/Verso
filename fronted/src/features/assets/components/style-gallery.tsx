"use client";

import Image from "next/image";
import { useEffect, useState } from "react";
import { api, message } from "@/lib/api/client";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";

export type StyleFields = Record<
  | "art_style"
  | "line_style"
  | "render_style"
  | "palette"
  | "lighting"
  | "composition"
  | "prohibited"
  | "negative_prompt",
  string
>;
type Preset = { key: string; label: string; values: StyleFields };

export function StyleGallery({
  selected,
  onPick,
}: {
  selected?: string;
  onPick: (preset: Preset) => void;
}) {
  const [styles, setStyles] = useState<Preset[]>([]);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let active = true;
    api<Preset[]>("/art-styles")
      .then((rows) => {
        if (active) setStyles(rows);
      })
      .catch((reason) => {
        if (active) setError(message(reason));
      });
    return () => {
      active = false;
    };
  }, [attempt]);

  if (error)
    return (
      <div role="alert" className="text-sm">
        {error}
        <Button
          type="button"
          variant="outline"
          onClick={() => {
            setError("");
            setAttempt(attempt + 1);
          }}
        >
          重新加载风格
        </Button>
      </div>
    );
  if (!styles.length)
    return (
      <span role="status" className="text-sm text-muted-foreground">
        正在加载风格…
      </span>
    );
  return (
    <div className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,7rem),1fr))] gap-2">
      {styles.map((style) => (
        <button
          key={style.key}
          type="button"
          aria-pressed={
            selected === undefined ? undefined : selected === style.key
          }
          onClick={() => onPick(style)}
          className="min-w-0 cursor-pointer overflow-hidden rounded-lg border bg-card text-xs font-medium transition-colors hover:border-primary/60 focus-visible:ring-2 focus-visible:ring-ring aria-pressed:border-primary aria-pressed:bg-accent aria-pressed:ring-1 aria-pressed:ring-primary"
        >
          <Image
            src={`/art-styles/${style.key}.webp`}
            alt=""
            width={320}
            height={160}
            unoptimized
            className="w-full"
          />
          <span className="block px-1 py-2">{style.label}</span>
        </button>
      ))}
    </div>
  );
}

export function ProjectStylePicker({ busy }: { busy: boolean }) {
  const [mode, setMode] = useState("自动匹配");
  const [preset, setPreset] = useState<Preset | null>(null);
  const [custom, setCustom] = useState("");
  return (
    <fieldset disabled={busy} className="flex min-w-0 flex-col gap-3">
      <legend className="mb-2 text-sm font-medium">美术风格</legend>
      <div className="grid grid-cols-3 gap-1 rounded-lg bg-muted p-1">
        {["自动匹配", "选择风格", "自定义"].map((name) => (
          <button
            type="button"
            key={name}
            aria-pressed={mode === name}
            onClick={() => setMode(name)}
            className="cursor-pointer rounded-md px-2 py-2 text-sm text-muted-foreground aria-pressed:bg-background aria-pressed:font-medium aria-pressed:text-foreground aria-pressed:shadow-sm"
          >
            {name}
          </button>
        ))}
      </div>
      {mode === "自动匹配" && (
        <p className="text-xs text-muted-foreground">
          根据剧本、题材和受众选择画风。
        </p>
      )}
      {mode === "选择风格" && (
        <>
          <StyleGallery selected={preset?.key ?? ""} onPick={setPreset} />
          <input
            type="hidden"
            name="preset"
            value={preset ? JSON.stringify(preset.values) : ""}
          />
          {preset && (
            <p className="text-xs text-muted-foreground">
              {preset.values.palette} · {preset.values.lighting}
            </p>
          )}
        </>
      )}
      {mode === "自定义" && (
        <Textarea
          name="customStyle"
          aria-label="自定义画风"
          required
          maxLength={10000}
          value={custom}
          onChange={(event) => setCustom(event.target.value)}
          placeholder="例如，暖色手绘水彩，保留纸张纹理和柔和的自然光"
        />
      )}
    </fieldset>
  );
}
