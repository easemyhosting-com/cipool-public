"""Admission for the first live profile, shared by HTTP, the CLI and startup."""
from hashlib import sha256
import json
import sqlite3
import time
from types import SimpleNamespace
from uuid import uuid4

from . import egress, kubernetes, readiness
from .machines import NAME_RE, machine_allows, validate_runner_config

PROFILE = "rootless-linux-docker"
INTENT = "live_intent"
DOCKER = "live_docker_bindings"
WORKER_POLICIES = "live_worker_policies"
# The listed repositories whose GitHub checks passed for the saved approval (casefolded JSON list).
CHECKED = "live_checked_repositories"
# The listed workers whose probes passed in this live session (JSON list). Only they receive runners. A worker held
# back at a restart, or enabled after the approval, joins once a fresh probe of the approved identity passes.
CHECKED_WORKERS = "live_checked_workers"
# The listed workers verified at least once under the current approval (JSON list). A restart may defer only these.
# Unlike CHECKED_WORKERS, a deferral does not remove a worker, so repeated restarts before it rejoins stay eligible.
VERIFIED_WORKERS = "live_verified_workers"
# The [runner] settings the saved approval covers (JSON). When the configuration brings different ones, the controller
# keeps working with these until the owner approves the new ones (hold_approved_runner).
RUNNER = "live_runner"
RUNNER_WAITING = "runner-update-waiting"
DEFERRED = "live-deferred-workers"
BLOCKED = "Live mode refused. Review the readiness checks."
RETRY = "Run cipool readiness --configured on the controller, then retry."
UNSET = object()
UNAVAILABLE = "Readiness could not be evaluated. Check controller state and probe availability. " + RETRY


MAX_WORKERS = 8
MAX_REPOSITORIES = 16
# A worker's connection identity, bound into the approval stamp.
IDENTITY = ("kind", "host", "ssh_user", "container_runtime", "node_id", "backend")
# Worst wins when the same (check, scope) is reported for several workers. Unknown statuses count as failures.
SEVERITY = {"not_applicable": 0, "configured": 0, "pass": 0, "unknown": 2, "fail": 3}


def scope(cfg):
    """(repositories, workers) from [readiness]: `repository` or a `repositories` list, and `worker` or a `workers`
    list."""
    section = cfg.get("readiness")
    if not isinstance(section, dict):
        raise ValueError("Set [readiness] repository (or repositories) and worker (or workers) in config.toml for the "
                         "approved scope.")
    repo, repos = section.get("repository"), section.get("repositories")
    worker, workers = section.get("worker"), section.get("workers")
    if (repo is None) == (repos is None):
        raise ValueError("Set exactly one of [readiness] repository or repositories.")
    if (worker is None) == (workers is None):
        raise ValueError("Set exactly one of [readiness] worker or workers.")
    repos = [repo] if repos is None else repos
    workers = [worker] if workers is None else workers
    if (not isinstance(repos, list) or not 1 <= len(repos) <= MAX_REPOSITORIES
            or any(not isinstance(r, str) for r in repos) or len({r.casefold() for r in repos}) != len(repos)):
        raise ValueError(f"Set [readiness] repository to OWNER/REPO, or repositories to 1-{MAX_REPOSITORIES} distinct "
                         "OWNER/REPO names.")
    if (not isinstance(workers, list) or not 1 <= len(workers) <= MAX_WORKERS
            or any(not isinstance(w, str) or not NAME_RE.fullmatch(w) for w in workers)
            or len(set(workers)) != len(workers)):
        raise ValueError(f"Set [readiness] worker or workers to 1-{MAX_WORKERS} distinct registered worker names.")
    return tuple(readiness.repository(r) for r in repos), tuple(workers)


def confirmation(cfg):
    """The phrase names every repository, then every worker. Repository names contain a slash; worker names cannot."""
    try:
        repos, workers = scope(cfg)
    except ValueError:
        return None
    return f"GO LIVE {' '.join(repos)} {' '.join(workers)}"


def saved_intent(db):
    """The approval in force, or the one a refused startup is still retrying. None in dry run."""
    intent = db.get(INTENT) if db.get("apply") == "1" else pending_approval(db)
    return intent if intent and intent.startswith("approved:") else None


def approved_runner(cfg, db):
    """The approved [runner] settings when the configuration has different ones and nothing else that the approval
    covers has changed, or None.

    The saved settings are used only if they, with today's configuration, give exactly the approved fingerprint, so a
    changed or damaged copy is never used."""
    try:
        intent, held = saved_intent(db), json.loads(db.get(RUNNER) or "null")
        if intent is None or not isinstance(held, dict):
            return None
        bindings = docker_bindings(db)
        if stamp(cfg, db.q, bindings) == intent or stamp({**cfg, "runner": held}, db.q, bindings) != intent:
            return None
        validate_runner_config(held)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return None
    return held


def hold_approved_runner(engine):
    """Keep the approved [runner] settings in use while different ones wait for the owner (approved_runner). A new
    runner image then does not end live mode."""
    engine.waiting_runner = None
    held = approved_runner(engine.cfg, engine.db)
    if held is not None:
        use_runner(engine, held, waiting=engine.cfg["runner"])


