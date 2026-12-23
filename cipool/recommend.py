"""Read-only advice from the usage ledger: which jobs are small enough for the pool, which should stay hosted.

Each finished job in a tracked private repository is grouped by (owner, repository, workflow, job name). A
group is a pool candidate when every hosted run used a standard Linux runner, it has enough runs to judge,
and its 90th-percentile duration is within `max_pool_minutes`. The projected saving is the group's hosted
Linux minutes in the window, weighted and priced as the ledger prices them.

Nothing here changes routing, workflows or settings. The owner reads the advice and edits workflows.

Config (all optional), under `[recommend]`:
    max_pool_minutes = 15   # p90 job duration, in billed minutes, at or below which a job suits the pool
    min_runs = 3            # fewer runs in the window give `insufficient_data`
    lookback_days = 0       # 0 = this month to date (the hosted allowance resets monthly); N = last N days
"""
import math

from .usage import ROUTER_WEIGHT

DEFAULTS = {"max_pool_minutes": 15, "min_runs": 3, "lookback_days": 0}
RUNTIME_LIMIT_SECONDS = 40 * 60
RUNTIME_WARNING_SECONDS = 32 * 60
# Hosted kinds a pool runner (a Linux Docker container) can stand in for.
POOL_ELIGIBLE = ("linux", "linux_slim")
REASONS = {
    "windows": "runs on Windows",
    "macos": "runs on macOS",
    "linux_arm": "runs on an Arm Linux runner",
    "unknown": "unrecognized runner labels (possibly a larger runner)",
    "self_hosted": "runs on another self-hosted runner",
}
ORDER = {"pool": 0, "keep_hosted": 1, "already_pool": 2, "insufficient_data": 3}


def settings(cfg):
    """Merged `[recommend]` settings. Raises ValueError for a value that is not a whole number in range."""
    opts = {**DEFAULTS, **((cfg or {}).get("recommend") or {})}
    unknown = set(opts) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"unknown recommend setting {sorted(unknown)[0]}")
    for key, low, high in (("max_pool_minutes", 1, 600), ("min_runs", 1, 1000), ("lookback_days", 0, 365)):
        value = opts[key]
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"recommend.{key} must be a whole number from {low} to {high}")
    return opts


def window_start(now, days, month_start):
    """Start of the window: this month to date when days is 0, otherwise the last `days` days."""
    return month_start(now) if not days else now - days * 86400


def percentile(values, p):
    v = sorted(values)
    k = (len(v) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 1)


def _verdict(kinds, runs, p90, opts):
    if kinds == {"pool"}:
        return "already_pool", "every run used the pool"
    blocking = sorted(kinds - set(POOL_ELIGIBLE) - {"pool"})
    if blocking:
        return "keep_hosted", "; ".join(REASONS.get(kind, f"runs on {kind}") for kind in blocking)
    if runs < opts["min_runs"]:
        return "insufficient_data", f"{runs} of {opts['min_runs']} runs needed"
    if p90 > opts["max_pool_minutes"]:
        return "keep_hosted", f"heavy: p90 {p90:g} min is over {opts['max_pool_minutes']} min"
    return "pool", f"standard Linux, p90 {p90:g} min"


def _timing_summary(samples):
    runs = [sample[0] for sample in samples]
    queues = [sample[1] for sample in samples if sample[1] is not None]
    return {"samples": len(runs), "run_p50_seconds": percentile(runs, 50),
            "run_p90_seconds": percentile(runs, 90), "queue_samples": len(queues),
            "queue_p50_seconds": percentile(queues, 50) if queues else None,
            "queue_p90_seconds": percentile(queues, 90) if queues else None,
            "run_max_seconds": max(runs),
            "near_runtime_limit": sum(RUNTIME_WARNING_SECONDS <= r < RUNTIME_LIMIT_SECONDS for r in runs),
            "at_runtime_limit": sum(r >= RUNTIME_LIMIT_SECONDS for r in runs)}


