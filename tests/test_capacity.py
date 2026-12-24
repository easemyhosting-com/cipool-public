import unittest

from cipool import capacity
from test_cipool import NOW, add_machine, add_repo, make_engine, queue_job


class Samples(unittest.TestCase):
    def test_linux_and_darwin_samples(self):
        linux = "linux 8\n0.76 0.50 0.52 2/120 331\nMemTotal: 8388608\nMemAvailable: 4194304\n"
        mac = ("darwin 8\n{ 2.5 2.1 2.0 }\n17179869184\n"
               "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
               "Pages free: 65536.\nPages inactive: 65536.\nPages speculative: 65536.\n")
        self.assertEqual(capacity.parse_sample(linux), (8, 0.76, 8192, 4096))
        self.assertEqual(capacity.parse_sample(mac), (8, 2.5, 16384, 3072))
        for malformed in ("", "linux 4\nNaN\nMemTotal: 1234\nMemAvailable: 1024", "darwin 8\n0.2"):
            self.assertIsNone(capacity.parse_sample(malformed))


class Placement(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.g, self.shell = make_engine()
        self.addCleanup(self.db._mem.close)
        self.e.placement_budget = capacity.limits(capacity.DEFAULTS)
        add_repo(self.db, "alice/build", prio=1)
        add_repo(self.db, "alice/release", prio=9)
        add_machine(self.db, "busy", slots=6)
        add_machine(self.db, "spare", slots=6)
        self.readings("busy", 5.8, 5500)
        self.readings("spare", 1.0, 2500)
        self.now = NOW
        self.e.now = lambda: self.now

    def readings(self, machine, cpu_load, memory, age=0):
        self.db.x("""UPDATE machines SET cpu_cores=6, cpu_load=?, ram_total_mib=8192,
                     ram_available_mib=?, capacity_checked_at=? WHERE name=?""",
                  (cpu_load, memory, NOW - age, machine))

    def test_pick_compatible_headroom_and_budget_pending_in_batch(self):
        queue_job(self.g, "alice/build", 1)
        queue_job(self.g, "alice/build", 2)
        self.e.collect()
        plan = self.e.dispatch()
        self.assertEqual(plan[0]["machine"], "spare")
        self.assertEqual(plan[1]["action"], "wait")
        self.assertIn("CPU and memory", plan[1]["reason"])

    def test_stale_readings_and_mismatched_labels(self):
        self.readings("busy", 1.0, 6000, age=1000)
        self.readings("spare", 1.0, 6000, age=1000)
        queue_job(self.g, "alice/build", 1)
        self.e.collect()
        self.assertIn("fresh", self.e.dispatch()[0]["reason"])
        self.g.jobs_[1][0]["labels"].append("special")
        self.e.collect()
        self.assertIn("compatible", self.e.dispatch()[0]["reason"])

    def test_priority_override_undo_expiry_and_actual_status(self):
        queue_job(self.g, "alice/build", 1)
        queue_job(self.g, "alice/release", 2)
        self.e.collect()
        self.assertEqual(self.e.dispatch()[0]["job_id"], 2)
        self.assertIsNone(self.e.prioritize(1, True))
        self.assertEqual(self.e.dispatch()[0]["job_id"], 1)
        self.assertIsNone(self.e.prioritize(1, False))
        self.assertEqual(self.e.dispatch()[0]["job_id"], 2)
        self.assertIsNone(self.e.prioritize(1, True))
        self.now += 3601
        self.e.collect()
        self.db.x("UPDATE machines SET probe_checked_at=?, capacity_checked_at=?", (self.now, self.now))
        self.assertEqual(self.e.dispatch()[0]["job_id"], 2)
        self.g.jobs_[1][0]["status"] = "in_progress"
        self.e.collect()
        self.assertIsNotNone(self.e.prioritize(1, True))

    def sampled_tick(self, runner_kib, available_mib, fail=False, inspected=None, keep_runner=False):
        """One worker with one busy runner, sampled through the real probe path with a synthetic shell."""
        self.e.placement_budget = (1.0, 3072, 0.25, 1024)
        self.db.x("DELETE FROM machines WHERE name='busy'")
        if not keep_runner:
            self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,seen_at,job_started_at)
                         VALUES('cipool-spare-1','spare','alice/build','busy',?,?,?)""", (NOW - 60, NOW, NOW - 50))
        self.shell.containers.add("cipool-spare-1")
        shell = self.shell

        def run(cmd, input=None, timeout=60):
            text, result = " ".join(cmd), shell(cmd, input, timeout)
            if "container inspect" in text:
                self.assertIn("cipool-spare-1", text)
                if inspected is not None:
                    inspected.append(text)
                if fail:
                    raise TimeoutError()
                result.stdout = runner_kib if isinstance(runner_kib, str) else runner_kib.pop(0)
            elif "/proc/meminfo" in text:
                result.stdout = f"linux 8\n1.0 1.0 1.0 1/1 1\nMemTotal: {7168 * 1024}\nMemAvailable: {available_mib * 1024}\n"
            return result

        self.e.run = run
        self.e.reconcile_machines()
        queue_job(self.g, "alice/release", 2)
        self.e.collect()
        return self.e.dispatch()[0], self.e.snapshot()["machines"][0]

    def test_dispatch_and_dashboard_keep_a_running_jobs_full_limit(self):
        # Services use 2 GiB of 7 GiB; the running 3 GiB job uses 500 MiB so far. A second one would not fit later.
        plan, worker = self.sampled_tick(f"cipool-spare-1 {500 * 1024}\n", 7168 - 2048 - 500)
        self.assertEqual((plan["action"], plan["reason"]), ("wait", "No compatible machine has enough CPU and memory"))
        self.assertEqual(worker["ram_runners_mib"], 500)
        self.assertEqual({k: worker["fit"][k] for k in ("fits", "memory_free_mib", "memory_held_mib")},
                         {"fits": False, "memory_free_mib": 1024, "memory_held_mib": 2572})

    def test_a_second_job_starts_when_both_limits_fit(self):
        # Almost no other use: 7168 - 3072 - 1024 leaves exactly one more runner, whatever the first one uses.
        plan, worker = self.sampled_tick(f"cipool-spare-1 {2000 * 1024}\n", 7168 - 2000)
        self.assertEqual((plan["action"], worker["fit"]["memory_free_mib"]), ("spawn", 3072))

    def test_only_tracked_runners_are_measured(self):
        # A container CIPool no longer counts as active (ending, or left by another controller) holds no limit here, so
        # adding its use back as free memory would overstate the room.
        self.shell.containers.add("cipool-spare-stray")
        inspected = []
        self.sampled_tick(f"cipool-spare-1 {500 * 1024}\n", 7168 - 2048 - 500, inspected=inspected)
        self.assertEqual(len(inspected), 2)  # before and after the host's sample
        self.assertNotIn("cipool-spare-stray", " ".join(inspected))

    def test_a_runner_that_shrinks_during_the_sample_is_not_counted_as_free_twice(self):
        # It freed 1.5 GiB just before the host's sample, which therefore already holds that memory as available.
        for readings in ([2000, 500], [500, 2000], [2000, None]):
            with self.subTest(readings):
                self.db.x("DELETE FROM runners")
                plan, worker = self.sampled_tick(
                    ["" if mib is None else f"cipool-spare-1 {mib * 1024}\n" for mib in readings], 7168 - 500)
                self.assertEqual(worker["ram_runners_mib"], 0 if None in readings else 500)
                self.assertEqual(worker["fit"]["memory_free_mib"], 7168 - (500 if None in readings else 0) - 3072 - 1024)

    def test_the_highest_working_memory_of_each_runner_is_kept(self):
        self.sampled_tick(f"cipool-spare-1 {500 * 1024}\nnot-ours 99\n", 7168 - 2048 - 500)
        self.e.placement_budget = None  # recorded with placement off too: it is a measurement, not admission
        for kib in (900 * 1024, 300 * 1024):
            self.e.run = lambda cmd, input=None, timeout=60, kib=kib: self._answer(cmd, input, timeout, kib)
            self.db.x("UPDATE machines SET probe_checked_at=NULL")
            self.e.reconcile_machines()
        self.assertEqual(self.db.one("SELECT working_peak_mib FROM runners WHERE name='cipool-spare-1'")["working_peak_mib"],
                         900)

    def _answer(self, cmd, input, timeout, kib):
        result = self.shell(cmd, input, timeout)
        if "container inspect" in " ".join(cmd):
            result.stdout = f"cipool-spare-1 {kib}\n"
        return result

    def test_a_runner_started_smaller_is_counted_at_its_own_limit(self):
        # Total 7168, other services 2048, reserve 1024. One running runner with a stored 1 GiB limit leaves room for
        # a 3 GiB one: 7168 - 2048 - 1024 - 1024 = 3072. Counted at the 3 GiB default, it would not fit.
        self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,seen_at,job_started_at,cpus,memory_mib)
                     VALUES('cipool-spare-1','spare','alice/build','busy',?,?,?,1.0,1024)""", (NOW - 60, NOW, NOW - 50))
        plan, worker = self.sampled_tick("cipool-spare-1 0\n", 7168 - 2048, keep_runner=True)
        self.assertEqual(plan["action"], "spawn")
        self.assertEqual(worker["fit"]["memory_held_mib"], 1024)
        self.e.dispatch(apply=True)
        self.assertEqual(self.db.one("SELECT cpus, memory_mib FROM runners WHERE name!='cipool-spare-1'"),
                         {"cpus": 1.0, "memory_mib": 3072})

    def test_a_failed_runner_reading_keeps_the_sample_and_stays_safe(self):
        plan, worker = self.sampled_tick("", 7168 - 2000, fail=True)
        self.assertEqual((plan["action"], worker["ram_runners_mib"], worker["ram_available_mib"]), ("wait", 0, 5168))

    def test_a_starting_runner_that_dips_during_the_sample_does_not_make_room(self):
        # 16 GiB, 4 GiB of other use, one starting runner. It used 4 GiB in both readings but none during the sample.
        worker = {"cpu_cores": 8, "cpu_load": 0, "ram_total_mib": 16384, "ram_available_mib": 12288,
                  "ram_runners_mib": 4096, "active": 1, "pending": 1}
        budget = (1.0, 8192, 0, 0)
        self.assertEqual(capacity.headroom(worker, budget)[1], 4096)
        self.assertFalse(capacity.fit(worker, budget)["fits"])

    def test_container_caps_match_admission(self):
        queue_job(self.g, "alice/build", 1)
        self.e.collect()
        self.e.dispatch(apply=True)
        command = next(" ".join(c) for c in self.shell.cmds if "docker run" in " ".join(c))
        self.assertIn("--cpus 1.0", command)
        self.assertIn("--memory 1024m", command)
