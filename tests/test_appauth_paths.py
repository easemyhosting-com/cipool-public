"""GitHub App auth edge paths. SIMULATED: fake HTTP transport, fake openssl runner, injected clock."""
import json, os, socket, sys, tempfile, threading, time, unittest, urllib.error, urllib.parse, urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import appauth
from cipool.appauth import AppAuth, DashboardOnboarding, _write_private, make_jwt, run_manifest_flow
from cipool.github import GHError

CONV = {"id": 42, "slug": "cipool-synthetic", "client_id": "Iv1.synthetic", "client_secret": "client-secret-synthetic",
        "pem": "-----BEGIN FAKE KEY-----\n", "html_url": "https://github.com/apps/cipool-synthetic",
        "owner": {"login": "app-owner", "type": "Organization"}}


class HTTP:
    """Ordered fake: each response is (status, body). Records method/url/headers/body."""

    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, method, url, headers, body):
        self.calls.append(SimpleNamespace(method=method, url=url, headers=headers, body=body))
        r = self.responses.pop(0)
        if isinstance(r, BaseException):
            raise r
        status, payload = r
        return status, {}, (b"" if payload is None else json.dumps(payload).encode())


def signer(calls=None):
    def run(cmd, **kw):
        if calls is not None:
            calls.append((cmd, kw))
        return SimpleNamespace(returncode=0, stdout=b"signature")
    return run


class Clock:
    def __init__(self, t=1_000_000.0): self.t = t
    def __call__(self): return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.clock = Clock()

    def app(self, *responses, configured=True):
        self.http = HTTP(*responses)
        a = AppAuth(http=self.http, run=signer(), now=self.clock, directory=self.dir)
        if configured:
            a.save_app(CONV)
        return a

    def user_file(self, owner, rec, name=None):
        d = Path(self.dir, "users"); d.mkdir(exist_ok=True)
        p = d / (name or f"{owner}.json"); p.write_text(json.dumps(rec)); p.chmod(0o600); return p


