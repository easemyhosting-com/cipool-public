"""What finished pool jobs used, per job, so the owner can see which jobs are small (docs/SIZING.md).

Read-only. Each finished pool job is joined to the figures its runner printed (runner_measurements), the working memory
sampled while it ran (runners.working_peak_mib) and the step times GitHub reports for it (jobs.*_seconds). Jobs are
grouped by repository, workflow, job name, architecture and workspace type. A figure nobody measured is left out of its
statistic and shown as "not measured"; it never counts as zero.

The figures can be forged by the job itself (cipool.measure), so they are advice: they never admit a job anywhere.
"""
import datetime

from .recommend import percentile

MIB = 1024 * 1024
# A peak at or above this share of the limit means the job reached its limit: its real need is unknown.
NEAR_LIMIT = 0.95
FIGURES = ("duration_s", "queue_s", "start_s", "peak_mib", "working_mib", "shmem_mib", "cpu_s", "avg_cores",
           "throttled_pct", "swap_mib", "memory_stall_pct", "limit_hits", "setup_s", "containers_s", "checkout_s", "cache_s")


def _ts(text):
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (AttributeError, TypeError, ValueError):
        return None


def step_seconds(steps):
    """Seconds spent in the steps GitHub lists for a finished job, by kind. Matched by step name, so a renamed step is
    missed: setup ("Set up job", which also downloads actions), containers ("Initialize containers": job and service
    images), checkout and cache (any step naming them, including their post steps). A kind with no step is absent."""
    out = {}
    for step in steps if isinstance(steps, list) else ():
        if not isinstance(step, dict) or not isinstance(step.get("name"), str):
            continue
        start, end = _ts(step.get("started_at")), _ts(step.get("completed_at"))
        if start is None or end is None or end < start:
            continue
        name = step["name"].lower()
        if name == "set up job":
            kind = "setup_seconds"
        elif name == "initialize containers":
            kind = "containers_seconds"
        elif "checkout" in name:
            kind = "checkout_seconds"
        elif "cache" in name:
            kind = "cache_seconds"
        else:
            continue
        out[kind] = out.get(kind, 0) + (end - start)
    return out


def _derived(row):
    """One run's figures in display units. None where not measured."""
    duration = row["duration_s"]

    def mib(field):
        value = row.get(field)
        return None if value is None else round(value / MIB)
    cpu_s = None if row.get("cpu_usec") is None else row["cpu_usec"] / 1e6

    def share(field):
        value = row.get(field)
        return None if value is None or not duration else round(100 * value / 1e6 / duration, 1)
    return {
        "duration_s": duration, "queue_s": row.get("queue_s"), "start_s": row.get("start_s"),
        "peak_mib": mib("memory_peak"), "working_mib": row.get("working_peak_mib"), "shmem_mib": mib("memory_shmem"),
        "cpu_s": cpu_s,
        "avg_cores": None if cpu_s is None or not duration else round(cpu_s / duration, 2),
        "throttled_pct": share("throttled_usec"), "swap_mib": mib("swap_peak"),
        "memory_stall_pct": share("memory_stall_usec"), "limit_hits": row.get("memory_limit_hits"),
        "setup_s": row.get("setup_s"), "containers_s": row.get("containers_s"),
        "checkout_s": row.get("checkout_s"), "cache_s": row.get("cache_s"),
    }


