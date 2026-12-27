"""SIMULATED: the Kubernetes pod backend with a fake `run`. No kubectl call reaches a cluster."""
import json, os, sys, unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from cipool import kubernetes as k8s, machines
from cipool.db import DB

IMAGE = "registry.example/runner@sha256:" + "a" * 64
CFG = {"image": IMAGE, "uid": 1000, "gid": 1000, "entrypoint": "/usr/local/bin/cipool-runner"}
JIT = "eyJzZWNyZXQiOiJkby1ub3QtbGVhayJ9" + "Q" * 40 + "=="
WORKER = {"kubeconfig": "/etc/cipool/kubeconfig", "context": "runners", "namespace": "cipool-runners",
          "slots": 2, "requests": {"cpu": "1", "memory": "2Gi"}, "limits": {"memory": "4Gi"}, "arch": "arm64"}
POD = "cipool-cluster-a-0123456789abcdef"
NOW_LATER = 1_900_000_000  # far past any launch window; test_cipool.NOW is earlier


def res(code=0, out="", err=""):
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)


class Recorder:
    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def __call__(self, cmd, input=None, timeout=60):
        self.calls.append((cmd, input, timeout))
        r = self.results.pop(0) if self.results else res()
        if isinstance(r, BaseException):
            raise r
        return r


def machine(**worker):
    spec = k8s.validate_worker("cluster-a", {**WORKER, **worker})
    return {"name": "cluster-a", "kind": "kubernetes", "backend": json.dumps(spec)}


def backend(run, **worker):
    return machines.executor_for(machine(**worker), CFG, run)


class Config(unittest.TestCase):
    def bad(self, pattern, name="cluster-a", **changes):
        spec = {**WORKER, **changes}
        for key in [k for k, v in changes.items() if v is None]:
            spec.pop(key)
        with self.assertRaisesRegex(ValueError, pattern):
            k8s.validate_worker(name, spec)

    def test_valid_worker_is_normalised(self):
        w = k8s.validate_worker("cluster-a", {"in_cluster": True, "namespace": "cipool-runners", "slots": 1})
        self.assertEqual(w, {"kubeconfig": None, "in_cluster": True, "context": None, "namespace": "cipool-runners",
                             "slots": 1, "class": "always_on", "arch": "", "scratch_medium": "memory",
                             "egress_gate": None, "requests": {}, "limits": {}})

    def test_invalid_fields_are_refused(self):
        self.bad("names must", name="bad name")
        self.bad("names must", name="trailing-")
        self.bad("may set only", image="other")
        self.bad("exactly one", kubeconfig=None)
        self.bad("exactly one", in_cluster=True)
        self.bad("true or false", in_cluster="yes")
        for path in ("relative/kubeconfig", "/etc/../root/kubeconfig", "/etc/kube config", "-kubeconfig", 7):
            self.bad("absolute path", kubeconfig=path)
        for context in ("--server=https://x", "a b", "", 3):
            self.bad("context", context=context)
        self.bad("needs a kubeconfig", kubeconfig=None, in_cluster=True)
        for ns in ("Cipool", "cipool_runners", "-x", "x" * 64, "", None):
            self.bad("namespace name", namespace=ns)
        for ns in ("default", "kube-system"):
            self.bad("dedicated namespace", namespace=ns)
        for slots in (0, 33, "2", True, None):
            self.bad("slots", slots=slots)
        self.bad("class", **{"class": "spot"})
        self.bad("arch", arch="amd64")
        self.bad("may set only", requests={"gpu": "1"})
        for quantity in ("1 Gi", "2gb", 2, "-1", "1;rm"):
            self.bad("quantities", limits={"memory": quantity})

    def test_priority_class_is_validated_and_stored_only_when_set(self):
        for value in ("Runners", "-runners", "runners-", "a..b", "a b", "", "x" * 254, 5, True):
            self.bad("PriorityClass name", priority_class=value)
        for value in ("system-cluster-critical", "system-node-critical"):
            self.bad("system- class", priority_class=value)
        self.assertEqual(k8s.validate_worker("c", {**WORKER, "priority_class": "ci.low-1"})["priority_class"], "ci.low-1")
        # The stored settings are compared with a saved live approval; an unset key must not appear on upgrade.
        self.assertNotIn("priority_class", k8s.validate_worker("c", WORKER))

    def test_validate_workers_requires_a_table(self):
        with self.assertRaisesRegex(ValueError, "table"):
            k8s.validate_workers(["cluster-a"])
        self.assertEqual(k8s.validate_workers({}), {})

    def test_backend_refuses_missing_or_tampered_stored_settings(self):
        for stored in ("", "not json", "[]", json.dumps({"namespace": "kube-system", "in_cluster": True, "slots": 1})):
            with self.assertRaises(ValueError):
                machines.executor_for({"name": "cluster-a", "kind": "kubernetes", "backend": stored}, CFG)


class Labels(unittest.TestCase):
    def test_label_values_are_sanitised(self):
        self.assertEqual(k8s.label_value("Owner/Repo.Name"), "Owner.Repo.Name")
        self.assertEqual(k8s.label_value("o/re po!"), "o.re-po")
        self.assertEqual(k8s.label_value("-o/_x_"), "o._x")
        self.assertEqual(k8s.label_value("o/" + "r" * 100), ("o." + "r" * 100)[:63])
        self.assertEqual(k8s.label_value("///"), "")
        for text in ("a" * 200 + "-", "x/y.", "Ünïcode/repo"):
            self.assertRegex(k8s.label_value(text), k8s.LABEL_VALUE_RE)