def recommend(rows, opts, rates_usd, *, window=None, owners=()):
    """Build recommendations from usage_jobs rows.

    rows: dicts with owner, repo, workflow, job_name, kind, minutes; the caller limits them to the window and to
        tracked private repositories. Rows with no workflow or job name (recorded before CIPool stored names,
        or whose job GitHub no longer lists) are never judged; they only add to `unattributed`.
    opts: settings(cfg). rates_usd: usage.rates(...). window: echoed back. owners: owners rows (login,
        allowance_minutes, remaining) to report each account's remaining allowance.

    Returns:
        {"window": {...}, "settings": {...},
         "recommendations": [{"owner", "repo", "workflow", "job", "runs", "minutes", "median_minutes",
                              "p90_minutes", "kinds": [...], "recommendation": "pool" | "already_pool" |
                              "keep_hosted" | "insufficient_data", "reason", "saved_minutes", "saved_usd"}],
         "totals": {"saved_minutes", "saved_usd", "candidates", "unattributed_jobs", "unattributed_minutes"},
         "owners": [{"owner", "allowance_minutes", "remaining_minutes"}]}
    Pool candidates come first by projected saving, then keep_hosted, already_pool and insufficient_data.
    Minutes are rounded billing minutes; saved_minutes are weighted like the router's quota model.
    Timing compares actual execution and queue seconds for assigned jobs. Missing timestamps are omitted.
    """
    groups, unattributed = {}, {"jobs": 0, "minutes": 0}
    latest_timing = {}
    for row in rows:
        minutes = row["minutes"] or 0
        timing_runner = row.get("timing_runner")
        run_seconds = row.get("run_seconds")
        measured = timing_runner in ("hosted", "self_hosted", "unknown") and run_seconds is not None
        if measured and row.get("completed_at") is not None:
            owner = row["owner"]
            latest_timing[owner] = max(row["completed_at"], latest_timing.get(owner, row["completed_at"]))
        if minutes <= 0 and not measured:
            continue  # no billed or measured time
        if not row.get("workflow") or not row.get("job_name"):
            unattributed["jobs"] += 1
            unattributed["minutes"] += minutes
            continue
        key = (row["owner"], row["repo"], row["workflow"], row["job_name"])
        group = groups.setdefault(key, {"minutes": [], "kinds": {}, "timing": {}, "machines": {}})
        if measured:
            sample = (run_seconds, row.get("queue_seconds"))
            group["timing"].setdefault(timing_runner, []).append(sample)
            if timing_runner == "self_hosted" and row.get("machine"):
                group["machines"].setdefault(row["machine"], []).append(sample)
        group["minutes"].append(minutes)
        group["kinds"][row["kind"]] = group["kinds"].get(row["kind"], 0) + minutes

    out, saved_minutes, saved_usd = [], 0, 0.0
    for (owner, repo, workflow, job), group in groups.items():
        durations, kinds = group["minutes"], group["kinds"]
        p90 = percentile(durations, 90)
        verdict, reason = _verdict(set(kinds), len(durations), p90, opts)
        timing = {kind: _timing_summary(samples) for kind, samples in sorted(group["timing"].items())}
        if verdict == "pool" and timing.get("self_hosted", {}).get("at_runtime_limit"):
            verdict, reason = "keep_hosted", "a self-hosted run reached the 40-minute planning limit"
        minutes_saved, usd = 0, 0.0
        if verdict == "pool":
            for kind in POOL_ELIGIBLE:
                minutes_saved += kinds.get(kind, 0) * ROUTER_WEIGHT[kind]
                usd += kinds.get(kind, 0) * rates_usd[kind]
            saved_minutes += minutes_saved
            saved_usd += usd
        out.append({"owner": owner, "repo": repo, "workflow": workflow, "job": job, "runs": len(durations),
                    "minutes": sum(durations), "median_minutes": percentile(durations, 50), "p90_minutes": p90,
                    "kinds": sorted(kinds), "recommendation": verdict, "reason": reason,
                    "timing": timing,
                    "pool_workers": [{"worker": name, **_timing_summary(samples)}
                                     for name, samples in sorted(group["machines"].items())],
                    "saved_minutes": minutes_saved, "saved_usd": round(usd, 2)})
    out.sort(key=lambda r: (ORDER[r["recommendation"]], -r["saved_minutes"], -r["minutes"],
                            r["repo"], r["workflow"], r["job"]))
    return {
        "window": window or {},
        "settings": {key: opts[key] for key in DEFAULTS},
        "recommendations": out,
        "totals": {"saved_minutes": saved_minutes, "saved_usd": round(saved_usd, 2),
                   "candidates": sum(r["recommendation"] == "pool" for r in out),
                   "unattributed_jobs": unattributed["jobs"], "unattributed_minutes": unattributed["minutes"]},
        "owners": [{"owner": o["login"], "allowance_minutes": o["allowance_minutes"],
                    "ledger_synced_at": o.get("ledger_synced_at"),
                    "latest_timed_job_at": latest_timing.get(o["login"]),
                    "remaining_minutes": None if o["remaining"] is None else math.floor(o["remaining"])}
                   for o in owners],
    }