class Basics(Base):
    def test_app_dir_default_and_env(self):
        with patch.dict(os.environ, {}, clear=True), patch("os.path.expanduser", return_value="/srv/fakehome"):
            self.assertEqual(appauth.app_dir(), "/srv/fakehome/.config/cipool/app")
        with patch.dict(os.environ, {"CIPOOL_APP_DIR": "/tmp/appdir"}):
            self.assertEqual(appauth.app_dir(), "/tmp/appdir")
            self.assertEqual(AppAuth().dir, "/tmp/appdir")

    def test_write_private_removes_temp_file_when_replace_fails(self):
        target = os.path.join(self.dir, "sub", "f.json")
        with patch("os.replace", side_effect=OSError("ro")):
            with self.assertRaises(OSError):
                _write_private(target, "secret")
        self.assertEqual(os.listdir(os.path.join(self.dir, "sub")), [])
        _write_private(target, "ok")
        self.assertEqual(Path(target).read_text(), "ok")
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)

    def test_make_jwt_fails_when_openssl_fails(self):
        for r in (SimpleNamespace(returncode=1, stdout=b"x"), SimpleNamespace(returncode=0, stdout=b"")):
            with self.assertRaises(RuntimeError) as c:
                make_jwt(1, "/nonexistent.pem", now=10, run=lambda *a, **k: r)
            self.assertIn("openssl could not sign", str(c.exception))

    def test_make_jwt_passes_key_and_message(self):
        calls = []
        tok = make_jwt(7, "/k.pem", now=100, run=signer(calls))
        cmd, kw = calls[0]
        self.assertEqual(cmd, ["openssl", "dgst", "-sha256", "-sign", "/k.pem"])
        self.assertEqual(kw["input"], tok.rsplit(".", 1)[0].encode())
        self.assertTrue(tok.endswith(".c2lnbmF0dXJl"))

    def test_not_configured_without_pem_and_status(self):
        a = self.app(configured=False)
        self.assertFalse(a.configured())
        self.assertEqual(a.status(["demo-owner"]), {"configured": False, "slug": "",
                                                     "owner_login": None, "owner_type": None,
                                                     "owners": {"demo-owner": {"signed_in": False}}})
        a = self.app()
        self.assertEqual(a.status([])["slug"], "cipool-synthetic")
        self.assertEqual(a.status([])["owner_login"], "app-owner")
        self.assertEqual(a.status([])["owner_type"], "organization")
        os.unlink(os.path.join(self.dir, "app.pem"))
        self.assertFalse(a.configured())

    def test_legacy_app_config_backfills_owner_from_github(self):
        a = self.app()
        path = Path(self.dir, "app.json")
        config = json.loads(path.read_text())
        config.pop("owner_login")
        config.pop("owner_type")
        path.write_text(json.dumps(config))
        self.http = HTTP(
            (200, [{"id": 1, "account": {"login": "demo-owner", "type": "User"}}]),
            (200, {"owner": {"login": "app-owner", "type": "Organization"}}),
        )
        legacy = AppAuth(http=self.http, run=signer(), now=self.clock, directory=self.dir)

        self.assertEqual(legacy.installations()[0]["account"], "demo-owner")
        self.assertEqual(legacy.status([])["owner_login"], "app-owner")
        self.assertEqual(legacy.status([])["owner_type"], "organization")
        self.assertEqual([call.url.rsplit("/", 1)[-1] for call in self.http.calls], ["installations", "app"])

    def test_owner_lookup_failure_does_not_break_installation_discovery_or_retry_each_cycle(self):
        a = self.app()
        path = Path(self.dir, "app.json")
        config = json.loads(path.read_text())
        config.pop("owner_login")
        config.pop("owner_type")
        path.write_text(json.dumps(config))
        self.http = HTTP(
            (200, []), (503, {"message": "unavailable"}),
            (200, [{"id": 1, "account": {"login": "demo-owner", "type": "User"}}]),
        )
        legacy = AppAuth(http=self.http, run=signer(), now=self.clock, directory=self.dir)

        self.assertEqual(legacy.installations(), [])
        self.assertEqual(legacy.installations()[0]["account"], "demo-owner")
        self.assertEqual(sum(call.url.endswith("/app") for call in self.http.calls), 1)

    def test_app_files_readable_by_others_are_refused(self):
        for name in ("app.json", "app.pem"):
            with self.subTest(name=name):
                a = self.app()
                os.chmod(os.path.join(self.dir, name), 0o644)
                fresh = AppAuth(http=a.http, run=a.run, now=a.now, directory=self.dir)
                self.assertFalse(fresh.configured())
                status = fresh.status([])
                self.assertFalse(status["configured"])
                self.assertIn(f"{name} refused", status["refused"])
                self.assertNotIn(self.dir, status["refused"])
                with self.assertRaises(RuntimeError):
                    fresh.jwt()
                self.assertIsNone(fresh.installation_token("demo-owner"))
                os.chmod(os.path.join(self.dir, name), 0o600)
                self.assertTrue(AppAuth(http=a.http, run=a.run, now=a.now, directory=self.dir).configured())
                if name == "app.pem":  # the same instance recovers once the key is fixed
                    self.assertTrue(fresh.configured())
                    self.assertNotIn("refused", fresh.status([]))

    def test_app_config_loosened_after_loading_is_refused(self):
        a = self.app()
        self.assertTrue(a.configured())
        os.chmod(os.path.join(self.dir, "app.json"), 0o644)
        self.assertFalse(a.configured())
        self.assertIn("app.json refused", a.status([])["refused"])
        os.chmod(os.path.join(self.dir, "app.json"), 0o600)
        self.assertTrue(a.configured())

    def test_user_token_file_readable_by_others_is_refused(self):
        a = self.app()
        path = self.user_file("demo-owner", {"access_token": "user-synthetic", "expires_at": 0})
        self.assertEqual(a.user_token("demo-owner"), "user-synthetic")
        path.chmod(0o640)
        self.assertIsNone(a.user_token("demo-owner"))
        status = a.user_status("demo-owner")
        self.assertFalse(status["signed_in"])
        self.assertIn("group-readable", status["refused"])

    def test_installation_lookup_rejects_invalid_owner_before_any_request(self):
        a = self.app()
        for owner in ("../app/hook/config", "a/b", "-bad", "", None):
            with self.subTest(owner=owner):
                self.assertIsNone(a.installation_id(owner))
        self.assertEqual(a.http.calls, [])

    def test_make_tokens_wires_app(self):
        with patch.dict(os.environ, {"CIPOOL_APP_DIR": self.dir}):
            tp = appauth.make_tokens()
        self.assertIsInstance(tp.app, AppAuth)
        self.assertEqual(tp.app.dir, self.dir)


