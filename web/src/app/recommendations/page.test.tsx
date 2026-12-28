import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fakeController, type Post, type Route } from "@/test/controller";
import fixture from "@/test/fixtures/recommendations.json";

let routes: Record<string, Route>;
let posts: Post[];
beforeEach(() => {
  ({ routes, posts } = fakeController());
  routes["/api/v1/recommendations?days=0"] = { body: structuredClone(fixture) };
  routes["/api/v1/comparison?days=0"] = { body: {
    jobs: [
      { repo: "alice/api", workflow: "CI", job: "Build", hosted: { runs: 2, run_p50_seconds: 90 },
        pool: { runs: 1, run_p50_seconds: 420 }, saving_basis: "hosted median", saved_minutes: 2, saved_usd: 0.01 },
    ],
    totals: { saved_minutes: 2, saved_usd: 0.01, extra_run_minutes: 5.5, pool_runs_priced_from_pool_time: 1 },
  } };
});
const figure = (p50: number, p95: number, max: number, samples = 3) => ({ samples, p50, p95, max });
const sizingJob = {
  repo: "alice/api", workflow: "CI", job: "Build", arch: "x64", workspace: "memory", runs: 4, measured: 3,
  not_reported: 1, failed: 0, oom_runs: 1, near_limit_runs: 1, limit_mib: 3072, cpu_limit: 1.5, last_at: 1797321600,
  figures: {
    duration_s: figure(300, 410, 420, 4), queue_s: figure(20, 50, 55, 4), start_s: figure(8, 15, 16), peak_mib: figure(900, 2900, 3072),
    working_mib: null, shmem_mib: figure(400, 600, 610), cpu_s: figure(200, 300, 310), avg_cores: figure(0.7, 1.2, 1.3),
    throttled_pct: figure(5, 30, 31), swap_mib: figure(0, 12, 14, 2), memory_stall_pct: figure(1.5, 8, 9, 2),
    limit_hits: null, setup_s: null, containers_s: null, checkout_s: figure(6, 9, 9), cache_s: null,
  },
};
beforeEach(() => {
  routes["/api/v1/sizing?days=30"] = { body: { window: { start: 0, end: 1, days: 30 }, jobs: [sizingJob] } };
});
afterEach(() => vi.unstubAllGlobals());

const { default: RecommendationsPage } = await import("./page");

