# Changelog

All notable changes to CIPool are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and CIPool uses [Semantic Versioning](https://semver.org/) once it reaches 1.0. Before 1.0, minor releases may include breaking changes.

## [Unreleased]

### Fixed

- An always-on worker that goes offline in Tailscale now raises a `worker-offline` alert after `stale_heartbeat_s` (5 minutes by default). Before, an idle one could stay offline without any alert. Set the `opportunistic` class on a computer that may sleep or leave ([worker health](docs/REFERENCE.md#worker-health)).
- Overview lists workers that need a look first. Every alert now has a plain title, and alerts link to the page where you act on them. Settings no longer shows dry run in the warning color, and its command example can be scrolled with the keyboard.
- Outbound workers (off by default): messages from unknown senders are answered from memory instead of the database, and the nginx example counts an IPv6 /64 as one client. If you use that example, copy the new version.
- Placement no longer starts a runner that would fit only while the running jobs stay small. It now sets every active runner's full memory limit aside next to what the host's other services use, and the Workers page says how much that is. A Docker worker with two or more slots may take fewer jobs at once ([sizing](docs/DOCKER.md#size-a-docker-worker-for-placement)).
- A controller that is restarted again while its startup checks run no longer forgets that it was live. Before, the second start came up in dry run without an alert and needed the approval phrase again.
- A worker that was already held out of placement no longer stops the controller from returning to live mode at the next restart, however many restarts follow each other.
- `cipool readiness --configured` checks the approved `[runner]` settings while different ones wait for approval, so it explains why a worker is held out.
- A `spawn-failed` alert that names a repository now clears when a runner for that repository starts. It is raised when GitHub fails the repository or registration check, but only the worker's alert was cleared, so one HTTP 500 stayed open forever and hid later ones.
- A withdrawn small runner's cleanup pass no longer renews its launch window while the launch client still runs. After the original window ends, an operator's forced unblock can end a hung client instead of being refused as a launch in progress. An intentional exit opens a window from the exit only for a withdrawn runner that was never seen online; a runner already seen online no longer keeps its slot reserved for another window.
- One job that GitHub still lists as `in_progress` after its run completed no longer stops an account's usage ledger. Such a job already has a conclusion and an end time, but the collector took it for a re-run in progress, dropped the scan and hit the same job again on the next one, so the account never recorded a completed scan. A job with both is now counted as finished, in the ledger and in the queue, where it would have stayed listed as running.
- The usage ledger no longer fetches the same finished runs on every scan when their runner labels are unknown to CIPool, for example another tool's scale-set name. On an account with many such runs this used up the shared request limit, so scans took several cycles and the `ledger-sync-slow` alert kept returning. Their stored labels are now checked again locally whenever the rules or `fleet_labels` change.
- A runner that never receives its job configuration now exits after three minutes. Before, one whose controller stopped or gave up first waited until the job time limit (five days by default) and kept its slot, CPU and memory. On a full Kubernetes node that could stop the controller itself from starting again. This needs a runner image built from this version.
- Jobs of a run that was re-run no longer stay in the queue view as queued after GitHub cancelled them. A re-run gives its jobs new IDs, and CIPool read only the newest attempt, so it never saw how the earlier jobs ended and asked again on every poll. Such jobs are now looked up by ID after each dispatch, eight at a time, which also clears existing leftovers. They were never dispatched.
- One slow or unreachable worker no longer delays the health readings of the others. Workers are probed at the same time and each reading is recorded as it arrives.
- A runner that finished a short job no longer holds its worker slot until the launch window ends (`spawn_grace_s` × 2, 240 s by default). Once GitHub reports its job completed, the slot is released as soon as the launch client has exited and the runtime confirms the container or pod is gone. A runner with no completed job keeps the full window. `cipool unblock` and `cipool retire-runner` no longer wait for the window of a runner whose job completed either; their other checks are unchanged.
- A restart no longer routes repositories to hosted runners. The router ran before the first tick had checked any worker, read every worker as offline, wrote the hosted value and raised `fleet-offline`. It now waits for the first worker check and otherwise holds existing routing for that cycle.
- With `[placement]` enabled, the router no longer treats Kubernetes workers as offline for lack of a CPU and memory sample, which they never get. Only sampled (Docker) workers need a fresh reading.
- A restart no longer leaves the controller in dry run when a listed worker is disabled, or when a Kubernetes worker is still running one of its own jobs. A disabled listed worker is skipped like a disabled listed repository. For an unchanged saved approval, a busy Kubernetes worker whose only blockers are `unknown` is held out of placement (`live-deferred-workers` alert) while live mode returns for the rest. While live, the service re-probes any enabled listed worker that is not yet placeable and adds it back once its own checks pass.

### Changed

- Scheduled workflow runs can use the pool. Before, CIPool started runners only for `push` and `workflow_dispatch`, so a scheduled job always needed a hosted runner and failed when the account had no minutes left. `cipool workflow patch` and the templates now include `schedule`. Workflows with a CIPool `runs-on` line keep their behaviour until you add it there; update CIPool first. Scheduled jobs that already ask for the pool's labels, which waited before, now get runners ([details](docs/REFERENCE.md#how-it-works)).
- The size rule (off by default) counts a run's peak swap as memory it needed, so a job that swapped is not offered a small runner too early.
- An idle runner is kept past `idle_timeout_s` only while a waiting job fits its labels. Before, any waiting job of its repository kept it.
- A new runner image, or any other `[runner]` change, no longer ends live mode at the restart. The controller keeps running jobs with the settings you approved and shows the new ones in Settings, where you approve them when it suits you (`cipool mode runner` does the same). Nothing runs on settings you have not approved. The controller must first start once in live mode on this version ([details](docs/REFERENCE.md#changing-runner-while-live)).
- The cache action keeps its benefit when a lockfile changes. The npm, pnpm and Go profiles fall back to a snapshot saved for another lockfile with the same tool versions, from the same 48-hour window, and the install downloads only what is missing. The pip and Next.js profiles still need an exact match. Restoring never saves the snapshot again. Keys now start with `cipool-v2-`, so the first job after updating the pinned action is cold.
- Repositories are polled at the same time, and so are the runs within one repository, with at most eight GitHub reads open together. A tick starts about five seconds after a runner exits instead of waiting for the next `loop_interval_s`. New database indexes keep finished jobs and runners from slowing each tick. They are created at the first start.

### Added

- Overview has two new layouts, chosen in Settings and saved in the browser. **Slot board** (default) shows the queue beside the workers, with one box per slot. **Briefing** answers four questions: what to do, what is waiting and why, who is working, and what you save. Both start with one status sentence and a list of what needs you.
- Each runner also reports how long its job waited for memory, how often it hit its memory limit and its peak swap use. `cipool sizing` and Recommendations → Measured use show them. This needs a runner image built from this version; older images keep working and the figures read "not measured".
- `cipool history` shows who changed a worker, when and which fields changed. The controller stores worker changes and their source in SQLite alongside the update.

- Runner sizes, off by default (`[sizes] enabled`): `standard`, today's runner, and `small` with its own limits. Each worker can say which sizes it takes at once, for example `standard:1,small:1` or `small:2` (**Worker settings → Job sizes at once**, `cipool machine --accepts`). Slot, CPU and memory checks count each runner at its own size. A rule suggests small from a job's measured runs; the owner approves it per job (`cipool size`, **Use small**), and the job goes back to standard by itself at the first sign that it ran out of memory; a small runner already waiting for it is removed first, and the job waits until that is confirmed ([sizes and worker rules](docs/SIZING.md#sizes-and-worker-rules)). Only jobs under the new own-label contract run small: such a job asks for nothing but its own `cipool-job-…` label, and its small runner is registered with that label alone, so GitHub can give it to no other job. If GitHub reports other labels for the runner, nothing starts and the repository runs standard until the `small-labels` alert is resolved. `cipool workflow patch --own` writes the contract; restore the old line before rolling back to an older controller ([labels](docs/SIZING.md#labels)).
- Docker workers with a read-only root can set `[runner] scratch_medium = "disk"` to use fresh anonymous volumes. The default remains memory. Disk volumes have no per-mount size limit.
- Live CPU and memory of each Kubernetes runner pod, and of its node, on the Workers page. Off unless `[kubernetes_usage.<worker>]` names a source: metrics-server in the runner namespace (new `components/pod-metrics`, a read-only Role rule), metrics-server for nodes (new `components/node-metrics`, a ClusterRole), or a read-only Prometheus query URL ([live use on Kubernetes](docs/SIZING.md#live-use-on-kubernetes)). Readiness accepts the optional pod metrics rule. Docker and Podman workers show each busy runner's working memory.
- `cipool sizing`, `GET /api/v1/sizing` and **Recommendations → Measured use** show per job what finished pool jobs used: run, queue and runner start time, peak and working memory, in-memory files, average cores, throttled time, out-of-memory kills, runs that reached their limit, and set-up, container, checkout and cache step times. Each is a median, 95th percentile and highest value with its sample count. A figure no run reported reads "not measured" ([job sizing](docs/SIZING.md)). Docker and Podman workers now sample each runner's working memory at every probe, also with placement off.
- Queue groups waiting and running jobs by profile, repository and pull request, with expand and collapse. Every level has a priority control, and a control to prefer or require one worker. Profile, repository and pull request choices stay until undone; a job's priority still ends after an hour ([priority and worker choices](docs/REFERENCE.md#priority-and-worker-choices)). `cipool prioritize` takes `--profile`, `--repo` and `--branch`, and `cipool place` chooses a worker.
- Queue shows each job's typical time on GitHub-hosted runners and on the pool, and on each worker when choosing one.
- Opt-in per-job runner labels (`cipool workflow patch --exact`), so GitHub gives a runner only to the job it was started for ([exact job targeting](docs/REFERENCE.md#exact-job-targeting)). Update the controller before the workflows.
- [Outbound workers](docs/OUTBOUND_WORKERS.md): a computer without SSH or Tailscale can join the pool by making outbound HTTPS calls. You create a one-time link, approve the computer on the dashboard and type a one-time code into it, at setup and at every start. Jobs run in a container that can reach only GitHub and package registries. Off until `[outbound_workers] url` is set. It cannot run jobs yet: live mode refuses it until its readiness checks are built. Tested with stand-in jobs only. Adds the `cryptography` package.
- The controller records each pool runner's peak memory, in-memory files, CPU time, throttled time, OOM kills and limits in the new `runner_measurements` table ([measured use](docs/DOCKER.md#measured-use)). The runner prints them when its job ends, so this needs a runner image built from this version; older images keep working and record nothing. A runner that is killed has no figures, never zeros. `cipool sizing` and **Measured use** show the figures. They do not affect placement by default.
- The Workers page says why a Kubernetes runner pod is not running yet: the scheduler's reason, for example `1 Insufficient cpu`, or a container that cannot start, for example `ImagePullBackOff`. It comes from the pod list CIPool already reads, so it needs no extra access.
- **Remove** on the Workers page and `cipool machine NAME --remove` forget a disabled worker that has no active runners and is no longer named in the configuration. Before, a worker could only be disabled.
- `priority_class` for `[kubernetes_workers]` sets the `priorityClassName` of runner pods. With the opt-in component `deploy/kubernetes-worker/components/priority`, other workloads can evict runners on a full node, which fails the evicted job. The `k8s_admission` readiness check fails when the class does not exist. Unset by default; upgrading does not void a saved live approval.
- `cipool status`, **Activity → Controller loops** and an hourly `cipool stats:` log line show the controller's own memory (current and peak), CPU use, threads and database size, plus each service loop's cycle wall-clock and CPU times (last, median, p95, max). New metrics: `cipool_loop_duration_seconds{loop}`, `cipool_loop_cpu_seconds{loop}`, `cipool_controller_peak_rss_bytes`, `cipool_controller_threads` and `cipool_controller_db_bytes`.
- Per-worker placement reserve. **Worker settings** (formerly *Edit slots, class and allow-list*) and `cipool machine NAME --reserve-cpus/--reserve-memory` take a fixed amount or a percentage of the machine; empty keeps the `[placement]` reserve. An enabled worker without room for a runner shows why on its Workers row (free memory or CPU after its reserve, against what a runner needs). The state API adds `fit` per worker and `placement`.
- `tailscale_worker_tags`: only discovered tailnet devices with one of these tags can be enabled, configured, checked or given jobs. Discovery records each device's tags. The Workers page lists other devices read-only as **Not a worker**, behind a **Registered workers only** filter, with a link to the tagging steps, and `cipool machines` adds a `worker` column. Empty by default, which keeps today's behaviour.
- Opt-in `actions/cache` composite action for trusted private push jobs on self-hosted Linux runners, with npm, pnpm, pip, Go and Next.js (Turbopack) profiles. Each snapshot is reused for at most two UTC dates (48 hours). Restoring yesterday's snapshot never re-saves it, and only a job that misses both dates saves a new one.
- The Queue page and `cipool queue` show each job's pull request number (linked) or branch, and a direct link to the job's logs. Search matches `#123` and branch names. Rows recorded before this release fill in at the next poll of a queued or running run; finished history stays blank.
- `kubernetes-namespace` readiness profile for `[kubernetes_workers]`: least-privilege access through a SelfSubjectRulesReview, Pod Security admission through server-side dry runs, and an image pull and egress probe from one short pod built from the runner spec. Live mode can now admit Kubernetes namespace workers.
- `egress_gate` for `[kubernetes_workers]`: an init container holds each runner until the gate endpoint is denied from inside the pod, closing a startup window found on K3s; the controller refuses a launch while that endpoint does not listen. The Kubernetes readiness profile requires the gate, counts a pod-side denial only for fixtures the controller sees listening, and its rules review no longer needs CRD access.
- `[readiness] workers = [...]` admits several workers in one live scope. Every listed worker must pass; the confirmation phrase lists them. `worker = "NAME"` still works.
- `[readiness] repositories = [...]` admits several repositories in one live scope. Workers are probed once and each other repository gets the App and access checks; the phrase lists every repository, then every worker. A listed repository can be disabled and re-enabled without voiding the approval; one that was disabled when the approval was given needs a new readiness run and phrase once enabled. `repository = "OWNER/REPO"` and its saved approval still work.
- `skills/cipool-onboard-repo`: onboard a project, switch it between the pool and hosted runners, and set per-project and total concurrency.
- A saved live approval that startup refuses only because checks could not be evaluated (for example, a runner pod
  still holding the namespace's pod quota) is retried every `live_retry_s` seconds (default 300) until it passes, a
  check fails, the scope changes or the operator chooses a mode. Startup refusals open a `live-refused` alert naming
  the blocking checks.
- `cipool compare` and `GET /api/v1/comparison`: per job, hosted versus pool run time, slowdown, and the hosted minutes and USD the pool saved, priced at the job's hosted median.

### Fixed

- The usage ledger no longer abandons an account's whole scan when GitHub reports a finished job that completed before it started (counted as 0 minutes) or without an end time (collected again later). One such job had stopped one account's ledger for five weeks.
- `cipool stats` counts only jobs a runner ran; cancelled and skipped jobs measured waiting time (a pool job that waited a day read as a 24-hour run).

### Changed

- Runner image base: actions/runner 2.339.0 (was 2.338.2), pinned by digest.
- Dispatch shares slots fairly within one priority: the next free slot goes to the repository with the fewest runners, oldest job first, instead of strictly the oldest job. Boosted jobs and higher repository priority still go first.
- The runner image workflow publishes to `ghcr.io/OWNER/REPOSITORY-runner`, the source repository's own package, like the controller image. Existing deployments keep their pinned digest until they repin.

### Added

- `pool_without_worker` routing setting (`always`, `if-enabled`, `never`) for an account whose allowance is spent while no worker that can serve the repository is online. Change it on the dashboard Settings page, with `cipool settings set pool_without_worker VALUE`, or under `[routing]` in config.toml. The default, `always`, keeps the previous behaviour.

## [0.0.1] - unreleased candidate

### Added

- Worker runtime detection for Docker Engine, Docker-backed Colima, Docker Desktop and Podman. The worker keeps its selected engine for runner operations and maintenance.

- Graceful stop: on SIGTERM the controller starts no new cycle, `CI_RUNNER` write, runner launch, reap or dashboard change, and waits up to `stop_grace_s` (default 20 s) for running cycles. The shipped Compose, systemd and Kubernetes files allow 30 s before SIGKILL.
- Live signal for the slow-scan limitation: a `ledger-sync-slow` alert per account whose ledger sync outlasts the router's write window, and label-free Prometheus metrics for sync time, slow syncs, the write window and deferred writes.
- Shared controller with one priority queue across connected accounts, repositories and workers, with billing-aware routing between hosted GitHub Actions and the pool.
- Usage ledger that estimates hosted minutes from visible workflow jobs, calibrates against exact billing readings, and reports pool savings.
- Dispatcher that provisions just-in-time, ephemeral, non-root runner containers on registered workers, with a hosted fallback and drain behavior.
- Worker onboarding over SSH with a dedicated login from a bootstrap script, plus discovery of peers on a connected Tailscale controller.
- Opt-in rootless Docker mode for Linux workers, and a per-worker report of Docker mode.
- Worker heartbeats, stuck-runner classification and a manual unblock command, with configurable automatic handling in dry run first.
- Recommendations that suggest which jobs suit the pool, based on job history. Advice only; CIPool does not edit workflows.
- Rebuilt dashboard (Next.js) at the root path.
- Workers, Queue and Repositories screens in the rebuilt dashboard: worker state, Docker mode, health and stuck runners, drain and resume, connection checks and settings; queued and running jobs with prioritize; repositories by account with enable and priority and cap editing. Writes state when they only record a decision in dry run. The dashboard also fits phone width.
- The state snapshot reports each repository's expected job minutes and concurrent jobs.
- Accounts, Activity and Settings screens in the rebuilt dashboard: per-account usage, allowance, reserve and hysteresis editing and the usage sign-in (organizations are told they never sign in); alerts with resolve, routing decisions, router preview, worker health, finished jobs and timings; dry run and live switching with confirmation and the runner-config guard, plus health settings and their sources.
- GitHub App creation from Get started and Integrations. GitHub's callback returns to Get started.
- Recommendations screen in the dashboard: per account, the jobs to move to the pool, keep hosted, already pooled or with too few runs, with minutes and cost and what to change in the workflow. Read-only advice.
- Workers show their backend: Docker on the controller host, Docker over SSH, or Kubernetes with its namespace (headroom not measured). The snapshot carries a `backend` summary per worker.
- Playwright end-to-end tests (`cd web && npm run test:e2e`) and a CI job that drive every dashboard screen and action through the real controller handler against the simulated preview controller.

- Docker Compose deployment with an optional Tailscale sidecar, a container health check, and a Kubernetes base plus an opt-in Tailscale sidecar component.
- Default runner image built from the repository, with a stdin-based just-in-time entrypoint.
- Explicit worker backend interface, and an opt-in Kubernetes pod backend (`[kubernetes_workers]`, one pod per job, JIT config over stdin) with a namespace-scoped RBAC example. Tested on a throwaway local cluster with a stand-in runner image; not yet run with a real job.
- Opt-in runner hardening, off by default. `[runner] read_only_root` gives a read-only root filesystem with
  size-capped tmpfs mounts (`tmpfs_size`) on Docker, and `readOnlyRootFilesystem` with size-limited `emptyDir`
  volumes (`scratch_medium` memory or disk) on Kubernetes. `[runner] network` attaches Docker runners to an
  operator-created network. Also an opt-in egress NetworkPolicy component for runner pods, and firewall examples in
  the Docker docs. The runner image now links its JIT config files into a mountable state directory.
  `[runner]` now rejects unknown keys.
- Command-line interface for status, queue, machines, repositories, decisions, statistics, health and recommendations.
- Optional FleetHub reporting of host memory observations, independent of routing mode.
- Architecture, onboarding, user-journey and GitHub App setup documentation, and a threat model.
- Task guides under `docs/guides/`: controller on Docker Compose and on Kubernetes or K3s, Tailscale setup, GitHub App and billing, Linux, macOS and Kubernetes namespace workers, going live, and rollback and drain. Each states how far that path has been verified.
- `docs/REFERENCE.md`: commands, configuration, files, behavior details and known limitations, moved from the README.
- Organization accounts: an App installation on an organization is discovered as an organization, its usage is read with the installation token (new App permission: Organization Administration, read only), and nobody signs in. Its starting allowance comes from `organization_allowance_minutes`. Existing installations must accept the new permission. Simulated tests only; not yet run against a real organization.

### Changed

- The worker `backend` field in the state snapshot is now a summary (type, namespace, whether headroom is measured) instead of the stored Kubernetes worker config, which named the kubeconfig path.
- Overview fits phone width: its account, worker and queue rows wrap instead of scrolling sideways.
- The README is rewritten around a five-minute dry run: what CIPool does, who it is for, its current limits, then copy-paste steps on the published image, features, how it works and a docs index. Reference material moved to `docs/REFERENCE.md`.
- The `docker run` quick start mounts a volume for the controller's SSH key and `known_hosts`, and a tmpfs for SSH connection sockets, so the published image can prepare and reach workers. Before, it had no SSH key and could not prepare a worker.

### Removed

- The classic single-file dashboard (`cipool/ui.html`) and its `/classic` route. Without a dashboard build, `/` now answers 503 with how to build it, instead of redirecting to `/classic`.
- The rebuilt dashboard reads the connection check result as the controller sends it. Before, "Register and check" showed an unreadable-response error against a real controller.

- The controller restarts when a service loop hangs.
- Connections handling covers Tailscale state, worker lingering for the worker login, and pruning of stale discovered nodes.

### Fixed

- Dispatch rechecks repository and worker admission before requesting a JIT runner and before starting it. If admission changes, dispatch reports the job as waiting and retries on a later cycle.
- The controller image's installed CIPool package includes the Apache-2.0 license file.

- Kubernetes runner cleanup waits up to 60 seconds for a pod to be deleted and confirms deletion with an unfiltered lookup. A finished pod whose delete failed was reported as removed and leaked, and a forced cleanup could free the slot while the pod was still terminating. A pod that is still there keeps its runner `stopping` and cleanup retries.
- A Kubernetes worker's kubeconfig, `in_cluster`, context and namespace can no longer change while it has runners that are not gone. Cleanup would have looked for their pods on the new target.
- Runner pods get `[runner]` `memory` and `cpus` (or the placement budget) as container limits, and as requests, when the worker sets no `limits`, like Docker runners do. Worker-level requests and limits still win.
- Runner pods under `read_only_root` set `fsGroup` to the runner group, so the scratch volumes' ownership is explicit.

### Security

- Credential files that other users can read are refused, and a refused credential does not fall back to another source.
- Workers can be limited to chosen accounts or repositories, and extra runner labels cannot claim hosted or controller labels.
- Dashboard writes check the request origin and header, and the dashboard stays bound to loopback.
- Container runners run non-root with `no-new-privileges`, without host mounts or privileged mode.
- The Docker egress firewall examples now also drop input from the runner bridge. Traffic to the worker's own addresses arrives on `INPUT`, so the earlier examples left services on the worker reachable from jobs.
- The Kubernetes docs and threat model state that the egress NetworkPolicy may not block traffic to the pod's own node, and that every Secret and ServiceAccount in the runner namespace is inside the launcher credential's trust boundary, so the namespace must hold no Secrets and no ServiceAccounts beyond `default` (no RBAC) and the launcher's own `cipool-pod-launcher`. The architecture diagram shows the optional egress controls.

### Known limitations

- Live mode is not yet verified on a real worker. Dry run is the tested path.
- Organization accounts have not been run against a real organization. CIPool cannot read an organization's plan, so its allowance is set by hand.
- The dashboard has no built-in login and binds to loopback. Remote access goes through the Docker Compose `remote` profile (Tailscale Serve plus a Google sign-in proxy) or an SSH tunnel.
