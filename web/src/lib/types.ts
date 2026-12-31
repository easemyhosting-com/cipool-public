// Runtime schemas for the controller's /api/v1 responses (cipool/setup_status.py, engine snapshot).
// Responses are parsed here once; components trust the inferred types.
import { z } from "zod";

export const ConnectorStatusSchema = z.enum(["connected", "configured", "needs_action", "not_connected", "optional", "planned"]);
export const ConnectorGroupSchema = z.enum(["github", "compute", "observability", "optional"]);
export const ConnectorActionSchema = z
  .enum(["invite", "create_app", "authorize_billing", "add_worker", "configure_runner"])
  .nullable();

export const ConnectorSchema = z.object({
  id: z.string(),
  group: ConnectorGroupSchema,
  name: z.string(),
  status: ConnectorStatusSchema,
  summary: z.string(),
  action: ConnectorActionSchema,
});

export const UsageModeSchema = z.enum(["auto", "estimate"]);
export const UsageSourceSchema = z.enum(["exact", "estimated"]).nullable();

export const GitHubAccountSchema = z.object({
  login: z.string(),
  private_repos: z.number().int(),
  repo_access: z.boolean(),
  app_access: z.boolean().default(false),
  billing_authorized: z.boolean(),
  remaining_minutes: z.number().nullable(),
  // Controllers from before the usage ledger omit these; use the values the controller sends when unknown.
  usage_mode: UsageModeSchema.default("auto"),
  usage_source: UsageSourceSchema.default(null),
  pool_minutes: z.number().default(0),
  pool_saved_usd: z.number().default(0),
  next_action: z.enum(["authorize_billing", "install_app"]).nullable(),
});

export const BillingSetupSchema = z.object({
  owner: z.string().optional(),
  pending: z.boolean().optional(),
  message: z.string().optional(),
  user_code: z.string().optional(),
  verification_url: z.string().url().optional(),
});

export const IntegrationsSchema = z.object({
  integrations: z.array(ConnectorSchema),
  github: z.object({
    configured: z.boolean(),
    slug: z.string(),
    app_owner: z.string().nullable().default(null),
    app_owner_type: z.enum(["user", "organization"]).nullable().default(null),
    install_url: z.string().url().nullable(),
    accounts: z.array(GitHubAccountSchema),
  }),
  billing_setup: BillingSetupSchema.default({}), // older controllers omit the block
});

export const StepStateSchema = z.enum(["done", "active", "todo", "locked"]);
export const OnboardingStepSchema = z.object({
  id: z.string(),
  title: z.string(),
  state: StepStateSchema,
  summary: z.string(),
});
export const AcceptanceCheckSchema = z.object({
  id: z.string(),
  label: z.string(),
  state: z.enum(["done", "todo", "manual"]),
});
export const OnboardingSchema = z.object({
  completed: z.number().int(),
  total: z.number().int(),
  live: z.boolean(),
  steps: z.array(OnboardingStepSchema),
  acceptance: z.array(AcceptanceCheckSchema),
});

export const ConnectionResultSchema = z.enum(["ready", "unreachable", "worker_access", "docker_access", "timed_out"]);
const ContainerRuntimeSchema = z.enum(["", "docker", "colima", "docker_desktop", "podman"]).catch("");
const ConnectionDetailSchema = z.object({
  status: ConnectionResultSchema,
  container_runtime: ContainerRuntimeSchema,
});
/** The controller stores a check as an object; accept a bare status from older controllers. */
const ConnectionPayloadSchema = z.union([
  ConnectionResultSchema,
  ConnectionDetailSchema.transform((c) => c.status),
]);

const flag = z.union([z.number(), z.boolean()]).transform(Number);
// Fields newer than some controllers: missing or null become "" or null.
const text = z.string().nullish().transform((v) => v ?? "");
const time = z.number().nullish().transform((v) => v ?? null);

const TailscaleStateSchema = z.object({
  state: z.enum(["not_installed", "logged_out", "connected", "unknown"]).default("unknown"),
  detail: text,
}).default({ state: "unknown", detail: "" });

