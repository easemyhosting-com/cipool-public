"""Only tailnet peers that carry a configured worker tag can become CIPool workers. Simulated tailnet and GitHub."""
import json
import unittest
from types import SimpleNamespace

from cipool import machines
from cipool.db import DB
from cipool.machines import sync_machines, validate_worker_tags, worker_tagged
from cipool.server import apply_change
from test_cipool import NOW, add_machine, add_repo, make_engine, queue_job
from cipool.engine import Engine

TAG = "tag:cipool-worker"


def tagged_engine(tags):
    """make_engine's controller, rebuilt with tailscale_worker_tags set."""
    e, db, gh_t, sh = make_engine(live=False)
    cfg = dict(e.cfg, tailscale_worker_tags=tags)
    return Engine(db, gh=e.gh, cfg=cfg, run=sh, now=e.now), db, gh_t, sh


def tailnet(*peers):
    """A `tailscale status --json` payload: the controller plus (name, tags) peers, all online Linux."""
    data = {"Self": {"HostName": "ctl", "DNSName": "ctl.example.test", "ID": "self", "OS": "linux",
                     "Tags": ["tag:cipool"]},
            "Peer": {name: {"HostName": name, "DNSName": f"{name}.example.test", "ID": f"id-{name}", "OS": "linux",
                            "Online": True, **({"Tags": list(tags)} if tags is not None else {})}
                     for name, tags in peers}}
    return lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(data), stderr="")


