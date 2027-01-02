# CIPool user journeys

**Current and planned journeys, 2026-12-06.** Baseline: public `main` at `574a853` (`b2b2759` before the 2026-12-15 history rewrite). Epics (F01-F25) and child items are in [FEATURES.md](FEATURES.md), and the order of work is in [ROADMAP.md](ROADMAP.md).

Use J-01 to J-03 and J-07 for first run, J-08 for the canary, and J-21/J-23 for exit and rollback. The remaining IDs are scenarios to test when their parent feature is scheduled.

## v1.0 acceptance paths

For the [release gates](RELEASING.md), follow these paths and record only the outcomes required by each gate.
The longer journeys also describe future automation.

- **Admission and isolation:** J-01–J-03, J-06–J-08, J-24–J-26, J-29–J-30. Verify both worker profiles and the GitHub trust boundary.
- **Scheduling and recovery:** J-10–J-13, J-16–J-23, J-31. Follow a job from placement through cleanup and an independent hosted recovery.
- **Usage and savings:** J-11–J-15. Compare the same accounts and time window through rollover.
- **Installation and recovery:** J-27–J-28, J-33, J-38. Have another operator reproduce setup and restore privately.
- **Reproducible release:** J-32, J-38–J-39. Verify the release digest and the documented installation path.

## Optional Demo Lab delivery

