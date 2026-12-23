"use client";
import { ChevronRight } from "lucide-react";
import { useId, useState, type ReactNode } from "react";
import { githubUrl, pullRequestUrl } from "@/lib/operations";
import { age, queuedPoolJobs, waitReason } from "@/lib/overview";
import {
  duration, findRule, groupJobs, groupSpeed, LEVEL_NAMES, placementLabel, progress, timesFor, usualSeconds,
  type JobTimes, type QueueGroup, type RuleTarget,
} from "@/lib/queue";
import type { FleetState, Job, Placement, RuleScope } from "@/lib/types";
import { WorkerChoice } from "./WorkerChoice";

export type RuleChange = { prioritized: boolean } | { mode: "any" } | { mode: "prefer" | "only"; machine: string };

interface Shared {
  state: FleetState;
  times: Map<string, JobTimes>;
  isOpen: (group: QueueGroup) => boolean;
  onToggle: (group: QueueGroup) => void;
}

interface WaitingProps extends Shared {
  planFresh: boolean;
  busy: boolean;
  onRule: (rule: RuleTarget, name: string, change: RuleChange) => void;
}

const LINK = "font-medium text-ink underline underline-offset-2";
const GRID = "grid grid-cols-2 items-center gap-x-3 gap-y-2 px-4 py-2.5";
const WAITING = `${GRID} @3xl:gap-x-5 @3xl:grid-cols-[minmax(0,1fr)_148px_48px_132px_112px]`;
const RUNNING = `${GRID} @3xl:gap-x-5 @3xl:grid-cols-[minmax(0,1fr)_148px_120px_168px]`;
const INDENT = ["", "pl-3 @3xl:pl-6", "pl-6 @3xl:pl-12", "pl-9 @3xl:pl-[88px]"] as const;
const NAME = "col-span-2 min-w-0 @3xl:col-span-1";
const CONTROL = "inline-flex h-[30px] w-full items-center justify-center rounded-[10px] border px-2.5 text-[13px] font-semibold transition-colors disabled:cursor-not-allowed disabled:opacity-60";
const plural = (n: number) => `${n} ${n === 1 ? "job" : "jobs"}`;

/** Filled when chosen on this row, outlined in the brand color when a level above decides it. */
function tone(own: boolean, inherited: boolean) {
  if (own) return "border-primary bg-primary text-on-brand hover:bg-primary-hover";
  return inherited ? "border-primary bg-surface text-primary hover:bg-fog" : "border-line bg-surface text-ink hover:bg-fog";
}

function Table({ label, className, columns, children }: { label: string; className: string; columns: string[]; children: ReactNode }) {
  return (
    <div className="@container">
      <div role="table" aria-label={label} className="overflow-hidden rounded-[14px] border border-line bg-surface">
        <div role="row" className={`${className} sr-only text-xs font-medium text-slate @3xl:not-sr-only @3xl:grid @3xl:px-4 @3xl:py-2`}>
          {columns.map((c) => <span key={c} role="columnheader">{c}</span>)}
        </div>
        {children}
      </div>
    </div>
  );
}

function GroupName({ group, open, onToggle, extra }: { group: QueueGroup; open: boolean; onToggle: () => void; extra?: ReactNode }) {
  const pr = group.level === 2 ? pullRequestUrl(group.jobs.find((j) => j.pr_number) ?? group.jobs[0]!) : null;
  return (
    <span role="rowheader" className={`${NAME} ${INDENT[group.level]} flex items-center gap-3`}>
      <button type="button" aria-expanded={open} onClick={onToggle} className="flex min-w-0 items-center gap-2 text-left">
        <ChevronRight className={`size-4 shrink-0 text-slate transition-transform ${open ? "rotate-90" : ""}`} aria-hidden="true" />
        <span className="flex min-w-0 flex-col">
          <span className={`truncate font-semibold ${group.level === 0 ? "text-[15px]" : "text-sm"}`}>{group.name}</span>
          <span className="truncate text-xs text-slate">
            {group.detail ? <><span className="font-mono">{group.detail}</span> · </> : null}{plural(group.jobs.length)}{extra}
          </span>
        </span>
      </button>
      {pr ? <a href={pr} target="_blank" rel="noopener noreferrer" className={`${LINK} shrink-0 text-xs`} aria-label={`Open ${group.name} on GitHub`}>Open</a> : null}
    </span>
  );
}

