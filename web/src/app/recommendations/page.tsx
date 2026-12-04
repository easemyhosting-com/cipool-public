"use client";
import { useEffect, useState } from "react";
import { PAGE } from "@/components/Operations";
import { Banner, PageHeader } from "@/components/PageHeader";
import { StatusPill } from "@/components/StatusPill";
import { api } from "@/lib/api";
import { advice, byAccount, KIND_LABEL, usd, VERDICTS, type AccountAdvice } from "@/lib/recommend";
import type { Recommendation, Verdict } from "@/lib/types";
import { usePoll } from "@/lib/usePoll";

const WINDOWS = [
  { days: 0, label: "Month to date" },
  { days: 30, label: "Last 30 days" },
] as const;

const TONE: Record<Verdict, "ok" | "warn" | "neutral"> = { pool: "ok", keep_hosted: "neutral", already_pool: "ok", insufficient_data: "neutral" };
const min = (n: number) => `${Number.isInteger(n) ? n.toLocaleString("en") : n.toFixed(1)} min`;

/** Advice text with `code` spans for commands. */
function Advice({ text }: { text: string }) {
  return (
    <p className="text-[13px] leading-5">
      {text.split("`").map((part, i) => (i % 2 ? <code key={i} className="rounded bg-fog px-1 font-mono text-xs">{part}</code> : part))}
    </p>
  );
}

function Row({ rec }: { rec: Recommendation }) {
  return (
    <li className="flex flex-col gap-1.5 border-t border-line py-3">
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <span className="min-w-0 text-sm break-words">
          <span className="font-mono text-[13px] text-slate">{rec.repo}</span>{" "}
          <span className="font-semibold">{rec.workflow} › {rec.job}</span>
        </span>
        {rec.recommendation === "pool" ? (
          <span className="tabular font-mono text-[13px] text-ok">saves {min(rec.saved_minutes)} · {usd(rec.saved_usd)}</span>
        ) : null}
      </div>
      <p className="tabular text-xs text-slate">
        {rec.runs} {rec.runs === 1 ? "run" : "runs"} · p90 {min(rec.p90_minutes)} · median {min(rec.median_minutes)} ·{" "}
        {min(rec.minutes)} billed · {rec.kinds.map((k) => KIND_LABEL[k] ?? k).join(", ")}
      </p>
      {(["hosted", "self_hosted", "unknown"] as const).map((kind) => {
        const stats = rec.timing[kind];
        if (!stats) return null;
        const label = { hosted: "GitHub-hosted", self_hosted: "Self-hosted", unknown: "Unclassified runner" }[kind];
        return (
          <p key={kind} className="tabular text-xs text-slate">
            {label} · {stats.samples} measured · run p50 {stats.run_p50_seconds}s / p90 {stats.run_p90_seconds}s
            {stats.queue_p50_seconds !== null ? ` · queue p50 ${stats.queue_p50_seconds}s / p90 ${stats.queue_p90_seconds}s (${stats.queue_samples} measured)` : ""}
          </p>
        );
      })}
      <Advice text={advice(rec)} />
    </li>
  );
}

function AccountSection({ account }: { account: AccountAdvice }) {
  const id = `advice-${account.owner}`;
  const seen = VERDICTS.some((v) => account.groups[v.id].length);
  return (
    <section aria-labelledby={id} className="flex flex-col gap-4 border-t border-line py-5">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <h2 id={id} className="text-lg font-semibold tracking-[-0.015em]">{account.owner}</h2>
        {account.remaining !== null && account.allowance !== null ? (
          <span className="tabular text-[13px] text-slate">{min(account.remaining)} of {min(account.allowance)} hosted left</span>
        ) : null}
        {account.saved_minutes ? (
          <span className="tabular text-[13px] text-ok">Moving the candidates saves about {min(account.saved_minutes)} ({usd(account.saved_usd)})</span>
        ) : null}
      </div>
      {seen ? (
        VERDICTS.map((v) => {
          const rows = account.groups[v.id];
          if (!rows.length) return null;
          return (
            <div key={v.id} className="flex flex-col">
              <h3 className="flex items-center gap-2 pb-1.5 text-[13px] font-semibold">
                {v.title} <StatusPill tone={TONE[v.id]}>{rows.length}</StatusPill>
              </h3>
              <ul aria-label={`${account.owner}: ${v.title}`}>{rows.map((r) => <Row key={`${r.repo}|${r.workflow}|${r.job}`} rec={r} />)}</ul>
            </div>
          );
        })
      ) : (
        <p className="text-[13px] text-slate">No named jobs from this account in the window yet.</p>
      )}
    </section>
  );
}

export default function RecommendationsPage() {
  const [days, setDays] = useState<number>(0);
  // Advice changes slowly; poll once a minute and reload at once when the window changes.
  const { data, error, loading, refresh } = usePoll(() => api.recommendations(days), 60000);
  useEffect(() => {
    void refresh();
  }, [days, refresh]);
  const current = data && data.window.days === days ? data : null;
  const accounts = current ? byAccount(current) : [];

  return (
    <div className={PAGE}>
      <PageHeader
        title="Recommendations"
        description="Which jobs are small enough for the pool and which should stay on GitHub-hosted runners, from each account's job history."
        actions={
          <div role="group" aria-label="Window" className="flex rounded-lg border border-line p-0.5">
            {WINDOWS.map((w) => (
              <button key={w.days} type="button" aria-pressed={days === w.days} onClick={() => setDays(w.days)}
                className={`h-[30px] rounded-md px-3 text-[13px] font-medium ${days === w.days ? "bg-primary text-on-brand" : "text-slate hover:text-ink"}`}>
                {w.label}
              </button>
            ))}
          </div>
        }
      />
      <p className="rounded-[10px] bg-fog px-3.5 py-2.5 text-[13px] leading-[18px]">
        <span className="font-semibold">Advice only.</span> CIPool never edits workflows or changes routing because of this.
        You change <code className="font-mono text-xs">runs-on</code> in the workflow yourself. Savings assume the job had run
        on the pool for the whole window.
      </p>
      {error ? <Banner tone="error">Could not load recommendations: {error}</Banner> : null}
      {(loading || !current) && !error ? <p className="text-sm text-slate">Loading recommendations…</p> : null}
      {current ? (
        <>
          <div className="flex flex-col gap-1.5">
          <p className="tabular text-[13px] text-slate">
            {current.window.label[0]!.toUpperCase() + current.window.label.slice(1)}: {current.totals.candidates}{" "}
            {current.totals.candidates === 1 ? "candidate" : "candidates"} for the pool, about {min(current.totals.saved_minutes)}{" "}
            ({usd(current.totals.saved_usd)}) of hosted time. A job suits the pool when it runs on standard Linux, has at least{" "}
            {current.settings.min_runs} runs and its p90 is at most {current.settings.max_pool_minutes} min.
          </p>
          {current.totals.unattributed_minutes ? (
            <p className="text-[13px] text-slate">
              {min(current.totals.unattributed_minutes)} from {current.totals.unattributed_jobs} jobs have no workflow name yet
              (recorded by an older version). The next usage scan fills in this month&apos;s.
            </p>
          ) : null}
          </div>
          {accounts.length ? (
            <div>{accounts.map((a) => <AccountSection key={a.owner} account={a} />)}</div>
          ) : (
            <p className="border-t border-line py-4 text-[13px] text-slate">No accounts connected yet.</p>
          )}
        </>
      ) : null}
    </div>
  );
}
