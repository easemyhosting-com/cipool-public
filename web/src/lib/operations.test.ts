import { describe, expect, it } from "vitest";
import state from "@/test/fixtures/state.json";
import { job, machine, repo } from "@/test/factories";
import {
  allowList, asSentence, backendLabel, dockerModeLabel, githubUrl, healthNotes, hostedJobs, machineState, matchesJob, modeSuffix, workerBackend,
  platformLabel, pullRequestUrl, repoBlocker, route, runnerHosts, runningPoolJobs,
} from "./operations";
import { FleetStateSchema } from "./types";

const clock = { now: 1000, freshness_s: 45 };

describe("machineState", () => {
  it.each([
    [{ enabled: 0, runners: [{ name: "r", repo: "a/b", state: "busy", wait_reason: "" }] }, "Draining", "warn"],
    [{ in_inventory: false }, "Removed from inventory", "neutral"],
    [{ enabled: 0 }, "Paused", "neutral"],
    [{ online: 0 }, "Offline", "warn"],
    [{ backoff_until: 2000 }, "Backing off", "warn"],
    [{ slots: 0 }, "Zero slots", "neutral"],
    [{ probe_checked_at: null }, "Health not confirmed", "warn"],
    [{ capacity_checked_at: 100 }, "Capacity not confirmed", "warn"],
    [{ runners: [{ name: "r", repo: "a/b", state: "busy", wait_reason: "" }] }, "In use", "ok"],
    [{}, "Ready", "ok"],
  ])("%o is %s", (over, label, tone) => {
    expect(machineState(machine(over), clock)).toEqual({ label, tone });
  });

  it("does not wait for a capacity reading from a Kubernetes worker", () => {
    const k8s = machine({ kind: "kubernetes", capacity_checked_at: null, backend: { type: "kubernetes", namespace: "ns", measures_headroom: false } });
    expect(machineState(k8s, clock).label).toBe("Ready");
  });

  it("ignores stale capacity when placement is off", () => {
    expect(machineState(machine({ capacity_checked_at: null }), clock, false).label).toBe("Ready");
  });
});

describe("worker labels", () => {
  it("describes backends, Docker modes and platforms", () => {
    expect(backendLabel("local")).toBe("Docker on this host");
    expect(backendLabel("manual")).toBe("Docker over SSH · registered");
    expect(backendLabel("future")).toBe("Docker over SSH · future");
    expect(workerBackend(machine({ kind: "kubernetes", backend: { type: "kubernetes", namespace: "ci-runners", measures_headroom: false } })))
      .toBe("Kubernetes · namespace ci-runners");
    expect(workerBackend(machine({ kind: "kubernetes" }))).toBe("Kubernetes");
    expect(workerBackend(machine({ kind: "local", backend: { type: "docker_local", namespace: null, measures_headroom: true } })))
      .toBe("Docker on this host");
    expect(dockerModeLabel("rootless")).toBe("Rootless Docker");
    expect(dockerModeLabel("rootful")).toBe("Rootful Docker");
    expect(dockerModeLabel("")).toBe("Docker mode unknown");
    expect(platformLabel({ os: "macos", arch: "arm64" })).toBe("macOS · arm64");
    expect(platformLabel({ os: "linux", arch: "" })).toBe("Linux");
    expect(platformLabel({ os: "freebsd", arch: "x64" })).toBe("freebsd · x64");
    expect(platformLabel({ os: "", arch: "" })).toBe("OS unknown");
    expect(allowList(" acme, acme/api ,,")).toEqual(["acme", "acme/api"]);
    expect(allowList("")).toEqual([]);
  });

  it("summarises health problems", () => {
    expect(healthNotes(machine(), 1000)).toEqual([]);
    expect(healthNotes(machine({ silent: true, failed_probes_1h: 1, backoff_until: 1100, detail: "Docker probe failed" }), 1000)).toEqual([
      "No successful heartbeat recently", "1 failed probe in the last hour", "Docker probe failed · retry in 2m",
    ]);
    expect(healthNotes(machine({ silent: true, enabled: 0, failed_probes_1h: 3, backoff_until: 1060 }), 1000)).toEqual([
      "3 failed probes in the last hour", "Backing off · retry in 1m",
    ]);
  });
});