class Manifest(unittest.TestCase):
    def overrides(self, repo="owner/repo", **worker):
        spec = {k: v for k, v in {**WORKER, **worker}.items() if v is not None}
        w = {**k8s.validate_worker("cluster-a", spec), "machine": "cluster-a"}
        return k8s.pod_overrides(POD, repo, w, CFG)

    def test_kubernetes_pod_deadline_is_creation_relative(self):
        worker = {**k8s.validate_worker("cluster-a", WORKER), "machine": "cluster-a"}
        config = {**CFG, "max_job_seconds": 7200}
        k8s.validate_runner_config(config)
        self.assertEqual(k8s.pod_overrides(POD, "example/repo", worker, config)["spec"]["activeDeadlineSeconds"], 7200)
        for value in (False, 0, 432001, "3600"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "max_job_seconds"):
                k8s.validate_runner_config({**CFG, "max_job_seconds": value})

    def test_security_fields(self):
        o = self.overrides()
        spec, (container,) = o["spec"], o["spec"]["containers"]
        self.assertEqual(spec["restartPolicy"], "Never")
        self.assertEqual(spec["activeDeadlineSeconds"], 432000)
        self.assertIs(spec["automountServiceAccountToken"], False)
        self.assertIs(spec["enableServiceLinks"], False)
        for field in ("hostNetwork", "hostPID", "hostIPC"):
            self.assertIs(spec[field], False)
        self.assertEqual(spec["securityContext"], {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000,
                                                   "seccompProfile": {"type": "RuntimeDefault"}})
        self.assertEqual(container["securityContext"], {"runAsNonRoot": True, "privileged": False,
                                                        "allowPrivilegeEscalation": False,
                                                        "capabilities": {"drop": ["ALL"]}})
        self.assertNotIn("volumes", spec)
        self.assertNotIn("volumeMounts", container)
        self.assertEqual((container["stdin"], container["stdinOnce"], container["tty"]), (True, True, False))
        self.assertEqual(container["command"], ["/usr/local/bin/cipool-runner"])
        self.assertEqual((container["name"], container["image"]), (POD, IMAGE))

    def test_labels_resources_and_arch(self):
        o = self.overrides(repo="Owner/Repo")
        self.assertEqual(o["metadata"], {"labels": {"cipool": "1", "cipool.worker": "cluster-a", "cipool.runner": POD,
                                                    "app.kubernetes.io/managed-by": "cipool",
                                                    "cipool.repo": "Owner.Repo"}})
        self.assertIsNone(k8s.pod_identity_problem({"metadata": {"name": POD, **o["metadata"]}}, "cluster-a"))
        self.assertNotIn("annotations", o["metadata"])
        self.assertEqual(o["spec"]["containers"][0]["resources"],
                         {"requests": {"cpu": "1", "memory": "2Gi"}, "limits": {"memory": "4Gi"}})
        self.assertEqual(o["spec"]["nodeSelector"], {"kubernetes.io/arch": "arm64"})
        plain = self.overrides(requests=None, limits=None, arch=None)
        self.assertNotIn("resources", plain["spec"]["containers"][0])
        self.assertNotIn("nodeSelector", plain["spec"])

    def test_priority_class_reaches_the_pod_from_the_stored_settings(self):
        self.assertNotIn("priorityClassName", self.overrides()["spec"])
        run = Recorder(res())
        backend(run, priority_class="cipool-runner").start(POD, "owner/repo", JIT)
        (argv, _input, _timeout), = run.calls
        sent = json.loads(next(a for a in argv if a.startswith("--overrides="))[len("--overrides="):])
        self.assertEqual(sent["spec"]["priorityClassName"], "cipool-runner")

    def test_runner_memory_and_cpus_become_limits_when_the_worker_sets_none(self):
        spec = {k: v for k, v in WORKER.items() if k not in ("requests", "limits")}
        w = {**k8s.validate_worker("cluster-a", spec), "machine": "cluster-a"}
        for memory, cpus, limits in (("4g", "2", {"memory": "4Gi", "cpu": "2000m"}),
                                     ("4096m", 1.5, {"memory": "4096Mi", "cpu": "1500m"}),
                                     ("512K", 0.25, {"memory": "512Ki", "cpu": "250m"}),
                                     (1073741824, 1, {"memory": "1073741824", "cpu": "1000m"}),
                                     ("2g", "", {"memory": "2Gi"})):
            resources = k8s.pod_overrides(POD, "o/r", w, {**CFG, "memory": memory, "cpus": cpus})[
                "spec"]["containers"][0]["resources"]
            self.assertEqual(resources, {"limits": limits, "requests": limits})
        # Worker-level values win: limits replace the fallback entirely; requests are kept.
        w2 = {**k8s.validate_worker("cluster-a", {**WORKER, "limits": {"memory": "8Gi"}}), "machine": "cluster-a"}
        resources = k8s.pod_overrides(POD, "o/r", w2, {**CFG, "memory": "4g", "cpus": "2"})[
            "spec"]["containers"][0]["resources"]
        self.assertEqual(resources, {"requests": {"cpu": "1", "memory": "2Gi"}, "limits": {"memory": "8Gi"}})
        w3 = {**k8s.validate_worker("cluster-a", {**WORKER, "limits": {}}), "machine": "cluster-a"}
        resources = k8s.pod_overrides(POD, "o/r", w3, {**CFG, "memory": "4g"})["spec"]["containers"][0]["resources"]
        self.assertEqual(resources, {"requests": {"cpu": "1", "memory": "2Gi"}, "limits": {"memory": "4Gi"}})

    def test_bad_runner_memory_or_cpus_are_refused(self):
        for cfg in ({"memory": "4gb"}, {"memory": "-1g"}, {"memory": "0"}, {"memory": True}, {"memory": "4 g"},
                    {"cpus": "0"}, {"cpus": "-1"}, {"cpus": "two"}, {"cpus": True}, {"cpus": "1.2345"}):
            with self.assertRaisesRegex(ValueError, r"\[runner\] (memory|cpus)"):
                k8s.runner_limits(cfg)
        self.assertEqual(k8s.runner_limits({"memory": "", "cpus": ""}), {})

    def test_read_only_root_sets_fs_group_for_the_scratch_volumes(self):
        for medium in ("memory", "disk"):
            w = {**k8s.validate_worker("cluster-a", {**WORKER, "scratch_medium": medium}), "machine": "cluster-a"}
            o = k8s.pod_overrides(POD, "o/r", w, {**CFG, "gid": 1001, "read_only_root": True})
            ctx = o["spec"]["securityContext"]
            self.assertEqual((ctx["fsGroup"], ctx["fsGroupChangePolicy"]), (1001, "OnRootMismatch"))
            self.assertTrue(o["spec"]["containers"][0]["securityContext"]["readOnlyRootFilesystem"])
        self.assertNotIn("fsGroup", self.overrides()["spec"]["securityContext"])

    def test_manifest_has_no_environment(self):
        self.assertNotIn("env", self.overrides()["spec"]["containers"][0])
        self.assertNotIn("envFrom", self.overrides()["spec"]["containers"][0])


class Start(unittest.TestCase):
    def test_jit_goes_only_to_stdin(self):
        rec = Recorder()
        backend(rec).start(POD, "owner/repo", JIT)
        (cmd, stdin, _), = rec.calls
        self.assertEqual(stdin, JIT + "\n")
        self.assertTrue(all(JIT not in arg for arg in cmd))
        self.assertTrue(all(JIT[:16] not in arg for arg in cmd))
        overrides = json.loads(next(a for a in cmd if a.startswith("--overrides="))[len("--overrides="):])
        self.assertNotIn(JIT, json.dumps(overrides))
        self.assertEqual(cmd[:7], ["kubectl", "--kubeconfig", "/etc/cipool/kubeconfig", "--context", "runners",
                                   "--namespace", "cipool-runners"])
        self.assertEqual(cmd[7:9], ["run", POD])
        self.assertNotIn("--rm", cmd)
        for flag in ("--stdin", "--restart=Never", f"--image={IMAGE}", "--override-type=merge"):
            self.assertIn(flag, cmd)
        self.assertFalse(any(a.startswith(("--env", "--annotations", "--command")) for a in cmd))

    def test_in_cluster_uses_no_kubeconfig_flag(self):
        rec = Recorder()
        backend(rec, kubeconfig=None, context=None, in_cluster=True).start(POD, "owner/repo", JIT)
        self.assertEqual(rec.calls[0][0][:5], ["kubectl", "--namespace", "cipool-runners", "run", POD])

    def test_start_refuses_bad_input_before_running(self):
        rec = Recorder()
        b = backend(rec)
        for name in ("Upper-Case", "has.dot", "-lead", "x" * 64, None):
            with self.assertRaisesRegex(ValueError, "runner name"):
                b.start(name, "o/r", JIT)
        for jit in ("", "two tokens", "line\nbreak", None):
            with self.assertRaisesRegex(ValueError, "bootstrap"):
                b.start(POD, "o/r", jit)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            machines.executor_for(machine(), {**CFG, "image": "runner:latest"}, rec).start(POD, "o/r", JIT)
        self.assertEqual(rec.calls, [])

    def test_failed_launch_raises_without_echoing_the_jit(self):
        with self.assertRaises(RuntimeError) as caught:
            backend(Recorder(res(1, err="boom"))).start(POD, "o/r", JIT)
        self.assertNotIn(JIT, str(caught.exception))


