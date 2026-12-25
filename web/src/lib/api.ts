import type { z } from "zod";
import {
  InvitationCandidatesSchema, InvitationPreviewSchema, InvitationResultsSchema, UNCONFIRMED_INVITATION_RESULT,
  validateInvitationResults,
  type InvitationPreview, type InvitationSelection,
} from "./collaborator-invitations";
import {
  AppStartSchema,
  BillingStartSchema,
  CheckMachineSchema,
  ComparisonSchema,
  FleetStateSchema,
  IntegrationsSchema,
  LiveReadinessSchema,
  OkSchema,
  OnboardingSchema,
  OutboundApproveSchema,
  OutboundInviteSchema,
  RecommendationsSchema,
  SizingSchema,
  RepoSaveSchema,
  TailscaleConnectSchema,
  RoutingPreviewStatusSchema,
  WorkerBootstrapSchema,
} from "./types";
import type { RuleScope, WorkerSystem } from "./types";

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly body?: unknown,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

const TIMEOUT_MS = 8000;
const WORKER_CHECK_TIMEOUT_MS = 35000;
const BOOTSTRAP_TIMEOUT_MS = 15000;
const LIVE_CHECK_TIMEOUT_MS = 180000;
const INVITATIONS_TIMEOUT_MS = 120_000;

export function liveReadinessError(error: unknown) {
  if (
    !(error instanceof ApiError) ||
    !error.body ||
    typeof error.body !== "object" ||
    Array.isArray(error.body) ||
    !("readiness" in error.body)
  ) {
    return null;
  }
  return LiveReadinessSchema.safeParse(error.body.readiness).data ?? null;
}

function controllerErrorMessage(body: unknown): string | undefined {
  if (body && typeof body === "object" && "error" in body && typeof body.error === "string") return body.error;
}

/** The controller's own refusal (400 or 409 with its message): the only error known to come before any change. A gateway's
 * JSON 502 or 504 may follow an applied one. */
function isControllerRefusal(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 400 || error.status === 409)
    && controllerErrorMessage(error.body) !== undefined;
}

async function request<S extends z.ZodType>(path: string, schema: S, init?: RequestInit, timeoutMs = TIMEOUT_MS): Promise<z.infer<S>> {
  const response = await fetch(path, { ...init, signal: AbortSignal.timeout(timeoutMs), cache: "no-store" });
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) throw new ApiError(controllerErrorMessage(body) ?? `Request failed (HTTP ${response.status})`, response.status, body);
  const parsed = schema.safeParse(body);
  if (!parsed.success) throw new ApiError("The controller sent a response this dashboard doesn't understand.", response.status);
  return parsed.data;
}

/** Writes need the X-CiPool header; the controller rejects cross-site posts without it. */
function post<S extends z.ZodType>(kind: string, body: Record<string, unknown>, schema: S, timeoutMs = TIMEOUT_MS): Promise<z.infer<S>> {
  return request(`/api/v1/${kind}`, schema, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CiPool": "1" },
    body: JSON.stringify(body),
  }, timeoutMs);
}

export interface NewWorker {
  name: string;
  host: string;
  user: string;
  slots: number;
  class: "always_on" | "opportunistic";
}

export interface MachineChanges {
  enabled?: boolean;
  slots?: number;
  class?: "always_on" | "opportunistic";
  allowed?: string;
  ssh_user?: string;
  /** "" uses [placement]; otherwise CPUs (e.g. "0.5") or a percentage of the machine ("25%"). */
  reserve_cpus?: string;
  /** "" uses [placement]; otherwise MiB (e.g. "2048") or a percentage of the machine ("20%"). */
  reserve_memory?: string;
  /** "" takes any size; otherwise SIZE:N pairs such as "standard:1,small:1" or "small:2". */
  accepts?: string;
}

export interface RepoChanges {
  /** The GitHub ID the operator reviewed. The server refuses the change if inventory now holds a different repository. */
  github_id?: number | null;
  enabled?: boolean;
  restore_hosted?: boolean;
  workflow_verified?: boolean;
  priority?: number;
  max_slots?: number;
  expected_job_minutes?: number;
  concurrent_jobs?: number;
}

export interface OwnerChanges {
  enabled?: boolean;
  allowance_minutes?: number;
  reserve_minutes?: number;
  hysteresis_minutes?: number;
}

