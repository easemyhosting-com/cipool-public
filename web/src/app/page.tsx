"use client";
import Link from "next/link";
import { ChevronDown, Diamond, RefreshCw, TriangleAlert } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/Button";
import { Banner, PageHeader } from "@/components/PageHeader";
import { StatusPill } from "@/components/StatusPill";
import { ApiError, api } from "@/lib/api";
import { machineState, runnerHosts, runningPoolJobs } from "@/lib/operations";
import {
  ALERT_TITLES,
  alertLink,
  age,
  headroom,
  measuresHeadroom,
  minutesRow,
  openAlerts,
  poolTotals,
  problemsFirst,
  queuedPoolJobs,
  summary,
  waitReason,
  type FleetState,
  type Machine,
} from "@/lib/overview";
import { usePoll } from "@/lib/usePoll";

const CARD = "rounded-[14px] border border-line bg-surface";

function SectionHead({ id, title, note, link }: { id: string; title: string; note: string; link?: { href: string; label: string } }) {
  return (
    <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 pb-3">
      <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
        <h2 id={id} className="text-lg font-semibold tracking-[-0.015em]">{title}</h2>
        <span className="text-[13px] text-slate">{note}</span>
      </div>
      {link ? <Link href={link.href} className="text-[13px] font-semibold text-primary hover:underline underline-offset-2">{link.label}</Link> : null}
    </div>
  );
}

function SlotDots({ m }: { m: Machine }) {
  const used = m.busy + m.waiting;
  return (
    <span role="img" className="flex flex-wrap gap-1.5" aria-label={`${used} of ${m.slots} slots in use`}>
      {Array.from({ length: Math.min(m.slots, 12) }, (_, i) => (
        <span key={i} className={`size-[22px] rounded-md border-2 ${i < used ? "border-primary bg-primary" : "border-field"}`} />
      ))}
    </span>
  );
}

function WorkerCard({ worker, state }: { worker: Machine; state: FleetState }) {
  const status = machineState(worker, state);
  const reading = headroom(worker, state.now, state.freshness_s);
  const cores = worker.cpu_cores;
  const load = worker.cpu_load;
  const free = cores && load !== null ? Math.min(1, Math.max(0, (cores - load) / cores)) : null;
  const showCpu = free !== null && measuresHeadroom(worker) && worker.capacity_checked_at !== null
    && state.now - worker.capacity_checked_at <= state.freshness_s;
  return (
    <li className={`${CARD} min-w-0 space-y-3 p-4`}>
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="min-w-0 text-[18px] font-semibold break-all">{worker.name}</h3>
        <StatusPill tone={status.tone}>{status.label}</StatusPill>
      </div>
      <p className="text-[13px] text-slate">{worker.class === "always_on" ? "Always on" : "Opportunistic · used last"}</p>
      <div className="flex flex-wrap items-center gap-2.5">
        <SlotDots m={worker} />
        <span className="font-mono text-[13px]">{worker.busy + worker.waiting}/{worker.slots} in use</span>
      </div>
      {showCpu ? (
        <div className="h-1.5 overflow-hidden rounded-full bg-line" aria-hidden="true">
          <div className={`h-full ${free < 0.1 ? "bg-err" : free <= 0.3 ? "bg-orange" : "bg-green"}`} style={{ width: `${free * 100}%` }} />
        </div>
      ) : null}
      <p className="font-mono text-[13px] text-slate">{reading}</p>
    </li>
  );
}