def configured_report(cfg, query):
    """(report, whether it used the approved [runner] settings because different ones wait) for cipool readiness
    --configured. While live it tests what the pool runs on, so it explains why a worker waits."""
    def get(key, default=None):
        rows = query("SELECT value FROM settings WHERE key=?", (key,))
        return rows[0]["value"] if rows else default
    held = approved_runner(cfg, SimpleNamespace(q=query, get=get))
    return report(cfg if held is None else {**cfg, "runner": held}, query), held is not None


def use_runner(engine, runner, waiting=None):
    engine.cfg["runner"] = runner  # one assignment: every reader sees the old settings or the new ones, never a mix
    engine.waiting_runner = waiting
    engine.live_blocker = None


def runner_update(engine):
    """What the owner sees about waiting [runner] settings, or None."""
    live = engine.db.is_live()  # first: it takes up settings approved elsewhere, which then wait no longer
    waiting = engine.waiting_runner
    if waiting is None or not live:  # in dry run, going live covers the new settings
        return None
    current = engine.cfg["runner"]
    return {"changes": [{"key": key, "current": str(current.get(key, "")), "new": str(waiting.get(key, ""))}
                        for key in sorted({*current, *waiting})
                        if json.dumps(current.get(key)) != json.dumps(waiting.get(key))],  # 2 and 2.0 differ, as in stamp()
            "confirmation": runner_phrase(waiting)}


def runner_phrase(runner):
    """Names the exact settings, so a phrase typed for one update never approves a later one."""
    return "USE RUNNER " + sha256(json.dumps(runner, sort_keys=True).encode()).hexdigest()[:12]


def waiting_alert(engine):
    """Open the alert while live with settings waiting, and close it otherwise: dry run offers nothing to approve."""
    db = engine.db
    if runner_update(engine) is None:
        db.resolve_alert(RUNNER_WAITING, "controller")
    else:
        db.raise_alert(RUNNER_WAITING, "controller",
                       "New [runner] settings wait for the owner's approval. The pool keeps running with the approved "
                       "ones. Approve the new ones in Settings, or with cipool mode runner.", engine.notify)


def in_force(engine):
    """active() for a running controller. When its own settings are not the approved ones, it takes up the saved approved
    settings, if they give the approved fingerprint: another process (the CLI) or thread has just approved them."""
    db, cfg = engine.db, engine.cfg
    if active(cfg, db):
        return True
    try:
        approved = json.loads(db.get(RUNNER) or "null")
        if not isinstance(approved, dict) or not active({**cfg, "runner": approved}, db):
            return False
        validate_runner_config(approved)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return False
    use_runner(engine, approved)  # settings that waited here are older than this approval: no longer offered
    return True


def inventory(query, repos, workers):
    """(stored rows by listed repository, selected workers, any other enabled repository, any other enabled worker)."""
    marks = ",".join("?" * len(repos))
    rows = query(f"""SELECT r.*, o.enabled AS owner_enabled FROM repos r
                     LEFT JOIN owners o ON o.login=r.owner
                     WHERE r.full_name COLLATE NOCASE IN ({marks}) OR r.enabled=1""", tuple(repos))
    marks = ",".join("?" * len(workers))
    machines = query(f"SELECT * FROM machines WHERE name IN ({marks}) OR enabled=1", tuple(workers))
    listed = {r.casefold() for r in repos}
    stored = {r: next((row for row in rows if row["full_name"].casefold() == r.casefold()), {}) for r in repos}
    selected = {w: next((row for row in machines if row["name"] == w), {}) for w in workers}
    other_repos = any(row["enabled"] and row["full_name"].casefold() not in listed for row in rows)
    other_workers = any(row["enabled"] and row["name"] not in workers for row in machines)
    return stored, selected, other_repos, other_workers


def enabled_repositories(repos, stored):
    """Listed repositories that are admitted now. A listed repository may be disabled at any time: CIPool then starts no
    runner for it (restoring its CI_RUNNER is a separate step), and the approval stays valid for the others."""
    return [repo for repo in repos if (stored.get(repo) or {}).get("enabled") == 1]


def enabled_workers(workers, machines):
    """Listed workers that are admitted now. Like a listed repository, a listed worker may be disabled at any time:
    CIPool starts no runner on it and does not probe it, and the approval stays valid for the others."""
    return [worker for worker in workers if (machines.get(worker) or {}).get("enabled") == 1]


def disabled_worker(machines, worker):
    row = machines.get(worker) or {}
    return bool(row) and row.get("enabled") == 0


