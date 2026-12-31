import Link from "next/link";
import { ChevronDown } from "lucide-react";
import { StatusPill } from "@/components/StatusPill";
import { minutesText, workerCondition, type Todo } from "@/lib/briefing";
import { age, headroom, poolTotals, type FleetState, type Machine } from "@/lib/overview";

export const LINK = "font-semibold text-primary underline underline-offset-2";

export function WorkerStatus({ worker, state }: { worker: Machine; state: FleetState }) {
  const status = workerCondition(worker, state);
  return <StatusPill tone={status.tone}>{status.label}</StatusPill>;
}

export function WorkerLink({ worker }: { worker: Machine }) {
  return <Link href={`/workers/#worker-${encodeURIComponent(worker.name)}`} className="break-all font-semibold underline underline-offset-2">{worker.name}</Link>;
}

export const reading = (worker: Machine, state: FleetState) => headroom(worker, state.now, state.freshness_s);

export function TodoRow({ todo }: { todo: Todo }) {
  return (
    <li className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1.5 py-2.5">
      <div className="min-w-0 flex-[1_1_260px]">
        <h3 className="text-[15px] font-semibold wrap-anywhere">
          {todo.title}
          {todo.age !== null ? <span className="font-mono text-[13px] font-normal text-slate"> {age(todo.age)}</span> : null}
        </h3>
        <p className="text-[13px] wrap-anywhere">{todo.detail}</p>
      </div>
      <Link href={todo.link.href} className={`min-w-0 text-[13px] wrap-anywhere ${LINK}`}>{todo.link.label}</Link>
    </li>
  );
}

export function Meter({ owner }: { owner: FleetState["owners"][number] }) {
  const m = minutesText(owner);
  return (
    <li className="flex min-w-0 flex-col gap-1.5">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3">
        <h3 className="min-w-0 text-[15px] font-semibold break-all">{owner.login}</h3>
        <span className="font-mono text-[15px] font-semibold">{m.left}</span>
      </div>
      {m.fraction !== null ? (
        <div className="relative h-3 overflow-hidden rounded-full bg-line" aria-hidden="true">
          <div className={`h-full rounded-full ${m.low ? "bg-orange" : "bg-primary"}`} style={{ width: `${m.fraction * 100}%` }} />
          {m.reserveStart !== null ? <div className="absolute inset-y-0 right-0 border-l-2 border-ink/70 bg-ink/10" style={{ left: `${m.reserveStart}%` }} /> : null}
        </div>
      ) : null}
      <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px] text-slate">
        {m.low ? <StatusPill tone="warn">At or below reserve</StatusPill> : null}
        <span className="font-mono">{m.used ? `${m.used}, ` : ""}{m.reserved}</span>
        {m.target !== "unknown" ? <Link href="/activity/#routing" className={LINK}>Last checked route: {m.target === "pool" ? "Pool" : "Hosted"}</Link> : null}
      </p>
      {m.sourceNote || owner.pool_minutes ? (
        <p className="text-[13px] text-slate">
          {[m.sourceNote, owner.pool_minutes ? `${owner.pool_minutes.toLocaleString()} min on the pool` : null].filter(Boolean).join(" · ")}
        </p>
      ) : null}
    </li>
  );
}

export function NoAccounts() {
  return <p className="text-[15px]">No accounts yet. <Link href="/get-started/" className={LINK}>Connect GitHub</Link> to see hosted minutes.</p>;
}

export function NoWorkers() {
  return <p className="text-[15px]">No workers yet. <Link href="/get-started/" className={LINK}>Add a worker</Link>.</p>;
}

export function Savings({ state }: { state: FleetState }) {
  const totals = poolTotals(state);
  return (
    <p className="text-[15px]">
      <strong className="font-mono">{totals.minutes.toLocaleString()}</strong> min ran on the pool this month, about{" "}
      <strong className="font-mono">${totals.usd.toFixed(2)}</strong> in hosted cost avoided (est.).{" "}
      <Link href="/recommendations/#comparison" className={LINK}>Compare hosted and pool runs</Link>{" "}
      <span className="text-[13px] text-slate">From the job history of accessible private repositories. Totals can lag while jobs are collected.</span>
    </p>
  );
}

export function Disclosure({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <details className="group">
      <summary className="flex min-h-9 cursor-pointer list-none items-center gap-2 text-sm font-semibold">
        <ChevronDown className="size-4 -rotate-90 group-open:rotate-0" aria-hidden="true" />{label}
      </summary>
      {children}
    </details>
  );
}

export function DisabledWorkers({ state }: { state: FleetState }) {
  const disabled = state.machines.filter((m) => !m.enabled && !m.runners.length);
  return disabled.length ? (
    <Disclosure label={`${disabled.length} disabled ${disabled.length === 1 ? "worker" : "workers"}`}>
      <ul aria-label="Disabled workers" className="pl-6">{disabled.map((m) => <li key={m.name} className="py-1 text-sm"><WorkerLink worker={m} /></li>)}</ul>
    </Disclosure>
  ) : null;
}
