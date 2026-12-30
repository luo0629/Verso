import { expect, test, type Locator, type Page } from "@playwright/test";
import {
  deferred,
  mediaFixture,
  mediaTaskRow,
  secret,
} from "./media-tasks-helpers";
import { openDirectory } from "./workspace-helpers";
import type { MediaLocalImport } from "../src/features/tasks/media-types";
import { controlledStreams, frame, pauseClock } from "./event-stream-helpers";

const byName = (scope: Locator, name: string) =>
  scope.getByRole("button", { name, exact: true });
const status = (detail: Locator) =>
  detail.getByLabel("媒体任务状态", { exact: true });
const revision = (detail: Locator) =>
  detail.getByLabel("媒体任务修订", { exact: true });
const confirmResolve = "我已核实证据及供应商结果，并确认提交此回执";
const confirmReplay = "我确认使用原输入创建新任务";
const chooseResult = async (page: Page, detail: Locator, name: string) => {
  await detail
    .getByRole("combobox", { name: "确认结果", exact: true })
    .press("Space");
  await page.getByRole("option", { name, exact: true }).click();
};
const ready = async (detail: Locator, value = 7) => {
  await expect(revision(detail)).toHaveText(`修订 ${value}`);
  await expect(detail).toHaveAttribute("aria-busy", "false");
};

test("UI-05 UI5-01/02/03/04/08：项目列表保留文字入口，历史尝试、真实队列及未知费用使用安全摘要", async ({
  page,
}, info) => {
  const env = await mediaFixture(page);
  env.terminal();
  env.deadLetter();
  const panel = await env.open();
  await expect(panel).toContainText("包含其他剧集与未分集任务");
  await expect(
    page.getByRole("heading", { name: "创作任务与审核", exact: true }),
  ).toBeVisible();
  await expect(
    panel.getByRole("region", { name: "媒体队列", exact: true }),
  ).toContainText("按业务任务计数");
  await expect(panel.getByText("交互队列", { exact: true })).toBeVisible();
  await expect(panel.getByText("批量队列", { exact: true })).toBeVisible();
  await expect(panel).toContainText("最长等待 83 秒");
  await expect(panel.getByRole("progressbar")).toHaveCount(0);
  const detail = await env.select();
  await ready(detail);
  await expect(status(detail)).toHaveText("服务端状态 FAILED");
  const job = env.jobs[0];
  await expect(detail).toContainText("已登记");
  await expect(detail).not.toContainText(job.input_manifest_id);
  await expect(detail).not.toContainText(job.target_asset_id!);
  await expect(mediaTaskRow(panel, job.id)).not.toContainText(job.id);
  expect(
    env.reads.some((url) =>
      new URL(url).pathname.endsWith(`/generation-jobs/${job.id}`),
    ),
  ).toBe(true);
  await expect(detail).toContainText(
    "historical-provider / frozen-image-model-v7",
  );
  const attempts = detail.getByRole("region", {
    name: "媒体尝试记录",
    exact: true,
  });
  await expect(attempts).toContainText("attempt-provider-1 / attempt-model-1");
  await expect(attempts.getByText("2345 毫秒", { exact: true })).toBeVisible();
  await expect(attempts).toContainText("供应商不可用");
  await expect(detail).toContainText("ATTEMPT_LIMIT");
  await expect(page.locator("body")).not.toContainText(secret);
  await page.setViewportSize({ width: 1440, height: 1100 });
  await detail.screenshot({ path: info.outputPath("ui05-desktop-detail.png") });
});

test("自动制作的媒体详情显示导入重试与故障，失败后仍可查看原单", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  env.terminal("SUCCEEDED");
  let localImport: MediaLocalImport | null = {
    state: "RETRY_WAIT",
    retry_count: 1,
    max_retries: 3,
    item_label: "第 2 张镜头首帧",
    error_code: "MEDIA_VALIDATION_TIMEOUT",
  };
  env.control.jobRead = async (route, job) => {
    await route.fulfill({
      json: { ...job, automatic_production: true, local_import: localImport },
    });
    return true;
  };
  const panel = await env.open();
  const detail = await env.select();
  await ready(detail);
  const localStatus = detail.getByLabel("本地媒体处理状态");
  await expect(localStatus).toHaveText(
    "等待再次处理 · 第 2 张镜头首帧 · 自动重试 1/3 · 本地媒体校验超时",
  );

  localImport = { ...localImport, state: "FAILED", retry_count: 3 };
  await expect(localStatus).toHaveText(
    "本地媒体处理失败 · 第 2 张镜头首帧 · 自动重试 3/3 · 本地媒体校验超时",
    { timeout: 10000 },
  );
  await expect(status(detail)).toHaveText("服务端状态 SUCCEEDED");

  env.terminal();
  env.deadLetter();
  localImport = null;
  await byName(panel, "刷新媒体任务").click();
  await expect(status(detail)).toHaveText("服务端状态 FAILED");
  await ready(detail);
  await expect(byName(detail, "重试媒体任务")).toHaveCount(0);
  await expect(byName(detail, "从死信重新发起")).toHaveCount(0);
  await expect(detail).toContainText("供应商不可用");
});

async function mockArchiveAll(page: Page, projectId: string) {
  const requests: string[] = [];
  await page.route(`**/projects/${projectId}/assets/archive-all`, (route) => {
    const method = route.request().method();
    requests.push(method);
    return route.fulfill({
      json:
        method === "GET"
          ? {
              archivable_count: 15,
              locked_count: 2,
              by_type: {
                CHARACTER: 2,
                SCENE: 4,
                PROP: 3,
                STYLE: 0,
                SHOT_IMAGE: 2,
                IMAGE: 0,
                VIDEO: 0,
                AUDIO: 1,
                SUBTITLE: 0,
                STORYBOARD: 3,
              },
            }
          : { archived_count: 15, locked_count: 2 },
    });
  });
  return requests;
}

async function openAssetTool(page: Page, name: "一键清空资产" | "回收站") {
  await page.getByRole("button", { name: /^更多工具/ }).click();
  const menu = page.getByRole("menu", { name: "更多工具" });
  await menu.getByRole("menuitem", { name, exact: true }).click();
  await expect(menu).toBeHidden();
}

async function expectWorkspaceRefresh(
  page: Page,
  episodeId: string,
  action: Locator,
) {
  const prefix = `/api/v1/episodes/${episodeId}`;
  await Promise.all([
    page.waitForResponse(
      (response) =>
        response.ok() && response.url().endsWith(`${prefix}/canvas`),
    ),
    page.waitForResponse(
      (response) =>
        response.ok() && response.url().includes(`${prefix}/storyboards?`),
    ),
    action.click(),
  ]);
}

