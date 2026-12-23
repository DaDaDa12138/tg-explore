import { expect, test } from "@playwright/test";

test("real backend: login, jobs pagination, deep link receipt and 404", async ({ page }, testInfo) => {
  const errors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(msg.text());
  });
  page.on("pageerror", (err) => errors.push(String(err)));

  await page.goto("/library");
  await expect(page.getByRole("heading", { name: "登录控制台" })).toBeVisible();
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });
  await page.getByRole("tab", { name: /任务/ }).click();
  await expect(page.getByText(/共 137 个任务.*第 1\/3 页/)).toBeVisible();

  await page.getByRole("button", { name: "下一页" }).click();
  await expect(page.getByText(/共 137 个任务.*第 2\/3 页/)).toBeVisible();
  await expect(page.getByText(/#87/).first()).toBeVisible();

  await page.goto("/library?status=failed&kind=verify");
  await page.getByRole("tab", { name: /任务/ }).click();
  await expect(page.getByText(/筛选后 12 个/)).toBeVisible();
  await expect(page.getByText(/筛选后共 12 个任务/)).toBeVisible();
  await page.getByLabel("状态筛选").selectOption("done");
  await expect(page.getByText(/筛选后 11 个/)).toBeVisible();
  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(page.getByText(/共 137 个任务/)).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("real-filters.png"), fullPage: true });

  await page.goto("/library?job=42");
  await expect(page.getByText("已定位任务 #42")).toBeVisible();
  await expect(page.getByText(/清理记录 22\/25/)).toBeVisible();
  await expect(page.getByText("生命周期时间线")).toBeVisible();
  await expect(page.getByText("快照新鲜")).toBeVisible();
  await expect(page.getByText(/^Amane 整理/).first()).toBeVisible();
  await page.getByText("查看各阶段证据").click();
  await expect(page.getByText("监控事件账本").first()).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("real-lifecycle-1440.png"), fullPage: true });

  await page.goto("/library?job=abc");
  await expect(page.getByText("任务链接无效")).toBeVisible();
  await page.goto("/library?job=9999");
  await expect(page.getByText(/任务 #9999/)).toBeVisible();

  const unexpected = errors.filter(
    (text) => !text.includes("WebSocket connection") && !text.includes("404 (Not Found)"),
  );
  expect(unexpected).toEqual([]);
});

test("real backend: content search, type filter and compact file detail", async ({ page }, testInfo) => {
  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });

  await page.getByRole("tab", { name: /内容/ }).click();
  await expect(page.getByText("共 161 条", { exact: true })).toBeVisible();
  await expect(page.getByText("第 1 / 7 页").first()).toBeVisible();
  const search = page.getByRole("textbox", { name: "搜索文件" });
  await search.fill("video-23");
  await expect(page.getByText("匹配 1 条")).toBeVisible();
  await expect(page.locator("table").getByText("Shows/TASK-42/video-23.mkv")).toBeVisible();

  await search.fill("%");
  await expect(page.getByText("匹配 0 条")).toBeVisible();
  await expect(page.getByText("没有匹配的文件")).toBeVisible();
  await page.getByRole("button", { name: "清空筛选" }).first().click();
  await expect(page.getByText("共 161 条", { exact: true })).toBeVisible();
  await page.getByLabel("按媒体类型筛选").selectOption("subtitle");
  await expect(page.getByText("匹配 0 条")).toBeVisible();
  await page.getByLabel("按媒体类型筛选").selectOption("video");
  await search.fill("TASK-42");
  await expect(page.getByText("匹配 25 条")).toBeVisible();

  const row = page.locator("tbody tr", { hasText: "Shows/TASK-42/video-23.mkv" });
  await row.getByTitle("文件详情").click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("文件详情");
  await expect(dialog).toContainText("Shows/TASK-42/video-23.mkv");
  await expect(dialog).toContainText("Job #42");
  await expect(dialog).toContainText("只读详情");
  await expect(dialog).toContainText("连续完整覆盖");
  await expect(dialog).toContainText("无法确认（无历史校验或方式未知）");
  await expect(dialog).toContainText("尚未检查（已归档不等于当前远端可读）");
  await expect(dialog).toContainText("尚无检查记录");
  await page.screenshot({ path: testInfo.outputPath("real-content-search-detail-1440.png"), fullPage: true });

  await page.setViewportSize({ width: 390, height: 900 });
  await page.goto("/library");
  await page.getByRole("tab", { name: /内容/ }).click();
  await expect(page.getByText("共 161 条", { exact: true })).toBeVisible();
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);
  await expect(page.locator("table")).toBeHidden();
  await page.screenshot({ path: testInfo.outputPath("real-content-search-390.png"), fullPage: true });

  await page.getByRole("button", { name: /查看 .* 详情/ }).first().click();
  const mobileDialog = page.getByRole("dialog");
  await expect(mobileDialog).toContainText("文件详情");
  await expect(mobileDialog).toContainText("校验摘要");
  await page.screenshot({ path: testInfo.outputPath("real-content-mobile-detail-390.png"), fullPage: true });
  await mobileDialog.getByRole("button", { name: "关闭" }).click();
  await page.getByRole("button", { name: /^筛选/ }).click();
  await expect(page.getByLabel("按媒体类型筛选")).toBeVisible();
  await page.getByLabel("按媒体类型筛选").selectOption("subtitle");
  await expect(page.getByText("匹配 0 条")).toBeVisible();
  await page.getByRole("button", { name: "清空筛选" }).first().click();
  await expect(page.getByText("共 161 条", { exact: true })).toBeVisible();

  await page.goto("/library?job=42&file=1");
  await expect(page).not.toHaveURL(/file=1/);
  await expect(page).toHaveURL(/job=42/);
  await expect(page.locator('[role="tab"][aria-selected="true"]')).toContainText("任务");
});

test("real backend: mobile filters and expanded cleanup receipt are operable", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 900 });
  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });
  await page.goto("/library?status=failed&kind=verify");
  await page.getByRole("tab", { name: /任务/ }).click();
  await expect(page.getByText(/筛选后 12 个/)).toBeVisible();

  await page.locator('button[title="展开详情"]').first().click();
  await expect(page.getByText(/清理记录/)).toBeVisible();
  await expect(page.getByText(/计数来自服务端文件记录/)).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("real-mobile-filter-receipt.png"), fullPage: true });

  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(page.getByText(/共 137 个任务/)).toBeVisible();
  await page.getByRole("button", { name: "下一页" }).click();
  await expect(page.getByText(/第 2\/3 页/)).toBeVisible();
  await expect(page.getByRole("button", { name: "上一页" })).toBeVisible();
});

