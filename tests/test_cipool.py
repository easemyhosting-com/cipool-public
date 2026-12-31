"""All results here are SIMULATED (fake GitHub transport, fake shell). Nothing touches the network."""
import json, os, subprocess, sys, time, unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool.db import DB
from cipool.engine import Engine, DEFAULTS
from cipool.github import GH, GHError
from cipool.router import decide, hosted_minutes, HOSTED, fleet_value
from cipool.server import apply_change, resolve_bind
import copy

NOW = 1_800_000_000.0


class FakeTokens:
    def token(self, owner, purpose="repo"): return "tok-" + owner
    def kind(self, owner, purpose="repo"): return "pat"
    def accounts(self): return ["alice", "bob"]


class FakeGitHub:
    """Transport that emulates the GitHub endpoints cipool uses."""
    def __init__(self):
        self.vars, self.usage, self.runs_, self.jobs_, self.runners_ = {}, {}, {}, {}, {}
        self.replaced_jobs = {}  # job ID -> a job of an earlier attempt, which run reads no longer list
        self.calls, self.fail_usage, self.jit_n, self.deleted = [], set(), 0, []
        self.repos = {}

    def __call__(self, method, url, headers, body):
        path = url.replace("https://api.github.com", "")
        self.calls.append((method, path))
        j = lambda d, s=200: (s, {}, json.dumps(d).encode())
        if path == "/user":
            return j({"login": headers["Authorization"].split("tok-")[-1]})
        if path.startswith("/repos/") and path.count("/") == 3:
            repo = path.removeprefix("/repos/")
            return j({"full_name": repo, "private": True, "archived": False, **self.repos.get(repo, {})})
        if path.startswith("/user/repos"): return j([])
        if "/settings/billing/usage" in path:
            owner = path.split("/")[2]
            if owner in self.fail_usage: return j({"message": "Not Found"}, 404)
            return j(self.usage.get(owner, {"usageItems": []}))
        if "/actions/variables" in path:
            repo = "/".join(path.split("/")[2:4])
            if method == "GET":
                v = self.vars.get(repo)
                return j({"name": "CI_RUNNER", "value": v}) if v else j({"message": "nf"}, 404)
            self.vars[repo] = json.loads(body)["value"]; return j({}, 204 if method == "PATCH" else 201)
        if "/actions/jobs/" in path:
            job = self.replaced_jobs.get(int(path.split("/")[-1]))
            return j(job) if job else (404, {}, b"{}")
        if "/actions/runs/" in path and path.endswith(("/jobs?per_page=100",)):
            rid = int(path.split("/")[-2]); return j({"jobs": self.jobs_.get(rid, [])})
        if "/actions/runs?created=" in path:
            return j({"workflow_runs": [], "total_count": 0})
        if "/actions/runs?" in path:
            repo = "/".join(path.split("/")[2:4]); st = path.split("status=")[1].split("&")[0]
            return j({"workflow_runs": [r for r in self.runs_.get(repo, []) if r["status"] == st]})
        if "generate-jitconfig" in path:
            self.jit_n += 1
            # GitHub's response lists the runner's labels; jit_extra_labels stands in for labels it might add.
            labels = json.loads(body)["labels"] + getattr(self, "jit_extra_labels", [])
            return j({"encoded_jit_config": "SECRETJIT", "runner": {"id": 100 + self.jit_n,
                                                                    "labels": [{"name": x} for x in labels]}}, 201)
        if "/actions/runners" in path and method == "GET":
            repo = "/".join(path.split("/")[2:4]); return j({"runners": self.runners_.get(repo, [])})
        if "/actions/runners/" in path and method == "DELETE":
            self.deleted.append(path); return j({}, 204)
        return j({"message": "unhandled " + path}, 500)


class FakeShell:
    """Fake `run` for docker/ssh/tailscale. Records every command and stdin."""
    def __init__(self):
        self.cmds, self.stdin, self.containers, self.fail_start = [], [], set(), False
    def __call__(self, cmd, input=None, timeout=60):
        self.cmds.append(cmd); self.stdin.append(input)
        text = " ".join(cmd)
        ok = lambda out="": SimpleNamespace(returncode=0, stdout=out, stderr="")
        if cmd[:2] == ["uname", "-m"]: return ok("x86_64")
        if "docker info" in text: return ok("27.0|x86_64")
        if "docker ps" in text: return ok("\n".join(self.containers))
        if "docker run" in text:
            if self.fail_start: return SimpleNamespace(returncode=1, stdout="", stderr="no space left")
            self.containers.add(text.split("--name ")[1].split()[0]); return ok("id")
        if "docker rm" in text:
            self.containers.discard(text.rsplit(" ", 1)[1])
            return ok()
        return ok()


def make_engine(live=True, usage=None, path=":memory:"):
    db = DB(path)
    gh_t = FakeGitHub()
    gh = GH(FakeTokens(), transport=gh_t)
    sh = FakeShell()
    cfg = copy.deepcopy(DEFAULTS)
    cfg["placement"]["enabled"] = False
    cfg["runner"].update(image="registry.example/test@sha256:" + "0" * 64, entrypoint="/usr/local/bin/cipool-runner")
    e = Engine(db, gh=gh, cfg=cfg, run=sh, now=lambda: NOW)
    db.put("apply", "1" if live else "0")
    for o in ("alice", "bob"):
        db.x("INSERT INTO owners(login,token_ok) VALUES(?,1)", (o,))
    return e, db, gh_t, sh


