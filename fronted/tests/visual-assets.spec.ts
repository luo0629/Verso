import { test, expect, type Page } from "@playwright/test";
import {
  chooseProject,
  openDirectory,
  openWorkspacePanels,
} from "./workspace-helpers";

async function createAssetProject(page: Page) {
  const response = await page.request.post("/api/v1/auth/register", {
    data: {
      email: `asset-${crypto.randomUUID()}@example.com`,
      password: "asset-directory-test-password",
      display_name: "资产验收",
    },
  });
  expect(response.status()).toBe(201);
  const owner = await response.json();
  const headers = { Authorization: "Bearer " + owner.access_token };
  const created = await page.request.post("/api/v1/projects", {
    headers,
    data: { name: "视觉资产项目" },
  });
  expect(created.status()).toBe(201);
  const project = await created.json();
  return { headers, project, path: `/api/v1/projects/${project.id}/assets` };
}

async function setup(page: Page) {
  const fixture = await createAssetProject(page);
  await page.goto("/");
  await openWorkspacePanels(page);
  await page.getByRole("button", { name: "视觉资产", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "视觉资产", exact: true }),
  ).toBeVisible();
  return fixture;
}
const save = (page: Page) =>
  page.getByRole("button", { name: "保存视觉资产", exact: true });

const versionPng =
  "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAMCAIAAADQ/GvKAAAAFUlEQVR4nGNkYPjPgA0wYRVlGMkSADciARf1YEhDAAAAAElFTkSuQmCC";
async function fillImageImport(
  page: Page,
  image = Buffer.from(versionPng, "base64"),
) {
  await page
    .getByRole("button", { name: "导入新图片版本", exact: true })
    .click();
  await page.getByLabel("版本图片", { exact: true }).setInputFiles({
    name: "scene.png",
    mimeType: "image/png",
    buffer: image,
  });
  await page
    .getByLabel("图片来源说明", { exact: true })
    .fill("自行绘制的验收图");
  await page
    .getByLabel("图片使用权说明", { exact: true })
    .fill("拥有测试图片使用权");
  await page
    .getByRole("checkbox", {
      name: "我确认拥有此图片的使用权并同意保存到项目私有目录",
    })
    .check();
}

test("ASSET-05：超过原1MiB限制的PNG可保存并按原始字节读取", async ({
  page,
}) => {
  const { path, headers } = await setup(page);
  const encoded = await page.evaluate(() => {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 1024;
    const context = canvas.getContext("2d")!;
    const pixels = context.createImageData(1024, 1024);
    let seed = 193;
    for (let index = 0; index < pixels.data.length; index += 4) {
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      pixels.data[index] = seed >>> 24;
      pixels.data[index + 1] = seed >>> 16;
      pixels.data[index + 2] = seed >>> 8;
      pixels.data[index + 3] = 255;
    }
    context.putImageData(pixels, 0, 0);
    return canvas.toDataURL("image/png").split(",")[1];
  });
  const original = Buffer.from(encoded, "base64");
  expect(original.length).toBeGreaterThan(1024 * 1024);
  await create(page, "大图片版本场景", "场景");
  await fillImageImport(page, original);
  await page
    .getByRole("button", { name: "保存新候选版本", exact: true })
    .click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  const details = page.getByLabel("精确资产版本详情", { exact: true });
  await expect(details).toContainText("1024×1024");
  const asset = (await (await page.request.get(path, { headers })).json())[0];
  const versionPath = `${path}/${asset.id}/versions`;
  const version = (
    await (await page.request.get(versionPath, { headers })).json()
  )[0];
  expect(version.media.byte_size).toBe(original.length);
  const response = await page.request.get(
    `${versionPath}/${version.id}/image`,
    { headers },
  );
  expect(response.status()).toBe(200);
  expect((await response.body()).equals(original)).toBe(true);
});