export const api = {
  integrations: () => request("/api/v1/integrations", IntegrationsSchema),
  onboarding: () => request("/api/v1/onboarding", OnboardingSchema),
  state: () => request("/api/v1/state", FleetStateSchema),
  /** Advice only. `days` 0 is this month to date (the controller's default window). */
  recommendations: (days = 0) => request(`/api/v1/recommendations?days=${days}`, RecommendationsSchema),
  comparison: (days: number) => request(`/api/v1/comparison?days=${days}`, ComparisonSchema),
  /** Read-only: memory, CPU and time finished pool jobs used, per job. */
  sizing: (days = 30) => request(`/api/v1/sizing?days=${days}`, SizingSchema),
  discover: () => post("discover", {}, OkSchema),
  connectTailscale: () => post("tailscale-connect", {}, TailscaleConnectSchema, 35_000),
  /** `from` null keeps the controller's default key restriction; "" allows any address. */
  workerBootstrap: (system: WorkerSystem, from: string | null = null) =>
    request(
      `/api/v1/worker-bootstrap?os=${system}${from === null ? "" : `&from=${encodeURIComponent(from)}`}`,
      WorkerBootstrapSchema,
      undefined,
      BOOTSTRAP_TIMEOUT_MS,
    ),
  addWorker: (worker: NewWorker) => post("add-worker", { ...worker }, OkSchema),
  checkMachine: (name: string) => post("check-machine", { name }, CheckMachineSchema, WORKER_CHECK_TIMEOUT_MS),
  enableMachine: ({ name, slots }: { name: string; slots: number }) => post("machine", { name, enabled: true, slots }, OkSchema),
  /** One validated change to a worker; the controller applies all fields or none. */
  setMachine: (name: string, changes: MachineChanges) => post("machine", { name, ...changes }, OkSchema),
  /** The owner's size for one job. The controller refuses small unless its rule suggests it on that architecture. */
  setJobSize: async ({ repo, workflow, job, arch }: { repo: string; workflow: string; job: string; arch: string },
    size: "standard" | "small") => {
    try {
      return await post("job-size", { repo, workflow, job, size, ...(size === "small" ? { arch } : {}) }, OkSchema);
    } catch (error) {
      if (isControllerRefusal(error)) throw error;
      throw new Error("Could not confirm the change. The list below shows the size that applies now.", { cause: error });
    }
  },
  /** Forgets a disabled worker with no runners; the controller refuses one its configuration still names. */
  removeMachine: (name: string) => post("remove-machine", { name }, OkSchema),
  /** value null removes the saved value, so config.toml or the default applies. */
  setRoutingSetting: (key: string, value: string | null) => post("routing-setting", { key, value }, OkSchema),
  invitationCandidates: () => request("/api/v1/collaborator-invitations", InvitationCandidatesSchema),
  previewInvitations: (grants: InvitationSelection[]) =>
    post("collaborator-invitations", { grants }, InvitationPreviewSchema, INVITATIONS_TIMEOUT_MS),
  applyInvitations: async (approved: InvitationPreview) => {
    try {
      const report = await post("collaborator-invitations", { action: "apply", preview: approved.preview },
        InvitationResultsSchema, INVITATIONS_TIMEOUT_MS);
      return validateInvitationResults(approved, report);
    } catch (error) {
      // Any other failure may follow an accepted grant, so it keeps the unconfirmed-result warning.
      if (isControllerRefusal(error)) throw error;
      throw new Error(UNCONFIRMED_INVITATION_RESULT, { cause: error });
    }
  },
  cancelInvitations: (preview: string) =>
    post("collaborator-invitations", { action: "cancel", preview }, OkSchema),
  setRepo: (fullName: string, changes: RepoChanges) => post("repo", { full_name: fullName, ...changes }, RepoSaveSchema),
  /** Read-only on GitHub: verifies the repository ID and CI_RUNNER, then clears a blocked hosted recovery without re-admitting. */
  confirmHosted: (fullName: string, githubId: number | null) =>
    post("repo-confirm-hosted", { full_name: fullName, github_id: githubId }, OkSchema),
  setOwner: (login: string, changes: OwnerChanges) => post("owner", { login, ...changes }, OkSchema),
  resolveAlert: (id: number) => post("alert-resolve", { id }, OkSchema),
  /** Runs the router without applying anything; it reads usage from GitHub and writes no variables. */
  startRoutingPreview: () => post("router-preview", {}, OkSchema),
  routingPreviewStatus: () => request("/api/v1/router-preview", RoutingPreviewStatusSchema),
  approveRunner: (confirmation: string) => post("runner-update", { confirmation }, OkSchema, LIVE_CHECK_TIMEOUT_MS),
  setDryMode: () => post("mode", { live: false }, OkSchema),
  setLiveMode: (confirmation: string) => post("mode", { live: true, confirmation }, OkSchema, LIVE_CHECK_TIMEOUT_MS),
  prioritize: (id: number, prioritized: boolean) => post("priority", { id, prioritized }, OkSchema),
  /** One priority or worker choice for a profile, repository, branch or job. */
  setQueueRule: (rule: { scope: RuleScope; target: string | number; branch?: string },
    change: { prioritized: boolean } | { mode: "any" } | { mode: "prefer" | "only"; machine: string }) =>
    post("queue-rule", { ...rule, ...change }, OkSchema),
  setUsageMode: ({ login, mode }: { login: string; mode: "auto" | "estimate" }) =>
    post("owner", { login, usage_mode: mode }, OkSchema),
  startBilling: (owner: string) => post("github-billing", { owner }, BillingStartSchema),
  startApp: ({ owner, name, organization, visibility }: { owner: string; name: string; organization: boolean; visibility?: "private" | "public" }) =>
    post("github-app", { owner, name, organization, visibility }, AppStartSchema),
  /** A one-time link for a computer the controller cannot reach. The link is shown once and never stored. */
  outboundInvite: (name: string, repos: string[]) => post("outbound/invite", { name, repos }, OutboundInviteSchema),
  /** Approves a waiting request only after the owner compares the four words. The code is returned once. */
  outboundApprove: (request: string) => post("outbound/approve", { request }, OutboundApproveSchema),
  outboundDecline: (request: string) => post("outbound/decline", { request }, OkSchema),
  /** Ends the worker's job; it must be connected again with a new link. */
  outboundRevoke: (name: string) => post("outbound/revoke", { name }, OkSchema),
};
