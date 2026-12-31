// Derivations for the Overview screen from /api/v1/state. Kept pure so they are unit tested.
import type { Alert, FleetState, Job, Machine, Owner, PlanRow } from "./types";

export type { FleetState, Machine } from "./types";

export type Target = "pool" | "hosted" | "unknown";

export function minutesRow(o: Owner) {
  const used = o.used ?? null;
  const fraction = used === null || !o.allowance_minutes ? null : Math.min(1, Math.max(0, used / o.allowance_minutes));
  const target: Target = o.last_target === "fleet" ? "pool" : o.last_target ? "hosted" : "unknown";
  return {
    login: o.login, remaining: o.remaining, fraction, target, reserve: o.reserve ?? o.reserve_minutes, readable: o.token_ok === 1,
    source: o.usage_source, poolMinutes: o.pool_minutes,
  };
}

export type WorkerStatus = "online" | "backoff" | "offline" | "disabled";

export function workerStatus(m: Machine, now: number): WorkerStatus {
  if (!m.enabled) return "disabled";
  if (m.backoff_until > now) return "backoff";
  return m.online ? "online" : "offline";
}

const ALERT_PAGES: Record<string, { href: string; label: string }> = {
  "runner-update-waiting": { href: "/settings/#mode", label: "Review the new runner settings" },
  "live-refused": { href: "/settings/#mode", label: "Open controller mode" },
  "live-deferred-workers": { href: "/workers/", label: "Open workers" },
  "live-parked-runners": { href: "/workers/", label: "Open workers" },
  "all-machines-down": { href: "/workers/", label: "Open workers" },
  "outbound-second-start": { href: "/workers/", label: "Review connection requests" },
  "fleet-offline": { href: "/workers/", label: "Open workers" },
  "usage-unreadable": { href: "/accounts/", label: "Open accounts" },
  "ledger-sync-slow": { href: "/accounts/", label: "Open accounts" },
  "hosted-recovery": { href: "/repositories/", label: "Open repositories" },
  "routing-write-ambiguous": { href: "/repositories/", label: "Open repositories" },
  "size-reverted": { href: "/recommendations/#measured-use", label: "Open measured use" },
  "stuck-job": { href: "/queue/", label: "Open queue" },
};

/** Alerts whose key is a worker's name. spawn-failed can also name a repository, which has a slash. */
const WORKER_ALERTS = new Set(["machine-down", "worker-offline", "worker-silent", "unidentified-containers", "unidentified-pods", "spawn-failed", "outbound-code"]);

/** Where an alert is acted on, when a page other than Activity has the control: by kind, or the worker it names. */
export function alertLink(alert: Alert, machines: Machine[]): { href: string; label: string } | null {
  const page = ALERT_PAGES[alert.kind];
  if (page) return page;
  const worker = WORKER_ALERTS.has(alert.kind) && machines.find((m) => m.name === alert.key && m.in_inventory);
  if (!worker || !alert.key) return null;
  const check = worker.kind !== "outbound" && (alert.kind === "machine-down" || alert.kind === "worker-offline"); // outbound workers have no check button
  return { href: `/workers/#worker-${encodeURIComponent(alert.key)}`, label: check ? "Open worker connection check" : `Open ${alert.key}` };
}

/** Kubernetes workers report no CPU or memory headroom: the cluster scheduler places pods. */
export function measuresHeadroom(m: Pick<Machine, "kind" | "backend">): boolean {
  return m.backend ? m.backend.measures_headroom : m.kind !== "kubernetes";
}

export function headroom(m: Machine, now: number, freshness: number): string {
  if (m.kind === "outbound") return "Not measured · one job at a time";
  if (!measuresHeadroom(m)) return "Not measured · the cluster schedules pods";
  if (m.capacity_checked_at === null || now - m.capacity_checked_at > freshness) return "No fresh reading";
  const parts: string[] = [];
  if (m.cpu_cores !== null && m.cpu_load !== null) parts.push(`CPU ${Math.max(0, m.cpu_cores - m.cpu_load).toFixed(1)} free`);
  if (m.ram_available_mib !== null) parts.push(`${Math.round(m.ram_available_mib / 1024)} GiB free`);
  return parts.join(" · ") || "No fresh reading";
}

/** Explain the dispatch plan without implying that a runner has already started. */
export function waitReason(job: Job, plan: PlanRow[]): string {
  const p = plan.find((row) => row.job_id === job.id);
  if (job.is_fork) return "Event is not eligible for pool dispatch";
  if (!job.can_prioritize) return "Repository or job eligibility is not confirmed";
  if (p?.launched) return p.machine ? `A runner is starting on ${p.machine}` : "A runner is starting";
  if (p?.action === "spawn") return p.machine ? `Would start a runner on ${p.machine}` : "Would start a runner";
  if (p) return p.reason.replaceAll("compatible machine", "compatible worker");
  return "Waiting for a fresh dispatch plan";
}

export function queuedPoolJobs(state: FleetState): Job[] {
  return state.queue.filter((j) => j.status === "queued" && j.pool);
}

export function age(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
}

export const ALERT_TITLES: Record<string, string> = {
  "ledger-sync-slow": "Usage scan exceeded the routing window",
  "unidentified-containers": "Unexpected containers on the worker",
  "unidentified-pods": "Unexpected pods in the runner namespace",
  "stuck-runner": "Runner needs attention",
  "worker-silent": "Worker heartbeat is overdue",
  "stuck-job": "Job waiting too long",
  "machine-down": "Worker backing off",
  "worker-offline": "Worker is offline",
  "runner-update-waiting": "New runner settings wait for approval",
  "all-machines-down": "No workers available",
  "fleet-offline": "Pool offline",
  "spawn-failed": "Runner failed to start",
  "cleanup-failed": "Runner cleanup failed",
  "usage-unreadable": "Usage can't be read",
  "variable-write": "Routing variable not written",
  "poll-failed": "GitHub polling failed",
  "service-error": "Controller loop failed",
  "job-deadline": "Runner passed its time limit",
  "hosted-recovery": "Hosted routing not restored",
  "routing-write-ambiguous": "Routing change not confirmed",
  "live-refused": "Live mode did not start",
  "live-deferred-workers": "Workers held back from live jobs",
  "live-parked-runners": "Runners need manual cleanup",
  "small-labels": "Small runner labels are shared",
  "size-reverted": "Job moved back to a standard runner",
  "outbound-code": "Too many wrong pairing codes",
  "outbound-second-start": "Worker started twice",
  "demo-sha": "Demo Lab merge not sent",
};

/** Minutes CIPool ran on the pool this month, and what they would have cost on hosted Linux runners. */
export function poolTotals(state: FleetState) {
  const minutes = state.owners.reduce((n, o) => n + o.pool_minutes, 0);
  // Older controllers only supply rounded account estimates.
  const usd = state.pool_saved_usd ?? state.owners.reduce((n, o) => n + o.pool_saved_usd, 0);
  return { minutes, usd: Math.round(usd * 100) / 100 };
}

export function openAlerts(state: FleetState): Alert[] {
  return state.alerts.filter((a) => a.resolved_at === null);
}
