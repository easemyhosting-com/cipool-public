"use client";
import { Check } from "lucide-react";
import { ActiveStep } from "@/components/ActiveStep";
import { Banner, PageHeader } from "@/components/PageHeader";
import { StepList } from "@/components/StepList";
import { api } from "@/lib/api";
import type { AcceptanceCheck } from "@/lib/types";
import { usePoll } from "@/lib/usePoll";

function Acceptance({ check }: { check: AcceptanceCheck }) {
  return (
    <li className="flex items-start gap-2.5">
      {check.state === "done" ? (
        <span role="img" className="mt-px flex size-[18px] shrink-0 items-center justify-center rounded-full bg-ok-wash" aria-label="confirmed">
          <Check className="size-[11px] text-ok" strokeWidth={3.2} />
        </span>
      ) : (
        <span role="img" className="mt-px size-[18px] shrink-0 rounded-full border-[1.5px] border-gray" aria-label={check.state === "manual" ? "check by hand" : "not yet"} />
      )}
      <span className={`text-[13px] leading-[18px] ${check.state === "done" ? "text-ink" : "text-slate"}`}>
        {check.label}
        {check.state === "manual" ? <span className="block text-xs text-slate">Check by hand during the dry run</span> : null}
      </span>
    </li>
  );
}

export default function GetStartedPage() {
  // Poll slowly so typing in the worker form is never disturbed by a refresh.
  const { data, error, loading, refresh } = usePoll(api.onboarding, 10000);

  return (
    <div className="flex min-w-0 flex-1 flex-col lg:flex-row">
      <div className="flex min-w-0 flex-1 flex-col gap-7 px-4 pt-6 pb-12 sm:px-10 sm:pt-9">
        <PageHeader
          title="Set up your CI pool"
          description={`${data ? `${data.total} steps` : "A few steps"} to a verified dry run. Setup connects GitHub and workers. CIPool starts runners and writes routing variables only in live mode.`}
          actions={
            data ? (
              <div className="flex flex-col gap-2 sm:items-end">
                <span className="text-[13px] text-slate">
                  <span className="font-semibold text-ink">{data.completed} of {data.total}</span> complete
                </span>
                <div className="flex gap-1" aria-hidden="true">
                  {data.steps.map((s) => (
                    <span key={s.id} className={`h-1 w-7 rounded-full ${s.state === "done" ? "bg-green" : s.state === "active" ? "bg-primary" : "bg-line"}`} />
                  ))}
                </div>
              </div>
            ) : null
          }
        />
        {error ? (
          <Banner tone="error">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
              <span>Could not load setup progress: {error}</span>
              <button type="button" className="font-semibold underline" onClick={() => void refresh()}>
                Retry loading setup
              </button>
            </div>
          </Banner>
        ) : null}
        {loading && !data ? <p className="text-sm text-slate">Loading setup progress…</p> : null}
        {data ? <StepList steps={data.steps} renderActive={(step) => <ActiveStep step={step} onChanged={refresh} />} /> : null}
      </div>
      <aside aria-label="Dry-run acceptance" className="flex w-full shrink-0 flex-col gap-7 border-t border-line px-4 py-9 sm:px-10 lg:w-80 lg:border-t-0 lg:border-l lg:px-6">
        <section className="flex flex-col gap-3.5">
          <div className="flex flex-col gap-1">
            <h2 className="text-[15px] font-semibold tracking-[-0.01em]">Dry-run acceptance</h2>
            <p className="text-[13px] leading-[18px] text-slate">Confirm these before asking for live mode.</p>
          </div>
          <ul className="flex flex-col gap-3.5">{data?.acceptance.map((c) => <Acceptance key={c.id} check={c} />)}</ul>
        </section>
        <section className="flex flex-col gap-2.5 border-t border-line pt-5">
          <h2 className="text-[13px] font-semibold">Prefer the terminal?</h2>
          <div className="flex flex-col gap-1.5 rounded-[10px] bg-fog p-3 font-mono text-xs leading-[18px]">
            <span>cipool auth check</span>
            <span>cipool machine NAME --enable</span>
            <span>cipool workflow lint ci.yml</span>
          </div>
        </section>
      </aside>
    </div>
  );
}