def scope_checks(cfg, repos, workers, state):
    stored, machines, other_repos, other_workers = state
    repo_fields = ("enabled", "private", "accessible", "workflow_verified", "owner_enabled")
    exclusive = not (other_repos or other_workers)
    explicit = not cfg.get("auto_enable_private")
    admitted = enabled_repositories(repos, stored)
    repo_rows = []
    for repo in repos:
        row = stored.get(repo) or {}
        if row and row.get("enabled") == 0:
            repo_rows.append(readiness.result(
                "repository_admission", repo, "not_applicable", "controller inventory",
                "Listed but disabled: CIPool starts no runner for it. Enabling it later needs a new readiness run and "
                "approval.", required=False))
            continue
        ready = all(row.get(key) == 1 for key in repo_fields) and row.get("archived") == 0
        repo_rows.append(readiness.result(
            "repository_admission", repo, "pass" if ready else "fail", "controller inventory",
            "The private repository and its account are enabled and the workflow is marked trusted." if ready else
            "Refresh discovery and verify the private repository, account, workflow trust and explicit opt-in."))
    worker_rows = []
    for worker in workers:
        machine = machines.get(worker) or {}
        if disabled_worker(machines, worker):
            worker_rows.append(readiness.result(
                "worker_admission", worker, "not_applicable", "controller inventory",
                "Listed but disabled: CIPool starts no runner on it and does not probe it. Once enabled, it receives "
                "runners only after a fresh probe passes.", required=False))
            continue
        blocked = [repo for repo in (admitted or repos) if not machine_allows(machine, repo)]
        ready = machine.get("enabled") == 1 and (machine.get("slots") or 0) > 0 and not blocked
        worker_rows.append(readiness.result(
            "worker_admission", worker, "pass" if ready else "fail", "controller inventory",
            "The selected worker is enabled with slots and permits every enabled listed repository." if ready else
            "Enable the selected worker with at least one slot and permit every enabled listed repository in its "
            "allow-list."))
    return [
        *repo_rows,
        readiness.result("enabled_repositories", "controller", "pass" if admitted else "fail", "controller inventory",
                         f"{len(admitted)} of {len(repos)} listed repositories are enabled." if admitted else
                         "Enable at least one listed repository."),
        *worker_rows,
        readiness.result("enabled_workers", "controller", "pass" if enabled_workers(workers, machines) else "fail",
                         "controller inventory",
                         f"{len(enabled_workers(workers, machines))} of {len(workers)} listed workers are enabled."
                         if enabled_workers(workers, machines) else "Enable at least one listed worker."),
        readiness.result("exclusive_scope", "controller", "pass" if exclusive else "fail",
                         "controller inventory",
                         "Only the listed repositories and workers may be admitted." if exclusive else
                         "Disable other enabled repositories and workers, or list them in [readiness], before "
                         "confirming this scope."),
        readiness.result("automatic_admission", "controller", "pass" if explicit else "fail",
                         "controller configuration",
                         "Automatic repository admission is off." if explicit else
                         "Set auto_enable_private = false to keep repository admission explicit."),
    ]


def report(cfg, query, *, run=readiness._run, clock=time.time, bindings=None):
    """Use the existing scoped probes. A report can never persist a mode or approval."""
    try:
        repos, workers = scope(cfg)
    except ValueError as error:
        return outcome(None, (), [readiness.result("scope", "controller", "fail", "controller configuration",
                                                    str(error))])
    checks = []
    try:
        state = inventory(query, repos, workers)
    except (OSError, sqlite3.Error):
        return outcome(repos, workers, [unavailable()])
    checks.extend(scope_checks(cfg, repos, workers, state))
    # The worker profile runs once per worker, with the first enabled listed repository; GitHub checks run for each
    # other enabled one. Disabled listed repositories start no runner and are not checked.
    admitted = enabled_repositories(repos, state[0]) or list(repos[:1])
    repo = admitted[0]
    try:
        fixtures = cfg["readiness"].get("egress_targets", [])
        if not isinstance(fixtures, list) or not fixtures or any(not isinstance(item, str) for item in fixtures):
            raise ValueError
        targets = egress.targets_from_args(fixtures)
    except (TypeError, ValueError):
        targets = None
        checks.append(readiness.result("egress_config", "controller", "fail", "controller configuration",
                                       "Set [readiness] egress_targets to approved listening fixtures. " + RETRY))
    profiles = []
    probed = []  # workers whose own evidence is in this report
    index = {(check["check"], check["scope"]): i for i, check in enumerate(checks)}

    def merge(evidence):
        # Controller- and repository-level checks repeat for every worker. Show each (check, scope) once, but keep the
        # worst result: a later failure of a shared check must still block live mode.
        evidence = list(evidence)  # a generator would lose the results any() reads
        if not any(check["required"] for check in evidence):
            raise ValueError("Missing required probe evidence")
        for check in evidence:
            key = (check["check"], check["scope"])
            if key not in index:
                index[key] = len(checks)
                checks.append(check)
            else:
                earlier = checks[index[key]]
                worst = check if SEVERITY.get(check["status"], 3) > SEVERITY.get(earlier["status"], 3) else earlier
                # Required if any worker reported it as required.
                checks[index[key]] = dict(worst, required=earlier["required"] or check["required"])

    for worker in workers:
        if disabled_worker(state[1], worker):
            continue  # starts no runner, so nothing to probe; scope_checks reports it
        try:
            evidence = readiness.report(cfg, repo, worker, state[0][repo], state[1].get(worker) or {},
                                        probe_worker=True, probe_github=True, egress_targets=targets, run=run,
                                        clock=clock, capture_binding=True)
            merge(evidence["checks"])
            if state[1][worker].get("kind") != kubernetes.KIND:
                binding = evidence.get("docker_binding")
                if not binding and readiness.passed(evidence["checks"]):
                    raise ValueError("Missing Docker identity")
                if binding and bindings is not None:
                    bindings[worker] = binding  # also when a check failed: another daemon explains why a worker waits
            profiles.append(evidence.get("profile", PROFILE))
            probed.append(worker)
        except Exception:
            # Probe transport, parsing and configuration failures must never permit live or prevent dry startup.
            checks.append(unavailable(worker))
    # Each worker's probe includes the first repository's GitHub checks. When none completed, run them on their own.
    for other in admitted[1:] if probed else admitted:
        try:
            merge(readiness.repository_checks(cfg, other, state[0][other], clock=clock))
        except Exception:
            checks.append(unavailable())
    return outcome(repos, workers, checks, profiles, checked=admitted, probed=probed)


