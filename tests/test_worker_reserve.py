"""SIMULATED: per-worker placement reserves, fixed or a percentage of the machine."""

import unittest

from test_cipool import NOW, add_machine, add_repo, make_engine, queue_job

from cipool import capacity
from cipool.server import apply_change

BUDGET = (1.0, 1024, 0.25, 512)


def machine(**fields):
    return {"cpu_cores": 8, "cpu_load": 0.0, "ram_total_mib": 8192, "ram_available_mib": 8192, "active": 0,
            "pending": 0, "reserve_cpus": "", "reserve_memory": "", **fields}


class ParseReserve(unittest.TestCase):
    def test_valid_values_are_normalized(self):
        for value, unit, stored in (("", "cpu", ""), (" 0.50 ", "cpu", "0.5"), ("25 %", "cpu", "25%"), ("0", "cpu", "0"),
                                    ("2048", "memory", "2048"), ("12.5%", "memory", "12.5%"), ("90%", "memory", "90%")):
            with self.subTest(value=value, unit=unit):
                self.assertEqual(capacity.parse_reserve(value, unit), stored)

    def test_invalid_values_are_refused(self):
        for value, unit in (("-1", "cpu"), ("65", "cpu"), ("nan", "cpu"), ("inf", "cpu"), ("x", "cpu"), ("91%", "cpu"),
                            ("nan%", "memory"), ("%", "memory"), ("1.5", "memory"), ("2 GiB", "memory"),
                            ("1048577", "memory"), ("\u00b2", "memory")):
            with self.subTest(value=value, unit=unit), self.assertRaises(ValueError):
                capacity.parse_reserve(value, unit)


class Headroom(unittest.TestCase):
    def test_fixed_percentage_and_default_reserves(self):
        self.assertEqual(capacity.machine_reserve(machine(), BUDGET), (0.25, 512))
        self.assertEqual(capacity.machine_reserve(machine(reserve_cpus="2", reserve_memory="1024"), BUDGET), (2.0, 1024))
        self.assertEqual(capacity.machine_reserve(machine(reserve_cpus="25%", reserve_memory="50%"), BUDGET), (2.0, 4096))
        self.assertEqual(capacity.machine_reserve(machine(reserve_cpus="0", reserve_memory="0"), BUDGET), (0.0, 0))

    def test_an_unreadable_or_unsampled_reserve_uses_the_default(self):
        unsampled = machine(reserve_cpus="25%", reserve_memory="50%", cpu_cores=None, ram_total_mib=None)
        self.assertEqual(capacity.machine_reserve(unsampled, BUDGET), (0.25, 512))
        self.assertEqual(capacity.machine_reserve(machine(reserve_memory="lots"), BUDGET), (0.25, 512))

    def test_fit_reports_the_shortfall(self):
        fit = capacity.fit(machine(ram_available_mib=2048, reserve_memory="1536"), BUDGET)
        self.assertEqual((fit["fits"], fit["memory_free_mib"], fit["memory_needed_mib"]), (False, 512, 1024))
        self.assertTrue(capacity.fit(machine(), BUDGET)["fits"])


class Placement(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.gh, _ = make_engine()
        self.addCleanup(self.db.close)
        self.e.placement_budget = BUDGET
        add_repo(self.db, "alice/app")
        add_machine(self.db, "box")
        self.db.x("""UPDATE machines SET cpu_cores=8,cpu_load=0,ram_total_mib=8192,ram_available_mib=4096,
                     capacity_checked_at=?""", (NOW,))
        queue_job(self.gh, "alice/app", 1)
        self.e.collect()

    def change(self, **fields):
        return apply_change(self.db, "machine", {"name": "box", **fields})

    def test_a_worker_keeps_its_own_reserve(self):
        self.assertIsNone(self.change(reserve_memory="50%"))
        plan, = self.e.dispatch()
        self.assertEqual((plan["action"], plan["reason"]), ("wait", "No compatible machine has enough CPU and memory"))
        box, = self.e.snapshot()["machines"]
        self.assertFalse(box["fit"]["fits"])
        self.assertEqual(box["fit"]["reserve_memory_mib"], 4096)
        self.assertIsNone(self.change(reserve_memory="1024"))
        self.assertEqual(self.e.dispatch()[0]["action"], "spawn")
        self.assertIsNone(self.change(reserve_memory=""))
        self.assertEqual(self.e.dispatch()[0]["action"], "spawn")

    def test_an_invalid_reserve_is_refused_and_nothing_is_stored(self):
        self.assertIn("invalid reserve_memory", self.change(reserve_memory="95%"))
        self.assertIn("invalid reserve_cpus", self.change(reserve_cpus=2))
        row = self.db.one("SELECT reserve_cpus, reserve_memory FROM machines")
        self.assertEqual(row, {"reserve_cpus": "", "reserve_memory": ""})

    def test_fit_needs_placement_and_a_fresh_sample(self):
        self.db.x("UPDATE machines SET capacity_checked_at=?", (NOW - 3600,))
        self.assertIsNone(self.e.snapshot()["machines"][0]["fit"])
        self.e.placement_budget = None
        state = self.e.snapshot()
        self.assertIsNone(state["placement"])
        self.assertIsNone(state["machines"][0]["fit"])


if __name__ == "__main__":
    unittest.main()
