"""An upgrade that changes [runner] keeps the pool live on the approved settings until the owner approves the new ones.

Simulated: disposable databases, fake readiness evidence, no worker. Each restart builds a new engine on the same file."""
import copy
import io
import json
import os
import random
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from cipool import cli, live, readiness
from cipool.db import DB
from cipool.engine import Engine
from cipool.machines import MAX_JOB_SECONDS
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

    def with_cluster(self, second=True):
        """Approve a scope with a Kubernetes worker, alone or beside the Docker one, then restart with a new image."""
        db = self.e.db
        live.dry(db)
        if second:
            add_machine(db, "cluster", kind="kubernetes")
            self.cfg["readiness"] = {"repository": REPO, "workers": [WORKER, "cluster"], "egress_targets": TARGET_ARGS}
        else:
            db.x("UPDATE machines SET kind='kubernetes'")
        self.e = self.boot()
        self.assertTrue(self.check(live.enable, self.e, live.confirmation(self.e.cfg))["ready"])
        e = self.restart(NEW)
        busy = "cluster" if second else WORKER
        e.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('cipool-x',?,?,'busy',0)", (busy, REPO))
        return e, busy

    @staticmethod
    def evidence(busy, status):
        """Readiness evidence per worker: the busy one's probe pod cannot start while its job holds the quota."""
        def report(cfg, _repo, worker, *_args, **_kwargs):
            check = PASS | {"scope": worker, "status": status if worker == busy else "pass"}
            return {"docker_binding": BINDING, "checks": [check]}
        return report

    def test_a_busy_cluster_worker_joins_later_instead_of_blocking_the_update(self):
        e, busy = self.with_cluster()
        with patch.object(readiness, "report", side_effect=self.evidence(busy, "unknown")):
            self.assertTrue(live.approve_runner(e, live.runner_update(e)["confirmation"])["ready"])
            self.assertEqual((e.db.is_live(), e.cfg["runner"]["image"]), (True, NEW))
            self.assertEqual((live.placeable(e.db, WORKER), live.placeable(e.db, busy)), (True, False))
            self.assertEqual(live.recheck(e), [], "still busy")
        with patch.object(readiness, "report", side_effect=self.evidence(busy, "pass")):
            self.assertEqual(live.recheck(e), [busy])
        self.assertTrue(live.placeable(e.db, busy))

    def test_an_image_no_worker_could_check_is_not_approved(self):
        e, busy = self.with_cluster(second=False)
        with patch.object(readiness, "report", side_effect=self.evidence(busy, "unknown")):
            decision = live.approve_runner(e, live.runner_update(e)["confirmation"])
        self.assertFalse(decision["ready"])
        self.assertIn("Every worker is busy", decision["checks"][-1]["reason"])
        self.assertEqual((e.db.is_live(), e.cfg["runner"]["image"], live.placeable(e.db, busy)), (True, OLD, True))

    def test_a_restart_during_the_startup_checks_does_not_forget_live_mode(self):
        class Killed(BaseException):
            """The process ends here: no handler or cleanup runs."""
        for image in (OLD, NEW):
            with self.subTest(image=image):
                self.setUp()
                for _ in range(2):
                    engine = self.boot(image)
                    with patch.object(readiness, "report", side_effect=Killed), self.assertRaises(Killed):
                        live.startup(engine)
                e = self.restart(image)
                self.assertEqual((e.db.is_live(), e.cfg["runner"]["image"]), (True, OLD))
                live.dry(e.db)
                self.assertFalse(self.restart(image).db.is_live(), "an owner's dry run is still kept")

    def test_a_worker_that_never_passed_does_not_stop_the_others_at_a_restart(self):
        for status in ("unknown", "fail"):
            with self.subTest(status=status):
                self.setUp()
                e, busy = self.with_cluster()
                with patch.object(readiness, "report", side_effect=self.evidence(busy, "unknown")):
                    self.assertTrue(live.approve_runner(e, live.runner_update(e)["confirmation"])["ready"])
                e.db.x("UPDATE runners SET state='gone'")
                for _ in range(2):
                    later = self.boot(NEW)
                    with patch.object(readiness, "report", side_effect=self.evidence(busy, status)):
                        self.assertTrue(live.startup(later)["ready"])
                    self.assertEqual((later.db.is_live(), live.placeable(later.db, WORKER), live.placeable(later.db, busy)),
                                     (True, True, False))
                    self.assertIn("live-deferred-workers", self.alerts(later))
                later = self.boot(NEW)
                with patch.object(readiness, "report", side_effect=self.evidence(WORKER, "fail")):
                    self.assertFalse(live.startup(later)["ready"], "a worker in use that fails still stops live mode")

    def two_docker_workers(self, second_enabled=True):
        """A live scope with a second Docker worker that the owner paused, or had paused when approving."""
        db = self.e.db
        live.dry(db)
        add_machine(db, "second", enabled=int(second_enabled))
        db.x("UPDATE machines SET container_runtime='docker', ever_enabled=1")
        self.cfg["readiness"] = {"repository": REPO, "workers": [WORKER, "second"], "egress_targets": TARGET_ARGS}
        self.e = self.boot()
        self.assertTrue(self.check(live.enable, self.e, live.confirmation(self.e.cfg))["ready"])
        return self.e

    def restarts_live_without_second(self, evidence=None):
        for _ in range(2):
            later = self.boot()
            with patch.object(readiness, "report", side_effect=evidence or self.evidence(None, "pass")):
                decision = live.startup(later)
            self.assertTrue(decision["ready"], [c for c in decision["checks"] if c["status"] != "pass"])
            self.assertEqual((later.db.is_live(), live.placeable(later.db, WORKER), live.placeable(later.db, "second")),
                             (True, True, False))
            self.assertIn("live-deferred-workers", self.alerts(later))

    def test_a_docker_worker_without_an_approved_daemon_does_not_stop_the_others_at_a_restart(self):
        e = self.two_docker_workers(second_enabled=False)
        e.db.x("UPDATE machines SET enabled=1 WHERE name='second'")  # resumed while live
        self.assertEqual(self.check(live.recheck, e), [])
        self.restarts_live_without_second()

    def test_a_replaced_daemon_on_a_waiting_worker_does_not_stop_the_others_at_a_restart(self):
        e = self.two_docker_workers()
        e.db.put(live.CHECKED_WORKERS, json.dumps([WORKER]))
        normal = self.evidence(None, "pass")

        def replaced(cfg, repo, worker, *args, **kwargs):
            found = normal(cfg, repo, worker)
            return found | {"docker_binding": ["unix:///run/docker.sock", "replacement"]} if worker == "second" else found
        self.restarts_live_without_second(replaced)
        self.assertEqual(live.docker_bindings(self.e.db), {WORKER: BINDING, "second": BINDING}, "the approved daemon is kept")

    def test_a_waiting_worker_that_may_not_run_the_repository_does_not_stop_the_others(self):
        e = self.two_docker_workers()
        e.db.put(live.CHECKED_WORKERS, json.dumps([WORKER]))
        e.db.x("UPDATE machines SET allowed='bob/other' WHERE name='second'")
        self.restarts_live_without_second()
        e.db.x("UPDATE machines SET allowed='bob/other' WHERE name=?", (WORKER,))
        self.assertFalse(self.restart().db.is_live(), "the same setting on a worker in use still stops live mode")

    def test_a_waiting_worker_and_a_busy_one_do_not_stop_the_rest_at_a_restart(self):
        for status in ("unknown", "fail"):
            with self.subTest(status=status):
                self.setUp()
                db = self.e.db
                live.dry(db)
                for name in ("cluster", "waiting"):
                    add_machine(db, name, kind="kubernetes")
                self.cfg["readiness"] = {"repository": REPO, "workers": [WORKER, "cluster", "waiting"],
                                         "egress_targets": TARGET_ARGS}
                self.e = self.boot()
                self.assertTrue(self.check(live.enable, self.e, live.confirmation(self.e.cfg))["ready"])
                db.put(live.CHECKED_WORKERS, json.dumps([WORKER, "cluster"]))
                db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('cipool-x','cluster',?,'busy',0)", (REPO,))
                statuses = {"cluster": "unknown", "waiting": status}

                def report(cfg, _repo, worker, *_args, **_kwargs):
                    return {"docker_binding": BINDING,
                            "checks": [PASS | {"scope": worker, "status": statuses.get(worker, "pass")}]}
                later = self.boot()
                with patch.object(readiness, "report", side_effect=report):
                    self.assertTrue(live.startup(later)["ready"])
                self.assertEqual([live.placeable(later.db, w) for w in (WORKER, "cluster", "waiting")], [True, False, False])
                statuses["cluster"] = "fail"
                db.put(live.CHECKED_WORKERS, json.dumps([WORKER, "cluster"]))
                with patch.object(readiness, "report", side_effect=report):
                    self.assertFalse(live.startup(self.boot())["ready"], "a failed check on a worker in use still blocks")

    def test_a_waiting_worker_joins_only_when_it_may_run_every_enabled_repository(self):
        e = self.two_docker_workers()
        e.db.put(live.CHECKED_WORKERS, json.dumps([WORKER]))
        e.db.x("UPDATE machines SET allowed='bob/other' WHERE name='second'")
        passing = self.evidence(None, "pass")
        for _ in range(2):
            self.assertTrue(self.restart().db.is_live())
            with patch.object(readiness, "report", side_effect=passing) as probe:
                self.assertEqual((live.recheck(e), probe.call_count), ([], 0))

        def report(*args, **kwargs):  # the owner narrows the allow-list while the probe runs
            e.db.x("UPDATE machines SET allowed='bob/other' WHERE name='second'")
            return passing(*args, **kwargs)
        e.db.x("UPDATE machines SET allowed='' WHERE name='second'")
        with patch.object(readiness, "report", side_effect=report):
            self.assertEqual(live.recheck(e), [])
        e.db.x("UPDATE machines SET allowed='' WHERE name='second'")
        with patch.object(readiness, "report", side_effect=passing):
            self.assertEqual(live.recheck(e), ["second"])

    def test_an_equal_number_written_differently_waits_like_any_change(self):
        self.cfg["runner"]["cpus"] = 2
        live.dry(self.e.db)
        self.e = self.boot()
        self.assertTrue(self.check(live.enable, self.e, PHRASE)["ready"])
        e = self.restart(cpus=2.0)
        self.assertTrue(e.db.is_live())
        self.assertEqual(live.runner_update(e)["changes"], [{"key": "cpus", "current": "2", "new": "2.0"}])

    def test_a_worker_called_controller_does_not_hide_controller_checks(self):
        db = self.e.db
        live.dry(db)
        add_machine(db, "controller", kind="kubernetes")
        self.cfg["readiness"] = {"repository": REPO, "workers": [WORKER, "controller"], "egress_targets": TARGET_ARGS}
        self.e = self.boot()
        self.assertTrue(self.check(live.enable, self.e, live.confirmation(self.e.cfg))["ready"])
        for state in ("waiting", "busy"):
            with self.subTest(state):
                db.put(live.CHECKED_WORKERS, json.dumps([WORKER] if state == "waiting" else [WORKER, "controller"]))
                if state == "busy":
                    db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('cipool-x','controller',?,'busy',0)", (REPO,))

                def report(cfg, _repo, worker, *_args, **_kwargs):
                    if worker == WORKER:
                        raise OSError("probe failed")  # reported as an unknown check of the controller itself
                    return {"docker_binding": BINDING, "checks": [PASS | {"scope": worker}]}
                with patch.object(readiness, "report", side_effect=report):
                    self.assertFalse(live.startup(self.boot())["ready"])
                live.dry(db)
                self.assertTrue(self.check(live.enable, self.e, live.confirmation(self.e.cfg))["ready"])

    def test_an_update_older_than_the_approved_one_is_not_offered(self):
        service, command = self.restart(NEW), self.boot(NEW[:-1] + "2")
        self.assertTrue(self.check(live.approve_runner, command, live.runner_update(command)["confirmation"])["ready"])
        live.waiting_alert(service)
        self.assertEqual((service.db.is_live(), live.runner_update(service), self.alerts(service)), (True, None, []))

    def test_the_notification_is_sent_after_the_mode_lock_is_released(self):
        import threading
        self.restart(NEW)
        self.e.db.x("UPDATE alerts SET resolved_at=1")
        engine, free = self.boot(NEW), []

        def notify(*_args, **_kwargs):
            def take():
                with engine.db.operation("mode"):
                    free.append(True)
            thread = threading.Thread(target=take, daemon=True)
            thread.start()
            thread.join(2)
            free.append(not thread.is_alive())
        engine.notify = notify
        self.check(live.startup, engine)
        self.assertEqual(free, [True, True])

    def test_a_replaced_daemon_on_a_worker_in_use_still_stops_live_mode(self):
        self.two_docker_workers()
        later = self.boot()
        with patch.object(readiness, "report", return_value={"docker_binding": ["unix:///run/docker.sock", "x"], "checks": [PASS]}):
            self.assertFalse(live.startup(later)["ready"])
        self.assertFalse(later.db.is_live())

    def test_no_alert_after_an_approval_made_elsewhere(self):
        service, command = self.restart(NEW), self.boot(NEW)
        service.db.x("UPDATE alerts SET resolved_at=1")
        self.assertTrue(self.check(live.approve_runner, command, live.runner_update(command)["confirmation"])["ready"])
        live.waiting_alert(service)
        self.assertEqual((self.alerts(service), live.runner_update(service)), ([], None))

    def test_a_worker_enabled_during_the_checks_does_not_count_as_checked(self):
        e, busy = self.with_cluster()
        e.db.x("UPDATE machines SET enabled=0 WHERE name=?", (WORKER,))
        evidence = self.evidence(busy, "unknown")

        def report(*args, **kwargs):
            e.db.x("UPDATE machines SET enabled=1 WHERE name=?", (WORKER,))
            return evidence(*args, **kwargs)
        with patch.object(readiness, "report", side_effect=report):
            self.assertFalse(live.approve_runner(e, live.runner_update(e)["confirmation"])["ready"])
        self.assertEqual(e.cfg["runner"]["image"], OLD)

    def test_approving_with_the_cli_before_the_controller_restarts_keeps_the_pool_live(self):
        for earlier in (OLD, NEW[:-1] + "2"):  # the service knows no update, or an earlier one
            with self.subTest(earlier=earlier):
                self.setUp()
                service, command = self.restart(earlier), self.boot(NEW)
                self.assertTrue(self.check(live.approve_runner, command, live.runner_update(command)["confirmation"])["ready"])
                self.assertTrue(service.db.is_live())
                self.assertEqual(service.cfg["runner"]["image"], NEW)

    def test_a_reader_in_the_middle_of_a_switch_sees_live_mode(self):
        e = self.restart(NEW)
        phrase, real, seen = live.runner_update(e)["confirmation"], live.use_runner, []

        def use_runner(engine, *args, **kwargs):
            if not seen:  # the approval is saved, and this process has not taken the settings up yet
                seen.append(None)
                seen.append(engine.db.is_live())
            real(engine, *args, **kwargs)
        with patch.object(live, "use_runner", use_runner):
            self.assertTrue(self.check(live.approve_runner, e, phrase)["ready"])
        self.assertEqual((seen[1], e.cfg["runner"]["image"], e.waiting_runner), (True, NEW, None))

    def test_dry_run_chosen_during_an_approval_wins(self):
        e = self.restart(NEW)
        phrase = live.runner_update(e)["confirmation"]
        real = live.enable

        def enable(*args, **kwargs):
            live.dry(e.db)
            return real(*args, **kwargs)
        with patch.object(live, "enable", enable):
            self.assertFalse(self.check(live.approve_runner, e, phrase)["ready"])
        self.assertFalse(e.db.is_live())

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

    def test_a_second_restart_with_a_waiting_docker_worker_and_a_busy_cluster_worker_keeps_the_pool_live(self):
        for later_status in ("unknown", "pass", "fail", "raise"):  # what the busy worker shows once its job has ended
            with self.subTest(later_status=later_status):
                self.setUp()
                e = self.with_cluster()[0]
                e.db.put(live.CHECKED_WORKERS, json.dumps(["cluster"]))
                results = {WORKER: "fail", "cluster": "unknown"}
                for _ in range(3):
                    later = self.boot()
                    with patch.object(readiness, "report", side_effect=probe(results)):
                        self.assertTrue(live.startup(later)["ready"])
                        self.assertEqual((later.db.is_live(), live.recheck(later)), (True, []))
                later.db.x("UPDATE runners SET state='gone'")
                results["cluster"] = later_status
                later = self.boot()
                with patch.object(readiness, "report", side_effect=probe(results)), \
                        patch.object(readiness, "repository_checks", return_value=[PASS | {"scope": REPO}]):
                    self.assertTrue(live.startup(later)["ready"])
                self.assertEqual((later.db.is_live(), live.placeable(later.db, "cluster"), live.placeable(later.db, WORKER)),
                                 (True, later_status == "pass", False))

    def test_github_is_still_checked_when_no_worker_could_be_probed(self):
        e = self.two_docker_workers()
        for status in ("unknown", "fail"):
            e.db.put(live.CHECKED_WORKERS, "[]")
            with patch.object(readiness, "report", side_effect=OSError), \
                    patch.object(readiness, "repository_checks", return_value=[PASS | {"scope": REPO, "status": status}]):
                decision = live.startup(self.boot())
            self.assertFalse(decision["ready"])
            self.assertEqual([c["scope"] for c in live.blocking(decision)], [REPO])

    def test_a_waiting_docker_worker_without_an_approved_daemon_does_not_block_an_update(self):
        self.two_docker_workers(second_enabled=False).db.x("UPDATE machines SET enabled=1 WHERE name='second'")
        for others, approved in (("fail", False), ("pass", True)):
            e = self.restart(NEW)
            with patch.object(readiness, "report", side_effect=probe({WORKER: others})):
                self.assertEqual(live.approve_runner(e, live.runner_update(e)["confirmation"])["ready"], approved)
        self.assertEqual((e.db.is_live(), e.cfg["runner"]["image"]), (True, NEW))
        self.assertEqual((live.placeable(e.db, WORKER), live.placeable(e.db, "second")), (True, False))

    def test_a_replaced_daemon_that_also_fails_a_check_does_not_block_an_update(self):
        self.two_docker_workers().db.put(live.CHECKED_WORKERS, json.dumps([WORKER]))
        e = self.restart(NEW, evidence=PASSING)
        e.db.put(live.CHECKED_WORKERS, json.dumps([WORKER]))
        for status, approved in (("fail", False), ("daemon-fail", True)):
            with patch.object(readiness, "report", side_effect=probe({"second": status})):
                self.assertEqual(live.approve_runner(e, live.runner_update(e)["confirmation"])["ready"], approved, status)
        self.assertEqual(live.docker_bindings(e.db), {WORKER: BINDING, "second": BINDING}, "the approved daemon is kept")

    def test_a_waiting_cluster_worker_that_fails_with_the_new_image_refuses_it(self):
        e, busy = self.with_cluster()
        e.db.put(live.CHECKED_WORKERS, json.dumps([WORKER]))
        with patch.object(readiness, "report", side_effect=probe({busy: "fail"})):
            self.assertFalse(live.approve_runner(e, live.runner_update(e)["confirmation"])["ready"])
        self.assertEqual((e.db.is_live(), e.cfg["runner"]["image"]), (True, OLD))

    def test_tailscale_counts_only_for_the_worker_that_needs_it(self):
        self.two_docker_workers()
        for waiting, live_again in ((True, True), (False, False)):
            self.e.db.put(live.CHECKED_WORKERS, json.dumps([WORKER] if waiting else [WORKER, "second"]))
            later = self.boot()
            with patch.object(readiness, "report", side_effect=probe({"second": "tailscale"})):
                self.assertEqual((live.startup(later)["ready"], later.db.is_live()), (live_again, live_again))

    def test_a_worker_paused_during_the_restart_checks_does_not_stop_the_pool(self):
        for in_use in ([WORKER], [WORKER, "second"]):
            with self.subTest(in_use=in_use):
                self.setUp()
                self.two_docker_workers().db.put(live.CHECKED_WORKERS, json.dumps(in_use))
                evidence = probe({"second": "fail"})

                def report(*args, **kwargs):
                    self.e.db.x("UPDATE machines SET enabled=0 WHERE name='second'")
                    return evidence(*args, **kwargs)
                later = self.boot()
                with patch.object(readiness, "report", side_effect=report):
                    self.assertTrue(live.startup(later)["ready"])
                self.assertEqual([live.placeable(later.db, w) for w in (WORKER, "second")], [True, False])

    def test_a_waiting_worker_edited_during_the_restart_checks_does_not_stop_the_pool(self):
        for edit in ("allowed='bob/other'", "slots=0", "enabled=1, allowed='bob/other'"):
            for in_use, live_again in (([WORKER], True), ([WORKER, "second"], False)):
                if edit.startswith("enabled") and not live_again:
                    continue  # a disabled worker is not in use
                with self.subTest(edit=edit, in_use=in_use):
                    self.setUp()
                    db = self.two_docker_workers().db
                    db.put(live.CHECKED_WORKERS, json.dumps(in_use))
                    db.x("UPDATE machines SET enabled=? WHERE name='second'", (int(not edit.startswith("enabled")),))

                    def report(*_args, **_kwargs):
                        db.x(f"UPDATE machines SET {edit} WHERE name='second'")
                        return PASSING
                    later = self.boot()
                    with patch.object(readiness, "report", side_effect=report):
                        self.assertEqual(live.startup(later)["ready"], live_again)
                    if live_again:
                        self.assertEqual([live.placeable(db, w) for w in (WORKER, "second")], [True, False])
                        self.assertIn("live-deferred-workers", self.alerts(later))

    def test_a_busy_worker_in_use_edited_during_the_restart_checks_still_counts(self):
        for edit in ("allowed='bob/other'", "slots=0"):
            for status in ("unknown", "raise"):
                with self.subTest(edit=edit, status=status):
                    self.setUp()
                    e, busy = self.with_cluster()
                    evidence = probe({busy: status})

                    def report(*args, **kwargs):
                        e.db.x(f"UPDATE machines SET {edit} WHERE name=?", (busy,))
                        return evidence(*args, **kwargs)
                    later = self.boot()
                    with patch.object(readiness, "report", side_effect=report):
                        self.assertFalse(live.startup(later)["ready"])
                    self.assertFalse(later.db.is_live())

    def test_settings_that_are_not_valid_wait_and_are_refused(self):
        from test_kubernetes_backend import WORKER as SPEC
        from test_readiness import NOW as now
        db = self.with_cluster()[0].db
        db.x("UPDATE runners SET state='gone'")
        self.cfg["kubernetes_workers"] = {"cluster": SPEC}
        for change in ({"memory": "4gb"}, {"cpus": "two"}, {"memroy": "4g"}, {"image": 5}):
            with self.subTest(change=change):
                e = self.restart(**{"image": OLD, **change})
                self.assertEqual((e.db.is_live(), e.live_blocker), (True, None))
                phrase = live.runner_update(e)["confirmation"]
                real = readiness.report

                def report(*args, **options):  # the real checks, with no GitHub, worker or cluster to reach
                    return real(*args, **{**options, "run": lambda *_args, **_kwargs: None, "clock": lambda: now})
                with patch.object(readiness, "report", side_effect=report), \
                        patch.object(readiness, "github_checks", return_value=[]):
                    decision = live.approve_runner(e, phrase)
                self.assertFalse(decision["ready"])
                reason = next(c["reason"] for c in decision["checks"] if c["check"] == "runner_config" and c["status"] == "fail")
                self.assertRegex(reason, r"\[runner\]|runner image")
                self.assertTrue(e.db.is_live())

    def test_a_waiting_cluster_worker_that_cannot_use_the_memory_format_does_not_stop_the_pool(self):
        from test_kubernetes_backend import WORKER as SPEC
        from test_readiness import NOW as now
        self.with_cluster()
        self.cfg["kubernetes_workers"] = {"cluster": SPEC}
        self.cfg["runner"]["memory"] = "4gb"  # Docker takes this, pods do not
        live.dry(self.e.db)
        self.e.db.x("UPDATE runners SET state='gone'")
        self.e.db.x("UPDATE machines SET enabled=0 WHERE name='cluster'")
        self.e = self.boot()
        self.assertTrue(self.check(live.enable, self.e, live.confirmation(self.e.cfg))["ready"])
        self.e.db.x("UPDATE machines SET enabled=1 WHERE name='cluster'")
        real, passing = readiness.report, probe({})

        def report(cfg, repo, worker, *args, **options):
            if worker != "cluster":
                return passing(cfg, repo, worker)
            return real(cfg, repo, worker, *args, **{**options, "run": lambda *_args, **_kwargs: None, "clock": lambda: now})
        for _ in range(2):
            later = self.boot()
            with patch.object(readiness, "report", side_effect=report), \
                    patch.object(readiness, "github_checks", return_value=[]):
                self.assertTrue(live.startup(later)["ready"])
            self.assertEqual([live.placeable(later.db, w) for w in (WORKER, "cluster")], [True, False])

    def test_a_recheck_never_uses_settings_of_an_earlier_approval(self):
        e = self.restart(NEW)
        old = e.cfg["runner"]
        self.assertTrue(self.check(live.approve_runner, e, live.runner_update(e)["confirmation"])["ready"])
        e.db.put(live.CHECKED_WORKERS, "[]")
        real, late = e.db.is_live, [old]

        def is_live():
            result = real()
            if late:  # a thread that verified the earlier approval installs it only now
                e.cfg["runner"] = late.pop()
            return result
        with patch.object(e.db, "is_live", side_effect=is_live):
            self.assertEqual((self.check(live.recheck, e), self.probed), ([], []))
        self.assertTrue(e.db.is_live())
        self.assertEqual((self.check(live.recheck, e), self.probed), ([WORKER], [NEW]))

    def test_a_running_job_keeps_the_time_limit_it_started_with(self):
        from test_cipool import NOW as now, queue_job
        e = self.restart(NEW, max_job_seconds=600)
        e._sync_inventory = lambda: None
        started = e.cfg["runner"].get("max_job_seconds", MAX_JOB_SECONDS)
        self.assertGreater(started, 600)
        queue_job(self.github, REPO, 1, created=now - 60)
        e.tick()
        name = e.db.one("SELECT name FROM runners")["name"]
        self.assertTrue(self.check(live.approve_runner, e, live.runner_update(e)["confirmation"])["ready"])
        self.assertEqual(e.cfg["runner"]["max_job_seconds"], 600)
        job = {"id": 1, "name": "job1", "status": "in_progress", "labels": ["self-hosted", "fleet"], "runner_name": name,
               "started_at": "2026-12-24T00:00:00Z", "created_at": "2026-12-24T00:00:00Z"}
        e._upsert_job(REPO, {"id": 1, "name": "CI"}, job)
        row = e.db.one("SELECT job_started_at, deadline_at FROM runners WHERE name=?", (name,))
        self.assertEqual(row["deadline_at"] - row["job_started_at"], started)

    def test_only_an_unusable_worker_that_passes_does_not_prove_a_new_image(self):
        e = self.two_docker_workers(second_enabled=False)
        e.db.x("UPDATE machines SET enabled=1-enabled")
        e = self.boot(NEW)
        self.assertFalse(self.check(live.approve_runner, e, live.runner_update(e)["confirmation"])["ready"])
        self.assertEqual((e.db.is_live(), e.cfg["runner"]["image"]), (True, OLD))

    def test_the_readiness_command_checks_the_settings_the_pool_uses(self):
        self.restart(NEW)
        cfg = copy.deepcopy(self.cfg)
        cfg["runner"]["image"] = NEW
        for expected in (OLD, NEW):
            out, err = io.StringIO(), io.StringIO()
            args = SimpleNamespace(configured=True, repo=None, worker=None, probe_worker=False, probe_github=False, json=True,
                                   probe_egress=False, egress_target=None, min_free_gib=5, db=self.path, config=None)
            with patch.object(cli, "load_config", return_value=copy.deepcopy(cfg)), redirect_stdout(out), redirect_stderr(err):
                self.check(cli.cmd_readiness, args)
            self.assertEqual(self.probed, [expected])
            self.assertTrue(json.loads(out.getvalue())["ready"])
            self.assertEqual("wait for approval" in err.getvalue(), expected == OLD)
            live.dry(self.e.db)  # then going live covers the configuration, so that is what the command checks

    def test_random_sequences_of_restarts_never_stop_the_pool_without_a_reason(self):
        for seed in range(15):
            with self.subTest(seed=seed):
                self.setUp()
                Sequence(self, random.Random(seed)).run(30)


