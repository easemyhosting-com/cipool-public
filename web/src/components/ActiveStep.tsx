import Link from "next/link";
import type { OnboardingStep } from "@/lib/types";
import { ConnectGitHub } from "./CreateApp";
import { WorkerSetup } from "./WorkerSetup";

const GUIDES: Record<string, { body: string; href: string; label: string; cli?: string }> = {
  authorize_billing: {
    body: "The GitHub App is installed; this is a separate step for each personal account. In the GitHub App panel, find the account that still needs usage access, open View billing permission, then choose Allow usage read. The account owner approves a one-time GitHub device sign-in for Plan: read. It lets CIPool read monthly Actions usage and cannot change billing or plans.",
    href: "/integrations/", label: "Open GitHub App and billing setup", cli: "cipool auth login OWNER",
  },
  choose_repositories: {
    body: "Enable the private repositories that may use the pool. Review their workflows first. Public repositories can't join.",
    href: "/repositories/", label: "Choose repositories", cli: "cipool repo OWNER/REPO --enable",
  },
  review_routing: {
    body: "Check every workflow that can ask for pool labels, mark it verified, then preview routing. Queue shows which worker would take a job requesting the pool labels.",
    href: "/activity/#preview", label: "Preview routing", cli: "cipool workflow lint .github/workflows/ci.yml",
  },
  go_live: {
    body: "Verify readiness for one canary repository and worker. Confirm live mode in Settings with owner approval and a rollback plan.",
    href: "/settings/", label: "Open Settings", cli: "cipool readiness --configured",
  },
};

export function ActiveStep({ step, onChanged }: { step: OnboardingStep; onChanged: () => void }) {
  if (step.id === "add_worker") return <WorkerSetup onDone={onChanged} />;
  if (step.id === "connect_github") {
    return (
      <div className="flex flex-col gap-3.5">
        <p className="max-w-[65ch] text-[13px] leading-5 text-ink">
          Create one shared GitHub App, enable Device Flow in its settings, and install it on each account&apos;s private repositories.
        </p>
        <ConnectGitHub />
        <span className="text-xs text-slate">or run <span className="font-mono text-ink">cipool app create</span></span>
      </div>
    );
  }
  const guide = GUIDES[step.id];
  if (!guide) return null;
  const cls = "inline-flex h-9 items-center rounded-lg bg-primary px-3.5 text-sm font-medium text-on-brand hover:bg-primary-hover";
  return (
    <div className="flex flex-col gap-3.5">
      <p className="max-w-[65ch] text-[13px] leading-5 text-ink">{guide.body}</p>
      <div className="flex flex-wrap items-center gap-3">
        <Link className={cls} href={guide.href}>{guide.label}</Link>
        {step.id === "review_routing" ? <Link className="text-sm underline" href="/queue/">Open Queue</Link> : null}
        {guide.cli ? <span className="text-xs text-slate">or run <span className="font-mono text-ink">{guide.cli}</span></span> : null}
      </div>
    </div>
  );
}
