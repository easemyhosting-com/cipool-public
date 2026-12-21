"""Offline rehearsal of a busy Kubernetes worker across a controller restart."""
import json
import tempfile
import unittest
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from test_cipool import NOW, FakeGitHub, FakeTokens, add_repo, queue_job
from test_kubernetes_readiness import RUNNER, SPEC, FakeKubectl, res
from test_readiness import TARGET_ARGS

from cipool import egress, kubernetes, live, machines, readiness
from cipool.appauth import app_manifest
from cipool.db import DB
from cipool.engine import DEFAULTS, Engine, Service
from cipool.github import GH

REPO = "fixture-owner/fixture-repo"
WORKER = "cluster-a"


class OnePodNamespace(FakeKubectl):
    """A `pods` ResourceQuota counts nonterminal pods, including a running job."""

    def __init__(self):
        super().__init__()
        self.pods = {}
        self.started = []
        self.deleted = []
        self.probe_results = []

    def __call__(self, argv, input=None, timeout=60):
        args = argv[argv.index("--namespace") + 2:]
        if args[:2] == ["get", "pods"] and not any(arg.endswith(f"{kubernetes.READINESS_LABEL}=1") for arg in args):
            return res(out=json.dumps({"items": list(self.pods.values())}))
        if args[:2] == ["delete", "pod"]:
            name = args[2]
            assert self.pods[name]["status"]["phase"] == "Succeeded"
            self.deleted.append(name)
            del self.pods[name]
            return res()
        if args[0] == "run":
            occupied = any(pod["status"]["phase"] not in ("Succeeded", "Failed") for pod in self.pods.values())
            quota = res(1, err='pods "fixture" is forbidden: exceeded quota: cipool-runner-pods')
            if "--rm" in args:
                self.probe_results.append("quota" if occupied else "ran")
                if occupied:
                    return quota
            elif "--dry-run=server" in args:
                admission = super().__call__(argv, input=input, timeout=timeout)
                return quota if occupied and admission.returncode == 0 else admission
            else:
                assert not occupied
                overrides = json.loads(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--overrides=")))
                name = args[1]
                self.started.append(name)
                self.pods[name] = {"metadata": {"name": name, **overrides["metadata"]},
                                   "status": {"phase": "Running"}}
                return res()
        return super().__call__(argv, input=input, timeout=timeout)


class BusyKubernetesRestartRehearsal(unittest.TestCase):
    def test_saved_live_returns_after_the_busy_pod_finishes(self):
        namespace = OnePodNamespace()
        github = FakeGitHub()
        cfg = deepcopy(DEFAULTS)
        cfg["runner"].update(RUNNER)
        cfg["placement"]["enabled"] = False
        cfg["kubernetes_workers"] = {WORKER: SPEC}
        cfg["readiness"] = {"repository": REPO, "worker": WORKER, "egress_targets": TARGET_ARGS}
        now = NOW

        # Use real readiness checks with simulated API responses and fixture listening checks.
        app = Mock()
        app.configured.return_value = True
        app.repository_installation.return_value = 200, {
            "id": 101, "suspended_at": None, "account": {"type": "User"},
            "permissions": app_manifest("fixture", "")["default_permissions"],
        }
        app.read_installation_repository.return_value = 200, {
            "id": 102, "full_name": REPO, "private": True, "archived": False,
        }
        github.repos[REPO] = {"id": 102}
        tokens = Mock()
        tokens._gh.return_value = None
        self.enterContext(patch.object(readiness, "AppAuth", return_value=app))
        self.enterContext(patch.object(readiness, "TokenProvider", return_value=tokens))
        self.enterContext(patch.object(readiness, "tailscale_configured", return_value=False))
        self.enterContext(patch.object(machines, "tailscale_status", return_value=(None, [])))
        self.enterContext(patch.object(egress, "endpoint_listening", return_value=True))

        state_path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "rehearsal.db"

        def controller():
            db = DB(state_path)
            engine = Engine(db, gh=GH(FakeTokens(), transport=github), cfg=deepcopy(cfg),
                            run=namespace, now=lambda: now)
            db.live_guard = lambda: live.active(engine.cfg, db)
            return engine

        original = controller()
        original.db.x("INSERT INTO owners(login,token_ok) VALUES(?,1)", (REPO.split("/")[0],))
        add_repo(original.db, REPO)
        original.db.x("UPDATE repos SET github_id=102 WHERE full_name=?", (REPO,))
        kubernetes.sync_workers(original.db, original.kubernetes_workers)
        original.db.x("UPDATE machines SET enabled=1 WHERE name=?", (WORKER,))
        self.assertFalse(original.db.is_live())
        verdict = live.enable(original, f"GO LIVE {REPO} {WORKER}")
        self.assertTrue(verdict["ready"], live.blocking(verdict))
        approved = original.db.get(live.INTENT)

        queue_job(github, REPO, 1)
        original.tick()
        (runner,) = namespace.started
        runner_id = original.db.one("SELECT runner_id FROM runners WHERE name=?", (runner,))["runner_id"]
        registration = {"id": runner_id, "name": runner, "status": "online", "busy": True}
        github.runners_[REPO] = [registration]
        run = github.runs_[REPO][0]
        job = github.jobs_[1][0]
        run["status"] = "in_progress"
        job.update(status="in_progress", runner_name=runner, started_at=datetime.fromtimestamp(now, UTC).isoformat())
        original.tick()
        self.assertEqual(original.db.one("SELECT state FROM runners WHERE name=?", (runner,))["state"], "busy")
        original.db.close()

        restarted = controller()
        db = restarted.db
        self.addCleanup(db.close)
        self.assertEqual(db.get(live.INTENT), approved)
        self.assertEqual(db.one("SELECT state FROM runners WHERE name=?", (runner,))["state"], "busy")
        verdict = live.startup(restarted)
        # The busy runner holds the one-pod quota, so only this worker's probe could not run. Live mode returns at
        # once for the saved approval; the worker is held out of placement until a fresh probe passes.
        self.assertTrue(verdict["ready"], live.blocking(verdict))
        self.assertEqual({row["check"]: row["status"] for row in verdict["checks"] if row["scope"] == WORKER
                          and row["status"] != "pass"},
                         {"k8s_admission": "unknown", "image_pull": "unknown", "egress": "unknown",
                          "worker_deferred": "not_applicable"})
        self.assertTrue(db.is_live())
        self.assertEqual(db.get(live.INTENT), approved)
        self.assertIsNone(live.pending_approval(db))
        self.assertFalse(live.placeable(db, WORKER))
        self.assertEqual({row["kind"] for row in db.q("SELECT kind FROM alerts WHERE resolved_at IS NULL")},
                         {live.DEFERRED})

        queue_job(github, REPO, 2)
        service = Service(restarted)
        self.addCleanup(service.stop)
        waits, live_ticks = [], []

        def wait_for_recheck(seconds):
            nonlocal now
            waits.append(seconds)
            if len(waits) > 2:
                return True  # Bound the rehearsal even if the worker never rejoins.
            now += seconds
            if len(waits) == 2:
                run["status"] = "completed"
                job.update(status="completed", conclusion="success",
                           completed_at=datetime.fromtimestamp(now, UTC).isoformat())
                registration.update(status="offline", busy=False)
                namespace.pods[runner]["status"]["phase"] = "Succeeded"
            restarted.tick()
            live_ticks.append((
                db.is_live(),
                live.placeable(db, WORKER),
                db.one("SELECT state FROM runners WHERE name=?", (runner,))["state"],
                list(namespace.started),
            ))
            return False

        # Start the real recheck thread. Drive controller ticks and its clock without wall-clock delays.
        with (patch.object(service.stop_ev, "wait", side_effect=wait_for_recheck),
              patch.object(service, "_loop"), patch.object(service, "_watch"), patch.object(service, "_stats")):
            service.start()
            self.assertNotIn("live-retry", [thread.name for thread in service.threads])
            recheck = next(thread for thread in service.threads if thread.name == "live-recheck")
            recheck.join(5)
            self.assertFalse(recheck.is_alive(), "live recheck did not finish")

        self.assertEqual(waits, [cfg["live_retry_s"]] * 3)
        # Live throughout, and no runner starts on the held-back worker while the job waits.
        self.assertEqual([tick[:2] for tick in live_ticks], [(True, False), (True, False)])
        self.assertEqual([tick[3] for tick in live_ticks], [[runner], [runner]])
        self.assertEqual(namespace.probe_results, ["ran", "quota", "quota", "ran"])
        self.assertTrue(db.is_live())
        self.assertTrue(live.placeable(db, WORKER), "the worker rejoined after its own probe passed")
        self.assertEqual(db.get(live.INTENT), approved)
        self.assertEqual(db.q("SELECT kind FROM alerts WHERE resolved_at IS NULL"), [])
        self.assertEqual(db.one("SELECT status, conclusion FROM jobs WHERE id=1"),
                         {"status": "completed", "conclusion": "success"})
        # Live mode reaped the finished runner during the wait: its pod and registration are gone.
        self.assertEqual(db.one("SELECT state FROM runners WHERE name=?", (runner,))["state"], "gone")
        self.assertNotIn(runner, namespace.pods)

        restarted.tick()  # the worker rejoined, so the waiting job now gets a runner
        self.assertEqual(namespace.deleted, [runner])
        self.assertEqual(github.deleted, [f"/repos/{REPO}/actions/runners/{registration['id']}"])
        self.assertEqual(len(namespace.started), 2)
        followup = namespace.started[1]
        self.assertNotEqual(followup, runner)
        self.assertEqual(db.one("SELECT state FROM runners WHERE name=?", (followup,))["state"], "starting")
