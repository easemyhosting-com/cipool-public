"""Offline regression tests using fake GitHub, fake executors and local SQLite."""
import datetime
import http.client
import json
import os
import tempfile
import threading
import unittest
from contextlib import closing

from cipool.db import DB
from cipool.github import GHError
from cipool.machines import sync_machines, validate_runner_config
from cipool.server import apply_change, resolve_bind, serve
from test_cipool import NOW, add_machine, add_repo, make_engine, queue_job


class LiveSafety(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.g, self.shell = make_engine()
        add_repo(self.db, "alice/canary")
        add_machine(self.db, "host", slots=1)

    def tearDown(self):
        self.db._mem.close()

    def test_dispatch_requires_trusted_event_and_workflow(self):
        for index, event in enumerate(("pull_request", "pull_request_target", None, "push"), 1):
            queue_job(self.g, "alice/canary", index)
            run = self.g.runs_["alice/canary"][-1]
            run["event"] = event
            if event == "push":
                run["head_repository"] = None
        self.e.collect()
        self.assertEqual(self.e.dispatch(apply=True), [])
        self.assertEqual(self.g.jit_n, 0)
        queue_job(self.g, "alice/canary", 10)
        self.e.collect()
        self.db.x("UPDATE repos SET workflow_verified=0")
        self.assertEqual(self.e.dispatch(apply=True), [])

    def test_fork_path_regression_matrix(self):
        """Only push, workflow_dispatch and schedule runs whose head is the repository itself get a pool runner."""
        cases = [
            ("push", "alice/canary", True),
            ("workflow_dispatch", "Alice/Canary", True),  # GitHub names compare case-insensitively
            ("push", "evil/canary", False),
            ("push", "alice/canary-fork", False),
            ("push", None, False),
            ("workflow_dispatch", "", False),
            ("pull_request", "alice/canary", False),
            ("pull_request", "evil/canary", False),
            ("pull_request_target", "alice/canary", False),
            ("pull_request_review", "alice/canary", False),
            ("issue_comment", "alice/canary", False),
            ("workflow_run", "alice/canary", False),
            ("repository_dispatch", "alice/canary", False),
            ("schedule", "alice/canary", True),  # always the default branch's own workflow
            ("schedule", "evil/canary", False),
            ("schedule", None, False),
            ("merge_group", "alice/canary", False),
            ("PUSH", "alice/canary", False),  # event names are exact; anything unexpected fails closed
            (None, "alice/canary", False),
        ]
        for index, (event, head, trusted) in enumerate(cases, 1):
            with self.subTest(event=event, head=head):
                self.db.x("DELETE FROM jobs"); self.db.x("DELETE FROM runners")
                self.g.runs_["alice/canary"] = []
                queue_job(self.g, "alice/canary", index)
                run = self.g.runs_["alice/canary"][-1]
                if event is None:
                    del run["event"]
                else:
                    run["event"] = event
                run["head_repository"] = None if head is None else {"full_name": head}
                self.e.collect()
                stored = self.db.q("SELECT is_fork FROM jobs WHERE id=?", (index,))[0]["is_fork"]
                self.assertEqual(stored, 0 if trusted else 1)
                plan = self.e.dispatch(apply=False)
                self.assertEqual(bool(plan), trusted)
        self.assertEqual(self.g.jit_n, 0)

    def test_fork_classification_survives_eventless_listing(self):
        queue_job(self.g, "alice/canary", 1, fork=True)
        self.e.collect()
        run = self.g.runs_["alice/canary"][-1]
        # A later listing that omits the event (and now names the base repository) must not grant trust.
        del run["event"]
        run["head_repository"] = {"full_name": "alice/canary"}
        self.e.collect()
        self.assertEqual(self.db.q("SELECT is_fork FROM jobs WHERE id=1")[0]["is_fork"], 1)
        self.assertEqual(self.e.dispatch(apply=True), [])
        self.assertEqual(self.g.jit_n, 0)

    def test_completed_refetch_without_event_keeps_classification(self):
        queue_job(self.g, "alice/canary", 1, fork=True)
        self.e.collect()
        self.g.runs_["alice/canary"] = []  # the run left the queued/in-progress listings
        self.g.jobs_[1][0]["status"] = "completed"
        self.e.collect()
        row = self.db.q("SELECT status, is_fork FROM jobs WHERE id=1")[0]
        self.assertEqual((row["status"], row["is_fork"]), ("completed", 1))

    def test_up_to_date_poll_and_owner_eligibility_required(self):
        queue_job(self.g, "alice/canary", 1)
        self.e.collect()
        self.assertEqual(len(self.e.dispatch()), 1)
        self.db.x("UPDATE owners SET enabled=0 WHERE login='alice'")
        self.assertEqual(self.e.dispatch(), [])
        self.db.x("UPDATE owners SET enabled=1 WHERE login='alice'")
        self.g.runs_.clear()
        self.e.now = lambda: NOW + 1
        self.e.collect()
        self.assertEqual(self.e.dispatch(), [])

    def test_visibility_change_blocks_runner_and_variable_write(self):
        queue_job(self.g, "alice/canary", 1)
        self.e.collect()
        self.g.repos["alice/canary"] = {"private": False}
        self.e.dispatch(apply=True)
        self.e.router.run(apply=True)
        self.assertEqual(self.g.jit_n, 0)
        self.assertEqual(self.g.vars, {})

    def test_unknown_billing_never_applies_previous_preview(self):
        self.g.usage["alice"] = {"usageItems": [
            {"product": "actions", "sku": "linux", "quantity": 1900}]}
        self.assertEqual(self.e.router.run()[0]["target"], "fleet")
        self.g.fail_usage.add("alice")
        row = self.e.router.run(apply=True)[0]
        self.assertIsNone(row["remaining"])
        self.assertEqual(self.g.vars, {})
        self.g.fail_usage.clear()
        self.g.usage["alice"] = {"unexpected": []}
        self.assertIsNone(self.e.router.run(apply=True)[0]["remaining"])
        self.assertEqual(self.g.vars, {})

    def test_rollover_and_repair_missing_variable(self):
        from cipool.router import HOSTED, fleet_value
        date = datetime.datetime(2026, 12, 31, 23, 59, 59, tzinfo=datetime.timezone.utc)
        self.e.router.now = lambda: date.timestamp()
        self.db.x("UPDATE machines SET probe_checked_at=?", (date.timestamp(),))
        self.g.usage["alice"] = {"year": 2026, "month": 12, "usageItems": [
            {"product": "actions", "sku": "linux", "quantity": 1900}]}
        self.e.router.run(apply=True)
        self.assertEqual(self.g.vars.pop("alice/canary"), fleet_value())
        self.e.router.run(apply=True)
        self.assertEqual(self.g.vars["alice/canary"], fleet_value())
        date += datetime.timedelta(seconds=1)
        self.assertIsNone(self.e.router.run(apply=True)[0]["remaining"])
        self.g.usage["alice"] = {"year": 2027, "month": 1, "usageItems": []}
        self.e.router.run(apply=True)
        self.assertEqual(self.g.vars["alice/canary"], HOSTED)

    def test_spawn_intent_exists_when_registration_starts(self):
        queue_job(self.g, "alice/canary", 1)
        self.e.collect()
        original = self.e.gh.jit_config

        def interrupted(owner, repo, name, labels, **kwargs):
            self.assertEqual(self.db.one("SELECT state FROM runners WHERE name=?", (name,))["state"], "starting")
            _, rid = original(owner, repo, name, labels, **kwargs)
            self.g.runners_[repo] = [{"name": name, "id": rid, "busy": False, "status": "offline"}]
            raise GHError(0, "registration result unavailable")

        self.e.gh.jit_config = interrupted
        self.e.dispatch(apply=True)
        self.assertEqual(self.e._free_machines()[0]["free"], 0)
        self.e.reap(apply=True)
        self.assertEqual(len(self.g.deleted), 1)
        self.assertEqual(self.e._free_machines()[0]["free"], 1)

    def test_cleanup_failure_keeps_reservation(self):
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,runner_id)
                     VALUES('runner','host','alice/canary','stopping',?,2)""", (NOW - 1000,))

        def unavailable(*args):
            raise GHError(503)

        self.e.gh.delete_runner = unavailable
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")

    def test_machine_slot_reduction_cannot_strand_reserved_runners(self):
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('reserved','host','alice/canary','starting',?)", (NOW,))
        err = apply_change(self.db, "machine", {"name": "host", "slots": 0})
        self.assertEqual(err, "slots cannot be lower than the number of active runners")
        self.assertEqual(self.db.one("SELECT slots FROM machines WHERE name='host'")["slots"], 1)
        self.assertEqual(self.e._free_machines()[0]["free"], 0)

    def test_orphan_container_reserves_capacity(self):
        self.shell.containers.add("cipool-untracked")
        self.e.reconcile_machines()
        self.assertEqual(self.e._free_machines()[0]["free"], 0)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "orphan")

    def test_unexpected_labelled_container_is_reported_without_adoption(self):
        self.shell.containers.add("unrelated")
        self.e.reconcile_machines()
        self.e.reconcile_machines()
        self.assertIsNone(self.db.one("SELECT * FROM runners WHERE name='unrelated'"))
        alerts = self.db.q("SELECT resolved_at FROM alerts WHERE kind='unidentified-containers'")
        self.assertEqual(alerts, [{"resolved_at": None}])
        self.shell.containers.clear()
        self.e.reconcile_machines()
        self.assertIsNotNone(self.db.one("SELECT resolved_at FROM alerts WHERE kind='unidentified-containers'")["resolved_at"])

    def test_disable_mode_before_spawn_prevents_registration(self):
        queue_job(self.g, "alice/canary", 1)
        self.e.collect()
        self.db.put("apply", 0)
        self.e.dispatch(apply=True, can_apply=self.db.is_live)
        self.assertEqual(self.g.jit_n, 0)

    def test_repo_disabled_during_identity_check_cannot_register(self):
        queue_job(self.g, "alice/canary", 1)
        self.e.collect()
        require = self.e.gh.require_private_repo

        def disable_after_check(owner, repo, *identity):
            require(owner, repo, *identity)
            self.assertIsNone(apply_change(self.db, "repo", {"full_name": repo, "enabled": False}))

        self.e.gh.require_private_repo = disable_after_check
        plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["action"], "wait")
        self.assertEqual(self.g.jit_n, 0)
        self.assertEqual(self.db.q("SELECT * FROM runners"), [])
        self.assertFalse(self.shell.containers)

    def test_repo_disabled_during_registration_does_not_launch(self):
        queue_job(self.g, "alice/canary", 1)
        self.e.collect()
        register = self.e.gh.jit_config

        def disable_after_registration(owner, repo, *args, **kwargs):
            result = register(owner, repo, *args, **kwargs)
            self.assertIsNone(apply_change(self.db, "repo", {"full_name": repo, "enabled": False}))
            return result

        self.e.gh.jit_config = disable_after_registration
        plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["action"], "wait")
        self.assertEqual(self.g.jit_n, 1)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        self.assertFalse(self.shell.containers)
        self.e.reap(apply=True)
        self.assertEqual(len(self.g.deleted), 1)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")

    def test_worker_drained_during_credential_resolution_cannot_register(self):
        queue_job(self.g, "alice/canary", 1)
        self.e.collect()
        tokens = self.e.gh.tokens
        read_token = tokens.token

        def drain_after_reservation(owner, purpose):
            if self.db.one("SELECT 1 FROM runners WHERE state='starting'"):
                self.assertIsNone(apply_change(self.db, "machine", {"name": "host", "enabled": False}))
            return read_token(owner, purpose)

        tokens.token = drain_after_reservation
        plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["action"], "wait")
        self.assertEqual(self.g.jit_n, 0)
        self.assertEqual(self.db.q("SELECT * FROM runners"), [])
        self.assertFalse(self.shell.containers)

    def test_worker_paused_after_placement_cannot_register(self):
        queue_job(self.g, "alice/canary", 1)
        self.e.collect()
        require = self.e.gh.require_private_repo

        def pause(owner, repo, *identity):
            require(owner, repo, *identity)
            self.assertIsNone(apply_change(self.db, "machine", {"name": "host", "enabled": False}))

        self.e.gh.require_private_repo = pause
        self.e.dispatch(apply=True)
        self.assertEqual(self.g.jit_n, 0)
        self.assertEqual(self.db.q("SELECT * FROM runners"), [])

    def test_worker_paused_during_registration_does_not_launch(self):
        queue_job(self.g, "alice/canary", 1)
        self.e.collect()
        register = self.e.gh.jit_config

        def pause(*args, **kwargs):
            result = register(*args, **kwargs)
            self.assertIsNone(apply_change(self.db, "machine", {"name": "host", "enabled": False}))
            return result

        self.e.gh.jit_config = pause
        self.e.dispatch(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        self.assertFalse(self.shell.containers)

    def test_paused_worker_keeps_busy_runner(self):
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at)
                     VALUES('cipool-test','host','alice/canary','busy',?)""", (NOW,))
        self.shell.containers.add("cipool-test")
        self.assertIsNone(apply_change(self.db, "machine", {"name": "host", "enabled": False}))
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "busy")
        self.assertIn("cipool-test", self.shell.containers)
        self.assertEqual(self.e._free_machines(), [])

    def test_unavailable_tailnet_invalidates_old_online_state(self):
        sync_machines(self.db, self.shell)
        self.assertFalse(self.db.one("SELECT online FROM machines")["online"])

    def test_validation_is_atomic(self):
        self.assertIsNotNone(apply_change(self.db, "machine", {"name": "host", "slots": 2, "class": "other"}))
        self.assertEqual(self.db.one("SELECT slots FROM machines")["slots"], 1)
        self.assertIsNotNone(apply_change(self.db, "mode", {"live": "false"}))
        with self.assertRaises(ValueError):
            validate_runner_config({"image": "", "uid": 0, "gid": 0})

    def test_dashboard_checks_binding_origin_and_body(self):
        for bind in ("0.0.0.0", "::", "192.0.2.2"):
            with self.assertRaises(SystemExit):
                resolve_bind(bind)
        with serve(self.e, "127.0.0.1", 0) as server:
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                with closing(http.client.HTTPConnection("127.0.0.1", server.server_port)) as client:
                    def post(data, extra=None):
                        headers = {"X-CiPool": "1", **(extra or {})}
                        client.request("POST", "/api/mode", body=json.dumps(data), headers=headers)
                        response = client.getresponse()
                        response.read()
                        return response.status
                    self.assertEqual(post({"live": False}, {"Origin": "http://example.invalid"}), 403)
                    self.assertEqual(post([]), 400)
                    self.assertEqual(post({"live": False}), 200)
                    self.assertFalse(self.db.is_live())
            finally:
                server.shutdown()
                t.join()


