import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ConnectionResult } from "@/lib/types";

const calls: { kind: string; body: unknown }[] = [];
let connection: ConnectionResult = "ready";
let addError: unknown = null;
let pendingRegistration: Promise<void> | undefined;
let checkError: unknown = null;
let enableError: unknown = null;

vi.mock("@/lib/api", () => ({
  api: {
    workerBootstrap: vi.fn(async (system: string) => ({
      system, login: "cipool", allow_from: "", has_key: true, script: "#!/bin/sh\n",
    })),
    addWorker: vi.fn(async (body: unknown) => {
      calls.push({ kind: "add-worker", body });
      await pendingRegistration;
      if (addError) throw addError;
      return { ok: true };
    }),
    checkMachine: vi.fn(async (name: string) => {
      calls.push({ kind: "check-machine", body: { name } });
      if (checkError) throw checkError;
      return { connection };
    }),
    enableMachine: vi.fn(async (body: unknown) => {
      calls.push({ kind: "machine", body });
      if (enableError) throw enableError;
      return { ok: true };
    }),
  },
}));

const { AddWorkerForm, checkRowState } = await import("./AddWorkerForm");

beforeEach(() => {
  calls.length = 0;
  connection = "ready";
  addError = null;
  pendingRegistration = undefined;
  checkError = null;
  enableError = null;
});

async function fillAndSubmit(host = "build-box.tailnet.example") {
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("SSH address"), host);
  await user.type(screen.getByLabelText("Login"), "cipool");
  await user.click(screen.getByRole("button", { name: "More slots" }));
  await user.click(screen.getByRole("button", { name: /Opportunistic/ }));
  await user.click(screen.getByRole("button", { name: "Register and check" }));
  return user;
}