test("ASSET-05：真实原图版本、人工批准、归档历史和精确回执", async ({
  page,
}, testInfo) => {
  const { path, headers } = await setup(page);
  await create(page, "图片版本场景", "场景");
  await fillImageImport(page);
  await page
    .getByRole("button", { name: "保存新候选版本", exact: true })
    .click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  const details = page.getByLabel("精确资产版本详情", { exact: true });
  await expect(details.getByRole("heading", { name: /^版本 v/ })).toContainText(
    "版本 v1 · 候选草稿",
  );
  await expect(
    details.getByRole("img", { name: "精确资产版本原图" }),
  ).toBeVisible();
  await details.getByText("来源与使用权", { exact: true }).click();
  await expect(
    details.getByText("scene.png · 8×12 · 78 字节", { exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "提交版本审核", exact: true }).click();
  await expect(details.getByRole("heading", { name: /^版本 v/ })).toContainText(
    "待人工审核",
  );
  await page.getByRole("button", { name: "批准此版本", exact: true }).click();
  await expect(details.getByRole("heading", { name: /^版本 v/ })).toContainText(
    "已批准",
  );
  const row = (await (await page.request.get(path, { headers })).json())[0];
  const versionPath = path + "/" + row.id + "/versions";
  const first = (
    await (await page.request.get(versionPath, { headers })).json()
  )[0];
  expect(first.status).toBe("APPROVED");
  expect(row.current_version_id).toBeNull();
  const image = await page.request.get(
    versionPath + "/" + first.id + "/image",
    { headers },
  );
  expect((await image.body()).equals(Buffer.from(versionPng, "base64"))).toBe(
    true,
  );
  await page.getByRole("button", { name: "归档此版本", exact: true }).click();
  await expect(details.getByRole("heading", { name: /^版本 v/ })).toContainText(
    "已归档",
  );
  await expect(details.getByRole("img")).toBeVisible();
  await page
    .getByRole("button", { name: "恢复归档前状态", exact: true })
    .click();
  await expect(details.getByRole("heading", { name: /^版本 v/ })).toContainText(
    "已批准",
  );
  await fillImageImport(page);
  await page
    .getByRole("button", { name: "保存新候选版本", exact: true })
    .click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(details.getByRole("heading", { name: /^版本 v/ })).toContainText(
    "版本 v2 · 候选草稿",
  );
  await page
    .getByRole("button", { name: "查看资产版本 v1 · 已批准", exact: true })
    .click();
  await expect(details.getByRole("heading", { name: /^版本 v/ })).toContainText(
    "版本 v1 · 已批准",
  );
  await page.screenshot({
    path: testInfo.outputPath("asset-versions-desktop.png"),
    fullPage: true,
  });
  await details.getByRole("img").scrollIntoViewIfNeeded();
  await page.screenshot({
    path: testInfo.outputPath("asset-versions-preview-desktop.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: testInfo.outputPath("asset-versions-mobile.png"),
    fullPage: true,
  });
  await details.getByRole("img").scrollIntoViewIfNeeded();
  await page.screenshot({
    path: testInfo.outputPath("asset-versions-preview-mobile.png"),
    fullPage: true,
  });
  await page.reload();
  await openWorkspacePanels(page);
  await page.getByRole("button", { name: "视觉资产", exact: true }).click();
  await page
    .getByRole("button", { name: "场景 · 图片版本场景", exact: true })
    .click();
  await page
    .getByRole("button", { name: "查看资产版本 v1 · 已批准", exact: true })
    .click();
  await expect(details.getByRole("img")).toBeVisible();
  expect(
    (
      await (
        await page.request.get(versionPath + "/" + first.id, { headers })
      ).json()
    ).checksum,
  ).toBe(first.checksum);
});

test("ASSET-05：未知提交结果幂等重放、状态冲突保留说明和图片失败重试", async ({
  page,
}) => {
  const { path, headers } = await setup(page);
  await create(page, "重试版本");
  await fillImageImport(page);
  let dropped = false;
  await page.route("**/assets/*/versions", async (route) => {
    if (route.request().method() === "POST" && !dropped) {
      dropped = true;
      const response = await route.fetch();
      expect(response.status()).toBe(201);
      await route.abort();
    } else await route.continue();
  });
  await page
    .getByRole("button", { name: "保存新候选版本", exact: true })
    .click();
  await expect(page.getByRole("dialog").getByRole("alert")).toBeVisible();
  await expect(page.getByLabel("图片来源说明", { exact: true })).toHaveValue(
    "自行绘制的验收图",
  );
  await page
    .getByRole("button", { name: "保存新候选版本", exact: true })
    .click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  const row = (await (await page.request.get(path, { headers })).json())[0];
  const versionPath = path + "/" + row.id + "/versions";
  const versions = await (
    await page.request.get(versionPath, { headers })
  ).json();
  expect(versions).toHaveLength(1);
  const version = versions[0];
  await page.getByLabel("版本状态说明", { exact: true }).fill("本地审核草稿");
  const changed = await page.request.patch(
    versionPath + "/" + version.id + "/state",
    {
      headers,
      data: { expected_revision: 0, status: "READY_FOR_REVIEW" },
    },
  );
  expect(changed.status()).toBe(200);
  await page.getByRole("button", { name: "提交版本审核", exact: true }).click();
  await expect(
    page.getByRole("alert").and(page.locator('[data-slot="alert"]')),
  ).toContainText("资产版本状态已改变");
  await expect(page.getByLabel("版本状态说明", { exact: true })).toHaveValue(
    "本地审核草稿",
  );
  await page.getByRole("button", { name: "刷新资产版本", exact: true }).click();
  let imageAvailable = false;
  await page.route("**/versions/*/image", async (route) => {
    if (!imageAvailable) {
      await route.fulfill({
        status: 503,
        contentType: "application/json",
        body: JSON.stringify({
          error: { code: "TEST_UNAVAILABLE", message: "测试图片暂不可读" },
        }),
      });
    } else await route.continue();
  });
  // Remount the exact preview to exercise a failed authenticated GET and a GET-only retry.
  await fillImageImport(page);
  await page.getByRole("button", { name: "取消", exact: true }).click();
  await page
    .getByRole("button", { name: "放弃导入并关闭", exact: true })
    .click();
  await page.reload();
  await openWorkspacePanels(page);
  await page.getByRole("button", { name: "视觉资产", exact: true }).click();
  await page
    .getByRole("button", { name: "角色 · 重试版本", exact: true })
    .click();
  await page
    .getByRole("button", { name: "查看资产版本 v1 · 待人工审核", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: "重试读取图片", exact: true }),
  ).toBeVisible();
  imageAvailable = true;
  await page.getByRole("button", { name: "重试读取图片", exact: true }).click();
  await expect(
    page.getByRole("img", { name: "精确资产版本原图" }),
  ).toBeVisible();
});

test("ASSET-04：场景与关键道具设定真实持久化、冲突及移动端", async ({
  page,
}, testInfo) => {
  const { path, headers } = await setup(page);
  await create(page, "书房", "场景");
  await page.getByRole("button", { name: "编辑场景设定", exact: true }).click();
  for (const [name, value] of [
    ["空间布局", "东窗西门"],
    ["时间段", "雨夜"],
    ["灯光", "暖台灯"],
    ["场景配色", "蓝灰"],
    ["环境描述", "安静书房"],
  ])
    await page.getByLabel(name, { exact: true }).fill(value);
  await page.getByRole("button", { name: "保存设定", exact: true }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByText("东窗西门", { exact: true })).toBeVisible();
  await create(page, "铜钥匙", "道具");
  await page.getByRole("button", { name: "编辑道具设定", exact: true }).click();
  await page.getByLabel("关键道具外观", { exact: true }).fill("磨损铜钥匙");
  await page.getByLabel("剧情状态", { exact: true }).fill("缺一齿，已交给主角");
  await page.getByRole("button", { name: "保存设定", exact: true }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  const rows = await (await page.request.get(path, { headers })).json();
  const prop = rows.find(
    (row: { asset_type: string }) => row.asset_type === "PROP",
  );
  expect(prop.prop_profile).toEqual({
    appearance: "磨损铜钥匙",
    story_state: "缺一齿，已交给主角",
    holder: null,
  });
  await page.reload();
  await openWorkspacePanels(page);
  await page.getByRole("button", { name: "视觉资产", exact: true }).click();
  await page
    .getByRole("button", { name: "道具 · 铜钥匙", exact: true })
    .click();
  await expect(page.getByText("磨损铜钥匙", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "编辑道具设定", exact: true }).click();
  await page.getByLabel("剧情状态", { exact: true }).fill("本地草稿");
  expect(
    (
      await page.request.put(path + "/" + prop.id, {
        headers,
        data: { name: "远端钥匙", expected_revision: 1 },
      })
    ).status(),
  ).toBe(200);
  await page.getByRole("button", { name: "保存设定", exact: true }).click();
  await expect(
    page.getByRole("alert").and(page.locator('[data-slot="alert"]')),
  ).toContainText("资产已被修改");
  await expect(page.getByLabel("剧情状态", { exact: true })).toHaveValue(
    "本地草稿",
  );
  await page.screenshot({
    path: testInfo.outputPath("scene-prop-desktop.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: testInfo.outputPath("scene-prop-mobile.png"),
    fullPage: true,
  });
});

test("ASSET-03：固定可变特征、服装表情持久化与草稿冲突", async ({
  page,
}, testInfo) => {
  const { path, headers } = await setup(page);
  await create(page, "角色设定验收");
  await page.getByRole("button", { name: "编辑角色设定", exact: true }).click();
  await page.getByLabel("固定特征（每行一项）", { exact: true }).fill("黑发");
  await page
    .getByLabel("允许变化特征（每行一项）", { exact: true })
    .fill("姿势");
  await page.getByLabel("表情（每行一项）", { exact: true }).fill("微笑");
  await page.getByRole("button", { name: "添加可选服装", exact: true }).click();
  await page.getByLabel("服装1名称", { exact: true }).fill("蓝色常服");
  await page.getByLabel("服装1说明", { exact: true }).fill("棉布外套");
  await page.getByRole("combobox", { name: "默认服装", exact: true }).click();
  await page.getByRole("option", { name: "蓝色常服", exact: true }).click();
  await page.getByRole("button", { name: "添加可选服装", exact: true }).click();
  await page.getByLabel("服装2名称", { exact: true }).fill("雨衣");
  await page.getByRole("button", { name: "保存设定", exact: true }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  const row = (await (await page.request.get(path, { headers })).json())[0];
  expect(row.character_profile.fixed_features).toEqual(["黑发"]);
  expect(row.character_profile.outfits.length).toBe(2);
  expect(row.character_profile.default_outfit_id).toBe(
    row.character_profile.outfits[0].id,
  );
  expect(row.current_version_id).toBeNull();
  await page.reload();
  await openWorkspacePanels(page);
  await page.getByRole("button", { name: "视觉资产", exact: true }).click();
  await page
    .getByRole("button", { name: "角色 · 角色设定验收", exact: true })
    .click();
  await expect(
    page.getByText("蓝色常服（默认） · 棉布外套", { exact: true }),
  ).toBeVisible();
  await page.screenshot({
    path: testInfo.outputPath("character-desktop.png"),
    fullPage: true,
  });
  await page.getByRole("button", { name: "编辑角色设定", exact: true }).click();
  await page
    .getByLabel("固定特征（每行一项）", { exact: true })
    .fill("本地草稿");
  const url = path + "/" + row.id + "/character-profile";
  await page.route("**" + url, (route) => route.abort("failed"));
  await page.getByRole("button", { name: "保存设定", exact: true }).click();
  await expect(
    page.getByRole("alert").and(page.locator('[data-slot="alert"]')),
  ).toContainText("网络连接失败");
  await expect(
    page.getByLabel("固定特征（每行一项）", { exact: true }),
  ).toHaveValue("本地草稿");
  await page.unroute("**" + url);
  expect(
    (
      await page.request.put(path + "/" + row.id, {
        headers,
        data: { name: "远端角色", expected_revision: 1 },
      })
    ).status(),
  ).toBe(200);
  await page.getByRole("button", { name: "保存设定", exact: true }).click();
  await expect(
    page.getByRole("alert").and(page.locator('[data-slot="alert"]')),
  ).toContainText("资产已被修改");
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: testInfo.outputPath("character-mobile.png"),
    fullPage: true,
  });
  await page.getByRole("button", { name: "取消", exact: true }).click();
  await expect(
    page.getByText("放弃未保存的设定？", { exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "放弃修改并关闭", exact: true })
    .click();
});
async function create(page: Page, name: string, kind = "角色") {
  await page.getByRole("button", { name: "新建视觉资产", exact: true }).click();
  await page.getByRole("combobox", { name: "资产类型", exact: true }).click();
  await page.getByRole("option", { name: kind, exact: true }).click();
  await page.getByLabel("资产名称", { exact: true }).fill(name);
  await save(page).click();
  await expect(
    page.getByRole("heading", { name: `${name}`, exact: true }),
  ).toHaveAttribute("data-revision", "0");
}

test("ASSET-09：实际剧集场景镜头引用、失败重试和精确版本导航", async ({
  page,
}, testInfo) => {
  const { path, headers, project } = await setup(page);
  await create(page, "实际引用场景", "场景");
  await fillImageImport(page);
  await page
    .getByRole("button", { name: "保存新候选版本", exact: true })
    .click();
  await page.getByRole("button", { name: "提交版本审核", exact: true }).click();
  await page.getByRole("button", { name: "批准此版本", exact: true }).click();
  const asset = (await (await page.request.get(path, { headers })).json())[0];
  const version = (
    await (
      await page.request.get(`${path}/${asset.id}/versions`, { headers })
    ).json()
  )[0];
  const reference = { asset_id: asset.id, asset_version_id: version.id };
  const episodeResponse = await page.request.post(
    `/api/v1/projects/${project.id}/episodes`,
    {
      headers,
      data: { episode_no: 1, title: "引用验收", target_duration_ms: 30000 },
    },
  );
  expect(episodeResponse.status()).toBe(201);
  const episode = await episodeResponse.json();
  const scriptResponse = await page.request.post(
    `/api/v1/episodes/${episode.id}/scripts`,
    {
      headers,
      data: {
        expected_version_no: 0,
        content: {
          title: "引用剧本",
          summary: "实际引用",
          estimated_duration_ms: 30000,
          characters: ["主角"],
          scenes: [
            {
              scene_no: 1,
              title: "实际街道",
              action: "停下",
              scene_asset: reference,
            },
          ],
        },
      },
    },
  );
  expect(scriptResponse.status()).toBe(201);
  const script = await scriptResponse.json();
  expect(
    (
      await page.request.post(
        `/api/v1/episodes/${episode.id}/scripts/${script.id}/review`,
        {
          headers,
          data: { decision: "APPROVE" },
        },
      )
    ).status(),
  ).toBe(200);
  const boardResponse = await page.request.post(
    `/api/v1/episodes/${episode.id}/storyboards`,
    {
      headers,
      data: {
        expected_version_no: 0,
        script_version_id: script.id,
        content: {
          shots: [
            {
              shot_no: 1,
              scene_no: 1,
              duration_ms: 30000,
              visual_description: "街道",
              scene_asset: reference,
            },
          ],
        },
      },
    },
  );
  expect(boardResponse.status()).toBe(201);
  const board = await boardResponse.json();
  const usagePath = "**/assets/*/usage?*";
  await page.route(usagePath, async (route) => {
    await route.fulfill({
      status: 503,
      json: { error: { message: "引用查询暂不可用" } },
    });
  });
  await page.getByRole("button", { name: "查看实际使用", exact: true }).click();
  const usage = page.getByLabel("资产实际使用", { exact: true });
  await expect(usage.getByRole("alert")).toBeVisible();
  await page.unroute(usagePath);
  await usage
    .getByRole("button", { name: "重试加载实际引用", exact: true })
    .click();
  await expect(usage.getByRole("article")).toHaveCount(2);
  await expect(usage).toContainText("第 1 集 · 引用验收");
  await expect(usage).toContainText("场景 1 · 实际街道");
  await expect(usage).toContainText("场景 1 · 镜头 1");
  await expect(usage).toContainText(`引用图片 v${version.version_no}`);
  await expect(usage).toContainText("引用位置：场景资产");
  await expect(usage).not.toContainText(version.id);
  await usage.screenshot({ path: testInfo.outputPath("asset-usage.png") });
  await usage
    .getByRole("link", { name: "打开此内容版本", exact: true })
    .last()
    .click();
  await expect(page).toHaveURL(
    new RegExp(`view=list&node=storyboard%3A${board.id}`),
  );
  await expect(
    page.getByRole("radio", { name: "版本列表", exact: true }),
  ).toHaveAttribute("aria-checked", "true");
});

test("ASSET-10：视觉规范字段、历史锁定、并发草稿和旧入口保护", async ({
  page,
}, testInfo) => {
  const { project, headers } = await setup(page);
  const endpoint = `/api/v1/projects/${project.id}/visual-bible`;
  await page.getByText("项目视觉规范（Visual Bible）", { exact: true }).click();
  const bible = page.getByLabel("项目视觉规范", { exact: true });
  await expect(bible).toContainText("当前视觉规范 v0");
  await bible.getByLabel("画风描述", { exact: true }).fill("水彩第一版");
  await bible.getByLabel("主要配色", { exact: true }).fill("蓝灰");
  await bible
    .getByRole("button", { name: "另存视觉规范新版本", exact: true })
    .click();
  await expect(bible).toContainText("已保存视觉规范 v1");
  await bible
    .getByRole("button", { name: "锁定画风描述", exact: true })
    .click();
  await expect(bible).toContainText("已保存视觉规范 v2");
  await expect(
    bible.getByLabel("画风描述 · 已锁定", { exact: true }),
  ).toBeDisabled();
  const legacy = await page.request.patch(`/api/v1/projects/${project.id}`, {
    headers,
    data: {
      style_guide: { description: "绕过", palette: "蓝灰" },
      expected_visual_version_no: 2,
    },
  });
  expect(legacy.status()).toBe(422);
  const locked = await page.request.patch(`/api/v1/projects/${project.id}`, {
    headers,
    data: {
      visual_bible: {
        expected_version_no: 2,
        creation_key: crypto.randomUUID(),
        fields: { art_style: "绕过" },
      },
    },
  });
  expect(locked.status()).toBe(409);
  await bible.getByLabel("光照原则", { exact: true }).fill("柔光");
  await bible
    .getByRole("button", { name: "另存视觉规范新版本", exact: true })
    .click();
  await expect(bible).toContainText("已保存视觉规范 v3");
  await bible
    .getByRole("button", { name: "查看视觉规范历史", exact: true })
    .click();
  await bible
    .getByRole("button", { name: "查看视觉规范 v1", exact: true })
    .click();
  const historical = bible.getByLabel("精确视觉规范版本", { exact: true });
  await expect(historical.getByRole("heading")).toHaveText("视觉规范 v1");
  await expect(historical).toContainText("画风描述：水彩第一版");
  await expect(historical).toContainText("光照原则：未填写");
  await bible
    .getByRole("button", { name: "解锁画风描述", exact: true })
    .click();
  await expect(bible).toContainText("已保存视觉规范 v4");
  await bible.getByLabel("画风描述", { exact: true }).fill("保留的本机草稿");
  const external = await page.request.post(endpoint + "/versions", {
    headers,
    data: {
      expected_version_no: 4,
      creation_key: crypto.randomUUID(),
      fields: { lighting: "另一编辑改为月光" },
    },
  });
  expect(external.status()).toBe(201);
  await bible
    .getByRole("button", { name: "另存视觉规范新版本", exact: true })
    .click();
  await expect(bible.getByRole("alert")).toContainText("视觉规范已变化");
  await expect(bible.getByLabel("画风描述", { exact: true })).toHaveValue(
    "保留的本机草稿",
  );
  await bible
    .getByRole("button", { name: "刷新规范并保留草稿", exact: true })
    .click();
  await expect(bible).toContainText("当前视觉规范 v5");
  await expect(bible.getByLabel("光照原则", { exact: true })).toHaveValue(
    "另一编辑改为月光",
  );
  await expect(bible.getByLabel("画风描述", { exact: true })).toHaveValue(
    "保留的本机草稿",
  );
  await bible
    .getByRole("button", { name: "另存视觉规范新版本", exact: true })
    .click();
  await expect(bible).toContainText("已保存视觉规范 v6");
  const saved = await (await page.request.get(endpoint, { headers })).json();
  expect(saved.fields.lighting).toBe("另一编辑改为月光");
  expect(saved.fields.art_style).toBe("保留的本机草稿");
  await bible.getByLabel("视觉负面提示词", { exact: true }).fill("不要噪点");
  await page.route(
    "**/visual-bible/versions",
    async (route) => {
      if (route.request().method() === "POST") {
        const response = await route.fetch();
        expect(response.status()).toBe(201);
        await route.abort("failed");
      } else await route.continue();
    },
    { times: 1 },
  );
  await bible
    .getByRole("button", { name: "另存视觉规范新版本", exact: true })
    .click();
  await expect(
    bible.getByRole("button", { name: "重试同一视觉规范请求", exact: true }),
  ).toBeVisible();
  await expect(
    bible.getByLabel("视觉负面提示词", { exact: true }),
  ).toBeDisabled();
  await expect(
    bible.getByRole("button", { name: "国漫 2D 精致动画", exact: true }),
  ).toHaveCount(0);
  await bible
    .getByRole("button", { name: "重试同一视觉规范请求", exact: true })
    .click();
  await expect(bible).toContainText("已保存视觉规范 v7");
  expect(
    (await (await page.request.get(endpoint + "/versions", { headers })).json())
      .length,
  ).toBe(7);
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await bible
    .getByRole("heading", { name: "Visual Bible · 项目视觉规范", exact: true })
    .scrollIntoViewIfNeeded();
  await page.screenshot({
    path: testInfo.outputPath("visual-bible-mobile.png"),
  });
  await page.reload();
  await page.getByText("项目视觉规范（Visual Bible）", { exact: true }).click();
  await expect(bible.getByLabel("画风描述", { exact: true })).toHaveValue(
    "保留的本机草稿",
  );
});

test("漫剧风格预设只填充可编辑草稿，并可在手动修改后另存", async ({ page }) => {
  const { project, headers } = await createAssetProject(page);
  const endpoint = `/api/v1/projects/${project.id}/visual-bible`;
  const initial = await page.request.post(endpoint + "/versions", {
    headers,
    data: {
      expected_version_no: 0,
      creation_key: crypto.randomUUID(),
      fields: { art_style: "锁定的画风", palette: "蓝灰" },
    },
  });
  expect(initial.status()).toBe(201);
  const locked = await page.request.post(endpoint + "/locks", {
    headers,
    data: {
      expected_version_no: 1,
      creation_key: crypto.randomUUID(),
      locked_fields: ["art_style"],
    },
  });
  expect(locked.ok()).toBe(true);

  await page.goto(`/projects/${project.id}?section=assets`);
  await page.getByText("项目视觉规范（Visual Bible）", { exact: true }).click();
  const bible = page.getByLabel("项目视觉规范", { exact: true });
  await expect(bible).toContainText("当前视觉规范 v2");
  const preset = (name: string) =>
    bible.getByRole("button", { name, exact: true });
  const art = bible.getByLabel("画风描述 · 已锁定", { exact: true });
  const line = bible.getByLabel("线条风格", { exact: true });
  const palette = bible.getByLabel("主要配色", { exact: true });
  await expect(art).toBeDisabled();
  await expect(preset("日系赛璐璐动漫")).toBeVisible();
  await expect(preset("厚涂唯美漫剧")).toBeVisible();
  await palette.fill("自定义蓝灰");
  await preset("暗调悬疑漫剧").click();
  const suspenseLine = "简明硬朗的轮廓，用少量细线定出表情与线索";
  await expect(line).toHaveValue(suspenseLine);

  let resumeRefresh!: () => void;
  const refreshPending = new Promise<void>((resolve) => {
    resumeRefresh = resolve;
  });
  await page.route(
    `**${endpoint}`,
    async (route) => {
      await refreshPending;
      await route.continue();
    },
    { times: 1 },
  );
  try {
    await preset("刷新规范并保留草稿").click();
    await expect(preset("国漫 2D 精致动画")).toHaveCount(0);
    await expect(line).toBeDisabled();
  } finally {
    resumeRefresh();
  }
  await expect(preset("国漫 2D 精致动画")).toBeVisible();
  await expect(line).toHaveValue(suspenseLine);

  await preset("国漫 2D 精致动画").click();
  await expect(art).toHaveValue("锁定的画风");
  await expect(line).toHaveValue("清晰细腻的二次元动漫线稿，轮廓干净利落");
  await expect(palette).toHaveValue("自定义蓝灰");
  const unchanged = await (
    await page.request.get(endpoint, { headers })
  ).json();
  expect(unchanged.version_no).toBe(2);
  expect(unchanged.fields.palette).toBe("蓝灰");
  expect(unchanged.fields.line_style).toBe("");

  await line.fill("线稿由我调整");
  await preset("另存视觉规范新版本").click();
  await expect(bible).toContainText("已保存视觉规范 v3");
  const saved = await (await page.request.get(endpoint, { headers })).json();
  expect(saved.locked_fields).toEqual(["art_style"]);
  expect(saved.fields).toMatchObject({
    art_style: "锁定的画风",
    line_style: "线稿由我调整",
    render_style: "统一赛璐璐动画平涂结合细腻光影层次，色彩干净通透",
    palette: "自定义蓝灰",
    composition:
      "电影级动画分镜构图，主体完整清晰居中偏黄金分割，避免主体被边缘裁切",
    negative_prompt:
      expect.stringContaining("禁止画面内出现任何文字、对白气泡"),
  });
});

test("ASSET-08：外部生成声明、参数与历史溯源持久化", async ({ page }) => {
  const { path, headers } = await setup(page);
  await create(page, "来源记录", "场景");
  await fillImageImport(page);
  await page
    .getByRole("checkbox", { name: "此图片由外部模型生成，登记生成来源" })
    .check();
  await page.getByLabel("生成服务", { exact: true }).fill("外部测试服务");
  await page.getByLabel("生成模型", { exact: true }).fill("test-model");
  await page.getByLabel("生成提示词", { exact: true }).fill("蓝色的山谷");
  await page.getByLabel("负面提示词", { exact: true }).fill("模糊");
  await page.getByLabel("提示词版本", { exact: true }).fill("v3");
  await page.getByLabel("生成 seed", { exact: true }).fill("42");
  await page
    .getByLabel("生成参数（每行 名称=值）", { exact: true })
    .fill("steps=20");
  await page
    .getByRole("button", { name: "保存新候选版本", exact: true })
    .click();
  await page.getByText("来源与使用权", { exact: true }).click();
  const provenance = page.getByLabel("版本生成来源", { exact: true });
  await expect(provenance).toContainText("人工声明，未经系统验证");
  await expect(provenance).toContainText("外部测试服务 / test-model");
  await expect(provenance).toContainText("提示词：蓝色的山谷");
  await expect(provenance).toContainText("seed：42");
  await expect(provenance).toContainText("steps：20");
  const row = (await (await page.request.get(path, { headers })).json())[0];
  const records = await (
    await page.request.get(path + "/" + row.id + "/versions", { headers })
  ).json();
  expect(records[0].provenance.generation.prompt_version).toBe("v3");
  await page.reload();
  await page
    .getByRole("button", { name: "场景 · 来源记录", exact: true })
    .click();
  await page
    .getByRole("button", { name: "查看资产版本 v1 · 候选草稿", exact: true })
    .click();
  await page.getByText("来源与使用权", { exact: true }).click();
  await expect(provenance).toContainText("蓝色的山谷");
});

test("ASSET-07：选用锁定、只读、解锁及并发冲突", async ({ page }) => {
  const { path, headers } = await setup(page);
  await create(page, "选用锁", "场景");
  await fillImageImport(page);
  await page
    .getByRole("button", { name: "保存新候选版本", exact: true })
    .click();
  await page.getByRole("button", { name: "提交版本审核", exact: true }).click();
  await page.getByRole("button", { name: "批准此版本", exact: true }).click();
  await page.getByRole("button", { name: "选用此版本", exact: true }).click();
  await page.getByRole("button", { name: "锁定当前选用", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "解锁当前选用", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "导入新图片版本", exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "编辑资产名称", exact: true }),
  ).toBeDisabled();
  const row = (await (await page.request.get(path, { headers })).json())[0];
  expect(row.status).toBe("LOCKED");
  expect(row.lock_version).toBe(2);
  await page.reload();
  await page
    .getByRole("button", { name: "场景 · 选用锁", exact: true })
    .click();
  await page.getByRole("button", { name: "解锁当前选用", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "编辑资产名称", exact: true }),
  ).toBeEnabled();
  const latest = (await (await page.request.get(path, { headers })).json())[0];
  await page.request.post(
    path + "/" + row.id + "/versions/" + row.current_version_id + "/lock",
    {
      headers,
      data: {
        expected_revision: latest.revision,
        expected_lock_version: latest.lock_version,
      },
    },
  );
  await page.getByRole("button", { name: "锁定当前选用", exact: true }).click();
  await expect(
    page.getByRole("alert").and(page.locator('[data-slot="alert"]')),
  ).toContainText("已锁定");
  await page.getByRole("button", { name: "刷新视觉资产", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "解锁当前选用", exact: true }),
  ).toBeVisible();
});

