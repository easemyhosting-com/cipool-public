"""cipool command line. Reads/writes the same SQLite file the service uses."""
import argparse, json, os, signal, sqlite3, sys, threading, time

from . import access as acc, live, machine_history, maint, observations, readiness
from .appauth import AppAuth, run_manifest_flow
from .db import DB
from .engine import Engine, Service, load_config
from .github import GHError
from .server import apply_change, resolve_bind, serve, serve_workers
from .machines import validate_runner_config


def _dur(s):
    s = max(0, int(s))
    return f"{s}s" if s < 90 else f"{s // 60}m" if s < 5400 else f"{s / 3600:.1f}h"


def _table(rows, cols):
    if not rows:
        print("(none)")
        return
    w = [max(len(c), *(len(str(r.get(c, ""))) for r in rows)) for c in cols]
    print("  ".join(c.ljust(x) for c, x in zip(cols, w)))
    for r in rows:
        print("  ".join(str(r.get(c, "")).ljust(x) for c, x in zip(cols, w)))


def cmd_status(e, a):
    s = e.snapshot()
    print(f"mode: {'LIVE' if s['live'] else 'dry run (no runner starts or routing writes)'}")
    ts = s.get("tailscale") or {}
    print(f"tailscale: {ts.get('state', 'unknown').replace('_', ' ')} ({ts.get('detail', '')})")
    if ts.get("state") != "connected":
        print("  " + TAILSCALE_WHY)
    print("\nowners")
    _table([{"owner": o["login"], "type": o.get("account_type") or "user", "target": o["last_target"] or "?",
             "account usage": "?" if o["used"] is None else round(o["used"]),
             "private hosted min": "?" if o["hosted_minutes"] is None or (
                 o["ledger_synced_at"] is None and not o["hosted_jobs"]) else round(o["hosted_minutes"]),
             "allowance": o["allowance_minutes"], "token": "ok" if o["token_ok"] else "BAD"} for o in s["owners"] if o["enabled"]],
           ["owner", "type", "target", "account usage", "allowance", "token", "private hosted min"])
    for o in s["owners"]:
        if o["enabled"] and o.get("billing_note"):
            print(f"  {o['login']}: {o['billing_note']}")
    print("\nmachines")
    _table([{"name": m["name"], "state": "online" if m["online"] else "offline", "slots": m["slots"], "busy": m["busy"],
             "waiting": m["waiting"], "class": m["class"], "runtime": _machine_runtime(m)}
            for m in s["machines"] if m["enabled"]],
           ["name", "state", "slots", "busy", "waiting", "class", "runtime"])
    q = [j for j in s["queue"] if j["status"] == "queued"]
    print(f"\nqueue: {len(q)} queued, {len(s['queue']) - len(q)} running")
    if s.get("unmonitored_queue"):
        print(f"outside queue: {len(s['unmonitored_queue'])} unmonitored (see cipool queue)")
    open_alerts = [x for x in s["alerts"] if not x["resolved_at"]]
    print(f"open alerts: {len(open_alerts)}")
    for x in open_alerts:
        print(f"  ! {x['kind']}: {x['detail']}")
    _print_controller(s.get("controller"))


def _print_controller(c):
    """The service's own CPU and memory use, as it last published them."""
    if not c:
        print("\ncontroller: no figures yet (the running service publishes them about once a minute)")
        return
    age = c.get("age_s")
    when = f"{age}s ago" if age is not None else "unknown time"
    print(f"\ncontroller (published {when}): rss {_mib(c.get('rss_mib'))}, peak {_mib(c.get('peak_rss_mib'))}, "
          f"cpu {c.get('cpu_percent_since_start')}% since start, threads {c.get('threads')}, db {_mib(c.get('db_mib'))}")
    loops = c.get("loops") or {}
    if loops:
        cols = {"cycles": "cycles", "last s": "last_s", "p50 s": "p50_s", "p95 s": "p95_s", "max s": "max_s",
                "last cpu s": "last_cpu_s", "p95 cpu s": "p95_cpu_s"}
        _table([{"loop": name, **{col: _num(loop.get(key)) for col, key in cols.items()}}
                for name, loop in sorted(loops.items())], ["loop", *cols])


def _mib(value):
    return "?" if value is None else f"{value} MiB"


def _num(value):
    return "-" if value is None else value


def cmd_tailscale(e, a):
    if a.action == "connect":
        result = e.connect_tailscale()
        print(result["detail"])
        if result.get("login_url"):
            print("\nOpen this URL to finish sign-in:\n" + result["login_url"])
        if result["state"] == "connected":
            print("Run `cipool discover` to refresh the worker inventory.")
        elif result["state"] == "sidecar":
            print("See docs/guides/tailscale.md for the Docker Compose and Kubernetes setup steps.")
        elif result["state"] == "not_installed":
            print("Install Tailscale on the controller host, then run `cipool tailscale connect` again.")
        return

    snapshot = e.snapshot()
    state = snapshot.get("tailscale") or {}
    peers = [m for m in snapshot["machines"] if m.get("node_id")]
    online = sum(bool(m.get("online")) for m in peers)
    print(f"Tailscale: {state.get('state', 'unknown').replace('_', ' ')} · {online} of {len(peers)} worker peers online")
    if state.get("detail"):
        print("  " + state["detail"])
    if state.get("state") == "connected":
        print("Run `cipool discover` to refresh the worker inventory.")
    else:
        print("Run `cipool tailscale connect` for the host login flow or sidecar setup steps.")


def cmd_queue(e, a):
    s = e.snapshot()
    now = time.time()
    scopes = {"owner": "profile", "branch": "PR"}
    _table([{"id": j["id"], "pri": ("boosted" if j["prioritized"] else
                                    f"via {scopes.get(j['boost_scope'], j['boost_scope'])}" if j["boost_scope"] else j["priority"]),
             "worker": f"{j['placement']['mode']} {j['placement']['machine']}" if j["placement"] else "",
             "repo": j["repo"], "pr": _job_source(j), "job": j["job_name"], "state": j["status"],
             "age": _dur(now - j["created_at"]) if j["created_at"] else "", "runner": j["runner_name"] or "",
             "link": j.get("html_url") or ""}
            for j in s["queue"]], ["id", "pri", *(["worker"] if any(j["placement"] for j in s["queue"]) else []), "repo", "pr", "job", "state", "age", "runner", "link"])

    if s.get("queue_rules"):
        print("\nSaved choices (stay until undone):")
        _table([{"for": r["target"] + (f" · {r['branch']}" if r["branch"] else ""),
                 "priority": "prioritized" if r["prioritized"] else "",
                 "worker": f"{r['machine_mode']} {r['machine']}" if r["machine"] else ""}
                for r in s["queue_rules"]], ["for", "priority", "worker"])

    if s.get("unmonitored_queue"):
        print("\nUnmonitored jobs (last known state only, check GitHub):")
        _table([{"id": j["id"], "repo": j["repo"], "pr": _job_source(j), "job": j["job_name"],
                 "last state": j["status"], "link": j.get("html_url") or ""}
                for j in s["unmonitored_queue"]], ["id", "repo", "pr", "job", "last state", "link"])


