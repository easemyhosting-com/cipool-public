"use client";
import { Plus, RefreshCw } from "lucide-react";
import { useCallback, useState } from "react";
import { WorkerSetup } from "@/components/WorkerSetup";
import { OutboundConnect } from "@/components/OutboundConnect";
import { OutboundRequests } from "@/components/OutboundRequests";
import { Button } from "@/components/Button";
import { Fact, FeedbackLine, INPUT, isValidNumber, ModeNote, NumberField, PAGE, useAction } from "@/components/Operations";
import { Banner, PageHeader } from "@/components/PageHeader";
import { StatusPill } from "@/components/StatusPill";
import { api, type MachineChanges } from "@/lib/api";
import { allowList, dockerModeLabel, fitShortfall, healthNotes, machineState, platformLabel, TAG_GUIDE, workerBackend } from "@/lib/operations";
import { isOutboundWorker, outboundRepos, outboundState, sessionLabel } from "@/lib/outbound";
import { age, headroom } from "@/lib/overview";
import { plural, workerConnection } from "@/lib/status";
import type { FleetState, LiveUsage, Machine } from "@/lib/types";
import { usePoll } from "@/lib/usePoll";

type Action = ReturnType<typeof useAction>;

const ACCEPTS_PAIR = /^(standard|small):([1-9]|[12][0-9]|3[0-2])$/;
/** The controller's rule (cipool.sizes.parse_accepts): nothing, or SIZE:N pairs in any order, each size once. */
function acceptsIsValid(text: string) {
  const pairs = text.replace(/\s/g, "").toLowerCase().split(",").map((pair) => ACCEPTS_PAIR.exec(pair)?.[1]);
  return text.trim() === "" || (pairs.every(Boolean) && new Set(pairs).size === pairs.length);
}
const CLASS_LABEL = { always_on: "Always on", opportunistic: "Opportunistic · used last" } as const;

function TagList({ tags }: { tags: string[] }) {
  return <>{tags.map((t, i) => <span key={t}>{i ? " or " : ""}<code className="font-mono text-xs">{t}</code></span>)}</>;
}

const gib = (mib: number) => `${(mib / 1024).toFixed(1)} GiB`;

/** One runner's live use, or "use not measured" when the last reading has no figure or is out of date. */
function runnerUse(live: LiveUsage | null, name: string): string {
  if (!live) return "";
  const use = live.stale ? undefined : live.runners[name];
  if (!use || (use.memory_mib === null && use.cpu === null)) return " · use not measured";
  const parts = [use.memory_mib === null ? "memory not measured" : `${use.memory_mib.toLocaleString("en")} MiB`];
  if (use.cpu !== null) parts.push(`${use.cpu.toFixed(2)} CPU`);
  return ` · ${parts.join(", ")}`;
}

/** The node figures of a Kubernetes worker, when its configuration reads them. */
function LiveNodes({ live }: { live: LiveUsage | null }) {
  if (!live) return null;
  return (
    <>
      {live.stale || live.errors.length ? (
        <p className="text-[13px] text-warn">
          {live.stale ? "Live use is out of date. " : ""}{live.errors.length ? `Not measured: ${live.errors.join("; ")}.` : ""}
        </p>
      ) : null}
      {!live.stale && live.node ? live.node.map((n) => (
        <p key={n.name} className="tabular text-[13px] text-slate">
          <span className="font-semibold">Node {n.name}:</span>{" "}
          {n.cpu_used === null ? "CPU not measured" : `${n.cpu_used} of ${n.cpu_total ?? "an unknown number of"} CPU`} ·{" "}
          {n.memory_used_mib === null ? "memory not measured"
            : `${gib(n.memory_used_mib)} memory of ${n.memory_total_mib === null ? "an unknown total" : gib(n.memory_total_mib)}`}
          {" "}({live.source.node})
        </p>
      )) : null}
    </>
  );
}

