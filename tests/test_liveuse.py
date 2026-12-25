"""SIMULATED: live use of Kubernetes runner pods and nodes. The kubectl and Prometheus answers are recorded from a
throwaway k3d cluster (K3s v1.36, metrics-server, node-exporter 1.8, Prometheus 2.53) with synthetic names; no call
here reaches a cluster."""
import http.client, http.server, io, json, threading, unittest
from unittest import mock

from cipool import kubernetes as k8s, liveuse
from test_cipool import NOW, make_engine
from test_kubernetes_backend import POD, Recorder, backend, res

# Recorded: one runner pod holding 64 MiB of /dev/shm and spinning on a 500m CPU limit.
POD_METRICS = {"apiVersion": "v1", "kind": "List", "items": [{
    "apiVersion": "metrics.k8s.io/v1beta1", "kind": "PodMetrics", "window": "14.215s",
    "metadata": {"name": POD, "namespace": "cipool-runners",
                 "labels": {"cipool": "1", "cipool.worker": "cluster-a", "cipool.runner": POD}},
    "containers": [{"name": "runner", "usage": {"cpu": "499800u", "memory": "66020Ki"}}]}]}
NODE_METRICS = {"kind": "NodeMetrics", "metadata": {"name": "node-a"}, "window": "20.023s",
                "usage": {"cpu": "576958897n", "memory": "987336Ki"}}
NODE = {"kind": "Node", "metadata": {"name": "node-a"},
        "status": {"allocatable": {"cpu": "5", "memory": "9131900Ki"}, "capacity": {"cpu": "5", "memory": "9131900Ki"}}}
POD_LIST = {"items": [{"metadata": {"name": POD, "labels": {"cipool": "1", "cipool.worker": "cluster-a",
                                                             "cipool.runner": POD}},
                       "spec": {"nodeName": "node-a"}, "status": {"phase": "Running"}}]}


class Quantities(unittest.TestCase):
    def test_cpu_and_memory_quantities(self):
        self.assertEqual([liveuse.cpu_cores(q) for q in ("499800u", "576958897n", "250m", "2", "1.5")],
                         [0.4998, 0.576958897, 0.25, 2.0, 1.5])
        self.assertEqual([liveuse.memory_mib(q) for q in ("66020Ki", "1Gi", "1048576", "2M")], [64, 1024, 1, 1])
        for bad in ("", "1x", "-1", None, 5, "1 Gi"):
            self.assertIsNone(liveuse.cpu_cores(bad))
            self.assertIsNone(liveuse.memory_mib(bad))

    def test_pod_metrics_only_for_named_pods_and_unreadable_is_missing(self):
        self.assertEqual(liveuse.pod_metrics(POD_METRICS, {POD}), {POD: {"memory_mib": 64, "cpu": 0.5}})
        self.assertEqual(liveuse.pod_metrics(POD_METRICS, {"cipool-other"}), {})
        broken = json.loads(json.dumps(POD_METRICS))
        broken["items"][0]["containers"].append({"name": "x", "usage": {"cpu": "bad"}})
        self.assertEqual(liveuse.pod_metrics(broken, {POD}), {POD: {"memory_mib": None, "cpu": None}})
        self.assertEqual(liveuse.pod_metrics({"items": "x"}, {POD}), {})
        for odd in ("x", {"metadata": "x"}, {"metadata": {"name": ["x"]}, "containers": [{}]}):
            self.assertEqual(liveuse.pod_metrics({"items": [odd]}, {POD}), {})
        self.assertEqual(liveuse.pod_metrics({"items": [{"metadata": {"name": POD}, "containers": ["x", {"usage": "x"}]}]},
                                             {POD}), {POD: {"memory_mib": None, "cpu": None}})

    def test_node_figures(self):
        self.assertEqual(liveuse.node_figures(NODE_METRICS, NODE),
                         {"cpu_used": 0.58, "cpu_total": 5.0, "memory_used_mib": 964, "memory_total_mib": 8917})
        self.assertEqual(liveuse.node_figures(NODE_METRICS, None)["memory_total_mib"], None)


