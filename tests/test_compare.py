"""Hosted versus pool comparison (cipool.recommend.compare, Engine.comparison, `cipool compare`). Simulated data."""
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from cipool import recommend
from cipool.cli import cmd_compare
from test_cipool import NOW, add_repo, make_engine

RATES = {"linux": 0.006, "linux_arm": 0.005, "linux_slim": 0.002, "windows": 0.010, "macos": 0.062}


def row(kind, run, minutes=None, job="build", repo="alice/app", workflow="CI", queue=5):
    return {"repo": repo, "workflow": workflow, "job_name": job, "kind": kind, "run_seconds": run, "queue_seconds": queue,
            "minutes": minutes if minutes is not None else -(-int(run) // 60)}


class Compare(unittest.TestCase):
    def test_prices_pool_runs_at_the_jobs_hosted_time(self):
        rows = [row("linux", 100), row("linux", 120), row("linux", 140),       # hosted median 120 s -> 2 billed min
                row("pool", 480), row("pool", 600)]                            # pool 8 and 10 min
        r = recommend.compare(rows, RATES)
        job = r["jobs"][0]
        self.assertEqual((job["hosted"]["runs"], job["pool"]["runs"]), (3, 2))
        self.assertEqual(job["slowdown"], 4.5)
        self.assertEqual(job["saved_minutes"], 4, "2 pool runs x 2 hosted minutes, not 18 pool minutes")
        self.assertEqual(job["saved_usd"], 0.02)
        self.assertEqual(job["saving_basis"], "hosted median")
        self.assertEqual(job["extra_run_minutes"], 14.0)
        self.assertEqual(r["totals"], {"pool_runs": 2, "hosted_runs": 3, "saved_minutes": 4, "saved_usd": 0.02,
                                       "extra_run_minutes": 14.0, "pool_runs_priced_from_pool_time": 0})

    def test_without_hosted_history_pool_time_stands_in_and_is_flagged(self):
        r = recommend.compare([row("pool", 500, minutes=9)], RATES)
        job = r["jobs"][0]
        self.assertEqual((job["saved_minutes"], job["saving_basis"], job["slowdown"]), (9, "pool time", None))
        self.assertEqual(r["totals"]["pool_runs_priced_from_pool_time"], 1)

    def test_other_runner_kinds_and_untimed_runs(self):
        rows = [row("windows", 60), row("macos", 60), row("self_hosted", 60), row("linux", None, minutes=3),
                row("pool", None, minutes=4)]
        job = recommend.compare(rows, RATES)["jobs"][0]
        self.assertEqual((job["hosted"]["runs"], job["hosted"]["timed_runs"]), (1, 0))
        self.assertEqual(job["saving_basis"], "pool time")
        self.assertEqual(job["saved_minutes"], 4)
        self.assertIsNone(job["extra_run_minutes"])

    def test_jobs_are_kept_apart_by_repository_workflow_and_name(self):
        rows = [row("pool", 60, job="a"), row("pool", 60, job="b"), row("pool", 60, workflow="Other"),
                row("pool", 60, repo="bob/web")]
        self.assertEqual(len(recommend.compare(rows, RATES)["jobs"]), 4)


class EngineAndCli(unittest.TestCase):
    def setUp(self):
        self.e, self.db, _, _ = make_engine()
        self.addCleanup(self.db._mem.close)
        add_repo(self.db, "alice/app")
        add_repo(self.db, "alice/public", private=0)
        for i, (repo, kind, run) in enumerate([("alice/app", "linux", 120), ("alice/app", "pool", 600),
                                               ("alice/public", "pool", 600)]):
            self.db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at,workflow,
                                                job_name,labels,timing_runner,run_seconds,queue_seconds)
                         VALUES(?,?,1,'alice',?,?,?,?,'CI','build','[]',?,?,5)""",
                      (i, i, repo, kind, -(-run // 60), NOW - 60, "hosted" if kind == "linux" else "self_hosted", run))

    def test_engine_reads_private_repositories_in_the_window(self):
        r = self.e.comparison("alice", 7)
        self.assertEqual([job["repo"] for job in r["jobs"]], ["alice/app"])
        self.assertEqual(r["totals"]["saved_minutes"], 2)
        self.assertEqual(r["window"]["label"], "last 7 days")
        self.assertEqual(self.e.comparison("bob")["jobs"], [])
        with self.assertRaises(ValueError):
            self.e.comparison(days=366)

    def test_cli_prints_the_table_and_the_totals(self):
        out = StringIO()
        with redirect_stdout(out):
            cmd_compare(self.e, SimpleNamespace(owner=None, days=None, all=False))
        text = out.getvalue()
        self.assertIn("CI / build", text)
        self.assertIn("5x", text)
        self.assertIn("1 pool run(s) saved about 2 hosted minutes ($0.01", text)
        self.assertIn("8 more minutes of run time", text)


if __name__ == "__main__":
    unittest.main()
