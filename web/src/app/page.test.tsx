// The Overview in both layouts; only fetch (the network boundary) and Next's link are stubbed.
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LayoutControl } from "@/components/LayoutControl";
import { LAYOUT_STORAGE_KEY, setOverviewLayout, type OverviewLayout } from "@/lib/layout";
import fixture from "@/test/fixtures/state.json";
import { job, machine, owner } from "@/test/factories";
import OverviewPage from "./page";

vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => <a href={href} {...rest}>{children}</a>,
}));

const T0 = 1_800_000_000;
const emptyFleet = { ...fixture, now: T0, live: false, owners: [], machines: [], queue: [], plan: [], plan_checked_at: T0, alerts: [], freshness_s: 45, pool_saved_usd: 0 };
let status = 200;
let body: unknown;
let discover: () => Promise<Response>;

beforeEach(() => {
  status = 200;
  body = structuredClone(fixture);
  discover = async () => new Response(JSON.stringify({ ok: true }));
  vi.stubGlobal("fetch", vi.fn<typeof fetch>(async (_, init) => init?.method === "POST" ? discover() : new Response(JSON.stringify(body), { status })));
});
afterEach(() => {
  vi.restoreAllMocks();
  act(() => setOverviewLayout("board"));
  localStorage.clear();
  vi.unstubAllGlobals();
});

const box = (over = {}) => machine({ capacity_checked_at: T0, probe_checked_at: T0, slots: 2, ...over });
const busyFleet = () => ({ ...emptyFleet, live: true,
  owners: [owner({ login: "low", last_target: "fleet", used: 1900, remaining: 100, reserve: 350, pool_minutes: 1200, pool_saved_usd: 7.2 }), owner({ login: "unread", used: null, remaining: null })],
  pool_saved_usd: 7.2,
  machines: [box({ runners: [{ name: "r1", repo: "acme/busy", state: "busy" }] }), box({ name: "gone", online: 0 }), box({ name: "off", enabled: 0 })],
  queue: [
    job({ id: 9, status: "in_progress", repo: "acme/busy", job_name: "lint", runner_name: "r1", started_at: T0 - 60 }),
    job({ id: 1, repo: "acme/first", created_at: T0 - 90, prioritized: 1 }), job({ id: 2, repo: "acme/second", created_at: T0 - 120 }),
    job({ id: 3, repo: "acme/hosted", pool: false }),
  ],
  plan: [{ job_id: 1, action: "spawn", machine: "box", reason: "" }, { job_id: 2, action: "wait", reason: "No free slot on a compatible machine" }],
  alerts: [
    { id: 1, ts: T0 - 7200, kind: "worker-offline", key: "gone", detail: "gone: not reachable through Tailscale.", resolved_at: null },
    { id: 2, ts: T0, kind: "brand-new-kind", key: null, detail: null, resolved_at: null },
    { id: 3, ts: T0, kind: "poll-failed", key: null, detail: "old", resolved_at: T0 },
  ],
});
const region = (name: string) => screen.findByRole("region", { name: new RegExp(`^${name.replace("?", "\\?")}`) });

