// Outbound workers: a computer that only makes HTTPS calls to the controller. Pure helpers, unit tested.
import type { Label } from "./operations";
import type { Machine, Repo } from "./types";

/** The same rule the controller applies: letters, digits and hyphens, starting with a letter or digit, 40 at most. */
export const OUTBOUND_NAME = /^[A-Za-z0-9][A-Za-z0-9-]{0,39}$/;

export function isOutboundName(name: string): boolean {
  return OUTBOUND_NAME.test(name);
}

/** Repositories a new outbound worker can be given: enabled and private. */
export function outboundRepos(repos: Pick<Repo, "full_name" | "enabled" | "private">[]): string[] {
  return repos.filter((r) => r.enabled === 1 && r.private === 1).map((r) => r.full_name);
}

/** Session time left in plain words, or Not connected. */
export function sessionLabel(seconds: number): string {
  if (seconds <= 0) return "Not connected";
  if (seconds >= 3600) return `Connected, ${Math.floor(seconds / 3600)} h left`;
  return `Connected, ${Math.max(1, Math.ceil(seconds / 60))} min left`;
}

/** A waiting request's time left, for the approval panel. */
export function minutesLeft(seconds: number): string {
  return `${Math.max(1, Math.ceil(seconds / 60))} min`;
}

/** The processor family the worker reported, in words an owner recognises. */
export function processorLabel(arch: string): string {
  if (arch === "x64") return "Intel or AMD (x64)";
  if (arch === "arm64") return "Arm (arm64)";
  return arch || "Unknown";
}

export function requestKind(request: { first: boolean }): string {
  return request.first ? "New worker" : "Wants to connect again";
}

export function isOutboundWorker(m: Pick<Machine, "kind" | "backend">): boolean {
  return m.kind === "outbound" || m.backend?.type === "outbound";
}

/**
 * An outbound worker's state comes from its session, not from SSH or a health probe. Draining and paused come
 * first, as for other workers.
 */
export function outboundState(m: Pick<Machine, "enabled" | "runners" | "slots">, connected: boolean): Label {
  if (!m.enabled && m.runners.length) return { label: "Draining", tone: "warn" };
  if (!m.enabled) return { label: "Paused", tone: "neutral" };
  if (!connected) return { label: "Not connected", tone: "neutral" };
  if (m.slots === 0) return { label: "Zero slots", tone: "neutral" };
  return m.runners.length ? { label: "In use", tone: "ok" } : { label: "Ready", tone: "ok" };
}
