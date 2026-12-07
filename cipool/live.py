"""Admission for the first live profile, shared by HTTP, the CLI and startup."""
from hashlib import sha256
import json
import sqlite3
import time
from uuid import uuid4

from . import egress, readiness
from .machines import NAME_RE, machine_allows

PROFILE = "rootless-linux-docker"
INTENT = "live_intent"
BLOCKED = "Live mode refused. Review the readiness checks."
RETRY = "Run cipool readiness --configured on the controller, then retry."
UNSET = object()
UNAVAILABLE = "Readiness could not be evaluated. Check controller state and probe availability. " + RETRY


def scope(cfg):
    section = cfg.get("readiness")
    if not isinstance(section, dict):
        raise ValueError("Set [readiness] repository and worker in config.toml for one approved canary.")
    repo, worker = section.get("repository"), section.get("worker")
    if not isinstance(repo, str) or not isinstance(worker, str) or not NAME_RE.fullmatch(worker):
        raise ValueError("Set [readiness] repository to OWNER/REPO and worker to a registered worker name.")
    return readiness.repository(repo), worker


def confirmation(cfg):
    try:
        repo, worker = scope(cfg)
    except ValueError:
        return None
    return f"GO LIVE {repo} {worker}"


def inventory(query, repo, worker):
    repos = query("""SELECT r.*, o.enabled AS owner_enabled FROM repos r
                     LEFT JOIN owners o ON o.login=r.owner
                     WHERE r.full_name=? COLLATE NOCASE OR r.enabled=1""", (repo,))
    machines = query("SELECT * FROM machines WHERE name=? OR enabled=1", (worker,))
    stored = next((row for row in repos if row["full_name"].casefold() == repo.casefold()), {})
    machine = next((row for row in machines if row["name"] == worker), {})
    other_repos = any(row["enabled"] and row["full_name"] != stored.get("full_name") for row in repos)
    other_workers = any(row["enabled"] and row["name"] != worker for row in machines)
    return stored, machine, other_repos, other_workers


def scope_checks(cfg, repo, worker, state):
    stored, machine, other_repos, other_workers = state
    repo_fields = ("enabled", "private", "accessible", "workflow_verified", "owner_enabled")
    repo_ready = all(stored.get(key) == 1 for key in repo_fields) and stored.get("archived") == 0
    worker_ready = (machine.get("enabled") == 1 and (machine.get("slots") or 0) > 0
                    and machine_allows(machine, repo))
    exclusive = not (other_repos or other_workers)
    explicit = not cfg.get("auto_enable_private")
    return [
        readiness.result("repository_admission", repo, "pass" if repo_ready else "fail", "controller inventory",
                         "The private repository and its account are enabled and the workflow is marked trusted."
                         if repo_ready else
                         "Refresh discovery and verify the private repository, account, workflow trust and explicit opt-in."),
        readiness.result("worker_admission", worker, "pass" if worker_ready else "fail", "controller inventory",
                         "The selected worker is enabled with slots and permits this repository." if worker_ready else
                         "Enable the selected worker with at least one slot and permit this repository in its allow-list."),
        readiness.result("exclusive_scope", "controller", "pass" if exclusive else "fail",
                         "controller inventory",
                         "Only the selected repository and worker may be admitted." if exclusive else
                         "Disable other enabled repositories and workers before confirming this canary."),
        readiness.result("automatic_admission", "controller", "pass" if explicit else "fail",
                         "controller configuration",
                         "Automatic repository admission is off." if explicit else
                         "Set auto_enable_private = false to keep repository admission explicit."),
    ]


def report(cfg, query, *, run=readiness._run, clock=time.time):
    """Use the existing scoped probes. A report can never persist a mode or approval."""
    try:
        repo, worker = scope(cfg)
    except ValueError as error:
        return outcome(None, None, [readiness.result("scope", "controller", "fail", "controller configuration",
                                                      str(error))])
    checks = []
    try:
        state = inventory(query, repo, worker)
    except (OSError, sqlite3.Error):
        return outcome(repo, worker, [unavailable()])
    checks.extend(scope_checks(cfg, repo, worker, state))
    try:
        fixtures = cfg["readiness"].get("egress_targets", [])
        if not isinstance(fixtures, list) or not fixtures or any(not isinstance(item, str) for item in fixtures):
            raise ValueError
        targets = egress.targets_from_args(fixtures)
    except (TypeError, ValueError):
        targets = None
        checks.append(readiness.result("egress_config", worker, "fail", "controller configuration",
                                       "Set [readiness] egress_targets to approved listening fixtures. " + RETRY))
    try:
        evidence = readiness.report(cfg, repo, worker, *state[:2], probe_worker=True, probe_github=True,
                                    egress_targets=targets, run=run, clock=clock)
        probe_checks = evidence["checks"]
        if not any(check["required"] for check in probe_checks):
            raise ValueError("Missing required probe evidence")
        checks.extend(probe_checks)
    except Exception:
        # Probe transport, parsing and configuration failures must never permit live or prevent dry startup.
        checks.append(unavailable())
    return outcome(repo, worker, checks)


