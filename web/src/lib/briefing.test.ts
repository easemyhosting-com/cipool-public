import { describe, expect, it } from "vitest";
import state from "@/test/fixtures/state.json";
import { job, machine, owner } from "@/test/factories";
import { byReason, needsLook, shownWorkers, slotCells, todos, verdict, takesJobs, waitingJobs, workerCondition } from "./briefing";
import { FleetStateSchema, type FleetState } from "./types";

const base = FleetStateSchema.parse(state);
const fleet = (over: Partial<FleetState> = {}): FleetState => ({
  ...base, now: 1010, live: true, freshness_s: 45, owners: [owner()], machines: [machine()], queue: [], plan: [], plan_checked_at: 1000,
  alerts: [], placement_enabled: true, outbound: { enabled: false, requests: [], workers: {} }, ...over,
});
const runner = (name: string, over = {}) => ({ name, repo: "acme/api", state: "busy", wait_reason: "", ...over });
const alert = (kind: string, key: string | null) => ({ id: 1, ts: 1000, kind, key, detail: "why", resolved_at: null });

describe("verdict", () => {
  it.each<[string, Partial<FleetState>]>([
    ["CIPool is not set up yet.", { owners: [], machines: [] }],
    ["No worker can run jobs.", { machines: [machine({ enabled: 0 })] }],
    ["CIPool is planning only.", { live: false }],
    ["No worker is available.", { machines: [machine({ online: 0 })] }],
    ["CIPool is working without b.", { machines: [machine(), machine({ name: "b", online: 0 })] }],
    ["CIPool is working without 2 workers.", { machines: [machine(), machine({ name: "b", online: 0 }), machine({ name: "c", backoff_until: 2000 })] }],
    ["CIPool is working.", { machines: [machine(), machine({ name: "laptop", online: 0, class: "opportunistic" })] }],
    ["CIPool is working.", {}],
  ])("%s", (title, over) => expect(verdict(fleet(over)).title).toBe(title));

  it("counts slots by runner and waiting jobs", () => {
    const s = fleet({ machines: [machine({ slots: 2, runners: [runner("r1")] }), machine({ name: "off", enabled: 0, slots: 8 })], queue: [job()] });
    expect(verdict(s).detail).toBe("1 of 2 enabled slots in use. 1 job waiting.");
  });
});