describe("Recommendations page", () => {
  it("shows per-job hosted and pool timings and labels the fallback estimate", async () => {
    render(<RecommendationsPage />);
    const table = await screen.findByRole("table", { name: "Hosted versus pool run time" });
    expect(within(table).getByRole("row", { name: /Build/ })).toHaveTextContent("1.5 min (2 runs)");
    expect(within(table).getByRole("row", { name: /Build/ })).toHaveTextContent("7 min (1 run)");
    expect(within(table).getByText("hosted median")).toBeInTheDocument();
    expect(screen.getByText(/CIPool estimates the savings from pool runtime/)).toBeInTheDocument();
  });
  it("groups each account's jobs and says it is advice only", async () => {
    render(<RecommendationsPage />);
    const alice = (await screen.findByRole("heading", { level: 2, name: "alice" })).closest("section") as HTMLElement;
    const pool = within(alice).getByRole("list", { name: "alice: Move to the pool" });
    expect(within(pool).getByText("CI › Unit tests")).toBeInTheDocument();
    expect(within(pool).getByText(/saves 27 min · \$0\.16/)).toBeInTheDocument();
    expect(pool).toHaveTextContent("set job “Unit tests” to read CI_RUNNER in runs-on");
    expect(within(pool).getByText("CI_RUNNER").tagName).toBe("CODE");
    expect(within(alice).getByRole("list", { name: "alice: Keep hosted" })).toHaveTextContent("heavy: p90 48.3 min is over 15 min");
    expect(within(alice).getByRole("list", { name: "alice: Already on the pool" })).toHaveTextContent("Integration tests");
    const bob = (screen.getByRole("heading", { level: 2, name: "bob" })).closest("section") as HTMLElement;
    expect(within(bob).getByRole("list", { name: "bob: Not enough data" })).toHaveTextContent("1 of 3 runs needed");
    expect(screen.getByText(/CIPool never edits workflows/)).toBeInTheDocument();
    expect(posts).toHaveLength(0); // read-only
  });

  it("shows measured queue and runtime for each runner type", async () => {
    const hosted = { samples: 2, run_p50_seconds: 40, run_p90_seconds: 55, queue_samples: 1,
      queue_p50_seconds: 3, queue_p90_seconds: 3 };
    const selfHosted = { samples: 1, run_p50_seconds: 12, run_p90_seconds: 12, queue_samples: 0,
      queue_p50_seconds: null, queue_p90_seconds: null };
    const worker = { ...selfHosted, worker: "worker-a", run_p50_seconds: 2460, run_p90_seconds: 2460,
      run_max_seconds: 2460, near_runtime_limit: 0, at_runtime_limit: 1 };
    const recommendations = fixture.recommendations.map((job, index) =>
      index === 0 ? { ...job, timing: { hosted, self_hosted: selfHosted }, pool_workers: [worker] } : job);
    const owners = fixture.owners.map((owner, index) =>
      index === 0 ? { ...owner, latest_timed_job_at: 1797321600, ledger_synced_at: null } : owner);
    routes["/api/v1/recommendations?days=0"] = { body: { ...fixture, recommendations, owners } };
    render(<RecommendationsPage />);
    expect(await screen.findByText(/GitHub-hosted · 2 measured · run p50 40s/)).toHaveTextContent("queue p50 3s");
    expect(screen.getByText(/Self-hosted · 1 measured · run p50 12s/)).toBeInTheDocument();
    expect(screen.getByText(/worker-a · 1 measured/)).toHaveTextContent("1 reached 40 min");
    expect(screen.getByText(/Latest measured completion/)).toHaveTextContent("verified usage scan through unknown");
  });

  it("tells a count nobody measured from a count of none", async () => {
    const job = (name: string, oom_runs: number | null, near_limit_runs: number | null) => ({ ...sizingJob, job: name, oom_runs, near_limit_runs });
    routes["/api/v1/sizing?days=30"] = { body: { window: { start: 0, end: 1, days: 30 },
      jobs: [job("neither", null, null), job("kills only", 0, null), job("both", 0, 0)] } };
    render(<RecommendationsPage />);
    const row = async (name: string) => (await screen.findAllByRole("row", { name: new RegExp(name) })).at(-1)!;
    expect(await row("neither")).toHaveTextContent("Kills not measured");
    expect(await row("neither")).toHaveTextContent("Reaching the limit not measured");
    expect(await row("kills only")).not.toHaveTextContent("Kills not measured");
    expect(await row("kills only")).toHaveTextContent("Reaching the limit not measured");
    expect(await row("both")).toHaveTextContent("—");
    expect(await row("both")).not.toHaveTextContent("Reaching the limit not measured");
  });

  it("shows measured use per job and says what was not measured", async () => {
    render(<RecommendationsPage />);
    const table = await screen.findByRole("table", { name: "Measured use of pool jobs" });
    const row = within(table).getByRole("row", { name: /Build/ });
    expect(row).toHaveTextContent("x64 · in-memory workspace");
    expect(row).toHaveTextContent("3 of 4 runs");
    expect(row).toHaveTextContent("900 / 2,900 / 3,072 MiB");
    expect(row).toHaveTextContent("of 3,072 MiB");
    expect(row).toHaveTextContent("Working memory not measured");
    expect(row).toHaveTextContent("0.7 / 1.2 / 1.3 cores");
    expect(row).toHaveTextContent("Runner start 8 / 15 / 16 s");
    expect(row).not.toHaveTextContent("Set-up"); // shown only when a run reported it
    expect(row).toHaveTextContent("1 out of memory");
    expect(row).toHaveTextContent("1 reached its limit");
    expect(posts).toHaveLength(0);
  });

  it("lets the owner choose small only where the rule suggests it", async () => {
    const sizes = { enabled: true, small_cpus: 1, small_memory_mib: 1024, standard_cpus: 1, standard_memory_mib: 3072 };
    routes["/api/v1/sizing?days=30"] = { body: { window: { start: 0, end: 1, days: 30 }, sizes, jobs: [
      { ...sizingJob, suggestion: { size: "small", reason: "highest peak 410 MiB in 12 runs fits 1024 MiB" }, approved: "standard" },
      { ...sizingJob, job: "E2E", suggestion: { size: "standard", reason: "a run ran out of memory" }, approved: "standard",
        reverted: { at: 1, reason: "it ran out of memory in a small runner" } },
      { ...sizingJob, job: "Lint", arch: "arm64", suggestion: { size: "small", reason: "it fits" }, approved: "standard", approved_arch: "x64" },
    ] } };
    render(<RecommendationsPage />);
    const table = await screen.findByRole("table", { name: "Measured use of pool jobs" });
    const build = within(table).getByRole("row", { name: /Build/ });
    expect(build).toHaveTextContent("Suggested small: highest peak 410 MiB");
    const e2e = within(table).getByRole("row", { name: /E2E/ });
    expect(e2e).toHaveTextContent("Moved back: it ran out of memory in a small runner");
    expect(within(e2e).queryByRole("button")).toBeNull();
    const lint = within(table).getByRole("row", { name: /Lint/ });
    expect(lint).toHaveTextContent("Small on x64 only");
    expect(within(lint).queryByRole("button")).toBeNull();
    await userEvent.click(within(build).getByRole("button", { name: "Use small" }));
    await screen.findByRole("status");
    expect(posts.map((p) => p.body)).toEqual([{ repo: "alice/api", workflow: "CI", job: "Build", size: "small", arch: "x64" }]);
    // The stub answers with something the page cannot read: that is no proof that nothing changed.
    routes["/api/v1/job-size"] = { status: 504, body: { error: "gateway timeout" } };
    await userEvent.click(within(build).getByRole("button", { name: "Use small" }));
    expect(await screen.findByText(/Could not confirm the change/)).toBeInTheDocument();
    routes["/api/v1/job-size"] = { body: "?" };
    await userEvent.click(within(build).getByRole("button", { name: "Use small" }));
    expect(await screen.findByText(/Could not confirm the change/)).toBeInTheDocument();
  });

  it("says when no pool job reported figures", async () => {
    routes["/api/v1/sizing?days=30"] = { body: { window: { start: 0, end: 1, days: 30 }, jobs: [] } };
    render(<RecommendationsPage />);
    expect(await screen.findByText(/No finished pool jobs in the last 30 days/)).toBeInTheDocument();
  });

  it("loads another window when asked", async () => {
    const thirty = structuredClone(fixture);
    thirty.window = { ...thirty.window, days: 30, label: "last 30 days" };
    routes["/api/v1/recommendations?days=30"] = { body: thirty };
    render(<RecommendationsPage />);
    await screen.findByText(/^Month to date:/);
    await userEvent.click(screen.getByRole("button", { name: "Last 30 days" }));
    expect(await screen.findByText(/^Last 30 days:/)).toBeInTheDocument();
  });

  it("shows the controller's error", async () => {
    routes["/api/v1/recommendations?days=0"] = { status: 400, body: { error: "recommend.min_runs must be a whole number from 1 to 1000" } };
    render(<RecommendationsPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("recommend.min_runs must be");
  });
});
