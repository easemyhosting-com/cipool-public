"use client";
import { useId, useRef, useState } from "react";
import { api } from "@/lib/api";
import { isOutboundName } from "@/lib/outbound";
import { Button } from "./Button";
import { INPUT } from "./Operations";

/** The option in the add-worker area. Closing it unmounts the form and any link it shows. */
export function OutboundConnect({ enabled, repos }: { enabled: boolean; repos: string[] }) {
  const [open, setOpen] = useState(false);
  const toggle = useRef<HTMLButtonElement>(null);
  if (!enabled) {
    return (
      <p className="text-[13px] text-slate">
        Connecting a computer without SSH is off: set <code className="font-mono text-xs">url</code> in{" "}
        <code className="font-mono text-xs">[outbound_workers]</code> in config.toml to turn it on.
      </p>
    );
  }
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-col items-start gap-3 sm:flex-row sm:items-center">
        <p className="min-w-0 text-[13px] text-slate">
          For a computer this controller cannot reach. It connects out to CIPool, so it needs no SSH or Tailscale.
        </p>
        <Button ref={toggle} className="shrink-0" aria-expanded={open} aria-controls="outbound-connect" onClick={() => setOpen((v) => !v)}>
          Connect a computer without SSH
        </Button>
      </div>
      {open ? <OutboundInvite repos={repos} onDone={() => { setOpen(false); toggle.current?.focus(); }} /> : null}
    </div>
  );
}

function OutboundInvite({ repos, onDone }: { repos: string[]; onDone: () => void }) {
  const [name, setName] = useState("");
  const [picked, setPicked] = useState<string[]>([]);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [made, setMade] = useState<{ name: string; link: string } | null>(null);
  const [copyNote, setCopyNote] = useState<string | null>(null);
  const nameHint = useId();
  const repoHint = useId();

  const nameOk = isOutboundName(name);
  const chosen = repos.filter((r) => picked.includes(r));
  const canSubmit = nameOk && chosen.length > 0 && !sending;

  async function create(event: React.FormEvent) {
    event.preventDefault();
    if (!canSubmit) return;
    setSending(true);
    setError(null);
    try {
      const result = await api.outboundInvite(name, chosen);
      setMade({ name, link: result.link });
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not create the link.");
    } finally {
      setSending(false);
    }
  }

  async function copy(text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopyNote("Copied.");
    } catch {
      setCopyNote("Select the link and copy it by hand.");
    }
  }

  if (made !== null) {
    const { link } = made;
    return (
      <section id="outbound-connect" aria-label="Your connection link" className="flex flex-col gap-3 rounded-[10px] border border-line p-3.5">
        <label className="flex flex-col gap-1.5">
          <span className="text-[13px] font-medium">Link for {made.name}</span>
          <div className="flex flex-wrap gap-2">
            <input readOnly autoFocus value={link} aria-label="Connection link" onFocus={(e) => e.currentTarget.select()}
              spellCheck={false} className={`${INPUT} min-w-0 flex-1`} />
            <Button onClick={() => void copy(link)}>Copy link</Button>
          </div>
        </label>
        <p role="status" aria-live="polite" className="text-[13px] text-slate">{copyNote}</p>
        <p className="text-[13px] font-medium">Works once, for 10 minutes.</p>
        <p className="text-[13px] text-slate">Start the worker on that computer and paste this link when it asks.</p>
        <div>
          <Button size="sm" onClick={onDone}>Done</Button>
        </div>
      </section>
    );
  }

  return (
    <section id="outbound-connect" aria-label="Connect a computer without SSH" className="rounded-[10px] border border-line p-3.5">
      <form aria-label="Connect a computer" onSubmit={create} className="flex flex-col gap-3.5">
        <div className="flex flex-col gap-1.5">
          <label className="flex flex-col gap-1.5">
            <span className="text-[13px] font-medium">Worker name</span>
            <input className={INPUT} value={name} onChange={(e) => setName(e.target.value)} placeholder="office-mac"
              autoComplete="off" spellCheck={false} maxLength={40} aria-invalid={name !== "" && !nameOk}
              aria-describedby={nameHint} />
          </label>
          <p id={nameHint} className={`text-xs ${name !== "" && !nameOk ? "text-warn" : "text-slate"}`}>
            {name !== "" && !nameOk
              ? "Use 1 to 40 letters, digits or hyphens. Start with a letter or digit."
              : "1 to 40 letters, digits or hyphens."}
          </p>
        </div>

        <fieldset className="flex flex-col gap-2" aria-describedby={repoHint}>
          <legend className="pb-1.5 text-[13px] font-medium">Repositories it may run jobs for</legend>
          {repos.length ? (
            <div className="grid gap-2 sm:grid-cols-2">
              {repos.map((repo) => (
                <label key={repo} className="flex min-w-0 items-center gap-2.5 text-[13px]">
                  <input type="checkbox" className="size-4 shrink-0 accent-primary" checked={picked.includes(repo)}
                    onChange={(e) => setPicked((current) => e.target.checked ? [...current, repo] : current.filter((r) => r !== repo))} />
                  <span className="min-w-0 truncate font-mono text-xs">{repo}</span>
                </label>
              ))}
            </div>
          ) : (
            <p className="text-[13px] text-slate">
              No enabled private repositories yet. Enable one on the <a className="font-medium underline underline-offset-2" href="/repositories/">Repositories page</a> first.
            </p>
          )}
          <p id={repoHint} className="text-xs text-slate">
            {repos.length && !chosen.length ? "Choose at least one repository." : "Only these repositories can use this worker."}
          </p>
        </fieldset>

        {error ? <p role="alert" className="text-[13px] text-warn">{error}</p> : null}
        <div>
          <Button type="submit" variant="primary" disabled={!canSubmit}>
            {sending ? "Creating link…" : "Create link"}
          </Button>
        </div>
      </form>
    </section>
  );
}