test("ASSET-06：人工选用精确版本、历史另存与重新审核", async ({ page }) => {
  const { path, headers } = await setup(page);
  await create(page, "选用与恢复", "场景");
  await fillImageImport(page);
  await page
    .getByRole("button", { name: "保存新候选版本", exact: true })
    .click();
  const details = page.getByLabel("精确资产版本详情", { exact: true });
  await page.getByRole("button", { name: "提交版本审核", exact: true }).click();
  await page.getByRole("button", { name: "批准此版本", exact: true }).click();
  await expect(details.getByRole("heading", { name: /^版本 v/ })).toContainText(
    "版本 v1 · 已批准",
  );
  const row = (await (await page.request.get(path, { headers })).json())[0];
  const versionPath = path + "/" + row.id + "/versions";
  const first = (
    await (await page.request.get(versionPath, { headers })).json()
  )[0];
  expect(row.current_version_id).toBeNull();
  await page.getByRole("button", { name: "选用此版本", exact: true }).click();
  await expect(
    page.getByText(`当前选用：v${first.version_no}`, { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "归档此版本", exact: true }),
  ).toBeDisabled();
  await page
    .getByLabel("版本状态说明", { exact: true })
    .fill("恢复构图并重新审核");
  await page
    .getByRole("button", { name: "从此版本另存新候选", exact: true })
    .click();
  await expect(details.getByRole("heading", { name: /^版本 v/ })).toContainText(
    "版本 v2 · 候选草稿",
  );
  await expect(details).toContainText("由历史版本另存 · 恢复构图并重新审核");
  await expect(
    page.getByText(`当前选用：v${first.version_no}`, { exact: true }),
  ).toBeVisible();
  await expect(
    details.getByRole("button", { name: "选用此版本", exact: true }),
  ).toHaveCount(0);
  const records = await (
    await page.request.get(versionPath, { headers })
  ).json();
  expect(records[0]).toEqual(first);
  expect(records[1].restored_from_version_id).toBe(first.id);
  await page.reload();
  await page
    .getByRole("button", { name: "场景 · 选用与恢复", exact: true })
    .click();
  await expect(
    page.getByText(`当前选用：v${first.version_no}`, { exact: true }),
  ).toBeVisible();
});