test("更多工具：清空资产先预览，取消不提交，确认后刷新工作区并提示结果", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  const requests = await mockArchiveAll(page, env.project.id);
  await env.open();
  const workspace = page.getByRole("region", { name: "剧集工作区" });
  const feedback = workspace.locator(".workspace-feedback");
  const dialog = page.getByRole("dialog", { name: "清空项目历史资产与媒体？" });
  await openAssetTool(page, "一键清空资产");
  await expect(dialog).toContainText(
    "15 项未锁定资产与历史媒体（角色 2、场景 4、道具 3、镜头图 2、配音 1、旧分镜 3）",
  );
  await expect(dialog).toContainText("最新版分镜与镜头");
  await expect(dialog).toContainText("另有 2 项已锁定资产将保留不变。");
  await byName(dialog, "取消").click();
  await expect(dialog).toBeHidden();
  expect(requests).toEqual(["GET"]);

  await openAssetTool(page, "一键清空资产");
  await expectWorkspaceRefresh(
    page,
    env.episodes[0].id,
    byName(dialog, "确认清空资产"),
  );
  await expect(dialog).toBeHidden();
  await expect(feedback).toHaveAttribute("role", "status");
  await expect(feedback).toHaveText(
    "已清空 15 项资产与历史媒体（保留 2 项已锁定资产）。",
  );
  await byName(feedback, "关闭操作提示").click();
  await expect(feedback).toBeHidden();
  expect(requests).toEqual(["GET", "GET", "POST"]);

  await page.route(
    `**/projects/${env.project.id}/assets/archive-all`,
    (route) =>
      route.fulfill({
        status: 409,
        json: { error: { message: "清空预览失败" } },
      }),
  );
  await openAssetTool(page, "一键清空资产");
  await expect(feedback).toHaveAttribute("role", "alert");
  await expect(feedback).toHaveText("清空预览失败");
  await byName(feedback, "关闭操作提示").click();
  await expect(feedback).toBeHidden();
});

test("更多工具：回收站恢复、预览释放空间、取消和彻底删除", async ({ page }) => {
  const env = await mediaFixture(page);
  const requests: string[] = [];
  const path = `**/projects/${env.project.id}/media-trash`;
  await page.route(path + "?*", (route) =>
    route.fulfill({
      json: [
        {
          id: "board",
          name: "第1集 · 分镜",
          asset_type: "STORYBOARD",
          version_no: 1,
          created_at: "2026-12-12T12:00:00Z",
        },
        {
          id: "trash",
          name: "日落街景",
          asset_type: "SCENE",
          created_at: "2026-12-12T12:00:00Z",
        },
      ],
    }),
  );
  await page.route(path + "/purge", (route) => {
    const method = route.request().method();
    requests.push(method);
    return route.fulfill({
      json:
        method === "GET"
          ? {
              entry_count: 1,
              file_count: 2,
              reclaimable_bytes: 1572864,
              retained_file_count: 1,
            }
          : {
              purged_entries: 1,
              purged_files: 2,
              reclaimed_bytes: 1572864,
              retained_files: 1,
            },
    });
  });
  await page.route(path + "/board", (route) => {
    expect(route.request().method()).toBe("DELETE");
    return route.fulfill({ status: 204 });
  });
  await env.open();
  await openAssetTool(page, "回收站");
  const dialog = page.getByRole("dialog", { name: "项目回收站" });
  await expect(dialog).toContainText("7 天后自动清理");
  await expect(dialog).toContainText("第1集 · 分镜 · v1");
  await expectWorkspaceRefresh(
    page,
    env.episodes[0].id,
    byName(dialog, "恢复").first(),
  );
  await expect(dialog).not.toContainText("第1集 · 分镜");
  const purge = byName(dialog, "彻底清空回收站（释放空间）");
  await purge.click();
  await expect(dialog).toContainText(
    "物理删除 2 个存储文件（预计释放 1.5 MB 空间）",
  );
  await expect(dialog).toContainText(
    "其中 1 个文件仍被时间线、成片或锁定资产引用",
  );
  await byName(dialog, "取消").click();
  await expect(dialog.getByText(/日落街景/)).toBeVisible();
  expect(requests).toEqual(["GET"]);
  await purge.click();
  await expectWorkspaceRefresh(
    page,
    env.episodes[0].id,
    byName(dialog, "确认彻底删除文件"),
  );
  await expect(dialog).toContainText(
    "已彻底清理 1 项记录，删除 2 个文件，释放 1.5 MB 空间。",
  );
  await expect(dialog).toContainText("回收站为空");
  await expect(purge).toHaveCount(0);
  expect(requests).toEqual(["GET", "GET", "POST"]);
});

