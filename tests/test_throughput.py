"""SIMULATED: how quickly a finished job's slot is reused, and that one slow repository or worker does not stall a tick."""

import threading
import time
import unittest

from test_cipool import NOW, add_machine, add_repo, make_engine, queue_job

from cipool.engine import Service, run_parallel
from cipool.github import GHError
from cipool.machines import _mark_pending


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class SlotReuse(unittest.TestCase):
    """A 45-second job on a one-slot worker, with a second job already waiting."""

    def setUp(self):
        self.e, self.db, self.gh, self.sh = make_engine()
        self.addCleanup(self.db.close)
        add_repo(self.db, "alice/app")
        add_machine(self.db, "box", slots=1)
        self.e._sync_inventory = lambda: None  # keep the fixture worker online without Tailscale
        self.at(0)
        queue_job(self.gh, "alice/app", 1)
        self.e.tick()
        self.runner = self.db.one("SELECT * FROM runners")
        self.name = self.runner["name"]

    def at(self, seconds):
        self.e.now = lambda: NOW + seconds
        self.db.x("UPDATE machines SET probe_checked_at=?", (NOW + seconds,))

    def run_job(self, finished):
        run, job = self.gh.runs_["alice/app"][0], self.gh.jobs_[1][0]
        run["status"] = job["status"] = "in_progress"
        job.update(runner_name=self.name, started_at=iso(NOW + 10))
        self.gh.runners_["alice/app"] = [{"name": self.name, "id": self.runner["runner_id"], "status": "online",
                                          "busy": True}]
        self.at(15)
        self.e.tick()
        self.assertEqual(self.state(), "busy")
        if finished:
            run["status"] = job["status"] = "completed"
            job.update(conclusion="success", completed_at=iso(NOW + 55))
        self.gh.runners_["alice/app"] = []
        self.sh.containers.clear()
        queue_job(self.gh, "alice/app", 2, created=NOW + 20)
        self.at(60)

    def state(self):
        return self.db.one("SELECT state FROM runners WHERE name=?", (self.name,))["state"]

    def test_a_finished_jobs_slot_takes_the_next_job_in_the_same_tick(self):
        self.run_job(finished=True)
        self.e.tick()
        self.assertEqual(self.state(), "gone")
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM runners WHERE state='starting'")["n"], 1)

    def test_a_job_that_ended_between_polls_frees_its_slot(self):
        """No tick sees the runner online, and the runner is younger than every grace period."""
        run, job = self.gh.runs_["alice/app"][0], self.gh.jobs_[1][0]
        run["status"] = job["status"] = "completed"
        job.update(runner_name=self.name, started_at=iso(NOW + 2), completed_at=iso(NOW + 8))
        self.sh.containers.clear()
        queue_job(self.gh, "alice/app", 2, created=NOW + 5)
        self.at(15)
        _mark_pending(self.name, 1)
        try:
            self.e.tick()
            self.assertEqual(self.state(), "starting")
            self.assertEqual([p["action"] for p in self.e.last_plan], ["wait"])  # it cannot take the next job either
        finally:
            _mark_pending(self.name, -1)
        self.e.tick()
        self.assertEqual(self.state(), "gone")
        self.assertEqual([p["action"] for p in self.e.last_plan], ["spawn"])

    def test_the_slot_stays_reserved_until_github_records_the_end(self):
        self.run_job(finished=False)
        self.e.tick()
        self.assertEqual(self.state(), "stopping")

    def test_the_slot_stays_reserved_while_the_client_runs_or_the_container_is_listed(self):
        self.run_job(finished=True)
        _mark_pending(self.name, 1)
        try:
            self.e.tick()
            self.assertEqual(self.state(), "stopping")
        finally:
            _mark_pending(self.name, -1)
        real = self.e._worker_executor

        def listed(*args, **kwargs):
            executor = real(*args, **kwargs)
            executor.list = lambda: {self.name}
            executor.stop = lambda name: None
            return executor
        self.e._worker_executor = listed
        self.e.tick()
        self.assertEqual(self.state(), "stopping")

    def test_another_repositorys_job_is_not_evidence(self):
        self.run_job(finished=False)
        self.db.x("""INSERT INTO jobs(id,run_id,repo,status,runner_name,started_at)
                     VALUES(99,99,'bob/site','completed',?,?)""", (self.name, NOW))
        self.e.tick()
        self.assertEqual(self.state(), "stopping")