class KnownOwners(Base):
    def test_saved_sign_ins_only_when_not_configured(self):
        self.user_file("Demo-Owner", {}, name="Demo-Owner.json")
        Path(self.dir, "users", "note.txt").write_text("")
        a = self.app(configured=False)
        self.assertEqual(a.known_owners(), ["demo-owner"])
        self.assertEqual(self.http.calls, [])

    def test_installations_merge_and_skip_suspended(self):
        a = self.app((200, [{"id": 1, "account": {"login": "Inst-Owner"}, "repository_selection": "selected"},
                            {"id": 2, "account": {"login": "gone-owner"}, "suspended_at": "2026-01-01T00:00:00Z"}]))
        self.assertEqual(a.known_owners(), ["inst-owner"])
        self.assertEqual(self.http.calls[0].url, "https://api.github.com/app/installations")
        self.assertTrue(self.http.calls[0].headers["Authorization"].startswith("Bearer "))

    def test_installation_listing_failure_is_tolerated(self):
        self.user_file("demo-owner", {})
        for resp in ((500, {}), (200, [{"id": 1}]), (200, [{"id": 1, "account": None}])):
            self.assertEqual(self.app(resp).known_owners(), ["demo-owner"])

    def test_installations_raises_on_error_status(self):
        with self.assertRaises(GHError) as c:
            self.app((403, {"message": "x"})).installations()
        self.assertEqual((c.exception.status, str(c.exception)), (403, "HTTP 403 cannot list installations"))


class InstallationTokens(Base):
    def test_mint_cache_and_refresh_near_expiry(self):
        a = self.app((200, {"id": 9}),
                     (201, {"token": "inst-1", "expires_at": "1970-01-12T14:00:00Z"}),  # 1_000_800
                     (201, {"token": "inst-2", "expires_at": "1970-01-12T15:00:00Z"}))
        self.assertEqual(a.installation_token("demo-owner"), "inst-1")
        self.assertEqual([c.url for c in self.http.calls],
                         ["https://api.github.com/users/demo-owner/installation",
                          "https://api.github.com/app/installations/9/access_tokens"])
        self.assertEqual(self.http.calls[1].method, "POST")
        self.assertEqual(a.installation_token("demo-owner"), "inst-1")
        self.assertEqual(len(self.http.calls), 2)
        self.clock.t = 1_000_800 - 300  # inside the 5-minute refresh margin
        self.assertEqual(a.installation_token("demo-owner"), "inst-2")
        self.assertEqual(len(self.http.calls), 3)  # installation id was cached

    def test_no_installation(self):
        a = self.app((404, {}), (404, {}))
        self.assertIsNone(a.installation_id("demo-owner"))
        self.assertEqual([c.url for c in self.http.calls],
                         ["https://api.github.com/users/demo-owner/installation",
                          "https://api.github.com/orgs/demo-owner/installation"])
        self.assertNotIn("demo-owner", a._inst_id)
        self.http.responses.extend([(404, {}), (404, {})])
        self.assertIsNone(a.installation_token("demo-owner"))

    def test_transport_or_signing_exception_returns_none(self):
        a = self.app(OSError("down"))
        self.assertIsNone(a.installation_token("demo-owner"))
        a = self.app()
        a.run = lambda *x, **k: SimpleNamespace(returncode=1, stdout=b"")
        self.assertIsNone(a.installation_token("demo-owner"))

    def test_auth_failure_invalidates_cached_installation(self):
        for status, cleared in ((401, True), (403, True), (404, True), (500, False)):
            a = self.app((status, {}))
            a._inst_id["demo-owner"] = 9
            a._inst_tok["demo-owner"] = ("old", 0)
            self.assertIsNone(a.installation_token("demo-owner"))
            self.assertEqual("demo-owner" not in a._inst_id, cleared, status)

    def test_invalidate_installation(self):
        a = self.app()
        a._inst_id["o"], a._inst_tok["o"] = 1, ("t", 9e9)
        a.invalidate_installation("o"); a.invalidate_installation("missing")
        self.assertEqual((a._inst_id, a._inst_tok), ({}, {}))


