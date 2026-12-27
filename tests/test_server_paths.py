"""SIMULATED: dashboard handler paths over a real loopback socket with a simulated engine.

No network beyond 127.0.0.1, no GitHub, Docker or SSH. GitHub App onboarding is replaced by a fake.
"""
import http.client, io, json, os, sqlite3, sys, tempfile, threading, time, unittest
from contextlib import closing
from email.message import Message
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from test_access_paths import InvitationGitHub, READ, RECIPIENT, WRITE
from test_cipool import add_machine, add_repo, make_engine
from cipool import server
from cipool.github import GHError
from cipool.server import WEB_CSP, apply_change, make_handler, resolve_bind, resolve_web_file, serve

JSON = {"Content-Type": "application/json", "X-CiPool": "1"}


class FakeOnboarding:
    """Stands in for DashboardOnboarding, which talks to GitHub."""

    def __init__(self, app):
        self.app, self.calls, self.fail = app, [], None

    def _maybe_fail(self):
        if self.fail:
            raise self.fail

    def billing_status(self):
        return {"alice": {"status": "pending"}}

    def finish_app(self, state, code):
        self.calls.append(("finish", state, code))
        self._maybe_fail()

    def start_app(self, owner, name, redirect, organization, visibility="private"):
        self.calls.append(("start_app", owner, name, redirect, organization, visibility))
        self._maybe_fail()
        return {"url": "https://github.example/apps/new"}

    def start_billing(self, owner):
        self.calls.append(("billing", owner))
        self._maybe_fail()
        return {"url": "https://github.example/billing"}


class Base(unittest.TestCase):
    onboarding = False
    env = {}

    def setUp(self):
        self.e, self.db, self.gh, self.sh = make_engine(live=False)
        add_repo(self.db, "alice/api")
        add_machine(self.db, "box", slots=3)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        with open(os.path.join(self.tmp.name, "index.html"), "w") as f:
            f.write("<!doctype html><title>cipool next</title>")
        os.makedirs(os.path.join(self.tmp.name, "_next"))
        with open(os.path.join(self.tmp.name, "_next", "app.js"), "w") as f:
            f.write("console.log(1)")
        with open(os.path.join(self.tmp.name, "about.html"), "w") as f:
            f.write("<p>about</p>")
        with open(os.path.join(self.tmp.name, "data.bin"), "w") as f:
            f.write("x")
        self.fake = None
        with patch.dict(os.environ, self.env):
            if self.onboarding:
                self.e.gh.tokens.app = object()
                with patch.object(server, "DashboardOnboarding", self._make_fake):
                    handler = make_handler(self.e, web_root=self.tmp.name)
                del self.e.gh.tokens.app
            else:
                handler = make_handler(self.e, web_root=self.tmp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.db._mem.close)
        self.addCleanup(self._stop)

    def _make_fake(self, app):
        self.fake = FakeOnboarding(app)
        return self.fake

    def _stop(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def request(self, method, path, body=None, headers=None):
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as c:
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            return r.status, dict(r.getheaders()), r.read()

    def get(self, path):
        status, _, body = self.request("GET", path)
        return status, json.loads(body)

    def post(self, path, data, headers=JSON):
        status, _, body = self.request("POST", path, json.dumps(data) if not isinstance(data, (str, bytes)) else data,
                                       headers)
        return status, json.loads(body)


class Reads(Base):
    def test_job_size_needs_the_rule_and_complete_fields(self):
        status, body = self.post("/api/v1/job-size", {"repo": "alice/api", "workflow": "CI", "job": "test",
                                                      "size": "small"})
        self.assertEqual(status, 409)
        self.assertIn("[sizes] enabled", body["error"])
        self.assertEqual(self.post("/api/v1/job-size", {"repo": "alice/api", "workflow": "CI", "job": "test",
                                                        "size": "standard"})[0], 200)
        self.assertEqual(self.post("/api/v1/job-size", {"repo": "alice/api"})[0], 400)

    def test_sizing_is_read_only_and_checks_days(self):
        status, body = self.get("/api/v1/sizing?days=7")
        self.assertEqual((status, body["jobs"], body["window"]["days"]), (200, [], 7))
        self.assertEqual(self.get("/api/v1/sizing")[1]["window"]["days"], 30)
        for bad in ("x", "0", "400"):
            self.assertEqual(self.get(f"/api/v1/sizing?days={bad}")[0], 400, bad)

    def test_security_headers_on_json(self):
        status, headers, body = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(headers["Content-Length"], str(len(body)))
        self.assertEqual(json.loads(body)["auth"]["billing_setup"], {})

    def test_localhost_alias_accepted_and_foreign_host_rejected(self):
        self.assertEqual(self.request("GET", "/api/state", headers={"Host": f"localhost:{self.port}"})[0], 200)
        status, _, body = self.request("GET", "/api/state", headers={"Host": "evil.example"})
        self.assertEqual((status, json.loads(body)), (403, {"error": "invalid dashboard origin"}))
        self.assertEqual(self.request("GET", "/api/state", headers={"Origin": f"http://127.0.0.1:{self.port}"})[0], 200)
        self.assertEqual(self.request("GET", "/api/state", headers={"Origin": f"https://127.0.0.1:{self.port}"})[0], 403)

    def test_healthz_reports_stale_loops_as_503_then_200(self):
        status, _, body = self.request("GET", "/healthz")
        self.assertEqual(status, 503)
        self.assertFalse(json.loads(body)["ok"])
        for name in ("discover", "tick", "router"):
            self.e.loop_health[name] = {"ok": True, "checked_at": self.e.now()}
        status, _, body = self.request("GET", "/healthz")
        self.assertEqual((status, json.loads(body)["ok"]), (200, True))

    def test_unknown_get_is_404(self):
        status, _, body = self.request("GET", "/nope")
        self.assertEqual((status, json.loads(body)), (404, {"error": "not found"}))
        self.assertEqual(self.request("GET", "/healthz?x=1")[0], 404)

    def test_index_html_alias(self):
        status, headers, body = self.request("GET", "/index.html")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertIn(b"cipool next", body.lower())  # the new dashboard's root page

    def test_next_assets(self):
        status, headers, body = self.request("GET", "/_next/app.js")
        self.assertEqual((status, body), (200, b"console.log(1)"))
        self.assertEqual(headers["Content-Type"], "text/javascript; charset=utf-8")
        self.assertNotIn("Content-Security-Policy", headers)
        status, headers, body = self.request("GET", "/about")
        self.assertEqual((status, body), (200, b"<p>about</p>"))
        self.assertEqual(headers["Content-Security-Policy"], WEB_CSP)
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.request("GET", "/data.bin")[0], 404)  # unknown extension
        self.assertEqual(self.request("GET", "/nextish")[0], 404)
        self.assertEqual(self.request("GET", "/next/about")[0], 308)

    def test_callback_without_onboarding_is_404(self):
        self.assertEqual(self.request("GET", "/github/app/callback?state=s&code=c")[0], 404)

    def test_github_writes_without_onboarding_are_400(self):
        for kind in ("github-app", "github-billing"):
            status, body = self.post(f"/api/{kind}", {"owner": "alice"})
            self.assertEqual(status, 400)
            self.assertIn("unavailable", body["error"])


