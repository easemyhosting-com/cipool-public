import http.server
import json
import threading
import unittest

from cipool import observations
from test_cipool import NOW, add_machine, make_engine


class Observations(unittest.TestCase):
    def setUp(self):
        self.engine, self.db, _, _ = make_engine(live=False)
        self.addCleanup(self.db._mem.close)
        add_machine(self.db, "private-host")
        add_machine(self.db, "stale-host")
        self.db.x("""UPDATE machines SET capacity_checked_at=?,ram_total_mib=4096,
                     ram_available_mib=1024 WHERE name='private-host'""", (NOW,))
        self.config = {"url": "https://fleet.example.test", "machines": {
            "private-host": "resource:1", "stale-host": "resource:2",
        }}

    def test_preview_and_skip_stale_or_offline(self):
        self.assertEqual(observations.publish(self.db, self.config, NOW, 45), ([None], 1))
        self.assertEqual(observations.publish(self.db, self.config, NOW + 46, 45), ([], 2))
        self.db.x("UPDATE machines SET online=0")
        self.assertEqual(observations.publish(self.db, self.config, NOW, 45), ([], 2))

    def test_url_and_mapping_validation(self):
        for url in ("http://fleet.example.test", "https://user@fleet.example.test", "file:///tmp/example",
                    "https://fleet.example.test?query=yes", "https://fleet.example.test:65536"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                observations.endpoint(url)
        config = {**self.config, "machines": {"missing": "resource:3"}}
        with self.assertRaisesRegex(ValueError, "unknown cipool machine"):
            observations.publish(self.db, config, NOW, 45)

    def test_loopback_contract_idempotency_and_redirect_refusal(self):
        requests = []

        class Reporter(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                requests.append((self.path, self.headers["Idempotency-Key"], json.loads(body)))
                if self.path.startswith("/redirect"):
                    self.send_response(307)
                    self.send_header("Location", "/should-not-follow")
                else:
                    self.send_response(201 if len(requests) == 1 else 200)
                self.end_headers()

        with http.server.HTTPServer(("127.0.0.1", 0), Reporter) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                config = {**self.config, "url": f"http://127.0.0.1:{server.server_port}"}
                for expected in (201, 200):
                    self.assertEqual(observations.publish(self.db, config, NOW, 45, key="fixture"), ([expected], 1))
                redirect = {**config, "url": config["url"] + "/redirect"}
                self.assertEqual(observations.publish(self.db, redirect, NOW, 45, key="fixture"), ([307], 1))
            finally:
                server.shutdown()
                thread.join()

        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[0], requests[1])
        route, _, report = requests[0]
        self.assertEqual(route, "/api/observations")
        self.assertEqual(set(report), {"resourceId", "source", "observedAt", "expiresAt", "facts"})
        self.assertEqual(report["resourceId"], "resource:1")
        self.assertEqual(report["facts"], {"metrics": {"memoryUsedBytes": 3072 * 1024 * 1024}})