def compare(rows, rates_usd, *, window=None):
    """Per job, how long it ran on standard GitHub-hosted Linux and on the pool, and what the pool saved.

    rows are usage_jobs rows (kind, minutes, run_seconds, queue_seconds, repo, workflow, job_name, and the pool worker as
    machine when its runner record is known; workers holds the median run time on each). A pool run is worth
    what the same job costs hosted: its hosted median run time, rounded up to whole minutes as GitHub bills, at the
    Linux rate. Without hosted runs of that job in the window, the pool run's own billed minutes stand in; that
    overstates the saving when the pool is slower, and the row says so (saving_basis "pool time"). Rows with no
    billed minutes and no timing (skipped, never assigned, untimable) are counted as unrun_jobs, not as runs.
    extra_run_minutes compares only pool runs whose job also has a hosted median (compared_pool_runs); it is None
    when there is none.
    """
    def side():
        return {"runs": 0, "minutes": 0, "run": [], "queue": []}
    groups = {}
    for row in rows:
        kind = row["kind"]
        if kind not in ("pool", "linux"):
            continue  # a pool job replaces a standard Linux hosted job (the workflow contract)
        key = (row["repo"], row["workflow"] or "", row["job_name"] or "")
        sides = groups.setdefault(key, {"hosted": side(), "pool": side(), "unrun": 0, "workers": {}})
        if not row["minutes"] and row["run_seconds"] is None:
            # Skipped, never-assigned or untimable: no runner time to compare or price.
            sides["unrun"] += 1
            continue
        s = sides["pool" if kind == "pool" else "hosted"]
        s["runs"] += 1
        s["minutes"] += row["minutes"] or 0
        if row["run_seconds"] is not None:
            s["run"].append(row["run_seconds"])
            if kind == "pool" and row.get("machine"):
                sides["workers"].setdefault(row["machine"], []).append(row["run_seconds"])
        if row["queue_seconds"] is not None:
            s["queue"].append(row["queue_seconds"])

    def summary(s):
        return {"runs": s["runs"], "billed_minutes": s["minutes"], "timed_runs": len(s["run"]),
                "run_p50_seconds": percentile(s["run"], 50) if s["run"] else None,
                "run_p90_seconds": percentile(s["run"], 90) if s["run"] else None,
                "queue_p50_seconds": percentile(s["queue"], 50) if s["queue"] else None}

    rate = rates_usd["linux"]
    jobs = []
    totals = {"pool_runs": 0, "hosted_runs": 0, "saved_minutes": 0, "saved_usd": 0.0, "extra_run_minutes": None,
              "compared_pool_runs": 0, "pool_runs_priced_from_pool_time": 0, "unrun_jobs": 0}
    for (repo, workflow, job), sides in sorted(groups.items()):
        hosted, pool = summary(sides["hosted"]), summary(sides["pool"])
        hosted_p50, pool_p50 = hosted["run_p50_seconds"], pool["run_p50_seconds"]
        if hosted_p50 is not None:
            basis = "hosted median"
            saved_minutes = pool["runs"] * math.ceil(max(hosted_p50, 1) / 60)
        else:
            basis = "pool time"
            saved_minutes = sides["pool"]["minutes"]
            totals["pool_runs_priced_from_pool_time"] += pool["runs"]
        extra = None
        if hosted_p50 is not None and sides["pool"]["run"]:
            extra = round(sum(r - hosted_p50 for r in sides["pool"]["run"]) / 60, 1)
            totals["extra_run_minutes"] = (totals["extra_run_minutes"] or 0.0) + extra
            totals["compared_pool_runs"] += len(sides["pool"]["run"])
        saved_usd = round(saved_minutes * rate, 2)
        jobs.append({"repo": repo, "workflow": workflow, "job": job, "hosted": hosted, "pool": pool,
                     "slowdown": round(pool_p50 / hosted_p50, 1) if hosted_p50 and pool_p50 is not None else None,
                     "saved_minutes": saved_minutes, "saved_usd": saved_usd, "saving_basis": basis if pool["runs"] else None,
                     "extra_run_minutes": extra, "unrun_jobs": sides["unrun"],
                     "workers": [{"worker": name, "timed_runs": len(runs), "run_p50_seconds": percentile(runs, 50)}
                                 for name, runs in sorted(sides["workers"].items())]})
        totals["pool_runs"] += pool["runs"]
        totals["hosted_runs"] += hosted["runs"]
        totals["saved_minutes"] += saved_minutes
        totals["unrun_jobs"] += sides["unrun"]
    totals["saved_usd"] = round(totals["saved_minutes"] * rate, 2)  # rounded once: per-job rounding would inflate the sum
    if totals["extra_run_minutes"] is not None:
        totals["extra_run_minutes"] = round(totals["extra_run_minutes"], 1)
    return {"window": window, "rate_usd_per_minute": rate, "jobs": jobs, "totals": totals}
