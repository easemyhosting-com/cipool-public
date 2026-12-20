import { describe, expect, it } from "vitest";
import state from "@/test/fixtures/state.json";
import { job, machine, owner } from "@/test/factories";
import { FleetStateSchema } from "./types";
import { age, headroom, minutesRow, openAlerts, poolTotals, queuedPoolJobs, summary, waitReason, workerStatus } from "./overview";

describe("minutesRow", () => {
  it("maps routing targets", () => {
    expect(minutesRow(owner({ last_target: "fleet" })).target).toBe("pool");
    expect(minutesRow(owner({ last_target: "hosted" })).target).toBe("hosted");
    expect(minutesRow(owner()).target).toBe("unknown");
  });
  it("clamps usage to the bar", () => {
    expect(minutesRow(owner({ used: 500 })).fraction).toBe(0.25);
    expect(minutesRow(owner({ used: 9000 })).fraction).toBe(1);
    expect(minutesRow(owner({ used: null })).fraction).toBeNull();
    expect(minutesRow(owner({ allowance_minutes: 0 })).fraction).toBeNull();
  });
});

describe("usage source and pool savings", () => {
  it("carries the usage source for the Estimated badge", () => {
    expect(minutesRow(owner({ usage_source: "estimated" })).source).toBe("estimated");
    expect(minutesRow(owner({ usage_source: null })).source).toBeNull();
  });
  it("totals pool minutes and avoided cost across accounts", () => {
    const fleet = FleetStateSchema.parse(state);
    fleet.owners = [owner({ pool_minutes: 120, pool_saved_usd: 0.72 }), owner({ login: "b", pool_minutes: 30, pool_saved_usd: 0.18 })];
    expect(poolTotals(fleet)).toEqual({ minutes: 150, usd: 0.9 });
  });
});

describe("workerStatus", () => {
  it("prefers disabled, then backoff, then online", () => {
    expect(workerStatus(machine({ enabled: 0 }), 10)).toBe("disabled");
    expect(workerStatus(machine({ backoff_until: 20 }), 10)).toBe("backoff");
    expect(workerStatus(machine({ backoff_until: 5 }), 10)).toBe("online");
    expect(workerStatus(machine({ online: 0 }), 10)).toBe("offline");
  });
});

describe("headroom", () => {
  it("shows free CPU and memory from a fresh reading", () => {
    expect(headroom(machine(), 1010, 45)).toBe("CPU 5.5 free · 6 GiB free");
  });
  it("flags stale or missing readings", () => {
    expect(headroom(machine(), 2000, 45)).toBe("No fresh reading");
    expect(headroom(machine({ capacity_checked_at: null }), 1000, 45)).toBe("No fresh reading");
    expect(headroom(machine({ cpu_cores: null, ram_available_mib: null }), 1000, 45)).toBe("No fresh reading");
  });
  it("never reports negative free CPU", () => {
    expect(headroom(machine({ cpu_load: 12 }), 1000, 45)).toContain("CPU 0.0 free");
    expect(headroom(machine({ kind: "kubernetes" }), 1000, 45)).toBe("Not measured · the cluster schedules pods");
  });
});

describe("waitReason", () => {
  const plan = [{ job_id: 1, action: "spawn", machine: "box", reason: "compatible capacity" }];
  it("matches the classic dashboard's precedence", () => {
    expect(waitReason(job({ is_fork: 1 }), plan)).toBe("Event is not eligible for pool dispatch");
    expect(waitReason(job({ can_prioritize: false }), plan)).toBe("Repository or job eligibility is not confirmed");
    expect(waitReason(job(), plan)).toBe("Would start a runner on box");
    expect(waitReason(job(), [{ job_id: 1, action: "wait", reason: "No free slot on a compatible machine" }]))
      .toBe("No free slot on a compatible worker");
    expect(waitReason(job(), [])).toBe("Waiting for a fresh dispatch plan");
  });
});

describe("age", () => {
  it.each([[5, "5s"], [125, "2m"], [7300, "2h"], [200000, "2d"], [-4, "0s"]])("%ds → %s", (s, out) => {
    expect(age(s)).toBe(out);
  });
});

describe("fleet summaries from a real snapshot", () => {
  const fleet = FleetStateSchema.parse(state);
  it("counts only queued pool jobs", () => {
    expect(queuedPoolJobs(fleet).every((j) => j.status === "queued" && j.pool)).toBe(true);
  });
  it("summarizes queue, slots and mode", () => {
    expect(summary(fleet)).toMatch(/^\d+ jobs? queued · \d+ of \d+ slots busy · routing in dry run$/);
  });
  it("lists only unresolved alerts", () => {
    expect(openAlerts(fleet).every((a) => a.resolved_at === null)).toBe(true);
  });
});

describe("edge wording", () => {
  it("drops the machine suffix when a spawn row has no machine", () => {
    expect(waitReason(job(), [{ job_id: 1, action: "spawn", reason: "" }])).toBe("Would start a runner");
  });
  it("uses the singular for one job and names live routing", () => {
    const fleet = FleetStateSchema.parse(state);
    fleet.live = true;
    fleet.queue = [job()];
    fleet.machines = [machine({ slots: 4, busy: 2 }), machine({ name: "off", enabled: 0, slots: 8, busy: 3 })];
    expect(summary(fleet)).toBe("1 job queued · 2 of 4 slots busy · live");
  });
  it("uses the fleet estimate before account rounding, including zero", () => {
    const fleet = FleetStateSchema.parse({ ...state, pool_saved_usd: 0.01 });
    fleet.owners = [owner({ pool_minutes: 1, pool_saved_usd: 0.01 }), owner({ login: "b", pool_minutes: 1, pool_saved_usd: 0.01 })];
    expect(poolTotals(fleet)).toEqual({ minutes: 2, usd: 0.01 });
    fleet.pool_saved_usd = 0;
    expect(poolTotals(fleet).usd).toBe(0);
  });
  it("rounds the avoided cost to cents", () => {
    const fleet = FleetStateSchema.parse(state);
    fleet.owners = [owner({ pool_minutes: 1, pool_saved_usd: 0.004 }), owner({ pool_minutes: 2, pool_saved_usd: 0.003 })];
    expect(poolTotals(fleet)).toEqual({ minutes: 3, usd: 0.01 });
  });
});
