// Page tests render the real pages; only fetch (the network boundary) and Next's router hooks are stubbed.
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import integrations from "@/test/fixtures/integrations.json";
import onboarding from "@/test/fixtures/onboarding.json";
import state from "@/test/fixtures/state.json";
import { FleetStateSchema, IntegrationsSchema, OnboardingSchema } from "@/lib/types";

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
const { default: OverviewPage } = await import("./page");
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

describe("Overview page", () => {
  it("shows minutes, workers, queue and alerts from the snapshot", async () => {
    render(<OverviewPage />);
    expect(await screen.findByRole("heading", { name: "Hosted minutes" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Workers" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Next in queue" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Needs attention" })).toBeInTheDocument();
    expect(screen.getByText(/slots busy · routing in dry run/)).toBeInTheDocument();
    expect(screen.getByText("Worker backing off")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "CIPool this month" })).toBeInTheDocument();
  });

  it("shows an offline worker even when more workers exist than fit", async () => {
    const data = FleetStateSchema.parse(structuredClone(state));
    const base = data.machines.find((m) => m.enabled)!;
    data.machines = Array.from({ length: 8 }, (_, i) => ({ ...base, name: `box-${i}`, online: i === 7 ? 0 : 1, backoff_until: 0, runners: [] }));
    data.alerts = [{ id: 9, ts: data.now - 400, kind: "worker-offline", key: "box-7", detail: "box-7: not reachable through Tailscale.", resolved_at: null }];
    routes["/api/v1/state"] = { body: data };
    render(<OverviewPage />);
    const workers = within(await screen.findByRole("list", { name: "Enabled and draining workers" }));
    expect(workers.getByText("box-7")).toBeInTheDocument();
    expect(workers.queryByText("box-6")).not.toBeInTheDocument();
    expect(screen.getByText(/Showing 6 of 8 enabled workers/)).toBeInTheDocument();
    expect(screen.getByText("Worker is offline")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open worker connection check" })).toHaveAttribute("href", "/workers/#worker-box-7");
  });

  it("marks estimated usage and shows pool savings", async () => {
    const data = FleetStateSchema.parse(structuredClone(state));
    data.owners = data.owners.map((o) => ({ ...o, usage_source: "exact" as const, pool_minutes: 0, pool_saved_usd: 0 }));
    data.owners[0] = { ...data.owners[0]!, usage_source: "estimated", pool_minutes: 240, pool_saved_usd: 1.44 };
    routes["/api/v1/state"] = { body: data };
    render(<OverviewPage />);
    expect(await screen.findByText(/Estimated from private repo job history/)).toBeInTheDocument();
    expect(screen.getByText("$1.44")).toBeInTheDocument();
    expect(screen.getByText(/Job history from accessible private repositories/)).toBeInTheDocument();
  });

  it("keeps the Overview available when an account has an incomplete usage scan", async () => {
    const data = structuredClone(state);
    const [owner, ...otherOwners] = data.owners;
    if (!owner) throw new Error("Expected an owner in the state fixture");
    routes["/api/v1/state"] = {
      body: { ...data, owners: [{ ...owner, usage_source: "", used: null, remaining: null }, ...otherOwners] },
    };

    render(<OverviewPage />);
    expect(await screen.findByRole("heading", { name: "Hosted minutes" })).toBeInTheDocument();
    expect((await screen.findAllByText("Usage unknown")).length).toBeGreaterThan(0);
  });

  it("refreshes inventory on demand", async () => {
    render(<OverviewPage />);
    await userEvent.click(await screen.findByRole("button", { name: "Refresh inventory" }));
    expect(posts.map((p) => p.url)).toContain("/api/v1/discover");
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

const T0 = 1_800_000_000;
const ownerRow = (over: Record<string, unknown> = {}) => ({
  login: "acme", enabled: 1, allowance_minutes: 2000, reserve_minutes: 200, token_ok: 1, last_target: "", used: 500, remaining: 1500,
  usage_mode: "auto", usage_source: "exact", estimate_used: null, coverage: null, hosted_usd: null, pool_minutes: 0, pool_saved_usd: 0, ...over,
});
const machineRow = (over: Record<string, unknown> = {}) => ({
  name: "box", class: "always_on", enabled: 1, slots: 4, online: 1, busy: 1, waiting: 1, backoff_until: 0,
  cpu_cores: 8, cpu_load: 2, ram_available_mib: 4096, capacity_checked_at: T0, ...over,
});
const jobRow = (over: Record<string, unknown> = {}) => ({
  id: 1, repo: "acme/api", job_name: "test", workflow: "CI", status: "queued", created_at: T0 - 90, is_fork: 0,
  priority: 5, prioritized: 0, pool: true, can_prioritize: true, ...over,
});
const emptyFleet = { now: T0, live: false, owners: [], machines: [], queue: [], plan: [], alerts: [], freshness_s: 45 };

/** The section that contains the given h2. */
async function section(title: string) {
  return (await screen.findByRole("heading", { level: 2, name: title })).closest("section")!;
}

describe("Overview page states", () => {
  it("names each overview section by its heading", async () => {
    render(<OverviewPage />);
    for (const name of ["Hosted minutes", "Workers", "Next in queue"])
      expect(await screen.findByRole("region", { name })).toBeInTheDocument();
  });

  it("shows a loading line before the first snapshot and then the summary", async () => {
    render(<OverviewPage />);
    expect(screen.getByText("Loading the overview…")).toBeInTheDocument();
    expect(screen.getByText(/Hosted minutes per account/)).toBeInTheDocument();
    expect(await screen.findByText(/routing in dry run/)).toBeInTheDocument();
    expect(screen.queryByText("Loading the overview…")).not.toBeInTheDocument();
  });

  it("explains a failed load", async () => {
    routes["/api/v1/state"] = { status: 500, body: { error: "database is locked" } };
    render(<OverviewPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the overview: database is locked");
    expect(screen.queryByRole("heading", { name: "Hosted minutes" })).not.toBeInTheDocument();
  });

  it("shows empty states with next steps for a fresh controller", async () => {
    routes["/api/v1/state"] = { body: emptyFleet };
    render(<OverviewPage />);
    expect(await screen.findByText(/No accounts yet/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Connect GitHub" })).toHaveAttribute("href", "/get-started/");
    expect(screen.getByRole("link", { name: "Add a worker" })).toHaveAttribute("href", "/get-started/");
    expect(screen.getByText(/No jobs waiting for the pool/)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Needs attention" })).not.toBeInTheDocument();
    expect(screen.getByText("0 jobs queued · 0 of 0 slots busy · routing in dry run")).toBeInTheDocument();
    expect(screen.getByText(/CIPool starts no runners and writes no GitHub routing variables/)).toBeInTheDocument();
    expect(screen.getByText("$0.00")).toBeInTheDocument();
  });

  it("renders each account's remaining minutes, target and reserve", async () => {
    routes["/api/v1/state"] = { body: { ...emptyFleet, owners: [
      ownerRow({ login: "low", last_target: "fleet", used: 1900, remaining: 100, reserve: 350, pool_minutes: 1200, pool_saved_usd: 7.2 }),
      ownerRow({ login: "fine", last_target: "hosted", remaining: 1500.4 }),
      ownerRow({ login: "unread", used: null, remaining: null }),
    ] } };
    render(<OverviewPage />);
    const rows = within(await section("Hosted minutes")).getAllByRole("listitem");
    expect(rows[0]).toHaveTextContent(/low.*At or below reserve.*1,900 of 2,000 min used.*100 min left.*350 min reserved.*Pool/);
    expect(rows[0]!.querySelector(".h-full.bg-orange")).toHaveStyle({ width: "95%" });
    expect(rows[1]).toHaveTextContent(/fine.*1,500 min left.*Hosted/);
    expect(rows[1]!.querySelector(".bg-primary")).toHaveStyle({ width: "25%" });
    expect(rows[2]).toHaveTextContent(/unread.*Usage unknown/);
    expect(rows[2]!.querySelector(".bg-primary, .bg-orange")).toBeNull();
    expect(screen.getByText("low 1,200 min")).toBeInTheDocument();
    expect(screen.getByText("1,200")).toBeInTheDocument();
    expect(screen.getByText("$7.20")).toBeInTheDocument();
  });

  it("lists up to six workers with class, slots, headroom and status", async () => {
    routes["/api/v1/state"] = { body: { ...emptyFleet, machines: [
      machineRow({ name: "on" }),
      machineRow({ name: "spot", class: "opportunistic", online: 0, capacity_checked_at: null }),
      machineRow({ name: "slow", backoff_until: T0 + 60 }),
      machineRow({ name: "off", enabled: 0 }),
      machineRow({ name: "w5" }), machineRow({ name: "w6" }), machineRow({ name: "w7" }),
    ] } };
    render(<OverviewPage />);
    const rows = within(await screen.findByRole("list", { name: "Enabled and draining workers" })).getAllByRole("listitem");
    expect(rows).toHaveLength(6);
    expect(rows[0]).toHaveTextContent(/spot.*Offline.*Opportunistic · used last.*No fresh reading/);
    expect(rows[1]).toHaveTextContent("Backing off");
    expect(rows[2]).toHaveTextContent(/on.*Always on.*2\/4.*CPU 6\.0 free · 4 GiB free/);
    expect(within(rows[2]!).getByLabelText("2 of 4 slots in use").children).toHaveLength(4);
    const disabled = screen.getByText(/disabled worker/, { selector: "summary > span" }).closest("details");
    expect(disabled).not.toHaveAttribute("open");
    expect(screen.getByRole("link", { name: "View all" })).toHaveAttribute("href", "/workers/");
  });

  it("caps the slot dots at twelve", async () => {
    routes["/api/v1/state"] = { body: { ...emptyFleet, machines: [machineRow({ slots: 20, busy: 13, waiting: 0 })] } };
    render(<OverviewPage />);
    const dots = await screen.findByLabelText("13 of 20 slots in use");
    expect(dots.children).toHaveLength(12);
    expect(dots.querySelectorAll(".bg-primary")).toHaveLength(12);
  });

  it("shows the next five pool jobs with priority, reason and age", async () => {
    routes["/api/v1/state"] = { body: { ...emptyFleet, live: true,
      queue: [
        jobRow({ id: 1, prioritized: 1 }),
        jobRow({ id: 2, priority: null, repo: "acme/web", job_name: null, workflow: "Deploy" }),
        jobRow({ id: 3, is_fork: 1 }),
        jobRow({ id: 4 }), jobRow({ id: 5 }), jobRow({ id: 6, repo: "acme/sixth" }),
        jobRow({ id: 7, status: "in_progress", repo: "acme/running" }),
        jobRow({ id: 8, pool: false, repo: "acme/hosted" }),
      ],
      plan_checked_at: T0,
      plan: [{ job_id: 1, action: "spawn", machine: "box", reason: "" }],
    } };
    render(<OverviewPage />);
    const rows = within(await section("Next in queue")).getAllByRole("listitem");
    expect(screen.queryByText(/CIPool starts no runners and writes no GitHub routing variables/)).not.toBeInTheDocument();
    expect(rows).toHaveLength(5);
    expect(rows[0]).toHaveTextContent(/P↑.*acme\/api.*test · CI.*Would start a runner on box.*1m/);
    expect(rows[1]).toHaveTextContent(/P\?.*acme\/web.* · Deploy.*Waiting for a fresh dispatch plan/);
    expect(rows[2]).toHaveTextContent("Event is not eligible for pool dispatch");
    expect(rows[3]).toHaveTextContent("P5");
    for (const repo of ["acme/sixth", "acme/hosted"]) expect(screen.queryByText(repo)).not.toBeInTheDocument();
    expect(within(await section("Running on the pool")).getByText("acme/running")).toBeInTheDocument();
    expect(screen.getByText("6 jobs queued · 0 of 0 slots busy · live")).toBeInTheDocument();
  });

  it("lists running pool jobs on the dashboard with their worker", async () => {
    routes["/api/v1/state"] = { body: { ...emptyFleet, live: true,
      machines: [{ ...machineRow({ name: "box" }), runners: [{ name: "runner-1", repo: "acme/busy", state: "busy" }] }],
      queue: [jobRow({ id: 9, status: "in_progress", repo: "acme/busy", runner_name: "runner-1", started_at: T0 - 60 })],
    } };
    render(<OverviewPage />);
    const running = within(await section("Running on the pool"));
    expect(running.getByText("acme/busy")).toBeInTheDocument();
    expect(running.getByText("on")).toBeInTheDocument();
    expect(running.getByText("box")).toBeInTheDocument();
  });

  it("counts open alerts, hides resolved ones and names unknown kinds", async () => {
    routes["/api/v1/state"] = { body: { ...emptyFleet, alerts: [
      { id: 1, ts: T0 - 7200, kind: "stuck-job", key: null, detail: "acme/api waited 2h", resolved_at: null },
      { id: 2, ts: T0, kind: "brand-new-kind", key: null, detail: null, resolved_at: null },
      { id: 3, ts: T0, kind: "poll-failed", key: null, detail: "old", resolved_at: T0 },
    ] } };
    render(<OverviewPage />);
    const region = await screen.findByRole("region", { name: /Needs attention/ });
    expect(within(region).getByText("2")).toBeInTheDocument();
    expect(region.compareDocumentPosition(await section("Workers")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const rows = within(region).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent(/Job waiting too long.*2h.*acme\/api waited 2h/);
    expect(rows[1]).toHaveTextContent("brand-new-kind");
    expect(screen.queryByText("GitHub polling failed")).not.toBeInTheDocument();
  });

  it("still refreshes when a discovery is already running and shows progress", async () => {
    routes["/api/v1/discover"] = { status: 409, body: { error: "Discovery is already running." } };
    let release: () => void = () => {};
    const gate = new Promise<void>((r) => { release = r; });
    const base = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      if (init?.method === "POST") await gate;
      return base(input, init);
    });
    render(<OverviewPage />);
    await screen.findByText(/routing in dry run/);
    const getsBefore = vi.mocked(fetch).mock.calls.filter(([, i]) => !i?.method).length;
    await userEvent.click(screen.getByRole("button", { name: "Refresh inventory" }));
    expect(screen.getByRole("button", { name: "Refreshing…" })).toBeDisabled();
    release();
    expect(await screen.findByRole("button", { name: "Refresh inventory" })).toBeEnabled();
    expect(vi.mocked(fetch).mock.calls.filter(([, i]) => !i?.method).length).toBeGreaterThan(getsBefore);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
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
