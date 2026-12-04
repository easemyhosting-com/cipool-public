# cipool: user journeys and use cases

## The problem

Each GitHub account gets a plan-specific allowance of hosted CI minutes, shared by that account's private repos.
Across multiple accounts and repositories, one account may run low while owned machines have idle capacity.
GitHub has no job priority and no automatic fallback from hosted to self-hosted runners, and a job's
`runs-on` is fixed the moment the job is queued. cipool fills those gaps:

1. **Routing**: use hosted minutes first, switch an account to your own machines before the allowance runs out.
2. **A shared pool**: your machines offer slots, and any enabled private repo can use any free slot.
3. **Priority**: when slots are scarce, important repos go first.
4. **Visibility and safety**: one dashboard and CLI, alerts when something is stuck, nothing public, easy to undo.

## People

| Who | What they care about |
|---|---|
| **Owner** | Runs the service, owns the GitHub App, decides what joins the pool and how important each repo is |
| **Developer** | Pushes code and wants green checks quickly, without knowing where the job ran |
| **Machine keeper** | Owns a machine in the pool (a server or a laptop) and wants to say how much of it CI may use |
| **Account owner** | Owns a participating GitHub account; approves the App on it once |

## Journeys

Step-by-step versions of the setup journeys are in the [guides](guides/index.md).

