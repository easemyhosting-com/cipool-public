import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fakeController, stateFixture, type Route } from "@/test/controller";

let routes: Record<string, Route>;
beforeEach(() => ({ routes } = fakeController()));
afterEach(() => vi.unstubAllGlobals());

const { TailscalePeerPicker } = await import("./TailscalePeerPicker");

function inventory(tagged: boolean, tags: string[]) {
  const data = stateFixture();
  data.worker_tags = tags;
  data.machines = data.machines.map((m) => ({ ...m, kind: "ssh", in_inventory: true, enabled: 0, tagged })) as typeof data.machines;
  routes["/api/v1/state"] = { body: data };
}

describe("Tailscale peer picker", () => {
  it("explains the tag requirement when only untagged peers are in inventory", async () => {
    inventory(false, ["tag:cipool-worker"]);
    render(<TailscalePeerPicker />);
    expect(await screen.findByText(/No tagged peers to add/)).toHaveTextContent("tag:cipool-worker");
    expect(screen.getByRole("link", { name: "How to tag a worker" })).toHaveAttribute("href", expect.stringContaining("tailscale.md#"));
    expect(screen.queryByText(/Tailscale connection in Integrations/)).not.toBeInTheDocument();
  });

  it("keeps the connection guidance when the inventory has no peers", async () => {
    const data = stateFixture();
    data.worker_tags = ["tag:cipool-worker"];
    data.machines = [];
    routes["/api/v1/state"] = { body: data };
    render(<TailscalePeerPicker />);
    expect(await screen.findByText(/Tailscale connection in Integrations/)).toBeInTheDocument();
  });
});
