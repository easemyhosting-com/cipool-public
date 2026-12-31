"use client";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/Button";
import { LayoutControl } from "@/components/LayoutControl";
import { Fact, FeedbackLine, INPUT, PAGE, useAction } from "@/components/Operations";
import { Banner, PageHeader } from "@/components/PageHeader";
import { StatusPill } from "@/components/StatusPill";
import { api, liveReadinessError } from "@/lib/api";
import { healthOverrides } from "@/lib/operations";
import type { FleetState } from "@/lib/types";
import { usePoll } from "@/lib/usePoll";

type Action = ReturnType<typeof useAction>;

const HEALTH: Record<string, { label: string; unit: string; help: string }> = {
  heartbeat_retention_h: { label: "Heartbeat history", unit: "h", help: "How long worker heartbeats are kept (1–168)." },
  stale_heartbeat_s: { label: "Silent after", unit: "s", help: "No successful heartbeat for this long marks a worker silent (30–86400)." },
  stuck_runner_s: { label: "Stuck after", unit: "s", help: "A runner busy this long with no completed job is stuck (600–432000)." },
  auto_unblock: { label: "Auto unblock", unit: "", help: "off, report (raise an alert) or reap (remove stuck runners, drain silent workers)." },
};
const SOURCE: Record<string, string> = { worker: "Worker override", settings: "Saved setting", config: "config.toml", default: "Default" };

const POOL_WITHOUT_WORKER: { value: string; label: string; help: string }[] = [
  { value: "always", label: "Always (default)",
    help: "Spent allowance always goes to the pool. Jobs queue until a worker comes back; GitHub cancels a job that waits 24 hours." },
  { value: "if-enabled", label: "Only while a worker is enabled",
    help: "Spent allowance goes to the pool while an enabled worker with slots could run the job, even if it is offline right now. With none enabled, the repository goes back to hosted runners instead of waiting for a runner that never starts." },
  { value: "never", label: "Never without an online worker",
    help: "Spent allowance goes to the pool only while a healthy worker that can serve the repository is online." },
];

function PoolWithoutWorker({ data, action }: { data: FleetState; action: Action }) {
  const current = data.routing_settings.pool_without_worker;
  const [choice, setChoice] = useState(String(current?.value ?? "always"));
  // The source matters too: "Use default" can keep the same value while discarding an unsaved choice.
  useEffect(() => setChoice(String(current?.value ?? "always")), [current?.value, current?.source]);
  const busy = action.pending !== null;
  const selected = POOL_WITHOUT_WORKER.find((m) => m.value === choice);
  if (!current) return null;
  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2.5">
        <label htmlFor="pool-without-worker" className="text-[13px] font-semibold">Use the pool when the allowance is spent and no worker is online</label>
        <StatusPill tone="neutral">{SOURCE[current.source] ?? current.source}</StatusPill>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <select id="pool-without-worker" value={choice} onChange={(e) => setChoice(e.target.value)} className={INPUT} disabled={busy}>
          {POOL_WITHOUT_WORKER.map((m) => <option key={m.value} value={m.value}>{m.label}</option>)}
        </select>
        <Button disabled={busy || choice === String(current.value)}
          onClick={() => void action.run("routing", "Saved. The router applies it on its next cycle.", () => api.setRoutingSetting("pool_without_worker", choice))}>
          Save
        </Button>
        {current.source === "settings" ? (
          <Button disabled={busy}
            onClick={() => void action.run("routing", "Saved setting removed. config.toml or the default applies.", () => api.setRoutingSetting("pool_without_worker", null))}>
            Use default
          </Button>
        ) : null}
      </div>
      <p className="text-xs leading-5 text-slate">
        {selected?.help} {choice === "always" ? "" : "Hosted runners after the allowance is spent fail, or bill the account if it has an Actions budget. "}CLI: <code className="font-mono text-ink">cipool settings set pool_without_worker {choice}</code>
      </p>
    </div>
  );
}

function ReadinessScopeHint() {
  return (
    <p className="text-[13px] leading-5">
      Set <code className="font-mono">[readiness]</code> in config.toml to the approved repositories and workers,
      then restart the controller. Run <code className="font-mono">cipool readiness --configured</code> for details.
    </p>
  );
}

function FailedChecks({ report }: { report: NonNullable<FleetState["live_readiness"]> }) {
  return (
    <ul className="space-y-2" aria-label="Failed or unknown readiness checks">
      {report.checks.filter((check) => check.status === "fail" || check.status === "unknown").map((check) => (
        <li key={`${check.check} ${check.scope}`}>
          <span className="font-mono">{check.check}</span> ({check.scope}, {check.status}). {check.reason}
        </li>
      ))}
    </ul>
  );
}