class OperationLocks(unittest.TestCase):
    def test_one_dispatch_writer_across_database_instances(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "fleet.db")
            one, two = DB(path), DB(path)
            with one.operation("dispatch", blocking=False) as held:
                self.assertTrue(held)
                with two.operation("dispatch", blocking=False) as rejected:
                    self.assertFalse(rejected)
            with two.operation("dispatch", blocking=False) as acquired:
                self.assertTrue(acquired)

    def test_alert_idempotence_in_memory(self):
        db = DB(":memory:")
        self.addCleanup(db._mem.close)
        self.assertTrue(db.raise_alert("test", "machine", "open"))
        self.assertFalse(db.raise_alert("test", "machine", "open"))
        self.assertEqual(len(db.q("SELECT * FROM alerts")), 1)


class ReviewRegressions(unittest.TestCase):
    def setUp(self):
        self.engine, self.db, self.github, _ = make_engine()
        self.addCleanup(self.db._mem.close)
        add_repo(self.db, "alice/canary")
        add_machine(self.db, "host")

    def test_slow_successful_poll_produces_fresh_jobs(self):
        queue_job(self.github, "alice/canary", 1)
        when = [NOW]
        self.engine.now = lambda: when[0]
        run_jobs = self.engine.gh.run_jobs

        def delay(*args):
            when[0] += 60
            return run_jobs(*args)

        self.engine.gh.run_jobs = delay
        self.engine.collect()
        self.assertEqual([job["id"] for job in self.engine.demand()], [1])

    def test_offline_nonbusy_runner_can_be_reaped(self):
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,runner_id)
                     VALUES('runner','host','alice/canary','busy',?,2)""", (NOW - 10,))
        self.github.runners_["alice/canary"] = [{"name": "runner", "id": 2, "busy": False, "status": "offline"}]
        self.engine.collect()
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        self.engine.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")

    def test_full_public_repo_name_is_excluded_from_billing(self):
        add_repo(self.db, "alice/public", enabled=0, private=0)
        self.github.usage["alice"] = {"usageItems": [
            {"product": "actions", "sku": "linux", "repositoryName": "ALICE/public", "quantity": 1900}]}
        self.assertEqual(self.engine.router.run()[0]["used"], 0)

    def test_machine_command_normalizes_subprocess_timeout(self):
        import subprocess
        from unittest.mock import patch
        from cipool.machines import _run

        with patch("cipool.machines.subprocess.run", side_effect=subprocess.TimeoutExpired(["fixture"], 1)):
            with self.assertRaises(TimeoutError):
                _run(["fixture"])

    def test_legacy_mixed_case_credential_path(self):
        from pathlib import Path
        from cipool.appauth import AppAuth

        with tempfile.TemporaryDirectory() as folder:
            users = Path(folder) / "users"
            users.mkdir()
            (users / "ExampleUser.json").write_text('{"expires_at": 0}', encoding="utf-8")
            (users / "ExampleUser.json").chmod(0o600)
            self.assertTrue(AppAuth(directory=folder).user_status("exampleuser")["signed_in"])
