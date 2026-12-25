import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { fakeController, stateFixture, type Post, type Route } from "@/test/controller";

vi.mock("@/components/WorkerBootstrap", () => ({ WorkerBootstrap: () => null }));

let routes: Record<string, Route>;
let posts: Post[];
beforeEach(() => ({ routes, posts } = fakeController()));
afterEach(() => vi.unstubAllGlobals());

const { default: WorkersPage } = await import("./page");

const row = async (name: string) => {
  const heading = await screen.findByRole("heading", { level: 2, name });
  return heading.closest("li") as HTMLElement;
};

function withMachine(name: string, over: Record<string, unknown>) {
  const data = stateFixture();
  data.machines = data.machines.map((m) => (m.name === name ? { ...m, ...over } : m)) as typeof data.machines;
  routes["/api/v1/state"] = { body: data };
}

describe("Workers page", () => {
  it("lists only tagged workers by default and explains how to make a device a worker", async () => {
    const data = stateFixture();
    data.tailscale = { state: "connected", detail: "" } as typeof data.tailscale;
    data.worker_tags = ["tag:cipool-worker"];
    data.machines = data.machines.map((m) => (m.name === "spare" ? { ...m, tagged: false, tags: [] } : { ...m, tagged: true })) as typeof data.machines;
    routes["/api/v1/state"] = { body: data };
    render(<WorkersPage />);
    expect(await screen.findByText(/can become workers/)).toHaveTextContent("tag:cipool-worker");
    const filter = screen.getByRole("checkbox", { name: /Registered workers only/ });
    expect(filter).toBeChecked();
    expect(screen.getByText(/1 other tailnet device hidden/)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { level: 2, name: "spare" })).not.toBeInTheDocument();

    await userEvent.click(filter);
    const device = await row("spare");
    expect(within(device).getByText("Not a worker")).toBeInTheDocument();
    expect(within(device).getByText(/add the tag in Tailscale/)).toBeInTheDocument();
    expect(within(device).getByRole("link", { name: "How to tag a worker" })).toHaveAttribute("href", expect.stringContaining("tailscale.md#"));
    expect(within(device).queryByRole("button")).not.toBeInTheDocument();
    expect(within(device).queryByText("Worker settings")).not.toBeInTheDocument();
  });

  it("removes a disabled worker only after confirmation", async () => {
    withMachine("spare", { enabled: 0, runners: [], in_inventory: false });
    routes["/api/v1/remove-machine"] = { body: { ok: true } };
    render(<WorkersPage />);
    const worker = await row("spare");
    await userEvent.click(within(worker).getByRole("button", { name: "Remove spare" }));
    expect(posts).toEqual([]);
    await userEvent.click(within(worker).getByRole("button", { name: "Keep" }));
    expect(within(worker).queryByRole("group", { name: "Confirm removing spare" })).not.toBeInTheDocument();
    await userEvent.click(within(worker).getByRole("button", { name: "Remove spare" }));
    await userEvent.click(within(worker).getByRole("button", { name: "Remove worker" }));
    await waitFor(() => expect(posts).toEqual([expect.objectContaining({ body: { name: "spare" } })]));
  });

  it.each([
    ["enabled", { enabled: 1, in_inventory: false }],
    ["still running a job", { enabled: 0, in_inventory: false, runners: [{ name: "runner-1", repo: "alice/api", state: "busy" }] }],
    ["a discovered device nobody set up", { enabled: 0, in_inventory: true, kind: "ssh", node_id: "n1", ever_enabled: 0, slots: 0 }],
    ["named in the configuration", { enabled: 0, in_inventory: true, kind: "static-ssh" }],
  ])("does not offer to remove a worker that is %s", async (_, over) => {
    withMachine("spare", { runners: [], ...over });
    render(<WorkersPage />);
    expect(within(await row("spare")).queryByRole("button", { name: "Remove spare" })).not.toBeInTheDocument();
  });

  it("keeps a device that lost its tag listed with its runners until they exit", async () => {
    const data = stateFixture();
    data.tailscale = { state: "connected", detail: "" } as typeof data.tailscale;
    data.worker_tags = ["tag:cipool-worker"];
    data.machines = data.machines.map((m) => (m.name === "spare"
      ? { ...m, tagged: false, tags: [], enabled: 1, runners: [{ name: "runner-1", repo: "alice/api", state: "idle" }] }
      : { ...m, tagged: true })) as typeof data.machines;
    routes["/api/v1/state"] = { body: data };
    render(<WorkersPage />);
    const device = await row("spare");
    expect(within(device).getByText("Not a worker")).toBeInTheDocument();
    expect(within(device).getByRole("list", { name: "Runners on spare" })).toHaveTextContent("runner-1 · alice/api · idle");
    expect(within(device).getByText(/a runner already waiting can still take one job/)).toBeInTheDocument();
    expect(within(device).queryByRole("button")).not.toBeInTheDocument();
  });

  it("scrolls to and focuses a linked worker, tagged or not, once the inventory loads", async () => {
    const data = stateFixture();
    data.worker_tags = ["tag:cipool-worker"];
    data.machines = data.machines.map((m) => (m.name === "spare"
      ? { ...m, tagged: false, tags: [], runners: [{ name: "runner-1", repo: "alice/api", state: "idle" }] }
      : { ...m, tagged: true })) as typeof data.machines;
    routes["/api/v1/state"] = { body: data };
    const scroll = vi.fn();
    const original = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scroll;
    onTestFinished(() => {
      Element.prototype.scrollIntoView = original;
      window.history.replaceState(null, "", "#");
    });
    for (const name of ["spare", data.machines.find((m) => m.name !== "spare")!.name]) {
      window.history.replaceState(null, "", `#worker-${name}`);
      const { unmount } = render(<WorkersPage />);
      const device = await row(name);
      await waitFor(() => expect(device).toHaveFocus());
      unmount();
    }
    // A linked untagged device with no runners is shown even though the filter hides other untagged devices.
    data.machines = data.machines.map((m) => (m.name === "spare" ? { ...m, runners: [] } : m)) as typeof data.machines;
    routes["/api/v1/state"] = { body: data };
    window.history.replaceState(null, "", "#worker-spare");
    render(<WorkersPage />);
    await waitFor(() => expect(screen.getByRole("heading", { level: 2, name: "spare" }).closest("li")).toHaveFocus());
    expect(scroll).toHaveBeenCalledTimes(3);
  });

  it("keeps every device configurable when no worker tag is configured", async () => {
    const data = stateFixture();
    data.tailscale = { state: "connected", detail: "" } as typeof data.tailscale;
    routes["/api/v1/state"] = { body: data };
    render(<WorkersPage />);
    expect(await screen.findByText(/Every Linux and macOS tailnet device is listed/)).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /Registered workers only/ })).not.toBeInTheDocument();
    expect(screen.queryByText("Not a worker")).not.toBeInTheDocument();
  });

  it("shows a Kubernetes worker's namespace and that headroom is not measured", async () => {
    withMachine("spare", {
      kind: "kubernetes", enabled: 1, slots: 2, capacity_checked_at: null, docker_mode: "", ssh_user: "",
      backend: { type: "kubernetes", namespace: "ci-runners", measures_headroom: false },
    });
    render(<WorkersPage />);
    const cluster = await row("spare");
    expect(within(cluster).getByText("Kubernetes · namespace ci-runners")).toBeInTheDocument();
    expect(within(cluster).getByText("Not measured · the cluster schedules pods")).toBeInTheDocument();
    expect(within(cluster).getByText("One pod per job")).toBeInTheDocument();
    expect(within(cluster).getByText(/^Linux/)).toBeInTheDocument();
    expect(within(cluster).queryByText("Worker settings")).not.toBeInTheDocument();
    expect(within(cluster).getByText(/come from/)).toHaveTextContent("[kubernetes_workers.spare]");
  });

  it("falls back to the kind when an older controller sends the stored backend config", async () => {
    withMachine("builder", { backend: '{"namespace":"x"}' });
    render(<WorkersPage />);
    expect(within(await row("builder")).getByText("Docker over SSH · registered")).toBeInTheDocument();
  });

  it("lists every worker with state, slots, platform, Docker mode, backend and allow-list", async () => {
    render(<WorkersPage />);
    expect(screen.getByText(/Drain pauses new launches/)).toBeVisible();
    const laptop = await row("laptop");
    expect(within(laptop).getByText("Offline")).toBeInTheDocument();
    expect(within(laptop).getByText("Only alice")).toBeInTheDocument();
    expect(within(laptop).getByText("Rootless Docker")).toBeInTheDocument();
    expect(within(laptop).getByText(/macOS/)).toBeInTheDocument();
    const ciHost = await row("ci-host");
    expect(within(ciHost).getByText("In use")).toBeInTheDocument();
    expect(within(ciHost).getByText("2 busy / 4 slots")).toBeInTheDocument();
    expect(within(ciHost).getByRole("list", { name: "Runners on ci-host" })).toHaveTextContent("cipool-fixture-1");
    expect(within(await row("build-node")).getByText("Rootful Docker")).toBeInTheDocument();
    const builder = await row("builder");
    expect(within(builder).getByText("Docker over SSH · registered")).toBeInTheDocument();
    expect(within(builder).getByText("Backing off")).toBeInTheDocument();
    expect(within(builder).getByText(/Docker probe failed · retry in/)).toBeInTheDocument();
    expect(within(await row("spare")).getByText("Paused")).toBeInTheDocument();
    expect(screen.getByText(/Dry run\./)).toBeInTheDocument();
  });

  it("drains a worker with the X-CiPool header and says what dry run does", async () => {
    render(<WorkersPage />);
    await userEvent.click(within(await row("ci-host")).getByRole("button", { name: "Drain" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({ url: "/api/v1/machine", body: { name: "ci-host", enabled: false }, headers: { "X-CiPool": "1" } });
    expect(await screen.findByText(/Draining ci-host.*Dry run: the controller records this/)).toBeInTheDocument();
  });

  it("resumes a paused worker that has slots", async () => {
    withMachine("build-node", { enabled: 0, ever_enabled: 1 });
    render(<WorkersPage />);
    await userEvent.click(within(await row("build-node")).getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(posts[0]).toMatchObject({ url: "/api/v1/machine", body: { name: "build-node", enabled: true } }));
  });

  it("enables a new worker only after its connection check passed", async () => {
    withMachine("spare", { slots: 2 });
    render(<WorkersPage />);
    const spare = await row("spare");
    expect(within(spare).queryByRole("button", { name: /Enable|Resume/ })).not.toBeInTheDocument();
    expect(within(spare).getByText("Check the connection, then enable it.")).toBeInTheDocument();
  });

  it("enables a checked worker with one slot", async () => {
    withMachine("spare", { connection: { status: "ready", checked_at: 1 } });
    render(<WorkersPage />);
    const spare = await row("spare");
    expect(within(spare).getByText(/Passed\. Docker works on the controller host/)).toBeInTheDocument();
    await userEvent.click(within(spare).getByRole("button", { name: "Enable with 1 slot" }));
    await waitFor(() => expect(posts[0]).toMatchObject({ body: { name: "spare", enabled: true, slots: 1 } }));
  });

  it("checks a connection without the dry-run note", async () => {
    routes["/api/v1/check-machine"] = { body: { connection: { status: "docker_access", checked_at: 1 } } };
    render(<WorkersPage />);
    await userEvent.click(within(await row("builder")).getByRole("button", { name: "Check connection to builder" }));
    const status = await screen.findByText(/builder: Signed in, but Docker isn't usable/);
    expect(status).not.toHaveTextContent("Dry run");
    expect(posts[0]).toMatchObject({ url: "/api/v1/check-machine", body: { name: "builder" } });
  });

  it("saves only the settings that changed", async () => {
    render(<WorkersPage />);
    const builder = await row("builder");
    await userEvent.click(within(builder).getByText("Worker settings"));
    const save = within(builder).getByRole("button", { name: "Save settings" });
    expect(save).toBeDisabled();
    const slots = within(builder).getByLabelText(/Total slots/);
    await userEvent.clear(slots);
    await userEvent.type(slots, "40");
    expect(within(builder).getByText("Enter 0–32")).toBeInTheDocument();
    expect(save).toBeDisabled();
    await userEvent.clear(slots);
    await userEvent.type(slots, "3");
    await userEvent.selectOptions(within(builder).getByLabelText("Class"), "opportunistic");
    await userEvent.type(within(builder).getByLabelText(/Only run/), "alice, bob/worker");
    await userEvent.clear(within(builder).getByLabelText("Worker login"));
    await userEvent.type(within(builder).getByLabelText("Worker login"), "ci");
    await userEvent.click(save);
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]!.body).toEqual({ name: "builder", slots: 3, class: "opportunistic", allowed: "alice, bob/worker", ssh_user: "ci" });
  });

  it("explains when a worker has no room for a runner", async () => {
    withMachine("builder", {
      enabled: 1,
      fit: { cpu_free: 1.1, memory_free_mib: 1739, cpu_needed: 1, memory_needed_mib: 3072, reserve_cpus: 0.25, reserve_memory_mib: 1024, fits: false },
    });
    render(<WorkersPage />);
    const builder = await row("builder");
    expect(within(builder).getByText(/Not enough room for a runner/)).toHaveTextContent(
      "1.7 GiB memory free after a 1.0 GiB reserve; a runner needs 3.0 GiB");
    expect(within(builder).getByText(/Not enough room for a runner/)).not.toHaveTextContent("CPU free");
  });

  it("says how much memory active runners may still use", async () => {
    withMachine("builder", {
      enabled: 1,
      fit: { cpu_free: 6, memory_free_mib: 1024, cpu_needed: 1, memory_needed_mib: 3072, reserve_cpus: 0.25, reserve_memory_mib: 1024, memory_held_mib: 2572, fits: false },
    });
    render(<WorkersPage />);
    const builder = await row("builder");
    expect(within(builder).getByText(/Not enough room for a runner/)).toHaveTextContent(
      "1.0 GiB memory free after a 1.0 GiB reserve and 2.5 GiB that active runners may still use; a runner needs 3.0 GiB");
  });

  it("saves a per-worker reserve as a number or a percentage and refuses anything else", async () => {
    render(<WorkersPage />);
    const builder = await row("builder");
    await userEvent.click(within(builder).getByText("Worker settings"));
    const save = within(builder).getByRole("button", { name: "Save settings" });
    const memory = within(builder).getByLabelText(/^Keep memory free/);
    await userEvent.type(memory, "2 GiB");
    expect(within(builder).getByRole("alert")).toHaveTextContent("percentage up to 90%");
    expect(save).toBeDisabled();
    await userEvent.clear(memory);
    await userEvent.type(memory, "20%");
    await userEvent.type(within(builder).getByLabelText(/^Keep CPU free/), "0.5");
    await userEvent.click(save);
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]!.body).toEqual({ name: "builder", reserve_cpus: "0.5", reserve_memory: "20%" });
  });

  it("saves which job sizes a worker takes at once", async () => {
    render(<WorkersPage />);
    const builder = await row("builder");
    await userEvent.click(within(builder).getByText("Worker settings"));
    const field = within(builder).getByLabelText(/^Job sizes at once/);
    await userEvent.type(field, "large:1");
    expect(within(builder).getByRole("alert")).toHaveTextContent("SIZE:N pairs");
    for (const [text, valid] of [["standard:1small:1", false], [",small:1", false], ["small:1,small:2", false], ["small:1, standard:1", true]] as const) {
      await userEvent.clear(field);
      await userEvent.type(field, text);
      expect(within(builder).queryByRole("alert") === null, text).toBe(valid);
    }
    await userEvent.clear(field);
    await userEvent.type(field, "standard:1,small:1");
    await userEvent.click(within(builder).getByRole("button", { name: "Save settings" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]!.body).toEqual({ name: "builder", accepts: "standard:1,small:1" });
  });

  it("shows the controller's reason when a change is rejected", async () => {
    routes["/api/v1/machine"] = { status: 400, body: { error: "slots cannot be lower than the number of active runners" } };
    render(<WorkersPage />);
    await userEvent.click(within(await row("ci-host")).getByRole("button", { name: "Drain" }));
    expect(await screen.findByText("Not saved: slots cannot be lower than the number of active runners")).toBeInTheDocument();
  });

  it("reports health problems and how to unblock a stuck runner", async () => {
    withMachine("ci-host", {
      silent: true, failed_probes_1h: 2, heartbeat: { ts: stateFixture().now - 120, ok: 0, detail: "probe failed" },
      stuck_runners: [{ name: "cipool-fixture-1", machine: "ci-host", repo: "alice/api", state: "busy", reason: "worker silent", auto_unblock: "off" }],
    });
    render(<WorkersPage />);
    const ciHost = await row("ci-host");
    expect(within(ciHost).getByText("No successful heartbeat recently")).toBeInTheDocument();
    expect(within(ciHost).getByText("2 failed probes in the last hour")).toBeInTheDocument();
    expect(within(ciHost).getByText("Failed · 2m ago")).toBeInTheDocument();
    expect(within(ciHost).getByText("cipool unblock cipool-fixture-1")).toBeInTheDocument();
  });

  it("says why a starting runner pod is not running yet", async () => {
    withMachine("ci-host", {
      runners: [
        { name: "cipool-fixture-1", repo: "alice/api", state: "starting", wait_reason: "no node can take the pod: 0/1 nodes are available: 1 Insufficient cpu" },
        { name: "cipool-fixture-2", repo: "alice/api", state: "starting", wait_reason: null },
      ],
    });
    render(<WorkersPage />);
    const ciHost = await row("ci-host");
    expect(within(ciHost).getAllByText(/is waiting:/)).toHaveLength(1);
    expect(within(ciHost).getByText("Runner cipool-fixture-1 is waiting:").parentElement)
      .toHaveTextContent("no node can take the pod: 0/1 nodes are available: 1 Insufficient cpu.");
  });

  it("shows live use per runner and for the node, and what was not measured", async () => {
    withMachine("ci-host", {
      runners: [
        { name: "cipool-fixture-1", repo: "alice/api", state: "busy" },
        { name: "cipool-fixture-2", repo: "alice/api", state: "busy" },
      ],
      live_usage: {
        runners: { "cipool-fixture-1": { memory_mib: 640, cpu: 0.5 } },
        node: [{ name: "node-a", cpu_used: 2.5, cpu_total: 4, memory_used_mib: 4096, memory_total_mib: null }],
        source: { pods: "metrics-server", node: "metrics-server" }, errors: [], at: 1, stale: false,
      },
    });
    render(<WorkersPage />);
    const ciHost = await row("ci-host");
    const runners = within(ciHost).getByRole("list", { name: "Runners on ci-host" });
    expect(runners).toHaveTextContent("cipool-fixture-1 · alice/api · busy · 640 MiB, 0.50 CPU");
    expect(runners).toHaveTextContent("cipool-fixture-2 · alice/api · busy · use not measured");
    expect(within(ciHost).getByText(/Node node-a:/).parentElement).toHaveTextContent("2.5 of 4 CPU · 4.0 GiB memory of an unknown total (metrics-server)");
  });

  it("says why a small runner is being removed", async () => {
    withMachine("ci-host", { runners: [
      { name: "cipool-fixture-1", repo: "alice/api", state: "stopping", size: "small", stop_reason: "its job runs standard now" },
    ] });
    render(<WorkersPage />);
    const ciHost = await row("ci-host");
    expect(within(ciHost).getByRole("list", { name: "Runners on ci-host" }))
      .toHaveTextContent("cipool-fixture-1 · alice/api · small · stopping · being removed: its job runs standard now");
  });

  it("marks an old or refused live reading", async () => {
    withMachine("ci-host", {
      runners: [{ name: "cipool-fixture-1", repo: "alice/api", state: "busy" }],
      live_usage: { runners: { "cipool-fixture-1": { memory_mib: 640, cpu: null } }, node: null,
        source: { pods: "metrics-server", node: "" }, errors: ["runner pods could not be read"], at: 1, stale: true },
    });
    render(<WorkersPage />);
    const ciHost = await row("ci-host");
    expect(within(ciHost).getByRole("list", { name: "Runners on ci-host" })).toHaveTextContent("busy · use not measured");
    expect(within(ciHost).getByText(/Live use is out of date/)).toHaveTextContent("runner pods could not be read");
  });

  it("explains workers that left the inventory and draining workers", async () => {
    withMachine("ci-host", { enabled: 0, in_inventory: false });
    render(<WorkersPage />);
    const ciHost = await row("ci-host");
    expect(within(ciHost).getByText("Draining")).toBeInTheDocument();
    expect(within(ciHost).getByText(/Restore its private inventory entry/)).toBeInTheDocument();
    expect(within(ciHost).getByText(/Wait for the listed runners to exit/)).toBeInTheDocument();
    expect(within(ciHost).queryByRole("button", { name: /Check connection/ })).not.toBeInTheDocument();
  });

  it("opens the add-worker form and refreshes the inventory", async () => {
    render(<WorkersPage />);
    const add = await screen.findByRole("button", { name: "Add worker" });
    await userEvent.click(add);
    expect(add).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("form", { name: "Add a worker" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Refresh inventory" }));
    await waitFor(() => expect(posts[0]).toMatchObject({ url: "/api/v1/discover", body: {} }));
  });

  it("states live mode and shows load errors and an empty fleet", async () => {
    routes["/api/v1/state"] = { body: { ...stateFixture(), live: true, machines: [] } };
    const { unmount } = render(<WorkersPage />);
    expect(await screen.findByText(/No workers yet/)).toBeInTheDocument();
    expect(screen.getByText(/Live\./)).toBeInTheDocument();
    unmount();
    routes["/api/v1/state"] = { status: 500, body: { error: "database locked" } };
    render(<WorkersPage />);
    expect(await screen.findByText("Could not load workers: database locked")).toBeInTheDocument();
  });
});
