// What the Overview says in both layouts: the status sentence, the to-do list, wait reasons and slot contents.
import { machineState, runnerHosts, runningPoolJobs, type Label } from "./operations";
import { age, ALERT_TITLES, alertLink, minutesRow, openAlerts, queuedPoolJobs, waitReason } from "./overview";
import { plural } from "./status";
import type { FleetState, Job, Machine, PlanRow } from "./types";

type Link = { href: string; label: string };

export interface Todo {
  id: string;
  title: string;
  detail: string;
  age: number | null;
  link: Link;
}

const NO_TAG = "No worker tag";

/** A worker's condition on the Overview. The status, the order and the to-do list all use this one. */
export function workerCondition(m: Machine, state: FleetState): Label {
  if (m.stuck_runners.length) return { label: "Runner needs attention", tone: "warn" };
  const status = machineState(m, state, state.placement_enabled);
  if (!m.enabled && m.runners.length && m.online) return { label: status.label, tone: "neutral" }; // draining as asked
  if (m.enabled && m.in_inventory && !m.online) {
    // An opportunistic worker may go away at any time: not a problem unless it holds a runner.
    if (m.class === "opportunistic") return m.runners.length ? { label: "Away with a runner", tone: "warn" } : { label: "Away", tone: "neutral" };
    if (m.kind === "outbound") return { label: "Not connected", tone: "warn" };
  }
  if (m.enabled && !m.tagged) return { label: NO_TAG, tone: "warn" };
  return status;
}

/** Whether new jobs can start here. A stuck runner needs a look but does not stop jobs in the worker's other slots. */
export function takesJobs(m: Machine, state: FleetState): boolean {
  return Boolean(m.online && m.enabled && m.tagged) && machineState(m, state, state.placement_enabled).tone === "ok";
}

/** True when the operator should look at this worker. */
export function needsLook(m: Machine, state: FleetState): boolean {
  return workerCondition(m, state).tone === "warn";
}

/** Enabled and draining workers, those that need a look first. */
export function shownWorkers(state: FleetState): Machine[] {
  return state.machines.filter((m) => m.enabled || m.runners.length)
    .sort((a, b) => Number(needsLook(b, state)) - Number(needsLook(a, state)));
}

/** Whether the controller planned recently enough for the plan to say what happens next. */
export function planIsFresh(state: FleetState): boolean {
  return state.plan_checked_at !== null && state.now - state.plan_checked_at <= state.freshness_s;
}

/** Whether a runner already exists for the row's job: "launched" in the cycle that started it, "covered" in later ones. */
const hasRunner = (row: PlanRow) => Boolean(row.launched) || row.action === "covered";

/** The dispatch plan without new starts on a worker that no longer takes jobs; no plan when it is too old. */
export function freshPlan(state: FleetState): PlanRow[] {
  if (!planIsFresh(state)) return [];
  const able = new Set(state.machines.filter((m) => takesJobs(m, state)).map((m) => m.name));
  return state.plan.filter((row) => row.action !== "spawn" || hasRunner(row) || !row.machine || able.has(row.machine));
}

/** One sentence on how CIPool is doing, and the figures behind it. */
export function verdict(state: FleetState): { title: string; detail: string } {
  const waiting = queuedPoolJobs(state).length;
  const jobs = `${plural(waiting, "job")} waiting.`;
  if (!state.owners.length && !state.machines.length)
    return { title: "CIPool is not set up yet.", detail: "Connect GitHub, then add a worker. It stays in dry run until you approve live mode." };
  const enabled = state.machines.filter((m) => m.enabled);
  if (!enabled.length) return { title: "No worker can run jobs.", detail: `${jobs} Enable or add a worker to give the pool its first slot.` };
  const ready = enabled.filter((m) => takesJobs(m, state));
  const slots = enabled.reduce((n, m) => n + m.slots, 0);
  const used = enabled.reduce((n, m) => n + m.runners.length, 0);
  const detail = `${used} of ${plural(slots, "enabled slot")} in use. ${jobs}`;
  if (!state.live) return { title: "CIPool is planning only.", detail };
  if (!ready.length) return { title: "No worker is available.", detail };
  const missing = enabled.filter((m) => !takesJobs(m, state) && needsLook(m, state));
  if (missing.length)
    return { title: `CIPool is working without ${missing.length === 1 ? missing[0]!.name : plural(missing.length, "worker")}.`, detail };
  return { title: "CIPool is working.", detail };
}