def unavailable(scope="controller"):
    return readiness.result("readiness", scope, "unknown", "controller readiness", UNAVAILABLE)


def outcome(repos, workers, checks, profiles=(), checked=(), probed=()):
    """checked: the listed repositories whose GitHub checks are in this report. probed: the listed workers whose own
    probes are in it."""
    profile = " + ".join(dict.fromkeys(profiles)) or PROFILE
    return {"profile": profile, "repository": " ".join(repos) if repos else None, "repositories": list(repos or ()),
            "checked_repositories": list(checked), "probed_workers": list(probed),
            "worker": " ".join(workers) if workers else None, "workers": list(workers or ()),
            "ready": readiness.passed(checks), "checks": checks}


def docker_bindings(db):
    bindings = json.loads(db.get(DOCKER, "{}"))
    if not isinstance(bindings, dict):
        raise ValueError("Invalid Docker approval")
    for binding in bindings.values():
        if (not isinstance(binding, list) or len(binding) != 2 or not all(isinstance(s, str) and s for s in binding)
                or not readiness.DOCKER_ENDPOINT.fullmatch(binding[0])):
            raise ValueError("Invalid Docker approval")
    return bindings


def worker_binding(db, worker, *, launching=False):
    """Keep maintenance and cleanup on the approved store until the last runner is gone."""
    enabled = db.get("apply") == "1"
    if not launching and not enabled and not db.one(
            "SELECT 1 FROM runners WHERE machine=? AND state!='gone'", (worker,)):
        return None
    binding = docker_bindings(db).get(worker)
    if db.live_guard and not binding:
        raise ValueError("Missing approved Docker daemon")
    return binding


def stamp(cfg, query, bindings=None):
    """Bind persisted intent to the listed repositories, worker connections, fixtures and runner configuration.

    Enabling or disabling a listed repository leaves the stamp unchanged; enabling an unlisted one voids it."""
    repos, workers = scope(cfg)
    stored, machines, others, other_workers = inventory(query, repos, workers)
    if others or other_workers or cfg.get("auto_enable_private"):
        return None
    identities = [[(stored.get(repo) or {}).get(key) for key in ("github_id", "owner")] for repo in repos]
    bound = (
        cfg["readiness"], cfg["runner"], cfg["fleet_labels"],
        [cfg.get("ssh_hosts", {}).get(worker) for worker in workers],
        # One repository keeps the earlier shape, so an existing single-repository approval stays valid.
        identities[0] if len(repos) == 1 else identities,
        [identity(machines.get(worker) or {}) for worker in workers],
    )
    docker_workers = {w for w in workers if machines[w].get("kind") != kubernetes.KIND}
    if bindings is not None and docker_workers:
        # Every bound daemon must belong to a listed Docker worker. A listed Docker worker without one (disabled when
        # first approved) gets no runner: launch requires its approved daemon, and binding one needs a new approval.
        if not set(bindings) <= docker_workers:
            return None
        bound += (bindings,)
    digest = sha256(json.dumps(bound, sort_keys=True).encode()).hexdigest()
    return f"approved:{digest}"


def active(cfg, db):
    """Keep other processes using the database from activating this controller with a different scope, or with an
    enabled listed repository whose checks were not part of the approval (it was disabled when readiness ran)."""
    try:
        expected = stamp(cfg, db.q, docker_bindings(db))
        if expected is None or expected != db.get(INTENT):
            return False
        repos, workers = scope(cfg)
        return all(repo.casefold() in approved_repositories(db, repos)
                   for repo in enabled_repositories(repos, inventory(db.q, repos, workers)[0]))
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return False


def approved_repositories(db, repos):
    """Casefolded names checked for the saved approval. An approval saved before this list existed covered one
    repository, which readiness required to be enabled."""
    saved = db.get(CHECKED)
    if saved is None:
        return {repos[0].casefold()} if len(repos) == 1 else set()
    return set(json.loads(saved))


PARKED = "live-parked-runners"


def worker_policy(machine):
    """Placement settings outside the connection identity covered by stamp()."""
    return {key: machine[key] for key in ("slots", "class", "allowed", "extra_labels", "arch")}


