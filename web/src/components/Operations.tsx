"use client";
// Pieces shared by the Workers, Queue and Repositories screens.
import { useId, useState } from "react";
import { asSentence, modeSuffix } from "@/lib/operations";

export const PAGE = "flex min-w-0 flex-1 flex-col gap-7 px-4 pt-6 pb-12 sm:px-10 sm:pt-9";
export const INPUT =
  "h-9 w-full rounded-lg border border-field bg-surface px-2.5 font-mono text-[13px] focus:border-primary aria-[invalid=true]:border-warn";

export interface Feedback {
  tone: "ok" | "error";
  text: string;
}

/** Runs one write at a time and reports the outcome, adding the dry-run note when the controller is not live. */
export function useAction(live: boolean, refresh: () => Promise<void>) {
  const [pending, setPending] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<Feedback | null>(null);

  /** `write: false` for read-only calls such as a connection check, which skip the dry-run note. */
  async function run<T>(key: string, success: string | ((result: T) => string), call: () => Promise<T>, write = true): Promise<boolean> {
    if (pending) return false;
    setPending(key);
    setFeedback(null);
    try {
      const result = await call();
      const text = typeof success === "function" ? success(result) : success;
      setFeedback({ tone: "ok", text: text + (write ? modeSuffix(live) : "") });
      return true;
    } catch (e) {
      setFeedback({ tone: "error", text: e instanceof Error ? e.message : "The change was rejected." });
      return false;
    } finally {
      // Controls stay disabled until the saved state is back, so a quick second change cannot build on the old one.
      try {
        await refresh();
      } finally {
        setPending(null);
      }
    }
  }

  return { pending, feedback, run };
}

export function FeedbackLine({ feedback }: { feedback: Feedback | null }) {
  // Always mounted so screen readers announce changes; empty, it cancels the page gap above it (PAGE gap-7).
  return (
    <p role="status" aria-live="polite" className={`text-[13px] leading-5 empty:-mt-7 ${feedback?.tone === "error" ? "text-warn" : "text-ok"}`}>
      {feedback ? (feedback.tone === "error" ? `Not saved: ${feedback.text}` : feedback.text) : null}
    </p>
  );
}

/** States the controller's mode on screens with write actions. */
export function ModeNote({ live, blocker }: { live: boolean; blocker: string }) {
  if (live) {
    return (
      <p className="rounded-[10px] bg-fog px-3.5 py-2.5 text-[13px] leading-[18px] text-ink">
        <span className="font-semibold">Live.</span> Changes here take effect on the next controller tick.
      </p>
    );
  }
  return (
    <p className="rounded-[10px] border border-dry-line bg-dry-wash px-3.5 py-2.5 text-[13px] leading-[18px] text-dry">
      <span className="font-semibold">Dry run.</span> Changes are saved and shape the dispatch preview, but no runners start
      and no GitHub variables change.{blocker ? ` ${asSentence(blocker)}` : ""}
    </p>
  );
}

export function NumberField({
  label, value, min, max, onChange, hint,
}: { label: string; value: string; min: number; max: number; onChange: (v: string) => void; hint?: string }) {
  const invalid = !isValidNumber(value, min, max);
  const hintId = useId();
  return (
    <label className="flex min-w-0 flex-col gap-1">
      <span className="text-xs font-medium">{label}</span>
      <input type="number" inputMode="numeric" min={min} max={max} value={value} aria-invalid={invalid} aria-describedby={hintId}
        onChange={(e) => onChange(e.target.value)} className={`${INPUT} tabular`} />
      <span id={hintId} className={`text-[11px] ${invalid ? "text-warn" : "text-slate"}`}>{invalid ? `Enter ${min}–${max}` : hint ?? `${min}–${max}`}</span>
    </label>
  );
}

export function isValidNumber(value: string, min: number, max: number): boolean {
  const n = Number(value);
  return value !== "" && Number.isInteger(n) && n >= min && n <= max;
}

export function Fact({ term, children }: { term: string; children: React.ReactNode }) {
  return (
    <div className="flex min-w-0 flex-col">
      <dt className="text-[11px] font-medium tracking-wide text-slate">{term}</dt>
      <dd className="min-w-0 text-[13px] break-words">{children}</dd>
    </div>
  );
}
