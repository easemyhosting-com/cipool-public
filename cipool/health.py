"""Worker heartbeats, stuck-runner classification and the health settings.

Precedence for every key: per-worker override (machines.health_override) > settings table > `[health]` in
config.toml > DEFAULTS. All validation lives in `validate`, so the CLI, the config loader and the stored values
share one set of rules.
"""
import json

DEFAULTS = {
    "heartbeat_retention_h": 24,
    "stale_heartbeat_s": 300,
    "stuck_runner_s": 21600,  # GitHub's job limit on hosted runners
    # Report stuck runners by default; destructive reaping remains an explicit opt-in.
    "auto_unblock": "report",
}
RANGES = {
    "heartbeat_retention_h": (1, 168),
    "stale_heartbeat_s": (30, 86400),
    "stuck_runner_s": (600, 432000),  # up to 5 days, GitHub's self-hosted job limit
}
AUTO_UNBLOCK = ("off", "report", "reap")
WORKER_SILENT = "worker silent"
PROBE_FAILED = "probe failed"


def validate(key, value):
    """Return the stored form of a setting, or raise ValueError. Accepts text (CLI, database) or TOML values."""
    if key not in DEFAULTS:
        raise ValueError(f"unknown setting {key!r}; known: {', '.join(DEFAULTS)}")
    if key == "auto_unblock":
        if value not in AUTO_UNBLOCK:
            raise ValueError(f"auto_unblock must be one of {', '.join(AUTO_UNBLOCK)}")
        return value
    if isinstance(value, str):
        if not value.strip().isdigit():
            raise ValueError(f"{key} must be a whole number")
        value = int(value)
    if type(value) is not int:
        raise ValueError(f"{key} must be a whole number")
    low, high = RANGES[key]
    if not low <= value <= high:
        raise ValueError(f"{key} must be {low}-{high}")
    return value


def validate_config(cfg):
    """Reject a `[health]` section with unknown keys or invalid values (stops the controller at startup)."""
    if "health" in cfg and not isinstance(cfg["health"], dict):
        raise ValueError("[health] must be a table")
    for key, value in (cfg.get("health") or {}).items():
        try:
            validate(key, value)
        except ValueError as error:
            raise ValueError(f"health.{key}: {error}") from None


def parse_override(text, strict=False):
    """A worker's override as a dict. Invalid stored text is ignored at run time; `strict` raises instead."""
    if not text:
        return {}
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("override must be a JSON object")
        return {key: validate(key, value) for key, value in data.items()}
    except ValueError:
        if strict:
            raise
        return {}


def stored(db):
    """Valid health values from the settings table. A hand-edited invalid value falls through to the next level."""
    out = {}
    marks = ",".join("?" * len(DEFAULTS))
    for row in db.q(f"SELECT key, value FROM settings WHERE key IN ({marks})", tuple(DEFAULTS)):
        try:
            out[row["key"]] = validate(row["key"], row["value"])
        except ValueError:
            pass
    return out


def effective(cfg, table, override=None):
    """{key: (value, source)} after applying precedence. `table` is the result of `stored`."""
    section = cfg.get("health") or {}
    out = {}
    for key, default in DEFAULTS.items():
        for source, layer in (("worker", override or {}), ("settings", table), ("config", section)):
            if key in layer:
                out[key] = (validate(key, layer[key]), source)
                break
        else:
            out[key] = (default, "default")
    return out


def values(cfg, table, override=None):
    return {key: value for key, (value, _) in effective(cfg, table, override).items()}


def classify(runner, now, last_ok, stuck_runner_s, stale_heartbeat_s, completed=False):
    """Reasons a runner is stuck; an empty list means it is not.

    runner: needs `spawned_at`. last_ok: time of the machine's last successful heartbeat, or None.
    completed: GitHub reported a job on this runner as completed.
    """
    reasons = []
    spawned = runner.get("spawned_at")
    seen_ok = last_ok if last_ok is not None else spawned
    if seen_ok is not None and now - seen_ok > stale_heartbeat_s:
        reasons.append(WORKER_SILENT)
    if spawned is not None and not completed and now - spawned > stuck_runner_s:
        reasons.append(f"running {int(now - spawned)}s with no job completion (limit {stuck_runner_s}s)")
    return reasons
