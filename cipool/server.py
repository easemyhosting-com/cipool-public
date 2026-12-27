"""Dashboard + JSON API. Binds to the Tailscale IP by default (never 0.0.0.0)."""
import ipaddress, json, os, re, sqlite3, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import machine_history, outbound
from .appauth import DashboardOnboarding
from .machines import parse_allow_list, parse_extra_labels, valid_ssh_user
from .router import FENCED, MANUAL_RESTORE, _atomic, record_manual_recovery
from . import access, capacity, live, setup_status, sizes, telemetry
from .github import GHError

# Forwarded identity accepted only from the configured HTTPS proxy origin. Single ASCII mailbox, no display name.
_FORWARDED_EMAIL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")

WEB_DIST = os.path.join(os.path.dirname(__file__), "web_dist")
LEGACY_WEB_PREFIX = "/next"                # where the dashboard lived before it became the default
NOT_WEB = ("/api/", "/github/", "/healthz", LEGACY_WEB_PREFIX)
# Served at / when this install has no dashboard build (a source checkout before `npm run build`).
NOT_BUILT = ("The CIPool dashboard is not built into this install. Build it with "
             "`cd web && npm ci && npm run build`, or run the published controller image. "
             "The API and the `cipool` command work without it.\n")
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".json": "application/json", ".txt": "text/plain; charset=utf-8", ".svg": "image/svg+xml",
    ".png": "image/png", ".ico": "image/x-icon", ".woff2": "font/woff2", ".webp": "image/webp",
}
WEB_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
           "img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
           "base-uri 'none'; form-action 'self' https://github.com")


def resolve_web_file(path, root=WEB_DIST):
    """Map a URL path to a file inside the built dashboard (served at the site root), or None."""
    if not path.startswith("/") or any(path == p.rstrip("/") or path.startswith(p.rstrip("/") + "/")
                                       for p in NOT_WEB):
        return None
    rel = path.lstrip("/")
    if "\\" in rel or "\0" in rel or any(part in ("..", ".") for part in rel.split("/")):
        return None
    root = os.path.realpath(root)
    base = os.path.join(root, rel)
    # Resolve every candidate on its own: a fallback such as `name.html` can be a symlink out of the folder.
    for candidate in (base, os.path.join(base, "index.html"), base + ".html"):
        resolved = os.path.realpath(candidate)
        if resolved != root and not resolved.startswith(root + os.sep):
            continue
        if os.path.isfile(resolved) and os.path.splitext(resolved)[1] in CONTENT_TYPES:
            return resolved
    return None


def resolve_bind(bind=None):
    bind = bind or "127.0.0.1"
    try:
        address = ipaddress.IPv4Address(bind)
    except ValueError:
        raise SystemExit("dashboard requires an IPv4 loopback address") from None
    if not address.is_loopback:
        raise SystemExit("dashboard requires an IPv4 loopback address")
    return str(address)


class _normalized:
    """A field rule that parses a string into its stored form, raising ValueError when invalid."""

    def __init__(self, parse):
        self.parse = parse

    def __call__(self, value):
        if not isinstance(value, str):
            raise ValueError("must be text")
        return ",".join(self.parse(value))


def _sentence(text):
    return f"{text[0].upper()}{text[1:]}."


UNKNOWN_OUTCOME = ("Repository disabled, but an earlier CIPool CI_RUNNER write has an unknown outcome, so CIPool "
                   "cannot restore it automatically. " + _sentence(MANUAL_RESTORE))
NO_MANAGED_WRITE = ("Repository disabled, but CIPool has no recorded CI_RUNNER write to restore safely. "
                    + _sentence(MANUAL_RESTORE))


def _restore_hosted(db, identity, owner, github_id):
    """Disable the repository and queue hosted recovery in one transaction.

    The disable matches the owner and GitHub ID the operator reviewed, so a replacement repository under the same
    name is never disabled. Returns "fenced", "missing" (no such repository or it was replaced), "queued",
    "unknown-outcome" or "no-managed-write". The last two commit the disable and record an identity-bound manual
    recovery that only Confirm hosted can clear; no automatic write follows.
    """
    # When no routing cycle holds the router lock, hold it so no write starts during the transaction. When a cycle
    # is running, a write it is sending records the restore request at completion (Router._confirm_write).
    with db.operation("router", blocking=False) as idle:
        def work(c):
            if c.execute("SELECT 1 FROM recovery_write_fences WHERE repo=?", (identity,)).fetchone():
                return "fenced"
            if not c.execute("UPDATE repos SET enabled=0,workflow_verified=0 WHERE full_name=? AND owner=? AND github_id IS ?",
                             (identity, owner, github_id)).rowcount:
                return "missing"
            if c.execute("""UPDATE managed_variables SET recovery_pending=1,recovery_status='pending'
                            WHERE repo=? AND owner=? AND github_id IS ?""",
                         (identity, owner, github_id)).rowcount:
                return "queued"
            in_flight = c.execute("""UPDATE routing_write_intents SET restore_requested=1
                                     WHERE repo=? AND owner=? AND state='sending' AND github_id IS ?""",
                                  (identity, owner, github_id)).rowcount
            if in_flight and not idle:
                return "queued"  # The in-flight write's completion marks recovery pending or records it as manual.
            unknown = c.execute("SELECT 1 FROM routing_write_intents WHERE repo=?", (identity,)).fetchone()
            reason = "unknown-outcome" if unknown else "no-managed-write"
            record_manual_recovery(c, identity, owner, github_id, time.time(),
                                   "manual: " + (UNKNOWN_OUTCOME if unknown else NO_MANAGED_WRITE))
            return reason
        return _atomic(db, work)


