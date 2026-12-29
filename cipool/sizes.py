"""Runner sizes, what each worker accepts, and the rule that suggests a size from measured runs (docs/SIZING.md).

Off unless `[sizes] enabled = true`. Two sizes exist: `standard`, today's runner (placement's budget, or [runner]
cpus and memory), and `small`, whose limits [sizes] sets. A job runs small only after the owner approves it, only
when its measured runs support it, and never after a sign that it ran out of memory: then it is moved back to standard
at once, without asking. A size never changes a job's own workflow, and a small runner takes only the job it was
started for (see docs/SIZING.md#labels).

[sizes] settings:
    enabled = false
    small_cpus = 1.0           # CPU limit of a small runner
    small_memory_mib = 1024    # memory limit of a small runner
    min_runs = 10              # successful measured runs needed before small is suggested
    window_runs = 20           # how many of the latest runs the rule reads
    max_age_days = 60          # runs older than this are not read
    margin_percent = 25        # the highest peak (swap included) plus this margin must fit the small limit
"""
import math, re

SIZES = ("standard", "small")
DEFAULTS = {"enabled": False, "small_cpus": 1.0, "small_memory_mib": 1024, "min_runs": 10, "window_runs": 20,
            "max_age_days": 60, "margin_percent": 25}
# A peak at or above this share of the limit means the job reached it: its real need is unknown.
NEAR_LIMIT = 0.95
MIB = 1024 * 1024
ACCEPTS_RE = re.compile(r"(standard|small):([0-9]{1,2})")


def settings(cfg):
    """The merged [sizes] settings. Raises ValueError."""
    opts = {**DEFAULTS, **((cfg or {}).get("sizes") or {})}
    unknown = set(opts) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"unknown sizes setting {sorted(unknown)[0]}")
    if type(opts["enabled"]) is not bool:
        raise ValueError("sizes.enabled must be true or false")
    cpus = opts["small_cpus"]
    if type(cpus) not in (int, float) or not math.isfinite(cpus) or not 0 < cpus <= 64:
        raise ValueError("sizes.small_cpus must be a number of CPUs above 0")
    for key, low, high in (("small_memory_mib", 128, 1048576), ("min_runs", 3, 1000), ("window_runs", 3, 1000),
                           ("max_age_days", 1, 365), ("margin_percent", 0, 200)):
        if type(opts[key]) is not int or not low <= opts[key] <= high:
            raise ValueError(f"sizes.{key} must be a whole number from {low} to {high}")
    if opts["window_runs"] < opts["min_runs"]:
        raise ValueError("sizes.window_runs must be at least sizes.min_runs")
    return opts


def parse_accepts(text):
    """A worker's rule as stored text, normalized: "" (any size, slots alone limit it) or "SIZE:N,..." such as
    "standard:1,small:1" (at most one standard and one small at the same time) or "small:2" (only small jobs).
    Raises ValueError."""
    if not isinstance(text, str):
        raise ValueError("use text such as standard:1,small:1")
    text = text.strip().replace(" ", "").lower()
    if not text:
        return ""
    caps = {}
    for part in text.split(","):
        match = ACCEPTS_RE.fullmatch(part)
        if not match or match[1] in caps or not 1 <= int(match[2]) <= 32:
            raise ValueError("use SIZE:N pairs such as standard:1,small:1 or small:2, with N from 1 to 32")
        caps[match[1]] = int(match[2])
    return ",".join(f"{size}:{caps[size]}" for size in SIZES if size in caps)


def caps(text):
    """{size: most at once} from a stored rule, or None for "any size". Unreadable stored text admits only standard
    jobs, one at a time: the safe reading."""
    try:
        text = parse_accepts(text or "")
    except ValueError:
        return {"standard": 1}
    if not text:
        return None
    return {size: int(n) for size, n in (part.split(":") for part in text.split(","))}


def admits(rule, counts, size):
    """Whether a worker with this stored rule and {size: active runners} takes one more runner of `size`. Slots, CPU and
    memory are checked separately."""
    limits = caps(rule)
    return limits is None or counts.get(size, 0) < limits.get(size, 0)


def _needed(run):
    """Most memory a run may have needed, in bytes: its peak plus its swap peak, or None without a peak. The two may
    have come at different times, so this can overstate need. Swap nobody reported adds nothing."""
    peak = run.get("memory_peak")
    return None if peak is None else peak + (run.get("swap_peak") or 0)


