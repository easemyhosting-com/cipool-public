import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fakeController, stateFixture, type Post, type Route } from "@/test/controller";

let routes: Record<string, Route>;
let posts: Post[];
beforeEach(() => ({ routes, posts } = fakeController()));
afterEach(() => vi.unstubAllGlobals());

const { default: QueuePage } = await import("./page");

const section = async (name: string) => (await screen.findByRole("heading", { level: 2, name })).closest("section") as HTMLElement;

describe("Queue page", () => {
  it("lists queued pool jobs in dispatch order with priority, age and the dry-run plan", async () => {
    render(<QueuePage />);
    const waiting = await section("Waiting for the pool");
    const rows = within(waiting).getAllByRole("listitem");
    expect(rows).toHaveLength(7);
    expect(rows[0]).toHaveTextContent("Priority 9");
    expect(rows[0]).toHaveTextContent("alice/api · CI");
    expect(rows[0]).toHaveTextContent("Would start a runner on ci-host");
    expect(rows[0]).toHaveTextContent(/\d+m waiting/);
    expect(within(rows[0]!).getByRole("link", { name: /Job logs for Release/ })).toHaveAttribute("href", "https://github.com/alice/api/actions/runs/1000");
    expect(rows[4]).toHaveTextContent("No free slot on a compatible worker");
    expect(screen.getByText(/Dry run\./)).toBeInTheDocument();
  });

  it("links each job to its pull request and job logs, or shows its branch", async () => {
    const data = stateFixture();
    const [first, second] = data.queue.filter((j) => j.pool && j.status === "queued");
    routes["/api/v1/state"] = { body: { ...data, queue: [
      { ...first, pr_number: 79, head_branch: "perf/vitest" },
      { ...second, pr_number: null, head_branch: "main" },
    ] } };
    render(<QueuePage />);
    const rows = within(await section("Waiting for the pool")).getAllByRole("listitem");
    expect(within(rows[0]!).getByRole("link", { name: /PR #79/ })).toHaveAttribute("href", `https://github.com/${first!.repo}/pull/79`);
    expect(within(rows[0]!).getByRole("link", { name: /Job logs/ })).toHaveAttribute("href", first!.html_url);
    expect(within(rows[1]!).queryByRole("link", { name: /PR #/ })).toBeNull();
    expect(rows[1]).toHaveTextContent("main");
    await userEvent.type(screen.getByRole("searchbox"), "#79");
    await waitFor(() => expect(within(screen.getAllByRole("list")[0]!).getAllByRole("listitem")).toHaveLength(1));
  });

  it("keeps unmonitored history separate from current work and priority controls", async () => {
    const data = stateFixture();
    routes["/api/v1/state"] = { body: { ...data, queue: [], unmonitored_queue: [data.queue[0]] } };
    render(<QueuePage />);
    await userEvent.click(await screen.findByText("Unmonitored jobs (1)"));
    expect(screen.getByText("Last seen queued")).toBeVisible();
    expect(within(await section("Waiting for the pool")).queryAllByRole("listitem")).toHaveLength(0);
    expect(screen.queryByRole("button", { name: /Prioritize/ })).toBeNull();
  });

  it("shows running pool jobs with the worker they run on", async () => {
    render(<QueuePage />);
    const running = await section("Running on the pool");
    const rows = within(running).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("Integration tests");
    expect(rows[0]).toHaveTextContent("on ci-host");
    expect(rows[0]).toHaveTextContent(/running/);
  });

  it("prioritizes a job and undoes it, with the X-CiPool header", async () => {
    render(<QueuePage />);
    await userEvent.click(await screen.findByRole("button", { name: "Prioritize alice/web Browser suite (job 1001)" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({ url: "/api/v1/priority", body: { id: 1001, prioritized: true }, headers: { "X-CiPool": "1" } });
    expect(await screen.findByText(/Prioritized runner provisioning for up to one hour\. Dry run/)).toBeInTheDocument();

    const data = stateFixture();
    const queue = data.queue.map((j) => (j.id === 1001 ? { ...j, prioritized: 1, priority_until: data.now + 61 } : j));
    routes["/api/v1/state"] = { body: { ...data, queue } };
    render(<QueuePage />);
    const undo = await screen.findAllByRole("button", { name: "Undo priority for alice/web Browser suite (job 1001)" });
    expect(await screen.findByText("2 min left")).toBeVisible();
    await userEvent.click(undo[0]!);
    await waitFor(() => expect(posts[1]).toMatchObject({ body: { id: 1001, prioritized: false } }));
  });

  it("shows why the controller refused a priority change", async () => {
    routes["/api/v1/priority"] = { status: 409, body: { error: "The job is no longer queued" } };
    render(<QueuePage />);
    await userEvent.click(await screen.findByRole("button", { name: "Prioritize alice/web Browser suite (job 1001)" }));
    expect(await screen.findByText("Not saved: The job is no longer queued")).toBeInTheDocument();
  });

  it("filters by search and pages long queues", async () => {
    const data = stateFixture();
    const base = data.queue[0]!;
    data.queue = [
      ...data.queue,
      ...Array.from({ length: 30 }, (_, i) => ({ ...base, id: 5000 + i, job_name: `Shard ${i}` })),
      { ...base, id: 6000, pool: false, job_name: "Lint", html_url: "https://example.test/not-github", can_prioritize: false },
    ] as typeof data.queue;
    routes["/api/v1/state"] = { body: data };
    render(<QueuePage />);
    const waiting = await section("Waiting for the pool");
    expect(within(waiting).getAllByRole("listitem")).toHaveLength(25);
    await userEvent.click(within(waiting).getByRole("button", { name: "Show 12 more" }));
    expect(within(waiting).getAllByRole("listitem")).toHaveLength(37);
    expect(screen.getByText("Hosted jobs (1)")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Lint/ })).not.toBeInTheDocument();
    expect(screen.getByText("Lint")).toBeInTheDocument();

    await userEvent.type(screen.getByRole("searchbox", { name: "Search jobs" }), "shard 29");
    expect(within(waiting).getAllByRole("listitem")).toHaveLength(1);
    await userEvent.clear(screen.getByRole("searchbox", { name: "Search jobs" }));
    await userEvent.type(screen.getByRole("searchbox", { name: "Search jobs" }), "nothing-matches");
    expect(within(waiting).getByText("No queued pool jobs match your search.")).toBeInTheDocument();
  });

  it("does not trust a stale plan, hides the action for ineligible jobs and handles an empty queue", async () => {
    const data = stateFixture();
    data.plan_checked_at = data.now - 600;
    data.queue = data.queue.map((j) => ({ ...j, can_prioritize: false }));
    routes["/api/v1/state"] = { body: data };
    const { unmount } = render(<QueuePage />);
    expect((await screen.findAllByText("Waiting for a fresh dispatch plan")).length).toBe(7);
    expect(screen.queryByRole("button", { name: /Prioritize/ })).not.toBeInTheDocument();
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