describe("AddWorkerForm", () => {
  it("registers, checks, and enables a worker when every check passes", async () => {
    const onDone = vi.fn();
    render(<AddWorkerForm onDone={onDone} />);
    const user = await fillAndSubmit();
    expect(await screen.findByText("SSH and Docker both work.")).toBeInTheDocument();
    expect(screen.getAllByLabelText("passed")).toHaveLength(3);
    await user.click(screen.getByRole("button", { name: "Enable worker" }));
    expect(onDone).toHaveBeenCalledOnce();
    expect(calls).toEqual([
      { kind: "add-worker", body: { name: "build-box", host: "build-box.tailnet.example", user: "cipool", slots: 5, class: "opportunistic" } },
      { kind: "check-machine", body: { name: "build-box" } },
      { kind: "machine", body: { name: "build-box", slots: 5 } },
    ]);
    expect(screen.getByLabelText("SSH address")).toBeDisabled();
    expect(screen.queryByRole("region", { name: "Prepare the worker" })).toBeNull();
  });

  it("keeps Enable disabled and explains a failed Docker check", async () => {
    connection = "docker_access";
    render(<AddWorkerForm onDone={() => {}} />);
    await fillAndSubmit();
    expect(await screen.findByText(/Docker isn't usable/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Enable worker" })).toBeDisabled();
    expect(screen.getAllByLabelText("passed")).toHaveLength(2);
    expect(screen.getByLabelText("failed")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Prepare the worker" })).toBeInTheDocument();
  });

  it("re-runs the check on demand", async () => {
    connection = "unreachable";
    render(<AddWorkerForm onDone={() => {}} />);
    const user = await fillAndSubmit();
    await screen.findByText(/Port 22 did not answer/);
    connection = "ready";
    await user.click(screen.getByRole("button", { name: "Check again" }));
    expect(await screen.findByText("SSH and Docker both work.")).toBeInTheDocument();
    expect(calls.filter((c) => c.kind === "check-machine")).toHaveLength(2);
  });

  it("shows the controller's error and lets the user fix the form", async () => {
    addError = new Error("A worker with this name or address already exists.");
    render(<AddWorkerForm onDone={() => {}} />);
    await fillAndSubmit();
    expect(await screen.findByRole("alert")).toHaveTextContent("already exists");
    expect(screen.getByLabelText("SSH address")).toBeEnabled();
    expect(calls.map((c) => c.kind)).toEqual(["add-worker"]);
  });

  it("freezes worker fields during registration and restores editing on failure", async () => {
    let finishRegistration!: () => void;
    pendingRegistration = new Promise<void>((resolve) => { finishRegistration = resolve; });
    addError = new Error("Registration failed");
    render(<AddWorkerForm onDone={() => {}} />);
    await fillAndSubmit();

    expect(screen.getByRole("button", { name: "Registering…" })).toBeDisabled();
    expect(screen.getByLabelText("SSH address")).toBeDisabled();
    expect(screen.getByLabelText("Name")).toBeDisabled();
    expect(screen.getByLabelText("Login")).toBeDisabled();
    expect(screen.getByRole("group", { name: "Class" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Fewer slots" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "More slots" })).toBeDisabled();

    finishRegistration();
    expect(await screen.findByRole("alert")).toHaveTextContent("Registration failed");
    expect(screen.getByLabelText("SSH address")).toBeEnabled();
    expect(screen.getByRole("button", { name: "Register and check" })).toBeEnabled();
  });

  it("disables submit until a usable address is entered", async () => {
    render(<AddWorkerForm onDone={() => {}} />);
    expect(screen.getByRole("button", { name: "Register and check" })).toBeDisabled();
    await userEvent.type(screen.getByLabelText("SSH address"), "...");
    expect(screen.getByRole("button", { name: "Register and check" })).toBeDisabled();
  });

  it("lets the user rename the worker before registering", async () => {
    render(<AddWorkerForm onDone={() => {}} />);
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("SSH address"), "192.0.2.10");
    expect(screen.getByLabelText("Name")).toHaveValue("192-0-2-10");
    await user.clear(screen.getByLabelText("Name"));
    await user.type(screen.getByLabelText("Name"), "rack-a");
    await user.type(screen.getByLabelText("Login"), "cipool");
    await user.click(screen.getByRole("button", { name: "Register and check" }));
    expect(calls[0]).toEqual({ kind: "add-worker", body: { name: "rack-a", host: "192.0.2.10", user: "cipool", slots: 4, class: "always_on" } });
  });

  it("caps slots between 1 and 32", async () => {
    render(<AddWorkerForm onDone={() => {}} />);
    const fewer = screen.getByRole("button", { name: "Fewer slots" });
    for (let i = 0; i < 5; i += 1) await userEvent.click(fewer);
    expect(screen.getByRole("status")).toHaveTextContent("1");
    expect(fewer).toBeDisabled();
  });
});

describe("AddWorkerForm failures", () => {
  it.each([
    [new Error("SSH key rejected."), "SSH key rejected."],
    ["nope", "The connection check failed."],
  ])("reports a connection check that errors (%s) and keeps Enable locked", async (thrown, message) => {
    checkError = thrown;
    render(<AddWorkerForm onDone={() => {}} />);
    await fillAndSubmit();
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.getByRole("button", { name: "Enable worker" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Check again" })).toBeEnabled();
    expect(screen.getAllByLabelText("not run")).toHaveLength(3);
  });

  it.each([
    [new Error("Slots exceed the host limit."), "Slots exceed the host limit."],
    [null, "Could not enable the worker."],
  ])("reports a failed enable (%s) and allows a retry", async (thrown, message) => {
    enableError = thrown ?? { reason: "not an Error" };
    const onDone = vi.fn();
    render(<AddWorkerForm onDone={onDone} />);
    const user = await fillAndSubmit();
    await screen.findByText("SSH and Docker both work.");
    await user.click(screen.getByRole("button", { name: "Enable worker" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(onDone).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Enable worker" })).toBeEnabled();
  });

  it("uses a generic message when registration throws a non-Error", async () => {
    addError = "bad";
    render(<AddWorkerForm onDone={() => {}} />);
    await fillAndSubmit();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not register the worker.");
  });

  it("ignores a form submit while required fields are empty", () => {
    render(<AddWorkerForm onDone={() => {}} />);
    fireEvent.submit(screen.getByRole("form", { name: "Add a worker" }));
    expect(calls).toEqual([]);
  });

  it("flags an invalid custom name and blocks submit", async () => {
    const user = userEvent.setup();
    render(<AddWorkerForm onDone={() => {}} />);
    await user.type(screen.getByLabelText("SSH address"), "box.example");
    await user.type(screen.getByLabelText("Login"), "cipool");
    await user.clear(screen.getByLabelText("Name"));
    await user.type(screen.getByLabelText("Name"), "-bad name");
    expect(screen.getByLabelText("Name")).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("button", { name: "Register and check" })).toBeDisabled();
  });

  it("caps slots at 32", async () => {
    const user = userEvent.setup();
    render(<AddWorkerForm onDone={() => {}} />);
    const more = screen.getByRole("button", { name: "More slots" });
    for (let i = 0; i < 30; i += 1) await user.click(more);
    expect(screen.getByRole("status")).toHaveTextContent("32");
    expect(more).toBeDisabled();
  });

  it("shows the busy labels while a step is in flight", async () => {
    let release: () => void = () => {};
    const { api } = await import("@/lib/api");
    vi.mocked(api.checkMachine).mockImplementationOnce(() => new Promise((resolve) => { release = () => resolve({ connection: "ready", container_runtime: "" }); }));
    render(<AddWorkerForm onDone={() => {}} />);
    await fillAndSubmit();
    expect(await screen.findByLabelText("running")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check again" })).toBeDisabled();
    release();
    expect(await screen.findByText("SSH and Docker both work.")).toBeInTheDocument();
  });
});

describe("checkRowState", () => {
  const rows = [{ id: "reach", label: "", failsOn: ["unreachable" ] satisfies ConnectionResult[] },
    { id: "ssh", label: "", failsOn: ["worker_access" ] satisfies ConnectionResult[] },
    { id: "docker", label: "", failsOn: ["docker_access", "timed_out" ] satisfies ConnectionResult[] }];
  it("passes rows before the failure and leaves later rows unrun", () => {
    expect(rows.map((r, i) => checkRowState(r, "worker_access", i))).toEqual(["ok", "fail", "todo"]);
    expect(rows.map((r, i) => checkRowState(r, "timed_out", i))).toEqual(["ok", "ok", "fail"]);
    expect(rows.map((r, i) => checkRowState(r, "ready", i))).toEqual(["ok", "ok", "ok"]);
    expect(rows.map((r, i) => checkRowState(r, null, i))).toEqual(["todo", "todo", "todo"]);
  });
});
