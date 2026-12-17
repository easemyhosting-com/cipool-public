// Grouping and wording for the Recommendations screen (GET /api/v1/recommendations). Advice only.
import type { Recommendation, Recommendations, Verdict } from "./types";

export const VERDICTS: { id: Verdict; title: string; empty: string }[] = [
  { id: "pool", title: "Move to the pool", empty: "No job is small enough for the pool yet." },
  { id: "keep_hosted", title: "Keep hosted", empty: "No job needs to stay on GitHub-hosted runners." },
  { id: "already_pool", title: "Already on the pool", empty: "No job ran only on the pool in this window." },
  { id: "insufficient_data", title: "Not enough data", empty: "Every job has enough runs to judge." },
];

export interface AccountAdvice {
  owner: string;
  allowance: number | null;
  remaining: number | null;
  ledgerSyncedAt?: number | null;
  latestTimedJobAt?: number | null;
  saved_minutes: number;
  saved_usd: number;
  groups: Record<Verdict, Recommendation[]>;
}

/** One entry per account the controller reported, plus any account seen only in job history. */
export function byAccount(r: Recommendations): AccountAdvice[] {
  const accounts = new Map<string, AccountAdvice>();
  const entry = (owner: string, allowance: number | null = null, remaining: number | null = null) => {
    let a = accounts.get(owner);
    if (!a) {
      a = { owner, allowance, remaining, saved_minutes: 0, saved_usd: 0,
        groups: { pool: [], keep_hosted: [], already_pool: [], insufficient_data: [] } };
      accounts.set(owner, a);
    }
    return a;
  };
  for (const o of r.owners) {
    const account = entry(o.owner, o.allowance_minutes, o.remaining_minutes);
    account.ledgerSyncedAt = o.ledger_synced_at;
    account.latestTimedJobAt = o.latest_timed_job_at;
  }
  for (const rec of r.recommendations) {
    const a = entry(rec.owner);
    a.groups[rec.recommendation].push(rec); // the controller already orders rows, largest saving first
    a.saved_minutes += rec.saved_minutes;
    a.saved_usd += rec.saved_usd;
  }
  return [...accounts.values()];
}

/** What the owner changes in the workflow file. CIPool never edits it. */
export function advice(rec: Recommendation): string {
  switch (rec.recommendation) {
    case "pool":
      return `In workflow “${rec.workflow}”, set job “${rec.job}” to read \`CI_RUNNER\` in \`runs-on\`. ` +
        "`cipool workflow patch <file>` shows the change; add `--write` to save it.";
    case "keep_hosted":
      return `Leave \`runs-on\` as it is: ${rec.reason}.`;
    case "already_pool":
      if (rec.timing.self_hosted?.at_runtime_limit || rec.timing.self_hosted?.near_runtime_limit) {
        return "Review worker capacity and the workflow timeout.";
      }
      return "No change needed.";
    case "insufficient_data":
      return `Wait for more runs before deciding (${rec.reason}).`;
  }
}

export const KIND_LABEL: Record<string, string> = {
  linux: "Linux", linux_slim: "Linux slim", linux_arm: "Linux Arm", windows: "Windows", macos: "macOS",
  pool: "Pool", self_hosted: "Self-hosted", unknown: "Unknown",
};

export const usd = (n: number) => `$${n.toFixed(2)}`;
