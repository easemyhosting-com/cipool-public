import { Check, Lock } from "lucide-react";
import Link from "next/link";
import type { OnboardingStep } from "@/lib/types";

const LINKS: Record<string, { href: string; label: string }> = {
  connect_github: { href: "/integrations/", label: "Manage" },
  authorize_billing: { href: "/integrations/", label: "Manage" },
  choose_repositories: { href: "/repositories/", label: "Open repositories" },
  add_worker: { href: "/workers/", label: "Open workers" },
  review_routing: { href: "/activity/#preview", label: "Open routing preview" },
};

function Marker({ step, index }: { step: OnboardingStep; index: number }) {
  if (step.state === "done")
    return (
      <span role="img" className="flex size-6 shrink-0 items-center justify-center rounded-full bg-ok-wash" aria-label="done">
        <Check className="size-[13px] text-ok" strokeWidth={3} />
      </span>
    );
  if (step.state === "active")
    return (
      <span role="img" className="flex size-6 shrink-0 items-center justify-center rounded-full bg-primary text-xs font-semibold text-on-brand" aria-label={`Step ${index + 1}, current step`}>
        {index + 1}
      </span>
    );
  return (
    <span role="img" className="flex size-6 shrink-0 items-center justify-center rounded-full border-[1.5px] border-gray text-xs font-semibold text-slate"
      aria-label={`Step ${index + 1}, ${step.state === "locked" ? "locked" : "to do"}`}>
      {index + 1}
    </span>
  );
}

function StepLink({ id }: { id: string }) {
  const link = LINKS[id];
  if (!link) return null;
  const cls = "shrink-0 text-[13px] font-medium text-ink hover:underline underline-offset-2";
  return <Link href={link.href} className={cls}>{link.label}</Link>;
}

export function StepList({ steps, renderActive }: { steps: OnboardingStep[]; renderActive: (step: OnboardingStep) => React.ReactNode }) {
  return (
    <ol className="overflow-hidden rounded-[14px] border border-line">
      {steps.map((step, i) => {
        const border = i === 0 ? "" : "border-t border-line";
        if (step.state === "done")
          return (
            <li key={step.id} className={`flex flex-wrap items-center gap-x-3.5 gap-y-1 px-4 py-3.5 sm:flex-nowrap ${border}`}>
              <Marker step={step} index={i} />
              <span className="min-w-0 flex-1 text-sm font-semibold sm:w-[190px] sm:flex-none">{step.title}</span>
              <span className="order-last w-full pl-[38px] text-[13px] text-slate sm:order-none sm:w-auto sm:flex-1 sm:pl-0">{step.summary}</span>
              <StepLink id={step.id} />
            </li>
          );
        if (step.state === "active")
          return (
            <li key={step.id} aria-current="step" className={`flex flex-col gap-5 bg-fog px-4 pt-5 pb-[22px] ${border}`}>
              <div className="flex items-start gap-3.5">
                <Marker step={step} index={i} />
                <div className="flex flex-1 flex-col gap-1">
                  <span className="text-base font-semibold tracking-[-0.01em]">{step.title}</span>
                  <span className="text-[13px] leading-[18px] text-slate">{step.summary}</span>
                </div>
              </div>
              <div className="min-w-0 sm:pl-[38px]">{renderActive(step)}</div>
            </li>
          );
        return (
          <li key={step.id} className={`flex items-center gap-3.5 p-4 ${border}`}>
            <Marker step={step} index={i} />
            <div className="flex flex-1 flex-col gap-0.5">
              <span className="text-sm font-semibold">{step.title}</span>
              <span className="text-[13px] text-slate">{step.summary}</span>
            </div>
            {step.state === "locked" ? (
              <span className="inline-flex h-6 items-center gap-1.5 rounded-full bg-warn-wash px-2.5 text-xs font-medium text-warn">
                <Lock className="size-3" strokeWidth={2.2} aria-hidden="true" /> Locked
              </span>
            ) : null}
          </li>
        );
      })}
    </ol>
  );
}