def add_repo(db, full, enabled=1, private=1, prio=5, archived=0):
    o, n = full.split("/")
    db.x("INSERT INTO repos(full_name,owner,name,private,archived,enabled,priority,workflow_verified) VALUES(?,?,?,?,?,?,?,1)",
         (full, o, n, private, archived, enabled, prio))


def add_machine(db, name, slots=2, cls="always_on", online=1, kind="local", enabled=1):
    db.x("INSERT INTO machines(name,kind,host,arch,enabled,slots,class,online,probe_checked_at) VALUES(?,?,?,?,?,?,?,?,?)",
         (name, kind, name + ".test", "x64", enabled, slots, cls, online, NOW))


def queue_job(gh_t, repo, jid, labels=("self-hosted", "fleet"), created=NOW - 60, fork=False, run_id=None):
    run_id = run_id or jid
    gh_t.runs_.setdefault(repo, []).append({"id": run_id, "status": "queued", "name": "CI", "event": "push",
        "head_repository": {"full_name": "evil/fork" if fork else repo}})
    gh_t.jobs_[run_id] = [{"id": jid, "name": f"job{jid}", "status": "queued", "labels": list(labels),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created)), "html_url": "u"}]


class RouterDecision(unittest.TestCase):
    def test_hosted_when_plenty_left(self):
        self.assertEqual(decide(2000, 500, 200, "hosted", 100, True)[0], "hosted")

    def test_fleet_near_reserve(self):
        self.assertEqual(decide(2000, 1801, 200, "hosted", 100, True)[0], "fleet")

    def test_fleet_when_exhausted(self):
        self.assertEqual(decide(2000, 2000, 200, "hosted", 100, True)[0], "fleet")

    def test_hysteresis_prevents_flapping(self):
        # remaining 250: above reserve (200) but within hysteresis (300) -> stays on fleet
        self.assertEqual(decide(2000, 1750, 200, "fleet", 100, True)[0], "fleet")
        self.assertEqual(decide(2000, 1750, 200, "hosted", 100, True)[0], "hosted")

    def test_unknown_keeps_last(self):
        self.assertEqual(decide(2000, 0, 200, "fleet", 100, True, usage_known=False, last="fleet")[0], "fleet")

    def test_no_pool_with_allowance_goes_hosted(self):
        t, r = decide(2000, 1900, 200, "hosted", 100, False)
        self.assertEqual(t, "hosted"); self.assertIn("no pool machine", r)

    def test_no_pool_and_exhausted_stays_fleet(self):
        self.assertEqual(decide(2000, 2000, 200, "hosted", 100, False)[0], "fleet")

    def test_exhausted_without_worker_follows_pool_without_worker(self):
        self.assertEqual(decide(2000, 2000, 200, "hosted", 100, False, without_worker="if-enabled")[0], "fleet")
        self.assertEqual(decide(2000, 2000, 200, "hosted", 100, False, without_worker="if-enabled",
                                pool_enabled=False)[0], "hosted")
        self.assertEqual(decide(2000, 2000, 200, "hosted", 100, False, without_worker="never")[0], "hosted")
        self.assertEqual(decide(2000, 2000, 200, "hosted", 100, True, without_worker="never")[0], "fleet")

    def test_month_rollover(self):
        self.assertEqual(decide(2000, 1900, 200, "hosted", 100, True)[0], "fleet")
        self.assertEqual(decide(2000, 0, 200, "fleet", 100, True)[0], "hosted")


class Accounting(unittest.TestCase):
    def test_multipliers_and_private_only(self):
        u = {"usageItems": [
            {"product": "Actions", "sku": "Actions Linux", "unitType": "Minutes", "quantity": 100, "repositoryName": "priv"},
            {"product": "Actions", "sku": "Actions Windows", "unitType": "Minutes", "quantity": 10, "repositoryName": "priv"},
            {"product": "Actions", "sku": "Actions macOS 3-core", "unitType": "Minutes", "quantity": 5, "repositoryName": "priv"},
            {"product": "Actions", "sku": "Actions Linux", "unitType": "Minutes", "quantity": 999, "repositoryName": "pub"},
            {"product": "Actions", "sku": "Actions Self-hosted", "unitType": "Minutes", "quantity": 50, "repositoryName": "priv"},
            {"product": "Copilot", "sku": "x", "unitType": "Requests", "quantity": 7}]}
        self.assertEqual(hosted_minutes(u, {"priv": True, "pub": False}), 100 + 20 + 50)
        self.assertEqual(hosted_minutes(u, {"priv": True, "pub": False}, count_self_hosted=True), 100 + 20 + 50 + 50)
        self.assertEqual(hosted_minutes(u, {"priv": True, "pub": False}, use_multipliers=False), 115)