def _job_source(j):
    """PR number when GitHub linked one, otherwise the branch."""
    if j.get("pr_number"):
        return f"#{j['pr_number']}"
    return j.get("head_branch") or ""


def _queue_target(a):
    """(scope, target, branch) from a job ID, --profile, or --repo with an optional --branch."""
    if sum(x is not None for x in (a.id, a.profile, a.repo)) != 1 or (a.branch is not None and not (a.repo and a.branch)):
        sys.exit("give one job ID, --profile, or --repo with an optional --branch")
    if a.id is not None:
        return "job", a.id, ""
    return ("owner", a.profile, "") if a.profile else ("branch" if a.branch else "repo", a.repo, a.branch or "")


def cmd_prioritize(e, a):
    scope, target, branch = _queue_target(a)
    if scope == "job":
        err = e.prioritize(target, not a.undo)
        if err:
            sys.exit(err)
        print("priority restored" if a.undo else "provisioning prioritized for up to one hour")
        return
    try:
        e.set_queue_rule(scope, target, branch, prioritized=not a.undo)
    except ValueError as error:
        sys.exit(str(error))
    print("priority restored" if a.undo else "prioritized until undone")


def cmd_place(e, a):
    scope, target, branch = _queue_target(a)
    mode = "any" if a.any else "prefer" if a.prefer else "only"
    try:
        e.set_queue_rule(scope, target, branch, mode=mode, machine=a.prefer or a.only)
    except ValueError as error:
        sys.exit(str(error))
    print("worker choice undone" if a.any else f"{mode} {a.prefer or a.only}")


def cmd_confirm_hosted(e, a):
    err = e.router.confirm_hosted(a.name)
    if err:
        sys.exit(err)
    print("Hosted recovery confirmed.")


def _machine_runtime(machine):
    return machine.get("container_runtime") or ("kubernetes" if machine["kind"] == "kubernetes" else "unknown")


def cmd_machines(e, a):
    state = e.snapshot()
    tags = state.get("worker_tags") or []
    columns = ["name", "use", "slots", "online", "class", "host", "os", "runtime", "docker", "allowed", "busy", "waiting"]
    if tags:
        columns.insert(2, "worker")  # "no": a discovered peer without a worker tag, listed but not configurable
    _table([{"name": m["name"], "use": "yes" if m["enabled"] else "no", "slots": m["slots"],
             "online": "yes" if m["online"] else "no", "class": m["class"], "host": m["host"], "os": m["os"],
             "runtime": _machine_runtime(m), "busy": m["busy"], "waiting": m["waiting"],
             "docker": m.get("docker_mode") or "unknown", "allowed": m.get("allowed") or "all",
             "worker": "yes" if m.get("tagged", True) else "no"}
            for m in state["machines"]], columns)
    if tags and any(not m.get("tagged", True) for m in state["machines"]):
        print(f"\nworker = no: tag the machine with {' or '.join(tags)} in Tailscale, then run `cipool discover`.")


def cmd_repos(e, a):
    rows = [r for r in e.snapshot()["repos"] if not r["archived"]]
    _table([{"repo": r["full_name"], "use": "yes" if r["enabled"] else "no", "pri": r["priority"],
             "max": r["max_slots"], "private": "yes" if r["private"] else "NO", "CI_RUNNER": r["ci_runner"] or ""} for r in rows],
           ["repo", "use", "pri", "max", "private", "CI_RUNNER"])


def cmd_decisions(e, a):
    _table([{"when": time.strftime("%m-%d %H:%M", time.localtime(d["ts"])), "repo": d["repo"], "target": d["target"],
             "applied": d["applied"], "reason": d["reason"][:70]} for d in e.snapshot()["decisions"]],
           ["when", "repo", "target", "applied", "reason"])


def _change(e, kind, data):
    outcome = {}
    with e.db.operation("mode"):
        err = apply_change(e.db, kind, data, outcome=outcome, cfg=e.cfg,
                           actor=machine_history.cli_actor(), source="cli")
    if err:
        sys.exit("error: " + err)
    if outcome.get("disabled"):
        # The disable committed; only automatic recovery was not queued, so the operator must restore by hand.
        print(f"disabled: {outcome['message']}")
        return
    print("ok")


def cmd_repo(e, a):
    d = {"full_name": a.name}
    if a.enable: d["enabled"] = True
    if a.disable: d["enabled"] = False
    if a.priority is not None: d["priority"] = a.priority
    if a.max_slots is not None: d["max_slots"] = a.max_slots
    if a.verify_workflow: d["workflow_verified"] = True
    if a.revoke_workflow: d["workflow_verified"] = False
    _change(e, "repo", d)


MACHINE_CHANGES = ("enable", "disable", "slots", "cls", "ssh_user", "labels", "allow", "reserve_cpus", "reserve_memory",
                   "accepts", "container_engine")


def cmd_machine(e, a):
    if a.remove:
        if any(getattr(a, k) is not None and getattr(a, k) is not False for k in MACHINE_CHANGES):
            sys.exit("Remove a worker separately from other worker changes.")
        try:
            discovered = e.remove_worker(a.name, actor=machine_history.cli_actor(), source="cli")
        except ValueError as error:
            sys.exit(f"error: {error}")
        print("removed" + ("; while Tailscale still lists this device it returns as a new, disabled worker"
                           if discovered else ""))
        return
    d = {"name": a.name}
    if a.enable: d["enabled"] = True
    if a.disable: d["enabled"] = False
    if a.slots is not None: d["slots"] = a.slots
    if a.cls: d["class"] = a.cls
    if a.ssh_user is not None: d["ssh_user"] = a.ssh_user
    if a.labels is not None: d["extra_labels"] = a.labels
    if a.allow is not None: d["allowed"] = a.allow
    if getattr(a, "reserve_cpus", None) is not None: d["reserve_cpus"] = a.reserve_cpus
    if getattr(a, "reserve_memory", None) is not None: d["reserve_memory"] = a.reserve_memory
    if getattr(a, "accepts", None) is not None: d["accepts"] = a.accepts
    if getattr(a, "container_engine", None):
        if len(d) != 1:
            sys.exit("Set the container engine separately from other worker changes.")
        try:
            e.set_container_engine(a.name, a.container_engine, actor=machine_history.cli_actor(), source="cli")
        except ValueError as error:
            sys.exit(str(error))
        print("ok")
        return
    _change(e, "machine", d)