class DeviceFlow(Base):
    def test_device_start_error_message(self):
        with self.assertRaises(RuntimeError) as c:
            self.app((400, {"error": "unsupported", "error_description": "Device flow disabled"})).device_start()
        self.assertIn("(Device flow disabled)", str(c.exception))
        with self.assertRaises(RuntimeError) as c:
            self.app((503, None)).device_start()
        self.assertIn("(503)", str(c.exception))
        call = self.http.calls[0]
        self.assertEqual(call.url, "https://github.com/login/device/code")
        self.assertEqual(urllib.parse.parse_qs(call.body.decode()), {"client_id": ["Iv1.synthetic"]})
        self.assertEqual(call.headers["Content-Type"], "application/x-www-form-urlencoded")

    def test_poll_handles_pending_slow_down_empty_then_success(self):
        a = self.app((200, {"error": "authorization_pending"}), (200, {"error": "slow_down", "interval": 11}),
                     (200, {}), (200, {"error": "slow_down"}),
                     (200, {"access_token": "u1", "refresh_token": "r1", "expires_in": 100,
                            "refresh_token_expires_in": 1000}),
                     (200, {"login": "Demo-Owner"}))
        sleeps = []
        self.assertEqual(a.device_poll({"device_code": "dc", "interval": 2}, "demo-owner", sleep=sleeps.append), "Demo-Owner")
        self.assertEqual(sleeps, [2, 11, 11, 16])
        self.assertEqual(urllib.parse.parse_qs(self.http.calls[0].body.decode())["device_code"], ["dc"])
        self.assertEqual(self.http.calls[-1].headers["Authorization"], "Bearer u1")
        rec = json.loads(Path(self.dir, "users", "demo-owner.json").read_text())
        self.assertEqual(rec, {"access_token": "u1", "refresh_token": "r1", "expires_at": 1_000_100.0,
                               "refresh_expires_at": 1_001_000.0})

    def test_poll_terminal_error_and_timeout(self):
        with self.assertRaises(RuntimeError) as c:
            self.app((200, {"error": "access_denied"})).device_poll({"device_code": "d"}, "o", sleep=lambda s: None)
        self.assertEqual(str(c.exception), "sign-in failed: access_denied")
        a = self.app((200, {"error": "authorization_pending"}))
        def tick(s): self.clock.t += 1000
        with self.assertRaises(RuntimeError) as c:
            a.device_poll({"device_code": "d", "expires_in": 5}, "o", sleep=tick)
        self.assertEqual(str(c.exception), "sign-in timed out")

    def test_store_user_rejects_wrong_account_and_non_expiring_token(self):
        a = self.app((200, {"login": "other-user"}), (401, {}), (200, {"login": "demo-owner"}))
        with self.assertRaises(RuntimeError) as c:
            a._store_user("demo-owner", {"access_token": "x"})
        self.assertIn("approved as 'other-user'", str(c.exception))
        with self.assertRaises(RuntimeError) as c:
            a._store_user("demo-owner", {"access_token": "x"})
        self.assertIn("approved as 'unknown'", str(c.exception))
        self.assertFalse(Path(self.dir, "users").exists())
        a._store_user("demo-owner", {"access_token": "x"})
        self.assertEqual(json.loads(Path(self.dir, "users", "demo-owner.json").read_text()),
                         {"access_token": "x", "refresh_token": "", "expires_at": 0, "refresh_expires_at": 0})