def _stat(values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    return {"samples": len(values), "p50": percentile(values, 50), "p95": percentile(values, 95), "max": max(values)}


def summarize(rows):
    """Group finished pool runs (rows as figures() returns them) and summarize each figure.

    Returns a list of {"repo", "workflow", "job", "arch", "workspace", "runs", "measured", "not_reported", "failed",
    "oom_runs", "near_limit_runs", "limit_mib", "cpu_limit", "last_at", "figures": {name: None | {"samples", "p50",
    "p95", "max"}}}, sorted by repository, workflow, job, architecture and workspace. `measured` counts runs with a
    usage line; `oom_runs` those that counted a kill (None when no run reported that counter);
    `near_limit_runs` those whose peak reached 95% of a set limit (None when no run reported both). `limit_mib` and
    `cpu_limit` are those of the latest run that reported them: 0 for no limit, None when unknown."""
    groups = {}
    for row in rows:
        key = (row["repo"], row["workflow"], row["job"], row["arch"], row["workspace"])
        groups.setdefault(key, []).append(row)
    out = []
    for key, runs in sorted(groups.items()):
        runs.sort(key=lambda r: r["completed_at"] or 0)
        derived = [_derived(r) for r in runs]
        latest_limit = next((r["memory_limit"] for r in reversed(runs) if r.get("memory_limit") is not None), None)
        latest_cpu = next((r["cpu_limit_milli"] for r in reversed(runs) if r.get("cpu_limit_milli") is not None), None)
        kills = [r["oom_kills"] for r in runs if r.get("oom_kills") is not None]
        peaks = [(r["memory_peak"], r["memory_limit"]) for r in runs
                 if r.get("memory_peak") is not None and r.get("memory_limit") is not None]
        measured = sum(1 for r in runs if r["measured"])
        out.append({
            "repo": key[0], "workflow": key[1], "job": key[2], "arch": key[3], "workspace": key[4],
            "runs": len(runs), "measured": measured, "not_reported": len(runs) - measured,
            "failed": sum(1 for r in runs if r["conclusion"] not in ("success", "skipped", "neutral")),
            "oom_runs": sum(1 for n in kills if n > 0) if kills else None,
            "near_limit_runs": sum(1 for peak, limit in peaks if limit and peak >= NEAR_LIMIT * limit) if peaks else None,
            "limit_mib": None if latest_limit is None else round(latest_limit / MIB),
            "cpu_limit": None if latest_cpu is None else latest_cpu / 1000,
            "last_at": runs[-1]["completed_at"],
            "figures": {name: _stat(d[name] for d in derived) for name in FIGURES},
        })
    return out


QUERY = """
SELECT j.id, j.runner_name, j.repo, COALESCE(j.workflow,'') AS workflow, COALESCE(j.job_name,'') AS job, j.conclusion, j.completed_at,
       j.completed_at - j.started_at AS duration_s, j.started_at - j.created_at AS queue_s,
       j.started_at - r.spawned_at AS start_s, r.machine, r.working_peak_mib, r.size AS runner_size, r.state AS runner_state,
       j.setup_seconds AS setup_s, j.containers_seconds AS containers_s, j.checkout_seconds AS checkout_s,
       j.cache_seconds AS cache_s, mc.arch AS machine_arch,
       m.runner IS NOT NULL AS measured, m.arch, m.workspace, m.memory_limit, m.memory_peak, m.memory_shmem,
       m.oom_kills, m.cpu_limit_milli, m.cpu_usec, m.throttled_usec, m.memory_stall_usec, m.memory_limit_hits,
       m.swap_peak
FROM jobs j
JOIN runners r ON r.name = j.runner_name AND r.repo = j.repo
JOIN repos rp ON rp.full_name = j.repo AND rp.private = 1
LEFT JOIN machines mc ON mc.name = r.machine
LEFT JOIN runner_measurements m ON m.runner = j.runner_name AND m.repo = j.repo
WHERE j.status = 'completed' AND j.started_at IS NOT NULL AND j.completed_at IS NOT NULL
  AND j.completed_at >= ? AND j.completed_at <= ?
  AND (COALESCE(j.conclusion, '') NOT IN ('cancelled', 'skipped') OR (? AND m.oom_kills > 0))
"""


def figures(db, start, end, owner=None, killed=False):
    """Finished pool jobs in [start, end] with their figures. A run without a usage line takes its worker's architecture
    and the workspace type that worker's latest measured run used ("unknown" without one). A cancelled run is left out, as its times say nothing; `killed` adds one that ran out of
    memory, which the choice of a size must know."""
    args = [start, end, killed]
    query = QUERY
    if owner is not None:
        query += " AND rp.owner = ?"
        args.append(owner)
    # A partial re-run can list a completed job under a new ID. Each pool runner executes just one
    # job. Count it once before summarizing or taking the latest window, even without a usage line.
    # Prefer a non-success if records disagree, otherwise keep the original (lowest ID).
    def preference(row):
        return row["conclusion"] == "success", row["id"]

    by_runner = {}
    for row in db.q(query, tuple(args)):
        previous = by_runner.get(row["runner_name"])
        if previous is None or preference(row) < preference(previous):
            by_runner[row["runner_name"]] = row
    rows = list(by_runner.values())
    workspace = {m["machine"]: m["workspace"] for m in db.q(
        # SQLite takes the other columns from the row that holds the maximum.
        "SELECT machine, workspace, MAX(ended_at) FROM runner_measurements GROUP BY machine")}
    for row in rows:
        row["measured"] = bool(row["measured"])
        if not row["measured"]:
            row["arch"] = row["machine_arch"] or "unknown"
            row["workspace"] = workspace.get(row["machine"], "unknown")
        for field in ("duration_s", "queue_s", "start_s"):
            if row[field] is not None:
                row[field] = max(0.0, row[field])
    return rows
