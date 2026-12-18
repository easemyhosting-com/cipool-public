"""Rehearse monthly savings with simulated GitHub responses and the real SQLite ledger."""
import unittest

from test_usage_ledger import NOW, START, add_repo, engine, job, run


class SavingsRehearsal(unittest.TestCase):
    def setUp(self):
        self.controller, self.db, self.github = engine()
        self.addCleanup(self.db._mem.close)
        self.ledger = self.controller.router.ledger
        add_repo(self.db, "alice/api")
        self.github.runs["alice/api"] = [run(1, created=START - 3600), run(2, created=NOW - 1800)]
        self.github.all_jobs[1] = [
            dict(job(11, START - 600, 480, runner="hosted"), workflow_name="CI", name="build"),
            dict(job(12, START - 30, 61, labels=(), runner="unclassified"), workflow_name="CI", name="build"),
        ]
        self.github.all_jobs[2] = [
            dict(job(21, NOW - 1200, 600, labels=("self-hosted",), runner="cipool-one"),
                 workflow_name="CI", name="build"),
            dict(job(22, NOW - 500, 121, labels=("self-hosted",), runner="cipool-two"),
                 workflow_name="CI", name="lint"),
        ]

    def overview(self):
        return next(o for o in self.controller.snapshot()["owners"] if o["login"] == "alice")

    def test_late_runner_metadata_reprices_only_the_matching_job(self):
        self.assertIsNotNone(self.ledger.sync("alice"))
        owner = self.overview()
        self.assertEqual((owner["unknown_minutes"], owner["hosted_minutes"]), (2, 0))
        self.assertEqual(owner["pool_saved_usd"], 0.08)  # (10 + 3) * 0.006
        # A legacy completed-attempt marker must not hide this month's unknown job.
        self.db.x("INSERT INTO usage_runs(run_id,run_attempt,repo) VALUES(1,1,'alice/api')")
        self.github.all_jobs[1][1]["labels"] = ["ubuntu-latest"]
        for _ in range(2):  # repeated collection must not duplicate jobs or revert the repair
            self.assertIsNotNone(self.ledger.sync("alice"))
            owner = self.overview()
            self.assertEqual((owner["unknown_minutes"], owner["hosted_minutes"], owner["pool_jobs"]), (0, 2, 2))
            report = self.controller.comparison("alice", days=0)
            self.assertEqual([(r["job"], r["saving_basis"], r["saved_minutes"]) for r in report["jobs"]],
                             [("build", "hosted median", 2), ("lint", "pool time", 3)])
            self.assertEqual(report["totals"]["saved_usd"], 0.03)
            self.assertEqual(owner["pool_saved_usd"], report["totals"]["saved_usd"])

    def test_loss_of_repository_access_hides_history_without_deleting_it(self):
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertEqual(self.overview()["pool_jobs"], 2)
        self.assertTrue(self.controller.recommendations("alice", days=0)["recommendations"])
        self.db.x("UPDATE repos SET accessible=0 WHERE full_name='alice/api'")
        self.assertEqual(self.controller.comparison("alice", days=0)["jobs"], [])
        self.assertEqual(self.controller.recommendations("alice", days=0)["recommendations"], [])
        self.assertEqual(self.overview()["pool_saved_usd"], 0)
        self.assertEqual(self.ledger.summary("alice")["pool_jobs"], 2)