class Draining(Base):
    def test_stopping_controller_refuses_dashboard_changes(self):
        """R4: once the service starts stopping, a request that reached the handler makes no change."""
        self.db.raise_alert("stuck-job", "1", "queued")
        alert_id = self.db.one("SELECT id FROM alerts")["id"]
        self.e.draining.set()
        status, body = self.post("/api/alert-resolve", {"id": alert_id})
        self.assertEqual((status, body), (503, {"error": "controller is stopping"}))
        self.assertIsNone(self.db.one("SELECT resolved_at FROM alerts")["resolved_at"])
        self.assertEqual(self.request("GET", "/api/state")[0], 200)  # reads still answer
        self.e.draining.clear()
        self.assertEqual(self.post("/api/alert-resolve", {"id": alert_id}), (200, {"ok": True}))


class ResolveWebFile(unittest.TestCase):
    def test_rejects_traversal_and_foreign_prefix(self):
        with tempfile.TemporaryDirectory() as root:
            open(os.path.join(root, "a.js"), "w").close()
            self.assertIsNone(resolve_web_file("/other/a.js", root))
            self.assertIsNone(resolve_web_file("/a\\b", root))
            self.assertIsNone(resolve_web_file("/./a.js", root))
            self.assertIsNone(resolve_web_file("/next/a.js", root))  # legacy prefix redirects instead
            self.assertIsNone(resolve_web_file("a.js", root))
            self.assertEqual(resolve_web_file("/a.js", root), os.path.realpath(os.path.join(root, "a.js")))

    def test_symlink_out_of_root_is_rejected(self):
        with tempfile.TemporaryDirectory() as outside, tempfile.TemporaryDirectory() as root:
            secret = os.path.join(outside, "secret.html")
            open(secret, "w").close()
            os.symlink(secret, os.path.join(root, "leak.html"))
            self.assertIsNone(resolve_web_file("/leak", root))
            self.assertIsNone(resolve_web_file("/leak.html", root))


