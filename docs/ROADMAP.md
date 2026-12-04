# cipool architecture & roadmap

This document tracks implemented features and planned work. Implementation status refers to the source code. Deployment and real-service verification have separate milestones. Keep deployment-specific hostnames, tailnet addresses, account names, worker inventory, and credentials outside the repository.

Deployment-specific notes are kept outside the repository.

## Implemented today

### Control plane & state
- **Single-process Python service** (Python standard library plus declared Prometheus and OpenTelemetry dependencies, SQLite-backed, single replica) with three background loops:
  - **Discovery**: refreshes accounts (`gh`, GitHub App, token files; personal accounts and organizations), private repositories, and peers visible to a connected Tailscale controller. SSH workers can also be registered in the dashboard or declared in `[ssh_hosts]`.
  - **Router**: computes monthly private-repo hosted minutes (`remaining = allowance - used` with SKU multipliers), switches `CI_RUNNER` between `"ubuntu-latest"` and `["self-hosted","fleet"]` using reserve + hysteresis, writes only on change, pauses writes on unreadable usage, and handles month rollover. A per-cycle write deadline (`0.5 * router_interval_s`, with `router_interval_s` required to be 400 to 86400 s, refused at startup otherwise) stops new writes halfway through the interval, accounts rotate on a shared turn counter with deadline-deferred accounts and repositories retried first next cycle, and `estimate`-mode accounts whose own ledger collection outlasts the write window route on their last finished scan first. Write deadline, rotation, deferral-first ordering, and last-scan routing are verified with simulated tests only; live GitHub latency against the ~185 s in-flight write estimate (from code timeouts; a conditional figure, not a guaranteed bound) and a real multi-account run still need real-world verification.
  - **Dispatcher**: drains the shared priority queue (`repo priority -> age`), checks CPU/RAM headroom (`[placement]`) and slot caps (`always_on` before `opportunistic`), mints repo-level just-in-time runners, and launches one-job non-root containers locally or over SSH.
- **Safety invariants**:
  - Private repositories only (public repositories cannot be enabled).
  - Fork pull requests and untrusted events are never dispatched to pool runners.
  - App credentials and access tokens stay in protected files. JIT payloads pass over `stdin`. The dashboard shows the short-lived GitHub device code when the operator starts billing authorization.
  - Loopback-only HTTP bind (`127.0.0.1` by default, rejecting `0.0.0.0`) with `Host`/`Origin` validation on writes. Optional remote access through Tailscale Serve and a Google sign-in proxy (Docker Compose `remote` profile).
  - Token files and GitHub App files that other users can read are refused.
  - Per-worker allow-lists restrict a worker to chosen accounts or repositories; worker extra labels are validated.
  - Never executes `gh auth switch`.
- **Dashboard & CLI**:
  - Fleet board showing registered and discovered workers, active slots, wait reasons, one-hour priority boosts, account usage, routing decisions, and alerts.
  - In-app GitHub App creation, per-account billing authorization, and SSH registration with connection checks, worker class, and slot limits.
  - CLI subcommands for discovery, machines, repos, owners, routing, queue/priority, mode (`dry`/`live`), GitHub App & token checks, collaborator access, workflow linting/patching, maintenance, timings, job-to-pool recommendations (advice only), and optional read-only FleetHub host observations.
