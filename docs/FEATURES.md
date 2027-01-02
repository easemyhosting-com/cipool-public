# CIPool features

**Planning catalog, 2026-12-05.** Baseline: public `main` at `574a853` (`b2b2759` before the 2026-12-15 history rewrite). Order of work: [ROADMAP.md](ROADMAP.md). Why each feature matters: [USER_JOURNEYS.md](USER_JOURNEYS.md).

- **Epics.** Use F01–F25 as stable outcome IDs.
- **Child items.** Child IDs preserve the review backlog. Size and acceptance are provisional. Open issues only for agreed work in the current phase.

## v1.0 scope

Use the [five release gates](RELEASING.md) to decide what blocks v1.0. Each row selects outcomes
from the catalog. An epic can retain follow-ups after its release requirement passes.

| Gate | Catalog scope |
| --- | --- |
| 1. Admission and isolation | F01, F03–F06, F08–F12, F14, F17. Include the Kubernetes profile, scoped access, workflow review, runner identity and mutation evidence. |
| 2. Scheduling and recovery | F07, F08, F13, F18. Verify shared slots, deadlines, offboarding and fallback with the current queue. |
| 3. Usage and savings | F15. Reconcile observed usage and explain the estimate for the supported jobs. Forecasting and notifications can wait. |
| 4. Installation and recovery | F01, F03, F12, F16, F19. One outside installation, restore, rollback and incident response. |
| 5. Reproducible release | F02. Verify the exact published artifacts and installation instructions. |

F20–F25 remain conditional. New adapters and reporting integrations must preserve standalone operation.

## How to read it