describe.each<[OverviewLayout, string]>([["board", "Next in queue"], ["briefing", "What is waiting, and why?"]])("Overview, %s layout", (layout, queue) => {
  beforeEach(() => setOverviewLayout(layout));

  it("loads, then answers with one sentence", async () => {
    body = busyFleet();
    render(<OverviewPage />);
    expect(screen.getByText("Loading the overview…")).toBeInTheDocument();
    expect(await screen.findByRole("heading", { level: 1, name: /^Overview:\s*CIPool is working without gone\.$/ })).toBeInTheDocument();
    expect(screen.getByText("1 of 4 enabled slots in use. 2 jobs waiting.")).toBeInTheDocument();
    expect(screen.queryByText(/CIPool starts no runners/)).not.toBeInTheDocument();
  });

  it("lists what to do first, with where to do it", async () => {
    body = busyFleet();
    render(<OverviewPage />);
    const todo = within(await region("What must I do?"));
    const rows = todo.getAllByRole("listitem");
    expect(rows.map((r) => within(r).getByRole("heading").textContent)).toEqual(["Worker is offline 2h", "brand-new-kind 0s", "Usage unknown for unread"]);
    expect(within(rows[0]!).getByRole("link", { name: "Open worker connection check" })).toHaveAttribute("href", "/workers/#worker-gone");
    expect(todo.queryByText("old")).not.toBeInTheDocument();
  });

  it("says why jobs wait and leaves out hosted ones", async () => {
    body = busyFleet();
    render(<OverviewPage />);
    const waiting = within(await region(queue));
    expect(waiting.getByText(/^Would start a runner/)).toBeInTheDocument();
    expect(waiting.getByText("No free slot on a compatible worker")).toBeInTheDocument();
    expect(waiting.getByText("acme/second")).toBeInTheDocument();
    expect(waiting.queryByText("acme/hosted")).not.toBeInTheDocument();
    expect(waiting.getByRole("link", { name: "Open queue" })).toHaveAttribute("href", "/queue/");
  });

  it("shows workers that need a look first, with slot use, and folds disabled ones", async () => {
    body = busyFleet();
    render(<OverviewPage />);
    const workers = within(await screen.findByRole("list", { name: "Enabled and draining workers" }));
    expect(workers.getAllByRole("heading", { level: 3 }).map((h) => h.textContent)).toEqual(["gone", "box"]);
    expect(workers.getByLabelText(/^1 of 2 slots in use/)).toBeInTheDocument();
    expect(workers.getByText("Offline")).toBeInTheDocument();
    expect(screen.getByText("1 disabled worker").closest("details")).not.toHaveAttribute("open");
    expect(screen.getByText("acme/busy")).toBeInTheDocument();
    expect(screen.getByText("1m running")).toBeInTheDocument();
  });

  it("shows each account's minutes, reserve and route, and the savings", async () => {
    body = busyFleet();
    render(<OverviewPage />);
    const minutes = within(await screen.findByRole("list", { name: "Hosted minutes" }));
    const low = minutes.getByRole("heading", { level: 3, name: "low" }).closest("li")!;
    expect(low).toHaveTextContent(/100 min left.*At or below reserve.*1,900 of 2,000 min used, 350 min reserved.*Last checked route: Pool.*1,200 min on the pool/);
    expect(low.querySelector(".h-full.bg-orange")).toHaveStyle({ width: "95%" });
    const unread = screen.getByRole("heading", { level: 3, name: "unread" }).closest("li")!;
    expect(unread).toHaveTextContent("Usage unknown");
    expect(unread.querySelector(".h-full")).toBeNull();
    expect(screen.getByText("$7.20")).toBeInTheDocument();
  });

  it("guides a fresh controller", async () => {
    body = emptyFleet;
    render(<OverviewPage />);
    expect(await screen.findByRole("heading", { level: 1, name: /not set up yet/ })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Connect GitHub" })).toHaveAttribute("href", "/get-started/");
    expect(screen.getByRole("link", { name: "Add a worker" })).toHaveAttribute("href", "/get-started/");
    expect(screen.getByText(/No jobs waiting for the pool/)).toBeInTheDocument();
    const todo = within(await region("What must I do?"));
    expect(todo.getAllByRole("heading", { level: 3 }).map((h) => h.textContent)).toEqual(["Connect GitHub", "Add a worker"]);
    expect(screen.getByText(/CIPool starts no runners and writes no GitHub routing variables/)).toBeInTheDocument();
  });

  it("asks to check the controller instead of saying nothing is needed after a failed refresh", async () => {
    body = { ...emptyFleet, owners: [owner()], machines: [box()] };
    render(<OverviewPage />);
    expect(within(await region("What must I do?")).getByText(/^Nothing\./)).toBeInTheDocument();
    discover = async () => { status = 500; body = { error: "controller stopped" }; return new Response("{}", { status: 409 }); };
    await userEvent.click(screen.getByRole("button", { name: "Refresh inventory" }));
    const todo = within(await region("What must I do?"));
    expect(await todo.findByRole("link", { name: "Open Settings" })).toHaveAttribute("href", "/settings/#workstation");
    expect(todo.queryByText(/^Nothing\./)).not.toBeInTheDocument();
  });

  it("explains a failed load", async () => {
    status = 500;
    body = { error: "database is locked" };
    render(<OverviewPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the overview: database is locked");
    expect(screen.queryByRole("heading", { level: 2 })).not.toBeInTheDocument();
  });
});

describe("Slot board", () => {
  it("lists a job whose runner is on its way under its own heading", async () => {
    body = { ...emptyFleet, live: true, machines: [box({ slots: 1, runners: [{ name: "r1", repo: "acme/api", state: "starting" }] })], queue: [job()],
      plan: [{ job_id: 1, action: "covered", machine: "box", reason: "a runner for this repo is already starting, stopping, or idle" }] };
    render(<OverviewPage />);
    expect(within(await screen.findByRole("list", { name: "Covered by an existing runner" })).getAllByRole("listitem")).toHaveLength(1);
    expect(screen.queryByRole("list", { name: "Not starting yet" })).not.toBeInTheDocument();
  });

  it("folds a long to-do list but keeps every item with its own link", async () => {
    body = { ...emptyFleet, machines: [box()], owners: [owner({ login: "carol", used: null })],
      alerts: Array.from({ length: 5 }, (_, i) => ({ id: i, ts: T0, kind: "poll-failed", key: `acme/r${i}`, detail: "", resolved_at: null })) };
    render(<OverviewPage />);
    const more = await screen.findByRole("list", { name: "More to do", hidden: true });
    expect(screen.getByText("1 more")).toBeInTheDocument();
    expect(within(more).getByText("Usage unknown for carol")).toBeInTheDocument();
    expect(within(more).getByRole("link", { name: "Open Accounts", hidden: true })).toHaveAttribute("href", "/accounts/");
  });

  it("puts jobs in their slots and the next one in a free slot", async () => {
    body = busyFleet();
    render(<OverviewPage />);
    const cells = within(await screen.findByRole("list", { name: "1 of 2 slots in use on box" })).getAllByRole("listitem");
    expect(cells.map((c) => c.textContent)).toEqual(["lintacme/busy1m running", "Nexttestacme/first"]);
  });

  it("does not promise a next plan when the current one has nothing for these jobs", async () => {
    body = { ...emptyFleet, machines: [box()], queue: [job({ is_fork: 1 })], plan: [] };
    render(<OverviewPage />);
    expect(within(await screen.findByRole("list", { name: "Not starting yet" })).getByText("Event is not eligible for pool dispatch")).toBeInTheDocument();
  });

  it("shows five waiting jobs and links to the rest", async () => {
    body = { ...emptyFleet, plan_checked_at: null, machines: [box()], queue: Array.from({ length: 7 }, (_, i) => job({ id: i + 1 })) };
    render(<OverviewPage />);
    expect(within(await screen.findByRole("list", { name: "Waiting for the next plan" })).getAllByRole("listitem")).toHaveLength(5);
    expect(screen.getByRole("link", { name: "2 more in the queue" })).toHaveAttribute("href", "/queue/");
  });
});

describe("Choosing a layout", () => {
  const boardShown = () => screen.queryByRole("heading", { name: "Slots" }) !== null;
  it("starts with the slot board, switches at once and remembers the choice", async () => {
    render(<><LayoutControl /><OverviewPage /></>);
    await screen.findByRole("heading", { name: "Slots" });
    expect(screen.getByRole("radio", { name: "Slot board" })).toBeChecked();
    await userEvent.click(screen.getByRole("radio", { name: "Briefing" }));
    expect(screen.getByRole("heading", { name: "Who is working?" })).toBeInTheDocument();
    expect(boardShown()).toBe(false);
    expect(localStorage.getItem(LAYOUT_STORAGE_KEY)).toBe("briefing");
  });

  it("follows a choice made in another tab and ignores an unknown value", async () => {
    render(<OverviewPage />);
    await screen.findByRole("heading", { name: "Slots" });
    localStorage.setItem(LAYOUT_STORAGE_KEY, "briefing");
    act(() => void window.dispatchEvent(new StorageEvent("storage", { key: LAYOUT_STORAGE_KEY })));
    expect(boardShown()).toBe(false);
    localStorage.setItem(LAYOUT_STORAGE_KEY, "nonsense");
    act(() => void window.dispatchEvent(new StorageEvent("storage", { key: LAYOUT_STORAGE_KEY })));
    expect(boardShown()).toBe(true);
  });

  it.each([["blocks storage", true], ["cannot save, but still reads an old choice", false]])("still switches when the browser %s", async (_, blocked) => {
    localStorage.setItem(LAYOUT_STORAGE_KEY, "board");
    if (blocked) vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("blocked"); });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("blocked"); });
    render(<><LayoutControl /><OverviewPage /></>);
    await screen.findByRole("heading", { name: "Slots" });
    await userEvent.click(screen.getByRole("radio", { name: "Briefing" }));
    expect(boardShown()).toBe(false);
  });
});