/** Runners still on a worker and any stuck ones: shown read-only so an operator can follow a drain. */
function Runners({ m }: { m: Machine }) {
  return (
    <>
      {m.runners.length ? (
        <ul aria-label={`Runners on ${m.name}`} className="flex flex-col gap-1 text-[13px]">
          {m.runners.map((r) => (
            <li key={r.name} className="font-mono text-xs">
              {r.name} · {r.repo || "untracked"}{r.size === "small" ? " · small" : ""} · {r.state}
              {r.state === "busy" ? runnerUse(m.live_usage, r.name) : ""}
              {r.stop_reason ? ` · being removed: ${r.stop_reason}` : ""}
            </li>
          ))}
        </ul>
      ) : null}
      <LiveNodes live={m.live_usage} />
      {m.runners.filter((r) => r.wait_reason).map((r) => (
        <p key={r.name} className="rounded-lg bg-warn-wash px-3 py-2 text-[13px] text-warn">
          <span className="font-semibold">Runner {r.name} is waiting:</span> {r.wait_reason}.
        </p>
      ))}
      {m.stuck_runners.map((r) => (
        <p key={r.name} className="rounded-lg bg-warn-wash px-3 py-2 text-[13px] text-warn">
          <span className="font-semibold">Stuck runner {r.name}:</span> {r.reason}. Unblock it from the controller with{" "}
          <code className="font-mono">cipool unblock {r.name}</code>.
        </p>
      ))}
    </>
  );
}

/** Scroll to and focus a worker row named in the URL fragment, even when the inventory poll renders it later. */
function useLinkedFocus(id: string) {
  return useCallback((row: HTMLLIElement | null) => {
    if (row && window.location.hash === `#${encodeURIComponent(id)}`) {
      row.scrollIntoView({ block: "start" });
      row.focus({ preventScroll: true });
    }
  }, [id]);
}

/** A discovered tailnet device without a worker tag: listed for visibility, never configurable. */
function UntaggedRow({ m, tags }: { m: Machine; tags: string[] }) {
  const id = `worker-${m.name}`;
  const focusLinkedWorker = useLinkedFocus(id);
  return (
    <li id={id} ref={focusLinkedWorker} tabIndex={-1} className="flex scroll-mt-5 flex-col gap-1.5 border-t border-line py-3">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <h2 className="text-[15px] font-semibold text-slate">{m.name}</h2>
        <StatusPill tone="neutral">Not a worker</StatusPill>
        <span className="text-xs text-slate">{platformLabel(m)} · {m.online ? "Online" : "Offline"}</span>
      </div>
      <p className="text-[13px] text-slate">
        Tailscale lists this device without <TagList tags={tags} />. To use it as a worker, add the tag in Tailscale,
        then select <span className="font-medium">Refresh inventory</span>.{" "}
        <a className="font-medium underline underline-offset-2" href={TAG_GUIDE} target="_blank" rel="noreferrer">How to tag a worker</a>
      </p>
      {m.enabled ? (
        <p className="text-[13px] text-warn">
          <span className="font-semibold">Attention:</span> enabled before worker tags were required. No new runners start on it, though a runner already waiting can still take one job; drain it with{" "}
          <code className="font-mono">cipool machine {m.name} --disable</code> or tag it.
        </p>
      ) : null}
      <Runners m={m} />
    </li>
  );
}

const RESERVE = { cpu: /^(\d+(\.\d+)?)%?$/, memory: /^(\d+%?|\d+(\.\d+)?%)$/ };

function reserveValid(value: string, unit: "cpu" | "memory"): boolean {
  const v = value.replace(/\s/g, "");
  if (!v) return true;
  if (!RESERVE[unit].test(v)) return false;
  const n = Number.parseFloat(v);
  return v.endsWith("%") ? n <= 90 : unit === "cpu" ? n <= 64 : n <= 1048576;
}