test("清理任务前确认本地名额释放和供应商费用，完成后筛除历史", async ({
  page,
}, info) => {
  const env = await mediaFixture(page);
  const job = env.jobs[0];
  const cutoff = new Date().toISOString();
  const requests: unknown[] = [];
  await page.route(
    `**/episodes/${env.episodes[0].id}/task-cleanup`,
    (route) => {
      const request = route.request();
      if (request.method() === "GET")
        return route.fulfill({
          json: {
            runs: 1,
            media: 2,
            submitted_media_count: 1,
            token: "preview",
          },
        });
      requests.push(request.postDataJSON());
      return route.fulfill({ json: { history_after: cutoff } });
    },
  );
  await page.route(
    `**/projects/${env.project.id}/generation-jobs?*`,
    (route) =>
      new URL(route.request().url()).searchParams.get("history_after") ===
      cutoff
        ? route.fulfill({ json: [] })
        : route.fallback(),
  );

  const panel = await env.open();
  const toolbar = panel.getByRole("group", { name: "媒体任务操作" });
  for (const name of ["一键清空资产", "回收站"]) {
    await expect(byName(panel, name)).toHaveCount(0);
  }
  await expect(toolbar.getByRole("button")).toHaveCount(2);
  const clear = byName(toolbar, "一键清理历史任务");
  const dialog = page.getByRole("dialog", {
    name: "取消未完成任务并清理记录？",
  });
  await clear.click();
  await expect(dialog).toContainText("项目有 2 个未完成的媒体任务");
  await expect(dialog).toContainText(
    "取消这些任务并清理记录，你可以立即重新开始",
  );
  await expect(dialog).toContainText("其中 1 个媒体任务可能已发给模型服务");
  await expect(dialog).toContainText("重新生成可能再次计费");
  await byName(dialog, "返回").click();
  await expect(dialog).toBeHidden();
  expect(requests).toHaveLength(0);

  await clear.click();
  await byName(dialog, "取消并清理").click();
  await expect(
    panel.getByText("历史任务已清理。", { exact: false }),
  ).toBeVisible();
  await expect(mediaTaskRow(panel, job.id)).toHaveCount(0);
  expect(requests).toEqual([{ token: "preview", cancel_pending: true }]);

  const restore = byName(toolbar, "查看清理前记录");
  const cleaned = toolbar
    .getByRole("status")
    .filter({ hasText: "历史任务已清理。" });
  const refresh = byName(toolbar, "刷新媒体任务");
  for (const width of [640, 390]) {
    await page.setViewportSize({ width, height: 844 });
    for (const item of [refresh, clear, cleaned, restore]) {
      await expect(item).toBeVisible();
    }
    // Read both rows in one frame while the workspace adjusts to the viewport.
    const boxes = await refresh
      .or(clear)
      .or(cleaned)
      .or(restore)
      .evaluateAll((nodes) =>
        nodes.map((node) => {
          const { top, bottom } = node.getBoundingClientRect();
          return { top, bottom };
        }),
      );
    expect(boxes).toHaveLength(4);
    const [first, second, message, history] = boxes;
    expect(first.top).toBe(second.top);
    const bottom = Math.max(first.bottom, second.bottom);
    expect(message.top).toBeGreaterThan(bottom);
    expect(history.top).toBeGreaterThan(bottom);
    expect(
      await toolbar.evaluate((node) => node.scrollWidth <= node.clientWidth),
    ).toBe(true);
    await toolbar.screenshot({
      path: info.outputPath(`media-toolbar-${width}.png`),
    });
  }
  await restore.click();
  await expect(mediaTaskRow(panel, job.id)).toBeVisible();
});

test("视频供应商成功，但技术检查展示冻结规格和实测失败原因", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  const job = env.terminal("SUCCEEDED");
  job.task_type = "VIDEO";
  job.target_type = "VIDEO";
  const attempt = env.createAttempt(job);
  attempt.input_snapshot_json = {
    ...attempt.input_snapshot_json,
    context: {
      generation: {
        batch_size: 1,
        prompt: secret,
        output_spec: {
          width: 1280,
          height: 720,
          duration_seconds: 5,
          fps: 24,
        },
      },
    },
  };
  env.attempts.set(job.id, [attempt]);
  await page.route(`**/generation-jobs/${job.id}/candidates?*`, (route) =>
    route.fulfill({
      json: [
        {
          id: crypto.randomUUID(),
          project_id: job.project_id,
          job_id: job.id,
          attempt_id: attempt.id,
          media_kind: "VIDEO",
          asset_version_id: null,
          error_code: "VIDEO_OUTPUT_MISMATCH",
          media_check: {
            status: "FAILED",
            video: {
              width: 1920,
              height: 1080,
              duration_ms: 5040,
              frame_rate: 25,
            },
          },
        },
      ],
    }),
  );

  await env.open();
  const detail = await env.select();
  await ready(detail);
  await expect(status(detail)).toHaveText("服务端状态 SUCCEEDED");
  const checks = detail.getByRole("region", { name: "候选视频技术检查" });
  await expect(checks).toContainText("技术检查未通过");
  await expect(checks).toContainText("VIDEO_OUTPUT_MISMATCH");
  await expect(checks).toContainText("1280×720 · 5000 毫秒 · 24 fps");
  await expect(checks).toContainText("1920×1080 · 5040 毫秒 · 25 fps");
  await expect(detail).not.toContainText(secret);
  expect(env.mutations).toHaveLength(0);
});

test("UI-05 UI5-01/08：空态与读取失败可显式刷新恢复，不伪造任务成功", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  env.jobs.length = 0;
  env.control.listStatus = 503;
  const panel = await env.open();
  await expect(panel).toContainText("媒体任务暂不可读");
  env.control.listStatus = undefined;
  await byName(panel, "刷新媒体任务").click();
  await expect(
    panel.getByRole("heading", { name: "还没有媒体任务", exact: true }),
  ).toBeVisible();
  expect(env.mutations).toHaveLength(0);
});

test("已确认的媒体空态在后台读取时保留，相关事件合并且无关事件不触发读取", async ({
  page,
}) => {
  const streams = await controlledStreams(page);
  const env = await mediaFixture(page);
  env.jobs.length = 0;
  for (const lane of env.queue.lanes) {
    Object.assign(lane, {
      ready: 0,
      backoff: 0,
      waiting_permit: 0,
      executing: 0,
      unknown: 0,
    });
  }
  const panel = await env.open();
  const empty = panel.getByRole("heading", {
    name: "还没有媒体任务",
    exact: true,
  });
  await expect(empty).toBeVisible();
  await streams.count(1);
  await page.clock.install();
  await pauseClock(page);
  const cursor = (sequence: number) =>
    `v1:w:${crypto.randomUUID()}:${sequence}`;
  const initialListReads = env.reads.filter((url) =>
    new URL(url).pathname.endsWith("/generation-jobs"),
  ).length;
  await streams.push(0, [frame(env.project.id, "stream.ready", cursor(1))]);
  await page.clock.runFor(200);
  await expect
    .poll(
      () =>
        env.reads.filter((url) =>
          new URL(url).pathname.endsWith("/generation-jobs"),
        ).length,
    )
    .toBeGreaterThan(initialListReads);
  await expect(byName(panel, "刷新媒体任务")).toBeEnabled();

  const gate = deferred();
  let listReads = 0;
  const event = (name: string, sequence: number) =>
    frame(env.project.id, name, cursor(sequence), crypto.randomUUID());
  await page.route(
    `**/api/v1/projects/${env.project.id}/generation-jobs?*`,
    async (route) => {
      listReads++;
      await gate.promise;
      await route.fulfill({ json: [] });
    },
  );
  try {
    await streams.push(0, [event("run.started", 2)]);
    await page.clock.runFor(200);
    expect(listReads).toBe(0);
    await streams.push(0, [event("generation.queued", 3)]);
    await page.clock.runFor(200);
    await expect.poll(() => listReads).toBe(1);
    await expect(empty).toBeVisible();
    await expect(
      panel.getByText("正在读取项目媒体任务", { exact: true }),
    ).toHaveCount(0);
    for (const sequence of [4, 5]) {
      await streams.push(0, [event("generation.progress", sequence)]);
      await page.clock.runFor(200);
    }
    expect(listReads).toBe(1);
  } finally {
    gate.release();
  }
  await expect(byName(panel, "刷新媒体任务")).toBeEnabled();
  await page.clock.runFor(200);
  await expect.poll(() => listReads).toBe(2);
  await expect(empty).toBeVisible();
  await expect(byName(panel, "刷新媒体任务")).toBeEnabled();
});

