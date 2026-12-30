"""SIMULATED: runner sizes, worker rules, the suggestion rule, approval and the move back to standard."""
import json, unittest

from cipool import capacity, sizes
from cipool.server import apply_change
from test_cipool import NOW, add_machine, add_repo, make_engine, queue_job

MIB = 1024 * 1024
OPTS = sizes.settings({"sizes": {"enabled": True}})


def run(peak_mib=300, conclusion="success", **extra):
    return {"measured": peak_mib is not None, "conclusion": conclusion, "memory_peak": None if peak_mib is None
            else peak_mib * MIB, "memory_limit": 3072 * MIB, "oom_kills": 0 if peak_mib is not None else None,
            "cpu_usec": 60_000_000, "duration_s": 120.0, **extra}


class Settings(unittest.TestCase):
    def test_off_by_default_and_checked(self):
        self.assertFalse(sizes.settings({})["enabled"])
        for bad in ({"enabled": 1}, {"small_cpus": 0}, {"small_memory_mib": 64}, {"min_runs": 2},
                    {"min_runs": 30, "window_runs": 20}, {"other": 1}):
            with self.assertRaises(ValueError, msg=bad):
                sizes.settings({"sizes": bad})

    def test_worker_rules(self):
        self.assertEqual(sizes.parse_accepts(" Small:1, standard:1 "), "standard:1,small:1")
        self.assertEqual(sizes.parse_accepts(""), "")
        for bad in ("large:1", "small", "small:0", "small:33", "small:1,small:2", 3):
            with self.assertRaises(ValueError, msg=bad):
                sizes.parse_accepts(bad)
        self.assertTrue(sizes.admits("", {"standard": 5}, "standard"))
        rule = "standard:1,small:1"
        self.assertTrue(sizes.admits(rule, {}, "standard"))
        self.assertFalse(sizes.admits(rule, {"standard": 1}, "standard"))
        self.assertTrue(sizes.admits(rule, {"standard": 1}, "small"))
        self.assertFalse(sizes.admits("small:2", {}, "standard"))
        # Unreadable stored text takes one standard job only.
        self.assertEqual(sizes.caps("bogus"), {"standard": 1})


