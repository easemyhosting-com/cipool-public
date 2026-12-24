// Derivations for the Workers, Queue and Repositories screens. Wording follows the classic dashboard.
import { measuresHeadroom } from "./overview";
import { RUNTIME_NAMES, type Tone } from "./status";
import type { FleetState, Job, Machine, Owner, Repo, SignIn } from "./types";

/** A controller message as a sentence: ending punctuation, and a capital first letter unless it starts with a config key. */
export function asSentence(text: string): string {
  const s = text.trim();
  if (!s) return s;
  const capped = /^[a-z]+\b(?![._])/.test(s) ? s[0]!.toUpperCase() + s.slice(1) : s;
  return /[.!?]$/.test(capped) ? capped : `${capped}.`;
}

export interface Label {
  label: string;
  tone: Tone;
}

/** Same order of checks as the classic dashboard's machineStatus. */
export function machineState(m: Machine, s: Pick<FleetState, "now" | "freshness_s">, placement = true): Label {
  if (!m.enabled && m.runners.length) return { label: "Draining", tone: "warn" };
  if (!m.in_inventory) return { label: "Removed from inventory", tone: "neutral" };
  if (!m.enabled) return { label: "Paused", tone: "neutral" };
  if (!m.online && m.kind === "outbound") return { label: "Not connected", tone: "neutral" }; // lent for a while: not a fault
  if (!m.online) return { label: "Offline", tone: "warn" };
  if (m.backoff_until > s.now) return { label: "Backing off", tone: "warn" };
  if (m.slots === 0) return { label: "Zero slots", tone: "neutral" };
  if (!m.probe_checked_at || s.now - m.probe_checked_at > s.freshness_s) return { label: "Health not confirmed", tone: "warn" };
  if (placement && measuresHeadroom(m) && (!m.capacity_checked_at || s.now - m.capacity_checked_at > s.freshness_s))
    return { label: "Capacity not confirmed", tone: "warn" };
  return m.runners.length ? { label: "In use", tone: "ok" } : { label: "Ready", tone: "ok" };
}

const BACKENDS: Record<string, string> = {
  outbound: "Outbound · connects to CIPool",
  local: "Docker on this host",
  ssh: "Docker over SSH · Tailscale peer",
  "static-ssh": "Docker over SSH · private inventory",
  manual: "Docker over SSH · registered",
  kubernetes: "Kubernetes",
};

export function backendLabel(kind: string): string {
  return BACKENDS[kind] ?? `Docker over SSH · ${kind}`;
}

/** The worker's backend, with the namespace for Kubernetes workers. */
export function workerBackend(m: Pick<Machine, "kind" | "backend"> & Partial<Pick<Machine, "container_runtime">>): string {
  if (m.backend?.type === "kubernetes" || m.kind === "kubernetes")
    return m.backend?.namespace ? `Kubernetes · namespace ${m.backend.namespace}` : "Kubernetes";
  return backendLabel(m.kind).replace(/^Docker/, RUNTIME_NAMES[m.container_runtime ?? ""]);
}

export function dockerModeLabel(mode: string, runtime: Machine["container_runtime"] = ""): string {
  const name = RUNTIME_NAMES[runtime];
  return mode === "rootless" ? `Rootless ${name}` : mode === "rootful" ? `Rootful ${name}` : `${name} mode unknown`;
}

export function platformLabel(m: Pick<Machine, "os" | "arch">): string {
  return [m.os === "macos" ? "macOS" : m.os === "linux" ? "Linux" : m.os, m.arch].filter(Boolean).join(" · ") || "OS unknown";
}

export function allowList(allowed: string): string[] {
  return allowed.split(",").map((s) => s.trim()).filter(Boolean);
}

/** Worker health from the snapshot's heartbeat data, newest problem first. */
const gib = (mib: number) => `${(Math.max(0, mib) / 1024).toFixed(1)} GiB`;

/** Why placement will not start a runner on this worker now, from its latest sample; null when it fits or isn't sampled. */
export function fitShortfall(m: Machine): string | null {
  const f = m.fit;
  if (!f || f.fits) return null;
  const short: string[] = [];
  if (f.memory_free_mib < f.memory_needed_mib) {
    const held = f.memory_held_mib ? ` and ${gib(f.memory_held_mib)} that active runners may still use` : "";
    short.push(`${gib(f.memory_free_mib)} memory free after a ${gib(f.reserve_memory_mib)} reserve${held}; a runner needs ${gib(f.memory_needed_mib)}`);
  }
  if (f.cpu_free < f.cpu_needed) {
    short.push(`${Math.max(0, f.cpu_free).toFixed(2)} CPU free after a ${f.reserve_cpus.toFixed(2)} CPU reserve; a runner needs ${f.cpu_needed}`);
  }
  return short.length ? `Not enough room for a runner: ${short.join(", and ")}.` : null;
}

export function healthNotes(m: Machine, now: number): string[] {
  const notes: string[] = [];
  const lent = m.kind === "outbound"; // off whenever its owner likes: silence is not a fault
  if (m.silent && m.enabled && !lent) notes.push("No successful heartbeat recently");
  if (m.failed_probes_1h && !lent) notes.push(`${m.failed_probes_1h} failed ${m.failed_probes_1h === 1 ? "probe" : "probes"} in the last hour`);
  if (m.backoff_until > now) notes.push(`${m.detail || "Backing off"} · retry in ${Math.ceil((m.backoff_until - now) / 60)}m`);
  return notes;
}

