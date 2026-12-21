"use client";
import { useState } from "react";
import { Button } from "@/components/Button";
import { FeedbackLine, INPUT, ModeNote, PAGE, useAction } from "@/components/Operations";
import { Banner, PageHeader } from "@/components/PageHeader";
import { api } from "@/lib/api";
import { githubUrl, hostedJobs, matchesJob, pullRequestUrl, runnerHosts, runningPoolJobs } from "@/lib/operations";
import { age, queuedPoolJobs, waitReason } from "@/lib/overview";
import type { Job } from "@/lib/types";
import { usePoll } from "@/lib/usePoll";

const PAGE_SIZE = 25;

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
  const [limit, setLimit] = useState(PAGE_SIZE);

  const now = data?.now ?? 0;
  const planFresh = data?.plan_checked_at != null && now - data.plan_checked_at <= data.freshness_s;
  const waiting = data ? queuedPoolJobs(data).filter((j) => matchesJob(j, query)) : [];
  const running = data ? runningPoolJobs(data).filter((j) => matchesJob(j, query)) : [];
  const hosted = data ? hostedJobs(data).filter((j) => matchesJob(j, query)) : [];
  const unmonitored = data ? data.unmonitored_queue.filter((j) => matchesJob(j, query)) : [];
  const hosts = data ? runnerHosts(data.machines) : new Map<string, string>();

  return (
    <div className={PAGE}>
      <PageHeader
        title="Queue"
        description="Prioritize requests the next compatible slot for a repository without interrupting running jobs. GitHub chooses the matching job."
        actions={
          <label className="flex w-full flex-col gap-1 sm:w-64">
            <span className="sr-only">Search jobs</span>
            <input type="search" value={query} placeholder="Search jobs, PR or branch" className={`${INPUT} font-sans`}
              onChange={(e) => { setQuery(e.target.value); setLimit(PAGE_SIZE); }} />
          </label>
        }
      />
      {data ? <ModeNote live={data.live} blocker={data.live_blocker} /> : null}
      {error ? <Banner tone="error">Could not load the queue: {error}</Banner> : null}
      {loading && !data ? <p className="text-sm text-slate">Loading the queue…</p> : null}
      <FeedbackLine feedback={action.feedback} />

      {data ? (
        <>
          <Section id="waiting" title="Waiting for the pool" note={`${waiting.length} ${query ? "matching" : "queued"}`}>
            {waiting.length ? (
              <ol>
                {waiting.slice(0, limit).map((j) => (
                  <li key={j.id} className="flex flex-wrap items-center gap-x-4 gap-y-2 border-t border-line py-3">
                    <span className="w-24 shrink-0 font-mono text-xs">
                      {j.prioritized ? "Prioritized" : `Priority ${j.priority ?? "?"}`}
                      {j.prioritized && j.priority_until != null && j.priority_until > now ? (
                        <span className="block text-slate">{Math.ceil((j.priority_until - now) / 60)} min left</span>
                      ) : null}
                    </span>
                    <span className="min-w-0 flex-1 basis-48"><JobTitle job={j} /></span>
                    <span className="min-w-0 flex-1 basis-48 text-xs text-slate">
                      {planFresh ? waitReason(j, data.plan) : "Waiting for a fresh dispatch plan"}
                    </span>
                    <span className="tabular w-20 shrink-0 font-mono text-xs" title="Time waiting">{age(now - j.created_at)} waiting</span>
                    {j.can_prioritize ? (
                      <Button size="sm" disabled={action.pending !== null} aria-label={`${j.prioritized ? "Undo priority for" : "Prioritize"} ${j.repo} ${j.job_name} (job ${j.id})`}
                        onClick={() => void action.run(`priority:${j.id}`,
                          j.prioritized ? "Priority restored." : "Prioritized runner provisioning for up to one hour.",
                          () => api.prioritize(j.id, !j.prioritized))}>
                        {j.prioritized ? "Undo priority" : "Prioritize"}
                      </Button>
                    ) : null}
                  </li>
                ))}
              </ol>
            ) : (
              <p className={EMPTY}>{query ? "No queued pool jobs match your search." : "No jobs waiting for the pool."}</p>
            )}
            {waiting.length > limit ? (
              <Button size="sm" className="mt-3 self-start" onClick={() => setLimit((n) => n + PAGE_SIZE)}>
                Show {Math.min(PAGE_SIZE, waiting.length - limit)} more
              </Button>
            ) : null}
          </Section>

          <Section id="running" title="Running on the pool" note={`${running.length} running`}>
            {running.length ? (
              <ul>
                {running.map((j) => (
                  <li key={j.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 border-t border-line py-3">
                    <span className="min-w-0 flex-1 basis-48"><JobTitle job={j} /></span>
                    <span className="flex-1 basis-40 text-[13px]">
                      {hosts.get(j.runner_name) ? <>on <span className="font-semibold">{hosts.get(j.runner_name)}</span></> : <span className="text-warn">Untracked runner</span>}
                    </span>
                    <span className="tabular w-24 shrink-0 font-mono text-xs">
                      {j.started_at ? `${age(now - j.started_at)} running` : `${age(now - j.created_at)} old`}
                    </span>
                  </li>
                ))}
              </ul>
            ) : <p className={EMPTY}>Nothing is running on the pool.</p>}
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