class Suggest(unittest.TestCase):
    def suggest(self, runs, small=1024, small_cpus=1.0, standard_cpus=1.0):
        return sizes.suggest(runs, OPTS, small, small_cpus, standard_cpus)

    def test_needs_ten_successful_measured_runs(self):
        self.assertEqual(self.suggest([run()] * 9)["size"], "standard")
        self.assertIn("9 of 10", self.suggest([run()] * 9)["reason"])
        self.assertEqual(self.suggest([run()] * 10)["size"], "small")
        # Failed runs with figures raise the highest peak but do not count.
        self.assertEqual(self.suggest([run()] * 9 + [run(conclusion="failure")])["size"], "standard")
        # Successful runs that reported nothing are ignored.
        self.assertEqual(self.suggest([run()] * 10 + [run(None)])["size"], "small")

    def test_highest_peak_plus_margin_must_fit(self):
        # 1024 / 1.25 = 819.2 MiB
        self.assertEqual(self.suggest([run(819)] * 10)["size"], "small")
        self.assertEqual(self.suggest([run(820)] + [run()] * 9)["size"], "standard")

    def test_swap_counts_as_memory_the_job_needed(self):
        self.assertEqual(self.suggest([run(819, swap_peak=0)] * 10)["size"], "small")
        self.assertEqual(self.suggest([run(819, swap_peak=MIB)] + [run()] * 9)["size"], "standard")
        # The reason must not say that memory alone reached the limit when only the sum did.
        near = self.suggest([run(2000, swap_peak=950 * MIB)] + [run()] * 10)
        self.assertEqual((near["size"], near["reason"]), ("standard",
                         "a run came to at least 95% of its memory limit with swap added, so its real need is unknown"))
        self.assertIn("reached its memory limit", self.suggest([run(2950, swap_peak=MIB)] + [run()] * 10)["reason"])
        self.assertIn("highest peak (swap included) 401 MiB", self.suggest([run(400, swap_peak=MIB)] * 10)["reason"])
        self.assertIn("highest peak (swap included) 820 MiB plus", self.suggest([run(819, swap_peak=MIB)] * 10)["reason"])
        self.assertIn("highest peak 300 MiB", self.suggest([run(swap_peak=0)] * 10)["reason"])
        self.assertIsNone(sizes.downgrade_reason([run(500, swap_peak=100 * MIB)], 1024))
        self.assertIn("swap together", sizes.downgrade_reason([run(500, swap_peak=480 * MIB)], 1024))
        self.assertEqual(sizes.downgrade_reason([run(980, swap_peak=MIB)], 1024), "it reached the small memory limit")
        # Swap without a memory peak says too little.
        self.assertEqual(self.suggest([run(None, swap_peak=MIB)] + [run()] * 9)["counted"], 9)

    def test_any_sign_of_a_kill_or_a_limit_keeps_standard(self):
        self.assertIn("out of memory", self.suggest([run(oom_kills=1)] + [run()] * 10)["reason"])
        self.assertIn("possibly killed", self.suggest([run(None, conclusion="failure")] + [run()] * 10)["reason"])
        self.assertIn("reached its memory limit", self.suggest([run(2950)] + [run()] * 10)["reason"])

    def test_cpu_is_checked_only_when_small_has_less(self):
        busy = [run(cpu_usec=110_000_000)] * 10  # 0.92 cores, 1.15 with the margin
        self.assertEqual(self.suggest(busy)["size"], "small")
        self.assertEqual(self.suggest(busy, small_cpus=1.0, standard_cpus=2.0)["size"], "standard")
        # No CPU limit for standard runners (0) is more than any small one.
        self.assertEqual(self.suggest(busy, small_cpus=1.0, standard_cpus=0)["size"], "standard")
        # A run that reported CPU use but no memory still shows that the job needs more.
        partly = [run(None, cpu_usec=180_000_000)] + [run(cpu_usec=10_000_000)] * 10
        self.assertEqual(self.suggest(partly, small_cpus=1.0, standard_cpus=2.0)["size"], "standard")

    def test_a_failed_run_with_a_partial_line_is_not_read_as_unkilled(self):
        partial = run(peak_mib=300, conclusion="failure", oom_kills=None)  # a line without the kill counter
        opts = sizes.settings({"enabled": True})
        self.assertEqual(sizes.suggest([partial] + [run() for _ in range(20)], opts, 1024, 1.0, 2.0)["size"], "standard")
        self.assertIn("possibly killed", sizes.downgrade_reason([partial], 1024))

    def test_fewer_cpus_need_measured_cpu_use(self):
        runs = [run(cpu_usec=None)] * 10
        self.assertEqual(self.suggest(runs)["size"], "small")  # small has as many CPUs
        blind = self.suggest(runs, small_cpus=1.0, standard_cpus=2.0)
        self.assertEqual((blind["size"], "0 of 10 runs measured CPU" in blind["reason"]), ("standard", True))

    def test_the_limit_a_run_had_counts_for_moving_back(self):
        self.assertIsNone(sizes.downgrade_reason([run(500)], 1024))
        self.assertIn("memory limit", sizes.downgrade_reason([run(500, memory_limit=512 * MIB)], 1024))

    def test_downgrade_reasons(self):
        self.assertIsNone(sizes.downgrade_reason([run(500)], 1024))
        self.assertIn("out of memory", sizes.downgrade_reason([run(500, oom_kills=1)], 1024))
        self.assertIn("possibly killed", sizes.downgrade_reason([run(None, conclusion="failure")], 1024))
        self.assertIn("reached", sizes.downgrade_reason([run(980)], 1024))


