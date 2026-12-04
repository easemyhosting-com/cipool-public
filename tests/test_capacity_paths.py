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
             "active": 3, "pending": 2}
        # cpu: min(8-2-2, 8-3) - 0.25 ; ram: min(8192-2048, 16384-3072) - 512
        self.assertEqual(capacity.headroom(m, budget), (3.75, 5632))
        m.update(active=8, pending=0, cpu_load=0.0)
        self.assertEqual(capacity.headroom(m, budget), (-0.25, 7680))


if __name__ == "__main__":
    unittest.main()
