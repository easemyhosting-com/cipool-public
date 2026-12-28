"use client";
import { useState } from "react";
import { Banner } from "@/components/PageHeader";
import { api, ApiError } from "@/lib/api";
import type { Figure, SizingJob } from "@/lib/types";
import { usePoll } from "@/lib/usePoll";

const DAYS = 30;
const num = (n: number) => n.toLocaleString("en", { maximumFractionDigits: 1 });

/** "median / 95th percentile / highest unit", or null when no run measured it. */
function triple(f: Figure, unit: string) {
  return f ? `${num(f.p50)} / ${num(f.p95)} / ${num(f.max)} ${unit}` : null;
}

function Cell({ label, figure, unit }: { label: string; figure: Figure; unit: string }) {
  const text = triple(figure, unit);
  return (
    <span className="block">
      {text ? <>{label} {text}{figure && figure.samples ? ` (${figure.samples})` : ""}</> : `${label} not measured`}
    </span>
  );
}

function SizeCell({ job, onSet, busy }: { job: SizingJob; onSet: (size: "standard" | "small") => void; busy: boolean }) {
  if (!job.suggestion) return null;
  const small = job.approved === "small";
  return (
    <td className="px-2 py-2 text-xs">
      <span className="block font-semibold">{small ? "Small" : "Standard"}</span>
      <span className="block text-slate">Suggested {job.suggestion.size}: {job.suggestion.reason}</span>
      {job.reverted ? <span className="block text-warn">Moved back: {job.reverted.reason}</span> : null}
      {small ? (
        <button type="button" disabled={busy} onClick={() => onSet("standard")} className="mt-1 underline">Use standard</button>
      ) : job.approved_arch ? (
        <span className="block text-slate">Small on {job.approved_arch} only</span>
      ) : job.suggestion.size === "small" ? (
        <button type="button" disabled={busy} onClick={() => onSet("small")} className="mt-1 underline">Use small</button>
      ) : null}
    </td>
  );
}

function JobRow({ job, sizeCell }: { job: SizingJob; sizeCell: React.ReactNode }) {
  const f = job.figures;
  return (
    <tr className="border-t border-line align-top">
      <th scope="row" className="px-2 py-2 font-normal">
        <span className="block text-xs text-slate">{job.repo}</span>
        {[job.workflow, job.job].filter(Boolean).join(" / ") || "Unnamed job"}
        <span className="block text-xs text-slate">
          {job.arch} · {job.workspace === "memory" ? "in-memory workspace" : job.workspace === "disk" ? "disk workspace" : "workspace unknown"}
        </span>
      </th>
      <td className="tabular px-2 py-2 text-xs">
        {job.measured} of {job.runs} {job.runs === 1 ? "run" : "runs"} reported
      </td>
      <td className="tabular px-2 py-2 text-xs">
        <Cell label="Peak" figure={f.peak_mib} unit="MiB" />
        {job.limit_mib ? <span className="block text-slate">of {num(job.limit_mib)} MiB</span> : null}
        <Cell label="Working memory" figure={f.working_mib} unit="MiB" />
        <Cell label="In-memory files" figure={f.shmem_mib} unit="MiB" />
        <Cell label="Swap" figure={f.swap_mib} unit="MiB" />
        <Cell label="Waited for memory" figure={f.memory_stall_pct} unit="%" />
        <Cell label="Hit the limit" figure={f.limit_hits} unit="times" />
      </td>
      <td className="tabular px-2 py-2 text-xs">
        <Cell label="Average" figure={f.avg_cores} unit="cores" />
        <Cell label="Throttled" figure={f.throttled_pct} unit="%" />
      </td>
      <td className="tabular px-2 py-2 text-xs">
        <Cell label="Run" figure={f.duration_s} unit="s" />
        <Cell label="Queue" figure={f.queue_s} unit="s" />
        {f.start_s ? <Cell label="Runner start" figure={f.start_s} unit="s" /> : null}
        {f.setup_s ? <Cell label="Set-up" figure={f.setup_s} unit="s" /> : null}
        {f.checkout_s ? <Cell label="Checkout" figure={f.checkout_s} unit="s" /> : null}
        {f.cache_s ? <Cell label="Cache" figure={f.cache_s} unit="s" /> : null}
        {f.containers_s ? <Cell label="Containers" figure={f.containers_s} unit="s" /> : null}
      </td>
      <td className="tabular px-2 py-2 text-xs">
        {job.oom_runs ? <span className="block text-warn">{job.oom_runs} out of memory</span> : null}
        {job.near_limit_runs ? <span className="block">{job.near_limit_runs} reached its limit</span> : null}
        {job.oom_runs === null ? <span className="block text-slate">Kills not measured</span> : null}
        {job.near_limit_runs === null ? <span className="block text-slate">Reaching the limit not measured</span> : null}
        {job.oom_runs === 0 && job.near_limit_runs === 0 ? "—" : null}
      </td>
      {sizeCell}
    </tr>
  );
}

