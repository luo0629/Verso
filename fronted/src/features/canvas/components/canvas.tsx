"use client";

import {
  Sprout,
  FileText,
  Clapperboard,
  Film,
  Image,
  Folder,
  MapPin,
  EyeOff,
  ArrowUpRight,
  LayoutGrid,
  History,
  Loader2,
  Pause,
  Play,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { StatusBadge } from "@/components/ui-kit";
import { Button } from "@/components/ui/button";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type RefObject,
} from "react";
import {
  Background,
  BackgroundVariant,
  Controls,
  Handle,
  Position,
  ReactFlow,
  ViewportPortal,
  useNodesState,
  type Node,
  type NodeProps,
  type ReactFlowInstance,
  type FitViewOptions,
} from "@xyflow/react";
import { api, json, message } from "@/lib/api/client";
import type { Graph, GraphNode, Layout } from "@/types/api";
import VersionImage from "@/features/assets/components/version-image";
import { useAuth } from "@/features/auth/auth-context";
import {
  canvasHistoricalIds,
  imagePath,
  nodeGroup,
  nodeLabel,
  selectionLabel,
} from "../nodes";
import { useCanvasAudio } from "../use-canvas-audio";
import SceneShots from "./scene-shots";

type Paper = Node<
  GraphNode & {
    projectId: string;
    unavailable: (cause: unknown) => void;
    selectNode: (node: GraphNode) => void;
    openShot: (node: GraphNode) => void;
    nodeIndex: ReadonlyMap<string, GraphNode>;
    cardImage?: string;
    shotSlate?: string;
    removeNode?: (node: GraphNode) => void;
  } & Record<string, unknown>,
  "paper"
>;
const CREATIVE_ASSET_TYPES = new Set(["CHARACTER", "SCENE", "PROP", "STYLE"]);
const CanvasAudio = createContext<ReturnType<typeof useCanvasAudio> | null>(
  null,
);

function isInternalAssetStub(node: GraphNode): boolean {
  return (
    node.kind === "asset" && !CREATIVE_ASSET_TYPES.has(node.asset_type ?? "")
  );
}

function displayNodeTitle(node: GraphNode): string {
  if (/^(?:生成)?候选\s+[0-9a-f]{6,}$/i.test(node.title.trim())) {
    return node.version_no
      ? `${nodeLabel(node)} v${node.version_no}`
      : nodeLabel(node);
  }
  return node.title;
}

function collectCascadeRemoval(
  rootId: string,
  graph: Graph,
  alreadyRemoved: ReadonlySet<string>,
): string[] {
  const nodeById = new Map(graph.nodes.map((node) => [node.id, node]));
  const outgoing = new Map<string, string[]>();
  const incoming = new Map<string, string[]>();
  for (const edge of graph.edges) {
    const outs = outgoing.get(edge.source) ?? [];
    outs.push(edge.target);
    outgoing.set(edge.source, outs);
    const ins = incoming.get(edge.target) ?? [];
    ins.push(edge.source);
    incoming.set(edge.target, ins);
  }
  // Also link parent asset -> asset_version by asset_id when not directly edged
  const assetNodeByAssetId = new Map<string, string>();
  for (const node of graph.nodes) {
    if (node.kind === "asset" && node.asset_id) {
      assetNodeByAssetId.set(node.asset_id, node.id);
    }
  }
  for (const node of graph.nodes) {
    if (node.kind === "asset_version" && node.asset_id) {
      const parentId = assetNodeByAssetId.get(node.asset_id);
      if (parentId && parentId !== node.id) {
        const outs = outgoing.get(parentId) ?? [];
        if (!outs.includes(node.id)) outs.push(node.id);
        outgoing.set(parentId, outs);
      }
    }
  }

  const removedSet = new Set(alreadyRemoved);
  const newlyRemoved: string[] = [];
  const queue: string[] = [rootId];
  if (!removedSet.has(rootId)) {
    removedSet.add(rootId);
    newlyRemoved.push(rootId);
  }

  while (queue.length > 0) {
    const currentId = queue.shift()!;
    const currentNode = nodeById.get(currentId);
    for (const targetId of outgoing.get(currentId) ?? []) {
      if (removedSet.has(targetId)) continue;
      const targetNode = nodeById.get(targetId);
      const isDirectStructuralChild =
        (currentNode?.kind === "storyboard" && targetNode?.kind === "shot") ||
        (currentNode?.kind === "asset" &&
          targetNode?.kind === "asset_version" &&
          currentNode.asset_id &&
          currentNode.asset_id === targetNode.asset_id);
      const parents = incoming.get(targetId) ?? [];
      const allParentsRemoved =
        parents.length > 0 &&
        parents.every((parentId) => removedSet.has(parentId));
      if (isDirectStructuralChild || allParentsRemoved) {
        removedSet.add(targetId);
        newlyRemoved.push(targetId);
        queue.push(targetId);
      }
    }
  }
  return newlyRemoved;
}

