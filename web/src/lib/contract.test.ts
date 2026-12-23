// Contract tests: fixtures are real responses captured from the controller (tests/preview_dashboard.py fleet,
// simulated GitHub and machines). If the Python payload changes shape, these fail.
import { describe, expect, it } from "vitest";
import integrations from "@/test/fixtures/integrations.json";
import onboarding from "@/test/fixtures/onboarding.json";
import state from "@/test/fixtures/state.json";
import { FleetStateSchema, IntegrationsSchema, OnboardingSchema } from "./types";

describe("controller payload contract", () => {
  it("parses /api/v1/integrations", () => {
    const parsed = IntegrationsSchema.parse(integrations);
    expect(parsed.integrations.map((c) => c.id)).toContain("github_app");
    expect(new Set(parsed.integrations.map((c) => c.group))).toEqual(new Set(["github", "compute", "observability", "optional"]));
  });

  it("parses /api/v1/onboarding with six ordered steps", () => {
    const parsed = OnboardingSchema.parse(onboarding);
    expect(parsed.total).toBe(6);
    expect(parsed.steps.map((s) => s.id)).toEqual([
      "connect_github", "authorize_billing", "choose_repositories", "add_worker", "review_routing", "go_live",
    ]);
  });

  it("accepts state without controller figures and normalizes partial ones", () => {
    const { controller: _controller, ...older } = state as Record<string, unknown>;
    expect(FleetStateSchema.parse(older).controller).toBeNull();
    expect(FleetStateSchema.parse({ ...state, controller: null }).controller).toBeNull();
    const parsed = FleetStateSchema.parse({ ...state, controller: { rss_mib: 80, loops: { tick: { cycles: 3, p95_s: 0.4 } } } });
    expect(parsed.controller).toMatchObject({ rss_mib: 80, peak_rss_mib: null, loops: { tick: { cycles: 3, p95_s: 0.4, max_s: null } } });
  });

  it("parses /api/v1/state and normalizes SQLite flags to numbers", () => {
    const parsed = FleetStateSchema.parse(state);
    expect(parsed.machines.length).toBeGreaterThan(0);
    for (const m of parsed.machines) expect(typeof m.enabled).toBe("number");
  });

  it("accepts accounts from controllers that predate the usage ledger", () => {
    const older = structuredClone(integrations) as { github: { accounts: Record<string, unknown>[] } };
    expect(older.github.accounts.length).toBeGreaterThan(0);
    for (const account of older.github.accounts) {
      for (const field of ["usage_mode", "usage_source", "pool_minutes", "pool_saved_usd"]) delete account[field];
    }
    const parsed = IntegrationsSchema.parse(older);
    for (const account of parsed.github.accounts) {
      expect(account).toMatchObject({ usage_mode: "auto", usage_source: null, pool_minutes: 0, pool_saved_usd: 0 });
    }
  });

  it("treats a state without the outbound block as outbound workers being off", () => {
    const { outbound: _outbound, ...older } = state as Record<string, unknown>;
    expect(FleetStateSchema.parse(older).outbound).toEqual({ enabled: false, requests: [], workers: {} });
  });

  it("parses waiting outbound requests and session times from the state", () => {
    const parsed = FleetStateSchema.parse({
      ...state,
      outbound: {
        enabled: true,
        requests: [{ id: "req-1", name: "office-mac", first: true, arch: "arm64", repos: ["acme/web"], words: "amber river quiet harbor", expires_in: 540 }],
        workers: { laptop: 25200 },
      },
    });
    expect(parsed.outbound.requests[0]).toMatchObject({ id: "req-1", first: true, words: "amber river quiet harbor" });
    expect(parsed.outbound.workers).toEqual({ laptop: 25200 });
  });

  it("rejects payloads with unknown statuses", () => {
    const broken = structuredClone(integrations);
    broken.integrations[0].status = "mystery";
    expect(IntegrationsSchema.safeParse(broken).success).toBe(false);
  });
});
