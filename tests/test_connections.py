"""SIMULATED: Tailscale detection with a fake CLI, sockets and filesystem; stale-node pruning on an in-memory
database; the Linux bootstrap's lingering step checked as script text. No real Tailscale, host or GitHub."""
import contextlib, io, json, os, subprocess, sys, time, unittest
from unittest import mock
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from test_cipool import make_engine
from cipool import bootstrap, cli, machines, setup_status
from cipool.db import DB
from cipool.engine import Engine, validate_stale_node_days
from cipool.server import apply_change

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAISyntheticKeyMaterialForTests0000000000"
DAY = 86400


def res(code=0, out="", err=""):
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)


class FakeRun:
    def __init__(self, result):
        self.result, self.calls = result, []

    def __call__(self, cmd, input=None, timeout=60):
        self.calls.append(cmd)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def state(result, env=None, which=None, files=()):
    run = FakeRun(result)
    out = machines.tailscale_state(run, env=env or {}, which=which or (lambda _: None), exists=lambda p: p in files)
    return out, run


RUNNING = json.dumps({"BackendState": "Running", "Self": {"HostName": "cipool", "DNSName": "cipool.example.ts.net."}})


class TailscaleConnect(unittest.TestCase):
    def test_sidecar_guidance_does_not_run_a_command(self):
        fake = FakeRun(res())
        self.assertEqual(machines.tailscale_connect(fake, {"CIPOOL_TAILSCALE_SIDECAR": "1"})["state"], "sidecar")
        self.assertEqual(fake.calls, [])

    def test_host_login_returns_only_the_tailscale_authorization_url(self):
        def run(cmd, **_):
            if cmd[-1] == "up":
                return res(err="Open https://login.tailscale.com/a/synthetic\nOther text.")
            return res(out='{"BackendState":"NeedsLogin"}')
        result = machines.tailscale_connect(run, {"CIPOOL_TAILSCALE": "tailscale"})
        self.assertEqual(result["login_url"], "https://login.tailscale.com/a/synthetic")
        self.assertNotIn("Other text", str(result))

    def test_host_login_recovers_url_when_the_cli_waits_for_approval(self):
        def run(cmd, **_):
            if cmd[-1] == "up":
                raise subprocess.TimeoutExpired(cmd, 15, stderr=b"https://login.tailscale.com/a/waiting\n")
            return res(out='{"BackendState":"NeedsLogin"}')
        with mock.patch.object(machines.subprocess, "run", side_effect=run):
            result = machines.tailscale_connect(machines._run, {"CIPOOL_TAILSCALE": "tailscale"})
        self.assertEqual(result["login_url"], "https://login.tailscale.com/a/waiting")


class SSHProbeDetails(unittest.TestCase):
    def test_reports_known_ssh_failures_without_raw_stderr(self):
        machine = {"kind": "static-ssh", "host": "worker.example.invalid", "ssh_user": "cipool"}
        failures = {
            "tailscale: tailnet policy does not permit you to SSH to this node": "Tailscale SSH policy denied access",
            "Host key verification failed": "SSH host key is missing or changed",
            "Permission denied (publickey)": "SSH authentication failed",
            "Connection refused": "SSH connection to worker failed",
        }
        for error, expected in failures.items():
            with self.subTest(error=error):
                fake = FakeRun(res(255, err=f"{error} from private-data.example.invalid"))
                ok, detail = machines.SSHExecutor(machine, {}, fake).ping()
                self.assertFalse(ok)
                self.assertIn(expected, detail)
                self.assertNotIn("private-data.example.invalid", detail)

    def test_ssh_command_honors_alias_and_disables_client_forwarding(self):
        machine = {"kind": "manual", "host": "worker-alias", "ssh_user": "cipool"}
        command = machines.SSHExecutor(machine, {}, FakeRun(res()))._command("true")
        self.assertIn("cipool@worker-alias", command)
        for option in ("BatchMode=yes", "StrictHostKeyChecking=yes", "ForwardAgent=no",
                       "ForwardX11=no", "ClearAllForwardings=yes", "PermitLocalCommand=no"):
            self.assertIn(option, command)
        self.assertNotIn("-p", command)

    def test_connection_check_uses_ssh_for_configured_alias_or_proxy(self):
        machine = {"kind": "manual", "host": "worker-alias", "ssh_user": "cipool"}
        fake = FakeRun(res(0, "27|x86_64|rootless"))
        with mock.patch.object(machines.socket, "create_connection", side_effect=AssertionError("direct TCP probe")):
            status = machines.SSHExecutor(machine, {}, fake).check_connection()
        self.assertEqual(status, "ready")
        self.assertEqual(fake.calls[0][-2], "cipool@worker-alias")

    def test_connection_status_keeps_network_and_auth_failures_distinct(self):
        machine = {"kind": "static-ssh", "host": "worker.example.invalid", "ssh_user": "cipool"}
        for stderr, expected in (("ssh: connect to host worker port 2200: Connection refused", "unreachable"),
                                 ("Permission denied (publickey)", "worker_access"),
                                 ("Host key verification failed", "worker_access")):
            with self.subTest(stderr=stderr):
                executor = machines.SSHExecutor(machine, {}, FakeRun(res(255, err=stderr)))
                self.assertEqual(executor.check_connection(), expected)