class RouterApply(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        add_repo(self.db, "alice/a1"); add_repo(self.db, "alice/a2"); add_repo(self.db, "alice/pub", private=0)
        add_machine(self.db, "m1")
        self.g.usage["alice"] = {"usageItems": [{"product": "Actions", "sku": "Actions Linux", "unitType": "Minutes",
                                                 "quantity": 1900, "repositoryName": "a1"}]}

    def test_writes_once_and_not_again(self):
        self.e.router.run(apply=True)
        self.assertEqual(self.g.vars["alice/a1"], fleet_value()); self.assertEqual(self.g.vars["alice/a2"], fleet_value())
        writes = [c for c in self.g.calls if c[0] in ("PATCH", "POST") and "variables" in c[1]]
        self.assertEqual(len(writes), 2)
        self.e.router.run(apply=True)
        writes2 = [c for c in self.g.calls if c[0] in ("PATCH", "POST") and "variables" in c[1]]
        self.assertEqual(len(writes2), 2, "no new writes when nothing changed")

    def test_public_repo_never_touched(self):
        self.e.router.run(apply=True)
        self.assertNotIn("alice/pub", self.g.vars)

    def test_dry_run_writes_nothing(self):
        rows = self.e.router.run(apply=False)
        self.assertFalse(self.g.vars); self.assertEqual({r["target"] for r in rows}, {"fleet"})

    def test_shared_allowance_across_repos(self):
        rows = self.e.router.run(apply=False)
        self.assertEqual({r["used"] for r in rows}, {1900.0})  # one number for both repos

    def test_api_error_keeps_last_and_alerts_after_n(self):
        self.e.router.run(apply=True)
        self.g.fail_usage.add("alice")
        for _ in range(3):
            rows = self.e.router.run(apply=True)
        self.assertEqual(rows[0]["target"], "fleet")
        self.assertTrue(self.db.one("SELECT * FROM alerts WHERE kind='usage-unreadable' AND resolved_at IS NULL"))

    def test_switches_back_to_hosted_on_rollover(self):
        self.e.router.run(apply=True)
        self.g.usage["alice"] = {"usageItems": []}
        self.e.router.run(apply=True)
        self.assertEqual(self.g.vars["alice/a1"], HOSTED)

    def test_repository_replaced_before_discovery_is_not_written(self):
        self.db.x("UPDATE repos SET github_id=1 WHERE full_name='alice/a1'")
        self.db.x("UPDATE repos SET github_id=5 WHERE full_name='alice/a2'")
        self.g.repos["alice/a1"] = {"id": 2}  # deleted and recreated under the same name
        self.g.repos["alice/a2"] = {"id": 5}
        rows = {r["repo"]: r for r in self.e.router.run(apply=True)}
        self.assertNotIn("alice/a1", self.g.vars, "an unreviewed replacement must not get CI_RUNNER")
        self.assertEqual(rows["alice/a1"]["applied"], 0)
        self.assertIn("write failed", rows["alice/a1"]["reason"])
        self.assertEqual(self.g.vars["alice/a2"], fleet_value(), "the unchanged repository still routes")

    def test_repository_rebound_during_an_exact_routing_write_is_not_written(self):
        self.db.x("UPDATE repos SET github_id=1 WHERE full_name='alice/a1'")
        self.g.repos["alice/a1"] = {"id": 1}
        fake = self.g

        def transport(method, url, headers, body):
            if method == "GET" and url.endswith("/repos/alice/a1/actions/variables/CI_RUNNER"):
                self.db.x("UPDATE repos SET github_id=2 WHERE full_name='alice/a1'")  # discovery found a replacement
            return fake(method, url, headers, body)
        self.e.gh.transport = transport
        rows = {r["repo"]: r for r in self.e.router.run(apply=True)}
        self.assertNotIn("alice/a1", self.g.vars)
        self.assertIn("routing inputs changed before write", rows["alice/a1"]["reason"])
        self.assertEqual(self.g.vars["alice/a2"], fleet_value())

    def test_no_machine_online_goes_hosted_while_allowance_remains(self):
        self.db.x("UPDATE machines SET online=0")
        self.e.router.run(apply=True)
        self.assertEqual(self.g.vars["alice/a1"], HOSTED)


class Dispatcher(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        add_repo(self.db, "alice/lo", prio=1); add_repo(self.db, "alice/hi", prio=9)
        add_machine(self.db, "home", slots=1, cls="always_on")

    def spawn_names(self):
        return [c for c in self.sh.cmds if "docker run" in " ".join(c)]

    def test_the_plan_says_which_runners_were_started(self):
        queue_job(self.g, "alice/hi", 1)
        self.e.collect()
        self.assertNotIn("launched", self.e.dispatch(apply=False)[0])
        with patch.object(self.e, "_spawn", return_value=False):  # admission changed at the last moment
            self.assertNotIn("launched", self.e.dispatch(apply=True)[0])
        row = self.e.dispatch(apply=True)[0]
        self.assertEqual((row["action"], row["launched"]), ("spawn", True))
        # GitHub still lists the job as queued: the snapshot must tell it apart from one that has yet to start.
        snapshot = self.e.snapshot()
        self.assertEqual([(j["id"], j["status"]) for j in snapshot["queue"]], [(1, "queued")])
        self.assertTrue(snapshot["plan"][0]["launched"])
        # Later cycles report the same start as covered, until GitHub assigns the job.
        covered = self.e.dispatch(apply=True)[0]
        self.assertEqual((covered["action"], covered["machine"]), ("covered", "home"))
        # Draining withdraws a runner that has no job yet, so the next plan has the job wait again.
        self.db.x("UPDATE machines SET enabled=0")
        self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "wait")
        self.db.x("UPDATE machines SET enabled=1")
        self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "covered")
        # A dispatch during the read must not lend its newer time to the plan already read.
        made, health = self.e.planned, self.e.health
        with patch.object(self.e, "health", side_effect=lambda: (setattr(self.e, "planned", ([], False, NOW + 600)), health())[1]):
            snapshot = self.e.snapshot()
        self.assertEqual((snapshot["plan"], snapshot["plan_checked_at"]), (made[0], made[2]))
        self.e.planned = made
        self.db.put("apply", "0")
        snapshot = self.e.snapshot()
        self.assertEqual((snapshot["plan"], snapshot["plan_checked_at"]), ([], None), "a live plan is no dry-run plan")
        self.assertTrue(snapshot["plan_made"])
        with patch.object(self.db, "is_live", side_effect=[True, False, False, False]):  # switched during the read
            snapshot = self.e.snapshot()
        self.assertEqual((snapshot["live"], len(snapshot["plan"])), (True, 1))

    def test_priority_wins_the_single_slot(self):
        queue_job(self.g, "alice/lo", 1, created=NOW - 600)   # older but low priority
        queue_job(self.g, "alice/hi", 2, created=NOW - 30)
        self.e.collect()
        plan = self.e.dispatch(apply=True)
        spawned = [p for p in plan if p["action"] == "spawn"]
        self.assertEqual([p["repo"] for p in spawned], ["alice/hi"])
        self.assertEqual([p["action"] for p in plan if p["repo"] == "alice/lo"], ["wait"])
        self.assertEqual(len(self.spawn_names()), 1)

    def test_any_repo_can_use_any_machine_slot(self):
        queue_job(self.g, "alice/lo", 1)
        self.e.collect(); plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["machine"], "home")

    def test_delayed_launch_failure_is_queued_and_backed_off(self):
        callbacks = []

        class AttachedBackend:
            def start(self, _name, _repo, _jit, on_failure=None, on_spawn=None, on_exit=None, on_output=None):
                callbacks.append(on_failure)

        queue_job(self.g, "alice/lo", 1)
        self.e.collect()
        with patch("cipool.engine.executor_for", return_value=AttachedBackend()):
            plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["action"], "spawn")
        self.assertEqual(len(callbacks), 1)
        runner = self.db.one("SELECT name,state FROM runners")
        self.assertEqual(runner["state"], "starting")

        callbacks[0](127)
        self.e._record_delayed_launch_failures()
        failed_runner = self.db.one("SELECT state FROM runners WHERE name=?", (runner["name"],))
        machine = self.db.one("SELECT fail_count,detail,backoff_until FROM machines WHERE name='home'")
        alert = self.db.one("SELECT detail FROM alerts WHERE kind='spawn-failed' AND key='home'")
        self.assertEqual(failed_runner["state"], "stopping")
        self.assertEqual((machine["fail_count"], machine["detail"]), (1, "runner launch failed"))
        self.assertEqual(machine["backoff_until"], NOW + 30)
        self.assertEqual(alert["detail"], "home: runner launch failed")

        add_machine(self.db, "backup", slots=2)
        self.e.collect()
        follow_up = self.e.dispatch(apply=True)
        self.assertEqual(follow_up[0]["action"], "covered")
        self.assertEqual(self.g.jit_n, 1, "do not register a duplicate until cleanup reconciles the failed launch")

        commands_before_reap = len(self.sh.cmds)
        self.e.reap(apply=True)
        first_reap_command = " ".join(self.sh.cmds[commands_before_reap])
        self.assertIn("docker ps", first_reap_command, "runtime state must be readable before GitHub deletion")
        # A runtime-absent failure is not definitive: its registration stays until the launch window has ended.
        self.assertEqual(self.g.deleted, [])
        self.e.now = lambda: NOW + 1000
        self.e.reap(apply=True)
        self.assertTrue(self.g.deleted)

    def test_machine_slots_are_shared_across_repositories(self):
        self.db.x("UPDATE machines SET slots=2")
        queue_job(self.g, "alice/hi", 1)
        queue_job(self.g, "alice/lo", 2)
        queue_job(self.g, "alice/lo", 3)
        self.e.collect()
        plan = self.e.dispatch(apply=True)
        self.assertEqual([item["action"] for item in plan], ["spawn", "spawn", "wait"])
        self.assertEqual(plan[-1]["reason"], "No free slot on a compatible machine")
        self.assertEqual(len(self.spawn_names()), 2)

    def test_capacity_reduction_during_repo_check_prevents_reservation(self):
        self.db.x("UPDATE machines SET slots=2")
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('busy','home','alice/lo','busy',?)", (NOW,))
        queue_job(self.g, "alice/hi", 1)
        self.e.collect()
        original = self.e.gh.require_private_repo

        def shrink_before_reservation(owner, repo, *identity):
            result = original(owner, repo, *identity)
            self.db.x("UPDATE machines SET slots=1 WHERE name='home'")
            return result

        self.e.gh.require_private_repo = shrink_before_reservation
        self.e.dispatch(apply=True)
        self.assertEqual(self.db.one("SELECT COUNT(*) c FROM runners WHERE machine='home'")["c"], 1)
        self.assertEqual(self.g.jit_n, 0)
        self.assertEqual(self.spawn_names(), [])

    def test_capacity_reduction_during_jit_registration_blocks_launch(self):
        self.db.x("UPDATE machines SET slots=2")
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES('busy','home','alice/lo','busy',?)", (NOW,))
        queue_job(self.g, "alice/hi", 1)
        self.e.collect()
        original = self.e.gh.jit_config

        def shrink_during_registration(owner, repo, name, labels, **kwargs):
            result = original(owner, repo, name, labels, **kwargs)
            self.db.x("UPDATE machines SET slots=1 WHERE name='home'")
            return result

        self.e.gh.jit_config = shrink_during_registration
        self.e.dispatch(apply=True)
        self.assertEqual(self.spawn_names(), [])
        states = {row["name"]: row["state"] for row in self.db.q("SELECT name,state FROM runners WHERE machine='home'")}
        self.assertEqual(states["busy"], "busy")
        self.assertEqual(list(states.values()).count("stopping"), 1)

    def test_fifo_within_same_priority(self):
        add_repo(self.db, "bob/b", prio=9)
        self.db.x("UPDATE machines SET slots=1")
        queue_job(self.g, "alice/hi", 1, created=NOW - 10)
        queue_job(self.g, "bob/b", 2, created=NOW - 500)
        self.e.collect(); plan = self.e.dispatch(apply=False)
        self.assertEqual(plan[0]["repo"], "bob/b")

    def test_no_double_spawn_for_same_job(self):
        queue_job(self.g, "alice/hi", 1)
        self.e.collect(); self.e.dispatch(apply=True); self.e.dispatch(apply=True)
        self.assertEqual(len(self.spawn_names()), 1)

    def test_jit_secret_never_on_command_line(self):
        queue_job(self.g, "alice/hi", 1)
        self.e.collect(); self.e.dispatch(apply=True)
        self.assertFalse(any("SECRETJIT" in " ".join(c) for c in self.sh.cmds))
        self.assertIn("SECRETJIT\n", self.sh.stdin)
        command = " ".join(self.spawn_names()[0])
        self.assertIn("--user 1000:1000", command)
        self.assertNotIn("--env-file", command)
        self.assertNotIn("--jitconfig", command)

    def test_fork_pr_never_dispatched(self):
        queue_job(self.g, "alice/hi", 1, fork=True)
        self.e.collect(); plan = self.e.dispatch(apply=True)
        self.assertEqual(plan, []); self.assertEqual(self.spawn_names(), [])

    def test_hosted_jobs_ignored(self):
        queue_job(self.g, "alice/hi", 1, labels=("ubuntu-latest",))
        self.e.collect(); self.assertEqual(self.e.dispatch(apply=True), [])

    def test_dry_run_spawns_nothing(self):
        queue_job(self.g, "alice/hi", 1)
        self.e.collect(); plan = self.e.dispatch(apply=False)
        self.assertEqual(plan[0]["action"], "spawn"); self.assertEqual(self.spawn_names(), [])
        self.assertEqual(self.g.jit_n, 0)

    def test_offline_machine_skipped_and_job_waits(self):
        self.db.x("UPDATE machines SET online=0")
        queue_job(self.g, "alice/hi", 1)
        self.e.collect(); plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["action"], "wait")

    def test_always_on_preferred_over_laptop(self):
        add_machine(self.db, "laptop", slots=4, cls="opportunistic")
        queue_job(self.g, "alice/hi", 1)
        self.e.collect(); plan = self.e.dispatch(apply=False)
        self.assertEqual(plan[0]["machine"], "home")

    def test_laptop_used_when_always_on_full(self):
        add_machine(self.db, "laptop", slots=1, cls="opportunistic")
        queue_job(self.g, "alice/hi", 1); queue_job(self.g, "alice/lo", 2)
        self.e.collect(); plan = self.e.dispatch(apply=False)
        self.assertEqual(sorted(p["machine"] for p in plan), ["home", "laptop"])

    def test_spawn_failure_backs_off_and_cleans_runner(self):
        self.sh.fail_start = True
        queue_job(self.g, "alice/hi", 1)
        self.e.collect(); plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["action"], "failed")
        self.e._record_delayed_launch_failures()  # the next tick records the queued failure
        self.assertGreater(self.db.one("SELECT backoff_until b FROM machines")["b"], NOW)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        self.e.reap(apply=True)
        self.assertEqual(self.g.deleted, [], "the registration waits for the launch window")
        self.e.now = lambda: NOW + 1000  # the window has ended
        self.e.reap(apply=True)
        self.assertTrue(self.g.deleted, "orphan GitHub runner registration must be removed")
        self.assertTrue(self.db.one("SELECT * FROM alerts WHERE kind='spawn-failed'"))

    def test_rate_limited_spawn_waits_without_alerting_or_holding_the_slot(self):
        queue_job(self.g, "alice/hi", 1)
        self.e.collect()
        self.e.gh.backoff_until[self.e.gh.bucket("alice")] = float("inf")  # the token is waiting out a limit
        sent = len(self.g.calls)
        plan = self.e.dispatch(apply=True)
        self.assertEqual((plan[0]["action"], plan[0]["reason"]),
                         ("wait", "waiting for the GitHub rate limit to allow it"))
        self.assertEqual(self.g.calls[sent:], [], "nothing is sent while the credential is limited")
        self.assertIsNone(self.db.one("SELECT 1 FROM alerts WHERE kind='spawn-failed'"))
        self.assertIsNone(self.db.one("SELECT 1 FROM runners WHERE state!='stopping'"))
        self.assertLessEqual(self.db.one("SELECT MAX(backoff_until) b FROM machines")["b"] or 0, NOW,
                             "a rate-limit wait is not a machine failure")

    def test_github_error_alert_clears_when_the_repository_launches_again(self):
        queue_job(self.g, "alice/hi", 1)
        self.e.collect()
        fake, failing = self.g, [True]

        def transport(method, url, headers, body):
            if failing and "generate-jitconfig" in url:
                return 500, {}, b"{}"
            return fake(method, url, headers, body)
        self.e.gh.transport = transport
        self.assertEqual(self.e.dispatch(apply=True)[0]["reason"], "repo or registration check failed (HTTP 500)")
        opened = "SELECT key FROM alerts WHERE kind='spawn-failed' AND resolved_at IS NULL"
        self.assertEqual(self.db.q(opened), [{"key": "alice/hi"}])
        failing.clear()
        self.db.x("DELETE FROM runners")  # the failed attempt's slot has been released
        self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "spawn")
        self.assertEqual(self.db.q(opened), [])

    def test_live_rate_limit_from_registration_waits_and_releases_the_slot(self):
        queue_job(self.g, "alice/hi", 1)
        self.e.collect()
        fake = self.g

        def transport(method, url, headers, body):
            if "generate-jitconfig" in url:
                return 429, {"Retry-After": "60"}, b"{}"
            return fake(method, url, headers, body)
        self.e.gh.transport = transport
        plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["action"], "wait")
        self.assertIsNone(self.db.one("SELECT 1 FROM alerts WHERE kind='spawn-failed'"))
        self.assertEqual([r["state"] for r in self.db.q("SELECT state FROM runners")], ["stopping"])
        self.assertLessEqual(self.db.one("SELECT MAX(backoff_until) b FROM machines")["b"] or 0, NOW)

    def test_slot_held_after_a_rate_limit_is_reused_once_the_limit_expires(self):
        queue_job(self.g, "alice/hi", 1)
        self.e.collect()
        fake, limited = self.g, [True]

        def transport(method, url, headers, body):
            if "generate-jitconfig" in url and limited[0]:
                limited[0] = False
                return 429, {"Retry-After": "60"}, b"{}"
            return fake(method, url, headers, body)
        self.e.gh.transport = transport
        with patch("cipool.github.time.time", return_value=NOW):
            self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "wait")
        self.assertEqual([r["state"] for r in self.db.q("SELECT state FROM runners")], ["stopping"])
        self.e.now = self.e.router.now = lambda: NOW + 61
        self.db.x("UPDATE machines SET probe_checked_at=?", (NOW + 61,))
        with patch("cipool.github.time.time", return_value=NOW + 61):
            # tick() order without the inventory sync, which would drop this fixture machine (no fake tailnet node)
            self.e.collect(); self.e.reconcile_machines()
            self.e.reap(True, self.db.is_live); self.e.dispatch(True, self.db.is_live)
        launches = [c for c in self.sh.cmds if "docker run" in " ".join(c)]
        self.assertEqual(len(launches), 1, "the job takes the only slot once the limit expires")
        self.assertEqual(sorted(r["state"] for r in self.db.q("SELECT state FROM runners")), ["gone", "starting"])

    def test_deleted_run_does_not_block_collection_of_new_jobs(self):
        queue_job(self.g, "alice/hi", 1)
        self.e.collect()
        # The run disappears (deleted, or the repository was replaced under this name) while still queued.
        self.g.runs_["alice/hi"] = []
        queue_job(self.g, "alice/hi", 2, run_id=22)
        fake = self.g

        def transport(method, url, headers, body):
            if "/actions/runs/1/jobs" in url:
                return 404, {}, b'{"message": "Not Found"}'
            return fake(method, url, headers, body)
        self.e.gh.transport = transport
        for _ in range(2):
            self.e.collect()
            self.assertEqual([j["id"] for j in self.e.demand()], [2])
        self.assertIsNone(self.db.one("SELECT 1 FROM jobs WHERE id=1"))
        self.assertIsNone(self.db.one("SELECT 1 FROM alerts WHERE kind='poll-failed'"))

    def test_collection_records_the_branch_and_same_repository_pr(self):
        queue_job(self.g, "alice/hi", 1)
        run = self.g.runs_["alice/hi"][0]
        run["head_branch"] = "feature/x"
        run["pull_requests"] = [
            {"number": 9, "base": {"repo": {"url": "https://api.github.com/repos/other/repo"}}},
            {"number": 12, "base": {"repo": {"url": "https://api.github.com/repos/Alice/Hi"}}},
            {"number": "7", "base": {"repo": {"url": "https://api.github.com/repos/alice/hi"}}},
        ]
        self.e.collect()
        job, = self.e.snapshot()["queue"]
        self.assertEqual((job["head_branch"], job["pr_number"]), ("feature/x", 12))
        # The run finishes: the refetch carries no run details, so the recorded source stays.
        self.g.runs_["alice/hi"] = []
        self.g.jobs_[1][0]["status"] = "completed"
        self.e.collect()
        row = self.db.one("SELECT head_branch, pr_number FROM jobs WHERE id=1")
        self.assertEqual((row["head_branch"], row["pr_number"]), ("feature/x", 12))

    def test_collection_leaves_the_pr_empty_without_a_same_repository_link(self):
        queue_job(self.g, "alice/hi", 1)
        self.g.runs_["alice/hi"][0]["pull_requests"] = [{"number": 3, "base": {"repo": {}}}]
        self.e.collect()
        job, = self.e.snapshot()["queue"]
        self.assertIsNone(job["pr_number"])
        self.assertIsNone(job["head_branch"])

    def test_other_errors_refetching_a_finished_run_still_fail_the_poll(self):
        queue_job(self.g, "alice/hi", 1)
        self.e.collect()
        self.g.runs_["alice/hi"] = []
        fake = self.g

        def transport(method, url, headers, body):
            if "/actions/runs/1/jobs" in url:
                return 502, {}, b"{}"
            return fake(method, url, headers, body)
        self.e.gh.transport = transport
        self.e.collect()
        self.assertTrue(self.db.one("SELECT 1 FROM jobs WHERE id=1"), "a transient error keeps the job")
        self.assertTrue(self.db.one("SELECT 1 FROM alerts WHERE kind='poll-failed'"))

    def test_spawn_refuses_a_repository_replaced_before_discovery(self):
        self.db.x("UPDATE repos SET github_id=1 WHERE full_name='alice/hi'")
        queue_job(self.g, "alice/hi", 1)
        self.e.collect()
        self.g.repos["alice/hi"] = {"id": 2}
        plan = self.e.dispatch(apply=True)
        self.assertEqual(plan[0]["action"], "failed")
        self.assertEqual(self.g.jit_n, 0, "no runner is registered on the replacement")
        self.assertFalse([c for c in self.sh.cmds if "docker run" in " ".join(c)])
        self.g.repos["alice/hi"] = {"id": 1}
        self.assertEqual(self.e.dispatch(apply=True)[0]["action"], "spawn")
        self.assertEqual(self.g.jit_n, 1)

    def test_repo_cap_respected(self):
        self.db.x("UPDATE machines SET slots=4"); self.db.x("UPDATE repos SET max_slots=1 WHERE full_name='alice/hi'")
        queue_job(self.g, "alice/hi", 1); queue_job(self.g, "alice/hi", 2, run_id=22)
        self.e.collect(); plan = self.e.dispatch(apply=False)
        self.assertEqual([p["action"] for p in plan], ["spawn", "wait"])

    def test_stuck_alert_and_resolve(self):
        self.db.x("UPDATE machines SET online=0")
        queue_job(self.g, "alice/hi", 1, created=NOW - 3600)
        self.e.collect(); self.e.check_stuck()
        kinds = {a["kind"] for a in self.db.q("SELECT kind FROM alerts WHERE resolved_at IS NULL")}
        self.assertEqual(kinds, {"stuck-job", "all-machines-down"})
        self.db.x("UPDATE jobs SET status='completed'"); self.e.check_stuck()
        self.assertFalse(self.db.q("SELECT * FROM alerts WHERE resolved_at IS NULL"))

    def test_reaper_removes_idle_runner_without_demand(self):
        self.db.x("INSERT INTO runners(name,machine,repo,runner_id,state,spawned_at,seen_at) VALUES('r1','home','alice/hi',7,'idle',?,?)",
                  (NOW - 4000, NOW - 3900))
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")
        self.assertTrue(self.g.deleted)

    def test_finished_runner_marked_gone(self):
        queue_job(self.g, "alice/hi", 1)
        self.e.collect(); self.e.dispatch(apply=True)
        name = self.db.one("SELECT name FROM runners")["name"]
        self.g.runners_["alice/hi"] = [{"id": 101, "name": name, "busy": True, "status": "online"}]
        self.e.collect()
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "busy")
        self.g.runners_["alice/hi"] = []
        self.e.collect()
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "busy")
        self.sh.containers.remove(name)
        self.db.x("UPDATE runners SET spawned_at=?", (NOW - 21,))
        self.e.reconcile_machines()
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        self.e.reap(apply=True)
        # The launch window keeps the slot until a later read confirms the runtime stays empty.
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        self.e.now = lambda: NOW + 300
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")


