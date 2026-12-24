# Job sizing

How CIPool measures what pool jobs use, and how that is shown. Planned and open work is in the
[roadmap](ROADMAP.md#job-sizing-from-measured-use).

## Measured use per job

`cipool sizing` (and `GET /api/v1/sizing?owner=X&days=N`, default 30 days) lists every finished pool job of the
window, grouped by repository, workflow, job name, architecture and workspace type. Matrix copies have their own job
names, so they stay apart. The dashboard shows the same table under **Recommendations → Measured use**. It is read-only.

Each figure is given as median, 95th percentile and highest value, with the number of runs that reported it:

| Figure | Source | Notes |
| --- | --- | --- |
| Run and queue time | GitHub's job timestamps | Queue time runs from the job's creation to its start |
| Runner start | The runner row: from the runner's launch to the job's start | Includes the image pull and the runner's registration |
| Peak memory | `memory.peak` in the runner's [usage line](DOCKER.md#measured-use) | Includes page cache the kernel could have reclaimed, so it can overstate need |
| Working memory | Process memory and in-memory files of the runner's cgroup, sampled at each worker probe | Docker and Podman workers on cgroup v2, and Kubernetes workers whose [live pod figures](#live-use-on-kubernetes) are on. Sampled, so a short peak between two probes is missed |
| In-memory files | `memory_shmem` in the usage line, read when the job ended | An in-memory workspace, `/tmp` and shared memory |
| Average cores | `cpu_usec` in the usage line, divided by the run time (the API also gives the CPU seconds) | An average: it says nothing about bursts. The runner's own start is counted too, so a job of a few seconds reads high |
| Throttled | `throttled_usec` as a share of the run time | Time the CPU limit held the job back |
| Out of memory | Runs whose usage line counted an `oom_kill` | A run killed as a whole prints no line, so it shows as not reported |
| Reached its limit | Runs whose peak reached 95% of the memory limit | Their real need is unknown |
| Set-up, containers, checkout and cache | Step times in GitHub's job list, which CIPool already reads | Matched by step name: "Set up job", "Initialize containers", and any step whose name contains `checkout` or `cache`. A renamed step is missed |

**Missing is never zero.** A run without a usage line (killed, an older runner image, cgroup v1, a controller restart)
counts in "runs" but not in "reported", and leaves each figure it lacks out of that figure's statistics. A figure no
run reported reads "not measured". A run with no usage line takes its worker's architecture and the workspace type of
that worker's latest measured run.

**Advice only.** A job writes to the same stream as its runner and can forge its own line, so the figures never admit
a job to a worker or change a limit.

## Sizes and worker rules

Off by default. With it off, every runner is standard and every worker takes any job up to its slots, as before.

```toml
[sizes]
enabled = true
small_cpus = 1.0          # CPU limit of a small runner
small_memory_mib = 1024   # memory limit of a small runner
# The rule that suggests small (defaults shown):
# min_runs = 10, window_runs = 20, max_age_days = 60, margin_percent = 25
```

**Standard** is today's runner: `[placement]` `cpus_per_runner` and `memory_mib_per_runner`, or `[runner]` `cpus` and
`memory` with placement off. **Small** has the limits above. Each runner is counted at its own size in the slot, CPU and
memory checks, and its limits are stored with it.

**What each worker takes.** Under **Worker settings → Job sizes at once**, or `cipool machine NAME --accepts RULE`:

| Rule | Meaning |
| --- | --- |
| empty (default) | Any size, up to the worker's slots. Today's behaviour |
| `standard:1,small:1` | At most one heavy and one small job at the same time. Set slots to 2 |
| `small:2` | Only small jobs, two at a time. A heavy job never goes there |
| `standard:1` | One heavy job, no small ones |

Slots still limit the total, and with placement on, CPU and memory must fit each runner's own size. The rule is checked
in the same database statement that reserves the slot, so two placements cannot both take its last place. An outbound
worker keeps one standard job. On a Kubernetes worker the small limits apply to the pod unless the worker's own
`limits` are set, which win.

**Suggest, approve, fall back.** `cipool sizing` and Recommendations → Measured use show, per job and architecture, the
size the rule suggests and why:

- Small only with at least `min_runs` successful measured runs among the latest `window_runs` (no older than
  `max_age_days`), when the highest peak plus `margin_percent` fits the small memory limit, and, when small has fewer
  CPUs than standard, the highest average cores plus the margin fit too.
- Standard at once for any out-of-memory kill, a failed run that reported nothing (possibly killed as a whole), or a peak
  at 95% of the limit (its real need is unknown). The highest value is used, not the 95th percentile: with 10 to 20 runs
  the 95th percentile hides the one heavy run.

The owner then chooses per job: **Use small** on the page, `cipool size REPO WORKFLOW JOB small`, or
`POST /api/v1/job-size`. The controller refuses small unless the rule suggests it at that moment, and records the
evidence and the architecture: a small job runs only on workers of that architecture. **Use standard** always works.
At the first out-of-memory kill in a small runner, a failed small run with no figures, or a small peak at 95% of the
limit, the job goes back to standard before the next placement, without asking, and the `size-reverted` alert says why.
Small then needs new runs and a new approval.

## Live use on Kubernetes

The end-of-job usage line works on Kubernetes workers too, but it arrives only when the job ends. For a live view of
each runner pod and of the node it runs on, name a source per worker. Nothing is read unless you do:

```toml
[kubernetes_usage.cluster-a]          # the name of a [kubernetes_workers] entry
pods = "metrics-server"               # "", "metrics-server" or "prometheus"
node = ""                             # "", "metrics-server" or "prometheus"
# prometheus_url = "https://prometheus.example.internal"   # needed for a prometheus source
# prometheus_token_env = "CIPOOL_PROMETHEUS_TOKEN"         # optional bearer token, read from this variable; needs https
```

These settings are not part of the worker's live approval, so changing them never ends live mode. Each probe reads
the sources, keeps the reading on the worker and each runner's highest working memory for
[measured use](#measured-use-per-job). The Workers page shows each busy runner's memory and CPU, and each node's use
against its allocatable CPU and memory. All reads of one probe share 15 seconds, so a
slow source cannot hold up the pool. (The time is checked between reads: a Prometheus server that sends its reply headers
a few bytes at a time can take longer.) A source that is refused or does not answer shows as "not measured" with the
reason; a reading older than three loop intervals shows as out of date. Neither is ever read as zero, and neither
changes placement: Kubernetes workers still use slots.

### Sources compared

| Source | What it gives | Access it needs | Choice |
| --- | --- | --- | --- |
| The runner's usage line | Peak memory, in-memory files, CPU time, throttling and kills per job, at its end | None beyond today's | Already on; the basis of [measured use](#measured-use-per-job) |
| metrics-server, pods | Working set and CPU of each runner pod, averaged over about 15 s | `get`, `list` on `pods.metrics.k8s.io` in the runner namespace: add `components/pod-metrics` to the worker overlay | Opt-in, the recommended source for pod figures |
| metrics-server, nodes | Node working set and CPU, plus allocatable CPU and memory from the Node object | `get` on `nodes` and `nodes.metrics.k8s.io` cluster-wide: `components/node-metrics` (a ClusterRole) | Opt-in |
| Prometheus query URL | Pods from cAdvisor (`container_memory_working_set_bytes`, `container_cpu_usage_seconds_total`); nodes from node-exporter, matched by `node_uname_info` | No Kubernetes right. Network access to the query API, and a token if it is behind Grafana or a proxy | **Optional**, the better node source where Prometheus and node-exporter already run |
| Kubelet summary (`/stats/summary`) | Pod and node figures, ephemeral storage | `get` on `nodes/proxy`, which reaches the whole kubelet API | Not used: far more access than the figures need |

K3s ships metrics-server. Grafana is a viewer: use the Prometheus data source behind it. Its proxy URL
(`https://grafana.example.internal/api/datasources/proxy/uid/UID`) works as `prometheus_url` with a Grafana service
account token that can only query.

**Checked on a throwaway K3s v1.36 cluster (k3d, arm64), 2026-12-25.** One runner pod held 64 MiB of in-memory files and
spun on a 500m CPU limit. With only the launcher Role and `components/pod-metrics`, the controller's ServiceAccount
read `499800u` CPU and `66020Ki` memory for the pod (cipool shows 0.50 CPU and 64 MiB). The kubelet summary showed the
same figures for that pod. The same credential was refused pod metrics in another namespace, node metrics and the
kubelet summary. With `components/node-metrics` it could get the node and its metrics, but still not list nodes.
`KubernetesBackend.pod_usage` and `node_usage` read the same figures through that credential.
node-exporter 1.8 behind Prometheus 2.53 answered the node queries. In k3d the node is a container, so node-exporter
reported the virtual machine underneath (5.6 GiB used) while metrics-server reported the node's own use (0.9 GiB): on a
real host both describe the same machine, but check which one you read. The cAdvisor pod queries were not run against a
real Prometheus; their series names are those of a standard kube-prometheus setup.