export const TailscaleConnectSchema = z.object({
  state: z.enum(["connected", "logged_out", "not_installed", "sidecar"]),
  detail: z.string(),
  login_url: z.string().regex(/^https:\/\/login\.tailscale\.com\/a\/[A-Za-z0-9_-]+$/).nullable(),
});

export const OwnerSchema = z.object({
  login: z.string(),
  enabled: flag,
  allowance_minutes: z.number(),
  reserve_minutes: z.number(),
  token_ok: flag,
  last_target: z.string().nullable().transform((v) => v ?? ""),
  used: z.number().nullable(),
  remaining: z.number().nullable(),
  usage_mode: z.string().nullable().transform((v) => (v === "estimate" ? ("estimate" as const) : ("auto" as const))),
  usage_source: z.string().nullable().transform((v) => (v === "exact" || v === "estimated" ? v : null)),
  estimate_used: z.number().nullable(),
  coverage: z.number().nullable(),
  hosted_usd: z.number().nullable(),
  hosted_minutes: z.number().nullable().default(null),
  hosted_jobs: z.number().int().nullable().default(null),
  unknown_minutes: z.number().nullable().default(null),
  ledger_synced_at: time,
  pool_minutes: z.number().nullable().transform((v) => v ?? 0),
  pool_jobs: z.number().int().nullable().default(null),
  pool_saved_usd: z.number().nullable().transform((v) => v ?? 0),
  account_type: z.string().nullish().transform((v) => (v === "organization" ? ("organization" as const) : ("user" as const))),
  // Routing settings and the latest usage read. Older controllers omit some of these.
  hysteresis_minutes: z.number().default(0),
  reserve: z.number().nullish().transform((v) => v ?? null),
  checked_at: time,
  fail_count: z.number().int().nullish().transform((v) => v ?? 0),
  billing_note: text,
  token_note: text,
  token_kind: text,
});
export const RunnerSchema = z.object({
  name: z.string(), repo: text, state: z.string(), wait_reason: text,
  /** "small" or "standard"; absent from controllers before sizes. stop_reason: why CIPool is removing it, or "". */
  size: z.string().nullish(), stop_reason: z.string().nullish(),
});
export const StuckRunnerSchema = z.object({
  name: z.string(),
  machine: z.string(),
  repo: text,
  state: z.string(),
  reason: z.string(),
  auto_unblock: z.string(),
});
export const HeartbeatSchema = z.object({ ts: z.number(), ok: flag, detail: text });
/** How a worker runs jobs (engine.backend_summary). Older controllers send the stored config string or nothing. */
export const BackendSchema = z.object({
  type: z.enum(["docker_local", "docker_ssh", "kubernetes", "outbound", "unknown"]).catch("unknown"),
  namespace: z.string().nullish().transform((v) => v ?? null),
  measures_headroom: z.boolean().default(true),
});
/** A live figure is null, or absent, when it was not measured: never read it as zero. */
export const LiveUsageSchema = z.object({
  runners: z.record(z.string(), z.object({ memory_mib: z.number().nullable(), cpu: z.number().nullable() })).default({}),
  node: z.array(z.object({
    name: z.string(), cpu_used: z.number().nullable(), cpu_total: z.number().nullable(),
    memory_used_mib: z.number().nullable(), memory_total_mib: z.number().nullable(),
  })).nullable().default(null),
  source: z.object({ pods: z.string(), node: z.string() }),
  errors: z.array(z.string()).default([]),
  at: z.number(),
  stale: z.boolean(),
});
export type LiveUsage = z.infer<typeof LiveUsageSchema>;

