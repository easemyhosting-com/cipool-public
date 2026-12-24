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
| Working memory | Process memory and in-memory files of the runner's cgroup, sampled at each worker probe | Docker and Podman workers on cgroup v2 only. Sampled, so a short peak between two probes is missed |
| In-memory files | `memory_shmem` in the usage line, read when the job ended | An in-memory workspace, `/tmp` and shared memory |
| CPU time and average cores | `cpu_usec` in the usage line, divided by the run time | An average: it says nothing about bursts |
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
