"use client";
import { useRef, useState } from "react";
import { Button } from "@/components/Button";
import { Fact, FeedbackLine, INPUT, isValidNumber, ModeNote, NumberField, PAGE, useAction } from "@/components/Operations";
import { Banner, PageHeader } from "@/components/PageHeader";
import { StatusPill } from "@/components/StatusPill";
import { api, type RepoChanges } from "@/lib/api";
import { repoBlocker, route } from "@/lib/operations";
import type { FleetState, Repo } from "@/lib/types";
import { usePoll } from "@/lib/usePoll";
import { CollaboratorInvitations } from "./CollaboratorInvitations";

type Action = ReturnType<typeof useAction>;
const PER_ACCOUNT = 15;

const CAPS = [
  { key: "priority", label: "Priority", min: 0, max: 9, hint: "9 dispatches first" },
  { key: "max_slots", label: "Max slots", min: 0, max: 64, hint: "0 means no cap" },
  { key: "expected_job_minutes", label: "Expected minutes", min: 1, max: 600, hint: "Minutes per job" },
  { key: "concurrent_jobs", label: "Concurrent jobs", min: 1, max: 64, hint: "Jobs at once" },
] as const;

function Caps({ repo, reviewedId, action }: { repo: Repo; reviewedId: number | null; action: Action }) {
  const initial = Object.fromEntries(CAPS.map((c) => [c.key, repo[c.key] === null ? "" : String(repo[c.key])]));
  const [values, setValues] = useState<Record<string, string>>(initial);
  const valid = CAPS.every((c) => isValidNumber(values[c.key] ?? "", c.min, c.max));
  const changes: RepoChanges = {};
  for (const c of CAPS) if (values[c.key] !== initial[c.key]) changes[c.key] = Number(values[c.key]);
  const dirty = Object.keys(changes).length > 0;
  const key = `caps:${repo.full_name}`;

  return (
    <form className="grid grid-cols-2 gap-3 border-t border-line pt-3 sm:grid-cols-4"
      onSubmit={(e) => {
        e.preventDefault();
        if (valid && dirty) void action.run(key, `Saved priority and caps for ${repo.full_name}.`,
          () => api.setRepo(repo.full_name, { ...changes, github_id: reviewedId }));
      }}>
      {CAPS.map((c) => (
        <NumberField key={c.key} label={c.label} min={c.min} max={c.max} hint={c.hint} value={values[c.key] ?? ""}
          onChange={(v) => setValues((old) => ({ ...old, [c.key]: v }))} />
      ))}
      <p className="col-span-2 text-xs text-slate sm:col-span-4">
        The router keeps at least concurrent jobs × expected minutes of hosted time in the account&apos;s reserve.
      </p>
      <div className="col-span-2 sm:col-span-4">
        <Button type="submit" size="sm" variant="primary" disabled={!valid || !dirty || action.pending !== null}>
          {action.pending === key ? "Saving…" : "Save priority and caps"}
        </Button>
      </div>
    </form>
  );
}

/** The GitHub ID the operator first saw for each repository on this page. Actions send it, so a replacement that
 * appears under the same name is refused until the page is refreshed and the operator sees it. */