/** Everything that asks the operator to act: open alerts, then conditions that raise none. `unread`: the last refresh failed. */
export function todos(state: FleetState, unread = false): Todo[] {
  const alerts = openAlerts(state);
  // By kind too: an account and a worker can share a name.
  const raised = (key: string, ...kinds: string[]) => alerts.some((a) => a.key === key && kinds.includes(a.kind));
  const list: Todo[] = alerts.map((alert) => ({
    id: `alert-${alert.id}`, title: ALERT_TITLES[alert.kind] ?? alert.kind, detail: alert.detail,
    age: state.now - alert.ts, link: alertLink(alert, state.machines) ?? { href: "/activity/#alerts", label: "Open in Activity" },
  }));
  if (unread)
    list.unshift({
      id: "controller", title: "Check the controller", detail: "Its current state could not be read. The commands are in Settings, under Workstation connection.",
      age: null, link: { href: "/settings/#workstation", label: "Open Settings" },
    });
  if (!state.owners.length)
    list.push({ id: "connect", title: "Connect GitHub", detail: "CIPool then reads hosted minutes and finds your repositories.", age: null, link: { href: "/get-started/", label: "Open Get started" } });
  if (!state.machines.length)
    list.push({ id: "add-worker", title: "Add a worker", detail: "Pool jobs need at least one computer to run on.", age: null, link: { href: "/get-started/", label: "Open worker setup" } });
  else if (!state.machines.some((m) => m.enabled))
    list.push({ id: "enable-worker", title: "Enable a worker", detail: "Every worker is disabled, so no pool job can start.", age: null, link: { href: "/workers/", label: "Open workers" } });
  for (const r of state.outbound.requests)
    list.push({ id: `request-${r.id}`, title: `${r.name} asks to connect`, detail: "Approve only if the worker shows the same four words.", age: null, link: { href: "/workers/", label: "Review request" } });
  const hosts = runnerHosts(state.machines);
  const untracked = runningPoolJobs(state).filter((j) => !hosts.has(j.runner_name));
  if (untracked.length)
    list.push({
      id: "untracked", title: `${plural(untracked.length, "job")} on an untracked runner`,
      detail: `No worker lists the runner of ${untracked.slice(0, 3).map((j) => `${j.job_name || j.workflow} (${j.repo})`).join(", ")}${untracked.length > 3 ? ` and ${untracked.length - 3} more` : ""}.`,
      age: null, link: { href: "/queue/", label: "Open queue" },
    });
  for (const m of state.machines) {
    const link = { href: `/workers/#worker-${encodeURIComponent(m.name)}`, label: `Open ${m.name}` };
    for (const r of m.stuck_runners)
      if (!raised(r.name, "stuck-runner"))
        list.push({ id: `stuck-${r.name}`, title: `A runner on ${m.name} is stuck`, detail: `${r.name}: ${r.reason}`, age: null, link });
    const condition = workerCondition(m, state);
    if (condition.label === NO_TAG)
      list.push({ id: `tag-${m.name}`, title: `${m.name} is enabled without a worker tag`, detail: "No new runners start on it. Tag it in Tailscale or drain it.", age: null, link });
    else if (condition.tone === "warn" && !m.stuck_runners.length && !raised(m.name, "worker-offline", "machine-down", "worker-silent")) {
      if (!m.online)
        list.push({
          id: `offline-${m.name}`, title: `${m.name} is offline`,
          detail: m.runners.length ? `It still holds ${plural(m.runners.length, "runner")}, so the outcome is unknown.` : "It takes no jobs until it is back.",
          age: m.last_seen === null ? null : state.now - m.last_seen, link,
        });
      else if (m.enabled) // a draining worker needs nothing: it was asked to finish
        list.push({ id: `check-${m.name}`, title: `${m.name}: ${condition.label.toLowerCase()}`, detail: "It takes no jobs until a check succeeds. CIPool keeps trying.", age: null, link });
    }
  }
  const enabled = state.machines.filter((m) => m.enabled);
  if (enabled.length && enabled.every((m) => workerCondition(m, state).tone === "neutral"))
    list.push({ id: "no-worker", title: "No enabled worker can take a job", detail: "Each one is away, has no slots or left the inventory.", age: null, link: { href: "/workers/", label: "Open workers" } });
  for (const o of state.owners)
    if (o.used === null && !raised(o.login, "usage-unreadable"))
      list.push({
        id: `usage-${o.login}`, title: `Usage unknown for ${o.login}`, detail: "CIPool cannot tell how many hosted minutes are left.",
        age: null, link: { href: "/accounts/", label: "Open Accounts" },
      });
  return list;
}

export interface WaitingJob {
  job: Job;
  /** Place in the dispatch order, from 1. */
  place: number;
  reason: string;
  /** room: the plan would start it. covered: a runner already exists for it. no: no runner is planned for it. */
  starts: "room" | "covered" | "no";
  /** The worker the plan chose, or "". */
  machine: string;
}

