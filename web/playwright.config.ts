// End-to-end tests: the built static export served by the real Python handler of tests/preview_dashboard.py
// (dry run, simulated GitHub and machines, synthetic data). Nothing here reaches GitHub or a real host.
import { mkdirSync, mkdtempSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { defineConfig, devices } from "@playwright/test";

const port = Number(process.env.CIPOOL_E2E_PORT ?? 8899);
// The preview's throwaway SQLite file goes under this folder (Python's tempfile honours TMPDIR). Never /tmp.
const scratchRoot = process.env.RUNNER_TEMP ?? join(homedir(), ".cache", "cipool-e2e");
mkdirSync(scratchRoot, { recursive: true });
// The config is evaluated again in each worker process; create the folder once and pass it on.
if (!process.env.CIPOOL_E2E_TMPDIR) {
  process.env.CIPOOL_E2E_TMPDIR = mkdtempSync(join(scratchRoot, "run-"));
  process.env.CIPOOL_E2E_CREATED = "1";
}
const scratch = process.env.CIPOOL_E2E_TMPDIR;
const python = process.env.CIPOOL_PYTHON ?? "python3";
const scenario = process.env.CIPOOL_E2E_SCENARIO ?? "fleet";
if (scenario !== "empty" && scenario !== "fleet" && scenario !== "scale") {
  throw new Error("CIPOOL_E2E_SCENARIO must be empty, fleet, or scale.");
}
const build = process.env.CIPOOL_E2E_SKIP_BUILD === "1" ? "" : "npm run build && ";

export default defineConfig({
  testDir: "e2e",
  globalTeardown: "./e2e/global-teardown.ts",
  // One shared preview controller holds the state, so tests run one at a time and restore what they change.
  fullyParallel: false,
  workers: 1,
  // One retry in CI only: Playwright still reports a retried pass as "flaky", so a flake stays visible.
  retries: process.env.CI ? 1 : 0,
  forbidOnly: Boolean(process.env.CI),
  timeout: 30_000,
  expect: { timeout: 8_000 },
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : [["list"]],
  use: {
    baseURL: `http://127.0.0.1:${port}`,
    // Only simulated data exists, but keep artifacts small and off unless a test fails.
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } } }],
  webServer: {
    command: `${build}${python} ../tests/preview_dashboard.py ${scenario} --port ${port}`,
    url: `http://127.0.0.1:${port}/healthz`,
    env: { TMPDIR: scratch, NEXT_TELEMETRY_DISABLED: "1" },
    reuseExistingServer: false,
    timeout: 240_000,
    stdout: "pipe",
  },
});