function MinutesCard({ owner }: { owner: FleetState["owners"][number] }) {
  const row = minutesRow(owner);
  const format = (value: number) => Math.round(value).toLocaleString();
  const low = row.remaining !== null && row.remaining <= row.reserve;
  const reserveStart = owner.allowance_minutes > 0
    ? Math.max(0, Math.min(100, 100 * (1 - row.reserve / owner.allowance_minutes)))
    : null;
  return (
    <li className={`${CARD} min-w-0 space-y-3 px-4 py-4 sm:px-5`}>
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="min-w-0 break-all text-lg font-semibold">{owner.login}</h3>
        {low ? <StatusPill tone="warn">At or below reserve</StatusPill> : null}
      </div>
      <p className="flex flex-wrap items-baseline gap-x-2 gap-y-1 text-[15px] text-slate">
        {owner.used === null ? "Usage unknown" : <>
          <strong className="font-mono text-4xl leading-none font-bold text-ink">{format(owner.used)}</strong>{" "}
          <span>of <span className="font-mono">{format(owner.allowance_minutes)}</span> min used</span>
        </>}
        {row.source === "estimated" ? <span>· Estimated from private repo job history</span>
          : row.source === "exact" ? <span>· Account billing; public usage may be partly unattributed</span> : null}
      </p>
      {row.fraction !== null ? (
        <div className="relative h-4 overflow-hidden rounded-full bg-line" aria-hidden="true">
          <div className={`h-full rounded-full ${low ? "bg-orange" : "bg-primary"}`} style={{ width: `${row.fraction * 100}%` }} />
          {reserveStart !== null ? (
            <div className="absolute inset-y-0 right-0 border-l-2 border-ink/70 bg-ink/10" style={{ left: `${reserveStart}%` }} />
          ) : null}
        </div>
      ) : null}
      <div className="flex flex-wrap items-baseline gap-x-5 gap-y-1 text-[13px] text-slate">
        {row.remaining !== null ? (
          <span className="font-mono">{row.remaining < 0 ? `${format(-row.remaining)} min over allowance` : `${format(row.remaining)} min left`}</span>
        ) : null}
        <span className="font-mono">{format(row.reserve)} min reserved</span>
        {row.target !== "unknown" ? (
          <Link href="/activity/#routing" className="font-semibold text-primary underline underline-offset-2">
            Last checked route: {row.target === "pool" ? "Pool" : "Hosted"}
          </Link>
        ) : null}
      </div>
    </li>
  );
}

function PoolSection({ state }: { state: FleetState }) {
  const totals = poolTotals(state);
  const accounts = state.owners.filter((o) => o.pool_minutes > 0);
  return (
    <section aria-labelledby="pool" className="flex flex-wrap items-baseline gap-x-10 gap-y-3 rounded-[14px] border border-line bg-surface px-5 py-4">
      <div className="flex flex-col gap-0.5">
        <h2 id="pool" className="text-[13px] font-semibold">CIPool this month</h2>
        <p className="text-[13px] text-slate">Job history from accessible private repositories. Totals can lag while jobs are collected.</p>
        <Link href="/recommendations/#comparison" className="text-[13px] font-semibold text-primary underline-offset-2 hover:underline">
          Compare hosted and pool runs
        </Link>
      </div>
      <p className="text-sm">
        <span className="tabular font-mono text-lg font-semibold">{totals.minutes.toLocaleString()}</span>{" "}
        <span className="text-slate">min on the pool</span>
      </p>
      <p className="text-sm">
        <span className="tabular font-mono text-lg font-semibold text-ok">${totals.usd.toFixed(2)}</span>{" "}
        <span className="text-slate">hosted cost avoided (est.)</span>
      </p>
      {accounts.length ? (
        <p className="text-xs text-slate">
          {accounts.map((o) => `${o.login} ${o.pool_minutes.toLocaleString()} min`).join(" · ")}
        </p>
      ) : null}
    </section>
  );
}

