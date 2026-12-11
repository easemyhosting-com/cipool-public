"use client";
import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/Button";
import { INPUT } from "@/components/Operations";
import { Banner } from "@/components/PageHeader";
import { api, ApiError } from "@/lib/api";
import {
  CollaboratorRoleSchema, UNCONFIRMED_INVITATION_RESULT, UnconfirmedInvitationSchema, type CollaboratorRole,
  type InvitationCandidates, type InvitationPreview, type InvitationResults, type UnconfirmedInvitation,
} from "@/lib/collaborator-invitations";

type Step =
  | { kind: "closed"; restoreFocus?: true }
  | { kind: "select"; candidates: InvitationCandidates }
  | { kind: "review"; approved: InvitationPreview; cancelRequested?: boolean }
  | { kind: "submitted"; approved: InvitationPreview }
  | { kind: "results"; approved: InvitationPreview; report: InvitationResults };

const ROLE_LABEL = { read: "Read", write: "Write" };
const OUTCOME_LABEL = {
  invited: "Invited, awaiting acceptance", granted: "Access granted", failed: "Failed", unconfirmed: "Unconfirmed",
  skipped: "Skipped",
};
const UNCONFIRMED_SESSION_KEY = "cipool.unconfirmedCollaboratorInvitation";

function newBatchId() {
  return globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

function readUnconfirmed(): UnconfirmedInvitation | undefined {
  try {
    const raw = window.sessionStorage.getItem(UNCONFIRMED_SESSION_KEY);
    if (!raw) return undefined;
    const parsed = UnconfirmedInvitationSchema.safeParse(JSON.parse(raw));
    if (!parsed.success) return undefined;
    if (parsed.data.batchId) return parsed.data as UnconfirmedInvitation;
    const migrated = { ...parsed.data, batchId: newBatchId() };
    try {
      window.sessionStorage.setItem(UNCONFIRMED_SESSION_KEY, JSON.stringify(migrated));
    } catch {
      // Still show the valid legacy warning if storage became unavailable during migration.
    }
    return migrated;
  } catch {
    return undefined;
  }
}

function saveUnconfirmed(record: UnconfirmedInvitation) {
  try {
    const current = readUnconfirmed();
    if (current && current.batchId !== record.batchId) return false;
    window.sessionStorage.setItem(UNCONFIRMED_SESSION_KEY, JSON.stringify(record));
    return true;
  } catch {
    // Keep the in-memory warning if browser storage is unavailable.
    return false;
  }
}

function clearUnconfirmed(batchId: string) {
  try {
    if (readUnconfirmed()?.batchId !== batchId) return false;
    window.sessionStorage.removeItem(UNCONFIRMED_SESSION_KEY);
    return true;
  } catch {
    // Acknowledgement still clears the in-memory warning if browser storage is unavailable.
    return false;
  }
}

export function CollaboratorInvitations({ accountConfigured = true }: { accountConfigured?: boolean }) {
  const [step, setStep] = useState<Step>({ kind: "closed" });
  const [roles, setRoles] = useState<Record<string, CollaboratorRole>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [unconfirmed, setUnconfirmed] = useState<UnconfirmedInvitation>();
  const [notice, setNotice] = useState("");
  const panel = useRef<HTMLElement>(null);
  const panelHeading = useRef<HTMLHeadingElement>(null);
  const startAnother = useRef<HTMLButtonElement>(null);
  const acknowledged = useRef(false);
  const chooseRepositories = useRef<HTMLButtonElement>(null);
  const selectHeading = useRef<HTMLHeadingElement>(null);
  const reviewHeading = useRef<HTMLHeadingElement>(null);
  const resultsHeading = useRef<HTMLHeadingElement>(null);
  const failedSubmission = step.kind === "submitted" && !busy && error !== "";
  const restoreChooseFocus = step.kind === "closed" && step.restoreFocus && !busy;

  useEffect(() => {
    const recovered = readUnconfirmed();
    if (recovered) setUnconfirmed(recovered);
  }, []);

  useEffect(() => {
    const section = panel.current;
    const active = document.activeElement;
    if (!section || (active !== document.body && !section.contains(active))) return;
    if (step.kind === "select") selectHeading.current?.focus();
    if (step.kind === "review" || step.kind === "submitted") reviewHeading.current?.focus();
    if (step.kind === "results") resultsHeading.current?.focus();
  }, [step.kind, failedSubmission]);

  useEffect(() => {
    const section = panel.current;
    const active = document.activeElement;
    if (!restoreChooseFocus || !section || (active !== document.body && !section.contains(active))) return;
    chooseRepositories.current?.focus();
  }, [restoreChooseFocus]);

  useEffect(() => {
    if (!acknowledged.current || unconfirmed) return;
    acknowledged.current = false;
    const next = startAnother.current;
    if (next && !next.disabled) next.focus();
    else panelHeading.current?.focus();
  }, [unconfirmed]);

  async function run(work: () => Promise<void>, applying?: UnconfirmedInvitation & { batchId: string }) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await work();
    } catch (caught) {
      if (caught instanceof ApiError) {
        if (applying) clearUnconfirmed(applying.batchId);
        setError(caught.message);
      } else {
        if (applying) {
          // The batch record was written before the request. Keep it only if this attempt still owns the key.
          const existing = readUnconfirmed();
          if (!existing || existing.batchId === applying.batchId) {
            saveUnconfirmed(applying);
            setUnconfirmed(applying);
          }
        }
        else setError("Could not complete the request. Try again.");
      }
    } finally {
      setBusy(false);
    }
  }

  function open() {
    setRoles({});
    setBusy(true);
    setError("");
    setNotice("");
    void api.invitationCandidates().then((candidates) => {
      setStep({ kind: "select", candidates });
    }).catch((caught: unknown) => {
      setError(caught instanceof ApiError ? caught.message : "Could not complete the request. Try again.");
    }).finally(() => setBusy(false));
  }

  const holdsBatch = step.kind === "submitted" || step.kind === "results";
  if (!accountConfigured && !holdsBatch && !unconfirmed) return null;

  const newBatchDisabled = busy || !!unconfirmed || !accountConfigured;
  let content;
  if (step.kind === "select") {
    const { candidates } = step;
    const count = Object.keys(roles).length;
    content = (
      <>
        <h3 ref={selectHeading} tabIndex={-1}>Choose repositories</h3>
        <p>Choose a role to grant on each repository to <strong>{candidates.recipient}</strong>.</p>
        <p>Personal repositories support Write only. CIPool checks each repository owner type during preview.</p>
        {candidates.repositories.length ? (
          <div className="grid max-h-72 gap-2 overflow-y-auto">
            {candidates.repositories.map(({ repo, roles: availableRoles }) => (
              <label className="grid items-center gap-1 sm:grid-cols-[1fr_10rem]" key={repo}>
                <span className="break-all">{repo}</span>
                <select className={INPUT} value={roles[repo] ?? ""} disabled={busy} onChange={(event) => {
                  const role = CollaboratorRoleSchema.safeParse(event.target.value);
                  setError("");
                  setRoles((previous) => {
                    const next = { ...previous };
                    if (role.success) next[repo] = role.data;
                    else delete next[repo];
                    return next;
                  });
                }}>
                  <option value="">Skip</option>
                  {availableRoles.map((role) => <option key={role} value={role}>{ROLE_LABEL[role]}</option>)}
                </select>
              </label>
            ))}
          </div>
        ) : <p>No admitted private repositories are available for invitations.</p>}
        {count > candidates.max_grants ? <p>Select up to {candidates.max_grants} repositories per batch.</p> : null}
        <div className="flex flex-wrap gap-2">
          <Button size="sm" disabled={busy || count === 0 || count > candidates.max_grants} onClick={() => void run(async () => {
            const grants = candidates.repositories.flatMap(({ repo, github_id }) => roles[repo] ? [{ repo, github_id, role: roles[repo] }] : []);
            setStep({ kind: "review", approved: await api.previewInvitations(grants) });
          })}>Preview invitations</Button>
          <Button size="sm" disabled={busy} onClick={() => {
            setStep({ kind: "closed", restoreFocus: true });
            setError("");
          }}>Cancel</Button>
        </div>
      </>
    );
  } else if (step.kind === "review" || step.kind === "submitted") {
    const { approved } = step;
    content = (
      <>
        {step.kind === "review" ? (
          <>
            <h3 ref={reviewHeading} tabIndex={-1}>
              Review the GitHub access changes for <strong>{approved.recipient}</strong>.
            </h3>
            <p>Approving this plan writes to GitHub even in dry run.</p>
            <p>GitHub may create a pending invitation, or grant access immediately to a member of a selected repository's organization or an Enterprise Managed User in the same enterprise.</p>
          </>
        ) : (
          <h3 ref={reviewHeading} tabIndex={-1}>
            Reviewed GitHub access changes for <strong>{approved.recipient}</strong>.
          </h3>
        )}
        <ul className="grid gap-1 break-all">
          {approved.grants.map(({ repo, role }) => <li key={repo}>{repo} · {ROLE_LABEL[role]}</li>)}
        </ul>
        {step.kind === "review" ? (
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="primary" disabled={busy || step.cancelRequested} onClick={() => {
              const batchId = newBatchId();
              const submittedRecord = {
                batchId, recipient: approved.recipient, repositories: approved.grants.map(({ repo }) => repo),
              };
              void run(async () => {
                setStep({ kind: "submitted", approved });
                saveUnconfirmed(submittedRecord);
                const report = await api.applyInvitations(approved);
                const repositories = report.results.filter(({ outcome }) => outcome === "unconfirmed").map(({ repo }) => repo);
                if (repositories.length) {
                  const record = { batchId, recipient: approved.recipient, repositories };
                  const saved = saveUnconfirmed(record);
                  const current = readUnconfirmed();
                  if (saved || !current || current.batchId === batchId) setUnconfirmed(record);
                } else if (clearUnconfirmed(batchId)) setUnconfirmed(undefined);
                setStep({ kind: "results", approved, report });
              }, submittedRecord);
            }}>Send invitations</Button>
            <Button size="sm" disabled={busy} onClick={() => void run(async () => {
              setStep({ ...step, cancelRequested: true });
              try {
                await api.cancelInvitations(approved.preview);
              } catch (caught) {
                // A controller 409 with a JSON error means the preview was already consumed or expired.
                // A network failure is not a 409, so it leaves the review and Cancel available for a retry.
                const previewGone = caught instanceof ApiError && caught.status === 409 && typeof caught.body === "object"
                  && caught.body !== null && "error" in caught.body;
                if (!previewGone) throw caught;
                // The controller has confirmed the review is gone, so clear it before the candidate refetch.
                // If that refetch fails, the closed step offers Choose repositories, which retries only the refetch.
                setRoles({});
                setStep({ kind: "closed", restoreFocus: true });
                const candidates = await api.invitationCandidates();
                setStep({ kind: "select", candidates });
                setNotice("This review is no longer available. Choose repositories again.");
                return;
              }
              setStep({ kind: "closed", restoreFocus: true });
              setNotice("Canceled. No invitations sent.");
            })}>Cancel</Button>
          </div>
        ) : <Button ref={startAnother} size="sm" disabled={newBatchDisabled} onClick={open}>Start another invitation batch</Button>}
      </>
    );
  } else if (step.kind === "results") {
    content = (
      <>
        <h3 ref={resultsHeading} tabIndex={-1}>
          GitHub access results for <strong>{step.approved.recipient}</strong>.
        </h3>
        <ul aria-label="Invitation results" className="grid gap-1 break-all">
          {step.report.results.map((result) => (
            <li key={result.repo}>
              {result.repo} · {ROLE_LABEL[result.role]} · {OUTCOME_LABEL[result.outcome]}
              {result.outcome === "invited" ? ` (#${result.invitation})` : result.outcome === "granted" ? "" : ` · ${result.detail}`}
            </li>
          ))}
        </ul>
        <Button ref={startAnother} size="sm" disabled={newBatchDisabled} onClick={open}>Start another invitation batch</Button>
      </>
    );
  } else {
    content = <Button ref={chooseRepositories} size="sm" disabled={newBatchDisabled} onClick={open}>Choose repositories</Button>;
  }

  return (
    <section ref={panel} aria-labelledby="collaborator-invitations" className="grid gap-3 rounded-lg border border-line p-4 text-sm">
      <div className="grid gap-1">
        <h2 ref={panelHeading} tabIndex={-1} id="collaborator-invitations" className="text-base font-semibold">Collaborator invitations</h2>
        <p className="text-slate">Optional GitHub access for the configured main account. Some recipients must accept an invitation in GitHub; organization members and same-enterprise Enterprise Managed Users can receive access directly.</p>
      </div>
      <div className="grid justify-items-start gap-3">
        {accountConfigured || holdsBatch ? content : null}
        {busy ? <p role="status">Working…</p> : null}
        {notice ? <p role="status">{notice}</p> : null}
      </div>
      {unconfirmed ? (
        <div className="grid justify-items-start gap-2">
          <Banner tone="error">
            <p>{UNCONFIRMED_INVITATION_RESULT}</p>
            <p>Recipient: {unconfirmed.recipient}</p>
            <ul aria-label="Repositories to check" className="break-all">
              {unconfirmed.repositories.map((repo) => <li key={repo}>{repo}</li>)}
            </ul>
          </Banner>
          <Button size="sm" onClick={() => {
            acknowledged.current = true;
            clearUnconfirmed(unconfirmed.batchId ?? "");
            setUnconfirmed(undefined);
          }}>Acknowledge unconfirmed result</Button>
        </div>
      ) : null}
      {error ? <Banner tone="error">{error}</Banner> : null}
    </section>
  );
}