describe("todos", () => {
  it("is empty when nothing needs the operator", () => expect(todos(fleet())).toEqual([]));
  it("starts a new installation with its first two steps", () =>
    expect(todos(fleet({ owners: [], machines: [] })).map((t) => t.title)).toEqual(["Connect GitHub", "Add a worker"]));

  it("lists requests, alerts, an untagged or offline worker and unknown usage", () => {
    const s = fleet({
      alerts: [alert("poll-failed", "acme/api")],
      machines: [machine({ name: "peer", tagged: false }), machine({ name: "gone", online: 0, last_seen: 900 }), machine({ name: "laptop", online: 0, class: "opportunistic" })],
      owners: [owner({ login: "carol", used: null })],
      outbound: { enabled: true, workers: {}, requests: [{ ...({} as FleetState["outbound"]["requests"][number]), id: "q", name: "studio" }] },
    });
    expect(todos(s).map((t) => t.title)).toEqual([
      "GitHub polling failed", "studio asks to connect", "peer is enabled without a worker tag", "gone is offline", "Usage unknown for carol",
    ]);
    expect(todos(s)[3]).toMatchObject({ age: 110, link: { href: "/workers/#worker-gone" } });
  });

  it("asks for a worker when every one is disabled, as the title does", () => {
    const s = fleet({ machines: [machine({ enabled: 0 })] });
    expect(verdict(s).title).toBe("No worker can run jobs.");
    expect(todos(s).map((t) => t.title)).toEqual(["Enable a worker"]);
  });

  it("does not call a worker unavailable for a stuck runner, since its free slots still take jobs", () => {
    const m = machine({ slots: 2, runners: [runner("r")], stuck_runners: [{ name: "r", machine: "box", repo: "acme/api", state: "busy", reason: "busy too long", auto_unblock: "off" }] });
    const s = fleet({ machines: [m] });
    expect(verdict(s).title).toBe("CIPool is working.");
    expect(todos(s).map((t) => t.title)).toEqual(["A runner on box is stuck"]);
    expect(slotCells(m, s).map((c) => c.note)).toEqual(["Running", "Free slot"]);
    expect(todos({ ...s, alerts: [alert("stuck-runner", "r")] }).map((t) => t.id)).toEqual(["alert-1"]);
  });

  it("says so when enabled workers exist but none can take a job, and leaves a draining one alone", () => {
    const s = fleet({ machines: [machine({ slots: 0 }), machine({ name: "laptop", online: 0, class: "opportunistic" }), machine({ name: "d", enabled: 0, runners: [runner("r")] })] });
    expect(verdict(s).title).toBe("No worker is available.");
    expect(todos(s).map((t) => t.title)).toEqual(["No enabled worker can take a job"]);
  });

  it("lists running jobs whose runner no worker holds", () => {
    const s = fleet({ machines: [machine({ runners: [runner("r1")] })], queue: [
      job({ id: 1, status: "in_progress", runner_name: "r1" }), job({ id: 2, status: "in_progress", runner_name: "lost", job_name: "build" }),
    ] });
    expect(todos(s)).toEqual([expect.objectContaining({ title: "1 job on an untracked runner", detail: "No worker lists the runner of build (acme/api).", link: { href: "/queue/", label: "Open queue" } })]);
  });

  it("keeps a worker's item when an alert names an account of the same name", () => {
    const s = fleet({ alerts: [alert("usage-unreadable", "carol")], machines: [machine({ name: "carol", online: 0 })], owners: [owner({ login: "carol", used: null })] });
    expect(todos(s).map((t) => t.id)).toEqual(["alert-1", "offline-carol"]);
  });

  it("does not repeat what an open alert already says", () => {
    const s = fleet({
      alerts: [alert("worker-offline", "gone"), { ...alert("usage-unreadable", "carol"), id: 2 }],
      machines: [machine({ name: "gone", online: 0 })], owners: [owner({ login: "carol", used: null })],
    });
    expect(todos(s).map((t) => t.id)).toEqual(["alert-1", "alert-2"]);
  });
});

describe("workers", () => {
  it("puts workers that need a look first and leaves out idle disabled ones", () => {
    const s = fleet({ machines: [
      machine({ name: "a" }), machine({ name: "off", enabled: 0 }), machine({ name: "laptop", online: 0, class: "opportunistic" }),
      machine({ name: "bad", backoff_until: 2000 }), machine({ name: "draining", enabled: 0, runners: [runner("r")] }),
    ] });
    expect(shownWorkers(s).map((m) => m.name)).toEqual(["bad", "a", "laptop", "draining"]);
  });
  const stuck = { name: "r", machine: "box", repo: "acme/api", state: "busy", reason: "busy too long", auto_unblock: "off" };
  it.each<[string, boolean, Parameters<typeof machine>[0]]>([
    ["Away", false, { online: 0, class: "opportunistic" }],
    ["Away", false, { online: 0, kind: "outbound", class: "opportunistic" }],
    ["Not connected", true, { online: 0, kind: "outbound" }],
    ["Backing off", true, { backoff_until: 2000 }],
    ["Health not confirmed", true, { probe_checked_at: 1 }],
    ["Away with a runner", true, { online: 0, class: "opportunistic", runners: [runner("r")] }],
    ["Away with a runner", true, { online: 0, kind: "outbound", class: "opportunistic", runners: [runner("r")] }],
    ["Runner needs attention", true, { stuck_runners: [stuck] }],
    ["No worker tag", true, { tagged: false }],
    ["Offline", true, { online: 0 }],
    ["Away", false, { online: 0, class: "opportunistic", tagged: false }],
    ["Away with a runner", true, { online: 0, class: "opportunistic", tagged: false, runners: [runner("r")] }],
    ["Removed from inventory", false, { online: 0, in_inventory: false }],
    ["Runner needs attention", true, { online: 0, stuck_runners: [stuck] }],
    ["Ready", false, {}],
  ])("%s (needs a look: %s)", (label, look, over) => {
    const m = machine(over);
    const s = fleet({ machines: [machine({ name: "other" }), m] });
    expect(workerCondition(m, s).label).toBe(label);
    expect(needsLook(m, s)).toBe(look);
    // The title sentence and the to-do list agree with the status.
    expect(verdict(s).title).toBe(look && !takesJobs(m, s) ? "CIPool is working without box." : "CIPool is working.");
    expect(todos(s)).toHaveLength(look ? 1 : 0);
  });
});