function RepoRow({ repo, fleetLabels, action, reviewedIds }: { repo: Repo; fleetLabels: string[]; action: Action;
  reviewedIds: Map<string, number | null> }) {
  if (!reviewedIds.has(repo.full_name)) reviewedIds.set(repo.full_name, repo.github_id);
  const reviewedId = reviewedIds.get(repo.full_name) ?? null;
  const blocker = repoBlocker(repo);
  const canToggle = !blocker || repo.enabled === 1; // disabling is always allowed
  const target = route(repo, fleetLabels);
  const verificationAction = repo.workflow_verified ? "Revoke workflow verification" : "Verify workflow";
  return (
    <li className="flex flex-col gap-3 border-t border-line py-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="mr-1 text-sm font-semibold break-all">{repo.full_name}</h3>
        <StatusPill tone={repo.enabled ? "ok" : "neutral"}>{repo.enabled ? "Enabled" : "Disabled"}</StatusPill>
        <StatusPill tone={repo.private ? "neutral" : "warn"}>{repo.private ? "Private" : "Public"}</StatusPill>
        {repo.archived ? <StatusPill tone="warn">Archived</StatusPill> : null}
        <StatusPill tone={repo.workflow_verified ? "ok" : "warn"}>{repo.workflow_verified ? "Workflow verified" : "Workflow not verified"}</StatusPill>
      </div>
      <dl className="grid grid-cols-2 gap-x-6 gap-y-2.5 sm:grid-cols-5">
        <Fact term="CI_RUNNER">
          {target}
          {repo.ci_runner ? <span className="block truncate font-mono text-[11px] text-slate" title={repo.ci_runner}>{repo.ci_runner}</span> : null}
        </Fact>
        <Fact term="Priority"><span className="font-mono">{repo.priority}</span></Fact>
        <Fact term="Max slots">{repo.max_slots ? <span className="font-mono">{repo.max_slots}</span> : "No cap"}</Fact>
        <Fact term="Expected minutes"><span className="font-mono">{repo.expected_job_minutes ?? "–"}</span></Fact>
        <Fact term="Concurrent jobs"><span className="font-mono">{repo.concurrent_jobs ?? "–"}</span></Fact>
      </dl>
      {blocker ? <p className="text-[13px] text-slate">{blocker}</p> : null}
      {!blocker && !repo.workflow_verified ? (
        <p className="text-[13px] text-slate">
          Review this repository&apos;s workflows before verifying them. Routing and pool dispatch require verification.
        </p>
      ) : null}
      {target === "Pool" ? (
        <p className="text-[13px] text-slate">
          Finish or cancel already queued pool jobs separately. Restore hosted records a recovery request;
          automatic recovery requires live mode and a matching CIPool managed write.
        </p>
      ) : null}
      <div className="flex flex-wrap items-center gap-3">
        {canToggle ? (
          <Button size="sm" variant={repo.enabled ? "secondary" : "primary"} disabled={action.pending !== null}
            aria-label={`${repo.enabled ? "Disable" : "Enable"} ${repo.full_name}`}
            onClick={() => void action.run(`enable:${repo.full_name}`, `${repo.full_name} ${repo.enabled ? "disabled" : "enabled"}.`,
              () => api.setRepo(repo.full_name, { enabled: !repo.enabled, github_id: reviewedId }))}>
            {repo.enabled ? "Disable" : "Enable"}
          </Button>
        ) : null}
        {/* The fleet label may already be gone, so the button is always offered. The server accepts the restore only when
            CIPool has a recorded CI_RUNNER write for this repository and otherwise returns the manual steps. */}
        <Button size="sm" variant="secondary" disabled={action.pending !== null}
          aria-label={`${repo.enabled ? "Disable and restore hosted" : "Restore hosted"} for ${repo.full_name}`}
          onClick={() => void action.run(`restore:${repo.full_name}`,
            // The server reports when no automatic write could be queued; show its manual steps, not a generic success.
            (result) => result.recovery === "manual" && result.message
              ? `${repo.full_name} disabled. ${result.message}`
              : `${repo.full_name} disabled. Hosted recovery is queued for manual confirmation: set CI_RUNNER to the JSON string "ubuntu-latest" in GitHub, then use Confirm hosted.`,
            () => api.setRepo(repo.full_name, { enabled: false, restore_hosted: true, github_id: reviewedId }))}>
          {repo.enabled ? "Disable and restore hosted" : "Restore hosted"}
        </Button>
        {repo.recovery_pending ? (
          <Button size="sm" variant="secondary" disabled={action.pending !== null}
            aria-label={`Confirm hosted for ${repo.full_name}`}
            onClick={() => void action.run(`confirm:${repo.full_name}`,
              `${repo.full_name}: hosted recovery confirmed.`,
              () => api.confirmHosted(repo.full_name, reviewedId))}>
            Confirm hosted
          </Button>
        ) : null}
        {!blocker ? (
          <Button size="sm" variant="secondary" disabled={action.pending !== null}
            aria-label={`${verificationAction} for ${repo.full_name}`}
            onClick={() => void action.run(`verify:${repo.full_name}`,
              repo.workflow_verified ? `Workflow verification revoked for ${repo.full_name}.` : `Workflow verified for ${repo.full_name}.`,
              () => api.setRepo(repo.full_name, { workflow_verified: !repo.workflow_verified, github_id: reviewedId }))}>
            {verificationAction}
          </Button>
        ) : null}
      </div>
      {!blocker ? (
        <details>
          <summary className="w-fit cursor-pointer rounded-md text-[13px] font-medium">Edit priority and caps</summary>
          {/* Keyed by the identity too: a replacement repository under the same name starts with a fresh draft. */}
          <Caps key={`${reviewedId ?? ""}|${CAPS.map((c) => repo[c.key]).join("|")}`} repo={repo} reviewedId={reviewedId} action={action} />
        </details>
      ) : null}
    </li>
  );
}