test("real backend: jobs tab has no horizontal overflow at mobile widths", async ({ page }) => {
  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });
  await page.getByRole("tab", { name: /任务/ }).click();

  for (const width of [320, 390, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow, `width ${width}`).toBeLessThanOrEqual(1);
  }
});

test("real backend: dashboard next action comes from the synthetic account", async ({ page }, testInfo) => {
  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });

  await page.goto("/");
  await expect(page.getByTestId("next-actions")).toContainText("账号已暂停");
  await expect(page.getByRole("link", { name: /查看账号/ })).toHaveAttribute("href", "/accounts");
  await page.screenshot({ path: testInfo.outputPath("real-dashboard-next-actions.png"), fullPage: true });
});

test("real backend: delivery drawer rule link returns to the filtered delivery", async ({ page }, testInfo) => {
  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });
  await page.goto("/deliveries?status=failed&q=SYNTH");
  await expect(page.getByRole("heading", { name: "投递记录" })).toBeVisible();
  await expect(page.getByText("Synthetic failed delivery SYNTH").first()).toBeVisible();
  await expect(page.getByRole("tab", { name: "失败" })).toHaveAttribute("aria-selected", "true");

  await page.getByText("Synthetic failed delivery SYNTH").first().click();
  await expect(page.getByText("投递 #1")).toBeVisible();
  await page.getByRole("link", { name: "查看规则 #7" }).click();
  await expect(page).toHaveURL(/\/routes\/7$/);
  await expect(page.getByRole("heading", { name: "Synthetic destination" })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("real-delivery-rule.png"), fullPage: true });

  await page.getByRole("button", { name: "返回投递" }).click();
  await expect(page).toHaveURL(/\/deliveries\?status=failed&q=SYNTH/);
  await expect(page.getByRole("tab", { name: "失败" })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByPlaceholder("按频道名或正文搜索")).toHaveValue("SYNTH");
  await expect(page.getByText("Synthetic failed delivery SYNTH").first()).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("real-delivery-return.png"), fullPage: true });

  await page.goto("/routes/9999");
  await expect(page.getByText("读不到这条规则：它可能已被删除，或账号无权访问。")).toBeVisible();
  await page.getByRole("button", { name: "返回规则列表" }).click();
  await expect(page).toHaveURL(/\/routes$/);
});

test("real backend: library review media card comes from the fixed snapshot", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });
  const card = page.getByTestId("review-media-card");
  await expect(card).toContainText("采样正常");
  await expect(card).toContainText("5 个视频文件");
  await expect(card).toContainText("元数据缺失 2");
  await expect(card).toContainText("原因未定 2");
  await expect(card).toContainText("独占物理占用 未知");
  await card.getByText("查看复核媒体").click();
  await expect(card).toContainText("r0a1b2c3d4e5f");
  await card.locator("#review-item-r0a1b2c3d4e5f > summary").click();
  await expect(card).toContainText("任务链已关联");
  await expect(card).toContainText("需要补充可靠元数据来源");
  await page.screenshot({ path: testInfo.outputPath("real-review-diagnostics-1440.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 900 });
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  if (overflow > 1) {
    const offenders = await page.evaluate(() =>
      Array.from(document.querySelectorAll<HTMLElement>("*"))
        .map((el) => ({
          tag: el.tagName,
          cls: String(el.className).slice(0, 90),
          right: Math.round(el.getBoundingClientRect().right),
          width: Math.round(el.getBoundingClientRect().width),
          sw: el.scrollWidth,
          cw: el.clientWidth,
        }))
        .filter((x) => x.right > document.documentElement.clientWidth + 1)
        .slice(0, 12),
    );
    console.log("REVIEW_OVERFLOW", JSON.stringify({ overflow, clientWidth: await page.evaluate(() => document.documentElement.clientWidth), offenders }));
  }
  expect(overflow).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("real-review-diagnostics-390.png"), fullPage: true });
  await card.getByRole("button", { name: /原因未定 1/ }).click();
  await expect(card.locator("#review-item-r1b2c3d4e5f6a > summary")).toBeVisible();
  await expect(card.locator("#review-item-r0a1b2c3d4e5f")).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("real-review-filter-390.png"), fullPage: true });
});

test("real backend: archive receipts show real cleanup and filter by source", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });
  const card = page.getByTestId("archive-receipts-card");
  await expect(card).toContainText("本地待归档 1 个");
  await card.getByText("查看失败媒体归档回执").click();
  await expect(card).toContainText("job #42");
  await expect(card).toContainText("已删除 22/25");
  await page.screenshot({ path: testInfo.outputPath("real-archive-receipts-1440.png"), fullPage: true });

  await page.setViewportSize({ width: 390, height: 900 });
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);
  await card.getByLabel("归档来源类别").selectOption("finish");
  await expect(card).toContainText("当前筛选下没有归档回执");
  await page.screenshot({ path: testInfo.outputPath("real-archive-filter-390.png"), fullPage: true });
});

test("real backend: dashboard runtime summary comes from the host snapshot", async ({ page }, testInfo) => {
  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });

  await page.goto("/");
  const card = page.getByTestId("runtime-flow");
  await expect(card).toContainText("采样正常");
  await expect(card).toContainText("正在下载 1 个内容任务");
  await expect(card).toContainText("18/18");
  await expect(card).toContainText("最近采样平均速度");
  await card.getByText("查看容量与准入").click();
  await expect(card).toContainText("下载卷实际空闲");
  await expect(card).toContainText("容量可容纳");
  await expect(card).toContainText("本次可启动");
  await card.getByText("查看下载队列").click();
  await expect(card).toContainText("a1b2c3d4e5f6");
  await expect(card).toContainText("守卫等待");
  await page.screenshot({ path: testInfo.outputPath("real-download-flow-1440.png"), fullPage: true });

  await page.setViewportSize({ width: 390, height: 900 });
  await expect(card).toContainText("内容下载槽");
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("real-download-flow-390.png"), fullPage: true });
});


