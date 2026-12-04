"""SIMULATED: telemetry configuration, error spans and a real loopback Prometheus scrape. No OTLP collector."""
import os, unittest, urllib.request
from unittest.mock import MagicMock, patch

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from cipool import telemetry


def sample(method, route, status):
    for metric in telemetry.REQUESTS.collect():
        for s in metric.samples:
            if s.name == "cipool_http_requests_total" and s.labels == {
                    "method": method, "route": route, "status": status}:
                return s.value
    return 0


class Fresh(unittest.TestCase):
    """Reset the configure-once globals around each test."""

    def setUp(self):
        saved = (telemetry._configured, telemetry._metrics_server)
        telemetry._configured, telemetry._metrics_server = False, None

        def restore():
            telemetry._configured, telemetry._metrics_server = saved

        self.addCleanup(restore)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT",
                    "CIPOOL_METRICS_PORT", "CIPOOL_METRICS_BIND"):
            os.environ.pop(key, None)


class Configure(Fresh):
    def test_defaults_configure_once_without_exporters(self):
        with patch.object(telemetry, "start_http_server") as start, \
                patch.object(telemetry.trace, "set_tracer_provider") as set_provider:
            tracer, metrics = telemetry.configure()
            again = telemetry.configure()
        self.assertIsNone(metrics)
        self.assertIsNotNone(tracer)
        self.assertIsNone(again[1])
        start.assert_not_called()
        set_provider.assert_not_called()

    def test_otlp_endpoint_installs_provider(self):
        for key in ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT"):
            telemetry._configured = False
            os.environ.pop("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", None)
            os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
            os.environ[key] = "http://127.0.0.1:9/v1/traces"
            with patch.object(telemetry, "OTLPSpanExporter") as exporter, \
                    patch.object(telemetry, "BatchSpanProcessor") as processor, \
                    patch.object(telemetry.trace, "set_tracer_provider") as set_provider:
                telemetry.configure()
            exporter.assert_called_once_with()
            processor.assert_called_once_with(exporter.return_value)
            provider = set_provider.call_args.args[0]
            self.assertIsInstance(provider, TracerProvider)
            self.assertEqual(provider.resource.attributes["service.name"], "cipool")

    def test_invalid_metrics_port(self):
        for raw in ("0", "65536", "-1"):
            telemetry._configured = False
            os.environ["CIPOOL_METRICS_PORT"] = raw
            with self.assertRaisesRegex(ValueError, "between 1 and 65535"):
                telemetry.configure()
            self.assertFalse(telemetry._configured)
        os.environ["CIPOOL_METRICS_PORT"] = "abc"
        with self.assertRaises(ValueError):
            telemetry.configure()

    def test_metrics_bind_defaults_to_loopback(self):
        os.environ["CIPOOL_METRICS_PORT"] = "9464"
        fake = MagicMock()
        with patch.object(telemetry, "start_http_server", return_value=(fake, MagicMock())) as start:
            _, metrics = telemetry.configure()
        start.assert_called_once_with(9464, addr="127.0.0.1")
        self.assertIs(metrics, fake)

    def test_real_metrics_endpoint_serves_request_counters(self):
        os.environ.update(CIPOOL_METRICS_PORT="9464", CIPOOL_METRICS_BIND="127.0.0.1")
        start = telemetry.start_http_server
        # Let the OS pick a free port at bind time, so no other process can take it first.
        with patch.object(telemetry, "start_http_server", side_effect=lambda _port, addr: start(0, addr=addr)):
            _, metrics = telemetry.configure()
        self.addCleanup(metrics.server_close)
        self.addCleanup(metrics.shutdown)
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # ignore any developer proxy
        series = 'cipool_http_requests_total{method="GET",route="/healthz",status="200"}'

        def scrape():
            with direct.open(f"http://127.0.0.1:{metrics.server_port}/metrics", timeout=5) as r:
                self.assertEqual(r.status, 200)
                body = r.read().decode()
            counts = [float(line.rsplit(" ", 1)[1]) for line in body.splitlines() if line.startswith(series + " ")]
            return body, counts[0] if counts else 0.0

        class Handler:
            path = "/healthz?probe=1"

            def run(self):
                self._response_status = 200

        _, before = scrape()
        handler = Handler()
        telemetry.observe(handler, "GET", handler.run)
        body, after = scrape()
        self.assertEqual(after, before + 1)
        self.assertIn('cipool_http_request_duration_seconds_bucket{le="0.005",method="GET",route="/healthz"}', body)
        self.assertNotIn("probe", body)


class Observe(Fresh):
    def setUp(self):
        super().setUp()
        self.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        tracer = provider.get_tracer("test")
        p = patch.object(telemetry, "configure", return_value=(tracer, None))
        p.start()
        self.addCleanup(p.stop)

    def test_exception_records_error_and_500(self):
        class Handler:
            path = "/api/repo?id=secret"

        before = sample("POST", "/api/repo", "500")

        def boom():
            raise KeyError("private-detail")

        with self.assertRaises(KeyError):
            telemetry.observe(Handler(), "POST", boom)
        self.assertEqual(sample("POST", "/api/repo", "500"), before + 1)
        span, = self.exporter.get_finished_spans()
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(span.attributes["http.route"], "/api/repo")
        self.assertEqual(span.attributes["http.response.status_code"], 500)
        event, = span.events
        self.assertEqual(event.name, "http.server.request.error")
        self.assertEqual(dict(event.attributes), {"exception.type": "KeyError"})
        self.assertNotIn("private-detail", str(span.to_json()))

    def test_exception_after_response_keeps_status(self):
        class Handler:
            path = "/next/x.js"

        h = Handler()

        def late():
            h._response_status = 200
            raise BrokenPipeError

        with self.assertRaises(BrokenPipeError):
            telemetry.observe(h, "GET", late)
        span, = self.exporter.get_finished_spans()
        self.assertEqual(span.attributes["http.response.status_code"], 200)
        self.assertEqual(span.attributes["http.route"], "/next/{asset}")

    def test_success_and_client_error_spans_are_not_errors(self):
        for status in (200, 404):
            class Handler:
                path = "/api/state"

            h = Handler()
            telemetry.observe(h, "GET", lambda: setattr(h, "_response_status", status))
        spans = self.exporter.get_finished_spans()
        self.assertEqual([s.attributes["http.response.status_code"] for s in spans], [200, 404])
        self.assertTrue(all(s.status.status_code == StatusCode.UNSET for s in spans))
        self.assertEqual(spans[0].attributes["http.request.method"], "GET")

    def test_upstream_503_marks_span_error(self):
        class Handler:
            path = "/healthz"

        h = Handler()
        telemetry.observe(h, "GET", lambda: setattr(h, "_response_status", 503))
        span, = self.exporter.get_finished_spans()
        self.assertEqual(span.status.status_code, StatusCode.ERROR)


class Routes(unittest.TestCase):
    def test_route_table(self):
        cases = {
            "/": "/", "/index.html?x=1": "/", "/healthz": "/healthz",
            "/github/app/callback?code=c": "/github/app/callback",
            "/api/v1/onboarding": "/api/v1/onboarding", "/api/v1/repo": "/api/v1/repo",
            "/api/v1/": "/api/{other}", "/next": "/next/{asset}", "/nextx": "{other}",
            "/api/": "/api/{other}", "": "{other}",
        }
        for path, route in cases.items():
            self.assertEqual(telemetry.safe_route(path), route, path)


if __name__ == "__main__":
    unittest.main()
