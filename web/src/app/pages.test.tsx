// Page tests render the real pages; only fetch (the network boundary) and Next's router hooks are stubbed.
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import integrations from "@/test/fixtures/integrations.json";
import onboarding from "@/test/fixtures/onboarding.json";
import state from "@/test/fixtures/state.json";
import { IntegrationsSchema, OnboardingSchema } from "@/lib/types";

let pathname = "/integrations/";
vi.mock("next/navigation", () => ({ usePathname: () => pathname }));
vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => <a href={href} {...rest}>{children}</a>,
}));

type Route = { status?: number; body: unknown };
let routes: Record<string, Route> = {};
const posts: { url: string; body: unknown }[] = [];
let onPost: ((url: string) => void) | null = null;

beforeEach(() => {
  routes = {
    "/api/v1/integrations": { body: structuredClone(integrations) },
    "/api/v1/onboarding": { body: structuredClone(onboarding) },
    "/api/v1/state": { body: structuredClone(state) },
  };
  posts.length = 0;
  onPost = null;
  vi.stubGlobal("fetch", vi.fn<typeof fetch>(async (input, init) => {
    const url = String(input);
    if (init?.method === "POST") {
      posts.push({ url, body: JSON.parse(String(init.body)) });
      onPost?.(url);
      const route = routes[url] ?? { body: { ok: true } };
      return new Response(JSON.stringify(route.body), { status: route.status ?? 200 });
    }
    const route = routes[url];
    return route ? new Response(JSON.stringify(route.body), { status: route.status ?? 200 }) : new Response("{}", { status: 404 });
  }));
});
afterEach(() => vi.unstubAllGlobals());

const { default: IntegrationsPage } = await import("./integrations/page");
const { default: GetStartedPage } = await import("./get-started/page");
const { default: WorkersPage } = await import("./workers/page");
const { Sidebar, normalize } = await import("@/components/Sidebar");
const { CreateAppForm } = await import("@/components/CreateApp");

