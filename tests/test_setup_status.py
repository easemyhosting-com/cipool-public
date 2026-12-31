"""SIMULATED: connector/onboarding status, the /api/v1 routes and the dashboard routes. No network, GitHub or Docker."""
import copy, http.client, json, os, sys, tempfile, threading, unittest
from contextlib import closing
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from test_cipool import add_machine, add_repo, make_engine
from cipool import setup_status as ss
from cipool.engine import DEFAULTS
from cipool.server import WEB_CSP, make_handler, resolve_web_file
from cipool.telemetry import safe_route

PINNED = {"image": "registry.example/runner@sha256:" + "a" * 64, "entrypoint": "/usr/local/bin/cipool-runner",
          "uid": 1000, "gid": 1000}


def cfg(**over):
    c = copy.deepcopy(DEFAULTS)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(c.get(k), dict):
            c[k].update(v)
        else:
            c[k] = v
    return c


def snapshot(configured=False, owners=(), signed=(), repos=(), machines=(), live=False, plan_checked_at=None,
             slug="cipool-pool"):
    return {
        "live": live, "plan_checked_at": plan_checked_at,
        "auth": {"configured": configured, "slug": slug if configured else "",
                 "owners": {o: {"signed_in": o in signed} for o in owners}},
        "owners": [{"login": o, "token_ok": 1, "token_note": "", "remaining": 900.0, "token_kind": "app"} for o in owners],
        "repos": list(repos), "machines": list(machines),
        "tailscale": {"state": "not_installed", "detail": "No Tailscale CLI found"},
    }


def repo(full, enabled=1, verified=1, private=1):
    return {"full_name": full, "owner": full.split("/")[0], "private": private, "archived": 0,
            "enabled": enabled, "workflow_verified": verified}


def machine(name, enabled=1, slots=4, connection=None, node_id=None):
    check = {"status": connection, "checked_at": 1.0} if connection else None  # Engine.snapshot() shape
    return {"name": name, "enabled": enabled, "slots": slots, "connection": check, "node_id": node_id, "online": 1}


def by_id(items):
    return {i["id"]: i for i in items}


