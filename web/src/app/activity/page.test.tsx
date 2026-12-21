import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fakeController, stateFixture, type Post, type Route } from "@/test/controller";

let routes: Record<string, Route>;
let posts: Post[];
beforeEach(() => {
  ({ routes, posts } = fakeController());
  routes["/api/v1/router-preview"] = { body: { status: "idle" } };
});
afterEach(() => vi.unstubAllGlobals());

const { default: ActivityPage } = await import("./page");

const section = async (name: string) => (await screen.findByRole("heading", { level: 2, name })).closest("section") as HTMLElement;

function withState(edit: (data: ReturnType<typeof stateFixture>) => void) {
  const data = stateFixture();
  edit(data);
  routes["/api/v1/state"] = { body: data };
}

const now = stateFixture().now;

describe("Activity page", () => {
  it("lists open alerts and resolves one with the X-CiPool header", async () => {
    render(<ActivityPage />);
    const alerts = await section("Open alerts");
    expect(within(alerts).getByText("Worker backing off")).toBeInTheDocument();
    expect(within(alerts).getByText(/builder is backing off/)).toBeInTheDocument();
    await userEvent.click(within(alerts).getByRole("button", { name: "Resolve alert: Worker backing off (builder)" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({ url: "/api/v1/alert-resolve", body: { id: 1 }, headers: { "X-CiPool": "1" } });
    expect(await screen.findByText(/Alert resolved: Worker backing off\./)).toBeInTheDocument();
  });

  it("separates applied routing decisions from recorded previews and keeps resolved alerts folded", async () => {
    withState((d) => {
      d.decisions = [
        ...d.decisions,
        { ...d.decisions[0]!, id: 2, repo: "bob/worker", target: "hosted", reason: "Allowance above reserve plus hysteresis", applied: 0 },
      ];
      d.alerts = [...d.alerts, { ...d.alerts[0]!, id: 2, kind: "spawn-failed", key: "ci-host", detail: "image pull failed", resolved_at: now - 60 }] as unknown as typeof d.alerts;
    });
    render(<ActivityPage />);
    const routing = await section("Routing decisions");
    expect(within(routing).getByText("alice/api")).toBeInTheDocument();
    expect(within(routing).queryByText(/bob\/worker/)).not.toBeInTheDocument();
    const preview = await section("Routing preview");
    expect(within(preview).getByText("bob/worker")).toBeInTheDocument();
    expect(within(preview).getByText(/In dry run the router records/)).toBeInTheDocument();
    expect(within(await section("Open alerts")).getByText("Resolved alerts (1)")).toBeInTheDocument();
  });

  it("starts a background routing preview and loads its completed rows", async () => {
    render(<ActivityPage />);
    const preview = await section("Routing preview");
    const button = within(preview).getByRole("button", { name: "Preview routing" });
    await waitFor(() => expect(button).toBeEnabled());
    const fetcher = vi.mocked(fetch);
    const dispatch = fetcher.getMockImplementation()!;
    fetcher.mockImplementation((input, init) => {
      if (String(input) === "/api/v1/router-preview" && init?.method === "POST") {
        routes["/api/v1/router-preview"] = { body: {
          status: "complete",
          rows: [{ owner: "alice", repo: "alice/api", target: "fleet", reason: "Allowance reached the reserve", used: 1820, remaining: 180, changed: true }],
        }};
        return Promise.resolve(new Response('{"ok":true}', { status: 202 }));
      }
      return dispatch(input, init);
    });
    await userEvent.click(button);
    const latest = await within(preview).findByRole("list", { name: "Latest preview" });
    expect(fetcher).toHaveBeenCalledWith("/api/v1/router-preview", expect.objectContaining({
      method: "POST", body: "{}", headers: expect.objectContaining({ "X-CiPool": "1" }),
    }));
    expect(latest).toHaveTextContent("alice/api");
    expect(latest).toHaveTextContent("Would switch");
    expect(latest).toHaveTextContent("180 min left");
    expect(screen.getByText("Routing preview complete for 1 repository. No GitHub variables changed.")).toBeInTheDocument();
  });

  it("shows worker health, stuck runners, controller loops, finished jobs and timings", async () => {
    withState((d) => {
      const stuck = { name: "cipool-r1", machine: "ci-host", repo: "alice/api", state: "busy", reason: "busy longer than the job limit", auto_unblock: "off" };
      d.stuck_runners = [stuck] as typeof d.stuck_runners;
      d.machines = d.machines.map((m) => (m.name === "ci-host"
        ? { ...m, heartbeat: { ts: now - 30, ok: 1, detail: "" }, failed_probes_1h: 2, stuck_runners: [stuck] }
        : m)) as typeof d.machines;
      d.recent = [{ repo: "alice/api", job_name: "Unit tests", conclusion: "failure", created_at: now - 600, started_at: now - 540,
        completed_at: now - 300, runner_name: "cipool-r9", html_url: "https://github.com/alice/api/actions/runs/9" }] as typeof d.recent;
      d.stats = [{ repo: "alice/api", runner: "pool", jobs: 4, queue_p50: 20, queue_p90: 75, run_p50: 240, run_p90: 600, failed: 1 }] as typeof d.stats;
      d.health.loops.router = { ok: false, checked_at: now - 4000, stale: true };
    });
    render(<ActivityPage />);
    const health = await section("Worker health");
    expect(within(health).getByText("cipool unblock cipool-r1")).toBeInTheDocument();
    expect(within(health).getByText(/2 failed probes in the last hour/)).toBeInTheDocument();
    expect(within(health).getByText("Stuck runner")).toBeInTheDocument();
    const loops = await section("Controller loops");
    expect(within(loops).getByText("Stale")).toBeInTheDocument();
    const finished = await section("Finished jobs");
    expect(within(finished).getByRole("link", { name: "alice/api / Unit tests" })).toHaveAttribute("href", "https://github.com/alice/api/actions/runs/9");
    expect(finished).toHaveTextContent("queued 1m · ran 4m");
    expect(within(finished).getByText("failure")).toBeInTheDocument();
    const timings = await section("Timings");
    const row = within(timings).getByRole("row", { name: /alice\/api/ });
    expect(row).toHaveTextContent("Pool");
    expect(row).toHaveTextContent("20s / 1m");
    expect(row).toHaveTextContent("4m / 10m");
  });

  it("shows the controller's own memory, CPU and per-loop cycle times", async () => {
    withState((d) => {
      d.controller = { age_s: 20, rss_mib: 81.4, peak_rss_mib: 96.2, cpu_seconds: 120, cpu_percent_since_start: 2.4, threads: 11,
        db_mib: 12.6, uptime_s: 5000,
        loops: { tick: { cycles: 40, last_s: 0.3, p50_s: 0.28, p95_s: 0.91, max_s: 2.1, last_cpu_s: 0.12, p95_cpu_s: 0.4 } } };
    });
    render(<ActivityPage />);
    const loops = await section("Controller loops");
    expect(loops).toHaveTextContent("published 20s ago: process 81 MiB (peak 96 MiB) · CPU 2.4% since start · 11 threads · database 13 MiB");
    expect(loops).toHaveTextContent("p95 0.91s · CPU 0.40s · max 2.10s");
  });

  it("says when the controller has not published its figures, or how old they are", async () => {
    withState((d) => { d.controller = null; });
    const { unmount } = render(<ActivityPage />);
    expect(await section("Controller loops")).toHaveTextContent("Process figures appear once the service publishes them");
    unmount();
    withState((d) => {
      d.controller = { age_s: null, rss_mib: 50, peak_rss_mib: 60, cpu_seconds: 1, cpu_percent_since_start: 1, threads: 5, db_mib: 1, uptime_s: 100, loops: {} };
    });
    render(<ActivityPage />);
    expect(await section("Controller loops")).toHaveTextContent("age unknown: process 50 MiB");
  });

  it("shows empty states, rejected writes and load errors", async () => {
    withState((d) => {
      d.decisions = [];
      d.recent = [];
      d.stats = [];
    });
    routes["/api/v1/alert-resolve"] = { status: 400, body: { error: "invalid alert id" } };
    const { unmount } = render(<ActivityPage />);
    expect(await screen.findByText("No routing changes have been applied.")).toBeInTheDocument();
    expect(screen.getByText("No finished jobs recorded yet.")).toBeInTheDocument();
    expect(screen.getByText("No completed jobs in the last 7 days.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /Resolve alert/ }));
    expect(await screen.findByText("Not saved: invalid alert id")).toBeInTheDocument();
    unmount();
    routes["/api/v1/state"] = { status: 500, body: { error: "database locked" } };
    render(<ActivityPage />);
    expect(await screen.findByText("Could not load activity: database locked")).toBeInTheDocument();
  });
});
