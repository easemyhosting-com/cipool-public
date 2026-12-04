"use client";
import { Copy, ExternalLink, X } from "lucide-react";
import { useState } from "react";
import { api } from "@/lib/api";
import type { BillingSetup, GitHubAccount, IntegrationsResponse } from "@/lib/types";
import { Button } from "./Button";
import { CreateAppForm } from "./CreateApp";
import { GitHubMark } from "./icons";
import { PermissionDisclosure } from "./PermissionDisclosure";

function Chip({ label, value, tone }: { label: string; value: string; tone: "ok" | "warn" | "neutral" }) {
  const color = tone === "ok" ? "bg-ok-wash text-ok" : tone === "warn" ? "bg-warn-wash text-warn" : "bg-fog text-slate";
  return (
    <span className={`inline-flex h-[22px] items-center gap-1.5 rounded-md px-2 text-xs ${color.split(" ")[0]}`}>
      <span className="text-slate">{label}</span>
      <span className={`font-mono font-medium ${color.split(" ")[1]}`}>{value}</span>
    </span>
  );
}

function initials(login: string) {
  return login.replace(/[^a-z0-9]/gi, "").slice(0, 2).toUpperCase() || "?";
}

export function AccountRow({
  account,
  busy,
  onAuthorize,
  onCopyInstall,
  onSetMode,
}: {
  account: GitHubAccount;
  busy: boolean;
  onAuthorize: (login: string) => void;
  onCopyInstall: (() => void) | null;
  onSetMode: ((login: string, mode: "auto" | "estimate") => void) | null;
}) {
  const estimating = account.usage_mode === "estimate";
  return (
    <li className="flex flex-col gap-2.5 border-t border-line py-3.5">
      <div className="flex items-center gap-2.5">
        <span className="flex size-7 shrink-0 items-center justify-center rounded-full bg-fog text-[11px] font-semibold">
          {initials(account.login)}
        </span>
        <div className="flex flex-1 flex-col">
          <span className="text-sm font-semibold">{account.login}</span>
          <span className="text-xs text-slate">
            {account.app_access
              ? `${account.private_repos} private repos · App access verified`
              : account.repo_access
                ? `${account.private_repos} private repos · other credential`
                : "No repository access"}
          </span>
        </div>
        {account.next_action === "authorize_billing" ? (
          <div className="flex flex-wrap items-center gap-2">
            <Button size="sm" variant="primary" disabled={busy} onClick={() => onAuthorize(account.login)}>
              Allow usage read
            </Button>
            <PermissionDisclosure kind="billing" />
          </div>
        ) : account.next_action === "install_app" && onCopyInstall ? (
          <Button size="sm" onClick={onCopyInstall}>
            <Copy className="size-3.5" aria-hidden="true" /> Copy install link
          </Button>
        ) : null}
      </div>
      <div className="flex gap-1.5 pl-[38px]">
        <Chip label="Repos" value={account.repo_access ? "ok" : "—"} tone={account.repo_access ? "ok" : "neutral"} />
        <Chip
          label="Usage"
          value={estimating ? "estimated" : account.billing_authorized ? "exact" : account.repo_access ? "needed" : "—"}
          tone={estimating || account.billing_authorized ? "ok" : account.repo_access ? "warn" : "neutral"}
        />
      </div>
      {onSetMode && account.repo_access ? (
        <div className="pl-[38px]">
          <button
            type="button"
            disabled={busy}
            onClick={() => onSetMode(account.login, estimating ? "auto" : "estimate")}
            className="text-xs font-medium text-ink underline-offset-2 hover:underline disabled:opacity-50"
          >
            {estimating ? "Use exact usage (owner signs in)" : "Estimate from job history instead (no sign-in)"}
          </button>
        </div>
      ) : null}
    </li>
  );
}

export function DeviceCode({ owner, code, url }: { owner: string; code: string; url: string }) {
  return (
    <div role="status" className="flex flex-col gap-3 rounded-xl bg-ok-wash p-4">
      <p className="text-[13px] leading-[18px]">
        <span className="font-semibold">Read-only usage sign-in for {owner}.</span> Open{" "}
        <a href={url} target="_blank" rel="noopener noreferrer" className="font-medium underline underline-offset-2">
          GitHub's device page
        </a>{" "}
        while signed in as {owner} and enter:
      </p>
      <div className="flex items-center justify-between">
        <span className="font-mono text-2xl font-medium tracking-[0.08em]">{code}</span>
        <span className="text-xs text-ok">Waiting for approval</span>
      </div>
    </div>
  );
}

