"""Low-cardinality HTTP metrics and optional OTLP request tracing."""
import os
import threading
import time

from prometheus_client import Counter, Gauge, Histogram, start_http_server
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import Status, StatusCode
from opentelemetry.sdk.trace.export import BatchSpanProcessor


REQUESTS = Counter(
    "cipool_http_requests_total",
    "HTTP requests handled by the CIPool control plane",
    ("method", "route", "status"),
)
REQUEST_DURATION = Histogram(
    "cipool_http_request_duration_seconds",
    "HTTP request duration in seconds",
    ("method", "route"),
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
# Router slow-scan signals. No account or repository labels: the metrics listener carries no account data.
LEDGER_SYNC_DURATION = Histogram(
    "cipool_router_ledger_sync_seconds",
    "Time one account's usage-ledger sync took in a router cycle",
    buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1200, 1800),
)
LEDGER_SYNC_SLOW = Counter(
    "cipool_router_ledger_sync_slow_total",
    "Ledger syncs that took longer than the router's write window",
)
ROUTER_WRITE_WINDOW = Gauge(
    "cipool_router_write_window_seconds",
    "Seconds after a router cycle starts during which it may start CI_RUNNER writes",
)
SLOW_SYNC_ACCOUNTS = Gauge(
    "cipool_router_slow_sync_accounts",
    "Accounts whose last ledger sync took longer than the write window",
)
DEFERRED_WRITES = Gauge(
    "cipool_router_deferred_writes",
    "Repositories whose CI_RUNNER write the write deadline deferred to a later cycle",
)
# The controller's own cost. Process RSS and CPU time come from prometheus_client's default process collector
# (process_resident_memory_bytes, process_cpu_seconds_total); these add what it lacks.
LOOP_DURATION = Histogram(
    "cipool_loop_duration_seconds",
    "Wall-clock time of one service loop cycle",
    ("loop",),
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600),
)
LOOP_CPU = Histogram(
    "cipool_loop_cpu_seconds",
    "CPU time the loop's thread used in one cycle",
    ("loop",),
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)
CONTROLLER_PEAK_RSS = Gauge("cipool_controller_peak_rss_bytes", "Peak resident memory of the controller process")
CONTROLLER_THREADS = Gauge("cipool_controller_threads", "Python threads in the controller process")
CONTROLLER_DB_BYTES = Gauge("cipool_controller_db_bytes", "Size of the controller's SQLite file")
_lock = threading.Lock()
_configured = False
_metrics_server = None


def configure():
    """Configure tracing once; metrics stay off unless a metrics port is set."""
    global _configured, _metrics_server
    with _lock:
        if _configured:
            return trace.get_tracer("cipool.http"), _metrics_server

        if os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
            provider = TracerProvider(resource=Resource.create({"service.name": "cipool"}))
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
            trace.set_tracer_provider(provider)

        raw_port = os.environ.get("CIPOOL_METRICS_PORT")
        if raw_port:
            port = int(raw_port)
            if not 1 <= port <= 65535:
                raise ValueError("CIPOOL_METRICS_PORT must be between 1 and 65535")
            bind = os.environ.get("CIPOOL_METRICS_BIND", "127.0.0.1")
            _metrics_server, _metrics_thread = start_http_server(port, addr=bind)
        _configured = True
        return trace.get_tracer("cipool.http"), _metrics_server


def observe(handler, method, request_handler):
    """Record an HTTP request without storing raw paths, queries, headers or bodies."""
    handler._response_status = None
    tracer, _server = configure()
    route = safe_route(handler.path)
    started = time.perf_counter()
    with tracer.start_as_current_span(
        "http.server.request",
        kind=trace.SpanKind.SERVER,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        span.set_attribute("http.request.method", method)
        span.set_attribute("http.route", route)
        try:
            request_handler()
        except Exception as exc:
            span.add_event(
                "http.server.request.error",
                {"exception.type": type(exc).__name__},
            )
            span.set_status(Status(StatusCode.ERROR))
            raise
        finally:
            status = getattr(handler, "_response_status", None)
            if status is None:
                status = 500
            elapsed = time.perf_counter() - started
            span.set_attribute("http.response.status_code", status)
            if status >= 500:
                span.set_status(Status(StatusCode.ERROR))
            REQUESTS.labels(method=method, route=route, status=str(status)).inc()
            REQUEST_DURATION.labels(method=method, route=route).observe(elapsed)


def safe_route(path):
    """Map requests to fixed route names, avoiding user supplied IDs in telemetry."""
    path_only = path.partition("?")[0]
    if path_only in ("/", "/index.html"):
        return "/"
    if path_only == "/healthz":
        return path_only
    allowed = {
        "/api/state", "/api/repo", "/api/machine", "/api/owner", "/api/mode",
        "/api/discover", "/api/router", "/api/alert-resolve", "/api/priority", "/api/queue-rule",
        "/api/check-machine", "/api/add-worker", "/api/github-app", "/api/github-billing",
        "/api/worker-bootstrap", "/api/recommendations", "/api/tailscale-connect",
        "/github/app/callback", "/api/v1/integrations", "/api/v1/onboarding", "/api/v1/router-preview",
        "/api/v1/collaborator-invitations",
    }
    if path_only in allowed:
        return path_only
    if path_only.startswith("/api/v1/"):
        v0 = "/api/" + path_only[len("/api/v1/"):]
        return "/api/v1/" + v0[len("/api/"):] if v0 in allowed else "/api/{other}"
    if path_only == "/":
        return "/"
    if path_only.startswith("/_next/"):
        return "/_next/{asset}"
    if path_only == "/next" or path_only.startswith("/next/"):
        return "/next/{asset}"
    if path_only.startswith("/api/"):
        return "/api/{other}"
    return "{other}"