class Writes(Base):
    def test_post_guards(self):
        self.assertEqual(self.post("/api/mode", {"live": False}, {})[0], 403)
        self.assertEqual(self.post("/api/mode", {"live": False}, {**JSON, "Host": "evil.example"})[0], 403)
        status, body = self.post("/api/mode", "x" * 10, {**JSON, "Content-Length": "16385"})
        self.assertEqual((status, body), (413, {"error": "invalid body length"}))
        self.assertEqual(self.post("/api/mode", "[1]")[0], 400)
        self.assertEqual(self.post("/api/mode", "not json"), (400, {"error": "expected a JSON object"}))
        self.assertEqual(self.post("/api/mode", "", {**JSON, "Content-Length": "abc"})[0], 400)
        self.assertEqual(self.post("/api/unknown", {})[0], 404)
        self.assertEqual(self.post("/other/mode", {})[0], 404)

    def test_negative_content_length_is_413(self):
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as c:
            c.putrequest("POST", "/api/mode")
            c.putheader("X-CiPool", "1")
            c.putheader("Content-Length", "-1")
            c.endheaders()
            r = c.getresponse()
            self.assertEqual(r.status, 413)

    def test_empty_body_is_empty_object(self):
        self.assertEqual(self.post("/api/mode", ""), (400, {"error": "live must be true or false"}))

    def test_mode_live_requires_the_owner_confirmation_and_the_full_report(self):
        self.e.cfg["readiness"] = {"repository": "alice/api", "worker": "box", "egress_targets": ["lan=192.0.2.11:443"]}
        phrase = "GO LIVE alice/api box"
        with patch("cipool.readiness.report") as report:
            status, body = self.post("/api/mode", {"live": True})
        self.assertEqual(status, 409)
        self.assertIn(phrase, body["readiness"]["checks"][0]["reason"])
        report.assert_not_called()
        self.assertEqual(self.db.get("apply"), "0")
        probe = server.live.readiness.result
        checks = [probe("image_pull", "box", "unknown", "fixture", "Verify the digest."),
                  probe("worker_rootless", "box", "fail", "fixture", "Select the rootless context.")]
        with patch("cipool.readiness.report", return_value={"checks": checks}):
            status, body = self.post("/api/v1/mode", {"live": True, "confirmation": phrase})
        self.assertEqual(status, 409)
        self.assertEqual(body["readiness"]["checks"][-2:], checks)
        self.assertEqual((body["readiness"]["repository"], body["readiness"]["worker"]), ("alice/api", "box"))
        self.assertEqual(self.db.get("apply"), "0")
        passed = {"docker_binding": ["unix:///run/docker.sock", "fixture"], "checks": [row | {"status": "pass"} for row in checks]}
        with patch("cipool.readiness.report", return_value=passed):
            self.assertEqual(self.post("/api/v1/mode", {"live": True, "confirmation": phrase}), (200, {"ok": True}))
        self.assertEqual(self.db.get("apply"), "1")
        with patch("cipool.readiness.report", side_effect=AssertionError("dry mode does not probe")):
            self.assertEqual(self.post("/api/v1/mode", {"live": False}), (200, {"ok": True}))
        self.assertEqual(self.db.get("apply"), "0")

    def test_apply_change_type_error_becomes_invalid_value(self):
        with patch.object(server, "apply_change", side_effect=TypeError("boom")):
            self.assertEqual(self.post("/api/repo", {"full_name": "alice/api"}), (400, {"error": "invalid value"}))

    def test_router(self):
        status, body = self.post("/api/router", {})
        self.assertEqual(status, 200)
        self.assertIsInstance(body, list)
        self.assertEqual({row["owner"] for row in body} >= {"alice"}, True)

    def test_router_refuses_a_second_preview_until_the_first_finishes(self):
        entered, release = threading.Event(), threading.Event()
        responses = []

        def preview(*, apply, rotate=True):
            self.assertFalse(apply)
            self.assertFalse(rotate, "a preview must not advance the scheduled account rotation")
            entered.set()
            if not release.wait(4):
                raise TimeoutError("test did not release the preview")
            return []

        with patch.object(self.e.router, "run", side_effect=preview):
            first = threading.Thread(target=lambda: responses.append(self.post("/api/v1/router", {})))
            first.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.post("/api/router", {})[0], 409)
            finally:
                release.set()
                first.join(4)
            self.assertEqual(responses, [(200, [])])
            self.assertEqual(self.post("/api/v1/router", {}), (200, []))

    def test_background_preview_reports_progress_and_rejects_overlap(self):
        entered, release = threading.Event(), threading.Event()
        original = self.e.router._run

        def slow_preview(*args):
            self.assertFalse(args[0])
            entered.set()
            if not release.wait(4):
                raise TimeoutError("test did not release the preview")
            return original(*args)

        with patch.object(self.e.router, "_run", side_effect=slow_preview):
            self.assertEqual(self.get("/api/v1/router-preview"), (200, {"status": "idle"}))
            self.assertEqual(self.post("/api/v1/router-preview", {}), (202, {"ok": True}))
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.get("/api/v1/router-preview"), (200, {"status": "running"}))
                self.assertEqual(self.post("/api/v1/router-preview", {})[0], 409)
                self.assertEqual(self.post("/api/router", {})[0], 409)
            finally:
                release.set()
                self.e.routing_preview.worker().join(4)
            status, result = self.get("/api/v1/router-preview")
            self.assertEqual(status, 200)
            self.assertEqual(result["status"], "complete")
            self.assertTrue(result["rows"])
            self.db.x("UPDATE repos SET accessible=0 WHERE full_name='alice/api'")
            self.assertEqual(self.get("/api/v1/router-preview"), (200, {"status": "stale"}))

    def test_background_preview_can_stop_while_queued(self):
        with self.db.operation("router"):
            self.assertEqual(self.post("/api/v1/router-preview", {})[0], 202)
            self.assertEqual(self.get("/api/v1/router-preview"), (200, {"status": "queued"}))
            self.e.draining.set()
            self.assertEqual(self.post("/api/v1/router-preview", {})[0], 503)
        self.e.routing_preview.worker().join(4)
        self.assertEqual(self.get("/api/v1/router-preview"), (200, {"status": "stopped"}))

    def test_remove_machine_forgets_only_a_disabled_worker(self):
        db = self.db
        db.x("INSERT INTO machines(name,kind,host,enabled,slots) VALUES('retired','manual','retired.example',1,1)")
        for body in ({}, {"name": 5}, {"name": "retired", "enabled": False}):
            self.assertEqual(self.post("/api/v1/remove-machine", body), (400, {"error": "expected a worker name"}))
        self.assertEqual(self.post("/api/v1/remove-machine", {"name": "retired"})[0], 409)
        self.assertIsNotNone(db.one("SELECT 1 FROM machines WHERE name='retired'"))
        db.x("UPDATE machines SET enabled=0 WHERE name='retired'")
        self.assertEqual(self.post("/api/v1/remove-machine", {"name": "retired"}), (200, {"ok": True}))
        self.assertEqual(self.post("/api/v1/remove-machine", {"name": "retired"}), (409, {"error": "unknown machine"}))

    def test_check_machine(self):
        self.assertEqual(self.post("/api/check-machine", {"name": 5}), (404, {"error": "unknown machine"}))
        self.assertEqual(self.post("/api/check-machine", {"name": "ghost"})[0], 404)
        with patch.object(self.e, "check_machine", return_value={"status": "ok", "checked_at": 1}):
            self.assertEqual(self.post("/api/check-machine", {"name": "box"}),
                             (200, {"connection": {"status": "ok", "checked_at": 1}}))

    def test_first_worker_admission_requires_a_ready_check_for_its_login(self):
        self.db.x("UPDATE machines SET enabled=0, ever_enabled=0 WHERE name='box'")
        payload = {"name": "box", "enabled": True}
        self.assertEqual(self.post("/api/v1/machine", payload)[0], 400)
        machine = self.db.one("SELECT host,ssh_user FROM machines WHERE name='box'")
        self.e.connection_checks["box"] = (*machine.values(), {"status": "ready", "checked_at": 1})
        self.assertEqual(self.post("/api/v1/machine", {**payload, "ssh_user": "different"})[0], 400)
        self.assertEqual(self.post("/api/v1/machine", payload)[0], 200)
        self.e.connection_checks.clear()
        self.assertEqual(self.post("/api/v1/machine", {**payload, "enabled": False})[0], 200)
        self.assertEqual(self.post("/api/v1/machine", payload)[0], 200)

    def test_repository_with_revoked_access_cannot_be_enabled(self):
        self.db.x("UPDATE repos SET accessible=0, enabled=0, workflow_verified=0 WHERE full_name='alice/api'")
        status, _, body = self.request("GET", "/api/v1/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["repos"][0]["accessible"], 0)
        payload = {"full_name": "alice/api", "enabled": True, "workflow_verified": True}
        self.assertEqual(self.post("/api/v1/repo", payload)[0], 400)
        row = self.db.one("SELECT enabled,workflow_verified FROM repos WHERE full_name='alice/api'")
        self.assertEqual(row, {"enabled": 0, "workflow_verified": 0})

    def test_restore_hosted_with_workflow_verified_still_runs_restore(self):
        """A restore request that also sets workflow_verified must not take the ordinary update path."""
        self.db.x("UPDATE repos SET github_id=7, ci_runner='pool' WHERE full_name='alice/api'")
        payload = {"full_name": "alice/api", "restore_hosted": True, "workflow_verified": True, "enabled": True}
        # No recorded CI_RUNNER write yet: the disable is saved, and automatic recovery is reported as manual.
        status, body = self.post("/api/v1/repo", payload)
        self.assertEqual(status, 200)
        self.assertEqual((body["disabled"], body["recovery"]), (True, "manual"))
        self.assertIn("no recorded CI_RUNNER write", body["message"])
        self.assertEqual(self.db.one("SELECT enabled,workflow_verified FROM repos WHERE full_name='alice/api'"),
                         {"enabled": 0, "workflow_verified": 0})
        # With a recorded write, the restore path runs and marks recovery pending.
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at) "
                  "VALUES('alice/api','alice',7,'pool',1)")
        self.assertEqual(self.post("/api/v1/repo", payload), (200, {"ok": True}))
        self.assertEqual(self.db.one("SELECT enabled,workflow_verified FROM repos WHERE full_name='alice/api'"),
                         {"enabled": 0, "workflow_verified": 0})
        self.assertEqual(self.db.one("SELECT recovery_pending,recovery_status FROM managed_variables"),
                         {"recovery_pending": 1, "recovery_status": "pending"})

    def test_enable_after_restore_cancels_pending_hosted_recovery(self):
        self.db.x("UPDATE repos SET github_id=7, ci_runner='pool' WHERE full_name='alice/api'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at) "
                  "VALUES('alice/api','alice',7,'pool',1)")
        self.assertEqual(self.post("/api/v1/repo", {"full_name": "alice/api", "restore_hosted": True}),
                         (200, {"ok": True}))
        self.assertEqual(self.db.one("SELECT recovery_pending FROM managed_variables")["recovery_pending"], 1)
        payload = {"full_name": "alice/api", "enabled": True, "workflow_verified": True}
        self.assertEqual(self.post("/api/v1/repo", payload), (200, {"ok": True}))
        self.assertEqual(self.db.one("SELECT recovery_pending FROM managed_variables")["recovery_pending"], 0)
        self.assertEqual(self.db.one("SELECT enabled,workflow_verified FROM repos WHERE full_name='alice/api'"),
                         {"enabled": 1, "workflow_verified": 1})
        router = self.e.router
        self.db.put("apply", 1)
        router._start_cycle()
        router.gh._kind = lambda owner: "app"
        router.gh.require_private_repo = lambda *args: None
        router.gh.get_variable = lambda *args: "pool"
        router.gh.set_variable = lambda *args, **kwargs: self.fail("re-admitted repository must not be restored")
        router._recover_hosted(True, None, None, None)

    def test_enable_refused_for_inaccessible_repository_keeps_recovery_pending(self):
        self.db.x("UPDATE repos SET github_id=7, accessible=0 WHERE full_name='alice/api'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending) "
                  "VALUES('alice/api','alice',7,'pool',1,1)")
        self.assertEqual(self.post("/api/v1/repo", {"full_name": "alice/api", "enabled": True})[0], 400)
        self.assertEqual(self.db.one("SELECT recovery_pending FROM managed_variables")["recovery_pending"], 1)

    def test_f1_readmission_refuses_repository_replaced_after_review(self):
        self.db.x("UPDATE repos SET github_id=7, enabled=0, workflow_verified=0 WHERE full_name='alice/api'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending) "
                  "VALUES('alice/api','alice',7,'pool',1,1)")
        original = server._atomic

        def discovery_replaces_first(db, work):
            # Discovery records a different repository under the same name after the reviewed row was read.
            db.x("UPDATE repos SET github_id=8 WHERE full_name='alice/api'")
            return original(db, work)

        payload = {"full_name": "alice/api", "enabled": True, "workflow_verified": True}
        with patch.object(server, "_atomic", side_effect=discovery_replaces_first):
            status, body = self.post("/api/v1/repo", payload)
        self.assertEqual(status, 400)
        self.assertIn("Review the replacement", body["error"])
        self.assertEqual(self.db.one("SELECT enabled,workflow_verified FROM repos WHERE full_name='alice/api'"),
                         {"enabled": 0, "workflow_verified": 0})
        self.assertEqual(self.db.one("SELECT recovery_pending FROM managed_variables")["recovery_pending"], 1)
        # Reviewing the replacement (a fresh read of the same identity) admits it.
        self.assertEqual(self.post("/api/v1/repo", payload), (200, {"ok": True}))
        self.assertEqual(self.db.one("SELECT enabled FROM repos WHERE full_name='alice/api'")["enabled"], 1)

    def test_dashboard_action_with_a_reviewed_id_is_refused_after_a_replacement(self):
        # The operator reviewed ID 7; inventory now holds ID 8 under the same name. The action must not touch it.
        self.db.x("UPDATE repos SET github_id=8 WHERE full_name='alice/api'")
        before = self.db.one("SELECT enabled,workflow_verified FROM repos WHERE full_name='alice/api'")
        status, body = self.post("/api/v1/repo", {"full_name": "alice/api", "enabled": True, "workflow_verified": True,
                                                  "github_id": 7})
        self.assertEqual(status, 400)
        self.assertIn("changed in inventory", body["error"])
        self.assertEqual(self.db.one("SELECT enabled,workflow_verified FROM repos WHERE full_name='alice/api'"), before)
        # The same reviewed identity is accepted.
        self.assertEqual(self.post("/api/v1/repo", {"full_name": "alice/api", "enabled": True, "workflow_verified": True,
                                                    "github_id": 8}), (200, {"ok": True}))

    def test_f1_same_identity_updates_still_work(self):
        self.db.x("UPDATE repos SET github_id=7, enabled=0 WHERE full_name='alice/api'")
        self.assertEqual(self.post("/api/v1/repo", {"full_name": "alice/api", "enabled": True}), (200, {"ok": True}))
        self.db.x("UPDATE repos SET github_id=NULL, enabled=0 WHERE full_name='alice/api'")
        self.assertEqual(self.post("/api/v1/repo", {"full_name": "alice/api", "enabled": True}), (200, {"ok": True}))

    def test_f6_restore_with_ambiguous_write_names_unknown_outcome(self):
        self.db.x("UPDATE repos SET github_id=7 WHERE full_name='alice/api'")
        self.db.x("""INSERT INTO routing_write_intents(repo,owner,github_id,value,started_at,state)
                     VALUES('alice/api','alice',7,'pool',1,'sending')""")
        # No routing cycle holds the lock, so this 'sending' intent outlived its controller: never ownership.
        status, body = self.post("/api/v1/repo", {"full_name": "alice/api", "restore_hosted": True})
        self.assertEqual(status, 200)
        self.assertEqual((body["ok"], body["disabled"], body["recovery"], body["reason"]),
                         (True, True, "manual", "unknown-outcome"))
        self.assertIn("unknown outcome", body["message"])
        self.assertIn("Confirm hosted", body["message"])
        self.assertEqual(self.db.one("SELECT enabled FROM repos WHERE full_name='alice/api'")["enabled"], 0)

    def test_f13_confirm_hosted_endpoint_reads_and_clears_without_readmitting(self):
        self.db.x("UPDATE repos SET github_id=7, enabled=0, workflow_verified=0 WHERE full_name='alice/api'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending) "
                  "VALUES('alice/api','alice',7,'pool',1,1)")
        self.db.raise_alert("hosted-recovery", "alice/api", "synthetic")
        self.gh.repos["alice/api"] = {"id": 7}
        self.gh.vars["alice/api"] = "pool"
        status, body = self.post("/api/v1/repo-confirm-hosted", {"full_name": "alice/api"})
        self.assertEqual(status, 400)
        self.assertIn("not the JSON string", body["error"])
        self.gh.vars["alice/api"] = '"ubuntu-latest"'  # The owner fixed it in GitHub with a personal token.
        self.assertEqual(self.post("/api/v1/repo-confirm-hosted", {"full_name": "alice/api"}), (200, {"ok": True}))
        self.assertIsNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/api'"))
        self.assertEqual(self.db.one("SELECT enabled,workflow_verified FROM repos WHERE full_name='alice/api'"),
                         {"enabled": 0, "workflow_verified": 0})
        self.assertIsNone(self.db.one("SELECT 1 FROM alerts WHERE kind='hosted-recovery' AND resolved_at IS NULL"))
        self.assertFalse([c for c in self.gh.calls if c[0] in ("PATCH", "POST") and "variables" in c[1]])
        self.assertEqual(self.post("/api/v1/repo-confirm-hosted", {"full_name": 5})[0], 400)

    def _pending_recovery(self):
        self.db.x("UPDATE repos SET github_id=7, enabled=0, workflow_verified=0 WHERE full_name='alice/api'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending,"
                  "recovery_status) VALUES('alice/api','alice',7,'pool',1,1,'pending')")
        self.db.raise_alert("hosted-recovery", "alice/api", "synthetic")

    def _recovery_open(self):
        alert = self.db.one("SELECT 1 FROM alerts WHERE kind='hosted-recovery' AND key='alice/api' "
                            "AND resolved_at IS NULL")
        return self.db.one("SELECT recovery_pending FROM managed_variables")["recovery_pending"] == 1 and bool(alert)

    def test_fa_verifying_workflow_without_enabling_keeps_hosted_recovery_pending(self):
        self._pending_recovery()
        self.assertEqual(self.post("/api/v1/repo", {"full_name": "alice/api", "workflow_verified": True}),
                         (200, {"ok": True}))
        self.assertTrue(self._recovery_open(), "a disabled repository still needs hosted recovery")
        self.assertEqual(self.post("/api/v1/repo", {"full_name": "alice/api", "workflow_verified": False}),
                         (200, {"ok": True}))
        self.assertEqual(self.post("/api/v1/repo", {"full_name": "alice/api", "enabled": True}), (200, {"ok": True}))
        self.assertTrue(self._recovery_open(), "enabled but unverified is not eligible for routing")
        self.assertEqual(self.post("/api/v1/repo", {"full_name": "alice/api", "workflow_verified": True}),
                         (200, {"ok": True}))
        self.assertFalse(self._recovery_open(), "enabled and verified: the owner re-admitted it")

    def test_fa_readmission_clears_manual_recovery_only_when_eligible(self):
        self.db.x("UPDATE repos SET github_id=7 WHERE full_name='alice/api'")
        self.assertEqual(self.post("/api/v1/repo", {"full_name": "alice/api", "restore_hosted": True})[0], 200)
        self.assertEqual(self.post("/api/v1/repo", {"full_name": "alice/api", "enabled": True})[0], 200)
        self.assertTrue(self.db.one("SELECT 1 FROM manual_recoveries WHERE repo='alice/api'"))
        self.assertEqual(self.post("/api/v1/repo", {"full_name": "alice/api", "workflow_verified": True})[0], 200)
        self.assertIsNone(self.db.one("SELECT 1 FROM manual_recoveries WHERE repo='alice/api'"))

    def test_fd_readmission_and_restore_refuse_while_a_recovery_write_is_unsettled(self):
        self._pending_recovery()
        # A fence written by the controller before its recovery PATCH could leave; this process cannot see it finish.
        self.db.x("INSERT INTO recovery_write_fences(repo,process,attempt,opened_at) VALUES('alice/api',?,'a',1)",
                  (f"{os.getppid()}:controller",))
        for payload in ({"full_name": "alice/api", "enabled": True, "workflow_verified": True},
                        {"full_name": "alice/api", "restore_hosted": True}):
            status, body = self.post("/api/v1/repo", payload)
            self.assertEqual(status, 400)
            self.assertIn("may still be in flight", body["error"])
        self.assertEqual(self.db.one("SELECT enabled,workflow_verified FROM repos"),
                         {"enabled": 0, "workflow_verified": 0})
        self.assertTrue(self._recovery_open())

    def test_ff_restore_reports_committed_disable_separately_from_queued_recovery(self):
        self.db.x("UPDATE repos SET github_id=7 WHERE full_name='alice/api'")
        status, body = self.post("/api/v1/repo", {"full_name": "alice/api", "restore_hosted": True})
        self.assertEqual(status, 200, "the disable was committed and dispatch has stopped")
        self.assertEqual({key: body[key] for key in ("ok", "disabled", "recovery", "reason")},
                         {"ok": True, "disabled": True, "recovery": "manual", "reason": "no-managed-write"})
        self.assertIn("Confirm hosted", body["message"])
        self.assertEqual(self.db.one("SELECT enabled FROM repos")["enabled"], 0)
        # Queued automatic recovery stays a plain success.
        self.db.x("UPDATE repos SET enabled=1, workflow_verified=1 WHERE full_name='alice/api'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at) "
                  "VALUES('alice/api','alice',7,'pool',1)")
        self.assertEqual(self.post("/api/v1/repo", {"full_name": "alice/api", "restore_hosted": True}),
                         (200, {"ok": True}))

    def test_queue_rule_validates_its_body_and_reports_refusals(self):
        for body in ({"scope": "repo"}, {"scope": "repo", "target": "x", "extra": 1},
                     {"scope": "repo", "target": "x", "prioritized": 1}):
            self.assertEqual(self.post("/api/v1/queue-rule", body)[0], 400, body)
        for body in ({"scope": "owner", "target": "nobody", "prioritized": True}, {"scope": ["repo"], "target": "x", "mode": "any"},
                     {"scope": "repo", "target": "x", "branch": None, "mode": "any"},
                     {"scope": "repo", "target": "x", "mode": ["only"]}):
            status, reply = self.post("/api/v1/queue-rule", body)
            self.assertEqual(status, 409, body)
            self.assertTrue(reply["error"])
        with patch.object(self.e, "set_queue_rule") as rule:
            body = {"scope": "branch", "target": "a/b", "branch": "fix", "mode": "only", "machine": "w1"}
            self.assertEqual(self.post("/api/v1/queue-rule", body), (200, {"ok": True}))
        rule.assert_called_once_with("branch", "a/b", "fix", prioritized=None, mode="only", machine="w1")

    def test_priority(self):
        self.assertEqual(self.post("/api/priority", {"id": "1", "prioritized": True})[0], 400)
        self.assertEqual(self.post("/api/priority", {"id": 1, "prioritized": 1})[0], 400)
        status, body = self.post("/api/priority", {"id": 999, "prioritized": True})
        self.assertEqual(status, 409)
        self.assertIn("prioritized", body["error"])
        with patch.object(self.e, "prioritize", return_value=None) as prio:
            self.assertEqual(self.post("/api/priority", {"id": 7, "prioritized": False}), (200, {"ok": True}))
        prio.assert_called_once_with(7, False)

    def test_alert_resolve(self):
        self.db.x("INSERT INTO alerts(id,ts,kind,key,detail) VALUES(1,1,'k','synthetic','d')")
        self.assertEqual(self.post("/api/alert-resolve", {"id": "1"}), (400, {"error": "invalid alert id"}))
        self.assertEqual(self.post("/api/alert-resolve", {"id": 1}), (200, {"ok": True}))
        self.assertIsNotNone(self.db.one("SELECT resolved_at FROM alerts WHERE id=1")["resolved_at"])

    def test_add_worker(self):
        status, body = self.post("/api/add-worker", {"name": "w", "host": "w.test", "user": "", "slots": 2,
                                                     "class": "always_on"})
        self.assertEqual((status, body), (400, {"error": "Enter a worker name and SSH login."}))
        with patch.object(self.e, "add_ssh_worker") as add:
            self.assertEqual(self.post("/api/add-worker", {"name": "w", "host": "w.test", "user": "ci", "slots": 2,
                                                           "class": "always_on"}), (200, {"ok": True}))
        add.assert_called_once_with("w", "w.test", "ci", 2, "always_on", actor="local", source="dashboard")
        with patch.object(self.e, "add_ssh_worker", side_effect=OSError("down")):
            status, body = self.post("/api/add-worker", {})
        self.assertEqual(status, 502)
        self.assertIn("Setup could not start", body["error"])

    def test_discover_runs_once_at_a_time(self):
        release, started = threading.Event(), threading.Event()

        def slow():
            started.set()
            release.wait(5)

        with patch.object(self.e, "discover", side_effect=slow):
            self.assertEqual(self.post("/api/discover", {}), (202, {"ok": True}))
            self.assertTrue(started.wait(5))
            self.assertEqual(self.post("/api/discover", {}), (409, {"error": "discovery already running"}))
            release.set()
            for _ in range(200):
                status, _ = self.post("/api/discover", {})
                if status == 202:
                    break
                threading.Event().wait(0.01)
            self.assertEqual(status, 202)