test("ASSET-03：参考图选择控件绑定精确版本并允许人工标准选择", async ({
  page,
}) => {
  const { path, project } = await setup(page);
  await create(page, "参考图角色");
  const assetId = crypto.randomUUID(),
    versionId = crypto.randomUUID();
  // UI contract fixture only; actual reference ownership/status persistence is tested in the backend.
  const referencesPath = "/api/v1/projects/" + project.id + "/reference-images";
  let failed = true;
  await page.route("**" + referencesPath + "?*", (route) =>
    failed
      ? route.abort("failed")
      : route.fulfill({
          json: [
            {
              id: versionId,
              asset_id: assetId,
              asset_name: "已批准参考",
              asset_type: "IMAGE",
              version_no: 7,
              status: "APPROVED",
              stale: false,
            },
          ],
        }),
  );
  await page.getByRole("button", { name: "编辑角色设定", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "重试加载参考图版本", exact: true }),
  ).toBeVisible();
  failed = false;
  await page
    .getByRole("button", { name: "重试加载参考图版本", exact: true })
    .click();
  await page
    .getByRole("combobox", { name: "已有精确图片版本", exact: true })
    .click();
  await page
    .getByRole("option", { name: "已批准参考 · V7 · APPROVED", exact: true })
    .click();
  await page.getByRole("combobox", { name: "参考图用途", exact: true }).click();
  await page.getByRole("option", { name: "初始设定图", exact: true }).click();
  await page.getByLabel("参考图名称", { exact: true }).fill("人工标准正面");
  await page
    .getByRole("button", { name: "添加精确参考图", exact: true })
    .click();
  await expect(
    page.getByText("人工标准正面 · 初始设定图 · 已批准参考 · v7", {
      exact: true,
    }),
  ).toBeVisible();
  await expect(page.getByRole("dialog")).not.toContainText(versionId);
  await page.getByRole("combobox", { name: "标准参考图", exact: true }).click();
  await page.getByRole("option", { name: "人工标准正面", exact: true }).click();
  let payload: Record<string, any> | null = null;
  await page.route("**" + path + "/*/character-profile", (route) => {
    payload = route.request().postDataJSON();
    return route.abort("failed");
  });
  await page.getByRole("button", { name: "保存设定", exact: true }).click();
  await expect(
    page.getByRole("alert").and(page.locator('[data-slot="alert"]')),
  ).toContainText("网络连接失败");
  expect(payload!.profile.images[0].source).toEqual({
    asset_id: assetId,
    asset_version_id: versionId,
  });
  expect(payload!.profile.standard_image_id).toBe(
    payload!.profile.images[0].id,
  );
  await page
    .getByRole("button", { name: "移除参考图 人工标准正面", exact: true })
    .click();
  await expect(
    page.getByRole("combobox", { name: "标准参考图", exact: true }),
  ).toContainText("未指定");
});

