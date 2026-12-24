// Outbound workers on the Workers page. The real page and components render; only api (the network boundary) is spied.
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import WorkersPage from "@/app/workers/page";
import { api } from "@/lib/api";
import { FleetStateSchema, type FleetState, type OutboundRequest } from "@/lib/types";
import { machine, repo } from "@/test/factories";
import stateFixture from "@/test/fixtures/state.json";

const base = FleetStateSchema.parse(structuredClone(stateFixture));

function snapshot(over: Partial<FleetState> = {}): FleetState {
  return {
    ...base,
    machines: [],
    repos: [
      repo({ full_name: "acme/web", enabled: 1, private: 1 }),
      repo({ full_name: "acme/api", enabled: 1, private: 1 }),
      repo({ full_name: "acme/public", enabled: 1, private: 0 }),
      repo({ full_name: "acme/off", enabled: 0, private: 1 }),
    ],
    outbound: { enabled: true, requests: [], workers: {} },
    ...over,
  };
}

const waiting = (over: Partial<OutboundRequest> = {}): OutboundRequest => ({
  id: "req-1", name: "office-mac", first: true, arch: "arm64", repos: ["acme/web"],
  words: "amber river quiet harbor", expires_in: 540, ...over,
});

/** The first poll returns `first`; later polls (after each action) return `later`. */
function serve(first: FleetState, later: FleetState = first) {
  return vi.spyOn(api, "state").mockResolvedValueOnce(first).mockResolvedValue(later);
}

async function renderWorkers() {
  render(<WorkersPage />);
  await screen.findByRole("heading", { level: 1, name: "Workers" });
}

async function openConnect(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: "Add worker" }));
  await user.click(await screen.findByRole("button", { name: "Connect a computer without SSH" }));
}

beforeEach(() => {
  // The add-worker area loads a bootstrap script when it opens; the network is not part of these tests.
  vi.spyOn(api, "workerBootstrap").mockResolvedValue({ system: "linux", login: "cipool", allow_from: "", has_key: true, script: "#!/bin/sh\n" });
});

afterEach(() => {
  vi.restoreAllMocks();
  window.history.replaceState({}, "", "/");
  localStorage.clear();
  sessionStorage.clear();
});