def apply_change(db, kind, d, *, dashboard_connection=None, outcome=None, cfg=None,
                 actor="controller", source="controller"):
    """Validate a whole change before committing it.

    Returns None when saved, or an error message. A disable-and-restore that disabled the repository but could not
    queue automatic recovery is saved: with an `outcome` dict, it is filled with {"disabled": True,
    "recovery": "manual", "reason": ..., "message": ...} and None is returned; without one, the message is returned.
    """
    if kind == "mode":
        if set(d) != {"live"} or type(d["live"]) is not bool:
            return "live must be true or false"
        if d["live"]:
            return "Live mode requires scoped readiness and explicit confirmation."
        live.dry(db)
        return None

    models = {
        "repo": ("repos", "full_name", {
            "priority": (0, 9), "max_slots": (0, 64),
            "expected_job_minutes": (1, 600), "concurrent_jobs": (1, 64),
            "workflow_verified": bool,
        }),
        "machine": ("machines", "name", {
            "slots": (0, 32), "class": ("always_on", "opportunistic"),
            "ssh_user": valid_ssh_user, "extra_labels": _normalized(parse_extra_labels),
            "allowed": _normalized(parse_allow_list),
            "reserve_cpus": _normalized(lambda v: [capacity.parse_reserve(v, "cpu")]),
            "reserve_memory": _normalized(lambda v: [capacity.parse_reserve(v, "memory")]),
            "accepts": _normalized(lambda v: [sizes.parse_accepts(v)]),
        }),
        "owner": ("owners", "login", {
            "allowance_minutes": (0, 1000000), "reserve_minutes": (0, 1000000),
            "hysteresis_minutes": (0, 1000000), "usage_mode": ("auto", "estimate"),
        }),
    }
    if kind not in models:
        return "unknown change"
    table, key, fields = models[kind]
    identity = d.get(key)
    if not isinstance(identity, str) or not identity:
        return f"{key} is required"
    row = db.one(f"SELECT * FROM {table} WHERE {key}=?", (identity,))
    if not row:
        return f"unknown {kind}"
    # A dashboard action names the GitHub ID it reviewed (null when the row had none). If discovery has since put a
    # different repository under the same name, the action is stale and must not change the replacement. Callers that
    # do not send a snapshot ID omit the field.
    if kind == "repo" and "github_id" in d and d["github_id"] != row["github_id"]:
        return "This repository changed in inventory since it was shown; refresh and review the replacement first."

    changes = {}
    restore_hosted = d.get("restore_hosted", False) if kind == "repo" else False
    if kind == "repo" and type(restore_hosted) is not bool:
        return "restore_hosted must be true or false"
    for field, value in d.items():
        if field == key or (field == "github_id" and kind == "repo"):
            continue
        rule = fields.get(field, bool if field == "enabled" else None)
        if field == "restore_hosted" and kind == "repo":
            continue
        if rule is bool:
            if type(value) is not bool:
                return f"{field} must be true or false"
            value = int(value)
        elif rule is None:
            return f"unknown field {field}"
        elif isinstance(rule, _normalized):
            try:
                value = rule(value)
            except ValueError as error:
                return f"invalid {field}: {error}"
        elif callable(rule):
            if not isinstance(value, str) or not rule(value):
                return f"invalid {field}"
        elif isinstance(rule[0], int):
            if type(value) is not int or not rule[0] <= value <= rule[1]:
                return f"{field} must be {rule[0]}-{rule[1]}"
        elif value not in rule:
            return f"invalid {field}"
        changes[field] = value
    if kind == "machine" and row["kind"] == outbound.KIND:
        if changes.get("slots", 0) > 1:
            return "An outbound worker runs one job at a time."
        if changes.get("accepts"):
            return "An outbound worker runs one standard job at a time."
        if "allowed" in changes and not all("/" in entry for entry in changes["allowed"].split(",")):
            return "Name at least one repository for an outbound worker, as OWNER/REPO."
    if kind == "owner" and "allowance_minutes" in changes:
        changes["allowance_pending"] = 0
    if kind == "repo" and restore_hosted:
        # Restore wins over any enable or workflow_verified in the same payload: it only ever disables.
        # The disable, the recovery intent and the restore request on an in-flight routing write commit together,
        # so neither a concurrent enable nor the completion of a routing write can land between them.
        result = _restore_hosted(db, identity, row["owner"], row["github_id"])
        if result == "fenced":
            return FENCED
        if result == "missing":
            return f"unknown {kind}"
        if result == "queued":
            return None
        message = UNKNOWN_OUTCOME if result == "unknown-outcome" else NO_MANAGED_WRITE
        if outcome is None:
            return message
        outcome.update({"disabled": True, "recovery": "manual", "reason": result, "message": message})
        return None

    # A discovered tailnet device without a configured worker tag is listed but not configurable; it can still be
    # disabled. The final UPDATE re-checks the stored tags, so a refresh that removes the tag meanwhile also refuses.
    tag_guard = ""
    worker_tags = (cfg.get("tailscale_worker_tags") or []) if cfg is not None else []
    if kind == "machine" and worker_tags and changes and changes != {"enabled": 0}:
        from .machines import worker_tag_guard, worker_tagged
        untagged = (f"Tag {identity} with {' or '.join(worker_tags)} in Tailscale, then refresh inventory before "
                    "configuring it. Only tagged peers are CIPool workers.")
        if not worker_tagged(row, worker_tags):
            return untagged
        tag_guard, tag_args = worker_tag_guard(worker_tags)

    # Scope cannot expand while the transition's approval is in effect. Drains, disables and restores still work.
    expands_scope = kind in ("repo", "machine") and changes.get("enabled") and not row["enabled"]
    changes_login = kind == "machine" and "ssh_user" in changes and changes["ssh_user"] != row["ssh_user"]
    if (expands_scope or changes_login) and db.get("apply") == "1" and db.get(live.INTENT, "").startswith("approved:"):
        # Every listed worker had to be enabled and checked at approval. A plain resume may
        # restore that worker only while its connection and the entire saved scope still match.
        if (kind == "machine" and changes == {"enabled": 1} and cfg is not None
                and row["ever_enabled"] and row["slots"] > 0):
            def resume(c):
                current = c.execute("SELECT * FROM machines WHERE name=?", (identity,)).fetchone()
                if not current or not live.can_resume(cfg, db, current):
                    return False
                if worker_tags and not worker_tagged(dict(current), worker_tags):
                    return False
                # The worker may have been offline during the pause. Require a fresh probe.
                if not c.execute("""UPDATE machines SET enabled=1, probe_checked_at=NULL, capacity_checked_at=NULL
                                    WHERE name=? AND enabled=0 AND slots>0 AND ever_enabled=1""",
                                 (identity,)).rowcount:
                    return False
                machine_history.record(c, identity, "resume", dict(current), machine_history.read(c, identity),
                                       actor=actor, source=source)
                return True
            if _atomic(db, resume):
                return None
        return "Switch to dry run before changing the approved live scope."

    if kind == "repo" and (changes.get("enabled") or changes.get("workflow_verified")):
        if not row["private"]:
            return "public repos are never allowed on the pool"
        if row["archived"]:
            return "archived repos cannot be enabled"
        # Once the owner has re-admitted the repository (it is eligible for routing again), an earlier hosted-restore
        # intent is withdrawn in the same transaction; otherwise recovery would later write hosted to an admitted
        # repository. A change that leaves it ineligible (for example verifying the workflow without enabling it)
        # keeps recovery pending. Re-admission takes the router operation lock and refuses while a recovery PATCH
        # may still be in flight (its fence is set). It does not wait for a running cycle: the owner retries.
        with db.operation("router", blocking=False) as acquired:
            if not acquired:
                return "A routing cycle is running. Retry the change when it finishes."

            def readmit(c):
                if c.execute("SELECT 1 FROM recovery_write_fences WHERE repo=?", (identity,)).fetchone():
                    return "fenced"
                # Bind the approval to the repository the owner reviewed: discovery may replace the row under the
                # same name between the read above and this update.
                if not c.execute(
                        f"UPDATE repos SET {', '.join(f'{field}=?' for field in changes)} "
                        "WHERE full_name=? AND owner=? AND github_id IS ? AND private=1 AND archived=0 AND accessible=1",
                        (*changes.values(), identity, row["owner"], row["github_id"])).rowcount:
                    return "unchanged"
                eligible = c.execute("""SELECT 1 FROM repos WHERE full_name=? AND owner=? AND github_id IS ?
                                        AND enabled=1 AND workflow_verified=1 AND private=1 AND archived=0
                                        AND accessible=1""", (identity, row["owner"], row["github_id"])).fetchone()
                if not eligible:
                    return "kept"
                # Only records of the admitted identity are cleared; a record for an earlier repository of this name stays.
                c.execute("DELETE FROM manual_recoveries WHERE repo=? AND github_id IS ?", (identity, row["github_id"]))
                c.execute("UPDATE managed_variables SET recovery_pending=0,recovery_status='' "
                          "WHERE repo=? AND recovery_pending=1 AND github_id IS ?", (identity, row["github_id"]))
                return "cleared"
            result = _atomic(db, readmit)
        if result == "fenced":
            return FENCED
        if result == "kept":
            return None
        if result == "unchanged":
            current = db.one("SELECT owner, github_id FROM repos WHERE full_name=?", (identity,))
            if current is not None and (current["owner"], current["github_id"]) != (row["owner"], row["github_id"]):
                return ("This repository was replaced in GitHub after you reviewed it (different repository ID or "
                        "owner). Review the replacement, then enable it again.")
            return "Restore GitHub access to this repository, then refresh inventory."
        db.resolve_alert("hosted-recovery", identity)
        return None

    if kind == "machine" and "enabled" in changes and (changes["enabled"] or row["enabled"]):
        if dashboard_connection is not None and not (row["enabled"] or row["ever_enabled"]):
            connection = dashboard_connection(row | changes)
            if not connection or connection["status"] != "ready":
                return "Check the worker connection successfully before enabling it."
        changes["ever_enabled"] = 1

    if changes:
        assignments = ", ".join(f"{field}=?" for field in changes)
        guard_args = tag_args if tag_guard else ()
        if kind == "machine":
            # Validate against the row, change it and record the attributed diff in one transaction.
            with db.transaction() as c:
                before = machine_history.read(c, identity)
                if "slots" in changes:
                    updated = c.execute(
                        f"UPDATE machines SET {assignments} WHERE name=? AND ? >= "
                        f"(SELECT COUNT(*) FROM runners WHERE machine=? AND state!='gone'){tag_guard}",
                        (*changes.values(), identity, changes["slots"], identity, *guard_args)).rowcount
                    if not updated:
                        current = c.execute("SELECT * FROM machines WHERE name=?", (identity,)).fetchone()
                        if tag_guard and current and not worker_tagged(dict(current), worker_tags):
                            return untagged
                        return "slots cannot be lower than the number of active runners"
                elif tag_guard:
                    if not c.execute(f"UPDATE machines SET {assignments} WHERE name=?{tag_guard}",
                                     (*changes.values(), identity, *guard_args)).rowcount:
                        return untagged
                else:
                    c.execute(f"UPDATE machines SET {assignments} WHERE name=?", (*changes.values(), identity))
                machine_history.record(c, identity, "update-machine", before, machine_history.read(c, identity),
                                       actor=actor, source=source)
        elif kind == "repo" and "github_id" in d:
            # The write is bound to the GitHub ID the operator reviewed, not only the name (checked above).
            db.x(f"UPDATE {table} SET {assignments} WHERE {key}=? AND github_id IS ?",
                 (*changes.values(), identity, d["github_id"]))
        else:
            db.x(f"UPDATE {table} SET {assignments} WHERE {key}=?", (*changes.values(), identity))
    return None


