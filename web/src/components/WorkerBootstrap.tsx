"use client";
import { Copy } from "lucide-react";
import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import type { WorkerBootstrap as Bootstrap, WorkerSystem } from "@/lib/types";
import { Button } from "./Button";

const SYSTEMS: { value: WorkerSystem; label: string }[] = [
  { value: "linux", label: "Linux" },
  { value: "macos", label: "macOS" },
];

export function restrictionText(allowFrom: string) {
  return allowFrom ? `only from ${allowFrom.split(",").join(", ")}` : "from any address";
}

/** Step 1 of adding a worker: the script that creates its dedicated login. Read-only on the controller. */
export function WorkerBootstrap() {
  const [system, setSystem] = useState<WorkerSystem>("linux");
  const [data, setData] = useState<Bootstrap | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  // null: the controller's default restriction. Otherwise the networks the owner typed ("" = any address).
  const [source, setSource] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [attempt, setAttempt] = useState(0); // lets Update script retry the same value after an error

  useEffect(() => {
    let live = true;
    setData(null);
    setError(null);
    setNotice(null);
    api.workerBootstrap(system, source).then(
      (result) => {
        if (!live) return;
        setData(result);
        setDraft(result.allow_from);
      },
      (e) => live && setError(e instanceof Error ? e.message : "Could not load the setup script."),
    );
    return () => {
      live = false;
    };
  }, [system, source, attempt]);

  function applySource() {
    setSource(draft.trim());
    setAttempt((n) => n + 1);
  }

  async function copy() {
    if (!data?.script) return;
    try {
      await navigator.clipboard.writeText(data.script);
      setNotice("Script copied. Run it on the worker with sudo.");
    } catch {
      setNotice("Copy failed. Select the script and copy it manually.");
    }
  }

  return (
    <section aria-label="Prepare the worker" className="rounded-[10px] border border-line bg-surface">
      <div className="flex min-h-[38px] items-center justify-between gap-3 px-3 py-1.5">
        <span className="text-[13px] font-semibold">1 · Prepare the worker</span>
        <div className="flex h-[30px] gap-[3px] rounded-lg bg-fog p-[3px]" role="group" aria-label="Worker system">
          {SYSTEMS.map(({ value, label }) => (
            <button key={value} type="button" aria-pressed={system === value} onClick={() => setSystem(value)}
              className={`rounded-md px-3 text-xs ${system === value ? "bg-surface font-semibold shadow-[0_1px_2px_rgba(20,20,19,0.08)]" : "font-medium text-slate"}`}>
              {label}
            </button>
          ))}
        </div>
      </div>
      <div className="flex flex-col gap-2.5 border-t border-line p-3">
        {error ? <p role="alert" className="text-[13px] text-warn">{error}</p> : null}
        {!data && !error ? <p className="text-[13px] text-slate">Loading the setup script…</p> : null}
        {data && !data.has_key ? (
          <p role="alert" className="text-[13px] text-warn">
            This controller has no SSH key yet. Set <span className="font-mono">CIPOOL_SSH_IDENTITY</span> to its private key and restart.
          </p>
        ) : null}
        {data?.has_key && !data.script ? (
          <p role="alert" className="text-[13px] text-warn">The controller returned no setup script. Reload and try again.</p>
        ) : null}
        {/* The editor stays after a failed update (for example a mistyped network) so the owner can fix it. */}
        {data?.script || (error && source !== null) ? (
        <div className="flex flex-wrap items-end gap-2">
          <label className="flex min-w-60 flex-1 flex-col gap-1">
            <span className="text-xs font-medium">Key usable from</span>
            <input value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="any address"
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault(); // this sits inside the Add a worker form
                  applySource();
                }
              }}
              autoComplete="off" spellCheck={false}
              className="h-[30px] rounded-lg border border-field bg-surface px-2.5 font-mono text-xs outline-none focus:border-green" />
          </label>
          <Button size="sm" disabled={data !== null && draft.trim() === data.allow_from} onClick={applySource}>Update script</Button>
          <span className="basis-full text-xs text-slate">
            Comma-separated networks the controller connects from. Leave empty to allow any address.
          </span>
        </div>
        ) : null}
        {data?.script ? (
          <>
            <p className="text-[13px] text-slate">
              Run once on the worker with sudo. It creates the <span className="font-mono text-ink">{data.login}</span> login
              with Docker access{system === "macos" ? " and its own colima VM" : ""}, and adds this controller&apos;s key,
              usable {restrictionText(data.allow_from)}. Re-run it to rotate the key. It prints the worker&apos;s host key
              fingerprints: confirm one before adding the host to the controller&apos;s known_hosts.
            </p>
            <pre aria-label="Setup script" tabIndex={0}
              className="max-h-44 overflow-auto rounded-lg bg-fog p-3 font-mono text-[11.5px] leading-relaxed">{data.script}</pre>
            <div className="flex items-center gap-2.5">
              <Button size="sm" onClick={copy}><Copy className="size-3.5" aria-hidden /> Copy script</Button>
              {notice ? <span role="status" className="text-xs text-slate">{notice}</span> : null}
            </div>
          </>
        ) : null}
      </div>
    </section>
  );
}
