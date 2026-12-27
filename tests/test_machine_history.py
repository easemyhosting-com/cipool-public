"""Simulated worker changes against the real SQLite schema."""
import io
import json
import unittest
from contextlib import redirect_stdout
from email.message import Message
from types import SimpleNamespace
from unittest.mock import patch

from cipool import machine_history as history, machines, server
from cipool.cli import cmd_history
from test_cipool import add_machine, make_engine


class MachineHistory(unittest.TestCase):
    def setUp(self):
        self.engine, self.db, _, _ = make_engine(live=False)
        self.addCleanup(self.db._mem.close)

    def test_rollback_includes_history(self):
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.db.transaction() as c:
                c.execute("INSERT INTO machines(name, kind) VALUES('node', 'local')")
                history.record(c, "node", "add", None, history.read(c, "node"))
                raise RuntimeError("abort")
        self.assertFalse(self.db.q("SELECT * FROM machines"))
        self.assertFalse(history.recent(self.db))

    def test_redacted_backend_and_unavailable_login(self):
        row = {"backend": json.dumps({"kubeconfig": "/example/private", "namespace": "workers"})}
        value = history.state(row)["backend"]
        self.assertNotIn("/example/private", value)
        self.assertRegex(json.loads(value)["kubeconfig"], r"^sha256:[a-f0-9]{16}$")
        self.assertEqual(history.state({"backend": "broken"})["backend"], "<invalid>")
        with patch("getpass.getuser", side_effect=OSError):
            self.assertEqual(history.cli_actor(), "local")

    def test_checks_and_probes_record_only_new_runtime_and_architecture(self):
        add_machine(self.db, "node", kind="manual")
        self.db.x("UPDATE machines SET arch='', container_runtime=''")
        self.engine.reconcile_machines()
        self.engine.reconcile_machines()
        self.assertEqual([r["action"] for r in history.recent(self.db)], ["probe-arch", "probe-runtime"])
        self.db.x("UPDATE machines SET container_runtime=''")
        self.engine.check_machine("node", source="dashboard", actor="operator")
        self.assertEqual(history.recent(self.db)[0]["action"], "check-runtime")

    def test_actions_and_removal_survive_worker(self):
        e = self.engine
        e.add_ssh_worker("node", "node.example.test", "builder", 1, "always_on")
        e.set_container_engine("node", "podman", actor="operator", source="cli")
        e.set_health_setting("auto_unblock", "reap", machine="node")
        e.remove_worker("node")
        rows = history.recent(self.db)
        self.assertEqual([r["action"] for r in rows],
                         ["remove-worker", "health-override", "container-engine", "add-worker"])
        self.assertEqual((rows[2]["actor"], rows[2]["source"]), ("operator", "cli"))
        for row, side in ((rows[0], "new"), (rows[-1], "old")):
            self.assertEqual(set(row["changes"]), set(history.TRACKED))
            self.assertTrue(all(v[side] is None for v in row["changes"].values()))

    def test_only_successful_changes_are_visible(self):
        add_machine(self.db, "node")
        def change(slots):
            return server.apply_change(self.db, "machine", {"name": "node", "slots": slots},
                                       actor="operator", source="dashboard")
        self.assertIsNone(change(3))
        self.assertIsNone(change(3))
        self.db.x("INSERT INTO runners(name,machine,state) VALUES('job','node','busy')")
        self.assertIsNotNone(change(0))
        row, = self.engine.snapshot()["machine_changes"]
        self.assertEqual((row["actor"], row["source"]), ("operator", "dashboard"))
        self.assertEqual(row["changes"], {"slots": {"old": 2, "new": 3}})

    def test_inventory_ignores_heartbeat_and_cli_filters(self):
        peer = dict(self=False, name="peer", host="peer.test", node_id="id", os="linux", online=True)
        with patch.object(machines, "tailscale_status", return_value=(None, [peer])):
            machines.sync_machines(self.db)
            peer["online"] = False
            machines.sync_machines(self.db)
            peer["tags"] = ["tag:worker"]
            machines.sync_machines(self.db)
        for _ in range(2):
            machines.sync_ssh_hosts(self.db, {"other": "other.example.test"})
        self.assertEqual(len(history.recent(self.db)), 3)
        row, = history.recent(self.db, "peer", 1)
        self.assertEqual(list(row["changes"]), ["tags"])
        output = io.StringIO()
        with redirect_stdout(output):
            cmd_history(self.engine, SimpleNamespace(machine="peer", limit=1))
        self.assertIn("sync-machines", output.getvalue())
        self.assertNotIn("other", output.getvalue())
        for limit in (0, 501):
            with self.assertRaises(SystemExit):
                cmd_history(self.engine, SimpleNamespace(machine=None, limit=limit))

    def test_forwarded_actor_requires_a_single_address_on_configured_host(self):
        host = "dashboard.example.test"
        email = "operator" + "@" + "example.test"
        for url, request_host, values, expected in (
                ("https://" + host, host, [email], email),
                ("", host, [email], "local"),
                ("https://" + host, "localhost", [email], "local"),
                ("https://" + host, host, [], "local"),
                ("https://" + host, host, [email, email], "local"),
                ("https://" + host, host, [email + ", " + email], "local"),
                ("https://" + host, host, ["invalid"], "local")):
            with patch.dict("os.environ", CIPOOL_DASHBOARD_URL=url):
                handler = server.make_handler(self.engine)
            request = object.__new__(handler)
            request.headers = Message()
            request.headers["Host"] = request_host
            for value in values:
                request.headers["X-Forwarded-Email"] = value
            self.assertEqual(request._dashboard_actor(), expected)