function JobName({ job, children }: { job: Job; children?: ReactNode }) {
  const url = githubUrl(job.html_url);
  const name = job.job_name || "Unnamed job";
  return (
    <span role="rowheader" className={`${NAME} ${INDENT[3]} flex flex-col`}>
      <span className="truncate text-sm font-semibold">{name}</span>
      <span className="text-xs text-slate">
        {job.workflow}
        {url ? <>{job.workflow ? " · " : ""}<a href={url} target="_blank" rel="noopener noreferrer" className={LINK} aria-label={`Job logs for ${name} (opens GitHub)`}>Logs</a></> : null}
      </span>
      {children}
    </span>
  );
}

function Times({ times }: { times: JobTimes | undefined }) {
  const hosted = times?.hosted.run_p50_seconds ?? null;
  const pool = times?.pool.run_p50_seconds ?? null;
  if (!times || (hosted === null && pool === null)) return <span className="text-xs text-slate">Not enough data</span>;
  const longest = Math.max(hosted ?? 0, pool ?? 0, 1);
  const runs = (n: number) => `${n} ${n === 1 ? "run" : "runs"}`;
  return (
    <span className="grid grid-cols-[42px_minmax(0,1fr)_auto] items-center gap-x-2 gap-y-0.5 text-[11px]"
      title={`Median run time in the last 90 days. GitHub: ${runs(times.hosted.runs)}. Pool: ${runs(times.pool.runs)}.`}>
      {([["GitHub", hosted, "bg-field"], ["Pool", pool, "bg-primary"]] as const).map(([label, seconds, color]) => (
        <span key={label} className="contents">
          <span className="text-slate">{label}</span>
          {seconds === null ? <span className="col-span-2 text-slate">No runs yet</span> : (
            <>
              <span aria-hidden="true" className={`h-[5px] rounded-full ${color}`} style={{ width: `${Math.max(3, (seconds / longest) * 100)}%` }} />
              <span className="tabular text-right font-mono">{duration(seconds)}</span>
            </>
          )}
        </span>
      ))}
    </span>
  );
}

function Speed({ jobs, times }: { jobs: Job[]; times: Map<string, JobTimes> }) {
  const speed = groupSpeed(jobs, times);
  return <span className={`text-xs ${speed ? "" : "text-slate"}`}>{speed ?? "Not enough data"}</span>;
}

const TIMES_CELL = "col-span-2 @3xl:col-span-1";

