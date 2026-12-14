import { expect, test, type Page, type Route } from "@playwright/test";

const TOTAL_JOBS = 1200;
const LIBRARY = {
  id: 1,
  name: "合成媒体库",
  account_id: 1,
  destination_id: 10,
  channel_id: 1001,
  channel_title: "合成频道",
  root: "/srv/media",
  writable: true,
  watch_dir: "/mnt/gx/complete/finish",
  watch_enabled: true,
  part_bytes: 1_900_000_000,
  verify_mode: "sample",
  enabled: true,
  dav_enabled: false,
  dav_token_hint: null,
  dav_folder: "library",
  created_at: "2026-12-01T00:00:00Z",
  updated_at: "2026-12-14T00:00:00Z",
  last_upload_at: "2026-12-13T15:47:15Z",
  files: 15078,
  failed: 0,
  bytes: 5129169422,
};

const ACCOUNT = {
  id: 1,
  display_name: "合成账号",
  phone: "+10000000000",
  connected: true,
  flood_until: null,
};

type MockState = { authenticated: boolean; jobsRequests: URLSearchParams[] };
const state: MockState = { authenticated: true, jobsRequests: [] };

function job(id: number, origin: Record<string, unknown> | null = null) {
  return {
    id,
    library_id: 1,
    kind: "upload",
    root: "/srv/media",
    paths: [`/srv/media/Movies/2026/TASK-${id}/video.mkv`],
    status: "done",
    total: 24,
    done: 24,
    skipped: 0,
    failed: 0,
    bytes_total: 5129169422,
    bytes_done: 5129169422,
    error: null,
    started_at: "2026-12-13T15:37:47Z",
    finished_at: "2026-12-13T15:47:15Z",
    next_run_at: null,
    manifest_message_id: 15816,
    manifest_state: "sent",
    manifest_state_effective: "sent",
    manifest_attempts: 1,
    source_id: 3,
    watch_source_id: 3,
    origin,
    created_at: "2026-12-13T15:37:45Z",
  };
}

function listJobs(offset: number, anchor: number) {
  const start = anchor > 0 ? anchor - offset : TOTAL_JOBS - offset;
  const count = Math.max(0, Math.min(50, start));
  return Array.from({ length: count }, (_, index) => job(start - index));
}

async function json(route: Route, body: unknown, status = 200) {
  await route.fulfill({
    status,
    contentType: "application/json",
    body: JSON.stringify(body),
  });
}

async function installApi(page: Page) {
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;

    if (path === "/api/auth/state") {
      return json(route, {
        needs_setup: false,
        authenticated: state.authenticated,
        public_api: false,
        api_id: 0,
        app_name: "TG Copy",
      });
    }
    if (path === "/api/auth/login" && request.method() === "POST") {
      state.authenticated = true;
      return json(route, {});
    }
    if (!state.authenticated) {
      return json(route, { detail: "unauthorized" }, 401);
    }
    if (path === "/api/accounts") return json(route, [ACCOUNT]);
    if (path === "/api/stats") {
      return json(route, {
        queue: { pending: 0, running: 0, paused: 0 },
        queue_median_seconds: null,
        failed_24h: 0,
      });
    }
    if (path === "/api/library/libraries") return json(route, { items: [LIBRARY] });
    if (path === "/api/library/libraries/1/stats") {
      return json(route, { files: { done: 15078, failed: 0 }, bytes: 5129169422, last_job: null, cache: {} });
    }
    if (path === "/api/library/libraries/1/watch-sources") return json(route, { items: [] });

    if (path === "/api/library/jobs") {
      state.jobsRequests.push(url.searchParams);
      const offset = Number(url.searchParams.get("offset") ?? "0");
      const anchor = Number(url.searchParams.get("anchor_id") ?? "0");
      return json(route, {
        items: listJobs(offset, anchor),
        total: TOTAL_JOBS,
        limit: 50,
        offset,
      });
    }

    const jobMatch = path.match(/^\/api\/library\/jobs\/(\d+)$/);
    if (jobMatch) {
      const id = Number(jobMatch[1]);
      if (id === 777) {
        return json(
          route,
          job(777, {
            kind: "qb-handoff",
            torrent_hash_short: "8ea6e79edd10",
            torrent_name: "VRNC-118",
            torrent_size: 4026633577,
            added_on: 1797153498,
            completed_at: 1797158455,
            handoff_at: 1797158455,
            count: null,
          }),
        );
      }
      if (id === 1200) return json(route, job(1200));
      return json(route, { detail: "job not found" }, 404);
    }

    return json(route, { detail: "not found" }, 404);
  });
}

test.beforeEach(async ({ page }) => {
  state.authenticated = true;
  state.jobsRequests = [];
  await installApi(page);
});

test("login form reaches the synthetic library", async ({ page }, testInfo) => {
  state.authenticated = false;
  await page.goto("/library");
  await expect(page.getByRole("heading", { name: "登录控制台" })).toBeVisible();
  await page.getByRole("textbox", { name: "密码" }).fill("correct-horse-battery");
  await page.getByRole("button", { name: /^登录$/ }).click();
  await expect(page.getByRole("heading", { name: "媒体库" })).toBeVisible({ timeout: 15_000 });
  await page.screenshot({ path: testInfo.outputPath("login-to-library.png"), fullPage: true });
});

test("job pagination keeps a frozen anchor and reports the total", async ({ page }) => {
  await page.goto("/library");
  await expect(page.getByRole("heading", { name: "媒体库" })).toBeVisible();
  await page.getByRole("tab", { name: /任务/ }).click();
  await expect(page.getByText(/共 1,200 个任务.*第 1\/24 页/)).toBeVisible();
  await page.getByRole("button", { name: "下一页" }).click();
  await expect(page.getByText(/共 1,200 个任务.*第 2\/24 页/)).toBeVisible();

  const pageTwo = state.jobsRequests.at(-1);
  expect(pageTwo?.get("offset")).toBe("50");
  expect(pageTwo?.get("anchor_id")).toBe("1200");
  await expect(page.getByText("1150", { exact: false }).first()).toBeVisible();
});

test("deep link opens a task outside page one and shows bounded qB origin", async ({ page }, testInfo) => {
  await page.goto("/library?job=777");
  await expect(page.getByText("已定位任务 #777")).toBeVisible();
  await expect(page.getByText("qB 8ea6e79edd10 · VRNC-118")).toBeVisible();
  await expect(page.getByText("下载完成")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("deep-link-origin.png"), fullPage: true });
});

test("deep link reports invalid and missing tasks without crashing", async ({ page }) => {
  await page.goto("/library?job=abc");
  await expect(page.getByText("任务链接无效")).toBeVisible();

  await page.goto("/library?job=9999");
  await expect(page.getByText(/任务 #9999/)).toBeVisible();
  await expect(page.getByText(/job not found/)).toBeVisible();
});

test("library stays inside the viewport at four widths", async ({ page }, testInfo) => {
  for (const width of [320, 390, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/library");
    await expect(page.getByRole("heading", { name: "媒体库" })).toBeVisible();
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow, `horizontal overflow at ${width}px`).toBeLessThanOrEqual(1);
    await page.screenshot({ path: testInfo.outputPath(`library-${width}.png`), fullPage: true });
  }
});