class CollaboratorInvitations(Base):
    path = "/api/v1/collaborator-invitations"

    def setUp(self):
        super().setUp()
        self.e.cfg["main_account"] = RECIPIENT
        self.github = InvitationGitHub(self.db)
        self.e.gh.transport = self.github

    def preview(self, *grants):
        code, approved = self.post(self.path, {"grants": list(grants)})
        self.assertEqual(code, 200, approved)
        self.assertEqual(self.github.writes, [])
        return approved

    def test_candidates_and_validation_keep_setup_independent(self):
        add_repo(self.db, "alice/new", enabled=0)
        self.db.x("UPDATE repos SET github_id=789 WHERE full_name='alice/new'")
        status, body = self.get(self.path)
        self.assertEqual(status, 200)
        self.assertEqual([repo["repo"] for repo in body["repositories"]], [READ["repo"], WRITE["repo"]])
        for data in ({}, {"grants": None}, {"grants": [{"repo": READ["repo"], "role": "read"}]},
                     {"grants": [READ | {"repo": "alice/new", "github_id": 789}]},
                     {"preview": 42, "action": "apply"}, {"preview": "some-preview", "action": "wrong"}):
            with self.subTest(data=data):
                self.assertEqual(self.post(self.path, data)[0], 400)
        self.e.cfg["main_account"] = ""
        self.assertEqual(self.get(self.path)[0], 400)
        self.assertEqual(self.get("/api/v1/onboarding")[0], 200)

    def test_candidates_return_sanitized_503_when_inventory_is_locked(self):
        with patch.object(self.db, "q", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.get(self.path), (503, {"error": "Repository inventory is unavailable."}))

    def test_origin_guard_cancel_and_replay(self):
        approved = self.preview(READ)
        for headers in ({}, JSON | {"Origin": "https://untrusted.example"}):
            code, _ = self.post(self.path, {"preview": approved["preview"], "action": "apply"}, headers)
            self.assertEqual(code, 403)
        body = {"preview": approved["preview"], "action": "cancel"}
        self.assertEqual(self.post(self.path, body), (200, {"ok": True}))
        self.assertEqual(self.post(self.path, body | {"action": "apply"})[0], 409)
        self.assertEqual(self.github.writes, [])

    def test_applies_server_preview_once_and_reports_partial_failure(self):
        approved = self.preview(READ, WRITE)
        self.assertEqual(approved["grants"], [{"repo": READ["repo"], "role": "read"},
                                               {"repo": WRITE["repo"], "role": "write"}])
        body = {"preview": approved["preview"], "action": "apply"}
        self.assertEqual(self.post(self.path, body | {"grants": [WRITE]})[0], 400)
        self.github.write_responses[WRITE["repo"]] = (422, {})
        code, response = self.post(self.path, body)
        self.assertEqual(code, 200)
        self.assertEqual(response["results"], [
            {"repo": READ["repo"], "role": "read", "outcome": "invited", "invitation": 1},
            {"repo": WRITE["repo"], "role": "write", "outcome": "failed", "detail": "HTTP 422"},
        ])
        self.assertEqual(self.post(self.path, body)[0], 409)
        self.assertEqual(self.github.writes, [(READ["repo"], {"permission": "pull"}), (WRITE["repo"], None)])
        self.assertFalse(self.db.is_live())

    def test_scope_drift_refuses_entire_batch_and_consumes_preview(self):
        approved = self.preview(READ, WRITE)
        self.github.repos[WRITE["repo"]]["id"] = 999
        body = {"preview": approved["preview"], "action": "apply"}
        code, response = self.post(self.path, body)
        self.assertEqual(code, 409)
        self.assertIn("No invitations sent", response["error"])
        self.github.repos[WRITE["repo"]]["id"] = WRITE["github_id"]
        replay_code, replay = self.post(self.path, body)
        self.assertEqual(replay_code, 409)
        self.assertIn("already used", replay["error"])
        self.assertEqual(self.github.writes, [])

    def test_drain_beginning_while_the_body_is_read_refuses_preview_and_apply(self):
        approved = self.preview(READ)
        real_loads = server.json.loads

        def drain_then_parse(raw, *args, **kwargs):
            self.e.begin_drain()
            return real_loads(raw, *args, **kwargs)
        for body in ({"grants": [READ]}, {"preview": approved["preview"], "action": "apply"}):
            with self.subTest(body=body), patch.object(server.json, "loads", side_effect=drain_then_parse):
                self.e.draining.clear()
                code, response = self.post(self.path, body)
                self.assertEqual((code, response), (503, {"error": "controller is stopping"}))
        self.assertEqual(self.github.writes, [])

    def test_apply_is_refused_once_drain_begins_and_registered_until_done(self):
        approved = self.preview(READ)
        seen = []
        self.github.on_write = lambda: seen.append(self.e._active_invitation_applies)
        code, response = self.post(self.path, {"preview": approved["preview"], "action": "apply"})
        self.assertEqual(code, 200, response)
        self.assertEqual(seen, [1])
        self.assertTrue(self.e.wait_invitation_applies(time.monotonic() + 1))
        self.assertEqual(self.e._active_invitation_applies, 0)
        self.github.writes.clear()
        approved = self.preview(WRITE)
        real_apply = self.e.invitation_apply

        def drain_first():
            self.e.begin_drain()  # drain begins after the request passed the server's drain checks
            return real_apply()
        with patch.object(self.e, "invitation_apply", side_effect=drain_first):
            code, response = self.post(self.path, {"preview": approved["preview"], "action": "apply"})
        self.assertEqual((code, response), (503, {"error": "controller is stopping"}))
        self.assertEqual(self.github.writes, [])
        self.assertTrue(self.e.wait_invitation_applies(time.monotonic() + 1))
        self.assertEqual(self.e._active_invitation_applies, 0)

    def test_operation_lock_failure_returns_a_no_send_response(self):
        approved = self.preview(READ)
        with patch.object(self.db, "operation", side_effect=OSError("lock path unavailable")):
            code, response = self.post(self.path, {"preview": approved["preview"], "action": "apply"})
        self.assertEqual(code, 409)
        self.assertIn("No invitations sent", response["error"])
        self.assertEqual(self.github.writes, [])

    def test_stop_waits_for_the_apply_response_to_be_written(self):
        # Codex on the Opus change: the apply was unregistered before its response was written, so with the response
        # write blocked Service.stop() saw nothing running and returned [] at once.
        from cipool.engine import Service
        previews = [self.preview(READ), self.preview(WRITE)]
        handler = self.server.RequestHandlerClass
        real_send = handler._send
        writing, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        class BlockedWriter:
            def __init__(self, wfile):
                self._wfile = wfile

            def __getattr__(self, name):
                return getattr(self._wfile, name)

            def write(self, data):
                if b'"results"' in data:  # the apply's response body
                    writing.set()
                    release.wait(5)
                return self._wfile.write(data)

        def send(h, *args, **kwargs):
            h.wfile = BlockedWriter(h.wfile)
            return real_send(h, *args, **kwargs)

        def apply(approved):
            responses = []
            poster = threading.Thread(target=lambda: responses.append(
                self.post(self.path, {"preview": approved["preview"], "action": "apply"})))
            threads.append(poster)
            poster.start()
            self.assertTrue(writing.wait(5), "the apply response was not written")
            self.assertEqual(self.e._active_invitation_applies, 1)
            return poster, responses

        patcher = patch.object(handler, "_send", send)
        patcher.start()
        self.addCleanup(patcher.stop)
        threads = []

        def cleanup_threads():
            release.set()
            for thread in threads:
                if thread.ident is not None:
                    thread.join(5)
                    self.assertFalse(thread.is_alive(), f"{thread.name or 'test'} thread did not stop")

        self.addCleanup(cleanup_threads)
        try:
            # Released within the grace period: stop() returns once the response has been written.
            poster, responses = apply(previews[0])
            stop_results, stopped, draining = [], threading.Event(), threading.Event()
            real_begin_drain = self.e.begin_drain

            def begin_drain(deadline):
                draining.set()
                return real_begin_drain(deadline=deadline)

            stopper = threading.Thread(target=lambda: (stop_results.extend(Service(self.e, stop_grace_s=5).stop()),
                                                         stopped.set()))
            threads.append(stopper)
            with patch.object(self.e, "begin_drain", side_effect=begin_drain):
                stopper.start()
                self.assertTrue(draining.wait(2), "stop did not begin draining")
                self.assertFalse(stopped.wait(0.1), "stop returned while the response was blocked")
                release.set()
                stopper.join(5)
            self.assertTrue(stopped.is_set())
            self.assertEqual(stop_results, [])
            poster.join(5)
            self.assertEqual(responses[0][0], 200)
            self.assertEqual(responses[0][1]["results"][0]["outcome"], "invited")
            self.assertTrue(self.e.wait_invitation_applies(time.monotonic() + 1))
            self.assertEqual(self.e._active_invitation_applies, 0)
            # Still blocked when the grace period ends: stop() names the apply instead of returning [].
            self.e.draining.clear()
            writing.clear()
            release.clear()
            poster, responses = apply(previews[1])
            stop_results, stop_elapsed, stopped = [], [], threading.Event()
            svc = Service(self.e, stop_grace_s=0.3)

            def stop():
                started = time.monotonic()
                stop_results.extend(svc.stop())
                stop_elapsed.append(time.monotonic() - started)
                stopped.set()

            stopper = threading.Thread(target=stop)
            threads.append(stopper)
            stopper.start()
            self.assertTrue(stopped.wait(2))
            self.assertGreaterEqual(stop_elapsed[0], svc.stop_grace_s, "stop returned before the grace period elapsed")
            self.assertEqual(stop_results, ["collaborator invitations"])
            self.assertEqual(self.e._active_invitation_applies, 1)
            release.set()
            poster.join(5)
            stopper.join(5)
            self.assertTrue(self.e.wait_invitation_applies(time.monotonic() + 1))
        finally:
            cleanup_threads()
        self.assertEqual(responses[0][0], 200)
        self.assertEqual(self.e._active_invitation_applies, 0)

    def test_fixture_reset_route_is_not_in_the_controller(self):
        self.assertEqual(self.post("/__fixture__/collaborator-invitations/reset", {})[0], 404)

    def test_github_read_failure_cannot_create_preview(self):
        self.github.permission_failures[READ["repo"]] = 403
        code, response = self.post(self.path, {"grants": [READ]})
        self.assertEqual(code, 502)
        self.assertEqual(response, {"error": "HTTP 403"})
        self.assertEqual(self.github.writes, [])

    def test_drain_during_preview_discards_the_token(self):
        preview = server.access.preview

        def preview_then_drain(*args, **kwargs):
            approved = preview(*args, **kwargs)
            self.e.begin_drain()
            return approved

        with patch.object(server.access, "preview", side_effect=preview_then_drain), \
                patch.object(server.access.PendingPreviews, "store") as store:
            self.assertEqual(self.post(self.path, {"grants": [READ]}), (503, {"error": "controller is stopping"}))
            store.assert_not_called()

    def test_preview_has_a_deadline_and_stores_nothing_when_preflight_fails(self):
        remaining = []

        def fail_with_deadline(*args, deadline):
            remaining.append(deadline - time.monotonic())
            raise GHError(0, "GitHub request timed out")

        with patch.object(server.access, "preview", side_effect=fail_with_deadline), \
                patch.object(server.access.PendingPreviews, "store") as store:
            code, response = self.post(self.path, {"grants": [READ]})
        self.assertEqual(code, 502)
        self.assertIn("timed out", response["error"])
        self.assertEqual(len(remaining), 1)
        self.assertGreater(remaining[0], 0)
        self.assertLessEqual(remaining[0], server.access.MAX_PREVIEW_SECONDS)
        store.assert_not_called()