class UserTokens(Base):
    def test_invalid_login_rejected(self):
        a = self.app()
        with self.assertRaises(ValueError):
            a._user_path("../escape")
        self.assertIsNone(a.user_token("../escape"))
        self.assertEqual(a.user_status("../escape"), {"signed_in": False})

    def test_missing_and_corrupt_records(self):
        a = self.app()
        self.assertIsNone(a.user_token("demo-owner"))
        self.user_file("demo-owner", {})
        Path(self.dir, "users", "demo-owner.json").write_text("{not json")
        Path(self.dir, "users", "demo-owner.json").chmod(0o600)
        self.assertIsNone(a.user_token("demo-owner"))
        self.assertEqual(a.user_status("demo-owner"), {"signed_in": False})
        self.user_file("demo-owner", {"expires_at": 0})  # missing access_token -> KeyError
        self.assertIsNone(a.user_token("demo-owner"))

    def test_case_variant_file_is_found(self):
        self.user_file("x", {"access_token": "cased", "expires_at": 0}, name="Demo-Owner.json")
        a = self.app()
        real = Path.is_file
        # Emulate a case-sensitive filesystem so the casefold lookup path runs on macOS too.
        with patch.object(Path, "is_file", lambda p: real(p) and p.name in os.listdir(p.parent)), \
             patch("os.path.isfile", lambda p: os.path.basename(p) in os.listdir(os.path.dirname(p))):
            self.assertTrue(a._existing_user_path("demo-owner").endswith("Demo-Owner.json"))
            self.assertEqual(a.user_token("demo-owner"), "cased")

    def test_user_status_values(self):
        a = self.app()
        self.user_file("demo-owner", {"access_token": "a", "expires_at": 1_000_500, "refresh_token": "r",
                                      "refresh_expires_at": 999_999})
        self.assertEqual(a.user_status("demo-owner"), {"signed_in": True, "expires_in_s": 500, "refreshable": False})
        self.user_file("demo-owner", {"access_token": "a", "expires_at": 0, "refresh_token": "r"})
        self.assertEqual(a.user_status("demo-owner"), {"signed_in": True, "expires_in_s": None, "refreshable": True})

    def test_refresh_persists_new_record(self):
        a = self.app((200, {"access_token": "new", "expires_in": 600, "refresh_token_expires_in": 9000}))
        self.user_file("demo-owner", {"access_token": "old", "refresh_token": "r0", "expires_at": 1_000_100})
        self.assertEqual(a.user_token("demo-owner"), "new")
        form = urllib.parse.parse_qs(self.http.calls[0].body.decode())
        self.assertEqual(form, {"client_id": ["Iv1.synthetic"], "client_secret": ["client-secret-synthetic"],
                                "grant_type": ["refresh_token"], "refresh_token": ["r0"]})
        rec = json.loads(Path(self.dir, "users", "demo-owner.json").read_text())
        self.assertEqual(rec, {"access_token": "new", "refresh_token": "r0", "expires_at": 1_000_600.0,
                               "refresh_expires_at": 1_009_000.0})

    def test_failed_refresh_keeps_still_valid_token_else_none(self):
        self.user_file("demo-owner", {"access_token": "old", "refresh_token": "r0", "expires_at": 1_000_100})
        a = self.app((500, {}))
        self.assertEqual(a.user_token("demo-owner"), "old")
        self.user_file("demo-owner", {"access_token": "old", "refresh_token": "r0", "expires_at": 999_000})
        a = self.app((200, {"error": "bad_refresh_token"}))
        self.assertIsNone(a.user_token("demo-owner"))
        self.assertEqual(json.loads(Path(self.dir, "users", "demo-owner.json").read_text())["access_token"], "old")

    def test_refresh_transport_failure_returns_none(self):
        self.user_file("demo-owner", {"access_token": "old", "refresh_token": "r0", "expires_at": 1_000_100})
        self.assertIsNone(self.app(GHError(0, "down")).user_token("demo-owner"))