export const MachineSchema = z.object({
  name: z.string(),
  node_id: text,
  class: z.enum(["always_on", "opportunistic"]),
  enabled: flag,
  slots: z.number().int(),
  online: flag,
  busy: z.number().int(),
  waiting: z.number().int(),
  backoff_until: z.number().nullable().transform((v) => v ?? 0),
  cpu_cores: z.number().nullable(),
  cpu_load: z.number().nullable(),
  ram_available_mib: z.number().nullable(),
  ram_total_mib: time,
  capacity_checked_at: z.number().nullable(),
  kind: z.string().default("ssh"),
  ssh_user: text,
  os: text,
  arch: text,
  allowed: text,
  docker_mode: text,
  container_runtime: ContainerRuntimeSchema,
  detail: text,
  last_seen: time,
  probe_checked_at: time,
  in_inventory: z.boolean().default(true),
  // Tailscale tags of a discovered peer. `tagged` is false only for a peer without a configured worker tag.
  tags: z.array(z.string()).default([]),
  tagged: z.boolean().default(true),
  reserve_cpus: z.string().default(""),
  reserve_memory: z.string().default(""),
  /** Runner sizes this worker takes at once, e.g. "standard:1,small:1"; "" takes any size (cipool/sizes.py). */
  accepts: z.string().default(""),
  // What placement sees after this worker's reserve, for a sampled worker with placement on; null otherwise.
  fit: z.object({
    cpu_free: z.number(), memory_free_mib: z.number(), cpu_needed: z.number(), memory_needed_mib: z.number(),
    reserve_cpus: z.number(), reserve_memory_mib: z.number(),
    memory_held_mib: z.number().default(0), fits: z.boolean(),
  }).nullish().transform((v) => v ?? null),
  ever_enabled: flag.default(0),
  connection: ConnectionPayloadSchema.nullish().transform((v) => v ?? null),
  runners: z.array(RunnerSchema).default([]),
  // Last live reading of runners and nodes (cipool/liveuse.py); null when nothing reads this worker.
  live_usage: LiveUsageSchema.nullish().transform((v) => v ?? null),
  heartbeat: HeartbeatSchema.nullish().transform((v) => v ?? null),
  failed_probes_1h: z.number().int().default(0),
  silent: z.boolean().default(false),
  stuck_runners: z.array(StuckRunnerSchema).default([]),
  backend: z.unknown().optional().transform((v) => {
    const parsed = BackendSchema.safeParse(v);
    return parsed.success ? parsed.data : null;
  }),
  health_override: text, // JSON object of per-worker health settings, set with `cipool settings set --machine`
});
export const RepoSchema = z.object({
  full_name: z.string(),
  owner: z.string(),
  private: flag,
  archived: flag,
  accessible: flag.default(1),
  enabled: flag,
  priority: z.number().int(),
  max_slots: z.number().int(),
  expected_job_minutes: time,
  concurrent_jobs: time,
  ci_runner: text,
  workflow_verified: flag,
  // An explicit null means "no recovery record"; an omitted field is treated the same way.
  recovery_pending: flag.nullish().transform((value) => value ?? 0),
  recovery_status: z.string().nullish().transform((value) => value ?? ""),
  github_id: z.number().int().nullish().transform((value) => value ?? null),
});
export const RuleScopeSchema = z.enum(["owner", "repo", "branch", "job"]);
/** The worker an operator chose for a job, and the level the choice was made at. */
export const PlacementSchema = z.object({ machine: z.string(), mode: z.enum(["prefer", "only"]), scope: RuleScopeSchema });
/** A choice for a profile, repository or branch. It stays until undone, also while nothing is queued. */
export const QueueRuleSchema = z.object({
  scope: RuleScopeSchema,
  target: z.string(),
  branch: z.string(),
  prioritized: flag,
  machine: z.string(),
  machine_mode: z.enum(["", "prefer", "only"]),
});
export const JobSchema = z.object({
  id: z.number().int(),
  repo: z.string(),
  job_name: z.string().nullable().transform((v) => v ?? ""),
  workflow: z.string().nullable().transform((v) => v ?? ""),
  status: z.string(),
  created_at: z.number(),
  is_fork: flag,
  priority: z.number().nullable(),
  prioritized: flag,
  priority_until: z.number().nullish(),
  pool: z.boolean(),
  can_prioritize: z.boolean(),
  html_url: text,
  runner_name: text,
  started_at: time,
  // Absent on controllers older than this field, and null until the next poll of the job's run.
  head_branch: z.string().nullish().transform((v) => v ?? ""),
  pr_number: z.number().int().positive().nullish().transform((v) => v ?? null),
  // Absent on controllers older than grouped priorities.
  owner: text,
  boost_scope: z.union([RuleScopeSchema, z.literal("")]).default(""),
  placement: PlacementSchema.nullish().transform((v) => v ?? null),
  exact: z.boolean().default(false),
});
export const PlanRowSchema = z.object({
  job_id: z.number().int(),
  action: z.string(),
  machine: z.string().optional(),
  reason: z.string(),
  /** True once the runner of a "spawn" row was started: it is then in a slot, while GitHub still lists the job as queued. */
  launched: z.boolean().optional(),
});
export const AlertSchema = z.object({
  id: z.number().int(),
  ts: z.number(),
  kind: z.string(),
  key: z.string().nullable(),
  detail: z.string().nullable().transform((v) => v ?? ""),
  resolved_at: z.number().nullable(),
});
export const DecisionSchema = z.object({
  id: z.number().int(),
  ts: z.number(),
  owner: text,
  repo: z.string(),
  target: z.string(),
  reason: text,
  applied: flag,
});
export const FinishedJobSchema = z.object({
  repo: z.string(),
  job_name: text,
  conclusion: text,
  created_at: time,
  started_at: time,
  completed_at: time,
  runner_name: text,
  html_url: text,
});
export const TimingSchema = z.object({
  repo: z.string(),
  runner: z.string(),
  jobs: z.number().int().default(0),
  queue_p50: time,
  queue_p90: time,
  run_p50: time,
  run_p90: time,
  failed: z.number().int().default(0),
});
export const HealthSettingSchema = z.object({ value: z.union([z.number(), z.string()]), source: z.string() });
export const LoopSchema = z.object({ ok: z.boolean().optional(), checked_at: time, stale: z.boolean().default(true) });
const figure = z.number().nullish().transform((v) => v ?? null);
/** One service loop's recent cycle times, as the controller measured them. */
export const LoopStatsSchema = z.object({
  cycles: z.number().int().default(0),
  last_s: figure, p50_s: figure, p95_s: figure, max_s: figure, last_cpu_s: figure, p95_cpu_s: figure,
});
/** The controller's own CPU and memory use. Absent on controllers older than this field or before the first publish. */
export const ControllerStatsSchema = z.object({
  age_s: figure,
  rss_mib: figure, peak_rss_mib: figure, cpu_seconds: figure, cpu_percent_since_start: figure,
  threads: figure, db_mib: figure, uptime_s: figure,
  loops: z.record(z.string(), LoopStatsSchema).default({}),
});
export const SignInSchema = z.object({
  signed_in: z.boolean().default(false),
  expires_in_s: time,
  refreshable: z.boolean().default(false),
  refused: z.string().optional(),
});
export const AuthSchema = z.object({
  configured: z.boolean().default(false),
  slug: text,
  owners: z.record(z.string(), SignInSchema).default({}),
  refused: z.string().optional(),
  billing_setup: BillingSetupSchema.default({}),
});

