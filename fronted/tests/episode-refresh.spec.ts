import { expect, test } from "@playwright/test";
import type { ContentVersion, Graph, Run } from "../src/types/api";
import { controlledStreams, frame, pauseClock } from "./event-stream-helpers";
import { deferred, mediaFixture } from "./media-tasks-helpers";

test("已加载的剧集任务遇到短暂 500 时保留列表，并在后台只重读任务", async ({
  page,
}) => {
  const streams = await controlledStreams(page);
  const env = await mediaFixture(page);
  const episode = env.episodes[0];
  const prefix = `/api/v1/episodes/${episode.id}`;
  const run: Run = {
    id: crypto.randomUUID(),
    episode_id: episode.id,
    workflow_type: "script_draft",
    status: "RUNNING",
    revision: 1,
    pending_review: null,
    error_code: null,
    created_at: "2026-12-12T10:00:00Z",
  };
  let responseStatus = 200;
  const reads: string[] = [];
  page.on("request", (request) => {
    const { pathname } = new URL(request.url());
    if (request.method() === "GET" && pathname.startsWith(prefix + "/"))
      reads.push(pathname.slice(prefix.length + 1));
  });
  await page.route(`**${prefix}/runs?*`, (route) =>
    responseStatus === 200
      ? route.fulfill({ json: [run] })
      : route.fulfill({
          status: responseStatus,
          json: {
            error: { code: "INTERNAL_ERROR", message: "服务暂时无法处理请求" },
          },
        }),
  );
  await page.clock.install();
  await env.open();
  await streams.count(1);
  const readyRead = page.waitForResponse((response) =>
    response.url().includes(`${prefix}/runs?`),
  );
  await streams.push(0, [frame(env.project.id)]);
  await readyRead;
  const card = page.locator(`#run-${run.id}`);
  await expect(card.locator(".status")).toHaveText("创作中");
  await pauseClock(page);
  const touchedResources = () =>
    reads.filter((resource) =>
      ["scripts", "storyboards", "canvas", "runs"].includes(resource),
    );
  const baseline = touchedResources().length;

  responseStatus = 500;
  const firstFailure = page.waitForResponse(
    (response) =>
      response.url().includes(`${prefix}/runs?`) && response.status() === 500,
  );
  const id = crypto.randomUUID();
  await streams.push(0, [
    frame(env.project.id, "run.status_changed", `v1:w:${id}:1`, id),
  ]);
  await page.clock.runFor(150);
  await (await firstFailure).finished();
  await expect(card.locator(".status")).toHaveText("创作中");
  await expect(
    page.getByText(/暂时无法更新本集内容|暂时无法同步|服务暂时无法处理请求/),
  ).toHaveCount(0);
  await expect(page.getByLabel("任务分页", { exact: true })).toHaveAttribute(
    "aria-busy",
    "false",
  );

  responseStatus = 200;
  run.status = "FAILED";
  run.revision++;
  await page.clock.runFor(3500);
  await expect(card.locator(".status")).toHaveText("失败");
  expect(touchedResources().slice(baseline)).toEqual(["runs", "runs"]);
});

test("任务兜底轮询不重读剧本、分镜或画布，持续失败只提示创作任务", async ({
  page,
}) => {
  const streams = await controlledStreams(page);
  const env = await mediaFixture(page);
  const episode = env.episodes[0];
  const prefix = `/api/v1/episodes/${episode.id}`;
  const run: Run = {
    id: crypto.randomUUID(),
    episode_id: episode.id,
    workflow_type: "script_draft",
    status: "RUNNING",
    revision: 1,
    pending_review: null,
    error_code: null,
    created_at: "2026-12-12T10:00:00Z",
  };
  let unavailable = false;
  const workspaceReads: string[] = [];
  page.on("request", (request) => {
    const { pathname } = new URL(request.url());
    for (const resource of ["scripts", "storyboards", "canvas", "runs"]) {
      if (request.method() === "GET" && pathname === `${prefix}/${resource}`)
        workspaceReads.push(resource);
    }
  });
  await page.route(`**${prefix}/runs?*`, (route) =>
    unavailable
      ? route.fulfill({
          status: 500,
          json: { error: { code: "INTERNAL_ERROR", message: "后台故障" } },
        })
      : route.fulfill({ json: [run] }),
  );
  await page.clock.install();
  await env.open();
  await streams.count(1);
  const readyRead = page.waitForResponse((response) =>
    response.url().includes(`${prefix}/runs?`),
  );
  await streams.push(0, [frame(env.project.id)]);
  await readyRead;
  await expect(page.locator(`#run-${run.id}`)).toBeVisible();
  await pauseClock(page);
  const baseline = workspaceReads.length;
  const failure = page.waitForResponse(
    (response) =>
      response.url().includes(`${prefix}/runs?`) && response.status() === 500,
  );
  unavailable = true;
  await page.clock.runFor(12000);
  await (await failure).finished();
  await expect(
    page.getByText("创作任务暂时无法同步，正在显示上次结果。", { exact: true }),
  ).toHaveCount(0);
  await page.clock.runFor(15500);
  await expect(
    page.getByText("创作任务暂时无法同步，正在显示上次结果。", { exact: true }),
  ).toBeVisible();
  await expect(page.locator(`#run-${run.id}`)).toBeVisible();
  expect(new Set(workspaceReads.slice(baseline))).toEqual(new Set(["runs"]));

  unavailable = false;
  await page.getByRole("button", { name: "立即同步", exact: true }).click();
  await expect(
    page.getByText("创作任务暂时无法同步，正在显示上次结果。", { exact: true }),
  ).toHaveCount(0);
});

