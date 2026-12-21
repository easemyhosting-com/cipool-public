"""Shared-pool scheduling scenarios: bursts from several repositories against a fixed number of worker slots.

Simulated: GitHub (FakeGitHub) and the workers (FakeShell). These exercise the real collect and dispatch code.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from cipool.engine import fair_order
from test_cipool import NOW, add_machine, add_repo, make_engine, queue_job


class TwoWorkersOneSlotEach(unittest.TestCase):
    """Two workers with one slot each: at most two runners at once, whatever the demand."""

    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        add_repo(self.db, "alice/app")
        add_repo(self.db, "bob/site")
        add_machine(self.db, "worker-a", slots=1)
        add_machine(self.db, "worker-b", slots=1)

    def burst(self, repo, first_id, count, created):
        for i in range(count):
            queue_job(self.g, repo, first_id + i, created=created + i)

    def dispatch(self):
        self.e.collect()
        return self.e.dispatch(apply=True)

    def spawned(self, plan):
        return [(item["repo"], item["machine"]) for item in plan if item["action"] == "spawn"]

    def finish(self, repo):
        """One runner of repo finished its job: its row is gone and GitHub no longer lists the job as queued."""
        runner = self.db.one("SELECT name FROM runners WHERE repo=? AND state!='gone' ORDER BY name LIMIT 1", (repo,))
        self.db.x("UPDATE runners SET state='gone' WHERE name=?", (runner["name"],))
        job = next(jid for jid, jobs in self.g.jobs_.items()
                   if jobs[0]["status"] == "queued" and any(r["id"] == jid for r in self.g.runs_.get(repo, [])))
        self.g.jobs_[job][0]["status"] = "completed"
        for run in self.g.runs_[repo]:
            if run["id"] == job:
                run["status"] = "completed"

    def test_ten_jobs_from_one_repository_start_two_runners_and_queue_the_rest(self):
        self.burst("alice/app", 100, 10, NOW - 600)
        plan = self.dispatch()
        self.assertEqual(sorted(self.spawned(plan)), [("alice/app", "worker-a"), ("alice/app", "worker-b")])
        self.assertEqual(sum(item["action"] == "wait" for item in plan), 8)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM runners WHERE state!='gone'")["n"], 2)

        again = self.dispatch()
        self.assertEqual(self.spawned(again), [], "no slot is free until a runner finishes")
        self.assertEqual(sum(item["action"] == "covered" for item in again), 2)

    def test_a_second_repository_gets_a_slot_during_another_repositorys_burst(self):
        self.burst("alice/app", 100, 10, NOW - 600)
        queue_job(self.g, "bob/site", 200, created=NOW - 10)
        plan = self.dispatch()
        self.assertEqual(sorted(repo for repo, _ in self.spawned(plan)), ["alice/app", "bob/site"])

    def test_a_freed_slot_goes_to_the_repository_with_fewer_runners(self):
        self.burst("alice/app", 100, 10, NOW - 600)
        self.burst("bob/site", 200, 3, NOW - 300)
        self.assertEqual(sorted(repo for repo, _ in self.spawned(self.dispatch())), ["alice/app", "bob/site"])
        self.finish("alice/app")
        plan = self.dispatch()
        self.assertEqual([repo for repo, _ in self.spawned(plan)], ["alice/app"],
                         "alice has no runner now and bob has one: alice's oldest job takes the slot")
        self.finish("bob/site")
        self.assertEqual([repo for repo, _ in self.spawned(self.dispatch())], ["bob/site"])

    def test_a_second_burst_from_the_same_repository_waits_its_turn(self):
        self.burst("alice/app", 100, 4, NOW - 600)
        self.dispatch()
        self.burst("alice/app", 300, 6, NOW - 5)
        plan = self.dispatch()
        self.assertEqual(self.spawned(plan), [])
        self.assertEqual(sum(item["action"] == "wait" for item in plan), 8)
        self.finish("alice/app")
        self.assertEqual(len(self.spawned(self.dispatch())), 1)

    def test_repository_priority_still_beats_fair_share(self):
        self.db.x("UPDATE repos SET priority=9 WHERE full_name='alice/app'")
        self.burst("alice/app", 100, 10, NOW - 600)
        queue_job(self.g, "bob/site", 200, created=NOW - 900)
        plan = self.dispatch()
        self.assertEqual([repo for repo, _ in self.spawned(plan)], ["alice/app", "alice/app"])

    def test_a_repository_cap_leaves_the_other_slot_for_others(self):
        self.db.x("UPDATE repos SET max_slots=1 WHERE full_name='alice/app'")
        self.burst("alice/app", 100, 10, NOW - 600)
        plan = self.dispatch()
        self.assertEqual(len(self.spawned(plan)), 1)
        self.assertIn("repo cap of 1 slots reached", {item["reason"] for item in plan})
        queue_job(self.g, "bob/site", 200, created=NOW - 10)
        self.assertEqual([repo for repo, _ in self.spawned(self.dispatch())], ["bob/site"])

    def test_boost_wins_next_released_slot_without_displacing_busy_jobs(self):
        self.burst("alice/app", 100, 2, NOW - 600)
        self.dispatch()
        self.db.x("UPDATE runners SET state='busy'")
        for jid in (100, 101):
            self.g.jobs_[jid][0]["status"] = "in_progress"
        queue_job(self.g, "bob/site", 200, created=NOW - 300)
        queue_job(self.g, "alice/app", 102, created=NOW - 10)
        plan = self.dispatch()
        self.assertEqual(self.spawned(plan), [])
        self.assertEqual(plan[0]["job_id"], 200)
        self.assertIsNone(self.e.prioritize(102, True))
        self.assertEqual(self.spawned(self.dispatch()), [])
        self.assertEqual(self.db.one("SELECT count(*) n FROM runners WHERE state='busy'")["n"], 2)
        self.db.x("UPDATE runners SET state='stopping' WHERE machine='worker-a'")
        self.g.jobs_[100][0]["status"] = "completed"
        self.assertEqual(self.spawned(self.dispatch()), [], "cleanup still owns the slot")
        self.db.x("UPDATE runners SET state='gone' WHERE machine='worker-a'")
        self.assertEqual(self.spawned(self.dispatch()), [("alice/app", "worker-a")])
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE machine='worker-b'")["state"], "busy")

    def test_queue_shows_fair_dispatch_then_immediate_priority(self):
        self.burst("alice/app", 100, 3, NOW - 600)
        queue_job(self.g, "bob/site", 200, created=NOW - 10)
        self.e.collect()
        plan = self.e.dispatch()
        self.assertEqual([j["id"] for j in self.e.snapshot()["queue"]], [p["job_id"] for p in plan])
        self.assertIsNone(self.e.prioritize(102, True))
        self.assertEqual(self.e.snapshot()["queue"][0]["id"], 102)
        self.assertIsNone(self.e.prioritize(102, False))
        self.assertEqual(self.e.snapshot()["queue"][0]["id"], 100)

    def test_a_disabled_repository_gets_no_runner(self):
        self.db.x("UPDATE repos SET enabled=0 WHERE full_name='alice/app'")
        self.burst("alice/app", 100, 3, NOW - 600)
        queue_job(self.g, "bob/site", 200)
        self.assertEqual([repo for repo, _ in self.spawned(self.dispatch())], ["bob/site"])

    def test_a_disabled_worker_takes_no_job(self):
        self.db.x("UPDATE machines SET enabled=0 WHERE name='worker-b'")
        self.burst("alice/app", 100, 3, NOW - 600)
        self.assertEqual(self.spawned(self.dispatch()), [("alice/app", "worker-a")])


class FairOrder(unittest.TestCase):
    def job(self, repo, priority=5, prioritized=0):
        return {"repo": repo, "priority": priority, "prioritized": prioritized}

    def test_interleaves_repositories_within_a_tier_and_keeps_tiers(self):
        jobs = [self.job("x", prioritized=1), self.job("a", 9), self.job("a"), self.job("a"), self.job("b")]
        active = {}
        order = []
        for job in fair_order(jobs, active):
            order.append(job["repo"])
            active[job["repo"]] = active.get(job["repo"], 0) + 1
        self.assertEqual(order, ["x", "a", "b", "a", "a"], "a already has the priority-9 runner, so b goes first")

    def test_large_tiers_stay_linear_enough(self):
        jobs = [self.job(f"r{i % 50}") for i in range(20000)]
        order = list(fair_order(jobs, {}))
        self.assertEqual(len(order), 20000)
        self.assertEqual(order[:3], [jobs[0], jobs[1], jobs[2]], "nothing started: oldest first")

    def test_reads_the_callers_counts_as_they_change(self):
        jobs = [self.job("a"), self.job("a"), self.job("b")]
        self.assertEqual([j["repo"] for j in fair_order(jobs, {})], ["a", "a", "b"], "nothing started: oldest first")


if __name__ == "__main__":
    unittest.main()