class TailscaleState(unittest.TestCase):
    def test_not_installed_when_no_cli_anywhere(self):
        out, run = state(res(0, RUNNING))
        self.assertEqual(out["state"], "not_installed")
        self.assertEqual(run.calls, [], "nothing to run without a CLI")

    def test_bundled_cli_without_a_daemon_is_not_installed(self):
        out, _ = state(FileNotFoundError(), which=lambda _: "/usr/local/bin/tailscale")
        self.assertEqual(out["state"], "not_installed")

    def test_logged_out_from_backend_state(self):
        for backend in ("NeedsLogin", "Stopped", "NoState"):
            out, _ = state(res(1, json.dumps({"BackendState": backend, "Self": None})),
                           which=lambda _: "/usr/bin/tailscale")
            self.assertEqual(out["state"], "logged_out", backend)
            self.assertIn(backend, out["detail"])

    def test_configured_but_daemon_not_answering_is_logged_out(self):
        out, _ = state(res(1, "", "failed to connect"), env={"CIPOOL_TAILSCALE_SOCKET": "/srv/ts/tailscaled.sock"},
                       which=lambda _: "/usr/local/bin/tailscale")
        self.assertEqual(out["state"], "logged_out")

    def test_connected_on_linux_path(self):
        out, run = state(res(0, RUNNING), which=lambda _: "/usr/bin/tailscale")
        self.assertEqual(out["state"], "connected")
        self.assertEqual(run.calls, [["/usr/bin/tailscale", "status", "--json"]])

    def test_connected_through_sidecar_socket(self):
        env = {"CIPOOL_TAILSCALE_SOCKET": "/srv/ts/tailscaled.sock"}
        out, run = state(res(0, RUNNING), env=env, which=lambda _: "/usr/local/bin/tailscale")
        self.assertEqual(out["state"], "connected")
        self.assertEqual(run.calls[0][1:3], ["--socket", "/srv/ts/tailscaled.sock"])

    def test_finds_macos_app_and_homebrew_off_path(self):
        for cli_path in (machines.MACOS_TAILSCALE, "/opt/homebrew/bin/tailscale"):
            out, run = state(res(0, RUNNING), files={cli_path})
            self.assertEqual((out["state"], run.calls[0][0]), ("connected", cli_path))

    def test_probe_and_commands_share_socket_precedence(self):
        cli = "/opt/homebrew/bin/tailscale"
        default = "/opt/homebrew/var/run/tailscale/tailscaled.sock"
        for env, socket in (
            ({}, default),
            ({"TS_SOCKET": "/run/local.sock"}, "/run/local.sock"),
            ({"TS_SOCKET": "/run/local.sock", "CIPOOL_TAILSCALE_SOCKET": "/run/sidecar.sock"}, "/run/sidecar.sock"),
        ):
            with self.subTest(env=env):
                files = {cli, default}
                out, run = state(res(0, RUNNING), env=env, files=files)
                argv = machines.tailscale_cmd("status", "--json", env=env, which=lambda _: None,
                                             isfile=files.__contains__, exists=files.__contains__)
                self.assertEqual(out["state"], "connected")
                self.assertEqual(run.calls, [argv])
                self.assertEqual(argv, [cli, "--socket", socket, "status", "--json"])

    def test_finds_windows_program_files_without_a_working_daemon(self):
        env = {"ProgramFiles": "C:/Program Files"}
        cli = os.path.join(env["ProgramFiles"], "Tailscale", "tailscale.exe")
        out, run = state(res(1), env=env, files={cli})
        self.assertEqual(out["state"], "logged_out")
        self.assertEqual(run.calls, [[cli, "status", "--json"]])
        self.assertTrue(machines.tailscale_configured(env=env, exists=lambda path: path == cli))

    def test_snapshot_cli_and_setup_report_the_state(self):
        e = make_engine(live=False)[0]
        e._tailscale = (e.now(), {"state": "logged_out", "detail": "Installed, not connected (NeedsLogin)"})
        snap = e.snapshot()
        self.assertEqual(snap["tailscale"]["state"], "logged_out")
        tile = next(c for c in setup_status.integrations(snap, e.cfg, {}) if c["id"] == "tailscale")
        self.assertEqual(tile["status"], setup_status.NEEDS_ACTION)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.cmd_status(e, None)
        self.assertIn("tailscale: logged out", buf.getvalue())
        self.assertIn("no Tailscale admin permission", buf.getvalue())