test("未出现在任务页的审核变更会刷新版本，后台失败后仍能读取选中的历史剧本", async ({
  page,
}) => {
  const streams = await controlledStreams(page);
  const env = await mediaFixture(page);
  const episode = env.episodes[0];
  const prefix = `/api/v1/episodes/${episode.id}`;
  const scripts = Array.from({ length: 101 }, (_, index): ContentVersion => ({
    id: crypto.randomUUID(),
    episode_id: episode.id,
    version_no: 101 - index,
    content_json: {
      title: `历史剧本 ${101 - index}`,
      summary: index === 100 ? "最早的历史版本正文" : "近期剧本摘要",
      characters: ["女孩"],
      scenes: [
        { scene_no: 1, title: "森林", action: "女孩提灯前行。", dialogue: [] },
      ],
      estimated_duration_ms: 30000,
    },
    status: index === 100 ? "APPROVED" : "DRAFT",
    run_id: null,
  }));
  const old = scripts[100];
  // Opening the synthetic approved version also loads its production readiness.
  const preflight = `${prefix}/short-drama/preflight?script_version_id=${old.id}`;
  await page.route(`**${preflight}`, (route) =>
    route.fulfill({
      json: { issues: [], needed_voices: [], blocked_voices: [] },
    }),
  );
  const nodeId = `script:${old.id}`;
  const graph: Graph = {
    nodes: [
      {
        id: `episode:${episode.id}`,
        kind: "episode",
        resource_id: episode.id,
        title: episode.title,
        status: episode.status,
      },
      {
        id: nodeId,
        kind: "script",
        resource_id: old.id,
        title: String(old.content_json.title),
        status: old.status,
        version_no: old.version_no,
      },
    ],
    edges: [],
    layout: { revision: 0, positions: {}, viewport: { x: 0, y: 0, zoom: 1 } },
  };
  const gate = deferred();
  const refreshStarted = deferred();
  const offsets: number[] = [];
  let holdRefresh = false;
  await page.route(`**${prefix}/canvas`, (route) =>
    route.fulfill({ json: graph }),
  );
  await page.route(`**${prefix}/runs?*`, (route) =>
    route.fulfill({ json: [] }),
  );
  await page.route(`**${prefix}/scripts?*`, async (route) => {
    const offset = Number(
      new URL(route.request().url()).searchParams.get("offset"),
    );
    offsets.push(offset);
    if (holdRefresh && offset === 0) {
      refreshStarted.release();
      await gate.promise;
      await route.fulfill({
        status: 500,
        json: {
          error: { code: "INTERNAL_ERROR", message: "后台剧本读取失败" },
        },
      });
      return;
    }
    await route.fulfill({ json: scripts.slice(offset, offset + 100) });
  });

  await page.clock.install();
  await env.open();
  await streams.count(1);
  await page.getByRole("radio", { name: "版本列表", exact: true }).click();
  await expect(page.getByLabel("剧本版本分页", { exact: true })).toContainText(
    "已加载 100 条",
  );
  await pauseClock(page);
  const readyRead = page.waitForResponse((response) =>
    response.url().includes(`${prefix}/scripts?`),
  );
  await streams.push(0, [frame(env.project.id)]);
  await page.clock.runFor(150);
  await (await readyRead).finished();
  holdRefresh = true;

  try {
    const reviewId = crypto.randomUUID();
    await streams.push(0, [
      frame(env.project.id, "review.completed", `v1:w:${reviewId}:1`, reviewId),
    ]);
    await page.clock.runFor(150);
    await refreshStarted.promise;
    await page.evaluate((id) => {
      const url = new URL(window.location.href);
      url.searchParams.set("node", id);
      window.history.pushState(null, "", url);
    }, nodeId);
    const inspector = page.locator("#canvas-inspector");
    await expect(inspector.getByText(/此版本尚未加载/)).toBeVisible();
    expect(offsets).not.toContain(100);
    const historyPage = page.waitForResponse((response) =>
      response.url().includes(`${prefix}/scripts?limit=100&offset=100`),
    );
    const readiness = page.waitForResponse((response) =>
      response.url().endsWith(preflight),
    );
    gate.release();
    expect((await historyPage).status()).toBe(200);
    await page.clock.resume();
    expect((await readiness).status()).toBe(200);
    await expect(inspector.getByText("最早的历史版本正文")).toBeVisible();
    expect(offsets.filter((offset) => offset === 100)).toHaveLength(1);
  } finally {
    gate.release();
  }
});