class ListStop(unittest.TestCase):
    def pods(self, *items):
        return res(0, json.dumps({"items": [{"metadata": {"name": n}, "status": {"phase": p}} for n, p in items]}))

    def test_list_parses_live_pods_and_skips_finished_or_bad_names(self):
        rec = Recorder(self.pods(("r-a", "Running"), ("r-b", "Pending"), ("r-c", "Succeeded"), ("r-d", "Failed"),
                                 ("Bad Name", "Running")))
        self.assertEqual(backend(rec).list(), {"r-a", "r-b"})
        cmd = rec.calls[0][0]
        self.assertIn("cipool=1,cipool.worker=cluster-a,!cipool.readiness", cmd)
        self.assertEqual(cmd[7:9], ["get", "pods"])

    def test_list_failures_raise(self):
        for result in (res(1), res(0, "not json"), res(0, "[]")):
            with self.assertRaisesRegex(RuntimeError, "list failed"):
                backend(Recorder(result)).list()
        self.assertEqual(backend(Recorder(res(0, '{"items": null}'))).list(), set())

    def test_stop_deletes_the_pod_and_waits_bounded(self):
        rec = Recorder()
        backend(rec).stop(POD)
        (cmd, _, timeout), = rec.calls
        self.assertEqual(cmd[7:11], ["delete", "pod", POD, "--ignore-not-found"])
        self.assertIn("--wait=true", cmd)
        self.assertIn(f"--timeout={k8s.STOP_WAIT_S}s", cmd)
        self.assertNotIn("--wait=false", cmd)
        self.assertGreater(timeout, k8s.STOP_WAIT_S)

    def test_stop_ignores_bad_names(self):
        rec = Recorder()
        backend(rec).stop("bad;name")
        self.assertEqual(rec.calls, [])

    def test_failed_delete_is_confirmed_with_an_unfiltered_get(self):
        rec = Recorder(res(1), res(0, ""))
        backend(rec).stop(POD)
        cmd = rec.calls[1][0]
        self.assertEqual(cmd[7:10], ["get", "pod", POD])
        self.assertIn("--ignore-not-found", cmd)
        self.assertNotIn("-l", cmd)  # not the cipool selector list(), which hides finished pods

    def test_stop_raises_while_a_finished_or_terminating_pod_remains(self):
        # A Succeeded pod whose delete failed: list() would hide it, the unfiltered get does not.
        with self.assertRaisesRegex(RuntimeError, "could not remove"):
            backend(Recorder(res(1), res(0, f"pod/{POD}\n"))).stop(POD)
        # The bounded wait ran out while the pod was still terminating: kubectl waits only after the API server
        # accepted the deletion, so the pod is still in place but the stop's outcome is unknown, not refused.
        with self.assertRaises(machines.StopUnconfirmed):
            backend(Recorder(res(1, err="timed out waiting"), res(0, f"pod/{POD}"))).stop(POD)
        # The existence check itself failed: absence is not confirmed.
        with self.assertRaisesRegex(RuntimeError, "could not remove"):
            backend(Recorder(res(1), res(1, err="connection refused"))).stop(POD)
        # The delete call itself timed out: it may have been accepted, so the outcome is unknown, not a failure.
        with self.assertRaises(machines.StopUnconfirmed):
            backend(Recorder(TimeoutError())).stop(POD)

    def test_a_deletion_that_was_accepted_but_not_seen_to_finish_is_unconfirmed(self):
        # CodeRabbit on 29b4be0: kubectl accepted the deletion (it printed `deleted`), then its bounded wait ran out and
        # the follow-up read failed. The pod may still be stopping because of this call: not the same as a refused stop.
        accepted = res(1, f'pod "{POD}" deleted\n', "error: timed out waiting for the condition on pods/" + POD)
        with self.assertRaises(machines.StopUnconfirmed):
            backend(Recorder(accepted, res(1, err="connection refused"))).stop(POD)
        with self.assertRaises(machines.StopUnconfirmed):
            backend(Recorder(accepted, res(0, f"pod/{POD}\n"))).stop(POD)
        request_timeout = res(1, err="Error from server: context deadline exceeded")
        with self.assertRaises(machines.StopUnconfirmed):
            backend(Recorder(request_timeout, res(0, f"pod/{POD}\n"))).stop(POD)
        # A deletion the API server refused was not sent to the pod: a plain failure.
        with self.assertRaises(RuntimeError) as refused:
            backend(Recorder(res(1, err="Error from server (Forbidden): pods is forbidden"),
                             res(0, f"pod/{POD}\n"))).stop(POD)
        self.assertNotIsInstance(refused.exception, machines.StopUnconfirmed)


class Health(unittest.TestCase):
    def test_check_connection_statuses(self):
        cases = [((res(0, "yes\n"), res(0, "yes\n")), "ready"),
                 ((res(0, "yes\n"), res(1, "no\n")), "worker_access"),
                 ((res(1, "", "connection refused"), res(1, "", "connection refused")), "unreachable"),
                 ((TimeoutError(),), "timed_out"),
                 ((OSError("kubectl not found"),), "worker_access")]
        for results, status in cases:
            self.assertEqual(backend(Recorder(*results)).check_connection(), status)
            self.assertIn(status, machines.CONNECTION_STATUSES)

    def test_check_connection_asks_for_create_and_attach(self):
        rec = Recorder(res(0, "yes"), res(0, "yes"))
        backend(rec).check_connection()
        self.assertEqual([c[0][7:11] for c in rec.calls], [["auth", "can-i", "create", "pods"]] * 2)
        self.assertIn("--subresource=attach", rec.calls[1][0])

    def test_ping_and_capacity(self):
        self.assertEqual(backend(Recorder(res(0, "yes"))).ping(), (True, "kubernetes"))
        self.assertEqual(backend(Recorder(res(1, "no"))).ping(), (False, "Kubernetes unavailable"))
        self.assertIsNone(backend(Recorder()).capacity())
        self.assertFalse(machines.measures_headroom({"kind": "kubernetes"}))
        self.assertTrue(machines.measures_headroom({"kind": "local"}))