function PaperNode({ data, selected }: NodeProps<Paper>) {
  const [expanded, setExpanded] = useState(false);
  const section = nodeSection(data);
  const path = data.cardImage;
  const isVideo = data.preview_kind === "VIDEO";
  const title = data.portrait_name ?? displayNodeTitle(data);
  const duration =
    data.duration_ms == null ? "" : `${data.duration_ms / 1000}s`;
  const version = data.version_no ? ` v${data.version_no}` : "";
  const selection = data.current ? selectionLabel(data) : "";
  const Icon =
    section === "assets"
      ? Folder
      : data.preview_kind === "DELIVERY"
        ? Film
        : data.preview_kind === "TIMELINE"
          ? Clapperboard
          : ({
              episode: Sprout,
              script: FileText,
              scene: MapPin,
              storyboard: Clapperboard,
            }[data.kind] ?? FileText);
  const status = (
    <span className="flex shrink-0 items-center gap-0.5">
      <span className="paper-status" data-status={data.status}>
        <StatusBadge status={data.status} />
      </span>
      {data.stale && data.status !== "STALE" && (
        <span className="paper-status" data-status="STALE">
          <StatusBadge status="STALE" />
        </span>
      )}
    </span>
  );
  const actions = (
    <div className="paper-actions absolute top-1 right-1 flex gap-0.5">
      <Button
        type="button"
        variant="ghost"
        size="icon-xs"
        className="paper-action nodrag nopan motion-reduce:transition-none"
        aria-label={`查看${nodeLabel(data)}：${data.title}${version}`}
        title="查看内容与预览"
        onClick={(event) => {
          event.stopPropagation();
          data.selectNode(data);
        }}
        onDoubleClick={(event) => event.stopPropagation()}
      >
        <ArrowUpRight className="size-3" aria-hidden="true" />
      </Button>
      {data.removeNode && (
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          className="paper-action paper-remove nodrag nopan hover:text-destructive motion-reduce:transition-none"
          aria-label={`在本机隐藏：${data.title}${version}`}
          title="在本机隐藏"
          onClick={(event) => {
            event.stopPropagation();
            data.removeNode?.(data);
          }}
          onDoubleClick={(event) => event.stopPropagation()}
        >
          <EyeOff className="size-3" aria-hidden="true" />
        </Button>
      )}
    </div>
  );
  const preview = path && (
    <VersionImage
      key={path}
      path={path}
      onUnavailable={data.unavailable}
      alt={section === "portraits" ? `${title}形象图` : undefined}
      bleed
    />
  );
  const icon = (
    <span className="paper-icon flex size-4 shrink-0 items-center justify-center rounded-sm">
      <Icon className="size-2.5" aria-hidden="true" />
    </span>
  );

  let content;
  if (section === "shot") {
    const shotDuration = duration && (
      <span className="shrink-0 text-[10px] leading-tight text-muted-foreground tabular-nums">
        {duration}
      </span>
    );
    content = preview ? (
      <div className="flex min-h-[72px] items-center gap-2.5 p-2">
        <div className="grid h-14 w-[76px] shrink-0 place-items-center overflow-hidden rounded-md bg-muted/70">
          {preview}
        </div>
        <div className="flex min-w-0 flex-1 flex-col gap-1">
          <strong
            className="truncate pr-7 text-[11.5px] leading-tight font-semibold"
            title={title}
          >
            {data.shotSlate} · {title}
          </strong>
          {data.description && (
            <p
              className="line-clamp-1 text-[10.5px] leading-tight text-muted-foreground"
              title={data.description}
            >
              {data.description}
            </p>
          )}
          <div className="flex items-center gap-1.5">
            {shotDuration}
            {status}
          </div>
        </div>
        {actions}
      </div>
    ) : (
      <div className="flex flex-col gap-[3px] px-3 py-1.5">
        <div className="flex min-w-0 items-center gap-1.5 pr-8">
          <span className="paper-shot-slate">{data.shotSlate}</span>
          <strong
            className="min-w-0 flex-1 truncate text-[11.5px] leading-tight font-semibold"
            title={title}
          >
            {title}
          </strong>
          {shotDuration}
        </div>
        {data.description && (
          <p
            className="line-clamp-2 text-[11px] leading-[13px] text-muted-foreground"
            title={data.description}
          >
            {data.description}
          </p>
        )}
        {status}
        {actions}
      </div>
    );
  } else if (
    section === "portraits" ||
    section === "images" ||
    section === "videos"
  ) {
    content = (
      <>
        <div
          className={`paper-cinema relative grid place-items-center overflow-hidden rounded-t-[9px] ${section === "portraits" ? "h-[176px] bg-muted/60" : "h-[84px] bg-foreground/10"}`}
        >
          {preview ||
            (!isVideo && (
              <Image
                className="size-5 text-muted-foreground"
                aria-hidden="true"
              />
            ))}
          <span className="pointer-events-none absolute top-1.5 left-1.5 rounded-sm bg-foreground/70 px-1.5 py-0.5 text-[9px] leading-none font-medium text-card tabular-nums">
            {data.version_no
              ? `v${data.version_no}`
              : isVideo
                ? "VIDEO"
                : "IMG"}
          </span>
          {isVideo && (
            <span
              className="pointer-events-none absolute inset-0 m-auto grid size-6 place-items-center rounded-full bg-foreground/55 text-card"
              aria-hidden="true"
            >
              <Play className="size-3 fill-current" />
            </span>
          )}
          {actions}
        </div>
        <div className="flex h-6 items-center justify-between gap-1 px-2">
          <strong
            className="min-w-0 flex-1 truncate text-[10.5px] leading-none font-medium"
            title={title}
          >
            {title}
          </strong>
          {duration && (
            <span className="shrink-0 text-[9px] text-muted-foreground tabular-nums">
              {duration}
            </span>
          )}
          <span className={duration && !data.stale ? "sr-only" : undefined}>
            {status}
          </span>
        </div>
      </>
    );
  } else if (section === "audio") {
    content = (
      <div className="flex flex-col gap-1.5 p-2">
        <strong
          className="truncate text-[10.5px] leading-tight font-medium"
          title={title}
        >
          {title}
        </strong>
        {actions}
        <PaperAudio node={data} duration={duration} status={status} />
      </div>
    );
  } else if (section === "assets") {
    content = (
      <div className="flex items-center gap-2 px-2.5 py-2">
        <div className="grid size-8 shrink-0 place-items-center overflow-hidden rounded-md bg-muted/70">
          {preview || icon}
        </div>
        <div className="min-w-0 flex-1">
          <strong
            className="block truncate text-[11px] leading-tight font-semibold"
            title={title}
          >
            {title}
          </strong>
          <div className="flex min-w-0 items-center gap-1">
            <span className="truncate text-[10px] text-muted-foreground">
              {data.kind === "asset_version" &&
              CREATIVE_ASSET_TYPES.has(data.asset_type ?? "")
                ? `${nodeLabel(data)}资产`
                : nodeLabel(data)}
            </span>
            {status}
          </div>
        </div>
        {actions}
      </div>
    );
  } else {
    content = (
      <div className="flex min-w-0 flex-col gap-1 px-2.5 py-2">
        <div className="flex min-w-0 items-center gap-1.5">
          {icon}
          <strong
            className="min-w-0 flex-1 truncate text-[11.5px] leading-tight font-semibold"
            title={title}
          >
            {title}
          </strong>
        </div>
        {actions}
        <p
          className="truncate text-[10px] leading-tight text-muted-foreground"
          title={data.description}
        >
          {data.description ||
            (data.kind === "scene" && data.scene_no != null
              ? `第 ${data.scene_no} 场`
              : `${nodeLabel(data)}${version}`)}
        </p>
        <div className="flex items-center gap-1.5">
          {data.kind === "scene" && (
            <Button
              type="button"
              variant="outline"
              size="xs"
              className="nodrag nopan h-4 rounded-sm px-1 text-[9px]"
              aria-expanded={expanded}
              onClick={(event) => {
                event.stopPropagation();
                setExpanded((value) => !value);
              }}
              onDoubleClick={(event) => event.stopPropagation()}
            >
              {expanded ? "收起镜头" : "展开镜头"} · {data.shots?.length ?? 0}
            </Button>
          )}
          {status}
        </div>
        {data.kind === "scene" && expanded && (
          <div
            className="nodrag nopan nowheel absolute top-full left-0 mt-1.5 max-h-72 w-52 overflow-y-auto rounded-lg border bg-card p-2 shadow-sm"
            onClick={(event) => event.stopPropagation()}
            onDoubleClick={(event) => event.stopPropagation()}
          >
            <SceneShots
              shots={data.shots ?? []}
              nodes={data.nodeIndex}
              projectId={data.projectId}
              onUnavailable={data.unavailable}
              onOpenShot={data.openShot}
            />
          </div>
        )}
      </div>
    );
  }

  return (
    <article
      data-group={data.kind === "asset_version" ? nodeGroup(data) : data.kind}
      data-section={section}
      data-expanded={expanded || undefined}
      className={cn(
        "paper-node relative rounded-[10px] border bg-card",
        data.kind,
        selected && "selected",
      )}
      style={{
        width: SECTION_LAYOUT[section].width,
        minHeight: SECTION_LAYOUT[section].height,
      }}
      title={selection || undefined}
    >
      <Handle type="target" position={Position.Left} isConnectable={false} />
      {content}
      <Handle type="source" position={Position.Right} isConnectable={false} />
    </article>
  );
}