def cmd_owner(e, a):
    d = {"login": a.name}
    if a.allowance is not None: d["allowance_minutes"] = a.allowance
    if a.reserve is not None: d["reserve_minutes"] = a.reserve
    if a.hysteresis is not None: d["hysteresis_minutes"] = a.hysteresis
    if a.enable: d["enabled"] = True
    if a.disable: d["enabled"] = False
    _change(e, "owner", d)


def cmd_mode(e, a):
    if a.value == "runner":
        update = live.runner_update(e)
        if update is None:
            sys.exit("no runner settings wait for approval")
        if a.confirm_live is None:
            _table(update["changes"], ["key", "current", "new"])
            print(f"\nWith the owner's approval: cipool mode runner --confirm-live '{update['confirmation']}'")
            return
    decision = live.approve_runner(e, a.confirm_live) if a.value == "runner" else live.enable(e, a.confirm_live)
    if not decision["ready"]:
        readiness.print_report(decision, file=sys.stderr)
        sys.exit(1)
    print("ok")


def cmd_readiness(a):
    if not a.configured:
        if not a.repo or not a.worker:
            sys.exit("Set --repo and --worker, or use --configured.")
        readiness.cli(a, load_config)
        return
    if a.repo or a.worker or a.probe_worker or a.probe_github or a.probe_egress or a.egress_target or a.min_free_gib != 5:
        sys.exit("--configured uses the configured scope, fixtures and default disk threshold without probe overrides.")
    try:
        with readiness.read_db(a.db) as query:
            decision, held = live.configured_report(load_config(a.config), query)
    except (OSError, sqlite3.Error, ValueError):
        decision, held = live.outcome(None, None, [live.unavailable()]), False
    if held:
        print("Checked with the approved [runner] settings, which the pool uses. The ones in the configuration wait for "
              "approval: see cipool mode runner.", file=sys.stderr)
    readiness.print_report(decision, as_json=a.json)
    if not decision["ready"]:
        sys.exit(1)


def cmd_discover(e, a):
    e.discover()
    print("accounts, repositories and tailnet machines refreshed")
    cmd_machines(e, a)


def cmd_router(e, a):
    if a.apply:
        validate_runner_config(e.cfg["runner"])
        if not e.db.is_live():
            sys.exit("enable live mode before applying routing")
    rows = e.router.run(apply=a.apply, owner_filter=a.owner, repo_filter=a.repo, can_apply=e.db.is_live)
    minutes = lambda value: round(value) if value is not None else "unknown"
    _table([{"repo": r["repo"], "target": r["target"], "used": minutes(r["used"]), "reserve": round(r["reserve"]),
             "left": minutes(r["remaining"]), "written": "yes" if r["applied"] else "no", "reason": r["reason"][:80]} for r in rows],
           ["repo", "target", "used", "reserve", "left", "written", "reason"])
    if not a.apply:
        print("\n(dry run: no CI_RUNNER variable was written; use --apply to write)")


def cmd_watch(e, a):
    try:
        while True:
            if sys.stdout.isatty() and os.environ.get("TERM") not in (None, "", "dumb"):
                print("\033[2J\033[H", end="")
            cmd_status(e, a)
            print()
            cmd_queue(e, a)
            time.sleep(a.every)
    except KeyboardInterrupt:
        pass


# --- GitHub App and auth ------------------------------------------------------
TAILSCALE_WHY = ("Without Tailscale, discovery lists no peers; register workers by SSH address instead. "
                 "Discovery reads the local daemon's peer list and needs no Tailscale admin permission.")
ADMINISTRATION_WHY = (
    "Why Administration (repository) read and write: GitHub requires it to create the just-in-time runners cipool "
    "starts for a repository, and the collaborator-access feature uses it. Without it, runner creation fails, "
    "jobs stay on GitHub-hosted runners, and nothing is pooled.")
def _app(e):
    app = getattr(e.gh.tokens, "app", None) or AppAuth()
    return app


def cmd_app(e, a):
    app = _app(e)
    if a.action == "create":
        slug = run_manifest_flow(a.app_name, a.org, a.port, not a.no_browser, visibility=a.visibility)
        print(f"created GitHub App '{slug}'. Next: enable Device Flow in its settings, then `cipool app install`.")
        print(ADMINISTRATION_WHY)
    elif not app.configured():
        sys.exit("no GitHub App configured yet: run `cipool app create`")
    elif a.action == "install":
        print(f"Install the App on each account (signed in as that account):\n  https://github.com/apps/{app.config()['slug']}/installations/new")
        print(ADMINISTRATION_WHY)
    elif a.action == "status":
        print(f"app: {app.config()['slug']} (id {app.config()['app_id']})")
        try:
            _table(app.installations(), ["account", "type", "id", "repository_selection", "suspended"])
        except Exception as ex:  # noqa: BLE001
            print(f"could not list installations: {ex}")


def cmd_auth(e, a):
    app = _app(e)
    if a.action == "login":
        if not a.owner:
            sys.exit("usage: cipool auth login OWNER")
        if not app.configured():
            sys.exit("no GitHub App configured yet: run `cipool app create`")
        stored = e.db.one("SELECT account_type FROM owners WHERE lower(login)=lower(?)", (a.owner,))
        if stored and stored["account_type"] == "organization":
            sys.exit(f"{a.owner} is an organization: it does not sign in. CIPool reads its usage with the App "
                     "installation once an organization owner accepts the Organization Administration (read) permission.")
        dev = app.device_start()
        print(f"\nOpen {dev['verification_uri']} signed in as '{a.owner}' and enter the code:  {dev['user_code']}\n"
              "Waiting for approval...", flush=True)
        login = app.device_poll(dev, a.owner)
        print(f"signed in as {login}")
    elif a.action == "status":
        for o in e.db.q("SELECT login, account_type FROM owners ORDER BY login"):
            billing = ("installation (organization)" if o["account_type"] == "organization"
                       else e.gh.tokens.kind(o["login"], "plan"))
            print(f"{o['login']:<24} repo token: {e.gh.tokens.kind(o['login'], 'repo'):<7} billing token: {billing}")
            refused = getattr(e.gh.tokens, "refused", {}).get(o["login"])
            if refused:
                print(f"{'':<24} token file refused: {refused}")
    elif a.action == "check":
        rows = []
        for o in e.db.q("SELECT login FROM owners ORDER BY login"):
            lg = o["login"]
            repo_status, _ = e.gh.check_token(lg)
            try:
                import datetime
                d = datetime.datetime.now(datetime.timezone.utc)
                e.gh.billing_usage(lg, d.year, d.month); plan_status = 200
            except Exception as ex:  # noqa: BLE001
                plan_status = getattr(ex, "status", 0)
            rows.append({"owner": lg, "repo_access": repo_status, "billing": plan_status,
                         "repo_via": e.gh.tokens.kind(lg, "repo"), "billing_via": e.gh.tokens.kind(lg, "plan")})
        _table(rows, ["owner", "repo_access", "billing", "repo_via", "billing_via"])
        print("\n(status codes only; 200 is good. No token value is ever printed.)")


