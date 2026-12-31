import Link from "next/link";
import { byReason, shownWorkers, slotCells, todos, waitingJobs } from "@/lib/briefing";
import { age, type FleetState, type Machine } from "@/lib/overview";
import { plural } from "@/lib/status";
import { DisabledWorkers, Disclosure, LINK, Meter, NoAccounts, NoWorkers, reading, Savings, TodoRow, WorkerLink, WorkerStatus } from "./shared";

const REASONS = 6;
const DOTS = 12;

function Question({ id, title, children }: { id: string; title: string; children: React.ReactNode }) {
  return (
    <section aria-labelledby={id} className="grid gap-x-8 gap-y-2 border-t border-field pt-5 lg:grid-cols-[190px_minmax(0,1fr)]">
      <h2 id={id} className="text-lg font-semibold tracking-[-0.015em] text-balance">{title}</h2>
      <div className="flex min-w-0 flex-col gap-3">{children}</div>
    </section>
  );
}

function Slots({ worker }: { worker: Machine }) {
  const used = worker.runners.length;
  return (
    <span className="flex flex-wrap items-center gap-1.5">
      <span role="img" className="flex flex-wrap gap-1" aria-label={`${used} of ${worker.slots} slots in use`}>
        {Array.from({ length: Math.min(worker.slots, DOTS) }, (_, i) => (
          <span key={i} className={`size-4 rounded-[5px] border-2 ${i < used ? "border-primary bg-primary" : "border-field"}`} />
        ))}
      </span>
      <span className="font-mono text-[13px]" aria-hidden="true">{used}/{worker.slots}</span>
    </span>
  );
}

export function Briefing({ state, unread }: { state: FleetState; unread: boolean }) {
  const todo = todos(state, unread);
  const waiting = byReason(waitingJobs(state));
  const workers = shownWorkers(state);
  const running = workers.flatMap((m) => slotCells(m, state).flatMap((cell) => (cell.kind === "runner" ? [{ ...cell, worker: m.name }] : [])));
  return (
    <>
      <Question id="todo" title="What must I do?">
        {todo.length ? (
          <>
            <ul aria-label="To do" className="divide-y divide-line">{todo.map((t) => <TodoRow key={t.id} todo={t} />)}</ul>
            <p className="text-[13px]"><Link href="/activity/#alerts" className={LINK}>Open alerts</Link></p>
          </>
        ) : <p className="text-[15px]">Nothing. CIPool needs no action from you.</p>}
      </Question>

      <Question id="queue" title="What is waiting, and why?">
        {waiting.length ? (
          <ul aria-label="Reasons" className="divide-y divide-line">
            {waiting.slice(0, REASONS).map(({ reason, jobs }) => {
              const repos = [...new Set(jobs.map((w) => w.job.repo))];
              return (
                <li key={reason} className="flex gap-4 py-2.5">
                  <span className="w-8 shrink-0 text-right font-mono text-lg font-bold">{jobs.length}</span>
                  <div className="min-w-0 flex-1">
                    <h3 className="text-[15px] font-semibold wrap-anywhere">{reason}</h3>
                    <p className="font-mono text-[13px] wrap-anywhere text-slate">{repos.slice(0, 3).join(", ")}{repos.length > 3 ? ` and ${repos.length - 3} more` : ""}</p>
                  </div>
                  <span className="shrink-0 font-mono text-[13px] text-slate">oldest {age(state.now - Math.min(...jobs.map((w) => w.job.created_at)))}</span>
                </li>
              );
            })}
          </ul>
        ) : <p className="text-[15px]">No jobs waiting for the pool. Jobs that request pool runners appear here.</p>}
        <p className="text-[13px]">
          <Link href="/queue/" className={LINK}>Open queue</Link>
          {waiting.length > REASONS ? ` · ${waiting.length - REASONS} more reasons there` : ""}
        </p>
      </Question>

      <Question id="workers" title="Who is working?">
        {workers.length ? (
          <ul aria-label="Enabled and draining workers" className="divide-y divide-line">
            {workers.map((m) => (
              <li key={m.name} className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-4 gap-y-1 py-2.5 md:grid-cols-[minmax(0,1.1fr)_170px_minmax(0,1fr)_minmax(0,1.5fr)]">
                <div className="min-w-0">
                  <h3 className="text-[15px]"><WorkerLink worker={m} /></h3>
                  {m.class === "opportunistic" ? <p className="text-[13px] text-slate">Opportunistic · used last</p> : null}
                </div>
                <span><WorkerStatus worker={m} state={state} /></span>
                <Slots worker={m} />
                <span className="text-right text-[13px] text-slate md:text-left">{reading(m, state)}</span>
              </li>
            ))}
          </ul>
        ) : null}
        {!state.machines.length ? <NoWorkers /> : null}
        {running.length ? (
          <Disclosure label={`${plural(running.length, "runner")} on the pool`}>
            <ul aria-label="Runners" className="pl-6">
              {running.map((r) => (
                <li key={r.key} className="flex flex-wrap gap-x-3 py-1 text-[13px]">
                  <strong className="min-w-0 font-semibold wrap-anywhere">{r.title}</strong><span className="font-mono break-all">{r.repo}</span>
                  <span className="min-w-0 wrap-anywhere">on {r.worker}</span><span className="font-mono">{r.note}</span>
                </li>
              ))}
            </ul>
          </Disclosure>
        ) : null}
        <DisabledWorkers state={state} />
      </Question>

      <Question id="minutes" title="What am I saving?">
        <Savings state={state} />
        {state.owners.length ? <ul aria-label="Hosted minutes" className="flex flex-col gap-5">{state.owners.map((o) => <Meter key={o.login} owner={o} />)}</ul> : <NoAccounts />}
      </Question>
    </>
  );
}
