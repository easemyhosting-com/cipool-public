# Job sizing

How CIPool measures what pool jobs use, and how that is shown. Planned and open work is in the
[roadmap](ROADMAP.md#job-sizing-from-measured-use).

## Measured use per job

`cipool sizing` (and `GET /api/v1/sizing?owner=X&days=N`, default 30 days) lists every finished pool job of the
window, grouped by repository, workflow, job name, architecture and workspace type. Matrix copies have their own job
names, so they stay apart. The dashboard shows the same table under **Recommendations → Measured use**. It is read-only.

**Partial re-runs.** GitHub can give a completed job a new ID when only a different job ran again.
Each pool runner executes one job, so sizing counts each runner once, even when it reported no usage.
This happens before the rule selects its latest runs. If results disagree, a non-success takes precedence.
A job that actually runs again uses a fresh runner and counts separately.

Each figure is given as median, 95th percentile and highest value, with the number of runs that reported it:

| Figure | Source | Notes |
| --- | --- | --- |
| Run and queue time | GitHub's job timestamps | Queue time runs from the job's creation to its start |
| Runner start | The runner row: from the runner's launch to the job's start | Includes the image pull and the runner's registration |
| Peak memory | `memory.peak` in the runner's [usage line](DOCKER.md#measured-use) | Includes page cache the kernel could have reclaimed, so it can overstate need |
| Working memory | Process memory and in-memory files of the runner's cgroup, sampled at each worker probe | Docker and Podman workers on cgroup v2, and Kubernetes workers whose [live pod figures](#live-use-on-kubernetes) are on. Sampled, so a short peak between two probes is missed |
| In-memory files | `memory_shmem` in the usage line, read when the job ended | An in-memory workspace, `/tmp` and shared memory |
| Swap | `swap_peak` in the usage line | Memory the job needed beyond its peak. Docker allows as much swap as memory when the worker has swap |
| Waited for memory | `memory_stall_usec` as a share of the run time | Higher when the job was short of memory, but filling the page cache at the limit causes some waiting too, so a small share proves nothing |
| Hit the limit | `memory_limit_hits` in the usage line | How often the kernel had to reclaim memory at the limit. Page cache alone causes this too, so read it with the time spent waiting |
| Average cores | `cpu_usec` in the usage line, divided by the run time (the API also gives the CPU seconds) | An average: it says nothing about bursts. The runner's own start is counted too, so a job of a few seconds reads high |
| Throttled | `throttled_usec` as a share of the run time | Time the CPU limit held the job back |
| Out of memory | Runs whose usage line counted an `oom_kill` | A run killed as a whole prints no line, so it shows as not reported |
| Reached its limit | Runs whose peak reached at least 95% of the memory limit | Their real need is unknown |
| Set-up, containers, checkout and cache | Step times in GitHub's job list, which CIPool already reads | Matched by step name: "Set up job", "Initialize containers", and any step whose name contains `checkout` or `cache`. A renamed step is missed |

**Missing is never zero.** A run without a usage line (killed, an older runner image, cgroup v1, a controller restart)
counts in "runs" but not in "reported", and leaves each figure it lacks out of that figure's statistics. A figure no
run reported reads "not measured". A run with no usage line takes its worker's architecture and the workspace type of
that worker's latest measured run.

**Newer figures.** Swap, waiting for memory and limit hits need a runner image built from `104aa29` or later and a kernel that
provides them; until then they read "not measured". Waiting and limit hits are shown only: no size is chosen from them.

**Advice only.** A job writes to the same stream as its runner and can forge its own line, so the figures never
admit a job to a worker or change a configured limit. With [sizes](#sizes-and-worker-rules) on, they only help choose
which of the two configured sizes a job gets: small needs your approval, and a bad sign moves the job back to standard.

## Sizes and worker rules

Off by default. With it off, every runner is standard and every worker takes any job up to its slots, as before; saved
worker rules and approvals are kept but not used.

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

- A peak here is the highest memory use plus the highest swap use, where swap was reported.
- Small only with at least `min_runs` successful measured runs among the latest `window_runs` (no older than
  `max_age_days`), when the highest peak plus `margin_percent` fits the small memory limit, and, when small has fewer
  CPUs than standard, the highest average cores plus the margin fit too.
- Standard at once for any out-of-memory kill, a failed run that did not report its kills (possibly killed as a whole), or a peak
  at 95% or more of the limit (its real need is unknown). The highest value is used, not the 95th percentile: with 10 to 20 runs
  the 95th percentile hides the one heavy run.

The owner then chooses per job: **Use small** on the page, `cipool size REPO WORKFLOW JOB small`, or
`POST /api/v1/job-size`. The controller refuses small unless the rule suggests it at that moment, and records the
evidence and the architecture: a small job runs only on workers of that architecture. The page and the optional `arch`
of the request name the one to approve; the command takes the architecture of the latest runs that qualify. **Use standard** always works.
At the first out-of-memory kill in a small runner, a failed small run with no figures, or a small peak at 95% or more of the
limit, the job goes back to standard before the next placement, without asking, and the `size-reverted` alert says why.
Small then needs new runs and a new approval.

A small runner may already be waiting for that job's queued run when it moves back, or when you choose **Use
standard**. Before cleanup, CIPool marks each such runner that has not taken a job for removal, and the normal cleanup
removes it: it asks GitHub first, keeps a runner that took its job meanwhile (that run then finishes small), and
retries while GitHub or the worker does not answer, with a `cleanup-failed` alert. Until the registration is
gone the job waits ("the small runner started for it is being removed") instead of getting a standard runner with the same label,
and the Workers page shows the runner as being removed. The mark lives in the database, so a restart continues it.
CIPool removes the runner's registration at GitHub first, also when its worker is offline or does not answer, or when
the runner is still starting. The runner can then take no job, so the job may start standard at once. The slot stays
reserved until the container is gone.

A job can forge its own figures (see above). The worst it can do is make itself small and then run out of memory in
its own container: admission always counts the limits CIPool sets, never a measured figure, and a figure only chooses
between the sizes the owner configured.

### What worker rules do to waiting (simulated)

**Simulated only**, with made-up jobs (a week, 12 seeds, the memory check that counts every active limit), not CIPool
data. Mean wait in minutes, median over the seeds:

| Fleet and jobs | Today, 3 GiB fixed | Sized, plain slots | `standard:1,small:1` on every worker | `small:4` on the smallest worker |
| --- | --- | --- | --- | --- |
| Three 8 GiB workers, 1 slot each today, 60% light jobs | 8.8 | 8.8 | **3.7** (p95 34 → 18) | – |
| An 8 GiB and a 4 GiB worker, 4 slots each, 75% light | 255.5 | 77.0 | 77.7 | 77.0 |
| The same, half light | 454.6 | 157.6 | 157.8 | 157.6 |
| One 8 GiB worker, many light jobs | 1178.8 | 295.4 | 523.3 | – |
| An 8 GiB and a 4 GiB worker, 15% light | 972.1 | 912.1 | 912.1 | 912.1 |

Kills at the runner's limit were the same in every column of a row. What it suggests: on one-slot workers, the rule
`standard:1,small:1` with two slots is where sizing pays, because it adds a place only small jobs can use. Where
workers already have several slots, sizes alone do the work and a rule adds nothing; capping a worker at one standard
and one small can even slow a flood of light jobs. A small-only rule on a worker too small for a standard runner
changes nothing once every active limit is counted, because that worker already takes only small jobs.

## Labels

GitHub gives a queued job to any idle runner that has **all** the labels the job asks for. Extra labels on a runner
exclude nothing. So a small runner that kept the shared labels (`self-hosted`, `fleet`, the architecture, `linux`, the
worker's own) could be taken by any heavy job of the repository that asks only for those. A label added to the small
runner is not enough.

CIPool therefore starts a small runner only for a job under the **own-label contract**, and registers it with that one
label and nothing else:

```yaml
runs-on: ${{ fromJSON((contains(fromJSON('["push","workflow_dispatch","schedule"]'), github.event_name) && startsWith(vars.CI_RUNNER, '[') && format('["cipool-job-{0}-{1}-test-{2}"]', github.run_id, github.run_attempt, strategy.job-index)) || '"ubuntu-latest"') }}
```

`cipool workflow patch FILE --own` writes it (add `--write` to save); it also upgrades lines with the standard or the
exact contract. `CI_RUNNER` still decides pool or hosted. On the pool the job asks only for
`cipool-job-RUN-ATTEMPT-JOB-INDEX`, which names its run, attempt, job and matrix copy. A small runner has only that
label, so by GitHub's rule only a job asking for exactly that label can take it. A standard job, a bare `self-hosted`
job, a job with the exact contract and another job's own label all lack it.

The guarantee fails closed to standard:

| Case | What CIPool does |
| --- | --- |
| The job uses the standard or exact contract | Standard. Its runner keeps the shared labels, as before |
| GitHub registers the small runner with other labels than the one asked for, or does not list them | Starts nothing, marks the registration for cleanup, opens a `small-labels` alert for the repository, and runs its jobs standard until the alert is resolved |
| Two waiting jobs ask for the same label (a reusable workflow called twice in one run) | Standard |
| A job named `caller / job` (a reusable workflow call) | Standard |
| Two jobs of a recorded run asked for the same label and CIPool cannot confirm they are copies | Standard for that job |
| No worker of the job's measured architecture takes a small job now | Standard, wherever it fits |

A standard runner started for an own-label job keeps the shared labels and adds the job's label, so that job fits it
and the run never waits on a size.

**Rolling back:** an older controller does not recognise the own-label contract and leaves those jobs waiting.
Restore the standard contract (`cipool workflow patch` without `--own` does not downgrade; edit the line back) before
going back to an older version. Runs already queued keep the old line, and so does a re-run of them: let them finish, or
cancel them and start new runs from the corrected commit.

### GitHub label check (2026-12-30)

A manual dispatch in a private test repository used the `--own` expression above. Five jobs and one single-job
re-run succeeded on separate standard-size, non-root Docker runners outside the live pool. For each execution,
GitHub reported only the requested label in both the JIT response and the online runner list. The job's runner ID
and name matched that registration.

- The job without a matrix got index `0`. Two matrix copies got distinct labels ending in `-0` and `-1`.
- Two successive calls to the same reusable workflow appeared as `first / inner` and `second / inner`. They
  requested the same label even though they never waited together. This is why the caller name matters.
- Re-running just the non-matrix job kept the run ID and changed the attempt in its label from `1` to `2`.
  GitHub also listed the other jobs under attempt two with new job IDs and their original labels. Those jobs did
  not run again. In a simulated poll, the controller previously treated these copies as a label collision
  and kept the job on standard in later runs. It now ignores a pair for this check only when both records
  show the same completed execution on a known pool runner for that repository. The run, labels, workflow,
  job name, start and finish times and conclusion must match. Missing runner or timing evidence keeps
  the fallback in place. This change has simulated coverage only.

The check confirmed registration and assignment to matching jobs. It did not test whether GitHub keeps a
competing job off a runner that lacks a label the job requires. That safeguard still relies on GitHub's
documented matching rule. Small-runner placement and fallback by the controller still need a live canary
with owner approval. See also the [runner cleanup observation](DOCKER.md#read-only-root-filesystem).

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