class Onboarding(Base):
    onboarding = True

    def test_state_includes_billing_status(self):
        status, _, body = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["auth"]["billing_setup"], {"alice": {"status": "pending"}})

    def test_callback_does_not_finish_setup_during_shutdown(self):
        self.e.draining.set()
        status, _, _ = self.request("GET", "/github/app/callback?state=abc&code=xyz")
        self.assertEqual(status, 503)
        self.assertEqual(self.fake.calls, [])

    def test_callback_success_without_a_dashboard_build_says_so(self):
        status, headers, body = self.request("GET", "/github/app/callback?state=abc&code=xyz")
        self.assertEqual(status, 200)  # no dashboard build in web_root
        self.assertTrue(body.startswith(b"GitHub App created. The CIPool dashboard is not built"))
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(self.fake.calls, [("finish", "abc", "xyz")])
        self.request("GET", "/github/app/callback")
        self.assertEqual(self.fake.calls[-1], ("finish", "", ""))

    def test_callback_returns_to_get_started_when_the_dashboard_is_built(self):
        os.makedirs(os.path.join(self.tmp.name, "get-started"))
        with open(os.path.join(self.tmp.name, "get-started", "index.html"), "w") as page:
            page.write("<!doctype html>")
        status, headers, _ = self.request("GET", "/github/app/callback?state=abc&code=xyz")
        self.assertEqual((status, headers["Location"]), (303, "/get-started/"))
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(self.fake.calls, [("finish", "abc", "xyz")])

    def test_callback_errors(self):
        self.fake.fail = ValueError("state expired")
        status, headers, body = self.request("GET", "/github/app/callback?state=a&code=b")
        self.assertEqual((status, body), (400, b"state expired"))
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.fake.fail = RuntimeError("github down")
        status, _, body = self.request("GET", "/github/app/callback?state=a&code=b")
        self.assertEqual(status, 502)
        self.assertNotIn(b"github down", body)

    def test_callback_rejects_foreign_origin(self):
        self.assertEqual(self.request("GET", "/github/app/callback", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.fake.calls, [])

    def test_start_app_uses_request_host(self):
        status, body = self.post("/api/github-app", {"owner": "alice", "name": "pool", "organization": True})
        self.assertEqual((status, body), (200, {"url": "https://github.example/apps/new"}))
        self.assertEqual(self.fake.calls[-1], ("start_app", "alice", "pool",
                                               f"http://127.0.0.1:{self.port}/github/app/callback", True, "private"))
        self.post("/api/github-app", {"owner": "alice", "name": "pool", "visibility": "public"})
        self.assertEqual(self.fake.calls[-1][-1], "public")
        self.post("/api/github-app", {"owner": "alice", "name": "pool", "organization": "yes"})
        self.assertEqual(self.fake.calls[-1][-2:], (False, "private"))
        before = len(self.fake.calls)
        status, body = self.post("/api/github-app", {"owner": "alice", "name": "pool", "visibility": "invalid"})
        self.assertEqual(status, 400)
        self.assertIn("Choose private", body["error"])
        self.assertEqual(len(self.fake.calls), before)

    def test_start_billing(self):
        self.assertEqual(self.post("/api/v1/github-billing", {"owner": "bob"}),
                         (200, {"url": "https://github.example/billing"}))
        self.fake.fail = KeyError("x")
        self.assertEqual(self.post("/api/github-billing", {"owner": "bob"})[0], 502)
        self.fake.fail = ValueError("pick an owner")
        self.assertEqual(self.post("/api/github-billing", {}), (400, {"error": "pick an owner"}))

    def test_github_transport_failure_during_onboarding_is_a_redacted_502(self):
        # The urllib transport raises GHError for connection failures and timeouts (cipool.github._urllib_transport).
        self.fake.fail = GHError(0, "GitHub connection failed secret-detail")
        status, _, body = self.request("GET", "/github/app/callback?state=a&code=b")
        self.assertEqual((status, body), (502, b"GitHub App setup failed. Return to the dashboard to retry."))
        for path, data in (("/api/v1/github-billing", {"owner": "bob"}),
                           ("/api/v1/github-app", {"owner": "alice", "name": "pool"})):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, data), (502, {
                    "error": "Setup could not start. Check GitHub App settings and try again."}))


