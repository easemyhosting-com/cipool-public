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
afterEach(() => vi.unstubAllGlobals());

const { default: RecommendationsPage } = await import("./page");

describe("Recommendations page", () => {
  it("shows per-job hosted and pool timings and labels the fallback estimate", async () => {
    render(<RecommendationsPage />);
    const table = await screen.findByRole("table");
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