class Inventory(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.addCleanup(self.db._mem.close)

    def test_sync_registers_disabled_and_config_owns_slots(self):
        workers = k8s.validate_workers({"cluster-a": {**WORKER, "slots": 3, "class": "opportunistic"}})
        k8s.sync_workers(self.db, workers)
        row = self.db.one("SELECT * FROM machines")
        self.assertEqual((row["kind"], row["enabled"], row["online"], row["slots"], row["class"], row["arch"],
                          row["host"]), ("kubernetes", 0, 0, 3, "opportunistic", "arm64", "kubernetes:cipool-runners"))
        self.db.x("UPDATE machines SET enabled=1")
        k8s.sync_workers(self.db, k8s.validate_workers({"cluster-a": {**WORKER, "slots": 1}}))
        self.assertEqual(self.db.one("SELECT enabled, slots FROM machines"), {"enabled": 1, "slots": 1})
        k8s.sync_workers(self.db, {})
        self.assertEqual(self.db.one("SELECT enabled, online FROM machines"), {"enabled": 0, "online": 0})

        self.assertEqual(len(self.db.q("SELECT id FROM machine_changes WHERE action='sync-kubernetes'")), 3)

    def add_runner(self, state):
        self.db.x("INSERT INTO runners(name, machine, state) VALUES(?, 'cluster-a', ?)", (POD, state))

    def test_target_cannot_change_while_runners_are_active(self):
        k8s.sync_workers(self.db, k8s.validate_workers({"cluster-a": WORKER}))
        self.add_runner("stopping")
        for change in ({"namespace": "cipool-other"}, {"context": "other"}, {"kubeconfig": "/etc/cipool/other"},
                       {"kubeconfig": None, "context": None, "in_cluster": True}):
            spec = {k: v for k, v in {**WORKER, **change}.items() if v is not None}
            with self.assertRaisesRegex(ValueError, "cannot change while its runners are active"):
                k8s.sync_workers(self.db, k8s.validate_workers({"cluster-a": spec}))
        self.assertEqual(json.loads(self.db.one("SELECT backend FROM machines")["backend"])["namespace"],
                         "cipool-runners")
        # Capacity and placement settings may still change.
        k8s.sync_workers(self.db, k8s.validate_workers({"cluster-a": {
            **WORKER, "slots": 5, "class": "opportunistic", "arch": "x64", "limits": {"memory": "8Gi"},
            "scratch_medium": "disk"}}))
        self.assertEqual(self.db.one("SELECT slots FROM machines")["slots"], 5)

    def test_target_may_change_once_runners_are_gone(self):
        k8s.sync_workers(self.db, k8s.validate_workers({"cluster-a": WORKER}))
        self.add_runner("gone")
        k8s.sync_workers(self.db, k8s.validate_workers({"cluster-a": {**WORKER, "namespace": "cipool-other"}}))
        self.assertEqual(self.db.one("SELECT host FROM machines")["host"], "kubernetes:cipool-other")

    def test_sync_refuses_a_name_used_by_another_kind(self):
        machines.sync_ssh_hosts(self.db, {"cluster-a": "w.example.test"})
        with self.assertRaisesRegex(ValueError, "conflicts"):
            k8s.sync_workers(self.db, k8s.validate_workers({"cluster-a": WORKER}))

    def test_tailscale_sync_does_not_mark_the_cluster_offline(self):
        k8s.sync_workers(self.db, k8s.validate_workers({"cluster-a": WORKER}))
        self.db.x("UPDATE machines SET online=1")
        status = json.dumps({"Self": {"HostName": "cluster-a", "DNSName": "cluster-a.example.test.", "OS": "linux",
                                      "ID": "n1"}, "BackendState": "Running"})
        machines.sync_machines(self.db, Recorder(res(0, status)), self_worker=True)
        self.assertEqual(self.db.one("SELECT kind, online FROM machines WHERE name='cluster-a'"),
                         {"kind": "kubernetes", "online": 1})


class EngineCase(unittest.TestCase):
    """The engine with a Kubernetes worker, simulated GitHub and a fake kubectl."""

    def setUp(self):
        import copy
        from cipool.engine import DEFAULTS, Engine
        from cipool.github import GH
        from test_cipool import NOW, FakeGitHub, FakeTokens, add_repo, queue_job
        self.db = DB(":memory:")
        self.addCleanup(self.db._mem.close)
        self.gh_t, self.cmds = FakeGitHub(), []
        cfg = copy.deepcopy(DEFAULTS)
        cfg["runner"].update(image=IMAGE, entrypoint="/usr/local/bin/cipool-runner")
        cfg["kubernetes_workers"] = {"cluster-a": dict(WORKER)}
        self.make = lambda c=cfg: Engine(self.db, gh=GH(FakeTokens(), transport=self.gh_t), cfg=c, run=self.kubectl,
                                         now=lambda: NOW)
        self.e, self.cfg = self.make(), cfg
        k8s.sync_workers(self.db, self.e.kubernetes_workers)
        self.db.x("UPDATE machines SET enabled=1")
        for owner in ("alice", "bob"):
            self.db.x("INSERT INTO owners(login,token_ok) VALUES(?,1)", (owner,))
        add_repo(self.db, "alice/app")
        queue_job(self.gh_t, "alice/app", 1)

    def kubectl(self, cmd, input=None, timeout=60):
        self.cmds.append((cmd, input))
        if "can-i" in cmd:
            return res(0, "yes\n")
        if "get" in cmd:
            return res(0, json.dumps({"items": []}))
        return res(0)


class EngineWiring(EngineCase):
    def test_invalid_kubernetes_config_stops_the_engine(self):
        bad = json.loads(json.dumps(self.cfg))
        bad["kubernetes_workers"]["cluster-a"]["namespace"] = "kube-system"
        with self.assertRaisesRegex(ValueError, "dedicated namespace"):
            self.make(bad)

    def test_bad_runner_memory_blocks_live_mode_when_kubernetes_workers_exist(self):
        bad = json.loads(json.dumps(self.cfg))
        bad["runner"]["memory"] = "4gb"
        self.assertRegex(self.make(bad).live_blocker, r"\[runner\] memory")

    def test_reconcile_brings_the_cluster_online_without_capacity_readings(self):
        self.e.reconcile_machines()
        row = self.db.one("SELECT online, detail, docker_mode, cpu_cores, probe_checked_at FROM machines")
        self.assertEqual((row["online"], row["detail"], row["docker_mode"], row["cpu_cores"]),
                         (1, "kubernetes", "", None))
        self.assertIsNotNone(row["probe_checked_at"])
        self.assertTrue(self.e._machine_in_inventory({"name": "cluster-a", "kind": "kubernetes"}))
        self.assertFalse(self.e._machine_in_inventory({"name": "other", "kind": "kubernetes"}))

    def test_dispatch_with_placement_on_launches_a_pod_only_when_applying(self):
        self.assertTrue(self.e.cfg["placement"]["enabled"])
        self.e.reconcile_machines()
        self.e.collect()
        self.cmds.clear()
        plan = self.e.dispatch(apply=False)
        self.assertEqual((plan[0]["action"], plan[0]["machine"]), ("spawn", "cluster-a"))
        self.assertFalse(any("run" in cmd for cmd, _ in self.cmds), "dry run must not start a pod")
        self.e.dispatch(apply=True)
        (cmd, stdin), = [(c, i) for c, i in self.cmds if "run" in c]
        jit = stdin.strip()
        self.assertTrue(jit)
        self.assertTrue(all(jit not in arg for arg in cmd))
        self.assertEqual(self.db.one("SELECT machine, state FROM runners"), {"machine": "cluster-a", "state": "starting"})

    def test_reap_keeps_the_runner_stopping_until_the_pod_is_gone(self):
        from test_cipool import NOW
        self.db.x("UPDATE machines SET online=1")
        self.db.x("INSERT INTO runners(name, machine, repo, state, spawned_at) VALUES(?, 'cluster-a', ?, 'stopping', ?)",
                  (POD, "alice/app", NOW - 60))
        remains = True

        def kubectl(cmd, input=None, timeout=60):
            self.cmds.append((cmd, input))
            if "delete" in cmd:
                return res(1, err="timed out waiting for the condition")
            if "get" in cmd and POD in cmd:
                return res(0, f"pod/{POD}\n" if remains else "")
            return self.kubectl(cmd, input, timeout)
        self.e.run = kubectl
        self.e.reap(apply=True)
        self.assertTrue(any("delete" in cmd for cmd, _ in self.cmds))
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        remains = False
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")

    def test_an_unconfirmed_pod_deletion_keeps_the_exit_it_causes_intentional(self):
        """SIMULATED kubectl. CodeRabbit on 29b4be0: the deletion was accepted, then the wait and the follow-up read
        failed, and the intentional-stop mark came down. The pod's attach then ended nonzero and the worker was backed
        off for the controller's own cleanup."""
        import subprocess
        from test_cipool import NOW
        self.db.x("UPDATE machines SET online=1, fail_count=0, backoff_until=0")
        self.db.x("INSERT INTO runners(name, machine, repo, state, spawned_at) VALUES(?, 'cluster-a', ?, 'stopping', ?)",
                  (POD, "alice/app", NOW - 60))
        client = subprocess.Popen(["sleep", "30"])  # the attached kubectl client, still running
        self.addCleanup(client.wait)
        self.addCleanup(client.kill)
        machines._LAUNCH_CLIENTS[POD] = [client]
        machines._PENDING_LAUNCHES[POD] = 1
        self.addCleanup(machines._LAUNCH_CLIENTS.pop, POD, None)
        self.addCleanup(machines._PENDING_LAUNCHES.pop, POD, None)

        def kubectl(cmd, input=None, timeout=60):
            self.cmds.append((cmd, input))
            if "delete" in cmd:
                return res(1, f'pod "{POD}" deleted\n', "error: timed out waiting for the condition")
            if "get" in cmd and POD in cmd:
                return res(1, err="connection refused")
            return self.kubectl(cmd, input, timeout)
        self.e.run = kubectl
        worker = self.db.one("SELECT * FROM machines WHERE name='cluster-a'")
        executor = machines.executor_for(worker, self.e.cfg["runner"], kubectl)
        with self.assertRaises(RuntimeError):
            self.e._stop_runner_container(executor, {"name": POD}, worker)
        self.assertIn((POD, "cluster-a"), self.e.intentional_stops, "the stop may still take effect")
        # The accepted deletion ends the attach with a nonzero status.
        self.e.launch_failures.put((POD, "cluster-a", 1, NOW, False))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines WHERE name='cluster-a'")["fail_count"], 0)

    def test_a_refused_retry_keeps_an_earlier_unconfirmed_stop_marked(self):
        """SIMULATED kubectl. Fluffle review of 834e3d3: the first deletion was accepted but unconfirmed, so its mark
        stays. A retry refused with a definite error must not remove that earlier mark, or the exit the first deletion
        causes is penalized as an unexpected client exit."""
        import subprocess
        from test_cipool import NOW
        self.db.x("UPDATE machines SET online=1, fail_count=0, backoff_until=0")
        self.db.x("INSERT INTO runners(name, machine, repo, state, spawned_at) VALUES(?, 'cluster-a', ?, 'stopping', ?)",
                  (POD, "alice/app", NOW - 60))
        client = subprocess.Popen(["sleep", "30"])  # the attached kubectl client, still running
        self.addCleanup(client.wait)
        self.addCleanup(client.kill)
        machines._LAUNCH_CLIENTS[POD] = [client]
        machines._PENDING_LAUNCHES[POD] = 1
        self.addCleanup(machines._LAUNCH_CLIENTS.pop, POD, None)
        self.addCleanup(machines._PENDING_LAUNCHES.pop, POD, None)
        refuse = [False]

        def kubectl(cmd, input=None, timeout=60):
            self.cmds.append((cmd, input))
            if "delete" in cmd:
                if refuse[0]:
                    return res(1, err="Error from server (Forbidden): pods is forbidden")
                return res(1, f'pod "{POD}" deleted\n', "error: timed out waiting for the condition")
            if "get" in cmd and POD in cmd:
                return res(1, err="connection refused")
            return self.kubectl(cmd, input, timeout)
        self.e.run = kubectl
        worker = self.db.one("SELECT * FROM machines WHERE name='cluster-a'")
        executor = machines.executor_for(worker, self.e.cfg["runner"], kubectl)
        with self.assertRaises(RuntimeError):
            self.e._stop_runner_container(executor, {"name": POD}, worker)
        self.assertIn((POD, "cluster-a"), self.e.intentional_stops)
        refuse[0] = True
        with self.assertRaises(RuntimeError):
            self.e._stop_runner_container(executor, {"name": POD}, worker)
        self.assertIn((POD, "cluster-a"), self.e.intentional_stops,
                      "the refused retry did not create the mark, so it must not remove the earlier one")

    def test_attach_exit_after_input_keeps_the_runner_while_the_pod_exists(self):
        """SIMULATED: kubectl exits nonzero after the JIT input was written, but the pod may still register."""
        self.e.reconcile_machines()
        self.e.collect()
        self.e.dispatch(apply=True)
        name = self.db.one("SELECT name FROM runners")["name"]
        self.assertEqual(name[:10], "cipool-clu")
        pods = [{"metadata": {"name": name, "labels": {"cipool": "1", "cipool.worker": "cluster-a"}},
                 "status": {"phase": "Running"}}]

        def kubectl(cmd, input=None, timeout=60):
            self.cmds.append((cmd, input))
            if "get" in cmd and "pods" in cmd:
                return res(0, json.dumps({"items": pods}))
            return self.kubectl(cmd, input, timeout)
        self.e.run = kubectl
        self.cmds.clear()
        self.e.launch_failures.put((name, "cluster-a"))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "starting")
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 0)
        self.e.reap(apply=True)
        self.assertFalse(any("delete" in cmd for cmd, _ in self.cmds), "the pod could still register")
        self.assertEqual(self.gh_t.deleted, [])
        self.assertEqual(self.e._free_machines()[0]["free"], WORKER["slots"] - 1)  # the slot stays reserved
        # Once the pod is confirmed absent, the failure is recorded and cleanup may release the slot.
        pods.clear()
        self.e.launch_failures.put((name, "cluster-a"))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 1)
        self.e.now = lambda: NOW_LATER
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")

    def test_one_attach_failure_then_pod_disappearance_releases_the_slot_and_records_once(self):
        """SIMULATED: kubectl reports one failure while the pod exists; the pod later disappears with no second event."""
        self.e.reconcile_machines()
        self.e.collect()
        self.e.dispatch(apply=True)
        name = self.db.one("SELECT name FROM runners")["name"]
        pods = [{"metadata": {"name": name, "labels": {"cipool": "1", "cipool.worker": "cluster-a"}},
                 "status": {"phase": "Running"}}]

        def kubectl(cmd, input=None, timeout=60):
            self.cmds.append((cmd, input))
            if "get" in cmd and "pods" in cmd:
                return res(0, json.dumps({"items": pods}))
            return self.kubectl(cmd, input, timeout)
        self.e.run = kubectl
        self.e.launch_failures.put((name, "cluster-a"))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "starting")
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 0)
        pods.clear()  # the pod is gone; kubectl reports nothing more
        self.e.now = lambda: NOW_LATER
        for _ in range(2):  # the live tick's order: reconcile the runtime, reap, then record client failures
            self.e.reconcile_machines()
            self.e.reap(apply=True)
            self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 1)
        # The slot is released (the worker itself is in backoff for the recorded failure).
        self.assertIsNone(self.db.one("SELECT 1 FROM runners WHERE state!='gone'"))
        # A late second report for the same launch is not counted again.
        self.e.launch_failures.put((name, "cluster-a"))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT fail_count FROM machines")["fail_count"], 1)

    def test_forced_unblock_deletes_a_failed_pod_by_name_after_ending_the_client(self):
        """SIMULATED: a local `sleep` is the hung kubectl attach; the fake kubectl lists the pod as Failed."""
        from cipool import machines
        self.db.put("apply", "1")  # an operator unblock is a live write
        self.db.x("UPDATE machines SET online=1")
        self.db.x("INSERT INTO runners(name, machine, repo, state, spawned_at) VALUES(?, 'cluster-a', ?, 'starting', ?)",
                  (POD, "alice/app", NOW_LATER - 3600))
        failed_pod = {"metadata": {"name": POD, "labels": {"cipool": "1", "cipool.worker": "cluster-a"}},
                      "status": {"phase": "Failed"}}
        other = "cipool-cluster-a-fedcba9876543210"  # another runner's pod, which the unblock must leave alone
        other_pod = {"metadata": {"name": other, "labels": {"cipool": "1", "cipool.worker": "cluster-a"}},
                     "status": {"phase": "Running"}}
        pods, deletes = [failed_pod, other_pod], []  # the hung attach created the pod, and it failed

        def kubectl(cmd, input=None, timeout=60):
            self.cmds.append((cmd, input))
            if "delete" in cmd:
                # Only a delete of the pod resource by its exact name removes it; a selector delete removes nothing.
                # Every argument after the name is checked: kubectl deletes every name it is given, so a second name
                # or a selector among the flags must fail here too (Fluffle review of 6f734f6).
                at = cmd.index("delete")
                target = cmd[at + 1:at + 3]
                extra = [arg for arg in cmd[at + 3:] if arg not in ("--ignore-not-found", "--wait=true")
                         and not arg.startswith(("--timeout=", "--request-timeout="))]
                target += extra
                deletes.append((target, machines.launch_pending(POD)))
                if target != ["pod", POD]:
                    return res(1)  # an untargeted delete fails on every pass, the final reap included
                pods[:] = [p for p in pods if target != ["pod", p["metadata"]["name"]]]
                return res(0)
            if "get" in cmd and "pods" in cmd:
                return res(0, json.dumps({"items": pods}))
            return self.kubectl(cmd, input, timeout)
        self.e.run = kubectl
        self.e.now = lambda: NOW_LATER

        def end_client():
            # Checked cleanup: reaps the client (bounded), waits for its monitor, and fails, keeping the tracking, if
            # the monitor does not finish.
            from test_machines_paths import _end_tracked_client
            for p in list(machines._LAUNCH_CLIENTS.get(POD, ())):
                _end_tracked_client(POD, p)
        self.addCleanup(end_client)
        machines.attached_launch(machines._run, ["sleep", "60"], "", name=POD)
        self.assertIn("slot stays reserved", self.e.unblock(POD, force=True))
        # The client is reaped before any delete, and list() hides a Failed pod, so only the delete by name removes it.
        self.assertEqual(deletes, [(["pod", POD], False)])
        self.assertEqual([p["metadata"]["name"] for p in pods], [other])
        # A create the ended attach already sent can still land: the slot stays reserved for a fresh window.
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "stopping")
        self.e.now = lambda: NOW_LATER + self.e._launch_settle_s() + 1
        self.e.reap(apply=True)
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "gone")
        self.assertEqual({tuple(target) for target, _pending in deletes}, {("pod", POD)}, "every delete is by name")
        self.assertEqual([p["metadata"]["name"] for p in pods], [other])

    def test_a_finished_short_job_frees_the_slot_once_its_pod_is_deleted(self):
        """A Succeeded pod is left out of list(), but the slot stays reserved until its deletion is confirmed."""
        from test_cipool import NOW
        self.e.reconcile_machines()
        self.e.collect()
        self.e.dispatch(apply=True)
        name = self.db.one("SELECT name FROM runners")["name"]
        pods, delete_works = [pod(name, phase="Succeeded", **OURS)], []

        def kubectl(cmd, input=None, timeout=60):
            if "can-i" in cmd:
                return res(0, "yes\n")
            if "delete" in cmd:
                if not delete_works:
                    return res(1, err="connection refused")
                pods[:] = [p for p in pods if p["metadata"]["name"] not in cmd]
                return res(0)
            if "get" in cmd and "name" in cmd:
                return res(0, "".join("pod/" + p["metadata"]["name"] for p in pods))
            if "get" in cmd:
                return res(0, json.dumps({"items": pods}))
            return res(0)
        self.e.run = kubectl
        self.gh_t.jobs_[1][0].update(status="completed", conclusion="success", runner_name=name)
        self.gh_t.runs_["alice/app"][0]["status"] = "completed"
        self.e.now = lambda: NOW + 35  # well inside the launch window
        for works, state in ((False, "stopping"), (True, "gone")):
            delete_works[:] = [True] if works else []
            self.e.collect()
            self.e.reconcile_machines()
            self.e.reap(apply=True)
            self.assertEqual(self.db.one("SELECT state FROM runners")["state"], state)
        self.assertEqual(pods, [])

    def test_unreadable_pod_list_keeps_the_runner_reserved(self):
        self.e.reconcile_machines()
        self.e.collect()
        self.e.dispatch(apply=True)
        name = self.db.one("SELECT name FROM runners")["name"]
        self.e.run = lambda cmd, input=None, timeout=60: res(1) if "get" in cmd else res(0)
        self.e.launch_failures.put((name, "cluster-a"))
        self.e._record_delayed_launch_failures()
        self.assertEqual(self.db.one("SELECT state FROM runners")["state"], "starting")

    def test_snapshot_names_the_namespace_without_the_stored_config(self):
        from test_cipool import add_machine
        add_machine(self.db, "box", kind="manual")
        add_machine(self.db, "here")
        machines = {m["name"]: m for m in self.e.snapshot()["machines"]}
        self.assertEqual(machines["cluster-a"]["backend"],
                         {"type": "kubernetes", "namespace": "cipool-runners", "measures_headroom": False})
        self.assertEqual(machines["box"]["backend"], {"type": "docker_ssh", "namespace": None, "measures_headroom": True})
        self.assertEqual(machines["here"]["backend"]["type"], "docker_local")
        self.assertNotIn("/etc/cipool/kubeconfig", json.dumps(machines))

    def test_add_ssh_worker_refuses_a_kubernetes_name(self):
        with self.assertRaisesRegex(ValueError, "deployment inventory"):
            self.e.add_ssh_worker("Cluster-A", "box.example.test", "cipool", 2, "always_on")

    def test_maintenance_skips_kubernetes_workers(self):
        from cipool.maint import maintain
        self.db.x("UPDATE machines SET online=1")
        self.assertEqual(maintain(self.db, self.cfg, self.kubectl), [])
        self.assertEqual(self.cmds, [])