class PublicOrigin(Base):
    onboarding = True
    env = {"CIPOOL_DASHBOARD_URL": "https://ci.example.test/"}

    def test_redirect_uses_public_origin(self):
        status, _ = self.post("/api/github-app", {"owner": "alice", "name": "pool"},
                              {**JSON, "Host": "ci.example.test", "Origin": "https://ci.example.test"})
        self.assertEqual(status, 200)
        self.assertEqual(self.fake.calls[-1][3], "https://ci.example.test/github/app/callback")

    def test_redirect_uses_public_origin_when_proxy_rewrites_host_to_loopback(self):
        # The reverse proxy rewrites Host and Origin to the controller's loopback address for its origin checks.
        local_origin = f"http://127.0.0.1:{self.port}"
        status, _ = self.post("/api/github-app", {"owner": "alice", "name": "pool"},
                              {**JSON, "Host": f"127.0.0.1:{self.port}", "Origin": local_origin})
        self.assertEqual(status, 200)
        self.assertEqual(self.fake.calls[-1][3], "https://ci.example.test/github/app/callback")


class BadPublicUrl(unittest.TestCase):
    def test_invalid_dashboard_urls_are_rejected(self):
        e, db, _, _ = make_engine(live=False)
        for url in ("http://ci.example.test", "https://", "https://u@ci.example.test", "https://ci.example.test/x",
                    "https://ci.example.test?q=1", "https://ci.example.test#f"):
            with patch.dict(os.environ, {"CIPOOL_DASHBOARD_URL": url}), self.assertRaises(ValueError, msg=url):
                make_handler(e)


