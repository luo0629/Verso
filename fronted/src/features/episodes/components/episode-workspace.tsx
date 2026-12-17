"use client";

import {
  ArchiveX,
  ChevronDown,
  Maximize2,
  Minimize2,
  Film,
  PenLine,
  PanelRightOpen,
  Trash2,
  X,
} from "lucide-react";
import { cn } from "@/lib/utils";
import useEpisodeNavigation from "@/features/episodes/hooks/use-episode-navigation";
import { isResourceId, type EpisodeView } from "@/lib/routes";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Notice, EmptyState } from "@/components/ui-kit";
import { Button } from "@/components/ui/button";

import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, api, message } from "@/lib/api/client";
import ClearAssets, {
  clearAssetsSummary,
  type ClearAssetsHandle,
} from "@/features/assets/components/clear-assets";
import {
  MediaTrash,
  type MediaTrashHandle,
} from "@/features/assets/components/media-trash";
import CanvasNodeList from "@/features/canvas/components/canvas-node-list";
import SceneShots from "@/features/canvas/components/scene-shots";
import type {
  ContentVersion,
  Episode,
  Graph,
  GraphNode,
  Run,
} from "@/types/api";
import { statusText } from "@/lib/status";
import { lazy, Suspense } from "react";
import { LoadingState } from "@/components/ui-kit";
const Canvas = lazy(() => import("@/features/canvas/components/canvas"));
import Inspector from "@/features/editor/components/inspector";
import { ShortDramaProgress } from "@/features/editor/components/short-drama-start";
import AssetLibrary from "@/features/editor/components/asset-library";
import ShotViewer from "@/features/editor/components/shot-viewer";

import Tasks, { useTaskHistory } from "@/features/tasks/components/tasks";
import RenderWorkspace from "@/features/rendering/components/render-workspace";
import AudioWorkspace from "@/features/audio/components/audio-workspace";
import ProductionStageNavigation from "./production-stage-navigation";
import StorySources from "@/features/story/components/story-sources";
import StoryAnalysis from "@/features/story/components/story-analysis";
import StoryOutline from "@/features/story/components/story-outline";

import { useProjectEvents } from "@/features/projects/project-events";
import usePagedList from "@/hooks/use-paged-list";
import ListPagination from "@/components/shared/list-pagination";
import type {
  VersionCreated,
  VersionKind,
} from "@/features/editor/components/version-editor";

const primaryViews = [
  ["canvas", "创作画布"],
  ["list", "版本列表"],
  ["tasks", "任务与审核"],
  ["render", "成片导出"],
] as const satisfies readonly (readonly [EpisodeView, string])[];

const secondaryViews = [
  ["sources", "故事来源"],
  ["analysis", "故事提炼"],
  ["outline", "分集大纲"],
  ["library", "素材库"],
  ["audio", "配音与试听"],
] as const satisfies readonly (readonly [EpisodeView, string])[];

type EpisodeData = { graph: Graph };
const workspaceResources = [
  "canvas",
  "scripts",
  "storyboards",
  "runs",
] as const;
type WorkspaceResource = (typeof workspaceResources)[number];
const contentResources = ["canvas", "scripts", "storyboards"] as const;
const resourceLabels: Record<WorkspaceResource, string> = {
  canvas: "画布",
  scripts: "剧本版本",
  storyboards: "分镜版本",
  runs: "创作任务",
};
type ResourceRead = {
  active?: Promise<void>;
  pending?: Promise<void>;
  foregroundPending?: boolean;
  retry?: number;
  notice?: number;
  failures: number;
};

function resourcesForView(
  view: EpisodeView,
  shotOpen: boolean,
): readonly WorkspaceResource[] {
  if (shotOpen || ["canvas", "list", "create", "library"].includes(view))
    return workspaceResources;
  if (view === "audio") return ["scripts", "runs"];
  if (view === "render") return ["storyboards", "runs"];
  return ["runs"];
}

function contentVersionChanged(run: Run, previous: Run | undefined) {
  if (run.status === previous?.status) return null;
  const hasVersion = [run.status, previous?.status].some(
    (status) =>
      status === "SUCCEEDED" ||
      status === "WAITING_REVIEW" ||
      status === "REJECTED",
  );
  if (!hasVersion) return null;
  if (run.workflow_type === "storyboard") return "storyboards";
  if (
    [
      "script",
      "script_draft",
      "script_rewrite",
      "script_rewrite_draft",
    ].includes(run.workflow_type)
  )
    return "scripts";
  return null;
}

