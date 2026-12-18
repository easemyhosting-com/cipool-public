"use client";
import { useState } from "react";
import { Button } from "@/components/Button";
import { DeviceCode } from "@/components/GitHubPanel";
import { Fact, FeedbackLine, isValidNumber, ModeNote, NumberField, PAGE, useAction } from "@/components/Operations";
import { Banner, PageHeader } from "@/components/PageHeader";
import { StatusPill } from "@/components/StatusPill";
import { PermissionDisclosure } from "@/components/PermissionDisclosure";
import { api, type OwnerChanges } from "@/lib/api";
import { effectiveReserve, installUrl, targetLabel, usageAccess } from "@/lib/operations";
import { age } from "@/lib/overview";
import type { FleetState, Owner } from "@/lib/types";
import { usePoll } from "@/lib/usePoll";

type Action = ReturnType<typeof useAction>;
type Device = { owner: string; code: string; url: string };

const LIMITS = [
  { key: "allowance_minutes", label: "Allowance", hint: "Hosted minutes in the plan" },
  { key: "reserve_minutes", label: "Reserve", hint: "Switch to the pool below this" },
  { key: "hysteresis_minutes", label: "Hysteresis", hint: "Margin before switching back" },
] as const;

const minutes = (n: number | null) => (n === null ? "–" : Math.round(n).toLocaleString("en"));

function Limits({ owner, action }: { owner: Owner; action: Action }) {
  const initial = Object.fromEntries(LIMITS.map((l) => [l.key, String(owner[l.key])]));
  const [values, setValues] = useState<Record<string, string>>(initial);
  const valid = LIMITS.every((l) => isValidNumber(values[l.key] ?? "", 0, 1000000));
  const changes: OwnerChanges = {};
  for (const l of LIMITS) if (values[l.key] !== initial[l.key]) changes[l.key] = Number(values[l.key]);
  const dirty = Object.keys(changes).length > 0;
  const key = `limits:${owner.login}`;
  return (
    <form className="grid grid-cols-2 gap-3 border-t border-line pt-3 sm:grid-cols-3"
      onSubmit={(e) => {
        e.preventDefault();
        if (valid && dirty) void action.run(key, `Saved allowance, reserve and hysteresis for ${owner.login}.`, () => api.setOwner(owner.login, changes));
      }}>
      {LIMITS.map((l) => (
        <NumberField key={l.key} label={`${l.label} (min)`} min={0} max={1000000} hint={l.hint} value={values[l.key] ?? ""}
          onChange={(v) => setValues((old) => ({ ...old, [l.key]: v }))} />
      ))}
      <p className="col-span-2 text-xs text-slate sm:col-span-3">
        The router moves this account&apos;s enabled repositories to the pool when fewer than reserve minutes remain, and back
        to hosted once more than reserve plus hysteresis remain.
      </p>
      <div className="col-span-2 sm:col-span-3">
        <Button type="submit" size="sm" variant="primary" disabled={!valid || !dirty || action.pending !== null}>
          {action.pending === key ? "Saving…" : "Save limits"}
        </Button>
      </div>
    </form>
  );
}

function SignInNote({ owner, state, device, onStart, busy }: {
  owner: Owner; state: FleetState; device: Device | null; onStart: () => void; busy: boolean;
}) {
  if (owner.account_type === "organization") {
    return (
      <p className="text-[13px] leading-5 text-slate">
        Organizations never sign in. CIPool reads this organization&apos;s usage with the App installation, so an
        organization owner must accept the App&apos;s <span className="text-ink">Organization Administration (read)</span>{" "}
        permission. Until then usage reads fail and routing for this account holds.
      </p>
    );
  }
  if (owner.usage_mode === "estimate") {
    return <p className="text-[13px] text-slate">Usage is estimated from job history, so this account doesn&apos;t sign in.</p>;
  }
  const setup = state.auth.billing_setup;
  const mine = setup.owner === owner.login;
  const signIn = state.auth.owners[owner.login];
  const display = setup.user_code && setup.verification_url
    ? { owner: owner.login, code: setup.user_code, url: setup.verification_url }
    : device?.owner === owner.login ? device : null;
  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-3">
        {state.auth.configured ? (
          <>
            <Button size="sm" variant={signIn?.signed_in ? "secondary" : "primary"} disabled={busy || Boolean(setup.pending)} onClick={onStart}>
              {signIn?.signed_in ? "Sign in again" : "Allow usage read"}
            </Button>
            <PermissionDisclosure kind="billing" />
            <span className="text-xs text-slate">
              Read-only: the account owner approves a device code on GitHub. It cannot change billing or plans.
            </span>
          </>
        ) : (
          <span className="text-[13px] text-slate">The usage sign-in needs the GitHub App. Create it from Get started.</span>
        )}
      </div>
      {mine && setup.pending && display ? (
        <DeviceCode {...display} />
      ) : null}
      {mine && setup.pending && !display ? (
        <p role="status" className="text-[13px] text-slate">Waiting for GitHub approval for {owner.login}.</p>
      ) : null}
      {mine && !setup.pending && setup.message ? <p role="status" className="text-[13px] text-slate">{setup.message}</p> : null}
    </div>
  );
}