class DirectHandler(unittest.TestCase):
    """Drive the handler class without a socket to cover non-default bind addresses."""

    def setUp(self):
        self.e, self.db, _, _ = make_engine(live=False)
        self.H = make_handler(self.e, web_root=tempfile.mkdtemp())

    def call(self, address, host, method="GET", path="/api/state"):
        h = self.H.__new__(self.H)
        h.server = SimpleNamespace(server_address=address)
        h.headers = Message()
        if host is not None:
            h.headers["Host"] = host
        h.command, h.path, h.request_version, h.requestline = method, path, "HTTP/1.1", f"{method} {path} HTTP/1.1"
        h.client_address = ("127.0.0.1", 1)
        h.rfile, h.wfile = io.BytesIO(), io.BytesIO()
        getattr(h, "do_" + method)()
        return int(h.wfile.getvalue().split(b" ", 2)[1])

    def test_port_80_accepts_bare_host(self):
        self.assertEqual(self.call(("127.0.0.1", 80), "127.0.0.1"), 200)
        self.assertEqual(self.call(("127.0.0.1", 80), "localhost"), 200)
        self.assertEqual(self.call(("127.0.0.1", 80), "localhost:80"), 200)

    def test_other_loopback_has_no_localhost_alias(self):
        self.assertEqual(self.call(("127.0.0.2", 8080), "127.0.0.2:8080"), 200)
        self.assertEqual(self.call(("127.0.0.2", 8080), "localhost:8080"), 403)
        self.assertEqual(self.call(("127.0.0.2", 8080), None), 403)

    def test_head_non_static_is_405(self):
        self.assertEqual(self.call(("127.0.0.1", 8080), "127.0.0.1:8080", "HEAD", "/api/state"), 405)