function PaperAudio({
  node,
  duration,
  status,
}: {
  node: GraphNode;
  duration: string;
  status: React.ReactNode;
}) {
  const playback = useContext(CanvasAudio);
  const isPlaying = playback?.playingNodeId === node.id;
  const isLoading = playback?.loadingAudioId === node.id;
  const error =
    playback?.audioError?.id === node.id ? playback.audioError.text : undefined;
  const errorId = useId();
  return (
    <div className={cn("paper-audio-bar", isPlaying && "is-playing")}>
      <button
        type="button"
        className="paper-audio-play nodrag nopan"
        aria-label={isPlaying ? "暂停试听" : "播放试听"}
        aria-busy={isLoading || undefined}
        aria-describedby={error ? errorId : undefined}
        title={
          error ??
          (isLoading ? "正在读取试听…" : isPlaying ? "暂停试听" : "播放试听")
        }
        disabled={isLoading}
        onClick={(event) => {
          event.stopPropagation();
          void playback?.toggle(node);
        }}
        onDoubleClick={(event) => event.stopPropagation()}
      >
        {isLoading ? (
          <Loader2
            className="size-3 motion-safe:animate-spin"
            aria-hidden="true"
          />
        ) : isPlaying ? (
          <Pause className="size-2.5 fill-current" aria-hidden="true" />
        ) : (
          <Play className="size-2.5 fill-current" aria-hidden="true" />
        )}
      </button>
      {error ? (
        <span
          className="paper-audio-error"
          id={errorId}
          role="status"
          title={error}
        >
          {error}
        </span>
      ) : (
        <span className="paper-waveform" aria-hidden="true">
          {[35, 72, 100, 48, 86, 42, 78, 32, 64, 46].map((height, index) => (
            <span
              key={index}
              style={{
                height: `${height}%`,
                animationDelay: `${index * -77}ms`,
              }}
            />
          ))}
        </span>
      )}
      {duration && <span className="paper-audio-time">{duration}</span>}
      {status}
    </div>
  );
}

const nodeTypes = { paper: PaperNode };
const SECTION_LABELS = {
  spine: "故事主轴",
  scene: "剧情场景",
  shot: "分镜镜头",
  portraits: "角色形象图",
  images: "镜头首帧图",
  videos: "镜头视频",
  audio: "配音音频",
  assets: "项目资产",
};
type SectionKey = keyof typeof SECTION_LABELS;

const SECTION_LAYOUT = {
  spine: { width: 168, height: 64, cellW: 180, cellH: 76, columns: Infinity },
  scene: { width: 168, height: 70, cellW: 180, cellH: 82, columns: Infinity },
  shot: { width: 236, height: 78, cellW: 248, cellH: 92, columns: 3 },
  portraits: { width: 144, height: 202, cellW: 156, cellH: 214, columns: 4 },
  images: { width: 144, height: 110, cellW: 156, cellH: 122, columns: 4 },
  videos: { width: 144, height: 110, cellW: 156, cellH: 122, columns: 4 },
  audio: { width: 152, height: 56, cellW: 164, cellH: 74, columns: 3 },
  assets: { width: 164, height: 54, cellW: 176, cellH: 66, columns: 4 },
} satisfies Record<
  SectionKey,
  {
    width: number;
    height: number;
    cellW: number;
    cellH: number;
    columns: number;
  }
>;

const FRAME_PADDING = { x: 16, top: 34, bottom: 14 };
const MEDIA_AUDIO_GAP = 38;
const MEDIA_SECTIONS = ["portraits", "images", "videos", "audio"] as const;
const BOARD_FIT_PADDING = {
  top: "44px",
  right: "28px",
  bottom: "30px",
  left: "28px",
} satisfies FitViewOptions["padding"];
const SPINE_GROUPS = [
  "episode",
  "script",
  "storyboard",
  "timelines",
  "deliveries",
];

function nodeSection(node: GraphNode): SectionKey {
  if (
    node.kind === "asset_version" &&
    node.preview_kind === "IMAGE" &&
    node.preview_path &&
    (node.asset_type === "CHARACTER" || node.portrait_name)
  )
    return "portraits";
  if (node.kind === "asset" || CREATIVE_ASSET_TYPES.has(node.asset_type ?? ""))
    return "assets";
  const group = node.kind === "asset_version" ? nodeGroup(node) : node.kind;
  if (group === "scene") return "scene";
  if (SPINE_GROUPS.includes(group)) return "spine";
  if (group === "shot") return "shot";
  if (group === "images" || group === "videos") return group;
  if (group === "audio") return "audio";
  return "assets";
}

function titleShotNumber(title: string) {
  const number = title.match(/^(?:镜头\s*|S(?:hot)?\s*)(\d+)/i)?.[1];
  return number === undefined ? undefined : Number(number);
}

function buildMediaShotNumbers(
  nodes: GraphNode[],
  edges: Graph["edges"],
): ReadonlyMap<string, number> {
  const shotNumbers = new Map<string, number>();
  const mediaShotNumbers = new Map<string, number>();
  const sceneMediaIds = new Set<string>();
  const mediaNodes = nodes.filter((node) => {
    const section = nodeSection(node);
    return section === "images" || section === "videos";
  });
  const mediaIds = new Set(mediaNodes.map((node) => node.id));
  for (const node of nodes) {
    if (node.kind !== "shot") continue;
    const number = titleShotNumber(node.title);
    if (number !== undefined) shotNumbers.set(node.id, number);
  }
  function recordMediaShot(id: string, number: number) {
    const previous = mediaShotNumbers.get(id);
    if (previous === undefined || number < previous)
      mediaShotNumbers.set(id, number);
  }
  for (const node of nodes) {
    for (const shot of node.shots ?? []) {
      shotNumbers.set(shot.id, shot.shot_no);
      for (const id of [shot.cover_node_id, shot.media_node_id]) {
        if (id && mediaIds.has(id)) {
          sceneMediaIds.add(id);
          recordMediaShot(id, shot.shot_no);
        }
      }
    }
  }
  for (const { source, target } of edges) {
    const id = mediaIds.has(source) ? source : target;
    if (!mediaIds.has(id) || sceneMediaIds.has(id)) continue;
    const number = shotNumbers.get(id === source ? target : source);
    if (number !== undefined) recordMediaShot(id, number);
  }
  for (const node of mediaNodes) {
    const number = titleShotNumber(node.title);
    if (number !== undefined && !mediaShotNumbers.has(node.id))
      mediaShotNumbers.set(node.id, number);
  }
  return mediaShotNumbers;
}

