"""Simulated services and isolated SQLite for the readiness report."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from cipool import readiness
from cipool.appauth import AppAuth, app_manifest
from cipool.cli import main
from cipool.db import DB
from cipool.engine import load_config
from cipool.github import GHError

REPO = "example-owner/sample-repo"
WORKER = "example-worker"
IMAGE = "example.invalid/runner@sha256:" + "a" * 64
NOW = 50_000


def process(out="", err="", code=0):
    return subprocess.CompletedProcess([], code, out, err)


def by_name(rows):
    return {row["check"]: row for row in rows}


def fake_runner(argv, **kwargs):
    cmd = argv[-1]
    if argv[-2:] == ["status", "--json"]:
        return process('{"BackendState":"Running","Version":"1.104.7-t123abc"}')
    if cmd == "true":
        return process()
    if cmd == "uname -s":
        return process("Linux\n")
    if "SecurityOptions" in cmd:
        return process("28.0.0|x86_64|rootless|worker|Linux\n")
    if "df -Pk" in cmd:
        return process("Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                       "/dev/sample 20000000 3000000 17000000 15% /var/lib/docker\n")
    if "image inspect" in cmd:
        return process("2.338.2\n")
    raise AssertionError(argv)


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config("/nonexistent/config.toml")
        self.cfg["runner"].update(image=IMAGE, entrypoint="/usr/local/bin/cipool-runner", network="cipool")
        self.machine = {"name": WORKER, "kind": "ssh", "host": "worker.example.invalid", "ssh_user": "cipool"}
        self.stored_repo = {"last_seen": NOW - 42, "accessible": 1}
        self.runtime = Mock(side_effect=fake_runner)
        self.app = Mock(spec=AppAuth)
        self.app.configured.return_value = True
        self.installation = {"id": 101, "account": {"type": "Organization"}, "suspended_at": None,
                             "permissions": app_manifest("test", "")["default_permissions"]}
        self.app.repository_installation.return_value = 200, self.installation
        self.app.read_installation_repository.return_value = 200, {
            "full_name": REPO.upper(), "private": True, "archived": False,
        }
        self.tokens = Mock()
        self.tokens._gh.return_value = "fixture-credential"
        self.addCleanup(patch.stopall)
        patch("cipool.readiness.tailscale_configured", return_value=False).start()

    def report(self, **options):
        options = {"probe_worker": True, "probe_github": True, "app": self.app, "tokens": self.tokens} | options
        value = readiness.report(self.cfg, REPO, WORKER, self.stored_repo, self.machine,
                                 run=self.runtime, clock=lambda: NOW, **options)
        self.assertFalse(value["ready"])
        self.assertNotIn("fixture-credential", json.dumps(value))
        return by_name(value["checks"])

    def test_scoped_runtime_report(self):
        rows = self.report()
        verified = {"app_installation", "repository_access", "required_permissions", "worker_rootless",
                    "ssh_host_key", "disk", "image_cached", "image_version", "tailscale_version"}
        self.assertEqual({key for key, row in rows.items() if row["status"] == "pass"}, verified)
        self.assertEqual({rows[key]["checked_at"] for key in verified}, {NOW})
        self.assertEqual({rows[key]["scope"] for key in verified}, {REPO, WORKER, "controller"})
        self.assertEqual(rows["gh_fallback"]["status"], "configured")
        self.assertFalse(rows["gh_fallback"]["required"])
        self.assertIn("2.338.2", rows["image_version"]["reason"])
        self.assertIn("1.104.7", rows["tailscale_version"]["reason"])
        for check in ("image_pull", "egress"):
            self.assertTrue(rows[check]["required"])
            self.assertEqual(rows[check]["status"], "unknown")
            self.assertIsNone(rows[check]["checked_at"])
        self.app.repository_installation.assert_called_once_with(REPO)
        self.app.read_installation_repository.assert_called_once_with(101, REPO)
        self.tokens._gh.assert_called_once_with(REPO.split("/")[0])
        commands = [call.args[0] for call in self.runtime.call_args_list]
        ssh = [argv for argv in commands if argv[0] == "ssh"]
        self.assertEqual(len(ssh), 5)
        for argv in ssh:
            self.assertIn("StrictHostKeyChecking=yes", argv)
            self.assertIn("UpdateHostKeys=no", argv)
            self.assertIn("ControlPath=none", argv)
            self.assertIn("@".join(("cipool", self.machine["host"])), argv)
        self.assertIn(IMAGE, ssh[-1][-1])

    def test_offline_and_stale_discovery(self):
        self.machine["kind"] = "manual"
        for record, reason in (({}, "No discovery timestamp"),
                               ({"last_seen": float("inf")}, "No discovery timestamp"),
                               ({"last_seen": NOW + 1}, "stale or future-dated"),
                               ({"last_seen": NOW - 901}, "stale or future-dated"),
                               ({"last_seen": NOW - 900}, "inaccessible"),
                               (self.stored_repo.copy(), "Recent discovery")):
            with self.subTest(record=record):
                self.stored_repo = record
                rows = self.report(probe_worker=False, probe_github=False)
                self.assertIn(reason, rows["repository_access"]["reason"])
                self.assertEqual(rows["repository_access"]["status"], "unknown")
                for check in ("app_installation", "required_permissions", "worker_rootless", "ssh_host_key",
                              "disk", "image_cached"):
                    self.assertEqual(rows[check]["status"], "unknown")
                self.assertEqual(rows["tailscale_version"]["status"], "not_applicable")
        self.runtime.assert_not_called()
        self.app.repository_installation.assert_not_called()

    def test_app_missing_or_unreadable_and_no_fallback(self):
        self.tokens._gh.return_value = None
        self.app.configured.return_value = False
        for error in (None, ValueError("private path"), subprocess.TimeoutExpired(["openssl"], 15)):
            with self.subTest(error=error):
                self.app.configured.side_effect = error
                rows = self.report()
                self.assertEqual(rows["app_config"]["status"], "fail")
                self.assertEqual(rows["app_installation"]["status"], "fail")
                self.assertEqual(rows["gh_fallback"]["status"], "unknown")
                self.assertNotIn("private path", json.dumps(rows))

    def test_app_installation_denied_suspended_or_unknown(self):
        for response, expected in (((404, {}), "fail"),
                                   ((200, self.installation | {"suspended_at": "date"}), "fail"),
                                   ((200, {"id": 101}), "unknown"),
                                   ((200, []), "unknown"), ((200, {"id": -1}), "unknown"),
                                   ((403, {}), "unknown"), (GHError(0), "unknown"),
                                   (subprocess.TimeoutExpired(["openssl"], 15), "unknown")):
            with self.subTest(response=response):
                self.app.repository_installation.side_effect = response if isinstance(response, Exception) else None
                self.app.repository_installation.return_value = response
                rows = self.report()
                self.assertEqual(rows["app_installation"]["status"], expected)
                self.assertEqual(rows["repository_access"]["status"], "unknown")
                self.assertEqual(rows["required_permissions"]["status"], "unknown")
        self.app.read_installation_repository.assert_not_called()

    def test_repository_private_identity_and_permission_failures(self):
        private_repo = self.app.read_installation_repository.return_value[1]
        for response, status in (((401, {}), "fail"), ((500, {}), "unknown"), ((200, []), "unknown"),
                                 ((200, private_repo | {"full_name": "elsewhere/sample"}), "unknown"),
                                 ((200, private_repo | {"private": False}), "fail"),
                                 ((200, private_repo | {"archived": True}), "fail"),
                                 (OSError("private path"), "unknown"),
                                 (subprocess.TimeoutExpired(["openssl"], 15), "unknown")):
            with self.subTest(response=response):
                self.app.read_installation_repository.side_effect = response if isinstance(response, Exception) else None
                self.app.read_installation_repository.return_value = response
                self.assertEqual(self.report()["repository_access"]["status"], status)
        for fields, status in (({"permissions": {}}, "fail"), ({"permissions": []}, "unknown"),
                               ({"account": None}, "unknown"), ({"account": {"type": "Bot"}}, "unknown"),
                               ({"account": {"type": "User"}}, "pass")):
            with self.subTest(fields=fields):
                self.app.repository_installation.return_value = 200, self.installation | fields
                row = self.report()["required_permissions"]
                self.assertEqual(row["status"], status)
                if status == "fail":
                    self.assertIn("organization_administration (read)", row["reason"])

    def test_ssh_host_key_failure_and_ambiguous_connection(self):
        for response, expected in ((process(err="Host key verification failed.", code=255), "fail"),
                                   (process(err="Permission denied (publickey).", code=255), "unknown"),
                                   (TimeoutError(), "unknown")):
            def run(argv, **kwargs):
                if argv[-1] == "true":
                    if isinstance(response, Exception):
                        raise response
                    return response
                return fake_runner(argv, **kwargs)

            with self.subTest(response=response):
                self.runtime.side_effect = run
                rows = self.report()
                self.assertEqual(rows["ssh_host_key"]["status"], expected)
                self.assertEqual(rows["worker_rootless"]["status"], "unknown")
                self.assertEqual(rows["disk"]["status"], "unknown")

    def test_inventory_scope_and_local_worker(self):
        for machine in ({}, self.machine | {"kind": "kubernetes"}, self.machine | {"kind": "static-ssh"}):
            with self.subTest(machine=machine):
                self.machine = machine
                rows = self.report()
                self.assertEqual(rows["worker_rootless"]["status"], "unknown")
                self.assertIn("current inventory", rows["worker_rootless"]["reason"])
        self.machine = {"kind": "static-ssh", "name": WORKER, "host": "worker.example.invalid"}
        self.cfg["ssh_hosts"] = {WORKER: self.machine["host"]}
        self.assertEqual(self.report()["ssh_host_key"]["status"], "pass")
        self.machine = {"kind": "local"}
        rows = self.report()
        self.assertEqual(rows["ssh_host_key"]["status"], "not_applicable")
        self.assertFalse(rows["ssh_host_key"]["required"])
        self.assertEqual(rows["worker_rootless"]["status"], "pass")

    def test_rootful_incompatible_runtime_and_unknown_mode(self):
        self.machine["kind"] = "local"
        for uname, info, status in (("Linux", process("28|x64||worker|Linux"), "fail"),
                                    ("Darwin", process("28|x64|rootless|colima|Linux"), "fail"),
                                    ("", process("28|x64|rootless|worker|Linux"), "unknown"),
                                    ("Linux", process("legacy"), "unknown"),
                                    ("Linux", process(code=1), "unknown"),
                                    ("Linux", TimeoutError(), "unknown")):
            def run(argv, **kwargs):
                if argv[-1] == "uname -s":
                    return process(uname)
                if "SecurityOptions" in argv[-1]:
                    if isinstance(info, Exception):
                        raise info
                    return info
                return fake_runner(argv, **kwargs)

            with self.subTest(uname=uname, info=info):
                self.runtime.side_effect = run
                self.assertEqual(self.report()["worker_rootless"]["status"], status)

    def test_disk_threshold_and_unknown_filesystem(self):
        self.assertEqual(self.report(min_free_gib=20)["disk"]["status"], "fail")
        for output in ("", "/dev/sample 0 0 19 invalid data"):
            def run(argv, **kwargs):
                return process(output) if "df -Pk" in argv[-1] else fake_runner(argv, **kwargs)

            with self.subTest(output=output):
                self.runtime.side_effect = run
                self.assertEqual(self.report()["disk"]["status"], "unknown")

    def test_image_missing_and_unknown_version(self):
        for response, cache, version in ((process(err="No such image", code=1), "fail", "unknown"),
                                          (process(err="daemon offline", code=1), "unknown", "unknown"),
                                          (process("latest"), "pass", "unknown"),
                                          (FileNotFoundError(), "unknown", "unknown")):
            def run(argv, **kwargs):
                if "image inspect" in argv[-1]:
                    if isinstance(response, Exception):
                        raise response
                    return response
                return fake_runner(argv, **kwargs)

            with self.subTest(response=response):
                self.runtime.side_effect = run
                rows = self.report()
                self.assertEqual(rows["image_cached"]["status"], cache)
                self.assertEqual(rows["image_version"]["status"], version)
        self.cfg["runner"] = {"image": "latest"}
        rows = self.report()
        self.assertEqual(rows["runner_config"]["status"], "fail")
        self.assertEqual(rows["image_cached"]["status"], "unknown")
        self.assertIn("No runner network", rows["egress"]["reason"])

    def test_tailscale_status_failures_and_optional_install(self):
        for output in ("invalid json", "[]", '{"Version":"1.2.3","BackendState":"Stopped"}',
                       '{"Version":"unknown","BackendState":"Running"}'):
            with self.subTest(output=output):
                result = readiness.tailscale_check(True, lambda *args, **kw: process(output), NOW)
                self.assertEqual(result["status"], "unknown")
        with patch("cipool.readiness.tailscale_configured", return_value=True):
            result = readiness.tailscale_check(False, fake_runner, NOW)
            self.assertEqual(result["status"], "pass")
            self.assertFalse(result["required"])


class ReadinessCLITests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state file.sqlite3"
        self.db = DB(str(self.path))
        self.db.x("INSERT INTO repos(full_name, enabled) VALUES(?, 0)", (REPO,))
        self.db.x("INSERT INTO machines(name, kind, enabled) VALUES(?, 'local', 0)", (WORKER,))
        self.env = {"CIPOOL_HOME": tmp.name, "CIPOOL_APP_DIR": tmp.name, "CIPOOL_TOKEN_DIR": tmp.name, "PATH": ""}
        self.argv = ["--db", str(self.path), "--config", str(Path(tmp.name) / "config.toml"),
                     "readiness", "--repo", REPO, "--worker", WORKER]

    def test_cli_json_subprocess_is_report_only(self):
        # No App/key/gh or external worker is available in this subprocess.
        mode_before = self.db.is_live()
        state_before = self.path.read_bytes()
        proc = subprocess.run([sys.executable, "-m", "cipool", *self.argv, "--json"],
                              env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual((report["repository"], report["worker"]), (REPO, WORKER))
        self.assertFalse(report["ready"])
        self.assertEqual(self.db.is_live(), mode_before)
        self.assertEqual(self.path.read_bytes(), state_before)
        self.assertEqual(self.db.one("SELECT enabled FROM repos WHERE full_name=?", (REPO,))["enabled"], 0)
        self.assertEqual(self.db.one("SELECT enabled FROM machines WHERE name=?", (WORKER,))["enabled"], 0)

    def test_human_report(self):
        with (patch.dict("os.environ", self.env, clear=True), contextlib.redirect_stdout(io.StringIO()) as stream,
              patch("cipool.readiness.tailscale_configured", return_value=False), self.assertRaises(SystemExit) as exit):
            main(self.argv)
        self.assertEqual(exit.exception.code, 1)
        self.assertIn("not ready", stream.getvalue())
        self.assertIn(f"worker_rootless [{WORKER}] unknown", stream.getvalue())
        self.assertIn("UTC", stream.getvalue())

    def test_exit_success_for_complete_report(self):
        value = {"ready": True, "profile": "rootless-linux-docker", "checks": []}
        with patch("cipool.readiness.report", return_value=value), contextlib.redirect_stdout(io.StringIO()) as stream:
            self.assertIsNone(main(self.argv))
        self.assertIn(": ready", stream.getvalue())
        with patch("cipool.readiness.report", return_value=value), contextlib.redirect_stdout(io.StringIO()) as stream:
            self.assertIsNone(main(self.argv + ["--json"]))
        self.assertEqual(json.loads(stream.getvalue()), value)

    def test_invalid_scope_and_database(self):
        for invalid in ("bad", "invalid?/name", "example-owner/..", REPO + "/extra"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(SystemExit, "OWNER/REPO"):
                main(self.argv[:-3] + [invalid, "--worker", WORKER])
        with self.assertRaisesRegex(SystemExit, "must be positive"):
            main(self.argv + ["--min-free-gib", "0"])
        self.path.unlink()
        with self.assertRaisesRegex(SystemExit, "readable controller database"):
            main(self.argv)
        self.assertFalse(self.path.exists())

    def test_default_db_and_unknown_scope(self):
        target = self.path.with_name("cipool.db")
        self.path.rename(target)
        with patch.dict("os.environ", self.env, clear=True):
            self.assertEqual(readiness.read_scope(None, "example-owner/missing", "missing"), ({}, {}))


class ReadinessAppReadsTests(unittest.TestCase):
    def test_scoped_lookup_and_credential(self):
        app = AppAuth()
        with patch.object(app, "jwt", return_value="fixture-jwt"), patch.object(app, "_api") as api:
            api.side_effect = [(200, {"id": 101}), (201, {"token": "fixture-token"}), (200, {"private": True}),
                               (403, {})]
            self.assertEqual(app.repository_installation(REPO), (200, {"id": 101}))
            self.assertEqual(app.read_installation_repository(101, REPO), (200, {"private": True}))
            self.assertEqual(app.read_installation_repository(101, REPO), (403, None))
        self.assertEqual([call.args[:2] for call in api.call_args_list],
                         [("GET", f"/repos/{REPO}/installation"), ("POST", "/app/installations/101/access_tokens"),
                          ("GET", f"/repos/{REPO}"), ("POST", "/app/installations/101/access_tokens")])
        self.assertEqual(api.call_args_list[1].args[3],
                         {"repositories": ["sample-repo"], "permissions": {"metadata": "read"}})