- **Epic line:** kind · priority · phase · journeys. Kind is *fix* (a confirmed defect), *extend* (a working baseline exists), *verify* (prove the supported path on real services) or *explore* (needs evidence before any building).
- **Child priority.** P0: the canary requires the capability or an explicit scoped acceptance check covering the risk. P1: dependable daily use, and before inviting other operators. P2: after the core is solid. P3: only if the project grows.
- **Size.** S: up to a day. M: 2-4 days. L: 1-2 weeks. Sizes include tests, docs and the real-world check.
- **Status.** BUG: defect confirmed in code, with main findings in the [roadmap](ROADMAP.md#security-and-reliability-findings). NEW, PARTIAL and VERIFY distinguish absent, incomplete and acceptance-only work. IMPLEMENTED means the current code contains the change and the listed evidence records its test scope. MAINT is routine maintenance. CONDITIONAL needs a demonstrated reason before it is scheduled.
- **Done states.** *Prepared* means merged with tests and docs. *Operator-verified* means the required journey ran on real services, recorded separately from simulation.

## Rules for whoever builds these

1. Read `AGENTS.md`, `docs/ARCHITECTURE.md` and `docs/security/THREAT_MODEL.md` first. Update them in the same PR when components, trust boundaries or integrations change.
2. Use the acceptance checks to reproduce the failure or establish the current behavior before changing it.
3. Protect credentials from argv, container configuration, logs and SQLite. JIT enters on stdin. The current wrapper passes it to the listener through its process environment, with documented same-user and runner state exposure. Track that residual boundary explicitly.
4. Preview changes to routing and worker admission where the operator needs to see the effect. Dry mode makes no automatic routing writes or launches.
5. Never edit workflows or delete unknown runners automatically. Job replay is off by default; RTE-03 may be considered only as an explicit opt-in exception for eligible non-deploy jobs after its acceptance checks pass. Propose other recovery actions, then let the operator act.
6. Typed confirmation shows intent. It does not authenticate the caller. Re-authenticate where an identity exists.
7. A check proves only what it checks. A connection check proves reachability, not trust. A build smoke test is not a verified published artifact.

## Already built (do not rebuild)

- **Controller and routing:** one Python controller with SQLite and polling. An operator-owned GitHub App with installation tokens and per-account billing sign-in. JIT runners with the config passed on stdin. Repository-level `CI_RUNNER` routing with reserve, hysteresis and month rollover. A usage ledger and recommendations.
- **Workers:** Docker and Podman, local or over SSH, and Kubernetes namespace workers. A worker bootstrap with a dedicated `cipool` login and opt-in rootless mode. Tailscale discovery.
- **Dashboard:** loopback-only, with Host/Origin/header checks and an optional oauth2-proxy.
- **Admission and dispatch:** private-only admission, with visibility and GitHub ID rechecked at discovery, before each spawn and before each variable write. Exclusion of fork and untrusted events. Atomic slot reservation. Worker allow-lists, priority per profile, repository, pull request and job, worker choices, per-job runner labels and drain.
- **Hardening:** a digest-pinned, non-root runner image. A Kubernetes admission policy that blocks token, Secret and ServiceAccount use. Opt-in read-only root and egress NetworkPolicy. An in-process watchdog for hung loops. The `cipool workflow lint/patch` routing helper.
- **Project:** CI with every action SHA-pinned, CodeQL, dependency review and Dependabot.

---

## Phase 0 and 1 epics (first release and the canary)

### F01 · First-run dashboard
*verify/extend · P0 · Phase 0 in parallel · J-01, J-02*
A fresh operator gets from nothing to a verified dry run, and every failure says what to do next.
**Complete when:** a fresh controller completes App creation through the public HTTPS callback, the protected save, installation, repository access, a separate billing status, one worker check and a dry-run preview on real GitHub. It also recovers from cancelled or denied consent and timed-out checks, on desktop, phone and keyboard.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| DX-01 | First-run walkthrough on real services | P0 | M | VERIFY | Each step is recorded as real-service evidence, separately from simulation |
| CRED-06 | Explain App visibility and select it deliberately. Private is the safe default; public supports cross-account installation | P1 | S | DONE | Both visibility choices reach the manifest, and the UI explains that each account owner separately selects repository scope |
| DX-03 | Newcomer docs: hardware compatibility table, "worker goes offline" FAQ, recovery page | P1 | S | NEW | The pages exist and are linked from the README |
| DX-07 | `cipool demo` on fixtures with no GitHub account | P2 | S | PARTIAL | The dashboard runs on fixtures only |

### F02 · Release artifacts, version currency and test fixtures
*verify/extend · P0 · Phase 0 · J-32, J-38, J-39*
What operators pull is current, identified and checkable.
**Complete when:** published controller and runner digests are verified independently (architecture, signer, workflow identity, SBOM). The operator can identify the published runner version and see applicable end-of-life evidence before use. Contributors can run the whole suite without credentials or root.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| SUP-01 | Check the pinned runner and published digest against GitHub’s registration and job-execution support windows | P0 | M | PARTIAL | Use the applicable upstream end-of-life schedule. The weekly update check reports stale or unknown support separately. Current source pin matches latest queried upstream |
| SUP-02 | Update the three Tailscale pins when the maintained release and backend profiles are verified | P2 | S | PARTIAL | The Dockerfile CLI and Docker Compose and Kubernetes sidecars use the same pinned 1.106.6 digest, enforced by a static test and CI image build/smoke check. Live reconnect, peer compatibility and hybrid negotiation still need verification on both endpoints |
| FIX-13 | Runner-image tests work under euid 0 without weakening the production root refusal; fix the stale `server.py` docstring | P2 | S | BUG | The suite passes as root and as non-root |
| SUP-03 | Verify provenance of the exact selected digest before the canary. Automate verification when this workflow is proven | P0 | M | PARTIAL | Confirm expected signer/workflow identity, digest and architecture. Reject mismatches in the supported verification path |
| SUP-04 | Image vulnerability scan in CI | P1 | S | NEW | A seeded high finding fails the build |
| SUP-05 | Signed controller releases with SBOM and verification steps | P1 | M | PARTIAL | A tagged release verifies with the documented command |
| HW-03 | Optional fuller "parity" runner image for workflows that expect `ubuntu-latest` tools | P1 | L | NEW | Common setup actions pass on x64 and arm64. Rebuilt through SUP-01 |
| CTL-06 | Backend contract test suite plus fake GitHub and worker fixtures | P1 | M | NEW | A new backend proves itself with no credentials |
| SUP-06 | Keep actions SHA-pinned; add Scorecard | P2 | S | PARTIAL | Scorecard runs in CI. A pin check fails on a tag ref |
| CTL-07 | Replay sanitized recorded GitHub responses in CI | P2 | M | NEW | Billing, jobs, JIT and variables are covered |

### F03 · Private state directory and SQLite files
*fix · P1 · Phase 0 · J-01, J-33*
**Complete when:** app-owned state is 0700 and files are 0600, including WAL, SHM and backups. New default state is created privately; existing directories, databases and mounts are left unchanged and need operator permission review. Named volumes and PVCs keep their intended ownership.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| FIX-09 | Create app-owned state privately on fresh installs | P1 | S | IMPLEMENTED | Local fixtures under umask 022 verify directory, database and sidecar permissions. Existing storage permissions require operator review. |

### F04 · SSH endpoint and safe defaults
*fix · P1 · Phase 0 · J-03*
**Complete when:** the pre-check resolves the real endpoint (aliases, non-default ports), and the controller disables SSH forwarding and interactive authentication for its worker connection. Alias and custom-port behavior is covered by simulated checks; real host and proxy verification remains open.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| FIX-10 | Use the actual SSH command for preflight with safe client options | P1 | S | IMPLEMENTED | Simulated checks cover aliases, connection and authentication errors, and client options. Real host and proxy verification remains open. |
| PQ-01 | `doctor` reports negotiated SSH key exchange; optional pin of post-quantum hybrids | P2 | S | NEW | A classical-only peer shows a warning |

### F05 · Collaborator permission scope
*fix · P0 · Phase 0 · J-29*
**Complete when:** collaboration is optional and separate from setup. The operator selects the exact repositories and roles before approval and sees each invitation outcome. GitHub shows pending invitations and current access. Controller-wide mutation auditing is tracked in F14.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| FIX-05 | Preview and confirm explicit roles on selected admitted private repositories | P0 | M | IMPLEMENTED | Simulated CLI, API and dashboard checks cover exclusion, scope recheck, cancellation, response identity, apply timeout, direct grants, drain and per-repository results. Review fixes add owner-type discovery fallback, post-read repository identity confirmation, incomplete-success rejection, conservative handling of truncated responses, and UI focus/warning handling. The 2026-12-11 review also bounds final checks by the send reserve, lets unrelated credentials continue after a rate limit, checks SQLite guard deadlines after lock acquisition, caps response bodies at 8 MiB, requires complete chunk trailers, and scopes stored unconfirmed records to their batch. Follow-up simulated coverage includes malformed owner metadata, organization allowance initialization, setup-worker saturation, truncated invitation framing, oversized responses, and stale dashboard completions. The dashboard retains only the recipient and affected repositories plus an opaque batch ID in same-tab session storage until acknowledgement after an unconfirmed result; it never stores the preview token. Batches allow up to five repositories, with direct-grant confirmation reads included in the 115-second maximum. Recipients accept pending invitations; organization members and Enterprise Managed Users in the same enterprise may get direct access. A disposable GitHub fixture must verify recipient, repository and exact role for invitations and direct grants, organization permission responses, managed-user lookup and App permissions. |

### F06 · Admission and readiness profile
*fix/extend · P0 · Phase 0-1 · J-01, J-08*
The CLI reports scoped readiness evidence. Settings, the API, CLI and startup share the live decision for the configured repositories and their approved workers: rootless Linux Docker workers or Kubernetes namespaces, one or several.
**Complete when:** live mode is refused on the server unless image, runtime, isolation, workflow, credential, billing and reachability checks pass. Each result shows separately with how to fix it. The first container canary requires verified rootless Linux and the approved profile. Keep exceptions out of this acceptance path.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| FIX-06 | Enforce scoped readiness and live intent | P0 | M | IMPLEMENTED · SIMULATED | API, CLI and startup require all scoped checks and explicit confirmation. Startup verifies saved approval and falls back to dry run if blocked. Kubernetes workers have a `kubernetes-namespace` profile (access, admission, image pull and egress from a probe pod), verified on two real K3s workers (2026-12-14). `[readiness] workers` admits several workers (verified with two) and `[readiness] repositories` several repositories (simulated only). The Docker profile checks registry pull by digest on the verified daemon, checked on a disposable local daemon. A changed `[runner]` waits for approval while the approved settings stay in use (seen on a live deployment on 2026-12-24, where the new settings were then approved without leaving live mode). Dry mode and manual rollback remain accessible |
| CTL-02 | Reuse existing checks in a readiness report, callable by the CLI | P0 | M | SIMULATED | `cipool readiness` reports App and repository access, rootless mode, egress, disk, cached image version and pull evidence, host keys, permissions, Tailscale version and the `gh` fallback. The opt-in egress check reports evidence by destination and IP version. A Docker worker's registry pull is checked with the full probe and still needs verification on the selected worker |
| ISO-03 | Egress and isolation probe from a throwaway container | P0 | S | SIMULATED | From the cached runner image, public TLS passes and approved tailnet, LAN, metadata, sibling and worker-host TCP endpoints are unreachable, including applicable IPv6 paths. Any reachable prohibited endpoint fails readiness. Verify on a real worker |
| ISO-04 | Verify rootless admission for the initial Linux profile | P0 | S+check | SIMULATED | A rootful or unknown worker fails that canary profile; only a fresh rootless Linux Docker daemon probe passes. Approval binds the socket and daemon ID. Launch and cleanup recheck rootless mode and identity. Two real workers passed admission ([evidence](ROADMAP.md#first-amd64-worker-2026-12-23)); refusing a replaced daemon or changed context is simulated only |

### F07 · Launch outcome and crash reconciliation
*fix · P0 · Phase 0 · J-16, J-17*
**Complete when:** launching, registered, unknown and failed are tracked states. A delayed launch failure shows within one tick. Retries back off with a cap, with one deduplicated alert per failure streak. Runtime and GitHub state are confirmed before a runner is destroyed or duplicated after a lost connection. FIX-01 now records delayed attach failures with simulated coverage; real worker/GitHub behavior and the remaining lifecycle work are open. FIX-12 implements the default local, report-only stuck-runner alert.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| FIX-01 | Capture delayed launch outcomes with fixed diagnostics and backoff. Ignore raw output by default | P0 | M | SIMULATED · MERGED · REVIEW FOLLOW-UPS TRACKED | Synthetic subprocess and simulated GitHub/runtime checks verify a delayed failure alert, capped backoff, and runtime/GitHub reconciliation before cleanup or duplicate placement. A launch window is written on the runner row before any GitHub or runtime call; cleanup and the CLI unblock refuse while it is open. A runner that never launched does not cover queued demand but keeps its slot. Real worker behavior remains unverified |
| FIX-03 | Separate unknown identity from occupied capacity. Reconcile known orphans and surface unknown ones | P0 | M | BUG | A known orphan releases its slot only after verified cleanup. Unknown workload occupancy is visible and remains reserved or quarantined until resolved |
| FIX-12 | Default to report-only stuck-runner alerts | P0 | S | IMPLEMENTED | Simulated repeated health passes emit one deduplicated local alert and leave the worker and runner untouched. Default alerts are not sent to ntfy; explicit health settings can retain configured notifications. Explicit off and reap modes remain available. |
| CTL-05 | Extract planner or lifecycle components only where a specific change or failure case justifies it | P2 | L | CONDITIONAL | A concrete maintenance problem is demonstrated and behavior remains covered. Keep it out of the launch fix |

### F08 · Worker deadlines, resource caps and disk
*fix/extend · P0 · Phase 0-1 · J-17, J-31*
**Complete when:** Docker and Podman enforce the configured job lifetime from GitHub's recorded start. Kubernetes still has a creation-relative pod deadline, which can include startup and reduce the available job runtime; align that backend before claiming identical deadline semantics. Effective CPU, memory, PID, swap and scratch limits are shown separately from configured ones, and a worker that can't show them is refused. Low disk pauses placement, and cleanup never touches active jobs or unrelated images.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| FIX-07 | Enforce max_job_seconds on Docker and Podman, including restarts and timed-out cleanup | P0 | M | IMPLEMENTED · SIMULATED | Fake-clock deadline, persisted deadline after restart, unreachable worker recovery and normal drain are covered. Real Docker/Podman host behavior remains unverified |
| FIX-08a | Verify effective aggregate scratch and memory constraints. Docker disk scratch has no per-mount cap | P0 | M | PARTIAL | Under the chosen runtime and memory settings, inspection and a benign load verify the intended cap. Unsupported combinations fail readiness clearly |
| FIX-08b | Default memory and CPU per slot from host capacity; swap equal to memory; `nofile`/`nproc` ulimits | P0 | M | BUG | Limits are non-zero with no config. Per-worker override works |
| ISO-05 | Free-space admission gate; bounded GC of old runner images and build cache | P1 | M | PARTIAL | A full-disk simulation pauses and recovers. Active jobs are untouched |

### F09 · Verified Kubernetes namespace profile
*verify/extend · P1 · Phase 2 · J-06*
**Complete when:** on an isolated cluster, the admission policy is bound and enforced, allowed and denied pod specs behave as designed, and a real approved job runs, attaches and is cleaned up.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| ISO-06 | Admission requires the approved registry and a digest | P1 | S | NEW | A pod with an unpinned or foreign image is rejected |

### F10 · Container network and job isolation
*extend · P0 · Phase 1 · J-03, J-08*
**Complete when:** on the first supported profile (one disposable rootless Linux worker), jobs cannot reach each other, the host, the LAN, the tailnet or the metadata address, including over IPv6. GitHub, DNS and package registries still work. The remaining shared-kernel and same-user risks are written down.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| ISO-01 | The bootstrap creates a managed runner network with inter-container traffic off | P0 | M | NEW | Two concurrent containers cannot connect. Uninstall removes the network |
| ISO-02 | Default-deny egress to RFC1918, 100.64/10, 169.254/16, the host and IPv6 equivalents; rootless-aware; rollback | P0 | L | PARTIAL | The probe (ISO-03) passes. Uninstall removes the rules |
| ISO-07 | Read-only root by default, after an image release with the symlinks | P2 | S | PARTIAL | A real checkout, setup and cache workflow passes |
| ISO-08 | Per-job network | P2 | M | NEW | No leftover networks after 50 jobs |
| ISO-10 | Optional egress allow-list proxy, audit mode then enforce | P2 | L | NEW | Audit mode logs requests. Enforce mode blocks an unlisted domain |
| ISO-15 | Spike: runner credential files and environment readable by job steps under the same UID | P3 | M | SPIKE | An ADR either shows a working separation or accepts the risk |

### F11 · Workflow policy and attestation
*extend · P0 · Phase 0-1 · J-07, J-25*
**Complete when:** routing approval is tied to a workflow revision and rechecked when it changes. Dangerous patterns and hosted-only job classes are reported (later blocked). Verify every workflow that can match the canary labels. GitHub assigns from eligible matching jobs independently of the job that triggered provisioning.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| RTE-07 | Use repository-level scope and revision attestation as a canary provisioning gate. Report high-risk workflow patterns separately | P0 | M | NEW | Known hosted-only label matches, changed scope and unresolved analysis prevent new canary provisioning. Verify an isolated GitHub fixture. Advisory lint does not govern already registered runners |
| TRU-01 | Report-only workflow security lint for high-risk patterns, pinned actions and permission scope | P0 | M | PARTIAL | Supported fixtures report findings. The operator reviews the actual canary revision and matching jobs. Any later lint enforcement needs its own contract |
| TRU-03 | Recheck approved workflow scope and revision and invalidate stale approval | P0 for canary scope, P1 for generalized scanning | M | NEW | A scope change blocks new provisioning until reviewed. Existing runners and already queued jobs have separate drain and incident steps |
| TRU-04 | Report tag-pinned actions in routed jobs; honor GitHub's dependency lockfile | P1 | M | NEW | A moved tag shows as drift |

### F12 · Credentials and restricted worker access
*fix/extend · P0 then P1 · Phase 0-2 · J-27, J-28, J-30*
**Complete when:** no broad credential is used silently. For the canary, show which approved source supplies each credential and how to revoke it. Inventory age and key rotation are further work. The selected worker scope limits credential blast radius. A forced-command agent is conditional on a measured access problem.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| FIX-04 | Use explicitly chosen credential sources. App failure must not switch identity silently | P0 | M | DONE (simulated) | Installation-scoped requests, including collaborator invitations, resolve credentials at request time and fail closed if App resolution fails when an App is configured; missing-token reads and writes, JIT and recovery are tested without network access. The `gh` path remains for account-scoped billing reads and for deployments with no App configured. Real App installation and permission behavior remains unverified |
| CRED-02 | App private key encrypted at rest (`systemd-creds` or age) | P1 | M | NEW | The key on disk is useless without the host secret |
| CRED-03 | Zero-downtime App key rotation (up to 25 keys) | P1 | M | NEW | Rehearsed on a test App. Reminder when the key passes a set age |
| CRED-05 | Tailscale kit: ACL template, tagged single-use ephemeral keys, `doctor` check | P1 | M | NEW | `doctor` fails when a worker can start connections to other tailnet nodes |
| CRED-01 | Evaluate a restricted worker command boundary if rotation and per-worker credentials leave unacceptable scope | P2 | L | CONDITIONAL | Approved worker operations work and unrelated shell/runtime operations are denied |
| CRED-10 | `cipool secrets list`: location, age, scope and last use, without values | P2 | M | NEW | It covers the App key, SSH, Tailscale, tokens and kubeconfigs |
| CRED-11 | Redaction in logs, API and exports | P2 | S | NEW | Seeded fake tokens never appear |

### F13 · Hosted fallback and recovery status
*fix/extend · P0 · Phase 0-1 · J-11, J-18, J-20, J-21, J-23*
**Complete when:** requested routing, the variable GitHub actually holds, eligible capacity and already-queued jobs are separate visible states. For the explicit disable-and-restore action, verified live authority and recorded write ownership allow the controller to restore and read back hosted routing without a second operator action. Loss of access, archive, visibility or identity change and external overrides surface as unresolved with manual recovery steps. Any later same-owner public cleanup is separate recovery, with public workloads still outside pool admission. The health gate uses capacity *this repository may use*. Reconciliation handles late writes within verified scope, and the operator can restore hosted routing with the controller off.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| FIX-02 | Implement explicit disable-and-restore for an unchanged private repo in live mode. Track actual managed writes separately from observed cache values | P0 | M | IMPLEMENTED · SIMULATED · MERGED · REVIEW FOLLOW-UPS TRACKED | Stop placements and persist pending recovery only for a recorded CIPool write; disable-and-restore commits with any in-flight routing write, and re-admission checks the reviewed repository identity, refuses while a routing cycle runs or a recovery fence is set, and clears recovery only when the repository becomes enabled, verified, private, unarchived and accessible with the same identity. Every routing write records an intent first; an interrupted, failed or unknown-outcome write is marked ambiguous and alerted, a failed retry keeps an earlier ambiguous record until a confirmed write or Confirm hosted clears it, and an ambiguous intent is never ownership evidence. No ownership baseline is stored: GitHub's write response carries no revision and a read-back cannot prove ownership, so automatic recovery is off and every recovery waits for manual confirmation. A restore with no CIPool write or an unknown outcome records a manual recovery that only Confirm hosted clears, and disable-and-restore returns 200 with `disabled` true, `recovery` "manual", a reason and a message. Fluffle reviews of 2026-12-07 (three rounds) found further launch-lifecycle cases that remain open; see the handoff. Simulated tests cover ownership, ambiguous intents, restart, late writes, identity/scope loss, changed values and dry mode; missing provenance gives explicit manual steps. After a manual restore, use Confirm hosted (`POST /api/v1/repo-confirm-hosted`, CLI `confirm-hosted`, dashboard "Confirm hosted" button; read-only on GitHub, rechecks identity when committing, does not re-admit, refuses while a fence is set) to clear a blocked recovery. Real disposable App/repository verification remains open. An absent or conflicting variable is left alone |
| RTE-02 | Distinguish eligible healthy capacity for this repo from total pool health and temporary saturation | P0 | M | IMPLEMENTED · SIMULATED | Simulated router tests prove per-repository allow-lists, disabled/draining and stale workers, required labels and capacity freshness. A healthy eligible worker remains routable while slots are saturated. A pool write chosen with allowance left is refused if the repository loses its last eligible worker before the write; the next cycle re-decides. Unknown usage holds the prior target; exhausted allowance can keep future work on the pool with an alert. Existing queued GitHub jobs are unchanged. Real multi-repository contention remains unverified |
| RTE-01 | Bound recovery and retry within recorded intent and write authority | P0 | M | IMPLEMENTED · SIMULATED · MERGED · REVIEW FOLLOW-UPS TRACKED | PATCH an existing managed variable only, using the GitHub App credential alone (never a personal token, even with a personal-token override). Automatic recovery is off (no ownership baseline is stored), so recovery waits for manual confirmation. A PATCH that may have been sent sets a fence in `recovery_write_fences` that the next cycle settles, including fences left by a stopped process. Re-verify the repository ID and `CI_RUNNER` value before the write and re-check the ID after it; a mismatch blocks recovery and is reported. Recheck admission before each write, preserve time for normal routing, rotate pending recoveries fairly, and record read-back or blocked/conflict state. Each request has a hard deadline: one still running is abandoned, and a write that may have been sent is reported as an unknown outcome and re-read next cycle. Residual risk, not fixed: GitHub documents no conditional update for variables and no repository-ID-addressed variables endpoint, so a maintainer edit between the last read and the PATCH can still be overwritten. Dry mode issues no automatic routing writes. Simulated tests only; real App/repository timing remains unverified |
| RTE-05 | Show routing policy, observed variable and pool capacity as separate states | P1 | S | NEW | "Fallback active" never implies that queued jobs moved |
| FIX-11 | Alerts are delivered: async, retried, no repository names unless allowed; more channels later | P1 | S | BUG | ntfy failures retry and never block dispatch |
| RTE-08 | Expose an explicit exhausted-allowance choice when pool capacity is unavailable | P1 | M | PARTIAL · SIMULATED | `pool_without_worker` (`always` default, `if-enabled`, `never`) is set from the dashboard Settings page, the CLI or `[routing]` in config.toml. The default keeps the pool, so hosted cost needs an explicit operator choice; the dashboard warns that hosted can bill. The `fleet-offline` alert fires in every mode. No existing jobs are replayed. Still open: queue state and paid hosted cost on the decision, escalation, and real GitHub billing behaviour after exhaustion |
| RTE-04 | External heartbeat watchdog with a variables-only credential | P2 | L | NEW | **Conditional:** start only if real downtime evidence warrants it and writer ownership is designed |

### F14 · Mutation audit and admin hardening
*extend · P0 · Phase 1 · J-08, J-27*
**Complete when:** every significant change records actor, source, target, time and outcome, redacted and exportable. Loopback, proxy identity, Origin checks, session expiry and security headers are verified. Dangerous actions need re-authentication where identity exists.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| CTL-01 | Record scoped live approval and essential mutation outcomes for the canary. Extend structured audit coverage later | P0 then P1 | M | PARTIAL | Simulated worker history covers tracked configuration and lifecycle fields. The canary evidence or audit record proves scope and result. Later coverage includes admin actions and records actor identity only when authenticated |
| CTL-03 | Re-authenticate (proxy identity) for go-live, adding a worker, invites and panic; typed text as an intent check | P1 | S | NEW | A stale session is refused, and the event is audited |
| CTL-09 | Structured JSON logs with redaction | P2 | S | NEW | Logs carry request IDs, and redaction is tested |

### F15 · Usage accuracy and impact evidence
*verify/extend · P1 · Phase 2 · J-11, J-14, J-15*
**Complete when:** ledger and GitHub billing match for a documented sample (at least 30 exact minutes, reruns, SKUs and month edges). Forecasts and savings state their coverage and assumptions. Queue and runtime are measured on matched workloads.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| USE-01 | Forecast: "the allowance runs out on day X" | P1 | S | NEW | Shown in the dashboard and alerts, with a threshold |
| USE-02 | Calculate eligible GitHub compute in USD by current SKU, period and account allowance. Keep an explicit legacy minutes mode | P1 | M | PARTIAL | Reconcile documented mixed-SKU fixtures and real billing samples with uncertainty. Rates and plan credits are configurable or source-versioned |
| USE-03 | Waste findings: missing `concurrency`, docs-only full CI, duplicate triggers, reruns | P1 | M | NEW | Each finding suggests a workflow change |
| USE-04 | Honest monthly savings, including power and a possible self-hosted fee | P2 | S | PARTIAL | The assumptions are listed on the page |
| USE-05 | Configurable self-hosted per-minute fee (GitHub postponed $0.002, not cancelled) | P2 | S | NEW | Savings and routing use it |
| USE-06 | Email, Telegram or Slack, plus a weekly digest | P2 | M | NEW | The digest covers savings and incidents |
| USE-08 | Grafana dashboards and alert rules in `deploy/` | P2 | S | NEW | Rendered in CI |

### F16 · Backup, restore, rollback and incident drills
*extend · P1 · Phase 2 · J-23, J-27, J-33*
**Complete when:** a consistent SQLite backup restores on a clean host in dry run. A failed upgrade rolls back. An idempotent emergency stop restores only repositories that meet the approved per-repository recovery checks; conflicting, inaccessible or otherwise ineligible repositories remain unchanged and are reported as blocked. Active jobs get an explicit keep-or-stop decision.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| CTL-04 | Pre-upgrade backup, migrations with rollback, scripted restore drill; keys excluded | P1 | M | PARTIAL | [Local rehearsal](RELEASING.md#restore-drill) covers saved approval and pending retry. Fresh-host restore and upgrade rollback remain open. |
| CRED-04 | Rehearse incident recovery with approved per-repo restoration, drain/quarantine and credential revocation | P1 | M | NEW | Manual drill reports blocked repairs and accounts for active work. Consider command automation only after the drill |

---

## Phase 2 epics (dependable owner-operated pool)

### F17 · Runner inventory and trust posture
*extend · P0 (report) then P2 · J-26*
**Complete when:** runners CIPool created, unknown registrations and legacy runners are reconciled and shown without adopting or deleting them by default. An incomplete inventory is never shown as clean.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| TRU-02 | Report registered runners whose identity CIPool cannot confirm. Show when runner inventory is inaccessible or partial | P1 | S | NEW | Report a test registration with matching labels. The operator owns removal and the report does not assume a particular job assignment |
| TRU-05 | Report push access and default `GITHUB_TOKEN` write for each routed repository | P2 | S | NEW | Unexpected writers are flagged |
| ISO-13 | Runtime version advisories in `doctor` (runc, containerd, kernel) | P2 | S | NEW | A seeded old version warns |
| TRU-08 | Warn about unprotected production environments in routed repositories | P3 | S | NEW | The warning names the setting |

### F18 · Per-job routing and capacity facts
*extend · P1 · Phase 2 · J-04, J-05, J-13, J-14*
**Complete when:** a job class opts in explicitly, with hosted as the default. A split workflow routes correctly. Placement uses fresh architecture, runtime and disk facts. No account starves under contention.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| HW-01 | Timestamped capability report: arch, cores, memory, free disk, benchmark score, runtime, rootless | P1 | M | PARTIAL | Stale reports are refused. Recommendations use worker architecture |
| HW-02 | Oracle Always Free guide: arm64, image gaps, idle-reclaim rule (CPU p95, network and A1 memory below 20% for 7 days), detecting a reclaimed worker; no artificial load | P1 | S | NEW | The guide is published and linked |
| RTE-06 | Per-job routing contract by labels or class | P1 | L | NEW | Two jobs in one workflow route differently, and unlabeled jobs stay hosted |
| HW-04 | Schedules and home-machine guards (idle, AC power, temperature) where data exists | P2 | M | NEW | Outside its window a worker takes no new jobs |
| HW-05 | Benchmark-scaled stuck and timeout thresholds | P2 | S | NEW | A slow, healthy job is not reaped |
| HW-06 | Fair placement under contention, keeping priority, age and scopes | P2 | M | PARTIAL | Equal-priority repository sharing is simulated. Verify real contention. Cross-account starvation and maximum queue age remain open. |
| HW-09 | Record each pool job's peak memory, CPU time, throttling and OOM kills, show them per worker beside the hosted time, and suggest a size class ([design](ROADMAP.md#job-sizing-from-measured-use)) | P1 | L | PARTIAL | Peaks are stored for real jobs on both backends. A killed runner shows missing data, not zero. A suggestion states its sample count and changes no placement by itself. A [live check](ROADMAP.md#controller-release-check-2026-12-31) confirmed that sizing counts each runner once across partial re-runs. Own-label fallback after a partial re-run has simulated coverage only. Recording is deployed, with real jobs recorded on Docker and Kubernetes workers since 2026-12-24. Measured use per job is shown since 2026-12-28, with memory waiting, limit hits and peak swap since 2026-12-29; per-worker figures beside the hosted time are not built. Sizes remain off. A read-only check applied the rule to real measurements. [Own labels](SIZING.md#github-label-check-2026-12-30) were verified on GitHub with standard-size runners. Small-runner placement still needs a live canary |

### F19 · Organizations, deployment parity and outside operators
*verify/extend · P1 · Phase 2 · J-09, J-38, J-39*
**Complete when:** organization App permissions, billing and repository access are verified on a real organization. Supported deployments upgrade and restore. At least one outside operator completes setup with consent.

| ID | Task | P | Size | Status | Accept |
|---|---|---|---|---|---|
| DX-04 | Pilot with 3-5 outside operators: minutes moved, queue time, success rate, effort | P1 | M | NEW | Results are recorded with consent |
| BIZ-01 | Evaluate whether contribution sign-off is needed before changing contribution policy | P2 | S | CONDITIONAL | Document the contribution policy decision separately from the outside-operator pilot |
| FIX-14 | Runner group selection, only if org-level runners are added (repository JIT uses group 1 correctly) | P3 | S | BUG | Recorded as verified or unverified on an org |

---

## Phase 3+ epics (start only when the condition holds)

### F20 · Stronger isolation backend
*explore · P2 · Start when:* a measured workload needs a kernel boundary or socket-free image builds.

| ID | Task | P | Size | Accept |
|---|---|---|---|---|
| ISO-09 | Incus VM per job, measured on one host first (boot time, memory) | P2 | L | The JIT config goes over stdin via `incus exec`, and overhead is documented |
| ISO-11 | Socket-free image builds (rootless BuildKit or Podman) | P2 | L | A sample build succeeds with no `docker.sock` |
| ISO-14 | gVisor runtime option | P3 | M | The parity suite passes under `runsc` |

### F21 · Worker identity and signing
*explore · P2 · Start when:* key rotation, host replacement or blast radius justifies one next step. Compare the forced command (CRED-01) first.

| ID | Task | P | Size | Accept |
|---|---|---|---|---|
| CRED-07 | Tailscale SSH with tag ACLs, or OpenSSH certificates that live minutes | P2 | L | An expired certificate is rejected |
| HW-08 | [Outbound worker](OUTBOUND_WORKERS.md) for machines the controller cannot reach. *Partial:* built and tested with stand-in jobs; no real job yet, refused in live mode, image not published | P2 | L | A NAT'd worker enrolls with a one-time link and code, and runs a real approved job in live mode |
| CRED-08 | Pluggable JWT signer (command, TPM, KMS such as OCI Vault); RS256 is fixed by GitHub | P2 | L | No key file on the controller, and GitHub accepts the JWT |
| CRED-09 | Split Apps: billing-only, and runner-minting on routed repositories only | P2 | L | Billing works without Administration permission |
| PQ-03 | Crypto inventory page | P3 | S | Every algorithm in use and who controls it |

### F22 · FleetHub and Fluffle integration
*explore · P3 · Start when:* a read-only, redacted contract passes fixtures and has a clear operator use. Never pass one app's long-lived credentials to another.

| ID | Task | P | Size | Accept |
|---|---|---|---|---|
| ECO-01 | FleetHub capacity lease: inventory, lease, short-lived enrollment, release. CIPool keeps scheduling | P3 | L | No cloud credential reaches CIPool or a job |
| ECO-02 | Generic task envelope with a Fluffle review adapter | P3 | XL | A review runs with a credential reference only |

### F23 · Caches and artifacts
*explore · P2 · Start when:* matched samples show material repeated-work savings beyond native Actions caching.

| ID | Task | P | Size | Accept |
|---|---|---|---|---|
| HW-07 | Package proxy and registry pull-through, keyed by repository, trust class and architecture | P2 | L | Untrusted jobs cannot write caches that trusted jobs read |

### F24 · Read-only automation and team controls
*explore · P3 · Start when:* a concrete integration needs scoped read access, or a real team needs roles.

| ID | Task | P | Size | Accept |
|---|---|---|---|---|
| CTL-08 | Hashed, expiring, read-only API token | P2 | M | It cannot mutate anything |
| ECO-04 | Read-only MCP server ("why is this job waiting") | P3 | M | Writes are impossible |
| CTL-11 | Viewer role for family accounts | P3 | M | A viewer sees only their own repositories |
| CTL-12 | Postgres and HA, only for a hosted product | P3 | L | No double-dispatch |

### F25 · Recovery automation beyond reconciliation
*explore · P2 · Start when:* operator evidence shows a frequent, safely reversible case. Show the state and propose a manual action first.

| ID | Task | P | Size | Accept |
|---|---|---|---|---|
| RTE-03 | Opt-in: cancel a job stranded on pool labels and re-run it once on hosted for eligible non-deploy jobs; never replay deploy-class jobs | P2 | L | Exactly one re-run for explicitly eligible jobs, an idempotency warning is documented, and deploy-class jobs are always excluded |
| RTE-09 | Re-run only when the worker died, never on test failure | P3 | M | The classifier is tested |

---

## Non-code items

| ID | Item | When |
|---|---|---|
| BIZ-02 | Keep Apache-2.0. Record the decision and trademark notice in `BRAND.md` | Phase 2 |
| BIZ-03 | Launch: one-line pitch, demo, measured savings, security page | After the Phase 1 canary and F19's pilot |
| BIZ-04 | Monetization gate: no paid work before 10 conversations with teams spending $500 or more a month | Phase 3+ |

## Rejected or deferred

| Proposal | Decision | Reason |
|---|---|---|
| Webhook receiver, stateless scheduler, gRPC rewrite | Reject | A public webhook is a stated non-goal, and polling fits one operator |
| Transparent mid-job checkpointing | Reject | Actions jobs cannot resume, and side effects make it unsafe |
| Kafka, Redis, consensus, Postgres now | Reject | One controller and SQLite fit the product |
| BSL or AGPL relicensing | Reject | Apache-2.0 is published, and every review favours it |
| Automatic deletion of unknown runners | Reject | Report, then the operator acts (F17) |
| Unscoped `docker system prune -a` | Reject | Bounded, label-scoped GC only (ISO-05) |
| CPU-only miner detection | Drop | Too many false positives. Deadlines and limits cover runaway jobs |
| Honeytokens | Drop | Low value at this scale |
| Global update cooldowns | Drop | Report pin drift instead (TRU-04) |
| Shared secret store across CIPool, FleetHub and Fluffle | Drop | Use credential references, never shared raw credentials |
| Keep-alive load to dodge Oracle's reclaim | Reject | It games the provider's policy. Document the rule instead (HW-02) |
| ML-DSA signing of caches and agents now | Defer | No CIPool-owned signature format exists yet |
| Gitea and Forgejo, GitLab, macOS workers, cloud burst, Helm and Ansible packages, `run-local` | Defer | Revisit after F19's pilot shows demand |
