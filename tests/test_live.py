"""Simulated live-admission decisions with disposable SQLite state."""
import contextlib
from io import StringIO
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from cipool import live, readiness
from cipool.cli import main
from cipool.db import DB
from cipool.machines import process_start
from cipool.server import apply_change
from test_cipool import add_machine, add_repo, make_engine
from test_readiness import TARGET_ARGS

REPO = "alice/api"
WORKER = "box"
PHRASE = f"GO LIVE {REPO} {WORKER}"
PASS = readiness.result("image_pull", WORKER, "pass", "simulation", "Synthetic digest pull.")
BINDING = ["unix:///run/docker.sock", "fixture"]
PASSING = {"docker_binding": BINDING, "checks": [PASS]}
UNKNOWN = PASS | {"status": "unknown", "reason": "Verify the registry pull."}
FAILED = readiness.result("worker_rootless", WORKER, "fail", "simulation", "Select a rootless daemon.")


def rows(decision):
    return {check["check"]: check["status"] for check in decision["checks"]}


class LiveGateTests(unittest.TestCase):
    def setUp(self):
        self.e, self.db, _, _ = make_engine(live=False)
        self.addCleanup(self.db._mem.close)
        self.cfg = self.e.cfg
        self.cfg["readiness"] = {"repository": REPO, "worker": WORKER, "egress_targets": TARGET_ARGS}
        add_repo(self.db, REPO)
        add_machine(self.db, WORKER)
        self.db.live_guard = lambda: live.active(self.cfg, self.db)

    def decide(self, evidence=PASS, provided=PHRASE):
        with patch.object(readiness, "report", return_value={"docker_binding": BINDING, "checks": [evidence]}):
            return live.enable(self.e, provided)

    def test_configuration_and_confirmation(self):
        for invalid in (None, [], {"repository": "owner/project", "worker": 123},
                        {"repository": 0, "worker": WORKER}, {"repository": REPO, "worker": "a/b"},
                        {"repository": "not-a-repo", "worker": WORKER}):
            with self.subTest(invalid=invalid):
                self.cfg["readiness"] = invalid
                self.assertIsNone(live.confirmation(self.cfg))
                self.assertEqual(rows(live.enable(self.e, PHRASE)), {"scope": "fail"})
        self.cfg["readiness"] = {"repository": REPO, "worker": WORKER, "egress_targets": TARGET_ARGS}
        with patch.object(readiness, "report", side_effect=AssertionError("requires intent before probing")):
            for provided in (None, True, PHRASE.lower(), PHRASE + " ", "GO LIVE alice/other box"):
                self.assertEqual(rows(live.enable(self.e, provided)), {"live_intent": "fail"})
        self.assertFalse(self.db.is_live())

    def test_required_unknown_and_failed_conditions_are_visible(self):
        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN, FAILED]}) as probe:
            decision = live.enable(self.e, PHRASE)
        self.assertFalse(decision["ready"])
        self.assertEqual((decision["repository"], decision["worker"]), (REPO, WORKER))
        self.assertEqual(decision["checks"][-2:], [UNKNOWN, FAILED])
        self.assertFalse(self.db.is_live())
        self.assertIsNone(self.db.get(live.INTENT))
        self.assertEqual(probe.call_args.args[1:3], (REPO, WORKER))
        self.assertTrue(probe.call_args.kwargs["probe_worker"])
        self.assertTrue(probe.call_args.kwargs["probe_github"])
        self.assertEqual(len(probe.call_args.kwargs["egress_targets"]), 5)

    def test_approval_is_bound_to_config_and_inventory(self):
        self.assertTrue(self.decide()["ready"])
        self.assertTrue(self.db.is_live())
        self.cfg["runner"]["network"] = "changed"
        self.assertFalse(self.db.is_live())
        del self.cfg["runner"]["network"]
        self.assertTrue(self.db.is_live())
        self.db.x("UPDATE machines SET host='different.example.invalid'")
        self.assertFalse(self.db.is_live())

    def test_docker_approval_requires_identity_and_refuses_daemon_changes(self):
        with patch.object(readiness, "report", return_value={"checks": [PASS]}):
            self.assertFalse(live.enable(self.e, PHRASE)["ready"])
        for binding in (["unix:///other.sock", "fixture"], [BINDING[0], "other"]):
            self.assertTrue(self.decide()["ready"])
            self.assertEqual(live.docker_bindings(self.db), {WORKER: BINDING})
            with patch.object(readiness, "report", return_value=PASSING | {"docker_binding": binding}):
                self.assertEqual(rows(live.startup(self.e))["live_intent"], "fail")
            self.assertFalse(self.db.is_live())
        self.assertTrue(self.decide()["ready"])
        self.db.put(live.DOCKER, "{}")
        self.assertFalse(self.db.is_live())

    def test_docker_replacement_requires_drain_and_new_approval(self):
        self.assertTrue(self.decide()["ready"])
        replacement = PASSING | {"docker_binding": ["unix:///new.sock", "replacement"]}
        with patch.object(readiness, "report", return_value=replacement):
            self.assertEqual(rows(live.enable(self.e, PHRASE))["docker_identity"], "fail")
            live.dry(self.db)
            self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at)
                         VALUES('cipool-test',?,?,'starting',0)""", (WORKER, REPO))
            self.assertEqual(rows(live.enable(self.e, PHRASE))["docker_identity"], "fail")
            self.assertEqual(live.docker_bindings(self.db)[WORKER], BINDING)
            self.db.x("UPDATE machines SET enabled=0")
            self.db.x("UPDATE repos SET github_id=11")
            self.e.gh.transport.repos[REPO] = {"id": 11}
            self.assertIsNone(self.e.retire_runner("cipool-test", WORKER, "DAEMON DESTROYED box RETIRE cipool-test"))
            self.db.x("UPDATE machines SET enabled=1")
            self.assertTrue(live.enable(self.e, PHRASE)["ready"])
            self.assertTrue(self.db.is_live())

    def test_docker_launch_and_cleanup_ignore_context_and_check_identity_before_stdin(self):
        self.assertTrue(self.decide()["ready"])
        machine = self.db.one("SELECT * FROM machines WHERE name=?", (WORKER,))
        executor = self.e._worker_executor(machine, self.cfg["runner"])
        with patch.object(executor, "_launch") as launch:
            executor.start("cipool-test", REPO, "synthetic")
        command = launch.call_args.args[0]
        with tempfile.TemporaryDirectory() as tmp:
            docker = Path(tmp) / "docker"
            docker.write_text("""#!/bin/sh
