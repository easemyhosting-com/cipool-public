// Typed builders for unit tests. Values are synthetic.
import type { Job, Machine, Owner, Repo } from "@/lib/types";

export const owner = (over: Partial<Owner> = {}): Owner => ({
  login: "acme", enabled: 1, allowance_minutes: 2000, reserve_minutes: 200, token_ok: 1, last_target: "", used: 500, remaining: 1500,
  usage_mode: "auto", usage_source: "exact", estimate_used: null, coverage: null, hosted_usd: null,
  hosted_minutes: null, hosted_jobs: null, unknown_minutes: null, ledger_synced_at: null,
  pool_minutes: 0, pool_jobs: null, pool_saved_usd: 0,
  account_type: "user", hysteresis_minutes: 100, reserve: 200, checked_at: 1000, fail_count: 0, billing_note: "", token_note: "",
  token_kind: "app", ...over,
});

export const machine = (over: Partial<Machine> = {}): Machine => ({
  name: "box", node_id: "", class: "always_on", enabled: 1, slots: 4, online: 1, busy: 1, waiting: 1, backoff_until: 0,
  cpu_cores: 8, cpu_load: 2.5, ram_available_mib: 6144, ram_total_mib: 16384, capacity_checked_at: 1000, kind: "manual", ssh_user: "cipool",
  os: "linux", arch: "x64", allowed: "", docker_mode: "rootless", container_runtime: "", detail: "", last_seen: 1000, probe_checked_at: 1000,
  in_inventory: true, tags: [], tagged: true, reserve_cpus: "", reserve_memory: "", accepts: "", fit: null, ever_enabled: 1, connection: null, runners: [], live_usage: null, heartbeat: null, failed_probes_1h: 0, silent: false, stuck_runners: [], health_override: "", backend: null,
  ...over,
});

export const job = (over: Partial<Job> = {}): Job => ({
  id: 1, repo: "acme/api", job_name: "test", workflow: "CI", status: "queued", created_at: 0, is_fork: 0,
  priority: 5, prioritized: 0, pool: true, can_prioritize: true, html_url: "", runner_name: "", started_at: null, head_branch: "", pr_number: null,
  owner: "acme", boost_scope: "", placement: null, exact: false, ...over,
});

export const repo = (over: Partial<Repo> = {}): Repo => ({
  github_id: 1, full_name: "acme/api", owner: "acme", private: 1, archived: 0, accessible: 1, enabled: 1, priority: 5, max_slots: 0,
  expected_job_minutes: 6, concurrent_jobs: 1, ci_runner: '["self-hosted", "fleet"]', workflow_verified: 1,
  recovery_pending: 0, recovery_status: "", ...over,
});
