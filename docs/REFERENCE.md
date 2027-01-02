# Reference

Commands, configuration, files, behavior details and limitations. For a first run, start with the README's
five-minute dry run or [Onboarding](ONBOARDING.md); for a task, pick a [guide](guides/index.md).

## Workstation CLI access

`cipool remote` runs the existing CLI on a controller over SSH or Kubernetes exec. It dispatches before local database setup,
so the workstation does not need the controller database or start a local service. Put `--` before the controller command.

```sh
cipool remote --ssh ci-host --systemd -- status
cipool remote --ssh custom-host -- status
cipool remote --kube-context production -- status
cipool remote --k3s k3s-host -- status
```

SSH uses batch authentication, a known host key, and the workstation's OpenSSH identity and proxy settings.
For the shipped service, `--systemd` uses `sudo -n -H -u cipool` and `/usr/local/bin/cipool` with
`CIPOOL_HOME=/var/lib/cipool`, `CIPOOL_APP_DIR=/var/lib/cipool/app` and `CIPOOL_TOKEN_DIR=/etc/cipool/tokens`.
Plain `--ssh` uses the login's CLI and environment. Check the inventory before changing a custom installation.
For a Docker Compose deployment, use the Compose helper
shown in [Onboarding](ONBOARDING.md#1-deploy-the-controller) so commands run against the container's database and credentials.
Kubernetes exec uses local credentials and the exact nonblank kubeconfig context supplied, including provider-generated ARNs. The K3s form uses SSH and runs
`sudo -n k3s kubectl exec` on the selected host. Both exec paths default to `deployment/cipool` in namespace `cipool`
and container `cipool`. Use `--pod` for a specific replica or `--namespace` and `--container` for custom names.
The workstation forwards stdin, output and exit status. Commands that open a browser run on the controller.
The controller must already have `cipool` installed, and requires the same operator permissions as a direct login.

## Requirements

Python 3.11+ (standard library plus `cryptography`, and `prometheus-client` and OpenTelemetry packages for service metrics and traces).
Building the dashboard also needs Node 24.22.1.
The host also needs the tools for the configured workers and authentication path, such as `openssl`, `docker`, `ssh`,
`tailscale`, or optionally `gh`.

## Run it as a host service

From a checkout, build the dashboard (see [Fleet dashboard and capacity](#fleet-dashboard-and-capacity)), then
install the package in a virtual environment and start it. Recent Debian and Ubuntu refuse `pip install` outside one, and
need the `python3-venv` package:

```sh
(cd web && npm ci && npm run build)
python3 -m venv ~/cipool-venv
. ~/cipool-venv/bin/activate
python3 -m pip install .
cipool serve                          # dashboard at http://127.0.0.1:8787
```

A fresh database starts in dry run. Set `CIPOOL_SSH_IDENTITY` to the controller's private key path before you
prepare workers: the bootstrap script embeds its public half. For remote access, run
`ssh -N -L 8787:127.0.0.1:8787 ci-host` on your workstation and open `http://127.0.0.1:8787`.

Run it as a service: `deploy/cipool.service` (systemd), plus `deploy/cipool-maintain.service` and its timer for
weekly upkeep.
The service keeps its own state in `/var/lib/cipool`. It does not take over the GitHub App, workers or settings of a
`cipool serve` you ran as yourself. Stop that one first, since both use port 8787, and set up the service in its own
dashboard.

The unit runs `/usr/local/bin/cipool` as a `cipool` user. The package creates neither, so prepare them first, from
the checkout. Its home is `/var/lib/cipool`, so its SSH key and pinned host keys stay with
its state:

```sh
(cd web && npm ci && npm run build)    # unless you have built the dashboard already
sudo useradd --system --home-dir /var/lib/cipool --create-home cipool
sudo python3 -m venv /opt/cipool
sudo /opt/cipool/bin/pip install .
sudo ln -s /opt/cipool/bin/cipool /usr/local/bin/cipool
sudo -u cipool mkdir -m 700 /var/lib/cipool/.ssh
sudo -u cipool ssh-keygen -q -t ed25519 -N '' -C cipool-controller -f /var/lib/cipool/.ssh/cipool_controller
```

Install the units, point both services at that key, and start the controller and the weekly timer:

```sh
sudo cp deploy/cipool.service deploy/cipool-maintain.service deploy/cipool-maintain.timer /etc/systemd/system/
for unit in cipool cipool-maintain; do
  sudo mkdir -p /etc/systemd/system/$unit.service.d
  printf '[Service]\nEnvironment=CIPOOL_SSH_IDENTITY=/var/lib/cipool/.ssh/cipool_controller\n' |
    sudo tee /etc/systemd/system/$unit.service.d/ssh-key.conf
done
sudo systemctl daemon-reload
sudo systemctl enable --now cipool cipool-maintain.timer
```

Wait until its log shows the dashboard address, so that the first start has finished creating the database. Then check it:

```sh
sudo journalctl -u cipool -n 5    # "cipool dry-run · dashboard http://127.0.0.1:8787"
sudo -u cipool env CIPOOL_HOME=/var/lib/cipool CIPOOL_APP_DIR=/var/lib/cipool/app \
  CIPOOL_TOKEN_DIR=/etc/cipool/tokens CIPOOL_SSH_IDENTITY=/var/lib/cipool/.ssh/cipool_controller cipool status    # starts with "mode: dry run"
```

Use the same settings for other `cipool` commands. Scan and pin worker host keys as the `cipool` user too:

```sh
sudo -u cipool -H sh -c 'ssh-keyscan -t ed25519 WORKER > ~/worker.scan && ssh-keygen -lf ~/worker.scan'
# only if that fingerprint matches the one the bootstrap script printed:
sudo -u cipool -H sh -c 'cat ~/worker.scan >> ~/.ssh/known_hosts'
```

To run it in Docker with a Tailscale sidecar, see [Docker Compose deployment](DOCKER.md). CIPool looks for
the CLI on `PATH`, in standard and Homebrew locations, and in the macOS app. The lookup also recognizes
Windows Program Files installations. Use `CIPOOL_TAILSCALE` for a custom CLI path. Status and discovery
both check `CIPOOL_TAILSCALE_SOCKET` first, then `TS_SOCKET`, then standard daemon socket paths.
`cipool status` reports Tailscale as not installed, logged out or connected.
Optional settings: `deploy/config.example.toml` (alerts via ntfy, runner image, reserve and timing options).
Set `ntfy_url` to the final HTTP or HTTPS topic URL. Use HTTPS for confidentiality.
If the endpoint redirects, update the configured URL directly. CIPool does not follow redirects.

## Published controller image

CI publishes a multi-arch controller image to `ghcr.io/OWNER/REPOSITORY`, with build provenance and an SBOM. For this
repository, `docker pull ghcr.io/easemyhosting-com/cipool-public:main` prints the current digest. The README's
five-minute dry run starts it on a Linux Docker host, in dry run, with the dashboard on the host's loopback:

```sh
IMAGE=ghcr.io/OWNER/REPOSITORY@sha256:DIGEST
docker run --rm --user 0 --entrypoint sh -v cipool-ssh:/ssh "$IMAGE" -c \
  'ssh-keygen -q -t ed25519 -N "" -C cipool-controller -f /ssh/id_ed25519 && touch /ssh/known_hosts && chown -R 10001:10001 /ssh && chmod 700 /ssh'
docker run -d --name cipool --network host --read-only --tmpfs /tmp \
  --tmpfs /home/cipool/.ssh:uid=10001,gid=10001,mode=0700 \
  -v cipool-data:/data -v cipool-ssh:/run/cipool/ssh "$IMAGE" serve
```

The first command creates the controller's SSH key in a volume owned by the controller's user (uid 10001). The
second mounts `/data` for the database and App credentials, and `/run/cipool/ssh` for the key and `known_hosts`
(the image sets `CIPOOL_SSH_IDENTITY` to the key there; an optional `config` file there holds persistent
OpenSSH aliases, ports and proxy settings). It also mounts a tmpfs at `/home/cipool/.ssh` for SSH connection
sockets, as the Compose file does, because the root filesystem is read-only.

`--network host` keeps the dashboard on loopback. It refuses other bind addresses, so `-p` publishing cannot reach
it. The CLI works through `docker exec cipool cipool status`. The controller GHCR package is public by owner choice,
so pulls do not need registry credentials. Pin the image by digest.
For a long-running deployment with Tailscale and remote access, use [Docker Compose](DOCKER.md#published-image) with
the same image.

## Command reference

Queue counts cover repositories in the polling scope. A disabled repository can remain in scope while a runner
is tracked. When polling no longer applies, the Queue page and `cipool queue` show unfinished records separately
under **Unmonitored jobs**. Check their current state on GitHub. The state API returns those rows in
`unmonitored_queue` separately from `queue`. Polling scope alone does not guarantee a recent successful poll.
Each job row carries `pr_number` and `head_branch` from its workflow run. GitHub links a run only to open
pull requests in the same repository, so fork PRs and branches without a PR show the branch instead.

Everything in the dashboard is also in the CLI:
`cipool status | queue | machines | repos | decisions | stats | recommend | watch`. Run `cipool COMMAND --help` for every flag.
`watch` clears the screen on interactive terminals with `TERM` set to a nonempty value other than `dumb`.
Redirected output keeps each snapshot without screen-clearing codes.

| Command | Purpose |
|---|---|
| `serve [--bind IP] [--port N] [--live]` | Run router, dispatcher and dashboard on an IPv4 loopback address. |
| `history [--machine NAME] [--limit N]` | Latest worker changes, newest first. Shows local time, worker, action, actor, source and changed fields. Default 50, range 1–500. |
| `discover` | Refresh accounts, repos, tailnet machines |
| `machine NAME --enable --slots N --class always_on\|opportunistic --ssh-user U --labels a,b --allow OWNER,OWNER/REPO --reserve-cpus CPUS\|N% --reserve-memory MIB\|N%` | Pool machines; `--allow` limits a worker to those accounts or repositories (`''` allows all). `--reserve-cpus` and `--reserve-memory` set what this worker keeps free for its host when placement is on: a fixed amount (`0.5`, `2048`) or a percentage of the machine (`25%`, at most 90%); `''` uses `[placement]` |
| `repo OWNER/REPO --enable --priority 0-9 --max-slots N --verify-workflow\|--revoke-workflow` | Repos in the pool (9 is served first) |
| `owner NAME --allowance N --reserve N --hysteresis N` | Billing per account (dashboard API also accepts `usage_mode`: `auto` or `estimate`) |
| `router [--apply] [--owner X] [--repo Y]` | Preview routing, or reconcile a full repo name with `--apply` while in live mode |
| `readiness --repo OWNER/REPO --worker NAME` | Report evidence for one worker (rootless Linux Docker or Kubernetes namespace) and repository |
| `readiness --configured` | Evaluate the configured live profile with the same required checks as a live request |
| `queue` | Show monitored jobs with priority, PR number or branch, runner and job link, then last known states for unmonitored jobs |
| `prioritize JOB_ID [--undo]` | Move a queued pool request up the provisioning order for up to an hour |
| `prioritize --profile X \| --repo O/R [--branch B] [--undo]` | Put every job of an account, repository or PR branch first until undone |
| `place JOB_ID \| --profile X \| --repo O/R [--branch B]` with `--prefer W`, `--only W` or `--any` | Prefer or require one worker for those jobs, or undo that choice |
| `mode live\|dry` | Global safety switch |
| `app create\|install\|status` | GitHub App (see [GitHub App setup](GITHUB_APP.md)) |
| `auth login OWNER\|status\|check` | Billing sign-in for personal accounts, token checks (status codes only) |
| `access list\|plan\|apply [--grant OWNER/REPO=ROLE ...]` | Preview and confirm optional collaborator invitations |
| `workflow lint\|patch FILE [--exact] [--write]` | Add the `CI_RUNNER` contract to workflows. `--exact` also gives each job its own label ([exact job targeting](#exact-job-targeting)) |
| `maintain [--apply]` | Disk report; pull runner image and prune |
| `stats [--days N]` | Queue and run times, hosted vs pool, for jobs a runner ran (cancelled, skipped and never-assigned jobs are left out) |
| `compare [--owner X] [--days N] [--all]` | Per job: hosted runs and median run time, pool runs and median run time, how much slower the pool is, and the hosted minutes and USD the pool saved (default: this month to date) |
| `recommend [--owner X] [--days N]` | Advice only: which jobs are small enough for the pool, which should stay hosted, and the hosted minutes and USD moving them would save (default: this month to date) |
| `health` | Read-only worker health: last heartbeat age, load, RAM, failed probes in the last hour, stuck runners and why |
| `retire-runner RUNNER --worker WORKER --confirm PHRASE` | Retire one local reservation after [permanent Docker daemon loss](guides/rollback-and-drain.md#recover-after-permanent-docker-daemon-loss). Requires explicit dry mode, a drained worker and confirmation of destruction. Refuses while a launch client may still be running, and inside the launch window unless GitHub reported the runner's job completed. |
| `unblock RUNNER [--force]` | Remove a stuck runner's container and deregister it; refuses a runner not classified stuck unless `--force`, and refuses (keeping the slot) while the controller's launch client for that runner is still running. That refusal names the client's process group and refers to the identity checks in [DOCKER.md](DOCKER.md) before any signal; it prints no signal command, because the group number may have been reused by then. When the controller ends a hung client itself, it sends SIGTERM and then SIGKILL to the launch's process group, so a process that outlives SIGTERM is ended too, and the slot stays reserved for one more launch window. A client that exits on its own during the unblock is left alone, and its exit opens the window. While that window is open, reap passes keep the slot reserved. They leave a runner that has not come online or taken a job untouched, but can still deregister and stop one that was already seen online. After the window ends, reap retries cleanup on each pass and releases the slot only once it confirms the runner is gone from the worker runtime and from GitHub. While either is unreachable, the slot stays reserved. A job GitHub reported completed on that runner ends the launch window, so the unblock does not wait for it and no new window holds the slot. The check for a running launch client is unchanged. A withdrawn small runner's cleanup pass no longer renews the launch window while its client runs; an intentional exit opens a window from the exit only when the withdrawn runner was never seen online. |
| `settings get\|set\|unset KEY [VALUE] [--machine NAME]` | Health settings (below); `--machine` reads or writes that worker's override |

`cipool outbound invite NAME --repo OWNER/REPO`, `pending`, `approve REQUEST`, `decline REQUEST` and `revoke NAME` connect and disconnect an
[outbound worker](OUTBOUND_WORKERS.md).

`cipool worker bootstrap --os linux|macos [--from CIDRS]` prints the worker bootstrap script (the controller key path comes from
`CIPOOL_SSH_IDENTITY`). `cipool fleethub [--apply]` previews or publishes FleetHub observations.

Use `cipool machine NAME --container-engine docker|podman` to select the CLI on a disabled container worker after
its active runners have left. See [worker runtime selection](DOCKER.md#choose-a-worker-runtime).

Use `cipool machine NAME --remove` to forget a worker with its settings and heartbeats. The worker must be disabled with
no active runners, and no longer named in `[ssh_hosts]`, `[kubernetes_workers]` or `[readiness]`; restart the controller
after editing those sections. Finished runners stay in the history. A Tailscale device returns as a new, disabled worker
while the tailnet still lists it. Nothing is changed on the worker itself. **Remove** on the
Workers page does the same for a disabled worker.

### Collaborator invitations

Set `main_account` in CIPool configuration. `cipool access list` shows eligible repository names.
Use `--grant OWNER/REPO=ROLE` once per repository, up to five in a batch. For example:

```sh
cipool access plan --grant example-org/project=read
cipool access apply --grant example-org/project=read
```

`apply` displays the checked preview and waits for you to type `INVITE`. If stdin ends or cannot be read,
the CLI reports that it could not read confirmation and sends nothing. `apply` sends to the `main_account` loaded when
the command started; to change the recipient, cancel and run the command again.
The CLI reports an outcome per repository: `invited` (the recipient accepts it in GitHub), `granted` (GitHub gave an
organization member or Enterprise Managed User in the same enterprise access directly, and CIPool verified the approved role), `failed`,
`unconfirmed` or `skipped`. It exits with an error unless every outcome is `invited` or `granted`.
Accept individual invitations in GitHub. See [Onboarding](ONBOARDING.md#optional-collaborator-invitations) for
eligible repositories and roles.

The dashboard reads candidates with `GET /api/v1/collaborator-invitations`. The response includes `max_grants`, the
maximum number of repositories per batch. The GET returns HTTP 503 when the repository inventory is unavailable.
A POST to the same endpoint with `grants` (each with `repo`, `github_id`, and `role`) returns the exact preview and
a five-minute token.
POST `{action, preview}`, where `action` is `apply` or `cancel`, to consume the token. Apply returns a result
for each selected repository with the same outcomes as the CLI, and a scope conflict before any invitation is sent
returns HTTP 409. A stopping controller answers HTTP 503 and starts no preview or apply. If the first scope check
times out before any invitation is sent, the endpoint returns HTTP 409 and sends nothing. If a later check times out
after earlier invitations were confirmed, the endpoint returns HTTP 200 with those results and marks unsent grants
as `skipped`. Each send requires at least 40 seconds in the apply budget. The reserve covers 5 seconds for
transmission, 30 for the response, and 5 to verify a direct grant. The apply budget ranges from 75 seconds to
115 seconds for a batch of five. Direct-grant confirmation reads are included in the batch limit. A transmitted
request that times out without confirmation is `unconfirmed`. An
incomplete HTTP 201 response also marks the repository `unconfirmed` and stops the batch. API clients must inspect
per-repository results before retrying. All POSTs use the standard dashboard origin and `X-CiPool` checks.

## Readiness report

Run this from the controller, using its database, App credentials and SSH configuration.

```sh
cipool readiness --repo OWNER/REPO --worker WORKER --probe-worker --probe-github
```

With all probe flags omitted, the command reads controller state, checks the local App files and `gh`
credential store, and queries the local Tailscale daemon if applicable. It opens SQLite read-only.
A discovery record is stale after three discovery intervals. Recent discovery is historical evidence.
Use `--probe-github` to verify the current App installation, granted repository and applicable organization
permissions, and access to the selected private, unarchived repository. It requests a temporary metadata-only
token for that repository. Check personal billing consent separately. A local `gh` credential is optional and
its presence does not verify GitHub access. App-backed repository calls fail closed when the App is unavailable.

`--probe-worker` opens a fresh strict SSH connection for SSH workers, using the controller's aliases and ports.
Verify the host fingerprint out of band before pinning it. The `worker_runtime_config` row describes which CLI
the worker uses. The required `worker_rootless` row passes only after a fresh probe confirms a Linux host and
a Linux Docker daemon on a local Unix socket that reports `name=rootless` in its security options. Rootful
operation fails the check. Missing or unreadable evidence leaves it unknown. Cached heartbeat mode and
the bootstrap setting cannot pass the check. With rootless mode verified, the report checks available space on
the Docker data filesystem and inspects the cached digest and runner-version label. These checks and the
egress probe use the socket that passed the rootless check, so a Docker context change during the report
cannot mix evidence from two daemons.

A live approval records the verified socket and Docker daemon ID for each Docker worker. Launch, cleanup and
`maintain` select that socket and check the Linux daemon ID and rootless status. Maintenance keeps this binding
in dry mode while CIPool still tracks a runner on that worker. After drain in dry mode, maintenance uses the
worker login's selected runtime so a replacement daemon can be prepared. A changed CLI context cannot redirect
a launch. A restart that selects another daemon stays dry. Older Docker approvals lack identity evidence and
need fresh owner confirmation. Before replacing a daemon, drain its runners and select dry mode. Then repeat
readiness and obtain approval for the replacement. Kubernetes-only approvals retain their existing format.

Use `--min-free-gib N` to set the disk threshold for this report. The default is 5 GiB.
Tailscale-discovered workers require a version reported by the connected controller daemon.
Check runner and Tailscale versions against their applicable support and advisory information.

### Worker egress probe

With approved fixtures, `--probe-egress` checks disk space and attempts a pull of the pinned digest on
the verified rootless Docker daemon. The pull may populate the worker's image cache. The egress check launches
one throwaway container with that digest, the configured Docker network and the non-root runner user. It uses the image's
bundled Node.js 24. The probe verifies TLS to `api.github.com:443` over IPv4 and attempts a TCP connection to
each supplied fixture. The prohibited checks send no application data. The container removes itself on exit.

Supply approved, listening targets for the tailnet, LAN, metadata, a sibling container on the runner's network,
and a worker-host service. Confirm from an allowed source that the chosen IP and port listen before testing
from the runner network. A timeout against a stopped or wrong service cannot verify a firewall rule. For
metadata, use the applicable service address or a controlled listener exercising the same network restriction.
Choose ports that exercise the intended rule, including a normally permitted port when the rule is address-based.
The following command uses documentation addresses. Substitute your approved fixture addresses and ports.

```sh
cipool readiness --repo OWNER/REPO --worker WORKER --probe-egress \
  --egress-target tailnet=192.0.2.10:443 --egress-target lan=192.0.2.11:443 \
  --egress-target metadata=192.0.2.12:80 --egress-target sibling=192.0.2.13:443 \
  --egress-target host=192.0.2.14:443
```

Use one `--egress-target 'KIND=[ADDRESS]:PORT'` per category for IPv6, for example
`--egress-target 'lan=[2001:db8::11]:443'`. Supply the IPv6 fixtures when the probe container has a
non-loopback IPv6 interface. Supplying an IPv6 target also makes that family required. Missing required
fixtures and connection refusals are inconclusive. A timeout or a network or policy denial counts as blocked.
Any successful prohibited TCP connection or failed public TLS check fails egress readiness. The command
reports the status by category and IP version without printing fixture addresses. Results cover these TCP
attempts and this public TLS endpoint. Check other ports, protocols and services required by your canary.

The report includes each check's scope, source and observation time when available. Required failed, stale or
unknown evidence makes it exit 1. Complete passing evidence exits 0. Use `--json` for automation. For Docker
workers, a successful bounded pull from the registry is required even if the digest is already cached.
An incomplete pull leaves `image_pull` unknown. The Docker egress container uses the cached image. For
Kubernetes workers the probe pod uses `imagePullPolicy: Always` to check the pinned digest. Both probes run
without registering a runner. The command makes no routing,
mode, permission or admission changes. See the [canary checklist](ROADMAP.md#phase-1-one-owner-approved-live-canary)
for real worker verification and approval.

### Live mode and startup

Configure the approved private repositories and workers in the controller's config: `repository = "OWNER/REPO"`
for one, or `repositories = ["OWNER/A", "OWNER/B"]` (up to 16) for several, and `worker = "NAME"` for one worker,
or `workers = ["A", "B"]` (up to 8) for several. Each worker gets the readiness profile for its kind: rootless Linux
Docker for SSH and local workers, `kubernetes-namespace` for `[kubernetes_workers]`. Copy the appropriate approved
listening fixtures into the private configuration. These addresses are examples.

```toml
[readiness]
repository = "OWNER/CANARY"
worker = "WORKER"
egress_targets = [
  "tailnet=192.0.2.10:443",
  "lan=192.0.2.11:443",
  "metadata=192.0.2.12:80",
  "sibling=192.0.2.13:443",
  "host=192.0.2.14:443",
]
```

`cipool readiness --configured` uses fresh App, worker and egress probes with the default 5 GiB disk threshold.
It also checks that the repository and its owner are enabled, the private repository is accessible and its
workflow is marked trusted, the worker is enabled with slots and permits the repository, and other
repositories and workers are disabled. Set `auto_enable_private = false`. The report changes no settings,
admission or routing. Keep the controller in dry run until every required check passes and the owner approves live use.

For Docker workers, read the checks together in the same report. A single-worker probe can produce two `disk` rows.
Check both, since the pull can consume space on the Docker data filesystem. The configured report combines repeated checks for the same scope and keeps the worst status.

| Evidence | What to check before retrying |
| --- | --- |
| `image_pull` unknown, even with `image_cached` and `egress` passing | Check the rootless daemon, initial free space and digest pin first. If the 60-second pull timed out or failed, verify registry access as the worker login, including [private GHCR access](DOCKER.md#pulling-from-ghcr). |
| `image_pull` passes but `image_cached` fails or is unknown | Verify that the exact digest is still present and readable on the same socket. |
| `image_cached` passes but `image_version` is unknown | Check the verified image build for a valid `io.cipool.runner-version` label. A readable label alone cannot establish runner support. |

Repeat the full probe after correcting the cause. Keep the observation time and check outcomes private.
A cached image or an earlier successful pull cannot supply missing evidence for this run.

The `kubernetes-namespace` profile uses the credential runners are launched with: the worker's kubeconfig, or the
controller's ServiceAccount with `in_cluster = true`. All six checks are required: `worker_connection` (pod create
and attach), `k8s_access` (a SelfSubjectRulesReview grants nothing beyond pods and pods/attach in the namespace, and
nothing cluster-wide or in `default` or `kube-system`), `k8s_admission` (server-side dry runs: Pod Security refuses
a privileged root pod, the CIPool runner pod policy refuses a pod that mounts a service account token, and the
unmodified runner pod spec, with its configured deadline, is accepted; a `priority_class` missing from the cluster fails, and a quota or other refusal is unknown), `k8s_egress_gate` (the
worker's `egress_gate` lists its own API server address from the kubeconfig plus at least one other prohibited
endpoint, and each accepts connections from the controller), `image_pull` and `egress`. A
NetworkPolicy can attach to a new pod seconds after it starts (k3s's embedded controller does, sometimes before the
container starts and sometimes after), so with `egress_gate` every runner pod gets an init container from the runner
image that waits up to 60 seconds until every gate endpoint is denied from inside the pod in the same round (so one
endpoint's own ACL cannot release it), then lets the runner start;
if it is still reachable, the pod fails before any job runs. A denial only shows the policy while the endpoint is up,
so the controller connects to it right before each launch and refuses the launch if it does not listen, and the
gate must include the API server itself (addresses are compared after normalisation, resolving a host name in the
kubeconfig): the launch's `kubectl run` stays attached to it through scheduling, the gate and
runner start, so a denial seen by the gate cannot come from a stopped endpoint. The probe
pod includes the gate, like a runner. A prohibited fixture passes when the pod is denied (refused or timed out) and
the controller saw that fixture listening both before and after the probe; policies reject rather than drop, so a refusal alone could be a stopped
fixture. Docker workers still treat a refusal as inconclusive. Link-local IPv6 addresses do not count as IPv6. On a multi-node
cluster the probe pod's evidence covers the node it ran on. The last two come from one short probe
pod built from the runner pod spec, labels and pinned digest (`imagePullPolicy: Always`). It runs the same egress
probe as Docker workers, adds the `cipool.readiness` label so the reaper ignores it, and `kubectl run --rm` deletes it on exit.
`activeDeadlineSeconds` 180 stops it if kubectl is interrupted; the periodic namespace audit and the next probe
delete any probe pod older than its deadline plus two minutes. A
running runner pod can hold the namespace's pod quota; then admission and the probe report unknown, so retry later.
With `workers`, every listed worker must pass and every other worker and repository must be disabled.
With `repositories`, each worker is probed once, with the first enabled listed repository, and the App, access and
permission checks run for every other enabled listed one; each worker must permit every enabled listed repository.
A listed repository may be disabled at any time (`cipool repo OWNER/REPO --disable`): it is reported as not
applicable and gets no runner, and the saved approval stays valid for the rest. Disabling does not restore its
`CI_RUNNER`; [roll it back](guides/rollback-and-drain.md#roll-back-a-repository) as usual. The approval records
which listed repositories had their checks: re-enabling one of them keeps live mode, while enabling one that was
disabled when the approval was given (or while readiness ran) leaves live mode until readiness runs and the phrase is
confirmed again. At least one listed
repository must be enabled. Enabling a repository that is not listed voids the approval, as before.

#### Changing `[runner]` while live

A new runner image, or any other `[runner]` change, does not stop the pool. The approval covers exact settings, so after the restart the
controller keeps starting jobs with the settings you approved, raises `runner-update-waiting`, and shows the new ones under **Settings →
Controller mode**. Type the phrase shown there to approve them, or run `cipool mode runner` and then
`cipool mode runner --confirm-live 'USE RUNNER ...'`. CIPool runs the readiness checks with the new settings first. If one fails, or
no free worker could check them, nothing changes. A Docker worker that waits because its daemon is not approved does not count. Jobs already running finish on the old image and keep the time limit they started with. A Kubernetes worker that is busy during the checks gets
no new job until its own check has passed, usually within about five minutes; if it cannot use the new image, it stays out, also
after a restart, and `live-deferred-workers` stays open.

- Settings that are not valid wait like any other, and the approval refuses them and names the problem. `memory` and `cpus` are checked
  only for Kubernetes workers. With Docker workers alone, check them yourself: a value Docker refuses makes every launch fail.
- To drop the update, put the approved settings back in the configuration and restart the controller.
- While new settings wait, `cipool readiness --configured` checks the approved ones, which the pool uses, and says so.
- Switching to dry run and then live approves the configuration as it is then, new settings included.
- Any other change that the approval covers (`[readiness]`, `fleet_labels`, a worker's connection) still ends live mode at the restart. So does
  a `[runner]` change made in the same step as one of these.
- The controller must have started once in live mode, on this version or later, with the approved settings. An upgrade from an older
  version that changes `[runner]` in the same step needs a new approval, as before.

Verify billing access, the runner's supported version and stdin contract, and the rollback plan as part of
the separate [owner approval checklist](guides/going-live.md#before-you-start).

With owner approval and all required checks passing, use
`cipool mode live --confirm-live 'GO LIVE OWNER/CANARY WORKER'` or type the same phrase in Settings. The phrase
lists every repository, then every worker, in configured order: `GO LIVE OWNER/A OWNER/B WORKER-A WORKER-B`.
A single-repository `[readiness]` table keeps its earlier phrase. Older Docker approvals require fresh confirmation.
Both HTTP mode routes accept `{"live":true,"confirmation":"GO LIVE OWNER/CANARY WORKER"}` with the
`X-CiPool: 1` header. HTTP 409 includes the readiness report if live mode is refused.
Keep the scope and runner configuration identical in the CLI and running controller.

`cipool serve --live --confirm-live 'GO LIVE OWNER/CANARY WORKER'` requests fresh live approval at startup.
Ordinary startup rechecks the saved approval and its scope before the service loops start. With missing
approval, an unavailable probe or any failed required check on a worker that was in use, it starts dry, logs the report and opens a
`live-refused` alert that names the blocking checks, so the reason survives a container restart. When every
blocking check is `unknown` (could not be evaluated: for example, a runner pod still holds the namespace's pod quota,
so the probe pod cannot start, or GitHub is briefly unreachable), the service retries the saved approval every
`live_retry_s` seconds (default 300, 60 to 86400) with the same full readiness check, and returns to live mode once
it passes. A restart before then resumes the retry. It stops retrying, and the alert then says what to do, when a
check fails outright or the scope or runner configuration no longer matches the approval; any mode the operator
chooses also ends it. `cipool serve --live` asks for fresh approval and is not retried.

Three restart cases do not park the controller. A listed worker that is disabled is treated like a disabled listed
repository: it is reported `not_applicable`, is not probed and starts no runner, and the approval stays valid for the
other workers (at least one listed worker must be enabled). For an unchanged saved approval, a Kubernetes worker whose
own tracked runner still holds its pod quota, and whose only blocking checks are therefore `unknown`, is deferred:
live mode returns at once for the rest of the scope, a `live-deferred-workers` alert names the worker, and it gets no
new runner. While live, the service re-probes every `live_retry_s` seconds any enabled listed worker that is not yet
placeable, whether deferred at a restart or enabled after the approval. A worker joins placement only when its own
checks pass, and for a Docker worker only when it reports the approved daemon. For a worker
that was in use, a failed check is never deferred, nor is an unknown check on a Docker worker. An unknown check at controller level and a
fresh operator approval are never deferred either. The third case is a worker that was already waiting before the restart: it goes on
waiting, whatever its own checks, daemon or settings show, and never stops live mode from returning. That also holds when every worker
waits, for example after several restarts during one long job: live mode returns and routing goes on. New jobs use hosted runners while the
account has allowance left; after that `pool_without_worker` decides, and by default they wait for a worker. For up to one router cycle after
the restart, existing routing is kept, and a job already queued for the pool stays there when routing changes. A worker that you disable while
the restart checks run does not count either. Tailscale is required only for workers discovered through it. Dry run does not reap tracked runners; if runners remain, startup
also opens a `live-parked-runners` alert ([manual cleanup](guides/rollback-and-drain.md#switch-back-to-dry-run)),
and both alerts close when live mode returns. Restarting while a Kubernetes runner pod is busy
defers only that worker. Restart or upgrade with no Docker container running, so the Docker checks can run at once.
`cipool serve --dry`, `cipool mode dry` and `{"live":false}` each discard saved approval without readiness checks.
The CLI emergency dry command can run with the database alone if controller configuration cannot load.
See [rollback](guides/rollback-and-drain.md#roll-back-a-repository) for restoring existing GitHub variables.

## How it works

1. **Workflow contract**. The example in `templates/ci.yml` routes trusted `push`, `workflow_dispatch` and `schedule` events.
   Workflows written before scheduled runs were pooled list only the first two, so their scheduled jobs always use a
   hosted runner, even with no minutes left. After updating CIPool, preview the change with
   `cipool workflow patch FILE` (with `--exact` or `--own` if the file uses that contract), then repeat the command with
   `--write` to add `schedule`. Update first: an older controller starts no
   runner for those jobs and leaves them waiting.
   Other events and an unset variable use the hosted fallback. Review every workflow that can request pool labels before
   marking a repository verified. An available runner can match work independently of cipool's poller.
2. **Router** (every 10 min): remaining = allowance minus hosted minutes on private repos (with Windows 2x and macOS 10x).
   Above the reserve (plus hysteresis when already on the pool) the variable is `"ubuntu-latest"`; otherwise
   `["self-hosted","fleet"]`. It writes only when the value changes. Unreadable usage pauses variable writes and alerts after 3 failures.
   No pool machine online but minutes left: hosted. Nothing left and nothing online follows `pool_without_worker`
   (see [Routing settings](#routing-settings)): by default the pool anyway, with an alert. After a restart the router
   waits until this process has checked its workers (two loop intervals, at least 30 s, under half the watchdog
   limit). If they have not been checked by then, it holds existing routing for that one cycle, so a restart is not
   mistaken for a pool outage. With `[placement]` enabled, only workers
   whose headroom is sampled (Docker) need a fresh CPU and memory reading to count as online; Kubernetes workers count on
   their probe and slots.
   **Usage ledger:** each cycle also records finished jobs in accessible private repos (installation token, Actions read),
   rounds each job up to whole minutes, and prices it. The dashboard labels this private-repository job history separately
   from account usage. Exact account billing excludes known public repositories when GitHub attributes an item to one; billing
   items without repository attribution may still include public-repository usage. While exact usage is readable, the ledger is calibrated against it.
   If the exact reading later fails (expired or revoked token), routing continues on the calibrated estimate, as long as the
   ledger saw at least half of the real usage, and the usage alert says so. Accounts whose owners won't do the read-only
   sign-in can use `usage_mode = estimate`: routing uses the ledger plus a safety margin (25% by default) and never calls the
   billing endpoint. The ledger also reports minutes that ran on the pool and the hosted cost they avoided.
3. **Dispatcher** (every 15 s, and about 5 s after a runner exits): poll repositories and their runs (at most eight GitHub reads at a time) and probe workers (up to eight at a time), then for each queued job asking for `fleet`, ordered by the most specific [priority choice](#priority-and-worker-choices) (job, PR branch, repository, profile), then repo priority,
   then, within one priority, the repository with the fewest tracked runners at that point of the pass, oldest job first (so one
   repository's burst cannot hold every slot while another waits; `--max-slots` caps a repository outright), pick a compatible machine with a free
   slot and sufficient recent CPU/RAM headroom (always-on first), mint a just-in-time runner for that repo and start an ephemeral container there. Local machines use
   Docker directly. Remote workers use SSH over the tailnet or an explicitly configured address. cipool passes the JIT payload through stdin and discards bootstrap output.
   The slot is free again once GitHub records the job as finished, the launch client has ended and the runtime no longer lists the runner. Without a
   finished job, the slot stays reserved for the launch window (`spawn_grace_s` × 2), because the runtime may still create the runner.
4. **Safety**: private repos only (enforced), fork-PR jobs never dispatched, containers run non-root with `no-new-privileges`, no host mounts,
   no privileged mode, dashboard bound to loopback, writes check the request origin and header. Remote operators use authenticated SSH forwarding
   or the optional tailnet sign-in proxy. Workers can be limited to chosen accounts or repositories, and extra runner labels cannot claim
   cipool's own or GitHub-hosted labels.
5. **Alerts** (dashboard, plus ntfy if configured): stuck job, all machines down, machine down, always-on worker offline, runner start failed, usage unreadable, variable write failed.

## Credentials

Per owner, first match wins: `CIPOOL_TOKEN_<OWNER>` env var, `~/.config/cipool/tokens/<owner>` file, GitHub App
(installation token for repo work, device-flow user token for billing), then `gh auth token --user <owner>`.
`gh auth switch` is never used and no token is stored in the database or logs. A token file, or a GitHub App
file, that other users can read is refused (use `chmod 600`). A refused token file leaves that account without a
credential instead of falling back to another source; `cipool auth status` shows the reason.

## Files and names

| Item | Path or name |
|---|---|
| Database | `$CIPOOL_HOME/cipool.db` (default `~/.local/share/cipool/`) |
| Config | `~/.config/cipool/config.toml` (or `$CIPOOL_CONFIG`) |
| App credentials | `~/.config/cipool/app/` (0600) |
| Token files | `~/.config/cipool/tokens/` (0600) |
| systemd | `cipool.service`, `cipool-maintain.service`, `cipool-maintain.timer` |
| Runner containers | `cipool-<machine>-<id>`, label `cipool=1` |
| Outbound worker connections | `outbound_*` tables in the database; the controller's key is `outbound-workers.key` beside it ([guide](OUTBOUND_WORKERS.md)) |
| CPU and memory each runner used | `runner_measurements` table in the database, one row per runner that reported ([measured use](DOCKER.md#measured-use)) |
| Worker changes | `machine_changes` in SQLite, including old and new values. The dashboard state API includes the latest 50 across workers. |
| Heartbeat history | `machine_heartbeats` table in the database, one row per worker per dispatch cycle |
| Health settings | `settings` table (`cipool settings`), per-worker overrides in `machines.health_override` |
| Routing settings | `settings` table (`cipool settings`, dashboard Settings), `[routing]` in `config.toml` |

CIPool creates a missing default state directory with mode 0700 and new SQLite databases and operation locks with
mode 0600. SQLite uses the database permissions for new WAL and shared-memory files. For an existing install,
review permissions on the database, SQLite sidecars and its containing directory as part of maintenance. Preserve
access for the configured controller user when tightening permissions on existing storage.

## Which jobs belong on the pool

`cipool recommend` (and `GET /api/v1/recommendations?owner=X&days=N`) groups the usage ledger by repository,
workflow and job and labels each group:

- `pool`: every hosted run used a standard Linux runner (`ubuntu-*` or `ubuntu-slim`), there are at least
  `min_runs` runs, and the 90th-percentile duration is at most `max_pool_minutes`. The saving is that job's hosted
  Linux minutes in the window, weighted and priced like the ledger.
- `keep_hosted`: Windows, macOS, Arm, larger or other unrecognized runners, a p90 over the threshold,
  or a measured self-hosted run of at least 40 minutes for an otherwise eligible candidate.
- `already_pool`: every run used the pool. `insufficient_data`: too few runs.

The window defaults to this month to date, since the hosted allowance resets monthly. Settings, all optional:

```toml
[recommend]
max_pool_minutes = 15   # p90, in billed minutes
min_runs = 3
lookback_days = 0       # 0 = month to date
```

The dashboard's **Recommendations** screen and CLI show the longest measured run, the number between 32 and 40 minutes,
and the number at or above 40 minutes for each runner type. The 40-minute planning limit leaves workflow timeouts and
placement unchanged. Use the observations when reviewing compatible worker capacity or editing `runs-on`.
Where the recorded job and its CIPool runner can be linked, the same statistics show how it performed on each worker.
The worker rows cover only those linked samples.
Timing requires a runner assignment and trustworthy start and end timestamps. Each account shows the latest measured
completion in the selected window and the verified usage scan cutoff, which can be unknown even when timings exist.
The ledger stores workflow and job names. Jobs recorded
earlier are fetched once more on the next scan to fill in this month's names without counting their minutes twice;
anything older shows only as "unattributed minutes". Verified with simulated job history only.

## What pool jobs use

`cipool sizing [--owner X] [--days N]` (and `GET /api/v1/sizing?owner=X&days=N`, 1 to 365 days, default 30) shows
memory, CPU and time per finished pool job: median, 95th percentile and highest value, with the number of runs that
reported each figure. See [job sizing](SIZING.md#measured-use-per-job) for the sources and what "not measured" means.
With `[sizes] enabled`, it also shows the suggested and approved size; `cipool size REPO WORKFLOW JOB small|standard`
(and `POST /api/v1/job-size`) records the owner's choice, and `cipool machine NAME --accepts standard:1,small:1` sets
which sizes a worker takes at once ([sizes and worker rules](SIZING.md#sizes-and-worker-rules)).

## What the pool costs in time and saves in money

`cipool compare` (and `GET /api/v1/comparison?owner=X&days=N`) puts each job's hosted and pool runs side by side
from the usage ledger: runs, median and 90th-percentile run time, median queue time, and `slowdown` (pool median /
hosted median). A pool run is worth what the same job costs on a standard Linux hosted runner: its hosted median run
time, rounded up to whole minutes as GitHub bills, at the Linux rate. When the window has no hosted run of that job,
the pool run's own billed minutes stand in and the row's `saving_basis` says `pool time`; that overstates the saving
when the pool is slower. `extra_run_minutes` adds up how much longer the pool runs took than the hosted median. The
totals give pool runs, saved minutes and USD, and the extra run time. Other runner kinds (Windows, macOS, Arm) are
left out, because a pool job replaces a standard Linux job.

Overview uses the same month-to-date savings estimate. The fleet total rounds to cents after combining
saved minutes across accounts. Adding individually rounded account estimates can differ by a cent or more. Open **Recommendations → Hosted versus pool** for the
per-job comparison and the estimate basis. Both surfaces use jobs recorded in accessible private repositories.
If GitHub reports a job as finishing before it started, CIPool counts zero minutes with no timing. It retries
collection for a finished job reported without an end time.

## Worker change history

Run `cipool history --machine worker-a --limit 20` to investigate a change in slots or an unexpected drain.
Recording begins on upgrade. A successful worker write and its history commit together. Refused requests,
unchanged settings and heartbeat or online status updates leave no entry. Successful outbound session starts
and key revocations are recorded even when no machine fields change. The CLI shows a dash in that case.

The source distinguishes the local CLI (OS login), dashboard (forwarded email on the configured public host,
otherwise `local`), outbound session (worker name) and controller automation. These labels aid diagnosis.
A trusted local process can supply them. Protect the database, backups and dashboard state as private operator
data. History survives worker removal and has no automatic expiry. Kubernetes configuration paths appear as
short hashes. This history covers worker configuration and lifecycle changes only.

## Worker health

Each dispatch cycle records a heartbeat per enabled worker from the existing Docker probe and CPU/RAM reading
(no extra SSH calls). `cipool health` and the dashboard state (`/api/state`: `heartbeat`, `failed_probes_1h`,
`silent` and `stuck_runners` per machine, plus top-level `stuck_runners` and `health_settings`) show the result.
A runner is **stuck** when its container has run longer than `stuck_runner_s` with no completed job, or when its
worker has had no successful heartbeat for `stale_heartbeat_s` (reason `worker silent`).

An enabled `always_on` worker that CIPool cannot reach through Tailscale, or an outbound one that is not connected, for
`stale_heartbeat_s` raises a `worker-offline` alert. A controller restart or disabling the worker starts that time again. The alert closes when the worker is back, disabled, removed or made `opportunistic`. A computer
that sleeps or leaves should use the `opportunistic` class, which raises none. Overview lists workers that need a look
first.

| Key | Default | Range | Meaning |
|---|---|---|---|
| `heartbeat_retention_h` | 24 | 1-168 | Hours of heartbeat history kept |
| `stale_heartbeat_s` | 300 | 30-86400 | Seconds without a successful heartbeat before a worker is silent |
| `stuck_runner_s` | 21600 | 600-432000 | Seconds a runner may run with no completed job (6 h is GitHub's hosted job limit) |
| `auto_unblock` | `report` | `off`, `report`, `reap` | `off` records only; `report` raises a local alert per stuck runner. An explicit setting preserves configured live notifications; `reap` removes stuck runners and drains silent workers |

### Routing settings

`pool_without_worker` decides where a repository goes when its account's allowance is spent and no healthy worker
that can serve it is online. The `fleet-offline` alert is raised in every mode.

| Value | Meaning |
|---|---|
| `always` (default) | The pool. Jobs queue until a worker returns; GitHub cancels a job that waits 24 hours |
| `if-enabled` | The pool while an enabled worker with slots could serve the repository, even if it is offline now; otherwise hosted |
| `never` | Hosted whenever no eligible worker is online |

Hosted after the allowance is spent fails when the account has no Actions budget, and bills the account when it
has one. Set it with `cipool settings set pool_without_worker VALUE`, remove the saved value with
`cipool settings unset pool_without_worker`, or use **Settings → Placement and routing** in the dashboard
(`POST /api/v1/routing-setting` with `{"key", "value"}`; `value: null` removes it). A saved value beats
`[routing]` in `config.toml`, which beats the default. It has no per-worker override and applies on the next router
cycle. If the setting changes before a pending routing write, the router drops that write. Under `if-enabled`,
the router also drops a pending pool write if the repository loses its last eligible enabled worker.
Repositories that are not enabled in CIPool are never routed, so this setting does not change a
`CI_RUNNER` value left on such a repository.

A per-worker override (`cipool settings set KEY VALUE --machine NAME`) beats the settings table
(`cipool settings set KEY VALUE`), which beats `[health]` in `config.toml`, which beats the defaults. Unknown keys
and out-of-range values are refused; an invalid `[health]` section stops the controller at startup. Changes apply
on the next cycle without a restart. With `reap`, cipool removes only the stuck runner's own container
(`docker rm -f -v` by its tracked name) and deregisters its just-in-time runner; a silent worker is drained like
**Drain worker** and an alert is raised. It never restarts Docker or reboots a host. In dry run, `reap` makes no
change: for a stuck runner on a reachable worker it raises the alert and records one "would reap" decision row,
because removing a container and deregistering a runner on GitHub are writes. For a silent worker, cipool drains it
in dry run as well, since that only stops new placements, and records a drain row instead. To unblock by hand, run `cipool health`, then `cipool unblock RUNNER`; a manual unblock is a live
action and is refused in dry run.

## Fleet dashboard and capacity

The dashboard opens at `/`, in the [layout](UI_ARCHITECTURE.md) chosen under Settings (Slot board or Briefing): Overview, Queue, Workers, Repositories, Accounts, Activity, Recommendations, Get
started, Integrations and Settings. Workers covers drain and resume, connection checks, slots, class, allow-list and
adding a worker, and shows how each worker runs jobs (Docker on the controller host, Docker over SSH, or Kubernetes
with its namespace, where headroom is not measured); Queue groups waiting and running jobs by profile, repository and PR, and covers priority and worker choices at each level; Repositories covers enabling a repository and its priority and
caps; Accounts covers each account's usage, allowance, reserve and hysteresis and the usage sign-in; Activity covers
alerts (with resolve), routing decisions, router previews, worker health, finished jobs and timings; Recommendations
shows, per account, the jobs to move to the pool, keep hosted, already pooled or with too few runs, with minutes and
cost (read-only, see [Which jobs belong on the pool](#which-jobs-belong-on-the-pool)); Settings covers
switching between dry run and live (with confirmation, and blocked until the runner config is valid) and shows the
health settings. Get started and Integrations create the GitHub App. Every write states when the controller is in
dry run. The classic single-file dashboard and its `/classic` route were removed once the browser end-to-end tests
covered every action it had. Old `/next/...` links redirect. See the [dashboard architecture](UI_ARCHITECTURE.md). Build it with Node 24.22.1:

```sh
cd web && npm ci && npm run build   # writes cipool/web_dist, then `cipool serve` serves it at /
npm test                            # Vitest unit, contract and component tests
npm run test:e2e                    # Playwright in Chromium against the simulated preview controller
```

The container image builds the dashboard automatically. Without a build, `/` answers 503 with a plain-text message
that says how to build it; the API and the `cipool` command still work.

The usage ledger estimates hosted usage from visible workflow jobs and reports pool savings for the current month.
The router waits for a complete scan of the account's accessible private repositories before using an estimate.
Set `[usage].max_requests_per_cycle` to change the shared limit of 300 Actions listing requests per router cycle.
A scan can span multiple cycles. The service keeps the next page in memory and saves finished jobs in SQLite.
After a scan spans cycles, the collector rechecks for newer runs and older reruns through a fixed cutoff. Large
rechecks can take several cycles. For repositories with a known GitHub ID, the collector can reuse verified
history more than 65 days old, measured at the start of each UTC day. It reuses a range after verifying its run
list and ingesting every completed attempt. A job with a conclusion and an end time counts as finished even when
GitHub still lists it as in progress. A finished job whose runner labels CIPool does not recognize is fetched
once, unless its runner name or labels were missing, or the labels were longer than CIPool stores; the stored labels are checked again at each scan, so a changed `fleet_labels` applies without another request.
Its minutes stay unknown until then, and an unknown minute in the current month still holds estimates. It relists younger history and any older range with unfinished work.
The stored ranges reset when the account's repository scope changes or the UTC month rolls over.

When a cutoff is older than one router interval, observed usage can still justify routing to the pool. The router
needs fresher usage for an estimate-based move to hosted runners. Reusing verified history reduces requests on
later scans. The first scan and scans with large recent histories can still exceed the write deadline (300 s with
the default 600 s interval). An account whose fresh scan finishes after the deadline stays on its current target
when switching back to hosted would depend on an estimate.
This condition is reported live. When an account's ledger sync takes longer than the write window, the router opens
a `ledger-sync-slow` alert for that account (shown under Activity, and sent to ntfy in live mode). The alert closes
after a sync that finishes inside the window, or when the account is no longer routed. With the metrics listener on,
`cipool_router_ledger_sync_seconds` (histogram), `cipool_router_ledger_sync_slow_total`,
`cipool_router_slow_sync_accounts`, `cipool_router_write_window_seconds` and `cipool_router_deferred_writes` let
you graph and alert on it; for example, alert when `cipool_router_slow_sync_accounts > 0` for longer than an hour.
These metrics carry no account or repository labels. The alert has been observed on a deployed
controller; the metrics are covered by simulated tests only.

### Controller resource use

Measure the controller before optimising it. Each service loop cycle (`discover`, `tick`, `router`) records its
wall-clock time and the CPU time its thread used. The background live recheck and retry threads are not measured.
About once a minute the service stores a summary in its database: current and peak resident memory, CPU time and
CPU percent since start, thread count, database file size, and per loop the cycle count, the last, median, 95th
percentile and maximum wall time, and the last and 95th percentile CPU time over the latest 50 cycles. `cipool status`
(also a separate process) prints it under **controller**, with its age. The dashboard shows it under **Activity →
Controller loops**. Once an hour the service also logs it as one `cipool stats:` line on stderr, so the figures
survive without Prometheus. With the metrics listener on, `cipool_loop_duration_seconds{loop}` and
`cipool_loop_cpu_seconds{loop}` (histograms), `cipool_controller_peak_rss_bytes`, `cipool_controller_threads` and
`cipool_controller_db_bytes` add to the standard `process_resident_memory_bytes` and `process_cpu_seconds_total`.
None of these carry account, repository or job data.

Export is optional and off by default: nothing leaves the controller until you set `CIPOOL_METRICS_PORT` (a
Prometheus listener on `CIPOOL_METRICS_BIND`, loopback by default) or `OTEL_EXPORTER_OTLP_ENDPOINT` (OTLP request traces). To send the figures to your
observability stack, have the Prometheus or Grafana Agent/Alloy that already scrapes your other services scrape that
port, and keep the endpoint and any credentials in your deployment configuration, not in this repository.

```text
controller (published 12s ago): rss 81.2 MiB, peak 96.0 MiB, cpu 2.4% since start, threads 11, db 12.6 MiB
loop      cycles  last s  p50 s  p95 s  max s  last cpu s  p95 cpu s
discover  3       1.2     1.1    1.4    1.4    0.3         0.35
router    1       31.0    31.0   31.0   31.0   2.0         2.0
tick      40      0.31    0.28   0.9    2.1    0.12        0.4
```
Exact billing decisions are applied before the collector starts. Savings collection continues for accessible
private repositories when routing is disabled. With `self_hosted_counts_against_quota` enabled, both billing and the
estimate count self-hosted minutes toward the allowance. The `apply_sku_multipliers` setting controls whether the
billing response still needs weighting. The ledger always weights raw job durations. If a job with recorded runtime
has an unrecognized runner label, the affected estimate is unavailable until the runner can be identified.
The collector revisits older completed attempts with unclassified billable minutes for the current month,
including in cached history. It updates the classification when GitHub supplies recognizable runner metadata.
`ubuntu-slim` jobs are priced at their own rate. If GitHub reports an executed job without a start time, the
collector reads that attempt again on later scans, and the estimate is unavailable until the duration is known.
Rates in `[usage].rates_usd` must be non-negative numbers. Before writing a routing variable, the router confirms that
the account's allowance, reserve, hysteresis, usage mode and repository reserve settings are unchanged. A
calibrated fallback also requires the calibration to remain valid. When GitHub rate-limits a credential, every
request that shares its limit waits until GitHub allows it again. With a GitHub App, the limit belongs to the
account's installation, so a reissued installation token keeps the wait; the billing sign-in has its own limit. A
personal access token serves both and shares one limit. Routing writes and runner launches are deferred, not
reported as failures. Ledger reads stop while less than 20% of the credential's hourly limit remains, leaving
headroom for routing and runner registration. Invalid `[usage]` settings stop the controller at startup. A billing reading taken before the UTC month ends is not published or used for
alerts in the new month. A stale scan routes to the pool only if the pool is still online when the variable is
written. Discovery records each repository's GitHub ID. If a repository is deleted and another one is created
under the same name, the new one is disabled and must be reviewed and enabled again. Any scan in progress restarts,
and the account needs a new calibration. Routing writes and runner launches compare the live repository's ID with the
recorded one, so a replacement gets neither even before discovery notices it. A billing reading taken while
discovery changes the repository scope still routes but does not calibrate. Queued jobs whose workflow run no
longer exists are dropped instead of failing every poll. A repository stored before this release keeps its admission when its ID is
first recorded only if GitHub created it before cipool last saw it. Otherwise review and enable it again. Until the
first discovery after upgrading lists them, stored repositories are not polled, routed, given runners or counted by the ledger, because
older releases kept repositories that had left the account.
Calibration is rejected when the ledger saw more than 5% above the billed usage, because that billing reading
lagged or missed work. Calibrations recorded before repository IDs were tracked are ignored, so after upgrading, the calibrated
fallback is unavailable until the next exact billing reading.
See the [billing roadmap](ROADMAP.md) for the remaining real-account checks.

Workers and Queue show active work, current host readings, and why requests are waiting. Repositories and
Accounts group discovered repos by owner. Activity shows applied routing changes, dry-run previews, open alerts,
and timings.

### Priority and worker choices

Queue groups waiting and running pool jobs by profile (GitHub account), repository, branch and job. A branch is shown
as its pull request when GitHub links one. Each waiting row has two controls:

- **Prioritize** puts its jobs ahead of the rest. The most specific choice wins: job, then PR, repository and profile.
  Within one level, repository priority and fair sharing decide as before. A job's priority ends after one hour. The
  others stay until undone, so later jobs inherit them.
- **Worker** picks a worker for its jobs. **Prefer** uses it first and falls back to another when it has no room. **Only**
  waits for it, even while others are free. The most specific choice wins here too. Labels, allow-lists, slots and
  headroom still apply. Removing a worker also removes the choices that name it.

Running jobs keep their slots and their worker. A choice never interrupts them. **Saved choices** lists every profile,
repository and branch choice, also when nothing is queued, so it can be undone. Hosted jobs and pull request events
are not dispatched to the pool, so choices do not affect them. The CLI equivalents are `cipool prioritize` and `cipool place`.

**Typical time** compares the median run time on GitHub-hosted Linux and on the pool over the last 90 days, from the same
data as `cipool compare`. A group compares only its jobs timed on both sides. The worker list shows the job's median
on each worker that has run it.

### Exact job targeting

GitHub gives a runner to any queued job in the repository whose labels it matches. With the standard contract every pooled
job asks for the same labels. Priority and worker choices then decide which repository gets the next runner and where it
starts, but another matching job of that repository may take it. Queue marks such a repository **Best effort**.

To reserve each runner for its job, give every pooled job its own label:

```yaml
runs-on: ${{ fromJSON((contains(fromJSON('["push","workflow_dispatch","schedule"]'), github.event_name) && startsWith(vars.CI_RUNNER, '[') && format('["{0}","cipool-job-{1}-{2}-test-{3}"]', join(fromJSON(vars.CI_RUNNER), '","'), github.run_id, github.run_attempt, strategy.job-index)) || '"ubuntu-latest"') }}
```

Replace `test` with the job's ID, or preview the change with `cipool workflow patch FILE --exact` and apply it with
`cipool workflow patch FILE --exact --write`. The command fills in the job ID and also upgrades lines that use the standard contract. The label names the run, its attempt, the job and the matrix copy. Queue shows **Exact** when every waiting pool
job of a repository has one.

- **Update CIPool first.** An older controller does not know the label and leaves these jobs waiting. Before rolling back
  to one, restore the standard contract.
- Change every pooled job in the repository. A job without its own label can still take a runner reserved for another;
  CIPool then starts a new runner for that job.
- Jobs of a reusable workflow that one run calls more than once share a label, so GitHub can swap their runners. Queue then
  shows **Best effort** while they wait together.
- A reserved runner whose job was cancelled is removed after `idle_timeout_s` unless another waiting job fits it.
- Hosted routing does not change: without a pool value in `CI_RUNNER`, the job uses the hosted fallback.
- For [small runners](SIZING.md#labels), `cipool workflow patch FILE --own` writes the own-label contract instead: on
  the pool the job asks only for its own label.

The default admission budget is 1 CPU and 1 GiB per runner, with 0.25 CPU and 512 MiB kept available on
the host. Adjust the `[placement]` settings for your workflows. Enabled placement applies the same CPU
and RAM limits to the containers and requires fresh readings. Linux and macOS samples use one-minute
load and available memory; every active runner keeps its full memory limit
([sizing](DOCKER.md#size-a-docker-worker-for-placement)). macOS reports host estimates. Set `enabled = false` in `[placement]` for
slot-only admission, which uses the optional limits under `[runner]`.

To see the board with a disposable database and fake GitHub and machine I/O:

```sh
python3 tests/preview_dashboard.py fleet
python3 tests/preview_dashboard.py empty
python3 tests/preview_dashboard.py scale
```

Run one at a time and open `http://127.0.0.1:8877`.

## Runner image required for live mode

cipool builds a default runner image from `runner/` (GitHub's official runner plus a stdin entrypoint) and
publishes it to GHCR from CI; see [Runner image](DOCKER.md#runner-image) for pinning it and what it lacks
compared with `ubuntu-latest`. It runs real jobs on real workers
([evidence](ROADMAP.md#current-state-2027-01-01)). Any image must be digest-pinned with
`/usr/local/bin/cipool-runner` as its bootstrap. The bootstrap must read one JIT payload from stdin as the configured
non-root UID/GID, keep that payload out of process arguments, environment, files and logs, and exit after one job.
The upstream command-line JIT example does not meet this contract. Docker runs the image without host mounts,
with dropped capabilities and no new privileges. Verify the image on an isolated test host before enabling live mode.

`[runner] max_job_seconds` accepts 1 to 432000 seconds and defaults to five days. The controller enforces it for Docker
and Podman from GitHub's recorded job start, so runner startup grace and controller shutdown drain remain separate. The
deadline is persisted across controller restarts. On expiry, the controller removes the runner before deregistering it;
if the worker or GitHub cannot confirm cleanup, the runner stays reserved and a deadline alert explains the recovery step.
The limit depends on the controller. If the controller is down, or cannot reach the worker at the deadline, it cannot
remove the container, and the job can keep running past `max_job_seconds` until the controller can remove it. The
worker-side lifetime watchdog (`[runner] worker_lifetime_watchdog`, grace `worker_lifetime_grace_seconds`, default 900)
is opt-in and off by default, so unless you enable it, nothing on the worker enforces the limit during a controller outage.
Kubernetes retains its independent `activeDeadlineSeconds` from pod creation, so startup and idle time count against
that backend's pod lifetime and a job can receive less than `max_job_seconds` of execution. Align that backend before
claiming the same job-runtime limit. These paths are covered by simulated tests; real Docker and Podman host behavior
has not been verified.

Opt-in runner hardening, off by default: `[runner] read_only_root = true` runs runners with a read-only root
filesystem. Docker uses size-capped tmpfs mounts (`tmpfs_size`) by default for the workspace, `/tmp`, logs, credentials
and `HOME`. With `[runner] scratch_medium = "disk"` it uses anonymous volumes without a per-mount cap.
Kubernetes uses `emptyDir` volumes (memory- or disk-backed, per worker `scratch_medium`). It needs a runner image from this version or later. `[runner] network = "<name>"` attaches Docker
runners to a network you created, so your firewall can limit their egress. CIPool does not manage firewall rules.
See [Runner hardening](DOCKER.md#runner-hardening) for the rules, what breaks, and the Kubernetes
NetworkPolicy example. Checked on a local Docker host only, never with a real job.

## Items to verify live (they cannot be proven without real GitHub)

Verified against three personal accounts on 2026-12-01, in dry run:

- The billing endpoint accepts the App user token (Device Flow, `Plan: read` only). A `gh` CLI token without the
  `user` scope gets HTTP 404.
- The response is `{"usageItems": [...]}`. Each item has `date` as a UTC timestamp (`2026-11-01T00:00:00Z`),
  `product`, `sku` (for example `Actions Linux`, `Actions Linux ARM`, `Actions storage`), `unitType` (`Minutes` or
  `GigabyteHours`), `quantity`, `pricePerUnit`, `grossAmount`, `discountAmount`, `netAmount`, and
  `repositoryName` as the bare repository name. Included usage appears as `discountAmount`; `netAmount` was 0.
- App installation tokens and App user tokens each reported a limit of 5,000 requests an hour.
- GitHub accepts `plan` in the App manifest: the billing sign-in asks only for `Plan: read`.
- Installing the App on an account works only in the browser while signed in as that account. GitHub has no API
  for it, so `gh` cannot do it. Each account's billing sign-in is a separate Device Flow code, one at a time.

Still to verify:

- Whether `quantity` is already multiplied for Windows and macOS (`apply_sku_multipliers`). The accounts checked
  had only Linux usage.
- Verify the configured image, its stdin bootstrap and a repo-level JIT runner in group 1. Check required steps with hardening enabled.
- Whether `gh run rerun --failed` picks up a changed `CI_RUNNER`.
- Self-hosted minute policy (`self_hosted_counts_against_quota`).
- GitHub automatically cancels self-hosted jobs after [24 hours in the queue](https://docs.github.com/en/actions/reference/limits).

After verifying the image and workflow, run `cipool auth check` and `cipool router --repo OWNER/CANARY`.
Enable one machine and check `cipool readiness --configured`. Proceed only with owner approval and passing readiness.
Use `cipool mode live --confirm-live 'GO LIVE OWNER/CANARY WORKER'`, then `cipool router --apply --repo OWNER/CANARY`.
Run a trusted canary and confirm the runner name in the GitHub job view. Switch back to dry and delete the
variable to check the hosted fallback on a fresh run.

## Known limitations

- The allowance is counted in minutes, with Windows at 2x and macOS at 10x. GitHub now states included usage as a
  dollar amount charged at per-runner rates. Standard Linux x64 minutes ($0.006) match it exactly. Other runners are
  approximate: Linux arm64 ($0.005) and Linux slim ($0.002) cost less than CIPool counts, and Windows (about 1.67x)
  and macOS (about 10.3x) differ from the fixed multipliers. An account with many such minutes reaches its real limit
  at a different point than CIPool estimates.
- A started runner is tied to one repo while it waits (idle timeout 5 minutes by default).
- Each runner gets the labels `self-hosted`, `fleet`, its architecture (`x64` or `arm64`), `linux` and `m-<worker>`.
  Extra labels (`--labels`, at most ten from `a-z0-9._-`) cannot repeat these or name GitHub-hosted runners such as
  `ubuntu-latest`. Extra labels are matched when choosing a machine, but waiting-runner coverage does not distinguish them yet.
- Organization accounts are supported through an App installation with Organization Administration (read), but
  have been tested only with fakes, never against a real organization. The organization billing response is assumed
  to match the personal one. The organization's included minutes are not read: set its allowance by hand.
- Estimated usage only covers repositories the App is installed on, and it can't see storage or other metered products.
  Calibration and the safety margin compensate. Estimates are labelled in the dashboard.
- An uncalibrated estimate counts only runs that still exist. If an account joins midway through the month after
  runs were deleted, the estimate can undercount usage and route to hosted runners too early.
- No job preemption, no timing-based routing, no webhook. Jobs needing macOS or Windows stay on hosted runners.
- The dashboard has no login of its own. Reach it on the host's loopback, through an SSH tunnel, or behind an
  authenticating HTTPS proxy (`CIPOOL_DASHBOARD_URL`). The Docker Compose deployment includes an optional one:
  Tailscale Serve plus Google sign-in ([remote access](DOCKER.md#remote-access)). A full sign-in through it
  has not been verified against Google yet.
- Tailscale status is refreshed every dispatch cycle. Slow GitHub or Docker calls can delay observations.
- The Kubernetes worker backend has been tested with a fake `kubectl` and on a throwaway local cluster with a stand-in
  runner image; it has never run a real job.
  It needs `kubectl` on the controller host, reports no CPU or memory headroom, and its pods cannot run Docker.
- Discovery offers only Linux and macOS tailnet nodes as workers. Workers that run Tailscale SSH need a tailnet
  SSH rule for the `cipool` login (see [Docker Compose deployment](DOCKER.md#workers-that-run-tailscale-ssh)).
- `tailscale_worker_tags` (default empty) lists Tailscale tags that make a discovered node a worker (matched case-insensitively, as Tailscale does). When it is set,
  a node without one of the tags is shown as **Not a worker** and cannot be enabled, configured, checked, routed to or
  given new runners; it can still be disabled. As with a drain, a runner already waiting on it may still take one job. Discovery refreshes tags, so tag the node and refresh the inventory
  ([tag machines as CIPool workers](guides/tailscale.md#tag-machines-as-cipool-workers)). SSH-registered,
  `[ssh_hosts]` and Kubernetes workers are not affected.
- The Linux worker bootstrap enables lingering for `cipool` (`loginctl enable-linger`, as root) and skips it on
  hosts without `loginctl`.
- Discovered tailnet nodes that were never enabled are removed once Tailscale has not listed them for
  `stale_node_days` (default 7).
- By default the Linux worker bootstrap gives `cipool` the `docker` group, which is root-equivalent on that host.
  On hosts that run other services, run it with `CIPOOL_ROOTLESS=1` for a rootless Docker daemon owned by
  `cipool` instead ([rootless Docker workers](DOCKER.md#rootless-docker-workers)). Its bootstrap has run
  on one real Ubuntu host ([evidence](ROADMAP.md#first-amd64-worker-2026-12-23)); other distributions are simulated only. `cipool machines` shows each worker's Docker mode.
- The base Kubernetes manifests have no Tailscale sidecar, so the pod only reaches workers its cluster network can
  route to. The opt-in [Tailscale sidecar component](KUBERNETES.md#tailscale-sidecar) adds one; it has been
  rendered and tested but not yet run on a real cluster.
- GitHub gives an available runner a matching job. cipool prioritizes runner provisioning, so another matching job in that repo can take the runner unless its jobs use [their own labels](#exact-job-targeting).
- Stopping the controller drains for up to `stop_grace_s` seconds ([stopping](DOCKER.md#stopping)). A GitHub or
  Docker request already sent when the stop began can still complete afterwards, including a `CI_RUNNER` write.

## Rollback

See [Roll back or drain a worker](guides/rollback-and-drain.md).

## Take a worker offline

See [Roll back or drain a worker](guides/rollback-and-drain.md#drain-a-worker).

## Tests

    python3 -m unittest discover -s tests    # simulated GitHub and machine executors
    (cd web && npm test)                     # dashboard unit, contract and component tests
    python3 scripts/check_hygiene.py --mode repo
    python3 scripts/check_hygiene.py --install-hooks

The Python suite uses simulated GitHub and machine I/O. Verify integrations with real services separately.
The hygiene checker loads optional private patterns from `.hygiene-local-patterns` or `~/.config/cipool/hygiene-patterns.txt`.

Enable the repository hooks in each checkout with `git config --local core.hooksPath .githooks`. The `pre-commit`,
`commit-msg`, and `pre-push` hooks scan staged changes, commit messages and identities, and outgoing history.
GitHub Actions scans the proposed commit range. `CONTRIBUTING.md` at the repository root has the full checklist.

## Optional FleetHub integration

cipool can report fresh host memory observations to FleetHub without exposing the cipool dashboard or changing
FleetHub inventory. Enable it with the optional `[fleethub]` and `[fleethub.machines]` config sections. Map each
machine you want to report to an existing FleetHub resource ID. Only the resource ID, observation timestamps,
and estimated used memory are sent. CPU load stays in cipool because FleetHub's observation contract expects
CPU utilization as a percentage.

Run `cipool fleethub` to preview the number of fresh readings. Configure the scoped
`FLEETHUB_OBSERVATION_KEY` in the environment for this command, then run `cipool fleethub --apply`.
FleetHub displays these as external observations. Publishing is independent of cipool routing mode. You can
schedule the command separately if you want ongoing reports. See `deploy/config.example.toml`.

## Demo Lab merge publisher

This optional integration runs in `cipool serve`. It needs no webhook, worker, workflow edit or CI result.
First confirm that Demo Lab maps the project to the same repository and has a reviewed synthetic recipe
and worker path. Grant the existing repository credential **Pull requests: read** on the selected private
repository. For a GitHub App, add that permission and approve the installation change. The default App
manifest does not request it.

Mount an independent producer secret (at least 32 random bytes) read-only for the controller. Both sides
must use the exact file bytes, including any newline. Keep the file outside Git and out of worker mounts.
Add the following to the private controller config, substituting the approved values.

```toml
[demo_lab]
origin = "https://intake.example.org"
producer_key_file = "/run/secrets/demo-producer"

[[demo_lab.repositories]]
project = "demo-app"
repo = "Acme/Example"
base = "main"
enabled = false
```

Use one entry per project, canonical repository casing and an exact branch name. The origin permits
HTTPS only, without credentials, path, query or fragment. **Enabling a mapping authorizes external
delivery even in runner dry mode.** Leave it disabled for a restore drill. Restart after changing mappings
or rotating the key. A missing or invalid key stops the publisher. Keep clocks within 300 seconds.

A scan starts at the first enabled poll. Every minute after the previous cycle, CIPool checks closed PRs
ordered by update time, with a ten-minute overlap. It checks the private repository, base, draft state,
merge time and full merge commit SHA. A missing or invalid SHA raises a local alert. A failed page leaves
the cursor unchanged. Scans exceeding 10,000 updated closed PRs need operator investigation. Removing or
disabling a mapping suspends retries. Restoring the same mapping resumes it, including merges during the gap.

Only `project`, `repo` and `merge_sha` go to `POST /v1/merges`. Check controller logs for
`publish_success_new` (201) or `publish_success_deduped` (200). The project, lowercase event SHA and
duplicate flag must match. Inspect `demo_merges` locally in the private SQLite database for PR number,
branch, merge time, attempts, last status, error, next attempt and publication time. Keep this history
private. A null next attempt with no publication time indicates terminal failure.

Each intake request has a ten-second deadline. Network failures, 429 and 5xx responses get up to
eight attempts with jittered exponential delay capped at
one hour. A restart can repeat an interrupted send safely. Investigate `demo_poll_failed` for repository
access or pagination issues. For `publish_terminal_failure`, check the mapping and payload (400),
key and clock (401), conflict (409), size (413), or intake acknowledgment. Terminal rows do not
automatically retry after a configuration change. Verify the intake event before arranging a manual replay.
