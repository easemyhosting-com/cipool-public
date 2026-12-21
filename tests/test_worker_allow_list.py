"""Per-worker allow-lists: parsing, the change API and enforcement at dispatch (simulated GitHub and workers)."""
from contextlib import closing
import os
import sqlite3
import tempfile
import unittest

from cipool.db import DB
from cipool.machines import machine_allows, parse_allow_list
from cipool.server import apply_change
from test_cipool import NOW, add_machine, add_repo, make_engine, queue_job


class Parsing(unittest.TestCase):
    def test_normalizes_and_dedupes(self):
        self.assertEqual(parse_allow_list(" Alice , bob/Repo.One,alice ,, "), ("alice", "bob/repo.one"))
        self.assertEqual(parse_allow_list(""), ())

    def test_rejects_bad_entries(self):
        for text in ("alice/", "/repo", "a/b/c", "-alice", "alice/..", "al ice", "alice;rm", "x" * 40,
                     ",".join(f"o{i}" for i in range(65)), "a" * 4001):
            with self.subTest(text=text[:20]), self.assertRaises(ValueError):
                parse_allow_list(text)

    def test_matching(self):
        self.assertTrue(machine_allows({"allowed": ""}, "alice/x"))
        self.assertTrue(machine_allows({"allowed": None}, "alice/x"))
        self.assertTrue(machine_allows({"allowed": "alice"}, "Alice/X"))
        self.assertTrue(machine_allows({"allowed": "bob/y,alice/x"}, "alice/x"))
        self.assertFalse(machine_allows({"allowed": "alice/x"}, "alice/y"))
        self.assertFalse(machine_allows({"allowed": "ali"}, "alice/x"))
        self.assertFalse(machine_allows({"allowed": "alice"}, "alice-evil/x"))
        # A stored value that no longer parses allows nothing instead of everything.
        self.assertFalse(machine_allows({"allowed": "bad entry"}, "alice/x"))