describe("Refresh inventory", () => {
  it("keeps the last state after a failed refresh, but not its plan as current", async () => {
    body = { ...busyFleet(), live: false };
    render(<OverviewPage />);
    await screen.findByRole("list", { name: "Would start now" });
    discover = async () => { status = 500; body = { error: "controller stopped" }; return new Response("{}", { status: 409 }); };
    await userEvent.click(screen.getByRole("button", { name: "Refresh inventory" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not refresh, showing the last state");
    expect(screen.queryByRole("list", { name: "Would start now" })).not.toBeInTheDocument();
    expect(screen.getAllByText("Waiting for a fresh dispatch plan")).toHaveLength(2);
    // Nothing that can have changed since is stated as current, the mode included.
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("The current state is unknown.");
    expect(screen.getByText(/^When last read: CIPool is planning only\./)).toBeInTheDocument();
    expect(screen.getByText("Dry run when last read.")).toBeInTheDocument();
    expect(screen.queryByText(/CIPool starts no runners/)).not.toBeInTheDocument();
  });

  it("shows progress and accepts a discovery that is already running", async () => {
    let release: () => void = () => {};
    const gate = new Promise<void>((resolve) => { release = resolve; });
    discover = async () => { await gate; return new Response(JSON.stringify({ error: "Discovery is already running." }), { status: 409 }); };
    render(<OverviewPage />);
    await screen.findByRole("heading", { name: "Slots" });
    await userEvent.click(screen.getByRole("button", { name: "Refresh inventory" }));
    expect(screen.getByRole("button", { name: "Refreshing…" })).toBeDisabled();
    release();
    expect(await screen.findByRole("button", { name: "Refresh inventory" })).toBeEnabled();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("explains a failed refresh", async () => {
    discover = async () => new Response(JSON.stringify({ error: "GitHub is down" }), { status: 500 });
    render(<OverviewPage />);
    await screen.findByRole("heading", { name: "Slots" });
    await userEvent.click(screen.getByRole("button", { name: "Refresh inventory" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not refresh inventory: GitHub is down");
  });
});