def suggest(runs, opts, small_limit_mib, small_cpus, standard_cpus):
    """The size the rule suggests for one job on one architecture, as {"size", "reason", "counted", "highest_mib"}.

    runs: that job's finished pool runs, newest first, as cipool.sizing.figures() returns them, already limited to
    window_runs and max_age_days. Conservative: anything unclear keeps standard.
    """
    standard_cpus = standard_cpus or math.inf  # 0: a standard runner has no CPU limit
    counted, highest, cores, cpu_counted, swapped = 0, 0, 0.0, 0, False
    for run in runs:
        if run.get("oom_kills"):
            return {"size": "standard", "reason": "a run ran out of memory", "counted": counted, "highest_mib": None}
        if run.get("oom_kills") is None and run["conclusion"] != "success":
            return {"size": "standard", "reason": "a failed run did not report kills: possibly killed",
                    "counted": counted, "highest_mib": None}
        average = None
        if run.get("cpu_usec") is not None and run.get("duration_s"):
            average = run["cpu_usec"] / 1e6 / run["duration_s"]
            cores = max(cores, average)  # counts even from a run that did not report its memory
        peak, limit = _needed(run), run.get("memory_limit")
        if peak is None:
            continue
        if limit and peak >= NEAR_LIMIT * limit:
            what = ("reached its memory limit" if run["memory_peak"] >= NEAR_LIMIT * limit
                    else "came to at least 95% of its memory limit with swap added")
            return {"size": "standard", "reason": f"a run {what}, so its real need is unknown",
                    "counted": counted, "highest_mib": None}
        highest = max(highest, peak)
        swapped = swapped or bool(run.get("swap_peak"))
        cpu_counted += average is not None and run["conclusion"] == "success"
        if run["conclusion"] == "success":
            counted += 1
    highest_mib = highest // MIB
    label = "highest peak (swap included)" if swapped else "highest peak"
    margin = 1 + opts["margin_percent"] / 100
    if counted < opts["min_runs"]:
        reason = f"{counted} of {opts['min_runs']} successful measured runs"
        return {"size": "standard", "reason": reason, "counted": counted, "highest_mib": highest_mib or None}
    if highest * margin > small_limit_mib * MIB:
        reason = (f"{label} {highest_mib} MiB plus {opts['margin_percent']}% does not fit "
                  f"{small_limit_mib} MiB")
        return {"size": "standard", "reason": reason, "counted": counted, "highest_mib": highest_mib}
    if small_cpus < standard_cpus and cpu_counted < opts["min_runs"]:
        reason = f"small has fewer CPUs, and only {cpu_counted} of {opts['min_runs']} runs measured CPU use"
        return {"size": "standard", "reason": reason, "counted": counted, "highest_mib": highest_mib}
    if small_cpus < standard_cpus and cores * margin > small_cpus:
        reason = f"it used {cores:.2f} cores on average, too many for {small_cpus:g}"
        return {"size": "standard", "reason": reason, "counted": counted, "highest_mib": highest_mib}
    return {"size": "small", "reason": f"{label} {highest_mib} MiB in {counted} runs fits {small_limit_mib} MiB",
            "counted": counted, "highest_mib": highest_mib}


def downgrade_reason(runs, small_limit_mib):
    """Why a job approved as small must go back to standard, from its runs since the approval, or None.

    Any out-of-memory kill, a failed run that did not report its kills (possibly killed as a whole), or a peak (swap
    included) at 95% or more of the small limit is enough."""
    for run in runs:
        if run.get("oom_kills"):
            return "it ran out of memory in a small runner"
        if run.get("oom_kills") is None and run["conclusion"] != "success":
            return "a failed run in a small runner did not report kills: possibly killed"
        peak = _needed(run)
        # A Kubernetes worker's own limits win over the small ones, so the limit the run had counts too.
        limit = min(small_limit_mib * MIB, run.get("memory_limit") or small_limit_mib * MIB)
        if peak is not None and peak >= NEAR_LIMIT * limit:
            if run["memory_peak"] >= NEAR_LIMIT * limit:
                return "it reached the small memory limit"
            return "its peak memory and peak swap together came to at least 95% of the small memory limit"
    return None