def probe(results):
    """Readiness evidence per worker: pass, fail, unknown, raise (the probe itself failed), tailscale (down on the
    controller) or another daemon, with passing (daemon) or failing checks (daemon-fail)."""
    def report(_cfg, _repo, worker, *_args, **_kwargs):
        status = results.get(worker, "pass")
        if status == "raise":
            raise OSError("probe failed")
        binding = ["unix:///run/docker.sock", "replacement"] if status.startswith("daemon") else BINDING
        shown = {"daemon": "pass", "daemon-fail": "fail", "tailscale": "pass"}.get(status, status)
        checks = [PASS | {"scope": worker, "status": shown}]
        if status == "tailscale":
            checks.append(readiness.tailscale_check(True, lambda *_args, **_kwargs: None, 0, worker))
        return {"docker_binding": binding, "checks": checks}
    return report


class Sequence:
    """Random restarts, crashes, jobs, probe results, pauses and runner updates against a small model of the rule:
    a restart ends live mode only when a worker that was in use does not pass, and is not merely busy."""
    DOCKER, CLUSTER = ("docker-1", "docker-2"), ("cluster-1", "cluster-2")

    def __init__(self, test, rng):
        self.t, self.rng, self.db = test, rng, test.e.db
        self.workers = [*self.DOCKER, *self.CLUSTER]
        live.dry(self.db)
        self.db.x("DELETE FROM machines")
        for name in self.DOCKER:
            add_machine(self.db, name)
        for name in self.CLUSTER:
            add_machine(self.db, name, kind="kubernetes")
        self.db.x("UPDATE machines SET container_runtime='docker', ever_enabled=1 WHERE kind!='kubernetes'")
        test.cfg["readiness"] = {"repository": REPO, "workers": self.workers, "egress_targets": TARGET_ARGS}
        self.config, self.busy, self.daemons, self.log = OLD, set(), set(), []
        self.enabled, self.pausing, self.narrowing = set(self.workers), None, None
        self.approve()

    def approve(self):
        """The owner types the phrase with every enabled worker healthy."""
        self.results = dict.fromkeys(self.workers, "pass")
        self.enabled = set(self.rng.sample(self.workers, self.rng.randint(1, 4))) | self.busy
        for name in self.workers:
            self.db.x("UPDATE machines SET enabled=? WHERE name=?", (int(name in self.enabled), name))
        self.e = self.t.boot(self.config)
        if self.busy & set(self.DOCKER):
            self.finish(self.busy & set(self.DOCKER))  # daemons can change only after a drain
        self.t.assertTrue(self.call(live.enable, self.e, live.confirmation(self.e.cfg))["ready"], self.log)
        self.approved, self.in_use, self.verified = self.config, set(self.enabled), set(self.enabled)
        self.daemons |= self.enabled & set(self.DOCKER)  # a paused worker keeps the daemon approved earlier

    def call(self, function, *args):
        self.images = set()
        evidence = probe(self.results)

        def report(cfg, *rest, **kwargs):
            self.images.add(cfg["runner"]["image"])
            if self.narrowing:  # the owner takes the repository from a worker's allow-list while the checks run
                self.db.x("UPDATE machines SET allowed='bob/other' WHERE name=?", (self.narrowing,))
            if self.pausing:  # the owner pauses a worker while the checks run
                self.db.x("UPDATE machines SET enabled=0 WHERE name=?", (self.pausing,))
            return evidence(cfg, *rest, **kwargs)
        with patch.object(readiness, "report", side_effect=report), \
                patch.object(readiness, "repository_checks", return_value=[PASS | {"scope": REPO}]):
            return function(*args)

    def result(self, worker):
        return self.rng.choice(("pass", "fail", "unknown", "raise")
                               + (("daemon", "daemon-fail", "tailscale") if worker in self.DOCKER else ()))

    def passes(self, worker):
        return self.results[worker] == "pass" and (worker in self.CLUSTER or worker in self.daemons)

    def only_busy(self, worker):
        return (worker in self.CLUSTER and worker in self.busy and worker in self.verified
                and self.results[worker] in ("unknown", "raise"))

    def finish(self, workers):
        for worker in workers:
            self.db.x("UPDATE runners SET state='gone' WHERE machine=?", (worker,))
        self.busy = self.busy - set(workers)

    def restart(self, crash=False):
        self.e = self.t.boot(self.config)
        if crash:
            with patch.object(readiness, "report", side_effect=KeyboardInterrupt), self.t.assertRaises(KeyboardInterrupt):
                live.startup(self.e)
            self.e = self.t.boot(self.config)
        probed = set(self.enabled)
        if len(self.enabled) > 1 and self.rng.random() < 0.2:
            self.pausing = self.rng.choice(sorted(self.enabled))
            self.enabled = self.enabled - {self.pausing}
        if self.rng.random() < 0.3:
            self.narrowing = self.rng.choice(sorted(self.enabled & self.busy or self.enabled))
        in_use = self.in_use & self.enabled
        blockers = {w for w in in_use if w == self.narrowing or not self.passes(w) and not self.only_busy(w)}
        decision = self.call(live.startup, self.e)
        self.pausing = None
        self.t.assertEqual(self.e.db.is_live(), not blockers, (self.log, live.blocking(decision)))
        self.t.assertEqual(self.images, {self.approved}, self.log)
        if not blockers:
            self.joined({w for w in probed - {self.narrowing} if self.passes(w)})
        elif all(self.results[w] in ("unknown", "raise", "tailscale") or w == self.narrowing and self.passes(w)
                 for w in blockers):
            self.t.assertIsNotNone(self.e.live_retry, self.log)
            for worker in blockers:  # the owner undoes the change, and the checks work again
                self.results[worker] = "pass"
                self.db.x("UPDATE machines SET allowed='' WHERE name=?", (worker,))
            if self.narrowing in blockers:
                self.narrowing = None
            self.t.assertTrue(self.call(live.retry, self.e, *self.e.live_retry), self.log)
            self.t.assertTrue(self.e.db.is_live(), self.log)
            self.joined({w for w in self.enabled - {self.narrowing} if self.passes(w)})
        self.narrowing = None
        self.db.x("UPDATE machines SET allowed=''")
        if not self.e.db.is_live():
            self.approve()

    def joined(self, workers):
        self.in_use, self.verified = set(workers), self.verified | set(workers)

    def update(self):
        waiting = live.runner_update(self.e)
        self.t.assertEqual(waiting is not None, self.e.cfg["runner"]["image"] != self.config, self.log)
        if waiting is None:
            return
        unusable = {w for w in self.enabled - self.in_use if w in self.DOCKER
                    and (w not in self.daemons or self.results[w].startswith("daemon"))}
        rest = self.enabled - unusable
        proven = {w for w in rest if self.passes(w)}
        accepted = bool(proven) and all(self.passes(w) or self.only_busy(w) for w in rest)
        self.t.assertEqual(self.call(live.approve_runner, self.e, waiting["confirmation"])["ready"], accepted, self.log)
        if accepted:
            self.approved = self.config
            self.joined(proven)

    def run(self, steps):
        for _ in range(steps):
            step = self.rng.choice(("restart", "restart", "crash", "probe", "probe", "job", "job", "finish", "recheck", "pause",
                                    "resume", "image", "update", "dry"))
            worker = self.rng.choice(self.workers)
            self.log.append((step, worker, dict(self.results), sorted(self.in_use), sorted(self.busy)))
            if step in ("restart", "crash"):
                self.restart(step == "crash")
            elif step == "probe":
                self.results[worker] = self.result(worker)
            elif step == "job" and self.in_use & self.enabled - self.busy:
                worker = self.rng.choice(sorted(self.in_use & self.enabled - self.busy))
                self.busy = self.busy | {worker}
                self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES(?,?,?,'busy',0)",
                          (f"cipool-{len(self.log)}", worker, REPO))
                if worker in self.CLUSTER:
                    self.results[worker] = "unknown"  # the job holds the pod quota
            elif step == "finish":
                self.finish({worker})
            elif step == "recheck":
                expected = {w for w in self.enabled - self.in_use if self.passes(w)}
                self.t.assertEqual(set(self.call(live.recheck, self.e)), expected, self.log)
                self.joined(self.in_use | expected)
            elif step == "pause" and self.enabled - {worker}:
                self.enabled = self.enabled - {worker}
                self.db.x("UPDATE machines SET enabled=0 WHERE name=?", (worker,))
            elif step == "resume":
                for worker in sorted(set(self.workers) - self.enabled):  # each may have changed while it was paused
                    self.results[worker] = self.result(worker)
                self.enabled = set(self.workers)
                self.db.x("UPDATE machines SET enabled=1")
            elif step == "image":
                self.config = self.rng.choice((OLD, NEW))
                self.restart()
            elif step == "update":
                self.update()
            elif step == "dry":
                live.dry(self.db)
                self.e = self.t.boot(self.config)
                self.t.assertIsNone(self.call(live.startup, self.e), self.log)
                self.t.assertFalse(self.e.db.is_live(), self.log)
                self.approve()
            self.t.assertTrue(self.e.db.is_live(), self.log)
            self.t.assertEqual({w for w in self.workers if live.placeable(self.e.db, w)}, self.in_use, self.log)
            self.t.assertEqual(self.e.cfg["runner"]["image"], self.approved, self.log)


if __name__ == "__main__":
    unittest.main()
