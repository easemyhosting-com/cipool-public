"""The controller's own CPU and memory use, per service loop and for the process.

Measure before optimising: the service records each loop cycle's wall-clock and CPU time, and publishes a summary
with process figures to the settings table about once a minute, so `cipool status` (a separate process) and the
dashboard can show it. Nothing here reads account, repository or job data.
"""
from collections import deque
import json
import os
import resource
import sys
import threading
import time

KEY = "controller_stats"
WINDOW = 50  # cycles kept per loop for the rolling percentiles
PUBLISH_EVERY_S = 60
LOG_EVERY_S = 3600


def _percentile(values, p):
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


class LoopStats:
    """Thread-safe rolling wall and CPU times per loop name."""

    def __init__(self, window=WINDOW):
        self._lock = threading.Lock()
        self._window = window
        self._loops = {}

    def record(self, name, wall_s, cpu_s):
        with self._lock:
            loop = self._loops.setdefault(name, {"wall": deque(maxlen=self._window), "cpu": deque(maxlen=self._window),
                                                 "cycles": 0, "max_s": 0.0})
            loop["wall"].append(wall_s)
            loop["cpu"].append(cpu_s)
            loop["cycles"] += 1
            loop["max_s"] = max(loop["max_s"], wall_s)

    def summary(self):
        with self._lock:
            out = {}
            for name, loop in self._loops.items():
                wall, cpu = list(loop["wall"]), list(loop["cpu"])
                out[name] = {"cycles": loop["cycles"], "last_s": _round(wall[-1]), "p50_s": _round(_percentile(wall, 50)),
                             "p95_s": _round(_percentile(wall, 95)), "max_s": _round(loop["max_s"]),
                             "last_cpu_s": _round(cpu[-1]), "p95_cpu_s": _round(_percentile(cpu, 95))}
            return out


def _round(value, digits=3):
    return None if value is None else round(value, digits)


def rss_bytes():
    """Current resident set size, or None where /proc is unavailable."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None


def peak_rss_bytes():
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024  # bytes on macOS, KiB on Linux


def process_stats(db_path, started_at, started_cpu=0.0, now=time.monotonic, cpu=time.process_time):
    """Process figures. cpu_seconds is the process total; the percentage covers only the time since `started_at`
    (a `time.monotonic()` reading, so a wall-clock correction cannot skew it), using the process CPU time recorded then
    (`started_cpu`), so imports and setup before the engine started do not inflate it."""
    cpu_s = cpu()
    uptime = max(now() - started_at, 1e-9)
    try:
        db_bytes = os.path.getsize(db_path) if db_path and db_path != ":memory:" else None
    except OSError:
        db_bytes = None
    rss = rss_bytes()
    mib = 1024 * 1024
    return {"pid": os.getpid(), "uptime_s": round(uptime), "rss_mib": None if rss is None else round(rss / mib, 1),
            "peak_rss_mib": round(peak_rss_bytes() / mib, 1), "cpu_seconds": round(cpu_s, 2),
            "cpu_percent_since_start": round(100 * max(cpu_s - started_cpu, 0.0) / uptime, 2), "threads": threading.active_count(),
            "db_mib": None if db_bytes is None else round(db_bytes / mib, 1)}


def snapshot(engine):
    """Process figures plus per-loop times, as published."""
    return {**process_stats(engine.db.path, engine.started_at, engine.started_cpu), "loops": engine.loop_stats.summary(),
            "written_at": engine.now()}


def publish(engine):
    """Store the snapshot for other processes, and update the process gauges."""
    data = snapshot(engine)
    engine.db.put(KEY, json.dumps(data, separators=(",", ":")))
    from . import telemetry
    telemetry.CONTROLLER_PEAK_RSS.set(data["peak_rss_mib"] * 1024 * 1024)
    telemetry.CONTROLLER_THREADS.set(data["threads"])
    if data["db_mib"] is not None:
        telemetry.CONTROLLER_DB_BYTES.set(data["db_mib"] * 1024 * 1024)
    return data


def read(db, now):
    """The last published snapshot with its age, or None."""
    try:
        data = json.loads(db.get(KEY) or "null")
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    written = data.get("written_at")
    data["age_s"] = None if not isinstance(written, (int, float)) else max(0, round(now - written))
    return data


def summary_line(data):
    """One log line: process figures, then each loop's p95 wall and CPU time."""
    parts = [f"rss {data.get('rss_mib')} MiB (peak {data.get('peak_rss_mib')})",
             f"cpu {data.get('cpu_percent_since_start')}% since start", f"threads {data.get('threads')}",
             f"db {data.get('db_mib')} MiB"]
    for name, loop in sorted((data.get("loops") or {}).items()):
        parts.append(f"{name} p95 {loop.get('p95_s')}s cpu {loop.get('p95_cpu_s')}s ({loop.get('cycles')} cycles)")
    return "cipool stats: " + " · ".join(parts)
