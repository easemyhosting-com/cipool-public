"""SIMULATED: a small runner waiting for a job whose small approval ended is stopped before that job is placed again."""
import unittest
from unittest import mock

from cipool import capacity, sizes
from cipool.engine import Engine
from cipool.github import GHError
from test_size_labels import Setup, own
from test_cipool import NOW


class StopWaitingSmallRunner(Setup):
    def start_small(self):
        self.queue(1, [own(1)])
        self.e.collect()
        plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["size"], "small")
        name = self.db.one("SELECT name FROM runners WHERE size='small'")["name"]
        self.db.x("UPDATE runners SET state='idle', seen_at=? WHERE name=?", (NOW, name))
        self.g.runners_["alice/app"] = [{"id": 101, "name": name, "busy": False}]
        return name

    def revert(self):
        self.db.x("UPDATE job_sizes SET size='standard', reverted_at=?, reason='it ran out of memory'", (NOW,))

    def row(self, name):
        return self.db.one("SELECT state, stop_reason FROM runners WHERE name=?", (name,))

    def test_a_reverted_job_holds_until_its_waiting_small_runner_is_gone(self):
        name = self.start_small()
        self.revert()
        self.e._withdraw_small_runners()
        self.assertEqual(dict(self.row(name)), {"state": "stopping", "stop_reason": "its job runs standard now"})
        plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["action"], "wait")
        self.assertIn("small runner started for it is being removed", plan[0]["reason"])
        self.assertEqual(self.db.one("SELECT COUNT(*) c FROM runners WHERE state!='gone'")["c"], 1)
        # The existing cleanup removes it once its launch window has ended; then the job starts standard.
        self.e.reap(apply=True)
        self.assertEqual(self.row(name)["state"], "stopping")
        later = NOW + 3600
        self.e.now = lambda: later
        self.db.x("UPDATE machines SET capacity_checked_at=?, probe_checked_at=?", (later, later))
        self.e.reap(apply=True)
        self.e.collect()
        self.assertEqual(self.row(name)["state"], "gone")
        self.assertTrue(any(path.endswith("/actions/runners/101") for path in self.g.deleted))
        plan = self.e.dispatch(apply=True)
        self.assertEqual((plan[0]["action"], plan[0]["size"]), ("spawn", "standard"))

    def test_a_runner_withdrawn_while_github_answers_is_never_started(self):
        self.queue(1, [own(1)])
        self.e.collect()
        answer = self.e.gh.jit_config_with_labels

        def slow(*args, **kwargs):
            result = answer(*args, **kwargs)
            self.e.set_job_size("alice/app", "CI", "test", "standard")
            return result
        self.e.gh.jit_config_with_labels = slow
        before = len(self.sh.cmds)
        self.e.dispatch(apply=True)
        self.assertFalse([c for c in self.sh.cmds[before:] if "docker run" in " ".join(c)])
        row = self.db.one("SELECT state, never_launched FROM runners WHERE size='small'")
        self.assertEqual((row["state"], row["never_launched"]), ("stopping", 1))

    def test_an_approval_that_ends_before_the_reservation_starts_nothing(self):
        # No runner row exists yet, so there is nothing to withdraw: the launch must look at the approval itself.
        self.queue(1, [own(1)])
        self.e.collect()
        check = self.e.gh.require_private_repo

        def slow(*args, **kwargs):
            self.e.set_job_size("alice/app", "CI", "test", "standard")
            return check(*args, **kwargs)
        self.e.gh.require_private_repo = slow
        plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["action"], "wait")
        self.assertIsNone(self.db.one("SELECT 1 FROM runners WHERE size='small'"))

    def test_approving_another_architecture_stops_the_waiting_small_runner(self):
        name = self.start_small()
        self.db.x("UPDATE job_sizes SET arch='arm64'")
        self.e._withdraw_small_runners()
        self.assertEqual(self.row(name)["state"], "stopping")

    def test_a_small_labels_alert_also_stops_the_waiting_small_runner(self):
        name = self.start_small()
        self.db.raise_alert("small-labels", "alice/app", "other labels")
        self.e._withdraw_small_runners()
        self.assertEqual(self.row(name)["state"], "stopping")

    def test_a_second_job_with_the_same_label_stops_the_waiting_small_runner(self):
        name = self.start_small()
        self.queue(2, [own(1)], run_id=1, name="other")  # never approved small, but GitHub could give it this runner
        self.e.collect()
        self.e._withdraw_small_runners()
        self.assertEqual(self.row(name)["state"], "stopping")
        self.assertEqual({p["action"] for p in self.e.dispatch(apply=True)}, {"wait"})

    def test_a_shutdown_while_github_answers_deletes_no_registration(self):
        name = self.start_small()
        self.e.set_job_size("alice/app", "CI", "test", "standard")
        listed = self.e.gh.runners

        def slow(*args, **kwargs):
            self.e.draining.set()
            return listed(*args, **kwargs)
        self.e.gh.runners = slow
        row = self.db.one("SELECT * FROM runners WHERE name=?", (name,))
        self.e._deregister_withdrawn(row)
        self.assertEqual(self.g.deleted, [])
        self.assertEqual(self.row(name)["stop_reason"], "its job runs standard now")

    def test_withdrawing_the_approval_also_stops_it(self):
        name = self.start_small()
        self.e.set_job_size("alice/app", "CI", "test", "standard")
        self.e._withdraw_small_runners()
        self.assertEqual(self.row(name)["state"], "stopping")

    def test_a_runner_still_approved_small_is_left_alone(self):
        name = self.start_small()
        self.e._withdraw_small_runners()
        self.assertEqual(dict(self.row(name)), {"state": "idle", "stop_reason": ""})

    def test_a_runner_that_took_the_job_meanwhile_is_kept(self):
        name = self.start_small()
        self.revert()
        self.e._withdraw_small_runners()
        self.g.runners_["alice/app"] = [{"id": 101, "name": name, "busy": True}]
        self.e.reap(apply=True)
        self.assertEqual(dict(self.row(name)), {"state": "busy", "stop_reason": ""})
        self.assertEqual(self.g.deleted, [])
        # A busy runner is never marked again.
        self.e._withdraw_small_runners()
        self.assertEqual(self.row(name)["state"], "busy")

    def test_an_unconfirmed_stop_keeps_the_hold_and_shows_why(self):
        name = self.start_small()
        self.revert()
        self.e._withdraw_small_runners()

        def silent(*_):
            raise GHError(502, "bad gateway")
        self.e.gh.runners = silent
        self.e.reap(apply=True)
        self.assertEqual(self.row(name)["state"], "stopping")
        self.assertEqual(self.db.one("SELECT kind FROM alerts WHERE resolved_at IS NULL")["kind"], "cleanup-failed")
        self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "wait")
        worker = self.e.snapshot()["machines"][0]
        self.assertEqual(worker["runners"][0]["stop_reason"], "its job runs standard now")

    def test_an_offline_worker_does_not_hold_the_job(self):
        name = self.start_small()
        self.revert()
        self.e._withdraw_small_runners()
        self.db.x("UPDATE machines SET online=0")
        # GitHub shows it busy: it has the job, so nothing is removed.
        self.g.runners_["alice/app"] = [{"id": 101, "name": name, "busy": True}]
        self.e.reap(apply=True)
        self.assertEqual((self.g.deleted, self.e._small_runner_stopping(self.job())), ([], True))
        self.g.runners_["alice/app"] = [{"id": 101, "name": name, "busy": False}]
        self.e.reap(apply=True)
        self.assertTrue(any(path.endswith("/actions/runners/101") for path in self.g.deleted))
        # The job may start elsewhere, and the slot stays reserved until the container is gone.
        self.assertFalse(self.e._small_runner_stopping(self.job()))
        self.assertEqual(self.row(name)["state"], "stopping")
        self.assertIn("removed at GitHub", self.row(name)["stop_reason"])
        self.e._withdraw_small_runners()
        self.assertFalse(self.e._small_runner_stopping(self.job()))
        # It covers nothing either, although its launch window is still open: another worker gets a standard runner.
        plan = self.e.dispatch()[0]
        self.assertNotEqual(plan["action"], "covered")
        self.assertNotIn("being removed", plan["reason"])
        self.db.x("UPDATE machines SET online=1")
        self.assertEqual((self.e.dispatch()[0]["action"], self.e.dispatch()[0]["size"]), ("spawn", "standard"))
        # Nor does it use up the repository's own cap: it can take none of its jobs.
        self.db.x("UPDATE repos SET max_slots=1")
        self.assertEqual(self.e.dispatch()[0]["action"], "spawn")

    def withdrawn_while_starting(self, listed):
        """A small runner withdrawn before any poll saw it online, whose launch client runs as long as its container."""
        name = self.start_small()
        self.db.x("UPDATE runners SET state='starting', seen_at=NULL, spawned_at=?, launch_until=? WHERE name=?",
                  (NOW - 300, NOW - 60, name))
        self.e.set_job_size("alice/app", "CI", "test", "standard")
        self.g.runners_["alice/app"] = [{"id": 101, "name": name, "busy": False}] if listed else []
        running = [True]
        pending = mock.patch("cipool.engine.launch_pending", lambda _: running[0])
        pending.start()
        self.addCleanup(pending.stop)
        self.e.reap(apply=True)
        return name, running

    def test_a_runner_withdrawn_before_it_was_seen_is_removed_while_its_client_runs(self):
        for listed in (True, False):  # online but not polled yet, or never registered at all
            with self.subTest(listed=listed):
                self.setUp()
                before = len(self.sh.cmds)
                name, running = self.withdrawn_while_starting(listed)
                self.assertEqual(self.db.one("SELECT launch_until FROM runners WHERE name=?", (name,))["launch_until"],
                                 NOW - 60, "cleanup does not renew the withdrawn launch window")
                self.assertTrue(any(path.endswith("/actions/runners/101") for path in self.g.deleted) or not listed)
                self.assertTrue([c for c in self.sh.cmds[before:] if "docker rm" in " ".join(c)], "container stopped")
                self.assertEqual(self.row(name)["state"], "stopping", "the slot stays reserved while the client runs")
                self.assertFalse(self.e._small_runner_stopping(self.job()), "its job no longer waits")
                self.assertEqual((self.e.dispatch()[0]["action"], self.e.dispatch()[0]["size"]), ("spawn", "standard"))
                # The client ends on purpose (cleanup stopped it): the never-seen withdrawn runner's intentional exit
                # opens a window from the exit, so a container it asked for may still appear before the slot is free.
                running[0] = False
                self.e.intentional_stops.add((name, "m1"))
                self.e.launch_failures.put((name, "m1", 137, NOW, False))
                self.db.x("UPDATE runners SET spawned_at=? WHERE name=?", (NOW - 300, name))
                self.e.reap(apply=True)
                self.assertEqual(self.row(name)["state"], "stopping")
                self.assertEqual(self.db.one("SELECT launch_until FROM runners WHERE name=?", (name,))["launch_until"],
                                 NOW + self.e._launch_settle_s())
                later = NOW + 3600
                self.e.now = lambda: later
                self.e.reap(apply=True)
                self.assertEqual(self.row(name)["state"], "gone")

    def test_a_worker_whose_ssh_fails_does_not_hold_the_job(self):
        # Tailscale still shows it online, so its cleanup is tried and fails on the worker's side.
        name = self.start_small()
        self.revert()
        self.e._withdraw_small_runners()

        def down(*_, **__):
            raise RuntimeError("ssh: connection refused")
        self.e._cleanup_runner = down
        self.g.runners_["alice/app"] = [{"id": 101, "name": name, "busy": True}]
        self.e.reap(apply=True)
        self.assertEqual((self.g.deleted, self.e._small_runner_stopping(self.job())), ([], True), "it has the job")
        self.g.runners_["alice/app"] = [{"id": 101, "name": name, "busy": False}]
        self.e.reap(apply=True)
        self.assertTrue(any(path.endswith("/actions/runners/101") for path in self.g.deleted))
        self.assertFalse(self.e._small_runner_stopping(self.job()))
        self.assertEqual(self.row(name)["state"], "stopping", "the slot stays reserved")

    def test_a_poll_that_was_reading_github_does_not_undo_a_withdrawal(self):
        name = self.start_small()
        repo = self.db.one("SELECT * FROM repos WHERE full_name='alice/app'")

        def poll(busy, status="online"):
            def answer(*_, **__):
                self.e.set_job_size("alice/app", "CI", "test", "standard")
                return [{"id": 101, "name": name, "busy": busy, "status": status}]
            self.e.gh.runners = answer
            self.e._sync_runners(repo)
            return dict(self.row(name))
        for status in ("online", "offline"):
            self.db.x("UPDATE runners SET state='idle', stop_reason='' WHERE name=?", (name,))
            self.assertEqual(poll(False, status), {"state": "stopping", "stop_reason": "its job runs standard now"})
        self.db.x("UPDATE runners SET state='idle', stop_reason='' WHERE name=?", (name,))
        self.assertEqual(poll(True), {"state": "busy", "stop_reason": ""}, "it took a job meanwhile")
        # A mark left on a waiting runner is repeated, not skipped.
        self.db.x("UPDATE runners SET state='idle', stop_reason='its job runs standard now' WHERE name=?", (name,))
        self.e._withdraw_small_runners()
        self.assertEqual(self.row(name)["state"], "stopping")

    def test_a_silent_kill_moves_the_job_back_before_the_same_ticks_placement(self):
        order = []
        self.e.reap = lambda *_: order.append("reap")
        self.e._review_sizes = lambda: order.append("review")
        self.e.dispatch = lambda *_: order.append("dispatch")
        self.e.tick()
        self.assertEqual(order[-3:], ["reap", "review", "dispatch"])

    def test_switching_sizes_off_keeps_the_approval_and_withdraws_the_runner(self):
        name = self.start_small()
        self.e.sizes = {**self.e.sizes, "enabled": False}
        self.e._review_sizes()
        self.assertEqual(self.db.one("SELECT size FROM job_sizes")["size"], "small")
        self.assertEqual(self.db.q("SELECT * FROM alerts"), [])
        self.assertEqual(self.row(name)["state"], "stopping")

    def test_a_runner_already_stopping_for_another_reason_holds_the_job_too(self):
        name = self.start_small()
        self.db.x("UPDATE runners SET state='stopping' WHERE name=?", (name,))
        self.revert()
        self.e._withdraw_small_runners()
        self.assertEqual(self.row(name)["stop_reason"], "its job runs standard now")
        self.assertTrue(self.e._small_runner_stopping(self.job()))
        self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "wait")

    def job(self):
        return {"repo": "alice/app", "exact": own(1)}

    def restarted(self):
        """A new controller process on the same database: nothing kept in memory survives."""
        e = Engine(self.db, gh=self.e.gh, cfg=self.e.cfg, run=self.sh, now=lambda: NOW)
        e.placement_budget = self.e.placement_budget
        e.sizes = sizes.settings(e.cfg)
        return e

    def test_the_hold_survives_a_restart(self):
        name = self.start_small()
        self.revert()
        # The controller stops after the move back but before it marked the runner; the next one marks it.
        e2 = self.restarted()
        e2._withdraw_small_runners()
        self.assertEqual(self.row(name)["state"], "stopping")
        # Another restart after marking still holds the job, and its cleanup goes on.
        e3 = self.restarted()
        e3.collect()
        self.assertEqual(e3.dispatch(apply=True)[0]["action"], "wait")
        # A new process cannot see the old launch client, so cleanup waits for the launch window to end first.
        e3.reap(apply=True)
        self.assertEqual(self.row(name)["state"], "stopping")
        e3.now = lambda: NOW + 3600
        e3.reap(apply=True)
        self.assertEqual(self.row(name)["state"], "gone")


if __name__ == "__main__":
    unittest.main()
