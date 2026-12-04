import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import integrations from "@/test/fixtures/integrations.json";
import { IntegrationsSchema, type Connector, type OnboardingStep } from "@/lib/types";
import { ConnectorCard, ConnectorRow } from "./ConnectorCard";
import { ConnectorPanel } from "./ConnectorPanel";
import { StatusPill } from "./StatusPill";
import { StepList } from "./StepList";

vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => <a href={href} {...rest}>{children}</a>,
}));

const connector = (over: Partial<Connector> = {}): Connector => ({
  id: "ssh_workers", group: "compute", name: "SSH workers", status: "connected", summary: "2 workers · 10 slots", action: null, ...over,
});

describe("ConnectorCard", () => {
  it("shows name, status and summary, and reports selection", async () => {
    const onSelect = vi.fn();
    render(<ConnectorCard connector={connector()} description="Register a host." selected={false} onSelect={onSelect} />);
    const card = screen.getByRole("button", { name: /SSH workers/ });
    expect(card).toHaveAttribute("aria-pressed", "false");
    expect(within(card).getByText("Connected")).toBeInTheDocument();
    expect(within(card).getByText("2 workers · 10 slots")).toBeInTheDocument();
    await userEvent.click(card);
    expect(onSelect).toHaveBeenCalledOnce();
  });

  it("marks the selected card", () => {
    render(<ConnectorCard connector={connector({ status: "needs_action" })} description="" selected onSelect={() => {}} />);
    const card = screen.getByRole("button");
    expect(card).toHaveAttribute("aria-pressed", "true");
    expect(within(card).getByText("Needs action")).toBeInTheDocument();
  });

  it("renders the compact row for optional connectors", () => {
    render(<ConnectorRow connector={connector({ id: "kubernetes_arc", name: "Kubernetes ARC", status: "planned" })}
      description="Read-only view" selected={false} onSelect={() => {}} />);
    expect(screen.getByRole("button", { name: /Kubernetes ARC/ })).toHaveTextContent("Planned");
  });

  it("renders every connector from a real payload without crashing", () => {
    const { integrations: list } = IntegrationsSchema.parse(integrations);
    render(<div>{list.map((c) => <ConnectorCard key={c.id} connector={c} description="" selected={false} onSelect={() => {}} />)}</div>);
    expect(screen.getAllByRole("button")).toHaveLength(list.length);
  });
});

describe("ConnectorPanel", () => {
  it("explains the connector and shows its CLI command", async () => {
    const onClose = vi.fn();
    render(<ConnectorPanel connector={connector()} onClose={onClose} />);
    expect(screen.getByRole("heading", { name: "SSH workers" })).toBeInTheDocument();
    expect(screen.getByText("cipool machine NAME --enable --slots 4")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Close details" }));
    expect(onClose).toHaveBeenCalledOnce();
  });
});

describe("StatusPill", () => {
  it("renders its label", () => {
    render(<StatusPill tone="warn">Backoff</StatusPill>);
    expect(screen.getByText("Backoff")).toBeInTheDocument();
  });
});

describe("StepList", () => {
  const steps: OnboardingStep[] = [
    { id: "connect_github", title: "Connect GitHub", state: "done", summary: "2 accounts with App access" },
    { id: "add_worker", title: "Add a worker", state: "active", summary: "0 workers" },
    { id: "review_routing", title: "Review workflows and routing", state: "todo", summary: "Verify" },
    { id: "go_live", title: "Go live on one canary repo", state: "locked", summary: "Needs a runner image" },
  ];

  it("collapses done steps, expands the active one, and locks go-live", () => {
    render(<StepList steps={steps} renderActive={() => <p>active content</p>} />);
    const items = screen.getAllByRole("listitem");
    expect(items).toHaveLength(4);
    expect(within(items[0]!).getByLabelText("done")).toBeInTheDocument();
    expect(within(items[0]!).getByRole("link", { name: "Manage" })).toHaveAttribute("href", "/integrations/");
    expect(items[1]).toHaveAttribute("aria-current", "step");
    expect(within(items[1]!).getByText("active content")).toBeInTheDocument();
    expect(within(items[1]!).getByRole("img", { name: "Step 2, current step" })).toBeInTheDocument();
    expect(within(items[2]!).getByRole("img", { name: "Step 3, to do" })).toBeInTheDocument();
    expect(within(items[3]!).getByRole("img", { name: "Step 4, locked" })).toBeInTheDocument();
    expect(within(items[3]!).getByText("Locked")).toBeInTheDocument();
    expect(screen.getAllByText("active content")).toHaveLength(1);
  });

  it("links finished repository and worker steps to their new screens", () => {
    render(<StepList steps={[
      { id: "choose_repositories", title: "Choose repositories", state: "done", summary: "1 enabled" },
      { id: "add_worker", title: "Add a worker", state: "done", summary: "1 worker" },
    ]} renderActive={() => null} />);
    expect(screen.getByRole("link", { name: "Open repositories" })).toHaveAttribute("href", "/repositories/");
    expect(screen.getByRole("link", { name: "Open workers" })).toHaveAttribute("href", "/workers/");
  });
});