describe("waiting jobs", () => {
  const plan = [
    { job_id: 1, action: "wait", reason: "No free slot on a compatible machine" },
    { job_id: 2, action: "spawn", machine: "box", reason: "" },
    { job_id: 3, action: "wait", reason: "No free slot on a compatible machine" },
  ];
  const queue = [job({ id: 1 }), job({ id: 2 }), job({ id: 3 })];
  it("keeps each job's place when it groups them by reason", () => {
    const groups = byReason(waitingJobs(fleet({ queue, plan })));
    expect(groups.map((g) => [g.reason, g.jobs.map((w) => w.place)])).toEqual([
      ["No free slot on a compatible worker", [1, 3]], ["Would start a runner", [2]],
    ]);
  });
  it.each([["gone offline", [machine({ online: 0 })]], ["been removed", []]])("drops a planned start on a worker that has %s since", (_, machines) => {
    const s = fleet({ queue, plan, machines });
    expect(waitingJobs(s).map((w) => [w.reason, w.starts])[1]).toEqual(["Waiting for a fresh dispatch plan", "no"]);
  });
  it("does not use a stale plan", () => {
    expect(waitingJobs(fleet({ queue, plan, plan_checked_at: 900 })).map((w) => w.reason)).toEqual(Array(3).fill("Waiting for a fresh dispatch plan"));
  });
});

describe("after a live launch", () => {
  // The controller's own answer right after it started a runner: the job is still queued on GitHub.
  const launched = { job_id: 1, action: "spawn", machine: "box", reason: "compatible capacity", launched: true };
  const s = fleet({ machines: [machine({ slots: 2, runners: [runner("r1", { state: "starting" })] })], queue: [job({ id: 1 }), job({ id: 2 })],
    plan: [launched, { job_id: 2, action: "spawn", machine: "box", reason: "compatible capacity" }] });
  it("shows the job once, in the slot of its starting runner", () => {
    expect(slotCells(s.machines[0]!, s).map((c) => [c.kind, c.note])).toEqual([["runner", "Starting"], ["next", "Next"]]);
  });
  it("keeps the started job while its worker drains, but plans nothing more there", () => {
    const draining = { ...s, machines: s.machines.map((m) => ({ ...m, enabled: 0 as const })) };
    expect(waitingJobs(draining).map((w) => w.starts)).toEqual(["covered", "no"]);
    expect(waitingJobs({ ...draining, machines: draining.machines.map((m) => ({ ...m, online: 0 as const })) })[0]!.reason).toBe("Its runner is on box, which cannot be reached");
  });
  it("does not say there is room for it", () => {
    expect(waitingJobs(s).map((w) => [w.reason, w.starts])).toEqual([["A runner is starting on box", "covered"], ["Would start a runner on box", "room"]]);
    expect(byReason(waitingJobs(s)).map((g) => g.reason)).toEqual(["Covered by an existing runner", "Would start a runner"]);
  });
});

