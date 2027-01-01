# CIPool

CIPool helps individuals and small teams share their own compute across private GitHub repositories.
One controller tracks hosted Actions usage per GitHub account. For repositories and workflows you opt in,
it can reserve hosted minutes by starting a fresh runner per job on Docker, Podman, or Kubernetes workers.

**Documentation:** [CIPool docs](https://easemyhosting-com.github.io/cipool-public/)

See the [v1.0 release checklist](docs/RELEASING.md) for supported targets and outstanding verification.

Trusted private workflows can opt into [dependency and build caches reused for up to 48 hours](docs/guides/job-cache.md)
across disposable Linux runners. Each repository keeps its own GitHub Actions cache.

Overview shows the queue beside the workers on the default **Slot board**. Choose **Briefing** in
**Settings → Overview layout** to see what needs attention first. The choice applies to this browser.

The dashboard's Queue page and `cipool queue` show each job's pull request number (or branch) and a direct link to its
logs. The Queue page also shows why each job is waiting. A live controller that restarts or upgrades with an unchanged approval and passing checks
returns to live mode by itself and does not treat the restart as a pool outage. A disabled listed worker no longer
blocks that: it stays out of placement until it is enabled and passes its own check. A Kubernetes worker still
running its own job is held back until its check passes ([live mode and startup](docs/REFERENCE.md#live-mode-and-startup)).
A new runner image or other `[runner]` setting waits for your approval while the pool keeps running on the approved one
([changing `[runner]` while live](docs/REFERENCE.md#changing-runner-while-live)).

**Start in dry run.** Connect GitHub, authorize usage reads, check a worker, review the workflow, and preview routing
from the dashboard. Dry run reads GitHub and saves local settings. GitHub routing writes and runner starts
require live mode.

**GitHub chooses the runner from the workflow's `runs-on` target.** An explicit `ubuntu-latest` job waits for
GitHub-hosted capacity and is subject to the repository owner's Actions billing. A local machine needs a
GitHub-registered runner with matching labels, or a workflow that requests CIPool's pool labels. Editing a workflow
applies to a new run. A billing failure does not switch an existing job to another runner. See
[choose where jobs run](docs/KUBERNETES.md#choose-where-jobs-run).

Today, each installation is operated by one trusted owner for accounts, repositories, and workers they control or
are authorized to manage. One installation can connect multiple GitHub accounts, but CIPool does not provide tenant
isolation or a hosted multi-customer service. For self-hosting, create an App owned by the operator and keep its
private key in that operator's protected configuration; do not share App credentials between unrelated operators.
See the [product direction in the roadmap](docs/ROADMAP.md#product-direction-decision-recorded-2026-12-04) for the
future open-core and SaaS evaluation.

An optional [Demo Lab publisher](docs/REFERENCE.md#demo-lab-merge-publisher) sends signed merge facts
for explicitly mapped private repositories. It is disabled by default and independent of runner live mode.

Current limits:

- **Dry run is the verified path.** In dry run CIPool reads usage, checks workers and shows what it would do, but
  starts no runners and writes no repository variables. Explicit confirmation still sends a real GitHub invitation
  in dry run, or grants access directly to members of the repository's organization and same-enterprise Enterprise
  Managed Users. The CLI and dashboard report either the invitation or the access CIPool verified. A direct grant
  confirms only that the recipient now has the approved role, which can predate the request. Dry run has been verified on real GitHub accounts and
  Linux workers. Invitation and direct-grant behavior is simulated only and still needs a disposable GitHub fixture.
- **Live mode is gated.** It requires the approved private repositories, the approved workers (rootless Linux Docker
  or Kubernetes namespaces), fresh readiness evidence for every worker and explicit owner-approved confirmation.
  Kubernetes workers prove least-privilege access, Pod Security admission, an image pull and egress isolation from a
  short probe pod. The Docker profile checks the pinned image with a registry pull, tested on a disposable local daemon.
  Launch, cleanup and maintenance use the approved Docker socket and recheck the rootless daemon ID while live.
  [Recovery after daemon loss](docs/guides/rollback-and-drain.md#recover-after-permanent-docker-daemon-loss)
  requires operator confirmation. These checks have simulated coverage.
  The Kubernetes profile passed on two real
  K3s workers, which have run private ARM64 CI jobs live since 2026-12-14; an earlier canary also used one rootless
  Docker worker. Several repositories in one scope, and drain during an active job, still need end-to-end verification. [Check an isolated canary fixture](docs/guides/going-live.md#check-an-isolated-canary-fixture) before live testing.
- **Personal accounts and organizations.** Personal accounts are verified in dry run. Organization support is
  built but has been tested only against simulated GitHub, never a real organization.

## Five-minute dry run

This path uses the published controller image on a Linux host with Docker. It needs:

- a Linux host with Docker for the controller (the dashboard stays on that host's loopback);
- a GitHub account with at least one private repository;
- a Linux machine with Docker and SSH to lend as a worker.

The published image is public, so pulling it needs no sign-in. To build the image yourself instead, see
[the Docker guide](docs/DOCKER.md#deploy).

**1. Pull the controller image.** Pulling the `main` tag prints the current digest. Always pin that digest in `IMAGE`:

```sh
docker pull ghcr.io/easemyhosting-com/cipool-public:main     # prints "Digest: sha256:..."
IMAGE=ghcr.io/easemyhosting-com/cipool-public@sha256:DIGEST  # the digest printed above
docker pull "$IMAGE"
```

Copy the digest from this output. On GitHub, the digests under **Artifacts** on a `Controller image` run and the
package's `sha256-...` tags are not the controller image. For a fork, use its own package path, and sign in to GHCR
with package read access if that package is private.

**2. Create the controller's SSH key** in a volume, owned by the controller's user (uid 10001):

```sh
docker run --rm --user 0 --entrypoint sh -v cipool-ssh:/ssh "$IMAGE" -c \
  'ssh-keygen -q -t ed25519 -N "" -C cipool-controller -f /ssh/id_ed25519 && touch /ssh/known_hosts && chown -R 10001:10001 /ssh && chmod 700 /ssh'
```

**3. Start the controller.** A fresh database starts in dry run:

```sh
docker run -d --name cipool --network host --read-only --tmpfs /tmp \
  --tmpfs /home/cipool/.ssh:uid=10001,gid=10001,mode=0700 \
  -v cipool-data:/data -v cipool-ssh:/run/cipool/ssh "$IMAGE" serve
docker exec cipool cipool status    # starts with "mode: dry run"
```

`--network host` keeps the dashboard on the host's loopback. The dashboard refuses other bind addresses, so
publishing a port with `-p` cannot reach it. If port 8787 is already in use, the container exits and
`docker logs cipool` ends with "Address already in use". Run `docker rm cipool`, then start it again with
`serve --port 8790` in place of `serve`, and use 8790 instead of 8787 everywhere in step 4.

**4. Open the dashboard.** On the host, open `http://127.0.0.1:8787`. From a workstation, tunnel first:

```sh
ssh -N -L 8787:127.0.0.1:8787 HOST
```

Use the same port number on both sides of the tunnel. The dashboard rejects a different one with "invalid dashboard origin".

**5. Connect GitHub.** In **Get started**:

1. Create the GitHub App (step 1). Choose private for a single-owner installation, or public if other account
   owners will install the shared App. Each account owner separately selects repositories during installation.
   GitHub returns to Get started. In the App's settings on GitHub, tick
   **Enable Device Flow**.
2. Open the install link while signed in as the account, choose **Only select repositories** and pick one private
   repository.
3. Return to **Integrations** and select **Refresh inventory** (or run `docker exec cipool cipool discover`). The
   selected repository appears in **Repositories**. With the default `auto_enable_private = false`, it stays disabled
   until you review its workflows and enable it; personal repositories can be auto-enabled if that option is set.
4. Select **Allow usage read** and enter the code at `https://github.com/login/device` as that account.

**6. Add one worker.** Open **Workers → Add worker**. Under **Prepare the worker**, choose Linux. Set **Key usable
from** to the controller's IP address or range and select **Update script**; when the controller uses Tailscale, the
default is already right. Copy the script, save it on the worker as `cipool-worker.sh`, and run it with
`sudo sh cipool-worker.sh`. That adds `cipool` to the `docker` group, which is
root-equivalent, so use it only on a host dedicated to CI; on a host that runs other services, run
`sudo CIPOOL_ROOTLESS=1 sh cipool-worker.sh` instead ([Linux worker](docs/guides/linux-worker.md)). It prints the
worker's host key fingerprints. Compare one with a scan from the controller, then pin it:

```sh
docker exec cipool sh -c 'ssh-keyscan -t ed25519 WORKER > /tmp/worker.scan && ssh-keygen -lf /tmp/worker.scan'
# only if that fingerprint matches the one the script printed:
docker exec cipool sh -c 'cat /tmp/worker.scan >> /run/cipool/ssh/known_hosts'
```

Then enter `WORKER`, the login `cipool` and a slot limit, select **Register and check**, and enable the worker
once every check passes. For aliases, custom ports or proxies, add persistent OpenSSH configuration (`ssh/config`
in the Compose private directory, `config` in the published image's SSH volume, or the `config` key in the
Kubernetes `cipool-ssh` Secret) as described in the [Linux worker guide](docs/guides/linux-worker.md#verify).

**7. See the dispatch preview.** Review the repository's workflows (see
[Going live](docs/guides/going-live.md#make-a-repository-routable)), then enable it and preview routing:

```sh
docker exec cipool cipool discover    # load the repositories the App was just installed on
docker exec cipool cipool repo OWNER/REPO --enable --verify-workflow
docker exec cipool cipool router --repo OWNER/REPO
```

**Activity → Preview routing** shows where each repository would route. **Queue** lists jobs that ask for the pool
labels: each reads "Would start a runner on" followed by the worker name, or the reason it waits. The queue stays
empty until a workflow asks for the pool. Dry run does not write repository variables or start runners, but the enable command does record local state.

For the first rootless Linux Docker canary, review scoped setup and runtime evidence with
`cipool readiness --repo OWNER/REPO --worker WORKER --probe-worker --probe-egress --egress-target CATEGORY=IP:PORT`. Verify `worker_rootless` passes. The opt-in egress probe tests isolation from the worker's runner network using approved listening fixtures. See flags, fixtures and exit status in the [CLI reference](docs/REFERENCE.md#readiness-report).

For a long-running controller with Tailscale and remote access, use the
[Docker Compose guide](docs/guides/controller-docker-compose.md). For every step in detail, follow
[Onboarding](docs/ONBOARDING.md).

## Installing from source

The controller image includes the dashboard. To run from source on a Linux host instead, you need:

- Git, and Python 3.11 or later with `venv` (on Debian or Ubuntu, `sudo apt install git python3-venv`);
- [Node](https://nodejs.org/en/download) 24.22.1 to build the dashboard. Ubuntu 24.04's own `nodejs` package is too old.

Build the dashboard first, then install the Python package in a virtual environment. Recent Debian and Ubuntu refuse
`pip install` outside one ("externally-managed-environment").

```sh
git clone https://github.com/easemyhosting-com/cipool-public
cd cipool-public
(cd web && npm ci && npm run build)
python3 -m venv ~/cipool-venv
. ~/cipool-venv/bin/activate
python3 -m pip install .
```

**To run it as a service**, continue with the [Reference](docs/REFERENCE.md#run-it-as-a-host-service) now instead of the
steps below. The service has its own state, so GitHub and workers you connect here would not carry over.

To run it in a shell, create the SSH key the controller uses for workers, then start the controller. A fresh database
starts in dry run:

```sh
mkdir -p -m 700 ~/.ssh
ssh-keygen -q -t ed25519 -N '' -C cipool-controller -f ~/.ssh/cipool_controller
export CIPOOL_SSH_IDENTITY=~/.ssh/cipool_controller
cipool serve     # dashboard at http://127.0.0.1:8787; Ctrl+C stops it
```

In a second shell, check it. Commands that reach a worker need the key setting here too:

```sh
. ~/cipool-venv/bin/activate
export CIPOOL_SSH_IDENTITY=~/.ssh/cipool_controller
cipool status    # starts with "mode: dry run"
```

Continue from step 4 of the [five-minute dry run](#five-minute-dry-run). Run a command it
writes as `docker exec cipool cipool ...` as plain `cipool ...`. In step 6, scan and pin the worker's host key as the user that runs `cipool serve`:

```sh
ssh-keyscan -t ed25519 WORKER > ~/worker.scan && ssh-keygen -lf ~/worker.scan
# only if that fingerprint matches the one the script printed:
cat ~/worker.scan >> ~/.ssh/known_hosts
```

Building a wheel before the dashboard export exists produces a CLI/API-only package. Its root page returns 503 with build instructions. Build the export first when preparing a distributable wheel.

## Features

- Routing per account: hosted minutes first, then the pool before the allowance runs out, with a reserve and
  hysteresis. Usage comes from GitHub's billing API or from an estimate built from job history.
- One priority queue shared across accounts, repositories and workers, with repository priority, per-repository
  caps. Put a profile, repository, pull request or job first, and prefer or require a worker for it. GitHub assigns
  matching jobs; [per-job labels](docs/REFERENCE.md#exact-job-targeting) reserve each runner for its job.
- Queue grouped by profile, repository and pull request, with typical run times on GitHub and on the pool.
- Drain a worker without interrupting busy jobs and resume it within the same live approval.
- Workers over SSH or on the controller host with [Docker, Colima, Docker Desktop, or Podman](docs/DOCKER.md#choose-a-worker-runtime), and opt-in Kubernetes namespace workers. The Docker bootstrap creates a dedicated `cipool` login, and Get started lets you select a discovered Tailscale peer.
- [Outbound workers](docs/OUTBOUND_WORKERS.md) for a computer without SSH or Tailscale: it connects over HTTPS after a one-time link, your approval and a code. It cannot run jobs yet: live mode does not accept it until its readiness checks are built.
- One-job, non-root runner containers that receive their just-in-time config on stdin. Opt-in rootless Docker,
  read-only root filesystem and egress network.
- Per-worker allow-lists, worker heartbeats, stuck-runner detection and report-only alerts in the dashboard. Stuck-runner alerts are local by default. Explicitly configured health modes can send notifications through ntfy, which has simulated coverage.
- Advice on which jobs suit the pool, with the hosted minutes they would save.
- Historical queue and execution times for the same workflow job on GitHub-hosted and self-hosted runners.
- A dashboard bound to loopback, and a CLI that covers the same actions. Optional [collaborator invitations](docs/ONBOARDING.md#optional-collaborator-invitations) use a reviewed selection of admitted private repositories and roles.
- Deploy as a systemd service, with Docker Compose and a Tailscale sidecar, or on Kubernetes and K3s.
- For a tagged tailnet, give the controller its own tag and tag worker VMs at enrollment. The controller reaches
  Docker workers over SSH and Kubernetes workers through the cluster API. Kubernetes job pods use ordinary
  outbound HTTPS to GitHub. See [Tailscale setup](docs/guides/tailscale.md#kubernetes-workers-over-tailscale).

## Where credentials live

| Credential | Where it lives |
|---|---|
| GitHub App private key and client secret | The controller's private App directory, `~/.config/cipool/app` on a host or the App directory on its persistent volume. GitHub installation tokens are minted for each installation and held in memory. |
| Personal GitHub billing sign-in | One protected `users/OWNER.json` under the App directory, with the access and refresh tokens for that account. Organizations read usage through their own App installation. |
| Optional GitHub PAT | A protected file named for the account in `CIPOOL_TOKEN_DIR`, or injected as a per-owner environment variable. A host install can also use that owner's existing `gh` login. |
| Outbound workers | The controller's signing key, `outbound-workers.key` beside its database. The database holds only the workers' public keys. |
| SSH and Kubernetes access | The controller's SSH identity and verified `known_hosts`, plus a scoped kubeconfig or service-account identity for Kubernetes. Mount private files separately from ordinary configuration. |
| Tailscale enrollment | A one-time deployment secret for a sidecar. After enrollment, the sidecar keeps its identity in a private Compose volume or Kubernetes state Secret. A host install uses the host daemon's state. |

CIPool's database records configuration, job and usage state. The controller delivers a single-use runner
registration payload to each CIPool-managed runner. The repository-scoped registration credentials for standalone
GitHub runners or ARC belong to their own deployment's secret store. See the
[threat model](docs/security/THREAT_MODEL.md) for the trust boundaries.

## How it works

Each workflow job reads its `runs-on` from a repository variable, `CI_RUNNER`. Every 10 minutes the router reads
each account's hosted usage and sets `CI_RUNNER` to `ubuntu-latest` while minutes remain, or to the pool labels
`["self-hosted","fleet"]` when the account nears its allowance. In dry run it only records that decision and writes
nothing. Every 15 seconds the dispatcher takes queued jobs that ask for the pool, in priority order, picks a worker with a free slot and enough CPU and memory, and starts a
one-job runner there with a just-in-time registration from the GitHub App. GitHub then assigns a matching job to
that runner. The controller is one Python process with SQLite. See [Architecture](docs/ARCHITECTURE.md) for the
components and trust boundaries, and [Reference](docs/REFERENCE.md#how-it-works) for the routing rules.

## Documentation

| Page | What it covers |
|---|---|
| [Onboarding](docs/ONBOARDING.md) | The full first-time path, in order, in dry run |
| [Guides](docs/guides/index.md) | One page per task: deploy, add workers, Tailscale, GitHub App, going live, rollback |
| [Reference](docs/REFERENCE.md) | Commands, configuration, files, behavior details, known limitations |
| [User journeys](docs/USER_JOURNEYS.md) | What each person does with CIPool, and the dashboard flows |
| [Architecture](docs/ARCHITECTURE.md) | Components, deployment shapes and trust boundaries |
| [Docker Compose](docs/DOCKER.md), [Kubernetes](docs/KUBERNETES.md), [GitHub App](docs/GITHUB_APP.md) | Deployment and setup reference |
| [Dashboard architecture](docs/UI_ARCHITECTURE.md) | How the dashboard is built |
| [Threat model](docs/security/THREAT_MODEL.md) | Security analysis |
| [Roadmap](docs/ROADMAP.md) | Phase priorities and real-service acceptance gates |
| [Feature catalog](docs/FEATURES.md) | Scoped work items and their acceptance criteria |

Use the [CIPool repository onboarding skill](skills/cipool-onboard-repo/SKILL.md) to enable another project and switch
it between the pool and hosted runners. [Other skills](skills/) cover dashboard and API operations and Playwright CLI
attachment to a signed-in browser.

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md) for the development setup, repository hooks, tests and documentation
rules, and [AGENTS.md](AGENTS.md) for repository guidance. Report vulnerabilities privately as described in
[SECURITY.md](SECURITY.md).

## License

CIPool is licensed under the Apache License 2.0. See [LICENSE](LICENSE) for the full text.

Built dashboards include bundled dependency and font notices in `third-party-licenses/`.
