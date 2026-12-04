// The controller sends SQLite rows: 0/1 flags, nulls and loose strings. These schemas normalise them once.
import { describe, expect, it } from "vitest";
import { AlertSchema, CheckMachineSchema, FleetStateSchema, JobSchema, MachineSchema, OwnerSchema } from "./types";

const ownerRow = {
  login: "acme", enabled: true, allowance_minutes: 2000, reserve_minutes: 200, token_ok: false, last_target: null,
  used: null, remaining: null, usage_mode: null, usage_source: "", estimate_used: null, coverage: null, hosted_usd: null,
  pool_minutes: null, pool_saved_usd: null,
};

describe("OwnerSchema", () => {
  it("turns flags into numbers and nulls into safe defaults", () => {
    const owner = OwnerSchema.parse(ownerRow);
    expect(owner).toMatchObject({ enabled: 1, token_ok: 0, last_target: "", usage_mode: "auto", usage_source: null, pool_minutes: 0, pool_saved_usd: 0 });
  });

  it("keeps known usage modes and sources and rejects unknown ones", () => {
    expect(OwnerSchema.parse({ ...ownerRow, usage_mode: "estimate", usage_source: "estimated" })).toMatchObject({ usage_mode: "estimate", usage_source: "estimated" });
    expect(OwnerSchema.parse({ ...ownerRow, usage_mode: "something", usage_source: "exact", last_target: "fleet", pool_minutes: 30, pool_saved_usd: 0.18 }))
      .toMatchObject({ usage_mode: "auto", usage_source: "exact", last_target: "fleet", pool_minutes: 30, pool_saved_usd: 0.18 });
    expect(OwnerSchema.parse({ ...ownerRow, usage_source: "guess" }).usage_source).toBeNull();
  });

  it("rejects a row missing a required field", () => {
    const { login: _login, ...rest } = ownerRow;
    expect(OwnerSchema.safeParse(rest).success).toBe(false);
  });
});

describe("MachineSchema", () => {
  const row = {
    name: "box", class: "always_on", enabled: 0, slots: 2, online: true, busy: 0, waiting: 0, backoff_until: null,
    cpu_cores: null, cpu_load: null, ram_available_mib: null, capacity_checked_at: null,
  };
  it("defaults a missing backoff to zero and normalises flags", () => {
    expect(MachineSchema.parse(row)).toMatchObject({ enabled: 0, online: 1, backoff_until: 0 });
    expect(MachineSchema.parse({ ...row, backoff_until: 12 }).backoff_until).toBe(12);
  });
  it("rejects an unknown worker class and fractional slots", () => {
    expect(MachineSchema.safeParse({ ...row, class: "spot" }).success).toBe(false);
    expect(MachineSchema.safeParse({ ...row, slots: 1.5 }).success).toBe(false);
  });
});

describe("JobSchema and AlertSchema", () => {
  it("fills missing job names and alert details with empty strings", () => {
    const job = JobSchema.parse({ id: 1, repo: "acme/api", job_name: null, workflow: null, status: "queued", created_at: 0, is_fork: false,
      priority: null, prioritized: true, pool: true, can_prioritize: false });
    expect(job).toMatchObject({ job_name: "", workflow: "", is_fork: 0, prioritized: 1 });
    expect(AlertSchema.parse({ id: 1, ts: 0, kind: "stuck-job", key: null, detail: null, resolved_at: null }).detail).toBe("");
    expect(AlertSchema.parse({ id: 1, ts: 0, kind: "stuck-job", key: "k", detail: "late", resolved_at: 5 }).detail).toBe("late");
  });
});

describe("operations fields", () => {
  it("reads a connection check as the controller sends it ({status, checked_at}) or as a bare status", () => {
    expect(CheckMachineSchema.parse({ connection: { status: "ready", checked_at: 1 } })).toEqual({ connection: "ready", container_runtime: "" });
    expect(CheckMachineSchema.parse({ connection: "docker_access" })).toEqual({ connection: "docker_access", container_runtime: "" });
    expect(CheckMachineSchema.parse({ connection: { status: "ready", container_runtime: "podman" } }))
      .toEqual({ connection: "ready", container_runtime: "podman" });
    expect(CheckMachineSchema.safeParse({ connection: { status: "mystery" } }).success).toBe(false);
  });

  it("fills worker, repository and account fields older controllers omit", () => {
    const parsed = FleetStateSchema.parse({ now: 1, live: false, owners: [{ ...ownerRow, account_type: "organization" }], machines: [], queue: [], plan: [], alerts: [], freshness_s: 45 });
    expect(parsed).toMatchObject({ repos: [], live_blocker: "", plan_checked_at: null, fleet_labels: [] });
    expect(parsed.owners[0]?.account_type).toBe("organization");
    expect(OwnerSchema.parse(ownerRow).account_type).toBe("user");
    const machine = MachineSchema.parse({
      name: "box", class: "always_on", enabled: 1, slots: 2, online: 1, busy: 0, waiting: 0, backoff_until: null,
      cpu_cores: null, cpu_load: null, ram_available_mib: null, capacity_checked_at: null, ssh_user: null,
      connection: { status: "ready", checked_at: 1 }, heartbeat: { ts: 1, ok: 1, detail: null },
    });
    expect(machine).toMatchObject({ kind: "ssh", ssh_user: "", docker_mode: "", in_inventory: true, connection: "ready", runners: [], stuck_runners: [] });
  });
});
