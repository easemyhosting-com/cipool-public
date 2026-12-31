import Link from "next/link";
import { TriangleAlert } from "lucide-react";
import { COVERED, needsLook, planIsFresh, shownWorkers, slotCells, todos, waitingJobs, type SlotCell, type WaitingJob } from "@/lib/briefing";
import { age, type FleetState, type Machine } from "@/lib/overview";
import { DisabledWorkers, Disclosure, LINK, Meter, NoAccounts, NoWorkers, reading, Savings, TodoRow, WorkerLink, WorkerStatus } from "./shared";

const SHOWN = 5;

function Ticket({ waiting: { job, place, reason }, now }: { waiting: WaitingJob; now: number }) {
  return (
    <li className="flex gap-3 rounded-[10px] border border-field bg-surface px-3 py-2.5">
      <span className="w-5 shrink-0 font-mono text-[13px] text-slate"><span className="sr-only">Place </span>{place}</span>
      <div className="min-w-0 flex-1">
        <div className="flex items-baseline justify-between gap-3">
          <h4 className="min-w-0 text-[15px] font-semibold wrap-anywhere">{job.job_name || job.workflow}</h4>
          <span className="shrink-0 font-mono text-[13px]">{age(now - job.created_at)}<span className="sr-only"> waiting</span></span>
        </div>
        <p className="text-[13px] break-all">
          <span className="font-mono">{job.repo}</span>{" "}
          <span className="text-slate">{job.pr_number ? `PR #${job.pr_number}` : job.head_branch}</span>
          {job.prioritized ? <span className="font-semibold"> · Prioritized</span> : null}
        </p>
        <p className="text-[13px] wrap-anywhere">{reason}</p>
      </div>
    </li>
  );
}

function Tickets({ title, jobs, now }: { title: string; jobs: WaitingJob[]; now: number }) {
  return jobs.length ? (
    <div className="flex flex-col gap-1.5">
      <h3 className="flex items-center gap-2.5 text-[13px] font-semibold after:flex-1 after:border-t-2 after:border-dashed after:border-field">
        {title} <span className="font-mono">{jobs.length}</span>
      </h3>
      <ul aria-label={title} className="flex flex-col gap-1.5">
        {jobs.slice(0, SHOWN).map((w) => <Ticket key={w.job.id} waiting={w} now={now} />)}
      </ul>
      {jobs.length > SHOWN ? <Link href="/queue/" className={`text-[13px] ${LINK}`}>{jobs.length - SHOWN} more in the queue</Link> : null}
    </div>
  ) : null;
}

const CELL = "flex min-h-[74px] min-w-0 flex-col gap-0.5 rounded-[9px] px-2.5 py-2 text-[13px] leading-[1.35]";

function Cell({ cell }: { cell: SlotCell }) {
  if (cell.kind === "free") return <li className={`${CELL} justify-center border-2 border-dashed border-field text-slate`}>{cell.note}</li>;
  const look = cell.kind === "next" ? "border-2 border-dashed border-dry"
    : cell.unsure ? "border border-dashed border-orange bg-warn-wash" : "border border-primary bg-primary/12";
  return (
    <li className={`${CELL} ${look}`}>
      {cell.kind === "next" ? <span>{cell.note}</span> : null}
      <strong className="font-semibold wrap-anywhere">{cell.title}</strong>
      <span className="font-mono break-all">{cell.repo}</span>
      {cell.kind === "runner" ? <span className="font-mono">{cell.note}</span> : null}
    </li>
  );
}

function Lane({ worker, state }: { worker: Machine; state: FleetState }) {
  const cells = slotCells(worker, state);
  return (
    <li className={`grid gap-2 rounded-[14px] border bg-surface p-2 lg:grid-cols-[140px_minmax(0,1fr)] xl:grid-cols-[190px_minmax(0,1fr)] ${needsLook(worker, state) ? "border-orange" : "border-line"}`}>
      <div className="flex min-w-0 flex-col items-start gap-1 px-2 py-1.5">
        <h3 className="text-[15px]"><WorkerLink worker={worker} /></h3>
        <WorkerStatus worker={worker} state={state} />
        <p className="text-[13px] text-slate">{reading(worker, state)}</p>
        {worker.class === "opportunistic" ? <p className="text-[13px] text-slate">Opportunistic · used last</p> : null}
      </div>
      <ul aria-label={`${worker.runners.length} of ${worker.slots} slots in use on ${worker.name}`}
        className="grid grid-cols-2 gap-1.5 sm:grid-cols-[repeat(auto-fill,minmax(120px,1fr))] xl:grid-cols-[repeat(auto-fill,minmax(150px,1fr))]">
        {cells.length ? cells.map((cell) => <Cell key={cell.key} cell={cell} />)
          : <li className={`${CELL} justify-center border-2 border-dashed border-field text-slate`}>Zero slots</li>}
      </ul>
    </li>
  );
}