# --- optional collaborator invitations -----------------------------------------
def cmd_access(e, a):
    main = e.cfg["main_account"]
    try:
        if a.action == "list":
            try:
                candidates = acc.candidates(e.db, main)
            except sqlite3.Error:
                sys.exit("Repository inventory is unavailable.")
            print(f"Eligible repositories for {candidates['recipient']}:")
            _table([{"repo": row["repo"], "roles": ", ".join(row["roles"])} for row in candidates["repositories"]],
                   ["repo", "roles"])
            return
        grants = []
        for grant in a.grant:
            repo, _, role = grant.partition("=")
            grants.append({"repo": repo, "role": role})
        approved = acc.preview(e.gh, e.db, main, grants)
        print(f"Proposed invitations for {approved.recipient}:")
        _table(approved.display()["grants"], ["repo", "role"])
        if a.action == "plan":
            return
        print("GitHub grants access immediately, without an invitation to accept, when the recipient is a member of "
              "the repository's organization or an Enterprise Managed User in the same enterprise.")
        try:
            confirmed = input("Type INVITE to send these invitations: ").strip() == "INVITE"
        except (EOFError, OSError, RuntimeError, ValueError):
            # Unreadable input is a failure, not a cancellation: exit nonzero so scripts do not treat it as done.
            sys.exit("Could not read confirmation. No invitations sent.")
        except KeyboardInterrupt:
            confirmed = False
        if not confirmed:
            print("Canceled. No invitations sent.")
            return
        try:
            results = acc.apply(e.gh, e.db, e.cfg["main_account"], approved)
        except KeyboardInterrupt:
            sys.exit("Interrupted. Some invitations or grants may already have been made. Check the repositories' "
                     "pending invitations and access in GitHub before retrying.")
        _table(results, ["repo", "role", "outcome", "invitation", "detail"])
        if any(result["outcome"] == "invited" for result in results):
            print("invited: the recipient must accept the invitation in GitHub before access starts.")
        if any(result["outcome"] == "granted" for result in results):
            print("granted: GitHub reports the approved access; there is no invitation to accept.")
        if any(result["outcome"] not in ("invited", "granted") for result in results):
            sys.exit("Some invitations were not confirmed. Review the results and GitHub before retrying.")
    except (ValueError, GHError) as error:
        sys.exit(str(error))


# --- workflow contract, maintenance, stats --------------------------------------
def cmd_workflow(e, a):
    text = open(a.path).read()
    if a.action == "lint":
        _table(maint.lint(text), ["line", "kind", "text"])
        print("\nrouted = reads CI_RUNNER; hosted-linux = can be routed (`cipool workflow patch`); other = left alone on purpose")
    else:
        new, changed = maint.patch(text, exact=a.exact, own=a.own)
        if not changed:
            print("nothing to change"); return
        print(maint.diff(text, new, os.path.basename(a.path)))
        if a.write:
            open(a.path, "w").write(new); print(f"updated lines {changed}")
        else:
            print("(preview only: add --write to modify the file)")


def cmd_maintain(e, a):
    for row in maint.maintain(e.db, e.cfg, e.run, a.apply, a.machine):
        print(f"{row['machine']}\n  disk:   {row['disk']}\n  docker: {row['docker']}")
        for x in row["actions"]: print("  -", x)
    if not a.apply:
        print("\n(report only: add --apply to pull the runner image and prune)")


def cmd_stats(e, a):
    f = lambda v: "" if v is None else _dur(v)
    _table([{"repo": r["repo"], "runner": r["runner"], "jobs": r["jobs"], "queue p50": f(r["queue_p50"]), "queue p90": f(r["queue_p90"]),
             "run p50": f(r["run_p50"]), "run p90": f(r["run_p90"]), "failed": r["failed"]} for r in e.stats(a.days)],
           ["repo", "runner", "jobs", "queue p50", "queue p90", "run p50", "run p90", "failed"])


def cmd_compare(e, a):
    try:
        r = e.comparison(a.owner, a.days)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    f = lambda v: "" if v is None else _dur(v)
    rows = [x for x in r["jobs"] if x["pool"]["runs"] or a.all]
    _table([{"repo": x["repo"], "job": f"{x['workflow']} / {x['job']}" if x["workflow"] else x["job"],
             "hosted runs": x["hosted"]["runs"], "hosted p50": f(x["hosted"]["run_p50_seconds"]),
             "pool runs": x["pool"]["runs"], "pool p50": f(x["pool"]["run_p50_seconds"]),
             "slower": f"{x['slowdown']:g}x" if x["slowdown"] is not None else "",
             "saved min": x["saved_minutes"] or "", "saved $": f"{x['saved_usd']:.2f}" if x["saved_minutes"] else "",
             "basis": x["saving_basis"] or ""} for x in rows],
           ["repo", "job", "hosted runs", "hosted p50", "pool runs", "pool p50", "slower", "saved min", "saved $", "basis"])
    t = r["totals"]
    print(f"\n{r['window']['label']}: {t['pool_runs']} pool run(s) saved about {t['saved_minutes']} hosted minutes "
          f"(${t['saved_usd']:.2f} at ${r['rate_usd_per_minute']}/min).")
    if t["extra_run_minutes"] is None:
        print("No pooled job has a hosted run in this window to compare run time with.")
    else:
        partial = (f" ({t['compared_pool_runs']} of {t['pool_runs']} pool runs have a hosted run of the same job)"
                   if t["compared_pool_runs"] < t["pool_runs"] else "")
        print(f"They took {t['extra_run_minutes']:g} more minutes of run time than the same jobs hosted{partial}.")
    if t["pool_runs_priced_from_pool_time"]:
        print(f"{t['pool_runs_priced_from_pool_time']} pool run(s) had no hosted run of the same job in the window and "
              "are priced from their pool time, which overstates the saving when the pool is slower.")