### 1. First-time setup (Owner)
The step-by-step version, including Tailscale and GitHub details and troubleshooting, is [Onboarding](ONBOARDING.md).
1. Start the controller: the [published image](REFERENCE.md#published-controller-image),
   [Docker Compose](guides/controller-docker-compose.md), or `pip install .` and `cipool serve` from a checkout
   with the dashboard built ([Reference](REFERENCE.md#run-it-as-a-host-service)). A new database starts in **dry run**.
2. Open the dashboard and connect a GitHub account using the steps below.
3. Under **Add a worker → Prepare the worker**, copy the Linux or macOS script and run it once on the worker with
   sudo. It creates the dedicated `cipool` login with Docker access and the controller's restricted key, and prints
   the host key fingerprints. On Linux it also enables lingering for `cipool` so controller logins do not churn
   its user session. On a Linux host that runs other services, run it with `CIPOOL_ROOTLESS=1` so `cipool` gets
   its own rootless Docker daemon instead of the root-equivalent `docker` group. Add the verified host key to the
   controller's `known_hosts`. The default Linux script has been run on real hosts; rootless mode and the macOS
   script have only been tested with fake commands or syntax-checked so far.
4. Then enter the worker's SSH address, the `cipool` login, class, and slot limit, and select **Register and check**
   to test SSH and Docker access before enabling it. To use discovery, connect the controller to Tailscale and
   refresh inventory, then select a peer. `cipool status` and the Tailscale tile say whether Tailscale is not
   installed, logged out or connected. Peers that were never enabled and have left the tailnet drop off after a week. Each worker's slots are shared across repositories and accounts.
5. Review all workflows that request fleet labels. Enable each reviewed repository with `cipool repo OWNER/REPO --enable --verify-workflow`.
6. Review routing and placement in dry run before configuring a verified, pinned runner image for live mode.

Before considering setup accepted, verify one App installation, one selected private repository, and one selected
worker while still in dry run. Confirm billing and repository access by HTTP status, authenticated SSH and Docker
access to the worker, machine-wide slot limits across repositories, and drain behavior. Keep live mode and fleet
expansion as separate approvals.

*Solves:* getting started without hand-writing config; no surprise changes on day one.

### 2. Connect the GitHub accounts (Owner)
**With a GitHub App (recommended).**
1. Before creating the App, open **View App permissions** in the dashboard. Review Metadata (read), Actions
   (read), Actions variables (read/write), repository Administration (read/write), and organization Administration
   (read), including each purpose and approval owner.
2. Open **Get started** (or the GitHub App panel on Integrations). Enter the App owner and name, then approve creation while signed into the chosen account on GitHub.
3. Enable **Device Flow** in the App settings. Then open the App installation link from each participating account
   and select the private repositories to share. This has to happen in a browser signed in as that account; GitHub
   offers no API for it. Return to CIPool and refresh inventory so the selected repositories appear in the
   controller. By default (`auto_enable_private = false`), they remain disabled until the owner reviews and enables
   them. Personal repositories can be auto-enabled when that option is set; organization repositories are never
   auto-enabled.
4. On Accounts, open **View billing permission** before selecting **Allow usage read** for each personal account.
   Review the separate `Plan: read` user permission, enter the displayed code on GitHub while signed in as that
   account, then refresh inventory. Organization billing instead uses Organization Administration (read), which
   its owner approves at installation.
5. `cipool auth check` shows status codes per account for repo access and billing. 200 means good.

The Integrations App badge means its credentials are configured on this controller; it does not identify the GitHub
account signed into the current browser. Check the named account rows for verified App access and repository access.
The panel shows the App owner and opens its public installation page. A personal account can own the App; use the
project's organization when you want the long-term project identity attached to the team.

See the [GitHub App and billing guide](guides/github-app-and-billing.md), or the [GitHub App reference](GITHUB_APP.md) for terminal setup. You can also use each account's `gh` login or store a fine-grained token in
`~/.config/cipool/tokens/OWNER`. cipool uses whichever it finds, and a token file overrides the App. Keep token
files owner-only (`chmod 600`): cipool refuses one that other users can read, and that account then has no
credential until the file is fixed.

*Solves:* no hand-made tokens per account, short-lived tokens that rotate themselves, one place that defines permissions.

### 3. Give the main account write access everywhere (Owner)
1. `cipool access plan` lists repos where the configured main account lacks write access, archived repos separately. Changes nothing.
2. You review it, then `cipool access apply --yes` sends invitations.
3. `cipool access accept` accepts them as the main account. `cipool access verify` confirms.

*Solves:* day-to-day work from one account, no account switching. Independent of routing.

### 4. Make a repo routable (Owner or Developer)
1. `cipool workflow lint .github/workflows/ci.yml` shows each matching `runs-on` line as routed, routable or left alone.
2. `cipool workflow patch ci.yml` previews the one-line change; `--write` applies it.
3. Merge it. With no `CI_RUNNER` variable set, the job still runs on its original hosted Ubuntu runner. Pull-request events stay hosted in the template.

*Solves:* safe adoption. the helper edits plain Ubuntu lines and preserves the hosted version. Review the diff, including any matrix jobs.

### 5. A normal day, plenty of minutes left (Developer)
Push code, checks run on GitHub-hosted runners, as before. The router reads usage every 10 minutes and leaves
`CI_RUNNER` unchanged. Nothing about the developer's day changes.

### 6. The allowance runs low (Developer, Owner)
1. The router sees remaining minutes fall below the reserve (default 200, or more if many jobs run at once).
2. It writes `CI_RUNNER = ["self-hosted","fleet"]` on that account's repos, once.
3. New runs queue for the pool. The dispatcher starts a runner container for the repo on a free slot.
4. The job runs on your machine and the check goes green. The developer sees a slightly different runner name.
5. A hysteresis margin stops it flipping back and forth while usage hovers near the line.

*Solves:* never getting blocked by billing, never paying for extra minutes.

### 7. New month (Owner)
Usage resets on the 1st. The router sees plenty of remaining minutes and switches the variable back to hosted.
No manual step.

### 8. Busy pool (Developer)
Three repos queue jobs and only two slots are free. Higher-priority repo requests provision runners first, then the oldest request within the same priority. GitHub selects the matching job that starts on an available runner. Others wait in GitHub's queue; nothing is cancelled or lost. The dashboard queue shows
who is next and why anything is waiting.

### 9. An urgent repo (Owner)
Release day for one job: choose **Prioritize** in the queue or run `cipool prioritize JOB_ID` for a temporary bump
in runner provisioning. Use **Undo priority** to restore normal ordering. To set a lasting repo priority, edit it in
Accounts and repos or run `cipool repo OWNER/REPO --priority 9`. Changes take effect on the next dispatch cycle. Lower `--max-slots` on a noisy repo to stop it taking every slot.

### 10. The laptop goes to sleep (Machine keeper)
The laptop is marked *opportunistic*: it is used last, and only while Tailscale says it is online. When it sleeps,
the dispatcher stops using it and jobs go to other machines. A failed start backs off automatically. Fewer slots on the laptop lower its hard cap. The dispatcher also considers current CPU load and available RAM.

### 11. A machine breaks (Owner)
A failed `docker` or SSH check backs the machine off, then raises a *machine-down* alert (dashboard, plus ntfy if
configured). Jobs go elsewhere. If every machine is down while jobs are queued, an *all-machines-down* alert fires.
If the account still has minutes, the router sends it back to hosted instead of stranding jobs.

### 12. A fork pull request (Owner, security)
Jobs from fork pull requests are never given a pool runner, and public repos cannot be enabled. Workflows must exclude fork and other untrusted events from pool labels. The dispatcher also rejects untrusted events. Private repos only is enforced in code, not by convention.

### 13. A job was queued on the wrong target (Developer)
If a job queued while the target was unusable, flip the variable (the router does this) and re-run only failed or
cancelled jobs with `gh run rerun --failed`. Keep deploy and publish jobs idempotent or gated so a re-run cannot
repeat side effects. Whether a re-run reads the new variable value is one of the items to confirm on live GitHub.

### 14. Weekly upkeep (Machine keeper)
`cipool maintain` reports disk use per machine. A weekly timer (`cipool-maintain.timer`) runs
`cipool maintain --apply`: it pulls the configured digest and prunes stopped containers labeled for cipool. Running
jobs are never touched, and because runners are one-job containers, the fleet moves to the new image on its own.

### 15. Is the pool helping? (Owner)
**Timings** under Recent activity and `cipool stats` show queue time and run time (median and 90th percentile) per repo,
hosted versus pool. Use it to decide whether to add slots, change priorities, or whether a stricter scheduler is
ever worth building (only if queue waits stay high for important repos).

The preview's Overview shows estimated pool savings for this month. The numbers come from jobs visible to the
ledger and depend on collection coverage.

### 16. Something is stuck (Owner)
A job queued longer than 15 minutes raises a *stuck-job* alert. The dashboard names the repo and job, and the
queue row says what it is waiting for, for example "No free slot on a compatible machine" or "Waiting for fresh CPU and memory readings".

### 17. Roll back (Owner)
`cipool mode dry` blocks new live work. A GitHub or Docker operation already in flight may finish. To remove
CIPool, stop the service, then delete `CI_RUNNER` per repository so workflows can fall back to hosted. Remove the
containers with the `cipool=1` label and repeat the variable checks in [Roll back or drain a worker](guides/rollback-and-drain.md).

### 18. The service host is down (Owner)
Routing and the dashboard pause; `CI_RUNNER` keeps its last value; runners already registered finish their jobs.
Because routing only writes a variable, nothing is left half-configured. Start the service elsewhere or flip the
variable by hand. A planned stop drains first: no new write or launch starts, and running cycles get up to
`stop_grace_s` (default 20 s) to finish ([stopping](DOCKER.md#stopping)).

### 19. Inspect service health and request traces (Owner)
Prometheus scrapes low-cardinality HTTP request counts and durations from the separate metrics listener. Grafana's
CIPool dashboard shows request rate, latency, and server errors. The same listener exposes how long each router
ledger sync takes against the write window, and how many accounts' syncs outlast it; the Activity screen shows a
`ledger-sync-slow` alert naming each such account ([slow-scan limitation](REFERENCE.md#fleet-dashboard-and-capacity)). When an OTLP trace endpoint is configured, request
spans are sent to the collector; route labels are normalized and request headers, query strings, and bodies are
excluded. Keep the dashboard loopback-only and restrict metrics and trace traffic to their monitoring workloads.

### 20. An account owner won't do the usage sign-in (Owner, Account owner)
The account owner installs the App on their private repositories, which they have to do anyway, but doesn't want to
sign in for usage. Set that account to estimate mode (**Estimate from job history instead** in the new dashboard's
GitHub panel, or `usage_mode: "estimate"` through the owner API). The router estimates usage from finished jobs and
scales it by valid calibration when available. Without calibration it adds a safety margin (25% by default).
It skips the billing endpoint for that account.
The dashboard labels the minutes "Estimated". The estimate uses accessible private repositories and includes
at least the usage already recorded for the month, even after access to a repository is lost.
Ask the owner to share the private repositories that run Actions. While a scan is incomplete, the router keeps the
current target and the dashboard shows usage as unknown. When a completed scan is more than one router interval old,
its recorded usage can justify switching to the pool, while switching to hosted requires a newer reading. That
switch to the pool is written only if a pool machine is still online at write time.
Later scans can reuse verified old history for known repositories. After a repository access change or UTC month
rollover, the collector verifies the coverage again.

*Solves:* pooling with accounts you don't own, without asking anyone to sign in for you.

### 21. A usage token stops working (Owner)
While exact usage is readable, cipool records how much of it the job ledger saw. If the token later expires or is
revoked, routing continues on the ledger scaled by that share, as long as the ledger saw at least half of the real
usage within the last 45 days. After 3 failures the *usage-unreadable* alert says "routing on calibrated estimate".
The estimate needs a complete scan. A stale scan can move routing to the pool if its recorded minutes alone justify
the move. Otherwise routing holds until a newer scan finishes. A change to repository access or the accounting
settings requires a new calibration from exact billing. If a repository is deleted and recreated under the same
name, cipool treats it as a new repository. It stays disabled until you review its workflows and enable it again,
and the account needs a new calibration. cipool checks the repository's GitHub ID before writing `CI_RUNNER` or
registering a runner, so the replacement is not touched even before discovery notices it. A billing reading lower than the usage the ledger already saw does not
calibrate the fallback. If the usage ledger is turned off, estimate mode cannot cover the account, and the dashboard
asks you to enable the ledger or use exact billing.

*Solves:* no routing blind spot when a token lapses, and an honest signal about it.

### 22. How much did the pool save? (Owner)
Overview shows **CIPool this month**: minutes that ran on the pool and the hosted cost they avoided, priced at the
standard Linux hosted rate. Per-account figures are in the snapshot. Collection continues for accessible private
repositories after routing is disabled, so jobs already running can still contribute to the total.

### 23. Keep a worker for one account (Owner, Machine keeper)
A machine keeper lends a machine only for their own repositories. Under **Machine settings → Only run**, or with
`cipool machine NAME --allow OWNER` (or `OWNER/REPO` for single repositories), the owner limits that worker.
Jobs from other repositories never get a runner there; they use other workers or wait, and the queue says "No
compatible machine allows this repository". Narrowing the list stops that worker's idle runners for repositories
no longer allowed; a runner already running a job finishes it. An empty list allows every enabled repository.

*Solves:* sharing a machine without sharing it with everyone. Verified with simulated GitHub and workers only.

### 24. Open the dashboard from a phone or laptop on the tailnet (Owner)
With the Docker Compose `remote` profile, the owner opens `https://cipool.example.ts.net` from any device on the
tailnet and signs in with a listed Google account. Nobody outside the tailnet can reach it, and tailnet members
who are not on the list stop at Google sign-in. Setup is in [remote access](DOCKER.md#remote-access).

*Solves:* no SSH tunnel for a quick look. Blocking of unauthenticated requests was checked on a real deployment;
a complete Google sign-in has not been verified yet.

### 25. A worker goes silent or a runner is stuck (Owner, Machine keeper)
A job has been running for hours, or a worker stopped answering. The owner runs `cipool health`: it lists each
worker's last heartbeat, load, free RAM, failed probes in the last hour, and any stuck runners with the reason
(`worker silent`, or running past `stuck_runner_s` with no completed job). For a stuck runner on a reachable
worker, `cipool unblock RUNNER` removes that runner's container and deregisters it; the job fails on GitHub and can
be re-run. Both the manual unblock and `reap` act only in live mode. In dry run they refuse, or record one "would
reap" decision and raise the alert, and change nothing. For a silent worker, the owner drains it (`cipool machine worker-a --disable`) and checks the host by
hand; restarting Docker or rebooting stays a manual step. To let cipool do this, the owner sets
`cipool settings set auto_unblock report` (alerts only) or `reap` (acts and records a decision), globally or for one
worker with `--machine worker-a`.

*Solves:* a hung runner holding a slot for hours. Verified with simulated workers, GitHub and clock only; no real
stuck container has been unblocked yet. Workers and Activity show heartbeat failures and stuck runners. Settings shows the active thresholds and their sources. Unblock and health-setting edits use the controller CLI.

### 26. Add a worker on a host that runs other services (Owner, Machine keeper)
The machine keeper's host also runs other containers. They install the `uidmap` and `docker-ce-rootless-extras`
packages, give `cipool` a range in `/etc/subuid` and `/etc/subgid`, and run the bootstrap as
`sudo CIPOOL_ROOTLESS=1 sh cipool-worker.sh`. If a prerequisite is missing, the script names it and changes
nothing. Otherwise `cipool` gets its own rootless Docker daemon, is not in the `docker` group, and its Docker CLI
points at that daemon, so the owner registers and checks the worker exactly as in journey 1. The machine keeper then confirms with `cipool machines` that the worker's `docker` column shows `rootless`. An existing worker
is converted the same way after it has been drained; the script refuses while runner containers are still on the
system daemon.

*Solves:* sharing a host without handing CI jobs and the controller's key root-equivalent access. Verified with
fake commands and files only; not yet run on a real host. Guide: [Add a Linux worker](guides/linux-worker.md).

### 27. Which jobs should move to the pool? (Owner)
Hosted minutes are going fast and the owner wants small jobs off them while heavy builds stay on GitHub.
1. `cipool recommend --owner acme` lists each repository, workflow and job seen this month with its run count, p90
   duration, runner kinds, a recommendation and the hosted minutes it would save. Pool candidates come first,
   largest saving first. The same data is at `GET /api/v1/recommendations?owner=acme`.
   Compare GitHub-hosted and self-hosted execution and queue p50/p90 before moving a job. Check the sample
   counts and compare like-for-like job configurations. `cipool recommend` reports the same measured values.
2. For `pool` rows (standard Linux, p90 at most 15 minutes by default) the owner gives that job the `CI_RUNNER`
   contract or pool labels in the workflow. `keep_hosted` rows say why: Windows, macOS, Arm, a larger runner, or too
   heavy. `insufficient_data` needs more runs first.
3. Next month, `cipool recommend` shows the moved jobs as `already_pool`, and journey 22 shows what they saved.

CIPool does not edit the workflow or change routing for this. Jobs recorded before this version have no workflow
name; the next ledger scan fills in this month's, and older ones appear only as "unattributed minutes".

*Solves:* knowing which jobs are worth moving before touching a workflow. Verified with simulated job history only;
not yet run against a real account's history. A dashboard view is planned.

### 28. Pool an organization's repositories (Owner, Organization owner)
A team's private repositories live in an organization, and nobody there should have to sign in for usage.
1. An organization owner opens the App's installation link, picks the organization, selects the private
   repositories, and approves the permissions, including Organization Administration (read).
2. The next discovery records the account as an organization (`cipool status` and `cipool app status` show the type).
   Its repositories appear disabled; enable and verify each one as in journey 4.
3. The owner sets the organization's allowance to match its plan (`cipool owner example-org --allowance 3000`). It
   starts at `organization_allowance_minutes` because CIPool cannot read the plan.
4. The router reads the organization's usage with the installation token and switches `CI_RUNNER` as for any account.
   The dashboard and `cipool auth login` never ask the organization to sign in.

If the App predates the permission, billing reads return 403. `cipool status` prints a note asking an organization
owner to accept the permission, the setup checklist shows usage access as pending, and routing writes for that
organization hold until the next successful read.

*Solves:* pooling organization repositories with one approval and no personal sign-in. Verified with simulated
GitHub responses only; never run against a real organization.

### 29. Add a Kubernetes namespace as a worker (Owner)
The owner wants the K3s cluster's spare capacity in the pool, sharing the same queue and priorities. They review
and apply `deploy/kubernetes-worker` (a dedicated namespace with Pod Security `restricted`, a pod quota and a Role
limited to pods and pods/attach), write an owner-only kubeconfig for its ServiceAccount with a short-lived token,
and add a `[kubernetes_workers.cluster-a]` table with the kubeconfig path, namespace, slots and class. After a
restart the worker appears switched off. **Check connection** reports `ready` once `kubectl auth can-i` allows
both pod creation and attach. They enable it, still in dry run, and see jobs planned onto it. In live mode each job
becomes one pod that receives its JIT config on stdin and is deleted after it finishes.

*Solves:* using cluster capacity without a separate ARC scale set or Docker on the nodes. Verified with a fake
`kubectl` and on a throwaway local cluster with a stand-in runner image; never run a real job. See the
[Kubernetes namespace guide](guides/kubernetes-namespace-worker.md).

## Dashboard journeys

These journeys describe the rebuilt dashboard ([roadmap](ROADMAP.md), [dashboard architecture](UI_ARCHITECTURE.md)).
It is the default at `/` once `web/` is built, and all of P1–P11 are built there, including App creation. The classic
dashboard and `/classic` were removed once the Playwright end-to-end tests (`cd web && npm run test:e2e`) covered
every action it had. Those tests drive P1–P11 in Chromium through the real controller handler, with simulated GitHub
and machines; App creation and the usage sign-in are followed only up to the preview controller's refusal, since it
has no App. All ten screens rendered with read-only state from the deployed dry-run controller through the local preview. Creating an App from the refreshed UI still needs a real GitHub check. Each entry notes what changes compared with the classic dashboard.

The new dashboard has a sidebar with Overview, Queue, Workers, Repositories, Accounts, Activity, Recommendations, and a Setup group
(Get started, Integrations, Settings). A dry-run badge stays visible in the sidebar on every screen.

### P1. First run with Get started (Owner)
1. Open **Get started** from the sidebar, which shows progress such as 3/6 until setup is done. It is a six-step checklist: connect GitHub, authorize
   billing, choose repositories, add a worker, review workflows and routing, go live on one canary repository.
2. Connect GitHub requires repository access through a GitHub App installation. A fallback token alone does not complete that step.
3. Each finished step collapses to one line with a summary and a **Manage** link. Only the active step is expanded.
4. A side panel lists the dry-run acceptance checks: repository and billing access work for each account, the worker connection check passes, container workers on shared hosts run rootless, and the dispatch preview respects worker slot limits and skips drained workers. "Dispatch preview respects worker slot limits" and "Dispatch preview skips drained workers" are always manual checks. "Container workers on shared hosts run rootless" is manual unless every enabled worker reports rootless Docker. Running-job completion during drain is checked during the approved live canary.
   The panel also lists the matching CLI commands.
5. The last step stays locked until a verified runner image is configured and the owner approves live mode.

*Changes from today:* setup moves out of collapsed panels into one ordered checklist with explicit acceptance checks.

### P2. Bring in another account owner (Owner, Account owner)
0. If no App exists yet, the owner creates it from Get started step 1 or the GitHub App panel: owner, App name,
   and whether an organization owns it. **Create on GitHub** posts the manifest to GitHub; after confirming there,
   GitHub returns to Get started, which then shows the Device Flow reminder and the install link.
1. On **Integrations**, the owner selects **Invite account owner** and copies the App installation link.
2. The account owner opens the link while signed in to their own GitHub account and selects the private
   repositories to share. A collaborator can't do this for them.
3. **Get started** marks App installation complete separately from personal usage access. Its active billing step
   says to open **GitHub App and billing setup**, then find the account that needs access in the Integrations panel.
   Before starting, open **View billing permission** beside that account's **Allow usage read** button. This separate
   GitHub user sign-in requests `Plan: read` for monthly Actions usage; it cannot change billing, plans or payment.
   The account owner starts the device flow, enters the displayed code at GitHub's device page while signed in as
   that account, and approves the request there.
4. The GitHub App panel shows each account's repository access and billing sign-in as passing or needing action, and
   offers the next action for each account (allow usage read, or copy the install link). No action is offered until
   the App exists.

*Changes from today:* per-account status and the next action appear together in one panel, and App creation no
longer needs the classic dashboard.

### P3. Add a worker with a read-only check (Owner, Machine keeper)
1. In step 4 of Get started, or with **Add worker** on **Workers**, enter the SSH address and login. Then choose the
   class (always on, or opportunistic and used last) and the slot limit. When the controller is on a tailnet,
   open **Choose a Tailscale peer** and refresh inventory if needed. The picker lists disabled discovered
   peers with online status and last-seen information. **Configure** opens the existing Workers row. Save
   its login and slot limit, then use the row’s **Check connection** and separate **Enable worker** actions.
2. Before registering, **Prepare the worker** shows the bootstrap script for Linux or macOS with the controller's
   public key filled in. The owner runs it on the worker; the controller never runs it.
3. **Register and check** saves the worker (disabled) and runs a read-only check: port 22 reachable, SSH login, and
   Docker access. The check installs nothing. Host keys are verified by the controller's SSH configuration,
   and CPU and memory readings start once the worker is enabled.
4. **Enable worker** stays disabled until every check passes. A failed check says which step failed and how to fix
   it, and **Check again** reruns it. If you close the form before enabling, return to the worker row and run **Check connection**. The row offers **Enable worker** after a successful check. **Resume** is for a worker that was enabled before.

*Changes from today:* the checks run in a fixed order and show results inline, and enabling waits for all of them.

### P4. Check connector health (Owner)
**Integrations** groups connectors by job. GitHub covers the App, billing access and the token fallback. Compute
covers SSH workers, Tailscale and the runner image. Alerts and observability covers ntfy, Prometheus and OTLP
tracing. FleetHub and the planned Kubernetes ARC view are listed separately as optional. Each connector shows one
status: connected, needs action, not connected, optional, or planned. Selecting one opens what it does, how to set
it up, and the matching CLI command. **Refresh inventory** reruns discovery.
Credentials stay in `~/.config/cipool` with owner-only permissions, and the dashboard shows status, never secrets.

### P5. Drain a worker from the Workers screen (Machine keeper)
On **Workers**, choose **Drain** on a worker. New runner launches on that worker pause, and its running jobs finish.
The row shows Draining until no tracked runners remain. **Resume** puts it back in the pool. Behavior matches
[Drain a worker](guides/rollback-and-drain.md#drain-a-worker). Each row also shows the worker's state, slots in use,
class, OS and architecture, container runtime and its mode (rootful, rootless or unknown), and its backend
(local, over SSH, or Kubernetes with its namespace; a Kubernetes worker shows that headroom is not measured and that
its slots come from `config.toml`), its allow-list, latest
heartbeat, failed probes, connection result and any stuck runner with the `cipool unblock` command to clear it.
**Edit slots, class and allow-list** saves only the fields that changed; the controller refuses fewer slots than
active runners. In dry run, each confirmation says the change is recorded but starts no runners.

*Changes from today:* worker health and Docker mode appear next to the controls.

### P6. Move a job up the queue (Owner)
**Queue** lists pool jobs waiting for a runner in dispatch order (prioritized, then repository priority, then
oldest), each with its wait time and why it is waiting, taken from the latest dispatch plan. **Prioritize** moves a
fresh, eligible job to the front for up to an hour; **Undo priority** restores it. Running pool jobs show the worker
they run on, and hosted jobs are listed separately. Search filters by repository, workflow or job name.

*Changes from today:* running jobs show their worker.

### P7. Enable a repository and set its caps (Owner)
**Repositories** groups repositories by account and says whether each account is personal or an organization.
After reviewing the workflows for pool use, record that review with **Verify workflow**.
Each repository shows whether it is enabled, private, archived and workflow-verified, where `CI_RUNNER` routes it,
and its priority, max slots, expected job minutes and concurrent jobs. **Enable** and **Disable** switch it.
The controller blocks enablement for public or archived repositories and for repositories whose GitHub access was revoked. Restore access in the App installation and refresh inventory before enabling a revoked repository. A repository whose
workflows aren't verified shows the `cipool repo OWNER/REPO --verify-workflow` command, because verification stays
a deliberate step after review. **Edit priority and caps** saves the changed values.

*Changes from today:* expected job minutes and concurrent jobs, which raise the account's reserve, can be edited in
the dashboard; before, only the `/api/repo` endpoint accepted them.

### P8. Tune an account's allowance and reserve (Owner)
**Accounts** lists each account with its type (personal or organization), whether repository access works, how
usage is read (signed in, estimated, read by the App, or failing with the controller's note), used, allowance and
remaining minutes on a bar, the reserve in effect (raised when repository load needs more), hysteresis and where its
repositories route now. **Edit allowance, reserve and hysteresis** saves only the changed values; **Disable
account** stops routing its repositories. A personal account offers **Allow usage read** (device flow, as in P2).
An organization says it never signs in and that its owner must accept Organization Administration (read).

### P9. See what happened (Owner)
**Activity** shows open alerts with **Resolve** (resolved ones fold below), applied routing decisions, recorded
router previews and **Preview routing**. The controller runs the preview in the background and Activity
shows its status and the proposed target for each repository. You can return to Activity to see the same
preview while the controller is running. Previewing refreshes usage and leaves GitHub variables alone. It also shows each worker's latest heartbeat, failed probes and stuck runners (with the
`cipool unblock` command), the controller loops, the latest finished jobs and 7-day timings per repository.

### P10. Go live, or back to dry run (Owner)
**Settings** shows the mode. While the runner configuration is invalid, **Go live** is not offered and the reason
is shown. Otherwise **Go live…** asks for confirmation that names what changes; the controller checks the runner
configuration again. Keyboard focus moves to **Cancel** when the confirmation opens. Escape or **Cancel** closes it
and returns focus to **Go live…**. **Switch to dry run** needs no confirmation. Settings also lists the health settings with
where each value comes from (worker override, saved setting, config.toml or default) and the `cipool settings`
command to change them, plus placement, pool labels and the usage ledger.

*Changes from today:* the go-live confirmation explains the effect and links to the dry-run acceptance checks.

### P11. See which jobs should move to the pool (Owner)
**Recommendations** shows journey 27 in the dashboard. For each account it lists, this month to date (or the last 30
days), the jobs to move to the pool with the hosted minutes and dollars each would save, the jobs to keep hosted and
why (Windows, macOS, Arm, a larger runner, or a p90 over the threshold), the jobs already on the pool, and the jobs
with too few runs. Each row says what to change: for a pool candidate, make that job's `runs-on` read `CI_RUNNER`
(`cipool workflow patch <file>` shows the change). The screen is read-only and labelled as advice; CIPool never edits
workflows or routing because of it.

*Changes from today:* the advice from `cipool recommend` is available without a terminal.

## Use cases at a glance

| Situation | What cipool does |
|---|---|
| Allowance healthy | Hosted runners, no change |
| Allowance near reserve or unreadable | Pool (unreadable keeps the last good choice, alerts after 3 failures) |
| Month rolls over | Back to hosted automatically |
| Pool machines offline but minutes remain | Hosted, so jobs are not stranded |
| Pool offline and allowance exhausted | Pool anyway (queued beats blocked) plus an alert |
| More jobs than slots | Priority, then oldest first; the rest wait in GitHub's queue |
| One repo hogging the pool | `max-slots` cap |
| Laptop asleep | Skipped; used last when awake |
| Fork PR or public repo | Never reaches a pool runner |
| Worker limited to some accounts or repositories | Other repositories' jobs use other workers or wait |
| Token file readable by other users | Refused; that account has no credential until it is `chmod 600` |
| New machine joins the tailnet | Appears switched off until you give it slots |
| Kubernetes namespace declared in config | Appears switched off; slots come from config; one pod per job once enabled |
| Account has no usable token | Shown as "token not usable"; other accounts keep working |
| Owner won't sign in for usage | Estimate mode: usage scaled by calibration or increased by a safety margin, labelled "Estimated" |
| Organization account | Usage read with the installation token; no sign-in. Until the organization accepts Administration (read), a note shows and routing writes hold |
| Usage token expires | Routing continues when a usable scan and valid calibration cover enough usage. Otherwise it holds the current target. |
| Owner wants small jobs off hosted minutes | `cipool recommend` lists pool candidates and the minutes they would save; the owner edits the workflow |
| Runner never got a job | Reaped after idle timeout, registration removed |

### Restore hosted routing before leaving the pool

If an enabled workflow uses `CI_RUNNER` and the Repositories page shows **Pool**, pause routing writes as
described in [rollback and drain](guides/rollback-and-drain.md), then restore its hosted target in GitHub. Finish or cancel queued pool jobs before disabling the repository or revoking workflow verification.
Start a new run to verify the hosted target.
