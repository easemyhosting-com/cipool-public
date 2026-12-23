"use client";
import { useMemo, useState } from "react";
import { Button } from "@/components/Button";
import { FeedbackLine, INPUT, ModeNote, PAGE, useAction } from "@/components/Operations";
import { Banner, PageHeader } from "@/components/PageHeader";
import { api } from "@/lib/api";
import { RunningTable, WaitingTable, type RuleChange } from "@/components/QueueTable";
import { githubUrl, hostedJobs, matchesJob, pullRequestUrl, runnerHosts, runningPoolJobs } from "@/lib/operations";
import { queuedPoolJobs } from "@/lib/overview";
import { groupJobs, indexTimes, type QueueGroup, type RuleTarget } from "@/lib/queue";
import type { Job } from "@/lib/types";
import { usePoll } from "@/lib/usePoll";

/** Longer queues start with their PRs collapsed. */
const EXPANDED_JOBS = 25;
const TIMING_DAYS = 90;
const EXACT_GUIDE = "https://github.com/easemyhosting-com/cipool-public/blob/main/docs/REFERENCE.md#exact-job-targeting";

const LINK = "font-medium text-ink underline underline-offset-2";

function JobTitle({ job }: { job: Job }) {
  const url = githubUrl(job.html_url);
  const pr = pullRequestUrl(job);
  const name = job.job_name || "Unnamed job";
  return (
    <span className="flex min-w-0 flex-col">
      <span className="truncate text-sm font-semibold">{name}</span>
      <span className="truncate text-xs text-slate">{job.repo}{job.workflow ? ` · ${job.workflow}` : ""}</span>
      <span className="flex flex-wrap gap-x-3 text-xs text-slate">
        {pr ? (
          <a href={pr} target="_blank" rel="noopener noreferrer" className={LINK}
            aria-label={`PR #${job.pr_number} (opens GitHub)`}>PR #{job.pr_number}</a>
        ) : job.head_branch ? <span className="truncate font-mono">{job.head_branch}</span> : null}
        {url ? (
          <a href={url} target="_blank" rel="noopener noreferrer" className={LINK}
            aria-label={`Job logs for ${name} (opens GitHub)`}>Job logs</a>
        ) : null}
      </span>
    </span>
  );
}

function Section({ id, title, note, children }: { id: string; title: string; note: string; children: React.ReactNode }) {
  return (
    <section aria-labelledby={id} className="flex flex-col">
      <div className="flex flex-wrap items-baseline gap-x-2.5 pb-3">
        <h2 id={id} className="text-lg font-semibold tracking-[-0.015em]">{title}</h2>
        <span className="text-[13px] text-slate">{note}</span>
      </div>
      {children}
    </section>
  );
}

const EMPTY = "border-t border-line py-4 text-[13px] text-slate";

