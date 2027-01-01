# Architecture

This is the current architecture of cipool. Update this page in the same pull request as any change to its
components, trust boundaries, deployment shapes or external integrations (see `AGENTS.md` in the source tree). The
security analysis of this design is in [security/THREAT_MODEL.md](security/THREAT_MODEL.md). Planned changes are
marked *planned* and tracked in the [roadmap](ROADMAP.md).

The [optional cache action](guides/job-cache.md) runs in the consumer job. GitHub controls archive
access and retention. No cache survives on a shared worker mount or passes through the controller.

## System context

```mermaid
flowchart LR
  owner([Owner's browser])
  workstation([Workstation CLI])
  readiness[Operator CLI<br/>cipool readiness --configured / mode live]
  subgraph controller [Controller: one process, one SQLite replica]
    dash[Dashboard + JSON API<br/>loopback only]
    gate[Live admission<br/>scope, fresh checks and saved approval]
    loops[Service loops<br/>discover 300 s · tick 15 s · router 600 s<br/>live recheck 300 s · own CPU and memory 60 s]
    publisher[Optional Demo Lab publisher]
    db[(SQLite state)]
  end
  subgraph gh [GitHub]
    app[cipool GitHub App<br/>one App, installed per account]
    api[REST API: runs, jobs,<br/>billing, variables, invitations]
    cache[Optional repository Actions cache]
    actions[Actions job assignment]
  end
  subgraph tailnet [Tailnet, optional]
    ts[tailscaled<br/>sidecar or host]
  end
  subgraph worker [Worker machine]
    login[Dedicated cipool login<br/>Docker or Podman access]
    runner[One-job runner container<br/>GitHub runner + JIT on stdin]
    probe[Temporary Docker probe<br/>Cached runner image]
    fw{{Host firewall on the runner network<br/>optional, operator-provided}}
  end
  subgraph cluster [Kubernetes namespace, optional]
    kapi[Kubernetes API<br/>namespace-scoped Role]
    pod[One-job runner pod<br/>JIT on stdin via attach]
    netpol{{Egress NetworkPolicy<br/>optional component}}
    vap{{ValidatingAdmissionPolicy cipool-runner-pod-policy<br/>cluster-wide, runner namespaces}}
    metrics[metrics-server<br/>optional: pod and node use]
  end
  prom[(Prometheus query API<br/>optional, read-only)]
  subgraph ghcr [GHCR]
    image[cipool-runner image<br/>pinned by digest]
    cimage[cipool controller image<br/>optional, pinned by digest]
  end
  owner -- "SSH tunnel, or tailnet HTTPS + Google sign-in" --> dash
  workstation -- "Existing SSH or Kubernetes exec access" --> readiness
  publisher -. "Read closed PRs for mapped private repositories" .-> api
  publisher <-->|"Scan cursors and merge outbox"| db
  publisher -. "HTTPS with HMAC, project, repo and merge SHA" .-> intake[Private Demo Lab intake]
  dash --> loops
  dash -- "Typed scope confirmation" --> gate
  readiness --> gate
  gate -- "Check saved approval at startup" --> loops
  gate -- "Scope and approval state" --> db
  gate -. "Repository and installation checks" .-> api
  dash -- "Optional invitation after approval and scope recheck" --> api
  loops -- "Job status, usage and timing samples" --> db
  loops -- "App installation token: runs, jobs, CI_RUNNER, JIT" --> api
  loops -- "App user token (Plan: read): personal billing" --> api
  loops -- "App installation token (org Administration: read): org billing" --> api
  loops -- "tailscale status: peer discovery" --> ts
  loops -- "SSH as cipool, run/ps/rm on approved Docker socket" --> login
  runner <-->|"Optional 48-hour cache via job runtime"| cache
  pod <-->|"Optional 48-hour cache via job runtime"| cache
  login --> runner
  gate -. "Local or strict SSH worker connection" .-> login
  login -. "Opt-in egress check" .-> probe
  probe -. "TCP and TLS on the runner network" .-> fw
  subgraph lent [Computer without SSH, optional]
    agent[Agent<br/>holds the worker key]
    ojob[One-job runner container<br/>no route except the gateway]
    ogate{{Gateway<br/>allowed public hosts, port 443}}
  end
  agent -- "signed HTTPS: ask for work, report the end" --> wapi[Worker API<br/>own loopback port, behind your HTTPS proxy]
  wapi --> loops
  agent -- "one job per container life" --> ojob
  ojob --> ogate
  ogate -- "outbound HTTPS" --> actions
  loops -- "kubectl run --stdin, get, delete<br/>(namespace credential)" --> kapi
  kapi --> pod
  loops -. "opt-in [kubernetes_usage]: get pods.metrics.k8s.io (namespace),<br/>nodes.metrics.k8s.io (ClusterRole)" .-> metrics
  loops -. "opt-in [kubernetes_usage]: GET /api/v1/query" .-> prom
  pod -- "outbound HTTPS (direct when no policy)" --> actions
  pod -. "opt-in: components/egress" .-> netpol
  netpol -. "DNS + HTTPS to public addresses" .-> actions
  vap -- "admits only pods with automount false and the default ServiceAccount" --> pod
  image -. "docker pull (digest), including full readiness" .-> login
  cimage -. "docker pull (digest), instead of a local build" .-> controller
  runner -- "outbound HTTPS (direct when no firewall)" --> actions
  runner -. "opt-in: [runner] network" .-> fw
  fw -. "DNS + HTTPS to public addresses" .-> actions
  app -.-> api
```

