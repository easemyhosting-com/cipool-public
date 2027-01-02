# CIPool roadmap

Public source baseline `85d537d`, checked 2027-01-02. The deployed controller is also `85d537d`. Use [FEATURES.md](FEATURES.md) for the 25 outcome IDs and acceptance tasks, and [USER_JOURNEYS.md](USER_JOURNEYS.md) for current state and completion evidence. The [previous roadmap](https://github.com/easemyhosting-com/cipool-public/blob/c427e0b7037856f6502057a4b380d3c526d17107/docs/ROADMAP.md) records earlier design decisions and acceptance evidence. A new contributor or model should read [Current state](#current-state-2027-01-01) and [Next work](#next-work-in-priority-order) first.

**Commit IDs.** On 2026-12-15 `main`'s history was rewritten to remove personal addresses from commit metadata; file contents are unchanged. IDs cited here that were on `main` have been updated to the rewritten commits. IDs from review rounds on feature branches (for example `11e1a59`, `752216c`, `29b4be0`) were never on `main`; they no longer resolve and are kept only as labels for those rounds.

## Stabilization review (2027-01-02)

Keep the standalone controller, explicit admission, hosted fallback and drain behavior.
The following dispositions cover the [feature catalog](FEATURES.md) and the numbered work below.
A completed implementation can still need deployment evidence.

| Scope | Disposition and remaining evidence |
| --- | --- |
| F01–F06, Phase 0 and item 5 | Keep onboarding, artifact verification and admission checks. The runner pin and local state protections are in place. Recheck identity, permissions, proxy behavior and rollback on a clean installation. |
| F07–F14, items 6–8 | Keep recovery, capacity, isolation and audit controls. Remote drain, disconnect, delayed writes, disk-backed workspaces and worker probes require approved disposable infrastructure. The offboarding queue split is implemented. Compare it with GitHub during a real drain. |
| F15, items 1–3 | Keep the ledger and savings checks. The January comparison below narrows the earlier discrepancy. Full billing reconciliation and an observed backfill across two scans are still open. |
| F16–F19, items 4, 9, 11 and 13 | Keep recovery drills, inventory, sizing and performance measurement. Wait for an independent operator, a week of controller samples and a month of runner measurements. Small placement requires an approved canary and verified fallback. Larger classes are future work. |
| F20–F25 and item 10 | Retain tests for existing optional integrations, cache scope and outbound isolation. Real cache reuse, duplicate delivery and outbound jobs need approved consumers or fixtures. Defer new backends, signing, automation and automatic reruns pending a separate trust and product decision. |
| Item 12 | Keep separate pip and locked installs, static checks, dashboard packaging and workflow checks. They test different failure modes. |
| Conditional work and business proposals | Keep the existing deferrals and rejections. No hosted service, licensing change, new integrations or expanded trust is required for stabilization. |

### Deployment evidence (2027-01-01)

On the deployed controller, the Overview state and comparison APIs agreed with the CLI comparison
handler across all four accounts and the fleet for the current month. This used a read-only database
connection. Of 11 pool runs, two had hosted matches and nine used pool time. The CLI warned that
pool time can overstate savings. All four accounts completed
recent scans with no current unknown minutes. This does not prove recovery of a previously unknown job.

For one account the last December reading was 37 quota minutes below the ledger estimate, with
10 minutes 38 seconds left in the month. The only later recorded job used the pool and did not
count toward quota. See the [follow-up](#billing-and-dashboard-follow-up-2027-01-02) for the post-month comparison.

Six cross-repository job pairs overlapped on different workers in a three-worker pool. This leaves the
two-worker fairness drill open. All ten runners that reached their memory limit recorded some waiting,
so this sample gives no reason to relax the sizing rule.

### Billing and dashboard follow-up (2027-01-02)

**Rendered totals matched.** The live Overview and Recommendations pages showed the same
month-to-date fleet estimate as the comparison API and CLI handler at desktop and phone widths.
Two of 16 pool runs had a hosted match. Recommendations displayed both pricing bases and warned
that using pool time for the other 14 could overstate savings. All four per-account API totals
also matched the CLI handler. This checks display consistency, not the amount saved on a bill.

**Backfill remains open.** Two new jobs on one account had five minutes of unclassified use.
GitHub returned the same custom label as the ledger and no pool runner. That evidence cannot
identify a hosted rate. Keep the affected estimate unavailable until the runner type is known.
A successful correction must still be observed over two scans.

**December remains unreconciled.** GitHub's post-month usage report for the sampled account
still differed from the ledger by 37 minutes. Grouping ledger minutes by repository and UTC
completion date showed one fewer minute than GitHub on each of December 19 and 20 and 39 more
on December 21. Across December, all 515 Linux ledger entries with positive minutes
in the sampled scope matched GitHub's job durations, completion times, labels and attempt numbers
across 177 run attempts. This includes 259 entries on the three dates above. The daily totals
do not identify which individual jobs GitHub charged. Do not apply a blanket adjustment.

**Worker evidence.** GitHub confirmed a successful build step on the one-slot amd64 worker.
A browser job and a confirmed Next.js build on that worker remain open. Of 146 measured runners
since the rollout, 12 reached the memory limit. All 12 recorded some waiting. Three runners
used swap and none was OOM-killed. Keep small placement off pending the approved canary.

## Job cache

The optional [cache action](guides/job-cache.md) is on `main` (opt in by pinning a reviewed commit SHA). It has
synthetic coverage for scope, the two-UTC-date (48-hour) reuse window, compatibility and the fallback after a
lockfile change. No consumer workflow uses it
yet. A local Next.js fixture reused Turbopack data. Verify GitHub save and restore on separate
workers, concurrent writers, storage usage and net job time before wider adoption. Physical expiry
remains a GitHub setting. Controller-managed storage and deletion remain out of scope.

## Optional Demo Lab integration

The [publisher](REFERENCE.md#demo-lab-merge-publisher) has synthetic polling, retry, restart and
acknowledgment tests. Verify one approved private merge and duplicate replay against a deployed intake.
Recording and worker assignment stay in Demo Lab. This work does not clear any release gate.

## v1.0 acceptance

The [release checklist](RELEASING.md) defines five proposed gates for the owner-operated release.
None has passed. Gate 3 remains open after the [January follow-up](#billing-and-dashboard-follow-up-2027-01-02). Investigate the billing difference while preparing the worker and recovery drills.
The [eight deployment checks](#deployment-verification-checklist) feed gates 1–3.
Use the [restore drill](RELEASING.md#restore-drill) for gate 4. A local SQLite rehearsal verifies
that explicitly selecting dry mode on a restored copy clears saved live intent and pending retries.
Clean-host rollback and independent installation still need real evidence. Contributor tooling can
continue independently of release acceptance.

### Read-only deployment check (2026-12-19)

The Kubernetes controller reported healthy. A sample of 15 recent jobs matched GitHub on start time,
completion time and conclusion. This checks job history only. Two differences need follow-up:

- **Queue accuracy (gate 2).** GitHub reported every sampled outstanding row as cancelled. They belonged
  to a disabled repository. The snapshot includes unfinished local records even when they are ineligible
  for dispatch. Distinguish stale history from current demand in the queue and test disabled repositories
  without discarding recovery evidence. Do not size new workers from this count.
- **Savings parity (gate 3).** The Overview data and comparison API returned different month-to-date
  estimates for the same account. The running build lacks the shared calculation merged in #52.
  Verify both API and dashboard on the candidate, then reconcile the full billing period.
  The earlier Docker inspection below was a separate installation.

No routing, admissions, worker settings or job records were changed by this check.

## Product direction (decision recorded 2026-12-04)

This plan is for one trusted operator running CIPool on their own authorized private repositories and workers. Keep the single Python controller, SQLite, polling, the authenticated loopback access boundary, explicit admission, and the Apache-2.0 core. GitHub assigns jobs to matching runners. Evaluate open core or a hosted multi-tenant controller separately after self-hosted acceptance, a successful outside-operator setup, threat-model decisions and a supported operating model.

## Operating boundaries

Start and verify in dry run. Dry mode makes no routing writes or runner launches. Keep workers and repositories explicitly admitted, trusted private workflows only, hosted fallback and drain. Bind the dashboard to loopback and require authentication for remote access. Live use requires explicit owner approval and the verified digest-pinned non-root runner image with JIT on stdin. Keep the self-hosted controller independently operable and distinguish simulated, source-checked and real-service evidence. [Contributor instructions](https://github.com/easemyhosting-com/cipool-public/blob/c427e0b/AGENTS.md)

<a id="current-state-2026-12-28"></a>

## Current state (2027-01-01)

One operator runs CIPool **live** with four connected accounts, two of which each route one private repository. Three
workers are enabled with one slot each: one Kubernetes namespace worker (single-node K3s cluster, arm64, 2 vCPU,
`kubernetes-namespace` profile) and two rootless Docker workers (arm64 and amd64). A second Kubernetes worker, on the
controller's own node, is registered and switched off by the operator
([why](#worker-on-the-controllers-node-2026-12-28)). Each queued pool job gets one JIT runner
pod or container, deleted when the job ends. Routing is pool-first through the account reserve; GitHub-hosted runners are the
fallback when no worker is online. Merged and deployed by 2026-12-15: #41 (`pool_without_worker`), #43 (runner image
package), #44 (Kubernetes readiness profile, several workers), #45 (egress gate), #46 (several repositories, fair slot
sharing, onboarding skill), #47 (live retry after a restart refused for unknown checks), #48 (`cipool compare`, usage
ledger fix), #50 (runner 2.339.0). Since then an amd64 rootless Docker worker was added with two slots, now one
([details](#first-amd64-worker-2026-12-23)). The [current controller](#controller-release-check-2027-01-02) is `85d537d`.
It uses the [runner image from 2026-12-29](#controller-and-runner-release-check-2026-12-29).
An earlier release, `d5d53bf`, brought #104
(peak memory and CPU per job, repository launch alerts), #105 (queue priority and worker choice) and #106 (the pool stays
live while a new runner image waits for approval). Outbound workers (HW-08, #107 and #108) are
deployed but switched off.

| Evidence | Level |
| --- | --- |
| Kubernetes readiness profile: least-privilege access, admission dry runs, image pull and egress for every category (IPv4; IPv6 not applicable) on both workers | **Real**, 2026-12-14 |
| Egress gate: a runner pod is held until every gate endpoint is denied; gated probe pods ran | **Real**, both workers |
| Pool jobs: assignment, completion and pod deletion for real CI jobs on both workers | **Real**, from 2026-12-14 |
| A runner with actions/runner 2.339.0 ran a real job | **Real**, 2026-12-15 |
| Usage ledger records jobs again after the timestamp fix; `cipool compare` on real ledger data | **Real**, 2026-12-15 |
| Two repositories competing for slots; fair slot sharing | Simulated only |
| Automatic return to live after a restart with a busy runner (#47) | **Real**, 2026-12-22, one busy Kubernetes worker |
| Pool stays live on the approved runner image while a new one waits for approval | **Real**, 2026-12-24. The restart that brought the new image returned to live mode by itself on the approved one, raised `runner-update-waiting` and started a job within a minute. The new image was then approved while live, in under a minute; the pool stayed live and all three workers passed their checks. A restart with busy or waiting workers in this version is simulated only |
| Peak memory and CPU recorded per job (HW-09 step 1) | **Real**, 2026-12-24, on Docker and Kubernetes workers: 21 runners ended on the new image and 21 rows were written. No job was OOM-killed; the highest peak was 2.8 GiB of a 3 GiB limit. These peaks can include page cache |
| Queue priority and worker choice (#105) | Deployed 2026-12-24; simulated only, no real choice checked yet |
| `cipool compare` savings against GitHub's own billing | Not checked |
| Docker workers in live mode | **Real**, 2026-12-21. A rootless Docker worker passed strict SSH, pinned image and network isolation checks, completed a CI job and removed its container. Jobs on that worker later exhausted host memory while placement headroom checks were off; it now takes a job only when it has headroom. Broader release drills remain open. |
| Controller release `85d537d` | **Real**, 2027-01-02: live mode returned automatically, all three enabled workers online and eligible for jobs, no open alerts, routing and worker settings matched the pre-release backup |

### Controller release check (2027-01-02)

Controller `85d537d` replaced `62f0e65` with the runner image and settings unchanged. Observed on the deployed controller:

- The two Docker workers were drained before the restart and re-enabled afterwards. The Kubernetes worker kept its place.
- It returned to live mode by itself. The health check returned 503 while the first router cycle was pending, then 200.
- After the first router cycle, routing, repository limits, worker settings and the live approval matched the backup taken
  before the release. All three enabled workers were online and eligible for jobs, with no open alerts, and the queue and
  active runners were empty.
- No job was dispatched to verify the release. The runner pin stayed at `2.339.1`, the latest published image, with no
  runner source changes since the previous release.

### Controller release check (2026-12-31)

Controller `62f0e65` replaced `db53501` and returned to live mode automatically in under a minute.
After the first router cycle, routing and worker settings matched the pre-release backup.
On 2027-01-01 all three enabled workers were online and eligible for jobs, with no open alerts.

- **Job outcomes.** From 2026-12-31 12:12 through 2027-01-01 00:29 UTC, the controller tracked 158 completed
  jobs, including jobs without an assigned runner. Of these, 132 succeeded, 18 were cancelled, two were
  skipped and six failed. Four summary jobs reported earlier failures or cancellations. One job failed two assertions. Another
  timed out waiting for a button. The logs did not establish a pool fault.
- **Memory.** Of 138 measured runners, ten reached their memory limit and two used swap. Peak swap on those
  runners was about 736 MiB and 2.6 GiB. No runner was killed for running out of memory.
- **Partial re-runs (#130).** Of 52 job groups checked, 16 contained copies from real partial re-runs.
  Sizing counted each runner once in all 52 groups. Own-label fallback after a partial re-run still has
  simulated coverage only. Small runners remain off.
- **Overview (#131).** The live dashboard was checked at widths of 1440 and 390 pixels. The default Slot board
  and optional Briefing are available under **Settings → Overview layout**.

### Controller release check (2026-12-28)

`a6fcca7` replaced `d5d53bf` with the runner image and settings unchanged. Observed on the deployed controller:

- It returned to live by itself in under a minute. No runner was busy at the restart.
- After the first router cycle (336 seconds), routing, repository limits and worker settings matched the backup taken before
  the release. No new alert opened, and all three enabled workers were online.
- `cipool history` and `cipool sizing` answer. Worker change history and measured use per job are now deployed. Runner sizes,
  worker rules, live Kubernetes use, disk scratch for Docker workers and outbound workers are deployed but switched off.
- **Real jobs on each worker, 2026-12-28 18:53 to 2026-12-29 15:58 UTC:** 124 pool jobs of one repository ran on the three
  workers (57 and 58 on the first two, 9 on the third). 115 succeeded, 5 failed and 4 were cancelled. All 124 runners ended,
  freed their slot and left a measurement row, with no out-of-memory kill. No failure came
  from the pool: one dependency scan found an advisory, two jobs failed in the repository's own database migration step,
  and two were its summary job reporting an earlier result.
- Alerts in that time: 167 `stuck-job` (queued over 15 minutes, waiting for a free slot), 21 `poll-failed` and 1
  `spawn-failed`. All cleared by themselves; the `poll-failed` and `spawn-failed` ones within 45 seconds.
- The third worker took no job at first: it was about 80 MiB short of the runner size plus the 1024 MiB reserve. Its reserve
  is now 768 MiB, changed while live (2026-12-29), and it has completed jobs since.

### Controller and runner release check (2026-12-29)

`db53501` replaced `a6fcca7`, with a new runner image (#126 memory signals, #127 scheduled runs). Observed on the deployed
controller:

- The two Docker workers were drained first; the Kubernetes worker kept taking jobs. The controller returned to live
  by itself in about a minute and started a job on the approved runner image.
- The new runner image was then approved while live, in under a minute. The pool stayed live.
- Within ten minutes each of the three workers had finished a real job on the new image: four runners, all jobs successful,
  with memory waiting, limit hits and peak swap recorded for each. The longest wait was 0.2 seconds, with no limit hit, no
  swap and no out-of-memory kill. Only `stuck-job` alerts (jobs queued over
  15 minutes) were open.
- After the first router cycle (341 seconds), routing, repository limits, and worker and account settings matched the backup
  taken before the release.
- **Limit hits on real jobs (read 2026-12-31):** 104 runners had left the new figures. Two reached their memory limit, once
  and twice. Both ran the same browser test job on the Kubernetes worker, waited under 0.5 seconds for memory and
  succeeded. None used swap and none was killed for memory.
- The [next release check](#controller-release-check-2026-12-31) recorded swap use on two real runners.

**Scheduled runs on the pool: deployed, simulated only.** The event name, head repository and default branch were confirmed
on a real scheduled run that used a hosted runner. Still to verify: a scheduled job that completes on a pool runner.

### Worker on the controller's node (2026-12-28)

Read-only review of the Kubernetes worker that shares a 2-CPU node without swap with the controller. It was enabled for
under four hours on 2026-12-24 and 2026-12-25 and started 18 runners.

- The node's five-minute load was 2-5 before, 22-60 during and 4-5 after.
- The cluster service crashed seven times in and just after that period. The log before the crash that was read shows slow
  datastore writes and API timeouts. With the worker off, it crashed once in three days, at a load of
  about 10, with another self-hosted runner active on the node around that time.
- Runner pods are the strongest suspect. This is a correlation, not a proven cause. One runner may use 1.5 CPUs and 3 GiB,
  most of what the node has, and an outage takes the controller down too.

The worker stays off. Reconsider it only if the controller moves to another node, or after small runner sizes are proven on
other workers.

### Deployed controller check (2026-12-22)

Read-only, on a controller running `d00da87` for 110 minutes. It returned to live by itself after the rollout, and both
Kubernetes workers rejoined after a fresh check. Whether a runner was busy at the restart was not recorded.

- **Ledger time.** The first router cycle after the restart took 511 seconds. Over seven cycles the median was 349
  seconds and the last took 296. The last `ledger-sync-slow` alert closed 44 minutes after the rollout and none had
  opened in the 70 minutes since. Two accounts now finish their scans; their estimates still wait on minutes from
  runners CIPool does not recognize.
- **Ledger blocked by one job.** The other two accounts had not finished a scan this month. In each, GitHub listed a job
  of a completed run as `in_progress` although it had a conclusion and an end time, and every scan restarted there.
  Fixed, and confirmed on the deployed controller the same day: within 28 minutes of starting on `dfd7f18`, both
  accounts recorded a completed scan, and one of them gained 1,380 jobs its ledger had missed. That catch-up made the
  first router cycle take 688 seconds and used most of the request budget all accounts share, so the other account
  finished in the second cycle. The queue poller read that field too and now applies the same rule (simulated tests
  only; no queue row was seen stuck this way).
- **Restart with a busy runner.** On that rollout one Kubernetes worker was running a job. The controller returned to
  live by itself without that worker, added it back about seven minutes later, and changed no routing.
- **Shared node.** Most pods on the controller's node had restarted after failed probes, the sign-in proxy and the
  trace collector among them. That matches the proxy's one-second probe timeouts and the controller's trace export
  errors, and points to an overloaded node rather than to CIPool.
- **Node outage.** Later that day the same node stopped answering for about 20 minutes: load average passed 130 on two
  CPUs, about half of CPU time was waiting for disk, and the cluster service had just restarted after a failure, its
  seventh in two days. The first six were before this rollout. The trigger is not established. The controller process
  survived, resumed live by itself and ran 63 router cycles by the next morning with a median of 298 seconds and no
  open alert. Nothing was dispatched meanwhile, because the controller has one replica on that node. Reduce the node's
  load or move the controller before relying on it.

Measured on the two Kubernetes workers up to 2026-12-15: pool jobs ran 3.4-10.5x longer than the same jobs on hosted
runners (1 to 1.5 CPU per pod, single-threaded test settings). The operator accepts slower jobs for the hosted minutes saved.

### First amd64 worker (2026-12-23)

An amd64 Ubuntu 26.04 host that also runs other services joined as an `opportunistic` rootless Docker worker with two
slots, in the same rollout as `04e88b1`. All of this was observed on real services:

- The rootless bootstrap converted the host from the `docker` group. Afterwards the system daemon's socket answered the
  `cipool` login with "permission denied". Every required readiness check passed, and the
  owner gave a new live approval.
- **Two slots were too many.** The 7 GiB host was given two slots and a 512 MiB reserve. Two heavy jobs (a Next.js build
  and a test shard) started while they were still small, then grew. Their in-memory workspaces reached about 4 GiB, the
  host swapped, and it stopped answering SSH and the controller. The jobs were cancelled, and the host was restarted.
  The controller stayed live and kept its other workers.
- **One slot works so far.** After the restart the worker rejoined live mode with one slot and the deployment's 1 GiB
  reserve, and a
  lint and typecheck job (under 6 minutes) and a test shard with its own Postgres (under 15 minutes) both passed. A
  dependency scan had also run to the end earlier. Next.js builds and browser jobs on amd64 are still unverified. The
  pooled workflows contain no fixed CPU architecture.
- **Resuming after a slot change.** Live mode resumes a disabled worker only with the slots it was approved with. The
  worker was resumed at its approved two slots and lowered to one at once, before its first probe.
- Two setup gaps showed up before live use. A Tailscale SSH worker needs the worker tag before a tagged controller can
  log in, as [documented](guides/tailscale.md#workers-that-run-tailscale-ssh). A firewall that blocks private addresses
  also blocked the LAN resolver, so jobs could not resolve GitHub until the worker used
  [public resolvers](DOCKER.md#rootless-docker-workers).
- The operator had disabled the Kubernetes worker on the controller's overloaded node before this rollout.

Earlier that day two jobs of a pooled repository were killed (exit 137) at the 3 GiB limit on the arm64 rootless worker.
With the default memory scratch on a read-only root, rootless Docker counts workspace files as job memory, so a large checkout leaves less for the
build. Docker disk scratch is opt-in. Verification on a real rootless worker with a large job remains open. See per-job resource classes under [Next work](#next-work-in-priority-order).

### Worker onboarding follow-up (2026-12-21)

A worker passed SSH and Docker checks from the controller after a dashboard report that port 22 did
not answer. Its saved static SSH entry was missing from the active configuration. Reproduce the
dashboard path and distinguish stale inventory from connection, login and runtime failures. Let
operators select a visible Tailscale peer, verify its identity and retry setup without duplicate
registration. Keep admission explicit. End-to-end dashboard recovery remains unverified.

The deployed [`worker-offline` alert](REFERENCE.md#worker-health) covers enabled `always_on` workers
that lose Tailscale reachability or their outbound connection. The current static SSH and Kubernetes workers
use `machine-down`. Raising and clearing `worker-offline` still needs a real disconnect and recovery drill.

## Phase 0 · Prepare a safe dry run and fix confirmed failures

Review the work in these groups. Land small changes independently where their behavior and tests can stand alone. The proposed first batch is FIX-01 launch supervision, FIX-07 Docker/Podman deadlines, FIX-02 explicit disable recovery, and FIX-04 credential selection. Start DX-01 first-run walkthrough in parallel on an isolated controller. Treat these as separate work items. Build and test recovery with simulated GitHub before any live test. **Phase 0 status: review open.** The 16 findings from the first Fluffle review pass on 2026-12-07, and those from the review rounds that followed through 2026-12-08, are triaged in the follow-ups list under [Decisions before implementation](#decisions-before-implementation): each is fixed in code with simulated tests or recorded as reviewed and unchanged. Code review status is not acceptance. None of the implemented rows below is closed until its real-worker or real-service verification is done.

| Order | Outcome | Acceptance before moving on |
| --- | --- | --- |
| 1 | **Launch outcome and deadline** (FIX-01, FIX-07) | FIX-01 is implemented with synthetic subprocess and simulated GitHub/runtime coverage for delayed failure reporting, bounded backoff, and reconciliation before cleanup or duplicate placement; real worker behavior remains open. A launch window is written on the runner row before any GitHub or runtime call, so cleanup and the CLI unblock refuse while it is open, including for a launch in another process (simulated tests only). A runner that never reached the executor does not cover queued demand but keeps its slot. Repository re-admission takes the router operation lock and refuses while a routing cycle runs, so it cannot land during a recovery write. FIX-07 is implemented for Docker and Podman: persisted deadlines use GitHub’s recorded job start, startup grace and shutdown drain remain separate, and simulated recovery stays blocked when cleanup cannot be confirmed. Real Docker/Podman host behavior remains open. Kubernetes retains its creation-relative pod deadline, which can include startup. |
| 2 | **Routing offboarding and eligible capacity** (FIX-02, RTE-01, RTE-02) | The explicit disable-and-restore action is implemented: it stops placements and persists recovery only when a successful CIPool write is recorded. Disable-and-restore commits together with any in-flight routing write. In live mode, restore only the unchanged private repo with the approved App and matching observed value. Recovery reads and writes use only the GitHub App credential, never a personal token, so an owner with a personal-token override and an App now recovers through the App; with no usable App credential, recovery stays pending and shows manual steps. Every routing write records an intent before it is sent. An interrupted, failed or unknown-outcome write is marked ambiguous and alerted, and an ambiguous intent is never proof that CIPool wrote the value. A failed retry keeps an earlier ambiguous record until a confirmed write or Confirm hosted clears it. No ownership baseline is stored, because GitHub's write response carries no revision and a read-back cannot prove ownership; automatic recovery is off and every recovery is a manual confirmation. A recovery PATCH that may have been sent sets a fence (`recovery_write_fences`); re-admission, disable-and-restore and Confirm hosted refuse while it is set, and the next cycle clears fences left by a stopped process. A restore with no CIPool write, or an unknown outcome, records a `manual_recoveries` row that only Confirm hosted clears and automatic recovery never reads; disable-and-restore then returns 200 with `disabled` true, `recovery` "manual", a reason and a message. Missing provenance, ambiguous writes, public or archived repositories, changed identity, conflicting values and lost access stay out of automated writes and show manual steps. After a manual restore, use **Confirm hosted** (`POST /api/v1/repo-confirm-hosted`, CLI `confirm-hosted`): it reads GitHub, clears the blocked recovery only when the same repository ID holds the hosted value (identity is rechecked when it commits), and does not re-admit the repository. Re-admission checks the reviewed repository identity, refuses while a routing cycle runs, and clears recovery only when the repository becomes enabled, verified, private, unarchived and accessible with the same identity. Recovery re-verifies the repository ID and `CI_RUNNER` value before the write and re-checks the ID after it; a mismatch blocks recovery and is reported. Recovery rechecks write admission, rotates pending repositories across cycles, and runs under a hard deadline (at most two fifths of the write window, never the final fifth, which stays for ordinary routing). A request still running at the deadline is abandoned; a write that may have been sent is reported as an unknown outcome and re-read next cycle. Simulated coverage is in place; the Fluffle review (2026-12-07) is open and real disposable fixture verification remains open. Residual risk, not fixed: GitHub documents no conditional update for variables and no repository-ID-addressed variables endpoint, so a maintainer edit that lands in the narrow gap between the last read and the PATCH can still be overwritten. `updated_at` has one-second resolution, so an operator edit in the same second as the baseline cannot be told apart. Exclude draining or ineligible workers from routing decisions and test the only-healthy-worker-is-reserved case. RTE-02 (eligible healthy capacity) is implemented with simulated router coverage only; real-worker verification remains open. Keep GitHub’s queued jobs separate from future routing. |
| 3 | **Credential scope and go-live admission** (FIX-04, FIX-05, FIX-06, CTL-02, ISO-03, ISO-04) | FIX-04 is implemented with simulated coverage: App-backed requests fail closed when App resolution fails; real App installation and permission behavior remains unverified. FIX-05 is implemented with simulated coverage of exact repository and role selection, cancellation, identity and scope drift, bounded deadlines, direct-grant verification, drain, and partial outcomes. Real personal and organization invitation behavior, App authority, and resulting roles remain unverified. GitHub may grant access directly to organization members or Enterprise Managed Users in the same enterprise; only pending invitations require recipient acceptance. FIX-06 is implemented with simulated coverage. API, CLI and startup use the configured repository and worker, typed approval and fresh readiness checks. Startup falls back to dry run when saved approval or evidence fails. Settings shows how to configure `[readiness]` when a refusal has no repository or worker scope, alongside the failed checks. Emergency dry mode requires neither. CTL-02 adds a report-only CLI for a repository and rootless Linux Docker worker. ISO-03 adds an opt-in egress probe with per-destination and IP-version evidence. ISO-04 requires fresh Linux and Docker rootless evidence. Tests use simulated services and local SQLite. Real App grants, repository access, worker rootless mode, egress, SSH host keys, available disk and cached image metadata still need profile verification. The Docker profile pulls the pinned image on the verified rootless daemon. A local fixture confirmed success and refusal with a cached digest after its registry stopped. Verification on the selected worker remains open. |
| 4 | **Worker health and local permissions** (FIX-03, FIX-12, FIX-09, FIX-10, FIX-08a) | Give occupied and unknown slots a reason and a safe reconciliation path. Alert once on stuck work without requiring auto-reap. Protect app-owned SQLite state and sidecars. Match SSH verification to the actual connection. Verify effective memory and scratch limits on the selected worker profile. |
| Parallel | **Fresh first run and artifact check** (DX-01, SUP-01, SUP-03, CRED-06) | **Real-service evidence (2026-12-06):** A private disposable App completed the public HTTPS callback and was installed only on its selected private fixture repository. `cipool auth check` returned HTTP 200 for repository and billing access via the App. A disabled two-slot worker passed its SSH/Docker check over Tailscale. The billing flow expired in the verified owner session, and CIPool showed retry guidance. No new flow was started, so explicit consent cancellation/denial remains unverified.<br><br>**Local phone emulation:** A fresh isolated dry-run controller was checked at 390 CSS px in a touch-enabled iPhone browser context. This was not a physical phone and did not exercise GitHub consent. The document had no horizontal overflow; both navigation strips scrolled horizontally. Touch activated the owner/name fields, organization checkbox, permission disclosure and Settings navigation. Keyboard activation reached the skip link, Settings and permission disclosure. The GitHub submission stayed disabled.<br><br>**Read-only safety check:** In this isolated fixture, `cipool auth check` returned `(none)`. `cipool router` without `--apply` returned `(none)` and confirmed no `CI_RUNNER` write. State showed `live:false`, no repositories or workers, an empty queue and no runners. No routing write or runner launch occurred. Keep DX-01 open for explicit billing consent cancellation/denial and retry guidance. Separately check the selected artifact's digest, provenance, architecture, version and anonymous pull availability. |
| After initial fixes | **Report-only policy** (RTE-07, TRU-01, TRU-02) | Demonstrate findings for risky workflow patterns and unexpected runner registrations. The report helps review a workflow. The pre-canary repository admission check uses a verified workflow scope and revision, with GitHub-side restrictions and labels as the scheduling boundary. |

Start each new verification profile in dry run. Leave approved live deployments in their existing mode. Code, simulation and isolated-service evidence should be recorded separately. A phase is ready when its acceptance evidence is available and unresolved issues have owners. PR count, elapsed time and number of tracker issues are planning details.

### Small Phase 0 tasks to pick first

| Item | Scope | Evidence to close it |
| --- | --- | --- |
| **FIX-09 · Private SQLite state** | Implemented for new state. | Local fixtures under umask 022 verify private state and sidecars. Existing storage requires operator review. |
| **FIX-10 · SSH connection checks** | Implemented. | Simulated checks use SSH configuration for aliases and custom ports and enforce safe client options. Real host and proxy verification remains open. |
| **FIX-12 · Stuck-runner alerts** | Implemented. | Simulated default health passes produce one deduplicated alert while leaving the runner and worker unchanged. |
| **FIX-07 · Docker/Podman job deadline** | Implemented in controller recovery. | Fake-clock tests cover expiry, persisted deadlines, unreachable workers and drain. Real Docker/Podman host behavior remains unverified; a disconnected worker cannot confirm cleanup and remains blocked with an owner recovery alert. An opt-in worker-side lifetime watchdog (`runner.worker_lifetime_watchdog`, default off; grace `runner.worker_lifetime_grace_seconds`, default 900) can remove a container whose job start the controller never observed. Simulated command tests cover it; its behavior on a real worker is unverified. It retries removal with backoff until the runtime confirms the container absent, and an inconclusive inspect does not cancel it (simulated command tests). It refuses to start on a worker with neither a `timeout` that accepts `-k` nor `perl` (unverified on BusyBox), and after the launch ends it keeps watching for a late container for the controller's launch window. Its deadline is read from the worker's clock (`date +%s`), not from a timer process whose PID could be reused; a worker whose `date` cannot print epoch seconds is refused at launch (simulated command tests). A simulated delayed startup exposed a race between the runtime launch and watchdog process group setup. The launch now waits for the watchdog to arm. Local shell tests cover delayed, failed and stalled setup with a fake runtime and a bounded readiness read. Verify forced stops on the selected worker. Known gaps before it can be default-on: whether the watchdog outlives the controller depends on how the controller stops. On a local worker the shipped supervisors end the launch client, and the watchdog with it, when the controller stops. On a local worker without `perl`, an operator's forced unblock also ends the watchdog, so a container created after that stop depends on controller cleanup (documented in DOCKER.md; simulated real-shell test). A terminal controller stopped with Ctrl-C leaves both running after a replacement starts (see the launch-client limitation below). On an SSH worker the watchdog ignores the dropped session's SIGHUP (unverified on real hosts). Its creation-relative clock can also end a job before the controller's job-start deadline. |

These can be selected independently of the larger first-batch fixes. They do not require enabling live mode.

## Phase 1. One owner-approved live canary

Use one disposable rootless Linux worker, one private repository and one reviewed non-deployment test workflow. No pooled workload from an unrelated trust domain. Other runtime profiles have their own acceptance.

1. Verify GitHub billing and repository access, host identity, SSH/runtime access and a pre-live drain check. Run `cipool readiness --repo OWNER/REPO --worker WORKER --probe-worker` and require `worker_rootless` to pass. Run the [egress probe](REFERENCE.md#worker-egress-probe) with approved listening fixtures and record real results for required public access and blocked tailnet, LAN, metadata, sibling and host traffic, including applicable IPv6 paths. Confirm the exact digest-pinned non-root image accepts its JIT payload through stdin. Verify effective CPU, memory, PID, deadline and scratch constraints.
2. Use an isolated repository fixture. Confirm the workflow scope and approved revision for every workflow able to match the canary labels. Refuse new runner provisioning if that scope is stale, incomplete, or includes a known hosted-only match. Lint supplies findings. GitHub-side restrictions and fixture isolation supply the scheduling boundary. Treat scope or revision changes with a matching runner already available as an incident or drain condition. Verify exclusions and owner approval before enabling live.
3. Record actual assignment, start, completion and cleanup. Observe an active job finish while drain prevents new placements. Record unknown or interrupted cases and reconcile GitHub and worker state before retrying.
4. Preserve an explicit offline manual GitHub recovery path. Enter dry mode, restore the intended hosted setting through the owner-approved recovery path, verify read-back, then observe a **new** hosted job. Account for existing queued jobs separately. Test a delayed write and restart initially with simulated GitHub. Rehearse on a dedicated approved real fixture only when it has a bounded recovery procedure.

If any prerequisite is inconclusive, keep that profile in dry run. A fresh first-run walkthrough, local tests and a published-image smoke cover different evidence from a live canary.

**Evidence so far (2026-12-07, partial).** A watched live canary on one rootless Docker worker confirmed the digest-pinned non-root image accepts its JIT payload through stdin, the router wrote `CI_RUNNER` and the rollback deleted and read it back as absent, an active job finished after the worker was drained with no new runner spawned, and the follow-up run started without a pool runner. The isolated repository fixture, network egress checks, effective resource-limit evidence, delayed-write and restart recovery, and the remaining items above are still open.

**Evidence on Kubernetes workers (2026-12-14 and 2026-12-15).** The `kubernetes-namespace` profile passed every required check on two real K3s workers, including egress denial for the tailnet, LAN, metadata, sibling and host fixtures with each fixture confirmed listening. Real CI jobs were assigned to runner pods, completed, and the pods were deleted. Found and fixed on the way: a cluster-wide Sealed Secrets RoleBinding granted every authenticated identity `services/proxy` (`k8s_access` failed until the deployment removed it); a disk-backed scratch volume of 1Gi evicted a job during dependency install (`tmpfs_size` raised in the deployment); a restart while a runner held the namespace's one-pod quota left the controller in dry run (#47). Still open from the list above: the isolated repository fixture, delayed-write recovery and drain during an active job on these workers.

### Offline rehearsals (2026-12-18)

From the repository root with the controller dependencies installed, run
`python -m unittest discover -s tests -p 'test_*_rehearsal.py' -v`. The fixture check uses local Git.
The controller tests use SQLite with simulated GitHub, billing and worker responses.

| Scenario | Evidence and outstanding acceptance |
| --- | --- |
| [Isolated fixture](guides/going-live.md#check-an-isolated-canary-fixture) | Local Git rejects a different revision, workflow edits and extra files. A private remote, reviewed refs and a real dispatch remain open. |
| Delayed write and rollback | A delayed pool write overwrites an offline hosted restore after SQLite reopens. Confirmation stays blocked until a second restore. Rehearse with a bounded disposable GitHub fixture. |
| Contention | Two repositories each get a slot before the older burst finishes. A pending pod deletion holds its slot. Repeat on two real workers. |
| Active drain | A busy pod finishes and is removed. New work waits for the other worker. Repeat on Kubernetes. |
| Busy restart | 2026-12-21, real: a release rollout restarted the deployed controller with one Kubernetes runner busy. It returned to live mode without operator action and made no routing change. That probe passed, so deferral was not exercised. A quota refusal on a Kubernetes worker with its own busy runner defers only that worker, and live mode returns at once. The worker rejoins after its probe passes. Simulated, including the end-to-end restart rehearsal. Observe on a deployed controller. |
| Ledger backfill | An unknown job crossing the month boundary gains a hosted label on rescan despite a completed-attempt marker. Compare with real job metadata. |
| Savings | Overview and comparison agree after backfill, retaining pool-time pricing for the unmatched job. Simulations check that Overview and the CLI round the fleet estimate once and that all accounts in a snapshot share one cutoff through month rollover. Verify a full month against billing and the deployed dashboard. |

### Deployment verification checklist

These checks remain open. Use the offline rehearsals above to prepare. Before a deployment check, record the
controller version, UTC observation window, approved scope and expected result in a private operator log.
Give each check a separate outcome (passed, failed, inconclusive or blocked) and record any missing evidence.
Keep raw output and identifiers private. Publish only sanitized conclusions.

Start in dry run. Confirm the deployed build supports the commands below. If access, readiness or a prerequisite
is missing, record the blocker. Any live exercise requires explicit owner approval, the
[canary prerequisites](guides/going-live.md) and a bounded [rollback plan](guides/rollback-and-drain.md).
Use separate exercises for contention, restart and drain so their effects can be distinguished.

| Check | Evidence to collect |
| --- | --- |
| Private fixture | Compare the remote revision and all matching workflows with the [reviewed fixture](guides/going-live.md#check-an-isolated-canary-fixture). Verify hosted dispatch first. During the approved canary, correlate GitHub assignment, start and completion with runner cleanup. |
| Fair sharing | For equal-priority bursts from two approved repositories with both queues pending and two eligible one-slot workers, record queue, placement and GitHub assignment times. Each repository should get a runner before the first burst finishes. Distinguish controller placement from GitHub assignment. |
| Busy restart | On an approved restart with a busy pod, capture the saved approval decision and readiness reasons. If quota leaves only unknown blockers, observe live mode at once with that worker deferred, job completion, pod cleanup and the worker rejoining after fresh checks pass. Manual intervention leaves automatic recovery unverified. A failed required check must keep the controller dry. |
| Active drain | Follow the [worker drain procedure](guides/rollback-and-drain.md#drain-a-worker). Correlate the drain time with the running job finishing, pod deletion and subsequent placement decisions. Confirm no new placements on the draining worker while eligible demand remains. |
| Delayed write | Use only a disposable, owner-approved fixture. Follow the [rollback procedure](guides/rollback-and-drain.md#roll-back-a-repository) through restart and repeated read-back. Record any late change and the final stable value. Confirm a new hosted job separately from jobs already queued. If no late write occurred, leave that timing case open. |

For the usage checks, align the account, accessible private repositories and collection cutoff. Keep the
[comparison method](REFERENCE.md#what-the-pool-costs-in-time-and-saves-in-money) with the observations.

- **Ledger backfill.** Trace a completed job with initially unknown classification through a later GitHub
  metadata update and two scans. Verify the corrected category and minutes once, with no duplicate on the
  next scan. Record any remaining unknown minutes. If no qualifying job occurs, leave this check open.
- **Dashboard parity.** Compare `cipool compare --owner OWNER --days 0` with that account's Overview for the current
  month. Compare all accounts in `cipool compare --days 0` with the Overview fleet total and Recommendations → Hosted versus pool for the same window.
  Compare the fleet total directly. Each account rounds separately for display.
  Check both a hosted median and an unmatched job priced from pool time, including the warning.
- **Monthly reconciliation.** Retain the month-to-date comparison before rollover and record any gap to the
  end of the month. Reconcile a full month of job attempts and durations with GitHub usage and billing,
  accounting for rounding, included minutes and rates. Report discrepancies and uncovered intervals.
  Estimated savings describe hypothetical hosted runs and cannot be read directly from an invoice.

## Phase 2 · Dependable everyday operation

**Several repositories under one live scope.** A deployed controller passed readiness for two repositories and two workers. Real jobs from one repository ran sequentially under a one-slot cap and cleanup released the slot. Priority at slot release, live worker resume and equal-priority contention have simulated coverage only. `[readiness] repositories` lists every pooled repository; dispatch interleaves repositories of the same priority. Still to verify on real services: two repositories queuing at once against two one-slot workers, with each getting a runner and neither waiting for the other's whole burst.

Promote work when the canary or later operator evidence exposes demand. Prove two authorized repositories or accounts under contention before expanding. Validate dollar and SKU billing against actual data, management of offline capacity, backup and restore, and one outside operator’s installation before broader claims. Add targeted workflow change checks, disk admission, runner inventory, credential rotation and per-job routing in that order when they address a measured issue. Keep the controller independently operable. Name three follow-ups now: reliable alert delivery (FIX-11), exhausted-allowance policy (RTE-08), and forecast (USE-01) after current-SKU billing and coverage are trustworthy. Treat early exhaustion as operator-reported demand. Verify its frequency and cost in the billing samples.

**Built: hosted versus pool time and saving per job** (`cipool compare`, `GET /api/v1/comparison`). Run against real ledger data on 2026-12-15. Still open: compare a month of a pooled repository's jobs with GitHub's own job durations and billing, and verify the Overview and Recommendations estimates on the deployed dashboard. The checkout uses the same hosted-median estimate as `compare` when a hosted match exists.

**Partially implemented worker timing history.** Recommendations groups completed job timings by worker when the job and runner records match the same repository. Tests use simulated history. Verify these samples on deployed workers before using them for adaptive timers, which remain planned.

### Contributor tooling and release operations

The contributor pilots run alongside outstanding Phase 0 verification in separate, focused PRs. They do not close any acceptance checks. These improvements must not change or require the end-user `pip install .` path, and they are not prerequisites for the Phase 1 canary.

- **Repeatable development environment.** The `uv` pilot is complete. On Python 3.11 and 3.14, fresh environments installed with `uv sync --frozen`, ran the Python suite, and verified the installed CLI and packaged worker bootstrap. The Python 3.14 CI job uses `uv sync --locked` to reject stale dependency metadata. CI also lints workflow definitions and compares the dashboard export with the installed Python package. `pip install .` remains the supported user and deployment path.
- **Lint and static types.** Ruff lint and format checks and Pyright basic type checks cover `cipool/bootstrap.py`, `cipool/capacity.py` and `cipool/preview.py`. Expand the scope as modules are ready. Use Pydantic at boundaries that need runtime validation.
- **Documentation and release cadence.** Keep operator and contributor docs updated in the PR that changes the described behavior. Publish the current docs site after each merge to `main` and retain manual dispatch for recovery. Address security and critical fixes promptly; target a user-facing release about every 4–6 weeks only when a coherent release has passed its acceptance gates. Before release, update the changelog and notes; verify required checks, review, version/tag, artifact digest, provenance, SBOM, architecture and install smoke; confirm docs publication; and record simulated and real-service evidence separately. Keep docs unversioned until multiple supported versions justify versioned docs.

The work is tracked as follow-up items in Linear. Use the [public release checklist](RELEASING.md). Keep release operations gated on Phase 0 completion.

## PR #52 review follow-up (2026-12-18)

PR #52 merged into `main` at `b67d36e` after review of all ten CodeRabbit findings. Docker approval and ledger rollback changes are
tracked below. The workstation client now loads without the Unix controller imports, rejects empty destinations,
normalizes IPv6 for OpenSSH and accepts Kubernetes pod names up to 253 characters. The shipped host unit has
an explicit `--systemd` route over SSH. Compose instructions use container exec. Tests simulate dispatch and
missing Unix modules. Native Windows, SSH to a service host and Kubernetes exec still need deployment checks.
The onboarding skill checks automatic admission in the configuration file. Contributor instructions cover
refreshing the Python lock. The second review added provider-generated kubeconfig context support and corrected the worker timing status.
The Docker recovery command below has simulated coverage only.

## Next work, in priority order

Each item names what done looks like. Keep evidence levels separate (simulated, checked against the code, real).

1. **Verify on real services what is simulated.** Two repositories queuing at once against two one-slot workers (each gets a runner; neither waits for the other's whole burst). `cipool compare` against GitHub's job durations and billing for a month.
   The [own-label check](SIZING.md#github-label-check-2026-12-30) covered GitHub assignment with and without a matrix, reusable calls and a single-job re-run. Still to verify: [`--exact` with shared labels](REFERENCE.md#exact-job-targeting) and competing jobs. Priority and worker choices have simulated coverage only.
   **Deployment check, 2026-12-17:** the reachable Docker controller reports dry run, an empty queue and no running jobs. Its deployed image predates `cipool compare`. The available Kubernetes worker credentials cannot list nodes or pods, so this inspection could not verify worker readiness, fairness, or busy-runner restart recovery. No production state was changed; all three real-service checks remain open.
2. **Savings shown to the operator.** Implemented in the checkout. The Overview uses the same month-to-date estimate
   as `cipool compare`. Recommendations shows timing and estimated savings per job, including when pool time is
   used because there is no hosted match. The [January follow-up](#billing-and-dashboard-follow-up-2027-01-02) confirmed the rendered fleet totals and fallback warning. Monthly reconciliation remains open.
3. **Ledger estimate fallback.** Legacy completed-attempt markers and cached history could skip jobs with billable `unknown` rows. The collector revisits them and reclassifies only when runner metadata supports it. Jobs whose labels are already stored are reclassified locally instead of fetched again: on a deployed controller on 2026-12-22, repeated fetches of such runs took most of the shared request limit and kept scans from finishing. After rollout two accounts finished their scans and the slow-scan alerts stopped; two others were blocked by a separate fault ([deployed check](#deployed-controller-check-2026-12-22)). A recheck marker applies only to the same month, cache version and frozen windows, so an older collector rebuilding a window cannot suppress another check. Unresolved minutes still block estimates. Simulated coverage added. All four accounts completed scans in January. A specific correction still needs to be followed through two scans.
4. **Worker sizing guidance.** The [Kubernetes sizing guide](KUBERNETES.md#size-a-worker-from-observed-jobs) covers CPU and memory limits, kubelet reservations and keeping heavy jobs hosted. Pool jobs ran 3.4-10.5x slower on 2 vCPU nodes.
   Docker workers are covered in [size a Docker worker](DOCKER.md#size-a-docker-worker-for-placement). A deployed Docker
   worker that shares its host with other services ran out of memory under pool jobs without placement. With placement on,
   its available memory stayed below one runner plus the reserve most of the time, so it was online but took few jobs.
   Since its reserve was lowered on 2026-12-29 it takes jobs, but its other services still leave it just short at times.
   The Workers page explains the shortfall, and each worker can set its own reserve as a fixed amount or a percentage. Per-worker runner
   sizes (a larger runner on a larger host) remain open; see per-job resource classes below.
   Use the Recommendations page or CLI to compare measured job times across workers and spot runs approaching
   40 minutes. Before using history to influence placement, verify enough samples for the same job and worker
   configuration. Any time-based preference applies only among workers that meet the job's existing labels,
   access restrictions and capacity requirements.
5. **Runner version upkeep.** The source now pins actions/runner 2.339.1 by its multi-platform index digest. An image built from that source was approved on 2026-12-24 and ran real jobs; the current image, built from `db53501`, was approved on 2026-12-29. For each later release: publish after the pin lands, repin the deployment, rerun readiness and [approve the new image](REFERENCE.md#changing-runner-while-live). The pool keeps running on the approved one until then.
6. **Phase 1 real-service checks.** The [offline rehearsals](#offline-rehearsals-2026-12-18) cover the local fixture, delayed-write recovery after restart and active drain. Verify the remote fixture and rehearse recovery and Kubernetes drain under owner supervision.
7. **More Docker workers.** The first amd64 worker joined on 2026-12-23 and ran out of memory with two slots
   ([evidence](#first-amd64-worker-2026-12-23)). It now runs one. A build passed. Verify a Next.js build and a browser job on it.
   Placement now refuses a runner when all active runners at their full memory limit, plus the memory other services
   use, would not fit. It measures CIPool's own containers from cgroup v2 so their use is not counted twice (simulated
   tests, and one local check of the reading on a Linux Docker engine). Still to verify on a real worker: that the
   `cipool` login can read the figures over SSH with rootless Docker and with Podman, and that a two-slot host refuses the
   second job. Only containers placement still counts as active are measured. Routing still counts an idle worker
   whose other services leave no memory for one runner as online. Changing that would send such a repository's jobs to
   hosted runners while minutes remain, so it waits for an owner decision.
   Disk-backed workspaces for Docker workers are deployed but switched off: verify them with a large job on a real
   rootless worker. A macOS worker stays registered with no slots.
8. **Docker workers in live mode.** A rootless Docker worker ran a real job on 2026-12-21 ([current state](#current-state-2027-01-01)). The full readiness check pulls the exact digest on the verified rootless daemon. Still open for release gate 1: refusal of a replaced or wrong daemon and a context change on a real worker (simulated coverage only), and the [onboarding follow-up](#worker-onboarding-follow-up-2026-12-21).
9. **Per-job resource classes.** Every pool runner gets the same 3 GiB / 1–1.5 CPU, so a repository's heaviest job
   (for example a Next.js build with its TypeScript pass, Postgres and Playwright in one job) can be killed by the pod
   or host memory limit. Let a repository or job label request a larger class, and place it only on workers that
   offer it. Choose the classes from [measured use](#job-sizing-from-measured-use). Until then, split heavy jobs or keep
   them hosted.
10. **Recover jobs lost to a killed runner.** When a job's runner is OOM-killed, GitHub reports "lost communication"
   and the job fails. Consider one opt-in, bounded automatic rerun for runner-lost failures only, and give the runner
   listener a lower OOM priority than job processes so failures surface as exit 137.
11. **Measure before optimising the controller.** `cipool status` and the dashboard now report the controller's
   resident memory, CPU and per-loop cycle times ([controller resource use](REFERENCE.md#controller-resource-use)).
   Collect a week of figures from the deployed controller under real queues. Decide from them whether a loop needs
   work: for example, splitting `engine.py` or `router.py` by concern, caching
   repeated reads, or moving a measured hot path out of Python. File size alone is not the reason to change. Keep
   each change measured against the same figures.
12. **Contributor tooling.** The `uv` pilot is complete. The [Ruff and Pyright pilot](#contributor-tooling-and-release-operations) checks `cipool/bootstrap.py`, `cipool/capacity.py` and `cipool/preview.py`. Expand coverage one module at a time.
13. **Measure each job's CPU and memory, then place by size** (HW-09). Job times are already recorded for hosted and pool
   runs. Recording CPU and memory is deployed, and real jobs are recorded on Docker and Kubernetes workers since 2026-12-24.
   The figures are shown since 2026-12-28, with memory waiting, limit hits and peak swap since 2026-12-29. Small
   runner sizes are deployed but switched off. Next, select a measured job and seek owner approval for a small-runner
   canary. Verify on GitHub that a competing job cannot take an own-label runner that lacks a label the job
   requires. Check placement when only a small runner fits, then verify fallback to standard.
   See [job sizing from measured use](#job-sizing-from-measured-use).

### Job sizing from measured use

Researched 2026-12-23. Step 1 is deployed and records real jobs since 2026-12-24. Steps 2 to 4 were built on
2026-12-25 and deployed on 2026-12-28 ([job sizing](SIZING.md)). Measured use is shown; live Kubernetes use, sizes and
worker rules are off by default and switched off. Without sizes, every Docker runner reserves
the same CPU and memory. With placement on and a 3 GiB runner size, a worker with 1.5 GiB to spare takes no job, even
one that needs 300 MiB. Kubernetes workers use slots and fixed pod requests instead.

**What is available**

| Fact | Hosted runner | Pool worker |
| --- | --- | --- |
| Run and queue time | Recorded. `cipool compare` shows the medians per job | Recorded. `cipool recommend` shows them per worker; `compare` combines all pool workers |
| CPU and memory limit | Published: [2 CPUs and 8 GB](https://docs.github.com/en/actions/reference/runners/github-hosted-runners) for a standard Linux runner on a private repository | Known from `[runner]`, `[placement]` or the Kubernetes worker's limits |
| Peak memory, CPU use | GitHub's [Actions metrics](https://docs.github.com/en/actions/concepts/metrics) describe run time, queue time, failures and minutes, not CPU or memory. Measuring needs a step inside the workflow | Recorded from the runner's own cgroup |

The [cgroup v2 counters](https://docs.kernel.org/admin-guide/cgroup-v2.html) that matter are `memory.peak`, `memory.stat`,
`memory.events` (`oom_kill`) and `cpu.stat` (CPU time and time throttled by the limit). One job read this way on a real
rootless worker had peaked at 2.8 GiB of its 3 GiB limit. When read, 1.8 GiB of its memory was in-memory workspace files
and about 0.6 GiB was process memory. It had used 155 seconds of CPU time and recorded 289 seconds of throttling. A
disk-backed workspace and more CPU would probably help that job more than a higher memory limit. One sample is not a sizing rule.

**Steps, each useful without the next**

1. **Record (built 2026-12-23).** Deployed. The runner image that prints the figures was approved on 2026-12-24 and real jobs are recorded since. The runner prints one bounded line when its job ends, and the controller
   stores the figures with the worker, architecture and workspace type ([measured use](DOCKER.md#measured-use)).
   The alternative was for the controller to sample Docker workers during its probe. That needs no new image and a job
   cannot forge it, but it misses the end of a job, adds load to every probe and cannot cover Kubernetes, where the
   credential cannot run commands in a pod or read metrics. The printed line can be lost (a killed runner, a controller
   restart) or forged by a job, so a missing line is stored as missing and the figures are advice only.
   *Checked in local Docker (arm64, cgroup v2) with a stand-in listener:* a normal exit, a read-only root, a stop signal, a
   force-killed container (nothing recorded) and an out-of-memory kill (counted). The real listener was only started
   with an invalid config. *Checked on real jobs, 2026-12-24:* rootless
   Docker workers over SSH and a Kubernetes worker wrote a row for each of the 21 runners that ended. `kubectl` may still
   miss output written just before a pod ends.
2. **Show (built 2026-12-25).** `cipool sizing`, `GET /api/v1/sizing` and Recommendations → Measured use
   ([job sizing](SIZING.md#measured-use-per-job)): median, 95th percentile and highest of each figure per repository,
   workflow, job, architecture and workspace, with sample counts, kills and runs that reached their limit. Tested
   with simulated job history only. Still to do: per-worker times from
   `recommend` next to the hosted median, and whether CPU, memory or neither limited the job.
   **Live use on Kubernetes (built 2026-12-25, off by default):** per runner pod and per node, from a namespaced
   metrics-server read or a read-only Prometheus URL ([sources compared](SIZING.md#sources-compared)). Checked on a
   throwaway K3s cluster; not yet on a real worker.
3. **Recommend (built 2026-12-25, off by default).** Small or standard per job and architecture from the highest peak
   of its latest runs plus a margin, after 10 successful measured runs; the owner approves small per job, and any sign
   of an out-of-memory kill moves it back to standard without asking ([sizes and worker rules](SIZING.md#sizes-and-worker-rules)).
   Large is left out: in the simulation a job moved to a size no worker could hold waited up to a day. Worker rules
   such as `standard:1,small:1` and `small:2`, and per-runner limits in every slot, CPU and memory check, are built.
   A read-only check on 2026-12-30 applied the deployed rule to real measurements. Five ARM64 job groups
   qualified for 1 GiB with a 25% margin. Some job records shared a runner measurement. Counting each runner
   once in a separate check changed one qualifying count from 18 to 17. All five still qualified with 14–20
   successful measured runs each, of which only 2–4 per group reported swap. No job was approved or resized.
   Deployed sizing counts each pool runner once before selecting the latest runs. Simulated tests show
   that a copied success cannot supply a missing sample or push an out-of-memory kill out of the window.
4. **Place (built 2026-12-25, off by default; controller placement simulated only).** A job approved small runs in a small runner
   only under the own-label contract, registered with that one label and checked against GitHub's response
   ([labels](SIZING.md#labels)). The [private GitHub check](SIZING.md#github-label-check-2026-12-30) passed
   on isolated standard-size runners. Investigate the [listener's post-job exit](DOCKER.md#read-only-root-filesystem)
   without weakening the read-only root. The historical label check now recognizes [copies from partial
   re-runs](SIZING.md#github-label-check-2026-12-30) in simulation. Distinct executions, uncertain matches
   and repeated reusable workflow calls still force standard. The [live check](#controller-release-check-2026-12-31) confirmed
   sizing counts. Verify own-label fallback after a real partial re-run. The original plan follows.
   Let a job opt into a class with a label, and check a worker's headroom against that class. Prefer the
   worker with the best measured time among those that fit. A label added to the small runner is not enough: GitHub gives
   a runner [any matching job](REFERENCE.md#known-limitations), and a runner's extra labels exclude nothing, so a small
   runner that also carries the standard labels could receive a heavy job. A small runner must therefore leave out a
   label that standard jobs ask for, which changes how the controller assigns runner labels and finds pool jobs.

**Hosted measurements are optional.** An opt-in workflow step could report the same counters from a hosted runner. A
job's first pool runs give the same answer for pool sizing without editing workflows, so start there.

**Before using the figures:** `memory.peak` includes reclaimable page cache, so it can overstate need; compare it with sampled
process and workspace memory. Samples are kept as long as the job history. A new runner image waits for
[approval](REFERENCE.md#changing-runner-while-live) while the pool keeps running on the approved one. This work supplies the evidence for per-job resource classes
(item 9) and the routing contract RTE-06, and does not replace the placement fix in item 7.

**Done when:** a month of real pool jobs has recorded peaks, one small job runs on a worker that could not fit a
standard runner, and no job is OOM-killed because of its class.

A learned rule cannot promise that last point: a job that suddenly needs more memory dies once in a small runner before
the rule reacts (in the simulation, about 15 extra kills per 1,000 small starts on a "spiky" mix). The owner should
set a number instead, for example fewer than 1 in 200 small starts.

**What else to measure.** Ranked by value for sizing against cost. The first two are deployed. Cheap means a file the
runner's shell already reads, or data the controller already receives.

| Rank | Signal | Value | Cost |
| --- | --- | --- | --- |
| 1 | Memory pressure stall time (`memory.pressure`) and `memory.events` `max` | Tells a job that fills the page cache (peak at the limit, no harm) from one that is short of memory. Today such jobs are never offered small | Deployed 2026-12-29: recorded and shown, not used to choose a size |
| 2 | Swap use (`memory.swap.peak`), and `--memory-swap` equal to `--memory` | Docker allows as much swap again when the host has swap, so a 1 GiB runner can quietly use 2 GiB and its peak hides it | Peak swap deployed 2026-12-29 and counted as needed memory by the size rule (off). Turning swap off for runners changes behaviour and needs the owner |
| 3 | Disk written and workspace size (`io.stat`, `du` of the work folder at the end) | Disk-backed workspaces and full disks are the next limit once memory is right | Cheap for `io.stat`; `du` takes time on big checkouts |
| 4 | Image pull time and cache hits per runner start | Runner start is already shown; splitting pull from registration shows whether pre-pulling helps | Moderate: timing around the container start in the controller |
| 5 | Step times beyond set-up, checkout and cache | Shows which step a slow pool job loses time in | Free: GitHub's job list already has every step; only grouping is missing |
| 6 | CPU bursts (`cpu.pressure`, or sampled usage) | Average cores hide bursts; needed before small gets fewer CPUs than standard | Cheap for `cpu.pressure`; sampling costs probe time |
| 7 | Network bytes per job | Explains slow registries or downloads | Moderate on Docker (per-container counters), not available from cgroup v2 alone |
| 8 | Host figures for Docker workers from node-exporter | Already covered by the placement sample; adds history | Low value while one Prometheus per host is not common |
| 9 | GPU or hardware counters | No pool job needs them | Not worth it |

Signals 1 and 2 came first: without them the rule cannot tell cache from need, which is the main reason a job is not
offered small today. They are deployed since 2026-12-29 and recorded for real jobs on all three workers. Before that, the
real counters were read in a local Docker container (arm64, Linux 6.8). In one short run each under a 256 MiB limit, a job that only filled the page cache waited about 3% of
its time and one short of memory about 6%, so waiting alone may not separate the two. Next: collect real jobs, then decide from those figures whether a job
that reached its limit without waiting for memory may be offered small. The rule still refuses such a job.

### Outbound workers (HW-08)

Built 2026-12-23, merged 2026-12-24 (#107), off by default: [outbound workers](OUTBOUND_WORKERS.md). Unit tests cover the protocol, leases, expiry, replay, revocation and
dispatch with a fake GitHub. A container test runs the shipped containers with a stand-in controller over TLS and a stand-in job that tries to
get out. Checked on Docker Engine 29.2 in a Colima VM on arm64.

**Next, in order**

1. Readiness checks for this worker type, so live mode can accept it: image digest, session, and the network probes run from the worker. Until
   then a controller starts no job on it.
2. A real job from a private test repository, agreed with the owner. It can come first with a GitHub runner registration made by hand and the
   stand-in controller. Find out which tools ignore the proxy.
3. Publish the worker image with provenance, so a computer needs no checkout.
4. Publish the worker API's port in the Compose and Kubernetes files.
5. Check Docker Desktop on macOS and Windows, and an amd64 computer.
6. Consider a passkey for the approval step, so an open browser session is not enough.

### Queue reporting during offboarding

The current snapshot separates unfinished records outside the collector's scope into
[unmonitored jobs](REFERENCE.md#command-reference). The CLI and dashboard exclude them from queue counts.
Tests simulate a repository disabled during drain and the last tracked runner leaving. A separate simulated
controller tick keeps an offboarded job in history while only the other repository gets a runner. Verify on deployment
that the display agrees with the polling scope and compare uncertain job states with GitHub before recovery.
This change preserves the stored records and leaves dispatch decisions unchanged.

## Conditional work

Keep the watchdog, worker-agent rewrite, signer integrations, VM execution, controller-managed cache storage, cross-project control, HA, hosted tenancy and commercialization in the catalog. Each investment needs a concrete limitation and an acceptance path. Tailscale currency belongs in maintenance unless a published advisory or the chosen worker profile makes it urgent. An external watchdog needs real outage evidence, scoped write authority and clear ownership of the routing variable. Fork/public untrusted jobs, automatic deployment replay and public webhook ingress remain outside the approved plan.

<a id="security-review-follow-ups-greptile-threat-model-2026-12-01"></a>

## Security and reliability findings

**Scanner follow-up (2027-01-02).** The CLI now refreshes `watch` without running a shell.
The ntfy notifier accepts direct HTTP and HTTPS endpoints only. A loopback test confirmed
delivery and redirect refusal. Verify real notification delivery before relying on it.
The reviewed SQLite queries use internal SQL fragments and bound values. Keep binding new inputs.

Kustomize renders the controller security settings that a scan of the sidecar patch alone misses.
Keep the [sidecar permissions](security/THREAT_MODEL.md#kubernetes-tailscale-sidecar) scoped to
kernel networking and state storage. Test a read-only sidecar root across login and restart before
requiring it. Choose CPU limits and namespace quotas against workload measurements. The worker
template already caps pod count. These checks covered local manifests, not cluster enforcement.

**Job cache policy.** GitHub can expose default-branch caches to fork PRs. Keep sensitive inputs
out of cached data and use verified dependencies. The action skips pull-request events, and other
workflows retain their own cache access. Verify access boundaries with disposable repositories.

**Worker resume (2026-12-21).** Review found the live identity check alone did not cover placement changes during a pause. Resume now checks saved placement settings as well. Simulated tests cover identity changes, missing evidence, slot and label changes, and late job assignment. Verify live drain and resume during contention on approved fixtures.

Demo Lab delivery requires an explicit mapping, a dedicated key and a private HTTPS destination.
Review the destination and key mount before enabling it. Keep mappings disabled on restored copies.

| Claim | Verdict and planning effect |
| --- | --- |
| Permanent daemon loss blocked replacement approval | **Merged in `main` via #52, simulated only.** After explicit dry mode and drain, [retire-runner](guides/rollback-and-drain.md#recover-after-permanent-docker-daemon-loss) records the operator's confirmation of destruction, checks launch and GitHub state and releases one local reservation. A replacement still needs readiness and new owner approval. Verify with disposable infrastructure. |
| Docker context changes could redirect an approved launch | **Merged in `main` via #52, simulated only.** Approval includes the worker socket and daemon ID. The launch shell checks Linux, rootless mode and identity on that socket before Docker receives the bootstrap. The follow-up review confirmed that launch and cleanup reload the saved binding. It found that maintenance still used the current context. The report, pull and prune now use the approved daemon while live or tracking runners (simulated tests). Repeat on a disposable worker with two daemons. |
| Runner pods can reach prohibited endpoints at start | **Found on both K3s clusters 2026-12-14; fixed (egress gate) and verified on both after rollout.** NetworkPolicy attached seconds after pod start: at t=0 the tailnet, VCN, metadata, in-cluster API and kubelet fixtures connected, at t=15 s all were refused. `egress_gate` adds an init container that holds the runner until a listening fixture is refused; the Kubernetes readiness profile requires it. |
| Live mode cannot admit Kubernetes workers | **Fixed; verified on two real K3s workers 2026-12-14, live since.** The only readiness profile was rootless Linux Docker, and its `image_pull` check had no evidence source, so no worker could pass. A `kubernetes-namespace` profile now proves least-privilege access, admission through dry runs, and image pull plus egress isolation from a probe pod; `[readiness] workers` admits several workers. Docker `image_pull` was checked on a disposable local daemon. Full deployment verification remains open. |
| Cluster-wide grants to every authenticated identity | **Found by `k8s_access` on 2026-12-14.** A stock Sealed Secrets install bound a Role with `services/proxy` in `kube-system` to `system:authenticated`, so the worker credential could reach that controller's HTTP API. The deployment removed the binding; readiness then passed. Expect similar findings on other clusters: the check reports them, the fix belongs to the cluster. |
| Restart routed repositories to hosted runners | **Found 2026-12-21 on a deployed controller.** Right after a rollout the router ran before the first tick had checked workers, saw every worker's last check as stale and wrote the hosted value for a repository with allowance left (and raised `fleet-offline`). With `[placement]` on, it also ignored Kubernetes workers, which are never sampled for headroom. **Fixed, simulated:** the router waits for the first tick (bounded) and otherwise holds routing; the headroom freshness rule applies only to sampled workers. Verify on the next real restart. |
| Restart parked by a disabled listed worker or a busy Kubernetes worker | **Found 2026-12-21 on a deployed controller.** A release rollout restarted the controller while one listed Docker worker was disabled and one Kubernetes runner was busy. The disabled worker failed `worker_admission` outright, so no retry ran and the pool stayed dry until an operator re-confirmed. **Fixed, simulated:** a disabled listed worker is skipped like a disabled listed repository. For an unchanged saved approval, a Kubernetes worker whose only blockers are `unknown` while its own runner is busy is deferred. Live mode returns for the rest, and the worker rejoins only after its own probe passes. Failures, Docker workers, controller-level unknowns and fresh approvals still block. Verify on the next real restart. |
| Restart while a runner holds the namespace quota | **Found 2026-12-14; fixed in #47, simulated only.** The startup probe pod cannot start while a runner pod holds the one-pod quota, so checks were `unknown` and the controller stayed dry. The service now retries the saved approval every `live_retry_s` (300 s) and a `live-refused` alert names the blockers. Verify on a real restart with a busy runner. |
| Runner pods starve small nodes | **Observed 2026-12-14.** On a 2 vCPU node a runner pod limited to 1.5 CPU starved the cluster agent and the controller, whose liveness probe restarted it mid-job. The deployment raised the controller's CPU request and probe tolerance. Size runner `limits.cpu` for the node and consider kubelet reserved CPU. |
| Usage ledger stopped by one malformed GitHub job | **Found and fixed 2026-12-15 (#48), verified on real data.** GitHub reported a finished job whose end preceded its start; the ledger aborted the account's scan on every cycle for five weeks. Such a job now counts 0 minutes, and a job without an end time is collected again later. |
| Personal addresses in commit metadata | **Found 2026-12-14; history rewritten 2026-12-15.** GitHub web merges record the merging account as author (squash) or committer (rebase), which put a personal address on `main` and failed the hygiene check. Merge with an account that commits under its `users.noreply.github.com` address, or enable private email on the merging account. |
| Runner pods end with status `Error` after a successful job | **Known, kept.** With `read_only_root`, the listener cannot unlink its config links on shutdown and exits 2. The job result is unaffected and no worker is penalized. A wrapper could fix the exit code but would keep the JIT config in a long-lived process; the `exec` design stays. |
| Repo leaves the pool and keeps a fleet routing variable | **FIX-02 implemented in code; merged with tracked follow-ups (Fluffle rounds of 2026-12-07: valid findings fixed; the launch-lifecycle cases below are follow-ups, not blockers for manual-only recovery); real disposable fixture verification remains open.** Explicit disable-and-restore stops placements and saves intent; only a successfully written CIPool value is ownership evidence. Every routing write records an intent before it is sent; an interrupted, failed or unknown-outcome write is marked ambiguous and alerted, and an ambiguous intent never counts as ownership evidence; a failed retry keeps an earlier ambiguous record until a confirmed write or Confirm hosted clears it. Automatic recovery is off because no ownership baseline is stored (every recovery is a manual confirmation), and a possibly sent PATCH sets a fence that blocks re-admission, disable-and-restore and Confirm hosted until the next cycle settles it. A restore with no CIPool write or an unknown outcome records a manual recovery that only Confirm hosted clears. Recovery uses only the GitHub App credential (never a personal token, even when an owner has a personal-token override), requires live mode, the same accessible private unarchived repository ID, and a matching observed variable; it re-verifies the ID and `CI_RUNNER` value before the PATCH, re-checks the ID after it, and reads the value back. Each recovery request has a hard deadline: a request still running then is abandoned, and a write that may have been sent is reported as an unknown outcome and re-read next cycle. Mismatches, conflicts and lost scope block recovery and raise an alert. After a manual restore, verify the repository in GitHub, set its existing `CI_RUNNER` to the JSON string `"ubuntu-latest"` (including the quote characters), then use **Confirm hosted** (`POST /api/v1/repo-confirm-hosted`, CLI `confirm-hosted`), a read-only action that clears the blocked recovery without re-admitting the repository. **Residual risk:** with automatic recovery off, CIPool never overwrites a variable it cannot prove it wrote; the manual path asks the owner to verify the variable first. Simulated GitHub tests do not prove real App permissions or timing. Same-ID private-to-public cleanup remains outside automatic recovery. |
| UI-only go-live lock | **Shared gate implemented in source and covered in simulation.** HTTP and CLI require typed owner-approved intent for the configured scope. Startup verifies saved intent against that scope and reruns required checks. Unavailable pull evidence still blocks the profile. [Live mode and startup](REFERENCE.md#live-mode-and-startup) |
| GitHub App silently falls back to `gh` | **Fixed in source; simulated only.** Installation-scoped requests resolve credentials at request time, including routing reads, and fail closed with a clear App diagnostic when token resolution fails. User-scoped billing reads retain the documented `gh` credential path. Real App installation and permission behavior remains unverified. [Credential selection](https://github.com/easemyhosting-com/cipool-public/blob/c427e0b/cipool/github.py#L138) |
| Collaborator scope extends to public and unadmitted repos | **FIX-05 implemented in source.** The optional dashboard and CLI action uses explicit roles on selected, admitted private repositories. It checks repository, owner and recipient identity against GitHub before the batch starts and checks each invitation again before sending. A pending invitation needs recipient acceptance; GitHub may grant access directly to organization members or Enterprise Managed Users in the same enterprise. The endpoint offers no conditional invitation write, so a concurrent GitHub-side change can still race the last check. A live read-only probe on 2026-12-11 with a personal access token, against a private personal test repository and a non-collaborator account, returned HTTP 200 with `permission: "none"` and `role_name: ""`; the code accepts that as no access. Organization repositories and App installation tokens were not probed. Resolving an Enterprise Managed User recipient through `GET /users/{login}` with the App is also unverified; the code fails closed if that lookup does not return a `User`. The code still fails closed on 404 and on any response whose role name and effective permission disagree. Repository owners with Enterprise Managed User shortcodes are excluded from selection because the credential lookups cannot authenticate them. Round 9 (2026-12-11) and its follow-up review of `9b668e9` completed with verified source, test, and UI findings fixed or clarified with simulated coverage. The follow-up hardens incomplete-403 backoff, distinguishes unsent connection saturation, validates repository owner metadata, initializes inferred organization allowance, and makes UI/test assertions more specific. The review of `1ae7fa7` also found that discovery could miss the configured organization allowance after a failed first scan, and that the dashboard could lose the scope of an unconfirmed batch. Simulated tests cover both fixes. The review of `f44c04e` tightened App token checks and preserved dashboard batch results when the main account is removed. The 2026-12-11 review fixes the maximum batch size at five so direct-grant confirmation reads fit within the apply deadline, preserves an unconfirmed recipient and repository list in same-tab session storage, makes the threat model list all apply outcomes, and strengthens concurrency, shutdown and TLS deadline tests. The latest CodeRabbit pass adds reserve-bounded final checks, per-credential rate-limit continuation, post-lock deadline enforcement, an 8 MiB GitHub response cap, complete chunk-trailer checks for write responses, accurate failed/skipped wording, and batch-owned session records. Simulated regressions cover the changed paths. The organization permission response with an App token and same-enterprise managed-user lookup remain live-GitHub fixture questions. Keep both paths fail-closed. Verify real App authority, invitation and direct-grant behaviour on disposable repositories. Real-service verification is open. |
| An orphan holds slots indefinitely with no default stuck alert | **Confirmed for a persistent adopted orphan in the ordinary reap path.** An observed disappearance clears an orphan, and a runner can be visible in the health report even with alerting off. Distinguish occupancy from ownership. Do not delete an unknown runner or assume its capacity is free. Decouple notification from remediation. [Reconciliation](https://github.com/easemyhosting-com/cipool-public/blob/c427e0b/cipool/engine.py#L389) · [Reaper](https://github.com/easemyhosting-com/cipool-public/blob/c427e0b/cipool/engine.py#L632) · [Health pass](https://github.com/easemyhosting-com/cipool-public/blob/c427e0b/cipool/engine.py#L733) |
| Fleet health ignores repository eligibility | **Fixed in source; simulated only.** Routing health now checks worker allow-lists and readiness per repository, while treating a busy eligible worker as available for routing so temporary slot saturation does not flap the target. Real multi-repository contention remains unverified. [Router health](https://github.com/easemyhosting-com/cipool-public/blob/c427e0b/cipool/router.py#L178) |
| Delayed launch and Docker deadlines | **Confirmed.** The review reproduced the missing delayed result with a synthetic subprocess. Exact retry timing and the full GitHub failure sequence were not reproduced. Docker and Podman now use a persisted controller deadline from GitHub’s recorded job start. Kubernetes retains `activeDeadlineSeconds` from pod creation, which can include startup and reduce available job runtime. The five read-only scratch mounts each already have a default cap. The remaining resource issue is aggregate accounting and enforcement when no container memory cap applies. [Launch and scratch](https://github.com/easemyhosting-com/cipool-public/blob/c427e0b/cipool/machines.py#L492) · [Pod deadline](https://github.com/easemyhosting-com/cipool-public/blob/c427e0b/cipool/kubernetes.py#L206) |
| Linting keeps deployment jobs off the pool | **Unsupported as a guarantee.** GitHub can assign any matching job in a repository to its runner. The dispatcher checks eligible demand before provisioning, and the registered runner carries machine labels. A revision-scoped repository check can refuse new provisioning and catch mistakes. It cannot stop GitHub assigning an already registered runner to another matching job. Existing public CI action pins and operator workflow pins are separate. [Runner config call](https://github.com/easemyhosting-com/cipool-public/blob/c427e0b/cipool/engine.py#L604) · [GitHub scheduling](https://docs.github.com/en/actions/reference/runners/self-hosted-runners) |
| Runner version cutoff and Tailscale | **Confirmed upstream, no stale pin shown for the runner.** GitHub distinguishes the 2.329.0 registration minimum and ongoing update enforcement. The source pin is 2.339.1. The previous 2.339.0 pin ran a real job on 2026-12-15. Get the applicable end-of-life schedule and verify the actual published worker digest. The Dockerfile CLI and Docker Compose and Kubernetes sidecars now use Tailscale 1.106.6 at the same pinned digest. Static deployment checks enforce that equality, and CI builds and smoke-tests the controller image. Live reconnect, peer compatibility and hybrid negotiation remain unverified. Hybrid key exchange and job isolation are separate controls. [GitHub version guidance](https://github.com/orgs/community/discussions/194762) · [Runner releases](https://github.com/actions/runner/releases/latest) · [Tailscale cryptography](https://tailscale.com/docs/concepts/post-quantum-cryptography) |
| Free plan allowance and App visibility | **Confirmed; CRED-06 implemented in source with simulated coverage.** GitHub documents $12 of eligible compute on Free and separate SKU rates. Two thousand x64 minutes is one equivalent, not the accounting model across SKUs. Creation lets the operator choose private for single-owner use or public for cross-account installs; private is the default. Each account owner separately chooses repository scope during installation. Real App creation and cross-account installation remain unverified. [Billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions) · [App registration](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app) |

## Decisions before implementation

- **Verify recovery on a disposable fixture.** Exercise App scope, restart and delayed write timing, then read back the hosted value. Keep same-owner private-to-public cleanup separate until independently reviewed.
- **Agree on exhausted allowance.** Recommend alerting and asking without assuming paid hosted capacity or moving existing GitHub jobs. Decide what paid fallback, if any, an operator can explicitly authorize. A controller-wide operator choice now exists (`pool_without_worker`, default `always`, so no paid fallback is assumed); a per-repository choice, cost display and escalation remain open, and hosted behaviour after real exhaustion needs live verification.
- **Choose one canary profile.** Use disposable rootless Linux and the smallest App/worker scope. Prompt for App visibility. Set collaborator access aside until an actual ownership/workflow need justifies it.
- **Choose one tracker after scope review.** GitHub Issues is sufficient for the first batch. File only items ready to start and keep an operator-verification state distinct from merge. Use Linear if cross-project ownership needs it. DCO and a wider commercial proposal are independent decisions.

**Follow-ups from the 2026-12-07 and 2026-12-08 review rounds (merged in `main`; the `fix/lifecycle-followups` and `fix/launch-lifecycle-round9` branches are superseded, and simulated tests apply unless marked otherwise. Real worker and cluster behavior remains unverified):**

- Fixed: an operator's forced unblock after the launch window ends terminates and reaps a hung attached client that the same process started, re-checks the drain guard, removes the runner by name (so a pod that already reached Failed, which the pod listing omits, is still deleted), then re-reads the runtime before releasing the slot. Ending the client does not cancel a create request it already sent, so the unblock opens a fresh launch window from the termination and keeps the slot reserved; a later reap removes a runner the runtime created late, then releases the slot (simulated test only). Automatic unblock still waits for the client.
- Changed: `cipool unblock --force` runs in the CLI process, which cannot end the controller's attached client. The controller records the client's PID on the runner row; while that process is alive, the CLI changes nothing, keeps the reservation and reports that the client cannot be confirmed ended. Ending a hung client therefore still needs the controller process or an operator action on the host. Covered by a test with two real processes.
- Fixed: the worker lifetime watchdog is no longer cancelled by the launch shell. After the launch ends it stands down only once the runtime has shown the container absent for the launch window, so a container created late after a failed launch and an empty `ps` still gets its deadline. The watchdog and the controller each measure `spawn_grace_s` × 2, on separate clocks: the watchdog from the launch shell ending on the worker, the controller from its local client's exit (dated from the exit, not from the tick that processes it). Over SSH the controller sees the exit later, so the watchdog stays one poll interval (5 s) past its own window; its threshold counts two polls past the window because the first empty read already counts one, and a test checks the extra read. Whether 5 s covers the real SSH delay is unverified.
- Fixed: ordinary cleanup does not delete the JIT registration of a runner not yet seen online and with no job start while the durable launch window is open, even with no client attached. A runner already seen online has its container, so ordinary cleanup (for example the idle timeout) can deregister it inside the window. A definitive failure (the executor proves the worker refused before starting anything) closes the launch window, so the next cleanup pass deregisters it and releases its slot without waiting for the window. An empty runtime read after a failed start is not proof, because a container can still be created later, so that registration waits for the launch window to end. A client failure for a runner that already has a recorded job does not penalize the worker. The launch command runs in its own session and a forced stop signals that whole group.
- Faster ticks: repositories and workers are read up to eight at a time, and a runner's exit starts the next tick after about five seconds. In a simulated run (one slot, a 45-second job, 15-second ticks), together with the slot release at job completion, the next job started 5 seconds after the first ended instead of 185. A simulated idle tick over 20 repositories and 4 workers, at 150 ms per GitHub call and 80 ms per worker call, took 1.3 s instead of 7.5 s. Launches within a tick are still sequential. Observed 2026-12-22 on a deployed controller in its first 25 minutes: the slot of a job that ended within 220 seconds of launch was free a median of 23 seconds after the job (5 jobs), against 202 seconds before (132 jobs). Ticks started every 24.9 seconds instead of 27.4, because one busy repository held most of the work and its runs were read one after another.
- Runs within one repository are now read side by side too, with at most eight GitHub reads open across all polls. In a simulated poll at 700 ms per GitHub call, a repository with 15 open runs took 2.8 s instead of 11.9 s, with the same number of calls. Measure tick time and GitHub rate-limit use on a deployed controller.
- Runner pods that cannot hold a node. Observed 2026-12-22: on a full single-node cluster, a waiting runner pod took the CPU a restarting controller had freed. The controller could not be scheduled, and the runner waited for a job configuration only the controller sends. Runners now exit after three minutes without one (smoke-tested in the image; not yet observed on a deployed worker). An optional `priority_class` ([runner priority](KUBERNETES.md#runner-priority)) lets other workloads evict runner pods; verified with stand-in pods on a disposable single-node K3s cluster on 2026-12-22, not yet with a real job or on a deployed worker. The Workers page shows why a runner pod is not running yet, from the pod's own status (simulated tests only; confirm with a pod that cannot be scheduled on a deployed worker). Deferred: a check that a Kubernetes node has room before a launch. The runner namespace role cannot read nodes, so it needs a decision on wider access. A disabled worker can now be removed on the Workers page or with `cipool machine NAME --remove` (simulated tests only).
- Fixed: a Kubernetes client failure reported while the pod still exists is held and recorded once when the pod is later confirmed absent, so normal reconciliation releases the slot without a second failure event. Held failures read each worker's runtime once per tick, so an unreachable worker costs one bounded read per tick rather than one per runner.
- Fixed: a watchdog launch on a worker with neither a usable `timeout` nor `perl` is refused before anything starts, with an error naming the missing tools; the bounded-call helper no longer falls back to an unbounded call. The helper uses only `timeout -k 5 30` (no GNU-only long options) and probes it first, falling back to `perl` when that `timeout` rejects `-k` (as a BusyBox build without `-k` would). Unverified on a real BusyBox worker: only fake `timeout` scripts on Linux and macOS test runners exercise it.

- Fixed (third round): every client exit is taken off the queue and its window persisted from the exit before unblock or reap runs, and again whenever cleanup or unblock (automatic or forced, in the controller) checks for a launch client, after reading its pending mark; the client reports its exit before releasing that mark, so the check cannot miss it. A write that fails with a database error stays queued and is retried before the next check. A separate CLI cannot read the controller's queue: when it finds the recorded client gone with no exit persisted, it opens the window from that moment (never earlier than one from the exit) and keeps the registration until the window ends. The window is persisted whether the runtime lists the runner or cannot be read, and a held re-check does not extend it. All queued failures are collected before the runtime is read, so no listing predates a failure it judges. A held failure is cleared only by evidence of a job (including one already completed), not by registration alone. Exit status 86 is a refusal only from the watchdog preflight: the wrapper maps a runtime exit of 86 to 1, launches without the watchdog never treat 86 as a refusal, and the delayed path carries a separate refused flag. Ordinary cleanup also keeps a registration while a launch client this process does not track is alive, and that client is identified by PID plus start time, so a reused PID is not taken for the client. A recorded owner PID equal to the current process's is not proof of ownership (a replacement controller can be given the same PID). Only a client the process still tracks is treated as its own. A forced unblock ends and reaps the local client before any GitHub call and keeps the slot reserved if deregistration fails. If the client outlives the termination attempt, the unblock stops there and a later exit of that client gets the normal window and failure handling. A launch client is signalled only while it is unreaped (its monitor reaps it under the same lock), so a reused process-group ID is never signalled. The watchdog checks its deadline again right after each runtime read and before it accepts stand-down, so a deadline that passes during the last read still gets its removal. After the launch shell has ended it removes the name again only when a read finds the container present or fails, not on every poll. Its perl bound fails (and is retried) when perl cannot fork instead of running the call without an alarm. Simulated tests only.
- Fixed (Fluffle review of `11e1a59`): the launch client waits on its stdin until its PID is committed on the runner row. A controller that stops before that commit closes the pipe, and the client exits without starting a create. A queued client exit leaves the queue only after its handler finishes. A database error keeps that exit and every exit behind it for the next pass. A failure's runner transition and the worker's penalty commit in one transaction, so a failed write neither loses the penalty nor counts it twice. A preflight refusal is recorded, and the worker is backed off, even when cleanup has already released the runner. An operator's forced unblock checks the drain guard before it signals the client. Before the first signal it also commits a fence, a launch window that runs from the latest moment the termination can end, so a failed write of the post-termination window still keeps the slot. Where Python has no `os.waitid` (macOS with Python 3.11 or 3.12), the client monitor polls and releases its lock between checks, so a forced stop never waits behind a live client. No SIGKILL is sent to the group once that check has reaped the leader; on that platform, a group member that ignores SIGTERM could outlive the stop. (Historical: superseded by the review of `752216c` below, where the exit check no longer reaps the leader during the SIGTERM wait, so SIGKILL still reaches the group. A leader that has already exited before the first signal is still not signalled.) Simulated tests only.
- Fixed (Fluffle review of `abc26b6`): a launch checks drain and admission again after it commits the client's identity. If either has changed, the gate stays closed, nothing starts, and the reservation is marked never launched without penalizing the worker. An operator's forced unblock checks drain again after it writes the fence and once more, under the client's lock, just before the first signal. If drain blocks it there, nothing is signalled and the previous window is restored. A client that has already exited is not signalled, and neither it nor the forced container stop marks its exit as intentional. The failure it reported keeps its classification. A clean client exit is reported with its own time and clears the client record, so a later unblock does not open a new window from when it looks. It is not treated as a failure. While a launch client is still running, its queued demand stays covered after the launch window ends, so dispatch does not start a second runner for the same job. A failed claim of a pending alert notification rolls back with the worker penalty in the same transaction, so a retry does not count the penalty twice. `DB.atomic` opens its transaction explicitly, so a statement that runs before the first DML, such as DDL, rolls back too. Simulated tests only.
- Fixed (Fluffle review of `fe08b9e`): a launch that fails as soon as the executor is called no longer backs the worker off from dispatch. The failure is queued like a later client exit and recorded on the next tick, before dispatch. A failure that is not a refusal is held while the runtime still lists the pod or container. A preflight refusal commits its definitive outcome, the worker penalty and the alert claim in one transaction, which is retried after a database error. An operator's forced unblock that finds the client exited on its own after its check signals nothing, and leaves the window that exit opened before any runtime stop or GitHub deletion. A container stop marks a client exit as intentional only under the client's lock while the client has not exited. A launch whose client exits before the executor returns takes its window from the exit time alone. The SIGTERM wait uses a monotonic clock. `raise_alert` accepts its writes as any iterable. Simulated tests only.
- Fixed (Fluffle review of `5a79bd9`): a launch that fails as soon as the executor is called queues its failure before any database write, so a database error in those writes cannot lose the refusal, its penalty or its alert. A launch checks drain once more after its final admission read, so a shutdown that begins during that read keeps the gate closed. Dispatch samples the launches still running in this process before it persists queued exits and reads launch windows. A client that exits during that read keeps its demand covered on that pass, and the next pass reads the window its exit opened. `DB.atomic` refuses transaction-control statements (BEGIN, COMMIT, END, ROLLBACK, SAVEPOINT, RELEASE) before running anything. The worker watchdog restarts its absence count after each removal, so absence read before a deadline removal does not count toward stand-down. The reference states that reap passes during an open launch window can still deregister and stop a runner already seen online. Test cleanup reads `/proc/<pid>/stat` as bytes and sends no group signal to a client that has been reaped. Simulated tests only.
- Fixed (Fluffle review of `752216c`): `DB.atomic` also refuses transaction control hidden behind leading empty statements (`; COMMIT`), still before running anything, and reports the row count of row-producing DML (`UPDATE ... RETURNING`) after reading its rows. A launch whose client has already queued its exit does not renew its window from a pending mark that has not yet been released, and a launch that fails at once opens its window from the failure, so the exit or failure sets the expiry. Dispatch reconciles a recorded launch client of another controller that has ended with no exit persisted, as cleanup does: its window opens from that moment, so queued demand stays covered until it ends. Where Python has no `os.waitid`, a forced stop checks for the client's exit without reaping it, so the group SIGKILL still reaches a member that outlived SIGTERM (a runtime CLI that proxies the signal, for example) before the client is reaped. Reviewed and unchanged: a custom `run` callable reaches the synchronous launch path only in tests (the CLI builds the engine with the default runner), and every documented CLI invocation runs in the controller's PID namespace (`docker compose exec`, `docker exec`, `kubectl exec`, or the same host). Test fixes: monotonic teardown deadlines, shell-quoted fixture paths, a trace check that a refused batch runs nothing, and the intentional-stop mark set before an unconfirmed termination. Simulated tests only.
- Fixed (Fluffle review of `6f734f6`): `DB.atomic` skips a leading UTF-8 byte order mark, which SQLite treats as whitespace, before it checks for transaction control, so `\ufeffCOMMIT` is refused before anything runs. The check is now a linear scan instead of a regular expression: CodeQL flagged the expression's overlapping repetition, which backtracked exponentially on input such as `/*` followed by many `*//*`. A launch whose executor fails at once is penalized even when reap released its slot first, because that failure cannot have been caused by cleanup. A launch error that does not prove the client exited keeps the client's recorded PID until this process has reaped the client, so another process keeps the slot reserved while it may still run. A database error before the launch gate opens marks the reservation never launched, and the next dispatch retries that mark if the database is still unavailable, so the row does not cover a job it cannot run. Where Python has no `os.waitid`, a forced stop's exit probe is bounded by the time left in its SIGTERM wait, and the fence covers the polling interval too. The CLI's refusal for another process's launch client names the process group and points to the identity checks in DOCKER.md instead of printing a signal command. Test fixes: the Kubernetes fake checks every argument of a pod delete, the cleanup fixtures reap a client before they clear its tracking and re-check session membership before signalling a PID, the drain tests fail unless the client has exited, the cross-process unblock test lets unblock make the first observation of the exited client, and the survivor check ignores an exited member that has not been reaped. Simulated tests only.
- Fixed (CodeRabbit and Fluffle reviews of `bd52b0e`): where perl works, the worker watchdog runs in its own process group, so an operator's forced unblock, which signals the launch client's group, no longer ends it. A container created after the forced stop still gets its deadline, and the watchdog still stands down only after its absence window. Once its timer has exited, the watchdog drops the timer's PID and never signals it, because that PID may have been reused. A forced unblock's termination fence allows 30 s for its own write and checks, and the client is not signalled if more time has passed. A launch row whose GitHub registration cleanup has deleted no longer covers queued demand. It keeps its slot and window for a late container. A client failure that reap released before it was classified is still recorded and penalized, unless this controller caused the exit or the runner took a job. That is read when the exit is reported. The post-start window renewal runs only while the client has not exited, so it cannot outlast the window the exit opens. A never-launched mark that fails after admission is withdrawn is retried by the next dispatch. `DB.atomic` accepts only DML and DDL, so a PRAGMA or ATTACH that a rollback cannot undo is refused before anything runs. Test cleanup keeps each launch session's leader unreaped until its last scan, treats a failed `ps` as an error, and falls back to a membership recheck when `pidfd_open` is refused. Simulated tests only.
- Fixed (CodeRabbit and Fluffle reviews of `29b4be0`): a shutdown that begins before a launch's gate opens keeps it shut. The engine checks drain and writes the gate line under a lock that the drain takes, and the payload is written after the lock is released. After the gate opens, a launch error makes the launch reap its own client. The client's exit is now reported before its pending mark is released, so the launch window runs from the exit rather than the error. The error is still the only failure counted. The worker watchdog's deadline is read from the clock, not from a timer child probed by a PID that may have been reused. A Kubernetes pod deletion that was accepted but not seen to finish, or a stop call that timed out, keeps the exit it causes intentional, so the worker is not backed off for the controller's own cleanup. `DB.atomic` refuses `WITH ... SELECT` before anything runs, and reports the real row count of `WITH`-prefixed writes. DOCKER.md now tells operators not to signal a surviving process group they cannot tie to the launch, and documents the no-`perl` forced-stop limit. Reviewed and unchanged, with tests added: the client's start identity is committed with its PID before the gate opens, and the CLI treats the same PID with another start as a reused PID. The gate's `read` leaves a payload larger than the pipe buffer intact on each shell on the test host (real-shell test: bash 3.2 as `/bin/sh`, dash, bash, ksh and zsh on macOS; CI runs it on its Linux shells). `RETURNING` appears only in tests, which skip it below SQLite 3.35; no product code needs it. Test fixes: no session sweep after the leader is reaped, readiness markers instead of fixed sleeps, cleanup registered before assertions, and scans bounded by the caller's remaining time. Simulated tests, apart from the real-shell gate test.
- Fixed: a completed job ends its runner's launch window. The window guards against a create still in flight, but it also held the slot of a runner that had already finished a job shorter than the window (`spawn_grace_s` × 2). Cleanup now releases that slot once the launch client has exited and the runtime confirms the runner absent, including a runner no poll ever saw online. A runner without a completed job, an attached client or an unreadable runtime still keeps the slot reserved. `cipool unblock` and `cipool retire-runner` read the same window, so a completed job ends their wait too. Both still refuse while another process's launch client may be running, and retirement keeps its dry mode, drained worker, confirmation and GitHub checks (simulated tests only). To verify on a live controller: a short job's slot frees within a poll or two of the job completing.
- Limitation: the launch client runs in its own session. Under the shipped supervisors (systemd's default control-group kill, Compose, Kubernetes) it ends with the controller. A controller run in a terminal and stopped with Ctrl-C leaves it running; if it hangs, the replacement controller and the CLI both keep the slot reserved and the CLI names the process group to end ([stopping](DOCKER.md#stopping)). Not verified under a real supervisor.

Automatic recovery stays off, so every restore still needs manual confirmation.