export function GitHubPanel({
  data,
  onClose,
  onChanged,
}: {
  data: IntegrationsResponse;
  onClose: () => void;
  onChanged: () => void;
}) {
  const [device, setDevice] = useState<{ owner: string; code: string; url: string } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const { github } = data;
  const billing: BillingSetup = data.billing_setup ?? {};
  const pending = Boolean(billing.pending);
  // The controller sets owner together with pending. Without an owner the panel shows no sign-in code, not even
  // one this browser started: it cannot tell whose sign-in is pending, so it only reports the wait.
  const display = billing.owner && billing.user_code && billing.verification_url
    ? { owner: billing.owner, code: billing.user_code, url: billing.verification_url }
    : device?.owner === billing.owner ? device : null;
  const accessible = github.accounts.filter((a) => a.repo_access).length;
  const appAccess = github.accounts.filter((a) => a.app_access).length;

  async function authorize(owner: string) {
    setBusy(true);
    setError(null);
    try {
      const result = await api.startBilling(owner);
      setDevice({ owner, ...result });
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not start the usage sign-in.");
    } finally {
      setBusy(false);
    }
  }

  async function setMode(login: string, mode: "auto" | "estimate") {
    setBusy(true);
    setError(null);
    try {
      await api.setUsageMode({ login, mode });
      setNotice(
        mode === "estimate"
          ? `${login} will be estimated from job history. No sign-in needed; routing keeps a safety margin.`
          : `${login} will use exact usage once its owner allows the read-only sign-in.`,
      );
      onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not change the usage mode.");
    } finally {
      setBusy(false);
    }
  }

  async function copyInstall() {
    if (!github.install_url) return;
    try {
      await navigator.clipboard.writeText(github.install_url);
      setNotice("Install link copied. Send it to the account owner.");
    } catch {
      setNotice(`Copy this link: ${github.install_url}`);
    }
  }

  return (
    <aside aria-label="GitHub App details" className="flex w-full shrink-0 flex-col gap-7 border-t border-line bg-surface px-4 py-7 sm:px-6 lg:w-[380px] lg:border-t-0 lg:border-l">
      <div className="flex items-start gap-3">
        <span className="flex size-10 shrink-0 items-center justify-center rounded-[10px] bg-primary text-on-brand">
          <GitHubMark className="size-[22px]" />
        </span>
        <div className="flex flex-1 flex-col gap-0.5">
          <h2 className="text-lg font-semibold tracking-[-0.015em]">GitHub App</h2>
          <span className="text-[13px] text-slate">
            {github.configured ? <span className="font-mono text-xs text-ink">{github.slug}</span> : "Not created yet"}
          </span>
          {github.configured ? (
            <span className="text-xs text-slate">
              {github.app_owner
                ? `Owned by ${github.app_owner_type === "organization" ? "organization " : github.app_owner_type === "user" ? "GitHub account " : ""}@${github.app_owner}`
                : "Owner not recorded here; check the App page on GitHub."}
            </span>
          ) : null}
        </div>
        <button type="button" onClick={onClose} aria-label="Close details" className="rounded-md p-1 text-slate hover:text-ink">
          <X className="size-[18px]" strokeWidth={1.8} />
        </button>
      </div>

      {github.configured ? (
        <div className="flex flex-col gap-1">
          <span className="text-[13px] font-semibold">App access</span>
          <span className="text-[13px] text-slate">The controller has verified App access for {appAccess} of {github.accounts.length} known accounts.</span>
          <span className="text-xs text-slate">Repository access is available for {accessible} {accessible === 1 ? "account" : "accounts"} through the App or another credential.</span>
        </div>
      ) : (
        <div className="flex flex-col gap-2">
          <span className="text-[13px] font-semibold">Create the App</span>
          <CreateAppForm />
        </div>
      )}
      {github.configured && appAccess === 0 ? (
        <p className="text-[13px] leading-5 text-slate">
          No App token has been verified yet. Check the account rows and App settings, then use the install link below
          if this account has not installed the App. Enable <span className="font-semibold text-ink">Device Flow</span>
          in the App&apos;s GitHub settings before personal billing sign-in.
        </p>
      ) : null}
      {github.configured ? <PermissionDisclosure /> : null}

      {github.accounts.length ? (
        <div className="flex flex-col">
          <div className="flex items-baseline justify-between pb-1">
            <span className="text-[13px] font-semibold">Accounts</span>
            <span className="text-xs text-slate">From the last token check</span>
          </div>
          <ul>
            {github.accounts.map((account) => (
              <AccountRow
                key={account.login}
                account={account}
                busy={busy || pending}
                onAuthorize={authorize}
                onCopyInstall={github.install_url ? copyInstall : null}
                onSetMode={github.configured ? setMode : null}
              />
            ))}
          </ul>
        </div>
      ) : null}

      {pending && display ? (
        <DeviceCode {...display} />
      ) : null}
      {pending && !display ? (
        <p role="status" className="text-[13px] text-slate">Waiting for GitHub approval for {billing.owner ?? "the account"}.</p>
      ) : null}
      {!pending && billing.message ? <p role="status" className="text-[13px] text-slate">{billing.message}</p> : null}
      {error ? <p role="alert" className="text-[13px] text-warn">{error}</p> : null}
      {notice ? <p role="status" className="text-[13px] text-ok break-all">{notice}</p> : null}

      <div className="mt-auto flex flex-col gap-2.5 border-t border-line pt-4">
        {github.install_url ? (
          <a
            href={github.install_url}
            target="_blank"
            rel="noopener noreferrer"
            className="flex items-center gap-2 text-[13px] font-medium text-ink hover:underline"
          >
            <ExternalLink className="size-3.5" aria-hidden="true" /> Install this App on GitHub
          </a>
        ) : null}
        {github.install_url ? (
          <button type="button" onClick={copyInstall} className="flex items-center gap-2 text-[13px] font-medium text-ink hover:underline">
            <Copy className="size-3.5" aria-hidden="true" /> Copy install link for another account
          </button>
        ) : null}
        {github.configured && github.slug ? (
          <a
            href={`https://github.com/apps/${github.slug}`}
            target="_blank"
            rel="noopener noreferrer"
            className="flex items-center gap-2 text-[13px] font-medium text-ink hover:underline"
          >
            <ExternalLink className="size-3.5" aria-hidden="true" /> View the App page on GitHub
          </a>
        ) : null}
        <span className="text-xs text-slate">
          CLI: <span className="font-mono text-ink">cipool app status</span> ·{" "}
          <span className="font-mono text-ink">cipool auth check</span>
        </span>
      </div>
    </aside>
  );
}