test("real backend: versioned file shows old current, failed candidate and retained source", async ({ page }, testInfo) => {
  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });
  await page.getByRole("tab", { name: /内容/ }).click();
  await page.getByRole("textbox", { name: "搜索文件" }).fill("versioned");
  await expect(page.getByText("匹配 1 条")).toBeVisible();
  const row = page.locator("tbody tr", { hasText: "Shows/TASK-42/versioned.mkv" });
  await row.getByTitle("文件详情").click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("版本与源保留");
  await expect(dialog).toContainText("当前可读版本");
  await expect(dialog).toContainText("候选版本失败（旧版仍可读）");
  await expect(dialog).toContainText("源文件保留");
  await expect(dialog).toContainText("candidate version failed; old version remains readable");
  await expect(dialog).toContainText("上传时绑定本地原始内容");
  await page.screenshot({ path: testInfo.outputPath("real-version-retained-1440.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 900 });
  await page.screenshot({ path: testInfo.outputPath("real-version-retained-390.png"), fullPage: true });
  await dialog.getByText("版本与源保留").scrollIntoViewIfNeeded();
  await page.screenshot({ path: testInfo.outputPath("real-version-retained-390-viewport.png") });
  await dialog.screenshot({ path: testInfo.outputPath("real-version-retained-390-dialog.png") });
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);
  await page.setViewportSize({ width: 320, height: 760 });
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth),
  ).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("real-version-retained-320-viewport.png") });
  await page.setViewportSize({ width: 768, height: 900 });
  await page.screenshot({ path: testInfo.outputPath("real-version-retained-768-viewport.png") });
  await page.keyboard.press("Escape");
  await expect(dialog).not.toBeVisible();
});

test("real backend: archive exceptions groups files, compares versions, persists reviews and exports", async ({ page }, testInfo) => {
  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });

  await page.getByRole("tab", { name: /归档异常/ }).click();
  await expect(page.getByRole("heading", { name: "归档异常" })).toBeVisible();
  await expect(page.getByText("按文件聚合查看异常")).toBeVisible();
  await expect(page.getByText("Shows/TASK-42/versioned.mkv").first()).toBeVisible();
  await expect(page.locator("tbody tr", { hasText: "Shows/TASK-42/versioned.mkv" }).getByText("候选 2/2")).toBeVisible();
  await expect(page.getByText(/库范围 #\d+ · 统计时间/)).toBeVisible();
  await expect(page.getByText("需人工核查文件")).toBeVisible();
  await expect(page.getByText("历史证据未知").first()).toBeVisible();

  await page.getByLabel("搜索归档异常").fill("versioned");
  await expect(page.getByText(/当前筛选 1 个文件/)).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("real-exceptions-1440.png"), fullPage: true });

  await page.getByRole("button", { name: "核查方案", exact: true }).click();
  let dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("版本对比与核查结论");
  await dialog.getByRole("button", { name: /22222222.*failed/ }).click();
  await expect(dialog).toContainText("只读预演");
  await expect(dialog).toContainText("failed_candidate_old_current");
  await expect(dialog).toContainText("旧 current 仍保留索引");
  await expect(dialog).toContainText("大小不同，内容摘要不同");
  await expect(dialog).toContainText("当前索引（immutable current）");
  await page.screenshot({ path: testInfo.outputPath("real-exceptions-detail-1440.png"), fullPage: true });

  // Review drafts are bound to the fingerprint/revision the operator opened.
  // A concurrent server-side update must keep the draft and require an
  // explicit re-confirmation instead of silently rebinding the save.
  const exceptionFileId = new URL(page.url()).searchParams.get("xfile");
  expect(exceptionFileId).toBeTruthy();
  const draftNote = "草稿：保留待确认，不自动重绑";
  await dialog.getByPlaceholder(/待进一步确认候选失败原因/).fill(draftNote);
  const backgroundReview = await page.evaluate(async ({ fileId }) => {
    const detailResponse = await fetch(
      `/api/library/libraries/1/exceptions/${fileId}?version_uuid=22222222-3333-4444-8555-666666666666`,
      { credentials: "same-origin" },
    );
    const detail = await detailResponse.json();
    const csrfCookie = document.cookie.match(/(?:^|;\s*)tgc_csrf=([^;]+)/);
    const csrf = csrfCookie ? decodeURIComponent(csrfCookie[1]) : "";
    const response = await fetch(`/api/library/libraries/1/exceptions/${fileId}/reviews`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "content-type": "application/json", "x-csrf-token": csrf },
      body: JSON.stringify({
        kind: "failed_candidate",
        version_uuid: "22222222-3333-4444-8555-666666666666",
        action: "review",
        status: "seen",
        note: "后台会话更新",
        expected_fingerprint: detail.evidence_fingerprint,
        expected_revision: detail.review?.revision ?? 0,
      }),
    });
    return { status: response.status, body: await response.text() };
  }, { fileId: exceptionFileId! });
  expect(backgroundReview.status).toBe(200);
  await dialog.getByRole("button", { name: "刷新核查" }).click();
  await expect(dialog.getByRole("alert").filter({ hasText: "草稿已保留但不会自动重绑" })).toBeVisible();
  await expect(dialog.getByPlaceholder(/待进一步确认候选失败原因/)).toHaveValue(draftNote);
  await expect(dialog.getByRole("button", { name: "登记核查结论" })).toBeDisabled();
  await page.screenshot({ path: testInfo.outputPath("real-exceptions-cas-drift-1440.png"), fullPage: true });
  await dialog.getByRole("button", { name: "重新确认当前证据" }).click();
  await expect(dialog.getByText("草稿已保留但不会自动重绑")).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: "登记核查结论" })).toBeEnabled();

  await dialog.getByLabel("人工核查结论").selectOption("reviewed");
  await dialog.getByPlaceholder(/待进一步确认候选失败原因/).fill("E2E 核查：保留当前索引，等待源清理");
  await expect(dialog.getByPlaceholder(/待进一步确认候选失败原因/)).toHaveValue("E2E 核查：保留当前索引，等待源清理");
  await dialog.getByRole("button", { name: "登记核查结论" }).click();
  await expect(dialog).toContainText("已登记人工核查结论");
  await expect(dialog).toContainText("已核查，保留当前索引");
  const reviewUrl = page.url();
  expect(reviewUrl).toContain("xfile=");
  expect(reviewUrl).toContain("xver=22222222-3333-4444-8555-666666666666");

  await page.reload();
  dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("版本对比与核查结论");
  await expect(dialog).toContainText("已核查，保留当前索引");
  await expect(dialog).toContainText("E2E 核查：保留当前索引，等待源清理");
  await dialog.getByRole("button", { name: "重新打开" }).click();
  await expect(dialog).toContainText("已重新打开该核查项");
  await page.reload();
  dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("版本对比与核查结论");
  await expect(dialog).toContainText("已查看，待进一步确认");
  await page.keyboard.press("Escape");
  await expect(dialog).not.toBeVisible();

  await page.goto("/library?xkind=failed_candidate&xscope=all&xq=versioned");
  await expect(page.getByText("Shows/TASK-42/versioned.mkv").first()).toBeVisible();
  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("button", { name: "导出 CSV", exact: true }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toMatch(/library-\d+-exceptions\.csv/);
  const path = await download.path();
  expect(path).toBeTruthy();
  const { readFile } = await import("node:fs/promises");
  const csv = await readFile(path!, "utf8");
  expect(csv).toContain("Shows/TASK-42/versioned.mkv");
  expect(csv).toContain("failed_candidate_old_current");
  expect(csv).not.toContain("/tmp/");

  await page.getByRole("button", { name: "核查方案", exact: true }).click();
  dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("版本对比与核查结论");
  await dialog.getByRole("button", { name: "打开所属任务", exact: true }).click();
  await expect(page.getByText("已定位任务 #42")).toBeVisible();

  await page.goto("/library?xkind=failed_candidate&xscope=all&xq=versioned");
  await expect(page.getByRole("button", { name: "核查方案", exact: true })).toBeVisible();
  await page.setViewportSize({ width: 390, height: 900 });
  await expect(page.getByText("Shows/TASK-42/versioned.mkv").last()).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("real-exceptions-390.png"), fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.getByRole("button", { name: "核查方案", exact: true }).click();
  await expect(page.getByRole("dialog")).toContainText("版本对比与核查结论");
  await expect(page.getByRole("dialog")).toContainText("只读预演：failed_candidate_old_current");
  await page.screenshot({ path: testInfo.outputPath("real-exceptions-detail-390.png"), fullPage: true });
  await page.getByRole("dialog").screenshot({ path: testInfo.outputPath("real-exceptions-dialog-390.png") });
  await page.setViewportSize({ width: 320, height: 760 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("real-exceptions-320.png"), fullPage: true });
});

