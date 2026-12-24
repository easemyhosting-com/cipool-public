"""Offline controller cycles with simulated GitHub assignment and Kubernetes pods."""

import copy
import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from test_cipool import NOW, FakeGitHub, FakeTokens, add_repo, queue_job

from cipool.db import DB
from cipool.engine import DEFAULTS, Engine
from cipool.github import GH
from cipool.kubernetes import READINESS_LABEL
from cipool.server import apply_change

OLDER_REPO = "alice/app"
NEWER_REPO = "bob/site"
WORKERS = ("worker-a", "worker-b")
IMAGE = "registry.example/runner@sha256:" + "a" * 64


class RehearsalGitHub(FakeGitHub):
    """Track registrations issued by the actual HTTP client and report their lifecycle."""

    def __call__(self, method, url, headers, body):
        status, response_headers, data = super().__call__(method, url, headers, body)
        path = self.calls[-1][1]
        repo = "/".join(path.split("/")[2:4])
        if method == "POST" and path.endswith("/generate-jitconfig"):
            request = json.loads(body)
            self.runners_.setdefault(repo, []).append({
                "name": request["name"], "id": json.loads(data)["runner"]["id"],
                "labels": request["labels"], "status": "offline", "busy": False,
            })
        elif method == "DELETE" and "/actions/runners/" in path:
            runner_id = int(path.rsplit("/", 1)[1])
            runner = next(runner for runner in self.runners_[repo] if runner["id"] == runner_id)
            if runner["busy"]:
                raise AssertionError(f"Attempted to deregister busy runner {runner['name']}")
            self.runners_[repo].remove(runner)
        return status, response_headers, data