def pod(name, phase="Running", **labels):
    return {"metadata": {"name": name, "labels": labels}, "status": {"phase": phase}}


OURS = {"cipool": "1", "cipool.worker": "cluster-a"}


UNSCHEDULABLE = {"phase": "Pending", "conditions": [{
    "type": "PodScheduled", "status": "False", "reason": "Unschedulable",
    "message": "0/1 nodes are available: 1 Insufficient cpu. preemption: 0/1 nodes are available: "
               "1 No preemption victims found for incoming pod."}]}


class WaitReason(unittest.TestCase):
    def reason(self, **status):
        return k8s.wait_reason({"status": {"phase": "Pending", **status}})

    def test_reports_the_schedulers_reason_without_the_preemption_repeat(self):
        self.assertEqual(k8s.wait_reason({"status": UNSCHEDULABLE}),
                         "no node can take the pod: 0/1 nodes are available: 1 Insufficient cpu")

    def test_reports_a_container_that_cannot_start_but_not_a_normal_start(self):
        for key in ("initContainerStatuses", "containerStatuses"):
            self.assertEqual(self.reason(**{key: [{"state": {"waiting": {"reason": "ImagePullBackOff"}}}]}),
                             "its container cannot start: ImagePullBackOff")
            self.assertIsNone(self.reason(**{key: [{"state": {"waiting": {"reason": "ContainerCreating"}}}]}))
        self.assertIsNone(self.reason(conditions=[{"type": "PodScheduled", "status": "True"}]))

    def test_only_a_pending_pod_waits(self):
        self.assertIsNone(k8s.wait_reason({"status": {**UNSCHEDULABLE, "phase": "Running"}}))

    def test_bounds_and_cleans_the_message_and_survives_malformed_status(self):
        def unscheduled(message):
            return self.reason(conditions=[{"type": "PodScheduled", "status": "False", "message": message}])
        self.assertLessEqual(len(unscheduled("x" * 5000)), k8s.WAIT_REASON_MAX + 40)
        self.assertEqual(unscheduled("a\x1b\n b"), "no node can take the pod: a b")
        self.assertEqual(unscheduled(None), "no node can take the pod")
        for pod in (None, {}, {"status": None}, {"status": {"phase": "Pending", "conditions": "x"}},
                    {"status": {"phase": "Pending", "containerStatuses": [None, {"state": None}]}}):
            self.assertIsNone(k8s.wait_reason(pod))