test("real backend: exact-version remote metadata probes stay isolated and persist", async ({ page }, testInfo) => {
  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });
  // The fixture seeds the account paused; queued remote probes must wait until
  // a human resumes it. This test needs an active account to finish its probe.
  expect(await page.evaluate(async () => {
    const csrfCookie = document.cookie.match(/(?:^|;\s*)tgc_csrf=([^;]+)/);
    const csrf = csrfCookie ? decodeURIComponent(csrfCookie[1]) : "";
    const response = await fetch("/api/accounts/1/resume", {
      method: "POST",
      credentials: "same-origin",
      headers: { "content-type": "application/json", "x-csrf-token": csrf },
      body: "{}",
    });
    return response.status;
  })).toBe(200);

  await page.getByRole("tab", { name: /内容/ }).click();
  await page.getByRole("textbox", { name: "搜索文件" }).fill("versioned");
  await expect(page.getByText("匹配 1 条")).toBeVisible();
  const row = page.locator("tbody tr", { hasText: "Shows/TASK-42/versioned.mkv" });
  await row.getByTitle("文件详情").click();

  let dialog = page.getByRole("dialog");
  const metadata = dialog.locator('section[aria-label="远端元数据"]');
  await expect(metadata).toContainText("当前版本");
  await metadata.scrollIntoViewIfNeeded();
  if ((await metadata.getByText("远端元数据一致（1/1 分片已查）").count()) === 0) {
    await metadata.getByRole("button", { name: /检查远端元数据|重新检查元数据/ }).click();
  }
  await expect(metadata).toContainText("远端元数据一致（1/1 分片已查）", { timeout: 20_000 });
  await expect(metadata).toContainText("不代表内容完整、可播放或可恢复");
  await page.screenshot({ path: testInfo.outputPath("real-remote-probe-detail-1440.png"), fullPage: true });
  await page.keyboard.press("Escape");
  await expect(dialog).not.toBeVisible();

  await page.getByRole("tab", { name: /归档异常/ }).click();
  await expect(page.getByRole("heading", { name: "归档异常" })).toBeVisible();
  await page.getByLabel("搜索归档异常").fill("versioned");
  await expect(page.getByText(/当前筛选 1 个文件/)).toBeVisible();
  await page.getByRole("button", { name: "核查方案", exact: true }).click();
  dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("版本对比与核查结论");
  await dialog.getByRole("button", { name: /22222222.*failed/ }).click();

  const probeCards = dialog.locator('div[aria-label^="远端元数据检查"]');
  await expect(probeCards).toHaveCount(2);
  const currentCard = dialog.getByLabel(/^远端元数据检查 当前版本 /);
  const candidateCard = dialog.getByLabel(/^远端元数据检查 候选版本 /);
  await expect(currentCard).toContainText("远端元数据一致（1/1 分片已查）", { timeout: 20_000 });
  await expect(candidateCard).toContainText("该精确版本尚无远端元数据检查记录");
  const candidateStart = candidateCard.getByRole("button", { name: /检查远端元数据|重新检查元数据/ });
  await expect(candidateStart).toBeVisible({ timeout: 10_000 });
  await candidateStart.click();
  await expect(candidateCard).toContainText("远端身份或大小不一致（已查 0/1）", { timeout: 20_000 });
  await expect(candidateCard).toContainText("fixture: 远端文档大小与候选记录不一致");
  await expect(currentCard).toContainText("远端元数据一致（1/1 分片已查）");
  await expect(dialog).toContainText("仅表示已查分片的远端元数据结果，不代表内容完整、可播放或可恢复。");

  // A second candidate must start unchecked, and returning to the first must
  // show its independent result without crossing target state.
  const verifiedButton = dialog.getByRole("button", { name: /33333333.*verified/ });
  await expect(verifiedButton).toBeVisible();
  await verifiedButton.click();
  const verifiedCard = dialog.getByLabel(/^远端元数据检查 候选版本 33333333/);
  await expect(verifiedCard).toContainText("该精确版本尚无远端元数据检查记录");
  await verifiedCard.getByRole("button", { name: /检查远端元数据|重新检查元数据/ }).click();
  await expect(verifiedCard).toContainText("远端元数据一致（1/1 分片已查）", { timeout: 20_000 });
  await verifiedCard.getByText("远端元数据一致（1/1 分片已查）").scrollIntoViewIfNeeded();
  await page.screenshot({ path: testInfo.outputPath("real-remote-probe-candidate-b-1440.png"), fullPage: true });

  const failedButton = dialog.getByRole("button", { name: /22222222.*failed/ });
  await expect(failedButton).toBeVisible();
  await failedButton.click();
  const failedCardAgain = dialog.getByLabel(/^远端元数据检查 候选版本 22222222/);
  await expect(failedCardAgain).toContainText("远端身份或大小不一致（已查 0/1）");
  await page.screenshot({ path: testInfo.outputPath("real-remote-probe-switch-back-1440.png"), fullPage: true });

  await page.reload();
  dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("版本对比与核查结论");
  await expect(dialog.getByLabel(/^远端元数据检查 当前版本 /))
    .toContainText("远端元数据一致（1/1 分片已查）", { timeout: 20_000 });
  await expect(dialog.getByLabel(/^远端元数据检查 候选版本 /))
    .toContainText("远端身份或大小不一致（已查 0/1）");
  await page.keyboard.press("Escape");
  await expect(dialog).not.toBeVisible();

  await page.setViewportSize({ width: 390, height: 900 });
  await expect(page.getByText("Shows/TASK-42/versioned.mkv").last()).toBeVisible();
  await page.getByRole("button", { name: "核查方案", exact: true }).click();
  dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("版本对比与核查结论");
  await expect(dialog.locator('div[aria-label^="远端元数据检查"]')).toHaveCount(2);
  await page.screenshot({ path: testInfo.outputPath("real-remote-probe-390.png"), fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.setViewportSize({ width: 320, height: 760 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("real-remote-probe-320.png"), fullPage: true });
});