class IntegrationStatus(unittest.TestCase):
    def test_unavailable_tailscale_state_needs_manual_attention(self):
        s = snapshot()
        s["tailscale"] = {"state": "unknown", "detail": ""}
        tailscale = by_id(ss.integrations(s, cfg(), {}))["tailscale"]
        self.assertEqual(tailscale["status"], ss.NEEDS_ACTION)
        self.assertIn("state unavailable", tailscale["summary"])

    def test_fresh_controller_shows_what_to_connect(self):
        got = by_id(ss.integrations(snapshot(), cfg(), {}))
        self.assertEqual(got["github_app"]["status"], ss.NOT_CONNECTED)
        self.assertEqual(got["github_app"]["action"], "create_app")
        self.assertEqual(got["billing"]["status"], ss.NOT_CONNECTED)
        self.assertEqual(got["ssh_workers"]["status"], ss.NOT_CONNECTED)
        self.assertEqual(got["runner_image"]["status"], ss.NEEDS_ACTION)
        self.assertEqual(got["ntfy"]["summary"], "Dashboard only")
        self.assertEqual(got["kubernetes_arc"]["status"], ss.PLANNED)
        self.assertEqual({i["group"] for i in got.values()}, {"github", "compute", "observability", "optional"})

    def test_partial_billing_needs_action_with_counts(self):
        s = snapshot(True, owners=("acme", "jdoe", "river"), signed=("acme", "jdoe"),
                     repos=[repo("acme/api"), repo("acme/site", private=0)])
        got = by_id(ss.integrations(s, cfg(), {}))
        self.assertEqual(got["github_app"]["status"], ss.CONFIGURED)
        self.assertEqual(got["github_app"]["summary"], "3 accounts with App access · 1 private repo")
        self.assertEqual(got["github_app"]["action"], "invite")
        self.assertEqual(ss.integrations(snapshot(True), cfg(), {})[0]["status"], ss.CONFIGURED)
        self.assertEqual((got["billing"]["status"], got["billing"]["summary"]), (ss.NEEDS_ACTION, "2 of 3 covered · 2 exact · 0 estimated"))

    def test_estimate_mode_with_the_ledger_disabled_is_not_covered(self):
        for enabled, covered in ((True, True), (False, False)):
            with self.subTest(ledger_enabled=enabled):
                s = snapshot(True, owners=("acme",))
                s["owners"][0]["usage_mode"] = "estimate"
                s["usage_ledger_enabled"] = enabled
                got = by_id(ss.integrations(s, cfg(), {}))
                account = ss.github_detail(s)["accounts"][0]
                steps = {step["id"]: step["state"] for step in ss.onboarding(s, cfg())["steps"]}
                self.assertEqual(got["billing"]["status"], ss.CONNECTED if covered else ss.NEEDS_ACTION)
                self.assertEqual(account["next_action"], None if covered else "authorize_billing")
                self.assertEqual(steps["authorize_billing"] == ss.DONE, covered)
                if not covered:
                    self.assertIn("usage ledger off", got["billing"]["summary"])

    def test_engine_snapshot_reports_whether_the_ledger_is_enabled(self):
        e, db, _, _ = make_engine(live=False)
        self.addCleanup(db._mem.close)
        self.assertIs(e.snapshot()["usage_ledger_enabled"], True)
        e.cfg["usage"] = {"enabled": False}
        self.assertIs(e.snapshot()["usage_ledger_enabled"], False)

    def test_all_billing_authorized_is_connected(self):
        s = snapshot(True, owners=("acme",), signed=("acme",))
        self.assertEqual(by_id(ss.integrations(s, cfg(), {}))["billing"]["status"], ss.CONNECTED)

    def test_workers_found_but_not_enabled_need_action(self):
        s = snapshot(machines=[machine("box", enabled=0, slots=0, node_id="n1")])
        s["tailscale"] = {"state": "connected", "detail": "Connected to the tailnet"}
        got = by_id(ss.integrations(s, cfg(), {}))
        self.assertEqual(got["ssh_workers"]["status"], ss.NEEDS_ACTION)
        self.assertEqual(got["tailscale"]["status"], ss.CONNECTED)
        self.assertEqual(got["tailscale"]["summary"], "1 of 1 worker peers online")

    def test_connected_tailnet_reports_online_and_offline_peer_counts(self):
        s = snapshot(machines=[machine("online", node_id="n1"), machine("offline", node_id="n2")])
        s["machines"][1]["online"] = 0
        s["tailscale"] = {"state": "connected", "detail": "Connected to the tailnet"}
        tail = by_id(ss.integrations(s, cfg(), {}))["tailscale"]
        self.assertEqual((tail["status"], tail["summary"]), (ss.CONNECTED, "1 of 2 worker peers online"))

    def test_connected_tailnet_is_not_reported_disconnected_when_it_has_no_worker_peers(self):
        s = snapshot()
        s["tailscale"] = {"state": "connected", "detail": "Connected to the tailnet"}
        tail = by_id(ss.integrations(s, cfg(), {}))["tailscale"]
        self.assertEqual((tail["status"], tail["summary"]), (ss.CONNECTED, "Connected · no worker peers discovered"))

    def test_enabled_workers_report_slots(self):
        s = snapshot(machines=[machine("a", slots=4), machine("b", slots=6), machine("c", enabled=0)])
        self.assertEqual(by_id(ss.integrations(s, cfg(), {}))["ssh_workers"]["summary"], "2 workers · 10 slots")

    def test_runner_image_requires_full_live_contract(self):
        self.assertEqual(by_id(ss.integrations(snapshot(), cfg(runner=PINNED), {}))["runner_image"]["status"],
                         ss.CONNECTED)
        tag_only = {**PINNED, "image": "registry.example/runner:latest"}
        self.assertEqual(by_id(ss.integrations(snapshot(), cfg(runner=tag_only), {}))["runner_image"]["status"],
                         ss.NEEDS_ACTION)

    def test_observability_reads_config_and_environment(self):
        env = {"CIPOOL_METRICS_PORT": "9464", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector.test:4318"}
        got = by_id(ss.integrations(snapshot(), cfg(ntfy_url="https://ntfy.example/topic",
                                                    fleethub={"machines": {"a": "r1", "b": "r2"}}), env))
        self.assertEqual((got["prometheus"]["status"], got["prometheus"]["summary"]), (ss.CONNECTED, "127.0.0.1:9464"))
        self.assertEqual(got["otlp"]["status"], ss.CONNECTED)
        self.assertEqual(got["ntfy"]["status"], ss.CONNECTED)
        self.assertEqual((got["fleethub"]["status"], got["fleethub"]["summary"]), (ss.CONNECTED, "2 machines mapped"))

    def test_status_never_contains_secret_values(self):
        env = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://user:hunter2@collector.test"}
        payload = json.dumps(ss.integrations(snapshot(), cfg(ntfy_url="https://ntfy.example/secret-topic"), env))
        self.assertNotIn("hunter2", payload)
        self.assertNotIn("secret-topic", payload)


class UsageAccess(unittest.TestCase):
    def test_expired_unrefreshable_sign_in_needs_action(self):
        s = snapshot(True, owners=("acme",), signed=("acme",))
        s["auth"]["owners"]["acme"].update(expires_in_s=-60, refreshable=False)
        self.assertEqual(ss.github_detail(s)["accounts"][0]["next_action"], "authorize_billing")
        s["auth"]["owners"]["acme"]["refreshable"] = True
        self.assertIsNone(ss.github_detail(s)["accounts"][0]["next_action"])

    def test_repeated_usage_failures_need_action(self):
        s = snapshot(True, owners=("acme",), signed=("acme",))
        s["owners"][0]["fail_count"] = 3
        self.assertFalse(ss.github_detail(s)["accounts"][0]["billing_authorized"])
        self.assertEqual(by_id(ss.integrations(s, cfg(), {}))["billing"]["status"], ss.NEEDS_ACTION)

    def test_token_fallback_reflects_the_real_token_source(self):
        s = snapshot(True, owners=("acme", "jdoe"))
        s["owners"][0]["token_kind"] = "pat"
        s["owners"][1]["token_kind"] = "app"
        got = by_id(ss.integrations(s, cfg(), {}))["token_fallback"]
        self.assertEqual((got["status"], got["summary"]), (ss.CONNECTED, "Used by 1 account"))


class OrganizationAccounts(unittest.TestCase):
    def org_snapshot(self, note=""):
        s = snapshot(True, owners=("example-org",), repos=[repo("example-org/api")])
        s["owners"][0].update(account_type="organization", billing_note=note)
        return s

    def test_organization_is_covered_without_any_sign_in(self):
        s = self.org_snapshot()
        account = ss.github_detail(s)["accounts"][0]
        self.assertEqual((account["account_type"], account["billing_authorized"], account["next_action"]),
                         ("organization", True, None))
        self.assertEqual(by_id(ss.integrations(s, cfg(), {}))["billing"]["status"], ss.CONNECTED)
        self.assertEqual(by_id(ss.onboarding(s, cfg())["steps"])["authorize_billing"]["state"], ss.DONE)

    def test_unaccepted_permission_never_asks_the_organization_to_sign_in(self):
        s = self.org_snapshot("organization billing unreadable (HTTP 403): accept the permission")
        account = ss.github_detail(s)["accounts"][0]
        self.assertFalse(account["billing_authorized"])
        self.assertIsNone(account["next_action"])
        self.assertIn("HTTP 403", account["billing_note"])
        billing = by_id(ss.integrations(s, cfg(), {}))["billing"]
        self.assertEqual((billing["status"], billing["action"]), (ss.NEEDS_ACTION, None))
        self.assertIn("organization must accept the App's permission", billing["summary"])

    def test_a_personal_account_still_gets_the_sign_in_action(self):
        s = self.org_snapshot("organization billing unreadable (HTTP 403)")
        s["owners"].append({"login": "example-user", "token_ok": 1, "remaining": None, "token_kind": "app"})
        s["auth"]["owners"]["example-user"] = {"signed_in": False}
        self.assertEqual(by_id(ss.integrations(s, cfg(), {}))["billing"]["action"], "authorize_billing")


class GitHubDetail(unittest.TestCase):
    def test_install_url_only_for_valid_slug(self):
        self.assertEqual(ss.install_url(snapshot(True)), "https://github.com/apps/cipool-pool/installations/new")
        self.assertIsNone(ss.install_url(snapshot(True, slug="../evil")))
        self.assertIsNone(ss.install_url(snapshot(False)))

    def test_next_action_per_account(self):
        s = snapshot(True, owners=("acme", "jdoe"), signed=("acme",), repos=[repo("acme/api"), repo("jdoe/x")])
        s["owners"].append({"login": "river", "token_ok": 0, "remaining": None})
        accounts = {a["login"]: a for a in ss.github_detail(s)["accounts"]}
        self.assertIsNone(accounts["acme"]["next_action"])
        self.assertEqual(accounts["jdoe"]["next_action"], "authorize_billing")
        self.assertEqual(accounts["river"]["next_action"], "install_app")
        self.assertEqual(accounts["acme"]["private_repos"], 1)

    def test_no_actions_before_the_app_exists(self):
        s = snapshot(False, owners=("acme",))
        s["owners"].append({"login": "river", "token_ok": 0, "remaining": None})
        self.assertEqual({a["next_action"] for a in ss.github_detail(s)["accounts"]}, {None})


class Onboarding(unittest.TestCase):
    def states(self, s, c=None):
        return {step["id"]: step["state"] for step in ss.onboarding(s, c or cfg())["steps"]}

    def test_fresh_start_activates_first_step_and_locks_live(self):
        got = self.states(snapshot())
        self.assertEqual(got["connect_github"], ss.ACTIVE)
        self.assertEqual(got["authorize_billing"], ss.TODO)
        self.assertEqual(got["go_live"], ss.LOCKED)

    def test_connect_github_needs_an_app_token(self):
        s = snapshot(True, owners=("acme",), signed=("acme",))
        s["owners"][0]["token_kind"] = "gh"  # repo access through a fallback login, App not installed
        self.assertEqual(self.states(s)["connect_github"], ss.ACTIVE)

    def test_configured_app_is_not_reported_as_connected_without_verified_app_access(self):
        s = snapshot(True)
        got = by_id(ss.integrations(s, cfg(), {}))["github_app"]
        self.assertEqual(got["status"], ss.CONFIGURED)
        self.assertEqual(got["summary"], "0 accounts with App access · 0 private repos")
        self.assertEqual(self.states(s)["connect_github"], ss.ACTIVE)

    def test_repository_step_separates_discovered_repos_from_routing_admission(self):
        s = snapshot(True, owners=("acme",), signed=("acme",), repos=[repo("acme/api", enabled=0)])
        step = by_id(ss.onboarding(s, cfg())["steps"])["choose_repositories"]
        self.assertEqual(step["state"], ss.ACTIVE)
        self.assertEqual(step["summary"], "1 private repo discovered · 0 enabled")

    def test_repository_step_excludes_revoked_app_access(self):
        inaccessible = repo("acme/old", enabled=1)
        inaccessible["accessible"] = 0
        s = snapshot(True, owners=("acme",), signed=("acme",), repos=[inaccessible], plan_checked_at=1.0)
        step = by_id(ss.onboarding(s, cfg())["steps"])["choose_repositories"]
        self.assertEqual(step["state"], ss.ACTIVE)
        self.assertEqual(step["summary"], "0 private repos discovered · 0 enabled")
        self.assertEqual(self.states(s)["review_routing"], ss.TODO)

    def test_usage_step_needs_every_account(self):
        s = snapshot(True, owners=("acme", "jdoe"), signed=("acme",), repos=[repo("acme/api")])
        self.assertEqual(self.states(s)["authorize_billing"], ss.ACTIVE)
        s = snapshot(True, owners=("acme", "jdoe"), signed=("acme", "jdoe"), repos=[repo("acme/api")])
        self.assertEqual(self.states(s)["authorize_billing"], ss.DONE)

    def test_github_detail_reports_recorded_app_owner(self):
        s = snapshot(True)
        s["auth"].update(owner_login="example-org", owner_type="organization")
        detail = ss.github_detail(s)
        self.assertEqual(detail["app_owner"], "example-org")
        self.assertEqual(detail["app_owner_type"], "organization")

    def test_progress_moves_active_step(self):
        s = snapshot(True, owners=("acme",), signed=("acme",), repos=[repo("acme/api")])
        out = ss.onboarding(s, cfg())
        got = {step["id"]: step["state"] for step in out["steps"]}
        self.assertEqual(out["completed"], 3)
        self.assertEqual(got["add_worker"], ss.ACTIVE)
        self.assertEqual(got["review_routing"], ss.TODO)

    def test_go_live_stays_locked_without_runner_image(self):
        s = snapshot(True, owners=("acme",), signed=("acme",), repos=[repo("acme/api")],
                     machines=[machine("box")], plan_checked_at=1.0)
        self.assertEqual(self.states(s)["go_live"], ss.LOCKED)
        self.assertEqual(self.states(s, cfg(runner=PINNED))["go_live"], ss.ACTIVE)

    def test_a_mode_switch_keeps_the_routing_review_done(self):
        s = snapshot(True, owners=("acme",), signed=("acme",), repos=[repo("acme/api")], machines=[machine("box")])
        self.assertNotEqual(self.states(s, cfg(runner=PINNED))["review_routing"], ss.DONE)
        # Right after a switch there is no plan for the new mode yet, but one has been reviewed.
        self.assertEqual(self.states({**s, "plan_made": True}, cfg(runner=PINNED))["review_routing"], ss.DONE)

    def test_unverified_workflow_blocks_routing_review(self):
        s = snapshot(True, owners=("acme",), signed=("acme",), repos=[repo("acme/api", verified=0)],
                     machines=[machine("box")], plan_checked_at=1.0)
        self.assertEqual(self.states(s, cfg(runner=PINNED))["review_routing"], ss.ACTIVE)
        self.assertEqual(self.states(s, cfg(runner=PINNED))["go_live"], ss.LOCKED)

    def test_live_controller_completes_every_step(self):
        s = snapshot(True, owners=("acme",), signed=("acme",), repos=[repo("acme/api")],
                     machines=[machine("box")], plan_checked_at=1.0, live=True)
        out = ss.onboarding(s, cfg(runner=PINNED))
        self.assertEqual(out["completed"], 6)

    def test_acceptance_only_claims_what_the_controller_can_see(self):
        s = snapshot(True, owners=("acme",), signed=("acme",), machines=[machine("box", connection="ready")])
        acc = by_id(ss.onboarding(s, cfg())["acceptance"])
        self.assertEqual(acc["access_status"]["state"], ss.DONE)
        self.assertEqual(acc["worker_access"]["state"], ss.DONE)
        self.assertEqual(acc["slot_limit"]["state"], "manual")
        self.assertEqual(acc["drain"]["state"], "manual")
        s["machines"][0]["connection"] = {"status": "docker_access", "checked_at": 1.0}
        self.assertEqual(by_id(ss.onboarding(s, cfg())["acceptance"])["worker_access"]["state"], ss.TODO)

    def test_worker_isolation_is_done_only_when_every_enabled_worker_is_rootless(self):
        s = snapshot(True, owners=("acme",), signed=("acme",), machines=[machine("box"), machine("spare")])
        state = lambda: by_id(ss.onboarding(s, cfg())["acceptance"])["worker_isolation"]["state"]
        self.assertEqual(state(), "manual")  # mode unknown
        s["machines"][0]["docker_mode"] = "rootless"
        s["machines"][1]["docker_mode"] = "rootful"
        self.assertEqual(state(), "manual")
        s["machines"][1]["docker_mode"] = "rootless"
        self.assertEqual(state(), ss.DONE)
        s["machines"] = []
        self.assertEqual(state(), "manual")  # no workers proves nothing


class WebFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        os.makedirs(os.path.join(self.root, "integrations"))
        os.makedirs(os.path.join(self.root, "_next", "static"))
        for rel, body in (("index.html", "home"), ("integrations/index.html", "int"), ("404.html", "nf"),
                          ("_next/static/app.js", "js"), ("notes.md", "no")):
            with open(os.path.join(self.root, rel), "w") as f:
                f.write(body)
        self.outside = tempfile.NamedTemporaryFile("w", suffix=".html", delete=False)
        self.outside.write("secret")
        self.outside.close()
        os.symlink(self.outside.name, os.path.join(self.root, "leak.html"))
        self.outside_dir = tempfile.TemporaryDirectory()
        with open(os.path.join(self.outside_dir.name, "index.html"), "w") as f:
            f.write("secret")
        os.symlink(self.outside_dir.name, os.path.join(self.root, "escape"))

    def tearDown(self):
        self.tmp.cleanup()
        self.outside_dir.cleanup()
        os.unlink(self.outside.name)

    def r(self, path):
        got = resolve_web_file(path, self.root)
        return os.path.relpath(got, os.path.realpath(self.root)) if got else None

    def test_resolves_index_routes_and_assets(self):
        self.assertEqual(self.r("/"), "index.html")
        self.assertEqual(self.r("/index.html"), "index.html")
        self.assertEqual(self.r("/integrations"), os.path.join("integrations", "index.html"))
        self.assertEqual(self.r("/integrations/"), os.path.join("integrations", "index.html"))
        self.assertEqual(self.r("/404"), "404.html")
        self.assertEqual(self.r("/_next/static/app.js"), os.path.join("_next", "static", "app.js"))

    def test_rejects_traversal_symlinks_lookalikes_and_unknown_types(self):
        for path in ("/../setup.py", "/./index.html", "/..", "notes.md", "/notes.md", "/leak.html", "/leak",
                     "/escape", "/escape/", "/a\\..\\b", "/missing", "/\0",
                     # never shadow the API, callbacks, health or the legacy redirect
                     "/api/v1/state", "/api", "/github/app/callback", "/healthz",
                     "/next", "/next/", "/next/integrations/"):
            self.assertIsNone(resolve_web_file(path, self.root), path)

    def test_missing_build_returns_none(self):
        self.assertIsNone(resolve_web_file("/", os.path.join(self.root, "absent")))


class TelemetryRoutes(unittest.TestCase):
    def test_v1_and_web_routes_have_fixed_labels(self):
        self.assertEqual(safe_route("/api/v1/integrations?x=1"), "/api/v1/integrations")
        self.assertEqual(safe_route("/api/v1/state"), "/api/v1/state")
        self.assertEqual(safe_route("/api/v1/mode"), "/api/v1/mode")
        self.assertEqual(safe_route("/api/v1/private-account"), "/api/{other}")
        self.assertEqual(safe_route("/_next/static/chunk-abc123.js"), "/_next/{asset}")
        self.assertEqual(safe_route("/"), "/")
        self.assertEqual(safe_route("/classic/"), "{other}")
        self.assertEqual(safe_route("/queue/"), "{other}")


class HttpRoutes(unittest.TestCase):
    """Real HTTP round-trips through the handler with a simulated engine."""

    def setUp(self):
        self.e, self.db, _, _ = make_engine(live=False)
        add_repo(self.db, "alice/api")
        add_machine(self.db, "box", slots=3)
        self.tmp = tempfile.TemporaryDirectory()
        with open(os.path.join(self.tmp.name, "index.html"), "w") as f:
            f.write("<!doctype html><title>cipool</title>")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.e, web_root=self.tmp.name))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.tmp.cleanup()
        self.db._mem.close() if hasattr(self.db, "_mem") else None

    def request(self, method, path, body=None, headers=None):
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port)) as c:
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            return r.status, dict(r.getheaders()), r.read()

    def test_integrations_endpoint(self):
        status, headers, body = self.request("GET", "/api/v1/integrations")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        data = json.loads(body)
        got = by_id(data["integrations"])
        self.assertEqual(got["ssh_workers"]["summary"], "1 worker · 3 slots")
        self.assertEqual(got["runner_image"]["status"], ss.CONNECTED)
        self.assertEqual([a["login"] for a in data["github"]["accounts"]], ["alice", "bob"])
        for account in data["github"]["accounts"]:
            for field in ("pool_minutes", "pool_saved_usd"):
                self.assertIs(type(account[field]), int)
                self.assertEqual(account[field], 0)

    def test_onboarding_endpoint(self):
        status, _, body = self.request("GET", "/api/v1/onboarding")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["total"], 6)
        self.assertFalse(data["live"])
        self.assertEqual(data["steps"][0]["id"], "connect_github")

    def test_v1_state_matches_legacy_state(self):
        s1, _, b1 = self.request("GET", "/api/v1/state")
        s2, _, b2 = self.request("GET", "/api/state")
        self.assertEqual((s1, s2), (200, 200))
        self.assertEqual(json.loads(b1).keys(), json.loads(b2).keys())

    def test_usage_mode_update_keeps_other_owner_settings(self):
        self.db.x("""UPDATE owners SET enabled=0,allowance_minutes=3200,reserve_minutes=450,hysteresis_minutes=125
                     WHERE login='alice'""")
        before = self.db.one("SELECT * FROM owners WHERE login='alice'")
        status, _, _ = self.request("POST", "/api/v1/owner",
                                    json.dumps({"login": "alice", "usage_mode": "estimate"}),
                                    {"Content-Type": "application/json", "X-CiPool": "1"})
        self.assertEqual(status, 200)
        self.assertEqual(self.db.one("SELECT * FROM owners WHERE login='alice'"),
                         {**before, "usage_mode": "estimate"})
        status, _, _ = self.request("POST", "/api/v1/owner", json.dumps({"login": "alice", "usage_mode": "auto"}),
                                    {"Content-Type": "application/json", "X-CiPool": "1"})
        self.assertEqual(status, 200)
        self.assertEqual(self.db.one("SELECT * FROM owners WHERE login='alice'"), {**before, "usage_mode": "auto"})

    def test_v1_reads_reject_foreign_origin(self):
        status, _, _ = self.request("GET", "/api/v1/integrations", headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_v1_writes_keep_header_and_origin_checks(self):
        body = json.dumps({"live": False})
        self.assertEqual(self.request("POST", "/api/v1/mode", body)[0], 403)
        self.assertEqual(self.request("POST", "/api/v1/mode", body, {"X-CiPool": "1"})[0], 200)
        self.assertEqual(self.request("POST", "/api/v1/mode", body,
                                      {"X-CiPool": "1", "Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.request("POST", "/api/v2/mode", body, {"X-CiPool": "1"})[0], 404)

    def test_web_build_is_served_with_csp(self):
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"cipool", body)
        self.assertTrue(headers["Content-Type"].startswith("text/html"))
        self.assertEqual(headers["Content-Security-Policy"], WEB_CSP)
        self.assertIn("frame-ancestors 'none'", WEB_CSP)
        self.assertEqual(self.request("GET", "/../cipool/server.py")[0], 404)
        self.assertEqual(self.request("GET", "/missing")[0], 404)

    def test_classic_dashboard_is_gone(self):
        for path in ("/classic", "/classic/"):
            self.assertEqual(self.request("GET", path)[0], 404, path)

    def test_legacy_next_paths_redirect_to_the_root_without_leaving_the_site(self):
        for path, location in (("/next", "/"), ("/next/", "/"), ("/next/integrations/", "/integrations/"),
                               ("/next/queue/?x=1", "/queue/?x=1"), ("/next//evil.example/", "/evil.example/")):
            with self.subTest(path=path):
                status, headers, _ = self.request("GET", path)
                self.assertEqual((status, headers["Location"]), (308, location))
        for path in ("/next/\\attacker.example/", "/next/a\\b"):
            with self.subTest(path=path):
                status, headers, _ = self.request("GET", path)
                self.assertNotIn("Location", headers)

    def test_root_explains_a_missing_build(self):
        os.unlink(os.path.join(self.tmp.name, "index.html"))
        for path in ("/", "/index.html"):
            status, headers, body = self.request("GET", path)
            self.assertEqual((status, headers["Content-Type"]), (503, "text/plain; charset=utf-8"), path)
            self.assertNotIn("Location", headers)
            self.assertIn(b"cd web && npm ci && npm run build", body)
            self.assertIn(b"published controller image", body)

    def test_head_is_answered_only_for_the_static_dashboard(self):
        status, headers, body = self.request("HEAD", "/")
        self.assertEqual((status, body), (200, b""))
        self.assertEqual(headers["Content-Security-Policy"], WEB_CSP)
        for path in ("/api/v1/state", "/github/app/callback", "/missing", "/next/"):
            self.assertEqual(self.request("HEAD", path)[0], 405, path)



if __name__ == "__main__":
    unittest.main()


class ProxyOrigin(unittest.TestCase):
    """CIPOOL_DASHBOARD_URL: accept exactly the configured HTTPS origin, nothing else."""

    def setUp(self):
        from unittest.mock import patch
        self.e, self.db, _, _ = make_engine(live=False)
        with patch.dict(os.environ, {"CIPOOL_DASHBOARD_URL": "https://ci.example.test"}):
            handler = make_handler(self.e, web_root=tempfile.mkdtemp())
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def status(self, method, headers, body=None):
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port)) as c:
            c.request(method, "/api/v1/mode" if method == "POST" else "/api/v1/state", body=body, headers=headers)
            r = c.getresponse()
            r.read()
            return r.status

    def test_configured_origin_is_accepted(self):
        self.assertEqual(self.status("GET", {"Host": "ci.example.test"}), 200)
        self.assertEqual(self.status("GET", {"Host": "ci.example.test", "Origin": "https://ci.example.test"}), 200)
        body = json.dumps({"live": False})
        self.assertEqual(self.status("POST", {"Host": "ci.example.test", "Origin": "https://ci.example.test",
                                              "X-CiPool": "1"}, body), 200)

    def test_other_hosts_and_origins_are_rejected(self):
        self.assertEqual(self.status("GET", {"Host": "evil.example"}), 403)
        self.assertEqual(self.status("GET", {"Host": "ci.example.test", "Origin": "http://ci.example.test"}), 403)
        self.assertEqual(self.status("GET", {"Host": "ci.example.test", "Origin": "https://evil.example"}), 403)
        body = json.dumps({"live": False})
        self.assertEqual(self.status("POST", {"Host": "ci.example.test", "Origin": "https://ci.example.test"}, body), 403)


class OnboardingLocks(unittest.TestCase):
    def test_slow_device_start_does_not_block_dashboard_polling(self):
        from cipool.appauth import DashboardOnboarding
        release, started = threading.Event(), threading.Event()

        class SlowApp:
            def configured(self):
                return True

            def device_start(self):
                started.set()
                release.wait(5)
                return {"verification_uri": "https://github.com/login/device", "user_code": "ABCD-1234",
                        "device_code": "d", "interval": 5, "expires_in": 900}

            def device_poll(self, device, owner):
                raise RuntimeError("not approved in this test")

        flow = DashboardOnboarding(SlowApp())
        worker = threading.Thread(target=flow.start_billing, args=("acme",), daemon=True)
        worker.start()
        self.assertTrue(started.wait(2))
        polled = []
        reader = threading.Thread(target=lambda: polled.append(flow.billing_status()), daemon=True)
        reader.start()
        reader.join(1)
        self.assertEqual(polled, [{"owner": "acme", "pending": True}])  # answered while GitHub is slow
        with self.assertRaises(ValueError):
            flow.start_billing("jdoe")  # the slot is reserved
        release.set()
        worker.join(2)

    def test_failed_device_start_frees_the_slot(self):
        from cipool.appauth import DashboardOnboarding

        class BrokenApp:
            def configured(self):
                return True

            def device_start(self):
                raise RuntimeError("device flow disabled")

        flow = DashboardOnboarding(BrokenApp())
        with self.assertRaises(RuntimeError):
            flow.start_billing("acme")
        self.assertEqual(flow.billing_status(), {})


class InstallationDiscovery(unittest.TestCase):
    def test_new_installations_are_known_before_sign_in(self):
        from cipool.appauth import AppAuth
        app = object.__new__(AppAuth)
        app.dir = tempfile.mkdtemp()
        app.configured = lambda: True
        app.installations = lambda: [{"account": "newbie", "suspended": False},
                                     {"account": "paused", "suspended": True}]
        self.assertEqual(app.known_owners(), ["newbie"])

        def broken():
            raise OSError("network down")
        app.installations = broken
        self.assertEqual(app.known_owners(), [])


class AppSaveRecovery(unittest.TestCase):
    def test_save_failure_explains_recovery(self):
        from unittest.mock import patch
        from cipool import appauth

        class App:
            http = None
            def configured(self):
                return False
            def save_app(self, result):
                raise PermissionError("read-only folder")

        flow = appauth.DashboardOnboarding(App())
        flow.pending_app = ("state-1", "acme", float("inf"))
        conv = {"owner": {"login": "acme"}, "slug": "cipool-acme", "pem": "x", "id": 1}
        with patch.object(appauth, "convert_manifest_code", return_value=conv):
            with self.assertRaises(ValueError) as ctx:
                flow.finish_app("state-1", "code")
        message = str(ctx.exception)
        self.assertIn("cipool-acme", message)
        self.assertIn("delete that App", message)
