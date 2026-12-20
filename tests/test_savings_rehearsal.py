"""Rehearse monthly savings with simulated GitHub responses and the real SQLite ledger."""
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from cipool import cli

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

    def test_month_to_date_cli_and_overview_round_once_across_accounts(self):
        add_repo(self.db, "bob/site")
        for index, repo in enumerate(("alice/api", "bob/site"), start=3):
            self.github.runs[repo] = [run(index, created=NOW - 300)]
            self.github.all_jobs[index] = [
                dict(job(index * 10, NOW - 120, 60, labels=("self-hosted",), runner="cipool-one"),
                     workflow_name="CI", name="build")
            ]
            self.assertIsNotNone(self.ledger.sync(repo.split("/")[0]))

        state = self.controller.snapshot()
        self.assertEqual([o["pool_saved_usd"] for o in state["owners"]], [0.01, 0.01])
        # Two one-minute jobs at $0.006/min cost $0.012, rounded once for the fleet.
        self.assertEqual(state["pool_saved_usd"], 0.01)
        self.assertEqual(state["pool_saved_usd"], self.controller.comparison(days=0)["totals"]["saved_usd"])
        for scope, count in (([], 2), (["--owner", "alice"], 1)):
            with self.subTest(scope=scope), redirect_stdout(StringIO()) as output, \
                    patch.object(cli, "DB", return_value=self.db), \
                    patch.object(cli, "load_config", return_value=self.controller.cfg), \
                    patch.object(cli, "Engine", return_value=self.controller):
                cli.main(["compare", "--days", "0", *scope])
                self.assertIn(f"month to date: {count} pool run(s) saved about {count} hosted minutes ($0.01",
                              output.getvalue())
                self.assertEqual("bob/site" in output.getvalue(), not scope)

    def test_snapshot_keeps_one_cutoff_when_the_month_changes_during_collection(self):
        self.assertIsNotNone(self.ledger.sync("alice"))
        # The snapshot starts in this month. Every subsequent clock read is in the next.
        ticks = iter([NOW])
        with patch.object(self.controller, "now", side_effect=lambda: next(ticks, NOW + 32 * 86400)):
            state = self.controller.snapshot()
        self.assertEqual(state["now"], NOW)
        self.assertEqual(state["owners"][0]["pool_minutes"], 13)
        self.assertEqual(state["pool_saved_usd"], 0.08)

    def test_loss_of_repository_access_hides_history_without_deleting_it(self):
        self.assertIsNotNone(self.ledger.sync("alice"))
        self.assertEqual(self.overview()["pool_jobs"], 2)
        self.assertTrue(self.controller.recommendations("alice", days=0)["recommendations"])
        self.db.x("UPDATE repos SET accessible=0 WHERE full_name='alice/api'")
        self.assertEqual(self.controller.comparison("alice", days=0)["jobs"], [])
        self.assertEqual(self.controller.recommendations("alice", days=0)["recommendations"], [])
        self.assertEqual(self.overview()["pool_saved_usd"], 0)
        self.assertEqual(self.ledger.summary("alice")["pool_jobs"], 2)