class TagDiscovery(unittest.TestCase):
    def test_discovery_records_each_peers_tags_and_refreshes_them(self):
        db = DB(":memory:")
        sync_machines(db, tailnet(("tagged", [TAG, "tag:other"]), ("plain", None), ("odd", ["not a tag", 7])),
                      self_worker=False)
        rows = {r["name"]: json.loads(r["tags"]) for r in db.q("SELECT name, tags FROM machines")}
        self.assertEqual(rows, {"tagged": ["tag:cipool-worker", "tag:other"], "plain": [], "odd": []})
        # Tagging a machine in Tailscale and refreshing inventory is enough: the next discovery picks it up.
        sync_machines(db, tailnet(("tagged", [TAG]), ("plain", [TAG]), ("odd", None)), self_worker=False)
        rows = {r["name"]: json.loads(r["tags"]) for r in db.q("SELECT name, tags FROM machines")}
        self.assertEqual(rows, {"tagged": [TAG], "plain": [TAG], "odd": []})

    def test_only_discovered_peers_are_restricted(self):
        peer = {"kind": "ssh", "node_id": "id", "tags": "[]"}
        self.assertTrue(worker_tagged(peer, []), "no configured tag admits every peer, as before")
        self.assertFalse(worker_tagged(peer, [TAG]))
        self.assertTrue(worker_tagged(peer | {"tags": json.dumps([TAG])}, [TAG]))
        for other in ({"kind": "static-ssh", "node_id": None}, {"kind": "manual", "node_id": "id"},
                      {"kind": "kubernetes", "node_id": None}, {"kind": "ssh", "node_id": ""}):
            with self.subTest(other=other):
                self.assertTrue(worker_tagged(other | {"tags": "[]"}, [TAG]))
        self.assertFalse(worker_tagged(peer | {"tags": "not json"}, [TAG]))
        # Tailscale tag names are case-insensitive; a non-ASCII lookalike is never folded onto an ASCII tag.
        self.assertTrue(worker_tagged(peer | {"tags": json.dumps(["tag:CIPool-Worker"])}, [TAG]))
        self.assertTrue(worker_tagged(peer | {"tags": json.dumps([TAG])}, ["tag:CIPOOL-WORKER"]))
        self.assertFalse(worker_tagged(peer | {"tags": json.dumps(["tag:cipool-wor\u212aer"])}, ["tag:cipool-worker"]))

    def test_configuration_is_validated(self):
        self.assertEqual(validate_worker_tags([]), [])
        self.assertEqual(validate_worker_tags([TAG]), [TAG])
        for bad in ("tag:cipool-worker", ["cipool-worker"], ["tag:"], [TAG] * 17, [1], ["tag:bad tag"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_worker_tags(bad)
        with self.assertRaises(ValueError):
            tagged_engine("tag:cipool-worker")


class TagAdmission(unittest.TestCase):
    def setUp(self):
        self.e, self.db, _, _ = tagged_engine([TAG])
        add_repo(self.db, "alice/api")
        for name, tags in (("tagged", [TAG]), ("plain", [])):
            self.db.x("""INSERT INTO machines(name,kind,host,node_id,os,arch,enabled,slots,online,probe_checked_at,tags)
                         VALUES(?, 'ssh', ?, ?, 'linux', 'x64', 0, 1, 1, ?, ?)""",
                      (name, f"{name}.example.test", f"id-{name}", NOW, json.dumps(tags)))

    def test_an_untagged_peer_cannot_be_configured_but_can_still_be_drained(self):
        for change in ({"enabled": True}, {"slots": 2}, {"ssh_user": "cipool"}, {"allowed": "alice"}):
            with self.subTest(change=change):
                err = apply_change(self.db, "machine", {"name": "plain", **change}, cfg=self.e.cfg)
                self.assertIn(TAG, err or "")
        self.assertIsNone(apply_change(self.db, "machine", {"name": "tagged", "slots": 2}, cfg=self.e.cfg))
        self.db.x("UPDATE machines SET tags=? WHERE name='tagged'", (json.dumps(["tag:CIPool-Worker"]),))
        self.assertIsNone(apply_change(self.db, "machine", {"name": "tagged", "slots": 3}, cfg=self.e.cfg),
                          "a tag that differs only in case still passes the write guard")
        self.assertIsNone(apply_change(self.db, "machine", {"name": "tagged", "allowed": "alice"}, cfg=self.e.cfg))
        self.db.x("UPDATE machines SET enabled=1 WHERE name='plain'")  # enabled before the tag rule was configured
        self.assertIsNone(apply_change(self.db, "machine", {"name": "plain", "enabled": False}, cfg=self.e.cfg))
        self.assertEqual(self.db.one("SELECT enabled FROM machines WHERE name='plain'")["enabled"], 0)

    def test_a_tag_removed_after_the_check_still_refuses_the_write(self):
        """An inventory refresh can drop the tag between the check and the UPDATE; the UPDATE re-checks it."""
        from unittest import mock
        real = machines.worker_tagged
        for change in ({"slots": 2}, {"allowed": "alice"}):
            with self.subTest(change=change):
                calls = iter([True])  # the first check still sees the tag; later checks read the refreshed row
                with mock.patch.object(machines, "worker_tagged",
                                       side_effect=lambda row, tags: next(calls, None) or real(row, tags)):
                    self.db.x("UPDATE machines SET tags='[]' WHERE name='tagged'")
                    err = apply_change(self.db, "machine", {"name": "tagged", **change}, cfg=self.e.cfg)
                self.assertIsNone(next(calls, None), "the first check used the stub, so the UPDATE guard refused")
                self.assertIn(TAG, err or "")
                row = self.db.one("SELECT slots, allowed FROM machines WHERE name='tagged'")
                self.assertEqual((row["slots"], row["allowed"] or ""), (1, ""))
                self.db.x("UPDATE machines SET tags=? WHERE name='tagged'", (json.dumps([TAG]),))

    def test_an_untagged_peer_gets_no_container_engine_or_health_override(self):
        for write in (lambda: self.e.set_container_engine("plain", "podman"),
                      lambda: self.e.set_health_setting("stuck_runner_s", 600, machine="plain")):
            with self.subTest(write=write), self.assertRaisesRegex(ValueError, TAG):
                write()
        row = self.db.one("SELECT container_runtime, health_override FROM machines WHERE name='plain'")
        self.assertNotEqual(row["container_runtime"], "podman")
        self.assertEqual(row["health_override"] or "", "")
        self.db.x("""UPDATE machines SET health_override='{"stuck_runner_s": 600}' WHERE name='plain'""")
        self.e.set_health_setting("stuck_runner_s", None, machine="plain")  # removing an override stays allowed
        self.assertEqual(self.db.one("SELECT health_override FROM machines WHERE name='plain'")["health_override"], "")
        self.e.set_container_engine("tagged", "podman")
        self.e.set_health_setting("stuck_runner_s", 600, machine="tagged")

    def test_a_tag_removed_after_the_setter_check_still_refuses_the_write(self):
        from unittest import mock
        for write in (lambda: self.e.set_container_engine("tagged", "podman"),
                      lambda: self.e.set_health_setting("stuck_runner_s", 600, machine="tagged")):
            with self.subTest(write=write):
                self.db.x("UPDATE machines SET tags='[]' WHERE name='tagged'")
                # The setter's first check still sees the tag; the write itself must re-check it.
                with mock.patch.object(self.e, "_refuse_untagged", side_effect=[None, ValueError(TAG)]):
                    with self.assertRaisesRegex(ValueError, TAG):
                        write()
                row = self.db.one("SELECT container_runtime, health_override FROM machines WHERE name='tagged'")
                self.assertNotEqual(row["container_runtime"], "podman")
                self.assertEqual(row["health_override"] or "", "")
                self.db.x("UPDATE machines SET tags=? WHERE name='tagged'", (json.dumps([TAG]),))

    def test_an_untagged_peer_is_never_placed_routed_or_checked(self):
        self.db.x("UPDATE machines SET enabled=1")
        self.assertEqual({m["name"] for m in self.e._free_machines()}, {"tagged"})
        self.assertIsNone(self.e.check_machine("plain"))
        self.db.x("UPDATE machines SET enabled=0 WHERE name='tagged'")
        self.assertFalse(self.e.router.pool_online("alice/api"), "an enabled but untagged peer is not capacity")

    def test_the_snapshot_explains_which_peers_are_workers(self):
        state = self.e.snapshot()
        self.assertEqual(state["worker_tags"], [TAG])
        rows = {m["name"]: (m["tags"], m["tagged"]) for m in state["machines"]}
        self.assertEqual(rows["tagged"], ([TAG], True))
        self.assertEqual(rows["plain"], ([], False))

    def test_cli_marks_untagged_peers_and_says_how_to_fix_them(self):
        import contextlib, io
        from cipool import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_machines(self.e, None)
        text = out.getvalue()
        self.assertRegex(text, r"(?m)^tagged\s+no\s+yes\b")
        self.assertRegex(text, r"(?m)^plain\s+no\s+no\b")
        self.assertIn(f"tag the machine with {TAG} in Tailscale, then run `cipool discover`", text)

    def test_without_configured_tags_every_peer_stays_configurable(self):
        e, db, _, _ = make_engine(live=False)
        db.x("""INSERT INTO machines(name,kind,host,node_id,os,slots,tags)
                VALUES('plain','ssh','plain.example.test','id','linux',0,'[]')""")
        self.assertIsNone(apply_change(db, "machine", {"name": "plain", "slots": 1}, cfg=e.cfg))
        self.assertTrue(e.snapshot()["machines"][0]["tagged"])


class TagRemovedDuringDispatch(unittest.TestCase):
    """A refresh can remove the worker tag while a dispatch is under way. Each later gate reads the current row."""

    def setUp(self):
        self.e, self.db, self.g, self.sh = tagged_engine([TAG])
        add_repo(self.db, "alice/hi")
        add_machine(self.db, "box", slots=2)
        self.db.x("UPDATE machines SET kind='ssh', node_id='id-box', tags=? WHERE name='box'", (json.dumps([TAG]),))
        queue_job(self.g, "alice/hi", 1)
        self.e.collect()

    def untag(self):
        self.db.x("UPDATE machines SET tags='[]' WHERE name='box'")

    def test_a_tagged_worker_is_given_a_runner(self):
        self.e.dispatch(apply=True)
        self.assertEqual(self.g.jit_n, 1)

    def test_a_tag_removed_before_the_reservation_blocks_the_runner(self):
        real = self.e._spawn
        def untag_then_spawn(m, *args, **kwargs):
            self.untag()
            return real(m, *args, **kwargs)
        self.e._spawn = untag_then_spawn
        self.e.dispatch(apply=True)
        self.assertEqual(self.g.jit_n, 0)
        self.assertEqual(self.db.q("SELECT * FROM runners"), [])

    def test_a_tag_removed_during_registration_stops_the_launch(self):
        real = self.e.gh.jit_config
        def untag_during_mint(*args, **kwargs):
            result = real(*args, **kwargs)
            self.untag()
            return result
        self.e.gh.jit_config = untag_during_mint
        self.e.dispatch(apply=True)
        self.assertEqual(self.g.jit_n, 1)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")


if __name__ == "__main__":
    unittest.main()