class WaitReasonInState(EngineCase):
    def setUp(self):
        super().setUp()
        self.status, self.fail = UNSCHEDULABLE, False
        self.db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES(?,?,?,?,?)",
                  (POD, "cluster-a", "alice/app", "starting", self.e.now()))

    def kubectl(self, cmd, input=None, timeout=60):
        if "get" in cmd and "can-i" not in cmd:
            labels = {"cipool": "1", "cipool.worker": "cluster-a", "cipool.runner": POD}
            return res(1) if self.fail else res(0, json.dumps({"items": [
                {"metadata": {"name": POD, "labels": labels}, "status": self.status}]}))
        return super().kubectl(cmd, input, timeout)

    def shown(self):
        return self.e.snapshot()["machines"][0]["runners"][0].get("wait_reason")

    def test_shown_until_the_pod_runs(self):
        self.e.reconcile_machines()
        self.assertIn("Insufficient cpu", self.shown())
        self.status = {"phase": "Running"}
        self.e.reconcile_machines()
        self.assertIsNone(self.shown())

    def test_dropped_when_the_worker_stops_answering_or_the_reading_is_old(self):
        self.e.reconcile_machines()
        checked = self.e.now()
        self.e.now = lambda: checked + 3600
        self.assertIsNone(self.shown())
        self.e.now = lambda: checked
        self.assertIsNotNone(self.shown())
        self.fail = True
        self.e.reconcile_machines()
        self.assertIsNone(self.shown())

    def test_not_shown_for_a_runner_that_already_started(self):
        self.e.reconcile_machines()
        self.db.x("UPDATE runners SET state='busy'")
        self.assertIsNone(self.shown())