function AccountSection({ owner, state, action, device, startSignIn }: {
  owner: Owner; state: FleetState; action: Action; device: Device | null; startSignIn: (login: string) => void;
}) {
  const access = usageAccess(owner, state.auth.owners[owner.login]);
  const reserve = effectiveReserve(owner);
  const near = owner.remaining !== null && owner.remaining <= reserve;
  const fraction = owner.used !== null && owner.allowance_minutes > 0 ? Math.min(1, owner.used / owner.allowance_minutes) : null;
  const repos = state.repos.filter((r) => r.owner === owner.login);
  const enabled = repos.filter((r) => r.enabled).length;
  const busy = action.pending !== null;
  const id = `account-${owner.login}`;

  return (
    <section aria-labelledby={id} className="flex flex-col gap-3 border-t border-line py-5">
      <div className="flex flex-wrap items-center gap-2">
        <h2 id={id} className="mr-1 text-lg font-semibold tracking-[-0.015em]">{owner.login}</h2>
        <StatusPill tone="neutral">{owner.account_type === "organization" ? "Organization" : "Personal account"}</StatusPill>
        <StatusPill tone={owner.enabled ? "ok" : "neutral"}>{owner.enabled ? "Enabled" : "Disabled"}</StatusPill>
        <StatusPill tone={owner.token_ok ? "ok" : "warn"}>{owner.token_ok ? "Repository access works" : "Repository access needs attention"}</StatusPill>
        <StatusPill tone={access.tone}>{access.label}</StatusPill>
      </div>

      <div className="flex flex-col gap-1.5">
        <div className="flex flex-wrap items-baseline gap-x-2 text-[13px]">
          <span className="tabular font-mono text-[15px] font-medium">{minutes(owner.used)}</span>
          <span className="text-slate">of {minutes(owner.allowance_minutes)} min account usage ·</span>
          <span className={`tabular font-mono ${near ? "text-warn" : ""}`}>{minutes(owner.remaining)}</span>
          <span className={near ? "text-warn" : "text-slate"}>min left{near ? " · at or below reserve" : ""}</span>
        </div>
        {fraction !== null ? (
          <div role="meter" aria-label={`${owner.login} allowance used`} aria-valuemin={0} aria-valuemax={owner.allowance_minutes}
            aria-valuenow={Math.min(owner.used ?? 0, owner.allowance_minutes)} className="h-1.5 max-w-[560px] overflow-hidden rounded-full bg-fog">
            <div className={`h-full rounded-full ${near ? "bg-orange" : "bg-green"}`} style={{ width: `${fraction * 100}%` }} />
          </div>
        ) : null}
        <p className="text-[12px] leading-5 text-slate">
          {owner.usage_source === "estimated"
            ? "Account usage is estimated from the private repository job history CIPool can see."
            : owner.usage_source === "exact"
              ? "Account usage comes from GitHub billing; public repositories are excluded when identifiable, but some billing items may not name a repository."
              : "No current account usage reading is available."}
        </p>
      </div>

      <div className="flex flex-wrap items-baseline gap-x-5 gap-y-1 text-[13px] text-slate" aria-label="Private repository job history this month">
        <span className="font-medium text-ink">Private repo job history this month:</span>
        {owner.hosted_jobs === null || (owner.ledger_synced_at === null &&
          !owner.hosted_jobs && !owner.pool_jobs && !owner.unknown_minutes)
          ? <span>No collected totals yet</span>
          : <>
            <span><span className="font-mono">{minutes(owner.hosted_minutes)}</span> weighted hosted min across {minutes(owner.hosted_jobs)} jobs</span>
            <span><span className="font-mono">{minutes(owner.pool_minutes)}</span> min on pool across {minutes(owner.pool_jobs)} jobs</span>
            {owner.unknown_minutes ? <span>{minutes(owner.unknown_minutes)} min on unclassified runners</span> : null}
            {owner.ledger_synced_at === null ? <span>Collection coverage is unverified.</span> : null}
          </>}
        <span>Completed jobs from accessible private repos; totals can lag collection.</span>
      </div>

      <dl className="grid grid-cols-2 gap-x-6 gap-y-2.5 sm:grid-cols-5">
        <Fact term="Current target">{targetLabel(owner.last_target)}</Fact>
        <Fact term="Reserve">
          <span className="font-mono">{minutes(reserve)}</span> min
          {reserve > owner.reserve_minutes ? <span className="block text-[11px] text-slate">Raised by repository load</span> : null}
        </Fact>
        <Fact term="Hysteresis"><span className="font-mono">{minutes(owner.hysteresis_minutes)}</span> min</Fact>
        <Fact term="Usage checked">{owner.checked_at ? `${age(state.now - owner.checked_at)} ago` : "Never"}</Fact>
        <Fact term="Repositories">{enabled} of {repos.length} enabled</Fact>
      </dl>

      {owner.billing_note ? <p className="rounded-lg bg-warn-wash px-3 py-2 text-[13px] text-warn">{owner.billing_note}</p> : null}
      {!owner.billing_note && owner.fail_count ? (
        <p className="text-[13px] text-warn">{owner.fail_count} recent usage {owner.fail_count === 1 ? "read" : "reads"} failed. Routing keeps the last good target.</p>
      ) : null}
      {!owner.token_ok && owner.token_note ? <p className="text-[13px] text-warn">{owner.token_note}</p> : null}

      <SignInNote owner={owner} state={state} device={device} busy={busy} onStart={() => startSignIn(owner.login)} />

      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" disabled={busy} aria-label={`${owner.enabled ? "Disable" : "Enable"} ${owner.login}`}
          onClick={() => void action.run(`enable:${owner.login}`, `${owner.login} ${owner.enabled ? "disabled: its repositories stop routing" : "enabled"}.`,
            () => api.setOwner(owner.login, { enabled: !owner.enabled }))}>
          {owner.enabled ? "Disable account" : "Enable account"}
        </Button>
      </div>
      <details>
        <summary className="w-fit cursor-pointer rounded-md text-[13px] font-medium">Edit allowance, reserve and hysteresis</summary>
        <Limits key={`${owner.allowance_minutes}|${owner.reserve_minutes}|${owner.hysteresis_minutes}`} owner={owner} action={action} />
      </details>
    </section>
  );
}

