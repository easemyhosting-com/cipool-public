// Grouping and timing for the Queue screen: profile, repository, branch (shown as its PR), job.
import { age } from "./overview";
import type { Comparison, FleetState, Job, Machine, Placement, QueueRule, RuleScope } from "./types";

/** What a priority or worker choice applies to, as POST /api/v1/queue-rule expects it. */
export interface RuleTarget {
  scope: RuleScope;
  target: string | number;
  branch?: string;
}

export interface QueueGroup {
  key: string;
  /** Null for jobs whose branch is unknown: there is nothing a choice could apply to. */
  rule: RuleTarget | null;
  level: 0 | 1 | 2;
  name: string;
  detail: string;
  /** The branch's pull request, the newest one when it has several. */
  pr: number | null;
  jobs: Job[];
  groups: QueueGroup[];
}

export const LEVEL_NAMES: Record<RuleScope, string> = { owner: "profile", repo: "repository", branch: "PR", job: "job" };

/** Groups keep the order in which their first job appears, so what the dispatcher takes next stays on top. */
export function groupJobs(jobs: Job[]): QueueGroup[] {
  const roots: QueueGroup[] = [];
  const index = new Map<string, QueueGroup>();
  const enter = (siblings: QueueGroup[], group: Omit<QueueGroup, "pr" | "jobs" | "groups">, job: Job) => {
    let found = index.get(group.key);
    if (!found) {
      found = { ...group, pr: null, jobs: [], groups: [] };
      index.set(group.key, found);
      siblings.push(found);
    }
    found.jobs.push(job);
    return found;
  };
  for (const job of jobs) {
    const [login = "", name = job.repo] = job.repo.split("/");
    const owner = job.owner || login;
    const profile = enter(roots, { key: `owner:${owner}`, rule: { scope: "owner", target: owner }, level: 0, name: owner, detail: "" }, job);
    const repo = enter(profile.groups, { key: `repo:${job.repo}`, rule: { scope: "repo", target: job.repo }, level: 1, name, detail: "" }, job);
    const branch = job.head_branch;
    const group = enter(repo.groups, {
      key: `branch:${job.repo}:${branch}`, level: 2, name: branch || "Unknown branch", detail: "",
      rule: branch ? { scope: "branch", target: job.repo, branch } : null,
    }, job);
    if (job.pr_number && job.pr_number > (group.pr ?? 0)) {
      Object.assign(group, { pr: job.pr_number, name: `PR #${job.pr_number}`, detail: branch });
    }
  }
  return roots;
}

export function findRule(rules: QueueRule[], rule: RuleTarget | null): QueueRule | undefined {
  return rule ? rules.find((r) => r.scope === rule.scope && r.target === rule.target && r.branch === (rule.branch ?? "")) : undefined;
}

export function placementLabel(placement: Pick<Placement, "machine" | "mode"> | null): string {
  if (!placement) return "Any worker";
  return placement.mode === "only" ? `Only ${placement.machine}` : placement.machine;
}

export type JobTimes = Comparison["jobs"][number];

const timeKey = (repo: string, workflow: string, job: string) => JSON.stringify([repo, workflow, job]);

export function indexTimes(comparison: Comparison | null): Map<string, JobTimes> {
  return new Map((comparison?.jobs ?? []).map((t) => [timeKey(t.repo, t.workflow, t.job), t]));
}

export function timesFor(times: Map<string, JobTimes>, job: Job): JobTimes | undefined {
  return times.get(timeKey(job.repo, job.workflow, job.job_name));
}

/** The median run time on the pool, or on one worker when CIPool has timed the job there. */
export function usualSeconds(times: JobTimes | undefined, worker?: string): number | null {
  const there = worker ? times?.workers.find((w) => w.worker === worker)?.run_p50_seconds : undefined;
  return there ?? times?.pool.run_p50_seconds ?? null;
}

/** How a group's jobs compare, counting only jobs timed on both sides. */
export function groupSpeed(jobs: Job[], times: Map<string, JobTimes>): string | null {
  let hosted = 0, pool = 0, compared = 0;
  for (const job of jobs) {
    const t = timesFor(times, job);
    if (t && t.hosted.run_p50_seconds !== null && t.pool.run_p50_seconds !== null) {
      compared += 1;
      hosted += t.hosted.run_p50_seconds;
      pool += t.pool.run_p50_seconds;
    }
  }
  if (!compared) return null;
  if (!hosted || !pool) return hosted === pool ? "Pool about as fast" : null; // no ratio to a zero total
  const ratio = pool / hosted;
  if (Math.abs(ratio - 1) < 0.05) return "Pool about as fast";
  return `Pool ${(ratio > 1 ? ratio : 1 / ratio).toFixed(1)}× ${ratio > 1 ? "slower" : "faster"}`;
}

export function duration(seconds: number): string {
  if (seconds < 60) return `${Math.round(seconds)}s`;
  const minutes = seconds / 60;
  return minutes < 10 ? `${Number(minutes.toFixed(1))}m` : `${Math.round(minutes)}m`;
}

export function progress(job: Job, now: number, usual: number | null): { text: string; fraction: number | null; late: boolean } {
  if (job.started_at === null) return { text: `${age(now - job.created_at)} old`, fraction: null, late: false };
  const elapsed = Math.max(0, now - job.started_at);
  if (!usual) return { text: `${age(elapsed)} running`, fraction: null, late: false };
  const late = elapsed > usual;
  return { text: late ? `${age(elapsed)}, usually ${duration(usual)}` : `${age(elapsed)} of about ${duration(usual)}`,
    fraction: Math.min(1, elapsed / usual), late };
}

/** Workers an operator can choose: the usual fastest first when timed, then the most CPUs. */
export function choosableWorkers(state: Pick<FleetState, "machines">, times?: JobTimes): Machine[] {
  const usual = (m: Machine) => times?.workers.find((w) => w.worker === m.name)?.run_p50_seconds ?? Infinity;
  return state.machines.filter((m) => m.enabled && m.in_inventory && m.tagged)
    .sort((a, b) => (usual(a) === usual(b) ? 0 : usual(a) - usual(b)) || (b.cpu_cores ?? 0) - (a.cpu_cores ?? 0) || a.name.localeCompare(b.name));
}
