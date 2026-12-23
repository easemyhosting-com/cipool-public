import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fakeController, stateFixture, type Post, type Route } from "@/test/controller";

let routes: Record<string, Route>;
let posts: Post[];
beforeEach(() => ({ routes, posts } = fakeController()));
afterEach(() => vi.unstubAllGlobals());

const { default: QueuePage } = await import("./page");

const section = async (name: string) => (await screen.findByRole("heading", { level: 2, name })).closest("section") as HTMLElement;

const table = (name: string) => screen.findByRole("table", { name });
const waitingTable = () => table("Jobs waiting for the pool");
const rowOf = (scope: HTMLElement, name: RegExp) =>
  within(scope).getAllByRole("row").find((r) => name.test(within(r).queryByRole("rowheader")?.textContent ?? ""))!;
const setQueue = (change: (jobs: ReturnType<typeof stateFixture>["queue"]) => object[], extra: object = {}) => {
  const data = stateFixture();
  routes["/api/v1/state"] = { body: { ...data, queue: change(data.queue), ...extra } };
  return data;
};

describe("Queue page", () => {
  it("groups waiting jobs by profile, repository and branch, with age and the dry-run plan", async () => {
    render(<QueuePage />);
    const waiting = await waitingTable();
    const names = within(waiting).getAllByRole("rowheader").map((r) => r.textContent);
    expect(names.slice(0, 3)).toEqual(["alice5 jobs", expect.stringMatching(/^api3 jobs · Best effort/), "Unknown branch3 jobs"]);
    const release = rowOf(waiting, /^Release/);
    expect(release).toHaveTextContent("Would start a runner on ci-host");
    expect(release).toHaveTextContent(/\d+[mh] waiting/);
    expect(release).toHaveTextContent("Not enough data");
    expect(within(release).getByRole("link", { name: /Job logs for Release/ })).toHaveAttribute("href", "https://github.com/alice/api/actions/runs/1000");
    expect(within(waiting).getAllByText("No free slot on a compatible worker").length).toBeGreaterThan(0);
    expect(within(rowOf(waiting, /^Unknown branch/)).queryByRole("button", { name: /Prioritize/ })).toBeNull();
    expect(screen.getByText(/Dry run\./)).toBeInTheDocument();
  });

  it("collapses and expands one group or all of them", async () => {
    render(<QueuePage />);
    const waiting = await waitingTable();
    const all = within(waiting).getAllByRole("row").length;
    await userEvent.click(within(rowOf(waiting, /^api/)).getByRole("button", { name: /^api/ }));
    expect(rowOf(waiting, /^Release/)).toBeUndefined();
    expect(rowOf(waiting, /^Browser suite/)).toBeDefined();
    await userEvent.click(screen.getByRole("button", { name: "Collapse all" }));
    expect(within(waiting).getAllByRole("rowheader")).toHaveLength(2);
    await userEvent.click(screen.getByRole("button", { name: "Expand all" }));
    expect(within(waiting).getAllByRole("row")).toHaveLength(all);
  });

  it("names a branch after its pull request and finds it by number", async () => {
    setQueue(([first, second]) => [
      { ...first, pr_number: 79, head_branch: "perf/vitest", exact: true },
      { ...second, repo: "alice/web", pr_number: null, head_branch: "main" },
    ]);
    render(<QueuePage />);
    const waiting = await waitingTable();
    expect(rowOf(waiting, /^PR #79/)).toHaveTextContent("perf/vitest");
    expect(within(waiting).getByRole("link", { name: "Open PR #79 on GitHub" })).toHaveAttribute("href", "https://github.com/alice/api/pull/79");
    expect(rowOf(waiting, /^main/)).toBeDefined();
    expect(rowOf(waiting, /^api/)).toHaveTextContent("Exact");
    await userEvent.type(screen.getByRole("searchbox"), "#79");
    expect(rowOf(waiting, /^main/)).toBeUndefined();
  });

  it("compares GitHub and pool times per job and per group", async () => {
    routes["/api/v1/comparison?days=90"] = { body: {
      jobs: [{ repo: "alice/api", workflow: "CI", job: "Release", hosted: { runs: 3, run_p50_seconds: 240 }, pool: { runs: 2, run_p50_seconds: 360 },
        workers: [{ worker: "ci-host", timed_runs: 2, run_p50_seconds: 300 }], saving_basis: "hosted median", saved_minutes: 8, saved_usd: 0.06 }],
      totals: { saved_minutes: 8, saved_usd: 0.06, pool_runs_priced_from_pool_time: 0, extra_run_minutes: 4 },
    } };
    render(<QueuePage />);
    const waiting = await waitingTable();
    await waitFor(() => expect(rowOf(waiting, /^Release/)).toHaveTextContent("GitHub4mPool6m"));
    expect(rowOf(waiting, /^api/)).toHaveTextContent("Pool 1.5× slower");
    await userEvent.click(within(waiting).getByRole("button", { name: /^Worker for alice\/api Release \(job 1000\)/ }));
    expect(within(waiting).getByRole("button", { name: /^ci-host/ })).toHaveTextContent("Usually 5m here");
  });

  it("prioritizes a branch, repository and profile, and shows what each job inherits", async () => {
    setQueue((jobs) => jobs.map((j) => ({ ...j, head_branch: "fix", boost_scope: j.repo === "alice/api" ? "repo" : "" })),
      { queue_rules: [{ scope: "repo", target: "alice/api", branch: "", prioritized: 1, machine: "", machine_mode: "" }] });
    render(<QueuePage />);
    const waiting = await waitingTable();
    expect(within(rowOf(waiting, /^Release/)).getByText("Via repository")).toBeVisible();
    expect(within(rowOf(waiting, /^fix/)).getByText("Via repository")).toBeVisible();
    await userEvent.click(within(waiting).getByRole("button", { name: "Undo priority for alice/api" }));
    await userEvent.click(within(waiting).getByRole("button", { name: "Prioritize alice/api fix" }));
    await userEvent.click(within(waiting).getByRole("button", { name: "Prioritize alice" }));
    expect(posts.map((p) => [p.url, p.body])).toEqual([
      ["/api/v1/queue-rule", { scope: "repo", target: "alice/api", prioritized: false }],
      ["/api/v1/queue-rule", { scope: "branch", target: "alice/api", branch: "fix", prioritized: true }],
      ["/api/v1/queue-rule", { scope: "owner", target: "alice", prioritized: true }],
    ]);
    expect(await screen.findByText(/alice goes first until you undo it\. Dry run/)).toBeInTheDocument();
  });

  it("prefers or requires a worker for one job, and clears the choice", async () => {
    render(<QueuePage />);
    let waiting = await waitingTable();
    const open = /^Worker for alice\/api Release \(job 1000\)/;
    await userEvent.click(within(waiting).getByRole("button", { name: open }));
    const picker = within(waiting).getByRole("group", { name: "Worker for Release" });
    expect(within(picker).getByRole("button", { name: /^ci-host/ })).toHaveTextContent("8 CPU");
    await userEvent.click(within(picker).getByRole("button", { name: "Only" }));
    expect(posts).toHaveLength(0);
    expect(picker).toHaveTextContent("Choose a worker above. Waits until this worker has room");
    await userEvent.click(within(picker).getByRole("button", { name: /^ci-host/ }));
    expect(posts[0]).toMatchObject({ url: "/api/v1/queue-rule", body: { scope: "job", target: 1000, mode: "only", machine: "ci-host" } });
    cleanup();

    setQueue((jobs) => jobs.map((j) => (j.id === 1000 ? { ...j, placement: { machine: "ci-host", mode: "only", scope: "job" } } : j)));
    render(<QueuePage />);
    waiting = await waitingTable();
    await userEvent.click(within(waiting).getByRole("button", { name: /Release \(job 1000\): Only ci-host/ }));
    await userEvent.click(within(waiting).getByRole("button", { name: "Any" }));
    expect(posts[1]).toMatchObject({ body: { scope: "job", target: 1000, mode: "any" } });
  });

  it("shows an inherited worker choice and keeps the saved mode when a change is refused", async () => {
    setQueue((jobs) => jobs.map((j) => (j.id === 1000 ? { ...j, placement: { machine: "ci-host", mode: "only", scope: "repo" } } : j)));
    render(<QueuePage />);
    const waiting = await waitingTable();
    await userEvent.click(within(waiting).getByRole("button", { name: /Release \(job 1000\): Only ci-host/ }));
    const picker = within(waiting).getByRole("group", { name: "Worker for Release" });
    expect(within(picker).getByRole("button", { name: "Inherit" })).toHaveAttribute("aria-pressed", "true");
    expect(picker).toHaveTextContent("Follows the repository: only ci-host.");
    routes["/api/v1/queue-rule"] = { status: 409, body: { error: "Choose a registered worker." } };
    await userEvent.click(within(picker).getByRole("button", { name: /^build-node/ }));
    expect(await screen.findByText("Not saved: Choose a registered worker.")).toBeInTheDocument();
    expect(within(picker).getByRole("button", { name: "Inherit" })).toHaveAttribute("aria-pressed", "true");
  });

  it("describes the repository's choice that clearing a job's own one restores", async () => {
    setQueue((jobs) => jobs.map((j) => (j.id === 1000 ? { ...j, placement: { machine: "build-node", mode: "only", scope: "job" } } : j)),
      { queue_rules: [{ scope: "repo", target: "alice/api", branch: "", prioritized: 0, machine: "ci-host", machine_mode: "only" }] });
    render(<QueuePage />);
    const waiting = await waitingTable();
    await userEvent.click(within(waiting).getByRole("button", { name: /Release \(job 1000\): Only build-node/ }));
    const picker = within(waiting).getByRole("group", { name: "Worker for Release" });
    expect(within(picker).getByRole("button", { name: "Only" })).toHaveAttribute("aria-pressed", "true");
    expect(within(picker).getByRole("button", { name: "Inherit" })).toBeEnabled();
  });

  it("collapses matches during a search and opens them again for the next one", async () => {
    render(<QueuePage />);
    const search = await screen.findByRole("searchbox");
    await userEvent.type(search, "releas");
    const waiting = await waitingTable();
    expect(rowOf(waiting, /^Release/)).toBeDefined();
    await userEvent.click(screen.getByRole("button", { name: "Collapse all" }));
    expect(rowOf(waiting, /^Release/)).toBeUndefined();
    await userEvent.type(search, "e");
    expect(rowOf(waiting, /^Release/)).toBeDefined();
  });

  it("does not call a repository exact because a search hides its other jobs", async () => {
    setQueue(([first, second]) => [{ ...first, exact: true }, { ...second, repo: first!.repo, job_name: "Other" }]);
    render(<QueuePage />);
    await userEvent.type(await screen.findByRole("searchbox"), "release");
    expect(rowOf(await waitingTable(), /^api/)).toHaveTextContent("1 job · Best effort");
  });

  it("keeps the picker disabled until a saved choice is shown", async () => {
    render(<QueuePage />);
    const waiting = await waitingTable();
    await userEvent.click(within(waiting).getByRole("button", { name: /^Worker for alice\/api Release \(job 1000\)/ }));
    const picker = within(waiting).getByRole("group", { name: "Worker for Release" });
    const answer = globalThis.fetch;
    let release = () => {};
    const held = new Promise<void>((resolve) => { release = resolve; });
    vi.stubGlobal("fetch", async (...args: Parameters<typeof fetch>) => {
      if (args[1]?.method !== "POST") await held;
      return answer(...args);
    });
    await userEvent.click(within(picker).getByRole("button", { name: /^ci-host/ }));
    await screen.findByText(/^Release uses ci-host first\./);
    expect(within(picker).getByRole("button", { name: "Only" })).toBeDisabled();
    release();
    await waitFor(() => expect(within(picker).getByRole("button", { name: "Only" })).toBeEnabled());
  });

  it("lists saved choices so they can be undone while nothing is queued", async () => {
    setQueue(() => [], { queue_rules: [{ scope: "branch", target: "alice/api", branch: "fix", prioritized: 1, machine: "ci-host", machine_mode: "prefer" }] });
    render(<QueuePage />);
    await userEvent.click(await screen.findByText("Saved choices (1)"));
    await userEvent.click(screen.getByRole("button", { name: "Undo saved priority for alice/api fix" }));
    await userEvent.click(screen.getByRole("button", { name: "Undo saved worker ci-host for alice/api fix" }));
    expect(posts.map((p) => p.body)).toEqual([
      { scope: "branch", target: "alice/api", branch: "fix", prioritized: false },
      { scope: "branch", target: "alice/api", branch: "fix", mode: "any" },
    ]);
  });

  it("keeps unmonitored history separate from current work and priority controls", async () => {
    const data = stateFixture();
    routes["/api/v1/state"] = { body: { ...data, queue: [], unmonitored_queue: [data.queue[0]] } };
    render(<QueuePage />);
    await userEvent.click(await screen.findByText("Unmonitored jobs (1)"));
    expect(screen.getByText("Last seen queued")).toBeVisible();
    expect(within(await section("Waiting for the pool")).queryByRole("table")).toBeNull();
    expect(screen.queryByRole("button", { name: /Prioritize/ })).toBeNull();
  });

  it("shows running pool jobs with the worker they run on", async () => {
    render(<QueuePage />);
    const row = rowOf(await table("Jobs running on the pool"), /^Integration tests/);
    expect(row).toHaveTextContent("ci-host");
    expect(row).toHaveTextContent(/running/);
  });

  it("prioritizes a job and undoes it, with the X-CiPool header", async () => {
    render(<QueuePage />);
    await userEvent.click(await screen.findByRole("button", { name: "Prioritize alice/web Browser suite (job 1001)" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({ url: "/api/v1/priority", body: { id: 1001, prioritized: true }, headers: { "X-CiPool": "1" } });
    expect(await screen.findByText(/Prioritized runner provisioning for up to one hour\. Dry run/)).toBeInTheDocument();
    cleanup();

    const data = stateFixture();
    setQueue((jobs) => jobs.map((j) => (j.id === 1001 ? { ...j, prioritized: 1, boost_scope: "job", priority_until: data.now + 61 } : j)));
    render(<QueuePage />);
    const undo = await screen.findByRole("button", { name: "Undo priority for alice/web Browser suite (job 1001)" });
    expect(screen.getByText("2 min left")).toBeVisible();
    await userEvent.click(undo);
    await waitFor(() => expect(posts[1]).toMatchObject({ body: { id: 1001, prioritized: false } }));
  });

  it("shows why the controller refused a priority change", async () => {
    routes["/api/v1/priority"] = { status: 409, body: { error: "The job is no longer queued" } };
    render(<QueuePage />);
    await userEvent.click(await screen.findByRole("button", { name: "Prioritize alice/web Browser suite (job 1001)" }));
    expect(await screen.findByText("Not saved: The job is no longer queued")).toBeInTheDocument();
  });

  it("starts long queues with branches collapsed and opens them for a search", async () => {
    setQueue((jobs) => [
      ...jobs,
      ...Array.from({ length: 30 }, (_, i) => ({ ...jobs[0]!, id: 5000 + i, job_name: `Shard ${i}` })),
      { ...jobs[0]!, id: 6000, pool: false, job_name: "Lint", html_url: "https://example.test/not-github", can_prioritize: false },
    ]);
    render(<QueuePage />);
    const waiting = await waitingTable();
    expect(rowOf(waiting, /^Unknown branch/)).toBeDefined();
    expect(rowOf(waiting, /^Shard/)).toBeUndefined();
    expect(screen.getByText("Hosted jobs (1)")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Lint/ })).not.toBeInTheDocument();
    const search = screen.getByRole("searchbox", { name: "Search jobs" });
    await userEvent.type(search, "shard 29");
    expect(within(waiting).getAllByRole("rowheader")).toHaveLength(4);
    await userEvent.clear(search);
    await userEvent.type(search, "nothing-matches");
    expect(screen.getByText("No queued pool jobs match your search.")).toBeInTheDocument();
  });

  it("does not trust a stale plan, hides the actions for ineligible jobs and handles an empty queue", async () => {
    const data = stateFixture();
    setQueue((jobs) => jobs.map((j) => ({ ...j, can_prioritize: false })), { plan_checked_at: data.now - 600 });
    const { unmount } = render(<QueuePage />);
    expect((await screen.findAllByText("Waiting for a fresh dispatch plan")).length).toBe(7);
    expect(screen.queryByRole("button", { name: /Prioritize|^Worker for/ })).not.toBeInTheDocument();
    unmount();
    routes["/api/v1/state"] = { body: { ...stateFixture(), queue: [], live: true } };
    render(<QueuePage />);
    expect(await screen.findByText("No jobs waiting for the pool.")).toBeInTheDocument();
    expect(screen.getByText("Nothing is running on the pool.")).toBeInTheDocument();
    expect(screen.getByText(/Live\./)).toBeInTheDocument();
  });

  it("marks running jobs on untracked runners and reports load errors", async () => {
    const data = stateFixture();
    data.machines = data.machines.map((m) => ({ ...m, runners: [] }));
    data.queue = data.queue.map((j) => (j.status === "in_progress" ? { ...j, started_at: null } : j)) as typeof data.queue;
    routes["/api/v1/state"] = { body: data };
    const { unmount } = render(<QueuePage />);
    expect((await screen.findAllByText("Untracked runner")).length).toBe(2);
    expect(screen.getAllByText(/old$/).length).toBe(2);
    unmount();
    routes["/api/v1/state"] = { status: 503, body: {} };
    render(<QueuePage />);
    expect(await screen.findByText(/Could not load the queue: Request failed \(HTTP 503\)/)).toBeInTheDocument();
  });
});