test("real backend: remote probe selection, preview, queue, cancellation and result filters", async ({ page }, testInfo) => {
  const errors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(msg.text());
  });
  page.on("pageerror", (err) => errors.push(String(err)));

  async function setAccountPaused(paused: boolean) {
    return page.evaluate(async (nextPaused) => {
      const csrfCookie = document.cookie.match(/(?:^|;\s*)tgc_csrf=([^;]+)/);
      const csrf = csrfCookie ? decodeURIComponent(csrfCookie[1]) : "";
      const response = await fetch(`/api/accounts/1/${nextPaused ? "pause" : "resume"}`, {
        method: "POST",
        credentials: "same-origin",
        headers: { "content-type": "application/json", "x-csrf-token": csrf },
        body: "{}",
      });
      return response.status;
    }, paused);
  }

  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });

  let pausedByTest = false;
  try {
    await page.goto("/library?xscope=all&xq=batch-target");
    await expect(page.getByText("Shows/TASK-42/batch-target.mkv").first()).toBeVisible();
    expect(await setAccountPaused(true)).toBe(200);
    pausedByTest = true;

    const desktopTable = page.locator("table");
    const currentBox = (prefix: string) => desktopTable.getByLabel(new RegExp(`当前版本 ${prefix}.*远端检查`));
    const candidateBox = (prefix: string) => desktopTable.getByLabel(new RegExp(`候选版本 ${prefix}.*远端检查`));

    await currentBox("44444444").check();
    await candidateBox("55555555").check();
    await currentBox("66666666").check();
    const tray = page.getByRole("region", { name: "已选远端检查目标" });
    await expect(tray).toContainText("已选 3/5 个精确版本");

    await page.getByLabel("搜索归档异常").fill("batch-target-two");
    await expect(page.getByText("Shows/TASK-42/batch-target-two.mkv").first()).toBeVisible();
    await expect(tray).toContainText("已选 3/5 个精确版本");

    // The 058 probe E2E may have touched versioned targets just before this
    // test. Wait out the short finished-probe cooldown before previewing.
    await page.waitForTimeout(5_500);
    await page.getByRole("button", { name: "预览并确认检查" }).click();
    const preview = page.getByRole("dialog").filter({ hasText: "预览并确认远端元数据检查" });
    await expect(preview).toBeVisible();
    await expect(preview).toContainText("共 3 个目标 · 3 个分片");
    await page.screenshot({ path: testInfo.outputPath("real-probe-preview-1440.png"), fullPage: true });
    await preview.getByRole("button", { name: "确认加入检查队列" }).click();
    await expect(preview).not.toBeVisible({ timeout: 10_000 });
    await expect(page.getByText(/已加入检查队列/).first()).toBeVisible();

    await page.getByRole("button", { name: /^检查队列/ }).click();
    let queueDialog = page.getByRole("dialog").filter({ hasText: "远端元数据检查队列与记录" });
    await expect(queueDialog).toBeVisible();
    await queueDialog.getByLabel("搜索检查记录").fill("batch-target");
    await expect(queueDialog.getByText("排队等待", { exact: true })).toHaveCount(3, { timeout: 10_000 });
    await expect(queueDialog.getByText("账号已暂停", { exact: false })).toHaveCount(3);

    await queueDialog.getByRole("button", { name: "取消排队" }).first().click();
    await expect(queueDialog.locator("ul > li").filter({ hasText: "已取消" })).toHaveCount(1, { timeout: 10_000 });
    await queueDialog.getByRole("button", { name: "取消本批未开始" }).first().click();
    await expect(queueDialog.locator("ul > li").filter({ hasText: "已取消" })).toHaveCount(3, { timeout: 10_000 });
    await page.screenshot({ path: testInfo.outputPath("real-probe-queue-cancelled-1440.png"), fullPage: true });
    await queueDialog.getByRole("button", { name: "关闭", exact: true }).last().click();
    await expect(queueDialog).not.toBeVisible();

    expect(await setAccountPaused(false)).toBe(200);
    pausedByTest = false;

    await page.getByLabel("搜索归档异常").fill("batch-target");
    await expect(page.getByText("Shows/TASK-42/batch-target-two.mkv").first()).toBeVisible();
    await currentBox("44444444").check();
    await candidateBox("55555555").check();
    await currentBox("66666666").check();
    await expect(tray).toContainText("已选 3/5 个精确版本");
    await page.getByRole("button", { name: "预览并确认检查" }).click();
    await expect(preview).toBeVisible();
    await preview.getByRole("button", { name: "确认加入检查队列" }).click();
    await expect(preview).not.toBeVisible({ timeout: 10_000 });

    await page.getByRole("button", { name: /^检查队列/ }).click();
    queueDialog = page.getByRole("dialog").filter({ hasText: "远端元数据检查队列与记录" });
    await expect(queueDialog).toBeVisible();
    await queueDialog.getByLabel("搜索检查记录").fill("batch-target");
    await expect(queueDialog.locator("ul > li").filter({ hasText: "当时一致" })).toHaveCount(2, { timeout: 30_000 });
    await expect(queueDialog.locator("ul > li").filter({ hasText: "异常" })).toHaveCount(1, { timeout: 30_000 });
    await expect(queueDialog.getByText("远端元数据一致（1/1 分片已查）")).toHaveCount(2);
    await expect(queueDialog.getByText("远端消息未找到或已删除（已查 0/1）")).toHaveCount(1);
    await expect(queueDialog.getByText("fixture: 远端消息不存在")).toHaveCount(1);
    await page.screenshot({ path: testInfo.outputPath("real-probe-queue-results-1440.png"), fullPage: true });

    await queueDialog.getByLabel("筛选检查状态").selectOption("match");
    await expect(queueDialog.locator("ul > li")).toHaveCount(2);
    await queueDialog.getByLabel("筛选检查状态").selectOption("mismatch");
    await expect(queueDialog.locator("ul > li")).toHaveCount(1);
    await queueDialog.getByLabel("筛选检查状态").selectOption("all");
    await expect(queueDialog.locator("ul > li")).toHaveCount(6);
    await queueDialog.getByRole("button", { name: "关闭", exact: true }).last().click();

    await page.reload();
    await expect(page.getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });
    await page.getByRole("button", { name: /^检查队列/ }).click();
    queueDialog = page.getByRole("dialog").filter({ hasText: "远端元数据检查队列与记录" });
    await queueDialog.getByLabel("搜索检查记录").fill("batch-target");
    await expect(queueDialog.locator("ul > li").filter({ hasText: "当时一致" })).toHaveCount(2, { timeout: 10_000 });
    await expect(queueDialog.locator("ul > li").filter({ hasText: "异常" })).toHaveCount(1);
    await queueDialog.getByRole("button", { name: "关闭", exact: true }).last().click();

    await page.goto("/library?lib=1&xqueue=1");
    queueDialog = page.getByRole("dialog").filter({ hasText: "远端元数据检查队列与记录" });
    await expect(queueDialog).toBeVisible();
    await queueDialog.getByLabel("搜索检查记录").fill("batch-target");
    await expect(queueDialog.locator("ul > li").filter({ hasText: "当时一致" })).toHaveCount(2, { timeout: 10_000 });

    await page.setViewportSize({ width: 390, height: 900 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
    await page.screenshot({ path: testInfo.outputPath("real-probe-queue-390.png"), fullPage: true });
    await page.setViewportSize({ width: 320, height: 760 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
    await page.screenshot({ path: testInfo.outputPath("real-probe-queue-320.png"), fullPage: true });
  } finally {
    if (pausedByTest) {
      await setAccountPaused(false).catch(() => undefined);
    }
  }

  const unexpected = errors.filter(
    (text) => !text.includes("WebSocket connection") && !text.includes("404 (Not Found)"),
  );
  expect(unexpected).toEqual([]);
});

test("real backend: restore preview is exact, read-only and downloadable", async ({ page }, testInfo) => {
  const errors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(msg.text());
  });
  page.on("pageerror", (err) => errors.push(String(err)));
  const importRequests: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (request.method() === "POST" && url.pathname === "/api/library/libraries/1/import") {
      importRequests.push(request.url());
    }
  });

  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });

  await page.goto("/library?xrestore=1");
  await expect(page.locator('[role="tab"][aria-selected="true"]')).toContainText("接入");
  const restore = page.getByRole("dialog").filter({ hasText: "索引恢复预演" });
  await expect(restore).toBeVisible();
  await expect(restore.getByText(/共 3 份材料.*账本 3.*可预演 3/)).toBeVisible({ timeout: 10_000 });
  const materials = restore.locator('section[aria-label="Manifest 材料列表"] > ul > li');
  await expect(materials).toHaveCount(3);
  const result = restore.getByRole("region", { name: "所选 generation 的预演结果" });

  const gen2 = materials.filter({ hasText: "generation 2" });
  await gen2.getByRole("button", { name: /预演这个 generation/ }).click();
  await expect(result).toContainText("需要人工核查", { timeout: 10_000 });
  await expect(result.locator("dl > div").filter({ hasText: "原始条目" })).toContainText("2");
  await expect(result.getByRole("button", { name: /本地一致\s*1/ })).toBeVisible();
  await expect(result.getByRole("button", { name: /可能新增\s*1/ })).toBeVisible();

  await result.getByRole("button", { name: /返回材料列表/ }).click();
  await expect(materials).toHaveCount(3);
  const gen1 = materials.filter({ hasText: "generation 1" });
  await gen1.getByRole("button", { name: /预演这个 generation/ }).click();
  await expect(result).toContainText("需要人工核查", { timeout: 10_000 });
  await expect(result.locator("dl > div").filter({ hasText: "原始条目" })).toContainText("8");
  await expect(result.getByRole("button", { name: /本地一致\s*1/ })).toBeVisible();
  await expect(result.getByRole("button", { name: /冲突\s*2/ })).toBeVisible();
  await expect(result.getByRole("button", { name: /可能新增\s*1/ })).toBeVisible();
  await expect(result.getByRole("button", { name: /证据不足\s*1/ })).toBeVisible();
  await expect(result.getByRole("button", { name: /删除标记\s*1/ })).toBeVisible();
  await expect(result.getByRole("button", { name: /无效条目\s*1/ })).toBeVisible();
  await expect(result.getByText("无效条目（单列，不计入六类主分类）")).toBeVisible();
  await expect(result.getByText(/解析错误（\d+ 条）/)).toBeVisible();
  await expect(result.getByText(/重复路径：.*restore-dup\.mkv/)).toBeVisible();

  await result.getByRole("button", { name: /冲突\s*2/ }).click();
  const filteredItems = result.locator('ul[aria-label="恢复预演条目"] > li');
  await expect(filteredItems).toHaveCount(2);
  await expect(filteredItems.filter({ hasText: "batch-target.mkv" })).toHaveCount(1);
  await expect(filteredItems.filter({ hasText: "restore-dup.mkv" })).toHaveCount(1);
  await expect(result.getByText("versioned.mkv")).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("real-restore-preview-1440.png"), fullPage: true });

  const manifestDownloadPromise = page.waitForEvent("download");
  await result.getByRole("button", { name: "下载原始 Manifest" }).click();
  const manifestDownload = await manifestDownloadPromise;
  expect(manifestDownload.suggestedFilename()).toMatch(/^library-ledger-job-42-gen-1-.*-manifest\.json$/);
  const manifestStream = await manifestDownload.createReadStream();
  const manifestChunks: Buffer[] = [];
  for await (const chunk of manifestStream) manifestChunks.push(chunk);
  const manifest = JSON.parse(Buffer.concat(manifestChunks).toString("utf8")) as { generation: number; job_id: number };
  expect(manifest.generation).toBe(1);
  expect(manifest.job_id).toBe(42);

  const reportDownloadPromise = page.waitForEvent("download");
  await result.getByRole("button", { name: "下载预演报告" }).click();
  const reportDownload = await reportDownloadPromise;
  expect(reportDownload.suggestedFilename()).toMatch(/^library-ledger-job-42-gen-1-.*-restore-report\.json$/);
  const reportStream = await reportDownload.createReadStream();
  const reportChunks: Buffer[] = [];
  for await (const chunk of reportStream) reportChunks.push(chunk);
  const report = JSON.parse(Buffer.concat(reportChunks).toString("utf8")) as {
    result: string;
    material: { generation: number };
    summary: { conflicts: number; invalid: number };
  };
  expect(report.result).toBe("review");
  expect(report.material.generation).toBe(1);
  expect(report.summary.conflicts).toBe(2);
  expect(report.summary.invalid).toBe(1);

  await restore.getByRole("button", { name: "关闭", exact: true }).last().click();
  await expect(restore).toBeHidden();

  await page.getByRole("button", { name: "实际从频道重建索引" }).click();
  const importDialog = page.getByRole("dialog").filter({ hasText: "实际从频道重建索引？" });
  await expect(importDialog).toBeVisible();
  await expect(importDialog).toContainText("访问当前 Telegram 频道并写入媒体库索引");
  await importDialog.getByRole("button", { name: "取消", exact: true }).click();
  await expect(importDialog).toBeHidden();
  expect(importRequests).toEqual([]);

  await page.setViewportSize({ width: 390, height: 900 });
  await page.goto("/library?xrestore=1");
  const mobileRestore = page.getByRole("dialog").filter({ hasText: "索引恢复预演" });
  await expect(mobileRestore).toBeVisible();
  await expect(mobileRestore.locator('section[aria-label="Manifest 材料列表"] > ul > li')).toHaveCount(3, { timeout: 10_000 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  expect(await mobileRestore.evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("real-restore-preview-390.png"), fullPage: true });

  await page.setViewportSize({ width: 320, height: 760 });
  await page.goto("/library?xrestore=1");
  const narrowRestore = page.getByRole("dialog").filter({ hasText: "索引恢复预演" });
  await expect(narrowRestore).toBeVisible();
  await expect(narrowRestore.locator('section[aria-label="Manifest 材料列表"] > ul > li')).toHaveCount(3, { timeout: 10_000 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  expect(await narrowRestore.evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("real-restore-preview-320.png"), fullPage: true });

  const unexpected = errors.filter(
    (text) => !text.includes("WebSocket connection") && !text.includes("404 (Not Found)"),
  );
  expect(unexpected).toEqual([]);
});

