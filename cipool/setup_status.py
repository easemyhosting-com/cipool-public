"""Connector and onboarding status for the dashboard, derived from an engine snapshot.

Pure functions: no network, Docker or SSH calls. Everything here reads the snapshot,
the loaded config and the process environment, so the dashboard can poll it cheaply.
"""
import re

from .machines import validate_runner_config

CONNECTED, CONFIGURED, NEEDS_ACTION, NOT_CONNECTED, OPTIONAL, PLANNED = (
    "connected", "configured", "needs_action", "not_connected", "optional", "planned")
DONE, ACTIVE, TODO, LOCKED = "done", "active", "todo", "locked"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,33}$")


def install_url(snapshot):
    slug = (snapshot.get("auth") or {}).get("slug") or ""
    return f"https://github.com/apps/{slug}/installations/new" if SLUG_RE.fullmatch(slug) else None


def _plural(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _runner_ready(cfg):
    try:
        validate_runner_config(cfg.get("runner") or {})
    except ValueError:
        return False
    return True


def _estimating(o):
    return o.get("usage_mode") == "estimate"


def _estimate_ready(o, snapshot):
    """Estimate mode covers usage only while the usage ledger is enabled."""
    return _estimating(o) and snapshot.get("usage_ledger_enabled", True) is not False


def _organization(owner):
    return owner.get("account_type") == "organization"


def _usage_access(owner, signed):
    """True when the account's usage sign-in can still be used.

    A saved sign-in file is not enough: it must be refreshable or unexpired, and recent usage reads must not
    be failing repeatedly. Organizations never sign in: the App installation reads their usage, so they are
    covered while the installation works and the latest read did not fail (billing_note is empty).
    """
    if _organization(owner):
        return bool(owner.get("token_ok")) and not owner.get("billing_note") and int(owner.get("fail_count") or 0) < 3
    status = signed.get(owner["login"]) or {}
    if not status.get("signed_in"):
        return False
    expires = status.get("expires_in_s")
    usable = bool(status.get("refreshable")) or expires is None or expires > 0
    return usable and int(owner.get("fail_count") or 0) < 3


def _usage_split(snapshot):
    """(exact, estimated): accounts with a usable sign-in, and accounts opted into estimates."""
    owners = snapshot.get("owners", [])
    signed = (snapshot.get("auth") or {}).get("owners") or {}
    exact = sum(1 for o in owners if not _estimating(o) and _usage_access(o, signed))
    return exact, sum(1 for o in owners if _estimate_ready(o, snapshot))


def _billing_counts(snapshot):
    """Accounts with usage covered: usable sign-in (exact) or opted into estimates. Returns (covered, total)."""
    exact, estimated = _usage_split(snapshot)
    return exact + estimated, len(snapshot.get("owners", []))


def _connector(cid, group, name, status, summary, action=None):
    return {"id": cid, "group": group, "name": name, "status": status, "summary": summary, "action": action}


def integrations(snapshot, cfg, env):
    auth = snapshot.get("auth") or {}
    owners = snapshot.get("owners", [])
    private_repos = [r for r in snapshot.get("repos", []) if r.get("private") and not r.get("archived")]
    machines = snapshot.get("machines", [])
    app_accounts = [o for o in owners if o.get("token_ok") and o.get("token_kind") == "app"]
    enabled = [m for m in machines if m.get("enabled")]
    out = []

    if auth.get("configured"):
        out.append(_connector("github_app", "github", "GitHub App", CONFIGURED,
                              f"{_plural(len(app_accounts), 'account')} with App access · "
                              f"{_plural(len(private_repos), 'private repo')}",
                              "invite" if install_url(snapshot) else None))
    else:
        out.append(_connector("github_app", "github", "GitHub App", NOT_CONNECTED, "No App configured", "create_app"))

    covered, total = _billing_counts(snapshot)
    exact, estimated = _usage_split(snapshot)
    split = f"{exact} exact · {estimated} estimated"
    if any(_estimating(o) and not _estimate_ready(o, snapshot) for o in owners):
        split += " · usage ledger off: enable [usage] or use exact billing"
    if not auth.get("configured"):
        billing = (NOT_CONNECTED, "Create the GitHub App first", None)
    elif total and covered == total:
        billing = (CONNECTED, split, None)
    elif total:
        # Only personal accounts can act by signing in; an organization owner accepts the App's permission instead.
        signs_in = any(not _organization(o) and not _estimate_ready(o, snapshot)
                       and not _usage_access(o, auth.get("owners") or {}) for o in owners)
        pending = "" if signs_in else " · organization must accept the App's permission"
        billing = (NEEDS_ACTION, f"{covered} of {total} covered · {split}{pending}",
                   "authorize_billing" if signs_in else None)
    else:
        billing = (NEEDS_ACTION, "No accounts yet", "authorize_billing")
    out.append(_connector("billing", "github", "Usage access", *billing))

    fallback = [o for o in owners if o.get("token_ok") and o.get("token_kind") in ("pat", "gh")]
    out.append(_connector("token_fallback", "github", "Token fallback", CONNECTED if fallback else OPTIONAL,
                          f"Used by {_plural(len(fallback), 'account')}" if fallback else "Not used"))

    slots = sum(int(m.get("slots") or 0) for m in enabled)
    if enabled:
        workers = (CONNECTED, f"{_plural(len(enabled), 'worker')} · {_plural(slots, 'slot')}", None)
    elif machines:
        workers = (NEEDS_ACTION, f"{_plural(len(machines), 'machine')} found, none enabled", "add_worker")
    else:
        workers = (NOT_CONNECTED, "No workers", "add_worker")
    out.append(_connector("ssh_workers", "compute", "SSH workers", *workers))

    peers = [m for m in machines if m.get("node_id")]
    ts_state = (snapshot.get("tailscale") or {}).get("state")
    if ts_state == "not_installed":
        tailscale = (NOT_CONNECTED, "Not installed · discovery off")
    elif ts_state == "logged_out":
        tailscale = (NEEDS_ACTION, "Installed but logged out · discovery off")
    elif ts_state == "connected":
        online = sum(bool(m.get("online")) for m in peers)
        tailscale = (CONNECTED, f"{online} of {len(peers)} worker peers online" if peers
                     else "Connected · no worker peers discovered")
    else:
        tailscale = (NEEDS_ACTION, "Connection state unavailable · check Tailscale")
    out.append(_connector("tailscale", "compute", "Tailscale", *tailscale))

    if _runner_ready(cfg):
        out.append(_connector("runner_image", "compute", "Runner image", CONNECTED, "Pinned by digest"))
    else:
        out.append(_connector("runner_image", "compute", "Runner image", NEEDS_ACTION, "Required for live mode",
                              "configure_runner"))

    out.append(_connector("ntfy", "observability", "ntfy alerts",
                          CONNECTED if cfg.get("ntfy_url") else NOT_CONNECTED,
                          "Sending alerts" if cfg.get("ntfy_url") else "Dashboard only"))

    port = env.get("CIPOOL_METRICS_PORT")
    if port:
        metrics = (CONNECTED, f"{env.get('CIPOOL_METRICS_BIND', '127.0.0.1')}:{port}")
    else:
        metrics = (NOT_CONNECTED, "Metrics listener off")
    out.append(_connector("prometheus", "observability", "Prometheus", *metrics))

    otlp = env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or env.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    out.append(_connector("otlp", "observability", "OTLP tracing",
                          CONNECTED if otlp else NOT_CONNECTED, "Exporting spans" if otlp else "No endpoint"))

    mapped = len(((cfg.get("fleethub") or {}).get("machines")) or {})
    out.append(_connector("fleethub", "optional", "FleetHub", CONNECTED if mapped else OPTIONAL,
                          f"{_plural(mapped, 'machine')} mapped"))
    out.append(_connector("kubernetes_arc", "optional", "Kubernetes ARC", PLANNED,
                          "Read-only view of ARC scale sets"))
    return out


def _next_action(configured, repo_access, billing, organization=False):
    # Billing sign-in and install links both need the App, so suggest nothing until it exists.
    if not configured or (repo_access and billing):
        return None
    if not repo_access:
        return "install_app"
    return None if organization else "authorize_billing"  # organizations have no sign-in to offer


def github_detail(snapshot):
    auth = snapshot.get("auth") or {}
    signed = auth.get("owners") or {}
    accounts = []
    for o in snapshot.get("owners", []):
        login = o["login"]
        repos = [r for r in snapshot.get("repos", []) if r.get("owner") == login and r.get("private")]
        billing = _usage_access(o, signed)
        estimate = _estimating(o)
        accounts.append({"login": login, "account_type": o.get("account_type") or "user",
                         "billing_note": o.get("billing_note") or "",
                         "private_repos": len(repos), "repo_access": bool(o.get("token_ok")),
                         "app_access": bool(o.get("token_ok") and o.get("token_kind") == "app"),
                         "billing_authorized": billing,
                         "remaining_minutes": o.get("remaining"),
                         "usage_mode": "estimate" if estimate else "auto",
                         "usage_source": o.get("usage_source") or None,
                         "pool_minutes": o.get("pool_minutes") or 0,
                         "pool_saved_usd": o.get("pool_saved_usd") or 0,
                         "next_action": _next_action(bool(auth.get("configured")), bool(o.get("token_ok")),
                                                     billing if not estimate else _estimate_ready(o, snapshot),
                                                     _organization(o))})
    return {"configured": bool(auth.get("configured")), "slug": auth.get("slug") or "",
            "app_owner": auth.get("owner_login") or None,
            "app_owner_type": auth.get("owner_type") or None,
            "install_url": install_url(snapshot), "accounts": accounts}


def _connection_status(machine):
    connection = machine.get("connection")
    return connection.get("status") if isinstance(connection, dict) else None


def onboarding(snapshot, cfg):
    auth = snapshot.get("auth") or {}
    owners = snapshot.get("owners", [])
    repos = snapshot.get("repos", [])
    private_repos = [r for r in repos if r.get("private") and not r.get("archived") and r.get("accessible", True)]
    machines = snapshot.get("machines", [])
    enabled_private_repos = [r for r in private_repos if r.get("enabled")]
    enabled_workers = [m for m in machines if m.get("enabled") and int(m.get("slots") or 0) > 0]
    authorized, total = _billing_counts(snapshot)
    exact, estimated = _usage_split(snapshot)
    runner_ready = _runner_ready(cfg)

    checks = [
        ("connect_github", "Connect GitHub",
         bool(auth.get("configured")) and any(o.get("token_ok") and o.get("token_kind") == "app" for o in owners)),
        ("authorize_billing", "Allow reading usage", total > 0 and authorized == total),
        ("choose_repositories", "Choose repositories", bool(enabled_private_repos)),
        ("add_worker", "Add a worker", bool(enabled_workers)),
        ("review_routing", "Review workflows and routing",
         bool(enabled_private_repos) and all(r.get("workflow_verified") for r in enabled_private_repos)
         and bool(snapshot.get("plan_made") or snapshot.get("plan_checked_at") is not None)),
        ("go_live", "Go live on one canary repo", bool(snapshot.get("live"))),
    ]
    summaries = {
        "connect_github": (f"{_plural(sum(bool(o.get('token_ok') and o.get('token_kind') == 'app') for o in owners), 'account')} "
                           "with App access" if any(o.get("token_ok") and o.get("token_kind") == "app" for o in owners)
                           else "Install the GitHub App on an account" if auth.get("configured")
                           else "Create and install the GitHub App"),
        "authorize_billing": (f"{authorized} of {total} accounts covered ({exact} exact, {estimated} estimated)"
                              if total else "No accounts yet"),
        "choose_repositories": (f"{_plural(len(private_repos), 'private repo')} discovered · "
                                f"{len(enabled_private_repos)} enabled"),
        "add_worker": (f"{_plural(len(enabled_workers), 'worker')} · "
                       f"{_plural(sum(int(m['slots']) for m in enabled_workers), 'slot')}"),
        "review_routing": "Verify each enabled workflow, then preview routing",
        "go_live": "Live" if snapshot.get("live") else (
            "Needs scoped readiness and owner approval" if runner_ready else "Needs a verified, digest-pinned runner image"),
    }
    steps, active_set = [], False
    for sid, title, done in checks:
        if done:
            state = DONE
        elif sid == "go_live" and (not runner_ready or not all(s["state"] == DONE for s in steps)):
            state = LOCKED
        elif not active_set:
            state, active_set = ACTIVE, True
        else:
            state = TODO
        steps.append({"id": sid, "title": title, "state": state, "summary": summaries[sid]})

    acceptance = [
        {"id": "access_status", "label": "Repo and billing access work for each account",
         "state": DONE if owners and all(o.get("token_ok") for o in owners) and authorized == total else TODO},
        {"id": "worker_access", "label": "Worker connection check passes",
         "state": DONE if any(_connection_status(m) == "ready" for m in enabled_workers) else TODO},
        # The probe reports each worker's container runtime mode, but only the operator knows whether a rootful worker's host is
        # dedicated to CI, so anything short of all-rootless stays an operator check rather than a failure.
        {"id": "worker_isolation", "label": "Container workers on shared hosts run rootless",
         "state": DONE if enabled_workers and all(m.get("docker_mode") == "rootless" for m in enabled_workers)
         else "manual"},
        # The operator checks the dispatch preview. Running-job completion belongs to the live canary.
        {"id": "slot_limit", "label": "Dispatch preview respects worker slot limits", "state": "manual"},
        {"id": "drain", "label": "Dispatch preview skips drained workers", "state": "manual"},
    ]
    return {"completed": sum(1 for s in steps if s["state"] == DONE), "total": len(steps),
            "live": bool(snapshot.get("live")), "steps": steps, "acceptance": acceptance}