def cmd_sizing(e, a):
    try:
        r = e.sizing(a.owner, a.days)
    except ValueError as error:
        raise SystemExit(str(error)) from None

    def stat(name, job, unit=""):
        figure = job["figures"][name]
        if figure is None:
            return "not measured"
        return f"{figure['p50']:g}/{figure['p95']:g}/{figure['max']:g}{unit} ({figure['samples']})"

    def known(value):
        return "not measured" if value is None else value
    _table([{"repo": j["repo"], "workflow": j["workflow"], "job": j["job"], "arch": j["arch"],
             "workspace": j["workspace"], "measured": f"{j['measured']} of {j['runs']}",
             "peak MiB": stat("peak_mib", j), "working MiB": stat("working_mib", j),
             "in-memory files MiB": stat("shmem_mib", j), "swap MiB": stat("swap_mib", j),
             "memory stall %": stat("memory_stall_pct", j), "limit hits": stat("limit_hits", j), "cores": stat("avg_cores", j),
             "throttled %": stat("throttled_pct", j), "run s": stat("duration_s", j), "queue s": stat("queue_s", j),
             "limit MiB": known(j["limit_mib"]) or "none", "at limit": known(j["near_limit_runs"]),
             "OOM": known(j["oom_runs"]),
             "suggested": j["suggestion"]["size"] if "suggestion" in j else "",
             "approved": j.get("approved", "")}
            for j in r["jobs"]],
           ["repo", "workflow", "job", "arch", "workspace", "measured", "peak MiB", "working MiB",
            "in-memory files MiB", "swap MiB", "memory stall %", "limit hits", "cores", "throttled %", "run s", "queue s",
            "limit MiB", "at limit", "OOM"]
           + (["suggested", "approved"] if r["sizes"]["enabled"] else []))
    for j in r["jobs"]:
        if "suggestion" in j:
            print(f"{j['repo']} {j['workflow']} / {j['job']} ({j['arch']}): {j['suggestion']['size']}, "
                  f"{j['suggestion']['reason']}" + (f"; moved back: {j['reverted']['reason']}" if j["reverted"] else ""))
    print(f"\nFinished pool jobs in the last {r['window']['days']} days. Each figure is median/95th percentile/highest "
          "(runs that reported it); 'not measured' means no run did. 'at limit': runs whose peak reached 95% "
          "of the memory limit, so their real need is unknown. Advice only: the figures can be forged by the job.")
    steps = [j for j in r["jobs"] if any(j["figures"][k] for k in ("start_s", "setup_s", "containers_s",
                                                                    "checkout_s", "cache_s"))]
    if steps:
        print("\nStart-up time (median/95th percentile/highest seconds, runs that reported it)")
        _table([{"repo": j["repo"], "workflow": j["workflow"], "job": j["job"], "arch": j["arch"],
                 "workspace": j["workspace"], "runner start": stat("start_s", j),
                 "set up job": stat("setup_s", j), "containers": stat("containers_s", j),
                 "checkout": stat("checkout_s", j), "cache": stat("cache_s", j)} for j in steps],
               ["repo", "workflow", "job", "arch", "workspace", "runner start", "set up job", "containers", "checkout", "cache"])


def cmd_size(e, a):
    try:
        e.set_job_size(a.repo, a.workflow, a.job, a.size)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    print("ok")


def cmd_recommend(e, a):
    try:
        r = e.recommendations(a.owner, a.days)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    label = {"pool": "pool", "already_pool": "already pool", "keep_hosted": "keep hosted",
             "insufficient_data": "not enough data"}
    _table([{"repo": x["repo"], "workflow": x["workflow"], "job": x["job"], "runs": x["runs"],
             "p90 min": f"{x['p90_minutes']:g}", "kinds": ",".join(x["kinds"]),
             "recommendation": label[x["recommendation"]], "saved min": x["saved_minutes"] or "",
             "why": x["reason"]} for x in r["recommendations"]],
           ["repo", "workflow", "job", "runs", "p90 min", "kinds", "recommendation", "saved min", "why"])
    timing_rows = [{"repo": x["repo"], "workflow": x["workflow"], "job": x["job"],
                    "runner": kind, "samples": timing["samples"],
                    "run p50/p90 (s)": f"{timing['run_p50_seconds']:g}/{timing['run_p90_seconds']:g}",
                    "max (s)": f"{timing['run_max_seconds']:g}",
                    "32–<40 min": timing["near_runtime_limit"],
                    "40+ min": timing["at_runtime_limit"],
                    "queue samples": timing["queue_samples"],
                    "queue p50/p90 (s)": (f"{timing['queue_p50_seconds']:g}/{timing['queue_p90_seconds']:g}"
                                         if timing["queue_samples"] else "")}
                   for x in r["recommendations"]
                   for kind, timing in [*x["timing"].items(),
                                        *((worker["worker"], worker) for worker in x["pool_workers"])]]
    if timing_rows:
        print("\nMeasured job timing")
        _table(timing_rows, ["repo", "workflow", "job", "runner", "samples", "run p50/p90 (s)",
                             "max (s)", "32–<40 min", "40+ min", "queue samples", "queue p50/p90 (s)"])
        print("Review compatible worker capacity for self-hosted jobs approaching or reaching 40 minutes.")
    t = r["totals"]
    print(f"\n{r['window']['label']}: moving {t['candidates']} job(s) to the pool would save about "
          f"{t['saved_minutes']} hosted minutes (${t['saved_usd']:.2f}).")
    for o in r["owners"]:
        if o["remaining_minutes"] is not None:
            print(f"  {o['owner']}: {o['remaining_minutes']} of {o['allowance_minutes']} hosted minutes left")
        for key, title in (("latest_timed_job_at", "latest measured completion"),
                           ("ledger_synced_at", "verified usage scan through")):
            timestamp = o[key]
            stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(timestamp)) if timestamp is not None else "unknown"
            print(f"  {o['owner']} {title}: {stamp}")
    if t["unattributed_minutes"]:
        print(f"{t['unattributed_minutes']} minutes from {t['unattributed_jobs']} job(s) have no workflow name "
              "yet (recorded by an older version); the next ledger scan fills in this month's.")
    print("Advice only: CIPool does not change workflows or routing because of it. Savings assume the job had "
          "run on the pool for the whole window.")


