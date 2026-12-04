import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { WorkerBootstrap as Bootstrap } from "@/lib/types";

const requested: string[] = [];
const sources: (string | null)[] = [];
let reply: (system: string, from: string | null) => Bootstrap | Error;

vi.mock("@/lib/api", () => ({
  api: {
    workerBootstrap: vi.fn(async (system: string, from: string | null = null) => {
      requested.push(system);
      sources.push(from);
      const r = reply(system, from);
      if (r instanceof Error) throw r;
      return r;
    }),
  },
}));

const { WorkerBootstrap, restrictionText } = await import("./WorkerBootstrap");

const ok = (system: string): Bootstrap => ({
  system: system as Bootstrap["system"], login: "cipool", allow_from: "198.51.100.0/24,2001:db8::/32",
  has_key: true, script: `#!/bin/sh\n# ${system} setup\n`,
});

beforeEach(() => {
  requested.length = 0;
  sources.length = 0;
  reply = ok;
});

describe("WorkerBootstrap", () => {
  it("loads the Linux script, switches to macOS and copies", async () => {
    const user = userEvent.setup();
    const write = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue();
    render(<WorkerBootstrap />);
    expect(await screen.findByLabelText("Setup script")).toHaveTextContent("# linux setup");
    expect(screen.getByText(/only from 198\.51\.100\.0\/24, 2001:db8/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "macOS" }));
    expect(await screen.findByLabelText("Setup script")).toHaveTextContent("# macos setup");
    expect(screen.getByText(/its own colima VM/)).toBeInTheDocument();
    expect(requested).toEqual(["linux", "macos"]);
    await user.click(screen.getByRole("button", { name: /Copy script/ }));
    expect(write).toHaveBeenCalledWith("#!/bin/sh\n# macos setup\n");
    expect(screen.getByRole("status")).toHaveTextContent("Script copied");
  });

  it("explains a failed copy", async () => {
    const user = userEvent.setup();
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(new Error("denied"));
    render(<WorkerBootstrap />);
    await user.click(await screen.findByRole("button", { name: /Copy script/ }));
    expect(screen.getByRole("status")).toHaveTextContent("Copy failed");
  });

  it("tells the owner when the controller has no key", async () => {
    reply = (system) => ({ ...ok(system), has_key: false, script: null });
    render(<WorkerBootstrap />);
    expect(await screen.findByRole("alert")).toHaveTextContent("CIPOOL_SSH_IDENTITY");
    expect(screen.queryByLabelText("Setup script")).toBeNull();
  });

  it("explains an empty script", async () => {
    reply = (system) => ({ ...ok(system), script: "" });
    render(<WorkerBootstrap />);
    expect(await screen.findByRole("alert")).toHaveTextContent("no setup script");
  });

  it("shows load errors", async () => {
    reply = () => new Error("Request failed (HTTP 500)");
    render(<WorkerBootstrap />);
    expect(await screen.findByRole("alert")).toHaveTextContent("HTTP 500");
  });

  it("lets the owner override the key restriction", async () => {
    const user = userEvent.setup();
    reply = (system, from) =>
      from === "not-a-net" ? new Error("not an IP network: 'not-a-net'")
        : { ...ok(system), allow_from: from === null ? ok(system).allow_from : from };
    render(<WorkerBootstrap />);
    const field = await screen.findByLabelText("Key usable from");
    expect(field).toHaveValue("198.51.100.0/24,2001:db8::/32");
    expect(screen.getByRole("button", { name: "Update script" })).toBeDisabled();
    await user.clear(field);
    await user.click(screen.getByRole("button", { name: "Update script" }));
    expect(await screen.findByText(/from any address/)).toBeInTheDocument();
    const again = screen.getByLabelText("Key usable from");
    await user.type(again, "not-a-net{Enter}");
    expect(await screen.findByRole("alert")).toHaveTextContent("not an IP network");
    expect(screen.queryByLabelText("Setup script")).toBeNull();
    const fix = screen.getByLabelText("Key usable from");
    expect(fix).toHaveValue("not-a-net");
    await user.click(screen.getByRole("button", { name: "Update script" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("not an IP network");
    await user.clear(screen.getByLabelText("Key usable from"));
    await user.type(screen.getByLabelText("Key usable from"), "192.0.2.0/24");
    await user.click(screen.getByRole("button", { name: "Update script" }));
    expect(await screen.findByText(/only from 192\.0\.2\.0\/24/)).toBeInTheDocument();
    expect(screen.getByLabelText("Setup script")).toBeInTheDocument();
    expect(sources).toEqual([null, "", "not-a-net", "not-a-net", "192.0.2.0/24"]);
  });

  it("words the key restriction", () => {
    expect(restrictionText("")).toBe("from any address");
    expect(restrictionText("192.0.2.0/24")).toBe("only from 192.0.2.0/24");
  });
});
