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

    def test_container_caps_match_admission(self):
        queue_job(self.g, "alice/build", 1)
        self.e.collect()
        self.e.dispatch(apply=True)
        command = next(" ".join(c) for c in self.shell.cmds if "docker run" in " ".join(c))
        self.assertIn("--cpus 1.0", command)
        self.assertIn("--memory 1024m", command)