def can_resume(cfg, db, machine):
    """Only the approved worker with the placement policy checked for this live session."""
    try:
        if not active(cfg, db) or machine["name"] not in scope(cfg)[1]:
            return False
        policies = json.loads(db.get(WORKER_POLICIES, "{}"))
        return isinstance(policies, dict) and policies.get(machine["name"]) == worker_policy(machine)
    except (TypeError, ValueError, KeyError):
        return False


def save(db, live, intent, checked=(), bindings=None, policies=None, workers=None, verified=None, runner=None,
         pending=None):
    """workers: the listed workers checked for this live session. Parking or dry mode leaves the last session's list,
    so a restart can tell which workers that approval verified."""
    names = json.dumps(sorted({repo.casefold() for repo in checked}))
    values = [("apply", str(int(live))), (INTENT, intent), (CHECKED, names)]
    if workers is not None:
        values.append((CHECKED_WORKERS, json.dumps(sorted(set(workers)))))
    if verified is not None:
        values.append((VERIFIED_WORKERS, json.dumps(sorted(set(verified)))))
    values.append((WORKER_POLICIES, json.dumps(policies or {})))
    if runner is not None:
        values.append((RUNNER, json.dumps(runner)))
    if pending is not None:
        values.append((PENDING, json.dumps(pending)))
    if bindings is not None:
        values.append((DOCKER, json.dumps(bindings)))
    db.atomic([("INSERT INTO settings(key,value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                pair) for pair in values])


def dry(db):
    """Invalidate an in-flight live request without waiting for its external checks."""
    with db.operation("mode"):
        save(db, False, f"dry:{uuid4().hex}")
        clear_pending(db)


def approve_runner(engine, provided):
    """While live, check the waiting [runner] settings and switch to them. The pool runs on the approved ones until the
    checks have passed on at least one worker, and keeps running on them if one fails. A busy Kubernetes worker gets no
    new runner until its own check passes (recheck). Runners already started finish on the old image."""
    intent = engine.db.get(INTENT)  # read first: a switch to dry run from here on wins over this approval
    live = engine.db.is_live()
    waiting = engine.waiting_runner
    if waiting is None or not live:
        return outcome(None, (), [readiness.result("runner_update", "controller", "fail", "controller configuration",
                                                    "No runner settings wait for approval.")])
    return enable(engine, provided, expected=intent, runner=waiting)


def enable(engine, provided, *, saved=None, expected=UNSET, runner=None):
    db = engine.db
    cfg = engine.cfg
    phrase = confirmation(cfg)
    update = runner is not None
    if update:
        phrase = phrase and runner_phrase(runner)
    elif saved is None and engine.waiting_runner is not None and db.get("apply") != "1":
        runner = engine.waiting_runner  # a new approval from dry run covers the configuration as it is now
    if runner is not None:
        cfg = {**cfg, "runner": runner}
    if phrase is None:
        return report(cfg, db.q)
    if saved is None and provided != phrase:
        return outcome(*scope(cfg), [readiness.result("live_intent", "controller", "fail", "operator confirmation",
                                                       f"With the owner's approval, confirm exactly: {phrase}")])
    try:
        if expected is UNSET:
            expected = db.get(INTENT)
        before = stamp(cfg, db.q)
        bindings = {}
        decision = report(cfg, db.q, run=engine.run, clock=engine.now, bindings=bindings)
        previous = docker_bindings(db)
        repos, workers = scope(cfg)
        machines = inventory(db.q, repos, workers)[1]
        probed = set(decision.get("probed_workers", ()))
        for worker in workers:
            # A worker this report skipped (disabled when it started) keeps its approved daemon so the approval still
            # matches; it is not placeable until a recheck probes it.
            if worker not in probed and worker in previous and worker not in bindings:
                bindings[worker] = previous[worker]
        deferred, held = [], []
        restored = saved is not None and saved == stamp(cfg, db.q, previous)
        if update or restored:
            # First: a worker that already waits must not keep a busy one from being deferred.
            decision, held = hold_out_waiting_workers(db, decision, workers, machines, bindings, previous, update)
            decision, deferred = defer_busy_workers(db, decision, workers, machines)
            # At a restart the image is a known one. A new one must have run on some worker before it replaces the old.
            if update and (deferred or held) and not probed - {*deferred, *held}:
                decision = dict(decision, ready=False, checks=[*decision["checks"], readiness.result(
                    "runner_update", "controller", "unknown", "tracked runners",
                    "Every worker is busy or waiting for its own check, so none could check the new settings. The pool "
                    "keeps running with the current ones. Try again when a worker is free.")])
        deferred = sorted({*deferred, *held})
        if saved is not None and (saved != stamp(cfg, db.q, previous) or (decision["ready"] and previous != bindings)):
            decision = outcome(decision["repositories"], decision["workers"], profiles=(decision["profile"],), checks=decision["checks"] + [
                readiness.result("live_intent", "controller", "fail", "saved operator confirmation",
                                 "Saved approval is missing or belongs to a different canary. " + RETRY)])
        if not decision["ready"]:
            return decision
        entered = False
        with db.operation("mode"):
            repos, workers = scope(cfg)
            current = inventory(db.q, repos, workers)
            # A listed repository enabled while readiness ran was not checked: ask for a fresh run.
            unchecked = set(enabled_repositories(repos, current[0])) - set(decision.get("checked_repositories", ()))
            approved = stamp(cfg, db.q, bindings)
            if previous != bindings and db.get("apply") == "1":
                return outcome(repos, workers, decision["checks"] + [readiness.result(
                    "docker_identity", "controller", "fail", "live approval",
                    "Drain runners and select dry mode before changing Docker daemons.")])
            for row in db.q("SELECT DISTINCT machine FROM runners WHERE state!='gone'"):
                worker = row["machine"]
                if previous.get(worker) != bindings.get(worker):
                    return outcome(repos, workers, decision["checks"] + [readiness.result(
                        "docker_identity", worker, "fail", "tracked runners",
                        "Drain tracked runners on the approved Docker daemon before changing it.")])
            admission = scope_checks(cfg, repos, workers, current)
            if restored:
                # The settings of a worker that was waiting, or disabled when the checks began, may have changed since.
                in_use = checked_workers(db)
                skipped = {row["scope"] for row in decision["checks"]
                           if row["check"] == "worker_admission" and row["status"] == "not_applicable"}
                idle = {w for w in workers if w in skipped or (in_use is not None and w not in in_use)}
                held = {*held, *(row["scope"] for row in admission if row["check"] == "worker_admission"
                                 and row["status"] == "fail" and row["scope"] in idle)}
                deferred = sorted({*deferred, *held})
            if (approved is not None and before is not None and db.get(INTENT) == expected
                    and not engine.draining.is_set() and not unchecked
                    and before == stamp(cfg, db.q) and readiness.passed(
                        check for check in admission
                        if not (check["check"] == "worker_admission" and check["scope"] in held))):
                policies = {name: worker_policy(current[1][name]) for name in workers}
                # Only workers probed in this decision, not ones enabled while it ran; deferred ones wait for recheck.
                checked = [w for w in decision.get("probed_workers", ()) if w not in deferred]
                # A fresh approval starts over. A restored one keeps what its approval verified; an approval saved
                # before this was recorded checked every listed worker.
                earlier = set() if saved is None and not update else verified_workers(db)
                verified = set(checked) | (set(workers) if earlier is None else earlier)
                save(db, True, approved, decision["checked_repositories"], bindings, policies, checked, verified,
                     cfg["runner"])
                if runner is not None:
                    use_runner(engine, runner)
                clear_pending(db)
                db.resolve_alert(PARKED, "controller")
                db.resolve_alert(REFUSED, "controller")
                deferred_alert(db, deferred)
                entered = True
        if entered:
            waiting_alert(engine)  # may send a notification, so not under the lock: a switch to dry run never waits for it
            return decision
        return outcome(decision["repositories"], decision["workers"], profiles=(decision["profile"],), checks=decision["checks"] + [
            readiness.result("scope_changed", "controller", "unknown", "controller state",
                             "Mode or scope changed while readiness was checked. " + RETRY)])
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return outcome(*scope(cfg), [unavailable()])


def defer_busy_workers(db, decision, workers, machines):
    """On a restart with an unchanged saved approval, a Kubernetes worker whose own tracked runner still holds the
    namespace pod quota cannot run its probe pod. Only that worker's checks are unknown, and it cannot take another
    runner until that one ends anyway. Restore live mode for the other workers and hold this one out of placement until
    a fresh probe passes (recheck). Any failure, or an unknown outside these workers, still blocks.

    Returns (decision, deferred worker names)."""
    before = verified_workers(db)
    candidates = {
        w for w in workers
        if w != "controller"  # the scope of the controller's own checks, which are never deferred
        and (machines.get(w) or {}).get("kind") == kubernetes.KIND and (machines.get(w) or {}).get("enabled") == 1
        and (before is None or w in before)  # verified in the approved session (older approvals checked every worker)
        and db.one("SELECT 1 FROM runners WHERE machine=? AND state!='gone'", (w,))}
    rows = blocking(decision)
    if not rows or any(row["status"] != "unknown" or row["scope"] not in candidates for row in rows):
        return decision, []
    deferred = sorted({row["scope"] for row in rows})
    # Every worker may be busy: live mode still restores routing, and each worker rejoins after its probe passes.
    checks = [dict(check, required=False) if check["scope"] in deferred and check["status"] == "unknown" else check
              for check in decision["checks"]]
    checks += [readiness.result("worker_deferred", w, "not_applicable", "tracked runner",
                                "A CIPool runner still holds this worker's pod quota, so its probe could not run. It "
                                "receives no new runner until a fresh probe passes.", required=False)
               for w in deferred]
    return dict(decision, checks=checks, ready=readiness.passed(checks)), deferred


def hold_out_waiting_workers(db, decision, workers, machines, bindings, approved, update=False):
    """A worker that waits for a passing check (recheck) receives no runner, so it never decides about live mode.

    At a restart with an unchanged approval, no waiting worker's result counts, even when every worker waits: the
    controller returns to exactly what it did before, and routing goes on without those workers, which dry run cannot
    do. Without this rule a second restart could stop a pool that survived the first one. The same goes for a worker
    the owner disabled while the checks ran.
    For new runner settings, only a waiting Docker worker without its approved daemon is left out, because it cannot
    join under this approval at all. Any other failure still refuses them: that worker would be lost to the pool.

    Leaves such a worker's approved daemon, if it has one, in `bindings`. Returns (decision, workers held out)."""
    before = checked_workers(db)
    waiting = set() if before is None else set(workers) - before
    if not update:
        waiting |= set(workers) - set(enabled_workers(workers, machines))
    waiting &= {row["scope"] for row in decision["checks"] if row["required"]}  # was enabled when the checks began
    waiting.discard("controller")  # the scope of the controller's own checks, as in defer_busy_workers
    held = {worker for worker in waiting if (machines.get(worker) or {}).get("kind") != kubernetes.KIND
            and (worker not in approved or bindings.get(worker, approved[worker]) != approved[worker])}
    if not update:
        held |= {row["scope"] for row in blocking(decision) if row["scope"] in waiting}
    for worker in held:
        bindings.pop(worker, None)
        if worker in approved:
            bindings[worker] = approved[worker]
    checks = [dict(check, required=False) if check["scope"] in held and check["status"] != "pass" else check
              for check in decision["checks"]]
    return dict(decision, checks=checks, ready=readiness.passed(checks)), sorted(held)


def deferred_alert(db, deferred):
    db.resolve_alert(DEFERRED, "controller")
    if deferred:
        db.raise_alert(DEFERRED, "controller",
                       f"Live mode runs without {', '.join(deferred)}: busy during the checks, or not passing them yet. "
                       "The controller checks again every few minutes and adds each worker back once it passes. "
                       "cipool readiness --configured shows what is missing. If a Docker worker passes there, its "
                       "daemon is not approved yet: that needs dry run and a new approval.")


def checked_workers(db):
    """Workers that may receive runners in this live session, or None when every enabled listed worker may (an
    approval saved before this list existed)."""
    try:
        names = json.loads(db.get(CHECKED_WORKERS) or "null")
    except ValueError:
        return set()
    return None if names is None else set(names)


def identity(machine):
    """The connection identity stamp() binds for a worker."""
    return [machine.get(key) for key in IDENTITY]


def verified_workers(db):
    """Workers verified under the saved approval, or None for an approval saved before this was recorded (it checked
    every listed worker). Falls back to the placeable list saved by the first version of this feature."""
    for key in (VERIFIED_WORKERS, CHECKED_WORKERS):
        try:
            names = json.loads(db.get(key) or "null")
        except ValueError:
            return set()
        if names is not None:
            return set(names)
    return None


def placeable(db, worker):
    names = checked_workers(db)
    return names is None or worker in names


def admitted_workers(cfg, repos, workers, state):
    return {check["scope"] for check in scope_checks(cfg, repos, workers, state)
            if check["check"] == "worker_admission" and check["status"] == "pass"}


def recheck(engine):
    """While live, probe enabled listed workers that are not yet placeable (held back at a restart, or enabled after
    the approval). A worker joins only when its own checks pass for the approved identity and it may run every enabled
    listed repository, as at a restart; nothing else changes.
    Returns the names that joined."""
    db = engine.db
    # One consistent picture: an approval of new runner settings changes the approval and the settings under this lock.
    with db.operation("mode"):
        if not db.is_live():
            return []
        cfg, intent, names = dict(engine.cfg), db.get(INTENT), checked_workers(db)
    # Another thread takes up approved settings without the lock (in_force), so the copy may be of an earlier approval.
    if names is None or stamp(cfg, db.q, docker_bindings(db)) != intent:
        return []
    repos, workers = scope(cfg)
    state = inventory(db.q, repos, workers)
    stored, machines, _, _ = state
    pending = [w for w in enabled_workers(workers, machines) if w not in names]
    if not pending:
        deferred_alert(db, [])
        return []
    repo = (enabled_repositories(repos, stored) or list(repos[:1]))[0]
    approved = docker_bindings(db)
    targets = egress.targets_from_args(cfg["readiness"].get("egress_targets", []))
    joined = []
    admitted = admitted_workers(cfg, repos, workers, state)
    for worker in pending:
        if engine.draining.is_set():
            return []  # a stopping service starts no new probe
        if worker not in admitted:
            continue
        try:
            evidence = readiness.report(cfg, repo, worker, stored[repo], machines[worker], probe_worker=True,
                                        probe_github=False, egress_targets=targets, run=engine.run,
                                        clock=engine.now, capture_binding=True)
            # Keep every check except the repository's GitHub checks, which this probe skips on purpose (they do not
            # change with the worker). Controller-scope evidence such as the runner settings still counts.
            own = [check for check in evidence["checks"] if check["scope"] != repo]
            if not any(check["required"] and check["scope"] == worker for check in own) or not readiness.passed(own):
                continue
            if machines[worker].get("kind") != kubernetes.KIND and evidence.get("docker_binding") != approved.get(worker):
                continue  # a different daemon needs drain and a new approval
        except Exception:
            continue  # probe transport and parsing failures keep the worker out; the next pass retries
        joined.append(worker)
    if joined:
        with db.operation("mode"):
            # The evidence belongs to this approval and to the workers as probed: a mode change, a new approval or an
            # identity change since then (for example another SSH login) discards it, and the next pass probes again.
            fresh = inventory(db.q, repos, workers)
            now = fresh[1]
            if not (not engine.draining.is_set() and db.is_live() and db.get(INTENT) == intent
                    and checked_workers(db) == names and set(joined) <= admitted_workers(cfg, repos, workers, fresh)
                    and all(identity(now.get(w) or {}) == identity(machines[w]) and (now.get(w) or {}).get("enabled") == 1
                            for w in joined)):
                return []
            verified = (verified_workers(db) or set()) | set(joined)
            db.atomic([("INSERT INTO settings(key,value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                        "value=excluded.value", pair)
                       for pair in ((CHECKED_WORKERS, json.dumps(sorted(names | set(joined)))),
                                    (VERIFIED_WORKERS, json.dumps(sorted(verified))))])
        left = [w for w in pending if w not in joined]
        deferred_alert(db, left)
    return joined


def startup(engine, *, requested=False, force_dry=False, provided=None):
    db = engine.db
    if force_dry:
        dry(db)
        return None
    with db.operation("mode"):
        saved_live = db.get("apply") == "1"
        # A retry still pending from the previous run resumes, unless the operator chose a mode since.
        pending = None if saved_live else pending_approval(db)
        if not saved_live and pending is None and not requested:
            return None
        # Park persisted live mode before doing any network I/O or starting the service loops.
        saved = db.get(INTENT, "") if saved_live else pending
        parked = f"dry:{uuid4().hex}"
        # Recorded together, so a restart that cuts off the checks below finds the approval and checks again.
        save(db, False, parked, pending=None if requested else {"saved": saved, "parked": parked})
    decision = enable(engine, provided, saved=None if requested else saved, expected=parked)
    if (saved_live or pending is not None) and not decision.get("ready"):
        parked_runners_alert(db)
        retrying = not requested and retryable(decision)
        refused_alert(db, decision, retrying)
        if retrying:
            # Checks that could not run now (a probe pod held off by a finishing runner's pod quota, an unreachable
            # API) may pass in a few minutes: the service retries the saved approval (Service, live-retry), and a
            # restart before then resumes it.
            engine.live_retry = (saved, parked)
            db.put(PENDING, json.dumps({"saved": saved, "parked": parked}))
        else:
            clear_pending(db)
    return decision


REFUSED = "live-refused"
PENDING = "live_pending_approval"


def pending_approval(db):
    """The saved approval a refused startup is retrying, if the mode is still the one that startup parked."""
    try:
        pending = json.loads(db.get(PENDING) or "null")
        if (isinstance(pending, dict) and isinstance(pending.get("saved"), str)
                and pending.get("parked") == db.get(INTENT)):
            return pending["saved"]
    except ValueError:
        pass
    return None


def clear_pending(db):
    db.x("DELETE FROM settings WHERE key=?", (PENDING,))


def blocking(decision):
    return [check for check in decision["checks"] if check["required"] and check["status"] != "pass"]


def retryable(decision):
    """Whether only checks that could not be evaluated block. A definite failure needs the operator."""
    rows = blocking(decision)
    return bool(rows) and all(check["status"] == "unknown" for check in rows)


def refused_alert(db, decision, retrying):
    """Keep the latest refusal with the controller state: a container restart loses its log."""
    rows = blocking(decision)
    names = ", ".join(f"{row['check']} [{row['scope']}] {row['status']}" for row in rows[:8])
    more = f" and {len(rows) - 8} more" if len(rows) > 8 else ""
    then = ("The controller retries the saved approval every few minutes." if retrying else
            "Run cipool readiness --configured on the controller and confirm live mode again.")
    db.resolve_alert(REFUSED, "controller")  # replace an earlier refusal's details
    db.raise_alert(REFUSED, "controller",
                   f"Saved live mode was refused at startup, so the controller runs dry. Blocking: {names}{more}. {then}")


def retry(engine, saved, parked):
    """Retry a saved approval refused at startup. Returns True when no further retry is useful: live mode is back,
    the operator chose a mode since, or a check failed outright."""
    db = engine.db
    if db.get(INTENT) != parked:
        return True
    decision = enable(engine, None, saved=saved, expected=parked)
    if decision.get("ready"):
        return True
    if retryable(decision):
        return False
    if db.get(INTENT) == parked:  # not an operator's choice during the check: say what is needed now
        refused_alert(db, decision, retrying=False)
        clear_pending(db)
    return True


def parked_runners_alert(db):
    """Dry run neither reaps nor unblocks, so runners left by a parked live session need the operator."""
    tracked = db.one("SELECT COUNT(*) n FROM runners WHERE state!='gone'")["n"]
    if tracked:
        db.raise_alert(PARKED, "controller",
                       f"Saved live mode started in dry run with {tracked} tracked runner(s). Dry run does not reap "
                       "or unblock them. Remove their containers on the worker and their registrations in GitHub; "
                       "see Roll back or drain a worker. For a permanently destroyed Docker daemon, see retire-runner.")
