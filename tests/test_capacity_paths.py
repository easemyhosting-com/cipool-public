"""SIMULATED: capacity sample parsing and admission limits. No SSH or Docker."""
import os, sys, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import capacity

MAC_HEAD = "darwin 8\n{ 2.5 2.1 2.0 }\n17179869184\nMach Virtual Memory Statistics: (page size of 16384 bytes)\n"


class ParseSample(unittest.TestCase):
    def test_darwin_ignores_unrelated_vm_stat_lines(self):
        out = MAC_HEAD + "Pages active: 999.\nPages free: 65536.\nPages wired down: 1.\n" \
            "Pages inactive: 65536.\nPages speculative: 65536.\n"
        self.assertEqual(capacity.parse_sample(out), (8, 2.5, 16384, 3072))

    def test_darwin_missing_page_counter_is_rejected(self):
        self.assertIsNone(capacity.parse_sample(MAC_HEAD + "Pages free: 65536.\nPages inactive: 65536.\n"))

    def test_unknown_platform_is_rejected(self):
        self.assertIsNone(capacity.parse_sample("freebsd 4\n0.1 0.1 0.1\n"))

    def test_out_of_range_values_are_rejected(self):
        for out in ("linux 0\n0.1\nMemTotal: 4096\nMemAvailable: 1024\n",
                    "linux 2\n-1\nMemTotal: 4096\nMemAvailable: 1024\n",
                    "linux 2\ninf\nMemTotal: 4096\nMemAvailable: 1024\n",
                    "linux 2\n0.1\nMemTotal: 1024\nMemAvailable: 4096\n",
                    "linux 2\n0.1\nMemTotal: 512\nMemAvailable: 0\n"):
            self.assertIsNone(capacity.parse_sample(out), out)


class Limits(unittest.TestCase):
    def test_disabled_returns_none(self):
        self.assertIsNone(capacity.limits({**capacity.DEFAULTS, "enabled": False}))
        self.assertIsNone(capacity.limits({}))

    def test_valid_defaults(self):
        self.assertEqual(capacity.limits(capacity.DEFAULTS), (1.0, 1024, 0.25, 512))

    def test_each_invalid_field_raises(self):
        bad = [("cpus_per_runner", 0), ("cpus_per_runner", "1"), ("cpus_per_runner", float("nan")),
               ("cpus_per_runner", True), ("memory_mib_per_runner", 1.5), ("memory_mib_per_runner", 0),
               ("reserve_cpus", -0.1), ("reserve_cpus", float("inf")), ("reserve_cpus", None),
               ("reserve_memory_mib", -1), ("reserve_memory_mib", 1.0)]
        for key, value in bad:
            with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, "invalid placement"):
                capacity.limits({**capacity.DEFAULTS, key: value})


class Headroom(unittest.TestCase):
    def test_pending_and_active_commitments_reduce_headroom(self):
        budget = (1.0, 1024, 0.25, 512)
        m = {"cpu_cores": 8, "cpu_load": 2.0, "ram_total_mib": 16384, "ram_available_mib": 8192,
             "ram_runners_mib": 1024, "active": 3, "pending": 2}
        # cpu: min(8-2-2, 8-3) - 0.25 ; ram: 8192+1024 - 3*1024 - 512
        self.assertEqual(capacity.headroom(m, budget), (3.75, 5632))
        m.update(active=8, pending=0, cpu_load=0.0)
        self.assertEqual(capacity.headroom(m, budget), (-0.25, 512))

    def test_running_jobs_keep_their_full_limit_next_to_other_services(self):
        # 7 GiB host, 2 GiB used by other services, 3 GiB runners, 1 GiB reserve. One busy job uses 500 MiB so far.
        budget = (1.0, 3072, 0.25, 1024)
        m = {"cpu_cores": 8, "cpu_load": 1.0, "ram_total_mib": 7168, "ram_available_mib": 7168 - 2048 - 500,
             "ram_runners_mib": 500, "active": 1, "pending": 0}
        fit = capacity.fit(m, budget)
        self.assertEqual((fit["fits"], fit["memory_free_mib"], fit["memory_held_mib"]), (False, 1024, 2572))
        # The answer does not depend on how much of its limit the job uses: its use is never counted twice.
        for used in (0, 500, 3072):
            m.update(ram_available_mib=7168 - 2048 - used, ram_runners_mib=used)
            self.assertEqual(capacity.headroom(m, budget)[1], 1024, used)
        # Two runners, 2 GiB of services and the reserve fill 9 GiB exactly.
        for total, fits in ((9216, True), (9215, False)):
            m.update(ram_total_mib=total, ram_available_mib=total - 2048 - 3072, ram_runners_mib=3072)
            self.assertEqual(capacity.fit(m, budget)["fits"], fits, total)

    def test_an_unmeasured_runner_is_never_mistaken_for_free_memory(self):
        budget = (1.0, 3072, 0.25, 1024)
        m = {"cpu_cores": 8, "cpu_load": 1.0, "ram_total_mib": 16384, "ram_available_mib": 12288, "active": 1,
             "pending": 0}
        for missing in ({}, {"ram_runners_mib": None}, {"ram_runners_mib": 0}):
            self.assertEqual(capacity.headroom(m | missing, budget)[1], 12288 - 3072 - 1024)
        # Readings taken a moment apart never add up to more than the machine has.
        self.assertEqual(capacity.headroom(m | {"ram_available_mib": 16000, "ram_runners_mib": 3072}, budget)[1],
                         16384 - 3072 - 1024)

    def test_each_runner_counts_at_its_own_size(self):
        budget = (1.0, 3072, 0.25, 1024)
        base = {"cpu_cores": 8, "cpu_load": 1.0, "ram_total_mib": 16384, "ram_available_mib": 12288,
                "ram_runners_mib": 0}
        # With one size, sums give exactly the old products.
        one = base | {"active": 2, "pending": 1}
        summed = one | {"active_mib": 6144, "pending_mib": 3072, "active_cpu": 2.0, "pending_cpu": 1.0}
        self.assertEqual(capacity.headroom(one, budget), capacity.headroom(summed, budget))
        # A 3 GiB runner and a 1 GiB runner hold 4 GiB, not 6.
        mixed = base | {"active": 2, "pending": 0, "active_mib": 4096, "pending_mib": 0, "active_cpu": 2.0,
                        "pending_cpu": 0.0}
        self.assertEqual(capacity.headroom(mixed, budget)[1], 12288 - 4096 - 1024)
        # fit() answers for the size being placed.
        self.assertTrue(capacity.fit(mixed, budget, need=(1.0, 1024))["fits"])
        self.assertEqual(capacity.fit(mixed, budget, need=(1.0, 1024))["memory_needed_mib"], 1024)
        self.assertEqual(capacity.fit(mixed, budget)["memory_held_mib"], 4096)

    def test_runner_memory_output(self):
        names = {"cipool-a", "cipool-b"}
        self.assertEqual(capacity.parse_runner_memory("cipool-a 512000\ncipool-b 1536000\n", names),
                         {"cipool-a": 500, "cipool-b": 1500})
        self.assertEqual(capacity.parse_runner_memory("", names), {})
        self.assertEqual(capacity.parse_runner_memory("cipool-a " + "9" * 30, names), {})  # the database would refuse it
        self.assertEqual(capacity.parse_runner_memory("awk: error\ncipool-a -5\nother 2048\ncipool-b 2048\n", names),
                         {"cipool-b": 2})


if __name__ == "__main__":
    unittest.main()