export default function OverviewPage() {
  const { data, error, loading, refresh } = usePoll(api.state);
  const [busy, setBusy] = useState(false);
  const [refreshError, setRefreshError] = useState<string | null>(null);

  async function rediscover() {
    setBusy(true);
    setRefreshError(null);
    try {
      await api.discover();
    } catch (failure) {
      if (!(failure instanceof ApiError && failure.status === 409)) {
        setRefreshError(failure instanceof Error ? failure.message : "Request failed");
      }
    } finally {
      await refresh();
      setBusy(false);
    }
  }

  const now = data?.now ?? 0;
  const jobs = data ? queuedPoolJobs(data) : [];
  const running = data ? runningPoolJobs(data) : [];
  const hosts = data ? runnerHosts(data.machines) : new Map<string, string>();
  const planFresh = data?.plan_checked_at != null && now - data.plan_checked_at <= data.freshness_s;
  const alerts = data ? openAlerts(data) : [];
  const active = problemsFirst(data?.machines.filter((worker) => worker.enabled) ?? [], now);
  const draining = data?.machines.filter((worker) => !worker.enabled && worker.runners.length) ?? [];
  const disabled = data?.machines.filter((worker) => !worker.enabled && !worker.runners.length) ?? [];

  return (
    <div className="mx-auto flex w-full min-w-0 max-w-[1080px] flex-col gap-6 px-4 py-6 sm:gap-8 sm:px-9 sm:py-9">
      <PageHeader
        title="Overview"
        description={data ? summary(data) : "Hosted minutes per account, worker slots and what needs attention."}
        actions={
          <Button onClick={rediscover} disabled={busy}>
            <RefreshCw className={`size-[15px] ${busy ? "animate-spin" : ""}`} aria-hidden="true" />
            {busy ? "Refreshing…" : "Refresh inventory"}
          </Button>
        }
      />
      {refreshError ? <Banner tone="error">Could not refresh inventory: {refreshError}</Banner> : null}
      {error ? <Banner tone="error">Could not load the overview: {error}</Banner> : null}
      {loading && !data ? <p className="text-sm text-slate">Loading the overview…</p> : null}

      {data ? (
        <>
          {!data.live && !error ? (
            <p className="flex items-start gap-2.5 rounded-[10px] border border-dry-line bg-dry-wash px-4 py-3 text-[15px]">
              <Diamond className="mt-1 size-4 shrink-0 text-dry" aria-hidden="true" />
              <span><strong className="text-dry">Dry run.</strong> CIPool starts no runners and writes no GitHub routing variables. Local settings are saved.</span>
            </p>
          ) : null}
          <section aria-labelledby="minutes">
            <SectionHead id="minutes" title="Hosted minutes" note="Private repositories, this billing month" />
            {data.owners.length ? (
              <ul className="space-y-3">{data.owners.map((owner) => <MinutesCard key={owner.login} owner={owner} />)}</ul>
            ) : (
              <p className={`${CARD} p-4 text-[15px] text-slate`}>
                No accounts yet. <Link href="/get-started/" className="font-semibold text-primary underline underline-offset-2">Connect GitHub</Link> to see hosted minutes.
              </p>
            )}
          </section>

          {alerts.length ? (
            <section aria-labelledby="attention" className="rounded-[14px] border border-line bg-warn-wash p-4 sm:p-5">
              <div className="flex flex-wrap items-center justify-between gap-3 pb-3">
                <h2 id="attention" className="flex items-center gap-2 text-lg font-semibold text-warn">
                  <TriangleAlert className="size-5" aria-hidden="true" /> Needs attention
                </h2>
                <span className="mr-auto font-mono text-[13px] text-warn">{alerts.length}</span>
                <Link href="/activity/#alerts" className="text-[13px] font-semibold text-primary underline underline-offset-2">Open alerts</Link>
              </div>
              <ul className="divide-y divide-line">
                {alerts.slice(0, 6).map((alert) => {
                  const link = alertLink(alert, data.machines);
                  return (
                    <li key={alert.id} className="py-2">
                      <div className="flex justify-between gap-3">
                        <h3 className="text-[15px] font-semibold">{ALERT_TITLES[alert.kind] ?? alert.kind}</h3>
                        <span className="shrink-0 font-mono text-[13px] text-slate">{age(now - alert.ts)}</span>
                      </div>
                      <p className="break-words text-[13px] text-slate">{alert.detail}</p>
                      {link ? (
                        <Link href={link.href}
                          className="mt-1 inline-block text-[13px] font-semibold text-primary underline underline-offset-2">
                          {link.label}
                        </Link>
                      ) : null}
                    </li>
                  );
                })}
              </ul>
            </section>
          ) : null}
          <section aria-labelledby="workers">
            <SectionHead id="workers" title="Workers" note="Slots shared by every account" link={{ href: "/workers/", label: "View all" }} />
            {active.length || draining.length ? (
              <ul aria-label="Enabled and draining workers" className="grid gap-3 min-[650px]:grid-cols-[repeat(auto-fit,minmax(min(100%,280px),1fr))]">
                {[...draining, ...active.slice(0, 6)].map((worker) => <WorkerCard key={worker.name} worker={worker} state={data} />)}
              </ul>
            ) : null}
            {active.length > 6 ? (
              <p className="mt-3 text-[13px] text-slate">Showing 6 of {active.length} enabled workers, those that need a look first.</p>
            ) : null}
            {disabled.length ? (
              <details className={`group ${CARD} ${active.length || draining.length ? "mt-3" : ""}`}>
                <summary className="flex cursor-pointer list-none items-center gap-2 rounded-[14px] px-4 py-3 text-sm font-semibold">
                  <ChevronDown className="size-4 group-open:rotate-180" aria-hidden="true" />
                  <span><span className="font-mono">{disabled.length}</span> disabled {disabled.length === 1 ? "worker" : "workers"}</span>
                </summary>
                <ul className="divide-y divide-line border-t border-line px-4">
                  {disabled.map((worker) => <li key={worker.name} className="break-all py-2 text-sm">{worker.name}</li>)}
                </ul>
              </details>
            ) : null}
            {!data.machines.length ? (
              <p className={`${CARD} p-4 text-[15px] text-slate`}>
                No workers yet. <Link href="/get-started/" className="font-semibold text-primary underline underline-offset-2">Add a worker</Link>.
              </p>
            ) : null}
          </section>

          <section aria-labelledby="running">
            <SectionHead id="running" title="Running on the pool" note={`${running.length} running`} link={{ href: "/queue/", label: "Open queue" }} />
            {running.length ? (
              <ul className={`${CARD} divide-y divide-line`}>
                {running.slice(0, 5).map((j) => (
                  <li key={j.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-3">
                    <span className="flex min-w-0 flex-[1_1_170px] flex-col">
                      <span className="break-all font-mono text-sm font-semibold">{j.repo}</span>
                      <span className="break-words text-[13px] text-slate">{j.job_name} · {j.workflow}</span>
                    </span>
                    <span className="w-full text-[13px] sm:w-56 sm:shrink-0">
                      {hosts.get(j.runner_name) ? <>on <span className="font-semibold">{hosts.get(j.runner_name)}</span></> : <span className="text-warn">Untracked runner</span>}
                    </span>
                    <span className="tabular w-16 shrink-0 text-right font-mono text-xs">
                      {j.started_at ? `${age(now - j.started_at)} running` : `${age(now - j.created_at)} old`}
                    </span>
                  </li>
                ))}
              </ul>
            ) : (
              <p className={`${CARD} p-4 text-[15px] text-slate`}>Nothing is running on the pool.</p>
            )}
          </section>

          <section aria-labelledby="queue">
            <SectionHead id="queue" title="Next in queue" note="Priority, then oldest first" link={{ href: "/queue/", label: "Open queue" }} />
            {jobs.length ? (
              <ul className={`${CARD} divide-y divide-line`}>
                {jobs.slice(0, 5).map((j) => (
                  <li key={j.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-3">
                    <span className="w-8 shrink-0 font-mono text-xs text-slate">{j.prioritized ? "P↑" : `P${j.priority ?? "?"}`}</span>
                    <span className="flex min-w-0 flex-[1_1_170px] flex-col">
                      <span className="break-all font-mono text-sm font-semibold">{j.repo}</span>
                      <span className="break-words text-[13px] text-slate">{j.job_name} · {j.workflow}</span>
                    </span>
                    <span className="w-full text-xs text-slate sm:w-56 sm:shrink-0">{waitReason(j, planFresh ? data.plan : [])}</span>
                    <span className="tabular w-10 shrink-0 text-right font-mono text-xs">{age(now - j.created_at)}</span>
                  </li>
                ))}
              </ul>
            ) : (
              <p className={`${CARD} p-4 text-[15px] text-slate`}>No jobs waiting for the pool. Jobs that request pool runners appear here.</p>
            )}
          </section>
          <PoolSection state={data} />
        </>
      ) : null}
    </div>
  );
}
