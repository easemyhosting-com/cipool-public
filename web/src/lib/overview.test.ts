import { readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import state from "@/test/fixtures/state.json";
import { job, machine, owner } from "@/test/factories";
import { FleetStateSchema } from "./types";
import { age, alertLink, ALERT_TITLES, headroom, minutesRow, openAlerts, poolTotals, queuedPoolJobs, waitReason, workerStatus } from "./overview";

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

describe("alerts", () => {
  const alert = (kind: string, key: string | null) => ({ id: 1, ts: 0, kind, key, detail: "", resolved_at: null });
  it("links an alert to the page that can act on it", () => {
    const fleet = [machine({ name: "box" }), machine({ name: "gone", in_inventory: false })];
    expect(alertLink(alert("worker-offline", "box"), fleet)?.href).toBe("/workers/#worker-box");
    expect(alertLink(alert("machine-down", "box"), fleet)?.href).toBe("/workers/#worker-box");
    expect(alertLink(alert("machine-down", "gone"), fleet)).toBeNull();
    expect(alertLink(alert("runner-update-waiting", "controller"), fleet)?.href).toBe("/settings/#mode");
    expect(alertLink(alert("worker-offline", "pc"), [machine({ name: "pc", kind: "outbound" })])?.label).toBe("Open pc");
    expect(alertLink(alert("worker-silent", "box"), fleet)).toEqual({ href: "/workers/#worker-box", label: "Open box" });
    expect(alertLink(alert("live-refused", "controller"), fleet)?.href).toBe("/settings/#mode");
    expect(alertLink(alert("usage-unreadable", "acme"), fleet)?.href).toBe("/accounts/");
    expect(alertLink(alert("poll-failed", "acme/api"), fleet)).toBeNull();
    // Confirm hosted, which ends both recoveries, is on Repositories.
    for (const kind of ["hosted-recovery", "routing-write-ambiguous"]) expect(alertLink(alert(kind, "acme/api"), fleet)?.href).toBe("/repositories/");
    expect(alertLink(alert("size-reverted", "acme/api CI / test"), fleet)?.href).toBe("/recommendations/#measured-use");
    // The key of this one is a controller loop.
    expect(alertLink(alert("service-error", "box"), fleet)).toBeNull();
    // These name an account, which may share its name with a worker.
    expect(alertLink(alert("ledger-sync-slow", "box"), fleet)?.href).toBe("/accounts/");
    expect(alertLink(alert("fleet-offline", "box"), fleet)?.href).toBe("/workers/");
  });
  it("names every alert the controller raises", () => {
    const dir = resolve(process.cwd(), "../cipool");
    const kinds = new Set<string>();
    for (const file of readdirSync(dir).filter((name) => name.endsWith(".py"))) {
      const source = readFileSync(resolve(dir, file), "utf8");
      const calls = [...source.matchAll(/raise_alert\(\s*(?:"([a-z-]+)"|([A-Z_]+))/g)];
      // A call this pattern cannot read must fail here, not pass unseen.
      expect(calls.length, file).toBe(source.match(/(?<!def )raise_alert\(/g)?.length ?? 0);
      for (const [, kind, constant] of calls) {
        kinds.add(kind ?? source.match(new RegExp(`^${constant} = "([a-z-]+)"`, "m"))?.[1] ?? `unknown constant ${constant}`);
      }
    }
    expect(kinds.size).toBeGreaterThan(20);
    expect([...kinds].filter((kind) => !(kind in ALERT_TITLES))).toEqual([]);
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
  it("lists only unresolved alerts", () => {
    expect(openAlerts(fleet).every((a) => a.resolved_at === null)).toBe(true);
  });
});

describe("edge wording", () => {
  it("drops the machine suffix when a spawn row has no machine", () => {
    expect(waitReason(job(), [{ job_id: 1, action: "spawn", reason: "" }])).toBe("Would start a runner");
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