class Onboarding(Base):
    def test_start_app_validation(self):
        ob = DashboardOnboarding(self.app(configured=False))
        for owner in (None, "bad owner", "-x"):
            with self.assertRaises(ValueError) as c:
                ob.start_app(owner, "n", "http://127.0.0.1/cb")
            self.assertIn("GitHub account", str(c.exception))
        for name in ("", "   ", "x" * 35, 5):
            with self.assertRaises(ValueError) as c:
                ob.start_app("app-owner", name, "http://127.0.0.1/cb")
            self.assertIn("1–34", str(c.exception))
        self.assertIsNone(ob.pending_app)

    def test_start_app_refused_when_configured_and_org_url(self):
        out = DashboardOnboarding(self.app(configured=False)).start_app("demo-org", " name ", "r", organization=True)
        self.assertTrue(out["url"].startswith("https://github.com/organizations/demo-org/settings/apps/new?state="))
        self.assertEqual(out["manifest"]["name"], "name")
        self.assertFalse(out["manifest"]["public"])
        shared = DashboardOnboarding(self.app(configured=False)).start_app(
            "demo-org", "name", "r", visibility="public")
        self.assertTrue(shared["manifest"]["public"])
        with self.assertRaisesRegex(ValueError, "Choose private"):
            DashboardOnboarding(self.app(configured=False)).start_app("demo-org", "name", "r", visibility="wrong")
        with self.assertRaises(ValueError) as c:
            DashboardOnboarding(self.app()).start_app("app-owner", "n", "r")
        self.assertEqual(str(c.exception), "A GitHub App is already configured.")

    def test_finish_app_refused_if_configured_meanwhile(self):
        ob = DashboardOnboarding(self.app(configured=False))
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(ob.start_app("app-owner", "n", "r")["url"]).query)["state"][0]
        ob.app.save_app(CONV)
        with self.assertRaises(ValueError) as c:
            ob.finish_app(state, "code")
        self.assertEqual(str(c.exception), "A GitHub App is already configured.")
        self.assertEqual(self.http.calls, [])
        self.assertIsNone(ob.pending_app)

    def test_start_billing_validation(self):
        with self.assertRaises(ValueError) as c:
            DashboardOnboarding(self.app(configured=False)).start_billing("demo-owner")
        self.assertEqual(str(c.exception), "Create the GitHub App first.")
        with self.assertRaises(ValueError) as c:
            DashboardOnboarding(self.app()).start_billing("not valid")
        self.assertIn("GitHub login", str(c.exception))
        self.assertEqual(self.http.calls, [])

    def test_billing_status_exposes_only_display_data_while_pending_and_clears_after_completion(self):
        app = self.app()
        gate = threading.Event()
        finished = threading.Event()
        app.device_start = lambda: {"device_code": "SECRET-DEVICE", "user_code": "ABCD-1234",
                                    "verification_uri": "https://github.com/login/device", "expires_in": 900}
        def poll(_device, _owner):
            gate.wait()  # stays blocked until the test releases it, however slowly the test thread runs
            finished.set()
        app.device_poll = poll
        self.addCleanup(gate.set)
        ob = DashboardOnboarding(app)

        self.assertEqual(ob.start_billing("demo-owner"),
                         {"url": "https://github.com/login/device", "code": "ABCD-1234"})
        pending = ob.billing_status()
        self.assertEqual(pending, {"owner": "demo-owner", "pending": True, "user_code": "ABCD-1234",
                                   "verification_url": "https://github.com/login/device"})
        self.assertNotIn("device_code", json.dumps(pending))
        with self.assertRaisesRegex(ValueError, "Finish the current"):
            ob.start_billing("other-owner")

        gate.set()
        self.assertTrue(finished.wait(2))
        deadline = time.monotonic() + 2
        while (status := ob.billing_status()).get("pending") and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertFalse(status["pending"])
        self.assertNotIn("user_code", status)
        self.assertNotIn("verification_url", status)

    def test_billing_failure_clears_display_data(self):
        app = self.app()
        app.device_start = lambda: {"device_code": "SECRET-DEVICE", "user_code": "ABCD-1234",
                                    "verification_uri": "https://github.com/login/device", "expires_in": 900}
        app.device_poll = lambda *_args: (_ for _ in ()).throw(RuntimeError("access_denied"))
        ob = DashboardOnboarding(app)
        ob.start_billing("demo-owner")
        for _ in range(100):
            status = ob.billing_status()
            if not status.get("pending"):
                break
            time.sleep(0.001)
        self.assertFalse(status["pending"])
        self.assertIn("failed or expired", status["message"])
        self.assertNotIn("user_code", status)
        self.assertNotIn("verification_url", status)

    def test_billing_status_expires_and_clears_display_data(self):
        app = self.app()
        app.device_start = lambda: {"device_code": "SECRET-DEVICE", "user_code": "ABCD-1234",
                                    "verification_uri": "https://github.com/login/device", "expires_in": 1}
        gate = threading.Event()
        app.device_poll = lambda *_args: gate.wait()
        self.addCleanup(gate.set)
        ob = DashboardOnboarding(app)
        ob.start_billing("demo-owner")
        with ob.lock:
            ob._billing_expires_at = time.monotonic() - 1
        status = ob.billing_status()
        self.assertFalse(status["pending"])
        self.assertIn("expired", status["message"])
        self.assertNotIn("user_code", status)
        self.assertNotIn("verification_url", status)
        with self.assertRaisesRegex(ValueError, "Finish the current"):
            ob.start_billing("other-owner")
        gate.set()

    def test_start_billing_rejects_unexpected_verification_url_and_resets(self):
        for uri in ("http://github.com/login/device", "https://evil.example.invalid/device"):
            ob = DashboardOnboarding(self.app((200, {"device_code": "d", "user_code": "U", "verification_uri": uri})))
            with self.assertRaises(ValueError) as c:
                ob.start_billing("demo-owner")
            self.assertEqual(str(c.exception), "GitHub returned an unexpected sign-in URL.")
            self.assertEqual(ob.billing_status(), {})


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]


