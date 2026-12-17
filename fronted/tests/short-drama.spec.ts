import { expect, test, type Page } from "@playwright/test";
import type { ContentVersion, Episode, Project } from "../src/types/api";

async function createEpisode(page: Page) {
  const registration = await page.request.post("/api/v1/auth/register", {
    data: {
      email: `short-drama-${crypto.randomUUID()}@example.test`,
      password: "verso-short-drama-browser-test",
      display_name: "短剧创作者",
    },
  });
  expect(registration.status()).toBe(201);
  const session = await registration.json();
  const headers = { Authorization: `Bearer ${session.access_token}` };
  const createdProject = await page.request.post("/api/v1/projects", {
    headers,
    data: { name: "雨夜短剧" },
  });
  expect(createdProject.status()).toBe(201);
  const project: Project = await createdProject.json();
  const projectApi = `/api/v1/projects/${project.id}`;
  const createdEpisode = await page.request.post(`${projectApi}/episodes`, {
    headers,
    data: { episode_no: 1, title: "纸船的归途" },
  });
  expect(createdEpisode.status()).toBe(201);
  const episode: Episode = await createdEpisode.json();
  return {
    headers,
    project,
    projectApi,
    episodeApi: `/api/v1/episodes/${episode.id}`,
    episodePath: `/projects/${project.id}/episodes/${episode.id}`,
  };
}