- **Packaging & verification**:
  - Systemd service/timer units (`deploy/`) and non-root K3s deployment manifests (`deploy/kubernetes/`, `Dockerfile`) with persistent SQLite storage and graceful `SIGTERM` shutdown. An opt-in Tailscale sidecar component (`deploy/kubernetes/components/tailscale`, [guide](KUBERNETES.md#tailscale-sidecar)); rendered and tested only.
  - Docker Compose deployment (`deploy/docker/`, [guide](DOCKER.md)): controller plus a digest-pinned Tailscale sidecar, dashboard published on host loopback only, private files seeded into a volume. The image carries the Tailscale CLI and skips its own tailnet node as a worker. Exercised in dry run on a real Linux arm64 host with a real Linux x64 worker over a tailnet.
  - Controller health and restart ([guide](DOCKER.md#health-and-restart)): a Compose health check against `/healthz` (visibility only), and a watchdog that exits the process when a service loop cycle runs longer than 15 minutes, so Compose or systemd restarts it. Simulated tests only; not exercised on a real host.
  - Worker bootstrap for Linux and macOS (dashboard **Prepare the worker**, `GET /api/v1/worker-bootstrap`, `cipool worker bootstrap`): dedicated `cipool` login, Docker access, controller key with `restrict` and tailnet-only `from=`, rotation by re-running. The Linux script was run on real hosts; the macOS script has only been rendered and syntax-checked.
  - Offline simulated tests, dashboard JavaScript syntax checks, and container smoke tests. GitHub Actions scans PR commits. Local `pre-commit`, `commit-msg`, and `pre-push` hooks run hygiene checks at check-in and before push.
- **Usage ledger (merged in PR 12)**:
  - Records finished jobs per account from Actions job history (installation token only), calibrates against exact usage, keeps routing on a calibrated estimate when a usage token stops working, supports per-account `estimate` mode for owners who won't sign in, and reports pool minutes and avoided hosted cost. Verified only with simulated GitHub so far.
  - Rate-limit waits apply per credential: the App installation (kept when its token is reissued), the App billing sign-in, or one shared personal access token. Ledger reads stop while less than 20% of the hourly limit remains, leaving headroom for routing and dispatch. `[usage]` settings are validated at startup.
  - Routing writes and runner launches check the live repository's GitHub ID against the recorded one. Verified only with simulated GitHub so far.
- **Rebuilt dashboard** (`web/`, served at `/`; the classic dashboard is removed):
  - Next.js static export with a sidebar shell and Overview, Integrations and Get started screens. Backed by `/api/v1/integrations` and `/api/v1/onboarding`, derived from the snapshot without network calls. It is served at `/` (old `/next/` links redirect). Every screen is built (see item 1), plus Recommendations and per-worker backends. Playwright end-to-end tests drive every screen and action through the real handler against the simulated preview controller, in CI and locally; the classic dashboard and `/classic` are removed. Verified with simulated I/O, and loaded behind the sign-in proxy in a real deployment.
- **Service observability**:
  - Fixed-label HTTP request metrics, opt-in OTLP request spans, and a separate metrics listener; request data is excluded from telemetry.
  - Supports Prometheus scraping and OTLP collection alongside the control plane.

## Roadmap

### Product direction (decision recorded 2026-12-04)

**Build CIPool first as a dependable self-hosted product for personal use and the operator's own fleet.** In this
phase, one operator runs one controller for GitHub accounts and repositories they own or are explicitly authorized to
manage, and connects worker machines they control. The controller may serve several of that operator's GitHub accounts
and repositories, but that is not multi-tenancy: there is one trusted operator, one configuration and database, one
control plane, and one shared worker pool. The operator explicitly chooses repositories and workers. Keep dry run,
hosted fallback, private-repository restrictions, worker checks, and drain behavior as the safety baseline.

The current architecture and deployment guides describe this self-hosted, single-operator boundary. CIPool does not
currently provide a hosted customer service, customer accounts, tenant isolation, or support for unrelated customers
sharing one controller. Installing a GitHub App grants only the permissions the installation owner approves; it does
not grant access to a customer's compute machines or make the controller multi-tenant. Connecting a worker remains a
separate, explicit trust decision. Do not market the current controller as a multi-customer SaaS.

#### Personal-use product: current priority

- Finish the operator journey end to end: install/run the controller, create or configure the GitHub App, install it
  on the operator's account(s), select repositories, authorize any required personal usage read, connect a worker,
  understand the dry-run recommendation, and safely enable one repository only after acceptance gates pass.
- **GitHub App personal self-host setup still needs public-path acceptance.** An earlier disposable loopback run
  recorded a real GitHub callback, manifest exchange, and protected credential save. This follow-up verified the
  persisted App owner, slug and installation link, plus the existing installation's repository access and separate
  billing authorization. No failure was reproduced in those later steps. A fresh creation through the public HTTPS
  callback and a clean first-run journey remain unverified, so the owner-reported end-to-end problem is not considered
  resolved. Verify the redirect, exchange, protected save, account/repository selection, and recovery from
  cancellation or callback failure on a disposable setup. Keep the controller in dry run and do not change or remove
  the existing App installation. Record each real-GitHub step separately from simulation.
- Make every status name what it proves. App credentials configured on the controller, App installation/access for a
  GitHub account, repository access, billing/usage authorization, worker connectivity, and live admission are distinct
  states. Never imply that one proves another.
- Keep permission requests minimal and visible before consent. Do not collect a user's email merely because a hosted
  product might need identity later. A self-hosted installation should use GitHub account/organization identifiers
  needed for GitHub operations and should not send them to a CIPool-operated service by default.
- Preserve self-hosting choices: Docker Compose, Kubernetes where documented, and CLI workflows. Keep secrets in the
  controller's protected local storage, keep the dashboard behind its documented access boundary, and make backup,
  upgrade, recovery, and data deletion steps understandable to an individual operator.
- Complete the real dry-run acceptance, worker/image verification, recovery and rollback work elsewhere in this
  roadmap before calling the personal product solid. A green simulated suite alone is not a production-readiness claim.
- The public GitHub App owner is a product identity choice, separate from the account that installs it. During this
  personal-use phase, a self-hoster can create an App under their own user or organization. A maintained, shared
  CIPool App owned by a project organization is a later distribution choice; it is not required to self-host and must
  not be implied by the current account-installation support. For self-hosting, operators must own their App and keep
  its private key on their controller: the holder of a public App's private key can mint installation tokens for that
  App's installations, so sharing the maintainer's key across unrelated operators would cross customer trust
  boundaries. A centrally held product App key is appropriate only for a future service designed to authorize and
  isolate tenants. GitHub does not transfer an existing App between a user and an organization; a future owner change
  means creating a new App and deliberately migrating installations and controller credentials.

#### Later: evaluate open core and hosted multi-tenant SaaS

Once the self-hosted product has stable interfaces, verified operational procedures, and real-user feedback, create a
separate productization proposal. Do not add tenant identity, hosted customer data, or SaaS assumptions to the current
controller as incidental setup work. The proposal should decide whether the hosted product belongs in a separate
repository or a separate branch/product line. Prefer a separate repository if the hosted service adds independent
identity, tenant data, hosted credentials, deployment, compliance, or release boundaries; prefer sharing a repository
only if a concrete shared-code benefit outweighs those boundaries. Either path must keep the self-hosted controller
usable and releasable without the hosted service.

The proposal should answer these questions before implementation:

- **Product and account model:** who is the customer (individual, GitHub user, organization, or team); whether one
  customer can connect multiple GitHub accounts; how installation ownership and administrator roles work; and how a
  customer removes the App, disconnects a worker, exports data, and deletes their account.
- **GitHub App distribution:** whether a maintained public App is owned by the project organization; the exact
  repository, organization, and user permissions required for each capability; how permission upgrades are explained;
  how installations are suspended/revoked; and how webhook delivery, retries, and App key rotation are operated.
  Do not request email or profile access by default. If email is proposed, name the specific user-facing purpose, make
  it optional where possible, document retention, and assess whether GitHub's stable account ID is sufficient.
- **Customer-owned compute:** define an explicit worker enrollment and revocation protocol, identity proof, outbound
  connectivity, key/token rotation, resource limits, updates, health checks, drain, and incident recovery. App
  installation must never silently authorize CIPool to reach a user's machines. Decide whether the hosted service
  schedules onto only customer-owned workers, offers managed capacity, or supports both; managed capacity is a
  separate product and cost/security decision.
- **Tenant isolation and secrets:** define tenant-scoped authentication/authorization, database and object ownership,
  per-tenant GitHub credentials, encryption and key rotation, backups, support access, audit records, rate limits,
  deletion guarantees, and isolation tests. Review queue fairness, worker assignment, logs, metrics, traces, caches,
  and incident tooling for cross-tenant disclosure. The current single-operator SQLite/controller trust model is not
  evidence of SaaS isolation.
- **Data lifecycle and privacy:** inventory every stored GitHub field and job/workflow datum; state why it is needed,
  where it resides, who can access it, its retention period, and deletion behavior. Minimize collected data; never
  store workflow source or job secrets unless a later capability has a documented requirement and explicit design.
  Decide telemetry defaults and ensure customer identifiers, repository names, tokens, and job content do not leak into
  shared logs or metrics.
- **Operations and commercial boundary:** choose service regions, availability and recovery objectives, support
  access controls, security response, abuse handling, usage/cost accounting, billing responsibility, and the supported
  upgrade/deprecation policy. Decide which features remain in the open-source self-hosted core and which hosted
  services, if any, form the commercial layer. Do not use the open-core label until this boundary is concrete and
  documented.
- **Security and validation gates:** produce a SaaS threat model and architecture before coding; independently review
  the App permission set and GitHub API behavior; test tenant isolation and authorization failures; threat-model
  compromised workflows, workers, maintainers, support staff, and GitHub tokens; and run a private pilot with explicit
  participant consent and a tested deletion/incident process before general availability.

**Entry gate:** personal-use acceptance is complete, self-hosted installation and upgrade paths are repeatable, at
least one real operator besides the maintainer has completed setup with consent, current threat-model findings are
resolved or explicitly accepted, and maintainers agree to fund ongoing security and support. These are proposals for
future planning, not claims that the gates are met.

**Separation decision:** defer choosing branch versus repository until the productization proposal. Keep today's
self-hosted core portable and independent; if the future hosted product requires a distinct identity and security
boundary, create a separate repository and consume a versioned core/interface rather than coupling hosted-only behavior
into this controller. Record the final decision and migration plan before starting SaaS implementation.

### Near term (before first live run)
1. **Dashboard rebuild (Next.js, in this repository)**:
   - Replace `cipool/ui.html` with a Next.js dashboard in `web/`: an app shell with a sidebar (Overview, Queue, Workers, Repositories, Accounts, Activity, Get started, Integrations, Settings). Ship it as a static export served by the Python controller, so the single process, loopback bind, origin checks, and `X-CiPool` header stay as they are. Pin the stack to the versions used across our projects (Node 24.22.1 Alpine by digest in the build stage, Next.js 16.4.6, React 19.3.1, TypeScript 7.0.2, Tailwind CSS 4.3.3). See the [dashboard architecture proposal](UI_ARCHITECTURE.md).
   - *Built (default at `/` since 2026-12-01):* Overview, Integrations and Get started, with the `/api/v1` endpoints for connector status, onboarding progress and per-account next actions. *Also built:* Queue, Workers, Repositories, Accounts, Activity and Settings, and GitHub App creation in Get started and Integrations, so every classic dashboard action exists in the new UI (checked with simulated data in tests and a headless browser at desktop and phone width; Queue, Workers and Repositories also loaded read-only against a real dry-run deployment without errors; the other screens not yet). *Done (2026-12-01):* Playwright end-to-end tests (`npm run test:e2e`, CI job "Dashboard end-to-end") cover every parity action, each screen at 390 px, and the write protections; `ui.html` and `/classic` are removed. *Next:* contrast and wider keyboard coverage in the e2e suite, and dropping the `/api/*` aliases once nothing uses them (the container smoke test still reads `/api/state`).
   - The preview has been merged. App installation and billing authorization were verified in dry run against real GitHub (see item 2). App creation now runs from Get started; a disposable local loopback run recorded a successful fresh App exchange and protected save. The follow-up verified the saved owner and installation link, and confirmed repository and billing access on the installed App. The public HTTPS callback and clean first-run journey remain unverified.
   - **Harbor Navy (local):** themes, type and shared controls across all ten pages, with a full Overview layout redesign and targeted Activity and Queue copy changes. Overview links worker alerts to the connection check. Registration locks its fields until the backend replies. The static build rendered all ten routes against deployed dry-run GET responses through a local preview. Worker writes were exercised against Python with simulated external calls. Viewing-distance checks and deployment of the refreshed build remain open.
   - The flows are in the [user journeys](USER_JOURNEYS.md#dashboard-journeys). A Kubernetes worker row backed by a real cluster still needs verification.
   - The dashboard sidebar has a Theme control for System, Light, and Dark. The selection is saved in the browser.
   - **Journey cross-check (2026-12-03):** all eleven dashboard journeys have an entry point and all seventeen dashboard API operations have UI callers. First worker enablement now requires a successful backend connection check from the dashboard. Previously enabled workers can resume. Repository enablement reflects GitHub access, and worker checks describe the Docker or Kubernetes backend. Overview and Activity name slow usage scans and unexpected namespace pods. Phone checks cover all ten routes in fleet, empty and scale, including opening worker registration at 320 px. A keyboard test covers the skip link and opening registration. An axe color-contrast scan reported zero violations on the ten routes in both themes with synthetic fleet data. The current build also rendered all ten routes against read-only responses from the deployed dry-run controller.
   - **Keyboard acceptance (2026-12-03):** Chromium used Tab and Enter to reach and open all ten sidebar destinations and run the routing preview at 1440 px and 390 px. Each sidebar link displayed a focus outline and marked the active page after navigation. This used the local scale fixture with simulated external I/O.
   - **Remaining dashboard work:** keyboard coverage for remaining forms and dialogs, and manual contrast and chart readability checks. Personal billing sign-in passed against real GitHub through the refreshed dashboard; five focused Chromium setup journeys now cover permission disclosure keyboard activation. A live onboarding walkthrough found two misleading states: App credentials showed as "Connected" even when the viewer's account was not identified, and token-based repository access was labeled as an App installation. The card now says "Configured," account rows distinguish App-token verification from repository access through another credential, and the panel shows the App owner when GitHub metadata is available with a direct installation link. A personal GitHub account can own the App; an organization is recommended for a durable project identity but is not required. The current dashboard code has simulated coverage; fresh creation through a public callback and a clean first-run journey remain unverified. The earlier billing-step copy change also remains pending deployment and owner approval. Keep workflow attestation, stuck-runner recovery, health-setting edits, host setup, and Kubernetes RBAC in their documented CLI or deployment workflows. CodeRabbit reviewed the 24-file journey follow-up and reported zero findings. The dashboard starts routing previews in the background and polls for status. It shows whether the request is queued, reading usage and job history, or finished. The existing synchronous API remains available. Both paths share one preview slot, and the asynchronous result expires on routing input or billing month changes. Real large-account timing still needs verification.
2. **Dry-run onboarding acceptance**:
   - Use the rebuilt dashboard's Get started flow and verify it with one real GitHub App installation, one selected private repository, and one selected worker. Confirm billing and repository access by HTTP status, authenticated SSH and Docker access, and that dispatch previews respect slot limits and skip drained workers. Keep the controller in dry run throughout.
   - *Progress (dry run, real services):* one shared App created from the dashboard, Device Flow enabled, installed on personal accounts with one selected private repository each, and billing authorized per account (`Plan: read`). `cipool auth check` returned 200 for repository access and billing on every account, and the router read real billing for all of them after the timestamp fix (PR 15). The controller ran in Docker Compose with the Tailscale sidecar; Linux workers were bootstrapped with the dedicated `cipool` login, host keys pinned, and passed the connection check. No repository is enabled yet.
   - *Local dispatch acceptance (2026-12-03):* the dry-run preview allocated the last free slots in priority order across two synthetic accounts and queued the remaining demand. After the worker drain request, the next preview skipped that worker and kept its busy runner record. The test used the real engine and HTTP handler with simulated GitHub and Docker. It minted no JIT configuration, launched no runner and wrote no GitHub variable.
   - *Read-only deployment check (2026-12-03):* health and the state, onboarding, integrations and recommendations endpoints returned HTTP 200 through the existing local tunnel and preview. The controller reported dry run. Its snapshot had no usable billing totals for the ledger comparison.
   - *Latest read-only check:* the acceptance controller stayed in dry run with one disabled repository and zero workers. The state and onboarding endpoints returned HTTP 200. Health had returned HTTP 503 because the dispatch tick had failed and was stale. A thread sample of that process, which ran code from before the retry fix, showed the tick thread had exited, with no `service-error` alert stored: the cycle failed, the alert write failed too, and the second exception ended the thread. The original traceback went to a launcher pipe and is lost. The loop now retries after a failed alert write and writes each loop failure with its traceback to stderr. After a restart on current code, still in dry run, health returned HTTP 200 with all three loops fresh.
   - *Real hosted billing parity (one minute):* one approved `workflow_dispatch` run on the disabled private acceptance repository completed on a GitHub-hosted Linux runner. On the next router cycle the dry-run ledger recorded one Linux job of one minute for that run, and a read-only App billing read for the same UTC month reported one `Actions Linux` minute for the same repository (gross $0.006, net $0 inside the free allowance). Minutes match exactly; the ledger's USD figure uses the same $0.006 Linux rate. No routing decision or GitHub write was made. One minute only checks parity. Calibration still needs at least 30 exact minutes, and multi-SKU, rerun and large-account cases remain unverified against real billing. The router reads exact billing only for accounts with an enabled repository, so this comparison used a separate read.
   - *Still open:* real repository access is verified on the private acceptance fixture, which remains disabled. No worker is registered there, so worker identity, connection checks, and preview placement with real job labels remain unverified. The billing comparison needs a hosted Actions job and completed ledger history for the same period.
3. **Verified ephemeral runner image**:
   - Build and CI-verify a digest-pinned, non-root runner image implementing `/usr/local/bin/cipool-runner` (reads one JIT payload from `stdin`, drops capabilities, leaves no credentials in args/env/logs, cleans up on exit or interruption).
   - *Decision:* cipool builds and publishes the default image: a thin wrapper on GitHub's official actions-runner image whose only addition is the stdin entrypoint (GitHub's documented JIT path puts the token in an argument or environment variable, visible to `ps` and `docker inspect` on a shared worker). Build it in CI with signed provenance, pin it by digest and rebuild when GitHub releases a new runner. Custom images stay possible per repository, each approved by the owner in the dashboard.
   - Document that the official runner image is minimal, unlike GitHub's hosted `ubuntu-latest`, so workflows that rely on preinstalled tools need setup steps or a fuller image.
   - *Status (2026-12-01): built and published from CI, not yet verified on a worker.* `runner/` holds the image (base `ghcr.io/actions/actions-runner` pinned by version and digest, plus `cipool-runner`, which reads one base64 line from stdin, fails closed on bad input or root, and hands the config to `Runner.Listener` in `ACTIONS_RUNNER_INPUT_JITCONFIG`, never in argv or `docker inspect`). `.github/workflows/runner-image.yml` builds amd64 and arm64, smoke-tests each, publishes to `ghcr.io/OWNER/cipool-runner` with buildx provenance, an SBOM and an artifact attestation, and checks weekly for a newer runner release. Documented in [DOCKER.md](DOCKER.md#runner-image). *Simulated:* unit tests run the wrapper with a stub listener; the smoke test runs the image with a stub listener and a fake config. *Checked locally:* an arm64 build passed the smoke test, and the real listener in that build read a fake config from the variable, masked it and removed the variable. *Ran in CI (2026-12-01):* the workflow ran on GitHub-hosted Linux. The amd64 and arm64 builds and their stub smoke tests passed, and on `main` it published the multi-arch image to GHCR with buildx provenance and an SBOM. The GitHub artifact attestation step failed with "Feature not available for user-owned private repositories"; the step is allowed to fail, so the provenance is unsigned. *Not yet done:* the image has not been pulled on a real worker or run a real JIT job. The owner chose public GHCR visibility for the controller and runner packages; verify each exact package and digest anonymously before relying on worker pulls. Using the image live stays blocked on owner approval (item 4).
4. **Canary live run & rollback drill**:
   - Validate the live verify-live checklist (billing API response shapes, App user token acceptance, JIT runner group 1 registration) on a single private canary repository, then run a rollback drill (`cipool mode dry`, delete `CI_RUNNER`, confirm hosted fallback).
   - Requires explicit owner approval after the dry-run acceptance and runner image verification. During the canary, confirm a running job finishes while its worker drains. Verify real slot sharing across accounts and repositories before expanding live scope.
   - **Controller shutdown.** SIGTERM waits up to `stop_grace_s` for running service cycles and blocks new live actions at their admission checks. Verified with simulated I/O and real process signals. In a disposable offline Compose fixture with the shipped 30-second stop timeout, `docker compose stop` let a 13-second in-flight cycle finish and the CLI exited with code 0. A 30-second cycle under a one-second controller grace period exited with code 0 after about one second. Systemd, Kubernetes and production Compose still need checks on approved test deployments.
   - **Late CI_RUNNER write after rollback.** *Done:* the router sends no unsent write once the service is stopping (simulated test). *Remaining:* a PATCH or POST already sent can complete after the operator deletes the variable. Only a canary can settle this (owner gate: a private repository the owner chooses, and approval to run it live): put the canary on the pool in live mode; time `cipool repo --disable` and then `gh variable delete CI_RUNNER`; stop the controller; run `gh variable list` at once, after 185 s, and after one router interval; repeat with a write forced in flight, and record whether the variable came back and when. Keep or tighten the repeat check in rollback-and-drain.md based on the result.

5. **Billing model check (before trusting the router)**:
   - Simulated tests cover scans that resume across router cycles, GitHub's 1,000-run filtered listing limit, incomplete reads, catch-up across several router cycles, calibration after repository access changes, and jobs that finish this month in workflows created earlier. The scan looks back 65 days before the first of the month for reruns and long workflows. Simulated tests also cover a month ending between the billing read and routing, the pool going offline before a stale-scan write, and a repository recreated under the same name. Confirm the pagination and rerun behavior against GitHub and compare estimates with real billing before relying on them.
   - Check when the billing usage endpoint's totals are computed. GitHub documents no snapshot time. Calibration compares billing with ledger jobs finished before the request started. If billing includes jobs that finish during the request, the share is too low, which inflates estimates or disables the fallback. If billing lags, the ledger appears to see more than billing; calibrations more than 5% above billing are rejected rather than capped. Measure the actual gap on a real account and tune that tolerance.
   - cipool classifies `windows-11-vs2026-arm` and macOS images named by Xcode version (`xcode-*`) from GitHub's documentation. Confirm the labels in real job payloads. A label cipool does not recognise makes the account's estimate unavailable until it is classified.
   - Confirm whether GitHub can report a job that was cancelled after it started running with no `started_at`. The ledger records such a job as zero minutes and treats the attempt as complete, so its minutes would be missed.
   - Confirmed against real GitHub: App installation tokens and App user (billing sign-in) tokens each report 5,000 requests an hour. Still confirm that a reissued installation token reports the same remaining count.
   - Confirm whether jobs from a period when a repository was public appear in its job history after it becomes private. The ledger applies current visibility to the whole month, so free public-era minutes could be counted and move routing to the pool early.
   - A run that stays in the run listing while its jobs endpoint keeps returning 404 restarts the scan every cycle, so the account never gets a complete estimate. This fails safe (routing holds), but confirm how GitHub lists deleted or inaccessible runs and skip such a run only if its minutes cannot be billed.
   - **Reuse verified ledger history.** The collector saves a verified range of old run creation dates for each
     accessible private repository with a known GitHub ID. A range can grow by one UTC day at a time after
     that day ends more than 65 days ago and all listed runs and jobs in the range are verified complete.
     Recent and unfinished history are relisted. Reuse survives controller restart and resets at month rollover
     or when repository access or identity changes. Request budgeting, 1,000-run partitioning and pagination
     checks still apply.
   - **Simulated routing result.** The first estimate scan took 350 s and missed the 300 s write deadline. The
     next scan reused verified history and finished after 50 s. It could move the account back to hosted from
     a fresh estimate. Separate tests cover reruns in young history, unfinished old runs, scope invalidation and
     rollover. A fixture with 240 previously recorded attempts took six listing requests with no reuse, seven
     on a cold scan, and one after the cache warmed. A slow scan still cannot authorize a switch back to hosted
     from stale usage.
   - **Real timing remains open.** Measure refresh on a dry-run account with substantial history. Confirm how
     GitHub reports a rerun's original creation time and how it enforces the rerun interval. Slow scans raise
     a `ledger-sync-slow` alert and export label-free timing and deferral metrics. On a cold scan the closed
     and open ranges can cost one more listing per repository until the closed range is saved.
   - The router's per-cycle write deadline (`0.5 * router_interval_s`), shared account rotation, deferred-first routing, last-scan routing for `estimate` accounts, and the ~185 s in-flight write estimate are verified with simulated tests and code-level timeout math only (the estimate is not a guaranteed bound); measure real GitHub request latency against the 185 s estimate and verify a multi-account run against live GitHub before relying on them.
   - Open decision: an uncalibrated estimate for an account that joins midway through the month counts only runs that still exist. Decide whether such estimates may still authorize a switch to hosted runners, or whether only the pool may be chosen until the account is calibrated or tracked since the start of the month.
   - GitHub now states included Actions usage for personal plans as a dollar amount (about $12 a month on Free, $18 on Pro) charged at per-runner rates, not as a minute count with fixed 2x/10x multipliers. The router models minutes (`allowance_minutes`, Windows 2x, macOS 10x). Confirmed against real GitHub accounts: items carry `quantity` in minutes plus `pricePerUnit`, `grossAmount`, `discountAmount` and `netAmount`, and included usage shows up as a discount. *Decision:* v0.0.1 keeps minute-based routing. Standard Linux x64 workloads match (2,000 minutes at $0.006 is the $12 Free allowance); Linux arm64 and slim, Windows (about 1.67x) and macOS (about 10.3x) are documented as approximate. Spend-based remaining allowance (sum of `grossAmount` against the plan's dollar allowance) stays a later option.
6. **Public release readiness.** The source includes contributor and security policies, issue and PR templates,
   and Apache-2.0 licensing. Project CI runs on GitHub-hosted runners and covers secret and PII scanning,
   CodeQL, dependency review and audits. The image workflows smoke-test on pull requests and publish with
   provenance and an SBOM when dispatched from `main`. The documentation deploy is manual as well.
   Verify the initial hosted workflows, published image digests and attestations, and the Pages deployment before
   relying on them. Operator-owned App setup through a public HTTPS callback and active-job drain and hosted
   fallback remain part of live acceptance.

### Worker container runtimes

- Docker Engine, Docker-backed Colima and Docker Desktop use the Docker CLI and the worker login's active context.
  An unconfigured worker without a Docker CLI can select native Podman. A stored engine choice does not change
  when its connection fails. An operator can select Docker or Podman after draining and disabling the worker.
- The dashboard and CLI report the detected runtime. Controller Compose deployment and the worker bootstrap
  scripts continue to use Docker. The [runtime guide](DOCKER.md#choose-a-worker-runtime) covers rootless Podman
  provisioning, its cgroup requirements and context changes.
- **Runtime checks (2026-12-03):** Linux Docker over SSH, Docker-backed Colima on macOS, and rootless Podman
  4.9.3 inside a disposable Linux VM each passed non-root stdin launches with CPU, memory and PID limits, on
  writable and read-only roots. Label-scoped listing and cleanup passed. Podman needed a delegated cgroup v2
  session and its own tmpfs ownership option. These checks used synthetic input and network-disabled containers.
  Docker Desktop detection is covered by unit tests. Real GitHub runner jobs still need a canary.

### Worker health and recovery (next, after the health check)
- **Heartbeat.** Each dispatch cycle already probes every enabled worker over SSH and Docker and reads its load and
  available memory. Keep those observations as a bounded history per worker (for example the last 24 hours), so the
  dashboard can show when a worker last answered, its recent load and memory, and whether its probes are failing.
  The machines table already stores `last_seen`, the probe and capacity timestamps, `cpu_load`, `ram_available_mib`,
  `fail_count` and `backoff_until`. The history is new.
- **Stuck-runner classification.** A runner is *stuck* when its container has run past a limit with no job
  completion, or when its worker has missed heartbeats past a threshold. Report it as its own state with the reason,
  not as a generic failure.
- **Unblock actions.** For a stuck runner: remove its container and deregister its just-in-time runner. For a silent
  worker: drain it (no new placements) and raise an alert. Never restart a Docker daemon or reboot a host from cipool;
  those stay manual runbook steps.
- **Settings and precedence.** A per-worker override (set in the worker's settings) beats a global value in the
  settings store (the dashboard Settings screen, item 10), which beats `[health]` in `config.toml`, which beats the
  built-in defaults. The settings are the heartbeat interval, the stale-heartbeat threshold, the stuck-runner limit
  and `auto_unblock` (`off`, `report` or `reap`). The default is `off` so nothing changes without the owner's choice.
  Changing a setting takes effect on the next cycle without a restart. Settings are validated with ranges, like the
  allow-list fields in `cipool/server.py`.
- **Verification status.** Backend built: heartbeat history, classification, `auto_unblock`, the settings store and
  `cipool health`, `cipool unblock` and `cipool settings`, with the new fields added to `/api/state`. Verified with
  simulated tests (fake clock, fake workers, fake GitHub). Workers and Activity display heartbeat and runner health, and Settings shows active thresholds and their sources. Health changes and unblock use the controller CLI. A deliberately stuck real runner still needs an approved test worker.

### Connections and integrations (next, in this order)
- **Tailscale autodetect**: find the CLI and daemon socket on Linux, macOS and Windows (standard paths, app bundles, `TS_SOCKET`), the way T3 Code detects Tailscale by default, and report "not installed", "installed but logged out" and "connected" in setup instead of silently discovering nothing.
  *Status:* status and discovery share CLI and socket lookup, including Homebrew, the macOS app, Windows Program Files, and `TS_SOCKET` after the CIPool-specific override. Simulated lookup tests passed. A real Windows daemon check and a real logged-out daemon check remain open.
- **One-line tailnet join for containers and pods**: a script or one-liner that adds the Tailscale sidecar to an existing Compose project or Kubernetes workload, so any controller or worker container can join the tailnet without hand-editing manifests.
- **GitHub App creation and account linking from the browser**, driven end to end with real accounts, recording what the dashboard flow still needs from the owner (2FA, passkeys).
- **Worker session churn**: each controller SSH login starts and stops the worker's per-user systemd manager (about 20% CPU on a small host). Keep it alive (`loginctl enable-linger cipool`) or avoid the PAM session, and add the fix to the bootstrap.
  *Status:* the Linux bootstrap now runs `loginctl enable-linger` as root, skips it where `loginctl` is absent, and is safe to re-run. Script text checked only; the CPU drop still needs measuring on a real worker.
- **Prune stale discovered nodes**: tailnet nodes that were never enabled and have not been seen for a while (for example a removed test node) stay in the machine list as offline rows. Drop them after a grace period.
  *Status:* done. Discovery removes a node Tailscale no longer lists after `stale_node_days` (default 7, 0 turns it off). Nodes that were ever enabled, or have a login, slots, an allow-list or runners, are kept, and nothing is pruned when Tailscale cannot be read. Simulated tests only.
- **App permissions**: `Administration: read and write` is required, not optional: GitHub needs it to create repository-level just-in-time runners, and the collaborator-access feature also uses it. Explain this in the setup flow so owners know why it is requested.
  *Status:* `cipool app create` and `cipool app install` print why it is needed and what happens without it; [Onboarding](ONBOARDING.md) step 5 explains it. The dashboard now has accessible **View App permissions** and **View billing permission** disclosures on App creation/installation and personal-account billing authorization. They list exact names and levels, explain use and approval scope, and distinguish the `Plan: read` user flow from App installation permissions. Verified on 2026-12-03 with 243 web tests, five focused Chromium setup journeys, TypeScript, production build, Impeccable detector and repository hygiene. This does not replace real GitHub owner-approval verification.
- **Bring existing self-hosted runners under cipool**: hosts that already run hand-installed Actions runner services and JIT job slots can be inventoried, have their repositories moved to cipool routing one at a time with hosted fallback, and have the old services retired after each move.

### Before live mode on shared hosts
- **Rootless Docker worker mode** (required for shared hosts): today the bootstrap adds `cipool` to the `docker` group, which is root-equivalent on that host. Add a rootless-Docker option so CI containers on hosts that run other services cannot reach those services' containers. Required before a live canary on such hosts.
  *Status:* built as an opt-in (`CIPOOL_ROOTLESS=1`) in the Linux bootstrap. It checks `uidmap`, the rootless extras, a user-mode network driver, systemd, cgroup v2, user namespaces (and Ubuntu's AppArmor restriction), subordinate ID ranges and a drained system daemon before changing anything; it never adds `cipool` to the `docker` group, delegates cgroup controllers to the worker's user manager, installs rootless Docker as a user service and points the worker's Docker CLI context at its socket, so the controller needs no change. The default path is unchanged. Simulated tests only (fake commands and files). Still to verify on a real shared host: the install, `--memory`/`--cpus`/`--pids-limit` under delegation, image pulls and job network throughput through `slirp4netns`/`pasta`, and converting an existing worker. The controller now reports each worker's Docker mode (`rootless`, `rootful` or `unknown`) in `cipool machines`, the state snapshot and the setup checklist item "Container workers on shared hosts run rootless", which is advisory and does not block live mode. Still open: not verified against a real rootless daemon, and the operator still decides which hosts are shared.
- **Kubernetes Tailscale sidecar**: add the same sidecar pattern to `deploy/kubernetes/` (state in a Secret or PVC, socket shared through an `emptyDir`), then replace the existing cluster deployment.
  *Status (2026-12-01): built, rendered only.* The opt-in Kustomize component `deploy/kubernetes/components/tailscale` (example overlay `deploy/kubernetes-tailscale`) adds a native sidecar (Kubernetes 1.29+) with the Compose image and digest, in kernel mode with `NET_ADMIN`, `NET_RAW` and a `hostPath` `/dev/net/tun`. It stores state in a Secret through `TS_KUBE_SECRET`, with a Role limited to `get`, `update` and `patch` on that Secret. The API token is mounted only into the sidecar, and the auth key comes from an optional Secret used once. The socket is shared through an `emptyDir`, and Serve is off. The controller container's hardening is unchanged and the base manifests render as before. Documented in [KUBERNETES.md](KUBERNETES.md#tailscale-sidecar). *Checked:* `kubectl kustomize` renders both paths (also in CI), and `tests/test_deploy_files.py` checks the rendered objects. *Not yet done:* it has never been applied to a real cluster. Still unverified: the sidecar starting with only those capabilities, containerboot's state writes under that Role, SSH to a tailnet worker from the pod, and MagicDNS alongside cluster DNS. Serve's `dashboard` mode needs a sign-in proxy in the pod, which is not built. Replacing the existing cluster deployment is the owner-gated cutover below.
- **Controller home: a Kubernetes cluster, after acceptance testing**. On the current Docker host, Docker Compose restarts the controller after a crash or reboot (`restart: unless-stopped`, Docker enabled at boot). A hung service loop is now caught by the controller's watchdog, which exits so the restart policy applies (see [DOCKER.md](DOCKER.md#health-and-restart); simulated tests only). On the cluster, Flux keeps the manifests applied and Kubernetes restarts it on failed liveness probes. Serve it at a public controller hostname behind the same Google sign-in limited to the owner. Steps: the Kubernetes Tailscale sidecar, move state and App credentials from the Compose volumes, cut over, then turn the Compose controller off; that host stays a worker.
### Security review follow-ups (Greptile threat model, 2026-12-01)

- Worker pod admission caps termination grace at 30 seconds. The manifest tests cover the grace and active-deadline
  limits. Applying the updated policy and checking it against real admission remain open.
- *Done in the security follow-up PR (2026-12-01).* Each item's outcome is in the [threat model's follow-up status](security/THREAT_MODEL.md#follow-up-status). Verified with simulated tests unless noted.
  - Token files, and the GitHub App's own files, that other users can read are refused. A refused token file disables that owner's credential with no fallback to the App or `gh`.
  - Fork path: a regression matrix over trigger events and head repositories, plus eventless listings and refetches.
  - Per-worker allow-lists (accounts or `OWNER/REPO`) in the dashboard, API and CLI, enforced at placement, at reservation and after registration. The reaper stops idle runners whose repository is no longer allowed.
  - `extra_labels` validation: a safe character set and length, with cipool's own labels and GitHub-hosted runner names refused.
  - Settled by reading or fixed: the App JWT and key handling, the router write path, orphan-container adoption, `deploy/container-ssh.conf`, `cipool-maintain.*` (pinned image only, sandboxed unit) and the metrics listener (accepted, documented).
  - Remote dashboard access: an opt-in Compose profile with Tailscale Serve and Google `oauth2-proxy` limited to listed addresses. *Real-service check (dry run):* in a live deployment's network namespace, `oauth2-proxy` redirected unauthenticated requests, forged identity headers and a forged `POST /api/mode` to Google sign-in; none reached the dashboard. *Still to verify:* a complete Google sign-in through Tailscale Serve, which needs a Google OAuth client.
- Decisions on the model's questions:
  - Dashboard access: the dashboard stays in the always-on controller process. Remote access goes through the tailnet (Tailscale Serve) and then a Google sign-in proxy (`oauth2-proxy`) limited to the owner's accounts, using `CIPOOL_DASHBOARD_URL`; GitHub sign-in may be added. Built as the opt-in `remote` Compose profile; the SSH tunnel to loopback stays the default.
  - Isolation: worker allow-lists constrain repository placement. Each job gets a fresh container or pod and a one-repository JIT token, with no shared caches or host mounts. Docker runners use the configured worker network, which can be shared by concurrent jobs. An egress allow-list is optional and off by default, so runners have no egress limit unless the operator configures one. The operator must configure and verify it: a firewall for the network Docker runners use, or the opt-in `deploy/kubernetes-worker/components/egress` NetworkPolicy on Kubernetes. It does not isolate runner containers from one another on a shared network. Workers never hold GitHub logins; the controller provides what each job needs. Rootless Docker is required before live use, and the dashboard gets per-worker allow-lists (restrict a worker to chosen accounts or repositories) enforced at dispatch.
  - Runner image: see item 3. The image supply chain is inside the boundary; cipool verifies the default image's provenance and requires owner approval for any other image.
  - Token files: enforce permissions. Refuse group- or world-readable files in `CIPOOL_TOKEN_DIR`, as SSH does for keys. Technical decision: a Kubernetes secret mounted root-owned at 0440 with the pod's own `fsGroup` is accepted, because Kubernetes cannot mount a secret owner-only for a non-root pod; OpenSSH accepts the same shape for keys.
  - `extra_labels`: restrict to a safe character set and length (technical decision; they become JIT runner labels).
- Remaining hardening the model lists as valid: network egress limits and a read-only root filesystem for runner containers. Rootless Docker (built as an opt-in, real-host check pending) and the runner image are tracked above.
  - **Runner hardening (backend item 9): built (2026-12-01), opt-in, off by default.** `[runner] read_only_root` gives a read-only root with a tmpfs capped at `tmpfs_size` at `/tmp`, `_work`, `_diag`, `_home` (`HOME`) and `.cipool` (the JIT files, through symlinks the image now ships). Pods get `readOnlyRootFilesystem` with `emptyDir` volumes (`scratch_medium` memory or disk) at the same paths. `[runner] network` attaches Docker runners to an operator-created network. Docs give `iptables`/`nftables` rules allowing only DNS and HTTPS to public addresses. CIPool manages neither the network nor the rules. An opt-in egress NetworkPolicy component covers runner pods. `[runner]` now rejects unknown keys. See [Runner hardening](DOCKER.md#runner-hardening) and the [threat model](security/THREAT_MODEL.md#runner-hardening-opt-in).
    - *Verified:* unit tests (default argv unchanged, flags with each option, pod spec, validation); the runner image smoke test with and without the read-only flags; the real listener started with the exact read-only command from `Executor.start` (fake config, `network = "none"`, local arm64 Docker), which wrote and reloaded its config like a writable root; `kubectl kustomize` of the egress overlay.
    - *Still to verify on a real worker:* a real job under `read_only_root` (checkout, `actions/setup-*`, caches, a large repository against `tmpfs_size` and `memory`); tmpfs ownership under rootless Docker; the firewall examples (never applied anywhere), including rootless Docker, where `FORWARD` rules do not see container traffic; the NetworkPolicy on a cluster with an enforcing CNI; and whether a credential migration mid-job tries to write `.runner_migrated`.
    - *Next:* an optional HTTPS proxy setting so runners can be held to GitHub's domains, and a default image release with the symlinks before anyone turns on `read_only_root`.
- CodeRabbit follow-up on the Kubernetes backend and runner hardening (2026-12-01):
  - *Fixed:* Kubernetes `stop` waits up to 60 seconds for deletion and confirms absence with an unfiltered `get pod`, so a finished pod whose delete failed is no longer reported as removed, and a forced cleanup no longer frees the slot while the pod terminates. A worker's kubeconfig, context and namespace cannot change while it has active runners. Pods get `[runner]` `memory`/`cpus` (or the placement budget) as limits and requests when the worker sets no `limits`. `read_only_root` pods set `fsGroup`.
  - *Docs corrected:* the Docker firewall examples now drop input from the runner bridge (traffic to the worker's own addresses never crosses `FORWARD`, so the old examples left host services reachable). NetworkPolicy may not cover traffic to the pod's own node; that boundary needs host-level rules. The runner namespace's Secrets and ServiceAccounts are inside the launcher credential's effective trust boundary, because a pod it creates can mount them and the credential can attach to it.
  - *Decision:* the launcher credential can start a pod that runs as `cipool-pod-launcher` with a refreshed token (verified on a throwaway cluster), so rotation alone does not cut it off. The former request-timeout-plus-margin and repeated empty-list procedure was documented but its bound was never verified; the current runbook deletes the dedicated runner namespace and restores the worker under a new namespace name, because Kubernetes keys pod storage by namespace name and an in-flight create could land in a same-name namespace. Shared controller and Tailscale identity recovery remains separate. This updated procedure is documentation only and still needs isolated namespace and real-cluster verification. `in_cluster = true` requires a dedicated, non-default controller ServiceAccount, because deleting a ServiceAccount invalidates its tokens and Kubernetes immediately recreates `default`. The stock worker manifests bind only `cipool-pod-launcher`; the opt-in `deploy/kubernetes-worker/components/in-cluster` component binds `cipool-controller` in `cipool` (rendered with `kubectl kustomize`, not applied to a cluster). With the Tailscale component the controller shares `cipool-tailscale`, with access to the node's Tailscale state Secret (documented trade-off). Mitigated for the token part: the cluster-wide ValidatingAdmissionPolicy `cipool-runner-pod-policy` refuses token-mounting pods in labelled runner namespaces (checked on a throwaway k3s 1.37 test cluster, admission only); Secret mounts are also refused there. Still open: namespace deletion and renamed restore on a cluster, a full apply of the real overlay, the in-cluster component path, and a non-ServiceAccount identity for the controller.
  - Also fixed (simulated tests only): CI_RUNNER eligibility is rechecked after credential resolution, before the write.
  - *Verified on a throwaway local k3d cluster, not production:* the real runner image under `read_only_root` with both scratch mediums, admitted under `restricted` through the example RBAC; `fsGroup` ownership; the entrypoint writing `.cipool/.runner`; the listener failing only on the fake config; `stop` on Succeeded, Failed, missing, slow (40 s grace) and stuck (150 s grace) pods. *Not verified:* the firewall input rules on a real worker, the node-traffic behaviour of a real CNI, and a real job.
- **Late pod after credential recovery.** *Documentation updated:* deleting the dedicated runner namespace and restoring the worker under a new namespace name replaces the unsupported request-timeout wait and repeated empty-list checks as the recovery gate. This destructive procedure is explicitly limited to the dedicated `cipool-runners` namespace and requires prior verification that it contains no controller, Tailscale, or unrelated workloads; shared `cipool` namespace recovery remains a separate identity and state procedure. The former timing/list sequence is retained as historical context only and is no longer a recovery assurance. Reusing the name `cipool-runners` is not a recovery gate: Kubernetes keys pod storage by namespace name, so a create authorised before the deletion could still be written after a same-name namespace exists. *Still unverified:* namespace deletion and renamed restore on a throwaway namespace and a real cluster. A pod whose create was authorised before the binding was removed may still run until namespace deletion completes; admission prevents token and Secret mounts only where the policy is enforced. Docker and Podman reconciliation now report CIPool-labelled containers with unexpected names without adding them as runners. Expected runner names still use the existing orphan reconciliation. Kubernetes runner pods now set a bounded `activeDeadlineSeconds` from `runner.max_job_seconds` and the admission policy requires it. Local tests cover the manifest and validation. Next: exercise namespace deletion, renamed restore and admission on an isolated cluster, and decide whether to enable the egress overlay by default.
- **Tailscale state Secret after compromise (untested).** Plan, on an isolated test tailnet: enrol a test controller pod with a one-off auth key; copy cipool-tailscale-state; delete the node in the Tailscale admin console (a logout does not remove it) and re-enrol it with a new key; start a second pod from the copied Secret and confirm it cannot reach the control plane or appear as a node; record the result in docs/KUBERNETES.md and the threat model. Owner gate: a separate test tailnet, or approval for a tagged, ephemeral test node on the main tailnet.
- Runner image (built 2026-12-01, item 3): the image supply chain and the residual exposure of the JIT config (the listener's `/proc/<pid>/environ` and the decoded files in the container, both readable by the job's own UID) are recorded in the [threat model](security/THREAT_MODEL.md#runner-image-supply-chain-and-jit-exposure). Not yet verified on a real worker.

- **Local operating checks (2026-12-03):** sent SIGTERM to a real CLI process with simulated external I/O. A two-second in-flight task finished within its grace period. A 30-second task exceeded a one-second grace period and the CLI exited cleanly after about one second. On a disposable k3d cluster, the launcher role listed the runner namespace. The audit reported one unlabelled fixture without adopting or deleting either pod, deduplicated the alert, and resolved it after the fixture was removed. A disposable Compose project moved from the old namespace layout to the new one with the same volumes. The controller kept its SQLite marker and private config, stayed in dry run, and served loopback after an offline sidecar restart. Production migration and real tailnet reconnection remain open.

- **Full-codebase CodeRabbit follow-up (2026-12-03, local):** fixed the Compose namespace lifetime, binary hygiene checks across Git history, worker registration race, and four onboarding and security documentation findings. Also fixed the follow-up findings about Tailscale hostname configuration and staged path selection. Docker created the updated services. An isolated restart of the pinned Tailscale daemon preserved shared loopback without tailnet enrollment. CodeRabbit rechecked the four files changed by the last two fixes and reported zero findings. Production Compose migration and real tailnet reconnection remain unverified.

- **Dispatch admission follow-up (2026-12-03).** A repository or worker could change admission while the
  dispatcher waited on GitHub. Dispatch now checks current admission before requesting JIT configuration and
  again before launch. A refused request releases the reservation. A registration already accepted by GitHub
  is recorded for cleanup. Simulated regressions cover both cases and worker drain during credential resolution.
  Requests already sent can finish. Verify the real-worker behavior during the separately approved canary.

- **Dashboard end-to-end flake (2026-12-01):** the Repositories caps journey failed once in about six full local runs, right after a fresh build, and passed in every isolated rerun. CI retries once and reports such passes as flaky. Find the cause if it shows up in CI; the edit forms remount only when the saved values change, so this is not a lost-input bug.

### Documentation
- **README to A grade**: lead with what cipool does and a five-minute path (one controller, one worker, dry run), then link out; keep every command copy-pasteable and checked against the current version.
  *Done (2026-12-01):* the README opens with what CIPool does, who it is for and its current limits, then a five-minute dry run on the published image with `docker run --network host`, a feature list, how it works and a docs index. Reference material moved unchanged to [REFERENCE.md](REFERENCE.md). *Checked:* the CLI commands against `cipool --help`; the image commands (SSH key volume, `docker run`, `/healthz`, `cipool status`, `cipool worker bootstrap`, `cipool router`) on a locally built arm64 image in a local Docker VM; the Compose files with `docker compose config` and the seed step against a throwaway private directory. *Not verified:* the five-minute path end to end on a fresh Linux host with the published image (pulling it, creating a real App, adding a real worker), and the host-key pin commands against a real worker.
- **Documentation site**: publish `docs/` as a site once the repository is public. Recommended: Zensical (MIT, from the Material for MkDocs team, builds from a `mkdocs.yml`; Material for MkDocs 9.7 is in maintenance mode), deployed to GitHub Pages from CI. Keep `mkdocs.yml` within what Material 9.7 also reads, so falling back is one command. First spike: confirm Mermaid diagrams (ARCHITECTURE and the threat model use them), search and relative links render without edits. *Spike done (build only, not deployed):* `mkdocs.yml` and `docs/index.md` added; Zensical 0.1.4 builds the site in under a second and CI builds it on every PR. Mermaid blocks render (four in ARCHITECTURE, one in the threat model), search works from the generated `search.json`, and links between pages in `docs/` resolve. Material for MkDocs 9.7.7 builds the same file unchanged. Open before publishing: (1) links that leave `docs/` (to the README, AGENTS.md and source files such as `../cipool/engine.py#L36`) break on the site; Zensical 0.1.4 reports only the Markdown ones, MkDocs reports all of them. The source links now retain relative paths in Markdown and can be rewritten after a build with `CIPOOL_SOURCE_BASE_URL` and `python3 scripts/docs_source_links.py rewrite site --require-base`. The build-only CI job exercises a synthetic source base. The real public source URL remains open. (2) The Zensical build now uses `python3 scripts/docs_mermaid.py site` to verify Mermaid 12.4.1 against its pinned package checksum, copy its JS and license into the site, and point the theme loader at the same-origin asset. (3) The manual Pages workflow is available. Verify it after configuring GitHub Pages for the repository. Not chosen: Docusaurus or Starlight (a second Node toolchain for plain Markdown), Sphinx with MyST (strongest for API reference, which a CLI tool does not need).
- **User guides**: one page per journey (controller on Docker, controller on K3s, adding Linux and macOS workers, Tailscale setup including SSH rules and tagged keys, GitHub App and billing, going live, rollback), each with a "verified on" note.
  *Done (2026-12-01):* an index and nine task pages under [docs/guides](guides/index.md), one more than planned (Kubernetes namespace as a worker), each with who it is for, prerequisites, steps, checks, troubleshooting and a "Verified on" note taken from this roadmap and the deployment docs. The guides add no new verification. Still unverified: the K3s controller manifests and the Kubernetes Tailscale sidecar on a real cluster, the macOS worker and rootless Linux worker on real hosts, organizations, and the going-live and rollback guides, which describe a canary that has never run.
- **Posts and walkthroughs**: write-ups on running a shared CI pool across personal accounts, Tailscale-based worker onboarding, and lessons from the real deployments, published once the public-release gate passes.

The public repository uses read-only verification workflows and standard GitHub-hosted runners.
CodeQL has permission to upload findings. Registry and Pages write permissions are limited to manual
workflows from `main`. GitHub settings for private vulnerability reporting and push protection still
need verification on the public repository.

### Medium term
7. **Per-job routing policy**:
   - Today `CI_RUNNER` is repository-level, while GitHub assigns any matching job to an available runner. Evaluate and implement a clean design so lightweight checks can prefer the pool while heavy builds stay on hosted runners (comparing a `runs-on` label contract mapped to machine classes vs. splitting repositories), documenting failure modes before coding.
   - **Recommendations from job history**: recommend, per repository, workflow and job, which ones are small enough for the pool and which heavy ones should stay hosted, so trivial jobs stop spending the monthly hosted allowance while heavy jobs keep running on GitHub until it is used up. The owner applies it; CIPool never edits workflows or routing because of it.
     - *Built:* `cipool recommend [--owner X] [--days N]` and `GET /api/v1/recommendations`, with optional `[recommend]` settings (`max_pool_minutes` 15 as the p90 threshold, `min_runs` 3, `lookback_days` 0 = month to date). Until this change the ledger stored only runner kind and minutes, not the workflow; it now also stores the workflow name, job name and runner labels (length-capped, control characters removed). Runs recorded earlier are fetched once more so this month's rows get names without their minutes being counted twice; older rows are reported only as unattributed minutes.
     - *Verified:* simulated tests only. Not yet run against real job history; check the backfill's request cost and the p90 threshold on a real account.
     - *Built (2026-12-01):* the dashboard's **Recommendations** screen (its own sidebar entry), per account, month to date or the last 30 days, read-only, with what to change in the workflow. Verified with the simulated preview controller only.
     - *Next:* Arm and larger runners are always `keep_hosted` for now; revisit once workers report their architecture to the recommendation.
     - *Measured timing:* compare execution and queue p50/p90 by runner type with sample counts. The ledger
       backfills the current billing month under its existing request budget. Older rows keep their rounded
       usage and have timing only if it was collected. Verify a matched hosted and self-hosted workload before
       using runtime differences in automatic recommendations.
8. **Guided Tailscale onboarding**:
   - *Built locally:* Get started and **Workers → Add worker** can select a disabled peer from existing discovery inventory. The picker shows online status and last-seen age. Opening a peer takes keyboard focus to its Workers row, where the existing controls save settings, check the connection and enable separately. Chromium verified the Get started path with simulated inventory and no write requests. Real peer discovery and selection through the deployed dashboard remain open.
   - Guide operators through connecting a controller to a tailnet from setup. The Docker Compose sidecar covers single Docker hosts; the dashboard still assumes the tailnet is already connected. Preserve authenticated dashboard access and the controller's loopback bind.
   - Detect Tailscale SSH on a worker (the bootstrap can read `RunSSH` from `tailscale debug prefs`) and show the required tailnet SSH rule instead of a generic "SSH login failed".
   - Show the worker's host key fingerprint in the connection check and let the owner pin it from the dashboard, instead of editing `known_hosts` and reseeding.
   - Generate the controller SSH key from setup instead of asking the operator to run `ssh-keygen`.
9. **Real-scale dashboard & CLI polish**:
   - Exercise the rebuilt dashboard at real scale (5+ machines × 6 slots, 40+ repos, 5+ accounts, 60+ queued jobs); verify the 4 s refresh never interrupts inline edits; test mobile, keyboard navigation, and offline/error states; align `cipool status` summary wording with `cipool machines`; clean up `ResourceWarning`s from unclosed SQLite handles in tests.
   - Both CLI views now report worker runtime, busy and waiting counts. Chromium covers keyboard activation of account limit editing and the live confirmation's Cancel and Escape paths. A scale fixture with 40 repositories and 60 queued jobs verifies that two refreshes preserve a focused, unsaved repository priority. Real fleet scale and other forms remain open.

### Worker backends and elastic capacity (design first)
- **More than Docker over SSH.** Every worker used to be a Docker host reached over SSH. Backends now sit behind one
  interface, and more are added there:
  - **Backend interface:** *built (2026-12-01).* `WorkerBackend` in `cipool/machines.py` names what the dispatcher
    needs: `check_connection`, `ping`, `capacity`, `list`, `start(name, repo, jit)`, `stop(name)`. The Docker
    executors implement it unchanged; `executor_for` picks the backend from the machine kind and refuses an unknown
    kind. All existing tests pass unchanged.
  - **Kubernetes:** *unit-tested, tested in a throwaway local k3d cluster, and verified with real private ARM64 jobs on two K3s clusters.* `[kubernetes_workers.<name>]`
    declares a namespace as a worker; one pod per job started with `kubectl run --stdin`, the JIT config written to
    kubectl's stdin and never in the pod spec, argv or logs. Hardened pod spec, namespace-scoped RBAC example in
    `deploy/kubernetes-worker` (opt-in). See [KUBERNETES.md](KUBERNETES.md#kubernetes-namespace-as-a-worker) and the
    [threat model](security/THREAT_MODEL.md#kubernetes-pod-worker-backend). *Checked:* tests with a fake `kubectl`
    (manifest and security fields, label sanitising, no JIT in any argument or manifest, list/stop parsing,
    connection statuses, config validation, dispatch with placement on); the generated pod and the RBAC example
    decoded offline with `kubectl` (client-side, no cluster). *Still to verify on a real cluster (a K3s
    cluster, in a test namespace):* that `kubectl run --stdin` delivers the line and stays attached until the runner
    exits, the Role on the target version (older than 1.31 may need `get` on `pods/attach`), Pod Security
    `restricted` admitting the pod (seen on the throwaway cluster only), image pull within the 5-minute start timeout, reap deleting finished pods end to end (`stop` checked on the throwaway cluster), and
    in-cluster credentials. *Next:* a PID limit, a dashboard form for clusters. (Egress NetworkPolicy and read-only root: built as opt-ins, see
    runner hardening under the security follow-ups.)
  - **Direct VMs:** designed below, not built.
- **Scale horizontally and vertically, only when the owner allows it.** Start capacity on demand (more runners or hosts) and pick a bigger size for jobs whose labels ask for it, with per-backend caps, idle timeouts and a spend limit. Fixed, owner-controlled machines stay the default target.

#### GARM evaluation (checked 2026-12-01)
Sources, read 2026-12-01: the [GARM repository README](https://github.com/cloudbase/garm), its
[release notes](https://github.com/cloudbase/garm/releases) (v0.2.0, v0.2.1, v0.2.2),
[FAQ](https://github.com/cloudbase/garm/blob/main/doc/faq.md) and
[Docker quickstart](https://github.com/cloudbase/garm/blob/main/doc/quickstart-docker.md).

- **What it is.** GitHub Actions Runner Manager from Cloudbase: an Apache-2.0, self-hosted controller that creates,
  scales and destroys ephemeral runners for GitHub (and, since v0.2.0, Gitea). One Go binary with embedded SQLite and
  a web UI. Latest release v0.2.2, published 2026-11-26; v0.2.0 (2026-04-26) was the first stable v0.2 release.
- **Providers.** Standalone executables GARM calls to create and delete instances, writable in any language. Listed
  today: LXD, Incus, OpenStack, AWS EC2, Azure, GCP, Oracle OCI (Cloudbase), Kubernetes (maintained by
  Mercedes-Benz), Linode (experimental) and CloudStack (third parties).
- **How it gets jobs.** *Pools* are webhook-driven: GitHub sends `workflow_job` events to a GARM endpoint that GitHub
  must reach, and jobs are matched to pools by label. *Scale sets* (v0.2.0+) use GitHub's long-poll message queue, so
  no public webhook; GitHub schedules and GARM provisions, creating JIT runners. Runner instances must reach GARM's
  metadata and callback URLs to fetch their setup data and report status.
- **Routing CIPool to a GARM pool.** CIPool would treat GARM as a routing target, not a backend: for chosen
  repositories the router sets `CI_RUNNER` to labels a GARM pool or scale set serves, and GARM provisions from there.
  Gains: elastic cloud and LXD/Incus capacity with providers someone else maintains, today. Costs: a second
  controller with its own database, UI and GitHub credentials (it needs runner-admin rights on each repository or
  organisation, duplicating CIPool's App); a GARM HTTP endpoint that every runner instance must reach (and, for
  pools, a public webhook receiver, which is a CIPool non-goal); GitHub or GARM, not CIPool, deciding which job gets
  capacity, so CIPool's cross-account priority queue, slots and per-worker allow-lists do not apply to that
  capacity; and two systems to secure and upgrade (v0.2.2 needed an upgrade via v0.2.1, changed daemon flags and
  overwrote default templates).
- **Building providers in CIPool.** Keeps one queue, one credential set and one trust model, and fits the backend
  interface above; costs the provisioning code, per-provider credentials and spend controls.
- **Recommendation.** Keep owner-controlled capacity (Docker, Kubernetes, one VM backend) inside CIPool behind
  `WorkerBackend`. Do not make GARM a dependency. If the owner later wants elastic public-cloud capacity, run GARM
  beside CIPool with a scale set and let the router send selected repositories to its labels, accepting that that
  capacity is outside CIPool's priorities; revisit only then.
- **Could not confirm:** whether GARM scale sets work for repositories owned by personal accounts (the notes mention
  repository transfers but limit runner groups to organisations and enterprises); the exact provider executable
  contract, so whether CIPool could call GARM provider binaries directly without the GARM controller; and the
  maintenance pace of the third-party Kubernetes provider.

#### VM backend design (not built)
- **Choice: Incus (or LXD) on a single host, reached like a Docker worker.** One CLI (`incus`) run over the same SSH
  login and injectable `run`, local or remote, with no cloud credentials or spend. libvirt is the fallback (more
  plumbing: images, networks, no agent-based exec by default). A cloud API comes last, only with the
  scale-on-demand caps and spend limit above, or through GARM.
- **One VM per job, optional small warm pool.** `start` launches an ephemeral VM (`incus launch <image> <name> --vm
  --ephemeral`, CPU and memory limits from the worker or placement, a `user.cipool=1` config key), waits for the
  agent, then runs `incus exec <name> --user <uid> -- /usr/local/bin/cipool-runner` with the JIT config on stdin,
  so it never lands in cloud-init user-data or instance config, which anyone who can read the instance would see.
  Boot adds roughly 10-30 s per job (unmeasured). A warm pool keeps N booted VMs that have not received a JIT;
  the first job takes one and a replacement boots behind it. Warm VMs hold memory while idle, so N defaults to 0.
- **Fit to the interface.** `list` = instances with `user.cipool=1`; `stop` = `incus delete --force`; `capacity` =
  the existing host probe over SSH; `check_connection`/`ping` = `incus info` with the same status vocabulary; kind
  `incus`, declared in config like `[kubernetes_workers]`.
- **Isolation gain.** Each job gets its own kernel: a container escape no longer reaches the host, jobs can run
  Docker inside the VM, and nothing is shared between jobs. The controller's SSH login still controls the Incus
  daemon, which is root-equivalent on that host, like rootful Docker today.
- **Costs.** A VM image to build, pin (by fingerprint) and refresh alongside the runner image; slower starts; more
  memory per job; nested virtualisation needed when the host is itself a VM; and the agent dependency for `exec`.
- **Next:** measure boot time and per-VM overhead on one host before building.

### Later / optional
10. **Cross-backend read-only runner inventory**:
   - Display read-only status for separate Kubernetes ARC scale sets alongside the Docker pool without sharing queues or mutating ARC capacity.
11. **Scheduled host observations & automated worker bootstrap**:
   - Schedule periodic `cipool fleethub --apply` runs where configured, and optionally script worker setup (SSH user/key provisioning).
12. **FleetHub scoped host evidence (future)**:
   - Review the [cross-project design and fixture plan](FLEETHUB_OBSERVATION_REVIEW.md) after current CI pool work. Start with synthetic contract fixtures for one resource and one unverified memory estimate. CIPOOL remains independently operable and owns sampling, scheduling and execution.
   - Gate one opt-in staging cutover on a pinned release pair, durable CIPOOL retry and restart recovery, FleetHub's resource-wide writer fence, and a rollback drill with job routing in dry mode. Default rollback pauses reporting and leaves the legacy guard in place. If the pilot needs legacy service restored, agree on an authenticated fallback before cutover.

13. **Organization accounts (no personal sign-in)**:
   - A GitHub App installed on an organization can read the org's usage with its own installation token (organization "Administration: read" covers `/organizations/{org}/settings/billing/usage`), so an org admin approves once and no member has to sign in. Add org discovery, org repo listing, and org billing reads alongside personal accounts. Review the extra permission's scope before requesting it: Administration also covers settings writes, so request read only.
   - *Status (2026-12-01): built, unit-tested only, never run against a real organization.* Owners have an `account_type` (`user` or `organization`) from the installation list, migrated in place. Discovery lists an organization installation's repositories with the installation token and never auto-enables them. The router reads `GET /organizations/{org}/settings/billing/usage` with the installation token and parses it like the personal report. A 403 or 404 leaves an owner-facing `billing_note` and holds routing writes. Setup status never offers organizations the device sign-in. A new organization starts at `organization_allowance_minutes` (default 2000). The manifest requests Organization Administration read only ([scope review](GITHUB_APP.md#organization-administration-read-scope-review)). CLI, snapshot and classic UI show the type.
   - *Still to verify with a real organization:* that installation tokens are accepted by the organization billing endpoint; that its response matches the personal `usageItems` shape (`product`, `sku`, `unitType`, `quantity`, `repositoryName`, plus `organizationName`); whether `repositoryName` is the short name or `owner/name`; installation lookup under `/orgs/{org}/installation`; repo-level JIT runners under an organization's Actions runner policy; and the permission-acceptance flow on an existing installation.
   - *Dashboard status:* the new dashboard shows organization account type and billing notes. Organization billing and its broader Administration read permission remain unverified against a real organization. An organization reached only through a token file or `gh` login is not supported: repository listing and billing need the App installation.

## Explicitly out of scope (non-goals)
- Unauthenticated dashboard access or GitHub webhook receivers.
- Provisioning any capacity (cloud VMs, extra pods or hosts) without the owner explicitly enabling it, with caps and a
  spend limit. A Kubernetes pod backend is built (tested on a throwaway local cluster) and a VM backend is designed; see
  [Worker backends and elastic capacity](#worker-backends-and-elastic-capacity-design-first).
  (Ephemeral cloud VMs were a non-goal until that design work started.)
- Managing or resizing separate Kubernetes ARC scale sets; CIPool's own pod backend runs alongside them.
- Job preemption or timing-based routing heuristics.
- macOS/Windows runner containers. (Organization accounts were a non-goal; they are now built as item 13.)

### Current acceptance evidence (2026-12-03)

Three independent reviews used byte-identical source copies, including the staged candidate and unstaged
integration. The controller review exercised a disabled private repository through the loopback preview.
It recorded one simulated hosted job and matched its one ledger minute with a separate simulated billing read.
The preview returned no routing decisions and made no GitHub writes or runner launches. The real comparison
has since run once: one completed hosted job and matching billing for the same repository and UTC month (see the
real hosted billing parity item above). The one-job check covers usage parity only. Calibration still needs at least
30 exact minutes.

The isolated acceptance controller returned HTTP 200 for health, state, onboarding, integrations and
recommendations. It reported dry run, an App configured, one disabled repository and zero workers. Earlier
real GitHub reads verified repository access and personal billing authorization with HTTP 200. The approved
hosted workflow dispatch ran once on the disabled private acceptance repository (see the billing parity item above). The earlier Contents write
returned HTTP 403 and produced neither a commit nor a run.

Local checks passed 938 Python tests each on Python 3.11 and 3.14, 243 web tests, TypeScript, the static build, 35 simulated Chromium
journeys and repository hygiene. Compose configurations and Kubernetes overlays rendered offline. The source
controller served healthy loopback responses in dry run and exited cleanly on SIGTERM under Python 3.11 and 3.14.
The offline wheel and source distribution contained the dashboard and bootstrap scripts. The controller
Docker build now supplies the license to setuptools. An offline build using the Docker inputs confirmed that
the wheel includes the original license. Zensical built 23 pages. The site build can rewrite
the FleetHub source links to a supplied public source base. A synthetic URL passes the build-only check.
Mermaid 12.4.1 is pinned to its package checksum, integrity-checked and self-hosted by `scripts/docs_mermaid.py`.
Still open before publishing: running the Pages workflow with the repository’s actual URL.
The build reads `CIPOOL_DOCS_SITE_URL` when supplied. Build-only verification used a synthetic project
subpath and confirmed the generated 404 navigation points within it. The same check rewrote all 29 remaining
FleetHub source links after a duplicate was removed. The public source URL and Pages settings are still pending.

The next offline pass passed 945 Python tests on each of Python 3.11 and 3.14, including 145 focused
ledger, router and database cases. The upgraded package built and installed offline. The wheel and source
distribution contained the ledger changes, dashboard, bootstrap scripts and license. Repository and artifact
hygiene passed. The deployed acceptance controller still reports dry run with zero enabled repositories,
zero workers and no recommendation groups month to date.

Earlier native arm64 image smokes covered the controller with read-only root, no network and UID/GID 10001,
and the runner with synthetic stdin. The current offline pass could not rebuild the final images because
the local engine lacks required pinned base images. The native amd64 build, final image digests and
provenance, authenticated worker pulls, worker identity and access, and a real runner job with limits, drain
and cleanup remain open. The license holder is still pending. The private live canary and rollback drill
require separate approval after dry-run acceptance and runner-image verification.

### Current acceptance evidence (2026-12-04 IST / 2026-12-03 UTC)

**Operator-owned GitHub App follow-up (2026-12-04):** an earlier disposable loopback run recorded a real GitHub
callback, manifest exchange and protected credential save. This follow-up read the saved owner, slug and installation
URL on a disposable local controller, and confirmed the existing installation's selected private repository,
installation-token access, repository access and separate personal billing authorization. After refreshing, inventory
showed one accessible private repository, disabled; no before/after count was captured. The controller remained in
dry run with zero enabled repositories and zero workers. No repository enablement, routing write, deployment,
live-mode change or pooled job occurred. A fresh app creation through the public HTTPS reverse-proxy callback remains
unverified against real GitHub; configured-origin behavior has simulated coverage. This follow-up reproduced no first
failing step in the verified installation, repository-access or billing stages.

### Dashboard callback and container rebuilds (2026-12-04)

The dashboard's GitHub App manifest callback uses `CIPOOL_DASHBOARD_URL` when a public HTTPS origin is configured;
the terminal `cipool app create` flow retains its local callback server. A simulated regression case now covers a
reverse proxy that rewrites `Host` and `Origin` to loopback while the manifest must still point at the configured
public origin. Real proxy behavior still needs a post-deployment browser check. Compose's OAuth proxy no longer logs
request URIs that can contain one-use authorization codes.

The controller image now mounts BuildKit caches for npm and pip downloads while keeping those caches outside the
image. CI stores layer caches separately per architecture and branch. On the local arm64 builder, the first build
with base-image and dependency downloads took 35.9 s; the warm build, with all layers cached, took 9.5 s. The smoke
passed, and the resulting image was 71.8 MB. These are one-host build timings, not a cross-machine benchmark.