/** Queued pool jobs in dispatch order, each with the reason it waits. */
export function waitingJobs(state: FleetState): WaitingJob[] {
  const plan = freshPlan(state);
  const reached = new Set(state.machines.filter((m) => m.online && m.in_inventory).map((m) => m.name));
  return queuedPoolJobs(state).map((job, i) => {
    const row = plan.find((p) => p.job_id === job.id);
    const machine = row?.machine ?? "";
    const eligible = !job.is_fork && job.can_prioritize; // as waitReason says; it can change after the plan was made
    const starts = row && hasRunner(row) ? "covered" : eligible && row?.action === "spawn" ? "room" : "no";
    const lost = starts === "covered" && machine && !reached.has(machine);
    const reason = lost ? `Its runner is on ${machine}, which cannot be reached`
      : waitReason(starts === "covered" ? { ...job, is_fork: 0, can_prioritize: true } : job, plan); // its runner exists either way
    return { job, place: i + 1, reason, starts, machine };
  });
}

/** True for a runner that is starting, idle, stopping or out of reach: only its existence is certain. */
export const COVERED = "Covered by an existing runner";

/** Waiting jobs grouped by reason, in the order the reasons first appear. */
export function byReason(jobs: WaitingJob[]): { reason: string; jobs: WaitingJob[] }[] {
  const groups = new Map<string, WaitingJob[]>();
  for (const waiting of jobs) {
    const reason = { room: "Would start a runner", covered: COVERED, no: waiting.reason }[waiting.starts];
    const group = groups.get(reason);
    if (group) group.push(waiting);
    else groups.set(reason, [waiting]);
  }
  return [...groups].map(([reason, grouped]) => ({ reason, jobs: grouped }));
}

export type SlotCell =
  | { kind: "runner"; key: string; title: string; repo: string; note: string; unsure: boolean }
  | { kind: "next"; key: string; title: string; repo: string; note: string }
  | { kind: "free"; key: string; note: string };

/** More free slots than this are shown as one box with a count. */
const FREE_BOXES = 4;

/** What is in each of a worker's slots: its runners, then jobs the plan places there, then free slots. */
export function slotCells(m: Machine, state: FleetState): SlotCell[] {
  const jobs = new Map(runningPoolJobs(state).map((j) => [j.runner_name, j] as const));
  const cells: SlotCell[] = m.runners.map((r) => {
    const job = jobs.get(r.name);
    const unsure = !m.online || !m.in_inventory; // no longer read, so what it shows may be old
    const note = unsure ? "Outcome unknown"
      : r.state === "starting" ? "Starting"
      : r.state === "stopping" ? "Stopping"
      : job ? (job.started_at ? `${age(state.now - job.started_at)} running` : "Running")
      : r.state === "busy" ? "Running" : "Waiting for a job";
    return { kind: "runner", key: r.name, title: job?.job_name || job?.workflow || "Runner", repo: job?.repo ?? r.repo, note, unsure };
  });
  let free = Math.max(0, m.slots - m.runners.length);
  const ready = takesJobs(m, state);
  if (ready) {
    for (const { job, starts, machine } of waitingJobs(state)) {
      if (starts !== "room" || machine !== m.name || !free) continue;
      free -= 1;
      cells.push({ kind: "next", key: `next-${job.id}`, title: job.job_name || job.workflow, repo: job.repo, note: state.live ? "Next" : "Would start" });
    }
  }
  const note = !ready ? "Unavailable" : m.fit && !m.fit.fits ? "Free slot, but not enough CPU or memory" : "Free slot";
  if (free > FREE_BOXES) cells.push({ kind: "free", key: "free", note: `${free} × ${note}` });
  else for (let i = 0; i < free; i++) cells.push({ kind: "free", key: `free-${i}`, note });
  return cells;
}

/** Hosted minutes in words, for both layouts. */
export function minutesText(owner: FleetState["owners"][number]) {
  const row = minutesRow(owner);
  const n = (value: number) => Math.round(value).toLocaleString();
  return {
    ...row,
    low: row.remaining !== null && row.remaining <= row.reserve,
    left: row.remaining === null ? "Usage unknown" : row.remaining < 0 ? `${n(-row.remaining)} min over allowance` : `${n(row.remaining)} min left`,
    used: owner.used === null ? null : `${n(owner.used)} of ${n(owner.allowance_minutes)} min used`,
    reserved: `${n(row.reserve)} min reserved`,
    sourceNote: row.source === "estimated" ? "Estimated from private repo job history"
      : row.source === "exact" ? "Account billing; public usage may be partly unattributed" : null,
    reserveStart: owner.allowance_minutes > 0 ? Math.max(0, Math.min(100, 100 * (1 - row.reserve / owner.allowance_minutes))) : null,
  };
}