export const LiveReadinessSchema = z.object({
  repository: z.string().nullable(),
  worker: z.string().nullable(),
  checks: z.array(z.object({
    check: z.string(),
    scope: z.string(),
    status: z.string(),
    reason: z.string(),
    required: z.boolean(),
  })),
});

/** A worker that only makes outbound HTTPS calls (cipool/outbound.py). Older controllers omit the block. */
export const OutboundRequestSchema = z.object({
  id: z.string(),
  name: z.string(),
  first: z.boolean(),
  arch: z.string(),
  repos: z.array(z.string()),
  words: z.string(),
  expires_in: z.number(),
});
export const OutboundSchema = z.object({
  enabled: z.boolean().default(false),
  requests: z.array(OutboundRequestSchema).default([]),
  /** Seconds left in each connected worker's session; 0 when it is not connected. */
  workers: z.record(z.string(), z.number()).default({}),
}).default({ enabled: false, requests: [], workers: {} });

export const FleetStateSchema = z.object({
  now: z.number(),
  live: z.boolean(),
  owners: z.array(OwnerSchema),
  pool_saved_usd: z.number().nullish(),
  machines: z.array(MachineSchema),
  tailscale: TailscaleStateSchema,
  // Tailscale tags that mark a discovered peer as a worker (`tailscale_worker_tags`). Empty lists every peer.
  worker_tags: z.array(z.string()).default([]),
  queue: z.array(JobSchema),
  unmonitored_queue: z.array(JobSchema).default([]),
  queue_rules: z.array(QueueRuleSchema).default([]),
  plan: z.array(PlanRowSchema),
  alerts: z.array(AlertSchema),
  freshness_s: z.number(),
  repos: z.array(RepoSchema).default([]),
  live_blocker: text,
  live_confirmation: z.string().nullable().default(null),
  live_readiness: LiveReadinessSchema.nullable().default(null),
  /** New [runner] settings that wait for approval while the pool keeps running with the approved ones. */
  runner_update: z.object({
    changes: z.array(z.object({ key: z.string(), current: z.string(), new: z.string() })),
    confirmation: z.string().min(1),
  }).nullable().default(null),
  plan_checked_at: time,
  fleet_labels: z.array(z.string()).default([]),
  decisions: z.array(DecisionSchema).default([]),
  recent: z.array(FinishedJobSchema).default([]),
  stats: z.array(TimingSchema).default([]),
  stuck_runners: z.array(StuckRunnerSchema).default([]),
  health_settings: z.record(z.string(), HealthSettingSchema).default({}),
  routing_settings: z.record(z.string(), HealthSettingSchema).default({}),
  health: z.object({ ok: z.boolean().default(false), loops: z.record(z.string(), LoopSchema).default({}) }).default({ ok: false, loops: {} }),
  controller: ControllerStatsSchema.nullish().transform((v) => v ?? null),
  placement_enabled: z.boolean().default(false),
  placement: z.object({
    cpus_per_runner: z.number(), memory_mib_per_runner: z.number(), reserve_cpus: z.number(), reserve_memory_mib: z.number(),
  }).nullish().transform((v) => v ?? null),
  usage_ledger_enabled: z.boolean().default(false),
  main_account: text,
  auth: AuthSchema.default({ configured: false, slug: "", owners: {}, billing_setup: {} }),
  outbound: OutboundSchema,
});