class Concurrency(unittest.TestCase):
    def test_results_keep_order_and_every_item_runs_when_one_fails(self):
        results = run_parallel(lambda n: n * 2, range(20), limit=4)
        self.assertEqual(results, [n * 2 for n in range(20)])
        done = []

        def fail_first(n):
            if n == 0:
                raise RuntimeError("first")
            done.append(n)
        with self.assertRaisesRegex(RuntimeError, "first"):
            run_parallel(fail_first, range(6), limit=2)
        self.assertCountEqual(done, range(1, 6))

    def test_calls_overlap_up_to_the_limit(self):
        lock, active, peak = threading.Lock(), [0], [0]
        together = threading.Barrier(3, timeout=10)

        def call(_):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            together.wait()
            with lock:
                active[0] -= 1
        run_parallel(call, range(6), limit=3)
        self.assertEqual(peak[0], 3)

    def test_repositories_are_polled_together_and_one_failure_stays_its_own(self):
        e, db, gh, _ = make_engine()
        self.addCleanup(db.close)
        for repo in ("alice/a", "alice/b", "bob/c"):
            add_repo(db, repo)
            queue_job(gh, repo, {"alice/a": 1, "alice/b": 2, "bob/c": 3}[repo])
        together, real = threading.Barrier(3, timeout=10), e.gh.runs

        def runs(owner, repo, status):
            if status == "queued":
                together.wait()  # breaks, failing the test, unless all three are polled at once
            if repo == "alice/b":
                raise GHError(500)
            return real(owner, repo, status)
        e.gh.runs = runs
        e.collect()
        self.assertEqual({r["repo"] for r in db.q("SELECT repo FROM jobs")}, {"alice/a", "bob/c"})
        self.assertEqual([a["key"] for a in db.q("SELECT key FROM alerts WHERE resolved_at IS NULL")], ["alice/b"])

    def test_workers_are_probed_together_and_one_failure_stays_its_own(self):
        e, db, _, _ = make_engine()
        self.addCleanup(db.close)
        for name in ("a", "b", "c"):
            add_machine(db, name)
        db.x("UPDATE machines SET probe_checked_at=0")
        together, real = threading.Barrier(3, timeout=10), e._worker_executor

        def executor(machine, *args, **kwargs):
            ex = real(machine, *args, **kwargs)
            ping = ex.ping

            def probe():
                together.wait()
                return (False, "Container engine unavailable") if machine["name"] == "b" else ping()
            ex.ping = probe
            return ex
        e._worker_executor = executor
        e.reconcile_machines()
        rows = {r["name"]: r for r in db.q("SELECT * FROM machines")}
        self.assertEqual([rows[n]["fail_count"] for n in "abc"], [0, 1, 0])
        self.assertEqual([rows[n]["probe_checked_at"] for n in "abc"], [NOW, 0, NOW])


    def test_results_are_handled_as_they_arrive(self):
        first_recorded, order = threading.Event(), []

        def call(name):
            if name == "slow":
                self.assertTrue(first_recorded.wait(10), "the quick result waited for the slow call")
            return name

        def record(item, result):
            order.append(result)
            first_recorded.set()
        run_parallel(call, ["slow", "quick"], record)
        self.assertEqual(order, ["quick", "slow"])

    def test_a_probe_past_the_freshness_limit_does_not_stop_dispatch_to_other_workers(self):
        e, db, gh, _ = make_engine()
        self.addCleanup(db.close)
        add_repo(db, "alice/app")
        add_machine(db, "quick", slots=1)
        add_machine(db, "slow", slots=1)
        queue_job(gh, "alice/app", 1)
        clock, quick_done, real = [NOW], threading.Event(), e._worker_executor
        e.now = lambda: clock[0]
        probes = []

        def executor(machine, *args, **kwargs):
            ex = real(machine, *args, **kwargs)
            ping, capacity = ex.ping, ex.capacity

            def probe():
                probes.append(machine["name"])
                if machine["name"] == "slow":
                    self.assertTrue(quick_done.wait(10))
                    clock[0] = NOW + 90
                    raise TimeoutError
                return ping()

            def sample():
                quick_done.set()
                return capacity()
            ex.ping, ex.capacity = probe, sample
            return ex
        e._worker_executor = executor
        e.collect()
        e.reconcile_machines()
        self.assertCountEqual(probes, ["quick", "slow", "quick"])
        self.assertEqual([m["name"] for m in e._free_machines()], ["quick"])


    def test_a_slow_repository_does_not_age_out_the_others_jobs(self):
        e, db, gh, _ = make_engine()
        self.addCleanup(db.close)
        for number, repo in enumerate(("alice/slow", "alice/quick"), 1):
            add_repo(db, repo)
            queue_job(gh, repo, number)
        clock, real = [NOW], e.gh.runs
        e.now = lambda: clock[0]
        slow_calls = []

        def runs(owner, repo, status):
            if repo == "alice/slow" and status == "queued":
                slow_calls.append(repo)
                limit = time.monotonic() + 10
                while not db.one("SELECT 1 FROM repos WHERE full_name='alice/quick' AND jobs_checked_at IS NOT NULL"):
                    self.assertLess(time.monotonic(), limit, "the quick repository was not polled")
                    time.sleep(0.01)
                clock[0] = NOW + 90
            return real(owner, repo, status)
        e.gh.runs = runs
        e.collect()
        self.assertEqual({j["repo"] for j in e.demand()}, {"alice/slow", "alice/quick"})
        self.assertEqual(len(slow_calls), 1)

    def second_round(self, first):
        """What _keep_fresh reads again after readings of {name: (took, age)}, with the 45-second limit."""
        e, db, _, _ = make_engine()
        self.addCleanup(db.close)
        calls = []

        def run(only, start_by):
            calls.append((only, start_by))
            return {name: (took, NOW - age) for name, (took, age) in first.items()}
        e.now = lambda: NOW
        e._keep_fresh(run)
        self.assertEqual(calls[0], (None, None))
        return calls[1:]

    def test_the_second_round_repeats_only_quick_calls(self):
        # Repeating the 60-second poll would age out the reading that has just arrived.
        self.assertEqual(self.second_round({"a": (1, 119), "b": (60, 60), "c": (120, 0)}), [({"a"}, NOW + 7.5)])
        self.assertEqual(self.second_round({"a": (1, 10), "b": (11, 0)}), [])

    def test_the_second_round_fits_the_time_left_for_a_slow_reading(self):
        # "b" is usable for 5 more seconds, so only calls of up to 2.5 seconds may repeat.
        self.assertEqual(self.second_round({"a": (1, 60), "a2": (4, 60), "b": (30, 40), "c": (70, 0)}),
                         [({"a"}, NOW + 2.5)])

        # Leaving "a" out makes its last second the limit, whatever order the readings are in.
        self.assertEqual(self.second_round({"d": (2, 68), "a": (4, 44), "b": (30, 40), "c": (70, 0)}), [])

    def test_a_slow_capacity_read_counts_as_a_slow_probe(self):
        e, db, _, _ = make_engine()
        self.addCleanup(db.close)
        add_machine(db, "box", slots=1)
        clock, real, seen = [NOW], e._worker_executor, []
        e.now = lambda: clock[0]

        def executor(*args, **kwargs):
            ex = real(*args, **kwargs)
            capacity = ex.capacity

            def sample():
                clock[0] += 20
                return capacity()
            ex.capacity = sample
            return ex
        e._worker_executor = executor
        e._keep_fresh = lambda run: seen.append(run(None, None))
        e.reconcile_machines()
        self.assertEqual(seen, [{"box": (20, NOW)}])

    def test_nothing_starts_after_the_second_rounds_deadline(self):
        e, db, gh, _ = make_engine()
        self.addCleanup(db.close)
        add_repo(db, "alice/app")
        add_machine(db, "box", slots=1)
        db.x("UPDATE repos SET jobs_checked_at=?", (NOW,))
        gh.runs = lambda *a: self.fail("polled after the deadline")
        e._probe_worker = lambda m: self.fail("probed after the deadline")
        e._keep_fresh = lambda run: self.assertEqual(run({"alice/app", "box"}, e.now() - 1), {})
        e.collect()
        e.reconcile_machines()
        self.assertEqual(db.one("SELECT jobs_checked_at FROM repos")["jobs_checked_at"], NOW)  # kept, not cleared

    def test_helper_cpu_is_counted_when_a_call_fails(self):
        e, db, _, _ = make_engine()
        self.addCleanup(db.close)

        def work(n):
            until = time.thread_time() + 0.01
            while time.thread_time() < until:
                pass
            if n == 0:
                raise RuntimeError("failed")
        with self.assertRaises(RuntimeError):
            e._parallel(work, range(3))
        self.assertGreaterEqual(e.helper_cpu_s, 0.03)

    def test_an_exit_in_a_helper_reaches_the_caller(self):
        def leave(n):
            raise SystemExit(n)
        with self.assertRaises(SystemExit):
            run_parallel(leave, range(3))


