"""GitHub REST client and token provider. SIMULATED: fake transport, fake shell runner, patched clock."""
import contextlib, io, json, os, re, socket, sys, tempfile, threading, time, unittest, urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import github as gh_mod
from cipool.appauth import AppAuth
from cipool.github import (GH, GHError, RateLimited, TokenProvider, WriteRefused, _env_key, _urllib_transport, token_dir,
                           ts)

REAL_SECURE = gh_mod._DeadlineConnection._secure  # the real TLS handshake, for tests that stall it on loopback


class Transport:
    """Records each request and replays queued (status, headers, body) responses."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def push(self, status, body=None, headers=None, raw=None):
        payload = raw if raw is not None else (b"" if body is None else json.dumps(body).encode())
        self.responses.append((status, headers or {}, payload))
        return self

    def __call__(self, method, url, headers, body):
        self.calls.append(SimpleNamespace(method=method, url=url, headers=headers,
                                          body=json.loads(body) if body else None))
        return self.responses.pop(0)


class InstallationTokenExchange(unittest.TestCase):
    def test_malformed_201_returns_no_token_and_valid_201_is_cached(self):
        transport = Transport()
        expiry = "2030-01-01T00:00:00Z"
        for response in ({"token": "fake"}, {"expires_at": expiry},
                         {"token": "fake", "expires_at": "invalid"},
                         {"token": "fake", "expires_at": expiry}):
            transport.push(201, response)
        app = AppAuth(http=transport, now=lambda: 0)
        with patch.object(app, "installation_id", return_value=1), patch.object(app, "jwt", return_value="fake-jwt"):
            for _ in range(3):
                self.assertIsNone(app.installation_token("example"))
            self.assertEqual(app.installation_token("example"), "fake")
            self.assertEqual(app.installation_token("example"), "fake")
        self.assertEqual(len(transport.calls), 4)


class PurposeTokens:
    """A distinct token per purpose, as with an App installation token and a user sign-in."""
    def __init__(self):
        self.app = None

    def token(self, owner, purpose="repo"):
        return f"tok-{purpose}"


class StaticTokens:
    def __init__(self, token="tok-synthetic", kind="pat", app=None):
        self._token, self._kind, self.app = token, kind, app
        self.asked = []

    def token(self, owner, purpose="repo"):
        self.asked.append((owner, purpose))
        return self._token

    def kind(self, owner, purpose="repo"):
        return self._kind


class FakeApp:
    def __init__(self, configured=True, user="app-user-tok", inst="app-inst-tok", owners=(), saved=False):
        self._configured, self._user, self._inst, self._owners = configured, user, inst, list(owners)
        self._saved = saved  # Settings exist but the key is unreadable right now (configured is False).
        self.invalidated = []

    def config(self):  # Saved App settings; `configured` additionally needs a readable key.
        return {"app_id": 42, "pem_path": "/unused"} if self._configured or self._saved else None

    def present(self):
        return self._configured or self._saved

    def configured(self): return self._configured
    def user_token(self, owner): return self._user
    def installation_token(self, owner): return self._inst
    def known_owners(self): return list(self._owners)
    def invalidate_installation(self, owner): self.invalidated.append(owner)


def proc(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class EnvCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("CIPOOL_TOKEN_")}
        clean["CIPOOL_TOKEN_DIR"] = self.tmp.name
        p = patch.dict(os.environ, clean, clear=True)
        p.start(); self.addCleanup(p.stop)


class TokenDirAndKeys(unittest.TestCase):
    def test_env_key_normalises_owner(self):
        self.assertEqual(_env_key("demo-owner.x"), "CIPOOL_TOKEN_DEMO_OWNER_X")

    def test_token_dir_default_and_override(self):
        with patch.dict(os.environ, {}, clear=True), patch("os.path.expanduser", return_value="/srv/fakehome"):
            self.assertEqual(token_dir(), "/srv/fakehome/.config/cipool/tokens")
        with patch.dict(os.environ, {"CIPOOL_TOKEN_DIR": "/tmp/x"}):
            self.assertEqual(token_dir(), "/tmp/x")

    def test_ts(self):
        self.assertIsNone(ts(None)); self.assertIsNone(ts(""))
        self.assertEqual(ts("1970-01-01T00:01:40Z"), 100.0)


class Provider(EnvCase):
    def token_file(self, name, text):
        path = Path(self.tmp.name, name)
        path.write_text(text)
        path.chmod(0o600)

    def test_undecodable_token_file_is_not_sent_and_does_not_fall_back(self):
        path = Path(self.tmp.name, "demo-owner")
        path.write_bytes(b"\xff\xfe not utf-8")
        path.chmod(0o600)
        runner = unittest.mock.Mock()
        transport = Transport()
        gh = GH(TokenProvider(runner=runner, app=FakeApp()), transport=transport)
        with self.assertRaisesRegex(gh_mod.NotSent, "credential unavailable"):
            gh.request("demo-owner", "PUT", "/repos/demo-owner/r/collaborators/u", {"permission": "push"})
        self.assertEqual(transport.calls, [])
        runner.assert_not_called()
        self.token_file("demo-owner", "tok-file\n")
        transport.push(204)
        gated = []

        @contextlib.contextmanager
        def gate():
            gated.append(True)
            yield True

        self.assertEqual(gh.request("demo-owner", "PUT", "/repos/demo-owner/r/collaborators/u",
                                    {"permission": "push"}, send_gate=gate), (204, None))
        self.assertEqual(gated, [True])
        self.assertEqual(transport.calls[0].headers["Authorization"], "Bearer tok-file")

    def test_default_runner_invokes_subprocess_with_timeout(self):
        with patch("subprocess.run", return_value=proc()) as run:
            TokenProvider()._run(["gh", "x"])
        run.assert_called_once_with(["gh", "x"], capture_output=True, text=True, timeout=20)

    def test_gh_credential_fallback_caps_subprocess_timeout_to_apply_deadline(self):
        with patch("subprocess.run", return_value=proc(stdout="token")) as run, \
                patch.object(gh_mod.time, "monotonic", return_value=100.0):
            self.assertEqual(TokenProvider()._gh("demo-owner", deadline=107.0), "token")
        run.assert_called_once_with(["gh", "auth", "token", "--user", "demo-owner"],
                                    capture_output=True, text=True, timeout=7.0)

    def test_custom_gh_runner_cannot_hold_credential_lookup_past_deadline(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow_runner(_cmd):
            started.set()
            release.wait(5)
            return proc(stdout="late-token")

        provider = TokenProvider(runner=slow_runner)
        before = time.monotonic()
        self.assertIsNone(provider._gh("demo-owner", deadline=before + 0.03))
        self.assertLess(time.monotonic() - before, 1)
        self.assertTrue(started.wait(1))

    def test_abandoned_custom_gh_runner_calls_are_bounded(self):
        release = threading.Event()
        self.addCleanup(release.set)
        workers = lambda: [t for t in threading.enumerate() if t.name == "cipool-gh-token"]
        for worker in workers():  # earlier tests' released runners
            worker.join(2)
        started = threading.Semaphore(0)

        def stuck_runner(_cmd):
            started.release()
            release.wait(5)
            return proc(stdout="late-token")

        provider = TokenProvider(runner=stuck_runner)
        for _ in range(gh_mod._MAX_GH_RUNNER_WORKERS):
            self.assertIsNone(provider._gh("demo-owner", deadline=time.monotonic() + 0.02))
        self.assertEqual(len(workers()), gh_mod._MAX_GH_RUNNER_WORKERS)
        before = time.monotonic()
        self.assertIsNone(provider._gh("demo-owner", deadline=time.monotonic() + 5))
        self.assertLess(time.monotonic() - before, 0.5)  # returned at once rather than waiting for its deadline
        self.assertEqual(len(workers()), gh_mod._MAX_GH_RUNNER_WORKERS)
        for _ in range(gh_mod._MAX_GH_RUNNER_WORKERS):
            self.assertTrue(started.acquire(timeout=2), "credential worker never entered its callback")
        release.set()
        for worker in workers():
            worker.join(2)
        self.assertEqual(workers(), [])
        provider = TokenProvider(runner=lambda _cmd: proc(stdout="token"))
        self.assertEqual(provider._gh("demo-owner", deadline=time.monotonic() + 2), "token")

    def test_accounts_merges_sources_dedupes_case_insensitively(self):
        Path(self.tmp.name, "file-owner").write_text("t")
        Path(self.tmp.name, ".hidden").write_text("t")
        os.environ["CIPOOL_TOKEN_ENV-OWNER"] = "t"
        runner = lambda cmd: proc(stdout="Logged in to github.com account gh-owner (keyring)\n",
                                  stderr="  account GH-OWNER (dup)\n")
        tp = TokenProvider(runner=runner, app=FakeApp(owners=["app-owner", "File-Owner"]))
        self.assertEqual(tp.accounts(), ["gh-owner", "file-owner", "env-owner", "app-owner"])

    def test_accounts_survives_gh_failure_and_missing_dir(self):
        os.environ["CIPOOL_TOKEN_DIR"] = os.path.join(self.tmp.name, "absent")
        def boom(cmd): raise FileNotFoundError("gh")
        self.assertEqual(TokenProvider(runner=boom).accounts(), [])

    def test_pat_rejects_invalid_login_without_reading_files(self):
        tp = TokenProvider(runner=lambda c: proc(1))
        self.assertIsNone(tp._pat("../etc"))
        self.assertIsNone(tp._pat("-bad"))

    def test_pat_prefers_env_then_file(self):
        self.token_file("demo-owner", "  file-tok\n")
        tp = TokenProvider(runner=lambda c: proc(1))
        self.assertEqual(tp._pat("demo-owner"), "file-tok")
        os.environ["CIPOOL_TOKEN_DEMO_OWNER"] = "env-tok"
        self.assertEqual(tp._pat("demo-owner"), "env-tok")

    def test_pat_empty_file_is_no_token(self):
        self.token_file("demo-owner", "\n")
        self.assertIsNone(TokenProvider(runner=lambda c: proc(1))._pat("demo-owner"))

    def _case_sensitive(self):
        # Emulate a case-sensitive filesystem so the casefold fallback runs on macOS too.
        real = Path.is_file
        return patch.object(Path, "is_file", lambda self: real(self) and self.name in os.listdir(self.parent))

    def test_pat_finds_single_case_variant(self):
        self.token_file("Demo-Owner", "cased-tok")
        with self._case_sensitive():
            self.assertEqual(TokenProvider(runner=lambda c: proc(1))._pat("demo-owner"), "cased-tok")

    def test_pat_ignores_ambiguous_case_variants(self):
        names = [SimpleNamespace(name="Demo-Owner", is_file=lambda: True),
                 SimpleNamespace(name="DEMO-OWNER", is_file=lambda: True)]
        with self._case_sensitive(), patch.object(Path, "iterdir", lambda self: iter(names)):
            self.assertIsNone(TokenProvider(runner=lambda c: proc(1))._pat("demo-owner"))

    def test_gh_uses_per_user_token_command(self):
        cmds = []
        tp = TokenProvider(runner=lambda c: cmds.append(c) or proc(0, " gh-tok \n"))
        self.assertEqual(tp._gh("demo-owner"), "gh-tok")
        self.assertEqual(cmds, [["gh", "auth", "token", "--user", "demo-owner"]])
        self.assertIsNone(TokenProvider(runner=lambda c: proc(1, "x"))._gh("demo-owner"))
        self.assertIsNone(TokenProvider(runner=lambda c: proc(0, "  "))._gh("demo-owner"))
        def boom(c): raise OSError
        self.assertIsNone(TokenProvider(runner=boom)._gh("demo-owner"))

    def test_request_refuses_when_the_credential_kind_changes_after_the_endpoint_was_chosen(self):
        class Flipping:
            def __init__(self):
                self.resolves = 0

            def resolve(self, owner, purpose="repo"):
                self.resolves += 1
                return ("app", "app-tok") if self.resolves == 1 else ("gh", "gh-tok")

            def token(self, owner, purpose="repo"):
                return "tok"

            def kind(self, owner, purpose="repo"):
                return self.resolve(owner, purpose)[0]  # as TokenProvider.kind: the same lookup as resolve

        sent = []
        gh = GH(Flipping(), lambda *a, **k: sent.append(a) or (200, {}, b"{}"))
        # The endpoint is chosen from one lookup (resolve #1); the request then resolves again (resolve #2).
        self.assertEqual(gh._kind("demo-owner"), "app")
        with self.assertRaises(GHError):
            gh.request("demo-owner", "GET", "/installation/repositories", expect_kind="app")
        self.assertEqual(sent, [], "no request is sent to the wrong endpoint for another credential")

    def test_resolve_order(self):
        gh_ok = lambda c: proc(0, "gh-tok")
        gh_no = lambda c: proc(1)
        os.environ["CIPOOL_TOKEN_PAT_OWNER"] = "pat-tok"
        self.assertEqual(TokenProvider(gh_ok, FakeApp()).resolve("pat-owner", "user"), ("pat", "pat-tok"))
        # user purpose prefers the gh CLI token over the App user token
        self.assertEqual(TokenProvider(gh_ok, FakeApp()).resolve("demo-owner", "user"), ("gh", "gh-tok"))
        self.assertEqual(TokenProvider(gh_no, FakeApp()).resolve("demo-owner", "user"), ("app", "app-user-tok"))
        self.assertEqual(TokenProvider(gh_ok, FakeApp()).resolve("demo-owner", "plan"), ("app", "app-user-tok"))
        self.assertEqual(TokenProvider(gh_ok, FakeApp()).resolve("demo-owner", "repo"), ("app", "app-inst-tok"))
        # Installation-scoped calls fail closed if the configured App cannot resolve a token.
        self.assertEqual(TokenProvider(gh_ok, FakeApp(inst=None)).resolve("demo-owner"), ("app-unavailable", None))
        # Explicit user-scoped read/invitation flows preserve their documented gh identity.
        self.assertEqual(TokenProvider(gh_ok, FakeApp(user=None)).resolve("demo-owner", "plan"), ("gh", "gh-tok"))
        self.assertEqual(TokenProvider(gh_ok, FakeApp(user=None)).resolve("demo-owner", "user"), ("gh", "gh-tok"))
        self.assertEqual(TokenProvider(gh_ok, FakeApp(configured=False)).resolve("demo-owner"), ("gh", "gh-tok"))
        # Saved App settings with an unreadable key fail closed for repository work, but not for user-scoped reads.
        self.assertEqual(TokenProvider(gh_ok, FakeApp(configured=False, saved=True)).resolve("demo-owner"),
                         ("app-unavailable", None))
        self.assertEqual(TokenProvider(gh_ok, FakeApp(configured=False, saved=True)).resolve("demo-owner", "user"),
                         ("gh", "gh-tok"))
        self.assertEqual(TokenProvider(gh_no).resolve("demo-owner"), ("none", None))
        tp = TokenProvider(gh_ok)
        self.assertEqual((tp.token("demo-owner"), tp.kind("demo-owner")), ("gh-tok", "gh"))

    def test_app_resolution_failure_blocks_request_time_gh_fallback(self):
        commands, transport = [], Transport()
        provider = TokenProvider(runner=lambda cmd: commands.append(cmd) or proc(0, "gh-token"),
                                 app=FakeApp(inst=None))
        with patch.dict(os.environ, {"CIPOOL_TOKEN_DIR": "/nonexistent-cipool-tokens"}):
            gh = GH(provider, transport)
            for path in ("/repos/demo/repo/actions/variables/CI_RUNNER", "/repos/demo/repo/actions/runners"):
                with self.assertRaises(GHError) as error:
                    gh.request("demo-owner", "GET", path)
                self.assertIn("GitHub App credential unavailable", str(error.exception))
            self.assertEqual(commands, [])
            self.assertEqual(transport.calls, [])


class UrllibTransport(unittest.TestCase):
    def test_connection_refused_is_not_reported_as_a_timeout(self):
        self.assertEqual(gh_mod._transport_failure(ConnectionRefusedError(), time.monotonic() + 10),
                         "GitHub connection failed")
        self.assertEqual(gh_mod._transport_failure(TimeoutError(), time.monotonic() + 10),
                         "GitHub request timed out")
        self.assertEqual(gh_mod._transport_failure(urllib.error.URLError(socket.timeout()),
                                                   time.monotonic() + 10), "GitHub request timed out")

    def test_success_returns_status_headers_body_and_builds_request(self):
        class Resp:
            status, headers = 200, {"ETag": "e1"}
            def read(self): return b'{"ok":1}'
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with patch("cipool.github._api_opener.open", return_value=Resp()) as op:
            out = _urllib_transport("POST", "https://api.example.invalid/x", {"A": "b"}, b"{}")
        self.assertEqual(out, (200, {"ETag": "e1"}, b'{"ok":1}'))
        req = op.call_args.args[0]
        self.assertEqual((req.get_method(), req.full_url, req.data, req.get_header("A")),
                         ("POST", "https://api.example.invalid/x", b"{}", "b"))
        self.assertEqual(op.call_args.kwargs["timeout"], 30)

    def test_http_error_is_returned_not_raised(self):
        err = urllib.error.HTTPError("u", 404, "nf", {"X-Y": "z"}, io.BytesIO(b"nope"))
        with patch("cipool.github._api_opener.open", side_effect=err):
            self.assertEqual(_urllib_transport("GET", "https://api.example.invalid/u", {}, None), (404, {"X-Y": "z"}, b"nope"))

    def test_http_error_without_headers(self):
        err = urllib.error.HTTPError("u", 500, "x", None, io.BytesIO(b""))
        with patch("cipool.github._api_opener.open", side_effect=err):
            self.assertEqual(_urllib_transport("GET", "https://api.example.invalid/u", {}, None), (500, {}, b""))

    def test_truncated_http_error_body_is_marked_incomplete(self):
        class Incomplete(io.BytesIO):
            def read(self, *args, **kwargs):
                raise OSError("connection reset")

        err = urllib.error.HTTPError("u", 403, "forbidden", {}, Incomplete())
        with patch("cipool.github._api_opener.open", side_effect=err):
            self.assertEqual(_urllib_transport("GET", "https://api.example.invalid/u", {}, None), (403, {}, None))

    def test_connection_errors_become_ghError_zero(self):
        for exc in (urllib.error.URLError("dns"), TimeoutError(), OSError("reset")):
            with patch("cipool.github._api_opener.open", side_effect=exc):
                with self.assertRaises(GHError) as c:
                    _urllib_transport("GET", "https://api.example.invalid/u", {}, None)
                expected = "GitHub request timed out" if isinstance(exc, TimeoutError) else "GitHub connection failed"
                self.assertEqual((c.exception.status, str(c.exception)), (0, f"HTTP 0 {expected}"))
                self.assertIsNone(c.exception.__cause__)

    def test_incomplete_http_200_body_is_not_a_successful_token_check(self):
        class Resp:
            status, headers = 200, {}
            def read(self): raise TimeoutError("body timed out")
            def __enter__(self): return self
            def __exit__(self, *args): return False

        for kind in ("pat", "app"):
            with self.subTest(kind=kind):
                gh = GH(StaticTokens(kind=kind), _urllib_transport)
                with patch("cipool.github._api_opener.open", return_value=Resp()):
                    self.assertEqual(gh.check_token("demo-owner"), (0, ""))


class Loopback:
    """A real TCP server on 127.0.0.1 for one connection; `serve(server, conn)` scripts the reply."""

    def __init__(self, test, serve):
        self.test = test
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(0.2)  # before the thread starts, so close() cannot run first
        self.port = self.listener.getsockname()[1]
        self.received = bytearray()
        self.serve = serve
        self.addresses = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", self.port))]
        self.conn = None
        self.closed = False
        self._lock = threading.Lock()
        self.accepted = threading.Event()
        self.first_bytes = threading.Event()
        self.eof = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        # Resolve api.github.com to this listener and skip the TLS layer; the connect worker, deadlines and the
        # http.client/urllib request and response stack are the real client.
        for name, replacement in (("_addresses", lambda conn: self.addresses),
                                  ("_secure", lambda conn, sock, setup: sock)):
            patcher = patch.object(gh_mod._DeadlineConnection, name, replacement)
            patcher.start()
            test.addCleanup(patcher.stop)
        # unittest cleanups run in reverse order. Stop the server before restoring its resolver/TLS patches.
        test.addCleanup(self.close)

    def _run(self):
        while True:
            with self._lock:
                if self.closed:
                    return
            try:
                conn, _ = self.listener.accept()
                break
            except socket.timeout:
                continue
            except OSError:
                return
        with conn:
            with self._lock:
                if self.closed:
                    return
                conn.settimeout(10)
                self.conn = conn
                self.accepted.set()
            try:
                self.serve(self, conn)
            except OSError:
                pass

    def request(self, conn):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        match = re.search(rb"(?im)^content-length:\s*(\d+)", head)
        while match and len(body) < int(match.group(1)):
            chunk = conn.recv(65536)
            if not chunk:
                break
            body += chunk
        self.received += data[:len(head) + 4] + body if data else b""
        return head

    def drain(self, conn):
        while chunk := conn.recv(65536):
            self.received += chunk
            self.first_bytes.set()
        self.eof.set()

    def close(self):
        with self._lock:
            if self.closed:
                return
            self.closed = True
            conn = self.conn
        # Closing a listening socket from another thread does not wake accept() on every platform. Make one local
        # connection first; _run sees self.closed and closes it without calling the scripted handler.
        try:
            wake = socket.create_connection(("127.0.0.1", self.port), timeout=0.2)
            wake.close()
        except OSError:
            pass
        try:
            self.listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.listener.close()
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        self.thread.join(2)
        self.test.assertFalse(self.thread.is_alive(), "loopback server thread did not stop")


def reply(status, body=b"", headers=()):
    lines = [f"HTTP/1.1 {status} X", *headers, "Connection: close"]
    if not any(h.lower().startswith("transfer-encoding") for h in headers):
        lines.append(f"Content-Length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


class DeadlineTransport(unittest.TestCase):
    """REAL sockets on loopback and the real http.client/urllib stack; only the TLS connect target is replaced."""

    SECRET = b"secret-body-from-github"

    def setUp(self):
        # Only the loopback listener is reachable: a test that forgot it fails instead of resolving api.github.com.
        proxy_patcher = patch.object(gh_mod.urllib.request, "getproxies", return_value={})
        proxy_patcher.start()
        self.addCleanup(proxy_patcher.stop)
        for target, name in ((gh_mod.http.client.HTTPSConnection, "connect"),
                             (gh_mod._DeadlineConnection, "_addresses"), (gh_mod._DeadlineConnection, "_secure")):
            patcher = patch.object(target, name, side_effect=AssertionError("network access in a loopback test"))
            patcher.start()
            self.addCleanup(patcher.stop)

    def gh(self):
        return GH(StaticTokens())

    def serve(self, serve):
        return Loopback(self, serve)

    def assert_received_through_eof(self, server, expected):
        self.assertTrue(server.accepted.wait(2), "the loopback server did not accept the connection")
        self.assertTrue(server.eof.wait(2), "the loopback server did not read through EOF")
        self.assertEqual(bytes(server.received), expected)

    def test_loopback_drain_records_sent_bytes(self):
        server = self.serve(Loopback.drain)
        payload = b"loopback drain control"
        with socket.create_connection(("127.0.0.1", server.port), timeout=2) as client:
            client.sendall(payload)
        self.assert_received_through_eof(server, payload)

    def test_content_length_response_is_read_to_the_end(self):
        server = self.serve(lambda s, c: (s.request(c), c.sendall(reply(200, b'{"login": "u", "id": 7}'))))
        status, data = self.gh().request("o", "GET", "/users/u", deadline=time.monotonic() + 10)
        self.assertEqual((status, data), (200, {"login": "u", "id": 7}))
        self.assertTrue(server.received.startswith(b"GET /users/u HTTP/1.1"))

    def test_chunked_response(self):
        body = b'5\r\n{"id"\r\n4\r\n: 9}\r\n0\r\n\r\n'
        self.serve(lambda s, c: (s.request(c), c.sendall(reply(201, body, ["Transfer-Encoding: chunked"]))))
        status, data = self.gh().invite_collaborator("o", "o/r", "u", "push", allow=lambda: True,
                                                     deadline=time.monotonic() + 40)
        self.assertEqual((status, data), (201, {"id": 9}))

    def test_oversized_responses_are_rejected_before_json_parsing(self):
        with patch.object(gh_mod, "_MAX_RESPONSE_BYTES", 16):
            for headers, body in ((["Content-Length: 17"], b"x" * 17),
                                  (["Transfer-Encoding: chunked"], b"11\r\n" + b"x" * 17 + b"\r\n0\r\n\r\n")):
                with self.subTest(headers=headers):
                    self.serve(lambda s, c, headers=headers, body=body:
                               (s.request(c), c.sendall(reply(201, body, headers))))
                    with self.assertRaises(GHError) as caught:
                        self.gh().invite_collaborator("o", "o/r", "u", "push", allow=lambda: True,
                                                      deadline=time.monotonic() + 40)
                    self.assertEqual((caught.exception.status, str(caught.exception)),
                                     (201, "HTTP 201 GitHub response was incomplete"))

    def test_http_errors_keep_status_and_hide_the_body(self):
        self.serve(lambda s, c: (s.request(c), c.sendall(reply(404, self.SECRET, ["X-RateLimit-Remaining: 7"]))))
        gh = self.gh()
        with self.assertRaises(GHError) as caught:
            gh.collaborator_permission("o", "o/r", "u", deadline=time.monotonic() + 10)
        self.assertEqual((caught.exception.status, str(caught.exception)), (404, "HTTP 404"))
        self.assertEqual(gh.rate["o"]["remaining"], 7)
        self.serve(lambda s, c: (s.request(c), c.sendall(reply(422, self.SECRET))))
        with self.assertRaises(GHError) as caught:
            gh.invite_collaborator("o", "o/r", "u", "push", allow=lambda: True, deadline=time.monotonic() + 40)
        self.assertEqual((caught.exception.status, str(caught.exception)), (422, "HTTP 422"))

    def test_truncated_and_malformed_bodies_keep_response_status(self):
        for status, raw in (
                (201, b"HTTP/1.1 201 X\r\nContent-Length: 100\r\n\r\n" + self.SECRET),
                (201, b"HTTP/1.1 201 X\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n" + self.SECRET),
                (201, b"HTTP/1.1 201 X\r\nTransfer-Encoding: chunked\r\n\r\n40\r\n" + self.SECRET),
                (404, b"HTTP/1.1 404 X\r\nContent-Length: 100\r\n\r\n" + self.SECRET)):
            with self.subTest(raw=raw[:40]):
                self.serve(lambda s, c, raw=raw: (s.request(c), c.sendall(raw)))
                with self.assertRaises(GHError) as caught:
                    self.gh().invite_collaborator("o", "o/r", "u", "push", allow=lambda: True,
                                                  deadline=time.monotonic() + 40)
                self.assertEqual(caught.exception.status, status)
                self.assertNotIn("secret", str(caught.exception))
                self.assertIsNone(caught.exception.__cause__)

    def test_slow_headers_end_at_the_absolute_deadline(self):
        request_received = threading.Event()

        def trickle(server, conn):
            server.request(conn)
            request_received.set()
            for byte in reply(200, b"{}"):
                conn.sendall(bytes([byte]))
                time.sleep(0.1)
        server = self.serve(trickle)
        started = time.monotonic()
        with self.assertRaisesRegex(GHError, "timed out") as caught:
            self.gh().request("o", "GET", "/user", deadline=started + 0.6)
        self.assertEqual(caught.exception.status, 0)
        self.assertLess(time.monotonic() - started, 2)
        self.assertTrue(request_received.is_set())
        self.assertIn(b"GET /user", server.received)

    def test_write_timeout_after_transmission_is_unconfirmed_status_zero(self):
        sent = threading.Event()
        self.serve(lambda s, c: (s.request(c), sent.set(), time.sleep(2)))
        with patch.multiple(gh_mod, REQUEST_TIMEOUT_SECONDS=0.5, GATED_SEND_SECONDS=0.05):
            started = time.monotonic()
            with self.assertRaises(GHError) as caught:
                self.gh().invite_collaborator("o", "o/r", "u", "push", allow=lambda: True, deadline=started + 0.8)
        self.assertTrue(sent.is_set(), "the PUT was transmitted")
        self.assertEqual(caught.exception.status, 0)
        self.assertNotIsInstance(caught.exception, gh_mod.NotSent)  # sent, so unconfirmed rather than not sent
        self.assertLess(time.monotonic() - started, 1.5)

    MARGIN = 0.15  # scheduling slack allowed past a deadline

    def join_connect_workers(self):
        """Wait for abandoned connection setups to end, so a late connect or send would already have happened."""
        for thread in threading.enumerate():
            if thread.name == "cipool-github-connect":
                thread.join(5)
                self.assertFalse(thread.is_alive(), "a connection setup worker outlived its request")

    def slow_resolver(self, server, seconds):
        def addresses(conn):
            time.sleep(seconds)
            return server.addresses
        return patch.object(gh_mod._DeadlineConnection, "_addresses", addresses)

    def test_connect_abandons_setup_when_wait_is_interrupted(self):
        conn = gh_mod._DeadlineConnection("example.invalid", deadline=time.monotonic() + 10,
                                          before_send=None, cap=1024)
        self.addCleanup(conn.close)
        with patch.object(gh_mod, "_Setup") as setup_class:
            setup = setup_class.return_value
            setup.wait.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                conn.connect()
        setup.abandon.assert_called_once_with()
        self.assertIsNone(conn._setup)

    def test_slow_connect_leaves_no_time_for_the_response_so_put_is_not_sent(self):
        server = self.serve(Loopback.drain)
        resolving, release_resolver = threading.Event(), threading.Event()

        def stalled_resolver(conn):
            resolving.set()
            release_resolver.wait(5)
            return server.addresses

        with patch.multiple(gh_mod, REQUEST_TIMEOUT_SECONDS=1.0, GATED_SEND_SECONDS=0.1), \
                patch.object(gh_mod._DeadlineConnection, "_addresses", stalled_resolver), \
                patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected TCP connect")) as connect:
            try:
                started = time.monotonic()
                with self.assertRaises(WriteRefused):
                    self.gh().invite_collaborator("o", "o/r", "u", "push", allow=lambda: True, deadline=started + 1.4)
                # Reserve 1 second to respond and 0.1 seconds to transmit.
                self.assertLess(time.monotonic() - started, 0.3 + self.MARGIN)
            finally:
                release_resolver.set()
                self.join_connect_workers()
            self.assertTrue(resolving.is_set(), "the connection worker did not reach the resolver")
            connect.assert_not_called()
        self.assertEqual(bytes(server.received), b"")

    def test_send_check_after_connection_setup_refuses_late_put(self):
        server = self.serve(Loopback.drain)
        answers = iter([True, False])
        with self.assertRaises(WriteRefused):
            self.gh().invite_collaborator("o", "o/r", "u", "push", allow=lambda: next(answers),
                                          deadline=time.monotonic() + 40)
        self.assert_received_through_eof(server, b"")

    def test_slow_connect_for_a_read_ends_at_the_deadline(self):
        server = self.serve(Loopback.drain)
        try:
            with self.slow_resolver(server, 0.5):
                started = time.monotonic()
                with self.assertRaisesRegex(GHError, "timed out"):
                    self.gh().request("o", "GET", "/user", deadline=started + 0.3)
                self.assertLess(time.monotonic() - started, 0.3 + self.MARGIN)
                self.join_connect_workers()
        finally:
            server.close()
        self.assertEqual(bytes(server.received), b"")

    def test_stalled_resolver_returns_by_the_deadline_and_never_sends_later(self):
        # Codex on the Opus change: a 0.1-second deadline took 0.415 seconds, because the resolver, each address
        # attempt and the TLS handshake each had their own timeout. A resolver that never returns in time must not
        # hold the request, and the abandoned setup must not send anything once the resolver does return.
        server = self.serve(Loopback.drain)
        release, gate = threading.Event(), threading.Lock()
        held_during_setup = []

        def release_resolver():
            release.set()
            self.join_connect_workers()
        self.addCleanup(release_resolver)

        @contextlib.contextmanager
        def admit():
            with gate:
                yield True

        def stalled(conn):
            held_during_setup.append(gate.locked())
            release.wait(10)
            return server.addresses
        with patch.object(gh_mod._DeadlineConnection, "_addresses", stalled):
            started = time.monotonic()
            with self.assertRaisesRegex(GHError, "timed out"):
                self.gh().request("o", "GET", "/user", deadline=started + 0.1)
            self.assertLess(time.monotonic() - started, 0.1 + self.MARGIN)
            with patch.multiple(gh_mod, REQUEST_TIMEOUT_SECONDS=0.5, GATED_SEND_SECONDS=0.05):
                # The write keeps 0.55 seconds for transmission and the response. Leave its setup a window wide
                # enough that a slow test runner still reaches the resolver before the write is refused.
                setup = 0.3
                started = time.monotonic()
                with self.assertRaises(WriteRefused):
                    self.gh().invite_collaborator("o", "o/r", "u", "push", gate=admit,
                                                  deadline=started + gh_mod.write_budget_seconds() + setup)
                self.assertLess(time.monotonic() - started, setup + self.MARGIN)
            release.set()
            self.join_connect_workers()
        server.close()
        self.assertEqual(held_during_setup, [False, False], "the send gate was held during connection setup")
        self.assertEqual(bytes(server.received), b"", "an abandoned connection setup sent bytes")

    def test_setup_limit_refuses_new_workers_until_abandoned_workers_finish(self):
        release = threading.Event()
        resolved = threading.Semaphore(0)

        def stalled(conn):
            resolved.release()
            release.wait(10)
            return []

        def connect(*, write=False):
            budget = gh_mod.write_budget_seconds() if write else 0
            return gh_mod._DeadlineConnection("example.invalid", deadline=time.monotonic() + budget + 0.1,
                                              before_send=(lambda: True) if write else None, cap=1024)

        with patch.object(gh_mod._DeadlineConnection, "_addresses", stalled):
            try:
                for _ in range(gh_mod._MAX_SETUP_WORKERS):
                    with self.assertRaises(TimeoutError):
                        connect().connect()
                with self.assertRaisesRegex(GHError, "busy; retry"):
                    connect().connect()
                with self.assertRaisesRegex(gh_mod.NotSent, "busy; retry"):
                    connect(write=True).connect()
                for _ in range(gh_mod._MAX_SETUP_WORKERS):
                    self.assertTrue(resolved.acquire(timeout=2), "setup worker never entered its resolver")
            finally:
                release.set()
                self.join_connect_workers()
            with self.assertRaisesRegex(gh_mod.NotSent, "connection failed") as failure:
                connect().connect()
            self.assertRegex(str(failure.exception.__cause__), "has no address")
            self.join_connect_workers()

    def test_stalled_tls_handshake_after_a_slow_resolver_ends_at_the_deadline(self):
        server = self.serve(Loopback.drain)  # accepts TCP and never answers the TLS ClientHello
        try:
            with self.slow_resolver(server, 0.15), patch.object(gh_mod._DeadlineConnection, "_secure", REAL_SECURE):
                started = time.monotonic()
                with self.assertRaisesRegex(GHError, "timed out"):
                    self.gh().request("o", "GET", "/user", deadline=started + 0.6)
                self.assertLess(time.monotonic() - started, 0.6 + self.MARGIN)
                self.assertTrue(server.accepted.wait(2), "the TLS client never connected to the stalled server")
                self.assertTrue(server.eof.wait(2), "the handshake socket was left open")
                self.join_connect_workers()
        finally:
            server.close()
        self.assertNotIn(b"GET /user", bytes(server.received))

    def test_close_stops_an_established_socket_during_setup(self):
        server = self.serve(Loopback.drain)
        conn = gh_mod._DeadlineConnection("api.github.com", deadline=time.monotonic() + 40, before_send=None, cap=30)
        failed = []

        def connect():
            try:
                conn.connect()
            except Exception as error:
                failed.append(error)
        worker = threading.Thread(target=connect)
        try:
            with patch.object(gh_mod._DeadlineConnection, "_secure", REAL_SECURE):
                worker.start()
                self.assertTrue(server.first_bytes.wait(5), "the silent server did not receive the TLS handshake")
                started = time.monotonic()
                conn.close()
                worker.join(2)
                self.assertTrue(server.eof.wait(2), "the established socket was left open")
        finally:
            conn.close()
            worker.join(2)
            server.close()
        self.assertFalse(worker.is_alive(), "close() did not interrupt the connection setup")
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(len(failed), 1)
        self.assertIsInstance(failed[0], gh_mod.NotSent)  # setup failed before any request byte was sent
        self.assertIsInstance(failed[0].__cause__, OSError)
        self.join_connect_workers()

    def test_drain_beginning_after_the_send_check_waits_for_the_whole_put(self):
        # Codex on the Opus change: the drain lock was released after the final check and before the PUT was sent, so
        # a drain could complete in between and the PUT still went out afterwards. Pause just before the first request
        # byte, start a drain there, and record what had been transmitted when the drain completed.
        server = self.serve(lambda s, c: (s.request(c), c.sendall(reply(201, b'{"id": 5}'))))
        gate, draining = threading.Lock(), threading.Event()
        drain_started = threading.Event()
        sent, at_drain, drainers = bytearray(), [], []

        @contextlib.contextmanager
        def admit():
            with gate:
                yield not draining.is_set()

        def begin_drain():  # Engine.begin_drain
            drain_started.set()
            with gate:
                draining.set()
                at_drain.append(bytes(sent))

        self_test = self

        class Recording:
            def __init__(self, sock):
                self._sock = sock

            def __getattr__(self, name):
                return getattr(self._sock, name)

            def sendall(self, data):
                if not drainers:
                    drainers.append(threading.Thread(target=begin_drain))
                    drainers[0].start()
                    self_test.assertTrue(drain_started.wait(2))
                    drainers[0].join(0.3)  # long enough for a drain that is not held off to complete
                self._sock.sendall(data)
                sent.extend(data)
        with patch.object(gh_mod._DeadlineConnection, "_secure", lambda conn, sock, setup: Recording(sock)):
            status, data = self.gh().invite_collaborator("o", "o/r", "u", "push", gate=admit,
                                                         deadline=time.monotonic() + 40)
        drainers[0].join(5)
        self.assertEqual((status, data), (201, {"id": 5}))
        self.assertTrue(bytes(sent).startswith(b"PUT /repos/o/r/collaborators/u HTTP/1.1"))
        self.assertTrue(bytes(sent).endswith(b'{"permission": "push"}'))
        self.assertEqual(at_drain, [bytes(sent)], "request bytes were sent after the drain completed")
        server.close()
        self.assertEqual(bytes(server.received), bytes(sent))

    def test_send_gate_is_released_on_every_outcome_and_free_while_the_response_is_read(self):
        gate = threading.Lock()
        gate_released = threading.Event()
        free_while_waiting = []

        def admit_with(answer):
            @contextlib.contextmanager
            def admit():
                try:
                    with gate:
                        gate_released.clear()
                        yield answer
                finally:
                    gate_released.set()
            return admit

        def answer_after_checking_the_gate(server, conn, reply_bytes):
            server.request(conn)
            free_while_waiting.append(gate_released.wait(1))
            if reply_bytes is None:
                server.drain(conn)  # keep the connection open without sending a response
            else:
                conn.sendall(reply_bytes)

        class Failing:
            def __init__(self, sock):
                self._sock = sock

            def __getattr__(self, name):
                return getattr(self._sock, name)

            def sendall(self, data):
                raise ConnectionResetError("simulated send failure")

        invite = self.gh().invite_collaborator
        with self.subTest("sent and answered"):
            self.serve(lambda s, c: answer_after_checking_the_gate(s, c, reply(201, b'{"id": 1}')))
            self.assertEqual(invite("o", "o/r", "u", "push", gate=admit_with(True), deadline=time.monotonic() + 40),
                             (201, {"id": 1}))
            self.assertFalse(gate.locked())

        with self.subTest("refused"):
            server = self.serve(Loopback.drain)
            with self.assertRaises(WriteRefused):
                invite("o", "o/r", "u", "push", gate=admit_with(False), deadline=time.monotonic() + 40)
            self.assertFalse(gate.locked())
            self.assert_received_through_eof(server, b"")
        with self.subTest("socket error while sending"):
            self.serve(Loopback.drain)
            with patch.object(gh_mod._DeadlineConnection, "_secure", lambda conn, sock, setup: Failing(sock)):
                with self.assertRaises(GHError) as caught:
                    invite("o", "o/r", "u", "push", gate=admit_with(True), deadline=time.monotonic() + 40)
            self.assertEqual(caught.exception.status, 0)
            self.assertFalse(gate.locked())
        with self.subTest("timed out waiting for the response"):
            gate_released.clear()
            server = self.serve(lambda s, c: answer_after_checking_the_gate(s, c, None))
            with patch.multiple(gh_mod, REQUEST_TIMEOUT_SECONDS=0.5, GATED_SEND_SECONDS=0.05):
                with self.assertRaises(GHError) as caught:
                    invite("o", "o/r", "u", "push", gate=admit_with(True), deadline=time.monotonic() + 0.8)
            self.assertEqual(caught.exception.status, 0)
            self.assertNotIsInstance(caught.exception, gh_mod.NotSent)  # sent, so unconfirmed rather than not sent
            self.assertFalse(gate.locked())
            self.assertTrue(server.eof.wait(2), "the timed-out connection was left open")
        self.assertEqual(free_while_waiting, [True, True], "the send gate was held while the response was read")

    def test_full_transmission_allowance_preserves_response_reserve(self):
        now = [0]
        response_timeouts = []

        class TimedSocket:
            def settimeout(self, timeout):
                self.timeout = timeout

            def sendall(self, data):
                now[0] += self.timeout

            def makefile(self, *args, **kwargs):
                sock = self

                class SlowResponse(io.BytesIO):
                    def readinto(self, buffer):
                        response_timeouts.append(sock.timeout)
                        now[0] = 74.9
                        return super().readinto(buffer)

                return SlowResponse(reply(201, b'{"id": 5}'))

            def close(self):
                pass

        @contextlib.contextmanager
        def gate(admitted_at):
            now[0] = admitted_at
            yield True

        with patch.object(gh_mod.time, "monotonic", side_effect=lambda: now[0]):
            for admitted_at in (41, 40):
                with self.subTest(admitted_at=admitted_at):
                    now[0] = 0
                    conn = gh_mod._DeadlineConnection("api.github.com", deadline=75, before_send=None,
                                                      cap=30, send_gate=lambda: gate(admitted_at))
                    conn.sock = TimedSocket()
                    if admitted_at == 41:
                        with self.assertRaises(WriteRefused):
                            conn.request("PUT", "/repo")
                        self.assertEqual(now[0], 41)
                    else:
                        conn.request("PUT", "/repo")
                        self.assertEqual(now[0], 45)
                        self.assertEqual(75 - now[0], 30)
                        response = conn.getresponse()
                        self.assertEqual((response.status, response.read()), (201, b'{"id": 5}'))
                        self.assertEqual(now[0], 74.9)
                        self.assertEqual(response_timeouts, [30])

    def test_send_gate_timeout_is_shared_by_headers_and_body(self):
        class RecordingSocket:
            def __init__(self):
                self.timeouts = []
                self.sent = []

            def settimeout(self, timeout):
                self.timeouts.append(timeout)

            def sendall(self, data):
                self.sent.append(data)

        conn = gh_mod._DeadlineConnection("api.github.com", deadline=110.0, before_send=None,
                                          cap=30.0, send_gate=lambda: contextlib.nullcontext(True))
        conn._writes = True
        conn._admitted = True
        conn._gated_deadline = 105.0
        sock = RecordingSocket()
        conn.sock = sock
        with patch.object(gh_mod.time, "monotonic", side_effect=[100.0, 104.9]):
            conn.send(b"headers")
            conn.send(b"body")
        self.assertEqual(sock.timeouts[0], 5.0)
        self.assertAlmostEqual(sock.timeouts[1], 0.1)
        self.assertEqual(sock.sent, [b"headers", b"body"])

    def test_redirect_off_the_api_origin_is_refused(self):
        self.serve(lambda s, c: (s.request(c), c.sendall(reply(302, b"", ["Location: http://127.0.0.1:9/steal"]))))
        with self.assertRaisesRegex(GHError, "invalid GitHub API URL"):
            self.gh().request("o", "GET", "/user", deadline=time.monotonic() + 10)


class Request(unittest.TestCase):
    def setUp(self):
        p = patch.object(gh_mod.time, "time", return_value=1000.0)
        self.clock = p.start(); self.addCleanup(p.stop)

    def test_headers_url_and_body(self):
        t = Transport().push(201, {"id": 7})
        tokens = StaticTokens()
        gh = GH(tokens, t)
        self.assertEqual(gh.request("demo-owner", "POST", "/repos/a/b", {"k": "v"}, purpose="plan"), (201, {"id": 7}))
        c = t.calls[0]
        self.assertEqual((c.method, c.url, c.body), ("POST", "https://api.github.com/repos/a/b", {"k": "v"}))
        self.assertEqual(c.headers, {"Authorization": "Bearer tok-synthetic", "Accept": "application/vnd.github+json",
                                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "cipool",
                                     "Content-Type": "application/json"})
        self.assertEqual(tokens.asked, [("demo-owner", "plan")])

    def test_absolute_url_kept_and_empty_body_is_none(self):
        t = Transport().push(204)
        self.assertEqual(GH(StaticTokens(), t).request("o", "DELETE", "https://api.github.com/abs"), (204, None))
        self.assertEqual(t.calls[0].url, "https://api.github.com/abs")
        self.assertNotIn("Content-Type", t.calls[0].headers)

    def test_api_origin_checked_before_credential_lookup(self):
        tokens = StaticTokens()
        transport = Transport()
        gh = GH(tokens, transport)
        for url in ("https://api.example.invalid/u", "http://api.github.com/u", "//api.example.invalid/u"):
            with self.subTest(url=url), self.assertRaisesRegex(GHError, "invalid GitHub API URL"):
                gh.request("demo-owner", "GET", url)
        self.assertEqual(tokens.asked, [])
        self.assertEqual(transport.calls, [])

    def test_redirects_stay_on_the_api_origin(self):
        handler = gh_mod._ApiRedirect()
        request = urllib.request.Request(gh_mod.API + "/original")
        result = handler.redirect_request(request, None, 302, "", {}, gh_mod.API + "/moved")
        self.assertEqual(result.full_url, gh_mod.API + "/moved")
        with self.assertRaisesRegex(GHError, "invalid GitHub API URL"):
            handler.redirect_request(request, None, 302, "", {}, "https://api.example.invalid/moved")

    def test_missing_credential(self):
        t = Transport()
        with self.assertRaises(GHError) as c:
            GH(StaticTokens(token=None), t).request("o", "GET", "/x")
        self.assertEqual((c.exception.status, str(c.exception)), (0, "HTTP 0 credential unavailable"))
        self.assertEqual(t.calls, [])

    def test_rate_headers_recorded(self):
        t = Transport().push(200, {}, {"X-RateLimit-Remaining": "42", "X-RateLimit-Reset": "2000"})
        gh = GH(StaticTokens(), t)
        gh.request("o", "GET", "/x")
        self.assertEqual(gh.rate["o"], {"remaining": 42, "reset": 2000})
        t.push(200, {}, {"x-ratelimit-remaining": "5"})
        gh.request("o", "GET", "/x")
        self.assertEqual(gh.rate["o"], {"remaining": 5, "reset": 0})

    def test_429_without_headers_backs_off_60s_per_token(self):
        t = Transport().push(429, {})
        gh = GH(PurposeTokens(), t)
        with self.assertRaises(RateLimited) as c:  # callers treat a live limit as a wait, not a failure
            gh.request("o", "GET", "/x")
        self.assertEqual(c.exception.status, 429)
        self.assertEqual(gh.backoff_until[gh.bucket("o")], 1060.0)
        with self.assertRaises(RateLimited) as c:
            gh.request("o", "GET", "/x")
        self.assertEqual(str(c.exception), "HTTP 429 rate-limit backoff")
        self.assertEqual(len(t.calls), 1)
        # A different token for the same owner is unaffected
        t.push(200, {"a": 1})
        self.assertEqual(gh.request("o", "GET", "/x", purpose="plan"), (200, {"a": 1}))
        self.clock.return_value = 1061.0
        t.push(200, {"b": 2})
        self.assertEqual(gh.request("o", "GET", "/x")[1], {"b": 2})

    def test_403_retry_after_and_exhausted_reset(self):
        t = Transport().push(403, {}, {"Retry-After": "5"})
        gh = GH(StaticTokens(), t)
        with self.assertRaises(RateLimited):
            gh.request("o", "GET", "/x")
        self.assertEqual(gh.backoff_until[gh.bucket("o")], 1005.0)
        t.push(403, {}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "5000"})
        gh.backoff_until.clear()
        with self.assertRaises(RateLimited):
            gh.request("o", "GET", "/x")
        self.assertEqual(gh.backoff_until[gh.bucket("o")], 5000.0)

    def test_secondary_limit_403_without_retry_after_waits_a_minute(self):
        t = Transport().push(403, {"message": "You have exceeded a secondary rate limit."},
                             {"X-RateLimit-Remaining": "4000"})
        gh = GH(StaticTokens(), t)
        with self.assertRaises(RateLimited):
            gh.request("o", "GET", "/runs", backoff="ledger")
        self.assertEqual(gh.backoff_until[gh.bucket("o")], 1060.0)
        with self.assertRaises(RateLimited):
            gh.request("o", "GET", "/runs", backoff="ledger")
        self.assertEqual(len(t.calls), 1)

    def test_truncated_403_body_uses_conservative_backoff(self):
        class Incomplete(io.BytesIO):
            def read(self, *args, **kwargs):
                raise OSError("connection reset")

        err = urllib.error.HTTPError("u", 403, "forbidden", {}, Incomplete())
        gh = GH(StaticTokens(), _urllib_transport)
        with patch("cipool.github._api_opener.open", side_effect=err), \
                patch("cipool.github.time.time", return_value=1000.0):
            with self.assertRaises(RateLimited):
                gh.request("o", "GET", "/runs", backoff="ledger")
        self.assertEqual(gh.backoff_until[gh.bucket("o")], 1060.0)

    def test_exhausted_primary_limit_pauses_every_caller_of_the_token(self):
        for tokens, shared in ((PurposeTokens(), False), (StaticTokens(), True)):  # App tokens vs one PAT
            with self.subTest(shared_token=shared):
                self.clock.return_value = 1000.0
                t = Transport().push(403, {}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "5000"})
                gh = GH(tokens, t)
                with self.assertRaises(RateLimited):
                    gh.request("o", "GET", "/runs", backoff="ledger")
                with self.assertRaises(RateLimited) as c:
                    gh.request("o", "GET", "/variables")  # routing shares the exhausted limit
                self.assertEqual(str(c.exception), "HTTP 429 rate-limit backoff")
                if shared:
                    with self.assertRaises(RateLimited):
                        gh.request("o", "GET", "/usage", purpose="plan")  # billing uses the same PAT
                else:
                    t.push(200, {"a": 1})
                    self.assertEqual(gh.request("o", "GET", "/usage", purpose="plan"), (200, {"a": 1}))
                self.assertEqual(len(t.calls), 1 if shared else 2)
                self.clock.return_value = 5001.0
                t.push(200, {"b": 2})
                self.assertEqual(gh.request("o", "GET", "/variables")[1], {"b": 2})

    def test_secondary_limit_on_ledger_reads_pauses_every_caller_of_the_token(self):
        t = Transport().push(429, {}, {"Retry-After": "60", "X-RateLimit-Remaining": "4000"})
        gh = GH(PurposeTokens(), t)
        with self.assertRaises(RateLimited):
            gh.request("o", "GET", "/runs", backoff="ledger")
        with self.assertRaises(RateLimited):
            gh.request("o", "GET", "/variables")  # sending while limited risks banning the integration
        self.assertEqual(len(t.calls), 1)
        t.push(200, {"a": 1})
        self.assertEqual(gh.request("o", "GET", "/usage", purpose="plan"), (200, {"a": 1}))  # another token
        self.clock.return_value = 1061.0
        t.push(200, {"b": 2})
        self.assertEqual(gh.request("o", "GET", "/variables")[1], {"b": 2})

    def test_app_token_rotation_keeps_the_installation_pause_and_headroom(self):
        provider = TokenProvider(runner=lambda cmd: proc(1), app=FakeApp(inst="inst-token-a", user="user-token-a"))
        with patch.dict(os.environ, {"CIPOOL_TOKEN_DIR": "/nonexistent-cipool-tokens"}):
            t = Transport().push(429, {}, {"Retry-After": "60"})
            gh = GH(provider, t)
            with self.assertRaises(RateLimited):
                gh.request("o", "GET", "/runs", backoff="ledger")
            provider.app._inst = "inst-token-b"  # GitHub App installation tokens are reissued about hourly
            with self.assertRaises(RateLimited):
                gh.request("o", "GET", "/variables")
            self.assertEqual(len(t.calls), 1, "GitHub limits the installation, not the token")
            t.push(200, {"u": 1})
            self.assertEqual(gh.request("o", "GET", "/usage", purpose="plan")[1], {"u": 1})  # user limit is separate
            self.assertNotEqual(gh.bucket("o", "plan"), gh.bucket("o"))

            self.clock.return_value = 1061.0
            t.push(200, {}, {"X-RateLimit-Remaining": "100", "X-RateLimit-Limit": "5000", "X-RateLimit-Reset": "4600"})
            gh.request("o", "GET", "/variables")
            provider.app._inst = "inst-token-c"
            with self.assertRaises(RateLimited) as c:
                gh.request("o", "GET", "/runs", backoff="ledger")
            self.assertEqual(str(c.exception), "HTTP 429 rate-limit headroom kept for routing")
            self.assertEqual(len(t.calls), 3)
            self.assertNotIn("inst-token", repr(gh.limits) + repr(gh.backoff_until))

    def test_shared_pat_keeps_one_bucket_for_every_purpose(self):
        with patch.dict(os.environ, {_env_key("o"): "pat-synthetic"}):
            provider = TokenProvider(runner=lambda cmd: proc(1), app=FakeApp())
            gh = GH(provider, Transport())
            self.assertEqual(gh.bucket("o"), gh.bucket("o", "plan"))
            self.assertNotIn("pat-synthetic", repr(gh.bucket("o")))

    def test_bucket_is_a_digest_and_none_without_a_token(self):
        gh = GH(StaticTokens(token="tok-secret-value"), Transport())
        self.assertNotIn("tok-secret-value", repr(gh.bucket("o")))
        self.assertIsNone(GH(StaticTokens(token=None), Transport()).bucket("o"))

    def test_ledger_reads_leave_headroom_for_routing(self):
        t = Transport().push(200, {"a": 1}, {"X-RateLimit-Remaining": "999", "X-RateLimit-Limit": "5000",
                                             "X-RateLimit-Reset": "4600"})
        gh = GH(StaticTokens(), t)
        gh.request("o", "GET", "/variables")
        with self.assertRaises(RateLimited) as c:
            gh.request("o", "GET", "/runs", backoff="ledger")
        self.assertEqual(str(c.exception), "HTTP 429 rate-limit headroom kept for routing")
        self.assertEqual(len(t.calls), 1)
        t.push(200, {"b": 2}, {"X-RateLimit-Remaining": "998", "X-RateLimit-Limit": "5000",
                               "X-RateLimit-Reset": "4600"})
        self.assertEqual(gh.request("o", "GET", "/variables")[1], {"b": 2})  # routing still has headroom
        with self.assertRaises(RateLimited):
            gh.request("o", "GET", "/runs", backoff="ledger")  # still under the headroom in the same window
        self.assertEqual(len(t.calls), 2, "no ledger read is sent before the reset")
        self.clock.return_value = 4601.0  # the hourly window reset
        t.push(200, {"c": 3})
        self.assertEqual(gh.request("o", "GET", "/runs", backoff="ledger")[1], {"c": 3})

    def test_malformed_rate_headers_do_not_break_requests(self):
        t = Transport().push(429, {}, {"Retry-After": "soon", "X-RateLimit-Remaining": "many",
                                       "X-RateLimit-Reset": "nan"})
        gh = GH(StaticTokens(), t)
        with self.assertRaises(GHError):
            gh.request("o", "GET", "/x")
        self.assertEqual(gh.backoff_until[gh.bucket("o")], 1060.0)
        self.assertEqual(gh.rate["o"], {"remaining": 0, "reset": 0})

    def test_plain_403_does_not_back_off(self):
        t = Transport().push(403, {}, {"X-RateLimit-Remaining": "10"})
        gh = GH(StaticTokens(), t)
        with self.assertRaises(GHError) as c:
            gh.request("o", "GET", "/x")
        self.assertEqual(str(c.exception), "HTTP 403")
        self.assertEqual(gh.backoff_until, {})

    def test_etag_cache_and_304(self):
        t = Transport().push(200, {"v": 1}, {"ETag": '"e1"'}).push(304, raw=b"")
        gh = GH(StaticTokens(), t)
        self.assertEqual(gh.request("o", "GET", "/x", use_etag=True), (200, {"v": 1}))
        self.assertEqual(gh.request("o", "GET", "/x", use_etag=True), (304, {"v": 1}))
        self.assertNotIn("If-None-Match", t.calls[0].headers)
        self.assertEqual(t.calls[1].headers["If-None-Match"], '"e1"')

    def test_no_etag_stored_without_flag_or_header(self):
        t = Transport().push(200, {}, {"ETag": "e"}).push(200, {})
        gh = GH(StaticTokens(), t)
        gh.request("o", "GET", "/x")
        gh.request("o", "GET", "/y", use_etag=True)
        self.assertEqual(gh.etags, {})

    def test_304_without_cache_returns_empty_body(self):
        gh = GH(StaticTokens(), Transport().push(304, raw=b""))
        self.assertEqual(gh.request("o", "GET", "/x", use_etag=True), (304, None))
        self.assertEqual(gh.etags, {})

    def test_auth_errors_drop_etag_and_401_invalidates_installation(self):
        app = FakeApp()
        key = ("o", "repo", "https://api.github.com/x")
        for status in (401, 403, 404):
            gh = GH(StaticTokens(app=app), Transport().push(status, {}))
            gh.etags[key] = ("e", {})
            with self.assertRaises(GHError) as c:
                gh.request("o", "GET", "/x", use_etag=True)
            self.assertEqual(c.exception.status, status)
            self.assertNotIn(key, gh.etags)
        self.assertEqual(app.invalidated, ["o"])

    def test_401_on_user_purpose_keeps_installation_and_500_keeps_etag(self):
        app = FakeApp()
        gh = GH(StaticTokens(app=app), Transport().push(401, {}).push(500, {}))
        with self.assertRaises(GHError):
            gh.request("o", "GET", "/x", purpose="plan")
        self.assertEqual(app.invalidated, [])
        key = ("o", "repo", "https://api.github.com/x")
        gh.etags[key] = ("e", {})
        with self.assertRaises(GHError):
            gh.request("o", "GET", "/x", use_etag=True)
        self.assertIn(key, gh.etags)

    def test_invalid_json(self):
        for raw in (b"not json", b"\xff\xfe"):
            with self.assertRaises(GHError) as c:
                GH(StaticTokens(), Transport().push(200, raw=raw)).request("o", "GET", "/x")
            self.assertEqual(str(c.exception), "HTTP 200 invalid GitHub JSON")


class Helpers(unittest.TestCase):
    def gh(self, *responses, kind="pat"):
        self.t = Transport()
        for r in responses:
            self.t.push(*r)
        return GH(StaticTokens(kind=kind), self.t)

    def urls(self):
        return [(c.method, c.url.replace("https://api.github.com", "")) for c in self.t.calls]

    def test_kind_defaults_to_pat_without_kind_method(self):
        tokens = SimpleNamespace(token=lambda o, p="repo": "t")
        self.assertEqual(GH(tokens, Transport())._kind("o"), "pat")

    def test_check_token_app_kind_uses_installation_endpoint(self):
        gh = self.gh((200, {"repositories": []}), kind="app")
        self.assertEqual(gh.check_token("Demo-Owner"), (200, "Demo-Owner"))
        self.assertEqual(self.urls(), [("GET", "/installation/repositories?per_page=1")])

    def test_check_token_app_rejects_an_unconfirmed_collection(self):
        for body in (None, [], {}, {"repositories": {}}, {"repositories": None}):
            with self.subTest(body=body):
                self.assertEqual(self.gh((200, body), kind="app").check_token("demo-owner"), (0, ""))

    def test_check_token_user_login_must_match(self):
        self.assertEqual(self.gh((200, {"login": "DEMO-owner"})).check_token("demo-owner", "plan"), (200, "DEMO-owner"))
        self.assertEqual(self.urls(), [("GET", "/user")])
        self.assertEqual(self.gh((200, {"login": "other-user"})).check_token("demo-owner"), (0, ""))
        self.assertEqual(self.gh((200, None)).check_token("demo-owner"), (0, ""))
        self.assertEqual(self.gh((401, {})).check_token("demo-owner"), (401, ""))

    def test_check_token_keeps_the_app_reason_apart_from_a_connection_failure(self):
        class AppTokens:
            def resolve(self, owner, purpose="repo"): return "app-unavailable", None
            def token(self, owner, purpose="repo"): return None
            def kind(self, owner, purpose="repo"): return "app-unavailable"

        sent = []
        app = GH(AppTokens(), lambda *a: sent.append(a))
        self.assertEqual(app.check_token("demo-owner"), (0, ""))
        self.assertEqual(sent, [])  # nothing is sent and no other credential is tried
        self.assertEqual(app.token_failures, {"demo-owner": gh_mod.APP_UNAVAILABLE_REASON})
        self.assertNotIn("tok", app.token_failures["demo-owner"])

        def down(*args):
            raise GHError(0, "GitHub connection failed")

        net = GH(StaticTokens(), down)
        self.assertEqual(net.check_token("demo-owner"), (0, ""))
        self.assertEqual(net.token_failures, {})  # a connection failure carries no App reason
        # A later success clears an earlier reason.
        app.tokens = StaticTokens(kind="app")
        app.transport = Transport().push(200, {"repositories": []})
        self.assertEqual(app.check_token("demo-owner"), (200, "demo-owner"))
        self.assertEqual(app.token_failures, {})

    def test_paged_walks_pages_and_stops_on_short_page(self):
        full = [{"i": n} for n in range(100)]
        gh = self.gh((200, {"runners": full, "total_count": 101}), (200, {"runners": [{"i": 100}], "total_count": 101}))
        self.assertEqual(len(gh.runners("o", "o/r")), 101)
        self.assertEqual(self.urls(), [("GET", "/repos/o/r/actions/runners?per_page=100"),
                                       ("GET", "/repos/o/r/actions/runners?per_page=100&page=2")])

    def test_paged_query_separator_and_list_body(self):
        gh = self.gh((200, [{"a": 1}]))
        self.assertEqual(gh.list_repos("o"), [{"a": 1}])
        self.assertEqual(self.urls(), [("GET", "/user/repos?affiliation=owner&sort=pushed&per_page=100")])

    def test_paged_rejects_malformed_collections(self):
        for body in ({"runners": "x"}, {"runners": [1]}, None, {"other": []}):
            with self.assertRaises(GHError) as c:
                self.gh((200, body)).runners("o", "o/r")
            self.assertEqual(str(c.exception), "HTTP 0 unexpected GitHub collection response")

    def test_paged_detects_incomplete_collection(self):
        with self.assertRaises(GHError) as c:
            self.gh((200, {"runners": [{}], "total_count": 5})).runners("o", "o/r")
        self.assertEqual(str(c.exception), "HTTP 0 incomplete GitHub collection")

    def test_paged_ignores_non_int_total(self):
        self.assertEqual(self.gh((200, {"runners": [{}], "total_count": "5"})).runners("o", "o/r"), [{}])

    def test_paged_limit(self):
        full = [{}] * 100
        gh = self.gh(*[(200, full)] * 100)
        with self.assertRaises(GHError) as c:
            gh.paged("o", "/x")
        self.assertEqual(str(c.exception), "HTTP 0 GitHub collection exceeds polling limit")
        self.assertEqual(len(self.t.calls), 100)
        self.assertTrue(self.t.calls[-1].url.endswith("&page=100"))

    def test_list_repos_app_kind(self):
        gh = self.gh((200, {"repositories": [{"full_name": "o/r"}], "total_count": 1}), kind="app")
        self.assertEqual(gh.list_repos("o"), [{"full_name": "o/r"}])
        self.assertEqual(self.urls(), [("GET", "/installation/repositories?per_page=100")])

    def test_require_private_repo(self):
        for repo in ("other/r", "o", "o/"):
            with self.assertRaises(GHError) as c:
                self.gh().require_private_repo("o", repo)
            self.assertEqual(str(c.exception), "HTTP 0 repository owner mismatch")
            self.assertEqual(self.t.calls, [])
        good = {"private": True, "archived": False, "full_name": "O/R"}
        self.gh((200, good)).require_private_repo("o", "o/r")
        self.assertEqual(self.urls(), [("GET", "/repos/o/r")])
        bad = [dict(good, private=False), dict(good, archived=True), dict(good, archived=None),
               dict(good, full_name="o/other"), [good]]
        for body in bad:
            with self.assertRaises(GHError) as c:
                self.gh((200, body)).require_private_repo("o", "o/r")
            self.assertEqual(str(c.exception), "HTTP 0 repository is not confirmed private and active")

    def test_require_private_repo_checks_the_github_id_when_known(self):
        good = {"private": True, "archived": False, "full_name": "o/r", "id": 41}
        self.gh((200, good)).require_private_repo("o", "o/r", 41)
        self.gh((200, good)).require_private_repo("o", "o/r")  # not yet bound by discovery
        for body in (dict(good, id=42), {k: v for k, v in good.items() if k != "id"}):
            with self.assertRaises(GHError) as c:
                self.gh((200, body)).require_private_repo("o", "o/r", 41)
            self.assertEqual(str(c.exception), "HTTP 0 repository was replaced under the same name")

    def test_billing_usage(self):
        gh = self.gh((200, {"usageItems": []}))
        self.assertEqual(gh.billing_usage("o", 2026, 3), {"usageItems": []})
        self.assertEqual(self.urls(), [("GET", "/users/o/settings/billing/usage?year=2026&month=3")])
        self.assertEqual(gh.tokens.asked, [("o", "plan")])

    def test_get_variable(self):
        self.assertEqual(self.gh((200, {"value": "pool"})).get_variable("o", "o/r"), "pool")
        self.assertEqual(self.urls(), [("GET", "/repos/o/r/actions/variables/CI_RUNNER")])
        self.assertIsNone(self.gh((404, {})).get_variable("o", "o/r", "X"))
        with self.assertRaises(GHError) as c:
            self.gh((500, {})).get_variable("o", "o/r")
        self.assertEqual(c.exception.status, 500)

    def test_set_variable_patch_then_create_on_404(self):
        self.gh((204, None)).set_variable("o", "o/r", "pool")
        self.assertEqual(self.urls(), [("PATCH", "/repos/o/r/actions/variables/CI_RUNNER")])
        self.assertEqual(self.t.calls[0].body, {"name": "CI_RUNNER", "value": "pool"})
        self.gh((404, {}), (201, {})).set_variable("o", "o/r", "hosted", "V")
        self.assertEqual(self.urls(), [("PATCH", "/repos/o/r/actions/variables/V"), ("POST", "/repos/o/r/actions/variables")])
        self.assertEqual(self.t.calls[1].body, {"name": "V", "value": "hosted"})
        with self.assertRaises(GHError):
            self.gh((422, {})).set_variable("o", "o/r", "x")
        self.assertEqual(len(self.t.calls), 1)

    def test_set_variable_can_refuse_creation_for_recovery(self):
        gh = self.gh((404, {}))
        self.assertFalse(gh.set_variable("o", "o/r", "hosted", create=False))
        self.assertEqual(self.urls(), [("PATCH", "/repos/o/r/actions/variables/CI_RUNNER")])

    def _renewing(self, *responses, disable_on=1):
        """GH whose token resolution disables the repository on the `disable_on`-th resolve, as a slow App renewal could."""
        state = {"allowed": True, "resolves": 0}

        def resolve(owner, purpose):
            state["resolves"] += 1
            if state["resolves"] == disable_on:
                state["allowed"] = False
            return "app", "inst-tok"
        self.t = Transport()
        for r in responses:
            self.t.push(*r)
        return GH(SimpleNamespace(resolve=resolve), self.t), state

    def test_set_variable_rechecks_allow_after_token_resolution(self):
        gh, state = self._renewing((204, None))
        self.assertFalse(gh.set_variable("o", "o/r", "pool", allow=lambda: state["allowed"]))
        self.assertEqual(self.t.calls, [])  # no PATCH after the repository was disabled
        # The 404 -> POST path checks again after resolving the second credential.
        gh, state = self._renewing((404, {}), (201, {}), disable_on=2)
        self.assertFalse(gh.set_variable("o", "o/r", "pool", allow=lambda: state["allowed"]))
        self.assertEqual(self.urls(), [("PATCH", "/repos/o/r/actions/variables/CI_RUNNER")])

    def test_set_variable_sends_when_allow_holds(self):
        checks = []
        gh = self.gh((204, None))
        self.assertTrue(gh.set_variable("o", "o/r", "pool", allow=lambda: checks.append(1) or True))
        self.assertEqual(self.urls(), [("PATCH", "/repos/o/r/actions/variables/CI_RUNNER")])
        self.assertEqual(len(checks), 2)  # once up front, once after the credential resolved
        gh = self.gh((404, {}), (201, {}))
        self.assertTrue(gh.set_variable("o", "o/r", "hosted", allow=lambda: True))
        self.assertEqual(self.urls(), [("PATCH", "/repos/o/r/actions/variables/CI_RUNNER"),
                                       ("POST", "/repos/o/r/actions/variables")])

    def test_job_by_id_must_be_the_job_asked_for(self):
        gh = self.gh((200, {"id": 7, "status": "completed"}), (200, {"id": 8}), (200, []))
        self.assertEqual(gh.job("o", "o/r", 7)["status"], "completed")
        self.assertEqual(self.urls(), [("GET", "/repos/o/r/actions/jobs/7")])
        for _ in range(2):
            with self.assertRaises(GHError):
                gh.job("o", "o/r", 7)

    def test_runs_and_jobs_use_etags(self):
        gh = self.gh((200, {"workflow_runs": [{"id": 1}]}, {"ETag": "r"}), (200, {"jobs": [{"id": 2}]}, {"ETag": "j"}))
        self.assertEqual(gh.runs("o", "o/r", "queued"), [{"id": 1}])
        self.assertEqual(gh.run_jobs("o", "o/r", 9), [{"id": 2}])
        self.assertEqual(self.urls(), [("GET", "/repos/o/r/actions/runs?status=queued&per_page=100"),
                                       ("GET", "/repos/o/r/actions/runs/9/jobs?per_page=100")])
        self.assertEqual(len(gh.etags), 2)

    def test_jit_config(self):
        gh = self.gh((201, {"encoded_jit_config": "ENC", "runner": {"id": 5}}))
        self.assertEqual(gh.jit_config("o", "o/r", "w1", ["self-hosted"]), ("ENC", 5))
        self.assertEqual(self.urls(), [("POST", "/repos/o/r/actions/runners/generate-jitconfig")])
        self.assertEqual(self.t.calls[0].body, {"name": "w1", "runner_group_id": 1, "labels": ["self-hosted"],
                                                "work_folder": "_work"})
        for body in ([], {"runner": None}, {"runner": {"id": "5"}}, {"runner": {"id": True}}):
            with self.assertRaises(GHError) as c:
                self.gh((201, body)).jit_config("o", "o/r", "w", [])
            self.assertEqual(str(c.exception), "HTTP 0 unexpected runner registration response")

    def test_jit_config_with_labels(self):
        labels = [{"id": 1, "name": "cipool-job-1-1-test-0", "type": "custom"}]
        gh = self.gh((201, {"encoded_jit_config": "ENC", "runner": {"id": 5, "labels": labels}}))
        self.assertEqual(gh.jit_config_with_labels("o", "o/r", "w1", ["cipool-job-1-1-test-0"]),
                         ("ENC", 5, ["cipool-job-1-1-test-0"]))
        for listed in (None, "x", [{"name": 3}], [*labels, "self-hosted"]):
            gh = self.gh((201, {"encoded_jit_config": "ENC", "runner": {"id": 5, "labels": listed}}))
            self.assertIsNone(gh.jit_config_with_labels("o", "o/r", "w1", [])[2], listed)

    def test_deadline_expiring_during_credential_resolution_sends_nothing(self):
        now = [0.0]

        class SlowApp:
            def configured(self):
                return True

            def installation_token(self, owner, *, deadline=None):
                self.deadline = deadline
                now[0] = deadline + 1
                return "installation-token"

        # No CIPOOL_TOKEN_* variable or token file may supply a PAT first: the real resolver must reach the App.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"CIPOOL_TOKEN_DIR": tmp.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        app = SlowApp()
        tokens = TokenProvider(runner=lambda cmd: SimpleNamespace(returncode=1, stdout=""), app=app)
        transport = Transport((200, {}, b"{}"))
        gh = GH(tokens, transport=transport)
        with patch.object(gh_mod.time, "monotonic", side_effect=lambda: now[0]):
            with self.assertRaisesRegex(GHError, "time limit"):
                gh.request("owner", "GET", "/user", deadline=10.0)
        self.assertEqual(app.deadline, 10.0)
        self.assertEqual(transport.calls, [])
        now[0] = 0.0
        app.deadline = None
        # The deadline must clear the write budget (write_budget_seconds()), so the entry check passes and the write
        # reaches credential resolution, where SlowApp advances the clock past it.
        with patch.object(gh_mod.time, "monotonic", side_effect=lambda: now[0]):
            with self.assertRaises(WriteRefused):
                gh.invite_collaborator("owner", "owner/repo", "main-user", "push", allow=lambda: True, deadline=100.0)
        self.assertEqual(app.deadline, 100.0)
        self.assertEqual(transport.calls, [])

    def test_write_deadline_before_transport_is_refused_not_failed(self):
        transport = Transport((201, {}, b"{}"))
        gh = GH(StaticTokens(), transport=transport)
        now = [100.0]
        with patch.object(gh_mod.time, "monotonic", side_effect=lambda: now[0]):
            for deadline in (100.0, 100.0 + gh_mod.REQUEST_TIMEOUT_SECONDS - 1):
                with self.subTest(deadline=deadline), self.assertRaises(WriteRefused):
                    gh.invite_collaborator("owner", "owner/repo", "u", None, allow=lambda: True, deadline=deadline)
            with self.assertRaisesRegex(GHError, "time limit"):
                gh.request("owner", "GET", "/user", deadline=100.0)
        self.assertEqual(transport.calls, [])

    def test_collaborator_permission(self):
        gh = self.gh((200, {"permission": "write", "role_name": "write", "user": {"id": 7}}))
        self.assertEqual(gh.collaborator_permission("o", "o/r", "main-user"), ("write", 7))
        self.assertEqual(self.gh((200, {"permission": "write", "role_name": "maintain", "user": {"id": 7}}))
                         .collaborator_permission("o", "o/r", "main-user"), ("maintain", 7))
        self.assertEqual(self.urls(), [("GET", "/repos/o/r/collaborators/main-user/permission")])
        self.assertEqual(self.gh((200, {"permission": "none", "role_name": "none", "user": None})).collaborator_permission("o", "o/r", "u"), ("none", None))
        # Personal private repositories answer no access with an empty role name (observed live, 2026-12-11).
        self.assertEqual(self.gh((200, {"permission": "none", "role_name": "", "user": None})).collaborator_permission("o", "o/r", "u"), ("none", None))
        for status in (403, 404):
            with self.subTest(status=status), self.assertRaisesRegex(GHError, f"HTTP {status}"):
                self.gh((status, {})).collaborator_permission("o", "o/r", "u")

    def test_invite_collaborator(self):
        gh = self.gh((201, {"id": 77}))
        self.assertEqual(gh.invite_collaborator("o", "o/r", "u", "push"), (201, {"id": 77}))
        self.assertEqual(self.urls(), [("PUT", "/repos/o/r/collaborators/u")])
        self.assertEqual(self.t.calls[0].body, {"permission": "push"})
        self.assertEqual(self.gh((204, None)).invite_collaborator("o", "o/r", "u", None), (204, None))
        self.assertIsNone(self.t.calls[0].body)

    def test_bad_collaborator_permission_payload(self):
        for value in ([], {"permission": False}, {"permission": "none", "user": [1]},
                      {"permission": "none", "role_name": "write", "user": {"id": 0}},
                      {"permission": "write", "user": {"id": 1}},
                      {"permission": "read", "role_name": "none", "user": {"id": 30}},
                      {"permission": "none", "role_name": "read", "user": {"id": 30}},
                      {"permission": "read", "role_name": "", "user": {"id": 30}},
                      {"role_name": "none", "user": None}):
            with self.subTest(value=value), self.assertRaises(GHError):
                self.gh((200, value)).collaborator_permission("o", "o/r", "u")

    def test_unreadable_token_store_is_reported_as_not_sent(self):
        class UnreadableTokens:
            def resolve(self, owner, purpose="repo", *, deadline=None):
                raise PermissionError("token directory unreadable")

        transport = Transport((200, {}, b"{}"))
        with self.assertRaises(gh_mod.NotSent):
            GH(UnreadableTokens(), transport=transport).request("o", "PUT", "/repos/o/r/collaborators/u", {"permission": "push"})
        self.assertEqual(transport.calls, [])

    def test_delete_runner(self):
        self.gh((204, None)).delete_runner("o", "o/r", 3)
        self.assertEqual(self.urls(), [("DELETE", "/repos/o/r/actions/runners/3")])
        self.gh((404, {})).delete_runner("o", "o/r", 3)
        with self.assertRaises(GHError) as c:
            self.gh((500, {})).delete_runner("o", "o/r", 3)
        self.assertEqual(c.exception.status, 500)


if __name__ == "__main__":
    unittest.main()
