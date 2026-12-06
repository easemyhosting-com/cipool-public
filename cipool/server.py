"""Dashboard + JSON API. Binds to the Tailscale IP by default (never 0.0.0.0)."""
import ipaddress, json, os, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .appauth import DashboardOnboarding
from .machines import parse_allow_list, parse_extra_labels, valid_ssh_user, validate_runner_config
from .router import MANUAL_RESTORE, ensure_write_intents
from . import setup_status, telemetry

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


def _transaction(db, statements):
    """Run statements atomically. The first always runs; later ones run only when it changed a row.

    Returns each executed statement's row count, so a caller can tell whether the guarded write happened.
    """
    with db._lock:
        c = db._conn()
        counts = []
        try:
            for index, (sql, params) in enumerate(statements):
                counts.append(c.execute(sql, params).rowcount)
                if index == 0 and not counts[0]:
                    break
            c.commit()
            return counts
        except BaseException:
            c.rollback()
            raise
        finally:
            if db._mem is None:
                c.close()


def apply_change(db, kind, d, *, dashboard_connection=None):
    """Validate a whole change before committing it."""
    if kind == "mode":
        if set(d) != {"live"} or type(d["live"]) is not bool:
            return "live must be true or false"
        db.put("apply", int(d["live"]))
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

    changes = {}
    restore_hosted = d.get("restore_hosted", False) if kind == "repo" else False
    if kind == "repo" and type(restore_hosted) is not bool:
        return "restore_hosted must be true or false"
    for field, value in d.items():
        if field == key:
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
    if kind == "repo" and restore_hosted:
        # Restore wins over any enable or workflow_verified in the same payload: it only ever disables.
        # The disable, the recovery intent and the restore request on an in-flight routing write commit together,
        # so neither a concurrent enable nor the completion of a routing write can land between them. When no
        # routing cycle holds the router lock, this holds it so no write starts during the transaction. When a
        # cycle is running, a write it is sending records the restore request at completion (Router._confirm_write).
        ensure_write_intents(db)
        with db.operation("router", blocking=False) as idle:
            counts = _transaction(db, [
                ("UPDATE repos SET enabled=0,workflow_verified=0 WHERE full_name=?", (identity,)),
                ("""UPDATE managed_variables SET recovery_pending=1,recovery_status='pending'
                    WHERE repo=? AND owner=? AND github_id IS (SELECT github_id FROM repos WHERE full_name=?)""",
                 (identity, row["owner"], identity)),
                ("""UPDATE routing_write_intents SET restore_requested=1
                    WHERE repo=? AND owner=? AND state='sending'
                      AND github_id IS (SELECT github_id FROM repos WHERE full_name=?)""",
                 (identity, row["owner"], identity)),
            ])
            intent = db.one("SELECT state FROM routing_write_intents WHERE repo=?", (identity,))
        if len(counts) > 1 and counts[1]:
            return None
        if not idle and len(counts) > 2 and counts[2]:
            return None  # Queued: the in-flight write's completion marks recovery pending, or raises an alert.
        if intent is not None:
            return ("Repository disabled, but an earlier CIPool CI_RUNNER write has an unknown outcome, so CIPool "
                    f"cannot restore it automatically. {MANUAL_RESTORE[0].upper()}{MANUAL_RESTORE[1:]}.")
        return ("Repository disabled, but CIPool has no recorded CI_RUNNER write to restore safely. "
                f"{MANUAL_RESTORE[0].upper()}{MANUAL_RESTORE[1:]}.")

    if kind == "repo" and (changes.get("enabled") or changes.get("workflow_verified")):
        if not row["private"]:
            return "public repos are never allowed on the pool"
        if row["archived"]:
            return "archived repos cannot be enabled"
        # The owner has explicitly re-admitted the repository, so an earlier hosted-restore intent is withdrawn
        # in the same transaction. Otherwise recovery would later write hosted to an admitted repository.
        # Re-admission takes the router operation lock, so it cannot commit while a recovery PATCH is in flight.
        # It does not wait for a running cycle: the owner retries once the cycle finishes.
        with db.operation("router", blocking=False) as acquired:
            if not acquired:
                return "A routing cycle is running. Retry the change when it finishes."
            # Bind the approval to the repository the owner reviewed: discovery may replace the row under the
            # same name between the read above and this update.
            counts = _transaction(db, [
                (f"UPDATE repos SET {', '.join(f'{field}=?' for field in changes)} "
                 "WHERE full_name=? AND owner=? AND github_id IS ? AND private=1 AND archived=0 AND accessible=1",
                 (*changes.values(), identity, row["owner"], row["github_id"])),
                ("UPDATE managed_variables SET recovery_pending=0,recovery_status='' WHERE repo=? AND recovery_pending=1",
                 (identity,)),
            ])
        if not counts or not counts[0]:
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
        if kind == "machine" and "slots" in changes:
            updated = db.x(
                f"UPDATE {table} SET {assignments} WHERE {key}=? AND ? >= "
                "(SELECT COUNT(*) FROM runners WHERE machine=? AND state!='gone')",
                (*changes.values(), identity, changes["slots"], identity),
            )
            if not updated:
                return "slots cannot be lower than the number of active runners"
        else:
            db.x(f"UPDATE {table} SET {assignments} WHERE {key}=?", (*changes.values(), identity))
    return None