/** The one setting that applies to an outbound worker: which repositories it may run. */
function OutboundSettings({ m, action }: { m: Machine; action: Action }) {
  const [allowed, setAllowed] = useState(m.allowed);
  const next = allowed.trim();
  return (
    <form className="flex flex-col gap-3 border-t border-line pt-3"
      onSubmit={(e) => {
        e.preventDefault();
        if (next && next !== m.allowed) void action.run(`settings:${m.name}`, `Saved settings for ${m.name}.`, () => api.setMachine(m.name, { allowed: next }));
      }}>
      <label className="flex min-w-0 flex-col gap-1">
        <span className="text-xs font-medium">Only run</span>
        <input value={allowed} onChange={(e) => setAllowed(e.target.value)} maxLength={4000} spellCheck={false} autoComplete="off"
          aria-invalid={!next} className={INPUT} />
        <span className={`text-[11px] ${next ? "text-slate" : "text-warn"}`}>Repositories as owner/repo, comma separated. At least one.</span>
      </label>
      <div>
        <Button type="submit" variant="primary" size="sm" disabled={!next || next === m.allowed || action.pending !== null}>
          {action.pending === `settings:${m.name}` ? "Saving…" : "Save settings"}
        </Button>
      </div>
    </form>
  );
}

function Settings({ m, action, placement }: { m: Machine; action: Action; placement: FleetState["placement"] }) {
  const [slots, setSlots] = useState(String(m.slots));
  const [cls, setCls] = useState(m.class);
  const [allowed, setAllowed] = useState(m.allowed);
  const [login, setLogin] = useState(m.ssh_user);
  const [reserveCpus, setReserveCpus] = useState(m.reserve_cpus);
  const [reserveMemory, setReserveMemory] = useState(m.reserve_memory);
  const [accepts, setAccepts] = useState(m.accepts);
  const changes: MachineChanges = {};
  if (slots !== String(m.slots)) changes.slots = Number(slots);
  if (cls !== m.class) changes.class = cls;
  if (allowed.trim() !== m.allowed) changes.allowed = allowed.trim();
  if (m.kind !== "local" && login.trim() !== m.ssh_user) changes.ssh_user = login.trim();
  if (reserveCpus.trim() !== m.reserve_cpus) changes.reserve_cpus = reserveCpus.trim();
  if (reserveMemory.trim() !== m.reserve_memory) changes.reserve_memory = reserveMemory.trim();
  if (accepts.trim() !== m.accepts) changes.accepts = accepts.trim();
  const reservesValid = reserveValid(reserveCpus, "cpu") && reserveValid(reserveMemory, "memory");
  const acceptsValid = acceptsIsValid(accepts);
  const valid = isValidNumber(slots, 0, 32) && reservesValid && acceptsValid;
  const dirty = Object.keys(changes).length > 0;

  return (
    <form className="grid gap-3 border-t border-line pt-3 sm:grid-cols-[7rem_12rem_1fr]"
      onSubmit={(e) => {
        e.preventDefault();
        if (valid && dirty) void action.run(`settings:${m.name}`, `Saved settings for ${m.name}.`, () => api.setMachine(m.name, changes));
      }}>
      <NumberField label="Total slots" value={slots} min={0} max={32} onChange={setSlots}
        hint={m.runners.length ? `At least ${m.runners.length} (active runners)` : "Shared by every account"} />
      <label className="flex flex-col gap-1">
        <span className="text-xs font-medium">Class</span>
        <select value={cls} onChange={(e) => setCls(e.target.value as Machine["class"])} className={INPUT}>
          {(["always_on", "opportunistic"] as const).map((v) => <option key={v} value={v}>{CLASS_LABEL[v]}</option>)}
        </select>
      </label>
      <label className="flex min-w-0 flex-col gap-1">
        <span className="text-xs font-medium">Only run</span>
        <input value={allowed} onChange={(e) => setAllowed(e.target.value)} placeholder="all accounts and repositories"
          maxLength={4000} spellCheck={false} autoComplete="off" className={INPUT} />
        <span className="text-[11px] text-slate">Accounts or owner/repo, comma separated. Empty runs all.</span>
      </label>
      <label className="flex flex-col gap-1">
        <span className="text-xs font-medium">Keep CPU free</span>
        <input value={reserveCpus} onChange={(e) => setReserveCpus(e.target.value)} maxLength={8} spellCheck={false} autoComplete="off"
          placeholder={placement ? `${placement.reserve_cpus} (default)` : "default"} aria-invalid={!reserveValid(reserveCpus, "cpu")} className={INPUT} />
        <span className="text-[11px] text-slate">CPUs (0.5) or % of this machine (25%). Empty uses the default.</span>
      </label>
      <label className="flex flex-col gap-1">
        <span className="text-xs font-medium">Keep memory free</span>
        <input value={reserveMemory} onChange={(e) => setReserveMemory(e.target.value)} maxLength={8} spellCheck={false} autoComplete="off"
          placeholder={placement ? `${placement.reserve_memory_mib} MiB (default)` : "default"} aria-invalid={!reserveValid(reserveMemory, "memory")} className={INPUT} />
        <span className="text-[11px] text-slate">MiB (2048) or % of this machine (20%). Empty uses the default.</span>
      </label>
      <p className="text-[11px] text-slate sm:col-span-1 sm:self-center">
        {placement
          ? `Each runner needs ${placement.cpus_per_runner} CPU and ${placement.memory_mib_per_runner} MiB on top of what you keep free.`
          : "Applies when placement is enabled in config.toml."}
      </p>
      {!reservesValid ? <p role="alert" className="text-[13px] text-warn sm:col-span-3">Use a number or a percentage up to 90%.</p> : null}
      {m.kind !== "outbound" ? (
        <label className="flex flex-col gap-1 sm:col-span-2">
          <span className="text-xs font-medium">Job sizes at once</span>
          <input value={accepts} onChange={(e) => setAccepts(e.target.value)} maxLength={40} spellCheck={false} autoComplete="off"
            placeholder="any size, up to the slots" aria-invalid={!acceptsValid} className={INPUT} />
          <span className="text-[11px] text-slate">
            For example standard:1,small:1 (one heavy and one small) or small:2 (small jobs only). Empty takes any size.
          </span>
        </label>
      ) : null}
      {!acceptsValid ? <p role="alert" className="text-[13px] text-warn sm:col-span-3">Use SIZE:N pairs such as standard:1,small:1.</p> : null}
      {m.kind !== "local" ? (
        <label className="flex flex-col gap-1 sm:col-span-2">
          <span className="text-xs font-medium">Worker login</span>
          <input value={login} onChange={(e) => setLogin(e.target.value)} maxLength={64} spellCheck={false} autoComplete="off" className={INPUT} />
        </label>
      ) : null}
      <div className="flex items-end gap-2 sm:col-span-3">
        <Button type="submit" variant="primary" size="sm" disabled={!valid || !dirty || action.pending !== null}>
          {action.pending === `settings:${m.name}` ? "Saving…" : "Save settings"}
        </Button>
      </div>
    </form>
  );
}

