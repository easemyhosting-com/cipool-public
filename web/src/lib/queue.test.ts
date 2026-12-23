import { describe, expect, it } from "vitest";
import { job, machine } from "@/test/factories";
import { choosableWorkers, duration, findRule, groupJobs, groupSpeed, indexTimes, placementLabel, progress, usualSeconds } from "./queue";
import type { Comparison } from "./types";

const times = (name: string, hosted: number | null, pool: number | null, workers: [string, number][] = []) => ({
  repo: "acme/api", workflow: "CI", job: name, hosted: { runs: 1, run_p50_seconds: hosted }, pool: { runs: 1, run_p50_seconds: pool },
  workers: workers.map(([worker, run_p50_seconds]) => ({ worker, timed_runs: 1, run_p50_seconds })),
  saving_basis: null, saved_minutes: 0, saved_usd: 0,
});
const comparison = (...jobs: Comparison["jobs"]): Comparison =>
  ({ jobs, totals: { saved_minutes: 0, saved_usd: 0, pool_runs_priced_from_pool_time: 0, extra_run_minutes: null } });

describe("queue grouping", () => {
  it("groups by profile, repository and branch in dispatch order, naming a branch after its PR", () => {
    const groups = groupJobs([
      job({ id: 1, repo: "zed/app", owner: "zed", head_branch: "main" }),
      job({ id: 2, repo: "acme/api", head_branch: "fix" }),
      job({ id: 3, repo: "acme/web", owner: "", head_branch: "" }),
      job({ id: 4, repo: "acme/api", head_branch: "fix", pr_number: 9 }),
    ]);
    expect(groups.map((g) => [g.name, g.jobs.length])).toEqual([["zed", 1], ["acme", 3]]);
    expect(groups[1]!.groups.map((g) => g.name)).toEqual(["api", "web"]);
    const [branch] = groups[1]!.groups[0]!.groups;
    expect(branch).toMatchObject({ name: "PR #9", detail: "fix", rule: { scope: "branch", target: "acme/api", branch: "fix" } });
    expect(branch!.jobs.map((j) => j.id)).toEqual([2, 4]);
    expect(groups[1]!.groups[1]!.groups[0]).toMatchObject({ name: "Unknown branch", rule: null });
  });

  it("names and links a branch by its newest PR", () => {
    const jobs = [79, 80, 78].map((pr_number, id) => job({ id, head_branch: "fix", pr_number }));
    expect(groupJobs(jobs)[0]!.groups[0]!.groups[0]).toMatchObject({ name: "PR #80", pr: 80 });
  });

  it("finds the saved choice for exactly one level", () => {
    const saved = { scope: "branch" as const, target: "acme/api", branch: "fix", prioritized: 1, machine: "", machine_mode: "" as const };
    expect(findRule([saved], { scope: "branch", target: "acme/api", branch: "fix" })).toBe(saved);
    expect(findRule([saved], { scope: "repo", target: "acme/api" })).toBeUndefined();
    expect(findRule([saved], null)).toBeUndefined();
    expect([placementLabel(null), placementLabel({ machine: "big", mode: "only" }), placementLabel({ machine: "big", mode: "prefer" })])
      .toEqual(["Any worker", "Only big", "big"]);
  });
});

describe("typical times", () => {
  const index = indexTimes(comparison(times("a", 100, 200, [["big", 150]]), times("b", 100, null), times("c", 300, 100)));
  it("compares only jobs timed on both sides", () => {
    expect(groupSpeed([job({ job_name: "a" }), job({ job_name: "b" })], index)).toBe("Pool 2.0× slower");
    expect(groupSpeed([job({ job_name: "c" })], index)).toBe("Pool 3.0× faster");
    expect(groupSpeed([job({ job_name: "b" }), job({ job_name: "new" })], index)).toBeNull();
    expect(groupSpeed([job({ job_name: "a" })], indexTimes(comparison(times("a", 100, 102))))).toBe("Pool about as fast");
    const zero = indexTimes(comparison(times("a", 100, 200), times("b", 100, 0), times("c", 0, 0)));
    expect(groupSpeed([job({ job_name: "a" }), job({ job_name: "b" })], zero)).toBe("Pool about as fast");
    expect([groupSpeed([job({ job_name: "b" })], zero), groupSpeed([job({ job_name: "c" })], zero)]).toEqual([null, "Pool about as fast"]);
  });

  it("measures progress against the worker's own time when known", () => {
    const [a] = index.values();
    expect([usualSeconds(a, "big"), usualSeconds(a, "other"), usualSeconds(undefined)]).toEqual([150, 200, null]);
    expect(progress(job({ started_at: 40 }), 100, 120)).toEqual({ text: "1m of about 2m", fraction: 0.5, late: false });
    expect(progress(job({ started_at: 0 }), 300, 120)).toEqual({ text: "5m, usually 2m", fraction: 1, late: true });
    expect(progress(job({ started_at: 40 }), 100, null).text).toBe("1m running");
    expect(progress(job({ created_at: 40 }), 100, 120).text).toBe("1m old");
    expect([duration(45), duration(90), duration(720)]).toEqual(["45s", "1.5m", "12m"]);
  });

  it("offers usable workers, fastest known first, then the biggest", () => {
    const machines = [machine({ name: "small", cpu_cores: 2 }), machine({ name: "large", cpu_cores: 16 }), machine({ name: "big", cpu_cores: 4 }),
      machine({ name: "off", enabled: 0 }), machine({ name: "gone", in_inventory: false }), machine({ name: "peer", tagged: false })];
    expect(choosableWorkers({ machines }, index.values().next().value).map((m) => m.name)).toEqual(["big", "large", "small"]);
  });
});