test("real backend: restore deep links and preview results are bound to the requested identity", async ({ page }, testInfo) => {
  const errors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(msg.text());
  });
  page.on("pageerror", (err) => errors.push(String(err)));

  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });

  await page.goto("/library?lib=2&xrestore=1");
  await expect(page.locator('[role="tab"][aria-selected="true"]')).toContainText("接入");
  await expect(page.locator("#main").getByText("深链测试库", { exact: true }).first()).toBeVisible({ timeout: 10_000 });
  const emptyRestore = page.getByRole("dialog").filter({ hasText: "索引恢复预演" });
  await expect(emptyRestore).toBeVisible();
  await expect(emptyRestore.getByText(/共 0 份材料.*账本 0.*可预演 0/)).toBeVisible({ timeout: 10_000 });
  await expect(emptyRestore.getByText("这个媒体库还没有可用的 Manifest 材料")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("real-restore-deeplink-empty-1440.png"), fullPage: true });
  await emptyRestore.getByRole("button", { name: "关闭", exact: true }).last().click();
  await expect(emptyRestore).toBeHidden();

  await page.goto("/library?lib=9999&xrestore=1");
  await expect(page.getByText("无法打开指定媒体库", { exact: true })).toBeVisible({ timeout: 10_000 });
  await expect(page.getByText("找不到当前账号可访问的媒体库 #9999")).toBeVisible();
  await expect(page.getByRole("dialog").filter({ hasText: "索引恢复预演" })).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("real-restore-invalid-lib-1440.png"), fullPage: true });
  await page.getByRole("button", { name: "清除媒体库链接" }).click();
  await expect(page.locator("#main").getByText("测试媒体库", { exact: true }).first()).toBeVisible({ timeout: 10_000 });

  const reportRequests: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (request.method() === "GET" && url.pathname.endsWith("/restore-preview/report")) {
      reportRequests.push(url.href);
    }
  });
  let delayedGen2 = 0;
  await page.route("**/api/library/libraries/1/restore-preview", async (route) => {
    const body = route.request().postDataJSON() as { generation?: number } | null;
    if (route.request().method() === "POST" && body?.generation === 2) {
      delayedGen2 += 1;
      await new Promise((resolve) => setTimeout(resolve, 700));
    }
    await route.continue().catch(() => undefined);
  });

  await page.goto("/library?lib=1&xrestore=1");
  const restore = page.getByRole("dialog").filter({ hasText: "索引恢复预演" });
  await expect(restore).toBeVisible();
  const materials = restore.locator('section[aria-label="Manifest 材料列表"] > ul > li');
  await expect(materials).toHaveCount(3, { timeout: 10_000 });
  const result = restore.getByRole("region", { name: "所选 generation 的预演结果" });
  const gen2 = materials.filter({ hasText: "generation 2" });
  await gen2.getByRole("button", { name: /预演这个 generation/ }).click();
  await expect(result).toBeVisible();
  await expect(result.getByText("正在读取本地记录并比较索引…")).toBeVisible();
  await result.getByRole("button", { name: /返回材料列表/ }).click();
  const gen1 = materials.filter({ hasText: "generation 1" });
  await gen1.getByRole("button", { name: /预演这个 generation/ }).click();
  await expect(result.locator("dl > div").filter({ hasText: "原始条目" })).toContainText("8", { timeout: 10_000 });
  await expect(result.getByText("generation 1", { exact: false }).first()).toBeVisible();
  await page.waitForTimeout(1_000);
  expect(delayedGen2).toBe(1);
  await expect(result.locator("dl > div").filter({ hasText: "原始条目" })).toContainText("8");
  await expect(result.getByText("generation 2", { exact: false })).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("real-restore-race-result-1440.png"), fullPage: true });

  const reportDownloadPromise = page.waitForEvent("download");
  await result.getByRole("button", { name: "下载预演报告" }).click();
  const reportDownload = await reportDownloadPromise;
  const reportStream = await reportDownload.createReadStream();
  const reportChunks: Buffer[] = [];
  for await (const chunk of reportStream) reportChunks.push(chunk);
  const report = JSON.parse(Buffer.concat(reportChunks).toString("utf8")) as { generated_at: string; material: { generation: number } };
  expect(report.material.generation).toBe(1);
  expect(Date.parse(report.generated_at)).not.toBeNaN();
  expect(reportRequests).toEqual([]);

  const unexpected = errors.filter(
    (text) => !text.includes("WebSocket connection") && !text.includes("404 (Not Found)"),
  );
  expect(unexpected).toEqual([]);
});

