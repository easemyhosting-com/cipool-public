import unittest

from cipool import telemetry
from cipool.telemetry import safe_route


class TelemetryRoutes(unittest.TestCase):
    def test_known_routes_are_normalized_without_query_strings(self):
        self.assertEqual(safe_route("/api/state?owner=private"), "/api/state")
        self.assertEqual(safe_route("/api/discover?token=secret"), "/api/discover")

    def test_unknown_paths_do_not_become_metric_labels(self):
        self.assertEqual(safe_route("/api/users/machine"), "/api/{other}")
        self.assertEqual(safe_route("/api/anything/private-account"), "/api/{other}")
        self.assertEqual(safe_route("/path/private-account"), "{other}")

    def test_observe_uses_500_when_a_handler_sends_no_response(self):
        class Handler:
            path = "/api/state"
            _response_status = 201

        telemetry.observe(Handler(), "GET", lambda: None)
        samples = [sample for metric in telemetry.REQUESTS.collect() for sample in metric.samples]
        sample = next(
            sample for sample in samples
            if sample.name == "cipool_http_requests_total"
            and sample.labels == {"method": "GET", "route": "/api/state", "status": "500"}
        )
        self.assertGreaterEqual(sample.value, 1)


if __name__ == "__main__":
    unittest.main()
