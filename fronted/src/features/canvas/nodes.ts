import type { Graph, GraphNode } from "@/types/api";
import { isResourceId } from "@/lib/routes";

export const assetTypeNames: Record<string, string> = {
  CHARACTER: "角色",
  SCENE: "场景",
  PROP: "道具",
  STYLE: "风格",
  IMAGE: "候选图",
  SHOT_IMAGE: "镜头候选图",
  VIDEO: "镜头视频候选",
  SHOT_PREVIEW: "预览成片",
  SCRIPT: "剧本",
  STORYBOARD: "分镜",
  AUDIO: "配音",
  MUSIC: "音乐与音效",
  SUBTITLE: "字幕",
  TIMELINE: "时间轴",
  RENDER: "成片",
};
export function nodeGroup(node: GraphNode) {
  if (node.kind === "asset") return "assets";
  if (node.preview_kind === "TIMELINE" || node.asset_type === "TIMELINE")
    return "timelines";
  if (
    node.preview_kind === "DELIVERY" ||
    ["RENDER", "SHOT_PREVIEW"].includes(node.asset_type ?? "")
  )
    return "deliveries";
  if (node.preview_kind === "VIDEO" || node.asset_type === "VIDEO")
    return "videos";
  if (
    node.preview_kind === "AUDIO" ||
    ["AUDIO", "MUSIC"].includes(node.asset_type ?? "")
  )
    return "audio";
  if (
    node.preview_kind === "IMAGE" ||
    ["IMAGE", "SHOT_IMAGE"].includes(node.asset_type ?? "")
  )
    return "images";
  if (node.kind === "asset_version") return "assets";
  return "text";
}

const version = (node: GraphNode) => node.version_no ?? 0;
const versionedMedia = new Set([
  "images",
  "videos",
  "audio",
  "timelines",
  "deliveries",
]);

function markOlderMediaVersions(nodes: GraphNode[], historical: Set<string>) {
  const primaryByAsset = new Map<string, GraphNode>();
  for (const node of nodes) {
    // A character can designate a specific image independently of the source asset's latest version.
    if (
      !node.asset_id ||
      historical.has(node.id) ||
      (node.portrait_name && !node.current)
    )
      continue;
    const primary = primaryByAsset.get(node.asset_id);
    const rank =
      primary &&
      (Number(!!node.current) - Number(!!primary.current) ||
        version(node) - version(primary));
    if (!primary || (rank && rank > 0)) {
      if (primary) historical.add(primary.id);
      primaryByAsset.set(node.asset_id, node);
    } else {
      historical.add(node.id);
    }
  }
}