test("媒体列表、队列和打开的详情各自保留成功内容，并在临时故障后自动补读", async ({
  page,
}) => {
  await controlledStreams(page);
  const env = await mediaFixture(page);
  const job = env.terminal();
  const panel = await env.open();
  const detail = await env.select();
  const queue = panel.getByRole("region", { name: "媒体队列", exact: true });
  await ready(detail);
  await expect(queue).toContainText("最长等待 83 秒");
  env.control.listStatus = 503;
  env.control.detailStatus = 503;
  env.queue.lanes[0].oldest_wait_seconds = 93;
  await byName(panel, "刷新媒体任务").click();
  await expect(panel).toContainText("更新暂缓，正在显示上次内容");
  await expect(queue).toContainText("最长等待 93 秒");
  await expect(mediaTaskRow(panel, job.id)).toBeVisible();
  await expect(detail).toContainText("媒体任务详情暂未更新");
  await expect(revision(detail)).toHaveText("修订 7");
  await expect(byName(detail, "重试媒体任务")).toBeDisabled();

  env.control.listStatus = undefined;
  env.control.detailStatus = undefined;
  env.control.queueStatus = 503;
  job.revision = 8;
  await expect(revision(detail)).toHaveText("修订 8");
  await expect(queue).toContainText("更新暂缓 · 上次观测于");
  await expect(queue).toContainText("最长等待 93 秒");
  await expect(mediaTaskRow(panel, job.id)).toBeVisible();
  await expect(detail).not.toContainText("媒体任务详情暂未更新");

  env.control.queueStatus = undefined;
  env.queue.lanes[0].oldest_wait_seconds = 103;
  await expect(queue).toContainText("最长等待 103 秒", { timeout: 10000 });
  await expect(queue).not.toContainText("更新暂缓");
  await ready(detail, 8);
  await expect(byName(panel, "刷新媒体任务")).toBeEnabled();
});

test("UI-05 UI5-01/07：列表按项目有界分页，不把当前页冒充剧集完整集合", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  env.jobs.splice(
    0,
    1,
    ...Array.from({ length: 21 }, (_, index) =>
      env.createJob("FAILED", index % 2 ? env.episodes[1].id : null),
    ),
  );
  const panel = await env.open();
  await expect(mediaTaskRow(panel, env.jobs[0].id)).toBeVisible();
  await expect(mediaTaskRow(panel, env.jobs[20].id)).toHaveCount(0);
  await expect(panel).toContainText("其他剧集");
  await expect(panel).toContainText("未分集任务");
  await byName(panel, "下一页媒体任务").click();
  await expect(mediaTaskRow(panel, env.jobs[20].id)).toBeVisible();
  await expect(mediaTaskRow(panel, env.jobs[0].id)).toHaveCount(0);
  expect(
    env.reads.some((value) => {
      const url = new URL(value);
      return (
        url.pathname.endsWith("/generation-jobs") &&
        url.searchParams.get("limit") === "20" &&
        url.searchParams.get("offset") === "20" &&
        !url.searchParams.has("episode_id")
      );
    }),
  ).toBe(true);
  await byName(panel, "上一页媒体任务").click();
  await expect(mediaTaskRow(panel, env.jobs[0].id)).toBeVisible();
});

test("UI-05 UI5-02/04：attempt、调用和费用明细各自分页，历史快照不受当前配置影响", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  const job = env.terminal();
  job.attempt_count = 21;
  const attempts = Array.from({ length: 21 }, (_, index) =>
    env.createAttempt(job, index + 1),
  );
  env.attempts.set(job.id, attempts);
  const calls = Array.from({ length: 21 }, (_, index) => ({
    id: crypto.randomUUID(),
    job_id: job.id,
    attempt_id: attempts[0].id,
    kind: `QUERY_${index + 1}`,
    started_at: "2026-11-11T07:00:00Z",
    completed_at: "2026-11-11T07:00:01Z",
    released_at: null,
    outcome: `OUTCOME_${index + 1}`,
  }));
  env.calls.set(job.id, calls);
  await env.open();
  const detail = await env.select();
  await ready(detail);
  const attemptRegion = detail.getByRole("region", {
    name: "媒体尝试记录",
    exact: true,
  });
  await expect(
    attemptRegion.getByLabel("尝试 1", { exact: true }),
  ).toBeVisible();
  await expect(
    attemptRegion.getByLabel("尝试 21", { exact: true }),
  ).toHaveCount(0);
  await byName(detail, "下一页尝试记录").click();
  await expect(
    attemptRegion.getByLabel("尝试 21", { exact: true }),
  ).toContainText("attempt-model-21");
  await byName(detail, "下一页供应商调用").click();
  await expect(
    detail.getByRole("region", { name: "媒体供应商调用", exact: true }),
  ).toContainText("QUERY_21");
  for (const [ending, offset, limit] of [
    ["/attempts", "20", "20"],
    ["/calls", "20", "20"],
  ]) {
    expect(
      env.reads.some((value) => {
        const url = new URL(value);
        return (
          url.pathname.endsWith(ending) &&
          url.searchParams.get("offset") === offset &&
          url.searchParams.get("limit") === limit
        );
      }),
    ).toBe(true);
  }
});

test("UI-05 UI5-03/05/07：轮询读取精确新revision后取消，双击只发送一次CAS命令", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  const panel = await env.open();
  const detail = await env.select();
  await ready(detail);
  env.jobs[0].revision = 8;
  await expect(revision(detail)).toHaveText("修订 8", { timeout: 10000 });
  const gate = deferred();
  env.control.mutationGate = gate.promise;
  page.on("dialog", (dialog) => void dialog.accept());
  const cancel = byName(detail, "请求取消媒体任务");
  await cancel.evaluate((button) => {
    (button as HTMLButtonElement).click();
    (button as HTMLButtonElement).click();
  });
  try {
    await expect.poll(() => env.mutations.length).toBe(1);
    await expect(cancel).toBeDisabled();
    expect(env.mutations[0]).toMatchObject({
      command: "cancel",
      body: { expected_revision: 8 },
    });
    expect(env.mutations[0].key).toBeUndefined();
  } finally {
    gate.release();
  }
  await expect(status(detail)).toHaveText("服务端状态 CANCEL_REQUESTED");
  await expect(revision(detail)).toHaveText("修订 9");
  await expect(panel).not.toContainText("取消成功");
});