function computeWidescreenLayout(
  graphNodes: GraphNode[],
  mediaShotNumbers: ReadonlyMap<string, number>,
): Layout["positions"] {
  const positions: Layout["positions"] = {};
  const bySection: Record<SectionKey, GraphNode[]> = {
    spine: [],
    scene: [],
    shot: [],
    portraits: [],
    images: [],
    videos: [],
    audio: [],
    assets: [],
  };

  for (const node of graphNodes) {
    if (!isInternalAssetStub(node)) bySection[nodeSection(node)].push(node);
  }
  const spineOrder = (node: GraphNode) =>
    SPINE_GROUPS.indexOf(
      node.kind === "asset_version" ? nodeGroup(node) : node.kind,
    );
  bySection.spine.sort((a, b) => spineOrder(a) - spineOrder(b));
  const assetPriority = (node: GraphNode) =>
    CREATIVE_ASSET_TYPES.has(node.asset_type ?? "") ? 0 : 1;
  bySection.assets.sort((a, b) => assetPriority(a) - assetPriority(b));
  function compareShotMedia(a: GraphNode, b: GraphNode) {
    const aShot = mediaShotNumbers.get(a.id) ?? Infinity;
    const bShot = mediaShotNumbers.get(b.id) ?? Infinity;
    if (aShot !== bShot) return aShot - bShot;
    const versionOrder = (b.version_no ?? 0) - (a.version_no ?? 0);
    return versionOrder || (a.id === b.id ? 0 : a.id < b.id ? -1 : 1);
  }
  bySection.portraits.sort((a, b) => a.title.localeCompare(b.title, "zh-CN"));
  bySection.images.sort(compareShotMedia);
  bySection.videos.sort(compareShotMedia);

  function extent(key: SectionKey) {
    const count = bySection[key].length;
    if (!count) return { width: 0, height: 0 };
    const { columns, width, height, cellW, cellH } = SECTION_LAYOUT[key];
    const cols = Math.min(columns, count);
    const rows = Math.ceil(count / cols);
    return {
      width: (cols - 1) * cellW + width,
      height: (rows - 1) * cellH + height,
    };
  }

  function place(key: SectionKey, x: number, y: number) {
    const { columns, cellW, cellH } = SECTION_LAYOUT[key];
    bySection[key].forEach((node, index) => {
      positions[node.id] = {
        x: x + (index % columns) * cellW,
        y: y + Math.floor(index / columns) * cellH,
      };
    });
  }

  const spine = extent("spine");
  const scene = extent("scene");
  const shots = extent("shot");
  const assets = extent("assets");
  const topHeight = Math.max(spine.height, scene.height);
  const leftWidth = Math.max(shots.width, assets.width);
  const frameHeight = FRAME_PADDING.top + FRAME_PADDING.bottom;

  const mainY = topHeight ? topHeight + frameHeight + 44 : 0;
  const rightX = leftWidth ? leftWidth + FRAME_PADDING.x * 2 + 76 : 0;
  place("spine", 0, 0);
  place("scene", spine.width ? spine.width + FRAME_PADDING.x * 2 + 48 : 0, 0);
  place("shot", 0, mainY);
  let mediaY = mainY;
  for (const key of MEDIA_SECTIONS) {
    const { height } = extent(key);
    if (!height) continue;
    place(key, rightX, mediaY);
    mediaY += height + frameHeight + MEDIA_AUDIO_GAP;
  }
  place(
    "assets",
    0,
    mainY + (shots.height ? shots.height + frameHeight + 44 : 0),
  );
  return positions;
}

function computeCanvasPositions(
  graph: Graph,
  visibleNodes: GraphNode[],
): Layout["positions"] {
  const mediaShotNumbers = buildMediaShotNumbers(graph.nodes, graph.edges);
  const positions = computeWidescreenLayout(visibleNodes, mediaShotNumbers);
  const bottom = visibleNodes.reduce(
    (max, node) =>
      Math.max(
        max,
        positions[node.id].y + SECTION_LAYOUT[nodeSection(node)].height,
      ),
    0,
  );
  // Give hidden nodes positions of their own for all-node layout saves.
  const hidden = computeWidescreenLayout(
    graph.nodes.filter((node) => !positions[node.id]),
    mediaShotNumbers,
  );
  for (const [id, point] of Object.entries(hidden)) {
    positions[id] = { x: point.x, y: point.y + bottom + 92 };
  }
  return positions;
}

function fitDuration() {
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches
    ? 0
    : 240;
}

type SectionFrame = {
  key: SectionKey;
  index: string;
  count: number;
  x: number;
  y: number;
  width: number;
  height: number;
};

function buildSectionFrames(nodes: Paper[]): SectionFrame[] {
  const grouped = new Map<SectionKey, Paper[]>();
  for (const node of nodes) {
    const key = nodeSection(node.data);
    const list = grouped.get(key) ?? [];
    list.push(node);
    grouped.set(key, list);
  }

  const frames: SectionFrame[] = [];
  const order = Object.keys(SECTION_LABELS).filter(
    (key) => key !== "portraits" || grouped.has("portraits"),
  );
  for (const [key, list] of grouped) {
    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    for (const node of list) {
      const width = node.measured?.width ?? SECTION_LAYOUT[key].width;
      const height = node.measured?.height ?? SECTION_LAYOUT[key].height;
      minX = Math.min(minX, node.position.x);
      minY = Math.min(minY, node.position.y);
      maxX = Math.max(maxX, node.position.x + width);
      maxY = Math.max(maxY, node.position.y + height);
    }
    frames.push({
      key,
      index: String(order.indexOf(key) + 1).padStart(2, "0"),
      count: list.length,
      x: minX - FRAME_PADDING.x,
      y: minY - FRAME_PADDING.top,
      width: maxX - minX + FRAME_PADDING.x * 2,
      height: maxY - minY + FRAME_PADDING.top + FRAME_PADDING.bottom,
    });
  }
  return frames;
}

type Bounds = Pick<SectionFrame, "x" | "y" | "width" | "height">;

function boundsOverlap(a: Bounds, b: Bounds) {
  return (
    a.x < b.x + b.width &&
    b.x < a.x + a.width &&
    a.y < b.y + b.height &&
    b.y < a.y + a.height
  );
}