export function canvasHistoricalIds(graph: Graph): ReadonlySet<string> {
  const historical = new Set<string>();
  const nodeById = new Map(graph.nodes.map((node) => [node.id, node]));
  let activeBoard: GraphNode | undefined;
  let activeScript: GraphNode | undefined;
  for (const kind of ["script", "storyboard"]) {
    const versions = graph.nodes.filter((node) => node.kind === kind);
    versions.sort(
      (a, b) =>
        Number(b.status === "APPROVED") - Number(a.status === "APPROVED") ||
        version(b) - version(a),
    );
    if (kind === "storyboard") activeBoard = versions[0];
    else activeScript = versions[0];
    for (const node of versions.slice(1)) historical.add(node.id);
  }

  const boardsByShot = new Map<string, Set<string>>();
  const activeScripts = new Set<string>();
  const activeBoardTimelines = new Set<string>();
  const assetOrder = new Map<string, number>();
  for (const [index, node] of graph.nodes.entries()) {
    if (node.kind === "asset" && node.asset_id)
      assetOrder.set(node.asset_id, index);
    if (node.kind === "asset_version" && node.stale) historical.add(node.id);
  }
  for (const { source, target } of graph.edges) {
    const from = nodeById.get(source);
    const to = nodeById.get(target);
    if (!from || !to) continue;
    if (from.kind === "storyboard" && to.kind === "shot") {
      const boards = boardsByShot.get(target) ?? new Set<string>();
      boards.add(source);
      boardsByShot.set(target, boards);
      if (historical.has(source)) historical.add(target);
    }
    if (from.kind === "script" && target === activeBoard?.id)
      activeScripts.add(source);
    if (source === activeBoard?.id && nodeGroup(to) === "timelines")
      activeBoardTimelines.add(target);
  }

  const mediaNodes = graph.nodes.filter(
    (node) =>
      node.kind === "asset_version" && versionedMedia.has(nodeGroup(node)),
  );
  const audioNodes = mediaNodes.filter((node) => nodeGroup(node) === "audio");
  markOlderMediaVersions(
    mediaNodes.filter((node) => nodeGroup(node) !== "audio"),
    historical,
  );
  const audioIds = new Set(audioNodes.map((node) => node.id));
  const boardsByAudio = new Map<string, Set<string>>();
  const activeScriptAudio = new Set<string>();
  const activeAudio = new Set<string>();
  if (!activeScripts.size && activeScript) activeScripts.add(activeScript.id);
  for (const { source, target } of graph.edges) {
    if (
      audioIds.has(source) &&
      activeBoardTimelines.has(target) &&
      !historical.has(target)
    ) {
      activeAudio.add(source);
    }
    if (!audioIds.has(target)) continue;
    if (activeScripts.has(source)) activeScriptAudio.add(target);
    const boards = boardsByAudio.get(target) ?? new Set<string>();
    if (nodeById.get(source)?.kind === "storyboard") boards.add(source);
    for (const board of boardsByShot.get(source) ?? []) boards.add(board);
    if (boards.size) boardsByAudio.set(target, boards);
  }
  for (const [id, boards] of boardsByAudio) {
    if (activeBoard && boards.has(activeBoard.id)) activeAudio.add(id);
    else if (!activeAudio.has(id)) historical.add(id);
  }
  markOlderMediaVersions(audioNodes, historical);

  const byTitle = new Map<string, GraphNode[]>();
  for (const node of audioNodes) {
    if (!node.asset_id || historical.has(node.id)) continue;
    const peers = byTitle.get(node.title) ?? [];
    peers.push(node);
    byTitle.set(node.title, peers);
  }
  const isPrimaryAudio = (node: GraphNode) =>
    node.current || activeAudio.has(node.id);
  const isNewerAudio = (candidate: GraphNode, node: GraphNode) => {
    const candidateOrder =
      candidate.asset_id && assetOrder.get(candidate.asset_id);
    const nodeOrder = node.asset_id && assetOrder.get(node.asset_id);
    // Version numbers are local to each asset. The graph orders asset stubs by creation.
    const chronology =
      typeof candidateOrder === "number" && typeof nodeOrder === "number"
        ? candidateOrder - nodeOrder
        : version(candidate) - version(node);
    const rank =
      Number(activeScriptAudio.has(candidate.id)) -
        Number(activeScriptAudio.has(node.id)) || chronology;
    return rank > 0;
  };
  for (const peers of byTitle.values()) {
    for (const node of peers) {
      if (isPrimaryAudio(node)) continue;
      if (
        peers.some(
          (peer) =>
            peer.asset_id !== node.asset_id &&
            (!peer.media_episode_id ||
              !node.media_episode_id ||
              peer.media_episode_id === node.media_episode_id) &&
            (isPrimaryAudio(peer) || isNewerAudio(peer, node)),
        )
      )
        historical.add(node.id);
    }
  }
  return historical;
}
export function nodeLabel(node: GraphNode) {
  if (node.kind === "asset")
    return `${assetTypeNames[node.asset_type ?? ""] ?? "项目"}资产`;
  if (node.kind === "asset_version")
    return assetTypeNames[node.asset_type ?? ""] ?? "精确资产版本";
  return (
    {
      episode: "故事起点",
      script: "剧本",
      scene: "剧情场景",
      storyboard: "分镜",
      shot: "镜头",
    }[node.kind] ?? "内容版本"
  );
}
export function selectionLabel(node: GraphNode) {
  if (node.kind !== "asset_version" || !node.asset_id) return "";
  if (["TIMELINE", "RENDER", "SHOT_PREVIEW"].includes(node.asset_type ?? ""))
    return "不可变保存版本";
  return node.current
    ? "正式选用"
    : ["DRAFT", "READY_FOR_REVIEW"].includes(node.status)
      ? "候选版本"
      : "历史／未选用";
}
export function imagePath(node: GraphNode, projectId: string) {
  if (
    !node.preview_path ||
    !node.asset_id ||
    !node.resource_id ||
    ![projectId, node.asset_id, node.resource_id].every(isResourceId)
  )
    return null;
  const expected = `/projects/${projectId}/assets/${node.asset_id}/versions/${node.resource_id}/image`;
  return node.preview_path === expected ? expected : null;
}