def cmd_fleethub(e, a):
    key = os.environ.get("FLEETHUB_OBSERVATION_KEY", "") if a.apply else None
    try:
        statuses, skipped = observations.publish(e.db, e.cfg.get("fleethub", {}), e.now(),
                                                  max(30, e.cfg["loop_interval_s"] * 3), key=key)
    except ValueError as error:
        sys.exit(str(error))
    if not a.apply:
        print(f"preview: {len(statuses)} fresh observations, {skipped} skipped")
        return
    outcomes = ", ".join(f"HTTP {status}" if status else "connection failed" for status in statuses) or "none sent"
    print(f"FleetHub: {outcomes}. Skipped: {skipped}.")
    if any(status not in (200, 201) for status in statuses):
        sys.exit(1)


def cmd_health(e, a):
    report = e.health_report()
    now = e.now()
    stuck = {}
    for item in report["stuck_runners"]:
        stuck.setdefault(item["machine"], []).append(f"{item['name']} ({item['reason']})")
    rows = []
    for name, m in report["machines"].items():
        beat = m["heartbeat"]
        if not m["enabled"] and not beat and name not in stuck:
            continue
        rows.append({"machine": name, "heartbeat": "never" if not beat else _dur(now - beat["ts"]) + " ago" +
                     ("" if beat["ok"] else f" ({beat['detail']})"),
                     "load": "" if not beat or beat["load1"] is None else beat["load1"],
                     "ram MiB": "" if not beat or beat["ram_available_mib"] is None else beat["ram_available_mib"],
                     "failed 1h": m["failed_probes_1h"], "silent": "yes" if m["silent"] else "no",
                     "stuck": "; ".join(stuck.get(name, [])) or "-"})
    _table(rows, ["machine", "heartbeat", "load", "ram MiB", "failed 1h", "silent", "stuck"])
    mode = e.health_settings()["auto_unblock"]
    print(f"\nauto_unblock: {mode['value']} (from {mode['source']})")


def cmd_retire_runner(e, a):
    err = e.retire_runner(a.runner, a.worker, a.confirm)
    if err:
        sys.exit("error: " + err)
    print(f"{a.runner}: retired local reservation, worker remains drained")


def cmd_unblock(e, a):
    err = e.unblock(a.runner, force=a.force)
    if err:
        sys.exit("error: " + err)
    print(f"{a.runner}: container removed and runner deregistered")


def cmd_settings(e, a):
    try:
        routing = e.routing_settings()
        if a.key in routing and a.machine:
            raise ValueError(f"{a.key} is a controller-wide routing setting; it has no worker override")
        if a.action == "get":
            current = e.health_settings(a.machine)
            if not a.machine:
                current = {**current, **routing}
            keys = [a.key] if a.key else list(current)
            for key in keys:
                if key not in current:
                    raise ValueError(f"unknown setting {key!r}; known: {', '.join(current)}")
            _table([{"key": k, "value": current[k]["value"], "source": current[k]["source"]} for k in keys],
                   ["key", "value", "source"])
            return
        if not a.key:
            raise ValueError(f"settings {a.action} needs a KEY")
        if a.action == "set" and a.value is None:
            raise ValueError("settings set needs a VALUE")
        value = a.value if a.action == "set" else None
        if a.key in routing:
            e.set_routing_setting(a.key, value)
        else:
            e.set_health_setting(a.key, value, a.machine, actor=machine_history.cli_actor(), source="cli")
    except ValueError as error:
        sys.exit(f"error: {error}")
    print("ok")


def cmd_serve(e, a):
    bind = resolve_bind(a.bind)
    srv = serve(e, bind, a.port)
    workers = serve_workers(e, bind)
    worker_api = workers and threading.Thread(target=workers.serve_forever, name="worker-api", daemon=True)
    svc = Service(e)

    def terminate(_signum, _frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        decision = live.startup(e, requested=a.live, force_dry=a.dry, provided=a.confirm_live)
        if decision is not None and not decision["ready"]:
            e.last_live_readiness = decision
            print("cipool: live mode refused, continuing in dry run.", file=sys.stderr)
            readiness.print_report(decision, file=sys.stderr)
        live.waiting_alert(e)
        svc.start()
        if worker_api:
            worker_api.start()
        print(f"cipool {'LIVE' if e.db.is_live() else 'dry-run'} · dashboard http://{bind}:{a.port}", flush=True)
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # Drain within the supervisor's stop timeout. A second SIGTERM or Ctrl-C ends the wait.
        try:
            still_running = svc.stop()
            if still_running:
                print(f"cipool: stopped before {', '.join(still_running)} finished; "
                      "its unsent writes were not sent", file=sys.stderr, flush=True)
        except KeyboardInterrupt:
            print("cipool: stop signal repeated; exiting without waiting", file=sys.stderr, flush=True)
        finally:
            if workers:
                if worker_api.is_alive():
                    workers.shutdown()
                workers.server_close()
            srv.server_close()
            signal.signal(signal.SIGTERM, previous)


def cmd_outbound(e, a):
    link = e.outbound
    if not link:
        sys.exit("error: outbound workers are off; set url in [outbound_workers]")
    try:
        if a.action == "invite":
            r = link.invite(a.name, a.repo)
            print(f"{r['link']}\n\nPaste this link into the worker within {r['expires_in'] // 60} minutes. It works once.")
        elif a.action == "pending":
            _table([{**r, "repos": ", ".join(r["repos"])} for r in link.pending()], ["id", "name", "words", "arch", "repos"])
        elif a.action == "approve":
            r = link.approve(a.name)
            print(f"{r['code']}\n\nType this code into the worker within {r['expires_in'] // 60} minutes.")
        elif a.action == "decline":
            link.decline(a.name)
            print("ok")
        else:
            link.revoke(a.name, actor=machine_history.cli_actor(), source="cli")
            print("ok")
    except ValueError as error:
        sys.exit(f"error: {error}")


def cmd_history(e, a):
    if not 1 <= a.limit <= 500:
        sys.exit("error: limit must be a whole number from 1 to 500")
    rows = machine_history.recent(e.db, machine=a.machine, limit=a.limit)
    _table([{"when": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["ts"])), "machine": r["machine"],
             "action": r["action"], "actor": r["actor"], "source": r["source"],
             "changes": ", ".join(sorted(r["changes"])) or "-"} for r in rows],
           ["when", "machine", "action", "actor", "source", "changes"])


