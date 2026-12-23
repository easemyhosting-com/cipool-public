"use client";
import { useEffect, useRef, useState } from "react";
import type { useAction } from "./Operations";
import { Fact } from "./Operations";
import { api } from "@/lib/api";
import { minutesLeft, processorLabel, requestKind } from "@/lib/outbound";
import type { OutboundRequest } from "@/lib/types";
import { Button } from "./Button";
import { StatusPill } from "./StatusPill";

type Action = ReturnType<typeof useAction>;
type Issued = { id: string; name: string; code: string };

/**
 * Connection requests from outbound workers, and the codes issued for approved ones. Codes live only in this panel's
 * memory: they stay visible across state polls until the owner dismisses them, and are never stored or put in the URL.
 */
export function OutboundRequests({ requests, connectId, action }: {
  requests: OutboundRequest[];
  /** The request named by the worker's link (?connect=ID). It is shown and focused, never approved automatically. */
  connectId: string | null;
  action: Action;
}) {
  const [issued, setIssued] = useState<Issued[]>([]);
  const [handled, setHandled] = useState<string[]>([]);
  const [focusId, setFocusId] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [copyNote, setCopyNote] = useState<string | null>(null);
  const focusedConnect = useRef<string | null>(null);
  const busy = action.pending !== null;

  // Move focus to the new code once it is on screen, so a keyboard or screen reader user lands on it.
  useEffect(() => {
    if (focusId) document.getElementById(`outbound-code-${focusId}`)?.focus();
  }, [focusId]);

  const connectMissing = connectId !== null
    && !requests.some((r) => r.id === connectId)
    && !handled.includes(connectId);
  if (!requests.length && !issued.length && !connectMissing) return null;

  async function approve(r: OutboundRequest) {
    const received: { code?: string } = {};
    const ok = await action.run(`outbound-approve:${r.id}`, `Approved ${r.name}. Type the code into the worker.`, async () => {
      const result = await api.outboundApprove(r.id);
      received.code = result.code;
      return result;
    });
    if (ok && received.code) {
      const code = received.code;
      setHandled((current) => [...current, r.id]);
      setIssued((current) => [...current.filter((i) => i.id !== r.id), { id: r.id, name: r.name, code }]);
      setFocusId(r.id);
    }
  }

  async function decline(r: OutboundRequest) {
    if (await action.run(`outbound-decline:${r.id}`, `Declined ${r.name}.`, () => api.outboundDecline(r.id)))
      setHandled((current) => [...current, r.id]);
  }

  async function copyCode(issuedCode: Issued) {
    try {
      await navigator.clipboard.writeText(issuedCode.code);
      setCopiedId(issuedCode.id);
      setCopyNote(null);
    } catch {
      setCopyNote("Select the code and copy it by hand.");
    }
  }

  return (
    <section aria-labelledby="outbound-requests-title" className="flex flex-col gap-3.5 rounded-[14px] border border-line bg-surface p-4">
      <h2 id="outbound-requests-title" className="text-sm font-semibold">Computers waiting to connect</h2>

      {connectMissing ? (
        <p role="status" className="rounded-[10px] bg-warn-wash px-3.5 py-2.5 text-[13px] text-warn">
          That connection request has expired or was already handled. Start the worker again to get a new one.
        </p>
      ) : null}

      {requests.length ? (
        <ul aria-label="Connection requests" className="flex flex-col gap-3">
          {requests.map((r) => {
            const isTarget = r.id === connectId;
            return (
              <li
                key={r.id}
                id={`outbound-request-${r.id}`}
                tabIndex={-1}
                ref={(el) => {
                  // Scroll to and focus the request named by the link, once per request.
                  if (el && isTarget && focusedConnect.current !== r.id) {
                    focusedConnect.current = r.id;
                    el.scrollIntoView?.({ block: "center" });
                    el.focus({ preventScroll: true });
                  }
                }}
                className={`flex scroll-mt-5 flex-col gap-3 rounded-[10px] border p-3.5 outline-none ${
                  isTarget ? "border-primary bg-fog ring-2 ring-primary" : "border-line"
                }`}
              >
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
                  <h3 className="text-[15px] font-semibold">{r.name}</h3>
                  <StatusPill tone="neutral">{requestKind(r)}</StatusPill>
                  {isTarget ? <span className="text-[13px] font-medium">This is the request from the worker&apos;s link.</span> : null}
                  <span className="ml-auto text-xs text-slate">Expires in {minutesLeft(r.expires_in)}</span>
                </div>
                <dl className="grid grid-cols-1 gap-x-6 gap-y-2.5 sm:grid-cols-2">
                  <Fact term="Repositories">{r.repos.length ? r.repos.join(", ") : "None"}</Fact>
                  <Fact term="Processor">{processorLabel(r.arch)}</Fact>
                </dl>
                <div className="flex flex-col gap-1.5">
                  <p className="text-[13px] text-slate">Approve only if the worker shows the same four words.</p>
                  <p className="font-mono text-2xl leading-tight font-semibold tabular-nums">{r.words}</p>
                </div>
                <div role="group" aria-label={`Decide on ${r.name}`} className="flex flex-wrap gap-2">
                  <Button variant="primary" size="sm" disabled={busy} onClick={() => void approve(r)}>Approve</Button>
                  <Button size="sm" disabled={busy}
                    onClick={() => void decline(r)}>
                    Decline
                  </Button>
                </div>
              </li>
            );
          })}
        </ul>
      ) : null}

      {issued.map((i) => (
        <div key={i.id} className="flex flex-col gap-2.5 rounded-[10px] border border-line p-3.5">
          <p className="text-[13px] font-semibold">Code for {i.name}</p>
          <p id={`outbound-code-${i.id}`} tabIndex={-1}
            className="w-fit rounded-md font-mono text-3xl leading-tight font-bold tracking-[0.12em] tabular-nums outline-none">
            {i.code}
          </p>
          <p className="text-[13px] text-slate">Type this into the worker within 5 minutes. It is shown once.</p>
          <div className="flex flex-wrap items-center gap-2">
            <Button size="sm" onClick={() => void copyCode(i)}>{copiedId === i.id ? "Copied" : "Copy code"}</Button>
            <Button size="sm" onClick={() => setIssued((current) => current.filter((x) => x.id !== i.id))}>Dismiss</Button>
          </div>
          {copyNote && copiedId !== i.id ? <p role="status" className="text-[13px] text-warn">{copyNote}</p> : null}
        </div>
      ))}
    </section>
  );
}