function fillMediaSections(
  nodes: Paper[],
  visibleIds: ReadonlySet<string>,
  pinnedIds: ReadonlySet<string>,
): Paper[] {
  if (!pinnedIds.size) return nodes;
  const positions: Layout["positions"] = {};
  for (const key of MEDIA_SECTIONS) {
    const section = nodes.filter((node) => nodeSection(node.data) === key);
    const pinned = section.filter((node) => pinnedIds.has(node.id));
    const incoming = section.filter(
      (node) => visibleIds.has(node.id) && !pinnedIds.has(node.id),
    );
    if (!pinned.length || !incoming.length) continue;

    const { columns, width, height, cellW, cellH } = SECTION_LAYOUT[key];
    const occupied = pinned.map((node) => ({
      ...node.position,
      width: node.measured?.width ?? width,
      height: node.measured?.height ?? height,
    }));
    incoming.sort(
      (a, b) => a.position.y - b.position.y || a.position.x - b.position.x,
    );
    const anchors = pinned.filter((node) => visibleIds.has(node.id));
    const x = anchors.length
      ? Math.min(...anchors.map((node) => node.position.x))
      : incoming[0].position.x;
    const y = anchors.length
      ? Math.min(...anchors.map((node) => node.position.y))
      : incoming[0].position.y;
    let slot = 0;
    for (const node of incoming) {
      let card: Bounds;
      do {
        card = {
          x: x + (slot % columns) * cellW,
          y: y + Math.floor(slot / columns) * cellH,
          width,
          height,
        };
        slot += 1;
      } while (occupied.some((other) => boundsOverlap(card, other)));
      occupied.push(card);
      positions[node.id] = { x: card.x, y: card.y };
    }
  }
  return nodes.map((node) =>
    positions[node.id] ? { ...node, position: positions[node.id] } : node,
  );
}

function separateMediaSections(
  nodes: Paper[],
  visibleIds: ReadonlySet<string>,
  pinnedIds: ReadonlySet<string>,
  previous: Paper[],
  previousVisibleIds: ReadonlySet<string>,
): Paper[] {
  const frames = new Map(
    buildSectionFrames(nodes.filter((node) => visibleIds.has(node.id))).map(
      (frame) => [frame.key, frame],
    ),
  );

  // A drag may intentionally overlap sections. Only repair on a layout update.
  const previousFrames = new Map(
    buildSectionFrames(
      previous.filter((node) => previousVisibleIds.has(node.id)),
    ).map((frame) => [frame.key, frame]),
  );
  function unchanged(frame: SectionFrame) {
    const before = previousFrames.get(frame.key);
    return (
      before?.count === frame.count &&
      before.x === frame.x &&
      before.y === frame.y &&
      before.width === frame.width &&
      before.height === frame.height
    );
  }
  const offsets = new Map<SectionKey, number>();
  const placed: SectionFrame[] = [];
  for (const key of MEDIA_SECTIONS) {
    const frame = frames.get(key);
    if (!frame) continue;
    let y = frame.y;
    for (const other of placed) {
      if (
        boundsOverlap({ ...frame, y }, other) &&
        (y !== frame.y || !unchanged(frame) || !unchanged(other))
      ) {
        y = other.y + other.height + MEDIA_AUDIO_GAP;
      }
    }
    if (y !== frame.y) offsets.set(key, y - frame.y);
    placed.push({ ...frame, y });
    // Check from top to bottom so a downward move is tested against lower frames.
    placed.sort((a, b) => a.y + a.height - (b.y + b.height));
  }

  if (!offsets.size) return nodes;
  return nodes.map((node) => {
    const offset =
      (visibleIds.has(node.id) || pinnedIds.has(node.id)) &&
      offsets.get(nodeSection(node.data));
    return offset
      ? {
          ...node,
          position: { x: node.position.x, y: node.position.y + offset },
        }
      : node;
  });
}

function SectionFlow({ frames }: { frames: SectionFrame[] }) {
  const markerId = useId();
  const sections = new Map(frames.map((frame) => [frame.key, frame]));
  const shot = sections.get("shot");
  const spine = sections.get("spine");
  const scene = sections.get("scene");
  const portraits = sections.get("portraits");
  const images = sections.get("images");
  const videos = sections.get("videos");
  const audio = sections.get("audio");
  const assets = sections.get("assets");
  const connectors: { key: SectionKey; path: string; dashed?: boolean }[] = [];
  let trunk: string | undefined;

  function down(
    from: SectionFrame,
    to: SectionFrame,
    fromPort: number,
    toPort: number,
  ) {
    const forward = from.y <= to.y;
    const x1 = from.x + from.width * fromPort;
    const y1 = forward ? from.y + from.height : from.y;
    const x2 = to.x + to.width * toPort;
    const y2 = forward ? to.y : to.y + to.height;
    const bend = (forward ? 1 : -1) * Math.min(26, Math.abs(y2 - y1) / 2);
    return `M ${x1} ${y1} C ${x1} ${y1 + bend} ${x2} ${y2 - bend} ${x2} ${y2}`;
  }

  function mediaConnection(from: SectionFrame, to: SectionFrame) {
    const toRight = from.x + from.width <= to.x;
    if (!toRight && to.x + to.width > from.x) return down(from, to, 0.5, 0.5);
    const x1 = toRight ? from.x + from.width : from.x;
    const x2 = toRight ? to.x : to.x + to.width;
    const y1 = from.y + from.height * 0.5;
    const y2 = to.y + to.height * 0.5;
    const bend = (x2 - x1) * 0.5;
    return `M ${x1} ${y1} C ${x1 + bend} ${y1} ${x2 - bend} ${y2} ${x2} ${y2}`;
  }

  const firstShotMedia = images ?? videos;
  if (portraits && firstShotMedia)
    connectors.push({
      key: "portraits",
      path: mediaConnection(portraits, firstShotMedia),
    });
  if (images && videos)
    connectors.push({ key: "videos", path: mediaConnection(images, videos) });

  if (shot) {
    if (spine)
      connectors.push({ key: "spine", path: down(spine, shot, 0.5, 0.61) });
    if (scene) {
      const x1 = scene.x;
      const y1 = scene.y + scene.height * 0.57;
      const x2 = shot.x + shot.width * 0.88;
      const y2 = shot.y;
      const channelY = y2 - 16;
      connectors.push({
        key: "scene",
        dashed: true,
        path: `M ${x1} ${y1} C ${x1 - 27} ${y1} ${x1 - 18} ${channelY} ${x1 - 44} ${channelY} S ${x2 + 28} ${channelY} ${x2} ${y2}`,
      });
    }
    if (assets)
      connectors.push({ key: "assets", path: down(shot, assets, 0.46, 0.37) });

    const right = shot.x + shot.width;
    const middle = shot.y + shot.height * 0.49;
    const firstMedia = portraits ?? firstShotMedia;
    const fork =
      firstMedia && audio
        ? right +
          Math.max(
            0,
            Math.min(24, (Math.min(firstMedia.x, audio.x) - right) / 3),
          )
        : right;
    if (fork > right) trunk = `M ${right} ${middle} H ${fork}`;
    for (const target of [firstMedia, audio]) {
      if (!target) continue;
      const y =
        target.y + target.height * (target.key === "audio" ? 0.54 : 0.44);
      const bend = (target.x - fork) * 0.58;
      connectors.push({
        key: target.key,
        path: `M ${fork} ${middle} C ${fork + bend} ${middle} ${target.x - bend} ${y} ${target.x} ${y}`,
      });
    }
  }

  if (!connectors.length) return null;
  const ink = "oklch(0.68 0.012 105)";
  return (
    <svg
      aria-hidden="true"
      className="canvas-section-flow pointer-events-none absolute top-0 left-0 overflow-visible"
      width="1"
      height="1"
      fill="none"
      stroke={ink}
      strokeWidth={1.35}
    >
      <defs>
        <marker
          id={markerId}
          markerWidth="6"
          markerHeight="6"
          refX="5.5"
          refY="3"
          orient="auto"
          markerUnits="userSpaceOnUse"
        >
          <path d="M 0 0 L 6 3 L 0 6 Z" fill={ink} stroke="none" />
        </marker>
      </defs>
      {trunk && <path d={trunk} />}
      {connectors.map(({ key, path, dashed }) => (
        <path
          key={key}
          d={path}
          strokeDasharray={dashed ? "4 4" : undefined}
          markerEnd={`url(#${markerId})`}
        />
      ))}
    </svg>
  );
}

