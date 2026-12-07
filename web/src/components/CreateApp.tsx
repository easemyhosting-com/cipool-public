"use client";
import { ExternalLink } from "lucide-react";
import { useState } from "react";
import { api } from "@/lib/api";
import { installUrl } from "@/lib/operations";
import { usePoll } from "@/lib/usePoll";
import { Button } from "./Button";
import { INPUT } from "./Operations";
import { PermissionDisclosure } from "./PermissionDisclosure";

/** Same pattern the controller checks (cipool.appauth.GITHUB_LOGIN). */
const LOGIN = /^[A-Za-z0-9][A-Za-z0-9-]{0,38}$/;

/** Hand the manifest to GitHub with a form post, as GitHub's manifest flow requires. */
export function postManifest(url: string, manifest: unknown) {
  const form = document.createElement("form");
  form.method = "POST";
  form.action = url;
  const field = document.createElement("input");
  field.type = "hidden";
  field.name = "manifest";
  field.value = JSON.stringify(manifest);
  form.append(field);
  document.body.append(form);
  form.submit();
}

/** Create the shared GitHub App from its manifest (POST /api/v1/github-app), then continue on GitHub. */
export function CreateAppForm() {
  const [owner, setOwner] = useState("");
  const [name, setName] = useState("");
  const [organization, setOrganization] = useState(false);
  const [visibility, setVisibility] = useState<"private" | "public">("private");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const valid = LOGIN.test(owner.trim()) && name.trim().length >= 1 && name.trim().length <= 34;

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!valid || busy) return;
    setBusy(true);
    setError(null);
    try {
      const result = await api.startApp({ owner: owner.trim(), name: name.trim(), organization, visibility });
      postManifest(result.url, result.manifest);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not start App creation.");
      setBusy(false);
    }
  }

  return (
    <form aria-label="Create the GitHub App" onSubmit={submit} className="flex max-w-[560px] flex-col gap-3">
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="flex flex-col gap-1">
          <span className="text-xs font-medium">App owner</span>
          <input value={owner} onChange={(e) => setOwner(e.target.value)} required maxLength={39} autoComplete="off" spellCheck={false}
            placeholder="main account login" className={INPUT} />
          <span className="text-[11px] text-slate">The account or organization that owns the App.</span>
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-xs font-medium">App name</span>
          <input value={name} onChange={(e) => setName(e.target.value)} required maxLength={34} autoComplete="off" spellCheck={false}
            placeholder="unique on GitHub" className={INPUT} />
          <span className="text-[11px] text-slate">1–34 characters, unique across GitHub.</span>
        </label>
      </div>
      <label className="flex items-center gap-2 text-[13px]">
        <input type="checkbox" checked={organization} onChange={(e) => setOrganization(e.target.checked)} className="size-4 accent-primary" />
        An organization owns the App
      </label>
      <fieldset className="flex flex-col gap-2 rounded border border-line p-3">
        <legend className="px-1 text-xs font-semibold">Who can install this App?</legend>
        <label className="flex items-start gap-2 text-[13px]">
          <input type="radio" name="app-visibility" value="private" checked={visibility === "private"}
            onChange={() => setVisibility("private")} className="mt-0.5 accent-primary" />
          <span><strong>Single owner (private)</strong><span className="block text-xs text-slate">Only the App owner can install it. This is the default.</span></span>
        </label>
        <label className="flex items-start gap-2 text-[13px]">
          <input type="radio" name="app-visibility" value="public" checked={visibility === "public"}
            onChange={() => setVisibility("public")} className="mt-0.5 accent-primary" />
          <span><strong>Multiple account owners (public)</strong><span className="block text-xs text-slate">Use this for a shared App that other GitHub accounts will install.</span></span>
        </label>
        <p className="text-xs leading-5 text-slate">Visibility only controls which accounts can install the App. Each account owner separately selects the repositories CIPool can access when installing it.</p>
      </fieldset>
      <PermissionDisclosure />
      <p className="text-xs leading-5 text-slate">
        GitHub opens with the App&apos;s permissions filled in. Sign in there as the owner and confirm. GitHub returns here and
        the controller stores the App&apos;s key on this host. Nothing is installed on any repository yet.
      </p>
      {error ? <p role="alert" className="text-[13px] text-warn">{error}</p> : null}
      <div>
        <Button type="submit" variant="primary" disabled={!valid || busy}>{busy ? "Opening GitHub…" : "Create on GitHub"}</Button>
      </div>
    </form>
  );
}

/** After creation: the two steps GitHub can't do from the manifest, and the install link. */
export function AfterCreate({ slug, owner, ownerType }: { slug: string; owner?: string | null; ownerType?: "user" | "organization" | null }) {
  const install = installUrl(slug);
  const link = "inline-flex items-center gap-1.5 text-[13px] font-medium underline-offset-2 hover:underline";
  return (
    <div className="flex max-w-[65ch] flex-col gap-2.5">
      <p className="text-[13px] leading-5">
        App <span className="font-mono text-xs">{slug}</span> exists
        {owner ? ` and is owned by ${ownerType === "organization" ? "organization " : ownerType === "user" ? "GitHub account " : ""}@${owner}` : "; check its GitHub page for the owner"}. In its settings on GitHub, enable{" "}
        <span className="font-semibold">Device Flow</span> and keep expiring user tokens on. Then install it on each
        account&apos;s private repositories, signed in as that account.
      </p>
      <div className="flex flex-wrap gap-x-4 gap-y-1.5">
        <a href={`https://github.com/apps/${slug}`} target="_blank" rel="noopener noreferrer" className={link}>
          <ExternalLink className="size-3.5" aria-hidden="true" /> Open the App on GitHub
        </a>
        {install ? (
          <a href={install} target="_blank" rel="noopener noreferrer" className={link}>
            <ExternalLink className="size-3.5" aria-hidden="true" /> Install on an account
          </a>
        ) : null}
      </div>
    </div>
  );
}

/** The Connect GitHub step: create the App when there is none, otherwise finish its setup. */
export function ConnectGitHub() {
  const { data, error } = usePoll(api.integrations, 10000);
  if (error && !data) return <p role="alert" className="text-[13px] text-warn">Could not load the GitHub App status: {error}</p>;
  if (!data) return <p className="text-[13px] text-slate">Loading the GitHub App status…</p>;
  return data.github.configured
    ? <AfterCreate slug={data.github.slug} owner={data.github.app_owner} ownerType={data.github.app_owner_type} />
    : <CreateAppForm />;
}
