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

from cipool import egress, readiness
from cipool.appauth import AppAuth, app_manifest
from cipool.cli import main
from cipool.db import DB
from cipool.engine import load_config
from cipool.github import GHError

REPO = "example-owner/sample-repo"
WORKER = "example-worker"
IMAGE = "example.invalid/runner@sha256:" + "a" * 64
NOW = 50_000
TARGET_ARGS = [f"{category}=192.0.2.{index}:443" for index, category in enumerate(egress.CATEGORIES, 1)]


def process(out="", err="", code=0):
    return subprocess.CompletedProcess([], code, out, err)


SOCKET = "unix:///run/user/1000/docker.sock"


def info_json(security=("name=seccomp,profile=builtin", "name=rootless"), *,
              daemon_type="linux", daemon_system="Sample Linux", daemon_id="fixture"):
    return json.dumps({"id": daemon_id, "type": daemon_type, "system": daemon_system, "security": security})


def docker_info(*args, endpoint=SOCKET, **kwargs):
    return process(f"{endpoint}\n{info_json(*args, **kwargs)}")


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
        return docker_info()
    if "df -Pk" in cmd:
        return process("Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                       "/dev/sample 20000000 3000000 17000000 15% /var/lib/docker\n")
    if "image pull" in cmd:
        return process()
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

    def report(self, *, ready=False, **options):
        options = {"probe_worker": True, "probe_github": True, "app": self.app, "tokens": self.tokens} | options
        value = readiness.report(self.cfg, REPO, WORKER, self.stored_repo, self.machine,
                                 run=self.runtime, clock=lambda: NOW, **options)
        self.assertEqual(value["ready"], ready)
        self.assertNotIn("fixture-credential", json.dumps(value))
        return by_name(value["checks"])

    def test_scoped_runtime_report(self):
        rows = self.report()
        verified = {"app_installation", "repository_access", "required_permissions", "worker_rootless",
                    "ssh_host_key", "disk", "image_cached", "image_version", "tailscale_version"}
        self.assertEqual({key for key, row in rows.items() if row["status"] == "pass"}, verified)
        self.assertEqual({rows[key]["checked_at"] for key in verified}, {NOW})
        self.assertEqual({rows[key]["scope"] for key in verified}, {REPO, WORKER})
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

    def test_egress_readiness_fails_for_reachable_prohibited_fixture(self):
        targets = egress.targets_from_args(TARGET_ARGS)
        def run(argv, **kwargs):
            if "run --rm" in argv[-1]:
                self.assertTrue(argv[-1].startswith(readiness.pinned_docker(SOCKET, "docker run")))
                self.assertNotIn("context inspect", argv[-1])
                return process(json.dumps({"ipv6": False, "outcomes": outcomes}))
            return fake_runner(argv, **kwargs)

        self.runtime.side_effect = run
        for denied in (True, False):
            with self.subTest(denied=denied):
                outcomes = ["connected", "blocked" if denied else "connected", *(["blocked"] * 4)]
                value = readiness.report(self.cfg, REPO, WORKER, self.stored_repo, self.machine,
                                         probe_worker=True, probe_github=True, egress_targets=targets,
                                         run=self.runtime, app=self.app, tokens=self.tokens, clock=lambda: NOW)
                self.assertNotIn("docker_binding", value)
                self.assertEqual(value["ready"], denied)
                rows = by_name(value["checks"])
                self.assertEqual(rows["image_pull"]["status"], "pass")
                self.assertEqual(rows["egress"]["status"], "pass" if denied else "fail")
                self.assertTrue(rows["egress"]["required"])
                self.assertEqual(rows["egress"]["checked_at"], NOW)
                self.assertEqual(rows["egress_tailnet_ipv4"]["status"], rows["egress"]["status"])
                self.assertNotIn("192.0.2.", json.dumps(value))

    def test_daemon_binding_is_only_returned_to_the_live_gate(self):
        for capture in (False, True):
            report = readiness.report(self.cfg, REPO, WORKER, self.stored_repo, self.machine,
                                      probe_worker=True, run=self.runtime, clock=lambda: NOW,
                                      app=self.app, tokens=self.tokens, capture_binding=capture)
            self.assertEqual(report.get("docker_binding"), [SOCKET, "fixture"] if capture else None)
            self.assertNotIn(SOCKET, json.dumps(report["checks"]))

    def test_egress_launches_on_the_daemon_that_passed_the_rootless_check(self):
        verified = "unix:///run/user/2000/docker.sock"
        launches, pinned = [], []

        def run(argv, **kwargs):
            if "SecurityOptions" in argv[-1]:
                return docker_info(endpoint=verified)
            if any(probe in argv[-1] for probe in ("df -Pk", "image inspect", "image pull")):
                pinned.append(argv[-1])
            if "run --rm" in argv[-1]:
                launches.append(argv[-1])
                return process(json.dumps({"ipv6": False, "outcomes": ["connected", *(["blocked"] * 5)]}))
            return fake_runner(argv, **kwargs)

        self.runtime.side_effect = run
        self.report(ready=True, egress_targets=egress.targets_from_args(TARGET_ARGS))
        self.assertEqual(len(launches), 1)
        prefix = f"unset DOCKER_CONTEXT DOCKER_HOST\nexport DOCKER_HOST={verified}\n"
        self.assertTrue(launches[0].startswith(prefix + "docker run"))
        # Disk, registry pull, and image cache evidence all use the same daemon.
        self.assertEqual(len(pinned), 4)
        self.assertEqual(pinned[1], prefix + "docker image pull --quiet -- " + IMAGE)
        self.assertTrue(all(cmd.startswith(prefix) and "context inspect" not in cmd for cmd in pinned + launches))

    def test_no_container_on_unverified_worker_or_invalid_image(self):
        probes = {"egress_targets": egress.targets_from_args(TARGET_ARGS)}
        rows = self.report(probe_worker=False, **probes)
        self.assertIn("Verify rootless", rows["egress"]["reason"])
        self.cfg["runner"]["image"] = "latest"
        self.assertEqual(self.report(**probes)["egress"]["status"], "unknown")
        self.assertTrue(all("run --rm" not in call.args[0][-1] and "image pull" not in call.args[0][-1]
                            for call in self.runtime.call_args_list))

    def test_cached_image_cannot_substitute_for_registry_pull(self):
        targets = egress.targets_from_args(TARGET_ARGS)

        def run(argv, **kwargs):
            if "image pull" in argv[-1]:
                return process(err="private registry error detail", code=1)
            if "run --rm" in argv[-1]:
                return process(json.dumps({"ipv6": False, "outcomes": ["connected", *(["blocked"] * 5)]}))
            return fake_runner(argv, **kwargs)

        self.runtime.side_effect = run
        rows = self.report(egress_targets=targets)
        self.assertEqual(rows["image_cached"]["status"], "pass")
        self.assertEqual(rows["egress"]["status"], "pass")
        self.assertEqual(rows["image_pull"]["status"], "unknown")
        self.assertNotIn("private registry error detail", json.dumps(rows))

        self.runtime.reset_mock()
        rows = self.report(egress_targets=targets, min_free_gib=100)
        self.assertEqual(rows["disk"]["status"], "fail")
        self.assertEqual(rows["image_pull"]["status"], "unknown")
        self.assertTrue(all("image pull" not in call.args[0][-1] for call in self.runtime.call_args_list))

    def test_pull_timeout_and_recovery_require_fresh_cache_and_version_evidence(self):
        targets = egress.targets_from_args(TARGET_ARGS)
        pulls = []

        def run(argv, **kwargs):
            if "image pull" in argv[-1]:
                pulls.append((argv[-1], kwargs["timeout"]))
                if len(pulls) == 1:
                    raise TimeoutError("private registry detail")
                return process()
            if "image inspect" in argv[-1]:
                return inspection
            if "run --rm" in argv[-1]:
                return process(json.dumps({"ipv6": False, "outcomes": ["connected", *(["blocked"] * 5)]}))
            return fake_runner(argv, **kwargs)

        self.runtime.side_effect = run
        valid = process("2.339.1\n")
        cases = [
            (valid, "unknown", "pass", "pass", False),
            (process(err="No such image", code=1), "pass", "fail", "unknown", False),
            (process("latest"), "pass", "pass", "unknown", False),
            (valid, "pass", "pass", "pass", True),
        ]
        for attempt, (inspection, pull, cache, version, ready) in enumerate(cases, 1):
            with self.subTest(attempt=attempt):
                rows = self.report(egress_targets=targets, ready=ready)
                self.assertEqual(len(pulls), attempt)
                self.assertEqual(pulls[-1], (readiness.pinned_docker(SOCKET, "docker image pull --quiet -- " + IMAGE), 60))
                self.assertEqual(rows["image_pull"]["status"], pull)
                self.assertEqual(rows["image_pull"]["checked_at"], NOW)
                self.assertEqual(rows["image_cached"]["status"], cache)
                self.assertEqual(rows["image_version"]["status"], version)
                self.assertEqual(rows["egress"]["status"], "pass")
                self.assertNotIn("private registry detail", json.dumps(rows))

    def test_disk_headroom_is_checked_again_after_image_pull(self):
        targets = egress.targets_from_args(TARGET_ARGS)
        disk_reads = 0

        def run(argv, **kwargs):
            nonlocal disk_reads
            if "df -Pk" in argv[-1]:
                disk_reads += 1
                available = 6_000_000 if disk_reads == 1 else 4_000_000
                return process(f"Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                               f"/dev/sample 20000000 3000000 {available} 15% /var/lib/docker\n")
            if "run --rm" in argv[-1]:
                return process(json.dumps({"ipv6": False, "outcomes": ["connected", *( ["blocked"] * 5)]}))
            return fake_runner(argv, **kwargs)

        self.runtime.side_effect = run
        rows = self.report(egress_targets=targets, min_free_gib=5)
        self.assertEqual(disk_reads, 2)
        self.assertEqual(rows["image_pull"]["status"], "pass")
        self.assertEqual(rows["disk"]["status"], "fail")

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

    def test_live_repository_identity_cannot_change_under_an_admitted_name(self):
        self.stored_repo["github_id"] = 12
        private_repo = self.app.read_installation_repository.return_value[1]
        for repository_id, expected in ((12, "pass"), (13, "fail"), (None, "fail")):
            with self.subTest(repository_id=repository_id):
                self.app.read_installation_repository.return_value = 200, private_repo | {"id": repository_id}
                self.assertEqual(self.report()["repository_access"]["status"], expected)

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
        for machine in ({}, self.machine | {"kind": "static-ssh"}):
            with self.subTest(machine=machine):
                self.machine = machine
                rows = self.report()
                self.assertEqual(rows["worker_rootless"]["status"], "unknown")
                self.assertIn("current inventory", rows["worker_rootless"]["reason"])
        # A Kubernetes row without valid backend settings gets the Kubernetes profile, all required and unknown.
        self.machine = self.machine | {"kind": "kubernetes"}
        rows = self.report()
        self.assertNotIn("worker_rootless", rows)
        for check in ("worker_connection", "k8s_access", "k8s_admission", "image_pull", "egress"):
            self.assertEqual(rows[check]["status"], "unknown")
            self.assertTrue(rows[check]["required"])
        self.assertIn("configured Kubernetes worker", rows["worker_connection"]["reason"])
        self.machine = {"kind": "static-ssh", "name": WORKER, "host": "worker.example.invalid"}
        self.cfg["ssh_hosts"] = {WORKER: self.machine["host"]}
        self.assertEqual(self.report()["ssh_host_key"]["status"], "pass")
        self.machine = {"kind": "local"}
        rows = self.report()
        self.assertEqual(rows["ssh_host_key"]["status"], "not_applicable")
        self.assertFalse(rows["ssh_host_key"]["required"])
        self.assertEqual(rows["worker_rootless"]["status"], "pass")

    def test_configured_engine_and_cached_mode_do_not_verify_rootless(self):
        self.machine = {"kind": "local", "container_runtime": "docker", "docker_mode": "rootless",
                        "probe_checked_at": NOW}
        rows = self.report(probe_worker=False)
        self.assertEqual(rows["worker_runtime_config"]["status"], "configured")
        self.assertFalse(rows["worker_runtime_config"]["required"])
        self.assertEqual(rows["worker_rootless"]["status"], "unknown")
        self.assertTrue(rows["worker_rootless"]["required"])
        self.assertIsNone(rows["worker_rootless"]["checked_at"])
        self.assertNotEqual(rows["worker_rootless"]["source"], rows["worker_runtime_config"]["source"])
        self.runtime.assert_not_called()

    def test_rootful_and_unknown_runtime_override_cached_rootless_mode(self):
        self.machine = {"kind": "local", "container_runtime": "docker", "docker_mode": "rootless"}
        for info, status in ((docker_info(["name=seccomp,profile=builtin", "name=userns"]), "fail"),
                             (docker_info(), "pass"),
                             (docker_info(daemon_id=""), "unknown"),
                             (docker_info(daemon_id=None), "unknown"),
                             (docker_info(daemon_type="windows"), "fail"),
                             (docker_info(daemon_system="Docker Desktop"), "fail"),
                             (docker_info(daemon_type=None), "unknown"),
                             (docker_info(daemon_type=""), "unknown"),
                             (docker_info(daemon_system=None), "unknown"),
                             (docker_info(daemon_system=""), "unknown"),
                             (docker_info(security=None), "unknown"),
                             (docker_info(security=[]), "unknown"),
                             (docker_info(security="name=rootless"), "unknown"),
                             (docker_info(security=["name=rootless", 9]), "unknown"),
                             (docker_info(security=["name=rootless", "unexpected"]), "unknown"),
                             (docker_info(security=["name=rootless", "name="]), "unknown"),
                             (docker_info(endpoint="tcp://worker.example.invalid:2376"), "unknown"),
                             (docker_info(endpoint=""), "unknown"),
                             (process(SOCKET), "unknown"),
                             (process("[]"), "unknown"),
                             (process("legacy"), "unknown"),
                             (process(err="private error", code=1), "unknown"),
                             (TimeoutError("private error"), "unknown")):
            def run(argv, **kwargs):
                if "SecurityOptions" in argv[-1]:
                    if isinstance(info, Exception):
                        raise info
                    return info
                return fake_runner(argv, **kwargs)

            with self.subTest(info=info):
                self.runtime.side_effect = run
                rows = self.report()
                mode = rows["worker_rootless"]
                self.assertEqual(mode["status"], status)
                self.assertTrue(mode["required"])
                self.assertEqual(mode["checked_at"], NOW)
                self.assertNotIn("private error", mode["reason"])
                if status != "pass":
                    self.assertEqual(rows["disk"]["status"], "unknown")
                    self.assertEqual(rows["image_cached"]["status"], "unknown")

    def test_non_linux_host_and_unavailable_os_evidence(self):
        self.machine = {"kind": "local", "os": "linux"}
        for output, status in (("Darwin", "fail"), ("", "unknown")):
            with self.subTest(output=output):
                self.runtime.reset_mock()
                self.runtime.return_value = process(output)
                self.runtime.side_effect = None
                row = self.report()["worker_rootless"]
                self.assertEqual(row["status"], status)
                self.runtime.assert_called_once_with(["sh", "-c", "uname -s"], input=None, timeout=12)

    def test_podman_is_outside_the_initial_profile(self):
        self.machine = {"kind": "local", "container_runtime": "podman", "docker_mode": "rootless"}
        row = self.report()["worker_rootless"]
        self.assertEqual(row["status"], "fail")
        self.assertEqual(row["source"], "worker engine selection")
        self.assertIn("Podman", row["reason"])
        self.runtime.assert_not_called()

    def test_probe_requires_a_local_socket_before_docker_info(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = Path(tmp) / "docker"
            docker.write_text("#!/bin/sh\n"
                              'case "$1" in\n'
                              '    context) printf "%s\\n" "$FIXTURE_ENDPOINT"; exit "$FIXTURE_CONTEXT_EXIT" ;;\n'
                              '    --host) [ -z "${DOCKER_CONTEXT:-}${DOCKER_HOST:-}" ] && [ "$3" = info ] &&\n'
                              '            printf "%s\\n" "$2" > "$FIXTURE_HOST_LOG" && printf "%s\\n" "$FIXTURE_INFO" ;;\n'
                              'esac\n')
            docker.chmod(0o700)
            for settings, verified in (
                ({}, True),
                ({"DOCKER_HOST": "unix:///other.sock", "FIXTURE_CONTEXT_EXIT": "1"}, True),
                ({"DOCKER_HOST": "tcp://worker.example.invalid:2376"}, False),
                ({"FIXTURE_ENDPOINT": "ssh://worker.example.invalid"}, False),
                ({"FIXTURE_CONTEXT_EXIT": "1"}, False),
                ({"DOCKER_CONTEXT": "sample", "DOCKER_HOST": "tcp://worker.example.invalid:2376"}, True),
                ({"DOCKER_CONTEXT": "sample", "DOCKER_HOST": "unix:///other.sock",
                  "FIXTURE_ENDPOINT": "ssh://worker.example.invalid"}, False),
            ):
                with self.subTest(settings=settings):
                    host_log = Path(tmp) / "host.log"
                    host_log.unlink(missing_ok=True)
                    env = {"PATH": tmp, "FIXTURE_ENDPOINT": SOCKET, "FIXTURE_HOST_LOG": str(host_log),
                           "FIXTURE_CONTEXT_EXIT": "0", "FIXTURE_INFO": info_json()} | settings
                    proc = subprocess.run(["/bin/sh", "-c", readiness.DOCKER_RUNTIME], env=env,
                                          capture_output=True, text=True, timeout=5)
                    self.assertEqual(proc.returncode, 0 if verified else 1)
                    if verified:
                        # The endpoint printed for later launches is the one docker info read.
                        endpoint = host_log.read_text().strip()
                        self.assertEqual(proc.stdout.strip(), f"{endpoint}\n{env['FIXTURE_INFO']}")
                    else:
                        self.assertEqual(proc.stdout.strip(), "")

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
                result = readiness.tailscale_check(True, lambda *args, **kw: process(output), NOW, "worker")
                self.assertEqual(result["status"], "unknown")
        with patch("cipool.readiness.tailscale_configured", return_value=True):
            result = readiness.tailscale_check(False, fake_runner, NOW, "worker")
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

    def test_cli_rootless_probe_preserves_controller_and_worker_state(self):
        self.db.x("UPDATE machines SET docker_mode='rootful' WHERE name=?", (WORKER,))
        state_before = self.path.read_bytes()
        real_report = readiness.report
        run = Mock(side_effect=fake_runner)
        with (patch.dict("os.environ", self.env, clear=True), contextlib.redirect_stdout(io.StringIO()) as stream,
              patch("cipool.readiness.tailscale_configured", return_value=False),
              patch("cipool.readiness.report", side_effect=lambda *a, **kw: real_report(*a, run=run, **kw)),
              self.assertRaises(SystemExit) as exit):
            main(self.argv + ["--probe-worker", "--json"])
        self.assertEqual(exit.exception.code, 1)
        rows = by_name(json.loads(stream.getvalue())["checks"])
        self.assertEqual(rows["worker_rootless"]["status"], "pass")
        self.assertEqual(self.path.read_bytes(), state_before)
        self.assertEqual(run.call_args_list[1].args[0][-1], readiness.DOCKER_RUNTIME)
        self.assertEqual(len(run.call_args_list), 3)

    def test_egress_opt_in_and_target_validation(self):
        with self.assertRaisesRegex(SystemExit, "requires --probe-egress"):
            main(self.argv + ["--egress-target", TARGET_ARGS[0]])
        with self.assertRaisesRegex(SystemExit, "unicast IP address"):
            main(self.argv + ["--probe-egress", "--egress-target", "tailnet=bad"])
        value = {"ready": False, "profile": "rootless-linux-docker",
                 "repository": REPO, "worker": WORKER, "checks": []}
        with (patch("cipool.readiness.report", return_value=value) as report,
              contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as error):
            main(self.argv + ["--probe-egress", "--egress-target", TARGET_ARGS[0]])
        self.assertEqual(error.exception.code, 1)
        self.assertTrue(report.call_args.kwargs["probe_worker"])
        self.assertEqual(report.call_args.kwargs["egress_targets"], egress.targets_from_args(TARGET_ARGS[:1]))

    def test_human_report(self):
        with (patch.dict("os.environ", self.env, clear=True), contextlib.redirect_stdout(io.StringIO()) as stream,
              patch("cipool.readiness.tailscale_configured", return_value=False), self.assertRaises(SystemExit) as exit):
            main(self.argv)
        self.assertEqual(exit.exception.code, 1)
        self.assertIn("not ready", stream.getvalue())
        self.assertIn(f"worker_rootless [{WORKER}] unknown", stream.getvalue())
        self.assertIn("UTC", stream.getvalue())

    def test_exit_success_for_complete_report(self):
        value = {"ready": True, "profile": "rootless-linux-docker",
                 "repository": REPO, "worker": WORKER, "checks": []}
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