test("从空剧集起稿、修改和准备配音后，只确认一次定稿制作", async ({ page }) => {
  const { headers, projectApi, episodeApi, episodePath } =
    await createEpisode(page);
  const speaker = "主角";
  const characterId = crypto.randomUUID();
  const runId = crypto.randomUUID();
  let deliveryId: string | undefined;
  let preview = false;
  let savedScriptId: string | undefined;
  let savedVoice = false;
  let speechRevision = 1;
  let checkBlocked = true;
  const preflightScripts: (string | null)[] = [];
  const approvals: string[] = [];
  const submissions: { body: Record<string, unknown>; key: string }[] = [];

  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (
      request.method() === "POST" &&
      /\/api\/v1\/(?:runs\/[^/]+\/resume|episodes\/.*\/review)$/.test(path)
    )
      approvals.push(path);
  });

  // Text drafts and edits use the isolated real API. The
  // media endpoints return synthetic receipts without a provider or user data.
  await page.route(
    `**${episodeApi}/short-drama/preflight?**`,
    async (route) => {
      const script = new URL(route.request().url()).searchParams.get(
        "script_version_id",
      );
      preflightScripts.push(script);
      await route.fulfill({
        json: {
          issues: checkBlocked
            ? [
                {
                  phase: "PLANNING",
                  code: "SHORT_DRAMA_TEXT_SERVICE_REQUIRED",
                  service_kind: "TEXT",
                  supplier: null,
                  model: null,
                },
              ]
            : [],
          needed_voices:
            script === savedScriptId && !savedVoice
              ? [{ speaker, character_asset_id: characterId }]
              : [],
          blocked_voices: [],
        },
      });
    },
  );
  await page.route("**/api/v1/me/model-services/speech", async (route) => {
    expect(route.request().method()).toBe("PUT");
    const response = await route.fetch();
    if (response.ok()) speechRevision += 1;
    await route.fulfill({ response });
  });
  await page.route(`**${projectApi}/audio-voice-catalog`, (route) =>
    route.fulfill({
      json: {
        status: "READY",
        supplier: "测试供应商",
        model: speechRevision === 1 ? "test-tts" : "custom-browser-tts",
        configuration_version: `test-config:${speechRevision}`,
        options: [
          {
            id: "test-voice",
            label: speechRevision === 1 ? "测试音色" : "新模型音色",
            description: null,
          },
        ],
        supported_parameters: ["voice"],
        parameter_ranges: {},
        error_code: null,
      },
    }),
  );
  await page.route(`**${projectApi}/audio-voices**`, async (route) => {
    if (route.request().method() === "GET") {
      await route.fulfill({ json: [] });
      return;
    }
    const body = route.request().postDataJSON();
    expect(body).toMatchObject({
      speaker,
      character_asset_id: characterId,
      expected_version_no: 0,
      model_config_version: "test-config:2",
      parameters: { voice: "test-voice" },
    });
    savedVoice = true;
    await route.fulfill({
      status: 201,
      json: { ...body, id: crypto.randomUUID(), version_no: 1 },
    });
  });
  await page.route(`**${episodeApi}/short-drama`, async (route) => {
    const request = route.request();
    if (request.method() === "GET") {
      await route.fulfill({
        json: submissions.length
          ? {
              run_id: runId,
              status: deliveryId ? "COMPLETED" : "RUNNING",
              phase: deliveryId
                ? preview
                  ? "PREVIEW"
                  : "DELIVERED"
                : "PLANNING",
              error_code: null,
              issue: null,
              revision: deliveryId ? 2 : 1,
              created_at: "2026-11-01T00:00:00Z",
              delivery_id: preview ? undefined : deliveryId,
              preview_id: preview ? deliveryId : undefined,
              fallback_shots: deliveryId ? [2, 4] : [],
            }
          : null,
      });
      return;
    }
    submissions.push({
      body: request.postDataJSON(),
      key: request.headers()["idempotency-key"],
    });
    await route.fulfill({
      status: 202,
      json: { run_id: runId, status: "QUEUED" },
    });
  });

  await page.goto(episodePath);
  await page.getByRole("button", { name: "开始创作", exact: true }).click();
  const brief = "雨夜在桥边发现纸船，主角想把它送回失主。";
  await page.getByLabel("故事灵感", { exact: true }).fill(brief);
  const draftResponse = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === `${episodeApi}/script-runs` &&
      response.request().method() === "POST",
  );
  await page
    .getByRole("button", { name: "请编剧开始创作", exact: true })
    .click();
  const accepted = await draftResponse;
  expect(accepted.status()).toBe(202);
  expect(accepted.request().postDataJSON()).toMatchObject({
    story: brief,
    purpose: "EDITABLE_DRAFT",
    professional: true,
    revision_rounds: 3,
  });
  await expect(page.locator(".task .status")).toHaveText("已完成", {
    timeout: 20000,
  });
  await expect(
    page.getByRole("button", { name: "批准并继续", exact: true }),
  ).toHaveCount(0);
  const scripts: ContentVersion[] = await (
    await page.request.get(`${episodeApi}/scripts`, { headers })
  ).json();
  expect(scripts).toHaveLength(1);
  expect(scripts[0].status).toBe("READY_FOR_REVIEW");
  await page.getByRole("radio", { name: "版本列表", exact: true }).click();
  await page
    .locator(`.version-row[data-node-id="script:${scripts[0].id}"]`)
    .filter({ hasText: String(scripts[0].content_json.title) })
    .click();

  const production = page.getByRole("region", {
    name: "短剧制作",
    exact: true,
  });
  const confirm = production.getByRole("button", {
    name: "确认剧本并生成视频",
    exact: true,
  });
  await expect(production.getByLabel(/费用上限|项目预算/)).toHaveCount(0);
  const rights = production.getByRole("checkbox", {
    name: "我确认本次生成的画面和配音具备用于此短剧的授权。",
    exact: true,
  });
  await expect(confirm).toBeDisabled();
  await rights.check();
  const blocker = production.getByRole("alert").filter({
    hasText: "请配置用于制作规划和分镜的文字模型。",
  });
  await expect(blocker).toHaveText(/制作规划 · 文字模型/);
  await expect(blocker).toContainText("模型服务配置");
  await expect(confirm).toBeDisabled();
  expect(submissions).toHaveLength(0);
  checkBlocked = false;
  await production
    .getByRole("button", { name: "重新检查制作准备", exact: true })
    .click();
  await expect(blocker).toHaveCount(0);
  await expect(confirm).toBeEnabled();

  await page
    .getByRole("button", { name: "编辑并另存新版本", exact: true })
    .click();
  await page.getByLabel("剧本标题", { exact: true }).fill("纸船归家 · 定稿");
  await expect(
    production.getByText("请先保存剧本修改，再确认制作。", { exact: true }),
  ).toBeVisible();
  await expect(confirm).toBeDisabled();
  await page
    .getByRole("button", { name: "添加对白", exact: true })
    .last()
    .click();
  await page
    .getByLabel("说话角色", { exact: true })
    .last()
    .selectOption(speaker);
  await page.getByLabel("对白", { exact: true }).last().fill("我会送你回家。");
  const saveResponse = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === `${episodeApi}/scripts` &&
      response.request().method() === "POST",
  );
  await page.route(`**${episodeApi}/scripts`, async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    const result = await route.fetch();
    const saved: ContentVersion = await result.json();
    savedScriptId = saved.id;
    await route.fulfill({ response: result, json: saved });
  });
  await page.getByRole("button", { name: "保存为新版本", exact: true }).click();
  const saved = await saveResponse;
  expect(saved.status()).toBe(201);
  expect(savedScriptId).toBeTruthy();
  expect(savedScriptId).not.toBe(scripts[0].id);
  await expect(
    production.getByText("剧本第 2 版", { exact: true }),
  ).toBeVisible();
  await rights.check();
  await expect(production.getByLabel("字幕字体", { exact: true })).toHaveCount(
    0,
  );
  await expect(production.getByText(/自动分配/)).toBeVisible();
  await expect(confirm).toBeEnabled();

  await production.getByText("手动选择音色", { exact: true }).click();
  const voice = production.getByRole("region", {
    name: `${speaker}的音色`,
    exact: true,
  });
  await voice.getByText(`为${speaker}保存新音色`, { exact: true }).click();
  await expect(voice.getByLabel("供应商音色", { exact: true })).toBeVisible();
  const previousChecks = preflightScripts.length;
  await page.getByRole("button", { name: "模型服务配置", exact: true }).click();
  const services = page.getByRole("dialog").filter({
    has: page.getByRole("heading", { name: "模型与服务", exact: true }),
  });
  await services.getByRole("radio", { name: "语音服务", exact: true }).click();
  await services
    .getByRole("radio", { name: "OpenAI Audio", exact: true })
    .click();
  await services
    .getByLabel("模型 ID", { exact: true })
    .fill("custom-browser-tts");
  await services
    .getByLabel("API Key", { exact: true })
    .fill("synthetic-voice-key");
  await services
    .getByRole("button", { name: "保存此服务", exact: true })
    .click();
  await expect(services.getByRole("status")).toContainText("已保存到当前账号");
  await services
    .getByRole("button", { name: "关闭模型配置", exact: true })
    .click();
  await expect
    .poll(() => preflightScripts.length)
    .toBeGreaterThan(previousChecks);
  await voice.getByLabel("供应商音色", { exact: true }).click();
  await page.getByRole("option", { name: "新模型音色", exact: true }).click();
  await voice
    .getByRole("button", { name: "保存新音色版本", exact: true })
    .click();
  await expect(voice).toHaveCount(0);
  await expect(confirm).toBeEnabled();
  await confirm.click();
  const progress = page.getByRole("region", {
    name: "短剧制作进度",
    exact: true,
  });
  const stages = progress.getByRole("list", {
    name: "自动制作阶段",
    exact: true,
  });
  const currentStage = stages.locator('[aria-current="step"]');
  const delivery = progress.getByRole("link", {
    name: "播放或下载成片",
    exact: true,
  });
  await expect(progress).toContainText("正在规划制作");
  await expect(stages.getByRole("listitem")).toHaveText([
    /规划/,
    /美术/,
    /分镜/,
    /配音/,
    /镜头视频/,
    /成片合成/,
  ]);
  await expect(currentStage).toContainText("规划");
  await expect(delivery).toHaveCount(0);
  expect(preflightScripts).toContain(scripts[0].id);
  expect(
    preflightScripts.filter((id) => id === savedScriptId).length,
  ).toBeGreaterThanOrEqual(2);
  expect(submissions).toEqual([
    {
      body: {
        script_version_id: savedScriptId,
        generated_media_rights_confirmed: true,
        impact_digest: expect.stringMatching(/^[a-f0-9]{64}$/),
      },
      key: expect.stringMatching(/^[a-f0-9-]{36}$/),
    },
  ]);
  expect(approvals).toEqual([]);

  deliveryId = crypto.randomUUID();
  await page.reload();
  await expect(stages.getByText("已完成", { exact: true })).toHaveCount(6);
  await expect(currentStage).toHaveCount(0);
  await expect(delivery).toHaveAttribute(
    "href",
    `${episodePath}?view=render&delivery=${deliveryId}`,
  );
  await expect(progress).toContainText(
    "镜头 2、4 使用了静帧。可在镜头页单独补拍。",
  );
  preview = true;
  await page.reload();
  await expect(
    progress.getByRole("link", { name: "播放或下载预览" }),
  ).toHaveAttribute(
    "href",
    `${episodePath}?view=render&delivery=${deliveryId}`,
  );
  await expect(delivery).toHaveCount(0);
  await expect(progress).toContainText("请在镜头页补拍动态画面后再正式导出。");
  expect(submissions).toHaveLength(1);
});