test("UI-05 UI5-05/06：未知结果的取消只记录意图，继续核验而不能盲目重试", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  env.terminal("RESULT_UNKNOWN");
  await env.open();
  const detail = await env.select();
  await ready(detail);
  await expect(byName(detail, "重试媒体任务")).toHaveCount(0);
  await expect(byName(detail, "从死信重新发起")).toHaveCount(0);
  page.on("dialog", (dialog) => void dialog.accept());
  await byName(detail, "请求取消媒体任务").click();
  await expect(status(detail)).toHaveText("服务端状态 RESULT_UNKNOWN");
  await expect(
    detail.getByLabel("媒体任务取消请求", { exact: true }),
  ).toHaveText("已请求取消");
  await byName(detail, "核验供应商结果").click();
  await expect(status(detail)).toHaveText("服务端状态 MANUAL_REVIEW");
  expect(env.mutations.map((row) => row.command)).toEqual([
    "cancel",
    "reconcile",
  ]);
  expect(env.mutations[1].body).toEqual({ expected_revision: 8 });
});

test("UI-05 UI5-03/05：retry返回200仍FAILED时展示阻塞，不误报已重试", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  const job = env.terminal();
  env.control.retryUnchanged = true;
  env.schedules.set(job.id, {
    job_id: job.id,
    policy_json: { max_attempts: 1 },
    deadline_at: "2026-11-11T07:10:00Z",
    next_attempt_at: "2026-11-11T07:00:00Z",
    blocked_code: "ATTEMPT_LIMIT",
  });
  const panel = await env.open();
  const detail = await env.select();
  await ready(detail);
  await byName(detail, "重试媒体任务").click();
  await expect.poll(() => env.mutations.length).toBe(1);
  await ready(detail);
  await expect(status(detail)).toHaveText("服务端状态 FAILED");
  await expect(detail).toContainText("ATTEMPT_LIMIT");
  await expect(panel).not.toContainText("重试成功");
  await expect(panel).not.toContainText("已重试");
  expect(env.mutations[0].body).toEqual({ expected_revision: 7 });
});

test("UI-05 UI5-04/05：明确失败重试只排队并刷新状态", async ({ page }) => {
  const env = await mediaFixture(page);
  env.terminal();
  await env.open();
  const detail = await env.select();
  await ready(detail);
  await byName(detail, "重试媒体任务").click();
  await expect(status(detail)).toHaveText("服务端状态 RETRY_WAIT");
  await expect(revision(detail)).toHaveText("修订 8");
  expect(env.mutations).toHaveLength(1);
  expect(env.mutations[0].key).toBeUndefined();
});

test("UI-05 UI5-05/06：明确失败但已有取消意图时不再提供重试", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  const job = env.terminal();
  job.cancel_requested_at = "2026-11-11T07:00:01Z";
  await env.open();
  const detail = await env.select();
  await ready(detail);
  await expect(status(detail)).toHaveText("服务端状态 FAILED");
  await expect(
    detail.getByLabel("媒体任务取消请求", { exact: true }),
  ).toHaveText("已请求取消");
  await expect(byName(detail, "重试媒体任务")).toHaveCount(0);
  expect(env.mutations).toHaveLength(0);
});

test("UI-05 UI5-05：明确失败任务可以结束为取消，历史attempt保留且不再重试", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  const job = env.terminal();
  const frozenAttempt = structuredClone(env.attempts.get(job.id));
  await env.open();
  const detail = await env.select();
  await ready(detail);
  page.on("dialog", (dialog) => void dialog.accept());
  await byName(detail, "请求取消媒体任务").click();
  await expect(status(detail)).toHaveText("服务端状态 CANCELLED");
  await expect(revision(detail)).toHaveText("修订 8");
  await expect(byName(detail, "重试媒体任务")).toHaveCount(0);
  expect(env.mutations).toHaveLength(1);
  expect(env.mutations[0]).toMatchObject({
    command: "cancel",
    body: { expected_revision: 7 },
  });
  expect(env.attempts.get(job.id)).toEqual(frozenAttempt);
});

test("UI-05 UI5-06：IMAGE连续性修订任务不能借死信入口绕过唯一修订链", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  const job = env.terminal();
  env.deadLetter();
  const attempt = env.attempts.get(job.id)![0];
  attempt.input_snapshot_json = {
    context: {
      generation: { batch_size: 1, prompt: secret },
      continuity_revision: { revision_id: crypto.randomUUID() },
    },
  };
  await env.open();
  const detail = await env.select();
  await ready(detail);
  expect(job.task_type).toBe("IMAGE");
  await expect(detail).toContainText("ATTEMPT_LIMIT");
  await expect(byName(detail, "从死信重新发起")).toHaveCount(0);
  expect(env.mutations).toHaveLength(0);
});

test("UI-05 UI5-05/07：409冲突重新读取最新版本后才允许再次提交", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  env.terminal();
  for (const lane of env.queue.lanes)
    Object.assign(lane, {
      ready: 0,
      backoff: 0,
      waiting_permit: 0,
      executing: 0,
      unknown: 0,
    });
  const panel = await env.open();
  const detail = await env.select();
  await ready(detail);
  env.jobs[0].revision = 11;
  await byName(detail, "重试媒体任务").click();
  await expect(panel).toContainText("任务版本已更新");
  await expect(revision(detail)).toHaveText("修订 11");
  await expect(byName(detail, "重试媒体任务")).toBeEnabled();
  await byName(detail, "重试媒体任务").click();
  await expect(revision(detail)).toHaveText("修订 12");
  expect(env.mutations.map((row) => row.body.expected_revision)).toEqual([
    7, 11,
  ]);
});

