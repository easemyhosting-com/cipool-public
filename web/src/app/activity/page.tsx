"use client";
import { Button } from "@/components/Button";
import { FeedbackLine, ModeNote, PAGE, useAction } from "@/components/Operations";
import { Banner, PageHeader } from "@/components/PageHeader";
import { StatusPill } from "@/components/StatusPill";
import { api } from "@/lib/api";
import { githubUrl } from "@/lib/operations";
import { age, ALERT_TITLES } from "@/lib/overview";
import type { Alert, Decision, FinishedJob, FleetState, LoopStats } from "@/lib/types";
import { usePoll } from "@/lib/usePoll";

type Action = ReturnType<typeof useAction>;

const ago = (state: FleetState, ts: number | null) => (ts === null ? "never" : `${age(state.now - ts)} ago`);
const dur = (s: number | null) => (s === null ? "–" : age(s));
const target = (t: string) => (t === "fleet" ? "pool" : "hosted");
const LOOPS: Record<string, string> = { discover: "Inventory discovery", tick: "Dispatch tick", router: "Router" };

const secs = (s: number | null) => (s === null ? "–" : s < 10 ? `${s.toFixed(2)}s` : `${Math.round(s)}s`);
const mib = (m: number | null) => (m === null ? "–" : `${Math.round(m)} MiB`);

/** p95 wall-clock and CPU time of a loop's recent cycles. */
function cycleTimes(loop: LoopStats) {
  return `p95 ${secs(loop.p95_s)} · CPU ${secs(loop.p95_cpu_s)} · max ${secs(loop.max_s)}`;
}

/** The controller process's own memory and CPU, as the service last published them. */
function controllerNote(state: FleetState) {
  const c = state.controller;
  if (!c) return "Process figures appear once the service publishes them";
  const when = c.age_s === null ? "age unknown" : `published ${age(c.age_s)} ago`;
  return `${when}: process ${mib(c.rss_mib)} (peak ${mib(c.peak_rss_mib)}) · CPU ${c.cpu_percent_since_start ?? "–"}% since start · ${c.threads ?? "–"} threads · database ${mib(c.db_mib)}`;
}

function Section({ id, title, note, children }: { id: string; title: string; note?: string; children: React.ReactNode }) {
  return (
    <section aria-labelledby={id} className="flex flex-col gap-2">
      <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
        <h2 id={id} className="text-lg font-semibold tracking-[-0.015em]">{title}</h2>
        {note ? <span className="text-[13px] text-slate">{note}</span> : null}
      </div>
      {children}
    </section>
  );
}

const Empty = ({ children }: { children: React.ReactNode }) => <p className="border-t border-line py-3 text-[13px] text-slate">{children}</p>;

function AlertRow({ alert, state, action }: { alert: Alert; state: FleetState; action: Action }) {
  const title = ALERT_TITLES[alert.kind] ?? alert.kind;
  return (
    <li className="flex flex-wrap items-start gap-x-4 gap-y-2 border-t border-line py-3">
      <div className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="text-sm font-semibold">{title}{alert.key ? <span className="font-normal text-slate"> · {alert.key}</span> : null}</span>
        <span className="text-[13px] break-words">{alert.detail}</span>
        <span className="text-xs text-slate">Raised {ago(state, alert.ts)}{alert.resolved_at ? ` · resolved ${ago(state, alert.resolved_at)}` : ""}</span>
      </div>
      {alert.resolved_at === null ? (
        <Button size="sm" disabled={action.pending !== null} aria-label={`Resolve alert: ${title}${alert.key ? ` (${alert.key})` : ""}`}
          onClick={() => void action.run(`alert:${alert.id}`, `Alert resolved: ${title}. It is raised again if the problem returns.`, () => api.resolveAlert(alert.id), false)}>
          Resolve
        </Button>
      ) : null}
    </li>
  );
}

function DecisionRow({ d, state }: { d: Decision; state: FleetState }) {
  return (
    <li className="flex flex-col gap-0.5 border-t border-line py-3">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3">
        <span className="text-sm"><span className="font-mono font-semibold break-all">{d.repo}</span> · {d.applied ? "Switched to" : "Preview target:"} {target(d.target)}</span>
        <time className="text-xs text-slate">{ago(state, d.ts)}</time>
      </div>
      <span className="text-[13px] text-slate">{d.reason}</span>
    </li>
  );
}