- **Controller.** One Python process (`cipool serve`) runs the dashboard and the three service loops against one
  SQLite database. Run one replica only. One scoped readiness decision is shared by the API, CLI and startup.
  A saved live request needs a matching recorded approval and fresh passing checks before the service loops start.
  Set dry mode independently of the probes. See [live mode and startup](REFERENCE.md#live-mode-and-startup).
  - *Discover:* accounts, private repositories, tailnet peers.
  - *Tick:* job collection, reconciliation, dispatch and reaping. Repository polls and worker probes run up to eight at
    a time on helper threads. A poll also reads its workflow runs side by side, with at most eight GitHub reads open
    across all polls. The tick thread records probe results and makes every launch and cleanup decision. A runner that
    exits starts the next tick early.
  - *Router:* billing reads and `CI_RUNNER` decisions. Each cycle also updates the usage ledger: one row per finished
    job in a tracked private repository (runner kind, billed minutes, and the workflow name, job name and runner
    labels). Those names come from repository files, so they are stored length-capped with control characters
    removed. SQLite also holds verified old listing ranges for repositories with known GitHub IDs. Discovery
    clears those ranges on a repository scope change in the same transaction that records the change.
    `cipool recommend` and `GET /api/v1/recommendations` read the ledger to suggest which jobs suit the
    pool; they change nothing. `cipool sizing` and `GET /api/v1/sizing` join finished pool jobs to their runners'
    measured use ([job sizing](SIZING.md)). They count each single-use runner once across copied job records
    and leave the stored GitHub job history intact.
    Before each `CI_RUNNER` write (PATCH or POST), eligibility is checked again after the GitHub credential resolves, because an App token renewal can take minutes, and again just before the request is sent. Verified by simulated tests only.
  - Metrics are served on `127.0.0.1:9464` by default: HTTP request counts and durations with fixed route labels,
    and label-free router gauges and counters for ledger sync time against the write window (slow-scan condition).
    No account or repository names.
  - *Stopping:* SIGTERM drains. No new cycle, `CI_RUNNER` write, runner launch, reap or dashboard change starts;
    running cycles get up to `stop_grace_s` (default 20 s) to finish, inside each supervisor's 30-second stop
    timeout. A request already sent can still complete ([details](DOCKER.md#stopping)). Simulated tests only.
- **GitHub.** One App, created by the main account and installed by each participating account on selected
  private repositories.
  - *Installation tokens* read runs and jobs, write `CI_RUNNER` and mint just-in-time runner configs. Minting
    needs repository Administration write. The optional collaborator flow uses the repository credential and
    checks the recorded admission and live GitHub repo, owner and recipient IDs. The dashboard keeps the exact
    preview in process memory for up to five minutes. Apply consumes it and rechecks the batch before sending.
    The recipient reviews and accepts individual invitations in GitHub. Organization members and Enterprise Managed
    Users in the same enterprise get access directly; CIPool verifies the role after GitHub's HTTP 204 and reports `granted`.
  - *App user tokens* come from each personal account's Device Flow sign-in, limited to `Plan: read`, and read
    billing usage.
  - Organizations never sign in. Their installation token also reads the organization's billing usage, which needs
    Organization Administration (read). That permission can read other organization settings too; CIPool calls only
    the billing endpoint with it.
  - Token files and `gh` logins are fallbacks.
- **Workers.** Container workers run Docker or Podman under the worker login, locally or over SSH. An SSH worker
  can be a tailnet peer, a LAN host or a host declared in `[ssh_hosts]`. CIPool stores the selected CLI after a
  successful probe and uses it consistently for runner lifecycle and maintenance. For Docker, live approval
  binds the worker to the probed Unix socket and daemon ID. Runner launch, cleanup and maintenance select that socket and
  verify the ID and rootless mode while live or tracking runners. The lifetime watchdog inherits the selected socket.
  After permanent daemon loss, the CLI can retire one drained reservation in explicit dry mode using operator
  confirmation and GitHub reads. It records that decision in SQLite without contacting a replacement daemon.
  - The bootstrap script creates a dedicated `cipool` login with Docker access and installs the controller's key
    with `restrict`, limited to tailnet addresses when the controller uses Tailscale.
  - Each job runs in a fresh, non-root, digest-pinned runner container that receives its JIT config on stdin and
    connects outbound to GitHub. Opt-in: a read-only root with capped tmpfs mounts or uncapped anonymous Docker volumes (`[runner]
    read_only_root`), and an operator-created Docker network (`[runner] network`) that host firewall rules can
    limit ([runner hardening](DOCKER.md#runner-hardening)). CIPool creates neither the network nor the rules;
    without them, runners connect out directly.
- **Outbound workers** (opt-in, tested with stand-in jobs only, refused in live mode). A computer the controller cannot reach
  runs three containers: an agent that holds its key and calls the controller, a gateway that lets jobs reach only
  allowed public hosts, and a runner that gets one job per container life. None has the Docker socket. The controller serves the
  worker API on its own loopback port, separate from the dashboard ([details](OUTBOUND_WORKERS.md)).
- **Kubernetes workers** (verified with private ARM64 canary jobs on two K3s clusters). A namespace declared in
  `[kubernetes_workers.<name>]` is one worker: one pod per job, started with `kubectl` and a namespace-scoped
  credential. See [Worker backends](#worker-backends). The opt-in `components/egress` NetworkPolicy limits runner
  pods to DNS and public HTTPS; without it, pods connect out directly. NetworkPolicy may not cover traffic to the
  pod's own node, which needs host-level rules ([runner egress](KUBERNETES.md#runner-egress)).
- **Runner image.** Built from `runner/` by the `runner-image` workflow and published to the owner's GHCR namespace:
  GitHub's official runner image plus `/usr/local/bin/cipool-runner`, which passes the config to the runner in an
  environment variable of the runner's own process and reports the container's CPU and memory use when the job ends
  ([measured use](DOCKER.md#measured-use)). Workers pull it by digest ([details](DOCKER.md#runner-image)).
- **Controller image.** Built from the root `Dockerfile` by the `controller-image` workflow and published to the
  same GHCR namespace. Compose can run it by digest instead of building locally
  ([details](DOCKER.md#published-image)). CI publishes with the workflow's `GITHUB_TOKEN`, scoped to
  `packages: write` in the publish job only. Hosts that pull the image trust that workflow and the pinned base images.

## Deployment shapes

| Shape | Where the controller runs | Tailnet | Guide |
|---|---|---|---|
| Host service | `deploy/cipool.service` on a Linux host | The host's own `tailscaled` | [Reference](REFERENCE.md#run-it-as-a-host-service) |
| Docker Compose | Containers on one Docker host | A Tailscale sidecar in the same network namespace | [DOCKER.md](DOCKER.md) |
| Kubernetes (K3s) | One pod with a persistent volume | Optional: a native Tailscale sidecar in the same pod (`components/tailscale`). Without it, the pod reaches workers over the cluster network | [KUBERNETES.md](KUBERNETES.md) |

For a host install, an operator can start Tailscale sign-in from Workers or the CLI. The controller invokes
the local CLI and returns only a link to the Tailscale login service. Sidecar deployments use a one-time
enrollment key mounted into the sidecar alone.

### Docker Compose with the Tailscale sidecar

```mermaid
flowchart TB
  hostlo["Host 127.0.0.1:PORT"]
  peer["Tailnet browser<br/>(remote profile only)"]
  google[Google sign-in]
  subgraph ns [Shared network namespace of the network service]
    net[network: owns bridge and publishes host loopback port]
    tsd[tailscale: tailscaled<br/>NET_ADMIN, /dev/net/tun<br/>Serve: tailnet HTTPS :443]
    auth[auth: oauth2-proxy<br/>127.0.0.1:4180, listed addresses only]
    ctl[cipool: controller<br/>uid 10001, read-only, no capabilities<br/>dashboard on 127.0.0.1:PORT]
    fwd[dashboard: socat<br/>bridge IP:PORT, gateway only]
  end
  priv[(private volume<br/>config, ssh, tokens, tailscale, oauth)]
  state[(state volume: SQLite)]
  hostlo -- "Docker publish" --> net
  net -- "Relayed from the bridge gateway" --> fwd
  fwd --> ctl
  peer -- "https://cipool.example.ts.net" --> tsd
  tsd -- "Serve proxy" --> auth
  auth -. "OAuth redirect" .-> google
  auth -- "signed-in requests and operator email" --> ctl
  ctl -- "tailscale --socket" --> tsd
  priv -.->|subpath mounts, read-only| ctl
  priv -.->|auth key only| tsd
  priv -.->|OAuth client secret, cookie key, allowed addresses| auth
  state --- ctl
```

- The dashboard never listens on the tailnet interface. The forwarder reads its bridge address and gateway from
  the default route at start and accepts only connections Docker relays from the published host port.
- Private files are seeded into the `private` volume with owner-only permissions. Each container mounts only its
  own subdirectory.
- The controller's own tailnet node is not offered as a worker (`CIPOOL_TAILSCALE_SELF_WORKER=0` in the image).
- **Remote access** (opt-in): `CIPOOL_TS_SERVE=dashboard` makes Tailscale Serve answer tailnet-only HTTPS on the
  controller's node and proxy to `oauth2-proxy`, which the `remote` profile starts on the shared loopback. Only
  Google accounts listed in `oauth/allowed-emails` get through; `oauth2-proxy` is the authentication. The
  dashboard itself stays reachable only on the namespace's loopback, and accepts `CIPOOL_DASHBOARD_URL` as the
  public `Host` and `Origin` so proxied browser requests pass its CSRF checks. With `CIPOOL_TS_SERVE=off` (the
  default) nothing listens on the tailnet interface. Leaving out the profile only skips `oauth2-proxy`; Serve
  follows `CIPOOL_TS_SERVE`.

Worker changes and their old and new values share a SQLite transaction. The dashboard records one forwarded
email on the configured public host for attribution. The proxy remains responsible for access control.

### Kubernetes with the Tailscale sidecar

Opt-in Kustomize component `deploy/kubernetes/components/tailscale`; the base manifests are unchanged without it.
Rendered and tested only, not yet applied to a real cluster ([details](KUBERNETES.md#tailscale-sidecar)).

```mermaid
flowchart TB
  operator["Operator: kubectl port-forward<br/>to the pod's loopback"]
  subgraph pod [cipool pod: one network namespace]
    tsd[tailscale: native sidecar<br/>root, NET_ADMIN + NET_RAW, /dev/net/tun<br/>Serve off by default]
    ctl[cipool: controller<br/>uid 10001, read-only, no capabilities<br/>dashboard on 127.0.0.1:8787]
  end
  api[Kubernetes API]
  state[(Secret cipool-tailscale-state)]
  authkey[(Secret cipool-tailscale-auth<br/>first login only)]
  pvc[(PersistentVolume: SQLite)]
  workers[Tailnet workers]
  operator --> ctl
  ctl -- "tailscale --socket (emptyDir)" --> tsd
  ctl -- "SSH over tailscale0" --> workers
  tsd -- "ServiceAccount token, sidecar only:<br/>get/update/patch on one Secret" --> api
  api --- state
  authkey -.->|file mount| tsd
  pvc --- ctl
```

- The pod still has `automountServiceAccountToken: false`. The sidecar mounts a projected token itself; the
  controller has no Kubernetes credentials unless a `[kubernetes_workers]` entry uses `in_cluster = true` or
  points at a kubeconfig file mounted into the pod.
- No Service, Ingress or host port exposes the dashboard. Serve, when turned on, must go to a sign-in proxy on the
  pod's loopback, which the Kubernetes deployment does not include yet.

## Worker backends

The usage ledger retains elapsed execution and queue seconds from completed, runner-assigned GitHub jobs.
Each job ID stays unique across scans. Recommendations group by account, repository, workflow and job name,
and compare GitHub-hosted and self-hosted samples independently of rounded billing usage. When runner labels
and names do not identify a runner type, its timing stays in an unclassified group. Queue samples use GitHub's job
creation time and can include waiting for dependencies or capacity.

The dispatcher talks to every worker through one interface, `WorkerBackend` in `cipool/machines.py`:
`check_connection`, `ping`, `capacity`, `list`, `start(name, repo, jit)` and `stop(name)`. `executor_for` picks the
backend from the machine's kind and refuses a kind it does not know.

| Kind | Source | Backend | Runs a job as |
|---|---|---|---|
| `local` | The controller host | `LocalExecutor` | `docker run -i --rm` |
| `ssh`, `static-ssh`, `manual` | Tailnet peer, `[ssh_hosts]`, dashboard | `SSHExecutor` | `docker run -i --rm` over SSH as `cipool` |
| `outbound` | Connected with a one-time link | `OutboundBackend` (`cipool/outbound.py`) | A lease the worker collects over HTTPS and runs in its own container |
| `kubernetes` | `[kubernetes_workers.<name>]` | `KubernetesBackend` (`cipool/kubernetes.py`) | `kubectl run --stdin` in the configured namespace |

- **Kubernetes backend.** Each job is a pod with `restartPolicy: Never`, labels `cipool=1`, `cipool.worker` and a
  sanitised `cipool.repo`, the `[runner]` image, UID and GID, `runAsNonRoot`, no privilege escalation, all
  capabilities dropped, seccomp `RuntimeDefault`, no service-account token, no service links, and no host
  namespaces or volumes. `kubectl run --stdin` creates the pod with `stdin`/`stdinOnce`, waits for it to run and
  attaches; the controller writes the JIT config to kubectl's stdin, so it is never in the pod spec, environment,
  annotations, argv or logs. kubectl stays attached for the job, like the Docker client. Finished pods drop out of
  `list` and reap deletes them. `capacity` reports nothing: the cluster scheduler places the pod and the
  configured slots bound how many run. `check_connection` and `ping` use `kubectl auth can-i`.
- **Credential.** The controller now holds a Kubernetes credential when a cluster is configured: a kubeconfig
  file (or the pod's service account in-cluster) bound to a namespace-scoped Role that allows pods
  create/get/list/watch/delete and pods/attach create. Example: `deploy/kubernetes-worker` (opt-in, not applied by
  default). Two further opt-in components let it read pod or node figures from metrics-server
  ([live use](SIZING.md#live-use-on-kubernetes)); the node one is cluster-wide and read-only.

## Job lifecycle

```mermaid
sequenceDiagram
  participant GH as GitHub
  participant C as Controller
  participant W as Worker (cipool login)
  participant R as Runner container
  C->>GH: Router: read billing (App user token)
  C->>GH: Set CI_RUNNER to the pool labels or a hosted runner (live mode only)
  GH-->>C: Tick: queued job asks for the pool labels
  C->>C: Check trust (push, workflow_dispatch or schedule from the same repo), slots, CPU and memory headroom<br/>(active runners at their full limits)
  C->>GH: Mint a repo-level JIT runner config (installation token)
  C->>W: SSH: docker run -i --rm (JIT on stdin)
  W->>R: Start the one-job runner
  R->>GH: Register, take one matching job, run it
  R-->>W: Exit and remove the container
  C->>W: Reap leftovers, release the slot
```

## Trust boundaries

- **Owner-controlled:** the controller host and its loopback interface, the private volume, worker hosts, and the
  GitHub accounts that installed the App.
- **Workstation CLI.** The local client forwards arguments to the CLI installed on the controller using existing
  OpenSSH or Kubernetes exec credentials. The installed CLI executes in the controller environment and uses its
  state. Access is governed by the operator's existing host or cluster permissions.
- **Outbound workers (opt-in):** the worker API accepts only signed messages with fixed fields. Neither side can send the other a
  command: a worker cannot change anything on the controller except its own session and lease, and the controller can only start or stop
  one runner. Whoever controls the worker's computer can read the jobs it runs.
- **Untrusted input:** everything from the GitHub API (labels, names, events, billing JSON), workflow code in
  enabled repositories, tailnet peer names and hosts, and browser requests to the dashboard.
- **Enforced in code:**
  - private repositories only;
  - fork and untrusted events are never dispatched;
  - operator choices (`queue_rules` in SQLite, `cipool/queue_rules.py`) order jobs and prefer or require a worker. They
    never bypass admission, allow-lists, slots or headroom;
  - a job with [its own label](REFERENCE.md#exact-job-targeting) gets a runner registered with that label. The
    runner is reserved for it only if every pooled job in the repository has a unique label; the reference lists the
    exceptions;
  - the dashboard binds to loopback and checks `Host`, `Origin` and an `X-CiPool` header on writes; remote access
    is only through the sign-in proxy;
  - JIT configs are passed on stdin only;
  - SSH runs with strict host keys, no agent or X11 forwarding;
  - runner images must be digest-pinned and non-root, including the image `cipool maintain` pulls;
  - token files and GitHub App files that other users can read are refused;
  - per-worker allow-lists limit which accounts or repositories a worker runs, checked at placement, at
    reservation and after runner registration;
  - worker extra labels are limited to a safe set and cannot claim cipool's own or GitHub-hosted labels.
- **Kubernetes namespace (opt-in, in live use on real clusters, [evidence](ROADMAP.md#current-state-2027-01-01)):** the controller's kubeconfig or service account can create,
  get, list, watch and delete pods and attach to them in one runner namespace, and nothing else (the Role in
  `deploy/kubernetes-worker/`; it cannot read pod logs). Anyone else who can attach to or
  exec into pods there can read a runner's JIT config and job output, so the namespace must be dedicated to
  CIPool. The credential cannot read Secrets through the API, but a pod it creates can mount any Secret or use any
  ServiceAccount in the namespace, so the namespace must hold no Secrets and no ServiceAccounts beyond `default` (no RBAC) and the launcher's own `cipool-pod-launcher`. The example namespace enforces Pod Security
  `restricted`, caps the pod count and denies ingress. A cluster-wide admission policy also refuses token-mounting pods in labelled runner namespaces.
- **Opt-in, bootstrap verified on one real Ubuntu host:** rootless Docker on Linux workers (`CIPOOL_ROOTLESS=1` in the
  bootstrap; the `cipool` login gets its own daemon and no `docker` group). The first Linux Docker profile's
  [CLI readiness report](REFERENCE.md#readiness-report) requires a fresh daemon check through the selected
  worker login and local Unix socket.
- **Opt-in runner hardening, read-only root in use for real jobs ([evidence](ROADMAP.md#first-amd64-worker-2026-12-23)):** `[runner] read_only_root` makes the runner's root filesystem
  read-only (pods get `readOnlyRootFilesystem`), with writes limited to capped tmpfs or `emptyDir` mounts, or anonymous Docker volumes without a size cap.
  `[runner] network` attaches Docker runners to a network the operator created. The egress limit itself is the
  operator's firewall (an example is in [DOCKER.md](DOCKER.md#egress-attach-runners-to-your-own-network)) or,
  on Kubernetes, the opt-in NetworkPolicy component in `deploy/kubernetes-worker/components/egress`. CIPool
  creates neither the firewall rules nor the network. Off by default; runners can then reach any address the
  worker can. The [opt-in CLI egress probe](REFERENCE.md#worker-egress-probe) checks selected destinations
  from a temporary container in the existing Docker worker boundary. It has passed on real rootless workers. The
  example firewall rules are not verified as written.
- **Built and published from CI, in live use:** the runner image and the controller image
  (`ghcr.io/<owner>/<repository>`), with buildx provenance and an SBOM ([evidence](ROADMAP.md#current-state-2027-01-01)). Images published from the
  public repository also carry a GitHub artifact attestation. That step fails on a user-owned private repository, so
  images built there have unsigned provenance only.

## Onboarding path

The order of first-time setup (controller, Tailscale, GitHub App, billing, workers, review) is in
[ONBOARDING.md](ONBOARDING.md).
