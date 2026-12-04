"use client";
import { Lock, RefreshCw } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/Button";
import { ConnectorCard, ConnectorRow } from "@/components/ConnectorCard";
import { ConnectorPanel } from "@/components/ConnectorPanel";
import { GitHubPanel } from "@/components/GitHubPanel";
import { Banner, PageHeader } from "@/components/PageHeader";
import { api } from "@/lib/api";
import { CONNECTOR_CARD } from "@/lib/connectors";
import { GROUPS } from "@/lib/status";
import { usePoll } from "@/lib/usePoll";

export default function IntegrationsPage() {
  const { data, error, loading, refresh } = usePoll(api.integrations);
  const [selected, setSelected] = useState<string | null>("github_app");
  const [refreshing, setRefreshing] = useState(false);
  const chosen = data?.integrations.find((c) => c.id === selected) ?? null;

  async function recheck() {
    setRefreshing(true);
    try {
      await api.discover();
    } catch {
      // A discovery already running is fine; the next poll shows fresh results.
    }
    await refresh();
    setRefreshing(false);
  }

  return (
    <div className="flex min-w-0 flex-1 flex-col lg:flex-row">
      <div className="flex min-w-0 flex-1 flex-col gap-8 px-4 pt-6 pb-12 sm:px-10 sm:pt-9">
        <PageHeader
          title="Integrations"
          description="Connect GitHub accounts, compute and alerting. Each connector is checked before it is used, and the pool stays in dry run until you approve live mode."
          actions={
            <Button onClick={recheck} disabled={refreshing}>
              <RefreshCw className={`size-[15px] ${refreshing ? "animate-spin" : ""}`} aria-hidden="true" />
              {refreshing ? "Refreshing…" : "Refresh inventory"}
            </Button>
          }
        />
        <div className="flex items-center gap-2.5 rounded-[10px] bg-fog px-3.5 py-3">
          <Lock className="size-4 shrink-0 text-ok" strokeWidth={1.8} aria-hidden="true" />
          <p className="text-[13px] leading-[18px]">
            <span className="font-semibold">Keep credentials in private storage.</span>{" "}
            <span className="text-slate">CIPool stores GitHub App keys and billing sign-ins outside SQLite.
              Containers use a persistent volume and mounted secrets. Configure SSH and Tailscale in the deployment.</span>
          </p>
        </div>

        {error ? <Banner tone="error">Could not load integrations: {error}</Banner> : null}
        {loading && !data ? <p className="text-sm text-slate">Loading integrations…</p> : null}

        {data
          ? GROUPS.map((group) => {
              const items = data.integrations.filter((c) => c.group === group.id);
              if (!items.length) return null;
              return (
                <section key={group.id} aria-labelledby={`group-${group.id}`} className="flex flex-col gap-3.5">
                  <div className="flex items-baseline gap-2.5">
                    <h2 id={`group-${group.id}`} className="text-lg font-semibold tracking-[-0.015em]">{group.title}</h2>
                    <span className="text-[13px] text-slate">{group.subtitle}</span>
                  </div>
                  {group.id === "optional" ? (
                    <div className="flex flex-col">
                      {items.map((c) => (
                        <ConnectorRow key={c.id} connector={c} description={CONNECTOR_CARD[c.id] ?? ""}
                          selected={selected === c.id} onSelect={() => setSelected(c.id)} />
                      ))}
                    </div>
                  ) : (
                    <div className="grid grid-cols-[repeat(auto-fill,minmax(220px,1fr))] gap-3">
                      {items.map((c) => (
                        <ConnectorCard key={c.id} connector={c} description={CONNECTOR_CARD[c.id] ?? ""}
                          selected={selected === c.id} onSelect={() => setSelected(c.id)} />
                      ))}
                    </div>
                  )}
                </section>
              );
            })
          : null}
      </div>
      {data && chosen ? (
        chosen.id === "github_app" || chosen.id === "billing" ? (
          <GitHubPanel data={data} onClose={() => setSelected(null)} onChanged={refresh} />
        ) : (
          <ConnectorPanel connector={chosen} onClose={() => setSelected(null)} />
        )
      ) : null}
    </div>
  );
}
