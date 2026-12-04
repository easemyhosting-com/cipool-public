"""SIMULATED: worker bootstrap rendering, the controller key lookup, the API route and the CLI.
No SSH, Docker or host changes; the scripts are rendered and syntax-checked, not run."""
import contextlib, http.client, io, json, os, subprocess, sys, tempfile, threading, unittest
from contextlib import closing
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from test_cipool import make_engine
from cipool import bootstrap, cli, machines
from cipool.server import make_handler

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAISyntheticKeyMaterialForTests0000000000"


class KeyLookup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.key = os.path.join(self.tmp.name, "id_ed25519")

    def tearDown(self):
        self.tmp.cleanup()

    def test_unset_means_no_key(self):
        self.assertIsNone(bootstrap.controller_public_key({}))

    def test_reads_pub_file_and_drops_comment(self):
        with open(self.key + ".pub", "w") as f:
            f.write(KEY + " operator@private-host\n")
        self.assertEqual(bootstrap.controller_public_key({"CIPOOL_SSH_IDENTITY": self.key}), KEY)

    def test_derives_from_private_key_when_pub_is_missing(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout=KEY + "\n")
        self.assertEqual(bootstrap.controller_public_key({"CIPOOL_SSH_IDENTITY": self.key}, run), KEY)
        self.assertEqual(calls, [["ssh-keygen", "-y", "-f", self.key]])

    def test_unreadable_or_garbage_key_is_none(self):
        env = {"CIPOOL_SSH_IDENTITY": self.key}
        self.assertIsNone(bootstrap.controller_public_key(env, lambda *a, **k: SimpleNamespace(returncode=1, stdout="")))
        self.assertIsNone(bootstrap.controller_public_key(env, mock.Mock(side_effect=OSError)))
        self.assertIsNone(bootstrap.controller_public_key(
            env, mock.Mock(side_effect=subprocess.TimeoutExpired("ssh-keygen", 10))))
        with open(self.key + ".pub", "w") as f:
            f.write("not a key'; rm -rf /\n")
        self.assertIsNone(bootstrap.controller_public_key(env))


class Render(unittest.TestCase):
    def test_allow_from(self):
        self.assertEqual(bootstrap.allow_from(None), "")
        self.assertEqual(bootstrap.allow_from(" any "), "")
        self.assertEqual(bootstrap.allow_from("198.51.100.1/24, 2001:db8::/32"), "198.51.100.0/24,2001:db8::/32")
        self.assertEqual(bootstrap.allow_from("192.0.2.7"), "192.0.2.7/32")
        with self.assertRaisesRegex(ValueError, "not an IP network"):
            bootstrap.allow_from('203.0.113.0/24,"; touch /x')

    def test_default_source_follows_tailnet(self):
        self.assertEqual(bootstrap.default_source("192.0.2.9"), bootstrap.TAILNET_RANGES)
        self.assertEqual(bootstrap.default_source(None), "")

    def test_scripts_fill_placeholders_and_parse(self):
        for system in bootstrap.SYSTEMS:
            script = bootstrap.render(system, KEY, bootstrap.TAILNET_RANGES)
            self.assertNotIn("__CIPOOL_", script)
            self.assertIn(f"PUBKEY='{KEY}'", script)
            self.assertIn(f"ALLOW_FROM='{bootstrap.TAILNET_RANGES}'", script)
            self.assertIn("restrict", script)
            self.assertIn("cipool-controller", script)
            r = subprocess.run(["sh", "-n"], input=script, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_home_is_written_only_as_the_worker(self):
        for system in bootstrap.SYSTEMS:
            script = bootstrap.render(system, KEY)
            before, worker, after = script.partition("<<'AS_WORKER'")[0], *script.partition("<<'AS_WORKER'")[2].split("\nAS_WORKER\n", 1)
            self.assertIn("authorized_keys.new", worker)
            for root_part in (before, after):
                self.assertNotIn("authorized_keys", root_part.replace("restrict", ""))
                self.assertNotIn(".zshenv", root_part)
                self.assertNotRegex(root_part, r"\bchown\b|install -d")
        self.assertNotIn("-password", bootstrap.render("macos", KEY), "no password on the command line")
        self.assertIn("Password '*'", bootstrap.render("macos", KEY))

    def test_rejects_unknown_system_and_missing_key(self):
        with self.assertRaisesRegex(ValueError, "linux, macos"):
            bootstrap.render("windows", KEY)
        with self.assertRaisesRegex(ValueError, "CIPOOL_SSH_IDENTITY"):
            bootstrap.render("linux", None)
        with self.assertRaisesRegex(ValueError, "CIPOOL_SSH_IDENTITY"):
            bootstrap.render("linux", KEY + "' extra")


class EngineAndRoute(unittest.TestCase):
    def setUp(self):
        self.e, self.db, _, _ = make_engine(live=False)
        self.e.run = lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="192.0.2.9\n", stderr="")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.e, web_root=tempfile.mkdtemp()))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def get(self, path):
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port)) as c:
            c.request("GET", path)
            r = c.getresponse()
            return r.status, json.loads(r.read())

    def test_default_restriction_fails_closed_when_tailscale_is_configured_but_down(self):
        self.e.run = lambda cmd, **kw: SimpleNamespace(returncode=1, stdout="", stderr="down")
        with mock.patch.object(bootstrap, "controller_public_key", return_value=KEY):
            with mock.patch("cipool.engine.tailscale_configured", return_value=True):
                self.assertEqual(self.e.worker_bootstrap("linux")["allow_from"], bootstrap.TAILNET_RANGES)
            with mock.patch("cipool.engine.tailscale_configured", return_value=False):
                self.assertEqual(self.e.worker_bootstrap("linux")["allow_from"], "")
            with mock.patch("cipool.engine.tailscale_configured", return_value=True):
                self.assertEqual(self.e.worker_bootstrap("linux", "any")["allow_from"], "", "explicit override wins")

    def test_engine_defaults_to_tailnet_ranges_and_reports_missing_key(self):
        with mock.patch.object(bootstrap, "controller_public_key", return_value=None):
            r = self.e.worker_bootstrap("linux")
        self.assertEqual((r["has_key"], r["script"], r["allow_from"]), (False, None, bootstrap.TAILNET_RANGES))
        with self.assertRaisesRegex(ValueError, "linux or macos"):
            self.e.worker_bootstrap("windows")

    def test_route(self):
        with mock.patch.object(bootstrap, "controller_public_key", return_value=KEY):
            status, body = self.get("/api/v1/worker-bootstrap?os=macos&from=any")
            self.assertEqual(status, 200)
            self.assertEqual((body["system"], body["login"], body["allow_from"], body["has_key"]),
                             ("macos", "cipool", "", True))
            self.assertIn(KEY, body["script"])
            status, body = self.get("/api/v1/worker-bootstrap?os=linux")
            self.assertEqual(body["allow_from"], bootstrap.TAILNET_RANGES)
            status, body = self.get("/api/v1/worker-bootstrap?os=linux&from=")
            self.assertEqual((status, body["allow_from"]), (200, ""), "an explicit empty from= means unrestricted")
            self.assertEqual(self.get("/api/v1/worker-bootstrap?os=beos")[0], 400)
            status, body = self.get("/api/v1/worker-bootstrap?os=linux&from=nope")
            self.assertEqual(status, 400)
            self.assertIn("not an IP network", body["error"])