class ApplyChange(unittest.TestCase):
    def setUp(self):
        self.e, self.db, _, _ = make_engine(live=False)
        add_repo(self.db, "alice/api")
        add_repo(self.db, "alice/old", enabled=0, archived=1)
        add_machine(self.db, "box")

    def test_validation_errors(self):
        db = self.db
        self.assertEqual(apply_change(db, "thing", {}), "unknown change")
        self.assertEqual(apply_change(db, "repo", {}), "full_name is required")
        self.assertEqual(apply_change(db, "repo", {"full_name": ""}), "full_name is required")
        self.assertEqual(apply_change(db, "repo", {"full_name": "alice/none"}), "unknown repo")
        self.assertEqual(apply_change(db, "repo", {"full_name": "alice/api", "enabled": 1}),
                         "enabled must be true or false")
        self.assertEqual(apply_change(db, "repo", {"full_name": "alice/api", "owner": "x"}), "unknown field owner")
        self.assertEqual(apply_change(db, "machine", {"name": "box", "ssh_user": 5}), "invalid ssh_user")
        self.assertTrue(apply_change(db, "machine", {"name": "box", "extra_labels": "x" * 101})
                        .startswith("invalid extra_labels"))
        self.assertEqual(apply_change(db, "machine", {"name": "box", "class": "big"}), "invalid class")
        self.assertIn("reserved", apply_change(db, "machine", {"name": "box", "extra_labels": "gpu,ubuntu-latest"}))
        self.assertIsNone(apply_change(db, "machine", {"name": "box", "extra_labels": " GPU,big "}))
        self.assertEqual(db.one("SELECT extra_labels FROM machines WHERE name='box'")["extra_labels"], "gpu,big")
        self.assertEqual(apply_change(db, "repo", {"full_name": "alice/api", "priority": True}), "priority must be 0-9")
        self.assertEqual(apply_change(db, "repo", {"full_name": "alice/old", "enabled": True}),
                         "archived repos cannot be enabled")
        self.assertEqual(apply_change(db, "mode", {"live": 1}), "live must be true or false")
        self.assertEqual(apply_change(db, "mode", {"live": True}),
                         "Live mode requires scoped readiness and explicit confirmation.")

    def test_noop_and_updates(self):
        before = self.db.one("SELECT * FROM repos WHERE full_name='alice/api'")
        self.assertIsNone(apply_change(self.db, "repo", {"full_name": "alice/api"}))
        self.assertEqual(self.db.one("SELECT * FROM repos WHERE full_name='alice/api'"), before)
        self.assertIsNone(apply_change(self.db, "machine", {"name": "box", "class": "opportunistic", "slots": 4}))
        row = self.db.one("SELECT class, slots FROM machines WHERE name='box'")
        self.assertEqual((row["class"], row["slots"]), ("opportunistic", 4))
        self.assertIsNone(apply_change(self.db, "repo", {"full_name": "alice/old", "enabled": False}))


class Serve(unittest.TestCase):
    def test_serve_binds_loopback_only(self):
        e, db, _, _ = make_engine(live=False)
        with patch.object(server.telemetry, "configure") as configure:
            srv = serve(e, None, 0)
        try:
            configure.assert_called_once_with()
            self.assertEqual(srv.server_address[0], "127.0.0.1")
        finally:
            srv.server_close()
        for bad in ("0.0.0.0", "192.0.2.1", "::1", "localhost"):
            with self.assertRaises(SystemExit):
                resolve_bind(bad)


if __name__ == "__main__":
    unittest.main()


class DashboardServerErrorTests(unittest.TestCase):
    """A client that disconnects mid-response is routine; every other handler error still reaches stderr."""

    def setUp(self):
        self.srv = server.DashboardServer(("127.0.0.1", 0), server.BaseHTTPRequestHandler)
        self.addCleanup(self.srv.server_close)

    def _report(self, error):
        stderr = io.StringIO()
        with patch.object(sys, "stderr", stderr):
            try:
                raise error
            except Exception:
                self.srv.handle_error(None, ("127.0.0.1", 50000))
        return stderr.getvalue()

    def test_client_disconnects_are_quiet(self):
        for error in (BrokenPipeError(), ConnectionResetError(), ConnectionAbortedError()):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(self._report(error), "")

    def test_other_errors_still_print_a_traceback(self):
        self.assertIn("RuntimeError: boom", self._report(RuntimeError("boom")))