describe("Integrations page", () => {
  it("groups connectors and opens the GitHub panel by default", async () => {
    render(<IntegrationsPage />);
    for (const name of ["GitHub", "Compute", "Alerts and observability", "Optional and planned"])
      expect(await screen.findByRole("heading", { name })).toBeInTheDocument();
    const panel = screen.getByRole("complementary", { name: "GitHub App details" });
    expect(within(panel).getByText("alice")).toBeInTheDocument();
    const permissions = within(panel).getByRole("button", { name: "View App permissions" });
    await userEvent.click(permissions);
    expect(within(panel).getByRole("region", { name: "GitHub App permission details" })).toHaveTextContent("Actions variables");
  });

  it("switches the detail panel when another connector is selected", async () => {
    render(<IntegrationsPage />);
    await userEvent.click(await screen.findByRole("button", { name: /Runner image/ }));
    const panel = screen.getByRole("complementary", { name: "Runner image details" });
    expect(within(panel).getByText(/Live mode refuses to start without it/)).toBeInTheDocument();
    await userEvent.click(within(panel).getByRole("button", { name: "Close details" }));
    expect(screen.queryByRole("complementary", { name: "Runner image details" })).not.toBeInTheDocument();
  });

  it("starts billing sign-in and shows the device code", async () => {
    const data = IntegrationsSchema.parse(structuredClone(integrations));
    data.github.configured = true;
    data.github.slug = "cipool-pool";
    data.github.install_url = "https://github.com/apps/cipool-pool/installations/new";
    data.github.accounts[0]!.next_action = "authorize_billing";
    routes["/api/v1/integrations"] = { body: data };
    routes["/api/v1/github-billing"] = { body: { url: "https://github.com/login/device", code: "WDJB-MJHT" } };
    const owner = data.github.accounts[0]!.login;
    // The controller reports the sign-in as pending once it has started.
    onPost = (url) => {
      if (url === "/api/v1/github-billing") routes["/api/v1/integrations"] = { body: { ...data, billing_setup: { owner, pending: true } } };
    };
    render(<IntegrationsPage />);
    const panel = await screen.findByRole("complementary", { name: "GitHub App details" });
    await userEvent.click(within(panel).getAllByRole("button", { name: "Allow usage read" })[0]!);
    expect(posts).toContainEqual({ url: "/api/v1/github-billing", body: { owner } });
    expect(await within(panel).findByText("WDJB-MJHT")).toBeInTheDocument();
    expect(within(panel).getByRole("link", { name: "GitHub's device page" })).toHaveAttribute("href", "https://github.com/login/device");
    for (const button of within(panel).queryAllByRole("button", { name: "Allow usage read" })) expect(button).toBeDisabled();
  });

  it("switches an account to estimates without a sign-in", async () => {
    const data = IntegrationsSchema.parse(structuredClone(integrations));
    data.github.configured = true;
    data.github.slug = "cipool-pool";
    const target = data.github.accounts.find((a) => a.repo_access)!;
    routes["/api/v1/integrations"] = { body: data };
    render(<IntegrationsPage />);
    const panel = await screen.findByRole("complementary", { name: "GitHub App details" });
    await userEvent.click(within(panel).getAllByRole("button", { name: /Estimate from job history instead/ })[0]!);
    expect(posts).toContainEqual({ url: "/api/v1/owner", body: { login: target.login, usage_mode: "estimate" } });
    expect(await within(panel).findByText(/will be estimated from job history/)).toBeInTheDocument();
  });

  it("shows a readable error when the controller is unreachable", async () => {
    routes["/api/v1/integrations"] = { status: 503, body: { error: "controller unavailable" } };
    render(<IntegrationsPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("controller unavailable");
  });
});

describe("Get started page", () => {
  it("shows the exact App permissions in a keyboard-operable disclosure before creation", async () => {
    render(<CreateAppForm />);
    const form = screen.getByRole("form", { name: "Create the GitHub App" });
    const toggle = within(form).getByRole("button", { name: "View App permissions" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const disclosure = within(form).getByRole("region", { name: "GitHub App permission details" });
    expect(disclosure).toHaveTextContent("Metadata");
    expect(disclosure).toHaveTextContent("Actions");
    expect(disclosure).toHaveTextContent("Actions variables (repository)");
    expect(disclosure).toHaveTextContent("Administration (repository)");
    expect(disclosure).toHaveTextContent("Administration (organization)");
    expect(disclosure).toHaveTextContent("Separate personal billing approval");
    expect(disclosure).toHaveTextContent("Plan: read");
    expect(disclosure).toHaveTextContent("Each account owner approves the installation permissions");
  });

  it("renders the six steps with progress and acceptance checks", async () => {
    render(<GetStartedPage />);
    expect(await screen.findByRole("heading", { name: "Set up your CI pool" })).toBeInTheDocument();
    const steps = await screen.findAllByRole("listitem");
    expect(steps.length).toBeGreaterThanOrEqual(6);
    const rail = screen.getByRole("complementary", { name: "Dry-run acceptance" });
    expect(within(rail).getAllByText("Check by hand during the dry run")).toHaveLength(3);
    expect(screen.getByText(/of 6/)).toBeInTheDocument();
  });

  it("shows the add-worker form when that step is active", async () => {
    const data = OnboardingSchema.parse(structuredClone(onboarding));
    data.steps = data.steps.map((s) => ({ ...s, state: s.id === "add_worker" ? ("active" as const) : s.id === "go_live" ? ("locked" as const) : s.id === "review_routing" ? ("todo" as const) : ("done" as const) }));
    routes["/api/v1/onboarding"] = { body: data };
    render(<GetStartedPage />);
    expect(await screen.findByRole("form", { name: "Add a worker" })).toBeInTheDocument();
  });
});

describe("Sidebar", () => {
  it("marks the current page and shows setup progress and dry run", async () => {
    pathname = "/integrations/";
    render(<Sidebar />);
    expect(screen.getByRole("link", { name: "Integrations" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: "Overview" })).not.toHaveAttribute("aria-current");
    expect(await screen.findByText("Dry run")).toBeInTheDocument();
    expect(await screen.findByText(/\d\/6/)).toBeInTheDocument();
  });

  it("normalizes trailing slashes", () => {
    expect(normalize("/")).toBe("/");
    expect(normalize("/workers/")).toBe("/workers");
    expect(normalize("")).toBe("/");
  });
});

describe("Integrations page states", () => {
  it("shows a loading line before the first response", async () => {
    render(<IntegrationsPage />);
    expect(screen.getByText("Loading integrations…")).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "GitHub" })).toBeInTheDocument();
  });

  it("skips empty groups and gives unknown connectors an empty description", async () => {
    const data = IntegrationsSchema.parse(structuredClone(integrations));
    data.integrations = [
      ...data.integrations.filter((c) => c.group === "github"),
      { id: "brand_new", group: "compute", name: "Brand new", status: "not_connected", summary: "Not set up", action: null },
    ];
    routes["/api/v1/integrations"] = { body: data };
    render(<IntegrationsPage />);
    expect(await screen.findByRole("heading", { name: "Compute" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Alerts and observability" })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Optional and planned" })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /Brand new/ }));
    const panel = screen.getByRole("complementary", { name: "Brand new details" });
    expect(within(panel).getByText("Not set up")).toBeInTheDocument();
    expect(within(panel).queryByRole("heading", { name: "What it does" })).not.toBeInTheDocument();
  });

  it("opens the GitHub panel for the billing connector and closes it", async () => {
    render(<IntegrationsPage />);
    await userEvent.click(await screen.findByRole("button", { name: /Close details/ }));
    expect(screen.queryByRole("complementary", { name: "GitHub App details" })).not.toBeInTheDocument();
    const billing = screen.getByRole("button", { name: /Usage access/ });
    await userEvent.click(billing);
    expect(billing).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("complementary", { name: "GitHub App details" })).toBeInTheDocument();
  });

  it("selects an optional connector from the compact list", async () => {
    render(<IntegrationsPage />);
    const row = await screen.findByRole("button", { name: /FleetHub/ });
    expect(row).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(row);
    expect(row).toHaveAttribute("aria-pressed", "true");
    expect(row).toHaveClass("bg-fog");
    const panel = screen.getByRole("complementary", { name: "FleetHub details" });
    expect(within(panel).getByText("cipool fleethub")).toBeInTheDocument();
    expect(screen.queryByRole("complementary", { name: "GitHub App details" })).not.toBeInTheDocument();
  });

  it("refreshes inventory even when discovery is busy", async () => {
    routes["/api/v1/discover"] = { status: 409, body: { error: "busy" } };
    render(<IntegrationsPage />);
    await screen.findByRole("heading", { name: "GitHub" });
    await userEvent.click(screen.getByRole("button", { name: "Refresh inventory" }));
    expect(posts.map((p) => p.url)).toEqual(["/api/v1/discover"]);
    expect(await screen.findByRole("button", { name: "Refresh inventory" })).toBeEnabled();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("Get started page states", () => {
  it("shows loading copy, then marks confirmed checks and the progress bar", async () => {
    const data = OnboardingSchema.parse(structuredClone(onboarding));
    data.acceptance[0]!.state = "done";
    routes["/api/v1/onboarding"] = { body: data };
    const { container } = render(<GetStartedPage />);
    expect(screen.getByText("Loading setup progress…")).toBeInTheDocument();
    expect(screen.getByText(/^A few steps to a verified dry run/)).toBeInTheDocument();
    const rail = await screen.findByRole("complementary", { name: "Dry-run acceptance" });
    expect(await within(rail).findByLabelText("confirmed")).toBeInTheDocument();
    expect(within(rail).getAllByLabelText("not yet")).toHaveLength(1);
    expect(within(rail).getAllByLabelText("check by hand")).toHaveLength(3);
    // The markers are named images; a bare aria-label on a span is not announced.
    expect(within(rail).getByRole("img", { name: "confirmed" })).toBeInTheDocument();
    expect(within(rail).getAllByRole("img", { name: "check by hand" })).toHaveLength(3);
    const bar = container.querySelector("header [aria-hidden='true']")!;
    const colours = [...bar.children].map((c) => c.className.match(/bg-(green|primary|line)/)?.[1]);
    expect(colours).toEqual(data.steps.map((s) => (s.state === "done" ? "green" : s.state === "active" ? "primary" : "line")));
    expect(screen.getByText(`${data.completed} of ${data.total}`)).toBeInTheDocument();
  });

  it("explains a failed load and lets the operator retry", async () => {
    routes["/api/v1/onboarding"] = { status: 502, body: "gateway" };
    render(<GetStartedPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load setup progress: Request failed (HTTP 502)");
    routes["/api/v1/onboarding"] = { body: onboarding };
    await userEvent.click(screen.getByRole("button", { name: "Retry loading setup" }));
    expect(await screen.findByText(`${onboarding.completed} of ${onboarding.total}`)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("Sidebar states", () => {
  it("shows live mode and hides the counter once setup is complete", async () => {
    pathname = "/";
    const data = OnboardingSchema.parse(structuredClone(onboarding));
    routes["/api/v1/onboarding"] = { body: { ...data, live: true, completed: data.total } };
    render(<Sidebar />);
    expect(await screen.findByText("Live")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Live");
    expect(screen.queryByText(`${data.total}/${data.total}`)).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Overview" })).toHaveAttribute("aria-current", "page");
  });

  it("treats a missing pathname as the overview", () => {
    pathname = null as unknown as string;
    render(<Sidebar />);
    expect(screen.getByRole("link", { name: "Overview" })).toHaveAttribute("aria-current", "page");
    pathname = "/integrations/";
  });
});

describe("Workers page Tailscale sign-in", () => {
  it("shows the sidecar instructions without exposing a credential field", async () => {
    routes["/api/v1/tailscale-connect"] = {
      body: { state: "sidecar", detail: "Configure the sidecar's one-time auth key.", login_url: null },
    };
    render(<WorkersPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Connect Tailscale" }));
    expect(await screen.findByRole("link", { name: "Auth key guide" })).toBeInTheDocument();
    expect(posts).toContainEqual({ url: "/api/v1/tailscale-connect", body: {} });
  });
});