class LinuxBootstrapLinger(unittest.TestCase):
    def test_linger_is_guarded_and_runs_as_root(self):
        script = bootstrap.render("linux", KEY, "")
        self.assertIn('command -v loginctl >/dev/null 2>&1', script)
        self.assertIn('loginctl enable-linger "$WORKER_USER"', script)
        self.assertIn("Skipped enable-linger", script)
        self.assertLess(script.index('[ "$(id -u)" -eq 0 ]'), script.index("enable-linger"),
                        "lingering is enabled after the root check")
        self.assertNotIn("enable-linger", bootstrap.render("macos", KEY, ""))


class StaleNodes(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.now = time.time()

    def node(self, name, last_seen_days_ago, **cols):
        cols = {"kind": "ssh", "host": f"{name}.example.ts.net", "node_id": name, "os": "linux",
                "last_seen": self.now - last_seen_days_ago * DAY, **cols}
        keys = ", ".join(["name", *cols])
        self.db.x(f"INSERT INTO machines({keys}) VALUES({', '.join('?' * (len(cols) + 1))})", (name, *cols.values()))

    def sync(self, days=7, listed=()):
        peers = {n: {"HostName": n, "DNSName": f"{n}.example.ts.net.", "ID": n, "OS": "linux", "Online": True}
                 for n in listed}
        data = {"BackendState": "Running", "Self": {"HostName": "cipool", "DNSName": "cipool.example.ts.net.",
                                                    "ID": "self", "OS": "linux"}, "Peer": peers}
        machines.sync_machines(self.db, lambda *a, **k: res(0, json.dumps(data)), self_worker=False,
                               stale_after_s=days * DAY)

    def names(self):
        return {r["name"] for r in self.db.q("SELECT name FROM machines")}

    def test_prunes_only_never_enabled_nodes_past_the_grace_period(self):
        self.node("worker-old", 10)
        self.node("worker-recent", 2)
        self.node("worker-was-enabled", 30, ever_enabled=1)
        self.node("worker-slots", 30, slots=2)
        self.node("worker-allowed", 30, allowed="alice")
        self.node("worker-login", 30, ssh_user="cipool")
        self.node("worker-runner", 30)
        self.db.x("INSERT INTO runners(name, machine, state) VALUES('r1', 'worker-runner', 'idle')")
        self.node("worker-static", 30, kind="static-ssh")
        self.node("worker-manual", 30, kind="manual")
        self.sync()
        self.assertEqual(self.names(), {"worker-recent", "worker-was-enabled", "worker-slots", "worker-allowed",
                                        "worker-login", "worker-runner", "worker-static", "worker-manual"})

    def test_still_listed_or_unreadable_tailnet_or_disabled_pruning_keeps_nodes(self):
        self.node("worker-listed", 30)
        self.sync(listed=["worker-listed"])
        self.assertIn("worker-listed", self.names())
        self.node("worker-gone", 30)
        machines.sync_machines(self.db, lambda *a, **k: res(1), self_worker=False, stale_after_s=7 * DAY)
        self.assertIn("worker-gone", self.names(), "an unreadable tailnet never prunes")
        self.sync(days=0)
        self.assertIn("worker-gone", self.names(), "0 disables pruning")

    def test_enabling_marks_a_node_ever_enabled(self):
        self.node("worker-a", 30)
        self.assertIsNone(apply_change(self.db, "machine", {"name": "worker-a", "enabled": True}))
        self.assertIsNone(apply_change(self.db, "machine", {"name": "worker-a", "enabled": False}))
        self.sync()
        self.assertIn("worker-a", self.names())

    def test_config_validation(self):
        for good in (0, 7, 365):
            validate_stale_node_days(good)
        for bad in (-1, 366, 7.5, "7", True, None):
            with self.assertRaises(ValueError):
                validate_stale_node_days(bad)
        e = make_engine(live=False)[0]
        with self.assertRaisesRegex(ValueError, "stale_node_days"):
            Engine(e.db, gh=e.gh, cfg={**e.cfg, "stale_node_days": "soon"}, run=e.run)


if __name__ == "__main__":
    unittest.main()
