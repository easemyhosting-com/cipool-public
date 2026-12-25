"""Live CPU and memory use of runners and of the nodes they run on, for Kubernetes workers (docs/SIZING.md).

Off unless `[kubernetes_usage.<worker>]` names a source. Reading never changes placement: the figures are shown on the
Workers page and kept as each runner's highest working memory for sizing.

Sources, by the least access each needs:
    pods = "metrics-server"   pods.metrics.k8s.io in the runner namespace (Role: get, list). K3s ships metrics-server.
    pods = "prometheus"       cAdvisor series from a read-only Prometheus query URL. No Kubernetes right.
    node = "metrics-server"   nodes.metrics.k8s.io and the Node objects the runner pods run on (ClusterRole: get).
    node = "prometheus"       node-exporter series from the same query URL. No Kubernetes right.

A figure that could not be read is absent, never zero.
"""
import http.client, json, math, os, re, time, urllib.parse, urllib.request

POD_SOURCES = ("", "metrics-server", "prometheus")
NODE_SOURCES = ("", "metrics-server", "prometheus")
KEYS = {"pods", "node", "prometheus_url", "prometheus_token_env"}
ENV_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
CPU_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)(n|u|m|)")
MEMORY_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)(Ki|Mi|Gi|Ti|k|M|G|T|)")
MEMORY_UNITS = {"": 1, "Ki": 1024, "Mi": 1024 ** 2, "Gi": 1024 ** 3, "Ti": 1024 ** 4, "k": 1000, "M": 1000 ** 2,
                "G": 1000 ** 3, "T": 1000 ** 4}
CPU_UNITS = {"n": 1e-9, "u": 1e-6, "m": 1e-3, "": 1}
MIB = 1024 * 1024
PROMETHEUS_TIMEOUT_S = 5
READ_S = 15  # for everything one probe reads here: a slow source must not hold up the pool's probes
MAX_RESPONSE = 4 * 1024 * 1024
NODE_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")


def settings(cfg, name):
    """The validated [kubernetes_usage.<name>] table: {"pods", "node", "prometheus_url", "prometheus_token_env"}.
    Raises ValueError."""
    section = (cfg or {}).get("kubernetes_usage") or {}
    if not isinstance(section, dict):
        raise ValueError("kubernetes_usage must be a table of worker tables")
    spec = section.get(name) or {}
    if not isinstance(spec, dict) or set(spec) - KEYS:
        raise ValueError(f"kubernetes_usage.{name} may set only: {', '.join(sorted(KEYS))}")
    pods, node = spec.get("pods", ""), spec.get("node", "")
    if pods not in POD_SOURCES:
        raise ValueError(f"kubernetes_usage.{name}.pods must be metrics-server, prometheus or empty")
    if node not in NODE_SOURCES:
        raise ValueError(f"kubernetes_usage.{name}.node must be metrics-server, prometheus or empty")
    url = spec.get("prometheus_url", "")
    if url:
        parsed = urllib.parse.urlsplit(url) if isinstance(url, str) else None
        if (not parsed or parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.query
                or parsed.fragment or parsed.username or parsed.password):
            raise ValueError(f"kubernetes_usage.{name}.prometheus_url must be an http or https URL without "
                             "credentials, query or fragment")
    if "prometheus" in (pods, node) and not url:
        raise ValueError(f"kubernetes_usage.{name}.prometheus_url is needed for a prometheus source")
    token_env = spec.get("prometheus_token_env", "")
    if token_env and (not isinstance(token_env, str) or not ENV_RE.fullmatch(token_env)):
        raise ValueError(f"kubernetes_usage.{name}.prometheus_token_env must name an environment variable")
    if token_env and url and parsed.scheme != "https" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError(f"kubernetes_usage.{name}.prometheus_url must use https when a token is sent")
    return {"pods": pods, "node": node, "prometheus_url": (url or "").rstrip("/"), "prometheus_token_env": token_env}


def validate(cfg, workers):
    section = (cfg or {}).get("kubernetes_usage") or {}
    if not isinstance(section, dict):
        raise ValueError("kubernetes_usage must be a table of worker tables")
    for name in section:
        if name not in workers:
            raise ValueError(f"kubernetes_usage.{name} names no configured Kubernetes worker")
        settings(cfg, name)


def cpu_cores(quantity):
    """A Kubernetes CPU quantity ("250m", "12345678n", "2") as cores, or None."""
    match = CPU_RE.fullmatch(quantity) if isinstance(quantity, str) else None
    return round(float(match[1]) * CPU_UNITS[match[2]], 9) if match else None