describe("connect a computer without SSH", () => {
  it("explains in one sentence how to turn the feature on when it is off", async () => {
    serve(snapshot({ outbound: { enabled: false, requests: [], workers: {} } }));
    await renderWorkers();
    await userEvent.click(screen.getByRole("button", { name: "Add worker" }));
    expect(screen.getByText(/Connecting a computer without SSH is off/)).toBeInTheDocument();
    expect(screen.getByText("[outbound_workers]")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Connect a computer without SSH" })).toBeNull();
  });

  it("offers only enabled private repositories and validates the name and the choice", async () => {
    serve(snapshot());
    await renderWorkers();
    const user = userEvent.setup();
    await openConnect(user);

    const boxes = screen.getAllByRole("checkbox");
    expect(boxes.map((b) => b.closest("label")?.textContent)).toEqual(["acme/web", "acme/api"]);

    const name = screen.getByLabelText("Worker name");
    const submit = screen.getByRole("button", { name: "Create link" });
    await user.type(name, "-bad");
    expect(name).toHaveAttribute("aria-invalid", "true");
    expect(submit).toBeDisabled();

    await user.clear(name);
    await user.type(name, "office-mac");
    expect(name).toHaveAttribute("aria-invalid", "false");
    expect(submit).toBeDisabled();
    expect(screen.getByText("Choose at least one repository.")).toBeInTheDocument();

    await user.click(screen.getByRole("checkbox", { name: "acme/web" }));
    expect(submit).toBeEnabled();
  });

  it("shows the link once, with copy and next steps, and stores nothing", async () => {
    const link = "https://cipool.example/outbound/join/abc123";
    serve(snapshot());
    const invite = vi.spyOn(api, "outboundInvite").mockResolvedValue({ ok: true, link, expires_in: 600 });
    await renderWorkers();
    // userEvent.setup() installs its own clipboard, so the stub goes in after it.
    const user = userEvent.setup();
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    await openConnect(user);
    await user.type(screen.getByLabelText("Worker name"), "office-mac");
    await user.click(screen.getByRole("checkbox", { name: "acme/web" }));
    await user.click(screen.getByRole("button", { name: "Create link" }));

    expect(invite).toHaveBeenCalledWith("office-mac", ["acme/web"]);
    const field = await screen.findByLabelText("Connection link");
    expect(field).toHaveValue(link);
    expect(field).toHaveAttribute("readonly");
    expect(field).toHaveFocus();
    expect(screen.getByText("Works once, for 10 minutes.")).toBeInTheDocument();
    expect(screen.getByText("Start the worker on that computer and paste this link when it asks.")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Copy link" }));
    expect(writeText).toHaveBeenCalledWith(link);
    expect(await screen.findByText("Copied.")).toBeInTheDocument();

    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);
    expect(window.location.href).not.toContain("abc123");

    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByDisplayValue(link)).toBeNull();
    expect(screen.getByRole("button", { name: "Connect a computer without SSH" })).toHaveFocus();
    await user.click(screen.getByRole("button", { name: "Connect a computer without SSH" }));
    expect(screen.getByLabelText("Worker name")).toHaveValue("");
  });

  it("names the worker the link was made for, even if the field was edited meanwhile", async () => {
    serve(snapshot());
    let answer = (_: { ok: true; link: string; expires_in: number }) => {};
    vi.spyOn(api, "outboundInvite").mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    await renderWorkers();
    const user = userEvent.setup();
    await openConnect(user);
    await user.type(screen.getByLabelText("Worker name"), "office-mac");
    await user.click(screen.getByRole("checkbox", { name: "acme/web" }));
    await user.click(screen.getByRole("button", { name: "Create link" }));
    await user.type(screen.getByLabelText("Worker name"), "-two");
    answer({ ok: true, link: "https://cipool.example/x", expires_in: 600 });
    expect(await screen.findByText("Link for office-mac")).toBeInTheDocument();
  });

  it("shows the controller's refusal and keeps the form for another try", async () => {
    serve(snapshot());
    vi.spyOn(api, "outboundInvite").mockRejectedValue(new Error("A worker with this name already exists."));
    await renderWorkers();
    const user = userEvent.setup();
    await openConnect(user);
    await user.type(screen.getByLabelText("Worker name"), "office-mac");
    await user.click(screen.getByRole("checkbox", { name: "acme/web" }));
    await user.click(screen.getByRole("button", { name: "Create link" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("already exists");
    expect(screen.getByLabelText("Worker name")).toHaveValue("office-mac");
  });
});

describe("approving a computer", () => {
  it("shows the code, moves focus to it, and keeps it through the next poll", async () => {
    serve(snapshot({ outbound: { enabled: true, requests: [waiting()], workers: {} } }), snapshot());
    const approve = vi.spyOn(api, "outboundApprove").mockResolvedValue({ ok: true, code: "482-913", expires_in: 300 });
    await renderWorkers();
    const user = userEvent.setup();
    expect(await screen.findByText("amber river quiet harbor")).toBeInTheDocument();
    expect(screen.getByText("Approve only if the worker shows the same four words.")).toBeInTheDocument();
    expect(screen.getByText("New worker")).toBeInTheDocument();
    expect(screen.getByText("Repositories")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Approve" }));
    expect(approve).toHaveBeenCalledWith("req-1");

    const code = await screen.findByText("482-913");
    expect(code).toHaveFocus();
    expect(screen.getByText("Type this into the worker within 5 minutes. It is shown once.")).toBeInTheDocument();

    // The request has left the list after the refresh, but the code stays until dismissed.
    await waitFor(() => expect(screen.queryByRole("button", { name: "Approve" })).toBeNull());
    expect(screen.getByText("482-913")).toBeInTheDocument();
    expect(screen.getByText("Code for office-mac")).toBeInTheDocument();
  });

  it("removes the code only when the owner dismisses it", async () => {
    serve(snapshot({ outbound: { enabled: true, requests: [waiting()], workers: {} } }), snapshot());
    vi.spyOn(api, "outboundApprove").mockResolvedValue({ ok: true, code: "482-913", expires_in: 300 });
    await renderWorkers();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Approve" }));
    await screen.findByText("482-913");
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText("482-913")).toBeNull();
  });

  it("declines a request and removes it from the list", async () => {
    serve(snapshot({ outbound: { enabled: true, requests: [waiting()], workers: {} } }), snapshot());
    const decline = vi.spyOn(api, "outboundDecline").mockResolvedValue({ ok: true });
    await renderWorkers();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Decline" }));
    expect(decline).toHaveBeenCalledWith("req-1");
    await waitFor(() => expect(screen.queryByText("office-mac")).toBeNull());
    expect(screen.queryByRole("heading", { name: "Computers waiting to connect" })).toBeNull();
  });

  it("reports an approval that expired before the owner acted", async () => {
    serve(snapshot({ outbound: { enabled: true, requests: [waiting()], workers: {} } }));
    vi.spyOn(api, "outboundApprove").mockRejectedValue(new Error("This request has expired or was already handled. Start the worker again."));
    await renderWorkers();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Approve" }));
    expect(await screen.findByText(/Not saved: This request has expired or was already handled/)).toBeInTheDocument();
    expect(screen.queryByText("Code for office-mac")).toBeNull();
  });
});

describe("the ?connect= link", () => {
  it("brings the named request into view and focuses it, without approving it", async () => {
    window.history.replaceState({}, "", "/workers/?connect=req-2");
    serve(snapshot({ outbound: { enabled: true, requests: [waiting(), waiting({ id: "req-2", name: "lab-box", first: false })], workers: {} } }));
    const approve = vi.spyOn(api, "outboundApprove");
    await renderWorkers();
    const item = (await screen.findByText("lab-box")).closest("li");
    expect(item).toHaveFocus();
    expect(within(item!).getByText("This is the request from the worker's link.")).toBeInTheDocument();
    expect(within(item!).getByText("Wants to connect again")).toBeInTheDocument();
    expect(approve).not.toHaveBeenCalled();
  });

  it("says the request has expired when it is no longer waiting", async () => {
    window.history.replaceState({}, "", "/workers/?connect=gone");
    serve(snapshot({ outbound: { enabled: true, requests: [waiting()], workers: {} } }));
    await renderWorkers();
    expect(await screen.findByText(/has expired or was already handled/)).toHaveTextContent("Start the worker again");
    expect(screen.getByText("office-mac")).toBeInTheDocument();
  });
});

describe("outbound workers in the list", () => {
  const laptop = machine({
    name: "laptop", kind: "outbound", ssh_user: "", docker_mode: "", container_runtime: "", arch: "arm64", os: "",
    backend: { type: "outbound", namespace: null, measures_headroom: false },
    enabled: 1, slots: 1, online: 0, busy: 0, waiting: 0, ever_enabled: 1, capacity_checked_at: null, probe_checked_at: null,
    cpu_cores: null, cpu_load: null, ram_available_mib: null, allowed: "", connection: "ready",
  });

  it("shows its type and session time, and hides the SSH login and container engine", async () => {
    serve(snapshot({ machines: [laptop], outbound: { enabled: true, requests: [], workers: { laptop: 7 * 3600 } } }));
    await renderWorkers();
    expect(await screen.findByRole("heading", { name: "laptop" })).toBeInTheDocument();
    expect(screen.getByText("Outbound · connects to CIPool")).toBeInTheDocument();
    expect(screen.getByText("Connected, 7 h left")).toBeInTheDocument();
    expect(screen.getByText("Ready")).toBeInTheDocument();
    expect(screen.queryByText("Login")).toBeNull();
    expect(screen.queryByText(/mode unknown|Rootless|Rootful/)).toBeNull();
    expect(screen.queryByText("Headroom")).toBeNull();
    expect(screen.queryByRole("button", { name: "Check connection to laptop" })).toBeNull();
    expect(screen.queryByLabelText("Total slots")).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove laptop" })).toBeNull();
  });

  it("lets the owner enable a worker that has just connected", async () => {
    const fresh = { ...laptop, enabled: 0 as const, ever_enabled: 0 as const, allowed: "acme/web" };
    serve(snapshot({ machines: [fresh], outbound: { enabled: true, requests: [], workers: { laptop: 3600 } } }));
    const save = vi.spyOn(api, "setMachine").mockResolvedValue({ ok: true });
    await renderWorkers();
    await userEvent.click(await screen.findByRole("button", { name: /Enable worker/ }));
    expect(save).toHaveBeenCalledWith("laptop", { enabled: true });
  });

  it("gives a connected worker without a slot one when it is enabled", async () => {
    serve(snapshot({ machines: [{ ...laptop, enabled: 0, slots: 0 }], outbound: { enabled: true, requests: [], workers: { laptop: 3600 } } }));
    const save = vi.spyOn(api, "setMachine").mockResolvedValue({ ok: true });
    await renderWorkers();
    const enable = await screen.findByRole("button", { name: "Enable with 1 slot" });
    expect(screen.queryByRole("button", { name: /Resume|Enable worker/ })).toBeNull();
    await userEvent.click(enable);
    expect(save).toHaveBeenCalledWith("laptop", { enabled: true, slots: 1 });
  });

  it("changes its repositories, and never to none", async () => {
    serve(snapshot({ machines: [{ ...laptop, allowed: "acme/web" }], outbound: { enabled: true, requests: [], workers: { laptop: 3600 } } }));
    const save = vi.spyOn(api, "setMachine").mockResolvedValue({ ok: true });
    await renderWorkers();
    const user = userEvent.setup();
    await user.click(await screen.findByText("Worker settings"));
    const field = screen.getByLabelText(/Only run/);
    await user.clear(field);
    expect(screen.getByRole("button", { name: "Save settings" })).toBeDisabled();
    await user.type(field, "acme/api");
    await user.click(screen.getByRole("button", { name: "Save settings" }));
    expect(save).toHaveBeenCalledWith("laptop", { allowed: "acme/api" });
  });

  it.each([["laptop", "unreachable"], ["constructor", "unreachable"], ["laptop", "ready"]] as const)("offers removal, not another revoke, once %s is revoked (%s)", async (name, connection) => {
    serve(snapshot({ machines: [{ ...laptop, name, enabled: 0, connection }], outbound: { enabled: true, requests: [], workers: {} } }));
    await renderWorkers();
    expect(await screen.findByRole("button", { name: `Remove ${name}` })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: `Revoke connection to ${name}` })).toBeNull();
    expect(screen.queryByRole("button", { name: /Resume|Enable/ })).toBeNull();
  });

  it("shows not connected once it has gone quiet, although its session runs on", async () => {
    serve(snapshot({ machines: [{ ...laptop, connection: "unreachable" }], outbound: { enabled: true, requests: [], workers: { laptop: 7 * 3600 } } }));
    await renderWorkers();
    expect((await screen.findAllByText("Not connected")).length).toBeGreaterThan(1);
    expect(screen.queryByText(/Connected,|^Ready$/)).toBeNull();
  });

  it("shows not connected once the session has ended", async () => {
    serve(snapshot({ machines: [laptop], outbound: { enabled: true, requests: [], workers: { laptop: 0 } } }));
    await renderWorkers();
    expect((await screen.findAllByText("Not connected")).length).toBeGreaterThan(0);
    expect(screen.queryByText(/Connected,/)).toBeNull();
  });

  it("asks before revoking, and revokes only on confirmation", async () => {
    serve(snapshot({ machines: [laptop], outbound: { enabled: true, requests: [], workers: { laptop: 3600 } } }));
    const revoke = vi.spyOn(api, "outboundRevoke").mockResolvedValue({ ok: true });
    await renderWorkers();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Revoke connection to laptop" }));
    const confirm = screen.getByRole("group", { name: "Confirm revoking laptop" });
    expect(within(confirm).getByText(/connect it with a new link/)).toBeInTheDocument();

    await user.click(within(confirm).getByRole("button", { name: "Keep" }));
    expect(screen.queryByRole("group", { name: "Confirm revoking laptop" })).toBeNull();
    expect(revoke).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Revoke connection to laptop" }));
    await user.click(within(screen.getByRole("group", { name: "Confirm revoking laptop" })).getByRole("button", { name: "Revoke connection" }));
    expect(revoke).toHaveBeenCalledWith("laptop");
  });
});
