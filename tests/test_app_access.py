"""GitHub App auth, access invites, stats, workflow patching, maintenance. SIMULATED (fake HTTP, fake shell)."""
import json, os, shutil, stat, subprocess, sys, tempfile, threading, time, unittest, urllib.request, urllib.error, re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__)); sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from test_cipool import FakeGitHub, FakeTokens, NOW, add_machine, add_repo, make_engine
from cipool import access as acc, maint
from cipool.appauth import AppAuth, DashboardOnboarding, make_jwt, app_manifest, convert_manifest_code, run_manifest_flow, make_tokens
from cipool.github import GH, TokenProvider, GHError
from cipool.engine import percentile

HAVE_OPENSSL = shutil.which("openssl") is not None
PEM_FIXTURE = {}


def pem(tmp):
    if "p" not in PEM_FIXTURE:
        PEM_FIXTURE["p"] = subprocess.run(["openssl", "genrsa", "2048"], capture_output=True, text=True).stdout
    path = os.path.join(tmp, "k.pem")
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
        file.write(PEM_FIXTURE["p"])
    return path


class FakeHTTP:
    def __init__(self): self.routes, self.calls = {}, []
    def on(self, method, url_part, status, body, headers=None):
        self.routes.setdefault((method, url_part), []).append((status, body, headers or {}))
    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        for (m, part), resp in self.routes.items():
            if m == method and part in url:
                r = resp.pop(0) if len(resp) > 1 else resp[0]
                return r[0], r[2], json.dumps(r[1]).encode()
        return 404, {}, b'{"message":"nf"}'


def app_in(tmp, http, now=None):
    a = AppAuth(http=http, directory=tmp, now=now or time.time)
    a.save_app({"id": 42, "slug": "cipool-x", "client_id": "Iv1.abc", "client_secret": "SECRET", "pem": PEM_FIXTURE.get("p") or "x", "html_url": "u"})
    return a


@unittest.skipUnless(HAVE_OPENSSL, "openssl not installed")
class Jwt(unittest.TestCase):
    def test_jwt_is_valid_rs256(self):
        with tempfile.TemporaryDirectory() as t:
            p = pem(t); tok = make_jwt(42, p, now=1_000_000)
            h, b, sig = tok.split(".")
            pad = lambda x: x + "=" * (-len(x) % 4)
            import base64
            claims = json.loads(base64.urlsafe_b64decode(pad(b)))
            self.assertEqual((claims["iss"], claims["iat"], claims["exp"]), ("42", 999_940, 1_000_540))
            pub = os.path.join(t, "pub.pem")
            subprocess.run(["openssl", "rsa", "-in", p, "-pubout", "-out", pub], capture_output=True, check=True)
            with open(os.path.join(t, "sig"), "wb") as f:
                f.write(base64.urlsafe_b64decode(pad(sig)))
            r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", pub, "-signature", os.path.join(t, "sig")],
                               input=f"{h}.{b}".encode(), capture_output=True)
            self.assertIn(b"Verified OK", r.stdout)