class RehearsalKubernetes:
    """Keep terminal pods in their namespace until kubectl confirms deletion."""

    def __init__(self):
        self.pods = {worker: {} for worker in WORKERS}
        self.launches = []
        self.deletions = []
        self.hold_deletion = set()

    def __call__(self, cmd, input=None, timeout=60):
        if cmd[-2:] == ["status", "--json"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        worker, *args = cmd[cmd.index("--namespace") + 1:]
        pods = self.pods[worker]
        out = ""
        if args[:2] == ["auth", "can-i"]:
            out = "yes"
        elif args[:2] == ["get", "pods"]:
            probe_listing = any(f"{READINESS_LABEL}=1" in arg for arg in args)
            out = json.dumps({"items": [] if probe_listing else list(pods.values())})
        elif args[:2] == ["get", "pod"]:
            out = f"pod/{args[2]}" if args[2] in pods else ""
        elif args[0] == "run":
            name = args[1]
            if pods:
                raise AssertionError(f"Attempted to exceed the one-pod quota on {worker}")
            overrides = json.loads(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--overrides=")))
            if not input or "--stdin" not in args or input.strip() in " ".join(cmd):
                raise AssertionError("Expected the synthetic JIT configuration on stdin only")
            pods[name] = {"metadata": {"name": name, "labels": overrides["metadata"]["labels"]},
                          "status": {"phase": "Running"}}
            self.launches.append((worker, name))
        elif args[:2] == ["delete", "pod"]:
            name = args[2]
            self.deletions.append((worker, name))
            if name in self.hold_deletion:
                return SimpleNamespace(returncode=1, stdout=f'pod "{name}" deleted',
                                       stderr="timed out waiting for the condition")
            pods.pop(name, None)
        else:
            raise AssertionError(f"Unexpected kubectl command: {cmd}")
        return SimpleNamespace(returncode=0, stdout=out, stderr="")


class DispatchRehearsal(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(TemporaryDirectory())
        self.db = DB(str(Path(state) / "state.db"))
        self.github = RehearsalGitHub()
        self.kube = RehearsalKubernetes()
        self.now = NOW
        cfg = copy.deepcopy(DEFAULTS)
        cfg["runner"].update(image=IMAGE, entrypoint="/usr/local/bin/cipool-runner")
        cfg["kubernetes_workers"] = {
            worker: {"in_cluster": True, "namespace": worker, "slots": 1, "arch": "arm64"}
            for worker in WORKERS
        }
        self.engine = Engine(self.db, gh=GH(FakeTokens(), transport=self.github),
                             cfg=cfg, run=self.kube, now=lambda: self.now)
        for repo in (OLDER_REPO, NEWER_REPO):
            owner = repo.split("/")[0]
            self.db.x("INSERT INTO owners(login,token_ok) VALUES(?,1)", (owner,))
            add_repo(self.db, repo)
        self.engine.tick()  # Discover the fixture workers while the local controller is in dry run.
        for worker in WORKERS:
            self.assertEqual(self.engine.check_machine(worker)["status"], "ready")
            self.assertIsNone(apply_change(self.db, "machine", {"name": worker, "enabled": True},
                                           dashboard_connection=self.engine.machine_connection))

    def queue(self, repo, job_id, age=0):
        queue_job(self.github, repo, job_id, created=self.now - age)

    def actions(self):
        return {entry["job_id"]: entry["action"] for entry in self.engine.last_plan}

    def launch_queued_jobs(self, expected_actions):
        self.engine.tick()
        self.assertFalse(self.db.is_live())
        self.assertEqual(self.actions(), expected_actions)
        self.assertEqual(self.github.jit_n, 0)
        self.assertEqual(self.kube.launches, [])

        self.db.put("apply", "1")  # Simulate established approval for this isolated fixture.
        self.engine.tick()
        self.assertEqual(self.actions(), expected_actions)
        self.assertEqual(self.github.jit_n, 2)
        self.assertCountEqual([worker for worker, _ in self.kube.launches], WORKERS)

    def assign(self, repo, job_id):
        runner, = self.github.runners_[repo]
        name = runner["name"]
        worker, = (worker for worker, pods in self.kube.pods.items() if name in pods)
        job, = self.github.jobs_[job_id]
        self.assertLessEqual(set(job["labels"]), set(runner["labels"]))
        self.report_job(repo, job_id, "in_progress", runner_name=name, started_at=self.timestamp())
        runner.update(status="online", busy=True)
        return worker, name

    def timestamp(self):
        return datetime.fromtimestamp(self.now, UTC).isoformat()

    def report_job(self, repo, job_id, status, **fields):
        run = next(run for run in self.github.runs_[repo] if run["id"] == job_id)
        run["status"] = status
        self.github.jobs_[job_id][0].update(status=status, **fields)

    def finish(self, repo, job_id, worker, name):
        self.report_job(repo, job_id, "completed", conclusion="success", completed_at=self.timestamp())
        runner, = self.github.runners_[repo]
        runner.update(status="offline", busy=False)
        self.kube.pods[worker][name]["status"]["phase"] = "Succeeded"

    def worker(self, name):
        return next(worker for worker in self.engine.snapshot()["machines"] if worker["name"] == name)

    def test_offboarded_job_stays_in_history_while_another_repository_dispatches(self):
        self.queue(OLDER_REPO, 101, age=600)
        self.queue(NEWER_REPO, 201)
        self.engine.tick()
        self.assertEqual(self.actions(), {101: "spawn", 201: "spawn"})

        self.db.x("UPDATE repos SET enabled=0 WHERE full_name=?", (OLDER_REPO,))
        self.db.put("apply", "1")  # Simulated approval in this disposable fixture only.
        self.engine.tick()
        self.assertEqual(self.actions(), {201: "spawn"})
        self.assertEqual(self.github.jit_n, 1)
        self.assertEqual(len(self.github.runners_[NEWER_REPO]), 1)
        self.assertEqual(len(self.kube.launches), 1)
        state = self.engine.snapshot()
        self.assertEqual([j["id"] for j in state["queue"]], [201])
        history, = state["unmonitored_queue"]
        self.assertEqual(history["id"], 101)
        self.assertFalse(history["can_prioritize"])

    def test_contending_repositories_share_both_slots_and_reuse_only_confirmed_capacity(self):
        for offset, job_id in enumerate((101, 102, 103)):
            self.queue(OLDER_REPO, job_id, age=600 - offset)
        self.queue(NEWER_REPO, 201, age=20)
        self.queue(NEWER_REPO, 202, age=10)

        self.launch_queued_jobs({101: "spawn", 201: "spawn", 102: "wait", 103: "wait", 202: "wait"})
        older_worker, older_name = self.assign(OLDER_REPO, 101)
        newer_worker, newer_name = self.assign(NEWER_REPO, 201)
        self.now += 2 * DEFAULTS["spawn_grace_s"] + 1
        self.engine.tick()

        self.assertEqual(self.actions(), {102: "wait", 103: "wait", 202: "wait"})
        self.assertEqual(self.worker(older_worker)["busy"], 1)
        self.assertEqual(self.worker(newer_worker)["busy"], 1)
        self.assertEqual(self.github.jit_n, 2)

        self.finish(NEWER_REPO, 201, newer_worker, newer_name)
        self.kube.hold_deletion.add(newer_name)
        self.engine.tick()
        self.assertEqual(self.actions(), {102: "wait", 103: "wait", 202: "wait"})
        self.assertIn(newer_name, self.kube.pods[newer_worker])
        self.assertEqual(self.worker(newer_worker)["runners"],
                         [{"name": newer_name, "repo": NEWER_REPO, "state": "stopping", "size": "standard", "stop_reason": ""}])
        self.assertEqual(self.github.jit_n, 2)
        self.assertEqual(len(self.kube.launches), 2)

        self.kube.hold_deletion.clear()
        self.engine.tick()
        self.assertEqual(self.actions(), {202: "spawn", 102: "wait", 103: "wait"})
        self.assertEqual(len(self.kube.launches), 3)
        self.assertEqual(self.kube.launches[-1][0], newer_worker)
        replacement, = self.github.runners_[NEWER_REPO]
        self.assertEqual(replacement["name"], self.kube.launches[-1][1])
        self.assertNotIn(newer_name, self.kube.pods[newer_worker])
        self.assertIn(older_name, self.kube.pods[older_worker])
        self.assertEqual(len(self.github.deleted), 1)

    def test_drained_worker_finishes_and_cleans_up_while_fresh_jobs_wait(self):
        self.queue(OLDER_REPO, 101, age=30)
        self.queue(NEWER_REPO, 201, age=20)
        self.launch_queued_jobs({101: "spawn", 201: "spawn"})
        drained, active_name = self.assign(OLDER_REPO, 101)
        peer, peer_name = self.assign(NEWER_REPO, 201)
        self.now += 2 * DEFAULTS["spawn_grace_s"] + 1
        self.engine.tick()

        self.assertIsNone(apply_change(self.db, "machine", {"name": drained, "enabled": False},
                                       dashboard_connection=self.engine.machine_connection))
        self.queue(OLDER_REPO, 102)
        self.engine.tick()
        worker = self.worker(drained)
        self.assertEqual((worker["enabled"], worker["slots"], worker["busy"]), (0, 1, 1))
        self.assertEqual(worker["runners"], [{"name": active_name, "repo": OLDER_REPO, "state": "busy", "size": "standard",
                                              "stop_reason": ""}])
        self.assertEqual(self.actions(), {102: "wait"})
        self.assertEqual(self.kube.deletions, [])
        self.assertEqual(self.github.deleted, [])

        self.finish(OLDER_REPO, 101, drained, active_name)
        self.engine.tick()
        worker = self.worker(drained)
        self.assertEqual((worker["enabled"], worker["slots"], worker["runners"]), (0, 1, []))
        self.assertEqual(self.actions(), {102: "wait"}, "the drained worker now has a free physical slot")
        self.assertEqual(self.github.jit_n, 2)
        self.assertEqual(self.github.runners_[OLDER_REPO], [])
        self.assertEqual(self.kube.deletions, [(drained, active_name)])
        self.assertEqual(self.kube.pods[drained], {})
        self.assertEqual(self.db.one("SELECT status, conclusion, runner_name FROM jobs WHERE id=101"),
                         {"status": "completed", "conclusion": "success", "runner_name": active_name})

        self.finish(NEWER_REPO, 201, peer, peer_name)
        self.engine.tick()
        self.assertEqual(self.actions(), {102: "spawn"})
        self.assertEqual(len(self.kube.launches), 3)
        self.assertEqual(self.kube.launches[-1][0], peer)
        self.assertEqual(self.kube.pods[drained], {})