class Engine(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        self.addCleanup(self.db._mem.close)
        self.e.cfg["sizes"] = {"enabled": True, "small_memory_mib": 1024}
        self.e.sizes = sizes.settings(self.e.cfg)
        self.e.placement_budget = capacity.limits({**capacity.DEFAULTS, "memory_mib_per_runner": 3072,
                                                   "reserve_memory_mib": 1024})
        add_repo(self.db, "alice/app")
        add_machine(self.db, "m1", slots=2)
        self.db.x("""UPDATE machines SET cpu_cores=8, cpu_load=0, ram_total_mib=16384, ram_available_mib=16384,
                     capacity_checked_at=?""", (NOW,))

    def history(self, n, peak_mib=300, job="test", start=0, **extra):
        for i in range(start, start + n):
            runner = f"cipool-m1-{job}-{i}"
            self.db.x("""INSERT INTO jobs(id,run_id,repo,workflow,job_name,labels,status,conclusion,runner_name,
                         created_at,started_at,completed_at) VALUES(?,?,?,'CI',?,'[]','completed',?,?,?,?,?)""",
                      (1000 + i, 500 + i, "alice/app", job, extra.get("conclusion", "success"), runner,
                       NOW - 9000 + i, NOW - 8900 + i, NOW - 8800 + i))
            self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,size) VALUES(?,?,?,'gone',?,?)""",
                      (runner, "m1", "alice/app", NOW - 9000 + i, extra.get("size", "standard")))
            if peak_mib is not None:
                self.db.x("""INSERT INTO runner_measurements(runner,repo,machine,arch,workspace,ended_at,memory_limit,
                             memory_peak,oom_kills,cpu_usec) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                          (runner, "alice/app", "m1", "x64", "disk", NOW - 8800 + i, 3072 * MIB, peak_mib * MIB,
                           extra.get("oom_kills", 0), 10_000_000))

    def group(self, job="test"):
        return next(g for g in self.e.sizing(days=30)["jobs"] if g["job"] == job)

    def copy_job(self, jid, new_id):
        self.db.x("""INSERT INTO jobs(id,run_id,repo,workflow,job_name,labels,status,conclusion,runner_name,
                     created_at,started_at,completed_at)
                     SELECT ?,run_id,repo,workflow,job_name,labels,status,conclusion,runner_name,
                            created_at,started_at,completed_at FROM jobs WHERE id=?""", (new_id, jid))

    def test_partial_rerun_cannot_supply_a_missing_measurement(self):
        self.history(9)
        self.copy_job(1008, 2000)
        self.copy_job(1008, 2001)
        group = self.group()
        self.assertEqual((group["runs"], group["measured"], group["figures"]["peak_mib"]["samples"]), (9, 9, 9))
        with self.assertRaisesRegex(ValueError, "9 of 10"):
            self.e.set_job_size("alice/app", "CI", "test", "small")
        # A real retry in the same run uses a fresh runner.
        self.history(1, start=9)
        self.db.x("UPDATE jobs SET run_id=508 WHERE id=1009")
        self.assertEqual(self.group()["suggestion"]["size"], "small")

    def test_copies_cannot_push_a_kill_out_of_the_window(self):
        self.history(1, peak_mib=1024, oom_kills=1)
        self.history(19, start=1)
        self.copy_job(1019, 2000)
        self.assertIn("out of memory", self.group()["suggestion"]["reason"])

    def test_conflicting_result_keeps_failure_without_measurements(self):
        self.history(1, peak_mib=None)
        self.copy_job(1000, 2000)
        self.db.x("UPDATE jobs SET conclusion='failure' WHERE id=2000")
        group = self.group()
        self.assertEqual((group["runs"], group["not_reported"], group["failed"]), (1, 1, 1))
        self.assertIn("possibly killed", group["suggestion"]["reason"])

    def test_suggestion_appears_with_sizes_on(self):
        self.history(10)
        self.assertEqual(self.group()["suggestion"]["size"], "small")
        self.e.sizes = sizes.settings({})
        self.assertNotIn("suggestion", self.group())

    def test_approval_needs_the_suggestion_and_standard_is_always_allowed(self):
        self.history(9)
        with self.assertRaisesRegex(ValueError, "9 of 10"):
            self.e.set_job_size("alice/app", "CI", "test", "small")
        self.history(1, start=9)
        self.e.set_job_size("alice/app", "CI", "test", "small")
        row = self.db.one("SELECT * FROM job_sizes")
        self.assertEqual((row["size"], row["arch"]), ("small", "x64"))
        self.assertIn("fits 1024 MiB", json.loads(row["evidence"])["reason"])
        self.assertEqual(self.group()["approved"], "small")
        # The same job on another architecture is not approved: small runs on the approved one only.
        self.db.x("UPDATE job_sizes SET arch='arm64'")
        self.assertEqual((self.group()["approved"], self.group()["approved_arch"]), ("standard", "arm64"))
        self.db.x("UPDATE job_sizes SET arch='x64'")
        # A choice made on one architecture's row never approves another one.
        with self.assertRaisesRegex(ValueError, "no measured runs"):
            self.e.set_job_size("alice/app", "CI", "test", "small", "arm64")
        with self.assertRaisesRegex(ValueError, "architecture"):
            self.e.set_job_size("alice/app", "CI", "test", "small", 64)
        self.e.set_job_size("alice/app", "CI", "test", "small", "x64")
        self.e.set_job_size("alice/app", "CI", "test", "standard")
        self.assertEqual(self.group()["approved"], "standard")
        with self.assertRaises(ValueError):
            self.e.set_job_size("alice/app", "CI", "test", "large")

    def test_a_kill_in_a_small_runner_moves_the_job_back_without_asking(self):
        self.history(10)
        self.e.set_job_size("alice/app", "CI", "test", "small")
        self.e.now = lambda: NOW + 10
        self.history(1, start=20, peak_mib=1024, oom_kills=1, size="small")
        self.db.x("UPDATE jobs SET completed_at=? WHERE id=1020", (NOW + 5,))
        self.e._review_sizes()
        row = self.db.one("SELECT * FROM job_sizes")
        self.assertEqual((row["size"], row["reason"]), ("standard", "it ran out of memory in a small runner"))
        self.assertEqual(self.db.one("SELECT kind FROM alerts WHERE resolved_at IS NULL")["kind"], "size-reverted")
        # A new approval needs ten new runs: the kill keeps the suggestion at standard.
        with self.assertRaisesRegex(ValueError, "out of memory"):
            self.e.set_job_size("alice/app", "CI", "test", "small")

    def test_a_failed_small_run_is_judged_only_once_its_runner_is_gone(self):
        self.history(10)
        self.e.set_job_size("alice/app", "CI", "test", "small")
        self.e.now = lambda: NOW + 10
        self.history(1, start=20, peak_mib=None, conclusion="failure", size="small")
        self.db.x("UPDATE jobs SET completed_at=? WHERE id=1020", (NOW + 5,))
        self.db.x("UPDATE runners SET state='busy' WHERE name='cipool-m1-test-20'")
        self.e._review_sizes()
        self.assertEqual(self.db.one("SELECT size FROM job_sizes")["size"], "small", "its figures may still arrive")
        self.db.x("UPDATE runners SET state='gone' WHERE name='cipool-m1-test-20'")
        self.e._review_sizes()
        self.assertEqual(self.db.one("SELECT size FROM job_sizes")["size"], "standard")

    def test_a_kill_in_a_cancelled_run_reported_since_the_last_tick_counts(self):
        self.history(10)
        self.e.set_job_size("alice/app", "CI", "test", "small")
        self.e.now = lambda: NOW + 10
        self.history(1, start=20, peak_mib=None, conclusion="cancelled", size="small")
        self.db.x("UPDATE jobs SET completed_at=? WHERE id=1020", (NOW + 5,))
        self.e._measurements.append({"runner": "cipool-m1-test-20", "repo": "alice/app", "machine": "m1", "arch": "x64",
                                     "workspace": "disk", "ended_at": NOW + 5, "oom_kills": 1})
        self.assertEqual(self.group()["runs"], 10)
        self.e._review_sizes()
        self.assertEqual(self.db.one("SELECT size FROM job_sizes")["size"], "standard")
        self.assertEqual(self.group()["runs"], 10, "a cancelled run stays out of the figures")

    def test_a_missing_figure_from_a_failed_small_run_also_moves_it_back(self):
        self.history(10)
        self.e.set_job_size("alice/app", "CI", "test", "small")
        self.e.now = lambda: NOW + 10
        self.history(1, start=20, peak_mib=None, conclusion="failure", size="small")
        self.db.x("UPDATE jobs SET completed_at=? WHERE id=1020", (NOW + 5,))
        self.e._review_sizes()
        self.assertEqual(self.db.one("SELECT size FROM job_sizes")["size"], "standard")

    def test_standard_runs_after_approval_do_not_move_it_back(self):
        self.history(10)
        self.e.set_job_size("alice/app", "CI", "test", "small")
        self.e.now = lambda: NOW + 10
        self.history(1, start=20, peak_mib=2900, size="standard")
        self.db.x("UPDATE jobs SET completed_at=? WHERE id=1020", (NOW + 5,))
        self.e._review_sizes()
        self.assertEqual(self.db.one("SELECT size FROM job_sizes")["size"], "small")

    def test_worker_rule_counts_sizes_separately(self):
        self.assertIsNone(apply_change(self.db, "machine", {"name": "m1", "accepts": "standard:1,small:1"}))
        self.assertIn("invalid accepts", apply_change(self.db, "machine", {"name": "m1", "accepts": "large:1"}))
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,size,cpus,memory_mib)
                     VALUES('cipool-m1-a','m1','alice/app','busy',?,'standard',1.0,3072)""", (NOW,))
        queue_job(self.g, "alice/app", 2)
        self.e.collect()
        plan = self.e.dispatch()
        self.assertEqual(plan[0]["action"], "wait")
        self.assertIn("takes another standard job", plan[0]["reason"])
        # A small runner on the same worker does not use the standard place.
        self.db.x("UPDATE runners SET size='small', memory_mib=1024")
        self.assertEqual(self.e.dispatch()[0]["action"], "spawn")

    def test_two_placements_cannot_both_take_the_last_place(self):
        self.assertIsNone(apply_change(self.db, "machine", {"name": "m1", "accepts": "standard:1"}))
        queue_job(self.g, "alice/app", 2)
        self.e.collect()
        m = self.e._free_machines()[0]
        # Another controller pass took the one standard place after this pass read the worker.
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,size)
                     VALUES('cipool-m1-other','m1','alice/app','starting',?,'standard')""", (NOW,))
        self.assertFalse(self.e._spawn(m, "alice", "alice/app", size="standard"))
        self.assertEqual(self.db.one("SELECT COUNT(*) c FROM runners")["c"], 1)

    def test_cli_and_api_paths(self):
        import contextlib, io
        from types import SimpleNamespace
        from cipool.cli import cmd_size, cmd_sizing
        self.history(10)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cmd_size(self.e, SimpleNamespace(repo="alice/app", workflow="CI", job="test", size="small"))
            cmd_sizing(self.e, SimpleNamespace(owner=None, days=30))
        self.assertIn("small, highest peak 300 MiB in 10 runs fits 1024 MiB", out.getvalue())
        with self.assertRaises(SystemExit):
            cmd_size(self.e, SimpleNamespace(repo="alice/app", workflow="CI", job="other", size="small"))

    def test_nothing_is_small_before_the_label_guarantee(self):
        self.history(10)
        self.e.set_job_size("alice/app", "CI", "test", "small")
        job = {"repo": "alice/app", "workflow": "CI", "job_name": "test", "label_set": {"self-hosted", "fleet"},
               "exact": None}
        self.assertEqual(self.e._job_size(job), ("standard", None))


if __name__ == "__main__":
    unittest.main()