class ManifestAndFiles(unittest.TestCase):
    def test_dashboard_billing_supports_each_installing_account(self):
        with tempfile.TemporaryDirectory() as directory:
            http = FakeHTTP()
            app = app_in(directory, http)
            onboarding = DashboardOnboarding(app)
            http.on("POST", "/device/code", 200, {"device_code": "internal",
                    "user_code": "EXAMPLE", "verification_uri": "https://github.com/login/device"})
            http.on("POST", "/oauth/access_token", 200, {"access_token": "token"})
            for owner in ("alice", "bob"):
                http.on("GET", "/user", 200, {"login": owner})
                result = onboarding.start_billing(owner)
                self.assertEqual(set(result), {"url", "code"})
                deadline = time.monotonic() + 2
                while onboarding.billing_status()["pending"] and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertFalse(onboarding.billing_status()["pending"])
                self.assertTrue(app.user_status(owner)["signed_in"])
                http.routes.pop(("GET", "/user"))

    def test_dashboard_requires_matching_app_owner_and_single_use_state(self):
        with tempfile.TemporaryDirectory() as directory:
            http = FakeHTTP()
            app = AppAuth(http=http, directory=directory)
            onboarding = DashboardOnboarding(app)
            callback = "https://pool.example.test/github/app/callback"
            result = onboarding.start_app("alice", "Alice CI", callback)
            state = result["url"].split("state=")[1]
            self.assertEqual(result["manifest"]["redirect_url"], callback)
            with self.assertRaises(ValueError):
                onboarding.finish_app("wrong", "code")
            credentials = {"id": 1, "slug": "pool", "pem": "P", "client_id": "c", "client_secret": "x"}
            http.on("POST", "/conversions", 201, {**credentials, "owner": {"login": "bob"}})
            with self.assertRaisesRegex(ValueError, "different account"):
                onboarding.finish_app(state, "code")
            self.assertFalse(app.configured())
            result = onboarding.start_app("alice", "Alice CI", callback)
            state = result["url"].split("state=")[1]
            http.routes.clear()
            http.on("POST", "/conversions", 201, {**credentials, "owner": {"login": "Alice"}})
            onboarding.finish_app(state, "code")
            self.assertTrue(app.configured())
            with self.assertRaises(ValueError):
                onboarding.finish_app(state, "code")

    def test_manifest_has_minimum_permissions_and_no_webhook(self):
        m = app_manifest("cipool", "http://127.0.0.1:1/callback")
        self.assertFalse(m["hook_attributes"]["active"])
        self.assertEqual(m["default_permissions"]["administration"], "write")
        self.assertNotIn("contents", m["default_permissions"]); self.assertNotIn("pull_requests", m["default_permissions"])
        self.assertFalse(m["public"])
        self.assertTrue(app_manifest("cipool", "http://127.0.0.1:1/callback", public=True)["public"])

    def test_conversion_ok_and_error(self):
        h = FakeHTTP(); h.on("POST", "/app-manifests/CODE/conversions", 201, {"id": 1, "slug": "s", "pem": "P", "client_id": "c", "client_secret": "x"})
        self.assertEqual(convert_manifest_code("CODE", h)["slug"], "s")
        h2 = FakeHTTP(); h2.on("POST", "/conversions", 404, {"message": "expired"})
        with self.assertRaises(RuntimeError): convert_manifest_code("CODE", h2)

    def test_saved_files_are_owner_only(self):
        with tempfile.TemporaryDirectory() as t:
            a = app_in(t, FakeHTTP())
            for f in ("app.json", "app.pem"):
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(t, f)).st_mode), 0o600)
            self.assertTrue(a.configured())

    def test_manifest_flow_end_to_end(self):
        with tempfile.TemporaryDirectory() as t:
            h = FakeHTTP(); h.on("POST", "/conversions", 201, {"id": 7, "slug": "mine", "pem": "PEM", "client_id": "c", "client_secret": "s"})
            res = {}
            th = threading.Thread(target=lambda: res.update(slug=run_manifest_flow("cipool", None, 18788, False, h, t, 20)))
            th.start(); time.sleep(0.5)
            page = urllib.request.urlopen("http://127.0.0.1:18788/").read().decode()
            state = re.search(r"state=([\w-]+)", page).group(1)
            self.assertIn("settings/apps/new", page)
            with self.assertRaises(urllib.error.HTTPError) as c:
                urllib.request.urlopen("http://127.0.0.1:18788/callback?code=x&state=WRONG")
            self.assertEqual(c.exception.code, 400)
            urllib.request.urlopen(f"http://127.0.0.1:18788/callback?code=CODE&state={state}")
            th.join(10); self.assertEqual(res["slug"], "mine")
            self.assertTrue(os.path.isfile(os.path.join(t, "app.json")))