class EarlyTick(unittest.TestCase):
    def test_a_runner_exit_starts_the_next_tick_early(self):
        e, db, _, _ = make_engine(live=False)
        self.addCleanup(db.close)
        svc, ticks = Service(e), []

        def tick():
            ticks.append(time.monotonic())
            if len(ticks) == 1:
                e.runner_exited.set()  # exits while the cycle runs
            else:
                svc.stop_ev.set()
                e.runner_exited.set()
        pauses, real = [], svc.stop_ev.wait
        svc.stop_ev.wait = lambda s: pauses.append(s) or real(0)
        thread = threading.Thread(target=svc._loop, args=("tick", tick, 600, e.runner_exited), daemon=True)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive(), "the loop waited for the full interval")
        self.assertEqual(len(ticks), 2)
        self.assertEqual(pauses[0], 5)  # GitHub gets time to record the job's end

    def test_stop_ends_the_tick_loops_wait(self):
        e, db, _, _ = make_engine(live=False)
        self.addCleanup(db.close)
        svc = Service(e, stop_grace_s=5)
        ran = threading.Event()
        thread = threading.Thread(target=svc._loop, args=("tick", ran.set, 600, e.runner_exited), daemon=True, name="tick")
        svc.threads.append(thread)
        thread.start()
        self.assertTrue(ran.wait(5))
        self.assertEqual(svc.stop(), [])


if __name__ == "__main__":
    unittest.main()