export default function AccountsPage() {
  const { data, error, loading, refresh } = usePoll(api.state);
  const action = useAction(data?.live ?? false, refresh);
  const [device, setDevice] = useState<Device | null>(null);
  const install = data?.auth.configured ? installUrl(data.auth.slug) : null;

  function startSignIn(login: string) {
    void action.run(`signin:${login}`, `Sign-in started for ${login}. Enter the code on GitHub while signed in as ${login}.`, async () => {
      const result = await api.startBilling(login);
      setDevice({ owner: login, ...result });
      return result;
    }, false);
  }

  return (
    <div className={PAGE}>
      <PageHeader
        title="Accounts"
        description="Each connected GitHub account: repository access, how its usage is read, its hosted-minute allowance, and where its repositories route now."
        actions={install ? (
          <div className="flex flex-col items-start gap-2">
          <a href={install} target="_blank" rel="noopener noreferrer"
            className="inline-flex h-9 items-center rounded-lg border border-line bg-surface px-3.5 text-sm font-medium hover:bg-fog">
            Install the App on an account
          </a>
          <PermissionDisclosure />
          </div>
        ) : null}
      />
      {data ? <ModeNote live={data.live} blocker={data.live_blocker} /> : null}
      {error ? <Banner tone="error">Could not load accounts: {error}</Banner> : null}
      {loading && !data ? <p className="text-sm text-slate">Loading accounts…</p> : null}
      <FeedbackLine feedback={action.feedback} />
      {data && !data.owners.length ? (
        <p className="border-t border-line py-4 text-[13px] text-slate">
          {data.auth.configured
            ? "No accounts connected yet. Install the App on an account, allow its usage read, then refresh the inventory."
            : "No GitHub App yet. Create it from Get started, then install it on each account."}
        </p>
      ) : null}
      {data ? (
        <div>
          {data.owners.map((o) => (
            <AccountSection key={o.login} owner={o} state={data} action={action} device={device} startSignIn={startSignIn} />
          ))}
        </div>
      ) : null}
    </div>
  );
}
