import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "./e2e-real",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"], ["html", { outputFolder: "playwright-report-real", open: "never" }]],
  outputDir: "test-results-real",
  use: {
    baseURL: "http://127.0.0.1:8001",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    launchOptions: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH
      ? { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH }
      : undefined,
    ...devices["Desktop Chrome"],
  },
  webServer: {
    command: ".venv/bin/python scripts/dev/e2e_fixture.py --port 8001",
    url: "http://127.0.0.1:8001/healthz",
    cwd: "..",
    reuseExistingServer: false,
    timeout: 120_000,
  },
});