export const OkSchema = z.object({ ok: z.literal(true) });
/** POST /api/v1/outbound/invite: a one-time link, shown once. */
export const OutboundInviteSchema = z.object({ ok: z.literal(true), link: z.string().min(1), expires_in: z.number() });
/** POST /api/v1/outbound/approve: the one-time code, shown once. */
export const OutboundApproveSchema = z.object({ ok: z.literal(true), code: z.string().min(1), expires_in: z.number() });
/** A repository save. A disable-and-restore that could not queue automatic recovery reports the manual steps. */
export const RepoSaveSchema = z.object({
  ok: z.literal(true),
  disabled: z.boolean().optional(),
  recovery: z.string().optional(),
  message: z.string().optional(),
});
/** One row of a dry-run router pass (POST /api/v1/router, which never writes to GitHub). */
export const RouterRowSchema = z.object({
  owner: z.string(),
  repo: z.string(),
  target: z.string(),
  reason: text,
  used: z.number().nullable(),
  remaining: z.number().nullable(),
  changed: z.boolean().default(false),
});
export const RouterPreviewSchema = z.array(RouterRowSchema);
export const RoutingPreviewStatusSchema = z.discriminatedUnion("status", [
  z.object({ status: z.enum(["idle", "queued", "running", "failed", "stopped", "stale"]) }),
  z.object({ status: z.literal("complete"), rows: RouterPreviewSchema }),
]);
export const CheckMachineSchema = z.object({
  connection: z.union([
    ConnectionDetailSchema,
    ConnectionResultSchema.transform((status) => ConnectionDetailSchema.parse({ status })),
  ]),
}).transform(({ connection }) => ({ connection: connection.status, container_runtime: connection.container_runtime }));
export const BillingStartSchema = z.object({ url: z.string().url(), code: z.string() });
export const AppStartSchema = z.object({ url: z.string().url(), manifest: z.unknown() });
export const WorkerSystemSchema = z.enum(["linux", "macos"]);
export const WorkerBootstrapSchema = z.object({
  system: WorkerSystemSchema,
  login: z.string(),
  allow_from: z.string(),
  has_key: z.boolean(),
  script: z.string().nullable(),
});

