"""Simulated rollback rehearsal. GitHub and the worker runtime are fakes."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from test_cipool import NOW, FakeTokens, add_machine, add_repo, make_engine, queue_job

from cipool import live
from cipool.db import DB
from cipool.engine import Engine
from cipool.github import GH
from cipool.router import FENCE_GRACE_SECONDS, HOSTED, fleet_value
from cipool.server import apply_change

OWNER = "alice"
REPO = f"{OWNER}/rehearsal"
REPO_ID = 42
VARIABLE_PATH = f"/repos/{REPO}/actions/variables/CI_RUNNER"


def submit_workflow(github, run_id, now):
    """Model the workflow's runs-on expression once, when GitHub creates the job."""
    labels = json.loads(github.vars.get(REPO, HOSTED))
    queue_job(github, REPO, run_id, labels=[labels] if isinstance(labels, str) else labels, created=now)
    if labels == "ubuntu-latest":
        github.runs_[REPO][-1]["status"] = "in_progress"
        github.jobs_[run_id][0].update(status="in_progress", runner_name="GitHub Actions")


class RoutingRehearsal(unittest.TestCase):
    def test_delayed_pool_write_after_offline_restore_survives_controller_restart(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "cipool.db"
        engine, db, github, shell = make_engine(path=path)
        cfg = engine.cfg
        add_repo(db, REPO)
        add_machine(db, "worker")
        db.x("UPDATE repos SET github_id=? WHERE full_name=?", (REPO_ID, REPO))
        github.repos[REPO] = {"id": REPO_ID}
        # A job queued for the pool before the maintainer changed routing.
        github.vars[REPO] = fleet_value()
        submit_workflow(github, run_id=1, now=NOW - 60)
        github.vars[REPO] = json.dumps("ubuntu-24.04")
        github.usage[OWNER] = {"usageItems": [
            {"product": "Actions", "sku": "Actions Linux", "unitType": "Minutes",
             "quantity": 1900, "repositoryName": "rehearsal"},
        ]}
        editor = GH(FakeTokens(), transport=github)
        delayed = []

        def interrupt_after_send(method, url, headers, body):
            if method == "PATCH" and url.endswith(VARIABLE_PATH):
                delayed.append((method, url, headers, body))
                self.assertEqual(json.loads(body)["value"], fleet_value())
                self.assertIsNone(apply_change(db, "mode", {"live": False}))
                self.assertIsNone(apply_change(db, "repo", {"full_name": REPO, "restore_hosted": True}))
                # The request already left the controller. GitHub can still apply it after the controller exits.
                raise KeyboardInterrupt
            return github(method, url, headers, body)

        def restore_in_github():
            editor.require_private_repo(OWNER, REPO, REPO_ID)
            self.assertTrue(editor.set_variable(OWNER, REPO, HOSTED, create=False))
            self.assertEqual(editor.get_variable(OWNER, REPO), HOSTED)

        engine.gh.transport = interrupt_after_send
        with self.assertRaises(KeyboardInterrupt):
            engine.router.run(apply=db.is_live(), can_apply=db.is_live, repo_filter=REPO)
        self.assertEqual(len(delayed), 1)
        db.close()

        restore_in_github()

        now = NOW
        reopened = DB(path)
        controller = Engine(reopened, gh=GH(FakeTokens(), transport=github), cfg=cfg, run=shell, now=lambda: now)
        self.assertIsNone(live.startup(controller))
        self.assertFalse(reopened.is_live())
        intent = "SELECT state,restore_requested,github_id FROM routing_write_intents WHERE repo=?"
        self.assertEqual(reopened.one(intent, (REPO,)), {"state": "sending", "restore_requested": 1,
                                                       "github_id": REPO_ID})
        count = len(github.calls)
        controller.router.run(apply=reopened.is_live(), can_apply=reopened.is_live, repo_filter=REPO)
        self.assertEqual(reopened.one(intent, (REPO,)), {"state": "ambiguous", "restore_requested": 1,
                                                       "github_id": REPO_ID})
        self.assertEqual(reopened.one("SELECT github_id FROM manual_recoveries WHERE repo=?", (REPO,)),
                         {"github_id": REPO_ID})
        self.assertIsNone(reopened.one("SELECT 1 FROM managed_variables WHERE repo=?", (REPO,)))
        alert = "SELECT resolved_at FROM alerts WHERE kind='routing-write-ambiguous' AND key=?"
        self.assertEqual(reopened.one(alert, (REPO,)), {"resolved_at": None})
        self.assertTrue(all(method == "GET" for method, _ in github.calls[count:]))
        count = len(github.calls)
        self.assertIn("may still reach GitHub", controller.router.confirm_hosted(REPO))
        self.assertEqual(len(github.calls), count)

        # The request arrives after both the first manual read-back and the controller restart.
        self.assertEqual(github(*delayed.pop())[0], 204)
        now += max(cfg["router_interval_s"], FENCE_GRACE_SECONDS)
        self.assertEqual(editor.get_variable(OWNER, REPO), fleet_value())
        count = len(github.calls)
        controller.router.run(apply=reopened.is_live(), can_apply=reopened.is_live, repo_filter=REPO)
        self.assertIn("set it in GitHub", controller.router.confirm_hosted(REPO))
        self.assertTrue(all(method == "GET" for method, _ in github.calls[count:]))
        self.assertIsNotNone(reopened.one(intent, (REPO,)))

        restore_in_github()
        now += cfg["router_interval_s"]
        self.assertEqual(editor.get_variable(OWNER, REPO), HOSTED)
        count = len(github.calls)
        self.assertIsNone(controller.router.confirm_hosted(REPO))
        self.assertEqual([method for method, _ in github.calls[count:]], ["GET", "GET", "GET"])
        self.assertIsNone(reopened.one(intent, (REPO,)))
        self.assertIsNone(reopened.one("SELECT 1 FROM manual_recoveries WHERE repo=?", (REPO,)))
        self.assertIsNotNone(reopened.one(alert, (REPO,))["resolved_at"])
        self.assertEqual(reopened.one("SELECT enabled,workflow_verified,ci_runner FROM repos WHERE full_name=?", (REPO,)),
                         {"enabled": 0, "workflow_verified": 0, "ci_runner": HOSTED})

        submit_workflow(github, run_id=2, now=now)
        queued, = editor.run_jobs(OWNER, REPO, 1)
        hosted, = editor.run_jobs(OWNER, REPO, 2)
        self.assertEqual((queued["status"], queued["labels"]), ("queued", json.loads(fleet_value())))
        self.assertEqual((hosted["status"], hosted["labels"], hosted["runner_name"]),
                         ("in_progress", ["ubuntu-latest"], "GitHub Actions"))
        self.assertEqual(controller.dispatch(apply=reopened.is_live(), can_apply=reopened.is_live), [])
        self.assertEqual(github.jit_n, 0)
        self.assertEqual(shell.cmds, [])