def memory_mib(quantity):
    """A Kubernetes memory quantity ("123456Ki", "1Gi", "1048576") as whole MiB, or None."""
    match = MEMORY_RE.fullmatch(quantity) if isinstance(quantity, str) else None
    return int(float(match[1]) * MEMORY_UNITS[match[2]] // MIB) if match else None


def _table(value):
    return value if isinstance(value, dict) else {}


def pod_metrics(document, names):
    """{pod: {"memory_mib", "cpu"}} from a PodMetricsList, for the named pods only. Containers are summed; a pod with an
    unreadable container figure leaves that figure out."""
    out = {}
    items = _table(document).get("items")
    for item in items if isinstance(items, list) else ():
        name = _table(_table(item).get("metadata")).get("name")
        containers = _table(item).get("containers")
        if not isinstance(name, str) or name not in names or not isinstance(containers, list) or not containers:
            continue
        usage = [_table(_table(c).get("usage")) for c in containers]
        memory = [memory_mib(u.get("memory")) for u in usage]
        cpu = [cpu_cores(u.get("cpu")) for u in usage]
        out[name] = {"memory_mib": None if None in memory else sum(memory),
                     "cpu": None if None in cpu else round(sum(cpu), 3)}
    return out


def node_figures(metrics, node):
    """{"cpu_used", "cpu_total", "memory_used_mib", "memory_total_mib"} from a NodeMetrics and a Node object. A figure
    that is missing is None."""
    usage = (metrics or {}).get("usage") if isinstance(metrics, dict) else None
    status = (node or {}).get("status") if isinstance(node, dict) else None
    capacity = (status or {}).get("allocatable") or (status or {}).get("capacity") if isinstance(status, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    capacity = capacity if isinstance(capacity, dict) else {}
    used_cpu = cpu_cores(usage.get("cpu"))
    return {"cpu_used": None if used_cpu is None else round(used_cpu, 2), "cpu_total": cpu_cores(capacity.get("cpu")),
            "memory_used_mib": memory_mib(usage.get("memory")), "memory_total_mib": memory_mib(capacity.get("memory"))}


# No machine has more: a figure past these is a broken source, and too large for the database or for JSON.
MOST = {"memory": 2 ** 40, "cpu": 2 ** 20}


def plausible(figures):
    """The same figures, with each one that is not a finite number from 0 to MOST as None."""
    def check(key, value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return value if 0 <= value <= MOST["cpu" if key.startswith("cpu") else "memory"] else None  # NaN compares false
    return {key: check(key, value) for key, value in figures.items()}


class Budget:
    """The time one probe may spend on live figures, shared by all its calls."""

    def __init__(self, seconds=READ_S, clock=time.monotonic):
        self.clock, self.end = clock, clock() + seconds

    def left(self, most):
        """Seconds the next call may take, at most `most`. Raises TimeoutError once the time is used up."""
        seconds = self.end - self.clock()
        if seconds <= 0:
            raise TimeoutError("no time left for live figures")
        return min(most, seconds)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Fails on a redirect: urllib would send the bearer token on to wherever it points."""

    def redirect_request(self, *_args):
        return None


class Prometheus:
    """A read-only client for the instant query API (GET /api/v1/query). Also works through Grafana's data source
    proxy URL. The bearer token, when used, is read from the named environment variable, never from the config."""

    def __init__(self, url, token_env="", opener=None, budget=None):
        self.url, self.token_env, self.budget = url, token_env, budget or Budget()
        self.opener = opener or urllib.request.build_opener(_NoRedirect).open

    def query(self, promql):
        """[(labels, value)] for an instant vector. Raises RuntimeError on any failure."""
        request = urllib.request.Request(f"{self.url}/api/v1/query?{urllib.parse.urlencode({'query': promql})}")
        token = os.environ.get(self.token_env) if self.token_env else None
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        try:
            with self.opener(request, timeout=self.budget.left(PROMETHEUS_TIMEOUT_S)) as response:
                raw = b""
                while len(raw) <= MAX_RESPONSE and (chunk := response.read1(65536)):
                    raw += chunk
                    self.budget.left(PROMETHEUS_TIMEOUT_S)  # a body that trickles in must not outlast the budget
                body = json.loads(raw[:MAX_RESPONSE])
        except (OSError, ValueError, http.client.HTTPException) as error:  # the last: a reply that is cut off or not HTTP
            raise RuntimeError("Prometheus query failed") from error
        data = body.get("data") if isinstance(body, dict) and body.get("status") == "success" else None
        if not isinstance(data, dict) or data.get("resultType") != "vector" or not isinstance(data.get("result"), list):
            raise RuntimeError("Prometheus query failed")
        out = []
        for row in data["result"]:
            try:
                value = float(row["value"][1])
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            if math.isfinite(value) and isinstance(row.get("metric"), dict):
                out.append((row["metric"], value))
        return out

    def pods(self, namespace, names):
        """{pod: {"memory_mib", "cpu"}} from cAdvisor's working set and CPU rate, for the named pods only."""
        selector = f'namespace="{namespace}",container!="",container!="POD",pod=~"cipool-.*"'
        memory = self.query(f"sum by (pod) (container_memory_working_set_bytes{{{selector}}})")
        cpu = self.query(f"sum by (pod) (rate(container_cpu_usage_seconds_total{{{selector}}}[2m]))")
        out = {}
        for labels, value in memory:
            if labels.get("pod") in names:
                out.setdefault(labels["pod"], {"memory_mib": None, "cpu": None})["memory_mib"] = int(value // MIB)
        for labels, value in cpu:
            if labels.get("pod") in names:
                out.setdefault(labels["pod"], {"memory_mib": None, "cpu": None})["cpu"] = round(value, 3)
        return out

    def node(self, name):
        """One node's figures from node-exporter, matched by its nodename through node_uname_info."""
        if not NODE_NAME_RE.fullmatch(name):
            raise RuntimeError("bad node name")
        join = f'* on (instance) group_left (nodename) node_uname_info{{nodename="{name}"}}'

        def one(promql):
            rows = self.query(promql)
            return rows[0][1] if len(rows) == 1 else None
        total = one(f"node_memory_MemTotal_bytes {join}")
        available = one(f"node_memory_MemAvailable_bytes {join}")
        cores = one(f'count by (nodename) (node_cpu_seconds_total{{mode="idle"}} {join})')
        idle = one(f'sum by (nodename) (rate(node_cpu_seconds_total{{mode="idle"}}[2m]) {join})')
        return {"cpu_used": None if cores is None or idle is None else round(max(0.0, cores - idle), 2),
                "cpu_total": cores,
                "memory_used_mib": None if total is None or available is None else int(max(0.0, total - available) // MIB),
                "memory_total_mib": None if total is None else int(total // MIB)}
