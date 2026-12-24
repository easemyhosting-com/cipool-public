import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fakeController, stateFixture, type Post, type Route } from "@/test/controller";

const PHRASE = "GO LIVE example/app worker-a";

let routes: Record<string, Route>;
let posts: Post[];
beforeEach(() => ({ routes, posts } = fakeController()));
afterEach(() => vi.unstubAllGlobals());

const { default: SettingsPage } = await import("./page");

const section = async (name: string) => (await screen.findByRole("heading", { level: 2, name })).closest("section") as HTMLElement;

function withState(edit: (data: ReturnType<typeof stateFixture>) => void) {
  const data = stateFixture();
  edit(data);
  routes["/api/v1/state"] = { body: data };
}

describe("Settings page", () => {
  it("shows dry run and hides Go live while the runner config blocks it", async () => {
    withState((d) => {
      d.live_blocker = "runner.image must be pinned by digest.";
    });
    render(<SettingsPage />);
    const mode = await section("Controller mode");
    expect(within(mode).getByText("Dry run")).toBeInTheDocument();
    expect(mode).toHaveTextContent("Live mode is blocked: runner.image must be pinned by digest.");
    expect(within(mode).queryByRole("button", { name: /Go live/ })).not.toBeInTheDocument();
  });

  it("asks the operator to configure a scoped readiness profile", async () => {
    withState((d) => {
      d.live_blocker = "";
      d.live_confirmation = "";
    });
    render(<SettingsPage />);
    const mode = await section("Controller mode");
    expect(mode).toHaveTextContent("Set [readiness] in config.toml to the approved repositories and workers");
    expect(within(mode).queryByRole("button", { name: /Go live/ })).not.toBeInTheDocument();
  });

  it("asks for confirmation before going live and sends POST /api/v1/mode", async () => {
    withState((d) => {
      d.live_blocker = "";
      d.live_confirmation = PHRASE;
    });
    render(<SettingsPage />);
    const mode = await section("Controller mode");
    await userEvent.click(within(mode).getByRole("button", { name: "Go live…" }));
    const confirm = within(mode).getByRole("group", { name: "Confirm live mode" });
    expect(confirm).toHaveTextContent("CIPool can change GitHub variables and start runner containers");
    await userEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    expect(posts).toHaveLength(0);
    await userEvent.click(within(mode).getByRole("button", { name: "Go live…" }));
    const launch = within(mode).getByRole("button", { name: "Yes, go live" });
    expect(launch).toBeDisabled();
    const control = within(mode).getByLabelText(/Type GO LIVE/);
    await userEvent.type(control, PHRASE);
    await userEvent.click(launch);
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toMatchObject({ url: "/api/v1/mode", body: { live: true, confirmation: PHRASE }, headers: { "X-CiPool": "1" } });
  });

  it("shows the controller's reason when going live is refused", async () => {
    withState((d) => {
      d.live_blocker = "";
      d.live_confirmation = PHRASE;
    });
    routes["/api/v1/mode"] = { status: 409, body: {
      error: "Live mode refused. Review the readiness checks.",
      readiness: { repository: "example/app", worker: "worker-a", checks: [
        { check: "image_pull", scope: "worker-a", status: "unknown", reason: "Verify the digest.", required: true },
        { check: "worker_rootless", scope: "worker-a", status: "fail", reason: "Select the rootless context.", required: true },
        { check: "repository_access", scope: "example/app", status: "pass", reason: "Read OK.", required: true },
      ] },
    } };
    render(<SettingsPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Go live…" }));
    await userEvent.type(screen.getByLabelText(/Type GO LIVE/), PHRASE);
    await userEvent.click(screen.getByRole("button", { name: "Yes, go live" }));
    expect(await screen.findByText("Not saved: Live mode refused. Review the readiness checks.")).toBeInTheDocument();
    const checks = screen.getByRole("list", { name: "Failed or unknown readiness checks" });
    expect(checks).toHaveTextContent("image_pull (worker-a, unknown). Verify the digest.");
    expect(checks).toHaveTextContent("worker_rootless (worker-a, fail). Select the rootless context.");
    expect(checks).not.toHaveTextContent("repository_access");
    expect(await section("Controller mode")).not.toHaveTextContent("Set [readiness] in config.toml");
  });

  it("drops a refused report once the configured scope changes", async () => {
    withState((d) => {
      d.live_blocker = "";
      d.live_confirmation = PHRASE;
    });
    routes["/api/v1/mode"] = { status: 409, body: {
      error: "Live mode refused.",
      readiness: { repository: "example/app", worker: "worker-a", checks: [
        { check: "worker_rootless", scope: "worker-a", status: "fail", reason: "Select the rootless context.", required: true },
      ] },
    } };
    render(<SettingsPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Go live…" }));
    await userEvent.type(screen.getByLabelText(/Type GO LIVE/), PHRASE);
    // The controller restarts with a new [readiness] scope before the page refreshes after the refusal.
    withState((d) => {
      d.live_blocker = "";
      d.live_confirmation = "GO LIVE example/other worker-b";
    });
    await userEvent.click(screen.getByRole("button", { name: "Yes, go live" }));
    expect(await screen.findByText("Not saved: Live mode refused.")).toBeInTheDocument();
    expect(await screen.findByLabelText(/Type GO LIVE example\/other worker-b/)).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Failed or unknown readiness checks" })).not.toBeInTheDocument();
  });

  it("shows readiness failures without naming scope when scope is unavailable", async () => {
    withState((d) => {
      d.live_blocker = "";
      d.live_confirmation = PHRASE;
    });
    routes["/api/v1/mode"] = { status: 409, body: {
      error: "Live mode refused.",
      readiness: { repository: null, worker: null, checks: [
        { check: "image_pull", scope: "worker", status: "unknown", reason: "Verify the digest.", required: true },
      ] },
    } };
    render(<SettingsPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Go live…" }));
    await userEvent.type(screen.getByLabelText(/Type GO LIVE/), PHRASE);
    await userEvent.click(screen.getByRole("button", { name: "Yes, go live" }));
    const mode = await section("Controller mode");
    expect(mode).toHaveTextContent("Set [readiness] in config.toml to the approved repositories and workers");
    expect(mode).toHaveTextContent("Readiness checks");
    expect(within(mode).getByRole("list", { name: "Failed or unknown readiness checks" }))
      .toHaveTextContent("image_pull (worker, unknown). Verify the digest.");
  });

  it("switches a live controller back to dry run without a prompt", async () => {
    withState((d) => {
      d.live = true;
    });
    render(<SettingsPage />);
    const mode = await section("Controller mode");
    expect(within(mode).getByText("Live")).toBeInTheDocument();
    await userEvent.click(within(mode).getByRole("button", { name: "Switch to dry run" }));
    await waitFor(() => expect(posts[0]).toMatchObject({ url: "/api/v1/mode", body: { live: false } }));
  });

  it("lists health settings with their source, worker overrides and the CLI to change them", async () => {
    withState((d) => {
      d.health_settings.auto_unblock = { value: "report", source: "settings" } as unknown as typeof d.health_settings.auto_unblock;
      d.machines = d.machines.map((m) => (m.name === "laptop" ? { ...m, health_override: '{"stale_heartbeat_s": 900}' } : m)) as typeof d.machines;
    });
    render(<SettingsPage />);
    const health = await section("Worker health");
    const unblock = within(health).getByText("Auto unblock").closest("li")!;
    expect(unblock).toHaveTextContent("report");
    expect(unblock).toHaveTextContent("Saved setting");
    expect(within(health).getByText("Silent after").closest("li")).toHaveTextContent("300sDefault");
    expect(within(health).getByText("stale_heartbeat_s=900")).toBeInTheDocument();
    expect(within(health).getByText("cipool settings set KEY VALUE [--machine NAME]")).toBeInTheDocument();
    expect(within(health).queryByRole("button")).not.toBeInTheDocument();
    const placement = await section("Placement and routing");
    expect(placement).toHaveTextContent("On: runners need CPU and RAM headroom");
    expect(placement).toHaveTextContent("fleet, self-hosted");
  });

  it("reports load errors", async () => {
    routes["/api/v1/state"] = { status: 500, body: { error: "database locked" } };
    render(<SettingsPage />);
    expect(await screen.findByText("Could not load settings: database locked")).toBeInTheDocument();
  });

  it("saves and resets pool_without_worker through POST /api/v1/routing-setting", async () => {
    routes["/api/v1/routing-setting"] = { body: { ok: true } };
    withState((d) => {
      d.routing_settings = { pool_without_worker: { value: "always", source: "default" } };
    });
    render(<SettingsPage />);
    const placement = await section("Placement and routing");
    const select = within(placement).getByLabelText(/Use the pool when the allowance is spent/);
    expect(select).toHaveValue("always");
    expect(placement).toHaveTextContent("cipool settings set pool_without_worker always");
    const save = within(placement).getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    await userEvent.selectOptions(select, "never");
    expect(placement).toHaveTextContent("bill the account if it has an Actions budget");
    await userEvent.click(save);
    await waitFor(() => expect(posts[0]).toMatchObject({
      url: "/api/v1/routing-setting", body: { key: "pool_without_worker", value: "never" }, headers: { "X-CiPool": "1" } }));
    expect(within(placement).queryByRole("button", { name: "Use default" })).not.toBeInTheDocument();
  });

  it("resets an unsaved choice when Use default keeps the same value", async () => {
    routes["/api/v1/routing-setting"] = { body: { ok: true } };
    withState((d) => {
      d.routing_settings = { pool_without_worker: { value: "always", source: "settings" } };
    });
    render(<SettingsPage />);
    const placement = await section("Placement and routing");
    const select = within(placement).getByLabelText(/Use the pool when the allowance is spent/);
    await userEvent.selectOptions(select, "never");
    withState((d) => {
      d.routing_settings = { pool_without_worker: { value: "always", source: "default" } };
    });
    await userEvent.click(within(placement).getByRole("button", { name: "Use default" }));
    await waitFor(() => expect(select).toHaveValue("always"));
  });

  it("offers Use default only for a saved routing setting", async () => {
    routes["/api/v1/routing-setting"] = { body: { ok: true } };
    withState((d) => {
      d.routing_settings = { pool_without_worker: { value: "if-enabled", source: "settings" } };
    });
    render(<SettingsPage />);
    const placement = await section("Placement and routing");
    await userEvent.click(within(placement).getByRole("button", { name: "Use default" }));
    await waitFor(() => expect(posts[0]).toMatchObject({ body: { key: "pool_without_worker", value: null } }));
  });

  describe("new runner settings", () => {
    const update = { changes: [{ key: "image", current: "runner@sha256:old", new: "runner@sha256:new" }], confirmation: "USE RUNNER abc123def456" };

    it("shows what changes while live, and approves only the exact phrase", async () => {
      withState((d) => Object.assign(d, { live: true, live_blocker: "", runner_update: update }));
      routes["/api/v1/runner-update"] = { body: { ok: true } };
      render(<SettingsPage />);
      const form = await screen.findByRole("form", { name: "New runner settings" });
      expect(form).toHaveTextContent("The pool is running normally with the settings you approved before.");
      expect(form).toHaveTextContent("Now: runner@sha256:old");
      expect(form).toHaveTextContent("New: runner@sha256:new");
      const user = userEvent.setup();
      const approve = within(form).getByRole("button", { name: "Approve" });
      await user.type(within(form).getByRole("textbox"), "USE RUNNER abc");
      expect(approve).toBeDisabled();
      await user.type(within(form).getByRole("textbox"), "123def456");
      await user.click(approve);
      await waitFor(() => expect(posts.map((p) => [p.url, p.body])).toEqual([["/api/v1/runner-update", { confirmation: update.confirmation }]]));
      expect(await screen.findByText("New runner settings approved. The next jobs use them.")).toBeInTheDocument();
    });

    it("lists the failed checks and keeps the form when a check fails", async () => {
      withState((d) => Object.assign(d, { live: true, live_blocker: "", runner_update: update }));
      routes["/api/v1/runner-update"] = { status: 409, body: {
        error: "The new runner settings were not approved. The pool keeps running with the current ones.",
        readiness: { profile: "p", repository: "example/app", worker: "worker-a", ready: false, checks: [
          { check: "image_pull", scope: "worker-a", status: "fail", source: "s", checked_at: null, reason: "Cannot pull it.", required: true }] },
      } };
      render(<SettingsPage />);
      const form = await screen.findByRole("form", { name: "New runner settings" });
      const user = userEvent.setup();
      await user.type(within(form).getByRole("textbox"), update.confirmation);
      await user.click(within(form).getByRole("button", { name: "Approve" }));
      expect(await screen.findByText(/The pool keeps running with the current ones/)).toBeInTheDocument();
      expect(within(form).getByRole("list")).toHaveTextContent("image_pull (worker-a, fail). Cannot pull it.");
    });

    it("can switch to dry run while the approval checks run", async () => {
      withState((d) => Object.assign(d, { live: true, live_blocker: "", runner_update: update }));
      const answer = globalThis.fetch;
      let finish = () => {};
      const checks = new Promise<void>((resolve) => { finish = resolve; });
      vi.stubGlobal("fetch", vi.fn<typeof fetch>(async (input, init) => {
        const response = await answer(input, init);
        if (String(input) === "/api/v1/runner-update") await checks;
        return response;
      }));
      render(<SettingsPage />);
      const form = await screen.findByRole("form", { name: "New runner settings" });
      const user = userEvent.setup();
      await user.type(within(form).getByRole("textbox"), update.confirmation);
      await user.click(within(form).getByRole("button", { name: "Approve" }));
      expect(await within(form).findByRole("button", { name: "Checking workers…" })).toBeDisabled();
      await user.click(screen.getByRole("button", { name: "Switch to dry run" }));
      await waitFor(() => expect(posts.map((p) => p.url)).toEqual(["/api/v1/runner-update", "/api/v1/mode"]));
      expect(await screen.findByText(/^Switched to dry run/)).toBeInTheDocument();
      finish();
      await within(form).findByRole("button", { name: "Approve" });
    });

    it("shows nothing when no settings wait", async () => {
      withState((d) => Object.assign(d, { live: true, live_blocker: "" }));
      render(<SettingsPage />);
      await section("Controller mode");
      expect(screen.queryByRole("form", { name: "New runner settings" })).toBeNull();
    });
  });
});