/** New [runner] settings from the configuration. The pool keeps running with the approved ones until these are approved. */
function RunnerUpdate({ update, action }: { update: NonNullable<FleetState["runner_update"]>; action: Action }) {
  const [typed, setTyped] = useState("");
  const [failed, setFailed] = useState<FleetState["live_readiness"]>(null);
  const busy = action.pending !== null;
  return (
    <form aria-label="New runner settings" className="flex flex-col gap-3 rounded-xl border border-line bg-surface p-4"
      onSubmit={(event) => {
        event.preventDefault();
        if (busy || typed !== update.confirmation) return;
        setFailed(null);
        void action.run("runner-update", "New runner settings approved. The next jobs use them.", async () => {
          try {
            return await api.approveRunner(typed);
          } catch (error) {
            setFailed(liveReadinessError(error));
            throw error;
          }
        }, false);
      }}>
      <div className="flex flex-col gap-1">
        <h3 className="text-[15px] font-semibold">New runner settings wait for your approval</h3>
        <p className="text-[13px] leading-5">The pool is running normally with the settings you approved before. Nothing changes until you approve these.</p>
      </div>
      <dl className="flex flex-col gap-2.5">
        {update.changes.map((change) => (
          <div key={change.key} className="flex flex-col gap-0.5 text-[13px]">
            <dt className="font-semibold"><code className="font-mono">{change.key}</code></dt>
            <dd className="font-mono text-xs break-all text-slate">Now: {change.current || "not set"}</dd>
            <dd className="font-mono text-xs break-all">New: {change.new || "not set"}</dd>
          </div>
        ))}
      </dl>
      <label className="flex flex-col gap-1 text-[13px]">
        <span>Type <code className="font-mono">{update.confirmation}</code> to approve</span>
        <input className={INPUT} value={typed} onChange={(event) => setTyped(event.target.value)} disabled={busy} autoComplete="off" spellCheck={false} />
      </label>
      <div>
        <Button type="submit" variant="primary" disabled={busy || typed !== update.confirmation}>
          {action.pending === "runner-update" ? "Checking workers…" : "Approve"}
        </Button>
      </div>
      {failed ? <div className="text-[13px]"><FailedChecks report={failed} /></div> : null}
    </form>
  );
}

