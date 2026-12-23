"use client";
import { useState } from "react";
import { machineState } from "@/lib/operations";
import { choosableWorkers, duration, LEVEL_NAMES, type JobTimes } from "@/lib/queue";
import type { FleetState, Placement } from "@/lib/types";

const MODES = [["any", "Any"], ["prefer", "Prefer"], ["only", "Only"]] as const;
type Mode = (typeof MODES)[number][0];

const HINTS: Record<Mode, string> = {
  any: "Uses any compatible worker with room.",
  prefer: "Uses this worker first, or another one when it has no room.",
  only: "Waits until this worker has room, even when others are free.",
};

/** Choose the worker for one row of the queue. Every click saves. */
export function WorkerChoice({ id, title, own, inherited, state, times, disabled, onChoose }: {
  id: string;
  title: string;
  own: Placement | null;
  inherited: Placement | null;
  state: FleetState;
  times?: JobTimes;
  disabled: boolean;
  onChoose: (choice: { mode: "any" } | { mode: "prefer" | "only"; machine: string }) => void;
}) {
  // Only a mode that still needs a worker is kept here; everything saved comes from the controller.
  const [draft, setDraft] = useState<"prefer" | "only" | null>(null);
  const mode: Mode = draft ?? own?.mode ?? "any";
  const workers = choosableWorkers(state, times);

  function pickMode(next: Mode) {
    setDraft(next === "any" || own ? null : next);
    // Undoing is always sent: another tab or the CLI may have saved a choice this page does not show yet.
    if (next === "any") onChoose({ mode: "any" });
    else if (own) onChoose({ mode: next, machine: own.machine });
  }

  return (
    <div id={id} role="group" aria-label={`Worker for ${title}`} className="border-t border-line bg-fog px-4 py-3.5">
      <div className="flex flex-wrap items-center justify-between gap-2.5 pb-2.5">
        <p className="text-[13px]"><span className="font-semibold">Worker</span> <span className="text-slate">for {title}</span></p>
        <div className="flex overflow-hidden rounded-[10px] border border-line bg-surface">
          {MODES.map(([value, label]) => (
            <button key={value} type="button" aria-pressed={mode === value} disabled={disabled} onClick={() => pickMode(value)}
              className={`h-[30px] px-3 text-[13px] font-semibold transition-colors ${mode === value ? "bg-primary text-on-brand" : "hover:bg-fog"}`}>
              {value === "any" && inherited ? "Inherit" : label}
            </button>
          ))}
        </div>
      </div>
      <ul className="flex flex-col gap-1">
        {workers.map((m) => {
          const chosen = own?.machine === m.name;
          const status = machineState(m, state, state.placement_enabled);
          const usual = times?.workers.find((w) => w.worker === m.name);
          const free = Math.max(0, m.slots - m.runners.length);
          return (
            <li key={m.name}>
              <button type="button" aria-pressed={chosen} disabled={disabled}
                onClick={() => {
                  const next = mode === "any" ? "prefer" : mode;
                  setDraft(null);
                  onChoose({ mode: next, machine: m.name });
                }}
                className={`grid w-full grid-cols-2 items-center gap-x-3 gap-y-1 rounded-[10px] border px-3 py-2 text-left transition-colors hover:bg-surface @3xl:grid-cols-[minmax(0,1.3fr)_72px_84px_104px_minmax(0,1.3fr)] ${chosen ? "border-primary bg-surface" : "border-transparent"}`}>
                <span className="truncate text-sm font-semibold">{m.name}</span>
                <span className="tabular font-mono text-xs">{m.cpu_cores === null ? "CPU ?" : `${m.cpu_cores} CPU`}</span>
                <span className="tabular font-mono text-xs">{m.ram_total_mib === null ? "RAM ?" : `${Math.round(m.ram_total_mib / 1024)} GiB`}</span>
                <span className="tabular font-mono text-xs">{free} of {m.slots} free</span>
                <span className={`text-xs ${status.tone === "warn" ? "text-warn" : "text-slate"}`}>
                  {status.tone === "warn" || m.slots === 0 ? status.label
                    : usual ? <>Usually <span className="tabular font-mono">{duration(usual.run_p50_seconds)}</span> here</> : ""}
                </span>
              </button>
            </li>
          );
        })}
      </ul>
      {workers.length ? null : <p className="text-[13px] text-slate">No enabled worker to choose.</p>}
      <p className="pt-2 text-xs text-slate">{mode !== "any" && !own ? "Choose a worker above. " : ""}
        {mode === "any" && inherited ? `Follows the ${LEVEL_NAMES[inherited.scope]}: ${inherited.mode} ${inherited.machine}.` : HINTS[mode]}</p>
    </div>
  );
}
