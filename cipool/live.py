"""Admission for the first live profile, shared by HTTP, the CLI and startup."""
from hashlib import sha256
import json
import sqlite3
import time
from uuid import uuid4

from . import egress, kubernetes, readiness
from .machines import NAME_RE, machine_allows

PROFILE = "rootless-linux-docker"
INTENT = "live_intent"
DOCKER = "live_docker_bindings"
WORKER_POLICIES = "live_worker_policies"
# The listed repositories whose GitHub checks passed for the saved approval (casefolded JSON list).
CHECKED = "live_checked_repositories"
BLOCKED = "Live mode refused. Review the readiness checks."
RETRY = "Run cipool readiness --configured on the controller, then retry."
UNSET = object()
UNAVAILABLE = "Readiness could not be evaluated. Check controller state and probe availability. " + RETRY


MAX_WORKERS = 8
MAX_REPOSITORIES = 16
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
        try:
            evidence = readiness.report(cfg, repo, worker, state[0][repo], state[1].get(worker) or {},
                                        probe_worker=True, probe_github=True, egress_targets=targets, run=run,
                                        clock=clock, capture_binding=True)
            merge(evidence["checks"])
            if state[1][worker].get("kind") != kubernetes.KIND and readiness.passed(evidence["checks"]):
                binding = evidence.get("docker_binding")
                if not binding:
                    raise ValueError("Missing Docker identity")
                if bindings is not None:
                    bindings[worker] = binding
            profiles.append(evidence.get("profile", PROFILE))
        except Exception:
            # Probe transport, parsing and configuration failures must never permit live or prevent dry startup.
            checks.append(unavailable())
    for other in admitted[1:]:
        try:
            merge(readiness.repository_checks(cfg, other, state[0][other], clock=clock))
        except Exception:
            checks.append(unavailable())
    return outcome(repos, workers, checks, profiles, checked=admitted)


def unavailable():
    return readiness.result("readiness", "controller", "unknown", "controller readiness", UNAVAILABLE)


def outcome(repos, workers, checks, profiles=(), checked=()):
    """checked: the listed repositories whose GitHub checks are in this report."""
    profile = " + ".join(dict.fromkeys(profiles)) or PROFILE
    return {"profile": profile, "repository": " ".join(repos) if repos else None, "repositories": list(repos or ()),
            "checked_repositories": list(checked),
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
    identity = (
        cfg["readiness"], cfg["runner"], cfg["fleet_labels"],
        [cfg.get("ssh_hosts", {}).get(worker) for worker in workers],
        # One repository keeps the earlier shape, so an existing single-repository approval stays valid.
        identities[0] if len(repos) == 1 else identities,
        [[(machines.get(worker) or {}).get(key) for key in ("kind", "host", "ssh_user", "container_runtime", "node_id",
                                                             "backend")] for worker in workers],
    )
    docker_workers = {w for w in workers if machines[w].get("kind") != kubernetes.KIND}
    if bindings is not None and docker_workers:
        if set(bindings) != docker_workers:
            return None
        identity += (bindings,)
    digest = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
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


def save(db, live, intent, checked=(), bindings=None, policies=None):
    names = json.dumps(sorted({repo.casefold() for repo in checked}))
    values = [("apply", str(int(live))), (INTENT, intent), (CHECKED, names)]
    values.append((WORKER_POLICIES, json.dumps(policies or {})))
    if bindings is not None:
        values.append((DOCKER, json.dumps(bindings)))
    db.atomic([("INSERT INTO settings(key,value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                pair) for pair in values])


def dry(db):
    """Invalidate an in-flight live request without waiting for its external checks."""
    with db.operation("mode"):
        save(db, False, f"dry:{uuid4().hex}")
        clear_pending(db)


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
        bindings = {}
        decision = report(cfg, db.q, run=engine.run, clock=engine.now, bindings=bindings)
        previous = docker_bindings(db)
        if saved is not None and (saved != stamp(cfg, db.q, previous) or (decision["ready"] and previous != bindings)):
            decision = outcome(decision["repositories"], decision["workers"], profiles=(decision["profile"],), checks=decision["checks"] + [
                readiness.result("live_intent", "controller", "fail", "saved operator confirmation",
                                 "Saved approval is missing or belongs to a different canary. " + RETRY)])
        if not decision["ready"]:
            return decision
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
            if (approved is not None and before is not None and db.get(INTENT) == expected
                    and not engine.draining.is_set() and not unchecked
                    and before == stamp(cfg, db.q) and readiness.passed(scope_checks(cfg, repos, workers, current))):
                policies = {name: worker_policy(current[1][name]) for name in workers}
                save(db, True, approved, decision["checked_repositories"], bindings, policies)
                clear_pending(db)
                db.resolve_alert(PARKED, "controller")
                db.resolve_alert(REFUSED, "controller")
                return decision
        return outcome(decision["repositories"], decision["workers"], profiles=(decision["profile"],), checks=decision["checks"] + [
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
        # A retry still pending from the previous run resumes, unless the operator chose a mode since.
        pending = None if saved_live else pending_approval(db)
        if not saved_live and pending is None and not requested:
            return None
        # Park persisted live mode before doing any network I/O or starting the service loops.
        saved = db.get(INTENT, "") if saved_live else pending
        parked = f"dry:{uuid4().hex}"
        save(db, False, parked)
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