class PodIdentity(unittest.TestCase):
    """SIMULATED: which pods in a runner namespace lack CIPool identity (R5)."""

    def problem(self, p, peers=()):
        return k8s.pod_identity_problem(p, "cluster-a", peers)

    def test_our_tagged_pods_pass_with_or_without_the_runner_label(self):
        self.assertIsNone(self.problem(pod(POD, **OURS, **{"cipool.runner": POD})))
        self.assertIsNone(self.problem(pod(POD, **OURS)), "pods created before cipool.runner existed still pass")

    def test_missing_or_wrong_tags_are_named(self):
        self.assertEqual(self.problem(pod("miner")), "no cipool label")
        self.assertEqual(self.problem(pod("x", cipool="true", **{"cipool.worker": "cluster-a"})), "no cipool label")
        self.assertEqual(self.problem(pod("x", cipool="1")), "no cipool.worker label")
        self.assertEqual(self.problem(pod("x", cipool="1", **{"cipool.worker": "elsewhere"})),
                         "unknown cipool.worker label")
        self.assertEqual(self.problem(pod("x", **OURS, **{"cipool.runner": POD})),
                         "cipool.runner label does not match the pod name")

    def test_a_peer_worker_sharing_the_namespace_owns_its_pods(self):
        self.assertIsNone(self.problem(pod("x", cipool="1", **{"cipool.worker": "cluster-b"}), {"cluster-b"}))

    def test_malformed_pods_are_reported_not_crashed_on(self):
        for p in (None, {}, {"metadata": None}, {"metadata": {"labels": ["cipool"]}}, "pod"):
            self.assertEqual(self.problem(p), "no cipool label")

    def test_peer_labels_match_only_the_same_target(self):
        a = k8s.validate_worker("cluster-a", WORKER)
        workers = {"cluster-a": a, "cluster-b": dict(a), "cluster-c": {**a, "namespace": "other"},
                   "cluster-d": {**a, "context": "elsewhere"}}
        self.assertEqual(k8s.peer_labels(workers, "cluster-a"), {"cluster-b"})
        self.assertEqual(k8s.peer_labels(workers, "missing"), frozenset())

    def test_alert_text_counts_and_caps_the_names(self):
        found = [(f"pod-{i}", "Running", "no cipool label") for i in range(7)]
        text = k8s.identity_alert(found)
        self.assertTrue(text.startswith("7 pod(s) without CIPool identity"))
        self.assertIn("pod-4 and 2 more", text)
        self.assertNotIn("pod-5", text)