function Mode({ data, action, approval }: { data: FleetState; action: Action; approval: Action }) {
  const [confirming, setConfirming] = useState(false);
  const [typed, setTyped] = useState("");
  // A refusal belongs to the scope it was requested for; a restart with a new [readiness] scope discards it.
  const [failed, setFailed] = useState<{ phrase: string | null; report: FleetState["live_readiness"] } | null>(null);
  const launchButton = useRef<HTMLButtonElement>(null);
  const cancelButton = useRef<HTMLButtonElement>(null);
  const restoreFocus = useRef(false);
  const busy = action.pending !== null;
  const phrase = data.live_confirmation;
  const showConfirmation = confirming && !data.live && !data.live_blocker && Boolean(phrase);
  const refused = failed !== null && failed.phrase === phrase ? failed.report : null;
  const readiness = refused ?? data.live_readiness;
  useEffect(() => {
    if (showConfirmation) {
      cancelButton.current?.focus();
    } else if (restoreFocus.current) {
      launchButton.current?.focus();
      restoreFocus.current = false;
    }
  }, [showConfirmation]);

  function cancel() {
    restoreFocus.current = true;
    setConfirming(false);
    setTyped("");
  }

  async function goLive() {
    setFailed(null);
    const changed = await action.run("mode", "Live mode on. Routing and runner launches start on the next tick.", async () => {
      try {
        return await api.setLiveMode(typed);
      } catch (error) {
        setFailed({ phrase, report: liveReadinessError(error) });
        throw error;
      }
    }, false);
    if (changed) cancel();
  }

  if (data.live) {
    return (
      <div className="flex flex-col gap-3">
        {data.runner_update ? <RunnerUpdate key={data.runner_update.confirmation} update={data.runner_update} action={approval} /> : null}
        <p className="text-[13px] leading-5">
          The controller writes <code className="font-mono">CI_RUNNER</code> on GitHub and starts runner containers.
          Switching to dry run stops new writes and launches; running jobs finish.
        </p>
        <div>
          <Button disabled={busy} onClick={() => void action.run("mode", "Switched to dry run. No new runners start and no variables change.", () => api.setDryMode(), false)}>
            Switch to dry run
          </Button>
        </div>
      </div>
    );
  }
  return (
    <div className="flex flex-col gap-3">
      <p className="text-[13px] leading-5">
        The controller records routing decisions and plans placement, but starts no runners and changes nothing on GitHub.
      </p>
      {data.live_blocker ? (
        <p className="rounded-lg bg-warn-wash px-3 py-2 text-[13px] text-warn">
          <span className="font-semibold">Live mode is blocked:</span> {data.live_blocker} Fix <code className="font-mono">[runner]</code> in
          config.toml, then restart the controller.
        </p>
      ) : !phrase ? (
        <ReadinessScopeHint />
      ) : showConfirmation ? (
        <div role="group" aria-label="Confirm live mode" className="flex flex-col gap-3 rounded-xl border border-warn/40 bg-warn-wash p-4"
          onKeyDown={(event) => {
            if (event.key === "Escape" && !busy) {
              event.preventDefault();
              cancel();
            }
          }}>
          <p className="text-[13px] leading-5 text-ink">
            <span className="font-semibold">Go live?</span> CIPool can change GitHub variables and start runner containers on enabled
            workers. Go live only with the owner&apos;s approval, after the dry-run acceptance checks in{" "}
            <Link href="/get-started/" className="font-medium underline underline-offset-2">Get started</Link>, starting with one canary repository.
          </p>
          <label className="flex flex-col gap-1 text-[13px]">
            <span>Type <code className="font-mono">{phrase}</code> to confirm</span>
            <input className={INPUT} value={typed} onChange={(event) => setTyped(event.target.value)}
              disabled={busy} autoComplete="off" spellCheck={false} />
          </label>
          <div className="flex flex-wrap gap-2">
            <Button variant="primary" disabled={busy || typed !== phrase} onClick={() => void goLive()}>
              {action.pending === "mode" ? "Switching…" : "Yes, go live"}
            </Button>
            <Button ref={cancelButton} disabled={busy} onClick={cancel}>Cancel</Button>
          </div>
        </div>
      ) : (
        <div>
          <Button ref={launchButton} variant="primary" disabled={busy} onClick={() => setConfirming(true)}>Go live…</Button>
        </div>
      )}
      {readiness && (
        <div className="flex flex-col gap-2 text-[13px]">
          {refused && (!refused.repository || !refused.worker) && <ReadinessScopeHint />}
          <p className="font-semibold">Readiness checks{readiness.repository && readiness.worker
            ? ` for ${readiness.repository} on ${readiness.worker}` : ""}</p>
          <FailedChecks report={readiness} />
        </div>
      )}
    </div>
  );
}