class Cli(unittest.TestCase):
    def run_cli(self, result=None, error=None):
        e = SimpleNamespace(worker_bootstrap=mock.Mock(return_value=result, side_effect=error))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_worker(e, SimpleNamespace(os="linux", allow_from="any"))
        e.worker_bootstrap.assert_called_once_with("linux", "any")
        return out.getvalue()

    def test_prints_script(self):
        self.assertEqual(self.run_cli({"has_key": True, "script": "#!/bin/sh\n"}), "#!/bin/sh\n")

    def test_errors_exit(self):
        with self.assertRaisesRegex(SystemExit, "CIPOOL_SSH_IDENTITY"):
            self.run_cli({"has_key": False, "script": None})
        with self.assertRaisesRegex(SystemExit, "not an IP network"):
            self.run_cli(error=ValueError("not an IP network: 'x'"))

    def test_parser_wires_command(self):
        with mock.patch.object(cli, "Engine"), mock.patch.object(cli, "DB"), \
                mock.patch.object(cli, "load_config"), mock.patch.object(cli, "cmd_worker") as fn:
            cli.main(["worker", "bootstrap", "--os", "macos", "--from", "any"])
        a = fn.call_args[0][1]
        self.assertEqual((a.action, a.os, a.allow_from), ("bootstrap", "macos", "any"))


class SshIdentity(unittest.TestCase):
    def test_controller_key_is_used_only_when_set(self):
        m = {"ssh_user": "cipool", "host": "worker-a.example.test", "kind": "manual"}
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CIPOOL_SSH_IDENTITY", None)
            self.assertNotIn("-i", machines.SSHExecutor(m, {})._command("true"))
        with mock.patch.dict(os.environ, {"CIPOOL_SSH_IDENTITY": "/run/cipool/ssh/id_ed25519"}):
            cmd = machines.SSHExecutor(m, {})._command("true")
        self.assertEqual(cmd[cmd.index("-i") + 1], "/run/cipool/ssh/id_ed25519")
        self.assertEqual(cmd[-3:], ["--", "cipool@worker-a.example.test", "true"])


if __name__ == "__main__":
    unittest.main()