export function SlotBoard({ state, unread }: { state: FleetState; unread: boolean }) {
  const todo = todos(state, unread);
  const jobs = waitingJobs(state);
  const workers = shownWorkers(state);
  return (
    <>
      <section aria-labelledby="todo" className={`rounded-xl border px-4 py-2 ${todo.length ? "border-orange/40 bg-warn-wash" : "border-line bg-surface"}`}>
        <h2 id="todo" className={`flex items-center gap-2 py-1 text-[15px] font-semibold ${todo.length ? "text-warn" : ""}`}>
          {todo.length ? <TriangleAlert className="size-4" aria-hidden="true" /> : null}What must I do?
          {todo.length ? <span className="font-mono">{todo.length}</span> : null}
        </h2>
        {todo.length ? (
          <>
            <ul aria-label="To do" className="divide-y divide-line">{todo.slice(0, SHOWN).map((t) => <TodoRow key={t.id} todo={t} />)}</ul>
            {todo.length > SHOWN ? (
              <Disclosure label={`${todo.length - SHOWN} more`}>
                <ul aria-label="More to do" className="divide-y divide-line">{todo.slice(SHOWN).map((t) => <TodoRow key={t.id} todo={t} />)}</ul>
              </Disclosure>
            ) : null}
            <p className="pb-1 text-[13px]"><Link href="/activity/#alerts" className={LINK}>Open alerts</Link></p>
          </>
        ) : <p className="pb-1 text-[15px]">Nothing. CIPool needs no action from you.</p>}
      </section>

      <section aria-labelledby="minutes" className="flex flex-col gap-3">
        <h2 id="minutes" className="text-lg font-semibold tracking-[-0.015em]">Hosted minutes</h2>
        {state.owners.length ? (
          <ul aria-label="Hosted minutes" className="grid gap-x-8 gap-y-4 sm:grid-cols-[repeat(auto-fit,minmax(260px,1fr))]">{state.owners.map((o) => <Meter key={o.login} owner={o} />)}</ul>
        ) : <NoAccounts />}
        <Savings state={state} />
      </section>

      <div className="grid items-start gap-6 lg:grid-cols-[250px_minmax(0,1fr)] xl:grid-cols-[350px_minmax(0,1fr)]">
        <section aria-labelledby="queue" className="flex min-w-0 flex-col gap-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h2 id="queue" className="text-lg font-semibold tracking-[-0.015em]">Next in queue</h2>
            <Link href="/queue/" className={`text-[13px] ${LINK}`}>Open queue</Link>
          </div>
          {jobs.length ? (
            <>
              <Tickets title={COVERED} jobs={jobs.filter((w) => w.starts === "covered")} now={state.now} />
              <Tickets title={state.live ? "Room for these now" : "Would start now"} jobs={jobs.filter((w) => w.starts === "room")} now={state.now} />
              <Tickets title={planIsFresh(state) ? "Not starting yet" : "Waiting for the next plan"} jobs={jobs.filter((w) => w.starts === "no")} now={state.now} />
            </>
          ) : <p className="text-[15px]">No jobs waiting for the pool. Jobs that request pool runners appear here.</p>}
        </section>
        <section aria-labelledby="slots" className="flex min-w-0 flex-col gap-3">
          <div className="flex flex-wrap items-baseline gap-x-2.5">
            <h2 id="slots" className="text-lg font-semibold tracking-[-0.015em]">Slots</h2>
            <span className="text-[13px] text-slate">Each box is one slot, or a group of free ones. Every account shares them.</span>
          </div>
          {workers.length ? <ul aria-label="Enabled and draining workers" className="flex flex-col gap-2">{workers.map((m) => <Lane key={m.name} worker={m} state={state} />)}</ul> : null}
          {!state.machines.length ? <NoWorkers /> : null}
          <DisabledWorkers state={state} />
        </section>
      </div>
    </>
  );
}
