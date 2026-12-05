import json
import unittest
from types import SimpleNamespace

from cipool.engine import Engine
from cipool.machines import sync_ssh_hosts, validate_ssh_hosts
from cipool.server import apply_change
from test_cipool import NOW, add_repo, make_engine, queue_job


class SSHInventory(unittest.TestCase):
    def setUp(self):
        existing, self.db, self.github, self.shell = make_engine(live=False)
        self.addCleanup(self.db._mem.close)
        self.hosts = {"worker-a": "worker-a.example.test"}
        cfg = {**existing.cfg, "ssh_hosts": self.hosts}
        self.engine = Engine(self.db, gh=existing.gh, cfg=cfg, run=self.shell, now=lambda: NOW)

    def test_dashboard_worker_persists_disabled_with_selected_capacity(self):
        self.engine.add_ssh_worker("worker-b", "worker-b.example.test", "builder", 2, "opportunistic")
        with self.assertRaises(ValueError):
            self.engine.add_ssh_worker("alias", "WORKER-B.example.test", "builder", 1, "always_on")
        with self.assertRaises(ValueError):
            self.engine.add_ssh_worker("alias", "worker-a.example.test", "builder", 1, "always_on")
        self.engine.discover()
        worker = self.db.one("SELECT * FROM machines WHERE name='worker-b'")
        self.assertEqual((worker["kind"], worker["enabled"], worker["slots"], worker["class"]),
                         ("manual", 0, 2, "opportunistic"))
        self.assertEqual(self.engine._free_machines(), [])
        self.assertIsNone(apply_change(self.db, "machine", {"name": "worker-b", "enabled": True}))
        self.engine.reconcile_machines()
        self.assertEqual([(machine["name"], machine["free"]) for machine in self.engine._free_machines()],
                         [("worker-b", 2)])

    def test_explicit_host_supports_shared_queue_without_tailscale(self):
        self.engine.discover()
        row = self.db.one("SELECT * FROM machines")
        self.assertEqual((row["kind"], row["enabled"], row["online"]), ("static-ssh", 0, 0))
        self.assertIsNone(apply_change(self.db, "machine", {
            "name": "worker-a", "enabled": True, "slots": 1, "ssh_user": "builder",
        }))
        add_repo(self.db, "alice/project")
        queue_job(self.github, "alice/project", 1)
        self.engine.tick()
        plan = self.engine.last_plan
        self.assertEqual(plan[0]["machine"], "worker-a")
        commands = self.shell.cmds
        self.assertTrue(any(command[0] == "ssh" and "StrictHostKeyChecking=yes" in command
                            and "builder@worker-a.example.test" in command for command in commands))
        self.assertEqual(self.github.jit_n, 0)
        self.assertEqual(self.db.one("SELECT online,last_seen FROM machines"), {"online": 1, "last_seen": NOW})
        self.hosts.clear()
        self.engine.tick()
        self.assertEqual(self.db.one("SELECT enabled,online FROM machines"), {"enabled": 0, "online": 0})
        self.assertEqual(self.engine.last_plan[0]["action"], "wait")

    def test_probe_failure_removes_host_from_pool(self):
        self.engine.discover()
        self.db.x("UPDATE machines SET enabled=1,slots=1,online=1")
        self.engine.run = lambda *args, **kw: SimpleNamespace(returncode=1, stdout="", stderr="")
        self.engine.reconcile_machines()
        self.assertEqual(self.db.one("SELECT online FROM machines")["online"], 0)
        self.assertEqual(self.engine._free_machines(), [])

    def test_tailnet_does_not_overwrite_static_identity(self):
        self.engine.discover()
        data = {"Self": {"HostName": "worker-a", "DNSName": "worker-a.example.test", "ID": "fixture"},
                "Peer": {"peer": {"HostName": "alias", "DNSName": "worker-a.example.test", "ID": "other"}}}
        self.engine.run = lambda *args, **kw: SimpleNamespace(returncode=0, stdout=json.dumps(data))
        self.engine._sync_inventory()
        self.assertEqual(self.db.q("SELECT name,kind FROM machines"), [{"name": "worker-a", "kind": "static-ssh"}])

    def test_rejects_invalid_and_reassigned_destinations(self):
        for config in ({"worker": "-option"}, {"worker": "user@host"}, {"one": "host", "two": "HOST"}):
            with self.assertRaises(ValueError):
                validate_ssh_hosts(config)
        self.engine.discover()
        with self.assertRaises(ValueError):
            sync_ssh_hosts(self.db, {"worker-a": "different.example.test"})

    def test_connection_checks_separate_network_and_runner_access(self):
        from unittest.mock import patch

        self.engine.discover()
        result = SimpleNamespace(returncode=255, stdout="", stderr="Connection refused")
        self.engine.run = lambda *args, **kw: result
        with patch("cipool.machines.socket.create_connection", side_effect=AssertionError("direct probe")):
            self.assertEqual(self.engine.check_machine("worker-a")["status"], "unreachable")
            result.stderr = "Permission denied (publickey)"
            self.assertEqual(self.engine.check_machine("worker-a")["status"], "worker_access")
            result.returncode = 1
            self.assertEqual(self.engine.check_machine("worker-a")["status"], "docker_access")
            result.returncode = 0
            self.assertEqual(self.engine.check_machine("worker-a")["status"], "ready")
        row, = self.engine.snapshot()["machines"]
        self.assertTrue(row["in_inventory"])
        self.assertEqual(row["connection"], {"status": "ready", "checked_at": NOW, "container_runtime": "docker"})
        self.assertFalse(row["enabled"])
        self.assertFalse(row["online"])
        self.hosts.clear()
        row, = self.engine.snapshot()["machines"]
        self.assertFalse(row["in_inventory"])
        self.assertIsNone(row["connection"])
        self.assertIsNone(self.engine.check_machine("worker-a"))
        self.hosts["worker-a"] = "worker-a.example.test"
        self.db.x("UPDATE machines SET ssh_user='worker' WHERE name='worker-a'")
        self.assertIsNone(self.engine.snapshot()["machines"][0]["connection"])
        self.assertIsNone(self.engine.check_machine("unknown"))