class OrganizationInstallations(Base):
    INSTALLS = [{"id": 1, "account": {"login": "Example-Org", "type": "Organization"}},
                {"id": 2, "account": {"login": "example-user", "type": "User"}},
                {"id": 3, "account": {"login": "no-type"}}]

    def test_installations_report_the_account_type(self):
        a = self.app((200, self.INSTALLS))
        self.assertEqual([(i["account"], i["type"]) for i in a.installations()],
                         [("Example-Org", "organization"), ("example-user", "user"), ("no-type", "user")])
        self.assertEqual((a.account_type("example-org"), a.account_type("example-user"), a.account_type("unknown")),
                         ("organization", "user", None))

    def test_organization_installation_is_looked_up_under_orgs(self):
        a = self.app((200, self.INSTALLS), (200, {"id": 1}))
        a.installations()
        self.assertEqual(a.installation_id("example-org"), 1)
        self.assertEqual(self.http.calls[-1].url, "https://api.github.com/orgs/example-org/installation")

    def test_unlisted_organization_falls_back_to_orgs(self):
        a = self.app((404, {}), (200, {"id": 5}))
        self.assertEqual(a.installation_id("example-org"), 5)
        self.assertEqual([c.url for c in self.http.calls],
                         ["https://api.github.com/users/example-org/installation",
                          "https://api.github.com/orgs/example-org/installation"])

    def test_listed_user_does_not_try_orgs(self):
        a = self.app((200, self.INSTALLS), (404, {}))
        a.installations()
        self.assertIsNone(a.installation_id("example-user"))
        self.assertEqual(len(self.http.calls), 2)

    def test_organization_is_never_asked_to_sign_in(self):
        a = self.app((200, self.INSTALLS))
        a.installations()
        with self.assertRaisesRegex(ValueError, "Organizations do not sign in"):
            DashboardOnboarding(a).start_billing("example-org")
        self.assertEqual(len(self.http.calls), 1, "no device flow was started")

    def test_manifest_requests_organization_administration_read_only(self):
        permissions = appauth.app_manifest("cipool", "http://127.0.0.1:8788/callback")["default_permissions"]
        self.assertEqual(permissions["organization_administration"], "read")
        path = os.path.join(os.path.dirname(__file__), "..", "deploy", "github-app-manifest.json")
        with open(path, encoding="utf-8") as file:
            self.assertEqual(json.load(file)["default_permissions"], permissions)

    def test_manifest_visibility_is_private_by_default_and_public_when_selected(self):
        self.assertFalse(appauth.app_manifest("cipool", "callback")["public"])
        self.assertTrue(appauth.app_manifest("cipool", "callback", public=True)["public"])