/** Read-only: what finished pool jobs used (GET /api/v1/sizing). Missing figures read "not measured", never 0. */
export function MeasuredUse() {
  const { data, error, refresh } = usePoll(() => api.sizing(DAYS), 60000);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const sized = Boolean(data?.sizes?.enabled);
  async function setSize(job: SizingJob, size: "standard" | "small") {
    setBusy(true);
    setMessage(null);
    try {
      await api.setJobSize(job, size);
      setMessage(`${job.job} now runs ${size}.`);
    } catch (e) {
      // Only the controller's own refusal says that nothing changed.
      setMessage(e instanceof ApiError ? `Not changed: ${e.message}` : (e as Error).message);
    } finally {
      await refresh();
      setBusy(false);
    }
  }
  return (
    <section aria-labelledby="measured-use" className="flex flex-col gap-3 border-t border-line pt-5">
      <h2 id="measured-use" className="text-lg font-semibold">Measured use</h2>
      <p className="text-sm text-slate">
        Finished pool jobs in the last {DAYS} days, from the figures each runner reports when its job ends. Each figure
        is median / 95th percentile / highest, with the number of runs that reported it. A job can forge its own
        figures, so treat them as advice.
      </p>
      {error ? <Banner tone="error">Could not load measured use: {error}</Banner> : null}
      {sized && data?.sizes ? (
        <p className="text-sm text-slate">
          A small runner gets {data.sizes.small_cpus} CPU and {data.sizes.small_memory_mib.toLocaleString("en")} MiB; standard
          gets {data.sizes.standard_cpus ? `${data.sizes.standard_cpus} CPU` : "no CPU limit"} and {data.sizes.standard_memory_mib
            ? `${data.sizes.standard_memory_mib.toLocaleString("en")} MiB` : "no memory limit"}. A job runs small
          only after you choose it here, and goes back to standard by itself at the first sign that it ran out of memory.
        </p>
      ) : null}
      {message ? <p role="status" className="text-sm">{message}</p> : null}
      {data ? (
        data.jobs.length ? (
          <div className="overflow-x-auto">
            <table aria-label="Measured use of pool jobs" className="w-full text-left text-sm">
              <thead><tr>{["Job", "Reported", "Memory", "CPU", "Time", "Limits", ...(sized ? ["Size"] : [])].map((h) => (
                <th key={h} scope="col" className="px-2 py-2 font-semibold">{h}</th>
              ))}</tr></thead>
              <tbody>{data.jobs.map((job) => (
                <JobRow key={JSON.stringify([job.repo, job.workflow, job.job, job.arch, job.workspace])} job={job}
                  sizeCell={sized ? <SizeCell job={job} busy={busy} onSet={(size) => void setSize(job, size)} /> : null} />
              ))}</tbody>
            </table>
          </div>
        ) : <p className="text-sm text-slate">No finished pool jobs in the last {DAYS} days.</p>
      ) : error ? null : <p className="text-sm text-slate">Loading measured use…</p>}
    </section>
  );
}