function WaitingRow({ p, level, rule, title, name, times, speed, oldest, own, inheritedBoost, inheritedPlacement, note, controls, action }: {
  p: WaitingProps;
  level: number;
  rule: RuleTarget | null;
  title: string;
  name: ReactNode;
  times?: JobTimes;
  speed: ReactNode;
  oldest: number;
  own: { prioritized: boolean; placement: Placement | null };
  inheritedBoost: RuleScope | "";
  inheritedPlacement: Placement | null;
  note?: ReactNode;
  controls: boolean;
  action: string;
}) {
  const [choosing, setChoosing] = useState(false);
  const panel = useId();
  const placement = own.placement ?? inheritedPlacement;
  return (
    <>
      <div role="row" className={`${WAITING} border-t border-line ${level === 0 ? "bg-fog" : ""}`}>
        {name}
        <span role="cell" className={level === 3 ? TIMES_CELL : ""}>{speed}</span>
        <span role="cell" className={`tabular font-mono text-xs ${level === 3 ? TIMES_CELL : "text-right @3xl:text-left"}`} title="Time waiting">
          {age(p.state.now - oldest)}<span className="@3xl:sr-only"> waiting</span>
        </span>
        <span role="cell" className="min-w-0">
          {rule && controls ? (
            <button type="button" aria-expanded={choosing} aria-controls={choosing ? panel : undefined} onClick={() => setChoosing((v) => !v)}
              aria-label={`Worker for ${action}: ${placementLabel(placement)}`} title={placementLabel(placement)}
              className={`${CONTROL} ${tone(own.placement !== null, inheritedPlacement !== null)}`}>
              <span className="truncate">{placementLabel(placement)}</span>
            </button>
          ) : null}
        </span>
        <span role="cell" className="flex min-w-0 flex-col items-center">
          {rule && controls ? (
            <button type="button" disabled={p.busy} aria-label={`${own.prioritized ? "Undo priority for" : "Prioritize"} ${action}`}
              onClick={() => p.onRule(rule, title, { prioritized: !own.prioritized })}
              className={`${CONTROL} ${tone(own.prioritized, inheritedBoost !== "")}`}>
              {own.prioritized ? "Prioritized" : inheritedBoost ? `Via ${LEVEL_NAMES[inheritedBoost]}` : "Prioritize"}
            </button>
          ) : null}
          {note}
        </span>
      </div>
      {choosing && rule && controls ? (
        <WorkerChoice id={panel} title={title} own={own.placement} inherited={inheritedPlacement} state={p.state} times={times} disabled={p.busy}
          onChoose={(choice) => p.onRule(rule, title, choice)} />
      ) : null}
    </>
  );
}

function WaitingGroup({ p, group, boost, placement }: {
  p: WaitingProps & { bestEffort: Set<string> }; group: QueueGroup; boost: RuleScope | ""; placement: Placement | null;
}) {
  const open = p.isOpen(group);
  const saved = findRule(p.state.queue_rules, group.rule);
  const ownPlacement = saved?.machine && saved.machine_mode ? { machine: saved.machine, mode: saved.machine_mode, scope: saved.scope } : null;
  const nextBoost = saved?.prioritized ? group.rule!.scope : boost;
  const title = group.rule?.scope === "repo" ? String(group.rule.target) : group.level === 2 ? `${group.jobs[0]!.repo} ${group.name}` : group.name;
  return (
    <>
      <WaitingRow p={p} level={group.level} rule={group.rule} title={title} action={title}
        name={<GroupName group={group} open={open} onToggle={() => p.onToggle(group)}
          extra={group.level === 1 ? <> · {p.bestEffort.has(group.jobs[0]!.repo) ? "Best effort" : "Exact"}</> : null} />}
        speed={<Speed jobs={group.jobs} times={p.times} />}
        oldest={Math.min(...group.jobs.map((j) => j.created_at))}
        own={{ prioritized: Boolean(saved?.prioritized), placement: ownPlacement }}
        inheritedBoost={boost} inheritedPlacement={placement}
        controls={saved !== undefined || group.jobs.some((j) => j.can_prioritize)} />
      {open ? group.groups.map((g) => <WaitingGroup key={g.key} p={p} group={g} boost={nextBoost} placement={ownPlacement ?? placement} />) : null}
      {open && group.level === 2 ? group.jobs.map((job) => <WaitingJob key={job.id} p={p} job={job} parent={ownPlacement ?? placement} />) : null}
    </>
  );
}