def unavailable():
    return readiness.result("readiness", "controller", "unknown", "controller readiness", UNAVAILABLE)


def outcome(repo, worker, checks):
    return {"profile": PROFILE, "repository": repo, "worker": worker,
            "ready": readiness.passed(checks), "checks": checks}


def stamp(cfg, query):
    """Bind persisted intent to the selected repository, worker connection, fixtures and runner configuration."""
    repo, worker = scope(cfg)
    stored, machine, others, other_workers = inventory(query, repo, worker)
    if others or other_workers or cfg.get("auto_enable_private"):
        return None
    identity = (
        cfg["readiness"], cfg["runner"], cfg["fleet_labels"], cfg.get("ssh_hosts", {}).get(worker),
        [stored.get(key) for key in ("github_id", "owner")],
        [machine.get(key) for key in ("kind", "host", "ssh_user", "container_runtime", "node_id")],
    )
    digest = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return f"approved:{digest}"


def active(cfg, db):
    """Keep other processes using the database from activating this controller with a different scope."""
    try:
        expected = stamp(cfg, db.q)
        return expected is not None and expected == db.get(INTENT)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return False


PARKED = "live-parked-runners"


def save(db, live, intent):
    db.x("""INSERT INTO settings(key,value) VALUES ('apply', ?), (?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (str(int(live)), INTENT, intent))


def dry(db):
    """Invalidate an in-flight live request without waiting for its external checks."""
    with db.operation("mode"):
        save(db, False, f"dry:{uuid4().hex}")


def enable(engine, provided, *, saved=None, expected=UNSET):
    db = engine.db
    cfg = engine.cfg
    phrase = confirmation(cfg)
    if phrase is None:
        return report(cfg, db.q)
    if saved is None and provided != phrase:
        return outcome(*scope(cfg), [readiness.result("live_intent", "controller", "fail", "operator confirmation",
                                                       f"With the owner's approval, confirm exactly: {phrase}")])
    try:
        if expected is UNSET:
            expected = db.get(INTENT)
        before = stamp(cfg, db.q)
        decision = report(cfg, db.q, run=engine.run, clock=engine.now)
        if saved is not None and saved != before:
            decision = outcome(decision["repository"], decision["worker"], decision["checks"] + [
                readiness.result("live_intent", "controller", "fail", "saved operator confirmation",
                                 "Saved approval is missing or belongs to a different canary. " + RETRY)])
        if not decision["ready"]:
            return decision
        with db.operation("mode"):
            repo, worker = scope(cfg)
            current = inventory(db.q, repo, worker)
            if (before is not None and db.get(INTENT) == expected and not engine.draining.is_set()
                    and before == stamp(cfg, db.q) and readiness.passed(scope_checks(cfg, repo, worker, current))):
                save(db, True, before)
                db.resolve_alert(PARKED, "controller")
                return decision
        return outcome(decision["repository"], decision["worker"], decision["checks"] + [
            readiness.result("scope_changed", "controller", "unknown", "controller state",
                             "Mode or scope changed while readiness was checked. " + RETRY)])
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return outcome(*scope(cfg), [unavailable()])


def startup(engine, *, requested=False, force_dry=False, provided=None):
    db = engine.db
    if force_dry:
        dry(db)
        return None
    with db.operation("mode"):
        saved_live = db.get("apply") == "1"
        if not saved_live and not requested:
            return None
        # Park persisted live mode before doing any network I/O or starting the service loops.
        saved = db.get(INTENT, "")
        parked = f"dry:{uuid4().hex}"
        save(db, False, parked)
    decision = enable(engine, provided, saved=None if requested else saved, expected=parked)
    if saved_live and not decision.get("ready"):
        parked_runners_alert(db)
    return decision


def parked_runners_alert(db):
    """Dry run neither reaps nor unblocks, so runners left by a parked live session need the operator."""
    tracked = db.one("SELECT COUNT(*) n FROM runners WHERE state!='gone'")["n"]
    if tracked:
        db.raise_alert(PARKED, "controller",
                       f"Saved live mode started in dry run with {tracked} tracked runner(s). Dry run does not reap "
                       "or unblock them. Remove their containers on the worker and their registrations in GitHub; "
                       "see Roll back or drain a worker. Their rows clear on the first reap after live mode returns.")
