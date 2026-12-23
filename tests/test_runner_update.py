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


if __name__ == "__main__":
    unittest.main()