class Safety(unittest.TestCase):
    def test_disable_and_restore_persists_intent_only_for_managed_write(self):
        e, db, *_ = make_engine(); add_repo(db, "alice/a")
        db.x("UPDATE repos SET github_id=7,ci_runner='pool' WHERE full_name='alice/a'")
        message = apply_change(db, "repo", {"full_name": "alice/a", "enabled": False,
                                              "restore_hosted": True})
        self.assertIn("no recorded CI_RUNNER write", message)
        self.assertIn('"ubuntu-latest"', message)
        self.assertEqual(db.one("SELECT enabled,workflow_verified FROM repos"),
                         {"enabled": 0, "workflow_verified": 0})
        self.assertEqual(db.q("SELECT * FROM managed_variables"), [])
        db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at) VALUES('alice/a','alice',7,'pool',1)")
        self.assertIsNone(apply_change(db, "repo", {"full_name": "alice/a", "restore_hosted": True}))
        recovery = db.one("SELECT recovery_pending,recovery_status FROM managed_variables")
        self.assertEqual(recovery, {"recovery_pending": 1, "recovery_status": "pending"})

    def test_stale_dashboard_action_cannot_change_a_replacement_repository(self):
        e, db, *_ = make_engine(); add_repo(db, "alice/a")
        db.x("UPDATE repos SET github_id=7,enabled=1,workflow_verified=1 WHERE full_name='alice/a'")
        # The operator reviewed ID 9 under this name, but inventory now holds ID 7 (or the reverse).
        message = apply_change(db, "repo", {"full_name": "alice/a", "enabled": False, "restore_hosted": True,
                                            "github_id": 9})
        self.assertIn("changed in inventory", message)
        self.assertIn("changed in inventory", apply_change(db, "repo", {"full_name": "alice/a", "workflow_verified": False,
                                                                         "github_id": 9}))
        self.assertEqual(db.one("SELECT enabled,workflow_verified FROM repos"), {"enabled": 1, "workflow_verified": 1})
        self.assertEqual(db.q("SELECT * FROM managed_variables"), [])
        # The same reviewed identity still changes the repository.
        self.assertIsNone(apply_change(db, "repo", {"full_name": "alice/a", "workflow_verified": False, "github_id": 7}))
        self.assertEqual(db.one("SELECT workflow_verified FROM repos")["workflow_verified"], 0)

    def test_cannot_enable_public_repo(self):
        e, db, *_ = make_engine(); add_repo(db, "alice/pub", enabled=0, private=0)
        self.assertIn("public", apply_change(db, "repo", {"full_name": "alice/pub", "enabled": True}))

    def test_readmission_waits_while_a_routing_cycle_holds_the_lock(self):
        e, db, *_ = make_engine(); add_repo(db, "alice/p", enabled=0, private=1)
        with db.operation("router"):
            message = apply_change(db, "repo", {"full_name": "alice/p", "enabled": True})
        self.assertIn("routing cycle is running", message)
        self.assertEqual(db.one("SELECT enabled FROM repos")["enabled"], 0)
        self.assertIsNone(apply_change(db, "repo", {"full_name": "alice/p", "enabled": True}))
        self.assertEqual(db.one("SELECT enabled FROM repos")["enabled"], 1)

    def test_discovery_disables_repo_that_turned_public(self):
        e, db, *_ = make_engine(); add_repo(db, "alice/x", enabled=1, private=0)
        e.discover()
        self.assertEqual(db.one("SELECT enabled FROM repos")["enabled"], 0)

    def test_discovery_reuses_existing_account_with_different_casing(self):
        e, db, *_ = make_engine()
        db.x("INSERT INTO owners(login, allowance_minutes) VALUES('BuildOwner', 3456)")
        e.gh.tokens.accounts = lambda: ["buildowner"]
        e.discover()
        self.assertEqual(db.q("SELECT login, allowance_minutes FROM owners WHERE lower(login)='buildowner'"),
                         [{"login": "BuildOwner", "allowance_minutes": 3456}])

    def test_refuses_all_interface_bind(self):
        with self.assertRaises(SystemExit): resolve_bind("0.0.0.0")

    def test_values_validated(self):
        e, db, *_ = make_engine(); add_repo(db, "alice/a")
        self.assertIsNotNone(apply_change(db, "repo", {"full_name": "alice/a", "priority": 99}))
        add_machine(db, "m")
        self.assertIsNotNone(apply_change(db, "machine", {"name": "m", "slots": 500}))
        self.assertIsNotNone(apply_change(db, "machine", {"name": "m", "class": "bogus"}))


