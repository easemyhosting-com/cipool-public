"use client";
import { useId } from "react";
import { LAYOUTS, setOverviewLayout, useOverviewLayout } from "@/lib/layout";

/** Chooses the Overview layout for this browser. */
export function LayoutControl() {
  const name = useId();
  const layout = useOverviewLayout();
  return (
    <fieldset>
      <legend className="mb-2 text-[13px] text-slate">Saved in this browser. Both layouts show the same data and use the same Queue and Workers pages.</legend>
      <div className="grid gap-2 sm:grid-cols-2">
        {LAYOUTS.map(({ value, label, description }) => (
          <label key={value} className="flex cursor-pointer gap-3 rounded-xl border border-field bg-surface p-3.5 has-checked:border-primary has-checked:outline has-checked:outline-primary has-focus-visible:outline-2 has-focus-visible:outline-offset-2 has-focus-visible:outline-primary">
            <input type="radio" name={name} value={value} checked={layout === value} onChange={() => setOverviewLayout(value)}
              aria-describedby={`${name}-${value}`} aria-label={label} className="mt-1 size-4 shrink-0 accent-primary" />
            <span>
              <span className="block text-[15px] font-semibold">{label}</span>
              <span id={`${name}-${value}`} className="block text-[13px] text-slate">{description}</span>
            </span>
          </label>
        ))}
      </div>
    </fieldset>
  );
}