class Settings(unittest.TestCase):
    def test_off_by_default_and_checked(self):
        self.assertEqual(liveuse.settings({}, "cluster-a")["pods"], "")
        ok = {"kubernetes_usage": {"cluster-a": {"pods": "metrics-server", "node": "prometheus",
                                                 "prometheus_url": "https://prometheus.example.test/",
                                                 "prometheus_token_env": "PROM_TOKEN"}}}
        self.assertEqual(liveuse.settings(ok, "cluster-a")["prometheus_url"], "https://prometheus.example.test")
        liveuse.validate(ok, {"cluster-a": {}})
        for bad in ({"pods": "kubelet"}, {"node": "summary"}, {"node": "prometheus"}, {"other": 1},
                    {"pods": "prometheus", "prometheus_url": "ftp://x"},
                    {"pods": "prometheus", "prometheus_url": "https://user:pw@x"},
                    {"pods": "prometheus", "prometheus_url": "https://x/?q=1"},
                    {"pods": "prometheus", "prometheus_url": "http://prometheus.example.test", "prometheus_token_env": "T"},
                    {"prometheus_token_env": "lower"}):
            with self.assertRaises(ValueError, msg=bad):
                liveuse.settings({"kubernetes_usage": {"cluster-a": bad}}, "cluster-a")
        with self.assertRaisesRegex(ValueError, "names no configured"):
            liveuse.validate({"kubernetes_usage": {"other": {}}}, {"cluster-a": {}})


class Backend(unittest.TestCase):
    def test_pod_usage_reads_the_runner_namespace_only(self):
        run = Recorder(res(0, json.dumps(POD_METRICS)))
        self.assertEqual(backend(run).pod_usage({POD}), {POD: {"memory_mib": 64, "cpu": 0.5}})
        cmd = run.calls[0][0]
        self.assertIn("pods.metrics.k8s.io", cmd)
        self.assertEqual(cmd[cmd.index("--namespace") + 1], "cipool-runners")
        self.assertNotIn("--all-namespaces", cmd)

    def test_refused_or_broken_answers_raise(self):
        for answer in (res(1, "", "Forbidden"), res(0, "not json")):
            with self.assertRaises(RuntimeError):
                backend(Recorder(answer)).pod_usage({POD})

    def test_node_usage_reads_only_the_named_node(self):
        run = Recorder(res(0, json.dumps(NODE_METRICS)), res(0, json.dumps(NODE)))
        self.assertEqual(backend(run).node_usage("node-a")["memory_total_mib"], 8917)
        self.assertEqual([c[0][-5:-3] for c in run.calls], [["nodes.metrics.k8s.io", "node-a"], ["node", "node-a"]])
        with self.assertRaises(RuntimeError):
            backend(Recorder()).node_usage("Bad Node")

    def test_list_remembers_where_each_pod_runs(self):
        b = backend(Recorder(res(0, json.dumps(POD_LIST))))
        self.assertEqual(b.list(), {POD})
        self.assertEqual(b.pod_nodes, {POD: "node-a"})

    def test_reading_pod_metrics_is_an_accepted_right(self):
        rules = [{"apiGroups": [""], "resources": ["pods"], "verbs": ["create", "get", "list", "watch", "delete"]},
                 {"apiGroups": [""], "resources": ["pods/attach"], "verbs": ["create"]},
                 {"apiGroups": ["metrics.k8s.io"], "resources": ["pods"], "verbs": ["get", "list"]}]
        self.assertEqual(k8s.access_problems(rules, False), [])
        rules[2]["verbs"].append("watch")
        self.assertEqual(k8s.access_problems(rules, False), ["metrics.k8s.io/pods: get,list,watch"])


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def prometheus_opener(answers, seen):
    def opener(request, timeout):
        seen.append(request)
        query = request.full_url.split("query=", 1)[1]
        for key, body in answers.items():
            if key in query:
                return FakeResponse(json.dumps(body).encode())
        return FakeResponse(json.dumps({"status": "success", "data": {"resultType": "vector", "result": []}}).encode())
    return opener


def vector(*rows):
    return {"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": labels, "value": [NOW, str(value)]} for labels, value in rows]}}