/** GET /api/v1/recommendations: read-only advice from the usage ledger (cipool/recommend.py). */
export const VerdictSchema = z.enum(["pool", "keep_hosted", "already_pool", "insufficient_data"]);
const JobTimingSchema = z.object({
  samples: z.number().int(),
  run_p50_seconds: z.number(),
  run_p90_seconds: z.number(),
  queue_samples: z.number().int(),
  queue_p50_seconds: z.number().nullable(),
  queue_p90_seconds: z.number().nullable(),
  run_max_seconds: z.number().optional(),
  near_runtime_limit: z.number().int().optional(),
  at_runtime_limit: z.number().int().optional(),
});

export const RecommendationSchema = z.object({
  owner: z.string(),
  repo: z.string(),
  workflow: z.string(),
  job: z.string(),
  runs: z.number().int(),
  minutes: z.number(),
  median_minutes: z.number(),
  p90_minutes: z.number(),
  timing: z.object({
    hosted: JobTimingSchema.optional(),
    self_hosted: JobTimingSchema.optional(),
    unknown: JobTimingSchema.optional(),
  }).default({}),
  pool_workers: z.array(JobTimingSchema.extend({ worker: z.string() })).default([]),
  kinds: z.array(z.string()),
  recommendation: VerdictSchema,
  reason: z.string(),
  saved_minutes: z.number(),
  saved_usd: z.number(),
});
export const RecommendationsSchema = z.object({
  window: z.object({ start: z.number(), end: z.number(), days: z.number().int(), label: z.string() }),
  settings: z.object({ max_pool_minutes: z.number(), min_runs: z.number(), lookback_days: z.number() }),
  recommendations: z.array(RecommendationSchema),
  totals: z.object({
    saved_minutes: z.number(),
    saved_usd: z.number(),
    candidates: z.number().int(),
    unattributed_jobs: z.number().int(),
    unattributed_minutes: z.number(),
  }),
  owners: z.array(z.object({
    owner: z.string(),
    allowance_minutes: z.number(),
    remaining_minutes: z.number().nullable(),
    ledger_synced_at: z.number().nullable().optional(),
    latest_timed_job_at: z.number().nullable().optional(),
  })),
});

const ComparisonSideSchema = z.object({
  runs: z.number().int(),
  run_p50_seconds: z.number().nullable(),
});
/** GET /api/v1/sizing: what finished pool jobs used, per job (cipool/sizing.py). null: no run measured it. */
const FigureSchema = z.object({ samples: z.number().int(), p50: z.number(), p95: z.number(), max: z.number() })
  .nullish().transform((v) => v ?? null);
export const SIZING_FIGURES = ["duration_s", "queue_s", "start_s", "peak_mib", "working_mib", "shmem_mib", "cpu_s",
  "avg_cores", "throttled_pct", "swap_mib", "memory_stall_pct", "limit_hits", "setup_s", "containers_s", "checkout_s", "cache_s"] as const;
export const SizingJobSchema = z.object({
  repo: z.string(),
  workflow: z.string(),
  job: z.string(),
  arch: z.string(),
  workspace: z.string(),
  runs: z.number().int(),
  measured: z.number().int(),
  not_reported: z.number().int(),
  failed: z.number().int(),
  oom_runs: z.number().int().nullable(),
  near_limit_runs: z.number().int().nullable(),
  limit_mib: z.number().nullable(),
  cpu_limit: z.number().nullable(),
  last_at: z.number().nullable(),
  figures: z.object(Object.fromEntries(SIZING_FIGURES.map((k) => [k, FigureSchema])) as
    Record<(typeof SIZING_FIGURES)[number], typeof FigureSchema>),
});
export const SizingSchema = z.object({
  window: z.object({ start: z.number(), end: z.number(), days: z.number().int() }),
  jobs: z.array(SizingJobSchema.extend({
    /** Present only with [sizes] enabled. */
    suggestion: z.object({ size: z.enum(["standard", "small"]), reason: z.string() }).optional(),
    approved: z.enum(["standard", "small"]).optional(),
    /** The architecture small was approved for, also on the rows of the job's other architectures. */
    approved_arch: z.string().nullish(),
    reverted: z.object({ at: z.number(), reason: z.string() }).nullish().transform((v) => v ?? null),
  })),
  sizes: z.object({
    enabled: z.boolean(), small_cpus: z.number(), small_memory_mib: z.number(),
    standard_cpus: z.number(), standard_memory_mib: z.number(),
  }).optional(),
});
export type SizingJob = z.infer<typeof SizingSchema>["jobs"][number];
export type Figure = SizingJob["figures"]["peak_mib"];