class ClientBehaviour(unittest.TestCase):
    def test_etag_reuse_and_rate_limit(self):
        calls = []
        def t(method, url, headers, body):
            calls.append(headers.get("If-None-Match"))
            if headers.get("If-None-Match") == '"v1"':
                return 304, {"X-RateLimit-Remaining": "4000"}, b""
            return 200, {"ETag": '"v1"', "X-RateLimit-Remaining": "4999"}, b'{"workflow_runs": []}'
        gh = GH(FakeTokens(), transport=t)
        gh.runs("alice", "alice/a", "queued"); gh.runs("alice", "alice/a", "queued")
        self.assertEqual(calls, [None, '"v1"']); self.assertEqual(gh.rate["alice"]["remaining"], 4000)

    def test_rate_limit_backoff(self):
        gh = GH(FakeTokens(), transport=lambda *a: (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "0"}, b'{"message":"limit"}'))
        with self.assertRaises(GHError): gh.runs("alice", "alice/a", "queued")
        with self.assertRaises(GHError) as c: gh.runs("alice", "alice/a", "queued")
        self.assertEqual(c.exception.status, 429)

    def test_token_value_not_in_errors(self):
        gh = GH(FakeTokens(), transport=lambda *a: (401, {}, b'{"message":"Bad credentials"}'))
        try: gh.request("alice", "GET", "/user")
        except GHError as e: self.assertNotIn("tok-alice", str(e))


if __name__ == "__main__":
    unittest.main()
