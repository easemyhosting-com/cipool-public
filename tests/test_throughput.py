"""SIMULATED: a finished runner covers no queued job, and one slow repository or worker does not age out the others."""

import threading
import time
import unittest
from unittest import mock

from test_cipool import NOW, add_machine, add_repo, make_engine, queue_job

from cipool.engine import PARALLEL_CALLS, Service, run_parallel
from cipool.github import GHError


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class FinishedRunner(unittest.TestCase):
    def test_a_finished_runner_does_not_cover_the_next_job(self):
        """Its container is still listed, so it keeps its slot, but the next job must take the free one."""
        e, db, gh, sh = make_engine()
        self.addCleanup(db.close)
        add_repo(db, "alice/app")
        add_machine(db, "box", slots=2)
        e._sync_inventory = lambda: None  # keep the fixture worker online without Tailscale
        queue_job(gh, "alice/app", 1)
        e.tick()
        name = db.one("SELECT name FROM runners")["name"]
        self.assertIn(name, sh.containers)
        gh.runs_["alice/app"][0]["status"] = "completed"
        gh.jobs_[1][0].update(status="completed", runner_name=name, started_at=iso(NOW + 2), completed_at=iso(NOW + 8))
        queue_job(gh, "alice/app", 2, created=NOW + 5)
        e.now = lambda: NOW + 15
        e.tick()
        self.assertEqual(db.one("SELECT state FROM runners WHERE name=?", (name,))["state"], "starting")
        self.assertEqual([p["action"] for p in e.last_plan], ["spawn"])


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

    def busy_repo(self, runs):
        e, db, gh, _ = make_engine()
        self.addCleanup(db.close)
        add_repo(db, "alice/app")
        for number in range(1, runs + 1):
            queue_job(gh, "alice/app", number)
        return e, db, gh

    def test_one_repositorys_runs_are_read_together(self):
        e, db, _ = self.busy_repo(3)
        together, real = threading.Barrier(3, timeout=10), e.gh.run_jobs

        def run_jobs(*args):
            together.wait()  # breaks, failing the poll, unless all three are read at once
            return real(*args)
        e.gh.run_jobs = run_jobs
        e.collect()
        self.assertEqual(db.one("SELECT COUNT(*) n FROM jobs")["n"], 3)
        self.assertEqual(len(e.demand()), 3)

    def test_all_polls_together_stay_within_the_call_limit(self):
        e, db, gh, _ = make_engine()
        self.addCleanup(db.close)
        for n in range(4):
            add_repo(db, f"alice/r{n}")
            for number in range(1, 7):
                queue_job(gh, f"alice/r{n}", n * 10 + number)
        lock, active, peak, transport = threading.Lock(), [0], [0], e.gh.transport

        def slow(*args, **kwargs):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.01)
            try:
                return transport(*args, **kwargs)
            finally:
                with lock:
                    active[0] -= 1
        e.gh.transport = slow
        e.collect()
        self.assertEqual(db.one("SELECT COUNT(*) n FROM jobs")["n"], 24)
        self.assertLessEqual(peak[0], PARALLEL_CALLS)
        self.assertGreater(peak[0], 4)  # more than one call per repository

    def test_a_failed_run_read_fails_the_poll_and_keeps_the_rest(self):
        e, db, _ = self.busy_repo(3)
        real = e.gh.run_jobs

        def run_jobs(owner, repo, run_id):
            if run_id == 2:
                raise GHError(500)
            return real(owner, repo, run_id)
        e.gh.run_jobs = run_jobs
        e.collect()
        self.assertEqual({j["run_id"] for j in db.q("SELECT run_id FROM jobs")}, {1, 3})
        self.assertEqual(e.demand(), [])  # an incomplete poll starts nothing
        self.assertEqual([a["kind"] for a in db.q("SELECT kind FROM alerts WHERE resolved_at IS NULL")], ["poll-failed"])

    def test_ended_and_deleted_runs_are_settled_in_one_poll(self):
        e, db, gh = self.busy_repo(4)
        e.collect()
        real = e.gh.run_jobs
        for run in gh.runs_["alice/app"][:3]:
            run["status"] = "completed"
        for number in (1, 2):
            gh.jobs_[number][0].update(status="completed", conclusion="success")

        def run_jobs(owner, repo, run_id):
            if run_id == 3:
                raise GHError(404)
            return real(owner, repo, run_id)
        e.gh.run_jobs = run_jobs
        e.collect()
        self.assertEqual({j["run_id"]: j["status"] for j in db.q("SELECT run_id, status FROM jobs")},
                         {1: "completed", 2: "completed", 4: "queued"})
        self.assertEqual(len(e.demand()), 1)

    def rerun(self, run_status):
        """Queued job 1 is polled, then GitHub cancels it and a re-run replaces it with job 11."""
        e, db, gh = self.busy_repo(1)
        clock = [NOW]
        e.now = lambda: clock[0]
        e.collect()
        gh.replaced_jobs[1] = dict(gh.jobs_[1][0], status="completed", conclusion="cancelled")
        gh.jobs_[1] = [dict(gh.jobs_[1][0], id=11, status=run_status,
                            conclusion="failure" if run_status == "completed" else None)]
        gh.runs_["alice/app"][0]["status"] = run_status
        clock[0] += 15
        return e, db, gh, clock

    def states(self, db):
        return {j["id"]: (j["status"], j["conclusion"]) for j in db.q("SELECT id, status, conclusion FROM jobs")}

    def test_jobs_a_rerun_replaced_do_not_stay_queued_after_the_run_ended(self):
        e, db, _, clock = self.rerun("completed")
        e.tick()
        self.assertEqual(self.states(db), {1: ("completed", "cancelled"), 11: ("completed", "failure")})
        clock[0] += 15
        e.gh.job = e.gh.run_jobs = lambda *args: self.fail("a settled run was read again")
        e.tick()

    def test_jobs_a_rerun_replaced_are_settled_while_the_rerun_is_open(self):
        e, db, _, _ = self.rerun("queued")
        e.tick()
        self.assertEqual(self.states(db), {1: ("completed", "cancelled"), 11: ("queued", None)})
        self.assertEqual([j["id"] for j in e.demand()], [11])

    def test_a_replaced_job_that_cannot_be_read_does_not_hold_up_the_poll(self):
        e, db, _, clock = self.rerun("queued")
        real, seen = e.gh.job, []

        def unreadable(*args):
            seen.append([j["id"] for j in e.demand()])
            clock[0] += 70
            raise GHError(500)
        e.gh.job = unreadable
        with mock.patch.object(e, "dispatch", side_effect=lambda *_: seen.append("dispatched")):
            e.tick()
        self.assertEqual(seen, ["dispatched", [11]])  # looked up only after dispatch used the poll
        self.assertEqual(self.states(db)[1], ("queued", None))
        self.assertEqual(e.demand(), [])  # the slow lookup did not make the poll look newer
        self.assertEqual(db.q("SELECT kind FROM alerts WHERE resolved_at IS NULL AND kind='poll-failed'"), [])
        e.gh.job = real
        e.tick()
        self.assertEqual(self.states(db)[1], ("completed", "cancelled"))

    def test_a_replaced_job_github_no_longer_has_is_dropped(self):
        e, db, gh, _ = self.rerun("queued")
        gh.replaced_jobs.clear()
        e.tick()
        self.assertEqual(self.states(db), {11: ("queued", None)})

    def test_jobs_are_not_looked_up_when_the_poll_failed(self):
        e, db, _, _ = self.rerun("queued")
        e.gh.job = lambda *args: self.fail("the poll did not say which jobs are missing")

        def runs(*args):
            raise GHError(500)
        e.gh.runs = runs
        e.tick()
        self.assertEqual(self.states(db)[1], ("queued", None))

    def test_replaced_jobs_are_looked_up_in_rounds_that_pass_unreadable_ones(self):
        e, db, gh = self.busy_repo(1)
        first, total, clock = gh.jobs_[1][0], PARALLEL_CALLS * 2, [NOW]
        e.now = lambda: clock[0]
        gh.jobs_[1] = [dict(first, id=100 + n) for n in range(total)]
        e.collect()
        gh.jobs_[1] = [dict(first, id=200)]
        last, rounds = 100 + total - 1, []

        def job(owner, repo, job_id):
            rounds[-1].add(job_id)
            if job_id != last:
                raise GHError(500)
            return dict(first, id=last, status="completed", conclusion="cancelled")
        e.gh.job = job
        for _ in range(3):
            clock[0] += 15
            rounds.append(set())
            e.collect()
            e.settle_replaced_jobs()
        self.assertEqual([len(r) for r in rounds], [PARALLEL_CALLS] * 3)
        self.assertEqual(rounds[0] | rounds[1], set(range(100, 100 + total)))
        self.assertEqual(self.states(db)[last], ("completed", "cancelled"))
        self.assertEqual(rounds[2], rounds[0])  # the failed ones are tried again

    def test_a_run_in_both_lists_is_read_once_as_the_later_list_shows_it(self):
        e, _, _ = self.busy_repo(1)
        listed, real, saved = [], e.gh.runs, []

        def runs(owner, repo, status):
            listed.append(status)
            return [dict(run, status=status) for run in real(owner, repo, "queued")]
        e.gh.runs = runs
        e._upsert_job = lambda repo, run, job: saved.append(run["status"])
        e.collect()
        self.assertEqual(listed, ["queued", "in_progress"])
        self.assertEqual(saved, ["in_progress"])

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

    def test_a_probe_past_the_freshness_limit_leaves_the_other_workers_usable(self):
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
            ping = ex.ping

            def probe():
                probes.append(machine["name"])
                if machine["name"] == "slow":
                    self.assertTrue(quick_done.wait(10))
                    clock[0] = NOW + 90
                    raise TimeoutError
                return ping()
            ex.ping = probe
            return ex
        record = e._record_probe

        def recorded(machine, *args):
            record(machine, *args)
            if machine["name"] == "quick":
                quick_done.set()  # its duration has been measured, so moving the clock cannot change it
        e._worker_executor, e._record_probe = executor, recorded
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

    def test_a_late_exit_does_not_push_back_the_regular_tick(self):
        e, db, _, _ = make_engine(live=False)
        self.addCleanup(db.close)
        svc, pauses = Service(e), []

        class LateExit:
            def wait(self, _):
                time.sleep(0.3)
                return True

            def clear(self):
                svc.stop_ev.set()
        svc.stop_ev.wait = pauses.append
        svc._loop("tick", lambda: None, 0.4, LateExit())
        self.assertLessEqual(pauses[0], 0.1)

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