function Health({ data }: { data: FleetState }) {
  const overrides = data.machines
    .map((m) => ({ name: m.name, values: healthOverrides(m.health_override) }))
    .filter((m) => Object.keys(m.values).length);
  return (
    <div className="flex flex-col gap-3">
      <ul>
        {Object.entries(data.health_settings).map(([key, s]) => (
          <li key={key} className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5 border-t border-line py-2.5">
            <span className="min-w-[9rem] text-[13px] font-semibold">{HEALTH[key]?.label ?? key}</span>
            <span className="tabular font-mono text-[13px]">{s.value}{HEALTH[key]?.unit ?? ""}</span>
            <StatusPill tone="neutral">{SOURCE[s.source] ?? s.source}</StatusPill>
            <span className="w-full text-xs text-slate">{HEALTH[key]?.help} <code className="font-mono">{key}</code></span>
          </li>
        ))}
      </ul>
      {overrides.length ? (
        <div className="flex flex-col gap-1">
          <h3 className="text-[13px] font-semibold">Worker overrides</h3>
          <ul className="text-[13px]">
            {overrides.map((m) => (
              <li key={m.name} className="border-t border-line py-2">
                <span className="font-medium">{m.name}</span>{" "}
                <span className="font-mono text-xs text-slate">{Object.entries(m.values).map(([k, v]) => `${k}=${v}`).join(" · ")}</span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      <p className="text-xs leading-5 text-slate">
        A worker override wins over a saved setting, which wins over <code className="font-mono">[health]</code> in config.toml, then the default.
        The dashboard has no write action for these; change them on the controller with{" "}
        <code className="font-mono text-ink">cipool settings set KEY VALUE [--machine NAME]</code> or{" "}
        <code className="font-mono text-ink">cipool settings unset KEY</code>.
      </p>
    </div>
  );
}

function Section({ id, title, children }: { id: string; title: string; children: React.ReactNode }) {
  return (
    <section aria-labelledby={id} className="flex flex-col gap-3 border-t border-line pt-5">
      <h2 id={id} className="text-lg font-semibold tracking-[-0.015em]">{title}</h2>
      {children}
    </section>
  );
}

export default function SettingsPage() {
  const { data, error, loading, refresh } = usePoll(api.state);
  const action = useAction(data?.live ?? false, refresh);
  const approval = useAction(data?.live ?? false, refresh); // its checks can take minutes, and dry run must stay available

  return (
    <div className={`${PAGE} max-w-[880px]`}>
      <PageHeader title="Settings" description="Controller mode, worker health thresholds, placement and routing defaults." />
      {error ? <Banner tone="error">Could not load settings: {error}</Banner> : null}
      {loading && !data ? <p className="text-sm text-slate">Loading settings…</p> : null}
      <FeedbackLine feedback={action.feedback} />
      <FeedbackLine feedback={approval.feedback} />
      <Section id="layout" title="Overview layout"><LayoutControl /></Section>

      <Section id="workstation" title="Workstation connection">
        <p className="text-[13px] leading-5">
          In a CIPool checkout on your workstation, run <code className="font-mono">python -m pip install .</code>.
          On Windows use <code className="font-mono">py</code> in place of <code className="font-mono">python</code>.
          Check the connection with one of these commands.
        </p>
        <pre tabIndex={0} aria-label="Workstation commands" role="region" className="overflow-x-auto rounded-lg bg-surface p-3 text-xs leading-5"><code>{`cipool remote --ssh ci-host --systemd -- status
cipool remote --kube-context production -- status
cipool remote --k3s k3s-host -- status`}</code></pre>
        <p className="text-xs leading-5 text-slate">
          SSH uses your OpenSSH config and known_hosts. The systemd example uses noninteractive sudo to run as
          the service account with the shipped paths. Omit --systemd for a custom SSH login environment.
          For Compose, use the{" "}
          <a className="underline underline-offset-2" href="https://github.com/easemyhosting-com/cipool-public/blob/main/docs/ONBOARDING.md#1-deploy-the-controller">container helper</a>{" "}
          on the host to run the CLI inside the controller container.
          Kubernetes uses your local kubectl credentials. The K3s form runs
          <code className="font-mono"> sudo -n k3s kubectl exec </code> over SSH. Commands run with the controller&apos;s installed CLI and state.
          See <Link href="/get-started/" className="underline underline-offset-2">Get started</Link> for deployment steps.
        </p>
      </Section>
      {data ? (
        <>
          <section aria-labelledby="mode" className="flex flex-col gap-3">
            <div className="flex flex-wrap items-center gap-2.5">
              <h2 id="mode" className="text-lg font-semibold tracking-[-0.015em]">Controller mode</h2>
              <StatusPill tone={data.live ? "ok" : "dry"}>{data.live ? "Live" : "Dry run"}</StatusPill>
            </div>
            <Mode data={data} action={action} approval={approval} />
          </section>

          <Section id="health" title="Worker health"><Health data={data} /></Section>

          <Section id="placement" title="Placement and routing">
            <PoolWithoutWorker data={data} action={action} />
            <dl className="grid grid-cols-1 gap-x-6 gap-y-3 sm:grid-cols-2">
              <Fact term="Resource-aware placement">
                {data.placement_enabled ? "On: runners need CPU and RAM headroom on the worker" : "Off: slots alone limit runners"}
              </Fact>
              <Fact term="Pool labels"><span className="font-mono">{data.fleet_labels.join(", ") || "–"}</span></Fact>
              <Fact term="Main account">{data.main_account || "Not set"}</Fact>
              <Fact term="Usage ledger">{data.usage_ledger_enabled ? "On: estimates available" : "Off"}</Fact>
              <Fact term="Readings count as fresh for"><span className="font-mono">{data.freshness_s}s</span></Fact>
            </dl>
            <p className="text-xs leading-5 text-slate">
              These come from <code className="font-mono">config.toml</code> (<code className="font-mono">[placement]</code>,{" "}
              <code className="font-mono">fleet_labels</code>, <code className="font-mono">main_account</code>,{" "}
              <code className="font-mono">[usage]</code>) and change after a controller restart. Per-account allowance and reserve are on{" "}
              <Link href="/accounts/" className="font-medium text-ink underline underline-offset-2">Accounts</Link>; worker slots and class on{" "}
              <Link href="/workers/" className="font-medium text-ink underline underline-offset-2">Workers</Link>.
            </p>
          </Section>
        </>
      ) : null}
    </div>
  );
}