test("ASSET-02：来源、外观和声明范围持久化及移动端", async ({
  page,
}, testInfo) => {
  const { headers, path, project } = await setup(page);
  const episode = await page.request.post(
    "/api/v1/projects/" + project.id + "/episodes",
    { headers, data: { episode_no: 1, title: "范围集" } },
  );
  expect(episode.status()).toBe(201);
  await page.getByRole("button", { name: "新建视觉资产", exact: true }).click();
  await page.getByLabel("资产名称", { exact: true }).fill("资料角色");
  await page.getByRole("combobox", { name: "创建来源", exact: true }).click();
  await page.getByRole("option", { name: "人工登记导入", exact: true }).click();
  await page.getByLabel("来源说明", { exact: true }).fill("授权参考登记");
  await save(page).click();
  await page.getByRole("button", { name: "编辑资产资料", exact: true }).click();
  await page.getByLabel("资产简介", { exact: true }).fill("雨中的少年");
  await page.getByLabel("资产标签（逗号分隔）").fill("主角，雨夜");
  await page.getByLabel("发型", { exact: true }).fill("黑色短发");
  await page.getByRole("combobox", { name: "使用范围", exact: true }).click();
  await page.getByRole("option", { name: "指定剧集", exact: true }).click();
  await page.getByRole("checkbox", { name: "第1集 · 范围集" }).click();
  await page.getByRole("button", { name: "保存资产资料", exact: true }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  const row = (await (await page.request.get(path, { headers })).json())[0];
  expect(row.metadata.description).toBe("雨中的少年");
  expect(row.metadata.tags).toEqual(["主角", "雨夜"]);
  expect(row.metadata.usage_scope.episode_ids).toEqual([
    (await episode.json()).id,
  ]);
  expect(row.creation_source).toEqual({
    kind: "IMPORTED",
    note: "授权参考登记",
  });
  expect(row.created_by).toBeTruthy();
  await page.reload();
  await openWorkspacePanels(page);
  await page.getByRole("button", { name: "视觉资产", exact: true }).click();
  await page
    .getByRole("button", { name: "角色 · 资料角色", exact: true })
    .click();
  await expect(page.getByText("黑色短发", { exact: true })).toBeVisible();
  await page.screenshot({
    path: testInfo.outputPath("metadata-desktop.png"),
    fullPage: true,
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole("button", { name: "编辑资产资料", exact: true }).click();
  await expect(page.getByLabel("资产简介", { exact: true })).toHaveValue(
    "雨中的少年",
  );
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: testInfo.outputPath("metadata-mobile.png"),
    fullPage: true,
  });
});

test("ASSET-02：失败保留资料草稿、冲突拒绝覆盖与防重提交", async ({ page }) => {
  const { headers, path } = await setup(page);
  await create(page, "冲突资料");
  const row = (await (await page.request.get(path, { headers })).json())[0];
  const url = path + "/" + row.id + "/metadata";
  await page.getByRole("button", { name: "编辑资产资料", exact: true }).click();
  await page.getByLabel("资产简介", { exact: true }).fill("本地资料");
  await page.route("**" + url, (route) => route.abort("failed"));
  await page.getByRole("button", { name: "保存资产资料", exact: true }).click();
  await expect(
    page.getByRole("alert").and(page.locator('[data-slot="alert"]')),
  ).toContainText("网络连接失败");
  await expect(page.getByLabel("资产简介", { exact: true })).toHaveValue(
    "本地资料",
  );
  await page.unroute("**" + url);
  let puts = 0;
  await page.route("**" + url, async (route) => {
    puts++;
    await new Promise((resolve) => setTimeout(resolve, 200));
    await route.continue();
  });
  await page
    .getByRole("button", { name: "保存资产资料", exact: true })
    .evaluate((button: HTMLButtonElement) => {
      button.click();
      button.click();
    });
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(puts).toBe(1);
  await page.unroute("**" + url);
  await page.getByRole("button", { name: "编辑资产资料", exact: true }).click();
  expect(
    (
      await page.request.put(path + "/" + row.id, {
        headers,
        data: { name: "远程名称", expected_revision: 1 },
      })
    ).status(),
  ).toBe(200);
  await page.getByLabel("资产简介", { exact: true }).fill("过期资料草稿");
  await page.getByRole("button", { name: "保存资产资料", exact: true }).click();
  await expect(
    page.getByRole("alert").and(page.locator('[data-slot="alert"]')),
  ).toContainText("资产已被修改");
  await expect(page.getByLabel("资产简介", { exact: true })).toHaveValue(
    "过期资料草稿",
  );
  await page.getByRole("button", { name: "取消", exact: true }).click();
  await expect(
    page.getByText("放弃未保存的资产资料？", { exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "放弃修改并关闭", exact: true })
    .click();
  expect(
    (await (await page.request.get(path + "/" + row.id, { headers })).json())
      .metadata.description,
  ).toBe("本地资料");
});

test("资产目录：一键清空资产刷新选中项，空目录不提交并可单独恢复", async ({
  page,
}) => {
  await setup(page);
  await create(page, "水彩", "风格");
  const directory = page.getByLabel("视觉资产目录", { exact: true });
  const clear = directory.getByRole("button", { name: "一键清空资产" });
  await clear.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("1 项未锁定资产与历史媒体（风格 1）");
  await dialog.getByRole("button", { name: "确认清空资产" }).click();
  await expect(
    page.getByText("已清空 1 项资产与历史媒体。", { exact: true }),
  ).toBeVisible();
  const heading = page.getByRole("heading", { name: "水彩", exact: true });
  await expect(heading).toBeHidden();
  const archived = directory.getByRole("button", {
    name: "风格 · 水彩（已归档）",
  });
  await expect(archived).toHaveCount(0);

  await clear.click();
  await expect(dialog).toContainText("没有可清空的历史资产");
  await expect(
    dialog.getByRole("button", { name: "确认清空资产" }),
  ).toHaveCount(0);
  await dialog.getByRole("button", { name: "知道了" }).click();
  await directory.getByRole("button", { name: "回收站", exact: true }).click();
  await expect(dialog).toContainText("水彩");
  await dialog.getByRole("button", { name: "恢复", exact: true }).click();
  await expect(dialog).toContainText("回收站为空");
  await page.keyboard.press("Escape");
  await expect(archived).toBeVisible();
  await archived.click();
  await page.getByRole("button", { name: "恢复视觉资产", exact: true }).click();
  await page.getByRole("button", { name: "确认", exact: true }).click();
  await expect(heading).toHaveAttribute("data-revision", "2");
  await expect(
    directory.getByRole("button", { name: "风格 · 水彩", exact: true }),
  ).toBeVisible();
});

test("ASSET-01：四类目录持久化、修改、归档恢复与移动端", async ({
  page,
}, testInfo) => {
  const crashes: string[] = [];
  page.on("pageerror", (error) => crashes.push(error.message));
  const { headers, path } = await setup(page);
  for (const [name, kind] of [
    ["小雨", "角色"],
    ["雨巷", "场景"],
    ["旧信", "道具"],
    ["水彩", "风格"],
  ])
    await create(page, name, kind);
  await page.getByRole("button", { name: "编辑资产名称", exact: true }).click();
  await expect(
    page.getByRole("combobox", { name: "资产类型", exact: true }),
  ).toBeDisabled();
  await page.getByLabel("资产名称", { exact: true }).fill("手绘水彩");
  await save(page).click();
  await expect(
    page.getByRole("heading", { name: "手绘水彩", exact: true }),
  ).toHaveAttribute("data-revision", "1");
  await page.getByRole("button", { name: "归档视觉资产", exact: true }).click();
  await page.getByRole("button", { name: "确认", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "恢复视觉资产", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "编辑资产名称", exact: true }),
  ).toBeDisabled();
  await page.getByRole("button", { name: "恢复视觉资产", exact: true }).click();
  await page.getByRole("button", { name: "确认", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "手绘水彩", exact: true }),
  ).toHaveAttribute("data-revision", "3");
  expect(
    (await (await page.request.get(path, { headers })).json()).length,
  ).toBe(4);
  await page.screenshot({
    path: testInfo.outputPath("visual-assets-desktop.png"),
    fullPage: true,
  });
  await page.reload();
  await openWorkspacePanels(page);
  await page.getByRole("button", { name: "视觉资产", exact: true }).click();
  await page
    .getByRole("button", { name: "风格 · 手绘水彩", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "手绘水彩", exact: true }),
  ).toHaveAttribute("data-revision", "3");
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByLabel("搜索已载入资产", { exact: true }).fill("旧信");
  await expect(
    page.getByRole("button", { name: "道具 · 旧信", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "角色 · 小雨", exact: true }),
  ).toHaveCount(0);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: testInfo.outputPath("visual-assets-mobile.png"),
    fullPage: true,
  });
  expect(crashes).toEqual([]);
});