[ -z "$DOCKER_CONTEXT" ] && [ "$DOCKER_HOST" = unix:///run/docker.sock ] || exit 2
case "$1" in
  info) read -r payload && exit 3
        echo "$FIXTURE" ;;
  run) read -r payload && echo "$payload" ;;
  ps|rm) echo "$1" ;;
esac
""")
            docker.chmod(0o700)
            for identity, ok in (("fixture|linux|rootless", True), ("other|linux|rootless", False),
                                 ("fixture|linux|", False)):
                env = {"PATH": tmp, "DOCKER_CONTEXT": "other", "DOCKER_HOST": "unix:///other.sock",
                       "FIXTURE": identity}
                result = subprocess.run(["/bin/sh", "-c", command], env=env, input=launch.call_args.kwargs["input"],
                                        text=True, capture_output=True, timeout=5)
                self.assertEqual(result.returncode == 0, ok)
                self.assertEqual(result.stdout, "synthetic\n" if ok else "")
            for action in ("ps", "rm"):
                executor.run = Mock(return_value=subprocess.CompletedProcess([], 0, ""))
                executor.container_command(action)
                self.assertIn("export DOCKER_HOST=" + BINDING[0], executor.run.call_args.args[0][-1])

    def test_scope_requires_opt_in_and_excludes_other_admissions(self):
        add_repo(self.db, "bob/other")
        add_machine(self.db, "other")
        self.db.x("UPDATE repos SET workflow_verified=0 WHERE full_name=?", (REPO,))
        self.db.x("UPDATE machines SET allowed='bob/other' WHERE name=?", (WORKER,))
        self.cfg["auto_enable_private"] = True
        verdict = rows(self.decide())
        for check in ("repository_admission", "worker_admission", "exclusive_scope", "automatic_admission"):
            self.assertEqual(verdict[check], "fail")
        self.assertFalse(self.db.is_live())

    def test_existing_scope_can_be_disabled_but_cannot_expand_in_live_mode(self):
        add_repo(self.db, "bob/other", enabled=0)
        self.assertTrue(self.decide()["ready"])
        with self.db.operation("mode"):
            self.assertIsNotNone(apply_change(self.db, "repo", {"full_name": "bob/other", "enabled": True}))
            self.assertIsNotNone(apply_change(self.db, "machine", {"name": WORKER, "ssh_user": "other"}))
            self.assertIsNone(apply_change(self.db, "repo", {"full_name": REPO, "enabled": False}))
        self.assertTrue(self.db.is_live())

    def test_resume_only_the_approved_worker_with_unchanged_identity(self):
        self.assertTrue(self.decide()["ready"])
        def change(name=WORKER, enabled=True, **extra):
            with self.db.operation("mode"):
                return apply_change(self.db, "machine", {"name": name, "enabled": enabled, **extra}, cfg=self.cfg)
        self.assertIsNone(change(enabled=False))
        add_machine(self.db, "unlisted", enabled=0)
        self.db.x("UPDATE machines SET ever_enabled=1")
        self.assertIsNotNone(change("unlisted"))
        self.assertIsNotNone(change(slots=3))
        for field, value in (("allowed", "alice"), ("slots", 4), ("class", "opportunistic"),
                             ("extra_labels", "custom"), ("ssh_user", "other")):
            with self.subTest(field=field):
                old = self.db.one("SELECT * FROM machines WHERE name=?", (WORKER,))[field]
                self.db.x(f"UPDATE machines SET {field}=? WHERE name=?", (value, WORKER))
                self.assertIsNotNone(change())
                self.db.x(f"UPDATE machines SET {field}=? WHERE name=?", (old, WORKER))
        policies = self.db.get(live.WORKER_POLICIES)
        self.db.x("DELETE FROM settings WHERE key=?", (live.WORKER_POLICIES,))
        self.assertIsNotNone(change())
        self.db.put(live.WORKER_POLICIES, policies)
        self.assertIsNone(change())
        self.assertEqual(self.db.q("SELECT machine FROM machine_changes WHERE action='resume'"),
                         [{"machine": WORKER}])
        self.assertTrue(self.db.is_live())
        self.assertIsNone(self.db.one("SELECT probe_checked_at FROM machines WHERE name=?", (WORKER,))["probe_checked_at"])
        self.assertIsNone(change(enabled=False))
        self.db.x("UPDATE machines SET host='changed.example.invalid' WHERE name=?", (WORKER,))
        self.assertIsNotNone(change())
        self.assertFalse(self.db.q("SELECT * FROM machines WHERE enabled=1"))

    def test_missing_or_invalid_fixtures_block_without_an_egress_attempt(self):
        for fixtures in (None, [], ["bad"], [True]):
            self.cfg["readiness"]["egress_targets"] = fixtures
            with self.subTest(fixtures=fixtures), patch.object(readiness, "report", return_value=PASSING) as probe:
                self.assertEqual(rows(live.enable(self.e, PHRASE))["egress_config"], "fail")
                self.assertIsNone(probe.call_args.kwargs["egress_targets"])
        self.assertFalse(self.db.is_live())

    def test_unavailable_report_exposes_next_action_and_does_not_mutate_mode(self):
        with patch.object(readiness, "report", side_effect=RuntimeError("private error")):
            decision = live.enable(self.e, PHRASE)
        self.assertEqual(rows(decision)["readiness"], "unknown")
        self.assertIn("cipool readiness --configured",
                      next(c["reason"] for c in decision["checks"] if c["check"] == "readiness"))
        self.assertNotIn("private error", json.dumps(decision))
        self.assertFalse(self.db.is_live())
        self.assertEqual(rows(live.report(self.cfg, Mock(side_effect=sqlite3.OperationalError))), {"readiness": "unknown"})
        with patch.object(self.db, "q", side_effect=sqlite3.OperationalError):
            self.assertFalse(live.active(self.cfg, self.db))
            self.assertEqual(rows(self.decide()), {"readiness": "unknown"})

    def test_missing_required_probe_report_is_unknown(self):
        with patch.object(readiness, "report", return_value={"checks": []}):
            decision = live.enable(self.e, PHRASE)
        self.assertEqual(rows(decision)["readiness"], "unknown")
        self.assertFalse(self.db.is_live())

    def test_emergency_dry_wins_over_a_concurrent_live_check(self):
        def probe(*args, **kwargs):
            live.dry(self.db)
            return PASSING

        with patch.object(readiness, "report", side_effect=probe):
            decision = live.enable(self.e, PHRASE)
        self.assertEqual(rows(decision)["scope_changed"], "unknown")
        self.assertFalse(self.db.is_live())
        self.assertTrue(self.db.get(live.INTENT).startswith("dry:"))

    def test_scope_or_drain_change_aborts_before_persisting_mode(self):
        for change in (
            lambda: self.db.x("UPDATE machines SET host='new.example.invalid'"),
            lambda: self.db.x("UPDATE repos SET workflow_verified=0"),
            self.e.draining.set,
        ):
            self.db.x("UPDATE machines SET host='old.example.invalid'")
            self.db.x("UPDATE repos SET workflow_verified=1")

            def probe(*args, **kwargs):
                change()
                return PASSING

            with self.subTest(change=change), patch.object(readiness, "report", side_effect=probe):
                decision = live.enable(self.e, PHRASE)
            self.assertEqual(rows(decision)["scope_changed"], "unknown")
            self.assertFalse(self.db.is_live())

    def test_restart_rechecks_existing_approval_before_restoring_mode(self):
        self.assertTrue(self.decide()["ready"])

        def probe(*args, **kwargs):
            self.assertEqual(self.db.get("apply"), "0")
            return PASSING

        with patch.object(readiness, "report", side_effect=probe):
            self.assertTrue(live.startup(self.e)["ready"])
        self.assertTrue(self.db.is_live())

    def test_restart_refuses_stale_scope_and_unavailable_readiness(self):
        self.assertTrue(self.decide()["ready"])
        self.cfg["runner"]["network"] = "changed"
        with patch.object(readiness, "report", return_value=PASSING):
            self.assertEqual(rows(live.startup(self.e))["live_intent"], "fail")
        self.assertFalse(self.db.is_live())

        self.assertTrue(self.decide()["ready"])
        with patch.object(readiness, "report", side_effect=TimeoutError):
            self.assertEqual(rows(live.startup(self.e))["readiness"], "unknown")
        self.assertFalse(self.db.is_live())


    def test_parked_live_with_tracked_runners_alerts_until_live_returns(self):
        self.assertTrue(self.decide()["ready"])
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('cipool-a',?,?,'busy',1)",
                  (WORKER, REPO))
        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN]}):
            self.assertFalse(live.startup(self.e)["ready"])
        self.assertFalse(self.db.is_live())
        alert = self.db.one("SELECT detail FROM alerts WHERE kind=? AND resolved_at IS NULL", (live.PARKED,))
        self.assertIn("1 tracked runner", alert["detail"])

        with patch.object(readiness, "report", return_value=PASSING):
            self.assertTrue(live.startup(self.e, requested=True, provided=PHRASE)["ready"])
        self.assertIsNone(self.db.one("SELECT 1 FROM alerts WHERE kind=? AND resolved_at IS NULL", (live.PARKED,)))

    def test_parked_live_without_runners_or_dry_start_raises_no_alert(self):
        self.assertTrue(self.decide()["ready"])
        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN]}):
            live.startup(self.e)
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('cipool-b',?,?,'busy',1)",
                  (WORKER, REPO))
        live.dry(self.db)  # the operator's choice ends the pending retry
        self.assertIsNone(live.startup(self.e))
        self.assertIsNone(self.db.one("SELECT 1 FROM alerts WHERE kind=?", (live.PARKED,)))

    def open_alert(self, kind):
        row = self.db.one("SELECT detail FROM alerts WHERE kind=? AND resolved_at IS NULL", (kind,))
        return row and row["detail"]

    def test_restart_refused_only_by_unknown_checks_retries_until_live_returns(self):
        """A runner holding the namespace quota at restart blocks the probe pod: unknown, not failed."""
        self.assertTrue(self.decide()["ready"])
        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN]}):
            self.assertFalse(live.startup(self.e)["ready"])
        self.assertFalse(self.db.is_live())
        saved, parked = self.e.live_retry
        self.assertTrue(saved.startswith("approved:"))
        self.assertIn("image_pull [box] unknown", self.open_alert(live.REFUSED))
        self.assertIn("retries", self.open_alert(live.REFUSED))

        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN]}):
            self.assertFalse(live.retry(self.e, saved, parked), "still unknown: keep retrying")
        self.assertFalse(self.db.is_live())
        with patch.object(readiness, "report", return_value=PASSING):
            self.assertTrue(live.retry(self.e, saved, parked))
        self.assertTrue(self.db.is_live())
        self.assertTrue(live.active(self.cfg, self.db))
        self.assertIsNone(self.open_alert(live.REFUSED))

    def test_restart_refused_by_a_failed_check_does_not_retry(self):
        self.assertTrue(self.decide()["ready"])
        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN, FAILED]}):
            live.startup(self.e)
        self.assertIsNone(self.e.live_retry)
        self.assertIn("worker_rootless [box] fail", self.open_alert(live.REFUSED))
        self.assertIn("confirm live mode again", self.open_alert(live.REFUSED))

    def test_retry_stops_when_a_check_fails_or_the_operator_chooses_a_mode(self):
        self.assertTrue(self.decide()["ready"])
        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN]}):
            live.startup(self.e)
        saved, parked = self.e.live_retry
        with patch.object(readiness, "report", return_value={"checks": [FAILED]}):
            self.assertTrue(live.retry(self.e, saved, parked))
        self.assertFalse(self.db.is_live())

        live.dry(self.db)
        with patch.object(readiness, "report", side_effect=AssertionError("no probe after an operator choice")):
            self.assertTrue(live.retry(self.e, saved, parked))
        self.assertFalse(self.db.is_live())

    def test_retry_never_revives_a_changed_scope(self):
        self.assertTrue(self.decide()["ready"])
        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN]}):
            live.startup(self.e)
        saved, parked = self.e.live_retry
        self.cfg["runner"]["network"] = "changed"
        with patch.object(readiness, "report", return_value=PASSING):
            self.assertTrue(live.retry(self.e, saved, parked))
        self.assertFalse(self.db.is_live())

    def test_requested_live_at_startup_is_not_retried(self):
        self.assertTrue(self.decide()["ready"])
        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN]}):
            live.startup(self.e, requested=True, provided=PHRASE)
        self.assertIsNone(self.e.live_retry)
        self.assertIn("confirm live mode again", self.open_alert(live.REFUSED), "no retry is promised")

    def test_a_retry_that_finds_a_failure_updates_the_alert(self):
        self.assertTrue(self.decide()["ready"])
        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN]}):
            live.startup(self.e)
        saved, parked = self.e.live_retry
        with patch.object(readiness, "report", return_value={"checks": [FAILED]}):
            self.assertTrue(live.retry(self.e, saved, parked))
        detail = self.open_alert(live.REFUSED)
        self.assertIn("worker_rootless [box] fail", detail)
        self.assertNotIn("retries", detail)
        self.assertIsNone(self.db.get(live.PENDING))

    def test_a_pending_retry_survives_a_restart(self):
        self.assertTrue(self.decide()["ready"])
        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN]}):
            live.startup(self.e)
        self.assertFalse(self.db.is_live())
        self.e.live_retry = None  # a new process
        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN]}):
            self.assertFalse(live.startup(self.e)["ready"])
        self.assertIsNotNone(self.e.live_retry, "the next start resumes the retry")
        with patch.object(readiness, "report", return_value=PASSING):
            self.assertTrue(live.startup(self.e)["ready"])
        self.assertTrue(self.db.is_live())
        self.assertIsNone(self.db.get(live.PENDING))

    def test_a_tampered_or_superseded_pending_retry_is_ignored(self):
        self.assertTrue(self.decide()["ready"])
        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN]}):
            live.startup(self.e)
        for value in ("not json", json.dumps({"saved": 1, "parked": self.db.get(live.INTENT)}),
                      json.dumps({"saved": "approved:x", "parked": "dry:other"})):
            with self.subTest(value=value):
                self.db.put(live.PENDING, value)
                with patch.object(readiness, "report", side_effect=AssertionError("no resume")):
                    self.assertIsNone(live.startup(self.e))

    def test_service_retries_in_the_background(self):
        from cipool.engine import Service
        self.assertTrue(self.decide()["ready"])
        with patch.object(readiness, "report", return_value={"checks": [UNKNOWN]}):
            live.startup(self.e)
        self.cfg["live_retry_s"] = 0.01
        service = Service(self.e, stop_grace_s=1)
        with patch.object(readiness, "report", return_value=PASSING), \
                patch.object(service, "_loop"), patch.object(service, "_watch"):
            service.start()
            retry = next(t for t in service.threads if t.name == "live-retry")
            retry.join(5)
        self.assertFalse(retry.is_alive())
        self.assertTrue(self.db.is_live())
        service.stop()

    def test_live_retry_interval_is_validated(self):
        from cipool.engine import validate_live_retry
        for bad in (0, 59, 86_401, 1.5, "300", True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_live_retry(bad)
        validate_live_retry(300)


class RestartResilienceTests(unittest.TestCase):
    """A restart must restore live mode for the approved scope without an operator when only a disabled listed worker
    or CIPool's own busy Kubernetes runner prevents a worker's checks, and must never place work on a worker that was
    not freshly probed."""

    KUBE = "kube"

    def setUp(self):
        self.e, self.db, _, _ = make_engine(live=False)
        self.addCleanup(self.db._mem.close)
        self.cfg = self.e.cfg
        self.workers = [WORKER, "spare", self.KUBE]
        self.cfg["readiness"] = {"repository": REPO, "workers": self.workers, "egress_targets": TARGET_ARGS}
        add_repo(self.db, REPO)
        add_machine(self.db, WORKER)
        add_machine(self.db, "spare")
        add_machine(self.db, self.KUBE, kind="kubernetes")
        self.db.live_guard = lambda: live.active(self.cfg, self.db)
        self.phrase = f"GO LIVE {REPO} {' '.join(self.workers)}"
        self.status = {}  # worker -> status of its probe rows; default pass

    def probe(self, cfg, repo, worker, *args, **kwargs):
        status = self.status.get(worker, "pass")
        row = readiness.result("image_pull", worker, status, "simulation", "Synthetic probe.")
        evidence = {"checks": [row]}
        if worker != self.KUBE:
            evidence["docker_binding"] = BINDING
        return evidence

    def approve(self):
        with patch.object(readiness, "report", side_effect=self.probe):
            self.assertTrue(live.enable(self.e, self.phrase)["ready"])
        self.assertTrue(self.db.is_live())

    def restart(self, **kwargs):
        with patch.object(readiness, "report", side_effect=self.probe) as report:
            decision = live.startup(self.e, **kwargs)
        return decision, [call.args[2] for call in report.call_args_list]

    def busy(self, worker):
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES(?,?,?,'busy',1)",
                  (f"cipool-{worker}-1", worker, REPO))

    def placeable(self):
        return {w for w in self.workers if live.placeable(self.db, w)}

    def test_a_disabled_listed_worker_neither_blocks_a_restart_nor_receives_work(self):
        self.approve()
        self.db.x("UPDATE machines SET enabled=0 WHERE name='spare'")
        decision, probed = self.restart()
        self.assertTrue(decision["ready"])
        self.assertTrue(self.db.is_live())
        self.assertNotIn("spare", probed, "a disabled worker is not probed")
        spare = [c for c in decision["checks"] if c["check"] == "worker_admission" and c["scope"] == "spare"]
        self.assertEqual([(c["status"], c["required"]) for c in spare], [("not_applicable", False)])
        self.assertEqual(live.docker_bindings(self.db)["spare"], BINDING, "its approved daemon is kept")
        self.assertEqual(self.placeable(), {WORKER, self.KUBE})

        # Re-enabled while live: no work until a fresh probe of the approved identity passes.
        self.db.x("UPDATE machines SET enabled=1 WHERE name='spare'")
        self.assertTrue(self.db.is_live())
        self.assertNotIn("spare", self.placeable())
        self.status["spare"] = "unknown"
        with patch.object(readiness, "report", side_effect=self.probe):
            self.assertEqual(live.recheck(self.e), [])
        self.assertNotIn("spare", self.placeable())
        self.status.pop("spare")
        with patch.object(readiness, "report", side_effect=self.probe):
            self.assertEqual(live.recheck(self.e), ["spare"])
        self.assertEqual(self.placeable(), set(self.workers))

    def test_a_recheck_refuses_a_different_docker_daemon(self):
        self.approve()
        self.db.x("UPDATE machines SET enabled=0 WHERE name='spare'")
        self.restart()
        self.db.x("UPDATE machines SET enabled=1 WHERE name='spare'")
        other = lambda *a, **k: {"checks": [readiness.result("image_pull", "spare", "pass", "s", "r")],
                                 "docker_binding": ["unix:///other.sock", "x"]}
        with patch.object(readiness, "report", side_effect=other):
            self.assertEqual(live.recheck(self.e), [])
        self.assertNotIn("spare", self.placeable())

    def test_every_listed_worker_disabled_still_blocks(self):
        self.approve()
        self.db.x("UPDATE machines SET enabled=0")
        decision, probed = self.restart()
        self.assertFalse(decision["ready"])
        self.assertEqual(rows(decision)["enabled_workers"], "fail")
        self.assertEqual(probed, [])
        self.assertFalse(self.db.is_live())

    def test_a_busy_kubernetes_worker_is_deferred_and_rejoins_after_its_probe(self):
        self.approve()
        self.busy(self.KUBE)
        self.status[self.KUBE] = "unknown"  # its runner holds the pod quota, so the probe pod cannot run
        decision, _ = self.restart()
        self.assertTrue(decision["ready"])
        self.assertTrue(self.db.is_live(), "live mode returns without an operator")
        self.assertEqual(self.placeable(), {WORKER, "spare"})
        self.assertIn(self.KUBE, self.db.one("SELECT detail FROM alerts WHERE kind=? AND resolved_at IS NULL",
                                             (live.DEFERRED,))["detail"])
        self.assertIsNone(self.db.one("SELECT 1 FROM alerts WHERE kind=? AND resolved_at IS NULL", (live.REFUSED,)))

        with patch.object(readiness, "report", side_effect=self.probe):
            self.assertEqual(live.recheck(self.e), [], "still busy")
        self.status.pop(self.KUBE)
        with patch.object(readiness, "report", side_effect=self.probe):
            self.assertEqual(live.recheck(self.e), [self.KUBE])
        self.assertEqual(self.placeable(), set(self.workers))
        self.assertIsNone(self.db.one("SELECT 1 FROM alerts WHERE kind=? AND resolved_at IS NULL", (live.DEFERRED,)))

    def test_every_kubernetes_worker_busy_restores_live_with_none_placeable(self):
        self.cfg["readiness"]["workers"] = self.workers = [self.KUBE]
        self.db.x("UPDATE machines SET enabled=0 WHERE name IN (?, 'spare')", (WORKER,))
        self.phrase = f"GO LIVE {REPO} {self.KUBE}"
        self.approve()
        self.busy(self.KUBE)
        self.status[self.KUBE] = "unknown"
        self.assertTrue(self.restart()[0]["ready"])
        self.assertTrue(self.db.is_live())
        self.assertEqual(self.placeable(), set())

    def test_deferral_never_hides_failures_or_unverified_cases(self):
        cases = {
            "failed probe on the busy worker": dict(busy=self.KUBE, status={self.KUBE: "fail"}),
            "unknown without a tracked runner": dict(busy=None, status={self.KUBE: "unknown"}),
            "busy Docker worker": dict(busy=WORKER, status={WORKER: "unknown"}),
            "unknown on another worker too": dict(busy=self.KUBE, status={self.KUBE: "unknown", "spare": "unknown"}),
        }
        for name, case in cases.items():
            with self.subTest(name):
                self.setUp()
                self.approve()
                if case["busy"]:
                    self.busy(case["busy"])
                self.status = dict(case["status"])
                self.assertFalse(self.restart()[0]["ready"])
                self.assertFalse(self.db.is_live())

    def test_an_operator_confirmation_is_not_deferred(self):
        self.approve()
        live.dry(self.db)
        self.busy(self.KUBE)
        self.status[self.KUBE] = "unknown"
        decision, _ = self.restart(requested=True, provided=self.phrase)
        self.assertFalse(decision["ready"], "a fresh approval needs every enabled worker's evidence")
        self.assertFalse(self.db.is_live())

    def test_dispatch_skips_workers_held_out_of_placement(self):
        self.approve()
        self.busy(self.KUBE)
        self.status[self.KUBE] = "unknown"
        self.restart()
        names = {m["name"] for m in self.e._free_machines()}
        self.assertNotIn(self.KUBE, names)
        self.assertLessEqual({WORKER, "spare"}, names)

    def test_an_approval_saved_before_worker_tracking_places_every_enabled_worker(self):
        self.approve()
        self.db.x("DELETE FROM settings WHERE key=?", (live.CHECKED_WORKERS,))
        self.assertEqual(self.placeable(), set(self.workers))
        self.assertEqual(live.recheck(self.e), [])

    def test_a_worker_enabled_while_readiness_runs_is_not_placeable(self):
        """Only workers whose own probes are in the decision become placeable."""
        self.db.x("UPDATE machines SET enabled=0 WHERE name=?", (self.KUBE,))

        def probe_then_enable(cfg, repo, worker, *args, **kwargs):
            if worker == WORKER:
                self.db.x("UPDATE machines SET enabled=1 WHERE name=?", (self.KUBE,))
            return self.probe(cfg, repo, worker)

        with patch.object(readiness, "report", side_effect=probe_then_enable) as report:
            self.assertTrue(live.enable(self.e, self.phrase)["ready"])
        self.assertNotIn(self.KUBE, [call.args[2] for call in report.call_args_list])
        self.assertTrue(self.db.is_live())
        self.assertEqual(self.placeable(), {WORKER, "spare"})
        with patch.object(readiness, "report", side_effect=self.probe):
            self.assertEqual(live.recheck(self.e), [self.KUBE])
        self.assertEqual(self.placeable(), set(self.workers))

    def test_repeated_restarts_keep_deferring_the_same_busy_worker(self):
        self.approve()
        self.busy(self.KUBE)
        self.status[self.KUBE] = "unknown"
        for attempt in range(3):
            with self.subTest(attempt=attempt):
                self.assertTrue(self.restart()[0]["ready"])
                self.assertTrue(self.db.is_live())
                self.assertEqual(self.placeable(), {WORKER, "spare"})

    def test_a_recheck_requires_controller_evidence_as_well(self):
        self.approve()
        self.busy(self.KUBE)
        self.status[self.KUBE] = "unknown"
        self.restart()

        def worker_passes_controller_unknown(cfg, repo, worker, *args, **kwargs):
            return {"checks": [readiness.result("image_pull", worker, "pass", "s", "r"),
                               readiness.result("tailscale_version", "controller", "unknown", "s", "r"),
                               readiness.result("app_installation", repo, "unknown", "s", "skipped on purpose")]}

        with patch.object(readiness, "report", side_effect=worker_passes_controller_unknown):
            self.assertEqual(live.recheck(self.e), [])
        self.assertNotIn(self.KUBE, self.placeable())

        def github_skipped_only(cfg, repo, worker, *args, **kwargs):
            return {"checks": [readiness.result("image_pull", worker, "pass", "s", "r"),
                               readiness.result("app_installation", repo, "unknown", "s", "skipped on purpose")]}

        with patch.object(readiness, "report", side_effect=github_skipped_only):
            self.assertEqual(live.recheck(self.e), [self.KUBE])

    def test_a_recheck_discards_evidence_after_an_identity_or_approval_change(self):
        for change in ("UPDATE machines SET ssh_user='other' WHERE name='kube'",
                       "UPDATE settings SET value='approved:other' WHERE key='live_intent'"):
            with self.subTest(change=change):
                self.setUp()  # a fresh approved fixture for each case
                self.approve()
                self.busy(self.KUBE)
                self.status[self.KUBE] = "unknown"
                self.restart()
                self.status.pop(self.KUBE)
                probed = []

                def probe_then_change(cfg, repo, worker, *args, **kwargs):
                    probed.append(worker)
                    self.db.x(change)  # lands after the evidence is gathered, before it is committed
                    return self.probe(cfg, repo, worker)

                with patch.object(readiness, "report", side_effect=probe_then_change):
                    self.assertEqual(live.recheck(self.e), [])
                self.assertEqual(probed, [self.KUBE])
                self.assertFalse(live.placeable(self.db, self.KUBE))

    def test_a_first_approval_may_list_a_disabled_docker_worker_without_a_daemon(self):
        self.db.x("UPDATE machines SET enabled=0 WHERE name='spare'")
        with patch.object(readiness, "report", side_effect=self.probe) as report:
            self.assertTrue(live.enable(self.e, self.phrase)["ready"])
        self.assertNotIn("spare", [call.args[2] for call in report.call_args_list])
        self.assertTrue(self.db.is_live())
        self.assertNotIn("spare", live.docker_bindings(self.db))
        # Enabled later: still live, never placeable without a new approval, and launch refuses it.
        self.db.x("UPDATE machines SET enabled=1 WHERE name='spare'")
        self.assertTrue(self.db.is_live())
        with patch.object(readiness, "report", side_effect=self.probe):
            self.assertEqual(live.recheck(self.e), [])
        self.assertNotIn("spare", self.placeable())
        with self.assertRaises(ValueError):
            live.worker_binding(self.db, "spare", launching=True)

    def test_a_draining_service_starts_no_recheck_probe(self):
        self.approve()
        self.busy(self.KUBE)
        self.status[self.KUBE] = "unknown"
        self.restart()
        self.status.pop(self.KUBE)
        self.e.draining.set()
        with patch.object(readiness, "report", side_effect=self.probe) as report:
            self.assertEqual(live.recheck(self.e), [])
        report.assert_not_called()
        self.assertFalse(live.placeable(self.db, self.KUBE))

    def test_a_dispatch_rechecks_placement_at_its_launch_gate(self):
        self.approve()
        github_id = self.db.one("SELECT github_id FROM repos WHERE full_name=?", (REPO,))["github_id"]

        class Reached(Exception):
            pass

        def spawn():
            (machine,) = [m for m in self.e._free_machines() if m["name"] == self.KUBE]
            return machine

        machine = spawn()
        with patch.object(self.e.gh, "jit_config", side_effect=Reached):
            with self.assertRaises(Reached, msg="control: a placeable worker reaches the JIT request"):
                self.e._spawn(machine, "alice", REPO, github_id=github_id)
            self.db.x("DELETE FROM runners")
            machine = spawn()
            self.db.put(live.CHECKED_WORKERS, json.dumps([WORKER]))  # an approval committed meanwhile held kube back
            self.assertFalse(self.e._spawn(machine, "alice", REPO, github_id=github_id))
        self.assertIsNone(self.db.one("SELECT 1 FROM runners WHERE machine=?", (self.KUBE,)))

    def test_a_docker_worker_enabled_during_readiness_keeps_its_approved_daemon(self):
        self.approve()
        self.db.x("UPDATE machines SET enabled=0 WHERE name='spare'")

        def probe_then_enable(cfg, repo, worker, *args, **kwargs):
            if worker == WORKER:
                self.db.x("UPDATE machines SET enabled=1 WHERE name='spare'")
            return self.probe(cfg, repo, worker)

        with patch.object(readiness, "report", side_effect=probe_then_enable):
            self.assertTrue(live.startup(self.e)["ready"])
        self.assertTrue(self.db.is_live())
        self.assertEqual(live.docker_bindings(self.db)["spare"], BINDING)
        self.assertNotIn("spare", self.placeable())

    def test_service_rechecks_in_the_background(self):
        from cipool.engine import Service
        self.approve()
        self.busy(self.KUBE)
        self.status[self.KUBE] = "unknown"
        self.restart()
        self.status.pop(self.KUBE)
        self.cfg["live_retry_s"] = 0.01
        service = Service(self.e, stop_grace_s=1)
        # The synthetic Kubernetes worker is not in [kubernetes_workers]; keep start() from disabling it.
        with patch.object(readiness, "report", side_effect=self.probe), \
                patch("cipool.kubernetes.sync_workers"), \
                patch.object(service, "_loop"), patch.object(service, "_watch"):
            service.start()
            try:
                self.assertIn("live-recheck", [t.name for t in service.threads])
                for _ in range(500):
                    if self.KUBE in self.placeable():
                        break
                    time.sleep(0.01)
            finally:
                service.stop()
        self.assertIn(self.KUBE, self.placeable())


class LostDaemonTests(unittest.TestCase):
    phrase = "DAEMON DESTROYED box RETIRE cipool-test"

    def setUp(self):
        self.e, self.db, self.github, self.shell = make_engine(live=False)
        self.addCleanup(self.db._mem.close)
        add_repo(self.db, REPO)
        self.db.x("UPDATE repos SET github_id=11")
        self.github.repos[REPO] = {"id": 11}
        add_machine(self.db, WORKER, enabled=0)
        self.db.x("""INSERT INTO runners(name,machine,repo,state,runner_id,spawned_at)
                     VALUES('cipool-test',?,?,'stopping',7,0)""", (WORKER, REPO))
        self.db.put(live.DOCKER, json.dumps({WORKER: BINDING}))
        live.dry(self.db)

    def retire(self):
        return self.e.retire_runner("cipool-test", WORKER, self.phrase)

    def test_verified_retirement_only_releases_local_reservation(self):
        self.assertIsNone(self.retire())
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")
        self.assertEqual(self.db.one("SELECT target FROM decisions")["target"], "retire")
        self.assertEqual(self.db.one("SELECT enabled FROM machines")["enabled"], 0)
        self.assertFalse(self.db.is_live())
        self.assertEqual(live.docker_bindings(self.db)[WORKER], BINDING)
        self.assertEqual([method for method, _ in self.github.calls], ["GET", "GET"])
        self.assertFalse(self.shell.cmds)
        self.assertIsNotNone(self.retire())

    def test_refuses_live_enabled_unconfirmed_pending_and_wrong_backend(self):
        self.assertIsNotNone(self.e.retire_runner("cipool-test", WORKER, "yes"))
        self.db.put("apply", "1")
        self.assertIsNotNone(self.retire())
        live.dry(self.db)
        self.db.put(live.PENDING, json.dumps({"parked": self.db.get(live.INTENT), "saved": "approved:old"}))
        self.assertIsNotNone(self.retire())
        live.dry(self.db)
        for enabled, runtime in ((1, "docker"), (0, "podman")):
            self.db.x("UPDATE machines SET enabled=?,container_runtime=?", (enabled, runtime))
            self.assertIsNotNone(self.retire())
        self.db.x("UPDATE machines SET container_runtime='docker'")
        self.db.x("UPDATE runners SET launch_until=?", (self.e.now() + 60,))
        self.assertIn("pending", self.retire())
        self.assertFalse(self.github.calls)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")

    def test_launch_client_and_orphan_guards(self):
        with patch("cipool.engine.launch_pending", return_value=True):
            self.assertIn("pending", self.retire())
        with patch.object(self.e, "_client_elsewhere", return_value=True):
            self.assertIn("pending", self.retire())
        self.db.x("UPDATE runners SET repo=NULL, state='orphan'")
        self.assertIsNotNone(self.retire())
        self.db.x("UPDATE runners SET runner_id=NULL")
        self.assertIsNone(self.retire())
        self.assertFalse(self.github.calls)
        self.assertFalse(self.shell.cmds)

    def test_registration_job_or_uncertain_identity_keeps_reservation(self):
        for runner in ({"name": "cipool-test", "id": 8}, {"name": "renamed", "id": 7}, {}):
            self.github.runners_[REPO] = [runner]
            self.assertIsNotNone(self.retire())
        self.github.runners_[REPO] = []
        self.github.repos[REPO] = {"id": 12}
        self.assertIsNotNone(self.retire())
        self.github.repos[REPO] = {"id": 11}
        self.db.x("INSERT INTO jobs(id,repo,runner_name,status) VALUES(9,?,'cipool-test','in_progress')", (REPO,))
        self.assertIsNotNone(self.retire())
        request = self.e.gh.request
        def changed(owner, method, path, **kwargs):
            if path.endswith("/jobs/9"):
                live.dry(self.db)
                return 200, {"id": 9, "status": "completed"}
            return request(owner, method, path, **kwargs)
        with patch.object(self.e.gh, "request", side_effect=changed):
            self.assertIn("changed", self.retire())
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        self.assertFalse(self.shell.cmds)


class LostDaemonInsideLaunchWindowTests(LostDaemonTests):
    """Every check in LostDaemonTests, repeated for a runner that finished its job inside the launch window."""

    def setUp(self):
        super().setUp()
        self.db.x("UPDATE runners SET launch_until=?", (self.e.now() + 60,))
        self.job("completed")

    def job(self, status, repo=REPO):
        self.db.x("INSERT OR REPLACE INTO jobs(id,repo,runner_name,status) VALUES(8,?,'cipool-test',?)", (repo, status))

    def test_refuses_live_enabled_unconfirmed_pending_and_wrong_backend(self):
        self.db.x("DELETE FROM jobs")  # its last step expects an open window to refuse
        super().test_refuses_live_enabled_unconfirmed_pending_and_wrong_backend()

    def test_launch_client_and_orphan_guards(self):
        for client in ("cipool.engine.launch_pending", "cipool.engine.Engine._client_elsewhere"):
            with patch(client, return_value=True):
                self.assertIn("pending or settling", self.retire())
        # An orphan has no repository to match a job against, so it waits for the window.
        self.db.x("UPDATE runners SET repo=NULL, state='orphan', runner_id=NULL")
        self.assertIn("pending or settling", self.retire())
        self.db.x("UPDATE runners SET launch_until=?", (self.e.now(),))
        self.assertIsNone(self.retire())
        self.assertFalse(self.github.calls)

    def test_a_completed_job_waives_no_mode_worker_or_confirmation_check(self):
        for phrase in ("yes", self.phrase.lower(), self.phrase + " ", self.phrase.replace("box", "other")):
            self.assertIn("exact worker and runner names", self.e.retire_runner("cipool-test", WORKER, phrase))
        refusal = "select mode dry and drain"
        self.db.put("apply", "1")
        self.assertIn(refusal, self.retire())
        live.dry(self.db)
        for change in ("enabled=1", "container_runtime='podman'", "kind='kubernetes'"):
            with self.subTest(change=change):
                before = self.db.one("SELECT enabled, container_runtime, kind FROM machines")
                self.db.x("UPDATE machines SET " + change)
                self.assertIn(refusal, self.retire())
                self.db.x("UPDATE machines SET enabled=?, container_runtime=?, kind=?", tuple(before.values()))
        self.assertFalse(self.github.calls)
        self.assertIsNone(self.retire())

    def test_without_a_completed_job_retirement_waits_for_the_window(self):
        for case in (None, ("in_progress", REPO), ("completed", "bob/site")):
            with self.subTest(case=case):
                self.db.x("DELETE FROM jobs")
                if case:
                    self.job(*case)
                self.assertIn("pending or settling", self.retire())
        self.assertFalse(self.github.calls)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")

    def test_a_running_client_of_another_process_refuses(self):
        process = subprocess.Popen(["sleep", "60"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.db.x("UPDATE runners SET launch_client_pid=?, launch_client_start=?",
                  (process.pid, process_start(process.pid)))
        self.assertIn("pending or settling", self.retire())
        self.assertIsNone(process.poll())
        self.assertFalse(self.github.calls)
        process.kill()
        process.wait()
        self.assertIsNone(self.retire())


class ConfiguredReportTests(unittest.TestCase):
    def test_configured_cli_is_read_only_and_uses_same_report(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.db"
            config = Path(directory) / "config.toml"
            db = DB(str(path))
            add_repo(db, REPO)
            db.x("INSERT INTO owners(login) VALUES(?)", (REPO.split("/")[0],))
            add_machine(db, WORKER)
            config.write_text(f'[readiness]\nrepository = "{REPO}"\nworker = "{WORKER}"\negress_targets = {json.dumps(TARGET_ARGS)}\n')
            original = path.read_bytes()
            argv = ["--db", str(path), "--config", str(config), "readiness", "--configured", "--json"]
            with contextlib.redirect_stdout(StringIO()) as stream, patch.object(readiness, "report", return_value=PASSING):
                main(argv)
            result = json.loads(stream.getvalue())
            self.assertTrue(result["ready"])
            self.assertEqual((result["repository"], result["worker"]), (REPO, WORKER))
            self.assertEqual(path.read_bytes(), original)
            self.assertIsNone(db.get(live.INTENT))
            self.assertFalse(db.is_live())
            with self.assertRaisesRegex(SystemExit, "without probe overrides"):
                main(argv + ["--probe-worker"])
            path.unlink()
            with contextlib.redirect_stdout(StringIO()) as stream, self.assertRaises(SystemExit) as ex:
                main(argv)
            self.assertEqual(ex.exception.code, 1)
            self.assertEqual(rows(json.loads(stream.getvalue())), {"readiness": "unknown"})
            self.assertFalse(path.exists())