for (const access of ["viewer", "archived"] as const) {
  test(`UI-05 UI5-07：${access}可读取媒体详情与费用且无写操作入口`, async ({
    page,
  }) => {
    const env = await mediaFixture(page);
    env.terminal("MANUAL_REVIEW");
    if (access === "viewer") env.control.role = "viewer";
    else env.control.archived = true;
    const panel = await env.open();
    const detail = await env.select();
    await ready(detail);
    await expect(panel).toContainText("当前为只读状态");
    await page.getByRole("button", { name: /^更多工具/ }).click();
    const menu = page.getByRole("menu", { name: "更多工具" });
    await expect(menu).toBeVisible();
    await expect(
      menu.getByRole("menuitem", { name: /一键清空资产|回收站/ }),
    ).toHaveCount(0);
    await page.keyboard.press("Escape");
    for (const action of [
      "重试媒体任务",
      "请求取消媒体任务",
      "核验供应商结果",
      "人工确认结果",
      "从死信重新发起",
    ])
      await expect(byName(detail, action)).toHaveCount(0);
    expect(env.mutations).toHaveLength(0);
  });
}

test("UI-05 UI5-06/07：Editor可核验未知任务但不能人工确认或死信重新发起", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  env.control.role = "editor";
  env.terminal("RESULT_UNKNOWN");
  const failed = env.createJob("FAILED");
  env.jobs.push(failed);
  env.attempts.set(failed.id, [env.createAttempt(failed)]);
  env.deadLetter(failed);
  await env.open();
  let detail = await env.select();
  await ready(detail);
  await expect(byName(detail, "核验供应商结果")).toBeEnabled();
  await expect(byName(detail, "人工确认结果")).toHaveCount(0);
  detail = await env.select(failed);
  await ready(detail);
  await expect(byName(detail, "重试媒体任务")).toBeEnabled();
  await expect(byName(detail, "从死信重新发起")).toHaveCount(0);
  expect(env.mutations).toHaveLength(0);
});

async function commandFixture(page: Page) {
  // Reconnect refreshes can disable a confirmation form between pointer down and up.
  await controlledStreams(page);
  return mediaFixture(page);
}

test("UI-05 UI5-06：Owner人工确认执行中须明确证据和确认，沿用同一attempt且不重新生成", async ({
  page,
}) => {
  const env = await commandFixture(page);
  env.terminal("MANUAL_REVIEW");
  await env.open();
  const detail = await env.select();
  await ready(detail);
  await byName(detail, "人工确认结果").click();
  const submit = byName(detail, "提交人工确认");
  await expect(submit).toBeDisabled();
  await detail
    .getByLabel("证据引用", { exact: true })
    .fill("ticket:provider-audit/42");
  await detail.getByLabel(confirmResolve, { exact: true }).check();
  await submit.click();
  await expect(status(detail)).toHaveText("服务端状态 RUNNING");
  expect(env.mutations).toHaveLength(1);
  expect(env.mutations[0]).toMatchObject({
    command: "resolve",
    body: {
      expected_revision: 7,
      evidence_reference: "ticket:provider-audit/42",
      confirmed: true,
      receipt: { status: "RUNNING" },
    },
  });
  expect(env.mutations[0].key).toBeUndefined();
  expect(env.jobs).toHaveLength(1);
  expect(env.attempts.get(env.jobs[0].id)).toHaveLength(1);
});

test("UI-05 UI5-04/06：Owner成功回执提交精确输出与耗时", async ({ page }) => {
  const env = await commandFixture(page);
  env.terminal("MANUAL_REVIEW");
  await env.open();
  const detail = await env.select();
  await ready(detail);
  await byName(detail, "人工确认结果").click();
  await detail
    .getByLabel("证据引用", { exact: true })
    .fill("ticket:confirmed-success");
  await chooseResult(page, detail, "供应商已成功");
  await detail
    .getByLabel("输出引用（每行一项）", { exact: true })
    .fill("artifact:confirmed-image");
  await detail.getByLabel("耗时（毫秒，可选）", { exact: true }).fill("2345");
  await detail.getByLabel(confirmResolve, { exact: true }).check();
  await byName(detail, "提交人工确认").click();
  await expect(status(detail)).toHaveText("服务端状态 SUCCEEDED");
  expect(env.mutations[0].body).toEqual({
    expected_revision: 7,
    evidence_reference: "ticket:confirmed-success",
    confirmed: true,
    receipt: {
      status: "SUCCEEDED",
      result: { output_handles: ["artifact:confirmed-image"] },
      latency_ms: 2345,
    },
  });
});

test("UI-05 UI5-06/08：不接受URL证据或错误数量输出，不允许把未知当作未接收", async ({
  page,
}) => {
  const env = await commandFixture(page);
  env.terminal("MANUAL_REVIEW");
  await env.open();
  const detail = await env.select();
  await ready(detail);
  await byName(detail, "人工确认结果").click();
  await detail
    .getByLabel("证据引用", { exact: true })
    .fill("https://private-provider.invalid/audit");
  await detail.getByLabel(confirmResolve, { exact: true }).check();
  const submit = byName(detail, "提交人工确认");
  await submit.click();
  await expect(detail).toContainText("不要填写网址");
  expect(env.mutations).toHaveLength(0);
  await detail.getByLabel("证据引用", { exact: true }).fill("ticket:verified");
  await chooseResult(page, detail, "供应商已成功");
  await detail
    .getByLabel("输出引用（每行一项）", { exact: true })
    .fill("artifact:one\nartifact:two");
  await detail.getByLabel(confirmResolve, { exact: true }).check();
  await submit.click();
  await expect(detail).toContainText("成功回执须填写 1 个有效输出引用");
  expect(env.mutations).toHaveLength(0);
  await detail.getByRole("combobox", { name: "确认结果", exact: true }).click();
  await expect(
    page.getByRole("option", { name: /NOT_FOUND|未知|未找到/ }),
  ).toHaveCount(0);
  await page.keyboard.press("Escape");
});

test("UI-05 UI5-06：明确未接收回执不附费用或耗时，按服务端实际返回继续安全排队", async ({
  page,
}) => {
  const env = await commandFixture(page);
  env.terminal("MANUAL_REVIEW");
  await env.open();
  const detail = await env.select();
  await ready(detail);
  await byName(detail, "人工确认结果").click();
  await detail
    .getByLabel("证据引用", { exact: true })
    .fill("ticket:provider-not-accepted");
  await chooseResult(page, detail, "供应商明确未接收");
  await detail.getByLabel(confirmResolve, { exact: true }).check();
  await byName(detail, "提交人工确认").click();
  await expect(status(detail)).toHaveText("服务端状态 RETRY_WAIT");
  expect(env.mutations[0].body).toEqual({
    expected_revision: 7,
    evidence_reference: "ticket:provider-not-accepted",
    confirmed: true,
    receipt: { status: "NOT_ACCEPTED" },
  });
  expect(env.jobs).toHaveLength(1);
});