class PrometheusSource(unittest.TestCase):
    def test_node_from_node_exporter(self):
        # Recorded shape from node-exporter 1.8 behind Prometheus 2.53; values synthetic.
        answers = {"MemTotal": vector(({"nodename": "node-a"}, 9350000000)),
                   "MemAvailable": vector(({"nodename": "node-a"}, 3300000000)),
                   "count+by": vector(({"nodename": "node-a"}, 5)),
                   "rate%28node_cpu": vector(({"nodename": "node-a"}, 3.5))}
        seen = []
        with mock.patch.dict("os.environ", {"PROM_TOKEN": "t0ken"}):
            p = liveuse.Prometheus("https://prometheus.example.test", "PROM_TOKEN", prometheus_opener(answers, seen))
            self.assertEqual(p.node("node-a"), {"cpu_used": 1.5, "cpu_total": 5.0, "memory_used_mib": 5769,
                                                "memory_total_mib": 8916})
        self.assertEqual(seen[0].get_header("Authorization"), "Bearer t0ken")
        self.assertEqual(seen[0].get_method(), "GET")

    def test_missing_series_are_not_measured(self):
        p = liveuse.Prometheus("https://prometheus.example.test", opener=prometheus_opener({}, []))
        self.assertEqual(p.node("node-a"), {"cpu_used": None, "cpu_total": None, "memory_used_mib": None,
                                            "memory_total_mib": None})
        self.assertEqual(p.pods("cipool-runners", {POD}), {})

    def test_pods_from_cadvisor(self):
        answers = {"working_set": vector(({"pod": POD}, 67_000_000), ({"pod": "cipool-not-ours"}, 1)),
                   "cpu_usage": vector(({"pod": POD}, 0.4998))}
        p = liveuse.Prometheus("https://prometheus.example.test", opener=prometheus_opener(answers, []))
        self.assertEqual(p.pods("cipool-runners", {POD}), {POD: {"memory_mib": 63, "cpu": 0.5}})

    def test_a_redirect_fails_and_the_token_stays_with_the_configured_server(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.server.server_port, self.headers.get("Authorization")))
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{other.server_port}/api/v1/query?query=up")
                self.end_headers()

            def log_message(self, *_args):
                pass
        servers = [http.server.HTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
        first, other = servers
        for server in servers:
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        with mock.patch.dict("os.environ", {"PROM_TOKEN": "synthetic"}), self.assertRaises(RuntimeError):
            liveuse.Prometheus(f"http://127.0.0.1:{first.server_port}", "PROM_TOKEN").query("up")
        self.assertEqual(seen, [(first.server_port, "Bearer synthetic")])

    def test_a_body_that_trickles_in_stops_at_the_budget(self):
        clock = [0.0]

        class Trickle(FakeResponse):
            def read1(self, _size=-1):
                clock[0] += 4  # each read is within the socket timeout
                return b" "
        budget = liveuse.Budget(15, lambda: clock[0])
        with self.assertRaises(RuntimeError):
            liveuse.Prometheus("https://x.test", opener=lambda request, timeout: Trickle(b""), budget=budget).query("up")
        self.assertLessEqual(clock[0], 16)

    def test_node_memory_is_never_below_zero(self):
        answers = {"MemTotal": vector(({"nodename": "node-a"}, 1000 * 2**20)),
                   "MemAvailable": vector(({"nodename": "node-a"}, 1001 * 2**20))}  # read a moment apart
        node = liveuse.Prometheus("https://x.test", opener=prometheus_opener(answers, [])).node("node-a")
        self.assertEqual((node["memory_used_mib"], node["memory_total_mib"]), (0, 1000))

    def test_failures_raise(self):
        def broken(request, timeout):
            raise OSError("refused")
        with self.assertRaises(RuntimeError):
            liveuse.Prometheus("https://x.test", opener=broken).query("up")
        bad = prometheus_opener({"up": {"status": "error"}}, [])
        with self.assertRaises(RuntimeError):
            liveuse.Prometheus("https://x.test", opener=bad).query("up")


class Engine(unittest.TestCase):
    def setUp(self):
        self.e, self.db, _, _ = make_engine()
        self.addCleanup(self.db._mem.close)

    def probe(self, cfg, answers, opener=None, on_metrics=lambda timeout: None):
        """One Kubernetes worker probe with recorded kubectl answers, keyed by a word in the command."""
        self.e.cfg["kubernetes_workers"] = {"cluster-a": {"kubeconfig": "/etc/cipool/kubeconfig", "namespace":
                                                          "cipool-runners", "slots": 2}}
        self.e.kubernetes_workers = k8s.validate_workers(self.e.cfg["kubernetes_workers"])
        self.e.cfg["kubernetes_usage"] = cfg
        self.e.prometheus_opener = opener
        k8s.sync_workers(self.db, self.e.kubernetes_workers)
        self.db.x("UPDATE machines SET enabled=1 WHERE name='cluster-a'")
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES(?,?,?,?,?)",
                  (POD, "cluster-a", "alice/app", "busy", NOW - 60))
        calls = []

        def run(cmd, input=None, timeout=60):
            calls.append(cmd)
            text = " ".join(cmd)
            if "metrics" in text or "get node " in text:
                on_metrics(timeout)
            for key, answer in answers.items():
                if key in text:
                    return answer
            if "auth can-i" in text:
                return res(0, "yes")
            if "get pods" in text:
                return res(0, json.dumps(POD_LIST))
            return res(0, "{}")
        self.e.run = run
        self.e.reconcile_machines()
        return calls

    def usage(self):
        return self.e.snapshot()["machines"][0]["live_usage"]

    def test_off_reads_nothing_new(self):
        calls = self.probe({}, {})
        self.assertFalse([c for c in calls if "metrics" in " ".join(c)])
        self.assertIsNone(self.usage())

    def test_a_reading_goes_when_its_source_is_no_longer_named(self):
        self.probe({"cluster-a": {"pods": "metrics-server"}}, {"pods.metrics.k8s.io": res(0, json.dumps(POD_METRICS))})
        self.assertIsNotNone(self.usage())
        self.e.cfg["kubernetes_usage"] = {}
        self.e.reconcile_machines()
        self.assertIsNone(self.usage())

    def test_metrics_server_pods_are_kept_and_shown(self):
        self.probe({"cluster-a": {"pods": "metrics-server"}}, {"pods.metrics.k8s.io": res(0, json.dumps(POD_METRICS))})
        usage = self.usage()
        self.assertEqual(usage["runners"], {POD: {"memory_mib": 64, "cpu": 0.5}})
        self.assertEqual((usage["source"], usage["node"], usage["stale"]), ({"pods": "metrics-server", "node": ""},
                                                                            None, False))
        self.assertEqual(self.db.one("SELECT working_peak_mib FROM runners")["working_peak_mib"], 64)

    def test_refused_metrics_are_not_measured_and_say_why(self):
        self.probe({"cluster-a": {"pods": "metrics-server", "node": "metrics-server"}},
                   {"pods.metrics.k8s.io": res(1, "", "Forbidden"), "nodes.metrics.k8s.io": res(1, "", "Forbidden")})
        usage = self.usage()
        self.assertEqual((usage["runners"], usage["node"]), ({}, None))
        self.assertEqual(usage["errors"], ["runner pods could not be read", "node could not be read"])
        self.assertIsNone(self.db.one("SELECT working_peak_mib FROM runners")["working_peak_mib"])

    def test_node_from_metrics_server(self):
        self.probe({"cluster-a": {"node": "metrics-server"}},
                   {"nodes.metrics.k8s.io": res(0, json.dumps(NODE_METRICS)), "get node node-a": res(0, json.dumps(NODE))})
        self.assertEqual(self.usage()["node"], [{"name": "node-a", "cpu_used": 0.58, "cpu_total": 5.0,
                                                 "memory_used_mib": 964, "memory_total_mib": 8917}])

    def test_a_source_that_does_not_speak_http_leaves_the_pool_running(self):
        def opener(request, timeout):
            raise failure
        both = {"pods": "prometheus", "node": "prometheus", "prometheus_url": "https://prometheus.example.test"}
        for failure in (http.client.BadStatusLine("SSH-2.0"), http.client.IncompleteRead(b"{"), AttributeError("odd")):
            with self.subTest(failure):
                self.db.x("DELETE FROM runners")
                self.db.x("UPDATE machines SET probe_checked_at=NULL, live_usage=NULL")
                self.probe({"cluster-a": both}, {}, opener=opener)
                self.assertEqual(self.usage()["errors"], ["runner pods could not be read", "node could not be read"])
                self.assertIsNotNone(self.db.one("SELECT probe_checked_at FROM machines WHERE name='cluster-a'")
                                     ["probe_checked_at"])

    def test_an_impossible_figure_is_not_measured_and_leaves_the_pool_running(self):
        huge = json.loads(json.dumps(POD_METRICS))
        huge["items"][0]["containers"][0]["usage"] = {"cpu": "9" * 400, "memory": "9" * 20 + "Ti"}
        self.probe({"cluster-a": {"pods": "metrics-server"}}, {"pods.metrics.k8s.io": res(0, json.dumps(huge))})
        self.assertEqual(self.usage()["runners"], {POD: {"memory_mib": None, "cpu": None}})
        json.dumps(self.e.snapshot(), allow_nan=False)
        self.assertIsNone(self.db.one("SELECT working_peak_mib FROM runners")["working_peak_mib"])
        self.assertEqual(liveuse.plausible({"memory_mib": 1e30, "cpu": float("nan")}), {"memory_mib": None, "cpu": None})
        self.assertEqual(liveuse.plausible({"memory_used_mib": -4769, "memory_total_mib": 8916, "cpu_used": 0.5,
                                            "cpu_total": float("inf")}),
                         {"memory_used_mib": None, "memory_total_mib": 8916, "cpu_used": 0.5, "cpu_total": None})

    def test_a_stale_reading_is_marked(self):
        self.probe({"cluster-a": {"pods": "metrics-server"}}, {"pods.metrics.k8s.io": res(0, json.dumps(POD_METRICS))})
        self.e.now = lambda: NOW + 3600
        self.assertTrue(self.usage()["stale"])

    def slow(self, each):
        """A clock for the budget, and a stand-in for one live read that takes `each` seconds or times out."""
        clock, allowed = [1000.0], []

        def spend(timeout):
            allowed.append(timeout)
            clock[0] += min(each, timeout)
            if each > timeout:
                raise TimeoutError
        patch = mock.patch.object(liveuse.Budget.__init__, "__defaults__", (liveuse.READ_S, lambda: clock[0]))
        patch.start()
        self.addCleanup(patch.stop)
        return clock, allowed, spend

    def test_a_slow_source_cannot_hold_up_the_probe(self):
        nodes = [f"node-{n}" for n in range(6)]
        pods = {"items": [{**POD_LIST["items"][0], "metadata": {**POD_LIST["items"][0]["metadata"], "name": f"cipool-{n}",
                           "labels": {"cipool": "1", "cipool.worker": "cluster-a", "cipool.runner": f"cipool-{n}"}},
                           "spec": {"nodeName": node}} for n, node in enumerate(nodes)]}
        for source in ("prometheus", "metrics-server"):
            with self.subTest(source):
                clock, allowed, spend = self.slow(4)
                e, db, _, _ = make_engine()
                self.addCleanup(db._mem.close)
                self.e, self.db = e, db
                for n in range(6):
                    db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES(?,?,?,?,?)",
                         (f"cipool-{n}", "cluster-a", "alice/app", "busy", NOW - 60))
                plain = prometheus_opener({"MemTotal": vector(({}, 9350000000))}, [])

                def opener(request, timeout):
                    spend(timeout)
                    return plain(request, timeout)
                begun = clock[0]
                cfg = {"node": source, "prometheus_url": "https://prometheus.example.test"}
                answers = {"get pods": res(0, json.dumps(pods)), "nodes.metrics.k8s.io": res(0, json.dumps(NODE_METRICS)),
                           "get node node-": res(0, json.dumps(NODE))}
                self.probe({"cluster-a": cfg}, answers, opener=opener, on_metrics=spend)
                self.assertLessEqual(clock[0] - begun, liveuse.READ_S)
                self.assertLessEqual(max(allowed), 15)
                usage = self.usage()
                self.assertEqual(usage["errors"], ["node could not be read"])
                # Three calls fit in the time. Prometheus needs four for one node, metrics-server two.
                self.assertEqual([n["name"] for n in usage["node"] or []], [] if source == "prometheus" else ["node-0"])

    def test_node_from_prometheus(self):
        answers = {"MemTotal": vector(({"nodename": "node-a"}, 9350000000))}
        self.probe({"cluster-a": {"node": "prometheus", "prometheus_url": "https://prometheus.example.test"}}, {},
                   opener=prometheus_opener(answers, []))
        self.assertEqual(self.usage()["node"], [{"name": "node-a", "cpu_used": None, "cpu_total": None,
                                                 "memory_used_mib": None, "memory_total_mib": 8916}])


if __name__ == "__main__":
    unittest.main()
