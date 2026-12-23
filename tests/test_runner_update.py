"""An upgrade that changes [runner] keeps the pool live on the approved settings until the owner approves the new ones.

Simulated: disposable databases, fake readiness evidence, no worker. Each restart builds a new engine on the same file."""
import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from cipool import cli, live, readiness
from cipool.db import DB
from cipool.engine import Engine
from test_cipool import add_machine, add_repo, make_engine
from test_live import BINDING, FAILED, PASS, PASSING, PHRASE, REPO, UNKNOWN, WORKER
from test_readiness import TARGET_ARGS

OLD = "registry.example/test@sha256:" + "0" * 64
NEW = "registry.example/test@sha256:" + "1" * 64


class RunnerUpdate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "cipool.db")
        base, memory, self.github, self.shell = make_engine(live=False)
        self.addCleanup(memory.close)
        self.gh, self.cfg = base.gh, base.cfg
        self.cfg["readiness"] = {"repository": REPO, "worker": WORKER, "egress_targets": TARGET_ARGS}
        db = DB(self.path)
        db.x("INSERT INTO owners(login,token_ok) VALUES('alice',1)")
        add_repo(db, REPO)
        add_machine(db, WORKER)
        db.x("UPDATE machines SET container_runtime='docker'")  # as after a first probe; the approval covers it
        self.e = self.boot()
        self.assertTrue(self.check(live.enable, self.e, PHRASE)["ready"])

    def boot(self, image=OLD, **runner):
        """What `cipool serve` does at start: a new process, the same database, today's configuration."""
        cfg = copy.deepcopy(self.cfg)
        cfg["runner"].update(image=image, **runner)
        db = DB(self.path)
        engine = Engine(db, gh=self.gh, cfg=cfg, run=self.shell)
        live.hold_approved_runner(engine)
        db.live_guard = lambda: live.in_force(engine)
        return engine

    def restart(self, image=OLD, evidence=PASSING, **runner):
        engine = self.boot(image, **runner)
        self.decision = self.check(live.startup, engine, evidence=evidence)
        live.waiting_alert(engine)
        return engine

    def check(self, call, *args, evidence=PASSING):
        self.probed = []

        def report(cfg, *_args, **_kwargs):
            self.probed.append(cfg["runner"]["image"])
            return evidence
        with patch.object(readiness, "report", side_effect=report):
            return call(*args)

    def alerts(self, engine):
        return [a["kind"] for a in engine.db.q("SELECT kind FROM alerts WHERE resolved_at IS NULL")]

    def test_a_new_image_waits_while_the_pool_stays_live_on_the_approved_one(self):
        e = self.restart(NEW)
        self.assertTrue(e.db.is_live())
        self.assertEqual((e.cfg["runner"]["image"], self.probed), (OLD, [OLD]))
        update = live.runner_update(e)
        self.assertEqual(update["changes"], [{"key": "image", "current": OLD, "new": NEW}])
        self.assertEqual(self.alerts(e), ["runner-update-waiting"])
        again = self.restart(NEW)
        self.assertTrue(again.db.is_live(), "and after every later restart")
        self.assertEqual(self.alerts(again), ["runner-update-waiting"])

    def test_approval_switches_without_leaving_live_mode(self):
        e = self.restart(NEW)
        phrase = live.runner_update(e)["confirmation"]
        states = []
        real = live.save

        def save(*args, **kwargs):
            states.append(e.db.is_live())
            real(*args, **kwargs)
            states.append(e.db.is_live())
        with patch.object(live, "save", save):
            self.assertTrue(self.check(live.approve_runner, e, phrase)["ready"])
        self.assertEqual((states, self.probed), ([True, True], [NEW]), "the new image was checked, and never a dry moment")
        self.assertEqual((e.db.is_live(), e.cfg["runner"]["image"], live.runner_update(e), self.alerts(e)), (True, NEW, None, []))
        after = self.restart(NEW)
        self.assertEqual((after.db.is_live(), after.waiting_runner), (True, None))

    def test_a_wrong_phrase_or_a_failed_check_changes_nothing(self):
        e = self.restart(NEW)
        phrase = live.runner_update(e)["confirmation"]
        for provided, evidence in ((None, PASSING), (PHRASE, PASSING), (phrase.lower(), PASSING),
                                   (phrase, {"docker_binding": BINDING, "checks": [FAILED]}),
                                   (phrase, {"docker_binding": BINDING, "checks": [UNKNOWN]}),
                                   (phrase, {"docker_binding": ["unix:///run/docker.sock", "other"], "checks": [PASS]})):
            with self.subTest(provided=provided, evidence=evidence):
                self.assertFalse(self.check(live.approve_runner, e, provided, evidence=evidence)["ready"])
                self.assertEqual((e.db.is_live(), e.cfg["runner"]["image"]), (True, OLD))
                self.assertIsNotNone(live.runner_update(e))

    def test_a_phrase_covers_only_the_settings_it_was_shown_for(self):
        phrase = live.runner_update(self.restart(NEW))["confirmation"]
        for change in ({"image": NEW, "memory": "9g"}, {"image": NEW[:-1] + "2"}):
            later = self.restart(**change)
            self.assertFalse(self.check(live.approve_runner, later, phrase)["ready"])
            self.assertEqual(later.cfg["runner"]["image"], OLD)

    def test_going_back_to_the_approved_image_needs_nothing(self):
        self.restart(NEW)
        e = self.restart(OLD)
        self.assertEqual((e.db.is_live(), e.waiting_runner, self.alerts(e)), (True, None, []))

    def test_any_other_change_still_ends_live_mode(self):
        def readiness_scope(e):
            e.cfg["readiness"] = {**e.cfg["readiness"], "egress_targets": TARGET_ARGS[:-1]}
        for name, change in (("fixtures", readiness_scope),
                             ("labels", lambda e: e.cfg.update(fleet_labels=["self-hosted", "other"])),
                             ("worker", lambda e: e.db.x("UPDATE machines SET host='other.example'")),
                             ("saved copy", lambda e: e.db.put(live.RUNNER, json.dumps({**e.cfg["runner"], "memory": "64g"})))):
            with self.subTest(name):
                self.setUp()
                cfg = copy.deepcopy(self.cfg)
                cfg["runner"]["image"] = NEW
                engine = Engine(DB(self.path), gh=self.gh, cfg=cfg, run=self.shell)
                change(engine)
                live.hold_approved_runner(engine)
                engine.db.live_guard = lambda e=engine: live.in_force(e)
                self.assertIsNone(engine.waiting_runner)
                self.assertFalse(engine.db.is_live())

    def test_an_approval_saved_by_an_older_version_behaves_as_before(self):
        self.e.db.x("DELETE FROM settings WHERE key=?", (live.RUNNER,))
        self.assertFalse(self.boot(NEW).db.is_live())
        self.e = self.restart(OLD)
        self.assertTrue(self.e.db.is_live())
        self.assertTrue(self.restart(NEW).db.is_live(), "one restart on the approved settings records them")

    def test_a_refused_restart_still_retries_with_the_approved_image(self):
        e = self.restart(NEW, evidence={"docker_binding": BINDING, "checks": [UNKNOWN]})
        self.assertFalse(e.db.is_live())
        self.assertIsNotNone(e.live_retry)
        crashed = self.restart(NEW)
        self.assertEqual((crashed.db.is_live(), crashed.cfg["runner"]["image"]), (True, OLD))
        self.assertTrue(self.check(live.retry, e, *e.live_retry))

    def test_the_alert_follows_live_mode(self):
        e = self.restart(NEW, evidence={"docker_binding": BINDING, "checks": [UNKNOWN]})
        self.assertNotIn("runner-update-waiting", self.alerts(e), "refused for now, so the pool is not running")
        self.assertTrue(self.check(live.retry, e, *e.live_retry))
        self.assertEqual(self.alerts(e), ["runner-update-waiting"])

    def test_dry_run_and_then_live_uses_the_new_settings(self):
        e = self.restart(NEW)
        live.dry(e.db)
        self.assertIsNone(live.runner_update(e))
        live.waiting_alert(e)
        self.assertEqual(self.alerts(e), [], "dry run offers nothing to approve")
        self.assertTrue(self.check(live.enable, e, PHRASE)["ready"])
        self.assertEqual((e.db.is_live(), e.cfg["runner"]["image"], self.probed, self.alerts(e)), (True, NEW, [NEW], []))

    def test_the_running_controller_takes_up_an_approval_made_with_the_cli(self):
        service = self.restart(NEW)
        command = self.boot(NEW)
        out = io.StringIO()
        with redirect_stdout(out):
            cli.cmd_mode(command, SimpleNamespace(value="runner", confirm_live=None))
        self.assertIn(NEW, out.getvalue())
        phrase = live.runner_update(command)["confirmation"]
        self.assertIn(phrase, out.getvalue())
        with redirect_stdout(io.StringIO()):
            self.check(cli.cmd_mode, command, SimpleNamespace(value="runner", confirm_live=phrase))
        self.assertTrue(service.db.is_live())
        self.assertEqual((service.cfg["runner"]["image"], service.waiting_runner), (NEW, None))

    def test_jobs_keep_starting_on_the_approved_image_and_finish_after_the_switch(self):
        from test_cipool import queue_job
        e = self.restart(NEW)
        e._sync_inventory = lambda: None
        self.assertEqual(live.docker_bindings(e.db), {WORKER: BINDING})
        queue_job(self.github, REPO, 1, created=e.now() - 60)
        e.tick()
        started = [" ".join(c) for c in self.shell.cmds if "docker run" in " ".join(c)]
        self.assertEqual(len(started), 1)
        self.assertIn(OLD, started[0])
        self.assertTrue(self.check(live.approve_runner, e, live.runner_update(e)["confirmation"])["ready"])
        self.assertEqual(e.db.one("SELECT COUNT(*) n FROM runners WHERE state!='gone'")["n"], 1, "the running job is untouched")
        queue_job(self.github, REPO, 2, created=e.now() - 60)
        e.tick()
        started = [" ".join(c) for c in self.shell.cmds if "docker run" in " ".join(c)]
        self.assertIn(NEW, started[1])

    def test_a_busy_cluster_worker_joins_later_instead_of_blocking_the_update(self):
        db = self.e.db
        live.dry(db)
        db.x("UPDATE machines SET kind='kubernetes'")
        self.assertTrue(self.check(live.enable, self.e, PHRASE)["ready"])
        e = self.restart(NEW)
        e.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('cipool-x',?,?,'busy',0)", (WORKER, REPO))
        busy = {"docker_binding": None, "checks": [UNKNOWN]}  # its probe pod cannot start while the job holds the quota
        self.assertTrue(self.check(live.approve_runner, e, live.runner_update(e)["confirmation"], evidence=busy)["ready"])
        self.assertEqual((e.db.is_live(), e.cfg["runner"]["image"], live.placeable(e.db, WORKER)), (True, NEW, False))
        self.assertEqual(self.check(live.recheck, e, evidence=busy), [], "still busy")
        self.assertEqual((self.check(live.recheck, e), self.probed), ([WORKER], [NEW]))
        self.assertTrue(live.placeable(e.db, WORKER))

    def test_a_check_with_the_old_settings_does_not_admit_a_worker_to_the_new_ones(self):
        e = self.restart(NEW)
        e.db.put(live.CHECKED_WORKERS, "[]")  # held back, as a busy cluster worker is after a restart
        phrase = live.runner_update(e)["confirmation"]
        probed = []

        def report(cfg, *_args, **_kwargs):
            probed.append(cfg["runner"]["image"])
            if len(probed) == 1:  # the owner approves while the old settings are being checked
                live.approve_runner(e, phrase)
                e.db.put(live.CHECKED_WORKERS, "[]")
            return PASSING
        with patch.object(readiness, "report", side_effect=report):
            self.assertEqual((live.recheck(e), probed, e.cfg["runner"]["image"]), ([], [OLD, NEW], NEW))
            self.assertEqual((live.recheck(e), probed[-1]), ([WORKER], NEW))


if __name__ == "__main__":
    unittest.main()