test("UI-05 UI5-06/07：死信重新发起响应丢失后刷新仍复用同一key及原请求，只创建一个新任务", async ({
  page,
}) => {
  const env = await commandFixture(page);
  const source = env.terminal();
  env.deadLetter();
  env.control.replayDropOnce = true;
  const panel = await env.open();
  let detail = await env.select(source);
  await ready(detail);
  await byName(detail, "从死信重新发起").click();
  await detail
    .getByLabel("重新发起原因", { exact: true })
    .fill("供应商已恢复，按原冻结输入重新发起");
  await detail.getByLabel(confirmReplay, { exact: true }).check();
  await byName(detail, "确认重新发起").click();
  await expect(panel).toContainText("网络");
  await expect
    .poll(() => env.mutations.filter((row) => row.command === "replay").length)
    .toBe(1);
  expect(env.replayed.size).toBe(1);
  await page.reload();
  await expect(
    mediaTaskRow(
      page.getByRole("region", { name: "项目媒体任务", exact: true }),
      source.id,
    ),
  ).toBeVisible();
  detail = await env.select(source);
  await ready(detail);
  await byName(detail, "从死信重新发起").click();
  await expect(detail.getByLabel("重新发起原因", { exact: true })).toHaveValue(
    "供应商已恢复，按原冻结输入重新发起",
  );
  await expect(
    detail.getByLabel("重新发起原因", { exact: true }),
  ).toHaveAttribute("readonly", "");
  await detail.getByLabel(confirmReplay, { exact: true }).check();
  await byName(detail, "确认重新发起").click();
  await expect
    .poll(() => env.mutations.filter((row) => row.command === "replay").length)
    .toBe(2);
  const submitted = env.mutations.filter((row) => row.command === "replay");
  expect(submitted[0].key).toMatch(/^[!-~]{1,160}$/);
  expect(submitted[1].key).toBe(submitted[0].key);
  expect(submitted[1].body).toEqual(submitted[0].body);
  expect(submitted[1].body).toEqual({
    expected_revision: 7,
    reason: "供应商已恢复，按原冻结输入重新发起",
  });
  expect(env.replayed.size).toBe(1);
  expect(env.jobs).toHaveLength(2);
  expect(source.status).toBe("FAILED");
});

test("UI-05 UI5-06：存储不可用时禁止创建无法保留幂等键的死信新任务", async ({
  page,
}) => {
  const env = await commandFixture(page);
  env.terminal();
  env.deadLetter();
  await page.addInitScript(() => {
    const set = Storage.prototype.setItem;
    Storage.prototype.setItem = function (key, value) {
      if (key.toLowerCase().includes("replay"))
        throw new DOMException("No storage", "QuotaExceededError");
      return set.call(this, key, value);
    };
  });
  const panel = await env.open();
  const detail = await env.select();
  await ready(detail);
  await byName(detail, "从死信重新发起").click();
  await detail
    .getByLabel("重新发起原因", { exact: true })
    .fill("已确认供应商恢复");
  await detail.getByLabel(confirmReplay, { exact: true }).check();
  await byName(detail, "确认重新发起").click();
  await expect(panel).toContainText(/保存|存储/);
  expect(env.mutations).toHaveLength(0);
  expect(env.jobs).toHaveLength(1);
});

test("UI-05 UI5-06：首次重新发起明确422可修正原因，再用新命令提交", async ({
  page,
}) => {
  const env = await commandFixture(page);
  env.terminal();
  env.deadLetter();
  env.control.mutationStatus = 422;
  const panel = await env.open();
  const detail = await env.select();
  await ready(detail);
  await byName(detail, "从死信重新发起").click();
  const reason = detail.getByLabel("重新发起原因", { exact: true });
  await reason.fill("尚需修正的理由");
  await detail.getByLabel(confirmReplay, { exact: true }).check();
  await byName(detail, "确认重新发起").click();
  await expect(panel).toContainText("本次重新发起已被拒绝");
  await expect(reason).not.toHaveAttribute("readonly");
  expect(
    await page.evaluate(() =>
      Object.keys(sessionStorage).filter((key) =>
        key.startsWith("verso:media-replay:"),
      ),
    ),
  ).toEqual([]);
  env.control.mutationStatus = undefined;
  await reason.fill("已核实供应商恢复，重新发起原输入");
  await detail.getByLabel(confirmReplay, { exact: true }).check();
  await byName(detail, "确认重新发起").click();
  await expect.poll(() => env.mutations.length).toBe(2);
  await expect.poll(() => env.replayed.size).toBe(1);
  expect(env.mutations[1].key).not.toBe(env.mutations[0].key);
  expect(env.mutations.map((row) => row.body.reason)).toEqual([
    "尚需修正的理由",
    "已核实供应商恢复，重新发起原输入",
  ]);
});

test("UI-05 UI5-06/07：已存在响应未知的重新发起命令，经422与撤权403后仍保留原key核验", async ({
  page,
}) => {
  const env = await commandFixture(page);
  const source = env.terminal();
  env.deadLetter();
  env.control.replayDropOnce = true;
  let panel = await env.open();
  let detail = await env.select(source);
  await ready(detail);
  await byName(detail, "从死信重新发起").click();
  await detail
    .getByLabel("重新发起原因", { exact: true })
    .fill("核验同一次新任务");
  await detail.getByLabel(confirmReplay, { exact: true }).check();
  await byName(detail, "确认重新发起").click();
  // The restored form already says “结果尚未确认” before a response arrives.
  const replayNotice = "重新发起结果尚未确认；再次提交同一原因会沿用原命令";
  await expect(panel).toContainText(replayNotice);
  const original = env.mutations[0];
  for (const failureStatus of [422, 403]) {
    await page.reload();
    panel = page.getByRole("region", { name: "项目媒体任务", exact: true });
    detail = await env.select(source);
    await ready(detail);
    await byName(detail, "从死信重新发起").click();
    await expect(
      detail.getByLabel("重新发起原因", { exact: true }),
    ).toHaveValue("核验同一次新任务");
    env.control.mutationStatus = failureStatus;
    await detail.getByLabel(confirmReplay, { exact: true }).check();
    await byName(detail, "确认重新发起").click();
    await expect(panel).toContainText(replayNotice);
    const stored = await page.evaluate(() =>
      Object.keys(sessionStorage)
        .filter((key) => key.startsWith("verso:media-replay:"))
        .map((key) => JSON.parse(sessionStorage.getItem(key)!)),
    );
    expect(stored).toHaveLength(1);
    expect(stored[0].key).toBe(original.key);
    env.control.mutationStatus = undefined;
  }
  await page.reload();
  detail = await env.select(source);
  await ready(detail);
  await byName(detail, "从死信重新发起").click();
  await detail.getByLabel(confirmReplay, { exact: true }).check();
  await byName(detail, "确认重新发起").click();
  await expect.poll(() => env.mutations.length).toBe(4);
  for (const submitted of env.mutations) {
    expect(submitted.key).toBe(original.key);
    expect(submitted.body).toEqual(original.body);
  }
  expect(env.replayed.size).toBe(1);
  expect(env.jobs).toHaveLength(2);
});