function JobRow({ j }: { j: FinishedJob }) {
  const url = githubUrl(j.html_url);
  const name = `${j.repo} / ${j.job_name || "job"}`;
  const queued = j.started_at !== null && j.created_at !== null ? j.started_at - j.created_at : null;
  const ran = j.completed_at !== null && j.started_at !== null ? j.completed_at - j.started_at : null;
  const ok = j.conclusion === "success";
  return (
    <li className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-line py-2.5">
      <span className="min-w-0 flex-1 text-[13px] break-all">
        {url ? <a href={url} target="_blank" rel="noopener noreferrer" className="font-medium underline-offset-2 hover:underline">{name}</a> : name}
        <span className="block text-xs text-slate">{j.runner_name ? `Runner ${j.runner_name}` : "Hosted or unknown runner"}</span>
      </span>
      <span className="tabular font-mono text-xs text-slate">queued {dur(queued)} · ran {dur(ran)}</span>
      <StatusPill tone={ok ? "ok" : j.conclusion === "failure" ? "error" : j.conclusion ? "warn" : "neutral"}>{j.conclusion || "unknown"}</StatusPill>
    </li>
  );
}

export default function ActivityPage() {
  const { data, error, loading, refresh } = usePoll(api.state);
  const action = useAction(data?.live ?? false, refresh);
  const routing = usePoll(api.routingPreviewStatus);
  const preview = routing.data?.status === "complete" && !routing.error ? routing.data.rows : null;
  const previewBusy = routing.data?.status === "queued" || routing.data?.status === "running";
  const previewMessage = routing.error ? `Could not load routing preview. ${routing.error}` : {
    idle: "",
    queued: "Waiting for the current routing cycle…",
    running: "Reading usage and refreshing job history…",
    complete: preview ? `Routing preview complete for ${preview.length} ${preview.length === 1 ? "repository" : "repositories"}. No GitHub variables changed.` : "",
    failed: "Routing preview failed. Try again.",
    stopped: "The controller stopped the preview. Try again when it is online.",
    stale: "Repositories, routing settings or the billing month changed. Run a fresh preview.",
  }[routing.data?.status ?? "idle"];
  const open = data?.alerts.filter((a) => a.resolved_at === null) ?? [];
  const resolved = data?.alerts.filter((a) => a.resolved_at !== null) ?? [];
  const applied = data?.decisions.filter((d) => d.applied) ?? [];
  const previews = data?.decisions.filter((d) => !d.applied) ?? [];
  const watched = data?.machines.filter((m) => m.enabled || m.heartbeat || m.stuck_runners.length) ?? [];

  return (
    <div className={PAGE}>
      <PageHeader title="Activity" description="Alerts, routing decisions, worker health and recent jobs, newest first." />
      {data ? <ModeNote live={data.live} blocker={data.live_blocker} /> : null}
      {error ? <Banner tone="error">Could not load activity: {error}</Banner> : null}
      {loading && !data ? <p className="text-sm text-slate">Loading activity…</p> : null}
      <FeedbackLine feedback={action.feedback} />
      {data ? (
        <>
          <Section id="alerts" title="Open alerts" note={open.length ? `${open.length} open` : undefined}>
            {open.length ? (
              <ul>{open.map((a) => <AlertRow key={a.id} alert={a} state={data} action={action} />)}</ul>
            ) : <Empty>No open alerts.</Empty>}
            {resolved.length ? (
              <details>
                <summary className="w-fit cursor-pointer rounded-md text-[13px] font-medium">Resolved alerts ({resolved.length})</summary>
                <ul>{resolved.map((a) => <AlertRow key={a.id} alert={a} state={data} action={action} />)}</ul>
              </details>
            ) : null}
          </Section>

          <Section id="routing" title="Routing decisions" note="Where each repository's CI_RUNNER was switched">
            {applied.length ? <ul>{applied.map((d) => <DecisionRow key={d.id} d={d} state={data} />)}</ul> : <Empty>No routing changes have been applied.</Empty>}
          </Section>

          <Section id="preview" title="Routing preview"
            note={data.live ? "Decisions the router computed but did not write" : "In dry run the router records what it would switch, and writes nothing"}>
            <div className="flex flex-wrap items-center gap-3">
              <Button size="sm" disabled={action.pending !== null || routing.loading || previewBusy}
                onClick={() => void action.run("router", "Routing preview requested.",
                  async () => {
                    try {
                      await api.startRoutingPreview();
                    } finally {
                      await routing.refresh();
                    }
                  }, false)}>
                Preview routing
              </Button>
              <span className="text-xs text-slate">Reads each account&apos;s usage from GitHub and changes no variables.</span>
            </div>
            <p role="status" className="text-xs text-slate empty:hidden">{previewMessage}</p>
            {preview ? (
              preview.length ? (
                <ul aria-label="Latest preview">
                  {preview.map((r) => (
                    <li key={r.repo} className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5 border-t border-line py-2.5 text-[13px]">
                      <span className="font-mono font-semibold break-all">{r.repo}</span>
                      <StatusPill tone="neutral">{r.changed ? `Would switch to ${target(r.target)}` : `No change · ${target(r.target)}`}</StatusPill>
                      <span className="w-full text-slate">{r.reason}{r.remaining !== null ? ` · ${Math.round(r.remaining)} min left` : ""}</span>
                    </li>
                  ))}
                </ul>
              ) : <Empty>No enabled, workflow-verified repositories to route.</Empty>
            ) : null}
            {previews.length ? <ul aria-label="Recorded previews">{previews.map((d) => <DecisionRow key={d.id} d={d} state={data} />)}</ul> : (
              <Empty>No recorded previews yet. They appear after the router&apos;s next run.</Empty>
            )}
          </Section>

          <Section id="health" title="Worker health" note={`Silent after ${data.health_settings.stale_heartbeat_s?.value ?? "–"}s without a heartbeat`}>
            {data.stuck_runners.map((r) => (
              <p key={r.name} className="rounded-lg bg-warn-wash px-3 py-2 text-[13px] text-warn">
                <span className="font-semibold">Stuck runner {r.name}</span> on {r.machine}{r.repo ? ` (${r.repo})` : ""}: {r.reason}. Clear it with{" "}
                <code className="font-mono">cipool unblock {r.name}</code>.
              </p>
            ))}
            {watched.length ? (
              <ul>
                {watched.map((m) => (
                  <li key={m.name} className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-line py-2.5 text-[13px]">
                    <span className="min-w-[8rem] font-semibold">{m.name}</span>
                    <span className="flex-1 text-slate">
                      {m.heartbeat ? `Heartbeat ${m.heartbeat.ok ? "OK" : `failed${m.heartbeat.detail ? ` (${m.heartbeat.detail})` : ""}`} · ${ago(data, m.heartbeat.ts)}` : "No heartbeat recorded"}
                      {m.failed_probes_1h ? ` · ${m.failed_probes_1h} failed ${m.failed_probes_1h === 1 ? "probe" : "probes"} in the last hour` : ""}
                    </span>
                    <StatusPill tone={m.silent || m.stuck_runners.length ? "warn" : m.heartbeat?.ok ? "ok" : "neutral"}>
                      {m.stuck_runners.length ? "Stuck runner" : m.silent ? "Silent" : m.heartbeat?.ok ? "Healthy" : "Unknown"}
                    </StatusPill>
                  </li>
                ))}
              </ul>
            ) : <Empty>No enabled workers.</Empty>}
            <p className="text-xs text-slate">Heartbeat history is kept for {data.health_settings.heartbeat_retention_h?.value ?? "–"} hours. <code className="font-mono">cipool health</code> prints it.</p>
          </Section>

          <Section id="loops" title="Controller loops" note={controllerNote(data)}>
            <ul>
              {Object.entries(data.health.loops).map(([name, loop]) => (
                <li key={name} className="flex flex-wrap items-center gap-x-3 border-t border-line py-2.5 text-[13px]">
                  <span className="flex-1">{LOOPS[name] ?? name}</span>
                  {data.controller?.loops[name] ? <span className="tabular text-xs text-slate">{cycleTimes(data.controller.loops[name])}</span> : null}
                  <span className="text-xs text-slate">Last run {ago(data, loop.checked_at)}</span>
                  <StatusPill tone={loop.ok && !loop.stale ? "ok" : "warn"}>{loop.stale ? "Stale" : loop.ok ? "OK" : "Failed"}</StatusPill>
                </li>
              ))}
            </ul>
          </Section>

          <Section id="finished" title="Finished jobs" note="Latest 15">
            {data.recent.length ? <ul>{data.recent.map((j, i) => <JobRow key={`${j.html_url || j.repo}-${i}`} j={j} />)}</ul> : <Empty>No finished jobs recorded yet.</Empty>}
          </Section>

          <Section id="timings" title="Timings" note="Last 7 days, per repository and runner">
            {data.stats.length ? (
              <div className="overflow-x-auto">
                <table className="w-full min-w-[520px] text-left text-[13px]">
                  <thead className="text-[11px] tracking-wide text-slate">
                    <tr>{["Repository", "Runner", "Jobs", "Queue p50 / p90", "Run p50 / p90", "Failed"].map((h) => <th key={h} scope="col" className="py-2 pr-4 font-medium">{h}</th>)}</tr>
                  </thead>
                  <tbody className="tabular font-mono text-xs">
                    {data.stats.map((r) => (
                      <tr key={`${r.repo}-${r.runner}`} className="border-t border-line">
                        <th scope="row" className="py-2 pr-4 font-sans text-[13px] font-medium break-all">{r.repo}</th>
                        <td className="py-2 pr-4 font-sans">{r.runner === "pool" ? "Pool" : "Hosted"}</td>
                        <td className="py-2 pr-4">{r.jobs}</td>
                        <td className="py-2 pr-4">{dur(r.queue_p50)} / {dur(r.queue_p90)}</td>
                        <td className="py-2 pr-4">{dur(r.run_p50)} / {dur(r.run_p90)}</td>
                        <td className="py-2 pr-4">{r.failed}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : <Empty>No completed jobs in the last 7 days.</Empty>}
          </Section>
        </>
      ) : null}
    </div>
  );
}