function WorkerRow({ m, state, action }: { m: Machine; state: FleetState; action: Action }) {
  const id = `worker-${m.name}`;
  const focusLinkedWorker = useLinkedFocus(id);
  // An outbound worker has no SSH login, container engine, probe or CPU reading: its session is its connection.
  const outbound = isOutboundWorker(m);
  // After a revoke the worker is known only by name: it can be removed, not revoked again.
  const known = Object.hasOwn(state.outbound.workers, m.name);
  // Heard from recently, not only within its session: a worker that went quiet is offline although its session runs on.
  const connected = m.connection === "ready";
  const session = known && connected ? state.outbound.workers[m.name] ?? 0 : 0;
  const status = outbound ? outboundState(m, session > 0) : machineState(m, state, state.placement_enabled);
  const notes = healthNotes(m, state.now);
  const shortfall = m.enabled && !outbound ? fitShortfall(m) : null;
  const allowedTo = allowList(m.allowed);
  const busy = action.pending !== null;
  const check = m.connection ? workerConnection(m.connection, m.kind, m.container_runtime) : null;

  const [removing, setRemoving] = useState(false);
  const [revoking, setRevoking] = useState(false);
  const discovered = m.node_id !== "" && (m.kind === "ssh" || m.kind === "local");
  // A worker the configuration names would be registered again. An untouched device would only return from discovery.
  const configured = m.in_inventory && (m.kind === "static-ssh" || m.kind === "kubernetes");
  const untouched = discovered && !m.ever_enabled && m.slots === 0;
  const removable = !m.enabled && !m.runners.length && !configured && !untouched;

  const admission = m.enabled
    ? { label: "Drain", text: `Draining ${m.name}: new runner launches paused. Running jobs finish.` }
    : outbound
      ? !known || m.slots === 0 ? null // without a slot, "Enable with 1 slot" below is the useful action
        : m.ever_enabled ? { label: "Resume", text: `${m.name} resumed.` }
        : { label: "Enable worker", text: `${m.name} enabled.` }
      : m.slots > 0 && m.in_inventory
        ? m.ever_enabled
          ? { label: "Resume", text: `${m.name} resumed.` }
          : check?.ok ? { label: "Enable worker", text: `${m.name} enabled.` } : null
        : null;

  async function revoke() {
    if (await action.run(`revoke:${m.name}`, `${m.name} disconnected. It must connect again with a new link.`,
      () => api.outboundRevoke(m.name))) setRevoking(false);
  }

  return (
    <li id={id} ref={focusLinkedWorker} tabIndex={-1} className="flex scroll-mt-5 flex-col gap-3 border-t border-line py-4">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <h2 className="text-[15px] font-semibold">{m.name}</h2>
        <StatusPill tone={status.tone}>{status.label}</StatusPill>
        <span className="text-xs text-slate">{workerBackend(m)}</span>
        <span className="tabular ml-auto font-mono text-[13px]" aria-label={`${m.busy} busy, ${m.waiting} starting, ${m.slots} slots`}>
          {m.busy} busy{m.waiting ? ` · ${m.waiting} starting` : ""} / {plural(m.slots, "slot")}
        </span>
      </div>

      <dl className="grid grid-cols-2 gap-x-6 gap-y-2.5 sm:grid-cols-4">
        <Fact term="Class">{CLASS_LABEL[m.class]}</Fact>
        <Fact term="Platform">{m.kind === "kubernetes" ? platformLabel({ os: "linux", arch: m.arch }) : platformLabel(m)}</Fact>
        {outbound ? null : m.kind === "kubernetes" ? (
          <Fact term="Runs as">One pod per job</Fact>
        ) : (
          <Fact term="Runtime">{dockerModeLabel(m.docker_mode, m.container_runtime)}</Fact>
        )}
        {outbound ? null : <Fact term="Headroom">{headroom(m, state.now, state.freshness_s)}</Fact>}
        <Fact term="Runs">{allowedTo.length ? `Only ${allowedTo.join(", ")}` : "All accounts and repositories"}</Fact>
        <Fact term="Heartbeat">
          {m.heartbeat ? `${m.heartbeat.ok ? "OK" : "Failed"} · ${age(state.now - m.heartbeat.ts)} ago` : "None recorded"}
        </Fact>
        <Fact term="Connection">
          {outbound ? (
            <span className={session > 0 ? "text-ok" : "text-slate"}>{sessionLabel(session)}</span>
          ) : check ? (
            <span className={check.ok ? "text-ok" : "text-warn"}>{check.ok ? "Passed. " : "Failed. "}{check.message}</span>
          ) : "Not checked since the controller started"}
        </Fact>
        {m.ssh_user && !outbound ? <Fact term="Login"><span className="font-mono">{m.ssh_user}</span></Fact> : null}
      </dl>

      {shortfall ? (
        <p className="rounded-lg bg-warn-wash px-3 py-2 text-[13px] text-warn">
          <span className="font-semibold">{shortfall}</span> Jobs wait for other workers. Free resources on the host, or lower what this
          worker keeps free under <span className="font-medium">Worker settings</span>.
        </p>
      ) : null}
      {notes.length ? (
        <ul className="flex flex-col gap-1 text-[13px] text-warn">
          {notes.map((n) => <li key={n}><span className="font-semibold">Attention:</span> {n}</li>)}
        </ul>
      ) : null}
      <Runners m={m} />
      {!m.in_inventory ? (
        <p className="text-[13px] text-slate">Saved from an earlier deployment. Restore its private inventory entry to reconnect it.</p>
      ) : null}
      {!m.enabled && m.runners.length ? (
        <p className="text-[13px] text-slate">New runner launches are paused. Wait for the listed runners to exit before shutting down.</p>
      ) : null}

      <div className="flex flex-wrap items-center gap-2">
        {admission ? (
          <Button size="sm" disabled={busy}
            onClick={() => void action.run(`admit:${m.name}`, admission.text, () => api.setMachine(m.name, { enabled: !m.enabled }))}>
            {admission.label}
          </Button>
        ) : m.connection === "ready" && (!outbound || known) ? (
          <Button size="sm" variant="primary" disabled={busy}
            onClick={() => void action.run(`admit:${m.name}`, `${m.name} enabled with 1 slot.`, () => api.setMachine(m.name, { enabled: true, slots: 1 }))}>
            Enable with 1 slot
          </Button>
        ) : null}
        {m.in_inventory && !outbound ? (
          <Button size="sm" disabled={busy} aria-label={`Check connection to ${m.name}`}
            onClick={() => void action.run(`check:${m.name}`, (r) => `${m.name}: ${workerConnection(r.connection, m.kind, r.container_runtime || m.container_runtime).message}`,
              () => api.checkMachine(m.name), false)}>
            {action.pending === `check:${m.name}` ? "Checking…" : "Check connection"}
          </Button>
        ) : null}
        {!m.enabled && !admission && m.connection !== "ready" && m.in_inventory && !outbound ? (
          <span className="text-xs text-slate">Check the connection, then enable it.</span>
        ) : null}
        {removable && !removing ? (
          <Button size="sm" disabled={busy} aria-label={`Remove ${m.name}`} onClick={() => setRemoving(true)}>Remove</Button>
        ) : null}
        {outbound && known && !revoking ? (
          <Button size="sm" disabled={busy} aria-label={`Revoke connection to ${m.name}`} onClick={() => setRevoking(true)}>Revoke connection</Button>
        ) : null}
      </div>
      {outbound && known && revoking ? (
        <div role="group" aria-label={`Confirm revoking ${m.name}`} className="flex flex-wrap items-center gap-2 rounded-lg bg-warn-wash px-3 py-2 text-[13px] text-warn">
          <p className="basis-full">
            This ends {m.name}&apos;s current job and disconnects it. To use it again, remove it here, delete its key on that computer, and connect it with a new link.
          </p>
          <Button size="sm" disabled={busy} onClick={() => void revoke()}>Revoke connection</Button>
          <Button size="sm" autoFocus disabled={busy} onClick={() => setRevoking(false)}>Keep</Button>
        </div>
      ) : null}
      {removable && removing ? (
        <div role="group" aria-label={`Confirm removing ${m.name}`} className="flex flex-wrap items-center gap-2 rounded-lg bg-warn-wash px-3 py-2 text-[13px] text-warn">
          <p className="basis-full">
            This deletes the worker&apos;s settings and heartbeats from CIPool. Nothing changes on the machine, and finished jobs stay in the history.
            {discovered ? " While Tailscale lists this device, it returns as a new, disabled worker." : ""}
          </p>
          <Button size="sm" disabled={busy}
            onClick={() => void action.run(`remove:${m.name}`, `${m.name} removed.`, () => api.removeMachine(m.name))}>
            Remove worker
          </Button>
          <Button size="sm" autoFocus disabled={busy} onClick={() => setRemoving(false)}>Keep</Button>
        </div>
      ) : null}

      {m.kind === "kubernetes" ? (
        <p className="text-[13px] text-slate">
          Slots, class and architecture come from <code className="font-mono text-xs">[kubernetes_workers.{m.name}]</code> in
          config.toml. Headroom is not measured: the cluster places each pod within the requests and limits set there.
        </p>
      ) : outbound ? (
        <details className="group">
          <summary className="w-fit cursor-pointer rounded-md text-[13px] font-medium">Worker settings</summary>
          <OutboundSettings key={m.allowed} m={m} action={action} />
        </details>
      ) : m.in_inventory ? (
        <details className="group">
          <summary className="w-fit cursor-pointer rounded-md text-[13px] font-medium">Worker settings</summary>
          <Settings key={`${m.slots}|${m.class}|${m.allowed}|${m.ssh_user}|${m.reserve_cpus}|${m.reserve_memory}|${m.accepts}`} m={m} action={action} placement={state.placement} />
        </details>
      ) : null}
    </li>
  );
}