class ManualWorkerAddress(unittest.TestCase):
    def test_tailnet_sync_never_rewrites_a_manual_worker_address(self):
        import json as _json
        from types import SimpleNamespace as NS
        from cipool.db import DB
        from cipool.machines import sync_machines
        db = DB(":memory:")
        db.x("INSERT INTO machines(name,kind,host,ssh_user,slots) VALUES('box','manual','box.example.test','ci',2)")
        data = {"Self": {"HostName": "ctl", "DNSName": "ctl.example.test", "ID": "self"},
                "Peer": {"p": {"HostName": "box", "DNSName": "other.example.test", "ID": "peer", "Online": True}}}
        sync_machines(db, lambda *a, **k: NS(returncode=0, stdout=_json.dumps(data), stderr=""))
        row = db.one("SELECT kind, host FROM machines WHERE name='box'")
        self.assertEqual((row["kind"], row["host"]), ("manual", "box.example.test"))


class ContainerController(unittest.TestCase):
    def test_controller_node_is_not_a_local_worker_when_self_worker_is_off(self):
        import json as _json
        from types import SimpleNamespace as NS
        from cipool.db import DB
        from cipool.machines import sync_machines
        data = {"Self": {"HostName": "ctl", "DNSName": "ctl.example.test", "ID": "self"},
                "Peer": {"p": {"HostName": "box", "DNSName": "box.example.test", "ID": "peer", "Online": True}}}
        shell = lambda *a, **k: NS(returncode=0, stdout=_json.dumps(data), stderr="")
        db = DB(":memory:")
        self.assertEqual(sync_machines(db, shell, self_worker=True), 2)
        self.assertEqual(db.one("SELECT kind FROM machines WHERE name='ctl'")["kind"], "local")
        self.assertEqual(sync_machines(db, shell, self_worker=False), 1)
        rows = {r["name"]: (r["kind"], r["online"]) for r in db.q("SELECT name,kind,online FROM machines")}
        self.assertEqual(rows, {"ctl": ("local", 0), "box": ("ssh", 1)})

    def test_nodes_that_cannot_run_docker_are_not_offered(self):
        import json as _json
        from types import SimpleNamespace as NS
        from cipool.db import DB
        from cipool.machines import sync_machines
        peers = {str(i): {"HostName": f"n{i}", "DNSName": f"n{i}.example.test", "ID": f"id{i}", "OS": os_name,
                          "Online": True}
                 for i, os_name in enumerate(["linux", "macOS", "windows", "android", "iOS", ""])}
        data = {"Self": {"HostName": "ctl", "DNSName": "ctl.example.test", "ID": "self", "OS": "linux"}, "Peer": peers}
        db = DB(":memory:")
        db.x("INSERT INTO machines(name,kind,host,os,enabled) VALUES('old-phone','ssh','p.example.test','android',0)")
        db.x("INSERT INTO machines(name,kind,host,os,enabled,slots) VALUES('kept','ssh','k.example.test','windows',1,1)")
        db.x("INSERT INTO machines(name,kind,host,os,enabled) VALUES('draining','ssh','d.example.test','windows',0)")
        db.x("INSERT INTO runners(name,machine,repo,state) VALUES('cipool-draining-1','draining','alice/a','stopping')")
        sync_machines(db, lambda *a, **k: NS(returncode=0, stdout=_json.dumps(data), stderr=""), self_worker=False)
        names = {r["name"] for r in db.q("SELECT name FROM machines")}
        self.assertEqual(names, {"n0", "n1", "n5", "kept", "draining"}, "opted-in rows and rows with runners stay")