function accounts(data: FleetState) {
  const known = new Map(data.owners.map((o) => [o.login, o]));
  const logins = [...new Set([...data.owners.map((o) => o.login), ...data.repos.map((r) => r.owner)])];
  return logins.map((login) => ({ login, owner: known.get(login), repos: data.repos.filter((r) => r.owner === login) }));
}

export default function RepositoriesPage() {
  const reviewedIds = useRef(new Map<string, number | null>());
  const { data, error, loading, refresh } = usePoll(api.state);
  const action = useAction(data?.live ?? false, refresh);
  const [query, setQuery] = useState("");
  const [limits, setLimits] = useState<Record<string, number>>({});
  const q = query.trim().toLowerCase();

  return (
    <div className={PAGE}>
      <PageHeader
        title="Repositories"
        description="Private repositories from each connected account. Enable one, then set its priority and slot cap."
        actions={
          <label className="flex w-full flex-col sm:w-64">
            <span className="sr-only">Search repositories</span>
            <input type="search" value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search repositories" className={`${INPUT} font-sans`} />
          </label>
        }
      />
      {data ? <ModeNote live={data.live} blocker={data.live_blocker} /> : null}
      {error ? <Banner tone="error">Could not load repositories: {error}</Banner> : null}
      {loading && !data ? <p className="text-sm text-slate">Loading repositories…</p> : null}
      <FeedbackLine feedback={action.feedback} />
      <CollaboratorInvitations accountConfigured={!!data?.main_account} />
      {data && !data.repos.length ? (
        <p className="border-t border-line py-4 text-[13px] text-slate">
          No repositories yet. Install the GitHub App on an account, choose its private repositories, then refresh the inventory.
        </p>
      ) : null}
      {data
        ? accounts(data).map(({ login, owner, repos }) => {
            const matching = q ? repos.filter((r) => r.full_name.toLowerCase().includes(q) || login.toLowerCase().includes(q)) : repos;
            if (!matching.length) return null;
            const limit = limits[login] ?? PER_ACCOUNT;
            return (
              <section key={login} aria-labelledby={`account-${login}`}>
                <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1 pb-2">
                  <h2 id={`account-${login}`} className="text-lg font-semibold tracking-[-0.015em]">{login}</h2>
                  <span className="text-[13px] text-slate">
                    {owner?.account_type === "organization" ? "Organization" : "Personal account"} · {matching.length} {matching.length === 1 ? "repository" : "repositories"}
                    {owner && !owner.enabled ? " · Account disabled" : ""}
                    {owner && !owner.token_ok ? " · Repository access needs attention" : ""}
                  </span>
                </div>
                <ul>
                  {matching.slice(0, limit).map((r) => <RepoRow key={r.full_name} repo={r} fleetLabels={data.fleet_labels} action={action} reviewedIds={reviewedIds.current} />)}
                </ul>
                {matching.length > limit ? (
                  <Button size="sm" onClick={() => setLimits((old) => ({ ...old, [login]: limit + PER_ACCOUNT }))}>
                    Show more from {login}
                  </Button>
                ) : null}
              </section>
            );
          })
        : null}
      {data && q && !data.repos.some((r) => r.full_name.toLowerCase().includes(q) || r.owner.toLowerCase().includes(q)) ? (
        <p className="text-[13px] text-slate">No repositories match your search.</p>
      ) : null}
    </div>
  );
}