describe("repositories", () => {
  const fleet = ["self-hosted", "fleet"];
  it.each([
    ['["self-hosted", "fleet"]', "Pool"],
    ['"ubuntu-latest"', "Hosted"],
    ['"macos-latest"', "Custom route"],
    ["", "Route unknown"],
    ["not json", "Route unknown"],
  ])("routes %s to %s", (ci_runner, expected) => {
    expect(route(repo({ ci_runner }), fleet)).toBe(expected);
  });

  it("explains why public and archived repositories stay off the pool", () => {
    expect(repoBlocker(repo())).toBeNull();
    expect(repoBlocker(repo({ private: 0 }))).toMatch(/Public/);
    expect(repoBlocker(repo({ archived: 1 }))).toMatch(/Archived/);
    expect(repoBlocker(repo({ accessible: 0 }))).toMatch(/Restore GitHub access/);
  });
});

describe("queue", () => {
  const data = FleetStateSchema.parse(state);

  it("splits running pool jobs from hosted ones and finds their worker", () => {
    const running = runningPoolJobs(data);
    expect(running.length).toBeGreaterThan(0);
    const hosts = runnerHosts(data.machines);
    for (const j of running) expect(hosts.get(j.runner_name)).toBe("ci-host");
    expect(hostedJobs(data).every((j) => !j.pool)).toBe(true);
  });

  it("filters by repository, workflow or job name", () => {
    const j = job({ repo: "acme/web", workflow: "Deploy", job_name: "Smoke" });
    expect(matchesJob(j, "")).toBe(true);
    expect(matchesJob(j, " SMOKE ")).toBe(true);
    expect(matchesJob(j, "deploy")).toBe(true);
    expect(matchesJob(j, "other")).toBe(false);
  });

  it("filters by PR number or branch", () => {
    const j = job({ pr_number: 79, head_branch: "perf/vitest" });
    expect(matchesJob(j, "#79")).toBe(true);
    expect(matchesJob(j, "pr 79")).toBe(true);
    expect(matchesJob(j, "perf/vit")).toBe(true);
    expect(matchesJob(j, "#7")).toBe(true);
    expect(matchesJob(job(), "#")).toBe(false);
  });

  it("links a PR only for a valid repository and number", () => {
    expect(pullRequestUrl({ repo: "acme/api", pr_number: 12 })).toBe("https://github.com/acme/api/pull/12");
    expect(pullRequestUrl({ repo: "acme/api", pr_number: null })).toBeNull();
    expect(pullRequestUrl({ repo: "../evil", pr_number: 1 })).toBeNull();
  });

  it("links only to GitHub", () => {
    expect(githubUrl("https://github.com/acme/api/actions/runs/1")).toBe("https://github.com/acme/api/actions/runs/1");
    expect(githubUrl("https://example.test/x")).toBeNull();
    expect(githubUrl("")).toBeNull();
  });

  it("adds the dry-run note only outside live mode", () => {
    expect(modeSuffix(true)).toBe("");
    expect(modeSuffix(false)).toMatch(/Dry run/);
  });
});

describe("asSentence", () => {
  it("capitalises and ends a controller message", () => {
    expect(asSentence("live dispatch requires a runner image pinned by SHA-256 digest")).toBe(
      "Live dispatch requires a runner image pinned by SHA-256 digest.");
    expect(asSentence(" Already done. ")).toBe("Already done.");
    expect(asSentence("runner.image must be pinned by digest")).toBe("runner.image must be pinned by digest.");
    expect(asSentence("")).toBe("");
  });
});
