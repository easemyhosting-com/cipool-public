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
            "queue_p90_seconds": percentile(queues, 90) if queues else None}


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
    for row in rows:
        minutes = row["minutes"] or 0
        timing_runner = row.get("timing_runner")
        run_seconds = row.get("run_seconds")
        measured = timing_runner in ("hosted", "self_hosted", "unknown") and run_seconds is not None
        if minutes <= 0 and not measured:
            continue  # no billed or measured time
        if not row.get("workflow") or not row.get("job_name"):
            unattributed["jobs"] += 1
            unattributed["minutes"] += minutes
            continue
        key = (row["owner"], row["repo"], row["workflow"], row["job_name"])
        group = groups.setdefault(key, {"minutes": [], "kinds": {}, "timing": {}})
        if measured:
            group["timing"].setdefault(timing_runner, []).append((run_seconds, row.get("queue_seconds")))
        group["minutes"].append(minutes)
        group["kinds"][row["kind"]] = group["kinds"].get(row["kind"], 0) + minutes

    out, saved_minutes, saved_usd = [], 0, 0.0
    for (owner, repo, workflow, job), group in groups.items():
        durations, kinds = group["minutes"], group["kinds"]
        p90 = percentile(durations, 90)
        verdict, reason = _verdict(set(kinds), len(durations), p90, opts)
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
                    "timing": {kind: _timing_summary(samples) for kind, samples in sorted(group["timing"].items())},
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
                    "remaining_minutes": None if o["remaining"] is None else math.floor(o["remaining"])}
                   for o in owners],
    }