test("UI-05 UI5-07：较旧详情回执不能回退已显示的revision或恢复写权限", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  env.terminal();
  const panel = await env.open();
  const detail = await env.select();
  await ready(detail);
  env.jobs[0].revision = 12;
  await byName(panel, "刷新媒体任务").click();
  await expect(revision(detail)).toHaveText("修订 12");
  env.control.jobRead = async (route, job) => {
    await route.fulfill({ json: { ...job, revision: 6 } });
    return true;
  };
  await byName(panel, "刷新媒体任务").click();
  await expect(detail).toContainText("尚未确认最新状态");
  await expect(revision(detail)).toHaveText("修订 12");
  await expect(byName(detail, "重试媒体任务")).toBeDisabled();
  expect(env.mutations).toHaveLength(0);
});

test("UI-05 UI5-07：写动作废弃尚未完成的旧列表读取，取消结果不被旧RUNNING覆盖", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  const panel = await env.open();
  const detail = await env.select();
  await ready(detail);
  const old = structuredClone(env.jobs[0]);
  const gate = deferred();
  let pending = false;
  await page.route(
    `**/api/v1/projects/${env.project.id}/generation-jobs?*`,
    async (route) => {
      pending = true;
      await gate.promise;
      await route.fulfill({ json: [old] }).catch(() => {});
    },
  );
  // Background list polling may overlap a detail command, so the command must
  // invalidate that request rather than accepting its older RUNNING snapshot.
  await expect.poll(() => pending, { timeout: 10000 }).toBe(true);
  page.on("dialog", (dialog) => void dialog.accept());
  try {
    await byName(detail, "请求取消媒体任务").click();
    await expect.poll(() => env.mutations.length).toBe(1);
  } finally {
    gate.release();
  }
  await page.unroute(`**/api/v1/projects/${env.project.id}/generation-jobs?*`);
  await expect(status(detail)).toHaveText("服务端状态 CANCEL_REQUESTED");
  await expect(revision(detail)).toHaveText("修订 8");
  await expect(mediaTaskRow(panel, env.jobs[0].id)).toContainText(
    "服务端状态 CANCEL_REQUESTED",
  );
});

test("UI-05 UI5-07：切集取消旧详情请求，迟到旧响应不能复活选择", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  env.terminal();
  const panel = await env.open();
  const gate = deferred();
  let started = false;
  let aborted = false;
  const job = env.jobs[0];
  page.on("requestfailed", (request) => {
    if (new URL(request.url()).pathname.endsWith(`/generation-jobs/${job.id}`))
      aborted ||= request.failure()?.errorText.includes("ERR_ABORTED") ?? false;
  });
  env.control.jobRead = async (route, row) => {
    started = true;
    await gate.promise;
    await route.fulfill({ json: row }).catch(() => {});
    return true;
  };
  await byName(mediaTaskRow(panel, job.id), "查看详情").click();
  await expect.poll(() => started).toBe(true);
  await openDirectory(page);
  await page
    .getByRole("button", { name: new RegExp(env.episodes[1].title) })
    .click();
  try {
    await expect(page).toHaveURL(new RegExp(env.episodes[1].id));
    await expect.poll(() => aborted).toBe(true);
  } finally {
    gate.release();
  }
  await expect(page.locator(`#media-detail-${job.id}`)).toHaveCount(0);
  expect(env.mutations).toHaveLength(0);
});

test("UI-05 UI5-04/08：队列局部读取失败不影响任务详情，可刷新恢复", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  env.terminal();
  env.control.queueStatus = 503;
  const panel = await env.open();
  const detail = await env.select();
  await ready(detail);
  await expect(panel).toContainText("队列暂不可读");
  await expect(status(detail)).toHaveText("服务端状态 FAILED");
  env.control.queueStatus = undefined;
  await byName(panel, "刷新媒体任务").click();
  await expect(
    panel.getByRole("region", { name: "媒体队列", exact: true }),
  ).toBeVisible();
});

test("UI-05 UI5-07/08：详情权限撤销后保留错误提示且不能继续写入", async ({
  page,
}) => {
  const env = await mediaFixture(page);
  env.terminal();
  const panel = await env.open();
  const detail = await env.select();
  await ready(detail);
  env.control.detailStatus = 403;
  await byName(panel, "刷新媒体任务").click();
  await expect(detail).toContainText("此任务权限已变化");
  const retry = byName(detail, "重试媒体任务");
  if (await retry.count()) await expect(retry).toBeDisabled();
  expect(env.mutations).toHaveLength(0);
});

test("UI-05 UI5-08/09：390px未知结果恢复表单支持键盘且无横向溢出", async ({
  page,
}, info) => {
  const env = await mediaFixture(page);
  env.terminal("MANUAL_REVIEW");
  await page.setViewportSize({ width: 390, height: 844 });
  await env.open();
  const detail = await env.select();
  await ready(detail);
  await expect(status(detail)).toHaveText("服务端状态 MANUAL_REVIEW");
  const recover = byName(detail, "人工确认结果");
  await recover.focus();
  await expect(recover).toBeFocused();
  await page.keyboard.press("Enter");
  const evidence = detail.getByLabel("证据引用", { exact: true });
  await expect(evidence).toBeVisible();
  await evidence.fill("ticket:mobile-review");
  await expect(
    detail.getByRole("combobox", { name: "确认结果", exact: true }),
  ).toContainText("供应商仍在执行");
  await expect(byName(detail, "提交人工确认")).toBeDisabled();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await evidence.scrollIntoViewIfNeeded();
  await page.screenshot({ path: info.outputPath("ui05-mobile-recovery.png") });
  await expect(page.locator("body")).not.toContainText(secret);
  expect(env.mutations).toHaveLength(0);
});