def make_handler(engine, web_root=WEB_DIST):
    discovery = threading.Lock()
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

        def _state(self):
            state = engine.snapshot()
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
                except (RuntimeError, OSError, KeyError):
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
            elif url.path == "/api/v1/router-preview":
                self._send(200, json.dumps(engine.routing_preview.status()))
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
            routes = {"repo", "machine", "owner", "mode", "discover", "router", "alert-resolve", "priority",
                      "check-machine", "add-worker", "github-app", "github-billing", "tailscale-connect",
                      "repo-confirm-hosted"}
            prefix, _, kind = self.path.rpartition("/")
            if self.path != "/api/v1/router-preview" and (prefix not in ("/api", "/api/v1") or kind not in routes):
                return self._send(404, '{"error":"not found"}')
            if engine.draining.is_set():
                return self._send(503, '{"error":"controller is stopping"}')
            if kind in ("add-worker", "github-app", "github-billing"):
                try:
                    if kind == "add-worker":
                        engine.add_ssh_worker(d.get("name"), d.get("host"), d.get("user"), d.get("slots"), d.get("class"))
                        result = {"ok": True}
                    elif not onboarding:
                        raise ValueError("GitHub App authentication is unavailable on this controller.")
                    elif kind == "github-app":
                        origin = public_url or f"http://{self.headers['Host']}"
                        result = onboarding.start_app(d.get("owner"), d.get("name"), origin + "/github/app/callback",
                                                      d.get("organization") is True)
                    else:
                        result = onboarding.start_billing(d.get("owner"))
                except ValueError as error:
                    return self._send(400, json.dumps({"error": str(error)}))
                except (RuntimeError, OSError, KeyError):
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
                err = engine.router.confirm_hosted(d.get("full_name"))
                return self._send(400 if err else 200, json.dumps({"error": err} if err else {"ok": True}))
            if kind == "tailscale-connect":
                return self._send(200, json.dumps(engine.connect_tailscale()))
            if kind == "check-machine":
                name = d.get("name")
                result = engine.check_machine(name) if isinstance(name, str) else None
                if result is None:
                    return self._send(404, '{"error":"unknown machine"}')
                return self._send(200, json.dumps({"connection": result}))
            if kind == "priority":
                if type(d.get("id")) is not int or type(d.get("prioritized")) is not bool:
                    return self._send(400, '{"error":"expected a job id and priority state"}')
                err = engine.prioritize(d["id"], d["prioritized"])
                return self._send(409 if err else 200, json.dumps({"error": err} if err else {"ok": True}))
            if kind == "alert-resolve":
                if type(d.get("id")) is not int:
                    return self._send(400, '{"error":"invalid alert id"}')
                engine.db.x("UPDATE alerts SET resolved_at=strftime('%s','now') WHERE id=? AND resolved_at IS NULL", (int(d.get("id", 0)),))
                return self._send(200, '{"ok":true}')
            try:
                if kind == "mode" and d.get("live") is True:
                    validate_runner_config(engine.cfg["runner"])
                err = apply_change(engine.db, kind, d, dashboard_connection=engine.machine_connection)
            except (ValueError, TypeError) as exc:
                err = str(exc) if kind == "mode" else "invalid value"
            self._send(400 if err else 200, json.dumps({"error": err} if err else {"ok": True}))
    return H


class DashboardServer(ThreadingHTTPServer):
    # Static dashboard loads and Next route prefetching open bursts of connections.
    # Older Python defaults queue only five, causing resets during rapid reloads.
    request_queue_size = 128


def serve(engine, bind, port):
    telemetry.configure()
    srv = DashboardServer((resolve_bind(bind), port), make_handler(engine))
    return srv
