"use client";
import { Eye, EyeOff } from "lucide-react";
import { useId, useState } from "react";

const appPermissions = [
  ["Metadata", "Read", "GitHub requires this for every App."],
  ["Actions", "Read", "List workflow runs, jobs and runner status."],
  ["Actions variables", "Read and write", "Read and update the repository's CI_RUNNER routing variable."],
  ["Administration", "Read and write", "Create just-in-time repository runners. With explicit operator approval, send an optional collaborator invitation or grant direct access to an organization member or an Enterprise Managed User in the same enterprise. Both GitHub endpoints require repository Administration write access."],
  ["Administration", "Read", "Read organization billing usage. GitHub grants broader organization-settings read access; CIPool uses the billing endpoint only."],
] as const;

/** Explain the exact GitHub approval before a human starts App setup or billing sign-in. */
export function PermissionDisclosure({ kind = "app" }: { kind?: "app" | "billing" }) {
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const isBilling = kind === "billing";

  return (
    <div className="flex flex-col gap-2">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((value) => !value)}
        className="inline-flex min-h-9 w-fit items-center gap-2 rounded-md text-[13px] font-medium text-brand underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand"
      >
        {open ? <EyeOff className="size-4" aria-hidden="true" /> : <Eye className="size-4" aria-hidden="true" />}
        {open ? "Hide permissions" : isBilling ? "View billing permission" : "View App permissions"}
      </button>
      {open ? (
        <section id={panelId} aria-label={isBilling ? "Billing permission details" : "GitHub App permission details"}
          className="max-w-[70ch] border-y border-line py-3 text-[13px] leading-5">
          {isBilling ? (
            <>
              <h3 className="font-semibold">GitHub user permission for this sign-in</h3>
              <dl className="mt-2 grid gap-x-4 gap-y-1 sm:grid-cols-[max-content_1fr]">
                <dt className="font-medium">Plan</dt><dd>Read — GitHub's device approval lets CIPool read this personal account's monthly Actions billing usage.</dd>
              </dl>
              <p className="mt-2 text-slate">The account owner approves the device code while signed in as this account. It cannot change billing or plans. Organization billing is approved by an organization owner when installing the App and does not use this sign-in.</p>
            </>
          ) : (
            <>
              <h3 className="font-semibold">GitHub App permissions requested</h3>
              <p className="mt-1 text-slate">The App owner approves these when creating the App. Each account owner approves the installation permissions and chooses which repositories to share.</p>
              <dl className="mt-3 grid gap-x-4 gap-y-2 sm:grid-cols-[max-content_max-content_1fr]">
                {appPermissions.map(([permission, level, purpose], index) => (
                  <div key={`${permission}-${index}`} className="contents">
                    <dt className="font-medium">{permission}{index === 2 || index === 3 ? " (repository)" : index === 4 ? " (organization)" : ""}</dt>
                    <dd className="font-mono text-xs">{level}</dd>
                    <dd className="text-slate">{purpose}</dd>
                  </div>
                ))}
              </dl>
              <p className="mt-3 text-slate">The App has no code, pull request, workflow or webhook access. Repository permissions apply only to repositories selected at installation. Organization Administration is read only but gives the installation broader organization-settings read access; CIPool calls only the billing usage endpoint.</p>
              <h4 className="mt-3 font-semibold">Separate personal billing approval</h4>
              <p className="mt-1 text-slate">Personal-account billing uses the GitHub user permission <span className="font-mono">Plan: read</span>. The account owner approves that separately during <span className="font-semibold">Allow usage read</span>; it is not part of repository installation access. It can read monthly usage but cannot change billing or plans.</p>
            </>
          )}
        </section>
      ) : null}
    </div>
  );
}