After [configuring a mapping](REFERENCE.md#demo-lab-merge-publisher), merge a test PR into the watched
branch. Match the full merge SHA to a successful outbox row and one intake event. Repeat delivery against a
disposable intake and verify the duplicate acknowledges the same event. This path still needs a live drill.

## The problem

GitHub charges eligible CI compute against the account’s included allowance. An operator may prefer to use that allowance first, then supply approved capacity for trusted private workflows. Track budget, future routing and already queued jobs separately.

## People

| Who | Responsibility |
|---|---|
| **Operator** | Runs the controller, owns the App, approves credentials, workers and repositories, decides on going live, owns recovery |
| **Account or organization owner** | Approves the App installation and repository scope. A personal owner approves the billing read separately |
| **Repository maintainer** | Reviews workflow routing and trust, checks results in GitHub, decides whether a job can safely be re-run |
| **Worker maintainer** | Owns a machine in the pool. Verifies host identity, runtime, isolation and limits. Drains and retires it |
| **Outside operator, contributor** | Self-hosts CIPool for their own accounts, or fixes and extends it with synthetic evidence |

## How to read a journey

- **Today:**
  - *Works* means verified on real services.
  - *Simulated* means checked with simulated GitHub or workers only.
  - *Partial* means some steps exist.
  - *Broken* means a confirmed defect breaks the journey.
  - *Planned* means not built.
- **Complete when** is the evidence that closes the journey. That evidence must come from real services unless the journey says otherwise.

---

## A. Set up in dry run

### J-01 · Install CIPool and reach a verified dry run (Operator)
1. Start the controller from the verified image or Compose on loopback. Persistent state is private.
2. Get started shows health, mode and the next missing prerequisite.
3. Create the App. Choose private for a single-owner App or public when other accounts need to install the shared App. Each permission is explained, and each account owner separately chooses repository scope during installation.
4. Install on selected private repositories. Authorize the billing read, or choose estimate mode.
5. Add one worker (J-03). Run the routing preview and check the available readiness evidence.

**Today:** *Partial.* A fresh private App completed its public HTTPS callback and was installed only on a selected private fixture repository. `cipool auth check` returned HTTP 200 for repository and billing access. A disabled worker passed its SSH/Docker connection check over Tailscale. The pending billing flow expired in the verified owner session and CIPool showed retry guidance. No new flow was started, so explicit consent denial/cancellation remains unverified.

**Local browser check:** A fresh isolated dry-run controller was checked at 390 CSS px in a touch-enabled iPhone browser context. This was not a physical phone and did not exercise GitHub consent. There was no horizontal overflow. Touch activated the owner/name fields, organization checkbox, permission disclosure and Settings navigation. Keyboard activation reached the skip link, Settings and permission disclosure. The GitHub submission remained disabled. In this fixture, `cipool auth check` returned `(none)`; `cipool router` without `--apply` confirmed no `CI_RUNNER` write. Read-only state showed `live:false`, no repositories or workers, an empty queue and no runners. No routing write or runner launch occurred.

Visibility is selected in the dashboard and CLI, with private as the default; repository scope remains a separate per-account consent. The CLI can report readiness evidence for one repository and rootless Linux Docker worker.
**Complete when:** a fresh operator reaches a healthy dry run through the documented path. Cancelled, denied and timed-out steps each give a next action, and the operator can return after a restart. Desktop, phone and keyboard all work.
**Epics:** F01, F02, F03, F06

### J-02 · Bring another account into the shared controller (Operator, Account owner)
1. The operator confirms the intended controller is in dry run with `auto_enable_private = false` (the default), and identifies the existing public GitHub App. A private App can only be installed on its owner account, so it cannot serve a second account. The first account's installation and repository selection stay unchanged.
2. The second account owner opens that App's installation link while signed in to their own GitHub account. Before approving, they review the App's permission disclosure. They select only the private repositories they want CIPool to discover.
3. The owner returns to CIPool. The operator refreshes inventory and confirms the new account and selected repositories appear under the correct account. Newly discovered repositories stay disabled until separately reviewed and explicitly admitted. With `auto_enable_private = true`, discovery would enable new personal private repositories, so check that setting before the refresh.
4. For a personal account, its owner separately authorizes `Plan: read` through Device Flow after reviewing the billing permission disclosure. Complete one account's flow at a time. A pending, denied or expired flow must show a retry step and must not be reported as authorized. Organization billing uses the installation permission and does not use personal Device Flow.
5. Run `cipool auth check` and record repository access and billing access separately for each account. A 200 response for both confirms those reads. If billing consent is declined, estimate mode remains available; do not reuse one account's approval for another.
6. Confirm the new account's repositories remain disabled and the controller stays in dry run. Preserve the first account's existing settings. The flow must not launch a runner or write a `CI_RUNNER` variable: check runner launches and routing writes, not the queue count. Dry run still collects jobs from repositories that were already enabled, so the queue can grow without any action by CIPool.

The controller is operated by one trusted owner and does not provide tenant isolation. Connected accounts share its queue and worker capacity; account and repository selection must therefore stay explicit.

**Today:** *Partial.* The shared App installation path, private repository selection, separate personal billing authorization and dry-run checks are documented. Real-service verification of a second personal account through this complete sequence remains open. Organization behavior has simulated coverage only.
**Complete when:** a second account completes its own installation and billing (or chooses estimate mode), its selected repositories remain disabled until reviewed, and read-only checks show no cross-account authorization reuse or new routing writes or runner launches.
**Epics:** F01, F12, F19

### J-03 · Add a Linux worker (Operator, Worker maintainer)
1. Pick a tailnet peer, or an SSH host on any port or alias. With `tailscale_worker_tags` set, only peers carrying a worker tag can be picked; tag a device in Tailscale and refresh the inventory to add it ([steps](guides/tailscale.md#tag-machines-as-cipool-workers)).
2. Prepare the dedicated login and verify the selected rootless runtime and network policy for this host. A managed bootstrap is a follow-up option.
3. Confirm the host fingerprint through a trusted channel, then pin it.
4. Run `cipool readiness --repo OWNER/REPO --worker WORKER --probe-worker`. Confirm the host key, fresh rootless runtime and disk results. Run the [egress probe](REFERENCE.md#worker-egress-probe) with approved fixtures before setting slots and scope and enabling the worker.

**Today:** *Partial.* The bootstrap and checks run on real hosts. Rootless is opt-in. The operator creates the network and firewall rules. The CLI egress probe has simulated coverage, with real worker verification pending. The connection check uses the configured OpenSSH connection, including aliases and custom ports in simulated checks. Real host and proxy verification remains open. An always-on worker that stays offline raises an [alert](REFERENCE.md#worker-health) (simulated tests only).
**Complete when:** the dashboard tells apart an offline peer, a DNS or port problem, a changed host key, a failed login, a runtime failure, and a worker that is connected but not live-ready. The first rootless Linux profile is live-ready only with verified effective limits and a passing isolation check.
**Epics:** F04, F06, F08, F10, F12

### J-04 · Add a free Oracle Always Free instance (Operator)
Check [provider eligibility and costs](RELEASING.md#choosing-low-cost-capacity) before selecting an arm64 shape and private access path. Bootstrap as in J-03. The capability report shows arm64, memory and disk. Jobs that assume x64 or `ubuntu-latest` tools are flagged, and the parity image is offered. A provider-specific guide and parity image are planned.
**Today:** *Planned.* Architecture labels work. Recommendations always mark arm64 as "keep hosted".
**Complete when:** an arm64 worker runs a real approved job, and a reclaimed instance is detected and explained (J-19).
**Epics:** F18, F02

### J-05 · Add a laptop or home machine (Worker maintainer)
Bootstrap it as an *opportunistic* worker with few slots. Set its schedule: nights, only when idle, on AC power, below a temperature. When it sleeps, it is skipped. A machine the controller cannot reach connects as an [outbound worker](OUTBOUND_WORKERS.md).
**Today:** *Partial.* The opportunistic class and online state work. The outbound worker is built and tested with stand-in jobs, and live mode refuses it for now. Schedules are planned.
**Complete when:** a worker outside its window takes no new jobs and finishes the one it is running.
**Epics:** F18, F21

### J-06 · Use a Kubernetes namespace as a worker (Operator)
Apply the dedicated namespace, launcher Role, admission policy and egress. Verify the selected image and any image admission rule separately. Run the connection check. Confirm a real approved job uses the intended namespace, image and limits.
**Today:** *Real* on two K3s clusters (arm64): the `kubernetes-namespace` readiness profile (access, admission dry runs, a probe pod for image pull and egress) passed on both, and a two-worker live scope has run private CI jobs since 2026-12-14, each in a runner pod deleted after the job. The admission policy was checked on a throwaway cluster.
**Complete when:** the profile admits only the intended runner pods, denies the rest, and cleans up. A missing or inconclusive policy check keeps the worker out of live use.
**Epics:** F09

### J-07 · Make a repository routable (Operator, Repository maintainer)
1. `cipool workflow lint` classifies simple `runs-on` lines as routed, hosted Linux or other. Planned advisory checks report deploy, OIDC, release and agent patterns. The maintainer verifies which workflows can match runner labels in GitHub.
2. Review the suggested one-line diff and apply it in GitHub. Pull-request events stay hosted.
   Optionally pin a [cache profile](guides/job-cache.md) and compare cold and warm jobs on fresh workers.
3. Enable the repository with its priority and caps. A workflow change triggers a new trust decision (J-25).

**Today:** *Partial.* Lint and patch cover routing lines only, so a deploy job can be routed if it is patched.
**Complete when:** a private fixture has a verified routing contract tied to its workflow revision, and blocked repositories show the reason.
**Epics:** F11

### J-08 · Decide on and run a canary (Operator)
1. [Check the isolated fixture](guides/going-live.md#check-an-isolated-canary-fixture) locally and review the remote scope separately. Configure the [live profile](REFERENCE.md#live-mode-and-startup) for the isolated repository, rootless Linux Docker worker and approved listening fixtures. Run `cipool readiness --configured`. Check the approved workflow scope and revision for every matching job. Keep provisioning off if the scope is unknown, changed or includes a hosted-only match. The local check does not enforce this on GitHub. GitHub controls assignment to runners that already exist.
2. Get owner approval for the canary. When all readiness checks pass, type the confirmation naming the repository and worker in Settings or the CLI.
3. Run the job. Watch registration, assignment, limits and cleanup. Drain mid-job and confirm the job finishes.
4. Roll back (J-23).

**Today:** *Simulated.* API, CLI and startup use the same decision. Docker launch, cleanup and maintenance use the approved socket and verify the rootless daemon identity. A replacement requires a new approval. A scope may list several repositories; disabling a listed one keeps the approval for the rest ([onboarding skill](https://github.com/easemyhosting-com/cipool-public/blob/main/skills/cipool-onboard-repo/SKILL.md)). On restart the service stays dry if the saved approval is missing, the scope changed, or any required check fails or is unknown. Settings shows how to configure `[readiness]` when a refusal has no repository or worker scope, alongside the failed checks. The Docker profile obtains registry evidence by pulling the configured digest on the verified rootless daemon (checked on a disposable local daemon). Kubernetes workers get it from the readiness probe pod, verified on two real workers (2026-12-14) together with the App and repository checks. Several repositories in one scope and the automatic retry after a refused restart are simulated only.
**Complete when:** every item on the roadmap's canary checklist is recorded.
**Epics:** F06, F07, F08, F10, F11, F13, F14

### J-09 · Pool an organization's repositories (Operator, Organization owner)
An org admin installs the App. Billing is read with the installation token, with no personal sign-in.
**Today:** *Simulated only.*
**Complete when:** a real organization's permissions, billing response and repository access are verified, and the runner-group behavior is recorded.
**Epics:** F19

---

## B. A normal month

### J-10 · A normal day with minutes left (Repository maintainer)
Jobs run hosted, and CIPool only watches.
**Today:** *Simulated.*
**Complete when:** a fresh qualifying hosted job starts and the dashboard explains the observed route.
**Epics:** F15

### J-11 · The allowance is about to run out (Operator)
1. Review observed usage coverage and the reserve. A forecast is a follow-up if it improves planning.
2. At the reserve, eligibility and known usage determine future routing. Reconcile eligible compute in dollars by SKU and billing period.
3. With usage unknown, routing holds its current target.

**Today:** *Simulated,* on a minute estimate, with no forecast.
**Complete when:** the operator can explain which future jobs go where, and the ledger matches GitHub billing on the documented sample.
**Epics:** F13, F15

### J-12 · A new month (Operator)
Routing returns to hosted at rollover, and the ledger restarts.
**Today:** *Simulated.*
**Complete when:** the previous month’s usage cannot trigger a new-month write and new observations drive the next decision.
**Epics:** F15

### J-13 · A busy pool or an urgent repository (Operator)
The queue groups waiting and running jobs by profile, repository and pull request, and shows each job's wait reason, logs and typical time on GitHub and on the pool. Search matches `#123` and branch names. Put a profile, repository or pull request first until undone, or one job for an hour. Prefer or require a worker at any level. At equal priority the dispatcher favors repositories with fewer tracked runners. GitHub chooses among matching jobs unless the repository uses [per-job labels](REFERENCE.md#exact-job-targeting).
**Today:** *Partial.* GitHub assigned [own-label jobs](SIZING.md#github-label-check-2026-12-30) to the expected isolated runners in a private test. Priority choices, placement by size and the `--exact` contract with shared labels have simulated coverage only. Equal-priority repositories share slots in the offline rehearsal. Validate real contention separately. [Stale queue records](ROADMAP.md#read-only-deployment-check-2026-12-19) can inflate displayed demand.
**Complete when:** two approved accounts share the pool under contention, as the roadmap's Phase 2 requires.
**Epics:** F18

### J-14 · Which jobs should move to the pool? (Operator)
Recommendations rank jobs by p90 minutes and use real worker capability. Waste findings suggest `concurrency`, path filters and fewer duplicate triggers. The maintainer applies changes through J-07.
**Today:** *Simulated.* Waste findings are planned.
**Complete when:** a maintainer can see the estimate and sample size and decide whether to apply the suggested workflow change.
**Epics:** F15, F18

### J-15 · Did pooling help? (Operator)
See queue and run time on matched hosted and pool samples, and a monthly savings figure that states its assumptions: power, a possible self-hosted fee, and operator time.
**Today:** *Partial.* The estimate prices avoided hosted minutes. It excludes power and operator time. The [January check](ROADMAP.md#billing-and-dashboard-follow-up-2027-01-02) confirmed the rendered fleet estimate and warning against the CLI calculation. Monthly billing reconciliation remains open.
**Complete when:** usage totals reconcile on the sample, and every claim states the sample size, rates and uncertainty.
**Epics:** F15

---

## C. When things go wrong

### J-16 · A worker keeps failing to start runners (Operator)
A launch fails: a bad pull, a name clash, a full disk. CIPool sees the exit within one tick, backs the worker off, and raises one alert with a redacted error. Jobs go elsewhere.
**Today:** *Simulated.* A delayed attach-client failure is recorded within a controller tick with a fixed diagnostic and capped worker backoff. The failed runner reserves the repository from duplicate placement until cleanup can read worker runtime state and GitHub runner state. Synthetic tests cover this path; real worker and GitHub behavior remains unverified. FIX-12 covers local stuck-runner alerts.
**Complete when:** a delayed failure is detected, retries are bounded, and one alert appears per failure streak.
**Epics:** F07

### J-17 · Something is stuck (Operator)
Report a long-waiting job with its wait reason. Track runner deadlines separately. Apply a backend limit only for the verified profile and show any unresolved stop.
**Today:** *Partial.* Stuck runners raise one deduplicated local alert by default without automatic recovery. Simulated health passes verify that behavior. The controller persists deadlines from GitHub’s recorded start and cleans up expired runners. Docker and Podman use that job-start deadline; Kubernetes also retains a pod-creation deadline that can include startup. If a worker is unreachable or cleanup fails, the slot stays reserved and a deadline alert gives the recovery step. Shutdown drain remains separate. Runtime behavior is simulated; real Docker/Podman host enforcement and alert delivery remain unverified.
**Complete when:** each backend's documented deadline clock is enforced and every stuck runner produces an alert. Kubernetes's creation-relative pod cap remains distinct from the GitHub job-start deadline.
**Epics:** F07, F08

### J-18 · Every worker is down (Operator)
Within minutes, routed repositories with allowance left go back to hosted. With no allowance left, CIPool follows the repository's chosen policy (stay queued, pay for hosted, or ask) and escalates.
**Today:** *Partial.* With known remaining allowance, the default 600-second router cycle can choose hosted. With exhausted allowance, `pool_without_worker` decides: `always` (default) leaves the route on the pool, `if-enabled` goes hosted when no enabled worker could serve the repository, and `never` goes hosted while no eligible worker is online. Every mode raises an alert. The setting is controller-wide, not per repository, and is simulated only. Unknown usage holds the route.
**Complete when:** killing every worker in a simulation flips routing within the window, and an exhausted allowance follows the chosen policy.
**Epics:** F13

### J-19 · A worker goes silent (Worker maintainer, Operator)
A laptop sleeps, a network drops, or Oracle reclaims an instance. The operator sees heartbeat age and how to drain. Automatic drain depends on the configured remediation policy. A job that was running shows as *possibly lost*, using GitHub's last state, and is left for an explicit re-run decision.
**Today:** *Simulated* (heartbeat history, classification, unblock).
**Complete when:** healthy work continues, unknown work stays visible, and the lost worker recovers or clears within measured bounds.
**Epics:** F07, F13, F18

### J-20 · The controller is down (Operator)
The watchdog exits on a stuck loop so the configured supervisor can restart the controller. If the controller stays down, follow the offline runbook to set routed repositories back to hosted by hand. An external watchdog comes later, only if downtime evidence warrants it. On return, compare routing by read-back and respect ownership and operator override.
**Today:** *Partial.* The variable keeps its last value, and the steps are only in the rollback guide. When the controller restarts with an unchanged approval and its required checks pass, it returns to live mode by itself; a failed check keeps it dry with a `live-refused` alert. The router holds routing until this process has checked its workers, so a restart is not treated as a pool outage. On 2026-12-21 a deployed controller restarted during a release with one Kubernetes worker mid-job and came back live with no routing change (*real*). The deferral of a busy Kubernetes worker is *simulated* only.
**Complete when:** the runbook restores hosted routing with the controller off, and the returning controller doesn't overwrite it.
**Epics:** F13, F16

### J-21 · A repository leaves the pool (Operator)
Check **Queue → Unmonitored jobs** or `cipool queue` after offboarding. A repository may still be polled during drain.
Once polling stops, unfinished records retain their last known status separately from queue counts. Verify the outcome in GitHub.
Choose “disable and restore hosted” to stop new provisioning and request recovery in one action. In live mode CIPool restores and reads back the variable when the same private repo is writable through the approved App and the observed value matches a recorded CIPool write. Dry mode reports the next step without writing. Public, archived, transferred or inaccessible repos and ownership conflicts show blocked recovery and owner steps. Review already queued jobs separately.
**Today:** *Simulated, merged with tracked follow-ups.* Explicit recovery intent and identity checks are implemented and covered with a fake GitHub client. Automatic recovery is off because no ownership baseline can be proven; recovery is a manual confirmation. Fluffle reviews of 2026-12-07 found launch-lifecycle cases still open. Recovery uses only the GitHub App credential, and a possibly sent PATCH sets a fence that blocks re-admission, disable-and-restore and Confirm hosted until the next cycle settles it. Real disposable fixture verification of App permissions, restart/late-write timing, and read-back remains required. A blocked recovery alert directs the owner to verify the exact repository and set its existing `CI_RUNNER` to the JSON string `"ubuntu-latest"` (including the quote characters) in GitHub, then refresh discovery. If CIPool has no recorded write, or the outcome of its write is unknown, the disable action returns 200 with `disabled` true, `recovery` "manual", a reason and a message, and records a manual recovery without claiming an automatic restore. After the manual restore, **Confirm hosted** (dashboard button, CLI `confirm-hosted`, `POST /api/v1/repo-confirm-hosted`) reads GitHub, rechecks identity when it commits, clears the record, and does not re-admit the repository.
**Complete when:** an authorized restore is read back, and each blocked or ambiguous case preserves external ownership and tells the operator what to do next.
**Epics:** F13

### J-22 · A job was queued on the wrong target (Repository maintainer)
Inspect scheduler state after routing changes. Verify how a fresh run reads the target. Handle an existing queued or failed job as a separate operator decision based on idempotency and protection rules.
**Today:** *Manual.* Whether a re-run reads the new variable is unverified.
**Complete when:** the operator confirms the new job’s target and records whether older queued work was left, cancelled or retried.
**Epics:** F25

### J-23 · Roll back, or leave CIPool (Operator)
1. Switch to dry run in Settings or use `cipool mode dry`. Readiness failures do not prevent this action.
2. Restore the variable manually in GitHub and read back the result. The disable-and-restore action in J-21 can automate an authorized recovery while live. Dry mode issues no routing writes.
3. Follow the full [rollback procedure](guides/rollback-and-drain.md#roll-back-a-repository), including stopping the controller, checking again after a router interval, and repeating the hosted restore if a late write reappears. Only then observe a **new** job running hosted. Rehearse forced timing in simulation first.
4. Decide what to do with jobs already queued.
5. Uninstall removes the login, containers, network and rules.

**Today:** *Partial and manual.* The late-write timing is unmeasured. If a Docker daemon was permanently destroyed, follow [reservation retirement](guides/rollback-and-drain.md#recover-after-permanent-docker-daemon-loss) before approving a replacement. Tests simulate daemon loss and GitHub cleanup.
**Complete when:** a new run uses hosted, the variable stays as intended, and old jobs are accounted for.
**Epics:** F13, F16

---

## D. Security operations

### J-24 · A fork pull request arrives (Operator)
CIPool excludes fork and untrusted demand from provisioning and disallows public repository admission. The maintainer ensures untrusted workflows cannot match the labels of an already available runner in GitHub.
**Today:** *Simulated,* with a regression matrix.
**Complete when:** the fixture denies provisioning for untrusted demand and the canary’s GitHub-side workflow scope is verified.
**Epics:** F11

### J-25 · A workflow file changes (Operator)
Discovery sees the change, re-lints it, and alerts on new risk or an unexpected author. Routing for that repository can pause until it is approved again.
**Today:** *Planned.*
**Complete when:** a revision change makes stale approval visible and follows the repo’s configured policy.
**Epics:** F11

### J-26 · A runner CIPool didn't create appears (Operator)
Discovery reports self-hosted runners on enabled repositories that CIPool didn't register. An unfamiliar runner matching eligible labels can receive a pool job. The operator removes it explicitly. CIPool never deletes it automatically.
**Today:** *Planned.* Worker container names and Kubernetes pods already have some local audit coverage.
**Complete when:** a manually registered runner is reported within one cycle, and an incomplete inventory is never shown as clean.
**Epics:** F17

### J-27 · Suspected compromise (Operator)
1. Enter dry mode, quarantine affected capacity and restore hosted routing within confirmed authority. The operator decides what happens to active jobs, then checks cleanup and records unresolved repairs.
2. Follow the printed rotation checklist: App key, SSH, Tailscale node, then tokens.
3. Inspect `cipool history --machine NAME` for worker changes and compare with external access logs. Broader admin audit coverage remains planned.

**Today:** *Planned.* The steps exist only as separate commands.
**Complete when:** a rehearsal on a test account confirms revocation, hosted routing and the fate of active runners, and reports any partial failure.
**Epics:** F16, F12, F14

### J-28 · Rotate credentials (Operator)
Add a new App key, verify it, and remove the old one with no downtime. Rotate the SSH key by re-running the bootstrap, and later move to short-lived certificates. `cipool secrets list` shows each credential's age and last use.
**Today:** *Partial.* SSH rotation works. App key rotation is manual.
**Complete when:** a rehearsed rotation confirms the replacement works and the previous credential no longer does.
**Epics:** F12, F21

### J-29 · Give the main account access to other accounts' repositories (Operator)
The operator opens **Collaborator invitations** on Repositories or uses the CLI. After choosing admitted private
repositories and roles, the operator reviews the exact recipient, repositories and roles before confirming or
canceling. The recipient accepts invitations in GitHub when GitHub creates them; organization members and Enterprise
Managed Users in the same enterprise may receive access directly.
**Today:** *Simulated.* The controller rechecks scope before sending and reports each repository result. The dashboard
keeps an unconfirmed recipient and repository list in the current tab's session storage until acknowledgement, even
after a reload; it does not store the preview token. A disposable
GitHub fixture still needs to confirm that each invitation or direct grant matches the approved recipient, repository
and role. A repository that becomes public between the final identity read and the invitation PUT remains a narrow
GitHub-side race because the API offers no visibility precondition. The dashboard and CLI require a valid
[`main_account`](REFERENCE.md#collaborator-invitations). Onboarding is optional.
A controller-wide mutation audit trail remains tracked under F14.
**Complete when:** a disposable fixture confirms the approved recipient, repository and role for both pending
invitations and direct grants. Check the organization permission response for an outside user and an organization
member with no repository access. Verify the same-enterprise managed-user lookup. Archived, foreign,
identity-changed and unadmitted repositories are excluded when the final checks observe the change. See
[the threat model](security/THREAT_MODEL.md) for changes after the last check.
GitHub can still accept a request if a repository becomes public after the final identity read, and the fixture must
confirm refusal when the final check sees a public repository.
**Epics:** F05

<a id="20-an-account-owner-wont-do-the-usage-sign-in-owner-account-owner"></a>

### J-30 · A usage token stops working, or an owner won't sign in (Operator)
Routing holds on a calibrated estimate, or estimate mode is used. The UI separates calibrated, incomplete, stale and unavailable estimates. If the selected App credential fails, live controller operations surface the failure and keep the approved identity boundary.
**Today:** *Simulated.* Installation-scoped requests fail closed with an App diagnostic when token resolution fails, including reads used for live decisions. User-scoped billing reads retain the documented `gh` credential path. Real App installation and permission behavior remains unverified.
**Complete when:** missing or revoked consent shows the data and credential states independently and no silent identity change occurs in the supported real App installation.
**Epics:** F12, F15

---

## E. Upkeep

### J-31 · Weekly upkeep and disk (Worker maintainer)
A timer pulls the pinned image and prunes labeled stopped containers, old runner images and build cache, never touching active jobs. A worker low on disk takes no jobs and alerts.
**Today:** *Partial.* Images and cache pile up, and there is no disk gate.
**Complete when:** cleanup preserves live jobs and unrelated artifacts, while documented disk pressure keeps new work out.
**Epics:** F08

### J-32 · GitHub releases a new runner version (Operator)
CI opens a rebuild PR. The controller warns before the pinned runner falls behind GitHub's window, and readiness fails outside the applicable documented support window.
**Today:** *Partial.* A weekly release check exists. The source pin matched the latest upstream release queried at review time.
**Complete when:** the operator can verify the digest’s actual runner version and applicability of the support window.
**Epics:** F02

### J-33 · Upgrade or move the controller (Operator)
Follow the [restore drill](RELEASING.md#restore-drill). Select dry mode on the restored copy before starting the service. Check retained admissions, reconcile outstanding work and require fresh approval.
**Today:** *Partial.* One disposable Compose migration has been done. Local SQLite tests cover clearing saved live approval and a pending retry on restore. Clean-host rollback remains open. An in-place upgrade of a live Kubernetes deployment (new image digest, same data) returned to live mode without operator action on 2026-12-21. A new runner image or other `[runner]` change [waits for approval](REFERENCE.md#changing-runner-while-live) while the pool keeps running on the approved settings. A live deployment did this on 2026-12-24, and the new settings were then approved without leaving live mode.
**Complete when:** a disposable restore keeps intended policy without replaying stale changes.
**Epics:** F16, F03

### J-34 · Check the fleet remotely (Operator)
Open the dashboard from a phone through Tailscale Serve and the sign-in proxy. Data shows its age and the next action. A refresh keeps edits in progress.
From a workstation, follow [workstation setup](REFERENCE.md#workstation-cli-access) to use the controller CLI over SSH
or Kubernetes exec. Use `--ssh HOST --systemd` with the shipped host unit. For Compose, run the CLI inside
the controller container. Verify that `status` shows the expected inventory before making changes.
On **Overview**, use the **Slot board** to see which job occupies each slot. For a summary of actions,
waiting jobs, workers and savings, choose **Settings → Overview layout → Briefing** in this browser.
Open **Recommendations → Hosted versus pool** to see job timings and the
basis for the savings estimate shown on Overview. **Recommendations → Measured use** shows what each job used.
After a partial re-run, [sizing](SIZING.md#measured-use-per-job) counts a job again only if it ran on another pool runner.
**Today:** *Partial.* Unauthenticated requests are rejected in a real deployment, but a full sign-in is unverified. Workstation command dispatch has simulated coverage. Native Windows and deployed service access remain unverified.
**Complete when:** authentication is required, refresh preserves edits and errors show the next action on desktop and phone.
**Epics:** F14, F01

### J-35 · Inspect health and traces (Operator)
`/healthz`, Prometheus, OTLP, and shipped Grafana dashboards and alert rules, with no private data sent to outside telemetry.
**Today:** *Simulated.* No dashboards are shipped. `cipool status`, **Activity → Controller loops** and an hourly log line show the controller's own memory, CPU and per-loop cycle times, with matching Prometheus metrics ([controller resource use](REFERENCE.md#controller-resource-use)). Covered by simulated tests; real figures are pending the next deployment.
**Complete when:** the operator can identify a failed loop or stale signal using redacted local diagnostics.
**Epics:** F15

### J-36 · Keep a worker for one account (Operator, Worker maintainer)
A per-worker allow-list restricts placement. The routing health check counts only workers each repository may use.
**Today:** *Simulated.* Routing health now checks whether each repository has a healthy worker allowed to serve it. Disabled or draining, stale, backoff, label-incompatible and capacity-stale workers do not count. A healthy allowed worker still counts during temporary slot saturation, so queue pressure does not make routing flap. If routing chose the pool with allowance left and the repository's last eligible worker goes away (for example, removed from the allow-list) before the write, the write is refused and the next cycle re-decides. Unknown usage holds the previous target. When allowance is exhausted, routing can preserve the pool target and alert even when this repository has no eligible worker; GitHub's already-queued jobs are left alone. Multi-repository contention on real services remains unverified.
**Complete when:** a repository without an eligible healthy worker sees that reason even when another worker is online.
**Epics:** F13, F18

### J-37 · Retire a worker, repository or installation (Operator)
Drain the worker or stop new placements. Return repositories to hosted (J-21). Verify cleanup of busy jobs and runners. Revoke the login or installation if nothing else needs it. Follow the data-removal steps.
**Today:** *Partial.*
**Complete when:** new jobs run hosted, the retired resource cannot be admitted again, and everything else keeps working.
**Epics:** F12, F13, F16, F17

---

## F. Community

### J-38 · An outside operator evaluates and adopts CIPool
Read the support limits, verify the release artifact, and follow J-01 with your own App and key. Record time and where setup stalled. With consent, report minutes moved, queue time and setup effort.
**Today:** *Planned.* The five-minute path was checked on a local image only.
**Complete when:** another operator reproduces the documented flow and the published artifact matches its build identity.
**Epics:** F19, F02, F01

### J-39 · A contributor fixes a bug or adds a backend
Run the full suite without credentials or root, implement `WorkerBackend`, run the applicable tests and follow the current contribution policy. Security issues go through private disclosure.
**Today:** *Partial.* Interface tests check backend selection, method coverage and command injection through a test double. Each backend still needs runtime verification.
**Complete when:** the contributor can run relevant offline tests and use the disclosure route without including live credentials.
**Epics:** F02, F19

---

## G. Later (only when the epic's condition holds)

### J-40 · Optional integrations (Operator)
FleetHub leases a free instance as a worker with a short-lived identity, or Fluffle submits a review task with only a credential reference. CIPool shows where each observation came from and how old it is. A disconnection never silently changes routing.
**Complete when:** disabling the integration leaves the standalone controller’s routing and recovery usable.
**Epics:** F22, F24

---

## Mapping from the previous journey IDs

| `docs/USER_JOURNEYS.md` | Here |
|---|---|
| 1, P1 | J-01 |
| 2, P2 | J-02 |
| 3 | J-29 |
| 4, P7 | J-07 |
| 5 | J-10 |
| 6, P8 | J-11 |
| 7 | J-12 |
| 8, 9, P6 | J-13 |
| 10 | J-05, J-19 |
| 11 | J-18 |
| 12 | J-24 |
| 13 | J-22 |
| 14 | J-31 |
| 15, 22 | J-15 |
| 16, 25 | J-17, J-19 |
| 17, P10 | J-08, J-23 |
| 18 | J-20 |
| 19 | J-35 |
| 20, 21 | J-30 |
| 23 | J-36 |
| 24 | J-34 |
| 26, P3 | J-03 |
| 27, P11 | J-14 |
| 28 | J-09 |
| 29 | J-06 |
| P4 | J-01 (`doctor`) |
| P5 | J-08, J-19 |
| P9 | J-27 (audit), J-15 |

Phase 0 addresses the partial readiness gate (J-08), delayed launch failures (J-16), offboarding recovery (J-21), and verified collaborator scope on a disposable GitHub fixture (J-29).
