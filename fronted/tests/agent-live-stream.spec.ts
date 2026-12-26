import { expect, test } from "@playwright/test";
import { closeDirectory } from "./workspace-helpers";

test("制片实时委派编剧、工具和用量更新，插话通过同源代理排队", async ({
  page,
}) => {
  const auth = await page.request.post("/api/v1/auth/register", {
    data: {
      email: `crew-${crypto.randomUUID()}@example.test`,
      password: "crew-test-password",
      display_name: "剧组验收",
    },
  });
  expect(auth.status()).toBe(201);
  const headers = {
    Authorization: `Bearer ${(await auth.json()).access_token}`,
  };
  const project = await (
    await page.request.post("/api/v1/projects", {
      headers,
      data: {
        name: "纸船剧组",
        story_settings: {
          target_episode_count: 2,
          default_episode_duration_ms: 30000,
        },
      },
    })
  ).json();
  const episode = await (
    await page.request.post(`/api/v1/projects/${project.id}/episodes`, {
      headers,
      data: { episode_no: 1, title: "纸船归途" },
    })
  ).json();
  await page.goto(`/projects/${project.id}/episodes/${episode.id}?view=tasks`);
  await closeDirectory(page);
  await page.getByText("高级：手动交互式制片", { exact: true }).click();
  await page
    .getByLabel("生产目标", { exact: true })
    .fill("实时剧组验收：委派编剧检查纸船线索");
  const accepted = page.waitForResponse(
    (response) =>
      response.url().endsWith("/producer-runs") &&
      response.request().method() === "POST",
  );
  const connected = page.waitForResponse(
    (response) => response.url().endsWith("/agent-stream") && response.ok(),
  );
  await page.getByRole("button", { name: "发起生产计划", exact: true }).click();
  const { run_id } = await (await accepted).json();
  const path = `/api/v1/runs/${run_id}`;
  const response = await connected;
  expect(new URL(response.url()).pathname).toBe(path + "/agent-stream");
  expect(response.headers()["content-type"]).toContain("text/event-stream");
  expect(
    response.request().headers().authorization?.startsWith("Bearer "),
  ).toBe(true);
  const panel = page
    .locator(`#run-${run_id}`)
    .getByRole("region", { name: "实时剧组活动" });
  await expect(panel.locator('[data-variant="secondary"]')).toHaveText("制片");
  await expect(panel.getByLabel("委派任务")).toContainText("编剧 · 执行中", {
    timeout: 15000,
  });
  await expect(panel.getByLabel("近期工具调用")).toContainText(
    "delegate_agent",
  );
  await expect(panel.getByText("输入 20", { exact: true })).toBeVisible();
  await expect(panel.getByText("输出 10", { exact: true })).toBeVisible();
  const text = "保持雨夜氛围，减少旁白。";
  const input = panel.getByLabel("插话指导（Steer）");
  await input.fill(text);
  const receipt = page.waitForResponse(
    (response) => new URL(response.url()).pathname === path + "/steer",
  );
  await panel.getByRole("button", { name: "发送指导" }).click();
  const sent = await receipt;
  expect(sent.request().method()).toBe("POST");
  expect(sent.request().headers().authorization?.startsWith("Bearer ")).toBe(
    true,
  );
  expect(sent.request().postDataJSON()).toEqual({ text });
  expect(sent.status()).toBe(202);
  await expect(panel.getByText("指导已排队")).toBeVisible();
  await expect(panel.getByText("制片已收到指导")).toBeVisible();
  await expect(input).toHaveValue("");
  await expect(panel).not.toContainText(text);
  // The producer stays RUNNING while its agent waits for a human decision.
  const progress = page.getByRole("region", { name: "Producer 生产进度" });
  await expect(progress.getByText("继续制作吗？", { exact: true })).toBeVisible(
    {
      timeout: 20000,
    },
  );
  await expect(panel.getByLabel("委派任务")).toContainText("编剧 · 已完成");
  await expect(panel.getByText("输入 60", { exact: true })).toBeVisible();
  await progress
    .getByRole("button", { name: "停止本次创作", exact: true })
    .click();
  await expect(progress.getByText("已取消", { exact: true })).toBeVisible({
    timeout: 20000,
  });
  await expect(panel).toBeHidden({ timeout: 20000 });
});
