"use client";
import { Check, Loader2, X } from "lucide-react";
import { useState } from "react";
import { api } from "@/lib/api";
import { WORKER_NAME, workerConnection, workerNameFromHost } from "@/lib/status";
import type { ConnectionResult } from "@/lib/types";
import { Button } from "./Button";
import { WorkerBootstrap } from "./WorkerBootstrap";

type Phase = "idle" | "registering" | "checking" | "checked" | "enabling" | "enabled";

const CHECK_ROWS: { id: string; label: string; failsOn: ConnectionResult[] }[] = [
  { id: "reach", label: "Reachable on port 22", failsOn: ["unreachable"] },
  { id: "ssh", label: "SSH login", failsOn: ["worker_access"] },
  { id: "docker", label: "Container runtime access", failsOn: ["docker_access", "timed_out"] },
];

export function checkRowState(row: (typeof CHECK_ROWS)[number], result: ConnectionResult | null, index: number) {
  if (!result) return "todo" as const;
  if (result === "ready") return "ok" as const;
  const failedAt = CHECK_ROWS.findIndex((r) => r.failsOn.includes(result));
  if (index < failedAt) return "ok" as const;
  if (index === failedAt) return "fail" as const;
  return "todo" as const;
}

function Field({ label, children, className = "" }: { label: string; children: React.ReactNode; className?: string }) {
  return (
    <label className={`flex flex-col gap-1.5 ${className}`}>
      <span className="text-[13px] font-medium">{label}</span>
      {children}
    </label>
  );
}

const INPUT = "h-[38px] rounded-lg border border-field bg-surface px-3 font-mono text-[13px] outline-none focus:border-green";