function buildNodes(
  graph: Graph,
  positions: Layout["positions"],
  projectId: string,
  unavailable: (cause: unknown) => void,
  selectNode: (node: GraphNode) => void,
  openShot: (node: GraphNode) => void,
  removeNode?: (node: GraphNode) => void,
): Paper[] {
  const nodeIndex = new Map(graph.nodes.map((node) => [node.id, node]));
  const linkedImages = new Map<string, string>();
  const videoCovers = new Map<string, string>();
  const sceneShots = new Map<string, NonNullable<GraphNode["shots"]>[number]>();

  for (const { source, target } of graph.edges) {
    const from = nodeIndex.get(source);
    const to = nodeIndex.get(target);
    if (!from || !to) continue;
    const shot = from.kind === "shot" ? from : to.kind === "shot" ? to : null;
    const linked = shot === from ? to : from;
    if (shot && linked.kind === "asset_version" && !linkedImages.has(shot.id)) {
      const path = imagePath(linked, projectId);
      if (path) linkedImages.set(shot.id, path);
    }
    if (
      to.preview_kind === "VIDEO" &&
      from.kind === "asset_version" &&
      !videoCovers.has(target)
    ) {
      const path = imagePath(from, projectId);
      if (path) videoCovers.set(target, path);
    }
  }
  for (const node of graph.nodes) {
    for (const shot of node.shots ?? []) {
      sceneShots.set(shot.id, shot);
      const cover = nodeIndex.get(
        shot.cover_node_id ?? shot.media_node_id ?? "",
      );
      const path = cover && imagePath(cover, projectId);
      if (!path) continue;
      if (!linkedImages.has(shot.id)) linkedImages.set(shot.id, path);
      if (shot.media_node_id) videoCovers.set(shot.media_node_id, path);
    }
  }

  let shotIndex = 0;
  return graph.nodes.map((data) => {
    const { width, height } = SECTION_LAYOUT[nodeSection(data)];
    let shotSlate: string | undefined;
    if (data.kind === "shot") {
      shotIndex += 1;
      const number =
        sceneShots.get(data.id)?.shot_no ??
        titleShotNumber(data.title) ??
        shotIndex;
      shotSlate = `S${String(number).padStart(2, "0")}`;
    }
    return {
      id: data.id,
      type: "paper",
      initialWidth: width,
      initialHeight: height,
      data: {
        ...data,
        projectId,
        unavailable,
        selectNode,
        openShot,
        nodeIndex,
        removeNode,
        shotSlate,
        cardImage:
          data.kind === "shot"
            ? linkedImages.get(data.id)
            : (imagePath(data, projectId) ?? videoCovers.get(data.id)),
      },
      ariaLabel: `${nodeLabel(data)}：${data.title}${data.version_no ? ` v${data.version_no}` : ""}`,
      position: positions[data.id] ?? { x: 0, y: 0 },
    };
  });
}

function readRemovedBatches(key: string): string[][] {
  try {
    const value: unknown = JSON.parse(window.localStorage.getItem(key) ?? "[]");
    if (!Array.isArray(value)) return [];
    const batches: string[][] = [];
    for (const item of value) {
      if (typeof item === "string") {
        batches.push([item]);
      } else if (Array.isArray(item)) {
        const ids = item.filter((id): id is string => typeof id === "string");
        if (ids.length) batches.push(ids);
      }
    }
    return batches;
  } catch {
    return [];
  }
}