test("短剧进度显示美术失败阶段和既有设计复用结果", async ({ page }) => {
  const { episodeApi, episodePath } = await createEpisode(page);
  const failedRun = crypto.randomUUID();
  const originalScript = crypto.randomUUID();
  const activeRun = crypto.randomUUID();
  const progressApi = `**${episodeApi}/short-drama`;
  let reuseDesign = false;
  let failure: {
    phase: string;
    code: string;
    detail?: string;
    task?: { family: string; id: string };
  } = { phase: "ART", code: "ART_REUSE_STALE" };
  await page.route(progressApi, (route) =>
    route.fulfill({
      json: {
        run_id: reuseDesign ? activeRun : failedRun,
        script_version_id: originalScript,
        status: reuseDesign ? "RUNNING" : "FAILED",
        phase: reuseDesign ? "STORYBOARD" : "FAILED",
        error_code: reuseDesign ? null : failure.code,
        issue: reuseDesign ? null : failure,
        revision: 1,
        created_at: "2026-11-01T00:00:00Z",
        art_outcome: "REUSED",
      },
    }),
  );

  await Promise.all([
    page.waitForResponse(progressApi),
    page.goto(episodePath),
  ]);
  const progress = page.getByRole("region", { name: "短剧制作进度" });
  const stages = progress.getByRole("list", { name: "自动制作阶段" });
  await expect(progress).toContainText("制作失败 · 美术设计");
  await expect(progress).not.toContainText("沿用的美术设计或参考资料已变化");
  await expect(
    progress.getByRole("link", { name: "查看原任务" }),
  ).toHaveAttribute("href", `${episodePath}?view=tasks&run=${failedRun}`);
  await expect(stages.locator('[data-state="stopped"]')).toContainText("美术");
  await expect(stages.getByText("已沿用现有美术设计")).toHaveCount(0);

  failure = { phase: "ART", code: "ART_RETRY_CONSTRAINT_CONFLICT" };
  await Promise.all([page.waitForResponse(progressApi), page.reload()]);
  await expect(progress.getByRole("alert")).toContainText(
    "美术方案已自动修正 3 次，仍与项目的设计要求冲突。",
  );
  await expect(progress.getByRole("button", { name: /重试/ })).toHaveCount(0);

  failure = { phase: "STORYBOARD", code: "DIRECTOR_SCENE_DIALOGUE" };
  await Promise.all([page.waitForResponse(progressApi), page.reload()]);
  await expect(stages.locator('[data-state="stopped"]')).toContainText("分镜");
  await expect(progress.getByRole("alert")).toContainText(
    "分镜已自动修正 3 次，仍混入了其他场景的台词。",
  );
  await expect(progress).not.toContainText(failure.code);
  await expect(progress.getByRole("button", { name: /重试/ })).toHaveCount(0);

  const directorId = crypto.randomUUID();
  const detail = "分镜规划：模型的完成状态与提交的计划或待确认问题不一致。";
  failure = {
    phase: "STORYBOARD",
    code: "GATEWAY_INVALID_RESPONSE",
    detail,
    task: { family: "WORKFLOW", id: directorId },
  };
  await Promise.all([page.waitForResponse(progressApi), page.reload()]);
  await expect(progress.getByRole("alert")).toContainText(detail);
  await expect(progress).not.toContainText("清理历史任务");
  await expect(
    progress.getByRole("link", { name: "返回原剧本" }),
  ).toHaveAttribute(
    "href",
    `${episodePath}?view=list&node=script:${originalScript}`,
  );
  await expect(progress).not.toContainText(failure.code);
  await expect(
    progress.getByRole("link", { name: "查看原任务" }),
  ).toHaveAttribute("href", `${episodePath}?view=tasks&run=${directorId}`);

  reuseDesign = true;
  await Promise.all([page.waitForResponse(progressApi), page.reload()]);
  await expect(
    stages.getByRole("listitem").filter({ hasText: "已沿用现有美术设计" }),
  ).toHaveAttribute("data-state", "done");
  await expect(stages.locator('[aria-current="step"]')).toContainText("分镜");
  await expect(progress.getByRole("alert")).toHaveCount(0);
});

