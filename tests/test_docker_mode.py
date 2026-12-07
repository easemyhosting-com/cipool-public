"""The probe reports whether each worker's Docker daemon runs rootless, and `cipool machines` shows it."""
import contextlib
import io
import unittest
from types import SimpleNamespace

from cipool import cli
from cipool.maint import maintain
from cipool.machines import LocalExecutor
from tests.test_cipool import add_machine, make_engine


def _probe_output(engine_shell, out):
    original = engine_shell.__call__

    def run(cmd, input=None, timeout=60):
        if "docker info" in " ".join(cmd):
            engine_shell.cmds.append(cmd)
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        return original(cmd, input=input, timeout=timeout)
    return run


class DockerMode(unittest.TestCase):
    def mode_after_probe(self, out):
        e, db, _, sh = make_engine(live=False)
        add_machine(db, "worker-a")
        e.run = _probe_output(sh, out)
        e.reconcile_machines()
        return db.one("SELECT docker_mode, arch FROM machines WHERE name='worker-a'")

    def test_probe_reports_docker_platform_without_storing_daemon_identity(self):
        for name, os_name, runtime in (
            ("colima-fixture", "Ubuntu", "colima"),
            ("linux-fixture", "Linux", "docker"),
            ("desktop-fixture", "Docker Desktop", "docker_desktop"),
        ):
            with self.subTest(runtime=runtime):
                executor = LocalExecutor({"kind": "local"}, {}, lambda *a, **kw:
                                         SimpleNamespace(returncode=0, stdout=f"29.9|aarch64||{name}|{os_name}"))
                self.assertEqual(executor.ping(), (True, "29.9|aarch64|"))
                self.assertEqual(executor.runtime, runtime)

    def test_new_podman_worker_is_selected_and_uses_one_engine_for_its_lifecycle(self):
        e, db, _, _ = make_engine(live=False)
        self.addCleanup(db._mem.close)
        add_machine(db, "worker-a", enabled=0)
        db.x("UPDATE machines SET arch='', probe_checked_at=NULL WHERE name='worker-a'")
        commands = []

        def run(args, input=None, timeout=60):
            command = args[-1]
            commands.append((command, input))
            if command.startswith("docker info "):
                return SimpleNamespace(returncode=127, stdout="", stderr="")
            if command.startswith("podman info "):
                return SimpleNamespace(returncode=0, stdout="4.9.3|amd64|rootless", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        e.run = run
        self.assertEqual(e.check_machine("worker-a")["container_runtime"], "podman")
        db.x("UPDATE machines SET enabled=1, ever_enabled=1 WHERE name='worker-a'")
        e.reconcile_machines()
        worker = db.one("SELECT * FROM machines WHERE name='worker-a'")
        self.assertEqual((worker["container_runtime"], worker["docker_mode"], worker["arch"]),
                         ("podman", "rootless", "x64"))
        # The lifetime watchdog wraps the launch; it has its own tests in test_machines_paths.py.
        executor = LocalExecutor(worker, e.cfg["runner"] | {"read_only_root": True, "worker_lifetime_watchdog": False},
                                 run)
        executor.start("cipool-fixture", "alice/example", "SYNTHETIC")
        executor.stop("cipool-fixture")
        maintain(db, e.cfg, run, apply=True)
        self.assertEqual([cmd for cmd, _ in commands if cmd.startswith("docker")],
                         [commands[0][0]])
        launch, body = next((cmd, value) for cmd, value in commands if cmd.startswith("podman run "))
        self.assertEqual(body, "SYNTHETIC\n")
        self.assertIn("--read-only-tmpfs=false", launch)
        self.assertIn(",U,mode=0700", launch)
        self.assertNotIn("uid=", launch)
        for prefix in ("podman ps ", "podman rm ", "podman system df ", "podman pull ", "podman container prune "):
            self.assertTrue(any(cmd.startswith(prefix) for cmd, _ in commands), prefix)

    def test_docker_failure_does_not_try_another_engine(self):
        for returncode, machine in (
            (1, {"kind": "local"}),
            (127, {"kind": "local", "ever_enabled": 1}),
            (127, {"kind": "local", "container_runtime": "colima"}),
        ):
            with self.subTest(returncode=returncode, machine=machine):
                commands = []

                def run(args, input=None, timeout=60):
                    commands.append(args[-1])
                    return SimpleNamespace(returncode=returncode, stdout="", stderr="")

                executor = LocalExecutor(machine, {}, run)
                self.assertFalse(executor.ping()[0])
                self.assertEqual(len(commands), 1)
                self.assertTrue(commands[0].startswith("docker info "))

    def test_engine_override_requires_disabled_worker_without_active_runners(self):
        e, db, _, _ = make_engine(live=False)
        self.addCleanup(db._mem.close)
        add_machine(db, "worker-a")
        with self.assertRaises(ValueError):
            e.set_container_engine("worker-a", "podman")
        db.x("UPDATE machines SET enabled=0 WHERE name='worker-a'")
        db.x("""INSERT INTO runners(name, machine, state) VALUES('fixture-runner', 'worker-a', 'busy')""")
        with self.assertRaises(ValueError):
            e.set_container_engine("worker-a", "podman")
        db.x("UPDATE runners SET state='gone'")
        e.set_container_engine("worker-a", "podman")
        self.assertEqual(db.one("SELECT container_runtime, probe_checked_at FROM machines"),
                         {"container_runtime": "podman", "probe_checked_at": None})

    def test_container_architecture_takes_precedence_over_host_architecture(self):
        self.assertEqual(self.mode_after_probe("29.9|aarch64||colima|Ubuntu")["arch"], "arm64")

    def test_rootless_daemon_is_recorded(self):
        self.assertEqual(self.mode_after_probe("27.0|x86_64|rootless\n")["docker_mode"], "rootless")

    def test_system_daemon_is_recorded_as_rootful(self):
        self.assertEqual(self.mode_after_probe("27.0|x86_64|\n")["docker_mode"], "rootful")

    def test_two_field_probe_leaves_mode_unknown(self):
        self.assertEqual(self.mode_after_probe("27.0|x86_64")["docker_mode"], "")

    def test_mode_follows_a_converted_worker(self):
        e, db, _, sh = make_engine(live=False)
        add_machine(db, "worker-a")
        e.run = _probe_output(sh, "27.0|x86_64|\n")
        e.reconcile_machines()
        e.run = _probe_output(sh, "27.0|x86_64|rootless\n")
        e.reconcile_machines()
        self.assertEqual(db.one("SELECT docker_mode FROM machines")["docker_mode"], "rootless")

    def test_failed_probe_keeps_last_known_mode(self):
        e, db, _, sh = make_engine(live=False)
        add_machine(db, "worker-a")
        db.x("UPDATE machines SET docker_mode='rootless'")
        e.run = lambda cmd, input=None, timeout=60: SimpleNamespace(returncode=1, stdout="", stderr="down")
        e.reconcile_machines()
        self.assertEqual(db.one("SELECT docker_mode FROM machines")["docker_mode"], "rootless")

    def test_probe_asks_docker_for_the_rootless_security_option(self):
        seen = []
        ex = LocalExecutor({"name": "w", "kind": "local"}, {},
                           lambda cmd, input=None, timeout=60: seen.append(cmd) or
                           SimpleNamespace(returncode=0, stdout="27.0|x86_64|rootless", stderr=""))
        self.assertEqual(ex.ping(), (True, "27.0|x86_64|rootless"))
        self.assertIn('{{if eq . "name=rootless"}}rootless{{end}}', seen[0][-1])

    def test_snapshot_and_machines_command_show_mode(self):
        e, db, *_ = make_engine(live=False)
        add_machine(db, "worker-a")
        add_machine(db, "worker-b")
        db.x("UPDATE machines SET docker_mode='rootless' WHERE name='worker-a'")
        modes = {m["name"]: m["docker_mode"] for m in e.snapshot()["machines"]}
        self.assertEqual(modes, {"worker-a": "rootless", "worker-b": ""})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_machines(e, None)
        lines = out.getvalue().splitlines()
        self.assertIn("docker", lines[0])
        self.assertIn("rootless", next(x for x in lines if x.startswith("worker-a")))
        self.assertIn("unknown", next(x for x in lines if x.startswith("worker-b")))


if __name__ == "__main__":
    unittest.main()
