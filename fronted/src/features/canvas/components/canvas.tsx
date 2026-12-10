"use client";

import {
  Sprout,
  FileText,
  Clapperboard,
  Film,
  Image,
  Folder,
  MapPin,
  Volume2,
  Trash2,
  ArrowUpRight,
  LayoutGrid,
  Play,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { StatusBadge } from "@/components/ui-kit";
import { Button } from "@/components/ui/button";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type RefObject,
} from "react";
import {
  Background,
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
import { imagePath, nodeGroup, nodeLabel, selectionLabel } from "../nodes";
import SceneShots from "./scene-shots";

type Paper = Node<
  GraphNode & {
    projectId: string;
    unavailable: (cause: unknown) => void;
    selectNode: (node: GraphNode) => void;
    openShot: (node: GraphNode) => void;
    nodeIndex: ReadonlyMap<string, GraphNode>;
    removeNode?: (node: GraphNode) => void;
  } & Record<string, unknown>,
  "paper"
>;
const CREATIVE_ASSET_TYPES = new Set(["CHARACTER", "SCENE", "PROP", "STYLE"]);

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
  const path = imagePath(data, data.projectId);
  const group = data.kind === "asset_version" ? nodeGroup(data) : data.kind;
  const isAudio = data.preview_kind === "AUDIO";
  const selection = data.current ? selectionLabel(data) : "";
  const title = displayNodeTitle(data);
  const showStatus = !(data.kind === "asset" && data.status === "DRAFT");
  const Icon = isAudio
    ? Volume2
    : data.preview_kind === "DELIVERY"
      ? Film
      : data.preview_kind === "TIMELINE"
        ? Clapperboard
        : ({
            episode: Sprout,
            script: FileText,
            scene: MapPin,
            storyboard: Clapperboard,
            shot: Film,
            asset: Folder,
            asset_version: Image,
          }[data.kind] ?? FileText);
  const hasMedia = Boolean(path);
  return (
    <article
      data-group={group}
      data-has-media={hasMedia ? "true" : undefined}
      className={cn(
        "paper-node flex w-64 flex-col overflow-hidden rounded-xl border bg-card",
        data.kind,
        selected && "selected",
      )}
    >
      <Handle type="target" position={Position.Left} isConnectable={false} />
      {hasMedia ? (
        <div className="paper-hero relative">
          <VersionImage
            key={path!}
            path={path!}
            onUnavailable={data.unavailable}
            bleed
          />
          <div className="paper-hero-bar pointer-events-none absolute inset-x-2 top-2 flex items-center justify-between gap-1.5">
            <span className="paper-hero-pill inline-flex min-w-0 items-center gap-1.5 rounded-md px-2 py-0.5 text-[10.5px] font-medium">
              <Icon className="size-3 shrink-0" aria-hidden="true" />
              <span className="truncate">
                {nodeLabel(data)}
                {data.version_no ? ` · v${data.version_no}` : ""}
              </span>
            </span>
            <div className="pointer-events-auto flex shrink-0 items-center gap-0.5">
              {data.removeNode && (
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  className={cn(
                    "paper-hero-action nodrag nopan motion-reduce:transition-none",
                    !selected &&
                      "pointer-events-none opacity-0 group-hover/canvas-node:pointer-events-auto group-hover/canvas-node:opacity-100 group-focus-within/canvas-node:pointer-events-auto group-focus-within/canvas-node:opacity-100 [@media(hover:none)]:pointer-events-auto [@media(hover:none)]:opacity-100",
                  )}
                  aria-label={`从画布删除：${data.title}${data.version_no ? ` v${data.version_no}` : ""}`}
                  title="从画布删除"
                  onClick={(event) => {
                    event.stopPropagation();
                    data.removeNode?.(data);
                  }}
                  onDoubleClick={(event) => event.stopPropagation()}
                >
                  <Trash2 className="size-3" aria-hidden="true" />
                </Button>
              )}
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                className={cn(
                  "paper-hero-action nodrag nopan motion-reduce:transition-none",
                  !selected &&
                    "opacity-0 group-hover/canvas-node:opacity-100 group-focus-within/canvas-node:opacity-100 [@media(hover:none)]:opacity-100",
                )}
                aria-label={`查看${nodeLabel(data)}：${data.title}${data.version_no ? ` v${data.version_no}` : ""}`}
                title="查看内容与预览"
                onClick={(event) => {
                  event.stopPropagation();
                  data.selectNode(data);
                }}
              >
                <ArrowUpRight className="size-3.5" aria-hidden="true" />
              </Button>
            </div>
          </div>
        </div>
      ) : (
        <header className="paper-header flex items-center gap-2 px-3.5 pt-3 pb-0.5">
          <span className="paper-icon flex size-6 shrink-0 items-center justify-center rounded-md">
            <Icon className="size-3.5" aria-hidden="true" />
          </span>
          <span className="paper-kicker min-w-0 flex-1 truncate text-[11px] font-medium text-muted-foreground">
            {data.kind === "scene" ? `第 ${data.scene_no} 场` : nodeLabel(data)}
            {data.version_no ? ` · v${data.version_no}` : ""}
          </span>
          <div className="flex shrink-0 items-center gap-0.5">
            {data.removeNode && (
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                className={cn(
                  "nodrag nopan text-muted-foreground hover:bg-destructive/10 hover:text-destructive motion-reduce:transition-none",
                  !selected &&
                    "pointer-events-none opacity-0 group-hover/canvas-node:pointer-events-auto group-hover/canvas-node:opacity-100 group-focus-within/canvas-node:pointer-events-auto group-focus-within/canvas-node:opacity-100 [@media(hover:none)]:pointer-events-auto [@media(hover:none)]:opacity-100",
                )}
                aria-label={`从画布删除：${data.title}${data.version_no ? ` v${data.version_no}` : ""}`}
                title="从画布删除"
                onClick={(event) => {
                  event.stopPropagation();
                  data.removeNode?.(data);
                }}
                onDoubleClick={(event) => event.stopPropagation()}
              >
                <Trash2 className="size-3.5" aria-hidden="true" />
              </Button>
            )}
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              className={cn(
                "nodrag nopan text-muted-foreground hover:text-foreground motion-reduce:transition-none",
                !selected &&
                  "opacity-0 group-hover/canvas-node:opacity-100 group-focus-within/canvas-node:opacity-100 [@media(hover:none)]:opacity-100",
              )}
              aria-label={`查看${nodeLabel(data)}：${data.title}${data.version_no ? ` v${data.version_no}` : ""}`}
              title="查看内容与预览"
              onClick={(event) => {
                event.stopPropagation();
                data.selectNode(data);
              }}
            >
              <ArrowUpRight className="size-3.5" aria-hidden="true" />
            </Button>
          </div>
        </header>
      )}
      <div className="paper-body flex min-w-0 flex-col gap-2 px-3.5 py-2.5">
        <strong className="line-clamp-2 text-[13px] leading-snug font-semibold text-foreground">
          {title}
        </strong>
        {data.description && (
          <p className="line-clamp-3 text-[11.5px] leading-relaxed text-muted-foreground">
            {data.description}
          </p>
        )}
        {isAudio && (
          <div className="paper-audio-bar" aria-hidden="true">
            <span className="paper-audio-play">
              <Play className="size-2.5 fill-current" />
            </span>
            <div className="paper-waveform">
              <span style={{ height: "35%" }} />
              <span style={{ height: "72%" }} />
              <span style={{ height: "100%" }} />
              <span style={{ height: "48%" }} />
              <span style={{ height: "86%" }} />
              <span style={{ height: "42%" }} />
              <span style={{ height: "78%" }} />
              <span style={{ height: "32%" }} />
              <span style={{ height: "64%" }} />
              <span style={{ height: "46%" }} />
              <span style={{ height: "82%" }} />
              <span style={{ height: "36%" }} />
            </div>
            {data.duration_ms ? (
              <span className="paper-audio-time">
                {(data.duration_ms / 1000).toFixed(1)}s
              </span>
            ) : null}
          </div>
        )}
        {data.kind === "scene" && (
          <div
            className="nodrag nopan flex flex-col gap-2 pt-0.5"
            onClick={(event) => event.stopPropagation()}
          >
            <Button
              variant="outline"
              size="xs"
              aria-expanded={expanded}
              onClick={() => setExpanded((value) => !value)}
            >
              {expanded ? "收起镜头" : "展开镜头"} · {data.shots?.length ?? 0}
            </Button>
            {expanded && (
              <div className="nowheel max-h-72 overflow-y-auto">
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
        )}
      </div>
      {(showStatus ||
        (data.stale && data.status !== "STALE") ||
        selection ||
        data.duration_ms) && (
        <footer className="paper-footer flex flex-wrap items-center justify-between gap-1.5 px-3.5 pt-0 pb-3">
          <div className="flex flex-wrap items-center gap-1">
            {showStatus && <StatusBadge status={data.status} />}
            {data.stale && data.status !== "STALE" && (
              <StatusBadge status="STALE" />
            )}
          </div>
          {(selection || (!isAudio && data.duration_ms)) && (
            <small className="text-[11px] text-muted-foreground tabular-nums">
              {[
                selection,
                !isAudio && data.duration_ms
                  ? `${data.duration_ms / 1000} 秒`
                  : "",
              ]
                .filter(Boolean)
                .join(" · ")}
            </small>
          )}
        </footer>
      )}
      <Handle type="source" position={Position.Right} isConnectable={false} />
    </article>
  );
}
const nodeTypes = { paper: PaperNode };
type SectionKey = "spine" | "scene" | "shot" | "media" | "audio" | "assets";

const SECTION_META: Record<
  SectionKey,
  { index: string; label: string; tone: string }
> = {
  spine: { index: "01", label: "故事主轴", tone: "spine" },
  scene: { index: "02", label: "剧情场景", tone: "scene" },
  shot: { index: "03", label: "分镜镜头", tone: "shot" },
  media: { index: "04", label: "视觉画廊", tone: "media" },
  audio: { index: "05", label: "配音音频", tone: "audio" },
  assets: { index: "06", label: "项目资产", tone: "assets" },
};

function nodeSection(node: GraphNode): SectionKey {
  const group = node.kind === "asset_version" ? nodeGroup(node) : node.kind;
  if (node.kind === "scene") return "scene";
  if (
    group === "episode" ||
    group === "script" ||
    group === "storyboard" ||
    group === "timelines" ||
    group === "deliveries"
  ) {
    return "spine";
  }
  if (group === "shot") return "shot";
  if (group === "images" || group === "videos") return "media";
  if (group === "audio") return "audio";
  return "assets";
}

function computeWidescreenLayout(
  graphNodes: GraphNode[],
): Record<string, { x: number; y: number }> {
  const positions: Record<string, { x: number; y: number }> = {};
  const byBucket: Record<string, GraphNode[]> = {
    scene: [],
    episode: [],
    script: [],
    storyboard: [],
    timelines: [],
    deliveries: [],
    assets: [],
    shot: [],
    media: [],
    audio: [],
  };

  for (const node of graphNodes) {
    if (isInternalAssetStub(node)) continue;
    const group = node.kind === "asset_version" ? nodeGroup(node) : node.kind;
    if (node.kind === "scene") byBucket.scene.push(node);
    else if (group === "episode") byBucket.episode.push(node);
    else if (group === "script") byBucket.script.push(node);
    else if (group === "storyboard") byBucket.storyboard.push(node);
    else if (group === "timelines") byBucket.timelines.push(node);
    else if (group === "deliveries") byBucket.deliveries.push(node);
    else if (group === "asset" || group === "assets")
      byBucket.assets.push(node);
    else if (group === "shot") byBucket.shot.push(node);
    else if (group === "images" || group === "videos")
      byBucket.media.push(node);
    else if (group === "audio") byBucket.audio.push(node);
    else byBucket.assets.push(node);
  }

  // Sort real creative assets (character/scene/prop/style) before media container stubs
  const assetPriority = (node: GraphNode) =>
    ["CHARACTER", "SCENE", "PROP", "STYLE"].includes(node.asset_type ?? "")
      ? 0
      : 1;
  byBucket.assets.sort((a, b) => assetPriority(a) - assetPriority(b));

  // Row 1 (Left): Core narrative spine
  const spineKeys = [
    "episode",
    "script",
    "storyboard",
    "timelines",
    "deliveries",
  ] as const;
  let spineX = 0;
  let maxSpineRows = 1;
  for (const key of spineKeys) {
    const list = byBucket[key];
    if (!list.length) continue;
    maxSpineRows = Math.max(maxSpineRows, list.length);
    list.forEach((node, index) => {
      positions[node.id] = { x: spineX, y: index * 175 };
    });
    spineX += 296;
  }

  // Row 1 (Right): Scene overview cards aligned beside the spine on the same top row
  const sceneStartX = spineX > 0 ? spineX + 104 : 0;
  byBucket.scene.forEach((node, index) => {
    positions[node.id] = { x: sceneStartX + index * 296, y: 0 };
  });

  // Row 2: Balanced widescreen showcase — Shots (left, up to 6 cols) + Visual Gallery & Audio stacked (right)
  const mainTopY = Math.max(250, maxSpineRows * 175 + 96);
  const shotCols =
    byBucket.shot.length <= 3
      ? Math.max(1, byBucket.shot.length)
      : byBucket.shot.length <= 8
        ? 4
        : byBucket.shot.length <= 18
          ? 5
          : 6;
  const shotCellW = 282;
  const shotCellH = 212;
  byBucket.shot.forEach((node, index) => {
    const col = index % shotCols;
    const row = Math.floor(index / shotCols);
    positions[node.id] = {
      x: col * shotCellW,
      y: mainTopY + row * shotCellH,
    };
  });
  const shotRows = Math.ceil(byBucket.shot.length / shotCols);
  const shotWidth = byBucket.shot.length ? shotCols * shotCellW : 0;
  const shotBottomY = byBucket.shot.length
    ? mainTopY + shotRows * shotCellH
    : mainTopY;

  // Right column: Visual Gallery on top, Audio neatly tucked right underneath it
  const rightX = shotWidth > 0 ? shotWidth + 112 : 0;
  const mediaCols =
    byBucket.media.length <= 2
      ? Math.max(1, byBucket.media.length)
      : byBucket.media.length <= 6
        ? 3
        : 4;
  const mediaCellW = 282;
  const mediaCellH = 304;
  byBucket.media.forEach((node, index) => {
    const col = index % mediaCols;
    const row = Math.floor(index / mediaCols);
    positions[node.id] = {
      x: rightX + col * mediaCellW,
      y: mainTopY + row * mediaCellH,
    };
  });
  const mediaRows = Math.ceil(byBucket.media.length / mediaCols);
  const audioTopY = byBucket.media.length
    ? mainTopY + mediaRows * mediaCellH + 104
    : mainTopY;
  const audioCols =
    byBucket.audio.length <= 2 ? Math.max(1, byBucket.audio.length) : 3;
  byBucket.audio.forEach((node, index) => {
    const col = index % audioCols;
    const row = Math.floor(index / audioCols);
    positions[node.id] = {
      x: rightX + col * 282,
      y: audioTopY + row * 188,
    };
  });

  // Bottom-left compact horizontal shelf: Assets directly below Shots
  if (byBucket.assets.length) {
    const assetsTopY = shotBottomY + (byBucket.shot.length ? 104 : 0);
    const assetCols = Math.min(
      Math.max(shotCols, 4),
      Math.max(1, byBucket.assets.length),
    );
    const assetCellH = byBucket.assets.some((n) => Boolean(n.preview_path))
      ? 290
      : 148;
    byBucket.assets.forEach((node, index) => {
      const col = index % assetCols;
      const row = Math.floor(index / assetCols);
      positions[node.id] = {
        x: col * 282,
        y: assetsTopY + row * assetCellH,
      };
    });
  }

  return positions;
}

function buildNodes(
  graph: Graph,
  projectId: string,
  unavailable: (cause: unknown) => void,
  selectNode: (node: GraphNode) => void,
  openShot: (node: GraphNode) => void,
  removeNode?: (node: GraphNode) => void,
  ignoreSavedPositions = false,
): Paper[] {
  const nodeIndex = new Map(graph.nodes.map((node) => [node.id, node]));
  const computed = computeWidescreenLayout(graph.nodes);
  return graph.nodes.map((data) => ({
    id: data.id,
    type: "paper",
    className: "group/canvas-node",
    data: {
      ...data,
      projectId,
      unavailable,
      selectNode,
      openShot,
      nodeIndex,
      removeNode,
    },
    ariaLabel: `${nodeLabel(data)}：${data.title}${data.version_no ? ` v${data.version_no}` : ""}`,
    position:
      (!ignoreSavedPositions && graph.layout.positions[data.id]) ||
      computed[data.id] || { x: 0, y: 0 },
  }));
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
  onRemove: (node: GraphNode) => void;
}) {
  const { user } = useAuth();
  const canvasRef = useRef<HTMLDivElement>(null);
  const [fitPadding, setFitPadding] = useState<FitViewOptions["padding"]>(0.18);
  useEffect(() => {
    const canvas = canvasRef.current;
    const panel = inspectorOpen ? inspectorRef.current : null;
    if (!canvas || !panel) {
      setFitPadding(0.18);
      return;
    }
    // Keep the board full-width; explicit Fit leaves room for its overlay.
    const measure = () => {
      const width = canvas.getBoundingClientRect().width;
      const inset = panel.getBoundingClientRect().width + 24;
      setFitPadding(
        width - inset >= 240
          ? { top: "36px", right: `${inset}px`, bottom: "24px", left: "24px" }
          : 0.18,
      );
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
        setNotice("无法保存删除记录，刷新后可能恢复原先的画布。");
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
      onRemove(node);
      if (selectedId && selectedId !== node.id && cascade.includes(selectedId)) {
        const selectedNode = graph.nodes.find((item) => item.id === selectedId);
        if (selectedNode) onRemove(selectedNode);
      }
    },
    [graph, onRemove, removedBatches, selectedId, updateRemovedBatches],
  );
  const remove = writable ? removeNode : undefined;
  const [nodes, setNodes, onNodesChange] = useNodesState<Paper>(
    buildNodes(
      graph,
      projectId,
      onUnavailable,
      onSelect,
      onOpenShot,
      remove,
    ).map((node) => ({
      ...node,
      selected: node.id === selectedId,
    })),
  );
  const [instance, setInstance] = useState<ReactFlowInstance<Paper> | null>(
    null,
  );
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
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
  const visibleNodes = useMemo(
    () =>
      nodes.filter(
        (node) => !removed.has(node.id) && !isInternalAssetStub(node.data),
      ),
    [nodes, removed],
  );
  const visibleNodeIds = useMemo(
    () => new Set(visibleNodes.map((node) => node.id)),
    [visibleNodes],
  );
  const visibleEdges = useMemo(() => {
    const positionById = new Map(
      visibleNodes.map((node) => [node.id, node.position]),
    );
    return graph.edges
      .filter(
        (edge) =>
          visibleNodeIds.has(edge.source) && visibleNodeIds.has(edge.target),
      )
      .map((edge) => {
        const connected =
          Boolean(selectedId) &&
          (edge.source === selectedId || edge.target === selectedId);
        const dimmed = Boolean(selectedId) && !connected;
        const sourcePos = positionById.get(edge.source);
        const targetPos = positionById.get(edge.target);
        const longSpan =
          Boolean(sourcePos && targetPos) &&
          Math.abs(targetPos!.x - sourcePos!.x) > 420;
        return {
          ...edge,
          type: "smoothstep",
          pathOptions: { borderRadius: 20, offset: 28 },
          zIndex: 0,
          style: {
            stroke: connected
              ? "var(--ring)"
              : edge.relation === "dependency"
                ? "oklch(0.70 0.014 102)"
                : "oklch(0.77 0.011 102)",
            strokeWidth: connected ? 1.85 : 1.25,
            opacity: dimmed
              ? 0.14
              : connected
                ? 0.9
                : longSpan
                  ? 0.16
                  : edge.relation === "dependency"
                    ? 0.52
                    : 0.32,
            strokeDasharray:
              edge.relation === "dependency" ? undefined : "4 4",
          },
        };
      });
  }, [graph.edges, selectedId, visibleNodeIds, visibleNodes]);
  const sectionFrames = useMemo(() => {
    const grouped = new Map<SectionKey, Paper[]>();
    for (const node of visibleNodes) {
      const key = nodeSection(node.data);
      const list = grouped.get(key) ?? [];
      list.push(node);
      grouped.set(key, list);
    }
    const frames: Array<{
      key: SectionKey;
      index: string;
      label: string;
      tone: string;
      count: number;
      x: number;
      y: number;
      width: number;
      height: number;
    }> = [];
    for (const [key, list] of grouped) {
      if (!list.length) continue;
      let minX = Infinity;
      let minY = Infinity;
      let maxX = -Infinity;
      let maxY = -Infinity;
      for (const node of list) {
        const w = node.measured?.width ?? 256;
        const h =
          node.measured?.height ??
          (key === "media" ? 276 : key === "shot" ? 186 : 124);
        minX = Math.min(minX, node.position.x);
        minY = Math.min(minY, node.position.y);
        maxX = Math.max(maxX, node.position.x + w);
        maxY = Math.max(maxY, node.position.y + h);
      }
      const padX = 24;
      const padTop = 52;
      const padBottom = 24;
      const meta = SECTION_META[key];
      frames.push({
        key,
        ...meta,
        count: list.length,
        x: minX - padX,
        y: minY - padTop,
        width: maxX - minX + padX * 2,
        height: maxY - minY + padTop + padBottom,
      });
    }
    return frames;
  }, [visibleNodes]);
  const lastRemoved = removed.size > 0;
  // Anchor dense, unsaved graphs on the selection at a readable scale.
  // Nearby cards remain in view; the fit control offers the complete graph.
  const initialFitNodes = useMemo(() => {
    if (visibleNodes.length <= 16) return undefined;
    const anchor =
      visibleNodes.find((node) => node.id === selectedId) ??
      visibleNodes.find((node) => node.data.kind === "episode") ??
      visibleNodes[0];
    return anchor ? [{ id: anchor.id }] : undefined;
  }, [visibleNodes, selectedId]);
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
    setNodes((current) =>
      buildNodes(
        graph,
        projectId,
        onUnavailable,
        onSelect,
        onOpenShot,
        remove,
      ).map((node) => {
        const prior = current.find((item) => item.id === node.id);
        return {
          ...node,
          position: prior?.position ?? node.position,
          selected: node.id === selectedId,
        };
      }),
    );
    if (graph.layout.revision > revision.current)
      setNotice("布局已被其他成员更新；保存可能冲突，请先刷新页面。");
  }, [
    graph,
    selectedId,
    setNodes,
    projectId,
    onUnavailable,
    onSelect,
    onOpenShot,
    remove,
  ]);
  useEffect(() => {
    if (!instance || !focusId || focused.current === focusId) return;
    const target = visibleNodes.find((node) => node.id === focusId);
    if (!target?.measured?.width || !target.measured.height) return;
    focused.current = focusId;
    void instance.fitView({
      nodes: [{ id: focusId }],
      minZoom: 0.5,
      maxZoom: 1,
      duration: 0,
    });
  }, [instance, focusId, visibleNodes]);
  async function save() {
    if (!instance) return;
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
            {notice || `已从画布删除 ${removed.size} 个节点`}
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
      <ReactFlow<Paper>
        nodes={visibleNodes}
        edges={visibleEdges}
        nodeTypes={nodeTypes}
        onNodeDoubleClick={(_, node) => {
          if (node.data.kind === "shot") onOpenShot(node.data);
        }}
        onNodesChange={onNodesChange}
        onInit={setInstance}
        onNodeClick={(_, node) => onSelect(node.data)}
        onNodeDragStop={() => setDirty(true)}
        onMoveEnd={() => setDirty(true)}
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
          nodes: initialFitNodes,
          padding: 0.18,
          minZoom: 0.55,
          maxZoom: 1,
        }}
        ariaLabelConfig={{
          "controls.zoomIn.ariaLabel": "放大画布",
          "controls.zoomOut.ariaLabel": "缩小画布",
          "controls.fitView.ariaLabel": "适应画布",
          "controls.interactive.ariaLabel": "切换交互",
        }}
      >
        <Background color="oklch(0.84 0.012 98)" gap={24} size={1.2} />
        <ViewportPortal>
          {sectionFrames.map((frame) => (
            <div
              key={frame.key}
              data-section={frame.tone}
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
                <span className="canvas-section-title">{frame.label}</span>
                <span className="canvas-section-count">{frame.count}</span>
              </div>
            </div>
          ))}
        </ViewportPortal>
        <Controls
          showInteractive={false}
          fitViewOptions={{ padding: fitPadding, minZoom: 0.1, maxZoom: 1 }}
        />
      </ReactFlow>
      {writable && (
        <div className="absolute right-3 bottom-3 z-10 flex items-center gap-1.5">
          <Button
            variant="outline"
            size="sm"
            className="rounded-lg bg-card/95 shadow-sm backdrop-blur-xs"
            disabled={saving}
            onClick={() => {
              const computed = computeWidescreenLayout(
                graph.nodes.filter(
                  (node) => !removed.has(node.id) && !isInternalAssetStub(node),
                ),
              );
              setNodes((current) =>
                current.map((node) => ({
                  ...node,
                  position: computed[node.id] ?? node.position,
                })),
              );
              setDirty(true);
              setNotice("已重新整理画布");
              if (instance) {
                window.requestAnimationFrame(() => {
                  void instance.fitView({
                    padding: fitPadding,
                    minZoom: 0.15,
                    maxZoom: 1,
                    duration: 240,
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
            className="save-layout rounded-lg bg-card/95 shadow-sm backdrop-blur-xs"
            onClick={save}
            disabled={!dirty || saving}
          >
            {saving ? "保存中…" : dirty ? "保存画布位置" : "位置已保存"}
          </Button>
        </div>
      )}
    </div>
  );
}