test("real backend: restore preview paginates large generations and exports exact response bytes", async ({ page }, testInfo) => {
  const errors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(msg.text());
  });
  page.on("pageerror", (err) => errors.push(String(err)));
  const reportRequests: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (request.method() === "GET" && url.pathname.endsWith("/restore-preview/report")) {
      reportRequests.push(url.href);
    }
  });

  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });

  await page.goto("/library?xrestore=1");
  const restore = page.getByRole("dialog").filter({ hasText: "索引恢复预演" });
  await expect(restore).toBeVisible();
  const materials = restore.locator('section[aria-label="Manifest 材料列表"] > ul > li');
  await expect(materials).toHaveCount(3, { timeout: 10_000 });
  const gen3 = materials.filter({ hasText: "generation 3" });
  const previewResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url());
    return response.request().method() === "POST" && url.pathname === "/api/library/libraries/1/restore-preview";
  });
  await gen3.getByRole("button", { name: /预演这个 generation/ }).click();
  const previewResponse = await previewResponsePromise;
  expect(previewResponse.status()).toBe(200);
  const rawPreviewBytes = Buffer.from(await previewResponse.body());

  const result = restore.getByRole("region", { name: "所选 generation 的预演结果" });
  await expect(result.locator("dl > div").filter({ hasText: "原始条目" })).toContainText("30", { timeout: 10_000 });
  await expect(result.getByRole("button", { name: /可能新增\s*30/ })).toBeVisible();
  const items = result.locator('ul[aria-label="恢复预演条目"] > li');
  await expect(items).toHaveCount(25);
  await expect(result.getByText(/筛选后 30 条 · 第 1 \/ 2 页/)).toBeVisible();

  await result.getByRole("button", { name: "下一页", exact: true }).click();
  await expect(items).toHaveCount(5);
  await expect(result.getByText(/筛选后 30 条 · 第 2 \/ 2 页/)).toBeVisible();

  await result.getByPlaceholder("过滤路径或 SHA-256").fill("page-30");
  await expect(items).toHaveCount(1);
  await expect(result.getByText(/筛选后 1 条 · 第 1 \/ 1 页/)).toBeVisible();
  await result.getByPlaceholder("过滤路径或 SHA-256").fill("");

  await result.getByRole("combobox").selectOption("50");
  await expect(items).toHaveCount(30);
  await expect(result.getByText(/筛选后 30 条 · 第 1 \/ 1 页/)).toBeVisible();

  await result.getByText("技术详情（引擎、Shadow 与范围证据）").click();
  await expect(result.locator("details").getByText("验证模式", { exact: true })).toBeVisible();
  await expect(result.locator("details").getByText("python（Python 参考合同）", { exact: true })).toBeVisible();
  await expect(result.locator("details").getByText("Python 独立审计", { exact: true })).toBeVisible();
  await expect(result.locator("details").getByText("GIL 释放", { exact: true })).toBeVisible();
  await expect(result.locator("details").getByText("CPU worker", { exact: true })).toBeVisible();
  await expect(result.locator("details").getByText(/owned_thread_pool/)).toBeVisible();
  await expect(result.locator("details").getByText("原文哈希状态")).toBeVisible();
  await expect(result.locator("details").getByText("范围证据", { exact: true })).toBeVisible();

  const reportDownloadPromise = page.waitForEvent("download");
  await result.getByRole("button", { name: "下载预演报告" }).click();
  const reportDownload = await reportDownloadPromise;
  const reportStream = await reportDownload.createReadStream();
  const reportChunks: Buffer[] = [];
  for await (const chunk of reportStream) reportChunks.push(chunk);
  expect(Buffer.concat(reportChunks).equals(rawPreviewBytes)).toBe(true);
  expect(reportRequests).toEqual([]);

  const manifestDownloadPromise = page.waitForEvent("download");
  await result.getByRole("button", { name: "下载原始 Manifest" }).click();
  const manifestDownload = await manifestDownloadPromise;
  const manifestStream = await manifestDownload.createReadStream();
  const manifestChunks: Buffer[] = [];
  for await (const chunk of manifestStream) manifestChunks.push(chunk);
  const manifestText = Buffer.concat(manifestChunks).toString("utf8");
  expect(manifestText).toContain("9007199254740993");
  expect(manifestText).toContain("9223372036854775807");

  await page.screenshot({ path: testInfo.outputPath("real-restore-paginated-1440.png"), fullPage: true });

  const unexpected = errors.filter(
    (text) => !text.includes("WebSocket connection") && !text.includes("404 (Not Found)"),
  );
  expect(unexpected).toEqual([]);
});