test("ASSET-01：保存失败保留草稿、双击单次提交与修订冲突", async ({ page }) => {
  const { path, headers } = await setup(page);
  await page.getByRole("button", { name: "新建视觉资产", exact: true }).click();
  await page.getByLabel("资产名称", { exact: true }).fill("保留草稿");
  await page.route("**" + path, (route) =>
    route.request().method() === "POST"
      ? route.abort("failed")
      : route.continue(),
  );
  await save(page).click();
  await expect(
    page.getByRole("alert").and(page.locator('[data-slot="alert"]')),
  ).toContainText("网络连接失败");
  await expect(page.getByLabel("资产名称", { exact: true })).toHaveValue(
    "保留草稿",
  );
  await page.getByRole("button", { name: "取消", exact: true }).click();
  await expect(
    page.getByText("放弃未保存的资产修改？", { exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "继续编辑", exact: true }).click();
  await page.unroute("**" + path);
  let posts = 0;
  await page.route("**" + path, async (route) => {
    if (route.request().method() === "POST") {
      posts++;
      await new Promise((resolve) => setTimeout(resolve, 200));
    }
    await route.continue();
  });
  await save(page).evaluate((button: HTMLButtonElement) => {
    button.click();
    button.click();
  });
  await expect(
    page.getByRole("heading", { name: "保留草稿", exact: true }),
  ).toHaveAttribute("data-revision", "0");
  expect(posts).toBe(1);
  await page.unroute("**" + path);
  const row = (await (await page.request.get(path, { headers })).json())[0];
  await page.getByRole("button", { name: "编辑资产名称", exact: true }).click();
  expect(
    (
      await page.request.put(path + "/" + row.id, {
        headers,
        data: { name: "远程修改", expected_revision: 0 },
      })
    ).status(),
  ).toBe(200);
  await page.getByLabel("资产名称", { exact: true }).fill("本地修改");
  await save(page).click();
  await expect(
    page.getByRole("alert").and(page.locator('[data-slot="alert"]')),
  ).toContainText("资产已被修改");
  await expect(page.getByLabel("资产名称", { exact: true })).toHaveValue(
    "本地修改",
  );
  await page.keyboard.press("Escape");
  await page
    .getByRole("button", { name: "放弃修改并关闭", exact: true })
    .click();
  await page.getByRole("button", { name: "刷新视觉资产", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "远程修改", exact: true }),
  ).toHaveAttribute("data-revision", "1");
});

