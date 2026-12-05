import { render, screen, within } from "@testing-library/react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import type { Connector } from "@/lib/types";

vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => <a href={href} {...rest}>{children}</a>,
}));
vi.mock("next/navigation", () => ({ usePathname: () => "/workers/" }));
vi.mock("@/lib/api", () => ({
  api: { onboarding: () => new Promise(() => {}), workerBootstrap: () => new Promise(() => {}) },
}));

const { ActiveStep } = await import("./ActiveStep");
const { AppShell } = await import("./AppShell");
const { Banner, PageHeader } = await import("./PageHeader");
const { ConnectorPanel } = await import("./ConnectorPanel");
const { ConnectorIcon } = await import("./ConnectorCard");
const { default: RootLayout, metadata } = await import("@/app/layout");

const step = (id: string) => ({ id, title: id, state: "active" as const, summary: "" });

describe("ActiveStep", () => {
  it.each([
    ["authorize_billing", "Open GitHub App and billing setup", "/integrations/", "cipool auth login OWNER"],
    ["choose_repositories", "Choose repositories", "/repositories/", "cipool repo OWNER/REPO --enable"],
    ["review_routing", "Preview routing", "/activity/#preview", "cipool workflow lint .github/workflows/ci.yml"],
    ["go_live", "Open Settings", "/settings/", "cipool readiness --configured"],
  ])("guides the %s step", (id, label, href, cli) => {
    render(<ActiveStep step={step(id)} onChanged={() => {}} />);
    expect(screen.getByRole("link", { name: label })).toHaveAttribute("href", href);
    expect(screen.getByText(cli)).toBeInTheDocument();
  });

  it("explains that personal usage approval is separate from App installation", () => {
    render(<ActiveStep step={step("authorize_billing")} onChanged={() => {}} />);
    expect(screen.getByText(/The GitHub App is installed; this is a separate step/)).toBeInTheDocument();
    expect(screen.getByText(/View billing permission/)).toBeInTheDocument();
    expect(screen.getByText(/Plan: read/)).toBeInTheDocument();
  });

  it("renders the worker form for the add_worker step", () => {
    render(<ActiveStep step={step("add_worker")} onChanged={() => {}} />);
    expect(screen.getByRole("form", { name: "Add a worker" })).toBeInTheDocument();
  });

  it("renders nothing for an unknown step", () => {
    const { container } = render(<ActiveStep step={step("future_step")} onChanged={() => {}} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("AppShell and RootLayout", () => {
  it("places the sidebar next to the main content", () => {
    render(<AppShell><p>page body</p></AppShell>);
    expect(within(screen.getByRole("main")).getByText("page body")).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Main" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Workers" })).toHaveAttribute("aria-current", "page");
    // The classic dashboard is gone: nothing links to it.
    expect(screen.queryByRole("link", { name: /classic/i })).not.toBeInTheDocument();
  });

  it("wraps pages in the shell with the dashboard font and blocks indexing", () => {
    const html = renderToStaticMarkup(<RootLayout><p>child page</p></RootLayout>);
    expect(html).toMatch(/^<html lang="en">/);
    expect(html).toContain("<main");
    expect(html).toContain("child page");
    expect(metadata).toMatchObject({ title: "CIPool", robots: { index: false, follow: false } });
  });
});

describe("PageHeader and Banner", () => {
  it("omits the actions slot when none are given", () => {
    const { container } = render(<PageHeader title="T" description="D" />);
    expect(container.querySelector("header")?.children).toHaveLength(1);
  });

  it("uses an alert role for errors and a status role for info", () => {
    render(<><Banner tone="error">broken</Banner><Banner tone="info">heads up</Banner></>);
    expect(screen.getByRole("alert")).toHaveTextContent("broken");
    expect(screen.getByRole("status")).toHaveTextContent("heads up");
  });
});

describe("ConnectorPanel fallbacks", () => {
  const c = (over: Partial<Connector>): Connector => ({ id: "ntfy", group: "observability", name: "ntfy", status: "optional", summary: "Not set", action: null, ...over });

  it("shows help without a CLI box when the connector has no command", () => {
    const { container } = render(<ConnectorPanel connector={c({})} onClose={() => {}} />);
    expect(screen.getByText(/Set ntfy_url in config.toml/)).toBeInTheDocument();
    expect(container.querySelector(".font-mono")).toBeNull();
  });

  it("shows only the summary for a connector without help text", () => {
    render(<ConnectorPanel connector={c({ id: "future", name: "Future thing", status: "planned", summary: "Coming later" })} onClose={() => {}} />);
    expect(screen.getByText("Coming later")).toBeInTheDocument();
    expect(screen.getByText("Planned")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "What it does" })).not.toBeInTheDocument();
  });

  it("falls back to the server icon for unknown ids", () => {
    const known = renderToStaticMarkup(<ConnectorIcon id="ssh_workers" />);
    expect(renderToStaticMarkup(<ConnectorIcon id="nope" />)).toBe(known);
  });
});
