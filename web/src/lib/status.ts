import type { ConnectionResult, ConnectorGroup, ConnectorStatus, ContainerRuntime } from "./types";

export type Tone = "ok" | "warn" | "neutral" | "planned";

export const STATUS: Record<ConnectorStatus, { label: string; tone: Tone }> = {
  connected: { label: "Connected", tone: "ok" },
  configured: { label: "Configured", tone: "neutral" },
  needs_action: { label: "Needs action", tone: "warn" },
  not_connected: { label: "Not connected", tone: "neutral" },
  optional: { label: "Optional", tone: "neutral" },
  planned: { label: "Planned", tone: "planned" },
};

export const GROUPS: { id: ConnectorGroup; title: string; subtitle: string }[] = [
  { id: "github", title: "GitHub", subtitle: "App, repository access and billing" },
  { id: "compute", title: "Compute", subtitle: "Where pool jobs run" },
  { id: "observability", title: "Alerts and observability", subtitle: "Know when something is stuck" },
  { id: "optional", title: "Optional and planned", subtitle: "CIPool runs without these" },
];

/** What a connection check result means to an operator, and what to do next. */
export const CONNECTION: Record<ConnectionResult, { ok: boolean; message: string }> = {
  ready: { ok: true, message: "SSH and Docker both work." },
  unreachable: { ok: false, message: "Port 22 did not answer. Check the address and that the host is online." },
  worker_access: { ok: false, message: "SSH login failed. Add the controller's key for this login and check the host key." },
  docker_access: { ok: false, message: "Signed in, but Docker isn't usable. Check the login’s Docker permissions and rootless socket settings." },
  timed_out: { ok: false, message: "The check timed out. Try again when the host is less busy." },
};

export const RUNTIME_NAMES = {
  "": "Docker",
  docker: "Docker",
  colima: "Colima",
  docker_desktop: "Docker Desktop",
  podman: "Podman",
} satisfies Record<ContainerRuntime, string>;

export function workerConnection(result: ConnectionResult, kind: string, runtime: ContainerRuntime = "") {
  if (kind === "kubernetes") {
    if (result === "ready") return { ok: true, message: "The Kubernetes API and namespace permissions work." };
    if (result === "unreachable") return { ok: false, message: "Cannot reach the Kubernetes API. Check the cluster connection and kubeconfig." };
    if (result === "worker_access" || result === "docker_access")
      return { ok: false, message: "Check that the worker credentials have runner permissions in the namespace." };
  }
  const engine = RUNTIME_NAMES[runtime];
  if (kind === "local") {
    return result === "ready"
      ? { ok: true, message: `${engine} works on the controller host.` }
      : { ok: false, message: `${engine} did not respond. Check the runtime and the controller’s permissions.` };
  }
  if (runtime && result === "ready") return { ok: true, message: `SSH and ${engine} both work.` };
  if (runtime && result === "docker_access")
    return { ok: false, message: `Signed in, but ${engine} isn't usable. Check the worker login’s runtime permissions.` };
  return CONNECTION[result];
}

export function plural(n: number, word: string): string {
  return `${n} ${n === 1 ? word : `${word}s`}`;
}

/** Worker names must match the controller's NAME_RE so the add-worker call does not fail late. */
export const WORKER_NAME = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$/;

/** Suggested worker name. IP addresses keep every octet so distinct hosts never collide. */
export function workerNameFromHost(host: string): string {
  const trimmed = host.trim();
  const ipv4 = /^\d{1,3}(\.\d{1,3}){3}$/.test(trimmed);
  const base = ipv4 ? trimmed.replaceAll(".", "-") : (trimmed.split(".")[0] ?? "");
  const cleaned = base.replace(/[^A-Za-z0-9_.-]/g, "-").replace(/^[^A-Za-z0-9]+/, "");
  return cleaned.slice(0, 63);
}