export default function QueuePage() {
  const { data, error, loading, refresh } = usePoll(api.state);
  const action = useAction(data?.live ?? false, refresh);
  const [query, setQuery] = useState("");
  // Finished-job times change slowly; the queue itself keeps its own faster poll.
  const comparison = usePoll(() => api.comparison(TIMING_DAYS), 60000);
  const times = useMemo(() => indexTimes(comparison.data), [comparison.data]);
  const [toggled, setToggled] = useState<Record<string, boolean>>({});
  // A search opens every match. Groups closed during it stay closed until the search changes.
  const [searchToggled, setSearchToggled] = useState<Record<string, boolean>>({});

  const now = data?.now ?? 0;
  const planFresh = data?.plan_checked_at != null && now - data.plan_checked_at <= data.freshness_s;
  const waiting = data ? queuedPoolJobs(data).filter((j) => matchesJob(j, query)) : [];
  const running = data ? runningPoolJobs(data).filter((j) => matchesJob(j, query)) : [];
  const hosted = data ? hostedJobs(data).filter((j) => matchesJob(j, query)) : [];
  const unmonitored = data ? data.unmonitored_queue.filter((j) => matchesJob(j, query)) : [];
  const hosts = data ? runnerHosts(data.machines) : new Map<string, string>();

  const longQueue = waiting.length + running.length > EXPANDED_JOBS;
  const searching = query.trim() !== "";
  const setOpen = searching ? setSearchToggled : setToggled;
  const isOpen = (group: QueueGroup) =>
    searching ? searchToggled[group.key] ?? true : toggled[group.key] ?? !(longQueue && group.level === 2);
  const setAll = (open: boolean) => {
    const keys = (groups: QueueGroup[]): string[] => groups.flatMap((g) => [g.key, ...keys(g.groups)]);
    setOpen(Object.fromEntries(keys(groupJobs([...waiting, ...running])).map((key) => [key, open])));
  };

  const shared = { state: data!, times, isOpen, onToggle: (g: QueueGroup) => setOpen((t) => ({ ...t, [g.key]: !isOpen(g) })) };

  function changeRule(rule: RuleTarget, name: string, change: RuleChange) {
    const key = `${rule.scope}:${rule.target}:${rule.branch ?? ""}`;
    if ("prioritized" in change && rule.scope === "job") {
      void action.run(key, change.prioritized ? "Prioritized runner provisioning for up to one hour." : "Priority restored.",
        () => api.prioritize(Number(rule.target), change.prioritized));
      return;
    }
    const done = "prioritized" in change
      ? change.prioritized ? `${name} goes first until you undo it.` : "Priority restored."
      : change.mode === "any" ? `${name} no longer has its own worker choice.`
        : change.mode === "only" ? `${name} waits for ${change.machine}.` : `${name} uses ${change.machine} first.`;
    void action.run(key, done, () => api.setQueueRule(rule, change));
  }

  return (
    <div className={PAGE}>
      <PageHeader
        title="Queue"
        description="Choose what gets the next free slot, and on which worker. Running jobs are never interrupted."
        actions={
          <>
          <label className="flex w-full flex-col gap-1 sm:w-64">
            <span className="sr-only">Search jobs</span>
            <input type="search" value={query} placeholder="Search jobs, PR or branch" className={`${INPUT} font-sans`}
              onChange={(e) => { setQuery(e.target.value); setSearchToggled({}); }} />
          </label>
          <Button onClick={() => setAll(true)}>Expand all</Button>
          <Button onClick={() => setAll(false)}>Collapse all</Button>
          </>
        }
      />
      {data ? <ModeNote live={data.live} blocker={data.live_blocker} /> : null}
      {error ? <Banner tone="error">Could not load the queue: {error}</Banner> : null}
      {loading && !data ? <p className="text-sm text-slate">Loading the queue…</p> : null}
      <FeedbackLine feedback={action.feedback} />

      {data ? (
        <>
          {comparison.error && !comparison.data ? <Banner tone="info">Typical run times are unavailable: {comparison.error}</Banner> : null}
          <Section id="waiting" title="Waiting for the pool" note={`${waiting.length} ${query ? "matching" : "queued"}`}>
            {waiting.length ? (
              <WaitingTable {...shared} jobs={waiting} planFresh={planFresh} busy={action.pending !== null} onRule={changeRule} />
            ) : (
              <p className={EMPTY}>{query ? "No queued pool jobs match your search." : "No jobs waiting for the pool."}</p>
            )}
            {waiting.length ? (
              <p className="max-w-[76ch] pt-3 text-xs leading-[18px] text-slate">
                The most specific choice wins: job, PR, repository, then profile. <span className="font-semibold">Exact</span> repositories
                reserve each job&apos;s runner for that job. With <span className="font-semibold">Best effort</span>, GitHub may give the
                runner to another matching job in the same repository.{" "}
                <a href={EXACT_GUIDE} target="_blank" rel="noopener noreferrer" className={LINK}>Make a repository exact</a>
              </p>
            ) : null}
            {data.queue_rules.length ? (
              <details className="mt-3 rounded-xl bg-fog px-4 py-3">
                <summary className="cursor-pointer text-[13px] font-medium">Saved choices ({data.queue_rules.length})</summary>
                <p className="pt-2 text-sm">These stay until you undo them and apply to later jobs too.</p>
                <ul className="pt-2">
                  {data.queue_rules.map((r) => {
                    const name = r.branch ? `${r.target} ${r.branch}` : r.target;
                    const rule = { scope: r.scope, target: r.target, ...(r.branch ? { branch: r.branch } : {}) };
                    return (
                      <li key={`${r.scope}:${name}`} className="flex flex-wrap items-center gap-2 border-t border-line py-2">
                        <span className="min-w-0 flex-1 basis-48 truncate text-sm font-semibold">{name}</span>
                        {r.prioritized ? (
                          <Button size="sm" disabled={action.pending !== null} aria-label={`Undo saved priority for ${name}`}
                            onClick={() => changeRule(rule, name, { prioritized: false })}>Undo priority</Button>
                        ) : null}
                        {r.machine ? (
                          <Button size="sm" disabled={action.pending !== null} aria-label={`Undo saved worker ${r.machine} for ${name}`}
                            onClick={() => changeRule(rule, name, { mode: "any" })}>
                            Undo {r.machine_mode === "only" ? "only" : "prefer"} {r.machine}
                          </Button>
                        ) : null}
                      </li>
                    );
                  })}
                </ul>
              </details>
            ) : null}
          </Section>

          <Section id="running" title="Running on the pool" note={`${running.length} running`}>
            {running.length ? <RunningTable {...shared} jobs={running} hosts={hosts} /> : <p className={EMPTY}>Nothing is running on the pool.</p>}
          </Section>

          {unmonitored.length ? (
            <details className="rounded-xl bg-fog px-4 py-3">
              <summary className="cursor-pointer text-[13px] font-medium">Unmonitored jobs ({unmonitored.length})</summary>
              <p className="pt-2 text-sm">CIPool no longer polls these repositories. Check GitHub for current status.</p>
              <ul className="pt-2">
                {unmonitored.slice(0, 50).map((j) => (
                  <li key={j.id} className="flex flex-wrap items-center gap-3 border-t border-line py-2">
                    <span className="min-w-0 flex-1"><JobTitle job={j} /></span>
                    <span className="text-xs text-slate">Last seen {j.status.replace("_", " ")}</span>
                  </li>
                ))}
              </ul>
              {unmonitored.length > 50 ? <p className="pt-2 text-xs text-slate">Search to narrow this list.</p> : null}
            </details>
          ) : null}

          {hosted.length ? (
            <details className="rounded-xl bg-fog px-4 py-3">
              <summary className="cursor-pointer text-[13px] font-medium">Hosted jobs ({hosted.length})</summary>
              <ul className="pt-2">
                {hosted.slice(0, 50).map((j) => (
                  <li key={j.id} className="flex flex-wrap items-center gap-3 border-t border-line py-2">
                    <span className="min-w-0 flex-1"><JobTitle job={j} /></span>
                    <span className="text-xs text-slate">{j.status.replace("_", " ")}</span>
                  </li>
                ))}
              </ul>
              {hosted.length > 50 ? <p className="pt-2 text-xs text-slate">Search to narrow this list.</p> : null}
            </details>
          ) : null}
        </>
      ) : null}
    </div>
  );
}