for (const { phase, code, message } of [
  {
    phase: "STORYBOARD",
    code: "SHORT_DRAMA_SPECIALIST_BLOCKED",
    message: "该阶段需要人工确认或补充信息，请查看原任务了解详情。",
  },
  {
    phase: "AUDIO",
    code: "GATEWAY_PROVIDER_ACCESS_DENIED",
    message: "模型供应商拒绝访问，请检查所选模型的使用权限和服务配置。",
  },
  {
    phase: "AUDIO",
    code: "SHORT_DRAMA_TTS_FAILED",
    message: "自动配音未能生成可用结果，请查看原任务并核对语音模型配置。",
  },
]) {
  test(`短剧进度解释 ${code} 且不显示错误代码`, async ({ page }) => {
    const { episodeApi, episodePath } = await createEpisode(page);
    const runId = crypto.randomUUID();
    await page.route(`**${episodeApi}/short-drama`, (route) =>
      route.fulfill({
        json: {
          run_id: runId,
          status: "FAILED",
          phase: "FAILED",
          stopped_phase: phase,
          error_code: code,
          issue: { phase, code },
          created_at: "2026-11-01T00:00:00Z",
        },
      }),
    );
    await page.goto(episodePath);
    const progress = page.getByRole("region", { name: "短剧制作进度" });
    await expect(progress.getByRole("alert")).toContainText(message);
    await expect(progress).not.toContainText(code);
  });
}