function WaitingJob({ p, job, parent }: { p: WaitingProps; job: Job; parent: Placement | null }) {
  const { state } = p;
  const times = timesFor(p.times, job);
  const own = job.placement?.scope === "job" ? job.placement : null;
  const left = job.prioritized && job.priority_until != null && job.priority_until > state.now ? Math.ceil((job.priority_until - state.now) / 60) : null;
  return (
    <WaitingRow p={p} level={3} rule={{ scope: "job", target: job.id }} title={job.job_name || "Unnamed job"}
      action={`${job.repo} ${job.job_name} (job ${job.id})`}
      name={
        <JobName job={job}>
          <span className="text-xs text-slate">{p.planFresh ? waitReason(job, state.plan) : "Waiting for a fresh dispatch plan"}</span>
        </JobName>
      }
      times={times} speed={<Times times={times} />} oldest={job.created_at}
      own={{ prioritized: Boolean(job.prioritized), placement: own }}
      inheritedBoost={job.boost_scope === "job" ? "" : job.boost_scope} inheritedPlacement={own ? parent : job.placement}
      note={left === null ? null : <span className="tabular pt-0.5 font-mono text-[11px] text-slate">{left} min left</span>}
      controls={job.can_prioritize} />
  );
}

export function WaitingTable({ jobs, ...props }: WaitingProps & { jobs: Job[] }) {
  // Every waiting job counts, also those a search hides.
  const p = { ...props, bestEffort: new Set(queuedPoolJobs(props.state).filter((j) => !j.exact).map((j) => j.repo)) };
  return (
    <Table label="Jobs waiting for the pool" className={WAITING} columns={["Profile, repository, PR, job", "Typical time", "Waiting", "Worker", "Priority"]}>
      {groupJobs(jobs).map((g) => <WaitingGroup key={g.key} p={p} group={g} boost="" placement={null} />)}
    </Table>
  );
}

function RunningGroup({ p, group, hosts }: { p: Shared; group: QueueGroup; hosts: Map<string, string> }) {
  const open = p.isOpen(group);
  const workers = [...new Set(group.jobs.map((j) => hosts.get(j.runner_name)).filter(Boolean))];
  return (
    <>
      <div role="row" className={`${RUNNING} border-t border-line ${group.level === 0 ? "bg-fog" : ""}`}>
        <GroupName group={group} open={open} onToggle={() => p.onToggle(group)} />
        <span role="cell" className={TIMES_CELL}><Speed jobs={group.jobs} times={p.times} /></span>
        <span role="cell" className="truncate text-xs text-slate">{open ? "" : workers.join(", ")}</span>
        <span role="cell" />
      </div>
      {open ? group.groups.map((g) => <RunningGroup key={g.key} p={p} group={g} hosts={hosts} />) : null}
      {open && group.level === 2 ? group.jobs.map((job) => {
        const host = hosts.get(job.runner_name);
        const times = timesFor(p.times, job);
        const done = progress(job, p.state.now, usualSeconds(times, host));
        return (
          <div key={job.id} role="row" className={`${RUNNING} border-t border-line`}>
            <JobName job={job} />
            <span role="cell" className={TIMES_CELL}><Times times={times} /></span>
            <span role="cell" className="truncate text-[13px] font-semibold">{host ?? <span className="font-normal text-warn">Untracked runner</span>}</span>
            <span role="cell" className={`tabular font-mono text-xs ${done.late ? "text-warn" : ""}`}>
              {done.text}
              {done.fraction === null ? null : (
                <span aria-hidden="true" className="mt-1 block h-[5px] overflow-hidden rounded-full bg-line">
                  <span className={`block h-full rounded-full ${done.late ? "bg-orange" : "bg-primary"}`} style={{ width: `${done.fraction * 100}%` }} />
                </span>
              )}
            </span>
          </div>
        );
      }) : null}
    </>
  );
}

export function RunningTable({ jobs, hosts, ...p }: Shared & { jobs: Job[]; hosts: Map<string, string> }) {
  return (
    <Table label="Jobs running on the pool" className={RUNNING} columns={["Profile, repository, PR, job", "Typical time", "Worker", "Progress"]}>
      {groupJobs(jobs).map((g) => <RunningGroup key={g.key} p={p} group={g} hosts={hosts} />)}
    </Table>
  );
}
