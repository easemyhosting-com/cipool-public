"""SIMULATED: the worker-backend interface and its selection by machine kind. Nothing touches real hosts."""
import os, sys, unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import machines

IMAGE = "registry.example/runner@sha256:" + "a" * 64
CFG = {"image": IMAGE, "uid": 1000, "gid": 1000, "entrypoint": "/usr/local/bin/cipool-runner"}
METHODS = ("check_connection", "ping", "capacity", "list", "start", "stop")


class Selection(unittest.TestCase):
    def test_docker_kinds_map_to_the_docker_executors(self):
        expected = {"local": machines.LocalExecutor, "ssh": machines.SSHExecutor,
                    "static-ssh": machines.SSHExecutor, "manual": machines.SSHExecutor}
        for kind, cls in expected.items():
            backend = machines.executor_for({"name": "w", "kind": kind, "host": "w.example.test"}, CFG)
            self.assertIs(type(backend), cls, kind)
            self.assertIsInstance(backend, machines.WorkerBackend)

    def test_unknown_or_missing_kind_is_refused(self):
        for machine in ({"name": "w", "kind": "vm"}, {"name": "w", "kind": ""}, {"name": "w"},
                        {"name": "w", "kind": None}):
            with self.assertRaisesRegex(ValueError, "unknown worker kind"):
                machines.executor_for(machine, CFG)

    def test_every_backend_implements_the_interface(self):
        for kind, cls in machines.BACKENDS.items():
            for method in METHODS:
                self.assertIsNot(getattr(cls, method), getattr(machines.WorkerBackend, method), (kind, method))

    def test_base_interface_is_abstract(self):
        base = machines.WorkerBackend({"name": "w", "kind": "x"}, CFG)
        for method, args in (("check_connection", ()), ("ping", ()), ("capacity", ()), ("list", ()),
                             ("start", ("r", "o/r", "jit")), ("stop", ("r",))):
            with self.assertRaises(NotImplementedError):
                getattr(base, method)(*args)

    def test_backend_receives_the_injected_run(self):
        calls = []

        def run(cmd, input=None, timeout=60):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout="r1\nr2\n", stderr="")
        self.assertEqual(machines.executor_for({"name": "w", "kind": "local"}, CFG, run).list(), {"r1", "r2"})
        self.assertEqual(len(calls), 1)


class CheckMachineUnknownKind(unittest.TestCase):
    def test_connection_check_on_an_unknown_kind_reports_unreachable(self):
        from cipool.db import DB
        from cipool.engine import Engine, DEFAULTS
        import json
        db = DB(":memory:")
        self.addCleanup(db._mem.close)
        db.x("INSERT INTO machines(name,kind,host) VALUES('w','vm','w.example.test')")
        gh = SimpleNamespace(tokens=SimpleNamespace(accounts=lambda: []))
        engine = Engine(db, gh=gh, cfg=json.loads(json.dumps(DEFAULTS)), run=lambda *a, **k: None, now=lambda: 0)
        self.assertEqual(engine.check_machine("w")["status"], "unreachable")


if __name__ == "__main__":
    unittest.main()