export default function EpisodeWorkspace({
  episode,
  owner,
  writable,
}: {
  episode: Episode;
  owner: boolean;
  writable: boolean;
}) {
  const [data, setData] = useState<EpisodeData | null>(null);
  const prefix = `/episodes/${episode.id}`;
  const scripts = usePagedList<ContentVersion>(prefix + "/scripts");
  const boards = usePagedList<ContentVersion>(prefix + "/storyboards");
  const runs = usePagedList<Run>(prefix + "/runs");
  const { reload: loadScripts, ensure: ensureScript } = scripts;
  const { reload: loadBoards, ensure: ensureBoard } = boards;
  const { reload: loadRuns } = runs;
  const { view, selectedId, setView, setSelectedId, navigate } =
    useEpisodeNavigation();
  const activeTool = secondaryViews.find(([key]) => key === view);
  const [saved, setSaved] = useState<{
    version: ContentVersion;
    kind: VersionKind;
  } | null>(null);
  const [savedRefreshError, setSavedRefreshError] = useState("");
  const [showSavedNotice, setShowSavedNotice] = useState(false);
  const [focused, setFocused] = useState(false);
  const [shotId, setShotId] = useState("");
  const [sceneFocus, setSceneFocus] = useState<{
    scriptId: string;
    sceneId: string;
  } | null>(null);
  const inspectorRef = useRef<HTMLDivElement>(null);
  const openShot = useCallback((node: GraphNode) => setShotId(node.id), []);
  const [draftId, setDraftId] = useState<string>();
  useEffect(() => {
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) setFocused(false);
    };
    window.addEventListener("keydown", escape);
    return () => window.removeEventListener("keydown", escape);
  }, []);
  const [inspectorOpen, setInspectorOpen] = useState(!!selectedId);
  const [error, setError] = useState("");
  const clearAssetsRef = useRef<ClearAssetsHandle>(null);
  const mediaTrashRef = useRef<MediaTrashHandle>(null);
  const [toolNotice, setToolNotice] = useState("");
  useEffect(() => {
    setToolNotice("");
  }, [episode.id, episode.project_id]);
  const [loadError, setLoadError] = useState("");
  const [stale, setStale] = useState<
    Partial<Record<WorkspaceResource, boolean>>
  >({});
  const [refreshRevision, setRefreshRevision] = useState(0);
  const [denied, setDenied] = useState("");
  const [busy, setBusy] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const mounted = useRef(true);
  const blocked = useRef(false);
  const opened = useRef(false);
  const graph = useRef<Graph | null>(null);
  const graphRequest = useRef<AbortController | null>(null);
  const reads = useRef(new Map<WorkspaceResource, ResourceRead>());
  const dirty = useRef(new Set<WorkspaceResource>());
  const visibleResources = resourcesForView(view, !!shotId);
  const latestVisibleResources = useRef(visibleResources);
  latestVisibleResources.current = visibleResources;
  const lastRuns = useRef(new Map<string, Run>());

  const clearReads = useCallback(() => {
    graphRequest.current?.abort();
    for (const read of reads.current.values()) {
      window.clearTimeout(read.retry);
      window.clearTimeout(read.notice);
    }
    reads.current = new Map();
    dirty.current.clear();
  }, []);
  const onUnavailable = useCallback(
    (cause: unknown) => {
      if (
        mounted.current &&
        cause instanceof ApiError &&
        [401, 403, 404].includes(cause.status)
      ) {
        blocked.current = true;
        opened.current = false;
        graph.current = null;
        clearReads();
        setData(null);
        setStale({});
        setDenied(message(cause));
      }
    },
    [clearReads],
  );
  const readResource = useCallback(
    function readResource(
      resource: WorkspaceResource,
      source: "event" | "poll" | "foreground" = "event",
      followActive = source !== "poll",
    ): Promise<void> {
      const background = source !== "foreground";
      if (!mounted.current || blocked.current) return Promise.resolve();
      if (
        background &&
        (document.hidden || !latestVisibleResources.current.includes(resource))
      ) {
        dirty.current.add(resource);
        return Promise.resolve();
      }
      const read = reads.current.get(resource) ?? { failures: 0 };
      reads.current.set(resource, read);
      const current = () =>
        mounted.current && reads.current.get(resource) === read;
      if (read.active) {
        if (!followActive) return read.active;
        read.foregroundPending ||= !background;
        read.pending ??= read.active
          .catch(() => {})
          .then(() => {
            if (!current()) return;
            const foreground = read.foregroundPending;
            read.pending = undefined;
            read.foregroundPending = false;
            return readResource(resource, foreground ? "foreground" : "event");
          });
        return read.pending;
      }
      if (background && read.retry !== undefined) return Promise.resolve();
      window.clearTimeout(read.retry);
      read.retry = undefined;
      dirty.current.delete(resource);
      const work = (async () => {
        try {
          if (resource === "canvas") {
            const controller = new AbortController();
            graphRequest.current = controller;
            const next = await api<Graph>(prefix + "/canvas", {
              signal: controller.signal,
            });
            if (!current()) return;
            graph.current = next;
            if (opened.current) setData({ graph: next });
          } else if (resource === "runs") {
            const rows = await loadRuns({ background });
            if (!current()) return;
            const previous = lastRuns.current;
            lastRuns.current = new Map(rows.map((run) => [run.id, run]));
            if (source === "poll") {
              const changed = new Set<WorkspaceResource>();
              for (const run of rows) {
                const content = contentVersionChanged(
                  run,
                  previous.get(run.id),
                );
                if (content) {
                  changed.add(content);
                  changed.add("canvas");
                }
              }
              for (const content of changed)
                void readResource(content).catch(() => {});
            }
          } else {
            await (resource === "scripts" ? loadScripts : loadBoards)({
              background,
            });
          }
          if (!current()) return;
          window.clearTimeout(read.notice);
          read.notice = undefined;
          if (read.failures)
            setStale((state) => ({ ...state, [resource]: false }));
          read.failures = 0;
        } catch (cause) {
          if (!current()) return;
          onUnavailable(cause);
          if ((background || read.failures) && current() && opened.current) {
            read.notice ??= window.setTimeout(() => {
              if (current())
                setStale((state) => ({ ...state, [resource]: true }));
            }, 15000);
            read.retry = window.setTimeout(
              () => {
                read.retry = undefined;
                if (current())
                  void readResource(
                    resource,
                    source === "poll" ? "poll" : "event",
                    false,
                  ).catch(() => {});
              },
              Math.min(30000, 3000 * 2 ** Math.min(read.failures++, 4)),
            );
          }
          throw cause;
        } finally {
          read.active = undefined;
        }
      })();
      read.active = work;
      return work;
    },
    [prefix, loadScripts, loadBoards, loadRuns, onUnavailable],
  );
  const reload = useCallback(
    async (refreshStages = true) => {
      const scope = reads.current;
      await Promise.all(
        workspaceResources.map((resource) =>
          readResource(resource, "foreground"),
        ),
      );
      if (
        mounted.current &&
        scope === reads.current &&
        !blocked.current &&
        graph.current
      ) {
        opened.current = true;
        setData({ graph: graph.current });
        setLoadError("");
        if (refreshStages) setRefreshRevision((revision) => revision + 1);
      }
    },
    [readResource],
  );

  const flushReads = useCallback(() => {
    if (!opened.current || document.hidden) return;
    for (const resource of latestVisibleResources.current) {
      if (dirty.current.delete(resource))
        void readResource(resource).catch(() => {});
    }
  }, [readResource]);
  const taskHistory = useTaskHistory({
    projectId: episode.project_id,
    episodeId: episode.id,
    reload,
  });
  useEffect(() => {
    mounted.current = true;
    void reload(false).catch((error) => {
      if (mounted.current) setLoadError(message(error));
    });
    return () => {
      mounted.current = false;
      clearReads();
    };
  }, [reload, clearReads]);
  const workspaceOpened = data !== null;
  useEffect(() => {
    flushReads();
  }, [view, shotId, workspaceOpened, flushReads]);
  useEffect(() => {
    document.addEventListener("visibilitychange", flushReads);
    return () => document.removeEventListener("visibilitychange", flushReads);
  }, [flushReads]);
  useProjectEvents(({ topics }) => {
    if (!topics)
      workspaceResources.forEach((resource) => dirty.current.add(resource));
    else {
      if (topics.has("run")) dirty.current.add("runs");
      if (topics.has("project") || topics.has("run-content"))
        contentResources.forEach((resource) => dirty.current.add(resource));
      if (
        topics.has("asset") ||
        topics.has("generation") ||
        topics.has("render")
      )
        dirty.current.add("canvas");
    }
    flushReads();
  });
  const active = runs.rows.some((run) =>
    ["QUEUED", "RUNNING"].includes(run.status),
  );
  const hasPendingReview = runs.rows.some(
    (run) => run.pending_review && !run.automatic_production_id,
  );
  useEffect(() => {
    if (!active || !workspaceOpened) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) void readResource("runs", "poll").catch(() => {});
    }, 12000);
    return () => window.clearInterval(timer);
  }, [active, workspaceOpened, readResource]);
  async function act(action: () => Promise<unknown>) {
    if (busy) return false;
    setBusy(true);
    setError("");
    try {
      await action();
      return true;
    } catch (error) {
      setError(message(error));
      return false;
    } finally {
      setBusy(false);
    }
  }
  async function refresh(savedVersion = false) {
    setRefreshing(true);
    setError("");
    try {
      await reload();
      // A cleared draft must not reappear through the local save receipt.
      if (
        saved?.kind === "storyboard" &&
        graph.current &&
        !graph.current.nodes.some(
          (node) => node.id === `storyboard:${saved.version.id}`,
        )
      )
        setSaved((current) => (current === saved ? null : current));
      setSavedRefreshError("");
    } catch (cause) {
      if (savedVersion && showSavedNotice && savedRefreshError)
        setSavedRefreshError(message(cause));
      else setLoadError(message(cause));
    } finally {
      setRefreshing(false);
    }
  }
  function selectView(next: EpisodeView) {
    if (next === view) return;
    setView(next);
    setFocused(false);
    setInspectorOpen(false);
    setDraftId(undefined);
  }
  const onCreated: VersionCreated = async (version, kind) => {
    if (!mounted.current) return;
    setSaved({ version, kind });
    setInspectorOpen(true);
    navigate(
      {
        view: view === "create" ? "list" : view,
        node: kind + ":" + version.id,
      },
      true,
    );
    setToolNotice("");
    setShowSavedNotice(true);
    setSavedRefreshError("");
    // 保留 POST 回执供详情兜底，不向分页 rows 插入记录，避免污染服务端 offset。
    try {
      await reload();
    } catch (error) {
      if (mounted.current) setSavedRefreshError(message(error));
    }
  };
  const scriptRows =
    saved?.kind === "script" &&
    !scripts.rows.some((row) => row.id === saved.version.id)
      ? [saved.version, ...scripts.rows]
      : scripts.rows;
  const boardRows =
    saved?.kind === "storyboard" &&
    !boards.rows.some((row) => row.id === saved.version.id)
      ? [saved.version, ...boards.rows]
      : boards.rows;
  const savedVersion =
    saved &&
    (saved.kind === "script" ? scriptRows : boardRows).find(
      (row) => row.id === saved.version.id,
    );
  const savedNode: GraphNode | null = saved
    ? {
        id: saved.kind + ":" + saved.version.id,
        kind: saved.kind,
        resource_id: saved.version.id,
        title:
          saved.kind === "script"
            ? String(saved.version.content_json.title)
            : "分镜",
        version_no: saved.version.version_no,
        status: saved.version.status,
      }
    : null;
  const selected =
    data?.graph.nodes.find((node) => node.id === selectedId) ??
    (savedNode?.id === selectedId ? savedNode : null) ??
    data?.graph.nodes[0] ??
    null;
  // 画布仍是完整依赖图；点选未加载的历史节点时读取到该精确版本。
  const selectedResource = selected?.resource_id;
  const selectedKind = selected?.kind;
  const sceneScriptId =
    selected?.kind === "scene" ? selected.script_version_id : undefined;
  const selectedSceneScript = sceneScriptId
    ? scriptRows.find((row) => row.id === sceneScriptId)
    : undefined;
  const selectedScene = Array.isArray(selectedSceneScript?.content_json.scenes)
    ? (
        selectedSceneScript.content_json.scenes as {
          scene_id?: string;
          action: string;
          dialogue: { line_id: string; speaker: string; text: string }[];
        }[]
      ).find((scene) => scene.scene_id === selected?.scene_id)
    : undefined;
  useEffect(() => {
    if (sceneScriptId && !selectedSceneScript)
      void ensureScript(sceneScriptId).catch(onUnavailable);
  }, [sceneScriptId, selectedSceneScript, ensureScript, onUnavailable]);
  useEffect(() => {
    if (
      !sceneFocus ||
      selectedKind !== "script" ||
      selectedResource !== sceneFocus.scriptId
    )
      return;
    const target = inspectorRef.current?.querySelector<HTMLElement>(
      `[data-script-scene="${sceneFocus.sceneId}"]`,
    );
    if (!target) return;
    target.scrollIntoView({ block: "nearest" });
    target.focus({ preventScroll: true });
    setSceneFocus(null);
  }, [sceneFocus, selectedKind, selectedResource, scriptRows]);
  const versionMissing =
    !!selectedResource &&
    (selectedKind === "script"
      ? !scriptRows.some((row) => row.id === selectedResource)
      : selectedKind === "storyboard" &&
        !boardRows.some((row) => row.id === selectedResource));
  useEffect(() => {
    if (!selectedResource || !versionMissing) return;
    void (
      selectedKind === "script"
        ? ensureScript(selectedResource)
        : ensureBoard(selectedResource)
    ).catch(onUnavailable);
  }, [
    selectedResource,
    selectedKind,
    versionMissing,
    ensureScript,
    ensureBoard,
    onUnavailable,
  ]);
  const loadedIds = new Set([
    ...scriptRows.map((row) => "script:" + row.id),
    ...boardRows.map((row) => "storyboard:" + row.id),
  ]);
  data?.graph.edges.forEach((edge) => {
    if (loadedIds.has(edge.source) && edge.target.startsWith("shot:"))
      loadedIds.add(edge.target);
  });
  const visibleNodes =
    data?.graph.nodes.filter(
      (node) =>
        ["episode", "asset", "asset_version", "scene"].includes(node.kind) ||
        loadedIds.has(node.id),
    ) ?? [];
  if (savedNode && !visibleNodes.some((node) => node.id === savedNode.id))
    visibleNodes.splice(1, 0, savedNode);
  const versionPagination = (
    <>
      <ListPagination
        {...scripts}
        label="剧本版本"
        count={scripts.rows.length}
      />
      <ListPagination {...boards} label="分镜版本" count={boards.rows.length} />
    </>
  );
  const staleResources = visibleResources.filter((resource) => stale[resource]);
  if (denied)
    return (
      <Notice tone="error" role="alert">
        <h2>当前画布内容不可访问</h2>
        <p>{denied}</p>
        <p>已清空旧内容及私有预览。请确认项目权限后重新读取。</p>
        <Button
          variant="outline"
          onClick={() => {
            blocked.current = false;
            setDenied("");
            setError("");
            void refresh();
          }}
        >
          重新读取工作区
        </Button>
      </Notice>
    );
  return (
    <section
      className={cn(
        "episode-studio",
        view === "canvas" && "is-canvas",
        view === "list" && "is-list",
        focused && view === "canvas" && "canvas-focused",
      )}
      aria-label="剧集工作区"
      aria-busy={!data && !loadError}
    >
      <div className="workspace-toolbar">
        <div className="episode-toolbar-views">
          <ToggleGroup
            type="single"
            value={view}
            onValueChange={(value) => {
              const selectedView = primaryViews.find(([key]) => key === value);
              if (selectedView) selectView(selectedView[0]);
            }}
            aria-label="工作区视图"
          >
            {primaryViews.map(([key, label]) => (
              <ToggleGroupItem
                key={key}
                value={key}
                aria-description={
                  key === "tasks" && hasPendingReview
                    ? "有待审核任务"
                    : undefined
                }
              >
                {label}
                {key === "tasks" && hasPendingReview && (
                  <span
                    aria-hidden="true"
                    className="size-1.5 rounded-full bg-primary"
                  />
                )}
              </ToggleGroupItem>
            ))}
          </ToggleGroup>
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                variant="ghost"
                size="sm"
                className="episode-tools-trigger rounded-md"
                data-active={activeTool ? true : undefined}
              >
                更多工具{activeTool && ` · ${activeTool[1]}`}
                <ChevronDown
                  aria-hidden="true"
                  className="text-muted-foreground"
                />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent
              aria-label="更多工具"
              className="min-w-36 motion-reduce:animate-none"
            >
              <DropdownMenuRadioGroup value={view}>
                {secondaryViews.map(([key, label]) => (
                  <DropdownMenuRadioItem
                    key={key}
                    value={key}
                    onSelect={() => selectView(key)}
                    className="min-h-8 pl-2 pointer-coarse:min-h-11"
                  >
                    {label}
                  </DropdownMenuRadioItem>
                ))}
              </DropdownMenuRadioGroup>
              {writable && (
                <>
                  <DropdownMenuSeparator />
                  <DropdownMenuItem
                    disabled={busy}
                    onSelect={() => clearAssetsRef.current?.open()}
                  >
                    <ArchiveX aria-hidden="true" />
                    一键清空资产
                  </DropdownMenuItem>
                  <DropdownMenuItem
                    disabled={busy}
                    onSelect={() => mediaTrashRef.current?.open()}
                  >
                    <Trash2 aria-hidden="true" />
                    回收站
                  </DropdownMenuItem>
                </>
              )}
            </DropdownMenuContent>
          </DropdownMenu>
          {writable && (
            <>
              <ClearAssets
                actionRef={clearAssetsRef}
                hideTrigger
                showStatus={false}
                projectId={episode.project_id}
                disabled={busy}
                onCleared={async (result) => {
                  setError("");
                  setToolNotice(clearAssetsSummary(result));
                  await refresh(true);
                }}
                onError={(message) => {
                  if (message) setToolNotice("");
                  setError(message);
                }}
              />
              <MediaTrash
                actionRef={mediaTrashRef}
                hideTrigger
                projectId={episode.project_id}
                owner={owner}
                onChanged={() => refresh(true)}
              />
            </>
          )}
        </div>
        <div className="episode-toolbar-actions">
          {view === "canvas" && (
            <>
              <Button
                variant="ghost"
                size="sm"
                aria-pressed={focused}
                onClick={() => {
                  setFocused(!focused);
                  setInspectorOpen(false);
                }}
              >
                {focused ? <Minimize2 /> : <Maximize2 />}
                <span className="max-sm:sr-only">
                  {focused ? "退出专注" : "全屏画布"}
                </span>
              </Button>
              <Button
                variant="ghost"
                size="sm"
                aria-expanded={inspectorOpen}
                aria-controls="canvas-inspector"
                onClick={() => setInspectorOpen(!inspectorOpen)}
              >
                <PanelRightOpen />
                <span className="max-sm:sr-only">
                  {inspectorOpen ? "收起内容面板" : "展开内容面板"}
                </span>
              </Button>
            </>
          )}
          <ProductionStageNavigation
            key={`${episode.id}:${owner}:${writable}`}
            episodeId={episode.id}
            projectId={episode.project_id}
            writable={writable}
            refreshRevision={refreshRevision}
            onOpen={(nextView, node) => {
              navigate({
                view: nextView,
                ...(node !== undefined ? { node } : {}),
              });
              if (nextView === "list") setInspectorOpen(true);
              setFocused(false);
            }}
          />
          {writable && (
            <Button
              size="sm"
              onClick={() => {
                setDraftId(undefined);
                navigate({ view: "create", node: "" });
              }}
              aria-pressed={view === "create"}
            >
              <PenLine />
              开始创作
            </Button>
          )}
        </div>
        {(error || toolNotice) && (
          <div className="workspace-feedback" role={error ? "alert" : "status"}>
            <span>{error || toolNotice}</span>
            <Button
              variant="ghost"
              size="icon-sm"
              aria-label="关闭操作提示"
              onClick={() => (error ? setError("") : setToolNotice(""))}
            >
              <X />
            </Button>
          </div>
        )}
        {!error && !toolNotice && saved && showSavedNotice && (
          <div
            className="workspace-feedback saved-version-notice"
            role="status"
          >
            <div>
              <strong>
                人工{saved.kind === "script" ? "剧本" : "分镜"}已保存为新版本 v
                {saved.version.version_no} ·{" "}
                {statusText[savedVersion?.status ?? saved.version.status]}
              </strong>
              {savedRefreshError && (
                <p className="mt-1 text-muted-foreground">
                  内容刷新失败，无需再次保存。
                  <Button
                    variant="link"
                    size="sm"
                    disabled={busy || refreshing}
                    onClick={() => void refresh(true)}
                  >
                    重试刷新已保存版本
                  </Button>
                </p>
              )}
            </div>
            {!savedRefreshError && (
              <Button
                variant="ghost"
                size="icon-sm"
                aria-label="收起保存提示"
                onClick={() => setShowSavedNotice(false)}
              >
                <X />
              </Button>
            )}
          </div>
        )}
      </div>
      {data && loadError && (
        <Notice tone="error" className="episode-load-notice">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <p className="max-w-prose">暂时无法更新本集内容。{loadError}</p>
            <Button
              variant="outline"
              size="sm"
              disabled={refreshing}
              onClick={() => void refresh()}
            >
              重试加载内容
            </Button>
          </div>
        </Notice>
      )}
      {data && !loadError && staleResources.length > 0 && (
        <Notice tone="info" className="episode-load-notice" role="status">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <p>
              {staleResources
                .map((resource) => resourceLabels[resource])
                .join("、")}
              暂时无法同步，正在显示上次结果。
            </p>
            <Button
              variant="outline"
              size="sm"
              onClick={() => {
                for (const resource of staleResources)
                  void readResource(resource, "foreground", false).catch(
                    () => {},
                  );
              }}
            >
              立即同步
            </Button>
          </div>
        </Notice>
      )}
      {!writable && (
        <Notice tone="info" className="read-only mb-4" role="status">
          当前为只读模式：项目／剧集已归档，或你的角色是查看者。
        </Notice>
      )}
      {data && (
        <ShortDramaProgress
          episodeId={episode.id}
          projectId={episode.project_id}
          refreshRevision={refreshRevision}
          historyAfter={taskHistory.history?.runs}
          writable={writable}
        />
      )}
      {!data ? (
        <EmptyState className="empty" role={loadError ? "alert" : "status"}>
          <h2>{loadError ? "无法打开创作工作区" : "正在整理这一集的便签…"}</h2>
          {loadError && (
            <>
              <p>{loadError}</p>
              <Button
                variant="outline"
                size="sm"
                disabled={refreshing}
                onClick={() => void refresh()}
              >
                重新打开工作区
              </Button>
            </>
          )}
        </EmptyState>
      ) : view === "library" ? (
        <AssetLibrary
          episodeId={episode.id}
          scripts={scriptRows}
          boards={boardRows}
          graph={data.graph}
          pagination={versionPagination}
          onOpen={(node) => {
            if (node.kind === "shot") setShotId(node.id);
            else {
              navigate({ view: "list", node: node.id });
              setInspectorOpen(true);
            }
          }}
          onResume={(id) => {
            setDraftId(id);
            try {
              const key = JSON.parse(id);
              if (key[2]) {
                navigate({
                  view: "list",
                  node:
                    (key[1] === "rewrite" ? "script" : key[1]) + ":" + key[2],
                });
              } else {
                navigate({ view: "create", node: "" });
              }
            } catch {
              navigate({ view: "create", node: "" });
            }
            setInspectorOpen(true);
          }}
        />
      ) : view === "audio" ? (
        <AudioWorkspace
          key={`${episode.id}:${owner}:${writable}`}
          episode={episode}
          scripts={scriptRows}
          scriptPagination={
            <ListPagination
              {...scripts}
              label="剧本版本"
              count={scripts.rows.length}
            />
          }
          owner={owner}
          writable={writable}
          onOpenRender={() => navigate({ view: "render", stage: "audio" })}
        />
      ) : view === "render" ? (
        <RenderWorkspace
          onOpenAudio={() => navigate({ view: "audio", stage: "audio" })}
          episode={episode}
          owner={owner}
          writable={writable}
          boards={boardRows}
          boardPagination={
            <ListPagination
              {...boards}
              label="分镜版本"
              count={boards.rows.length}
            />
          }
        />
      ) : view === "sources" ? (
        <StorySources
          key={episode.id}
          episodeId={episode.id}
          writable={writable}
          onQueued={reload}
          onTasks={() => {
            setView("tasks");
            void reload().catch((error) => setError(message(error)));
          }}
        />
      ) : view === "outline" ? (
        <StoryOutline
          key={episode.id}
          episode={episode}
          writable={writable}
          owner={owner}
          onQueued={reload}
          onTasks={() => {
            setView("tasks");
            void reload().catch((error) => setError(message(error)));
          }}
        />
      ) : view === "analysis" ? (
        <StoryAnalysis
          key={episode.id}
          episodeId={episode.id}
          writable={writable}
          onQueued={reload}
          onTasks={() => {
            setView("tasks");
            void reload().catch((error) => setError(message(error)));
          }}
        />
      ) : view === "tasks" ? (
        <Tasks
          projectId={episode.project_id}
          episodeId={episode.id}
          runs={runs.rows}
          pagination={
            <ListPagination {...runs} label="任务" count={runs.rows.length} />
          }
          taskHistory={taskHistory}
          owner={owner}
          writable={writable}
          busy={busy}
          act={act}
          reload={reload}
        />
      ) : (
        <div
          className={cn(
            "editor-layout relative min-w-0",
            view === "canvas" && "canvas-layout",
            view === "list" && "versions-layout",
            view === "create" && "mx-auto max-w-3xl py-3",
          )}
        >
          <section
            className={cn(
              "creation-area min-w-0 flex-col gap-4",
              view === "create" ? "hidden" : "flex",
            )}
            aria-label="创作内容"
          >
            {view === "canvas" ? (
              <Suspense
                fallback={<LoadingState>正在打开创作画布…</LoadingState>}
              >
                <Canvas
                  graph={data.graph}
                  inspectorOpen={inspectorOpen}
                  inspectorRef={inspectorRef}
                  selectedId={selectedId}
                  focusId={
                    savedNode?.id === selected?.id ? savedNode?.id : undefined
                  }
                  episodeId={episode.id}
                  projectId={episode.project_id}
                  onUnavailable={onUnavailable}
                  writable={writable}
                  onOpenShot={openShot}
                  onRemove={(nodeIds) => {
                    const activeNodeId =
                      new URLSearchParams(window.location.search).get("node") ??
                      selected?.id;
                    if (!activeNodeId || !nodeIds.includes(activeNodeId))
                      return;
                    navigate({ node: "" }, true);
                    setInspectorOpen(false);
                  }}
                  onSelect={(node: GraphNode) => {
                    setSelectedId(node.id);
                    setInspectorOpen(true);
                  }}
                />
              </Suspense>
            ) : (
              <CanvasNodeList
                nodes={visibleNodes}
                selectedId={selected?.id}
                pagination={versionPagination}
                onSelect={(node) => {
                  setSelectedId(node.id);
                  setInspectorOpen(true);
                }}
              />
            )}
          </section>
          {(view !== "canvas" || inspectorOpen) && (
            <div
              ref={inspectorRef}
              id="canvas-inspector"
              className={cn(
                "min-w-0",
                view === "list" && "version-inspector",
                view === "canvas" &&
                  "absolute inset-y-3 right-3 z-20 w-[min(400px,calc(100%-24px))] overflow-y-auto rounded-xl border bg-card shadow-xl shadow-foreground/10",
              )}
            >
              {view === "canvas" && (
                <div className="sticky top-0 z-10 flex items-center justify-between border-b bg-card px-4 py-2">
                  <span className="text-sm font-semibold">内容面板</span>
                  <Button
                    variant="ghost"
                    size="icon"
                    aria-label="关闭内容面板"
                    onClick={() => setInspectorOpen(false)}
                  >
                    <X />
                  </Button>
                </div>
              )}
              {selected?.kind === "shot" && view !== "create" && (
                <Button
                  className="mb-3 w-full"
                  variant="outline"
                  onClick={() => setShotId(selected.id)}
                >
                  <Film />
                  独立查看镜头
                </Button>
              )}
              {selected?.kind === "scene" && view !== "create" ? (
                <section
                  className="flex min-w-0 flex-col gap-3 p-4"
                  aria-label="剧情场景详情"
                >
                  <h3>{selected.title}</h3>
                  {selectedScene ? (
                    <>
                      <p className="whitespace-pre-wrap">
                        {selectedScene.action}
                      </p>
                      {selectedScene.dialogue.map((line) => (
                        <p key={line.line_id}>
                          {line.speaker}：{line.text}
                        </p>
                      ))}
                    </>
                  ) : scripts.loading ? (
                    <Notice>正在读取对应的剧本场景。</Notice>
                  ) : (
                    <Notice tone="error" role="alert">
                      <p>{scripts.error || "无法读取对应的剧本场景。"}</p>
                      {sceneScriptId && (
                        <Button
                          variant="outline"
                          size="sm"
                          onClick={() =>
                            void ensureScript(sceneScriptId).catch(
                              onUnavailable,
                            )
                          }
                        >
                          重新读取场景
                        </Button>
                      )}
                    </Notice>
                  )}
                  <Button
                    variant="outline"
                    onClick={() => {
                      if (
                        !selected.script_version_id ||
                        !selected.scene_id ||
                        !isResourceId(selected.scene_id)
                      )
                        return;
                      setSceneFocus({
                        scriptId: selected.script_version_id,
                        sceneId: selected.scene_id,
                      });
                      setSelectedId(`script:${selected.script_version_id}`);
                    }}
                  >
                    在剧本中打开场景
                  </Button>
                  <SceneShots
                    shots={selected.shots ?? []}
                    nodes={
                      new Map(data.graph.nodes.map((node) => [node.id, node]))
                    }
                    projectId={episode.project_id}
                    onUnavailable={onUnavailable}
                    onOpenShot={openShot}
                  />
                </section>
              ) : (
                <Inspector
                  key={draftId ?? "default-inspector"}
                  draftId={draftId}
                  node={view === "create" ? null : selected}
                  graph={data.graph}
                  onSelectNode={(node) => setSelectedId(node.id)}
                  onUnavailable={onUnavailable}
                  episode={episode}
                  scripts={scriptRows}
                  boards={boardRows}
                  runs={runs.rows}
                  owner={owner}
                  writable={writable}
                  busy={busy}
                  act={act}
                  reload={reload}
                  versionLoading={scripts.loading || boards.loading}
                  onCreated={onCreated}
                  focusVersionId={saved?.version.id}
                  retryVersion={() =>
                    selectedResource
                      ? selectedKind === "script"
                        ? ensureScript(selectedResource)
                        : ensureBoard(selectedResource)
                      : Promise.resolve()
                  }
                  showTasks={(runId) =>
                    navigate({
                      view: "tasks",
                      run: runId && isResourceId(runId) ? runId : "",
                    })
                  }
                />
              )}
            </div>
          )}
        </div>
      )}
      {shotId && data && (
        <ShotViewer
          projectId={episode.project_id}
          episodeId={episode.id}
          graph={data.graph}
          shotId={shotId}
          boards={boardRows}
          ensureBoard={ensureBoard}
          onSelect={setShotId}
          onClose={() => setShotId("")}
          onMediaChanged={() => refresh()}
          onOpenBoard={(id) => {
            setShotId("");
            navigate({ view: "list", node: id });
            setInspectorOpen(true);
          }}
        />
      )}
    </section>
  );
}