export function AddWorkerForm({ onDone }: { onDone: () => void }) {
  const [host, setHost] = useState("");
  const [customName, setCustomName] = useState<string | null>(null);
  const [user, setUser] = useState("");
  const [workerClass, setWorkerClass] = useState<"always_on" | "opportunistic">("always_on");
  const [slots, setSlots] = useState(4);
  const [phase, setPhase] = useState<Phase>("idle");
  const [name, setName] = useState<string | null>(null);
  const [connection, setConnection] = useState<Awaited<ReturnType<typeof api.checkMachine>> | null>(null);
  const result = connection?.connection ?? null;
  const resultStatus = result ? workerConnection(result, "manual", connection?.container_runtime) : null;
  const [error, setError] = useState<string | null>(null);

  const derived = customName ?? workerNameFromHost(host);
  const canSubmit = host.trim() !== "" && user.trim() !== "" && WORKER_NAME.test(derived) && phase === "idle";

  async function check(workerName: string) {
    setPhase("checking");
    setConnection(null);
    try {
      setConnection(await api.checkMachine(workerName));
    } catch (e) {
      setError(e instanceof Error ? e.message : "The connection check failed.");
    } finally {
      setPhase("checked");
    }
  }

  async function register(event: React.FormEvent) {
    event.preventDefault();
    if (!canSubmit) return;
    setError(null);
    setPhase("registering");
    try {
      await api.addWorker({ name: derived, host: host.trim(), user: user.trim(), slots, class: workerClass });
      setName(derived);
      await check(derived);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not register the worker.");
      setPhase("idle");
    }
  }

  async function enable() {
    if (!name) return;
    setPhase("enabling");
    try {
      await api.enableMachine({ name, slots });
      setPhase("enabled");
      onDone();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not enable the worker.");
      setPhase("checked");
    }
  }

  const locked = name !== null;
  const fieldsDisabled = locked || phase === "registering";
  return (
    <form onSubmit={register} className="flex flex-col gap-3.5" aria-label="Add a worker">
      {result !== "ready" && phase !== "enabled" ? <WorkerBootstrap /> : null}
      <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_minmax(0,10rem)_minmax(0,9rem)]">
        <Field label="SSH address">
          <input className={INPUT} value={host} disabled={fieldsDisabled} placeholder="worker.example"
            onChange={(e) => setHost(e.target.value)} autoComplete="off" spellCheck={false} />
        </Field>
        <Field label="Name">
          <input className={INPUT} value={derived} disabled={fieldsDisabled} placeholder="worker-1"
            onChange={(e) => setCustomName(e.target.value)} autoComplete="off" spellCheck={false}
            aria-invalid={derived !== "" && !WORKER_NAME.test(derived)} />
        </Field>
        <Field label="Login">
          <input className={INPUT} value={user} disabled={fieldsDisabled} placeholder="cipool" onChange={(e) => setUser(e.target.value)}
            autoComplete="off" spellCheck={false} />
        </Field>
      </div>
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end">
        <fieldset className="flex min-w-0 flex-1 flex-col gap-1.5" disabled={fieldsDisabled}>
          <legend className="pb-1.5 text-[13px] font-medium">Class</legend>
          <div className="flex h-[38px] gap-[3px] rounded-lg bg-fog p-[3px]">
            {(["always_on", "opportunistic"] as const).map((value) => (
              <button key={value} type="button" aria-pressed={workerClass === value} onClick={() => setWorkerClass(value)}
                className={`flex-1 rounded-md text-[13px] ${workerClass === value ? "bg-surface font-semibold shadow-[0_1px_2px_rgba(20,20,19,0.08)]" : "font-medium text-slate"}`}>
                {value === "always_on" ? "Always on" : "Opportunistic · used last"}
              </button>
            ))}
          </div>
        </fieldset>
        <div className="flex w-36 flex-col gap-1.5">
          <span className="text-[13px] font-medium" id="slots-label">Slots</span>
          <div className="flex h-[38px] items-center rounded-lg border border-field bg-surface" role="group" aria-labelledby="slots-label">
            <button type="button" aria-label="Fewer slots" disabled={fieldsDisabled || slots <= 1} onClick={() => setSlots((s) => Math.max(1, s - 1))}
              className="w-9 text-base text-slate disabled:opacity-40">−</button>
            <output aria-live="polite" className="tabular flex-1 text-center font-mono text-sm font-medium">{slots}</output>
            <button type="button" aria-label="More slots" disabled={fieldsDisabled || slots >= 32} onClick={() => setSlots((s) => Math.min(32, s + 1))}
              className="w-9 text-base text-slate disabled:opacity-40">+</button>
          </div>
        </div>
      </div>

      {locked ? (
        <div className="rounded-[10px] border border-line bg-surface">
          <div className="flex h-[38px] items-center justify-between px-3">
            <span className="text-[13px] font-semibold">Connection check</span>
            <span className="text-xs text-slate">Read-only · nothing is installed</span>
          </div>
          <ul>
            {CHECK_ROWS.map((row, i) => {
              const state = phase === "checking" ? (i === 0 ? "running" : "todo") : checkRowState(row, result, i);
              return (
                <li key={row.id} className="flex h-9 items-center gap-2.5 border-t border-line px-3">
                  {state === "ok" ? <Check className="size-[18px] rounded-full bg-ok-wash p-[3px] text-ok" strokeWidth={3} aria-label="passed" />
                    : state === "fail" ? <X className="size-[18px] rounded-full bg-warn-wash p-[3px] text-warn" strokeWidth={3} aria-label="failed" />
                    : state === "running" ? <Loader2 className="size-[18px] animate-spin text-slate" aria-label="running" />
                    : <span className="size-[18px] rounded-full border-[1.5px] border-gray" aria-label="not run" />}
                  <span className="text-[13px] font-medium">{row.label}</span>
                </li>
              );
            })}
          </ul>
        </div>
      ) : null}

      {resultStatus ? (
        <p role="status" className={`text-[13px] ${resultStatus.ok ? "text-ok" : "text-warn"}`}>{resultStatus.message}</p>
      ) : null}
      {error ? <p role="alert" className="text-[13px] text-warn">{error}</p> : null}

      <div className="flex items-center gap-2.5">
        {!locked ? (
          <Button type="submit" variant="primary" disabled={!canSubmit}>
            {phase === "registering" ? "Registering…" : "Register and check"}
          </Button>
        ) : (
          <>
            <Button variant="primary" disabled={result !== "ready" || phase !== "checked"} onClick={enable}>
              {phase === "enabling" ? "Enabling…" : phase === "enabled" ? "Enabled" : "Enable worker"}
            </Button>
            <Button disabled={phase !== "checked"} onClick={() => name && check(name)}>Check again</Button>
            <span className="text-xs text-slate">Enable unlocks when every check passes.</span>
          </>
        )}
      </div>
    </form>
  );
}