class AppOnboarding(unittest.TestCase):
    def test_service_detects_app_created_after_startup(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.dict(os.environ, {"CIPOOL_APP_DIR": folder}):
                tokens = make_tokens()
                self.assertFalse(tokens.app.configured())
                # Stand in for files created by a separate manifest command.
                identity_file = Path(folder) / "app.pem"
                identity_file.touch(mode=0o600)
                Path(tokens.app.cfg_path).write_text(
                    json.dumps({"app_id": 1, "pem_path": str(identity_file)}), encoding="utf-8"
                )
                Path(tokens.app.cfg_path).chmod(0o600)
                self.assertTrue(tokens.app.configured())


@unittest.skipUnless(HAVE_OPENSSL, "openssl not installed")
class InstallationTokens(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(); pem(self.t); self.clock = [1_000_000.0]
        self.h = FakeHTTP()
        self.h.on("GET", "/users/alice/installation", 200, {"id": 9})
        self.h.on("POST", "/app/installations/9/access_tokens", 201, {"token": "ghs_one", "expires_at": "1970-01-12T13:46:40Z"})  # 1_000_000 + 3600 = 1003600
        self.app = app_in(self.t, self.h, now=lambda: self.clock[0])
        self.app.http = self.h
    def tearDown(self): shutil.rmtree(self.t)

    def test_token_cached_then_refreshed_near_expiry(self):
        self.h.routes[("POST", "/app/installations/9/access_tokens")] = [(201, {"token": "ghs_one", "expires_at": "1970-01-12T14:46:40Z"}, {})]
        self.assertEqual(self.app.installation_token("alice"), "ghs_one")
        n = len([c for c in self.h.calls if c[0] == "POST"])
        self.assertEqual(self.app.installation_token("alice"), "ghs_one")
        self.assertEqual(len([c for c in self.h.calls if c[0] == "POST"]), n, "cached: no second mint")
        self.clock[0] += 3500           # inside the 5-minute safety window
        self.h.routes[("POST", "/app/installations/9/access_tokens")] = [(201, {"token": "ghs_two", "expires_at": "1970-01-12T15:46:40Z"}, {})]
        self.assertEqual(self.app.installation_token("alice"), "ghs_two")

    def test_not_installed_returns_none(self):
        self.assertIsNone(self.app.installation_token("nobody"))


class DeviceFlow(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(); self.clock = [1000.0]; self.h = FakeHTTP()
        self.app = app_in(self.t, self.h, now=lambda: self.clock[0])
    def tearDown(self): shutil.rmtree(self.t)

    def poll(self, owner="alice"):
        return self.app.device_poll({"device_code": "D", "interval": 1, "expires_in": 900}, owner, sleep=lambda s: self.clock.__setitem__(0, self.clock[0] + s))

    def test_pending_then_slow_down_then_success(self):
        self.h.on("POST", "oauth/access_token", 200, {"error": "authorization_pending"})
        self.h.on("POST", "oauth/access_token", 200, {"error": "slow_down", "interval": 10})
        self.h.on("POST", "oauth/access_token", 200, {"access_token": "ghu_1", "refresh_token": "ghr_1", "expires_in": 28800, "refresh_token_expires_in": 15811200})
        self.h.on("GET", "/user", 200, {"login": "Alice"})
        self.assertEqual(self.poll(), "Alice")
        p = os.path.join(self.t, "users", "alice.json")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        self.assertEqual(self.app.user_token("alice"), "ghu_1")

    def test_wrong_account_is_rejected_and_not_stored(self):
        self.h.on("POST", "oauth/access_token", 200, {"access_token": "ghu_x", "expires_in": 28800})
        self.h.on("GET", "/user", 200, {"login": "mallory"})
        with self.assertRaises(RuntimeError) as c: self.poll("alice")
        self.assertIn("mallory", str(c.exception))
        self.assertFalse(os.path.exists(os.path.join(self.t, "users", "alice.json")))

    def test_denied(self):
        self.h.on("POST", "oauth/access_token", 200, {"error": "access_denied"})
        with self.assertRaises(RuntimeError): self.poll()

    def test_expired_user_token_is_refreshed(self):
        self.h.on("POST", "oauth/access_token", 200, {"access_token": "ghu_1", "refresh_token": "ghr_1", "expires_in": 100, "refresh_token_expires_in": 99999})
        self.h.on("GET", "/user", 200, {"login": "alice"}); self.poll()
        self.clock[0] += 200
        self.h.routes[("POST", "oauth/access_token")] = [(200, {"access_token": "ghu_2", "refresh_token": "ghr_2", "expires_in": 28800}, {})]
        self.assertEqual(self.app.user_token("alice"), "ghu_2")
        sent = [c[3].decode() for c in self.h.calls if c[0] == "POST"][-1]
        self.assertIn("grant_type=refresh_token", sent); self.assertIn("client_secret=SECRET", sent)

    def test_refresh_expiry_is_reported_and_valid_access_token_is_still_used(self):
        self.h.on("POST", "oauth/access_token", 200, {
            "access_token": "ghu_1", "refresh_token": "ghr_1", "expires_in": 100,
            "refresh_token_expires_in": 30,
        })
        self.h.on("GET", "/user", 200, {"login": "alice"})
        self.poll()
        self.assertTrue(self.app.user_status("alice")["refreshable"])
        self.clock[0] += 31
        self.assertFalse(self.app.user_status("alice")["refreshable"])
        self.assertEqual(self.app.user_token("alice"), "ghu_1")
        self.clock[0] += 70
        self.assertLess(self.app.user_status("alice")["expires_in_s"], 0)
        self.assertIsNone(self.app.user_token("alice"))

    def test_device_flow_disabled_gives_actionable_error(self):
        self.h.on("POST", "device/code", 200, {"error": "device_flow_disabled"})
        with self.assertRaises(RuntimeError) as c: self.app.device_start()
        self.assertIn("Device Flow", str(c.exception))


class TokenPriority(unittest.TestCase):
    class App:
        def configured(self): return True
        def installation_token(self, o): return "inst-" + o
        def user_token(self, o): return "user-" + o
        def known_owners(self): return []
    def gh(self, ok=True):
        return lambda cmd: SimpleNamespace(returncode=0 if ok else 1, stdout="ghtok\n", stderr="")

    def test_repo_uses_installation_plan_uses_user(self):
        tp = TokenProvider(self.gh(), app=self.App())
        self.assertEqual(tp.resolve("a", "repo"), ("app", "inst-a"))
        self.assertEqual(tp.resolve("a", "plan"), ("app", "user-a"))

    def test_user_purpose_prefers_gh_login(self):
        self.assertEqual(TokenProvider(self.gh(), app=self.App()).resolve("a", "user"), ("gh", "ghtok"))

    def test_pat_overrides_app(self):
        os.environ["CIPOOL_TOKEN_A"] = "patvalue"
        try: self.assertEqual(TokenProvider(self.gh(), app=self.App()).resolve("a", "repo")[0], "pat")
        finally: del os.environ["CIPOOL_TOKEN_A"]

    def test_pat_file_matches_stored_login_regardless_of_case(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"CIPOOL_TOKEN_DIR": folder}):
            (Path(folder) / "buildowner").write_text("local-token", encoding="utf-8")
            (Path(folder) / "buildowner").chmod(0o600)
            provider = TokenProvider(self.gh(False), app=self.App())
            self.assertEqual(provider.resolve("BuildOwner"), ("pat", "local-token"))

    def test_token_file_readable_by_others_is_refused_without_fallback(self):
        for mode in (0o644, 0o640, 0o604, 0o620, 0o602):
            with self.subTest(mode=oct(mode)), tempfile.TemporaryDirectory() as folder, \
                    patch.dict(os.environ, {"CIPOOL_TOKEN_DIR": folder}):
                path = Path(folder) / "a"
                path.write_text("local-token", encoding="utf-8")
                path.chmod(mode)
                provider = TokenProvider(self.gh(), app=self.App())
                self.assertEqual(provider.resolve("a", "repo"), ("refused", None))
                self.assertEqual(provider.resolve("a", "plan"), ("refused", None))
                self.assertIn("chmod 600", provider.refused["a"])
                self.assertNotIn("local-token", provider.refused["a"])
                path.chmod(0o400)
                self.assertEqual(provider.resolve("a", "repo"), ("pat", "local-token"))
                self.assertNotIn("a", provider.refused)

    def test_non_regular_token_path_is_refused_not_skipped(self):
        for kind in ("directory", "fifo", "dangling-link"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as folder, \
                    patch.dict(os.environ, {"CIPOOL_TOKEN_DIR": folder}):
                path = Path(folder) / "A"  # also exercises the case-insensitive lookup
                if kind == "directory":
                    path.mkdir(mode=0o700)
                elif kind == "fifo":
                    os.mkfifo(path, 0o600)
                else:
                    path.symlink_to(Path(folder) / "missing")
                provider = TokenProvider(self.gh(), app=self.App())
                self.assertEqual(provider.resolve("a", "repo"), ("refused", None))
                self.assertIn("a", provider.refused)

    def test_refusal_clears_when_the_file_is_removed(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"CIPOOL_TOKEN_DIR": folder}):
            path = Path(folder) / "a"
            path.write_text("local-token", encoding="utf-8")
            path.chmod(0o644)
            provider = TokenProvider(self.gh(), app=self.App())
            self.assertEqual(provider.resolve("a")[0], "refused")
            path.unlink()
            self.assertEqual(provider.resolve("a"), ("app", "inst-a"))
            self.assertEqual(provider.refused, {})

    def test_refused_token_file_fails_requests_closed(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"CIPOOL_TOKEN_DIR": folder}):
            path = Path(folder) / "a"
            path.write_text("local-token", encoding="utf-8")
            path.chmod(0o644)
            sent = []
            gh = GH(TokenProvider(self.gh(), app=self.App()),
                    transport=lambda *request: sent.append(request) or (200, {}, b"{}"))
            with self.assertRaises(GHError) as caught:
                gh.request("a", "GET", "/user")
            self.assertEqual(caught.exception.status, 0)
            self.assertEqual(sent, [])

    def test_token_file_permission_rules(self):
        from cipool.github import token_file_problem
        def st(mode, uid=1000, gid=1000, kind=stat.S_IFREG):
            return SimpleNamespace(st_mode=kind | mode, st_uid=uid, st_gid=gid)
        ok = lambda s: token_file_problem(s, euid=1000, egid=1000)
        self.assertIsNone(ok(st(0o600)))
        self.assertIsNone(ok(st(0o400)))
        # Kubernetes secret volume: root-owned, readable only by the pod's fsGroup.
        self.assertIsNone(ok(st(0o440, uid=0, gid=1000)))
        self.assertIn("another user", ok(st(0o440, uid=0, gid=20)))
        self.assertIn("another user", ok(st(0o600, uid=1001)))
        self.assertIn("group-readable", ok(st(0o640)))
        self.assertIn("group-writable", ok(st(0o460, uid=0, gid=1000)))
        self.assertIn("other users", ok(st(0o444, uid=0, gid=1000)))
        self.assertIn("regular file", ok(st(0o600, kind=stat.S_IFIFO)))
        # A root process gets no group exception: it must own the file outright.
        self.assertIn("another user", token_file_problem(st(0o440, uid=1000, gid=0), euid=0, egid=0))

    def test_app_failure_fails_closed_then_none_without_app(self):
        class NoApp(self.App):
            def installation_token(self, o): return None
        self.assertEqual(TokenProvider(self.gh(), app=NoApp()).resolve("a", "repo"), ("app-unavailable", None))
        self.assertEqual(TokenProvider(self.gh(False), app=None).resolve("a", "repo"), ("none", None))

    def test_app_repo_listing_uses_installation_endpoint(self):
        seen = []
        class T(FakeTokens):
            def kind(self, o, p="repo"): return "app"
        def t(m, u, h, b): seen.append(u); return 200, {}, b'{"repositories": []}'
        GH(T(), transport=t).list_repos("alice")
        self.assertIn("/installation/repositories", seen[0])

    def test_billing_requests_ask_for_plan_purpose(self):
        got = []
        class T(FakeTokens):
            def token(self, o, purpose="repo"): got.append(purpose); return "x"
        GH(T(), transport=lambda *a: (200, {}, b'{"usageItems":[]}')).billing_usage("alice", 2026, 11)
        self.assertEqual(got, ["plan"])


class AccessFlow(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        self.db.x("INSERT INTO owners(login,token_ok) VALUES('main',1)")
        self.perms = {"alice/a": False, "alice/b": True}
        self.invites = []
        outer = self
        class G(FakeGitHub):
            def __call__(s, method, url, headers, body):
                path = url.replace("https://api.github.com", "")
                if path.startswith("/user/repos?"):
                    owner = {"tok-alice": "alice", "tok-bob": "bob", "tok-main": "main"}.get(headers["Authorization"][7:], "")
                    if owner == "alice":
                        repos = [{"full_name": "alice/a", "owner": {"login": "alice"}, "private": True},
                                 {"full_name": "alice/b", "owner": {"login": "alice"}, "private": True},
                                 {"full_name": "alice/old", "owner": {"login": "alice"}, "private": True, "archived": True}]
                    else: repos = []
                    return 200, {}, json.dumps(repos).encode()
                if "/collaborators/main/permission" in path:
                    repo = "/".join(path.split("/")[2:4]); push = outer.perms[repo]
                    return 200, {}, json.dumps({"permission": "write" if push else "none", "user": {"permissions": {"push": push}}}).encode()
                if method == "PUT" and "/collaborators/main" in path:
                    outer.invites.append(path); return 201, {}, b'{"id": 55}'
                if path.startswith("/user/repository_invitations") and method == "GET":
                    return 200, {}, json.dumps([{"id": 55, "repository": {"full_name": "alice/a", "owner": {"login": "alice"}}},
                                                {"id": 56, "repository": {"full_name": "stranger/x", "owner": {"login": "stranger"}}}]).encode()
                if method == "PATCH" and "/user/repository_invitations/" in path:
                    outer.invites.append("accept " + path.rsplit("/", 1)[1]); return 204, {}, b""
                return super().__call__(method, url, headers, body)
        self.e.gh.transport = G()
        self.db.x("DELETE FROM owners WHERE login='bob'")

    def test_plan_is_read_only_and_separates_archived(self):
        p = acc.plan(self.e.gh, self.db, "main")
        self.assertEqual([r["repo"] for r in p["need"]], ["alice/a"])
        self.assertEqual([r["repo"] for r in p["ok"]], ["alice/b"])
        self.assertEqual([r["repo"] for r in p["archived"]], ["alice/old"])
        self.assertEqual(self.invites, [])

    def test_apply_invites_only_missing_then_accept_skips_strangers(self):
        p = acc.plan(self.e.gh, self.db, "main")
        r = acc.apply(self.e.gh, p, "main")
        self.assertEqual(len(self.invites), 1); self.assertEqual(r[0]["result"], "invited")
        res = acc.accept(self.e.gh, self.db, "main")
        self.assertEqual([x["result"] for x in res], ["accepted", "skipped (not a managed owner)"])
        self.assertIn("accept 55", self.invites); self.assertNotIn("accept 56", self.invites)

    def test_verify_reports_missing(self):
        v = acc.verify(self.e.gh, self.db, "main")
        self.assertEqual(v["missing"], ["alice/a"]); self.assertEqual(v["ok"], 1)
        self.perms["alice/a"] = True
        self.assertEqual(acc.verify(self.e.gh, self.db, "main")["missing"], [])


class StatsAndLogs(unittest.TestCase):
    def test_percentile(self):
        self.assertEqual(percentile([1, 2, 3, 4, 5], 50), 3); self.assertEqual(percentile([10], 90), 10); self.assertIsNone(percentile([], 50))
        self.assertEqual(percentile(list(range(1, 11)), 90), 9.1)

    def test_stats_group_by_runner_type(self):
        e, db, g, sh = make_engine(); add_repo(db, "alice/a")
        for i, (labels, q, r) in enumerate([('["self-hosted","fleet"]', 120, 60), ('["self-hosted","fleet"]', 300, 90), ('["ubuntu-latest"]', 5, 40)]):
            db.x("INSERT INTO jobs(id,run_id,repo,labels,status,conclusion,created_at,started_at,completed_at) VALUES(?,?,?,?,?,?,?,?,?)",
                 (i, i, "alice/a", labels, "completed", "success", NOW - 1000, NOW - 1000 + q, NOW - 1000 + q + r))
        s = {(r["repo"], r["runner"]): r for r in e.stats()}
        self.assertEqual(s[("alice/a", "pool")]["jobs"], 2); self.assertEqual(s[("alice/a", "pool")]["queue_p50"], 210)
        self.assertEqual(s[("alice/a", "hosted")]["queue_p90"], 5)

    def test_dry_run_decisions_not_spammed(self):
        e, db, g, sh = make_engine(live=False); add_repo(db, "alice/a"); add_machine(db, "m")
        g.usage["alice"] = {"usageItems": []}
        for _ in range(5): e.router.run(apply=False)
        self.assertEqual(db.one("SELECT COUNT(*) c FROM decisions")["c"], 1)

    def test_tick_refreshes_tailnet_machines(self):
        e, db, g, sh = make_engine(live=False)
        ts = json.dumps({"Self": {"HostName": "ci-host", "DNSName": "ci-host.test.", "TailscaleIPs": ["192.0.2.1"], "OS": "linux", "Online": True},
                         "Peer": {"k": {"HostName": "laptop", "DNSName": "laptop.test.", "TailscaleIPs": ["192.0.2.2"], "OS": "macOS", "Online": False}}})
        orig = sh.__call__
        sh2 = lambda cmd, input=None, timeout=60: SimpleNamespace(returncode=0, stdout=ts, stderr="") if cmd[-2:] == ["status", "--json"] else orig(cmd, input, timeout)
        e.run = sh2; e.tick()
        names = {m["name"]: m for m in db.q("SELECT * FROM machines")}
        self.assertEqual(names["ci-host"]["kind"], "local"); self.assertEqual(names["laptop"]["online"], 0)
        self.assertEqual(names["laptop"]["enabled"], 0, "new tailnet machines are opt-in")


WF = """name: ci
jobs:
  test:
    runs-on: ubuntu-latest
  win:
    runs-on: windows-latest
  routed:
    runs-on: ${{ fromJSON(vars.CI_RUNNER || '"ubuntu-latest"') }}
  mat:
    runs-on: ${{ matrix.os }}
"""

class Workflow(unittest.TestCase):
    def test_lint_classifies(self):
        self.assertEqual([r["kind"] for r in maint.lint(WF)], ["hosted-linux", "other", "routed", "other"])

    def test_patch_only_touches_plain_ubuntu(self):
        new, changed = maint.patch(WF)
        self.assertEqual(changed, [4]); self.assertIn("windows-latest", new); self.assertIn("matrix.os", new)
        self.assertIn("vars.CI_RUNNER", new.splitlines()[3])
        self.assertEqual(maint.patch(new)[1], [], "idempotent")
        self.assertIn("-    runs-on: ubuntu-latest", maint.diff(WF, new))


class Maintenance(unittest.TestCase):
    def test_report_only_does_not_prune(self):
        e, db, g, sh = make_engine(); add_machine(db, "m1")
        rows = maint.maintain(db, e.cfg, sh, apply=False)
        self.assertEqual(rows[0]["actions"], []); self.assertFalse(any("prune" in " ".join(c) or "pull" in " ".join(c) for c in sh.cmds))

    def test_apply_pulls_and_prunes_but_never_kills_running_runners(self):
        e, db, g, sh = make_engine(); add_machine(db, "m1")
        rows = maint.maintain(db, e.cfg, sh, apply=True)
        joined = " ".join(" ".join(c) for c in sh.cmds)
        self.assertIn("docker pull", joined); self.assertIn("docker container prune", joined)
        self.assertNotIn("docker rm", joined); self.assertNotIn("docker kill", joined); self.assertNotIn("docker stop", joined)
        self.assertEqual(len(rows[0]["actions"]), 2)
        self.assertNotIn("docker image prune", joined)
        self.assertNotIn("docker builder prune", joined)


if __name__ == "__main__":
    unittest.main()