export const ComparisonSchema = z.object({
  jobs: z.array(z.object({
    repo: z.string(),
    workflow: z.string(),
    job: z.string(),
    hosted: ComparisonSideSchema,
    pool: ComparisonSideSchema,
    workers: z.array(z.object({ worker: z.string(), timed_runs: z.number().int(), run_p50_seconds: z.number() })).default([]),
    saving_basis: z.enum(["hosted median", "pool time"]).nullable(),
    saved_minutes: z.number(),
    saved_usd: z.number(),
  })),
  totals: z.object({
    saved_minutes: z.number(),
    saved_usd: z.number(),
    pool_runs_priced_from_pool_time: z.number().int(),
    extra_run_minutes: z.number().nullable(),
  }),
});

export type LoopStats = z.infer<typeof LoopStatsSchema>;
export type ControllerStats = z.infer<typeof ControllerStatsSchema>;
export type ConnectorStatus = z.infer<typeof ConnectorStatusSchema>;
export type ConnectorGroup = z.infer<typeof ConnectorGroupSchema>;
export type ConnectorAction = z.infer<typeof ConnectorActionSchema>;
export type Connector = z.infer<typeof ConnectorSchema>;
export type GitHubAccount = z.infer<typeof GitHubAccountSchema>;
export type BillingSetup = z.infer<typeof BillingSetupSchema>;
export type IntegrationsResponse = z.infer<typeof IntegrationsSchema>;
export type StepState = z.infer<typeof StepStateSchema>;
export type OnboardingStep = z.infer<typeof OnboardingStepSchema>;
export type AcceptanceCheck = z.infer<typeof AcceptanceCheckSchema>;
export type OnboardingResponse = z.infer<typeof OnboardingSchema>;
export type ContainerRuntime = z.infer<typeof ContainerRuntimeSchema>;
export type ConnectionResult = z.infer<typeof ConnectionResultSchema>;
export type WorkerSystem = z.infer<typeof WorkerSystemSchema>;
export type WorkerBootstrap = z.infer<typeof WorkerBootstrapSchema>;
export type UsageMode = z.infer<typeof UsageModeSchema>;
export type Owner = z.infer<typeof OwnerSchema>;
export type Machine = z.infer<typeof MachineSchema>;
export type Repo = z.infer<typeof RepoSchema>;
export type StuckRunner = z.infer<typeof StuckRunnerSchema>;
export type Job = z.infer<typeof JobSchema>;
export type RuleScope = z.infer<typeof RuleScopeSchema>;
export type Placement = z.infer<typeof PlacementSchema>;
export type QueueRule = z.infer<typeof QueueRuleSchema>;
export type Comparison = z.infer<typeof ComparisonSchema>;
export type PlanRow = z.infer<typeof PlanRowSchema>;
export type Alert = z.infer<typeof AlertSchema>;
export type FleetState = z.infer<typeof FleetStateSchema>;
export type RouterRow = z.infer<typeof RouterRowSchema>;
export type Decision = z.infer<typeof DecisionSchema>;
export type FinishedJob = z.infer<typeof FinishedJobSchema>;
export type Timing = z.infer<typeof TimingSchema>;
export type Verdict = z.infer<typeof VerdictSchema>;
export type Recommendation = z.infer<typeof RecommendationSchema>;
export type Recommendations = z.infer<typeof RecommendationsSchema>;
export type SignIn = z.infer<typeof SignInSchema>;
export type OutboundRequest = z.infer<typeof OutboundRequestSchema>;
export type Outbound = z.infer<typeof OutboundSchema>;
