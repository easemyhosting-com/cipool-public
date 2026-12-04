"""SIMULATED: FleetHub observation publishing with a fake opener. No network."""
import json, os, sys, unittest, urllib.error

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import observations
from test_cipool import NOW, add_machine, make_engine


class FakeResponse:
    def __init__(self, status): self.status = status
    def __enter__(self): return self
    def __exit__(self, *a): return False


class FakeOpener:
    def __init__(self, outcomes):
        self.outcomes, self.requests = list(outcomes), []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return FakeResponse(outcome)


class Validation(unittest.TestCase):
    def setUp(self):
        self.e, self.db, _, _ = make_engine(live=False)
        self.addCleanup(self.db._mem.close)
        add_machine(self.db, "m1")
        add_machine(self.db, "m2")
        self.db.x("UPDATE machines SET capacity_checked_at=?,ram_total_mib=4096,ram_available_mib=1024", (NOW,))

    def publish(self, machines, **kw):
        return observations.publish(self.db, {"url": "https://fleet.example.test", "machines": machines},
                                    NOW, 45, **kw)

    def test_mapping_errors(self):
        cases = [({}, "map at least one"), ([], "map at least one"),
                 ({"m1": "bad id with spaces"}, "invalid FleetHub resource ID"),
                 ({"m1": 7}, "invalid FleetHub resource ID"),
                 ({"m1": "r:1", "m2": "r:1"}, "one cipool machine"),
                 ({"ghost": "r:9"}, "unknown cipool machine")]
        for machines, message in cases:
            with self.subTest(machines=machines), self.assertRaisesRegex(ValueError, message):
                self.publish(machines)

    def test_endpoint_rejects_non_loopback_http_and_other_schemes(self):
        self.assertEqual(observations.endpoint("http://127.0.0.1:8080/"), "http://127.0.0.1:8080/api/observations")
        self.assertEqual(observations.endpoint("http://localhost"), "http://localhost/api/observations")
        for url in ("http://192.0.2.10", "ftp://fleet.example.test", "https://fleet.example.test:99999",
                    "https://u:p@fleet.example.test", "https://fleet.example.test/?q=1", None):
            with self.subTest(url=url), self.assertRaises(ValueError):
                observations.endpoint(url)

    def test_inconsistent_memory_is_skipped(self):
        self.db.x("UPDATE machines SET ram_available_mib=9999 WHERE name='m2'")
        self.assertEqual(self.publish({"m1": "r:1", "m2": "r:2"}), ([None], 1))

    def test_invalid_key_rejected_before_any_request(self):
        opener = FakeOpener([])
        for key in ("", "has space", "tab\t", "é"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "credential"):
                self.publish({"m1": "r:1"}, key=key, opener=opener)
        self.assertEqual(opener.requests, [])

    def test_network_errors_map_to_zero_and_http_errors_to_code(self):
        http_error = urllib.error.HTTPError("https://fleet.example.test", 503, "busy", {}, None)
        opener = FakeOpener([OSError("refused"), http_error])
        statuses, skipped = self.publish({"m1": "r:1", "m2": "r:2"}, key="synthetic-key", opener=opener)
        self.assertEqual((statuses, skipped), ([0, 503], 0))
        request, timeout = opener.requests[0]
        self.assertEqual(timeout, 10)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, "https://fleet.example.test/api/observations")
        self.assertEqual(request.headers["Authorization"], "Bearer synthetic-key")
        body = json.loads(request.data)
        self.assertEqual(body["resourceId"], "r:1")
        self.assertEqual(body["facts"]["metrics"]["memoryUsedBytes"], 3072 * 1024 * 1024)
        self.assertTrue(request.headers["Idempotency-key"].startswith("cipool:"))

    def test_value_error_from_opener_maps_to_zero(self):
        opener = FakeOpener([ValueError("bad url"), 201])
        self.assertEqual(self.publish({"m1": "r:1", "m2": "r:2"}, key="k", opener=opener), ([0, 201], 0))


if __name__ == "__main__":
    unittest.main()