class UnidentifiedPods(unittest.TestCase):
    """SIMULATED: the backend lists the whole namespace and only reports."""

    def listing(self, *pods):
        return res(0, json.dumps({"items": list(pods)}))

    def test_lists_the_whole_namespace_and_reports_only_unidentified_pods(self):
        run = Recorder(self.listing(pod(POD, **OURS), pod("miner", "Pending"), pod("old", "Succeeded", cipool="1"),
                                    pod("Bad_Name"), pod("peer", **{"cipool": "1", "cipool.worker": "cluster-b"}),
                                    {"metadata": {"name": "odd", "labels": {}}, "status": {"phase": "Run ning"}}))
        found = backend(run).unidentified_pods({"cluster-b"})
        self.assertEqual(found, [("(invalid name)", "Running", "no cipool label"),
                                 ("miner", "Pending", "no cipool label"),
                                 ("odd", "Unknown", "no cipool label"),
                                 ("old", "Succeeded", "no cipool.worker label")])
        (cmd, stdin, _), = run.calls
        self.assertEqual(cmd[:7], ["kubectl", "--kubeconfig", "/etc/cipool/kubeconfig", "--context", "runners",
                                   "--namespace", "cipool-runners"])
        self.assertNotIn("-l", cmd, "the audit must see pods without the cipool label")
        self.assertIsNone(stdin)
        self.assertFalse(any(verb in cmd for verb in ("delete", "run", "exec")))

    def test_a_failed_or_garbled_list_raises(self):
        for r in (res(1, err="forbidden"), res(0, "not json"), res(0, json.dumps({"items": {}})), res(0, "[]")):
            with self.assertRaisesRegex(RuntimeError, "list failed"):
                backend(Recorder(r)).unidentified_pods()


class IdentityAlert(EngineCase):
    """SIMULATED: reconcile raises, keeps and resolves the unidentified-pods alert, and never deletes those pods."""

    def setUp(self):
        super().setUp()
        self.pods, self.notified, self.fail_audit = [], [], False
        self.e.notify = lambda kind, key, detail: self.notified.append((kind, key, detail))

    def kubectl(self, cmd, input=None, timeout=60):
        if "get" in cmd and "-l" not in cmd:
            self.cmds.append((cmd, input))
            if self.fail_audit:
                return res(1, err="connection refused")
            return res(0, json.dumps({"items": self.pods}))
        return super().kubectl(cmd, input, timeout)

    def alert(self):
        return self.db.one("SELECT detail, resolved_at FROM alerts WHERE kind='unidentified-pods' AND key='cluster-a'")

    def test_alert_opens_once_survives_a_failed_list_and_resolves_when_clean(self):
        self.e.reconcile_machines()
        self.assertIsNone(self.alert())
        self.pods = [pod("miner"), pod("Imposter_pod", cipool="1")]
        self.e.reconcile_machines()
        self.assertEqual(self.alert()["detail"],
                         "cluster-a: 2 pod(s) without CIPool identity in the runner namespace: (invalid name), miner")
        self.e.reconcile_machines()
        self.assertEqual(len(self.notified), 1)
        self.assertEqual(self.notified[0][:2], ("unidentified-pods", "cluster-a"))
        self.fail_audit = True
        self.e.reconcile_machines()
        self.assertIsNone(self.alert()["resolved_at"], "an API error is not evidence the pods went away")
        self.assertEqual(self.db.one("SELECT online FROM machines")["online"], 1, "the audit does not fail the probe")
        self.fail_audit, self.pods = False, []
        self.e.reconcile_machines()
        self.assertIsNotNone(self.alert()["resolved_at"])
        self.assertFalse(any("delete" in cmd for cmd, _ in self.cmds))
        self.assertEqual(self.db.q("SELECT * FROM runners"), [], "untagged pods are not adopted as runners")

    def test_pod_with_mismatched_runner_identity_is_reported_without_adoption(self):
        self.pods = [pod(POD, **{**OURS, "cipool.runner": "other-runner"})]
        self.e.run = lambda cmd, input=None, timeout=60: (
            res(0, json.dumps({"items": self.pods})) if "get" in cmd else self.kubectl(cmd, input, timeout))
        self.e.reconcile_machines()
        self.assertIsNotNone(self.alert())
        self.assertEqual(self.db.q("SELECT * FROM runners"), [])

    def test_a_tagged_pod_without_a_record_is_still_reaped_as_an_orphan(self):
        self.pods = [pod(POD, **OURS)]
        self.e.run = lambda cmd, input=None, timeout=60: (
            res(0, json.dumps({"items": self.pods})) if "get" in cmd else self.kubectl(cmd, input, timeout))
        self.e.reconcile_machines()
        self.assertEqual(self.db.one("SELECT state FROM runners WHERE name=?", (POD,))["state"], "orphan")
        self.assertIsNone(self.alert(), "tagged pods are handled by reconcile, not the identity alert")


class RbacExample(unittest.TestCase):
    """CHECKED AGAINST THE CODE: the opt-in example stays minimal and out of the default deployment."""
    DIR = os.path.join(os.path.dirname(__file__), "..", "deploy")

    def read(self, *parts):
        with open(os.path.join(self.DIR, *parts)) as f:
            return f.read()

    def test_role_grants_only_pod_lifecycle_and_attach(self):
        rbac = self.read("kubernetes-worker", "rbac.yaml")
        rules = rbac.split("rules:\n", 1)[1].split("---", 1)[0]
        self.assertEqual([line.strip() for line in rules.strip().splitlines()], [
            '- apiGroups: [""]', 'resources: ["pods"]', 'verbs: ["create", "get", "list", "watch", "delete"]',
            '- apiGroups: [""]', 'resources: ["pods/attach"]', 'verbs: ["create"]'])
        self.assertNotIn("ClusterRole", rbac)
        self.assertIn("automountServiceAccountToken: false", rbac)

    def test_namespace_enforces_restricted_and_is_not_in_the_base(self):
        self.assertIn("pod-security.kubernetes.io/enforce: restricted", self.read("kubernetes-worker", "namespace.yaml"))
        self.assertNotIn("kubernetes-worker", self.read("kubernetes", "kustomization.yaml"))


if __name__ == "__main__":
    unittest.main()