describe("in the cycles after a launch", () => {
  it("keeps the job under its runner, never under cannot start", () => {
    const s = fleet({ machines: [machine({ slots: 1, runners: [runner("r1", { state: "starting" })] })], queue: [job({ id: 1 })],
      plan: [{ job_id: 1, action: "covered", machine: "box", reason: "a runner for this repo is already starting, stopping, or idle" }] });
    expect(waitingJobs(s)[0]!.starts).toBe("covered");
    expect(byReason(waitingJobs(s)).map((g) => g.reason)).toEqual(["Covered by an existing runner"]);
    expect(slotCells(s.machines[0]!, s).map((c) => c.note)).toEqual(["Starting"]);
    // The controller keeps a job covered while a lost launch is unresolved, for minutes: say where the runner is.
    const gone = { ...s, machines: s.machines.map((m) => ({ ...m, online: 0 as const, runners: [runner("r1", { state: "stopping" })] })) };
    // The runner exists even if the job stopped being eligible since.
    expect(waitingJobs({ ...s, queue: [job({ id: 1, can_prioritize: false })] })[0]).toMatchObject({
      starts: "covered", reason: "a runner for this repo is already starting, stopping, or idle" });
    const removed = { ...s, machines: s.machines.map((m) => ({ ...m, in_inventory: false })) };
    for (const state of [gone, removed])
      expect(waitingJobs(state)[0]).toMatchObject({ starts: "covered", reason: "Its runner is on box, which cannot be reached" });
    expect(slotCells(gone.machines[0]!, gone).map((c) => c.note)).toEqual(["Outcome unknown"]);
  });
});

describe("slotCells", () => {
  const notes = (m: ReturnType<typeof machine>, over: Partial<FleetState> = {}) => slotCells(m, fleet({ machines: [m], ...over })).map((c) => [c.kind, c.note]);
  it("shows runners, then the job planned there, then free slots", () => {
    const m = machine({ slots: 4, runners: [runner("r1"), runner("r2", { state: "starting" })] });
    const queue = [job({ id: 5, status: "in_progress", runner_name: "r1", started_at: 890, job_name: "lint" }), job({ id: 6, job_name: "build" })];
    const plan = [{ job_id: 6, action: "spawn", machine: "box", reason: "" }];
    expect(notes(m, { queue, plan })).toEqual([["runner", "2m running"], ["runner", "Starting"], ["next", "Next"], ["free", "Free slot"]]);
    expect(notes(m, { queue, plan, live: false })[2]).toEqual(["next", "Would start"]);
    expect(slotCells(m, fleet({ machines: [m], queue }))[0]).toMatchObject({ title: "lint", repo: "acme/api" });
  });
  it("does not plan a job that lost its eligibility after the plan was made", () => {
    const plan = [{ job_id: 6, action: "spawn", machine: "box", reason: "" }];
    for (const change of [{ can_prioritize: false }, { is_fork: 1 as const }]) {
      const over = { queue: [job({ id: 6, ...change })], plan };
      expect(notes(machine({ slots: 1 }), over)).toEqual([["free", "Free slot"]]);
      expect(waitingJobs(fleet(over))[0]!.starts).toBe("no");
    }
  });
  it("does not claim to know the outcome on an offline worker, or offer its slots", () => {
    expect(notes(machine({ slots: 2, online: 0, runners: [runner("r1")] }))).toEqual([["runner", "Outcome unknown"], ["free", "Unavailable"]]);
  });
  it("does not claim to know a runner on a worker that left the inventory", () => {
    expect(notes(machine({ slots: 1, in_inventory: false, runners: [runner("r1")] }))).toEqual([["runner", "Outcome unknown"]]);
  });
  it("says when a free slot has no room", () => {
    const fit = { cpu_free: 1, memory_free_mib: 1, cpu_needed: 1, memory_needed_mib: 3072, reserve_cpus: 0, reserve_memory_mib: 0, memory_held_mib: 0, fits: false };
    expect(notes(machine({ slots: 1, fit }))).toEqual([["free", "Free slot, but not enough CPU or memory"]]);
  });
  it("counts many free slots in one box and shows more runners than slots", () => {
    expect(notes(machine({ slots: 32 }))).toEqual([["free", "32 × Free slot"]]);
    expect(notes(machine({ slots: 1, enabled: 0, runners: [runner("r1"), runner("r2", { state: "stopping" })] }))).toEqual([["runner", "Running"], ["runner", "Stopping"]]);
  });
});