class ManifestFlow(Base):
    def test_invalid_visibility_is_rejected_before_starting_the_callback_server(self):
        with self.assertRaisesRegex(ValueError, "Choose private.*or public"):
            run_manifest_flow("cipool", open_browser=False, http=HTTP(), directory=self.dir,
                              visibility="unsupported")

    def run_flow(self, http, requests, **kw):
        port = free_port()
        out = {}
        def target():
            try:
                out["slug"] = run_manifest_flow("cipool", None, port, kw.get("open_browser", False), http, self.dir,
                                                kw.get("timeout", 10))
            except Exception as e:  # noqa: BLE001
                out["error"] = e
        with patch.object(appauth.secrets, "token_urlsafe", return_value="STATE"), patch("builtins.print"):
            th = threading.Thread(target=target); th.start()
            base = f"http://127.0.0.1:{port}"
            for _ in range(100):
                try:
                    socket.create_connection(("127.0.0.1", port), 0.1).close(); break
                except OSError:
                    time.sleep(0.02)
            codes = []
            direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback only
            try:
                for path in requests:
                    try:
                        with direct.open(base + path, timeout=10) as r:
                            codes.append((r.status, r.read().decode()))
                    except urllib.error.HTTPError as e:
                        codes.append((e.code, e.read().decode()))
            finally:
                th.join(15)
            self.assertFalse(th.is_alive(), "the callback server did not finish")
        return out, codes

    def test_unknown_path_404_then_conversion_failure_raises(self):
        http = HTTP((422, {"message": "bad code"}))
        out, codes = self.run_flow(http, ["/nope", "/callback?state=STATE&code=c0de"])
        self.assertEqual(codes[0], (404, codes[0][1])); self.assertIn("not found", codes[0][1])
        self.assertEqual(codes[1][0], 500); self.assertIn("HTTP 422", codes[1][1])
        self.assertIsInstance(out["error"], RuntimeError)
        self.assertEqual(str(out["error"]), "GitHub rejected the manifest code (HTTP 422)")
        self.assertEqual(http.calls[0].url, "https://api.github.com/app-manifests/c0de/conversions")
        self.assertFalse(Path(self.dir, "app.json").exists())

    def test_timeout_and_browser_failure_tolerated(self):
        with patch.object(appauth.webbrowser, "open", side_effect=RuntimeError("no browser")) as wb:
            out, _ = self.run_flow(HTTP(), [], open_browser=True, timeout=0.2)
        wb.assert_called_once()
        self.assertEqual(str(out["error"]), "timed out waiting for GitHub")


if __name__ == "__main__":
    unittest.main()


class PresentSettings(unittest.TestCase):
    def test_dangling_settings_symlink_counts_as_present_and_missing_settings_do_not(self):
        with tempfile.TemporaryDirectory() as d:
            a = AppAuth(directory=d)
            self.assertFalse(a.present())  # nothing saved: a personal login may serve repository work
            os.symlink(os.path.join(d, "missing-target.json"), a.cfg_path)
            self.assertTrue(a.present(), "a dangling link is saved settings; repository work must not fall back")