test("短剧进度显示失败阶段、等待模型及原任务入口", async ({ page }) => {
  const { episodeApi, episodePath } = await createEpisode(page);
  const runId = crypto.randomUUID();
  const generationId = crypto.randomUUID();
  let issue = {
    phase: "SHOTS",
    code: "SHORT_DRAMA_FIRST_FRAME_UNSUPPORTED",
    detail: " \n ",
    service_kind: "VIDEO",
    supplier: "示例供应商",
    model: "test-video",
    task: { id: generationId, family: "GENERATION" },
  };
  let reconciling = false;
  await page.route(`**${episodeApi}/short-drama`, (route) =>
    route.fulfill({
      json: {
        run_id: runId,
        status: reconciling ? "RUNNING" : "FAILED",
        phase: reconciling ? "RECONCILING" : "FAILED",
        error_code: reconciling ? null : issue.code,
        issue,
        created_at: "2026-11-01T00:00:00Z",
      },
    }),
  );

  await page.goto(episodePath);
  const progress = page.getByRole("region", {
    name: "短剧制作进度",
    exact: true,
  });
  const diagnosis = progress.getByRole("alert");
  await expect(progress).toContainText("制作失败 · 镜头制作");
  await expect(diagnosis).toContainText("清理历史任务后重新开始");
  await expect(progress).not.toContainText("示例供应商");
  await expect(progress).not.toContainText("不支持使用镜头照片作为首帧");
  const stages = progress.getByRole("list", { name: "自动制作阶段" });
  await expect(stages.locator('[data-state="stopped"]')).toContainText(
    "镜头视频",
  );
  await expect(stages.locator('[data-state="done"]')).toHaveCount(0);

  issue = {
    ...issue,
    code: "VIDEO_OUTPUT_MISMATCH",
    detail: "镜头 3：画面出现文字气泡与主体裁切",
  };
  await page.reload();
  await expect(progress).toContainText("制作失败 · 镜头制作");
  await expect(progress).not.toContainText(issue.detail);
  const originalTask = progress.getByRole("link", { name: "查看原任务" });
  await expect(originalTask).toHaveAttribute(
    "href",
    `${episodePath}?view=tasks&generation_job=${generationId}`,
  );

  issue = {
    ...issue,
    code: "SHORT_DRAMA_VISUAL_RETRY_EXHAUSTED",
    detail:
      "角色 女主 的定妆图 在重试后仍未通过画面检查（定妆构图、形体或画风不符合设定）",
  };
  await page.reload();
  await expect(diagnosis).toContainText(issue.detail);
  await expect(diagnosis).not.toContainText("示例供应商");
  await expect(diagnosis).not.toContainText(issue.code);
  await expect(originalTask).toHaveAttribute(
    "href",
    `${episodePath}?view=tasks&generation_job=${generationId}`,
  );

  issue = { ...issue, code: "SHORT_DRAMA_VISUAL_RESULT_UNKNOWN", detail: "" };
  reconciling = true;
  await page.reload();
  await expect(progress).toContainText("正在等待模型结果");
  await expect(diagnosis).toHaveCount(0);
  await expect(
    progress.getByRole("link", { name: "前往任务与审核" }),
  ).toHaveCount(0);

  reconciling = false;
  await page.reload();
  await expect(progress).toContainText("制作失败 · 镜头制作");
  await expect(originalTask).toBeVisible();
  await expect(
    progress.getByRole("link", { name: "前往任务与审核" }),
  ).toBeVisible();

  issue = {
    ...issue,
    code: "ACCOUNT_BALANCE_INSUFFICIENT",
    detail: "账户余额不足。",
  };
  await page.reload();
  await expect(progress).toContainText("制作失败 · 镜头制作");
  await expect(originalTask).toBeVisible();
  await expect(
    progress.getByRole("button", { name: "充值后继续制作" }),
  ).toHaveCount(0);
});

