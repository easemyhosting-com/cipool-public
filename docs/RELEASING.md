# CIPool v1.0 release checklist

**Decision: hold.** This is the proposed acceptance scope for one trusted operator sharing capacity across
opted-in private repositories. The first deployment to validate has two one-slot Kubernetes namespace
workers. Rootless Linux Docker is the second supported worker target. Test each profile independently.
A Compose controller can manage either. Use the dashboard for setup and the CLI for recovery.

## Release boundary

The operator must be able to admit a repository safely, explain where its next job will run, measure
what the pool saved and get back to hosted execution after a failure. The five rows below define the
release. The [catalog](FEATURES.md) and [journeys](USER_JOURNEYS.md) include longer-term designs.
Only the outcomes named here are required. A newly confirmed safety defect on a supported path blocks
release. Other additions need a separate scope decision.

| Gate | Required evidence for a pass | Current evidence and next action |
| --- | --- | --- |
| 1. Admission and isolation | On each profile verify billing and App scope, private state, authenticated remote access, worker identity, digest, resource limits, deadline and egress. Reject stale workflow scope, untrusted events, unknown registrations and unavailable credentials before provisioning. Demonstrate a trusted job and cleanup. | **Open.** Earlier Kubernetes jobs ran. Repeat on the candidate. Verify rootless Docker end to end, including SSH host keys, daemon replacement and refusal of the wrong daemon. |
| 2. Scheduling and recovery | Complete the private fixture, fair sharing, busy restart, active drain and delayed-write rows in the [deployment checklist](ROADMAP.md#deployment-verification-checklist). Verify failed launch backoff, stuck alerts and reconciliation before slot reuse. Observe a new hosted job after fallback. | **Open.** Rehearsed offline. Resolve stale queue reporting before using queue counts as demand evidence. Use two private repositories, two eligible one-slot workers and a bounded rollback window. 2026-12-21: a deployed controller restarted with one Kubernetes runner busy, returned to live mode without operator action and made no routing change. The busy worker's probe passed, so deferral was not exercised. |
| 3. Usage and savings | Complete ledger backfill, dashboard parity and monthly reconciliation from the same checklist. Explain each discrepancy by job, billing period, rate, rounding or allowance. Verify reserve and rollover decisions. Missing coverage or unexplained differences keep this open. | **Open.** The [January check](ROADMAP.md#deployment-evidence-2027-01-01) found matching API totals. A December billing difference remains unexplained. Verify the rendered estimates, backfill and a full billing month. |
| 4. Installation and recovery | One independent operator follows [onboarding](ONBOARDING.md) on a clean host. Demonstrate a private backup, failed upgrade, rollback, dry restore, credential replacement and a safe response to suspected compromise. Account for every active job and unresolved write. | **Open.** Local restore tests cover saved approvals and pending retries. The clean-host and incident drills remain. |
| 5. Reproducible release | Complete the candidate checks below for the exact source and images being shipped. | **Open.** Record the candidate only after the safety prerequisites are met. |

For each row keep a private record of the candidate revision, image digests, profile, operator, UTC window,
expected result, actual observations, unresolved differences and rollback outcome. Use **blocked** for
missing access, **inconclusive** for incomplete observations and **failed** for a contradicted expectation.
Record a pass only with reproducible evidence. Publish a sanitized summary and date in the roadmap.
Repeat affected checks when code, credentials, policy, image or worker identity changes.

## Choosing low-cost capacity

Prefer existing, approved capacity with no incremental charge for routine, portable jobs. Keep
latency-sensitive jobs hosted when the extra wait outweighs the estimated saving. Check the
[comparison basis](REFERENCE.md#what-the-pool-costs-in-time-and-saves-in-money) and sample sizes first.
A longer run on the pool can make an unmatched job look more valuable than it is.

| Resource | Decision for v1.0 |
| --- | --- |
| Existing K3s namespace | Use the Kubernetes profile. Verify quota, isolation and cleanup on the actual cluster. |
| Existing Linux Docker host | Use a dedicated rootless worker after its own approval. Never mount a host Docker socket in a job. |
| Free or credit-backed VPS | Reuse one of those profiles. Check provider permission for CI, CPU limits, transfer and storage charges, credit expiry and reclaim conditions. Start with one slot, restrict repository access and rehearse loss of the host. |
| Managed cache, database or message service | No runner capacity. A new external dependency would also need a data-handling and failure review. |

Worker class expresses availability. Within compatible, permitted workers with free slots and sufficient
headroom, the dispatcher prefers `always_on` over `opportunistic`. Use the latter for reclaimable hosts.
There is no price comparison between workers. Keep billable overflow capacity out of automatic placement
unless its cost is approved. Hosted fallback for future jobs still follows the
[routing policy](REFERENCE.md#routing-settings). A new provider does not add a release gate.

## Security decisions before a live drill

Start in dry run. Resolve the [Phase 0 findings](ROADMAP.md#phase-0-prepare-a-safe-dry-run-and-fix-confirmed-failures)
for the selected path before a canary. Record a tested control for each applicable P0 risk, including
manual controls where the catalog permits them. Keep the canary blocked if the control is missing.
Follow the [canary procedure](guides/going-live.md) with explicit owner approval and an assigned recovery operator.

- Review all workflows, refs and registrations that can match the labels. GitHub chooses assignments.
  An unexpected runner or an unreviewed revision stops the exercise. Drain and investigate any exposed capacity.
  Workflow lint alone cannot establish the boundary.
- Verify a pinned non-root image, JIT input through stdin, CPU, memory, PID and scratch limits,
  and denied access to sibling jobs, host, LAN, metadata and tailnet services, including applicable IPv6.
  Verify namespace admission and the egress gate on Kubernetes. Check the bound Unix socket and daemon ID on Docker.
- Retain a private record of approvals and mutation outcomes. Keep secrets, raw logs and inventory out of Git.
  Preserve operator overrides and reconcile ambiguous writes before retrying. Follow the
  [rollback procedure](guides/rollback-and-drain.md) if any identity, access or isolation check changes.

## Restore drill

Run the local rehearsal from the checkout with the project dependencies installed.

```sh
python -m unittest discover -s tests -p 'test_restore_rehearsal.py' -v
```

It uses synthetic SQLite state and starts no controller loops. For a clean-host exercise:

1. Drain, account for existing runners and return to dry mode. Stop the controller and its supervisor.
   Keep the old instance fenced off throughout. Record the version, policy and any unresolved operations privately.
2. Use SQLite's backup API for a consistent snapshot. Keep a protected, encrypted recovery copy apart
   from credentials and configuration. Include the matching release and configuration versions in the recovery record.
   Never copy just the database file from a running WAL database.
3. On an isolated host with no worker or GitHub connectivity, restore to a **new** owner-only directory
   and file (0700 and 0600). Verify SQLite integrity. Before starting any service, run
   `cipool --db /path/to/restored.db mode dry` on the working copy. This opens the database and can migrate it.
   Keep the original snapshot untouched. A restored approval or pending retry could otherwise reactivate live mode.
4. Verify policy, reservations and outstanding routing writes against the recovery record. Dry mode preserves
   admissions and does not cancel existing work. Reconcile external state separately before reconnecting.
   On failure discard the isolated working copy and repeat from the original snapshot with the previous release.
5. Restore credentials separately from their protected source. Verify one controller only, dry status, current
   repository and worker scope, fresh readiness and hosted fallback. Require new approval before returning to live.

## Candidate checks

- [ ] Gates 1–4 have dated passes. Review [threats](security/THREAT_MODEL.md), dependencies, images and
      outstanding incidents. Resolve critical findings and every defect that can bypass a supported safety boundary.
- [ ] Match version, changelog, source revision and proposed tag. Verify CI, independent review and repository hygiene.
- [ ] Verify [controller](DOCKER.md#published-image) and runner provenance, signer, SBOM, digest and
      supported runner version. Smoke-test each published architecture, install and rollback using those exact artifacts.
- [ ] Obtain release approval. Publish the verified version and notes, check documentation and artifact availability,
      then record the final decision. A failed publication keeps the release open.

## Design constraints for fixes

Keep the [existing boundaries](ARCHITECTURE.md) when closing a gate. Check each change against the
failure it addresses and retain an offline regression test.

| Decision | Owner | Test before extending |
| --- | --- | --- |
| Admit live work | Shared live gate used by CLI, dashboard and startup | The same missing evidence blocks each entry point. No adapter can approve itself. |
| Choose eligible capacity | Controller queue and placement policy | With identical demand, constraints and capacity, a different executor must respect the same priority, caps and drain state. GitHub owns final assignment. |
| Run and remove one job | `WorkerBackend` implementation | Test identity, bounded calls, stdin delivery and confirmed cleanup with an injected command runner. Unknown cleanup retains the slot. |
| Account for work | SQLite ledger and comparison logic | Repeated scans leave totals stable. CLI and dashboard agree for the same scope and window. An unavailable optional reporter cannot change routing. |

## What can wait

Keep existing CLI paths and deployment options available. Podman live certification, native Windows clients,
additional account types, mixed-trust tenants, HA, VM execution, adaptive placement, automated job replay,
new integrations and expanding static checks across the entire repository are outside this release.
The [architecture](ARCHITECTURE.md#worker-backends) keeps one queue and one admission decision.
Future backends implement the worker contract and prove equivalent isolation before they receive work.