class ChangeApi(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        add_machine(self.db, "host")

    def tearDown(self):
        self.db._mem.close()

    def test_stores_normalized_value(self):
        self.assertIsNone(apply_change(self.db, "machine", {"name": "host", "allowed": "Bob/Repo, alice"}))
        self.assertEqual(self.db.one("SELECT allowed FROM machines WHERE name='host'")["allowed"], "alice,bob/repo")
        self.assertIsNone(apply_change(self.db, "machine", {"name": "host", "allowed": ""}))
        self.assertEqual(self.db.one("SELECT allowed FROM machines WHERE name='host'")["allowed"], "")

    def test_rejects_invalid_value_without_writing(self):
        apply_change(self.db, "machine", {"name": "host", "allowed": "alice"})
        for value in ("a/b/c", 5, None, ["alice"]):
            with self.subTest(value=value):
                self.assertIn("invalid allowed", apply_change(self.db, "machine", {"name": "host", "allowed": value}))
        self.assertEqual(self.db.one("SELECT allowed FROM machines WHERE name='host'")["allowed"], "alice")


class Dispatch(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        add_repo(self.db, "alice/app")
        add_repo(self.db, "bob/site")

    def tearDown(self):
        self.db._mem.close()

    def plan(self, apply=False):
        self.e.collect()
        return {item["repo"]: item for item in self.e.dispatch(apply=apply)}

    def test_jobs_only_land_on_workers_that_allow_them(self):
        add_machine(self.db, "alice-box", slots=4)
        add_machine(self.db, "shared", slots=4, cls="opportunistic")
        apply_change(self.db, "machine", {"name": "alice-box", "allowed": "alice"})
        queue_job(self.g, "alice/app", 1)
        queue_job(self.g, "bob/site", 2)
        plan = self.plan()
        self.assertEqual(plan["alice/app"]["machine"], "alice-box")  # always_on preferred
        self.assertEqual(plan["bob/site"]["machine"], "shared")      # skips the alice-only worker

    def test_waits_with_reason_when_no_worker_allows_repo(self):
        add_machine(self.db, "alice-box", slots=4)
        apply_change(self.db, "machine", {"name": "alice-box", "allowed": "alice/app"})
        queue_job(self.g, "bob/site", 1)
        item = self.plan(apply=True)["bob/site"]
        self.assertEqual((item["action"], item["reason"]), ("wait", "No compatible machine allows this repository"))
        self.assertEqual(self.g.jit_n, 0)

    def test_allow_list_edited_before_reservation_blocks_spawn(self):
        add_machine(self.db, "box", slots=2)
        queue_job(self.g, "bob/site", 1)
        self.e.collect()
        real = self.e._spawn
        def edit_then_spawn(m, *args, **kwargs):
            apply_change(self.db, "machine", {"name": "box", "allowed": "alice"})
            return real(m, *args, **kwargs)
        self.e._spawn = edit_then_spawn
        self.e.dispatch(apply=True)
        self.assertEqual(self.g.jit_n, 0)
        self.assertEqual(self.db.q("SELECT * FROM runners"), [])

    def test_allow_list_edited_during_registration_stops_launch(self):
        add_machine(self.db, "box", slots=2)
        queue_job(self.g, "bob/site", 1)
        self.e.collect()
        real = self.e.gh.jit_config
        def edit_during_mint(*args, **kwargs):
            result = real(*args, **kwargs)
            apply_change(self.db, "machine", {"name": "box", "allowed": "alice"})
            return result
        self.e.gh.jit_config = edit_during_mint
        self.e.dispatch(apply=True)
        self.assertEqual(self.g.jit_n, 1)
        self.assertFalse(any("docker run" in " ".join(c) for c in self.sh.cmds))
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")

    def test_revoked_idle_runner_is_reaped_but_busy_runner_finishes(self):
        add_machine(self.db, "box", slots=2)
        for name, state in (("cipool-box-idle", "idle"), ("cipool-box-busy", "busy")):
            self.db.x("INSERT INTO runners(name,machine,repo,runner_id,state,spawned_at,seen_at,labels) "
                      "VALUES(?,?,?,?,?,?,?,?)", (name, "box", "bob/site", 7, state, NOW - 10, NOW - 5, "[]"))
        # Before the change the idle runner is young and covers bob/site, so it is kept.
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name='cipool-box-idle'")["state"], "idle")
        apply_change(self.db, "machine", {"name": "box", "allowed": "alice"})
        self.e.reap(apply=True)
        states = {r["name"]: r["state"] for r in self.db.q("SELECT name, state FROM runners")}
        self.assertEqual(states, {"cipool-box-idle": "gone", "cipool-box-busy": "busy"})

    def test_drain_retires_idle_capacity_and_keeps_late_github_assignment(self):
        add_machine(self.db, "box")
        queue_job(self.g, "bob/site", 1)
        self.e.collect()
        for rid, state in enumerate(("idle", "starting"), 1):
            self.db.x("INSERT INTO runners(name,machine,repo,runner_id,state,spawned_at,seen_at,labels) "
                      "VALUES(?,?,?,?,?,?,?,?)", (f"cipool-{rid}", "box", "bob/site", rid, state, NOW - 10, NOW, "[]"))
        self.g.runners_["bob/site"] = [{"id": 2, "name": "cipool-2", "busy": True}]
        self.assertIsNone(apply_change(self.db, "machine", {"name": "box", "enabled": False}))
        self.e.reap(apply=True)
        self.assertEqual([r["state"] for r in self.db.q("SELECT state FROM runners ORDER BY name")], ["gone", "busy"])
        self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "wait")

    def test_revoked_starting_runner_is_reaped(self):
        add_machine(self.db, "box", slots=2)
        self.db.x("INSERT INTO runners(name,machine,repo,runner_id,state,spawned_at,labels) "
                  "VALUES('cipool-box-new','box','bob/site',7,'starting',?,'[]')", (NOW - 5,))
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "starting")  # still in its grace period
        apply_change(self.db, "machine", {"name": "box", "allowed": "alice"})
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")

    def test_revoked_runner_github_reports_busy_finishes_its_job(self):
        add_machine(self.db, "box", slots=2)
        self.db.x("INSERT INTO runners(name,machine,repo,runner_id,state,spawned_at,labels) "
                  "VALUES('cipool-box-new','box','bob/site',7,'starting',?,'[]')", (NOW - 5,))
        self.g.runners_["bob/site"] = [{"id": 7, "name": "cipool-box-new", "busy": True}]
        apply_change(self.db, "machine", {"name": "box", "allowed": "alice"})
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "busy")
        self.assertEqual(self.g.deleted, [])

    def test_revoked_idle_runner_no_longer_covers_demand(self):
        add_machine(self.db, "box", slots=2)
        add_machine(self.db, "other", slots=2)
        self.db.x("INSERT INTO runners(name,machine,repo,runner_id,state,spawned_at,seen_at,labels) "
                  "VALUES('r1','box','bob/site',7,'idle',?,?,?)",
                  (NOW - 10, NOW - 5, '["self-hosted","fleet"]'))
        queue_job(self.g, "bob/site", 1)
        self.assertEqual(self.plan()["bob/site"]["action"], "covered")
        apply_change(self.db, "machine", {"name": "box", "allowed": "alice"})
        item = self.plan()["bob/site"]
        self.assertEqual((item["action"], item["machine"]), ("spawn", "other"))


class Migration(unittest.TestCase):
    def test_existing_database_gains_empty_allow_list(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "old.db")
            with closing(sqlite3.connect(path)) as c, c:
                c.execute("CREATE TABLE machines(name TEXT PRIMARY KEY, kind TEXT DEFAULT 'ssh', host TEXT,"
                          " enabled INTEGER DEFAULT 0, slots INTEGER DEFAULT 0)")
                c.execute("INSERT INTO machines(name, host) VALUES('old', 'old.test')")
            c.close()
            db = DB(path)
            self.assertEqual(db.one("SELECT allowed FROM machines WHERE name='old'")["allowed"], "")
            self.assertTrue(machine_allows(db.one("SELECT * FROM machines"), "anyone/repo"))


if __name__ == "__main__":
    unittest.main()