export type Route = "Pool" | "Hosted" | "Custom route" | "Route unknown";

/** What CI_RUNNER currently routes the repository to. Mirrors the classic dashboard. */
export function route(repo: Pick<Repo, "ci_runner">, fleetLabels: string[]): Route {
  if (!repo.ci_runner) return "Route unknown";
  try {
    const value: unknown = JSON.parse(repo.ci_runner);
    if (Array.isArray(value) && fleetLabels.every((l) => value.includes(l))) return "Pool";
    return value === "ubuntu-latest" ? "Hosted" : "Custom route";
  } catch {
    return "Route unknown";
  }
}

/** Why a repository cannot be enabled for the pool, or null when it can. Matches the repo API's rules. */
export function repoBlocker(repo: Pick<Repo, "private" | "archived" | "accessible">): string | null {
  if (!repo.private) return "Public repositories never use the pool.";
  if (!repo.accessible) return "Restore GitHub access to this repository, then refresh inventory.";
  if (repo.archived) return "Archived repositories can't be enabled.";
  return null;
}

/** Map runner name to the worker it runs on, for the queue's assigned-worker column. */
export function runnerHosts(machines: Machine[]): Map<string, string> {
  return new Map(machines.flatMap((m) => m.runners.map((r) => [r.name, m.name] as const)));
}

export function runningPoolJobs(state: FleetState): Job[] {
  return state.queue.filter((j) => j.pool && j.status === "in_progress");
}

export function hostedJobs(state: FleetState): Job[] {
  return state.queue.filter((j) => !j.pool);
}

export function matchesJob(job: Job, query: string): boolean {
  const q = query.trim().toLowerCase();
  const pr = job.pr_number ? `#${job.pr_number} pr ${job.pr_number}` : "";
  return !q || `${job.repo} ${job.workflow} ${job.job_name} ${job.head_branch} ${pr}`.toLowerCase().includes(q);
}

const REPO = /^[A-Za-z0-9-]+\/(?!\.\.?$)[A-Za-z0-9_.-]+$/;

/** The job's pull request page, when GitHub linked the run to a PR in the same repository. */
export function pullRequestUrl(job: Pick<Job, "repo" | "pr_number">): string | null {
  return job.pr_number && REPO.test(job.repo) ? `https://github.com/${job.repo}/pull/${job.pr_number}` : null;
}

/** GitHub job links only; anything else renders as text. */
export function githubUrl(url: string): string | null {
  try {
    const parsed = new URL(url);
    return parsed.origin === "https://github.com" ? parsed.href : null;
  } catch {
    return null;
  }
}

/** Appended to write confirmations so the operator knows what a dry-run change does. */
export function modeSuffix(live: boolean): string {
  return live ? "" : " Dry run: the controller records this, but starts no runners and changes nothing on GitHub.";
}

const SLUG = /^[a-z0-9][a-z0-9-]{0,33}$/;

/** The App's installation link, built the same way as the controller's setup_status.install_url. */
export function installUrl(slug: string): string | null {
  return SLUG.test(slug) ? `https://github.com/apps/${slug}/installations/new` : null;
}

export function targetLabel(lastTarget: string): string {
  return lastTarget === "fleet" ? "Pool" : lastTarget ? "Hosted" : "Not set yet";
}

/** The reserve the router uses: the account's own, or more when its repositories' expected load needs it. */
export function effectiveReserve(o: Pick<Owner, "reserve" | "reserve_minutes">): number {
  return o.reserve ?? o.reserve_minutes;
}

/** Plain-language state of an account's usage read. Organizations read usage through the App installation. */
export function usageAccess(o: Owner, signIn: SignIn | undefined): Label {
  if (o.usage_mode === "estimate") return { label: "Estimated from job history", tone: "ok" };
  if (o.billing_note) return { label: "Usage read failing", tone: "warn" };
  if (o.fail_count >= 3) return { label: "Usage read failing", tone: "warn" };
  if (o.account_type === "organization") return o.token_ok ? { label: "Read by the App", tone: "ok" } : { label: "App access unavailable", tone: "warn" };
  if (signIn?.refused) return { label: "Sign-in file refused", tone: "warn" };
  if (!signIn?.signed_in) return { label: "Sign-in needed", tone: "warn" };
  if (!signIn.refreshable && signIn.expires_in_s !== null && signIn.expires_in_s <= 0) return { label: "Sign-in expired", tone: "warn" };
  return { label: "Signed in", tone: "ok" };
}

/** A worker's stored health overrides. Invalid text is ignored, as the controller does at run time. */
export function healthOverrides(text: string): Record<string, string | number> {
  if (!text) return {};
  try {
    const value: unknown = JSON.parse(text);
    if (!value || typeof value !== "object" || Array.isArray(value)) return {};
    return Object.fromEntries(Object.entries(value).filter(([, v]) => typeof v === "string" || typeof v === "number")) as Record<string, string | number>;
  } catch {
    return {};
  }
}

/** The guide section on tagging a tailnet device as a CIPool worker. */
export const TAG_GUIDE = "https://github.com/easemyhosting-com/cipool-public/blob/main/docs/guides/tailscale.md#tag-machines-as-cipool-workers";
