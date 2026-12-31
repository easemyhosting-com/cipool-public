"use client";
import Link from "next/link";
import { Diamond, RefreshCw } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/Button";
import { Banner } from "@/components/PageHeader";
import { Briefing } from "@/components/overview/Briefing";
import { SlotBoard } from "@/components/overview/SlotBoard";
import { LINK } from "@/components/overview/shared";
import { ApiError, api } from "@/lib/api";
import { verdict } from "@/lib/briefing";
import { useOverviewLayout } from "@/lib/layout";
import { usePoll } from "@/lib/usePoll";

export default function OverviewPage() {
  const { data: latest, error, loading, refresh } = usePoll(api.state);
  // After a failed refresh the last state stays on screen, but its plan no longer says what happens next.
  const data = latest && error ? { ...latest, plan: [], plan_checked_at: null } : latest;
  const layout = useOverviewLayout();
  const [busy, setBusy] = useState(false);
  const [refreshError, setRefreshError] = useState<string | null>(null);

  async function rediscover() {
    setBusy(true);
    setRefreshError(null);
    try {
      await api.discover();
    } catch (failure) {
      if (!(failure instanceof ApiError && failure.status === 409)) {
        setRefreshError(failure instanceof Error ? failure.message : "Request failed");
      }
    } finally {
      await refresh();
      setBusy(false);
    }
  }

  const known = data ? verdict(data) : null;
  const status = known && error ? { title: "The current state is unknown.", detail: `When last read: ${known.title} ${known.detail}` } : known;
  return (
    <div className={`mx-auto flex w-full min-w-0 flex-col gap-6 px-4 py-6 sm:px-9 sm:py-9 ${layout === "briefing" ? "max-w-[1080px]" : "max-w-[1600px]"}`}>
      <header className="flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0 flex-[1_1_320px]">
          <h1 className="text-2xl leading-tight font-extrabold tracking-[-0.025em] wrap-anywhere sm:text-4xl sm:leading-[1.1]">
            {status ? <><span className="sr-only">Overview: </span>{status.title}</> : "Overview"}
          </h1>
          {status ? <p className="mt-1.5 text-lg wrap-anywhere text-slate">{status.detail}</p> : null}
        </div>
        <Button onClick={() => void rediscover()} disabled={busy}>
          <RefreshCw className={`size-[15px] ${busy ? "animate-spin" : ""}`} aria-hidden="true" /> {busy ? "Refreshing…" : "Refresh inventory"}
        </Button>
      </header>
      {error ? <Banner tone="error">{data ? `Could not refresh, showing the last state: ${error}` : `Could not load the overview: ${error}`}</Banner> : null}
      {refreshError ? <Banner tone="error">Could not refresh inventory: {refreshError}</Banner> : null}
      {loading && !data ? <p className="text-sm text-slate">Loading the overview…</p> : null}
      {data ? (
        <>
          {!data.live ? (
            <p className="flex items-start gap-2.5 rounded-[10px] border border-dry-line bg-dry-wash px-4 py-3 text-[15px]">
              <Diamond className="mt-1 size-4 shrink-0 text-dry" aria-hidden="true" />
              {error ? <span><strong className="text-dry">Dry run when last read.</strong> The mode may have changed since.</span>
                : <span><strong className="text-dry">Dry run.</strong> CIPool starts no runners and writes no GitHub routing variables. Local settings are saved.</span>}
            </p>
          ) : null}
          {layout === "briefing" ? <Briefing state={data} unread={Boolean(error)} /> : <SlotBoard state={data} unread={Boolean(error)} />}
          <p className="text-[13px] text-slate">Prefer another view? <Link href="/settings/#layout" className={LINK}>Change the layout</Link></p>
        </>
      ) : null}
    </div>
  );
}