export default function WorkersPage() {
  const { data, error, loading, refresh } = usePoll(api.state);
  const action = useAction(data?.live ?? false, refresh);
  const [adding, setAdding] = useState(false);
  const [connectingTailscale, setConnectingTailscale] = useState(false);
  const [tailscaleResult, setTailscaleResult] = useState<Awaited<ReturnType<typeof api.connectTailscale>> | null>(null);
  const [tailscaleError, setTailscaleError] = useState<string | null>(null);
  const [registeredOnly, setRegisteredOnly] = useState(true);
  // From the link's ?connect=ID, read after mount on the client: the page is prerendered without a URL.
  const [connectId] = useState<string | null>(() =>
    typeof window === "undefined" ? null : new URLSearchParams(window.location.search).get("connect"));
  const workerTags = data?.worker_tags ?? [];
  const tailnetPeers = data?.machines.filter((m) => m.node_id !== "" && m.tagged) ?? [];
  const onlineTailnetPeers = tailnetPeers.filter((m) => m.online).length;
  // An untagged device stays listed while it still has runners, so an operator can follow its drain, and when a link
  // (#worker-NAME) points at it.
  const linked = typeof window === "undefined" ? "" : window.location.hash;
  const pinned = (m: Machine) => m.runners.length > 0 || linked === `#${encodeURIComponent(`worker-${m.name}`)}`;
  const untagged = data?.machines.filter((m) => !m.tagged && !pinned(m)) ?? [];
  const shown = data ? data.machines.filter((m) => m.tagged || !registeredOnly || pinned(m)) : [];

  async function connectTailscale() {
    setConnectingTailscale(true);
    setTailscaleResult(null);
    setTailscaleError(null);
    try {
      const result = await api.connectTailscale();
      setTailscaleResult(result);
      await refresh();
    } catch (e) {
      setTailscaleError(e instanceof Error ? e.message : "Could not start Tailscale login.");
    } finally {
      setConnectingTailscale(false);
    }
  }

  return (
    <div className={PAGE}>
      <PageHeader
        title="Workers"
        description="Drain pauses new launches while running jobs finish. Resume returns an approved worker to the pool after its next successful probe. New workers need readiness approval."
        actions={
          <>
            <Button disabled={action.pending !== null}
              onClick={() => void action.run("discover", "Inventory refresh started. New peers appear shortly.", api.discover)}>
              <RefreshCw className="size-[15px]" aria-hidden="true" /> Refresh inventory
            </Button>
            <Button variant="primary" aria-expanded={adding} aria-controls="add-worker" onClick={() => setAdding((v) => !v)}>
              <Plus className="size-[15px]" aria-hidden="true" /> {adding ? "Close" : "Add worker"}
            </Button>
          </>
        }
      />
      {data ? <ModeNote live={data.live} blocker={data.live_blocker} /> : null}
      {data ? <OutboundRequests requests={data.outbound.requests} connectId={connectId} action={action} /> : null}
      {data ? (
        <section aria-labelledby="tailscale-title" className="flex flex-col gap-2.5 rounded-[10px] bg-fog px-4 py-3.5">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 id="tailscale-title" className="text-sm font-semibold">Tailscale</h2>
            <StatusPill tone={data.tailscale.state === "connected" ? "ok" : data.tailscale.state === "logged_out" ? "warn" : "neutral"}>
              {data.tailscale.state === "connected" ? "Connected" : data.tailscale.state === "logged_out" ? "Sign-in needed" : "Not connected"}
            </StatusPill>
            {data.tailscale.state === "connected" ? (
              <span className="text-[13px] text-slate">{onlineTailnetPeers} of {tailnetPeers.length} worker peers online</span>
            ) : null}
          </div>
          {data.tailscale.state === "connected" ? (
            <p className="text-[13px] leading-5 text-slate">
              {workerTags.length ? (
                <>Only tailnet devices tagged <TagList tags={workerTags} /> can become workers. Tag a machine in Tailscale, then refresh the inventory. </>
              ) : (
                <>Every Linux and macOS tailnet device is listed. Set <code className="font-mono text-xs">tailscale_worker_tags</code> in config.toml to list only tagged workers. </>
              )}
              Newly discovered workers stay disabled until you check the connection and assign slots.{" "}
              <a className="font-medium underline underline-offset-2" href={TAG_GUIDE} target="_blank" rel="noreferrer">Tagging guide</a>
            </p>
          ) : (
            <p className="text-[13px] leading-5 text-slate">
              {data.tailscale.state === "logged_out"
                ? "The controller can see Tailscale but is not signed in. Connect it to discover worker peers."
                : "Connect the controller host to Tailscale, or configure a Tailscale sidecar for Docker Compose or Kubernetes."}
            </p>
          )}
          {data.tailscale.state !== "connected" ? (
            <div className="flex flex-wrap items-center gap-3">
              <Button variant="primary" size="sm" disabled={connectingTailscale} onClick={() => void connectTailscale()}>
                {connectingTailscale ? "Starting…" : "Connect Tailscale"}
              </Button>
              <span className="text-[13px] text-slate">CLI: <code className="font-mono">cipool tailscale connect</code></span>
            </div>
          ) : null}
          {tailscaleError ? <p role="alert" className="text-[13px] text-warn">{tailscaleError}</p> : null}
          {tailscaleResult && data.tailscale.state !== "connected" ? (
            <div role="status" className="flex flex-col gap-1 text-[13px]">
              <p>{tailscaleResult.detail}</p>
              {tailscaleResult.login_url ? (
                <a className="w-fit font-medium text-green underline underline-offset-2" href={tailscaleResult.login_url} target="_blank" rel="noreferrer">
                  Continue Tailscale sign-in
                </a>
              ) : null}
              {tailscaleResult.state === "sidecar" ? (
                <p className="text-slate">
                  Create a pre-approved, one-time auth key in Tailscale, add it to the deployment&apos;s private secret, then restart the sidecar.{" "}
                  <a className="font-medium text-green underline underline-offset-2" href="https://tailscale.com/kb/1085/auth-keys/" target="_blank" rel="noreferrer">
                    Auth key guide
                  </a>
                </p>
              ) : null}
              {tailscaleResult.state === "not_installed" ? (
                <a className="w-fit font-medium text-green underline underline-offset-2" href="https://tailscale.com/download" target="_blank" rel="noreferrer">
                  Install Tailscale
                </a>
              ) : null}
            </div>
          ) : null}
        </section>
      ) : null}
      {error ? <Banner tone="error">Could not load workers: {error}</Banner> : null}
      {loading && !data ? <p className="text-sm text-slate">Loading workers…</p> : null}
      <FeedbackLine feedback={action.feedback} />
      {adding ? (
        <section id="add-worker" aria-label="New worker" className="max-w-[720px] rounded-xl border border-line p-4">
          <WorkerSetup onDone={() => { setAdding(false); void refresh(); }} />
          {data ? (
            <div className="mt-5 border-t border-line pt-4">
              <OutboundConnect enabled={data.outbound.enabled} repos={outboundRepos(data.repos)} />
            </div>
          ) : null}
        </section>
      ) : null}
      {data && workerTags.length && untagged.length ? (
        <label className="flex w-fit items-center gap-2 text-[13px]">
          <input type="checkbox" checked={registeredOnly} onChange={(e) => setRegisteredOnly(e.target.checked)} />
          Registered workers only
          <span className="text-slate">
            ({untagged.length} other tailnet {untagged.length === 1 ? "device" : "devices"} {registeredOnly ? "hidden" : "shown"})
          </span>
        </label>
      ) : null}
      {data ? (
        shown.length ? (
          <ul aria-label="Workers">
            {shown.map((m) => m.tagged
              ? <WorkerRow key={m.name} m={m} state={data} action={action} />
              : <UntaggedRow key={m.name} m={m} tags={workerTags} />)}
          </ul>
        ) : (
          <p className="border-t border-line py-4 text-[13px] text-slate">
            No workers yet. Add one over SSH, or connect the controller to Tailscale and refresh the inventory.
          </p>
        )
      ) : null}
      <p className="text-xs text-slate">Kubernetes workers here are CIPool&apos;s pod backend. Manage Kubernetes ARC runner capacity in its own deployment.</p>
    </div>
  );
}