test("短剧显示媒体处理状态，清理失败任务后可正常显示下一次制作", async ({
  page,
}) => {
  const { episodeApi, episodePath } = await createEpisode(page);
  const runId = crypto.randomUUID();
  const generationId = crypto.randomUUID();
  const nextRunId = crypto.randomUUID();
  const errorCode = "MEDIA_VALIDATION_TIMEOUT";
  const cutoff = "2026-11-01T00:00:10Z";
  let state: "VALIDATING" | "RETRY_WAIT" | "FAILED" = "VALIDATING";
  let nextRun = false;
  let cleanups = 0;
  await page.route(`**${episodeApi}/short-drama`, (route) => {
    if (nextRun) {
      return route.fulfill({
        json: {
          run_id: nextRunId,
          status: "RUNNING",
          phase: "PLANNING",
          error_code: null,
          issue: null,
          created_at: "2026-11-01T00:00:11Z",
        },
      });
    }
    const failed = state === "FAILED";
    const firstAttempt = state === "VALIDATING";
    return route.fulfill({
      json: {
        run_id: runId,
        status: failed ? "FAILED" : "RUNNING",
        phase: failed ? "FAILED" : "AUDIO",
        error_code: failed ? errorCode : null,
        issue: failed
          ? {
              phase: "AUDIO",
              code: errorCode,
              task: { id: generationId, family: "GENERATION" },
            }
          : null,
        created_at: "2026-11-01T00:00:00Z",
        media_processing: {
          kind: "AUDIO",
          state,
          generated: 3,
          total: 3,
          completed: 1,
          retry_count: failed ? 3 : firstAttempt ? 0 : 1,
          max_retries: 3,
          item_label: "第 2 条配音",
          error_code: firstAttempt ? null : errorCode,
        },
      },
    });
  });
  await page.route(`**${episodeApi}/task-cleanup`, (route) => {
    if (route.request().method() === "GET") {
      return route.fulfill({
        json: {
          runs: 0,
          media: 0,
          submitted_media_count: 0,
          token: "preview-token",
        },
      });
    }
    expect(route.request().postDataJSON()).toEqual({
      token: "preview-token",
      cancel_pending: false,
    });
    cleanups++;
    return route.fulfill({ json: { history_after: cutoff } });
  });

  await page.goto(episodePath);
  const progress = page.getByRole("region", { name: "短剧制作进度" });
  await expect(progress).toContainText("正在处理配音");
  await expect(progress).not.toContainText("第 2 条配音");
  await expect(progress).not.toContainText("1/3");

  state = "RETRY_WAIT";
  await page.reload();
  await expect(progress).toContainText("正在重新处理");
  await expect(progress).not.toContainText("本地媒体校验超时");
  await expect(progress).not.toContainText("1/3");

  state = "FAILED";
  await page.reload();
  const diagnosis = progress.getByRole("alert");
  await expect(progress).toContainText("制作失败 · 对白和音效");
  await expect(diagnosis).toContainText("清理历史任务后重新开始");
  await expect(progress).not.toContainText("本地媒体校验超时");
  await expect(progress).not.toContainText("第 2 条配音");
  await expect(
    progress.getByRole("link", { name: "查看原任务" }),
  ).toHaveAttribute(
    "href",
    `${episodePath}?view=tasks&generation_job=${generationId}`,
  );
  await expect(progress.getByRole("button", { name: /重试|恢复/ })).toHaveCount(
    0,
  );
  await progress.getByRole("link", { name: "前往任务与审核" }).click();
  await page.getByRole("button", { name: "一键清理历史任务" }).click();
  await expect(page.getByText("历史任务已清理。")).toBeVisible();
  await expect(progress).toHaveCount(0);
  expect(cleanups).toBe(1);

  await page.reload();
  await expect(page.getByText("历史任务已清理。")).toBeVisible();
  await expect(progress).toHaveCount(0);
  nextRun = true;
  await page.reload();
  await expect(progress).toContainText("正在规划制作");
});