export default function Canvas({
  graph,
  episodeId,
  projectId,
  onUnavailable,
  writable,
  onSelect,
  onOpenShot,
  onRemove,
  selectedId,
  focusId,
  inspectorOpen,
  inspectorRef,
}: {
  selectedId?: string;
  focusId?: string;
  inspectorOpen: boolean;
  inspectorRef: RefObject<HTMLDivElement | null>;
  graph: Graph;
  episodeId: string;
  projectId: string;
  onUnavailable: (cause: unknown) => void;
  writable: boolean;
  onSelect: (node: GraphNode) => void;
  onOpenShot: (node: GraphNode) => void;
  onRemove: (nodeIds: readonly string[]) => void;
}) {
  const { user } = useAuth();
  const canvasRef = useRef<HTMLDivElement>(null);
  const [inspectorInset, setInspectorInset] = useState(0);
  const fitPadding = useMemo<FitViewOptions["padding"]>(
    () =>
      inspectorInset
        ? { ...BOARD_FIT_PADDING, right: `${inspectorInset}px` }
        : BOARD_FIT_PADDING,
    [inspectorInset],
  );
  useEffect(() => {
    const canvas = canvasRef.current;
    const panel = inspectorOpen ? inspectorRef.current : null;
    if (!canvas || !panel) {
      setInspectorInset(0);
      return;
    }
    // Keep the board full-width; explicit Fit leaves room for its overlay.
    const measure = () => {
      const width = canvas.getBoundingClientRect().width;
      const inset = panel.getBoundingClientRect().width + 24;
      setInspectorInset(width - inset >= 240 ? inset : 0);
    };
    const observer = new ResizeObserver(measure);
    observer.observe(canvas);
    observer.observe(panel);
    measure();
    return () => observer.disconnect();
  }, [inspectorOpen, inspectorRef]);
  const storageKey = `verso-canvas-removed:${user.id}:${episodeId}`;
  // The workspace mounts the canvas after loading its graph on the client.
  const [removedBatches, setRemovedBatches] = useState<string[][]>(() =>
    readRemovedBatches(storageKey),
  );
  const [notice, setNotice] = useState("");
  const updateRemovedBatches = useCallback(
    (next: string[][]) => {
      setRemovedBatches(next);
      setNotice("");
      try {
        if (next.length)
          window.localStorage.setItem(storageKey, JSON.stringify(next));
        else window.localStorage.removeItem(storageKey);
      } catch {
        setNotice("无法保存隐藏记录，刷新后可能恢复原先的画布。");
      }
    },
    [storageKey],
  );
  const removeNode = useCallback(
    (node: GraphNode) => {
      const existing = new Set(removedBatches.flat());
      const cascade = collectCascadeRemoval(node.id, graph, existing);
      if (!cascade.length) return;
      updateRemovedBatches([...removedBatches, cascade]);
      onRemove(cascade);
    },
    [graph, onRemove, removedBatches, updateRemovedBatches],
  );
  const remove = writable ? removeNode : undefined;
  const [instance, setInstance] = useState<ReactFlowInstance<Paper> | null>(
    null,
  );
  const [dirty, setDirty] = useState(false);
  const [arranged, setArranged] = useState(false);
  const [positionedIds, setPositionedIds] = useState<ReadonlySet<string>>(
    new Set(),
  );
  const [saving, setSaving] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  const refitHistory = useRef(false);
  const removed = useMemo(() => {
    const candidates = new Set(graph.nodes.map((node) => node.id));
    const seed = removedBatches.flat().filter((id) => candidates.has(id));
    const expanded = new Set<string>();
    for (const id of seed) {
      for (const cascadeId of collectCascadeRemoval(id, graph, expanded)) {
        expanded.add(cascadeId);
      }
    }
    return expanded;
  }, [graph, removedBatches]);
  const historicalIds = useMemo(() => canvasHistoricalIds(graph), [graph]);
  const selectedHistoryId =
    selectedId && historicalIds.has(selectedId) ? selectedId : undefined;
  const visibleGraphNodes = useMemo(
    () =>
      graph.nodes.filter(
        (node) =>
          !removed.has(node.id) &&
          !isInternalAssetStub(node) &&
          (showHistory ||
            node.id === selectedHistoryId ||
            !historicalIds.has(node.id)),
      ),
    [graph.nodes, historicalIds, removed, selectedHistoryId, showHistory],
  );
  const playback = useCanvasAudio(projectId, visibleGraphNodes, onUnavailable);
  const computedPositions = useMemo(
    () => computeCanvasPositions(graph, visibleGraphNodes),
    [graph, visibleGraphNodes],
  );
  const graphNodes = useMemo(
    () =>
      buildNodes(
        graph,
        arranged
          ? computedPositions
          : { ...computedPositions, ...graph.layout.positions },
        projectId,
        onUnavailable,
        onSelect,
        onOpenShot,
        remove,
      ),
    [
      graph,
      computedPositions,
      arranged,
      projectId,
      onUnavailable,
      onSelect,
      onOpenShot,
      remove,
    ],
  );
  const [nodes, setNodes, onNodesChange] = useNodesState<Paper>(
    graphNodes.map((node) => ({ ...node, selected: node.id === selectedId })),
  );
  const visibleNodeIds = useMemo(
    () => new Set(visibleGraphNodes.map((node) => node.id)),
    [visibleGraphNodes],
  );
  const visibleNodes = useMemo(
    () => nodes.filter((node) => visibleNodeIds.has(node.id)),
    [nodes, visibleNodeIds],
  );
  const dragging = visibleNodes.some((node) => node.dragging);
  const visibleEdges = useMemo(
    () =>
      graph.edges
        .filter(
          (edge) =>
            visibleNodeIds.has(edge.source) && visibleNodeIds.has(edge.target),
        )
        .map((edge) => {
          const connected =
            selectedId === edge.source || selectedId === edge.target;
          return {
            ...edge,
            type: "smoothstep",
            pathOptions: { borderRadius: 20, offset: 16 },
            zIndex: 0,
            style: {
              stroke: connected ? "var(--ring)" : "oklch(0.68 0.012 105)",
              strokeWidth: connected ? 1.75 : 1.25,
              opacity: connected ? 0.9 : 0.06,
              strokeDasharray:
                edge.relation === "dependency" ? undefined : "4 4",
            },
          };
        }),
    [graph.edges, selectedId, visibleNodeIds],
  );
  const sectionFrames = useMemo(
    () => buildSectionFrames(visibleNodes),
    [visibleNodes],
  );
  const lastRemoved = removed.size > 0;
  const previousVisibleNodeIds = useRef<ReadonlySet<string>>(new Set());
  const revision = useRef(graph.layout.revision);
  const focused = useRef<string | undefined>(undefined);
  useEffect(() => {
    const syncRemoved = (event: StorageEvent) => {
      if (event.key === storageKey || event.key === null)
        setRemovedBatches(readRemovedBatches(storageKey));
    };
    window.addEventListener("storage", syncRemoved);
    return () => window.removeEventListener("storage", syncRemoved);
  }, [storageKey]);
  useEffect(() => {
    if (dragging) return;
    const previousVisibleIds = previousVisibleNodeIds.current;
    previousVisibleNodeIds.current = visibleNodeIds;
    setNodes((current) => {
      const existingNodes = new Map(current.map((node) => [node.id, node]));
      const pinnedIds = new Set<string>();
      const next = graphNodes.map((node) => {
        const existing = existingNodes.get(node.id);
        const pinned =
          positionedIds.has(node.id) ||
          (!arranged && Boolean(graph.layout.positions[node.id]));
        if (pinned) pinnedIds.add(node.id);
        return {
          ...existing,
          ...node,
          position: (pinned && existing?.position) || node.position,
          selected: node.id === selectedId,
        };
      });
      return separateMediaSections(
        fillMediaSections(next, visibleNodeIds, pinnedIds),
        visibleNodeIds,
        pinnedIds,
        current,
        previousVisibleIds,
      );
    });
    if (graph.layout.revision > revision.current)
      setNotice("布局已被其他成员更新；保存可能冲突，请先刷新页面。");
  }, [
    dragging,
    graph.layout,
    graphNodes,
    arranged,
    positionedIds,
    selectedId,
    setNodes,
    visibleNodeIds,
  ]);
  useEffect(() => {
    const targetId = focusId ?? selectedHistoryId;
    if (!targetId) focused.current = undefined;
    if (!instance || !targetId || focused.current === targetId) return;
    if (!visibleNodeIds.has(targetId)) return;
    focused.current = targetId;
    void instance.fitView({
      nodes: [{ id: targetId }],
      minZoom: 0.5,
      maxZoom: 1,
      duration: 0,
    });
  }, [instance, focusId, selectedHistoryId, visibleNodeIds]);
  useEffect(() => {
    if (!refitHistory.current || !instance) return;
    const frame = window.requestAnimationFrame(() => {
      refitHistory.current = false;
      void instance.fitView({
        padding: fitPadding,
        maxZoom: 1,
        duration: fitDuration(),
      });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [fitPadding, instance, showHistory]);
  async function save() {
    if (!instance || !writable) return;
    setSaving(true);
    setNotice("");
    try {
      const result = await api<Layout>(
        `/episodes/${episodeId}/canvas/layout`,
        json("PUT", {
          expected_revision: revision.current,
          positions: Object.fromEntries(
            nodes.map((node) => [node.id, node.position]),
          ),
          viewport: instance.getViewport(),
        }),
      );
      revision.current = result.revision;
      setPositionedIds(new Set(nodes.map((node) => node.id)));
      setDirty(false);
      setNotice("画布位置已保存");
    } catch (error) {
      setNotice(message(error));
    } finally {
      setSaving(false);
    }
  }
  return (
    <div
      ref={canvasRef}
      className="canvas-wrap relative min-w-0 overflow-hidden"
    >
      {(notice || lastRemoved) && (
        <div className="canvas-note pointer-events-none absolute top-3 left-3 z-10 flex max-w-[calc(100%-24px)] flex-wrap items-center gap-x-2 rounded-lg border bg-card/90 px-2.5 py-1 text-[11px] text-muted-foreground shadow-xs backdrop-blur-xs">
          <span role="status">
            {notice || `已在本机隐藏 ${removed.size} 个节点`}
          </span>
          {lastRemoved && (
            <Button
              variant="link"
              size="xs"
              className="pointer-events-auto px-1"
              onClick={() => updateRemovedBatches(removedBatches.slice(0, -1))}
            >
              撤销
            </Button>
          )}
          {removed.size > 1 && (
            <Button
              variant="link"
              size="xs"
              className="pointer-events-auto px-1"
              onClick={() => updateRemovedBatches([])}
            >
              恢复全部
            </Button>
          )}
        </div>
      )}
      <CanvasAudio.Provider value={playback}>
        <ReactFlow<Paper>
          nodes={visibleNodes}
          edges={visibleEdges}
          nodeTypes={nodeTypes}
          onNodeDoubleClick={(_, node) => {
            if (node.data.kind === "shot") onOpenShot(node.data);
          }}
          onNodesChange={(changes) => {
            const movedIds = changes.flatMap((change) =>
              change.type === "position" && change.position ? [change.id] : [],
            );
            if (movedIds.length) {
              setPositionedIds((current) =>
                movedIds.every((id) => current.has(id))
                  ? current
                  : new Set([...current, ...movedIds]),
              );
              setDirty(true);
            }
            onNodesChange(changes);
          }}
          onInit={setInstance}
          onNodeClick={(_, node) => onSelect(node.data)}
          onMoveEnd={(event) => {
            if (event) setDirty(true);
          }}
          nodesDraggable={writable && !saving}
          nodesConnectable={false}
          onlyRenderVisibleElements
          edgesReconnectable={false}
          deleteKeyCode={null}
          defaultViewport={graph.layout.viewport}
          minZoom={0.1}
          maxZoom={3}
          fitView={graph.layout.revision === 0}
          fitViewOptions={{
            padding: BOARD_FIT_PADDING,
            includeHiddenNodes: true,
            minZoom: 0.1,
            maxZoom: 1,
          }}
          ariaLabelConfig={{
            "controls.zoomIn.ariaLabel": "放大画布",
            "controls.zoomOut.ariaLabel": "缩小画布",
            "controls.fitView.ariaLabel": "适应画布",
            "controls.interactive.ariaLabel": "切换交互",
          }}
        >
          <Background
            variant={BackgroundVariant.Lines}
            gap={20}
            lineWidth={0.75}
            color="oklch(0.915 0.008 98)"
          />
          <ViewportPortal>
            {sectionFrames.map((frame) => (
              <div
                key={frame.key}
                data-section={frame.key}
                aria-hidden="true"
                className="canvas-section-frame pointer-events-none absolute"
                style={{
                  transform: `translate(${frame.x}px, ${frame.y}px)`,
                  width: frame.width,
                  height: frame.height,
                }}
              >
                <div className="canvas-section-head">
                  <span className="canvas-section-index">{frame.index}</span>
                  <span className="canvas-section-title">
                    {SECTION_LABELS[frame.key]}
                  </span>
                  <span className="canvas-section-count">{frame.count}</span>
                </div>
              </div>
            ))}
            <SectionFlow frames={sectionFrames} />
          </ViewportPortal>
          <Controls
            showInteractive={false}
            onZoomIn={() => setDirty(true)}
            onZoomOut={() => setDirty(true)}
            onFitView={() => setDirty(true)}
            fitViewOptions={{
              padding: fitPadding,
              includeHiddenNodes: true,
              minZoom: 0.1,
              maxZoom: 1,
            }}
          />
        </ReactFlow>
      </CanvasAudio.Provider>
      {(writable || historicalIds.size > 0) && (
        <div
          className="absolute bottom-3 z-10 flex flex-wrap items-center justify-end gap-1.5"
          style={{
            right: inspectorInset || 12,
            left: 48,
            pointerEvents: "none",
          }}
        >
          {historicalIds.size > 0 && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="pointer-events-auto rounded-lg bg-card/95 shadow-sm backdrop-blur-xs aria-pressed:bg-accent"
              aria-pressed={showHistory}
              onClick={() => {
                refitHistory.current = revision.current === 0 && !dirty;
                setShowHistory((value) => !value);
              }}
            >
              <History className="size-3.5" aria-hidden="true" />
              {showHistory
                ? "仅看当前版本"
                : `显示历史版本 (${historicalIds.size})`}
            </Button>
          )}
          {writable && (
            <>
              <Button
                variant="outline"
                size="sm"
                className="pointer-events-auto rounded-lg bg-card/95 shadow-sm backdrop-blur-xs"
                disabled={saving}
                onClick={() => {
                  setNodes((current) =>
                    current.map((node) => ({
                      ...node,
                      position: computedPositions[node.id] ?? node.position,
                    })),
                  );
                  setArranged(true);
                  setPositionedIds(new Set());
                  setDirty(true);
                  setNotice("已重新整理画布");
                  if (instance) {
                    window.requestAnimationFrame(() => {
                      void instance.fitView({
                        padding: fitPadding,
                        includeHiddenNodes: true,
                        minZoom: 0.1,
                        maxZoom: 1,
                        duration: fitDuration(),
                      });
                    });
                  }
                }}
              >
                <LayoutGrid className="size-3.5" aria-hidden="true" />
                整理画布
              </Button>
              <Button
                variant="outline"
                size="sm"
                className="save-layout pointer-events-auto rounded-lg bg-card/95 shadow-sm backdrop-blur-xs"
                onClick={save}
                disabled={!dirty || saving}
              >
                {saving ? "保存中…" : dirty ? "保存画布位置" : "位置已保存"}
              </Button>
            </>
          )}
        </div>
      )}
    </div>
  );
}