test("ASSET-01：写入成功后的目录读取失败不重放创建", async ({ page }) => {
  const { path, headers } = await setup(page);
  let posts = 0;
  let created = false;
  await page.route("**" + path + "*", async (route) => {
    if (route.request().method() === "POST") {
      posts++;
      const response = await route.fetch();
      created = true;
      await route.fulfill({ response });
    } else if (created && route.request().method() === "GET")
      await route.abort("failed");
    else await route.continue();
  });
  await create(page, "已写入资产");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(posts).toBe(1);
  await page.unroute("**" + path + "*");
  await page.getByRole("button", { name: "刷新视觉资产", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "角色 · 已写入资产", exact: true }),
  ).toBeVisible();
  expect(
    (await (await page.request.get(path, { headers })).json()).length,
  ).toBe(1);
});

test("ASSET-01：项目归档只读与跨项目页面隔离", async ({ page }) => {
  const { path, headers, project } = await setup(page);
  await create(page, "归档可读");
  const other = await (
    await page.request.post("/api/v1/projects", {
      headers,
      data: { name: "另一个资产项目" },
    })
  ).json();
  // The second project was created outside the UI; reload its directory first.
  await page.reload();
  await openWorkspacePanels(page);
  await chooseProject(page, other);
  await page.getByRole("button", { name: "视觉资产", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "角色 · 归档可读", exact: true }),
  ).toHaveCount(0);
  await chooseProject(page, project);
  await page.getByRole("button", { name: "视觉资产", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "角色 · 归档可读", exact: true }),
  ).toBeVisible();
  expect(
    (
      await page.request.patch(`/api/v1/projects/${project.id}`, {
        headers,
        data: { archived: true },
      })
    ).status(),
  ).toBe(200);
  await page.reload();
  await openWorkspacePanels(page);
  await page.getByRole("button", { name: "视觉资产", exact: true }).click();
  await page
    .getByRole("button", { name: "角色 · 归档可读", exact: true })
    .click();
  await expect(
    page.getByText("当前项目只读，可查看视觉资产。", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "新建视觉资产", exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "编辑资产名称", exact: true }),
  ).toHaveCount(0);
  expect(
    (await (await page.request.get(path, { headers })).json()).length,
  ).toBe(1);
});

