# Run cipool with Docker Compose

For the whole first-time path (this deployment, then Tailscale, the GitHub App, billing and workers), start with
[Onboarding](ONBOARDING.md). The [architecture](ARCHITECTURE.md#docker-compose-with-the-tailscale-sidecar) page shows how the
services fit together.

`deploy/docker/compose.yaml` runs the controller on one Docker host and joins it to a tailnet through a
Tailscale sidecar. Use it on a Linux server, or on a Mac with colima or Docker Desktop for local testing.
It runs one replica with SQLite on a named volume. A fresh database starts in dry run.
The Linux AMD64 and ARM64 controller images include a checksum-pinned `kubectl`. To use Kubernetes
workers, provide a namespace-scoped kubeconfig for each target cluster.

| Service | What it does | Privileges |
|---|---|---|
| `network` | Holds the shared network namespace and publishes the dashboard port to host loopback. | Non-root, read-only, all capabilities dropped |
| `tailscale` | Official Tailscale image, pinned by digest. Joins the tailnet from the shared network namespace. | `NET_ADMIN`, `NET_RAW`, `/dev/net/tun` |
| `cipool` | Controller and dashboard. Reads `tailscale status` over the sidecar's socket. | Non-root (uid 10001), read-only root filesystem, all capabilities dropped |
| `dashboard` | `socat` forwarder from the bridge address to the dashboard's loopback listener | Non-root, read-only, all capabilities dropped |
| `auth` | Only with the `remote` profile: `oauth2-proxy` for Google sign-in, on the shared loopback | Non-root (uid 65532), read-only, all capabilities dropped |
| `seed` | One-off: copies your private files into the `private` volume | Root, no network |

The `network` service stays up when Docker restarts Tailscale. The controller, forwarder and optional sign-in
proxy keep their shared loopback connection while Tailscale reconnects. If the `network` container itself
stops unexpectedly or is replaced outside Compose, recreate the whole stack to rejoin its namespace:

```sh
docker compose --env-file "$E" up -d --force-recreate network tailscale cipool dashboard
# Include the auth service and --profile remote if remote access is configured.
```

For an existing installation, stop the old stack with `docker compose --env-file "$E" down` before applying
this version. Keep the named volumes. The old Tailscale container and the new network service publish the
same port, so the old container needs to release it first.

## Network exposure

The dashboard listens only on loopback inside the shared namespace. The forwarder reads the bridge address
and gateway from the container's default route when it starts, listens on that address (never on the tailnet
interface), and accepts connections only from the gateway, which is where Docker relays the published port
from. Docker publishes it on the host's `127.0.0.1`. Other containers on the network are refused. Tailnet peers cannot reach the dashboard. For remote access, use an SSH tunnel to the host, or
turn on [remote access](#remote-access) through Tailscale Serve and Google sign-in.

The dashboard checks that the `Host` header names its own port, so `CIPOOL_DASHBOARD_PORT` sets both the
published port and the port the controller listens on. Change it if something else on the host already uses
8787, such as a `kubectl port-forward`. A published port that is already taken can fail without any error.

## Private files

Keep these in a private directory outside the repository, for example `~/.config/cipool/docker`. Create it and
its files with `umask 077`, or run `chmod -R go= ~/.config/cipool` afterwards, so other users on the host cannot
read them:

```
config/config.toml      copy of deploy/kubernetes/config.example.toml
ssh/id_ed25519          the controller's SSH key (ssh-keygen -t ed25519 -N '' -C cipool-controller)
ssh/known_hosts         verified worker host keys
ssh/config              optional persistent OpenSSH aliases, ports and proxy settings
tokens/                 optional GitHub token files, named by login
tailscale/ts_authkey    one-time Tailscale auth key
oauth/                  only for remote access: google-client-secret, cookie-secret, allowed-emails
```

Token files must be readable only by you (`chmod 600`). cipool refuses a token file that other users can read,
and that account then has no GitHub credential until you fix it; `cipool auth status` shows why. The seed step
sets owner-only modes for you.

The files are copied into the `private` volume instead of being bind-mounted. That sets the ownership the
non-root controller needs, and it works on colima and Docker Desktop, whose VMs only see some host paths. Each
container mounts only its own subdirectory, so the Tailscale sidecar never sees the SSH key. The container's
OpenSSH config includes the optional persistent `ssh/config`; the tmpfs at `/home/cipool/.ssh` is reserved for
connection sockets. For host installs, put aliases and connection settings in the `cipool` user's normal
`~/.ssh/config`. Run the seed again
after you change a file, then restart `cipool` if you changed `config.toml`.

## Deploy

```sh
cd deploy/docker
cat > ~/.config/cipool/docker.env <<EOF
CIPOOL_PRIVATE_DIR=$HOME/.config/cipool/docker
CIPOOL_TS_HOSTNAME=cipool          # tailnet node name
# CIPOOL_DASHBOARD_PORT=8787
# CIPOOL_BRIDGE_SUBNET=<CIDR> if the default bridge range is already in use (the only network setting)
EOF
E=~/.config/cipool/docker.env
tar -C ~/.config/cipool/docker -cf - . | docker compose --env-file $E run --rm -T seed
docker compose --env-file $E up -d --build
curl -s http://127.0.0.1:8787/healthz
```

On a host with a different CPU architecture from your workstation, build the image on the host, or use the
published image below.

### Published image

`.github/workflows/controller-image.yml` builds the controller image and smoke-tests it with
`deploy/docker/smoke.sh`: `linux/amd64` on pull requests, and both `linux/amd64` and `linux/arm64` (emulated) on
`main` and manual runs, so pull requests do not pay for the slow emulated build. The test uses no config, no network, a read-only
root and no capabilities. It checks uid 10001, `cipool --help`, `/healthz` and dry run. On manual runs from `main`, it pushes `ghcr.io/OWNER/REPOSITORY` (tags `main` and `VERSION-<commit>`, never `latest`) with buildx SLSA provenance and an SBOM. The run summary prints
the full digest reference. A successful publication includes a GitHub artifact attestation.

The Controller image workflow uses the repository's own package and authenticates with `GITHUB_TOKEN`. On the
first publication, the package owner can make it public in GitHub Packages if anonymous pulls are needed.
Deployments pinned to an existing package continue using their pinned digest until the deployment configuration is updated.

### Build cache and context

The controller Dockerfile uses BuildKit cache mounts for npm and pip downloads. Those caches stay in the builder and
are not copied into the image. The workflow also saves maximum-mode BuildKit layer caches separately per
architecture and branch so pull requests do not overwrite the reusable `main` cache. Reuse a builder and keep dependency manifests unchanged for fast repeat builds; changing
`web/package-lock.json` or `pyproject.toml` correctly refreshes the corresponding dependency layer.

Build from the repository root so `.dockerignore` limits the context to runtime source, dashboard inputs and
packaging files. Tests, local databases, credentials, generated web output and `node_modules` stay out of the
context. Do not pass credentials as build arguments or copy private config into the build directory. A native build
on the target architecture avoids QEMU for the Next.js build and is preferred for arm64 hosts:

```sh
docker buildx build --load --tag cipool:local .
sh deploy/docker/smoke.sh cipool:local
```

BuildKit caching improves rebuild time without changing image contents. The runner image intentionally inherits the
pinned official Actions runner image and adds only CIPool's stdin entrypoint and filesystem layout; keeping that
small avoids copying toolchains into every job image.

To run that image instead of building, add the override file and the digest to the env file (`$E` above). Run
the commands from `deploy/docker`, as in the deploy steps, because Compose resolves the `COMPOSE_FILE` paths from
the working directory. Keep the rest of the deploy steps as they are:

```sh
COMPOSE_FILE=compose.yaml:compose.image.yaml
CIPOOL_IMAGE=ghcr.io/OWNER/REPOSITORY@sha256:DIGEST
```

```sh
docker compose --env-file $E pull cipool
docker compose --env-file $E up -d
```

`compose.image.yaml` drops the `build:` section and refuses to start without `CIPOOL_IMAGE`. Without these two
lines, `compose.yaml` builds `cipool:local` from the checkout as before. A public GHCR package permits
anonymous pulls. Use a credential with only `read:packages` for private pulls
([Pulling from GHCR](#pulling-from-ghcr)). To smoke-test any controller image locally: `sh deploy/docker/smoke.sh IMAGE`.

## Remote access

The dashboard has no login of its own. To reach it from other devices on your tailnet without an SSH tunnel, turn
on the `remote` profile. Tailscale Serve then answers `https://cipool.example.ts.net` on the tailnet only (never
the public internet), and `oauth2-proxy` lets in only the Google accounts you list.

1. In the Tailscale admin console, turn on MagicDNS and **HTTPS Certificates** (DNS page).
2. In Google Cloud, under **APIs & Services → Credentials**, create an **OAuth client ID** of type *Web
   application*. Add the authorized redirect URI `https://cipool.example.ts.net/oauth2/callback`, with your
   controller's tailnet name in place of `cipool.example.ts.net` (`CIPOOL_TS_HOSTNAME` plus your tailnet's DNS
   name).
3. Add three files to the private directory, then seed again:

   ```
   oauth/google-client-secret   the OAuth client's secret
   oauth/cookie-secret          python3 -c 'import secrets; print(secrets.token_urlsafe(24))'
   oauth/allowed-emails         the Google addresses allowed in, one per line
   ```

4. Add to the env file and start the profile:

   ```sh
   CIPOOL_TS_SERVE=dashboard
   CIPOOL_DASHBOARD_URL=https://cipool.example.ts.net
   CIPOOL_GOOGLE_CLIENT_ID=CLIENT-ID.apps.googleusercontent.com
   ```

   `docker compose --env-file $E --profile remote up -d`

Worker history records the single `X-Forwarded-Email` supplied by the sign-in proxy on the configured public
origin. Keep user header forwarding enabled and have the proxy replace client-supplied identity headers.
The controller uses this address only for attribution. Dashboard readers can see it in the state API.

The proxy admits only the addresses in `allowed-emails`; it never admits a whole domain. `oauth2-proxy` is the
authentication: Serve forwards tailnet requests only to it, and the dashboard still listens only on the shared
loopback, so remote clients cannot reach it directly. Processes on that loopback (the containers in this stack)
remain trusted, as before. The dashboard accepts `CIPOOL_DASHBOARD_URL` as its public host and origin so that
signed-in browser requests pass its CSRF checks, and uses it to build the GitHub App callback; those headers are not
themselves a login. Keep the callback query out of proxy request logs. To
turn remote access off, set `CIPOOL_TS_SERVE=off` (or remove the line), then run
`docker compose --env-file $E stop auth` and `docker compose --env-file $E up -d`, which recreates `tailscale`
without Serve. The SSH tunnel keeps working either way.

## Tailscale auth key

Create a key under **Settings → Keys** in the Tailscale admin console. Turn off **Reusable** and **Ephemeral**.
Turn on **Pre-approved** if device approval is enabled. A one-day expiry is enough: the key is used once, and the
node identity is kept in the `ts-state` volume after that. Choose one of these:

- **Untagged.** The controller joins as one of your devices. No policy change is needed beyond the SSH rule
  below.
- **Tagged.** Add `tag:cipool` under `tagOwners` and create the key with that tag. You can then grant the
  controller node alone access instead of all your devices. Existing machines do not need new tags or names.

## Workers

Run the bootstrap once on each worker. It creates a dedicated `cipool` login with Docker access and installs the
controller's public key with `restrict`. When the controller is on a tailnet, the key only works from tailnet
addresses. Get the script from the dashboard (**Workers → Add worker → Prepare the worker**), from
`GET /api/v1/worker-bootstrap?os=linux|macos`, or with `cipool worker bootstrap --os linux|macos`. Run it again
to rotate the key.

- **Linux:** run `sudo sh cipool-worker.sh`. The `docker` group is root-equivalent on that host. Use it on hosts
  dedicated to CI. On hosts that run other services, use [rootless mode](#rootless-docker-workers) instead.
- **macOS:** Docker on a Mac runs inside a VM, and a dedicated login should not share your own colima socket,
  so the script creates a hidden `cipool` user with its own colima VM, started at boot by launchd. Set the VM's
  size with `CIPOOL_WORKER_CPUS`, `CIPOOL_WORKER_MEMORY_GIB` and `CIPOOL_WORKER_DISK_GIB`. It needs Remote Login.
  The VM uses memory and disk all the time, so prefer Linux workers.

Before you trust a worker, compare its host key with the fingerprint the bootstrap printed. Scan from inside
the controller so the check uses the same network path. Then add the entry to `ssh/known_hosts` and run the
seed again:

```sh
docker compose --env-file $E exec -T cipool ssh-keyscan -t ed25519 WORKER_DNS_NAME | ssh-keygen -lf -
```

### Choose a worker runtime

CIPool runs the container CLI as the worker login, locally or over SSH. Docker follows that login's Docker context
and environment. Select the intended context before connecting the worker. This covers Linux Docker Engine,
Docker-backed Colima, and Docker Desktop. The Workers page and `cipool machines` report the runtime after a probe.
Docker Desktop is identified from the daemon's OS description. Colima is identified from the default profile
hostname or a hostname beginning with `colima-`. A custom VM hostname can show up as Docker.

A new worker with no `docker` command tries `podman`. A failed Docker connection keeps Docker as the target.
Once CIPool identifies a working runtime, it stores the engine choice for later launch, list, cleanup, and
maintenance operations. If both CLIs are installed and you want Podman, select it explicitly on a disabled worker:

```sh
cipool machine WORKER --container-engine podman
```

To change the engine or Docker context on an existing worker, drain it, wait for tracked runners to leave, and
review the old engine's inventory before selecting the new one. Run **Check connection** on the new configuration
before resuming. `--container-engine docker` selects the Docker CLI again.

For a Podman worker, provision the dedicated SSH login and pin its host key as usual. Install Podman for that
login. Rootless Podman needs subuid/subgid mappings and a delegated cgroup v2 session with CPU, memory and
PID controllers to run with CIPool's resource limits. Test this as the actual worker login. A successful connection
check establishes CLI access. A limited local container smoke test establishes that the login can start a container.
The supplied Linux and macOS bootstrap scripts provision Docker. Controller Compose deployment uses Docker Compose.
Docker-socket-dependent GitHub workflow jobs require separate setup and verification.

### Size a Docker worker for placement

With `[placement] enabled = true`, a Docker or Podman worker takes a job only when its latest sample has room for
one more runner plus the reserve: free CPU of at least `cpus_per_runner + reserve_cpus`, and enough memory for every
active runner and the new one at `memory_mib_per_runner` each, what the host's other services use now, and
`reserve_memory_mib`. Kubernetes workers are not sampled and use slots. A host that
also runs a controller, desktop tools or other services can be online and healthy yet never take a job. Queued jobs
then show "No compatible worker has enough CPU and memory" on the dashboard's Queue page, and the Workers page shows
the worker's available memory.
When an enabled worker has no room, its Workers row says so: for example "Not enough room for a runner: 1.7 GiB memory
free after a 1.0 GiB reserve; a runner needs 3.0 GiB". While runners are active it also names the memory they may still
use. Free memory on the host, or lower what this worker keeps free.
Under **Worker settings**, **Keep CPU free** and **Keep memory free** take a fixed amount (`0.5` CPUs, `2048` MiB) or a
percentage of the machine (`25%`, at most 90%). Empty uses the `[placement]` reserve. The CLI equivalent is
`cipool machine NAME --reserve-cpus 0.5 --reserve-memory 20%`. A percentage applies to the latest sample's total. The
reserve protects the host's other services, so lower it only as far as they can spare. Lowering
`memory_mib_per_runner` instead lowers every runner's memory cap, which large builds may not fit. Without placement, a
busy host can run out of memory: the kernel then kills jobs, and GitHub reports the runner as having lost communication.

Each runner is counted at the CPU and memory limits it was started with, stored with it; one started by an older version
counts at today's size. Placement checks memory only when it starts a runner, but it sets each active runner's full limit aside, so a job that
grows later stays within what was planned for it. For example, a 7 GiB host whose services use 2 GiB fits one 3 GiB
runner with a 1 GiB reserve, not two, even while the first job is still small. The reserve must cover growth of the
other services after the check. To tell runners from other services, each sample reads the process memory and in-memory
files of CIPool's own containers from cgroup v2. Where that is not possible (macOS, a Docker engine in a virtual machine,
cgroup v1, or a rootless engine without the memory controller), the use of active runners counts as other use on top of
their full limits, so such a worker takes a further job later than it could, never earlier.
The runners are read just before and just after the host, about a second apart, and the lower figure counts. A running
job that frees gigabytes and takes them back within that second can still make the worker look freer than it is.
Do not count swap: on a real worker, two 3 GiB jobs pushed the host into swap until it stopped answering SSH.

### Rootless Docker workers

On a Linux host that runs other services, run the bootstrap with `sudo CIPOOL_ROOTLESS=1 sh cipool-worker.sh`.
The `cipool` login then gets its own rootless Docker daemon and is never added to the `docker` group, so runner
containers and the controller's key cannot reach the system daemon or other services' containers. Without
`CIPOOL_ROOTLESS=1` (or with `0`) the script behaves exactly as before.

Before changing anything, the script checks the following and stops with a message naming the missing piece:

- `newuidmap` and `newgidmap` (the `uidmap` package), `dockerd-rootless-setuptool.sh` and `rootlesskit` (Docker's
  `docker-ce-rootless-extras` package), and `slirp4netns` or `pasta` for networking;
- systemd (`systemctl`, `loginctl`), because the daemon runs as a systemd user service kept alive by lingering;
- cgroup v2 mounted at `/sys/fs/cgroup`, so `--memory`, `--cpus` and `--pids-limit` still apply;
- unprivileged user namespaces enabled, and on Ubuntu 24.04 and later an AppArmor profile for `rootlesskit` when
  `kernel.apparmor_restrict_unprivileged_userns` is 1 (`dockerd-rootless-setuptool.sh check` prints one);
- a range of at least 65536 IDs for `cipool` in both `/etc/subuid` and `/etc/subgid`. The script suggests a free
  range but does not edit these files: an overlapping range would let two users share IDs. On a new host, add the
  range before the first run. The check matches the name, so the line can exist before `cipool` is created;
- no `cipool=1` containers on the system daemon. Drain the worker before converting it.

Then it adds a systemd drop-in for the worker's user manager that delegates the `cpu cpuset io memory pids`
controllers, runs `dockerd-rootless-setuptool.sh install` as `cipool`, enables `docker.service` for that user and
creates the Docker CLI context `cipool-rootless` pointing at `unix:///run/user/UID/docker.sock`, and makes it the
current context. The controller needs no setting: it runs plain `docker` over SSH, and the CLI follows that
context. Nothing is recorded per worker on the controller, and **Register and check** works unchanged. Running
the script again is safe: it skips the install and the drop-in when they are in place, updates the context and
rotates the key as before. Converting a worker that was set up without rootless mode removes `cipool` from the
`docker` group.

What rootless mode changes:

- **Networking.** Container traffic goes through a user-mode network stack (`slirp4netns` or `pasta`), which is
  slower than the system bridge for large downloads. Runner containers publish no ports, so rootlesskit's port
  driver does not matter. Containers cannot reach the host's loopback services. ICMP `ping` inside jobs needs
  `net.ipv4.ping_group_range` to include the worker's IDs.
- **DNS.** On a host that uses `systemd-resolved`, containers get the upstream resolver, often the LAN router. If you
  block private addresses for the `cipool` login, every lookup in a job then fails although the image pull works. As
  `cipool`, add `"dns": ["1.1.1.1", "1.0.0.1"]` (or other public resolvers) to `~/.config/docker/daemon.json`, keeping
  any existing keys. With the worker drained, restart its daemon:
  `sudo -u cipool -H env XDG_RUNTIME_DIR=/run/user/$(id -u cipool) systemctl --user restart docker`.
- **Storage.** Images and containers live under `~cipool/.local/share/docker`, separate from the system daemon,
  so the runner image is pulled again (`cipool maintain --apply` pulls into the rootless store). `overlay2` needs
  kernel 5.11 or later (or a distribution backport); older kernels need `fuse-overlayfs`, otherwise Docker falls
  back to the slow `vfs` driver and the script warns. Keep enough disk in the worker's home.
- **Runner container.** No change: the image already runs as a non-root UID with `--cap-drop ALL` and
  `no-new-privileges`, and gets no Docker socket. Its UID maps into `cipool`'s subordinate range on the host.
- **Maintenance target.** While live or tracking runners, CIPool checks the approved socket, daemon ID and
  rootless mode before Docker maintenance commands. In dry mode after drain, verify the worker login's
  selected Docker context before running `cipool maintain --apply`.
- **Disk reporting.** `cipool maintain` still reports `df -h /`; if the worker's home is on another filesystem,
  that figure is not the rootless store's.

To go back to the system daemon, drain the worker, then as `cipool` run
`systemctl --user disable --now docker.service` and `docker context use default`, and run the bootstrap without
`CIPOOL_ROOTLESS`. The default path does not reset the CLI context.

To confirm a worker is rootless, run `cipool machines` after its next probe. The `docker` column shows `rootless`, and after a switch back to the default path it shows `rootful` once the worker's Docker context points at the system daemon.

The rootless bootstrap has run on one real host, Ubuntu 26.04 on amd64 ([evidence](ROADMAP.md#first-amd64-worker-2026-12-23)). Other
distributions are covered by simulated tests only (fake commands and files).

### Workers that run Tailscale SSH

If a worker runs `tailscale up --ssh`, Tailscale answers port 22 on its tailnet address and checks the tailnet
policy instead of `authorized_keys`. The connection check then reports that the SSH login failed. Add an SSH rule
that lets the controller log in as `cipool`. Use `accept`, because `check` asks for a browser sign-in that a
controller cannot complete:

```json
"ssh": [
  { "action": "accept", "src": ["group:cipool-operators"], "dst": ["autogroup:self"], "users": ["cipool"] }
]
```

Define `group:cipool-operators` under `groups` and list only the users who run the controller. Do not use
`autogroup:member`: it lets every tailnet member log in as `cipool`, which has root-equivalent Docker access on a
rootful worker.

With a tagged controller, `autogroup:self` does not apply: Tailscale allows it as a destination only when every
source is a user or group. Tag the workers too, for example `tag:cipool-worker` under `tagOwners`, and add
`{ "action": "accept", "src": ["tag:cipool"], "dst": ["tag:cipool-worker"], "users": ["cipool"] }`.
Each SSH rule also needs a grant to TCP port 22, and tagged workers with an untagged controller need a rule of their
own ([Tailscale setup](guides/tailscale.md#workers-that-run-tailscale-ssh)). Tailscale SSH skips
`authorized_keys`, so its `restrict` and `from=` options do not apply on those workers.

## Health and restart

The `cipool` service has a Docker health check: every 30 seconds it requests `/healthz` from inside the
container, with a 5-second timeout, 3 retries and a 60-second start period. `/healthz` returns 503 when a service
loop has failed or not reported for three of its intervals, so `docker compose ps` shows the controller as
unhealthy. Docker does not restart unhealthy containers; the check is for visibility only.

Restarts come from the controller itself. A watchdog thread checks the discovery, dispatch and router loops
every 30 seconds. If one cycle has been running for more than 15 minutes, it prints the loop name to stderr and
exits with status 3, and `restart: unless-stopped` starts a new container (`Restart=always` does the same for
the systemd unit). A cycle that fails with an error is not a hang: it raises a `service-error` alert and the loop
carries on.

There is no autoheal sidecar that restarts unhealthy containers, because it would need the Docker socket mounted
into a container, which gives it control of the host's Docker daemon. That is more privilege than this feature
warrants.

The health check and the watchdog are covered by simulated tests only. Neither has been exercised on a real host.

### Stopping

On SIGTERM (`docker compose stop`, `systemctl stop`, a Kubernetes pod deletion) or Ctrl-C the controller drains
before it exits:

1. It stops serving the dashboard. A dashboard change that had already reached the controller gets `503`
   ("controller is stopping") and changes nothing.
2. No discovery, dispatch or router cycle starts.
3. A cycle that is running carries on, but starts no new `CI_RUNNER` write, runner launch, runner reap or
   automatic unblock. A launch that already has its just-in-time configuration starts no container; its row stays
   `stopping` if the launch code reaches its shutdown check. If the process exits while waiting for GitHub,
   the reservation can stay `starting`. Reap may wait for the normal spawn grace after restart.
4. It waits up to `stop_grace_s` seconds (default 20, 0 to 600) for running cycles to finish, then exits. If a
   cycle is still running, it prints the loop's name to stderr. A second SIGTERM or Ctrl-C ends the wait at once.

A request that was already sent to GitHub or Docker when the signal arrived can still complete; a `CI_RUNNER` write
on the wire can land after the controller has exited. Reads continue until the cycle ends, so a long ledger scan is
usually cut off by the grace period rather than finished; nothing is lost, because finished jobs are already in
SQLite and the next start resumes the scan.

Each supervisor sends SIGKILL after its own stop timeout, so keep that timeout above `stop_grace_s`. The shipped
files allow 30 seconds: `stop_grace_period: 30s` in `compose.yaml`, `TimeoutStopSec=30` in `cipool.service` and
`terminationGracePeriodSeconds: 30` in the Kubernetes Deployment. A plain `docker stop` waits only 10 seconds; use
`docker stop -t 30`. If you raise `stop_grace_s`, raise these too.

Attached launch clients run in their own session. The shipped supervisors end them with the controller: systemd
signals the whole control group, and stopping the container or pod ends every process in it. A controller run in a
terminal is different: Ctrl-C does not reach its launch clients, which keep running. A client that then hangs keeps
its runner's slot reserved, because neither the next controller nor `cipool unblock --force` can confirm that another
process's client has ended. The CLI's refusal names the client's process group. On the controller host:

1. Check that the group is still the launch: `ps -o pid,pgid,command -A | awk -v g=PID '$2 == g'`. What it lists
   depends on the worker. For a local worker, the launch shell and its runtime client (`docker` or `podman`) for that
   runner. For a Kubernetes worker, `kubectl run` with the runner's name. For an SSH worker, often only the local `ssh`
   client: the launch shell and `docker` or `podman` run on the worker, not here. Check that its destination is that
   worker and that its command names the runner. If nothing is listed, the client has already exited; skip to step 4.
   If what is listed does not match, do not signal the group.
2. Send `kill -TERM -- -PID`, then wait about 10 seconds (the controller's own forced stop waits the same).
3. Run the check from step 1 again. Only if the same launch processes are still listed, send `kill -KILL -- -PID`.
4. Confirm the group is gone: `kill -0 -- -PID` must report no such process. If the group still exists but step 1
   no longer lists this runner's launch, you cannot tell from that alone whether another process of the original
   launch is still in it or the number now belongs to an unrelated group. Do not signal it. Treat the launch as
   unresolved until you have confirmed that none of the group's members belongs to it, for example from their
   commands, parents and start times (`ps -o pid,pgid,ppid,lstart,command -A | awk -v g=PID '$2 == g'`). The CLI
   cannot settle this for you: it rechecks only the recorded client's PID and start time, not the rest of the group.
   Run the unblock again once the group is gone or confirmed unrelated; it reports any remaining settling window.

The runtime may still create the runner after the client ends. If no controller has recorded the client's exit, the
CLI opens one more launch window (`spawn_grace_s` × 2) from when it first sees the client gone and keeps the slot
reserved until it ends; the refusal gives the remaining seconds. Run the unblock again after that window. There is no
window to wait for once GitHub has reported this runner's job completed and the controller has recorded it: the runner
was created, so nothing can appear late. The launch client must still have ended, and the slot is released only once
the runtime confirms the container or pod is gone.

The drain is covered by simulated tests (real threads, fake GitHub and shell). It has not been exercised under a
real supervisor.

## Runner image

Live mode needs a runner image. cipool builds its default one from `runner/`: GitHub's official runner image
(`ghcr.io/actions/actions-runner`, pinned in `runner/Dockerfile` by version tag and multi-arch digest) plus one
file, `/usr/local/bin/cipool-runner`. Nothing else is added or removed.

### How it takes the JIT config

The controller starts each runner with `docker run -i --rm ... --entrypoint /usr/local/bin/cipool-runner IMAGE@DIGEST`
and writes the just-in-time config to its stdin as one line. `cipool-runner`:

1. refuses to run as root;
2. reads one line and fails closed (exit 64, with a message that never repeats the input) if it is missing, empty,
   longer than 64 KiB, or contains anything but base64 characters, so whitespace, a carriage return or a second
   token is rejected. It also exits when no complete line arrives within 180 seconds (`CIPOOL_JIT_WAIT_S`), for example
   because the controller stopped after creating the container, so an unused runner does not keep the worker's slot;
3. starts `bin/Runner.Listener run` as a child, with stdin closed and `ACTIONS_RUNNER_INPUT_JITCONFIG` set only in
   that child's environment;
4. passes a stop signal on to the listener, waits for it, prints one line with the container's
   [CPU and memory use](#measured-use), and exits with the listener's status.

The runner reads any command-line option from an `ACTIONS_RUNNER_INPUT_<OPTION>` variable and removes it from its
environment before it starts job processes (`src/Runner.Listener/CommandSettings.cs` in `actions/runner`). The
config never appears in a process's arguments (which any user on the worker can read with `ps`) or in the container
definition (`docker inspect`), as it would with `--jitconfig` or `docker run -e`. The wrapper starts the listener
directly instead of through `run.sh`, and stays alive itself without the config in its environment; the cost is that
the runner's restart-after-self-update loop is not used, and the container exits instead (rebuild the image to update).

What is still exposed, and to whom:

- The kernel keeps the listener's starting environment in `/proc/<pid>/environ`, readable by the same UID and by
  root. Job steps run as that same UID in the same container, so workflow code can read the config. On GitHub-hosted
  runners job code can read the runner's credentials too; cipool's answer is the same: pool only trusted workflows.
- The listener writes the decoded config (`.runner`, `.credentials`, `.credentials_rsaparams`) under
  `/home/runner`. In the image those three names are symlinks into `/home/runner/.cipool/`, which is in the
  container's writable layer by default, or a private scratch mount with [`read_only_root`](#read-only-root-filesystem). `--rm`
  deletes it with the container. The config registers one ephemeral runner for one job and is worthless after that
  job.
- Root on the worker can read everything above; the worker is trusted.

### Measured use

When the listener ends, `cipool-runner` reads the container's own cgroup v2 counters and prints one line to stdout. The
listener's own output goes to stderr. The controller keeps the last 4 KiB of stdout in memory, reads the line and stores
the figures in the `runner_measurements` table, one row per runner:

| Column | Meaning |
| --- | --- |
| `runner`, `repo`, `machine`, `arch`, `ended_at` | Which runner, where it ran and when it ended. `runner` matches `runner_name` in `jobs` |
| `workspace` | `memory` when the workspace is in memory (`read_only_root`, unless Docker or a Kubernetes worker sets `scratch_medium = "disk"`), otherwise `disk` |
| `memory_limit`, `cpu_limit_milli` | Limits in bytes and thousandths of a CPU. 0 means no limit |
| `memory_peak` | Highest memory use in bytes, including page cache the kernel could have reclaimed. Needs Linux 5.19 or later |
| `memory_shmem` | In-memory files when the job ended, in bytes: an in-memory workspace, `/tmp` and shared memory |
| `cpu_usec`, `throttled_usec` | CPU time used, and time held back by the CPU limit, in microseconds |
| `oom_kills` | Processes the kernel killed at the memory limit |
| `memory_stall_usec` | Time at least one process waited for memory, in microseconds (`some` in `memory.pressure`). Needs pressure information enabled in the worker's kernel |
| `memory_limit_hits` | How often memory use reached the limit and the kernel had to reclaim some (`max` in `memory.events`). A job that only fills the page cache also counts here |
| `swap_peak` | Highest swap use in bytes, on top of `memory_peak`. Needs Linux 6.5 or later |

`cipool sizing` and **Recommendations → Measured use** show them per job ([job sizing](SIZING.md#measured-use-per-job)).
By default nothing uses them to place jobs. With [sizes](SIZING.md#sizes-and-worker-rules) enabled, they help choose
between the two configured sizes. They are kept as long as the job history. To read them directly, run this against
the controller's database:

```sql
SELECT j.repo, j.job_name, m.machine, m.memory_peak / 1048576 AS peak_mib, m.cpu_usec / 1000000 AS cpu_s
FROM jobs j JOIN runner_measurements m ON m.runner = j.runner_name AND m.repo = j.repo;
```

The last three figures need a runner image built from `104aa29` or later; an older image leaves them `NULL`. Docker lets a
runner swap as much again as its memory limit when the worker has swap, so a 1 GiB runner can use 2 GiB in total.

A figure the runner could not read is `NULL`, and a runner that reported nothing has no row; neither is ever stored as
zero. That happens when the whole container is killed, when the controller restarts or loses its connection to the
runner before the job ends, on cgroup v1, and with a runner image built before this feature. A job can write to the same
stream and forge a line, so treat the figures as sizing advice, never as a security input.

### Build, publish and pin

`.github/workflows/runner-image.yml` builds `linux/amd64` and `linux/arm64` on pull requests that touch `runner/`,
and runs the smoke test on each. On manual runs from `main`, it pushes
`ghcr.io/OWNER/REPOSITORY-runner` (tags `RUNNER_VERSION` and `RUNNER_VERSION-<commit>`) with buildx SLSA provenance
(`mode=max`) and an SBOM, adds a GitHub artifact attestation, and prints the pushed digest and the config to paste in
the job summary. It publishes to the repository's own package (for example `cipool-public-runner`) with `GITHUB_TOKEN`,
so it never needs write access to a package another repository created. A weekly run compares `RUNNER_VERSION` with the latest `actions/runner` release and fails when the
image is behind.

Verify the attestation and pin the image by digest before deploying it.

Pin the digest from the job summary in the controller's config. Tags are never used:

```toml
[runner]
image = "ghcr.io/OWNER/REPOSITORY-runner@sha256:DIGEST"
entrypoint = "/usr/local/bin/cipool-runner"
uid = 1001   # the image's `runner` user; must match, or the runner cannot write its home
gid = 1001
max_job_seconds = 432000 # default: five days; starts at GitHub's job start
```

The controller persists the GitHub job start and deadline. On expiry it force-removes the runner before
deregistering it. A worker outage leaves the slot reserved and raises a deadline alert with recovery steps. This
controller-driven cleanup is separate from startup grace and controller shutdown drain; real Docker/Podman host
behavior has not been verified.

There are two clocks. The controller deadline starts when GitHub records the job start and CIPool observes it. An
optional worker lifetime watchdog starts when the container launches and removes it after `max_job_seconds` plus
`worker_lifetime_grace_seconds` (900 by default). It is off by default (`worker_lifetime_watchdog = true` enables it).
Because it starts at launch, it can stop a job earlier than the controller deadline if the job waited for assignment.
Each removal is retried until the runtime confirms the container absent. After the launch command ends, the watchdog
keeps reading the runtime and stands down only once the container has been absent for the controller's launch window
(`spawn_grace_s` × 2) plus one poll interval (5 s), so a container the runtime creates late still gets its deadline.
A removal restarts that absence count, so only reads taken after the deadline removal count toward stand-down.
The two windows run on separate clocks. The watchdog's starts when the launch shell ends on the worker. The
controller's starts when it sees its local launch client exit, and is dated from that exit; over SSH this can be later
than the worker's view, which the extra poll is meant to cover (unverified over real SSH). Do not treat them as one
shared expiry. Every runtime call it makes is bounded by `timeout -k 5 30` when the worker's `timeout` accepts those flags
(coreutils does; a BusyBox build without `-k` falls back, and BusyBox is unverified), or else by `perl`; on a worker with
neither, the launch is refused before anything starts and the worker shows an error naming the missing tools. The
deadline is read from the worker's clock (`date +%s`, which GNU, BSD and BusyBox `date` print), not from a timer
process, so a wall-clock step on the worker moves it by the size of the step. A worker whose `date` cannot print epoch
seconds is refused at launch the same way (its stderr names `date`; the controller shows the bounding-tool message).
Whether it outlives the controller depends on how the controller stops. On a local worker, the shipped supervisors
(systemd, Compose, Kubernetes) end the launch client, and the watchdog with it. A terminal controller stopped with
Ctrl-C leaves both running ([stopping](#stopping)). An operator's forced unblock signals the launch client's process
group. Where `perl` works, the watchdog first moves to its own process group and survives that stop.
The launch waits for the watchdog to signal readiness after setting its deadline. The readiness read uses the same
30-second timeout as runtime calls. A failed process group setup, closed pipe or timed-out read prevents the runtime launch. On a worker with
a usable `timeout -k` but no `perl`, nothing can move it, so the forced stop ends the watchdog too: a container the
runtime creates after that stop gets no worker-side deadline and depends on controller cleanup (the slot stays
reserved for a fresh launch window and a later reap removes it). Install `perl` on such a worker if that matters. On
an SSH worker, the watchdog ignores the dropped session's SIGHUP and keeps running. It is a partial bound, not a
guaranteed deadline, and it is unverified on real workers.

To check what you are pinning: `docker buildx imagetools inspect ghcr.io/OWNER/REPOSITORY-runner@sha256:DIGEST`
(platforms, provenance, SBOM) and `gh attestation verify
oci://ghcr.io/OWNER/REPOSITORY-runner@sha256:DIGEST --owner OWNER`.

To build and test it locally:

```sh
docker build -t cipool-runner:local runner
docker build --target smoke -t cipool-runner:smoke runner
sh runner/test/smoke.sh cipool-runner:smoke
```

The `smoke` target swaps the runner listener for `runner/test/stub-listener.sh`. The smoke test starts it with the
controller's flags, a fake config on stdin and no network, and checks that the config arrived in
`ACTIONS_RUNNER_INPUT_JITCONFIG`, is in no process's arguments, is not in `docker inspect` or the host's `ps`, that
the process is uid 1001, that the usage line is correct, that a stop signal reaches the listener, that bad input fails closed, and that a runner whose stdin stays silent exits by itself. It runs the valid case with a writable root and with both memory and disk scratch under the [`read_only_root`](#read-only-root-filesystem) flags, where it also checks that the root is read-only and the
state files, `/tmp`, `_work`, `_diag` and `HOME` are writable. It needs no GitHub token.

### Pulling from GHCR

A package published from a private repository is private. Workers then need pull credentials: as the `cipool` login
on each worker, `docker login ghcr.io` with a token that has only `read:packages`. In rootless mode that is the
rootless daemon's login, and `cipool maintain --apply` pulls into that store. The other option is to make the
package public, which publishes the image but not the repository. Which one to use is the owner's decision; until
then, pulling the default image on a worker needs that login.

### What the image does not have

The official runner image is minimal, unlike GitHub's hosted `ubuntu-latest`. It is Ubuntu 24.04 with `git`, `curl`,
`jq`, `unzip`, `python3` and the Docker CLI. There is no Node.js outside the runner's own, no compilers or `make`,
and no language toolchains.

- `sudo` is installed but cannot work: cipool runs containers with `no-new-privileges`, so `sudo apt-get install`
  fails. Use setup actions that download into the tool cache (`actions/setup-node`, `actions/setup-python`, ...).
- There is no Docker socket, so `container:` jobs, `services:`, Docker container actions and `docker build` fail.
- Workflows that need more tools need setup steps or a fuller image. A custom image must keep the same entrypoint
  contract and include `timeout` and an `env` that accepts `--default-signal` (GNU coreutils
  8.31 or later, not BusyBox); without it the runner never starts. Each one needs the owner's approval.

## Runner hardening

Two opt-in `[runner]` settings tighten what a job can do on a worker. Both are off by default, and the `docker run`
command is then exactly what it was before they existed (a test pins it). They apply to every Docker worker; the
Kubernetes equivalents are in [KUBERNETES.md](KUBERNETES.md#runner-hardening). Turn them on in dry run, then run a
canary job before relying on them.

```toml
[runner]
read_only_root = true     # default false
scratch_medium = "memory" # Docker. Set to "disk" for anonymous volumes
tmpfs_size = "1g"         # each memory mount's cap; 1m to 64g; needs read_only_root
network = "cipool-egress" # an operator-created Docker network; default: Docker's bridge
```

`[runner]` rejects keys it does not know, so a typo is refused instead of being ignored.

### Read-only root filesystem

`read_only_root = true` adds `--read-only`, sets `HOME=/home/runner/_home`, and by default mounts a tmpfs, capped at
`tmpfs_size` (default `1g`) and mounted `exec,nosuid,nodev`, at each path the runner and typical jobs write:

| Path | Why it must be writable |
|---|---|
| `/tmp` | `mktemp`, compilers and most tools (mode 1777) |
| `/home/runner/_work` | the workspace, plus `_temp` (`RUNNER_TEMP`, step scripts), `_actions` (downloaded actions) and `_tool` (the tool cache that `actions/setup-*` install into) |
| `/home/runner/_diag` | the listener's and worker's logs |
| `/home/runner/_home` | `HOME`: `~/.cache`, `~/.npm`, `~/.gitconfig` and similar |
| `/home/runner/.cipool` | the decoded JIT config, written through the `.runner`, `.credentials` and `.credentials_rsaparams` symlinks |

The runner paths are owned by `[runner] uid`/`gid` with mode 0700. Everything else, including `bin/` and
`externals/` (the runner and its Node.js), cannot be written, so a job cannot replace the runner, plant a file in a
system path, or leave anything in the image's layers.

The listener writes its config into its own install directory, and a mount over `/home/runner` would hide the
runner itself, so the image makes those three files symlinks into `.cipool/` (see `runner/Dockerfile`). **It needs a
runner image built from this version or later**; with an older image the listener fails at startup with
"Read-only file system" and the job falls back after the spawn alert.

In a private [label check](SIZING.md#github-label-check-2026-12-30) with runner 2.339.1, GitHub recorded
success before the listener exited with code 2. On the re-run, the listener tried to delete the
`/home/runner/.credentials` symlink during local cleanup. The target is writable, but the directory holding
the symlink is read-only. The disposable container and its tmpfs were removed and no registration remained.
Check the GitHub job conclusion and cleanup separately. A startup error before assignment is a different failure.

For Docker, set `[runner] scratch_medium = "disk"` with `read_only_root = true` to move all five paths to
fresh anonymous volumes. Docker copies directory contents, ownership and permissions from the image.
Use an image with empty scratch directories, mode 1777 on `/tmp` and mode 0700 on the four runner directories
owned by the configured UID and GID. Verify your pinned image before switching. The runner image in this
revision sets those modes for UID and GID 1001. Other IDs require a matching custom image. In disk mode, routing and dispatch exclude Podman workers. Kubernetes keeps its per-worker setting.

**Disk has no per-mount cap.** Docker ignores `tmpfs_size` for these volumes. Monitor free space on the
Docker data filesystem and protect it like the runner host. Checkout data and decoded credentials can reach
disk. Docker removes anonymous volumes on normal runner exit (`--rm`) and when the controller or watchdog
removes the runner container (`rm -f -v`). Shutting down the controller alone can leave active runners
and their volumes in place.
A daemon failure can leave data behind. Check for orphaned volumes after recovery before reusing the worker.

What it costs and what breaks:

- **tmpfs is memory.** What jobs write to these paths counts against the container's memory limit (`memory`, or
  the placement budget), and each mount can grow to `tmpfs_size`. A large checkout or build output can hit either
  limit: the write fails with "No space left on device", or the container is killed for memory. Raise `memory` and
  `tmpfs_size` together.
- **Writes anywhere else fail:** `/var/tmp`, `/opt`, `/usr/local`, `/etc`. Tools that install outside the tool cache
  or `HOME`, and anything that patches the image at run time, break. `sudo apt-get install` already fails
  (`no-new-privileges`).
- `HOME` is no longer `/home/runner`. Workflows that hard-code that path break.
- If GitHub asks the listener to migrate its credentials during a job, it writes `.runner_migrated` and
  `.credentials_migrated` next to `.runner`. That write would fail. CIPool has not seen it happen with one-job
  runners, and it is unverified.

### Egress: attach runners to your own network

`network = "<name>"` adds `--network <name>`, so runners join a Docker network you created instead of the default
bridge. That gives your host firewall an interface to filter on. **CIPool does not create the network or manage
firewall rules.** Create both on every Docker worker, with the same network name. If the network is missing on a
worker, launches there fail and raise the spawn alert. `host` is refused, because jobs would share the worker's
network stack. Names with `:` (`container:<id>`) are refused too. `none` is accepted when you set it explicitly,
but a runner with no network cannot reach GitHub, so every job on it fails. Use it only for offline checks like the
one in [Verification status](#verification-status). Kubernetes workers ignore this setting.

What a runner needs ([Self-hosted runners reference, "Communication"](https://docs.github.com/en/actions/reference/runners/self-hosted-runners),
read 2026-12-01): outbound HTTPS on TCP 443 to `github.com`, `api.github.com` and `*.actions.githubusercontent.com`
for its own work, plus `codeload.github.com` (downloading actions), `results-receiver.actions.githubusercontent.com`
and `*.blob.core.windows.net` (logs, summaries, artifacts and caches). `ghcr.io` and `*.pkg.github.com` are needed
only for GitHub Packages, and the Git LFS hosts only for LFS. It also needs DNS. Nothing listens inbound.

Allowing by IP address does not fit those needs. The `actions` ranges in [`https://api.github.com/meta`](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/about-githubs-ip-addresses)
are the shared addresses of *GitHub-hosted* runners, not the places a self-hosted runner connects to. Artifacts and
caches go to Azure Blob Storage. GitHub says it does "not recommend allowing by IP address" and changes its
addresses from time to time (same page, read 2026-12-01). The example below therefore limits runners to DNS and
HTTPS, and keeps them away from private, tailnet and link-local addresses, which covers the worker's LAN, the
controller, other tailnet nodes and cloud metadata endpoints. Services on the worker itself are a separate case:
traffic from a container to any of the host's own addresses (the bridge gateway, the LAN or public address, the
tailnet address) is delivered locally through the `INPUT` hook, not forwarded, so forwarding rules alone leave
them reachable. The examples therefore add input rules for the runner bridge. Filtering by host name needs an HTTPS proxy with a
domain allow-list. Runners would have to use that proxy (`HTTPS_PROXY`, so a custom image), or a transparent
filter. CIPool has no proxy setting today (see the roadmap).

Create the network with a fixed bridge name, and with inter-container traffic off so concurrent jobs cannot reach
each other:

```sh
docker network create --driver bridge \
  --opt com.docker.network.bridge.name=cipool0 \
  --opt com.docker.network.bridge.enable_icc=false \
  cipool-egress
```

Then filter what leaves `cipool0`. With Docker's iptables backend, use the `DOCKER-USER` chain, which Docker leaves
to you and evaluates before its own forwarding rules. Set `RESOLVER` to the DNS server the containers use (by
default, the one in the host's `/etc/resolv.conf`). Run as root, and persist the rules with your distribution's
tool:

```sh
RESOLVER=192.0.2.53   # example address; use your resolver
iptables -N CIPOOL-EGRESS
iptables -A CIPOOL-EGRESS -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
iptables -A CIPOOL-EGRESS -d "$RESOLVER" -p udp --dport 53 -j RETURN
iptables -A CIPOOL-EGRESS -d "$RESOLVER" -p tcp --dport 53 -j RETURN
for net in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16; do  # reserved ranges are excluded (dropped); hygiene: allow
  iptables -A CIPOOL-EGRESS -d "$net" -j DROP
done
iptables -A CIPOOL-EGRESS -p tcp --dport 443 -j RETURN
iptables -A CIPOOL-EGRESS -j DROP
iptables -I DOCKER-USER -i cipool0 -j CIPOOL-EGRESS

# Traffic to the worker's own addresses arrives on INPUT, which DOCKER-USER never sees.
iptables -N CIPOOL-HOST
iptables -A CIPOOL-HOST -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
# Only if $RESOLVER is an address of this host (a local dnsmasq or unbound, for example):
#   iptables -A CIPOOL-HOST -d "$RESOLVER" -p udp --dport 53 -j RETURN
#   iptables -A CIPOOL-HOST -d "$RESOLVER" -p tcp --dport 53 -j RETURN
iptables -A CIPOOL-HOST -j DROP
iptables -I INPUT -i cipool0 -j CIPOOL-HOST
```

If the network has IPv6 enabled, add the same rules with `ip6tables`, or use the nftables version, which covers
both.

The same policy in nftables, as a separate table. A drop in any chain is final, so it works next to Docker's own
rules:

```nft
table inet cipool_egress {
  chain forward {
    type filter hook forward priority filter - 1; policy accept;
    iifname != "cipool0" accept
    ct state established,related accept
    ip daddr 192.0.2.53 meta l4proto { tcp, udp } th dport 53 accept   # your resolver
    ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10, 169.254.0.0/16 } drop  # reserved ranges are excluded (dropped); hygiene: allow
    ip6 daddr { fc00::/7, fe80::/10 } drop
    tcp dport 443 accept
    drop
  }
  chain input {
    # Traffic to the worker's own addresses is delivered locally and never reaches the forward hook.
    type filter hook input priority filter - 1; policy accept;
    iifname != "cipool0" accept
    ct state established,related accept
    # Only if your resolver is an address of this host:
    # ip daddr 192.0.2.53 meta l4proto { tcp, udp } th dport 53 accept
    drop
  }
}
```

For rootless Linux Docker, use the [CLI egress probe](REFERENCE.md#worker-egress-probe) to check public TLS
and prohibited TCP paths from a throwaway container on the configured network. Use known listening fixtures
on each denied path, including a service on the worker's own address and a sibling on the runner network.
The probe has passed on real rootless workers with their own firewall rules ([evidence](ROADMAP.md#first-amd64-worker-2026-12-23)),
not with the example rules above.

- If your resolver is on the LAN, its rule must come before the private-range drop, as above.
- DNS stays open to that resolver, which a job can use as a slow covert channel. Port filtering does not stop data
  being sent to any HTTPS host. It limits what jobs can reach, not what they can leak.
- **Rootless Docker** sends container traffic through `slirp4netns` or `pasta` as the `cipool` user's own
  connections. They never arrive on `cipool0`, so neither the forward nor the input rules above apply. Filter the
  `output` hook on that user instead (`meta skuid cipool`), which also covers the rootless daemon's image pulls. Unverified.

## Verification status

A disposable Docker Compose rehearsal moved from the old Tailscale-owned namespace to the dedicated network
service with the same named volumes. The local controller preserved a SQLite test marker and the seeded private
config, stayed in dry run, and answered on loopback after restarting the offline sidecar. The production
migration and real tailnet reconnection still need verification.

The compose stack, worker bootstrap and connection checks were exercised on a real Linux arm64 Docker host and
a real Linux x64 worker over a tailnet, in dry run. No runner has been started through this deployment yet.
For remote access, `oauth2-proxy` was run in that deployment's network namespace and redirected unauthenticated
and forged requests to Google sign-in. A complete sign-in through Tailscale Serve has not been verified yet.
The macOS worker bootstrap has only been rendered and syntax-checked; it has not been run on a real Mac.
The Linux bootstrap's rootless mode has run on one real Ubuntu 26.04 amd64 host ([evidence](ROADMAP.md#first-amd64-worker-2026-12-23));
other distributions are covered with fake commands and files only.
The runner image (`runner/`) was built for arm64 on a local Docker host and passed the smoke test there (stub
listener, fake config: simulated). The real runner listener in that build read a fake config from
`ACTIONS_RUNNER_INPUT_JITCONFIG`, logged it masked and removed the variable, then failed for lack of credentials
(no network, no GitHub). On 2026-12-01 the workflow ran on GitHub-hosted Linux: the amd64 and arm64 builds and
their stub smoke tests passed, and on `main` it published the multi-arch image to GHCR with buildx provenance and
an SBOM. The artifact attestation step failed ("Feature not available for user-owned private repositories"), so
the provenance is unsigned. Later published images have been pulled on real workers
and have run real JIT jobs ([current state](ROADMAP.md#current-state-2026-12-28)).
The controller image built locally for arm64 passed `deploy/docker/smoke.sh`, and the `docker run --network host`
quick start answered on loopback in a local Docker VM. The published controller image has since been
built on GitHub-hosted runners and deployed on a real Kubernetes host ([current state](ROADMAP.md#current-state-2026-12-28)).
Pulling it for a Docker Compose deployment is not verified.
Disk scratch (2026-12-27, local arm64 Docker, isolated stub listener) passed the read-only smoke test.
The five anonymous volumes had the expected ownership and modes and disappeared on normal exit and forced stop.
Real rootless jobs with disk scratch remain unverified.

Runner hardening (2026-12-01, local arm64 Docker 29, no GitHub): the image built from `runner/` passed the smoke
test with and without the `read_only_root` flags. The real runner listener, started with the exact command
`Executor.start` builds for `read_only_root = true`, `tmpfs_size = "512m"` and `network = "none"`, decoded and
wrote a fake JIT config through the symlinks and produced the same log as with a writable root, up to its failure
on the fake key. The mounts were `rw,nosuid,nodev` with exec allowed, size 512m, owned by 1001, and the root
refused writes. Real jobs with checkout and setup actions have since passed on a read-only root under
rootless Docker ([evidence](ROADMAP.md#first-amd64-worker-2026-12-23)). Not verified: caches on that profile, and the egress
examples as written on a real worker.

## Project CI runners

Project verification, security checks and image workflows use standard GitHub-hosted runners. The project
workflows do not require your CIPool installation or attach private compute to public pull requests.

To select a runner for a separate private workload, see [choose where jobs run](KUBERNETES.md#choose-where-jobs-run).
Changes to a workflow's runner target apply to a new run.