test("real backend: read diagnostics follows the selected library and never widens scope", async ({ page }, testInfo) => {
  const errors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(msg.text());
  });
  page.on("pageerror", (err) => errors.push(String(err)));
  const requests: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname.endsWith("/read-diagnostics")) requests.push(url.search);
  });

  await page.goto("/library");
  await page.getByRole("textbox", { name: "密码" }).fill("e2e-password");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.locator("#main").getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });
  await page.getByRole("tab", { name: /接入/ }).click();
  const card = page.getByTestId("read-diagnostics-card");
  await expect(card).toBeVisible();
  await expect(card).toContainText("读取诊断");
  await expect(card).toContainText("媒体库 #1");
  await expect(card).toContainText(/尚未观察到媒体读取|目前只有 WebDAV 元数据请求/);
  await expect(card).toContainText("仅本进程");

  const before = requests.length;
  await card.getByRole("button", { name: "刷新" }).click();
  await expect.poll(() => requests.length).toBeGreaterThan(before);
  expect(requests.at(-1)).toContain("account_id=1");

  await page.getByLabel("选择媒体库").selectOption("2");
  await expect(card).toContainText("媒体库 #2");
  await expect(card).toContainText(/尚未观察到媒体读取|目前只有 WebDAV 元数据请求/);
  await expect.poll(() => requests.at(-1) ?? "").toContain("account_id=1");

  await page.setViewportSize({ width: 390, height: 900 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
  await page.screenshot({ path: testInfo.outputPath("real-read-diagnostics-390.png"), fullPage: true });
  const unexpected = errors.filter(
    (text) => !text.includes("WebSocket connection") && !text.includes("404 (Not Found)"),
  );
  expect(unexpected).toEqual([]);
});