test("ASSET-01：Viewer 可查目录和详情但不能修改", async ({ page }) => {
  const { project, headers } = await setup(page);
  await create(page, "只读资产");
  await fillImageImport(page);
  await page
    .getByRole("button", { name: "保存新候选版本", exact: true })
    .click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  const registered = await page.request.post("/api/v1/auth/register", {
    data: {
      email: `asset-viewer-${crypto.randomUUID()}@example.com`,
      password: "asset-directory-test-password",
      display_name: "只读成员",
    },
  });
  expect(registered.status()).toBe(201);
  const viewer = await registered.json();
  expect(
    (
      await page.request.post(`/api/v1/projects/${project.id}/members`, {
        headers,
        data: { email: viewer.user.email, role: "viewer" },
      })
    ).status(),
  ).toBe(201);
  await page.reload();
  await openWorkspacePanels(page);
  await page.getByRole("button", { name: "视觉资产", exact: true }).click();
  await page
    .getByRole("button", { name: "角色 · 只读资产", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "只读资产", exact: true }),
  ).toHaveAttribute("data-revision", "1");
  await page
    .getByRole("button", { name: "查看资产版本 v1 · 候选草稿", exact: true })
    .click();
  await expect(
    page.getByRole("img", { name: "精确资产版本原图" }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "导入新图片版本", exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "提交版本审核", exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByText("当前项目只读，可查看视觉资产。", { exact: true }),
  ).toBeVisible();
  for (const name of [
    "新建视觉资产",
    "编辑资产名称",
    "编辑资产资料",
    "编辑角色设定",
    "归档视觉资产",
  ])
    await expect(page.getByRole("button", { name, exact: true })).toHaveCount(
      0,
    );
});

test("回收站：移入与恢复真实素材目录及图片，删除确认可取消", async ({
  page,
}) => {
  const { path, headers } = await setup(page);
  await create(page, "日落街景", "场景");
  await expect(page.getByLabel("搜索已载入资产")).toHaveCount(0);
  await fillImageImport(page);
  await page.getByRole("button", { name: "保存新候选版本" }).click();
  const version = page.getByLabel("精确资产版本详情");
  const dialog = page.getByRole("dialog");
  const remove = version.getByRole("button", { name: "移入回收站" });
  await remove.click();
  await dialog.getByRole("button", { name: "取消" }).click();
  await expect(version.getByRole("img")).toBeVisible();
  await remove.click();
  await dialog.getByRole("button", { name: "确认移入" }).click();
  const item = page.getByRole("button", { name: /查看资产版本 v1/ });
  await expect(item).toHaveCount(0);
  await page.getByRole("button", { name: "移入回收站", exact: true }).click();
  await dialog.getByRole("button", { name: "确认移入" }).click();
  const directory = page.getByRole("button", { name: "场景 · 日落街景" });
  await expect(directory).toHaveCount(0);
  expect(await (await page.request.get(path, { headers })).json()).toEqual([]);
  await page.getByRole("button", { name: "回收站", exact: true }).click();
  const restore = dialog.getByRole("button", { name: "恢复", exact: true });
  await expect(restore).toHaveCount(2);
  await restore.first().click();
  await expect(restore).toHaveCount(1);
  await restore.click();
  await expect(dialog).toContainText("回收站为空");
  await page.keyboard.press("Escape");
  await directory.click();
  await item.click();
  await expect(version.getByRole("img")).toBeVisible();
});

test("新项目选择画风并保存完整视觉规范", async ({ page }) => {
  const { headers } = await createAssetProject(page);
  await page.goto("/");
  await openWorkspacePanels(page);
  await openDirectory(page);
  await page.getByRole("button", { name: "＋ 新建项目" }).click();
  const dialog = page
    .getByRole("dialog")
    .filter({ hasText: "给新故事起个名字" });
  await expect(
    dialog.getByRole("button", { name: "自动匹配" }),
  ).toHaveAttribute("aria-pressed", "true");
  await dialog.getByLabel("项目名称").fill("纸上的山河");
  await dialog.getByRole("button", { name: "自定义", exact: true }).click();
  await dialog.getByLabel("自定义画风").fill("柔和的纸纹");
  await dialog.getByRole("button", { name: "选择风格" }).click();
  const previews = dialog.locator('img[src^="/art-styles/"]');
  await expect(previews).toHaveCount(12);
  await expect
    .poll(() =>
      previews.evaluateAll((images) =>
        images.every(
          (image) => (image as HTMLImageElement).naturalWidth === 320,
        ),
      ),
    )
    .toBe(true);
  await dialog.getByRole("button", { name: "东方水墨" }).click();
  await expect(
    dialog.getByRole("button", { name: "东方水墨" }),
  ).toHaveAttribute("aria-pressed", "true");
  const created = page.waitForResponse(
    (response) =>
      response.url().endsWith("/api/v1/projects") &&
      response.request().method() === "POST",
  );
  await dialog.getByRole("button", { name: "创建项目", exact: true }).click();
  const project = await (await created).json();
  const response = await page.request.get(
    `/api/v1/projects/${project.id}/visual-bible`,
    { headers },
  );
  const visual = await response.json();
  expect(visual.version_no).toBe(1);
  expect(visual.fields.art_style).toContain("东方水墨");
  expect(visual.fields.palette).toContain("墨黑");
  expect(visual.fields.lighting).toContain("薄雾");
});