def cmd_worker(e, a):
    try:
        r = e.worker_bootstrap(a.os, getattr(a, "allow_from", None))
    except ValueError as error:
        sys.exit(str(error))
    if not r["has_key"]:
        sys.exit("no controller SSH key: set CIPOOL_SSH_IDENTITY to the controller's private key path")
    print(r["script"], end="")


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "remote":
        from .remote import main as remote_main
        return remote_main(args[1:])
    p = argparse.ArgumentParser(
        prog="cipool", description="Shared CI runner pool with billing-aware routing",
        epilog="Use 'cipool remote --help' to run commands against an existing controller.",
    )
    p.add_argument("--db"); p.add_argument("--config")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the service (router, dispatcher, dashboard)")
    s.add_argument("--bind"); s.add_argument("--port", type=int, default=8787)
    start_mode = s.add_mutually_exclusive_group()
    start_mode.add_argument("--live", action="store_true", help="request live startup with --confirm-live")
    start_mode.add_argument("--dry", action="store_true", help="discard saved live approval and start in dry run")
    s.add_argument("--confirm-live", metavar="PHRASE", help="type GO LIVE OWNER/REPO WORKER with owner approval")
    s.set_defaults(fn=cmd_serve)
    for n, f, h in (("status", cmd_status, "summary"), ("queue", cmd_queue, "queued and running jobs"),
                    ("machines", cmd_machines, "pool machines"), ("repos", cmd_repos, "repositories"),
                    ("decisions", cmd_decisions, "recent router decisions"), ("discover", cmd_discover, "refresh accounts, repos, tailnet")):
        sub.add_parser(n, help=h).set_defaults(fn=f)
    hi = sub.add_parser("history", help="attributed worker configuration and lifecycle changes")
    hi.add_argument("--machine", help="only this worker")
    hi.add_argument("--limit", type=int, default=50, help="newest N rows (1-500, default 50)")
    hi.set_defaults(fn=cmd_history)
    ts = sub.add_parser("tailscale", help="check or connect the controller to Tailscale")
    ts.add_argument("action", choices=["status", "connect"], nargs="?", default="status")
    ts.set_defaults(fn=cmd_tailscale)
    priority = sub.add_parser("prioritize", help="prioritize runner provisioning for a job, PR branch, repository or profile")
    place = sub.add_parser("place", help="prefer or require a worker for a job, PR branch, repository or profile")
    for x in (priority, place):
        x.add_argument("id", type=int, nargs="?", help="GitHub job ID (a job's priority lasts up to one hour)")
        x.add_argument("--profile", help="GitHub account"); x.add_argument("--repo", help="owner/repo")
        x.add_argument("--branch", help="with --repo: the branch, or the PR's head branch")
    priority.add_argument("--undo", action="store_true")
    priority.set_defaults(fn=cmd_prioritize)
    where = place.add_mutually_exclusive_group(required=True)
    where.add_argument("--prefer", metavar="WORKER", help="use this worker first, or another when it has no room")
    where.add_argument("--only", metavar="WORKER", help="wait for this worker")
    where.add_argument("--any", action="store_true", help="undo the choice")
    place.set_defaults(fn=cmd_place)
    w = sub.add_parser("watch", help="live terminal view"); w.add_argument("--every", type=int, default=3); w.set_defaults(fn=cmd_watch)
    r = sub.add_parser("router", help="one-shot router run (dry run unless --apply)")
    r.add_argument("--apply", action="store_true"); r.add_argument("--owner"); r.add_argument("--repo"); r.set_defaults(fn=cmd_router)
    x = sub.add_parser("repo", help="enable/disable a repo, set priority"); x.add_argument("name", help="owner/repo")
    x.add_argument("--enable", action="store_true"); x.add_argument("--disable", action="store_true")
    x.add_argument("--priority", type=int); x.add_argument("--max-slots", type=int)
    trust = x.add_mutually_exclusive_group()
    trust.add_argument("--verify-workflow", action="store_true", help="confirm pool labels are limited to trusted jobs")
    trust.add_argument("--revoke-workflow", action="store_true")
    x.set_defaults(fn=cmd_repo)
    ch = sub.add_parser("confirm-hosted", help="after manually restoring CI_RUNNER to hosted, verify it and clear recovery")
    ch.add_argument("name", help="owner/repo"); ch.set_defaults(fn=cmd_confirm_hosted)
    m = sub.add_parser("machine", help="enable/disable a machine, set slots"); m.add_argument("name")
    m.add_argument("--enable", action="store_true"); m.add_argument("--disable", action="store_true")
    m.add_argument("--slots", type=int); m.add_argument("--class", dest="cls", choices=["always_on", "opportunistic"])
    m.add_argument("--ssh-user"); m.add_argument("--labels", help="extra runner labels, comma separated")
    m.add_argument("--reserve-cpus", metavar="CPUS|N%",
                   help="CPU this worker keeps free for its host, e.g. 0.5 or 25%%; empty uses [placement]")
    m.add_argument("--reserve-memory", metavar="MIB|N%",
                   help="memory this worker keeps free for its host, e.g. 2048 or 20%%; empty uses [placement]")
    m.add_argument("--accepts", metavar="RULE",
                   help="runner sizes this worker takes at once, e.g. standard:1,small:1 or small:2; '' takes any size")
    m.add_argument("--allow", metavar="LIST",
                   help="accounts (OWNER) or repositories (OWNER/REPO) this worker may run, comma separated; '' allows all")
    m.add_argument("--container-engine", choices=("docker", "podman"),
                   help="select a container engine after draining and disabling the worker")
    m.add_argument("--remove", action="store_true",
                   help="forget a disabled worker that has no runners, with its settings and heartbeats")
    m.set_defaults(fn=cmd_machine)
    o = sub.add_parser("owner", help="billing owner settings"); o.add_argument("name")
    o.add_argument("--allowance", type=int); o.add_argument("--reserve", type=int); o.add_argument("--hysteresis", type=int)
    o.add_argument("--enable", action="store_true"); o.add_argument("--disable", action="store_true"); o.set_defaults(fn=cmd_owner)
    md = sub.add_parser("mode", help="live or dry")
    md.add_argument("value", choices=["live", "dry", "runner"], help="runner: show or approve new [runner] settings")
    md.add_argument("--confirm-live", metavar="PHRASE", help="with owner approval: GO LIVE OWNER/REPO WORKER, or USE RUNNER HASH as shown by mode runner")
    md.set_defaults(fn=cmd_mode)
    ap = sub.add_parser("app", help="GitHub App: create, install, status"); ap.add_argument("action", choices=["create", "install", "status"])
    ap.add_argument("--org", help="create the App under an organisation instead of your user"); ap.add_argument("--app-name", default="cipool")
    ap.add_argument("--port", type=int, default=8788); ap.add_argument("--no-browser", action="store_true"); ap.set_defaults(fn=cmd_app)
    ap.add_argument("--visibility", choices=("private", "public"), default="private",
                    help="private for a single-owner App (default), public when other account owners will install it")
    au = sub.add_parser("auth", help="per-account sign-in and token checks"); au.add_argument("action", choices=["login", "status", "check"])
    au.add_argument("owner", nargs="?"); au.set_defaults(fn=cmd_auth)
    ac = sub.add_parser("access", help="optional GitHub collaborator invitations")
    ac.add_argument("action", choices=["list", "plan", "apply"])
    ac.add_argument("--grant", action="append", default=[], metavar="OWNER/REPO=ROLE",
                    help="select a repository and its read or write role (repeatable)")
    ac.set_defaults(fn=cmd_access)
    wf = sub.add_parser("workflow", help="lint or patch a workflow file for CI_RUNNER routing"); wf.add_argument("action", choices=["lint", "patch"])
    wf.add_argument("path"); wf.add_argument("--write", action="store_true")
    wf.add_argument("--exact", action="store_true", help="patch: give each job its own label, so its runner takes no other job")
    wf.add_argument("--own", action="store_true",
                    help="patch: each job asks only for its own label, which a small runner needs (docs/SIZING.md#labels)")
    wf.set_defaults(fn=cmd_workflow)
    mt = sub.add_parser("maintain", help="disk report; --apply pulls the runner image and prunes"); mt.add_argument("--apply", action="store_true"); mt.add_argument("--machine"); mt.set_defaults(fn=cmd_maintain)
    st = sub.add_parser("stats", help="queue and run times per repo and runner type"); st.add_argument("--days", type=int, default=7); st.set_defaults(fn=cmd_stats)
    cp = sub.add_parser("compare", help="per job: hosted vs pool run time and the hosted cost the pool saved")
    cp.add_argument("--owner"); cp.add_argument("--days", type=int, help="last N days (default: this month to date)")
    cp.add_argument("--all", action="store_true", help="also list jobs that ran only hosted")
    cp.set_defaults(fn=cmd_compare)
    sz = sub.add_parser("sizing", help="per job: memory, CPU and time finished pool jobs used (advice only)")
    sz.add_argument("--owner"); sz.add_argument("--days", type=int, default=30, help="last N days (default 30)")
    sz.set_defaults(fn=cmd_sizing)
    zs = sub.add_parser("size", help="approve a job's runner size: small needs the rule's suggestion; standard always works")
    zs.add_argument("repo"); zs.add_argument("workflow"); zs.add_argument("job")
    zs.add_argument("size", choices=["standard", "small"])
    zs.set_defaults(fn=cmd_size)
    rc = sub.add_parser("recommend", help="which jobs suit the pool and which should stay hosted (advice only)")
    rc.add_argument("--owner"); rc.add_argument("--days", type=int, help="last N days (default: this month to date)")
    rc.set_defaults(fn=cmd_recommend)
    wk = sub.add_parser("worker", help="print the script that prepares a worker's dedicated login")
    wk.add_argument("action", choices=["bootstrap"]); wk.add_argument("--os", required=True, choices=["linux", "macos"])
    wk.add_argument("--from", dest="allow_from", help="CIDRs the controller key may connect from; 'any' for no limit "
                    "(default: tailnet ranges when this controller is on Tailscale)")
    wk.set_defaults(fn=cmd_worker)
    ob = sub.add_parser("outbound", help="connect a worker that only makes outbound HTTPS calls")
    ob.add_argument("action", choices=["invite", "pending", "approve", "decline", "revoke"])
    ob.add_argument("name", nargs="?", help="worker name; for approve and decline, the request ID")
    ob.add_argument("--repo", action="append", default=[], metavar="OWNER/REPO",
                    help="a repository the new worker may run (repeatable, for invite)")
    ob.set_defaults(fn=cmd_outbound)
    hl = sub.add_parser("health", help="worker heartbeats and stuck runners (read only)")
    hl.set_defaults(fn=cmd_health)
    ub = sub.add_parser("unblock", help="remove a stuck runner's container and deregister it")
    ub.add_argument("runner", help="runner name, as shown by `cipool health`")
    ub.add_argument("--force", action="store_true", help="reap even if the runner is not classified stuck")
    ub.set_defaults(fn=cmd_unblock)
    retire = sub.add_parser("retire-runner", help="retire a local reservation after permanent Docker daemon loss")
    retire.add_argument("runner")
    retire.add_argument("--worker", required=True)
    retire.add_argument("--confirm", required=True, help="DAEMON DESTROYED WORKER RETIRE RUNNER")
    retire.set_defaults(fn=cmd_retire_runner)
    se = sub.add_parser("settings", help="health and routing settings: get, set or unset (health keys also per worker with --machine)")
    se.add_argument("action", choices=["get", "set", "unset"]); se.add_argument("key", nargs="?")
    se.add_argument("value", nargs="?"); se.add_argument("--machine", help="read or write this worker's override")
    se.set_defaults(fn=cmd_settings)
    hub = sub.add_parser("fleethub", help="preview or publish mapped host observations")
    hub.add_argument("--apply", action="store_true")
    hub.set_defaults(fn=cmd_fleethub)
    rd = sub.add_parser("readiness", help="report evidence for one repository and rootless Linux Docker worker")
    rd.add_argument("--repo", metavar="OWNER/REPO")
    rd.add_argument("--worker", help="registered worker name")
    rd.add_argument("--configured", action="store_true", help="evaluate the configured live profile without changing mode")
    rd.add_argument("--probe-worker", action="store_true", help="run read-only checks on the selected worker")
    rd.add_argument("--probe-egress", action="store_true",
                    help="include worker checks and test network access from a throwaway runner container")
    rd.add_argument("--egress-target", action="append", default=[], metavar="KIND=ADDRESS:PORT",
                    help="approved listening fixture for tailnet, lan, metadata, sibling or host (repeatable)")
    rd.add_argument("--probe-github", action="store_true", help="check the selected repository and App on GitHub")
    rd.add_argument("--min-free-gib", type=int, default=5, help="required free space in the Docker data root (default: 5)")
    rd.add_argument("--json", action="store_true", help="emit a machine-readable report")
    rd.set_defaults(fn=cmd_readiness)
    a = p.parse_args(args)
    if a.fn is cmd_readiness:
        a.fn(a)
        return
    db = DB(a.db)
    if a.cmd == "mode" and a.value == "dry":
        live.dry(db)
        print("ok")
        return
    e = Engine(db, cfg=load_config(a.config))
    live.hold_approved_runner(e)
    db.live_guard = lambda: live.in_force(e)
    a.fn(e, a)


if __name__ == "__main__":
    exit_code = main()
    if exit_code:
        raise SystemExit(exit_code)