def make_handler(engine, web_root=WEB_DIST):
    discovery = threading.Lock()
    collaborator_previews = access.PendingPreviews()
    app = getattr(engine.gh.tokens, "app", None)
    onboarding = DashboardOnboarding(app) if app else None
    public_url = os.environ.get("CIPOOL_DASHBOARD_URL", "").rstrip("/")
    if public_url:
        parsed = urlsplit(public_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or
                parsed.path or parsed.query or parsed.fragment):
            raise ValueError("CIPOOL_DASHBOARD_URL must be an HTTPS origin")
    public_host = urlsplit(public_url).netloc if public_url else None

    class H(BaseHTTPRequestHandler):
        server_version = "cipool"
        timeout = 10

        def log_message(self, *a):  # quiet
            pass

        def _send(self, code, body, ctype="application/json", csp=None):
            self._response_status = code
            b = body if isinstance(body, bytes) else body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if csp:
                self.send_header("Content-Security-Policy", csp)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(b)

        def _local_request(self):
            ip, port = self.server.server_address
            hosts = {f"{ip}:{port}"}
            if ip == "127.0.0.1":
                hosts.add(f"localhost:{port}")
            if port == 80:
                hosts.update(host.split(":")[0] for host in tuple(hosts))
            host = self.headers.get("Host")
            origin = self.headers.get("Origin")
            if host in hosts and (origin is None or origin == f"http://{host}"):
                return True
            # Behind an authenticating HTTPS proxy, accept exactly the configured public origin and its host.
            return bool(public_url) and host == public_host and (origin is None or origin == public_url)

        def _dashboard_actor(self):
            """The signed-in address the trusted proxy forwards on its own public origin, else local."""
            if (public_url and self.headers.get_all("Host") == [public_host]
                    and self.headers.get_all("Origin", [public_url]) == [public_url]):
                values = self.headers.get_all("X-Forwarded-Email") or []
                if len(values) == 1 and isinstance(values[0], str):
                    email = values[0].strip()
                    if (len(email) <= 254 and _FORWARDED_EMAIL.fullmatch(email)
                            and ".." not in email and ".@" not in email
                            and all(len(part) <= 63 and not part.startswith("-") and not part.endswith("-")
                                    for part in email.split("@")[1].split("."))):
                        return machine_history.safe_actor(email, "local")
            return "local"

        def _state(self):
            state = engine.snapshot()
            state["live_confirmation"] = live.confirmation(engine.cfg)
            state["live_readiness"] = engine.last_live_readiness
            state["runner_update"] = live.runner_update(engine)
            state["outbound"] = ({"enabled": True, "requests": engine.outbound.pending(),
                                  "workers": engine.outbound.workers()} if engine.outbound else
                                 {"enabled": False, "requests": [], "workers": {}})
            state["auth"]["billing_setup"] = onboarding.billing_status() if onboarding else {}
            return state

        def do_GET(self):
            telemetry.observe(self, "GET", self._do_GET)

        def _do_GET(self):
            if not self._local_request():
                return self._send(403, '{"error":"invalid dashboard origin"}')
            url = urlsplit(self.path)
            if url.path == "/github/app/callback" and onboarding:
                if engine.draining.is_set():
                    return self._send(503, "Controller is stopping. Retry setup when it is online.", "text/plain")
                params = parse_qs(url.query)
                try:
                    onboarding.finish_app(params.get("state", [""])[0], params.get("code", [""])[0])
                except ValueError as error:
                    return self._send(400, str(error), "text/plain; charset=utf-8")
                except (RuntimeError, OSError, KeyError, GHError):
                    return self._send(502, "GitHub App setup failed. Return to the dashboard to retry.", "text/plain")
                # Back to Get started, which shows the next steps. Without a dashboard build, say so in plain text.
                if resolve_web_file("/get-started/", web_root) is None:
                    return self._send(200, "GitHub App created. " + NOT_BUILT, "text/plain; charset=utf-8")
                self._redirect(303, "/get-started/")
            elif url.path == LEGACY_WEB_PREFIX or url.path.startswith(LEGACY_WEB_PREFIX + "/"):
                # Old bookmarks. Collapse leading slashes so /next//host cannot become an off-site redirect, and
                # refuse backslashes, which browsers read as slashes in a Location (/\host means //host).
                rest = "/" + url.path[len(LEGACY_WEB_PREFIX):].lstrip("/")
                if "\\" in rest or any(ord(ch) < 0x21 for ch in rest):
                    return self._send(404, '{"error":"not found"}')
                self._redirect(308, rest + (f"?{url.query}" if url.query else ""))
            elif url.path in ("/api/state", "/api/v1/state"):
                self._send(200, json.dumps(self._state()))
            elif url.path == "/api/v1/integrations":
                state = self._state()
                self._send(200, json.dumps({
                    "integrations": setup_status.integrations(state, engine.cfg, os.environ),
                    "github": setup_status.github_detail(state),
                    "billing_setup": state["auth"]["billing_setup"]}))
            elif url.path == "/api/v1/onboarding":
                self._send(200, json.dumps(setup_status.onboarding(self._state(), engine.cfg)))
            elif url.path == "/api/v1/collaborator-invitations":
                try:
                    result = access.candidates(engine.db, engine.cfg.get("main_account"))
                except ValueError as error:
                    return self._send(400, json.dumps({"error": str(error)}))
                except sqlite3.Error:
                    return self._send(503, json.dumps({"error": "Repository inventory is unavailable."}))
                self._send(200, json.dumps(result))
            elif url.path == "/api/v1/router-preview":
                self._send(200, json.dumps(engine.routing_preview.status()))
            elif url.path == "/api/v1/comparison":
                # Read-only: hosted versus pool run time per job; shape documented in cipool.recommend.compare.
                params = parse_qs(url.query)
                owner = (params.get("owner") or [None])[0]
                days = (params.get("days") or [None])[0]
                try:
                    if days is not None:
                        if not days.isdigit():
                            raise ValueError("days must be a whole number from 0 to 365")
                        days = int(days)
                    result = engine.comparison(owner, days)
                except ValueError as error:
                    return self._send(400, json.dumps({"error": str(error)}))
                self._send(200, json.dumps(result))
            elif url.path == "/api/v1/sizing":
                # Read-only: what finished pool jobs used, per job; shape documented in cipool.sizing.summarize.
                params = parse_qs(url.query)
                owner = (params.get("owner") or [None])[0]
                days = (params.get("days") or ["30"])[0]
                try:
                    if not days.isdigit():
                        raise ValueError("days must be a whole number from 1 to 365")
                    result = engine.sizing(owner, int(days))
                except ValueError as error:
                    return self._send(400, json.dumps({"error": str(error)}))
                self._send(200, json.dumps(result))
            elif url.path == "/api/v1/recommendations":
                # Read-only advice from job history; shape documented in cipool.recommend.recommend.
                params = parse_qs(url.query)
                owner = (params.get("owner") or [None])[0]
                days = (params.get("days") or [None])[0]
                try:
                    if days is not None:
                        if not days.isdigit():
                            raise ValueError("days must be a whole number from 0 to 365")
                        days = int(days)
                    result = engine.recommendations(owner, days)
                except ValueError as error:
                    return self._send(400, json.dumps({"error": str(error)}))
                self._send(200, json.dumps(result))
            elif url.path == "/api/v1/worker-bootstrap":
                params = parse_qs(url.query, keep_blank_values=True)  # from= (empty) means unrestricted
                source = params["from"][0] if "from" in params else None
                try:
                    result = engine.worker_bootstrap((params.get("os") or [""])[0], source)
                except ValueError as error:
                    return self._send(400, json.dumps({"error": str(error)}))
                self._send(200, json.dumps(result))
            elif self.path == "/healthz":
                health = engine.health()
                self._send(200 if health["ok"] else 503, json.dumps(health))
            elif (target := resolve_web_file(url.path, web_root)) is not None:
                with open(target, "rb") as f:
                    ctype = CONTENT_TYPES[os.path.splitext(target)[1]]
                    self._send(200, f.read(), ctype, WEB_CSP if ctype.startswith("text/html") else None)
            elif url.path in ("/", "/index.html"):
                self._send(503, NOT_BUILT, "text/plain; charset=utf-8")
            else:
                self._send(404, '{"error":"not found"}')

        def _redirect(self, status, location):
            self._response_status = status
            self.send_response(status)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def do_HEAD(self):
            # Next.js prefetches routes with HEAD. Only the static dashboard answers it; other GETs can have effects.
            telemetry.observe(self, "HEAD", self._do_HEAD)

        def _do_HEAD(self):
            path = urlsplit(self.path).path
            if resolve_web_file(path, web_root) is not None:
                return self._do_GET()
            self._send(405, '{"error":"method not allowed"}')

        def _preview_unavailable(self):
            if engine.draining.is_set():
                return self._send(503, '{"error":"controller is stopping"}')
            return self._send(409, '{"error":"A routing preview is already running."}')

        def _collaborator_invitation(self, data):
            if (set(data) == {"preview", "action"} and isinstance(data["preview"], str)
                    and data["action"] == "apply"):
                # Registered before anything is sent and until the response is written, so stop() waits for this
                # apply, and for its results to reach the browser, within its grace period.
                with engine.invitation_apply() as gate:
                    if gate is None:
                        return self._send(503, '{"error":"controller is stopping"}')
                    return self._send(*self._collaborator_result(data, gate))
            return self._send(*self._collaborator_result(data, None))

        def _collaborator_result(self, data, gate):
            """The status and JSON body for a preview, cancel or (with the drain `gate`) apply request."""
            main = engine.cfg.get("main_account")
            try:
                if set(data) == {"grants"}:
                    grants = data["grants"]
                    if not isinstance(grants, list) or any(
                            not isinstance(grant, dict) or "github_id" not in grant for grant in grants):
                        raise ValueError("Select repositories with their GitHub identities and roles.")
                    deadline = time.monotonic() + access.MAX_PREVIEW_SECONDS
                    approved = access.preview(engine.gh, engine.db, main, grants, deadline=deadline)
                    if engine.draining.is_set():
                        return 503, '{"error":"controller is stopping"}'
                    result = approved.display() | {"preview": collaborator_previews.store(approved)}
                elif (set(data) == {"preview", "action"} and isinstance(data["preview"], str)
                      and data["action"] in ("apply", "cancel")):
                    if data["action"] == "cancel":
                        collaborator_previews.take(data["preview"])
                        result = {"ok": True}
                    else:
                        approved = collaborator_previews.take(data["preview"])
                        result = {"results": access.apply(engine.gh, engine.db, main, approved,
                                                          stopping=engine.draining.is_set, gate=gate)}
                else:
                    raise ValueError("Preview selected grants or apply or cancel a saved preview.")
            except access.ScopeChanged as error:
                return 409, json.dumps({"error": str(error)})
            except (ValueError, GHError) as error:
                return 400 if isinstance(error, ValueError) else 502, json.dumps({"error": str(error)})
            return 200, json.dumps(result)

        def _outbound(self, action, d):
            """Owner actions for outbound workers. The worker's own messages never reach this server."""
            fields = {"invite": {"name", "repos"}, "revoke": {"name"}}.get(action, {"request"})
            if not engine.outbound:
                return self._send(409, '{"error":"Outbound workers are off. Set url in [outbound_workers]."}')
            if set(d) != fields or not all(isinstance(d[f], str) for f in fields - {"repos"}):
                return self._send(400, '{"error":"unexpected fields"}')
            try:
                if action == "revoke":
                    result = engine.outbound.revoke(d["name"], actor=self._dashboard_actor(), source="dashboard")
                else:
                    result = getattr(engine.outbound, action)(*(d[f] for f in sorted(fields)))
            except ValueError as error:
                return self._send(409, json.dumps({"error": str(error)}))
            self._send(200, json.dumps({"ok": True, **(result or {})}))

        def do_POST(self):
            telemetry.observe(self, "POST", self._do_POST)

        def _do_POST(self):
            if not self._local_request():
                return self._send(403, '{"error":"invalid dashboard origin"}')
            if self.headers.get("X-CiPool") != "1":  # blocks cross-site form posts
                return self._send(403, '{"error":"missing X-CiPool header"}')
            if engine.draining.is_set():  # a stopping controller starts no new change
                return self._send(503, '{"error":"controller is stopping"}')
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 <= n <= 16384:
                    return self._send(413, '{"error":"invalid body length"}')
                d = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(d, dict):
                    raise ValueError
            except (ValueError, TimeoutError):
                return self._send(400, '{"error":"expected a JSON object"}')
            if engine.draining.is_set():  # draining can begin while the body is read
                return self._send(503, '{"error":"controller is stopping"}')
            if self.path == "/api/v1/collaborator-invitations":
                return self._collaborator_invitation(d)
            routes = {"repo", "machine", "owner", "mode", "discover", "router", "alert-resolve", "priority", "queue-rule",
                      "job-size", "check-machine", "remove-machine", "add-worker", "github-app", "github-billing", "tailscale-connect",
                      "repo-confirm-hosted", "routing-setting", "runner-update"}
            prefix, _, kind = self.path.rpartition("/")
            if prefix == "/api/v1/outbound" and kind in ("invite", "approve", "decline", "revoke"):
                return self._outbound(kind, d)
            if self.path != "/api/v1/router-preview" and (prefix not in ("/api", "/api/v1") or kind not in routes):
                return self._send(404, '{"error":"not found"}')
            if kind in ("add-worker", "github-app", "github-billing"):
                try:
                    if kind == "add-worker":
                        engine.add_ssh_worker(d.get("name"), d.get("host"), d.get("user"), d.get("slots"),
                                              d.get("class"), actor=self._dashboard_actor(), source="dashboard")
                        result = {"ok": True}
                    elif not onboarding:
                        raise ValueError("GitHub App authentication is unavailable on this controller.")
                    elif kind == "github-app":
                        visibility = d.get("visibility", "private")
                        if visibility not in ("private", "public"):
                            raise ValueError("Choose private (single-owner) or public (cross-account) App visibility.")
                        origin = public_url or f"http://{self.headers['Host']}"
                        result = onboarding.start_app(d.get("owner"), d.get("name"), origin + "/github/app/callback",
                                                      d.get("organization") is True,
                                                      visibility)
                    else:
                        result = onboarding.start_billing(d.get("owner"))
                except ValueError as error:
                    return self._send(400, json.dumps({"error": str(error)}))
                except (RuntimeError, OSError, KeyError, GHError):
                    return self._send(502, '{"error":"Setup could not start. Check GitHub App settings and try again."}')
                return self._send(200, json.dumps(result))
            if kind == "discover":
                if not discovery.acquire(blocking=False):
                    return self._send(409, '{"error":"discovery already running"}')

                def discover():
                    try:
                        engine.discover()
                    finally:
                        discovery.release()

                threading.Thread(target=discover, daemon=True).start()
                return self._send(202, '{"ok":true}')
            if kind == "router-preview":
                if engine.routing_preview.start():
                    return self._send(202, '{"ok":true}')
                return self._preview_unavailable()
            if kind == "router":
                rows = engine.routing_preview.run_sync()
                if rows is None:
                    return self._preview_unavailable()
                return self._send(200, json.dumps(rows))
            if kind == "repo-confirm-hosted":
                # Read-only check of a manual hosted restore; clears recovery without re-admitting the repository.
                err = engine.router.confirm_hosted(d.get("full_name"), expected=d.get("github_id"),
                                                   check_expected="github_id" in d)
                return self._send(400 if err else 200, json.dumps({"error": err} if err else {"ok": True}))
            if kind == "routing-setting":
                # Global router policy; value null removes the saved value (config.toml or the default applies).
                if set(d) != {"key", "value"} or not isinstance(d["key"], str) or not (
                        d["value"] is None or isinstance(d["value"], str)):
                    return self._send(400, '{"error":"expected a setting key and value"}')
                try:
                    engine.set_routing_setting(d["key"], d["value"])
                except ValueError as error:
                    return self._send(400, json.dumps({"error": str(error)}))
                return self._send(200, '{"ok":true}')
            if kind == "tailscale-connect":
                return self._send(200, json.dumps(engine.connect_tailscale()))
            if kind == "check-machine":
                name = d.get("name")
                result = (engine.check_machine(name, actor=self._dashboard_actor(), source="dashboard")
                          if isinstance(name, str) else None)
                if result is None:
                    return self._send(404, '{"error":"unknown machine"}')
                return self._send(200, json.dumps({"connection": result}))
            if kind == "remove-machine":
                if set(d) != {"name"} or not isinstance(d["name"], str):
                    return self._send(400, '{"error":"expected a worker name"}')
                try:
                    engine.remove_worker(d["name"], actor=self._dashboard_actor(), source="dashboard")
                except ValueError as error:
                    return self._send(409, json.dumps({"error": str(error)}))
                return self._send(200, '{"ok":true}')
            if kind == "priority":
                if type(d.get("id")) is not int or type(d.get("prioritized")) is not bool:
                    return self._send(400, '{"error":"expected a job id and priority state"}')
                err = engine.prioritize(d["id"], d["prioritized"])
                return self._send(409 if err else 200, json.dumps({"error": err} if err else {"ok": True}))
            if kind == "queue-rule":
                # One priority or worker choice for a profile, repository, branch or job (cipool.queue_rules).
                fields = {"scope", "target", "branch", "prioritized", "mode", "machine"}
                if not {"scope", "target"} <= set(d) <= fields or type(d.get("prioritized")) not in (bool, type(None)):
                    return self._send(400, '{"error":"expected a scope, a target and one change"}')
                try:
                    engine.set_queue_rule(d["scope"], d["target"], d.get("branch", ""), prioritized=d.get("prioritized"),
                                          mode=d.get("mode"), machine=d.get("machine"))
                except ValueError as error:
                    return self._send(409, json.dumps({"error": str(error)}))
                return self._send(200, '{"ok":true}')
            if kind == "job-size":
                # The owner's size for one job (cipool.sizes): small needs the rule's suggestion; standard always works.
                if set(d) - {"arch"} != {"repo", "workflow", "job", "size"}:
                    return self._send(400, '{"error":"expected repo, workflow, job and size, and optionally arch"}')
                try:
                    engine.set_job_size(d["repo"], d["workflow"], d["job"], d["size"], d.get("arch"))
                except ValueError as error:
                    return self._send(409, json.dumps({"error": str(error)}))
                return self._send(200, '{"ok":true}')
            if kind == "alert-resolve":
                if type(d.get("id")) is not int:
                    return self._send(400, '{"error":"invalid alert id"}')
                engine.db.x("UPDATE alerts SET resolved_at=strftime('%s','now') WHERE id=? AND resolved_at IS NULL", (int(d.get("id", 0)),))
                return self._send(200, '{"ok":true}')
            if kind == "runner-update":
                if set(d) != {"confirmation"}:
                    return self._send(400, '{"error":"expected a confirmation"}')
                decision = live.approve_runner(engine, d["confirmation"])
                body = {"ok": True} if decision["ready"] else {"error": "The new runner settings were not approved. The "
                        "pool keeps running with the current ones.", "readiness": decision}
                return self._send(200 if decision["ready"] else 409, json.dumps(body))
            if kind == "mode":
                if d.get("live") is True and set(d) <= {"live", "confirmation"}:
                    decision = live.enable(engine, d.get("confirmation"))
                    engine.last_live_readiness = None if decision["ready"] else decision
                    body = {"ok": True} if decision["ready"] else {"error": live.BLOCKED, "readiness": decision}
                    return self._send(200 if decision["ready"] else 409, json.dumps(body))
                err = apply_change(engine.db, kind, d, actor=self._dashboard_actor(), source="dashboard")
                live.waiting_alert(engine)
                return self._send(400 if err else 200, json.dumps({"error": err} if err else {"ok": True}))
            outcome = {}
            try:
                with engine.db.operation("mode"):
                    err = apply_change(engine.db, kind, d, dashboard_connection=engine.machine_connection,
                                       outcome=outcome, cfg=engine.cfg,
                                       actor=self._dashboard_actor(), source="dashboard")
            except (ValueError, TypeError):
                err = "invalid value"
            # A committed disable whose automatic recovery was not queued is saved; `recovery: "manual"` and the
            # message tell the owner to restore CI_RUNNER and use Confirm hosted.
            self._send(400 if err else 200, json.dumps({"error": err} if err else {"ok": True, **outcome}))
    return H


class DashboardServer(ThreadingHTTPServer):
    # Static dashboard loads and Next route prefetching open bursts of connections.
    # Older Python defaults queue only five, causing resets during rapid reloads.
    request_queue_size = 128

    def handle_error(self, request, client_address):
        # A browser or proxy that closes the connection mid-response is routine, not a fault worth a traceback.
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def serve_workers(engine, bind):
    """The worker API on its own port, or None when outbound workers are off. It has no dashboard route."""
    if not engine.outbound:
        return None
    return outbound.WorkerServer((resolve_bind(bind), engine.outbound.cfg["port"]),
                                 outbound.make_handler(engine.outbound, engine.draining.is_set))


def serve(engine, bind, port):
    telemetry.configure()
    srv = DashboardServer((resolve_bind(bind), port), make_handler(engine))
    return srv
