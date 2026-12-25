"""SIMULATED: the kubernetes-namespace readiness profile and the multi-worker live scope.

A fake `run` answers kubectl; no command reaches a cluster, registry or GitHub.
"""
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from cipool import egress, kubernetes as k8s, live, readiness
from cipool.server import apply_change
from test_cipool import add_machine, add_repo, make_engine
from test_readiness import TARGET_ARGS

IMAGE = "registry.example/runner@sha256:" + "a" * 64
RUNNER = {"image": IMAGE, "uid": 1001, "gid": 1001, "entrypoint": "/usr/local/bin/cipool-runner"}
GATE = ["192.0.2.1:443", "192.0.2.3:443"]  # the API server (see FakeKubectl) plus the metadata fixture
SPEC = {"kubeconfig": "/etc/cipool/kubeconfig", "namespace": "cipool-runners", "slots": 1, "arch": "arm64",
        "egress_gate": GATE}
MINIMAL_RULES = [
    {"apiGroups": [""], "resources": ["pods"], "verbs": ["create", "delete", "get", "list", "watch"]},
    {"apiGroups": [""], "resources": ["pods/attach"], "verbs": ["create"]},
    {"apiGroups": ["authorization.k8s.io"], "resources": ["selfsubjectaccessreviews", "selfsubjectrulesreviews"],
     "verbs": ["create"]},
    {"apiGroups": ["authentication.k8s.io"], "resources": ["selfsubjectreviews"], "verbs": ["create"]},
]


def res(code=0, out="", err=""):
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)


def machine(name="cluster-a", **overrides):
    return {"name": name, "kind": "kubernetes", "enabled": 1, "slots": 1, "allowed": "",
            "backend": json.dumps(k8s.validate_worker(name, {**SPEC, **overrides}))}


def evidence(count=None, outcome="refused", public=True):
    """PROBE stdout for the public control plus `count` fixtures (default: every IPv4 fixture)."""
    count = len(egress.targets_from_args(TARGET_ARGS)) if count is None else count
    return json.dumps({"ipv6": False, "outcomes": ["connected" if public else "blocked"] + [outcome] * count})


class FakeKubectl:
    """Answers the five kubectl calls the profile makes, in any order, by recognizing their arguments."""

    def __init__(self, *, can_i="yes", rules=MINIMAL_RULES, incomplete=False, privileged=None, runner_pod=None,
                 probe=None, token=None, probes_listed=()):
        self.can_i, self.rules, self.incomplete = can_i, rules, incomplete
        self.privileged = privileged or res(1, err='pods "x" is forbidden: violates PodSecurity "restricted:latest"')
        self.runner_pod = runner_pod or res(0, out="pod/x")
        self.token = token or res(1, err='pods "x" is forbidden: ValidatingAdmissionPolicy '
                                         "'cipool-runner-pod-policy' with binding 'b' denied request")
        self.cluster = {}  # "verb resource" -> "yes" to simulate a broad grant
        self.namespace_rules = {}  # namespace -> rules for that SelfSubjectRulesReview
        self.probes_listed = list(probes_listed)
        self.probe = probe  # None: answer like the real probe, one outcome per probe sent
        self.calls = []

    def __call__(self, argv, input=None, timeout=60):
        self.calls.append((argv, input))
        assert argv[0] == "kubectl" and "--namespace" in argv
        if "config" in argv and "view" in argv:
            return res(0, out=getattr(self, "server", "https://192.0.2.1:443"))
        if "can-i" in argv and "--all-namespaces" in argv:
            key = " ".join(argv[argv.index("can-i") + 1:argv.index("can-i") + 3])
            answer = self.cluster.get(key, "no")
            return res(0 if answer == "yes" else 1, out=answer + "\n")
        if "can-i" in argv:
            return res(0 if self.can_i == "yes" else 1, out=self.can_i + "\n")
        if argv[argv.index("--namespace") + 2] == "create":
            review = json.loads(input)
            assert review["kind"] == "SelfSubjectRulesReview"
            namespace = review["spec"]["namespace"]
            rules = self.rules if namespace == "cipool-runners" else self.namespace_rules.get(namespace, MINIMAL_RULES[2:])
            return res(0, out=json.dumps({"status": {"resourceRules": rules, "incomplete": self.incomplete}}))
        if "--dry-run=server" in argv:
            overrides = json.loads(next(a for a in argv if a.startswith("--overrides="))[len("--overrides="):])
            if overrides["spec"]["containers"][0]["securityContext"].get("privileged"):
                return self.privileged
            return self.token if overrides["spec"]["automountServiceAccountToken"] else self.runner_pod
        if "get" in argv and any(a.endswith(f"{k8s.READINESS_LABEL}=1") for a in argv):
            return res(0, out=json.dumps({"items": self.probes_listed}))
        if "delete" in argv:
            return res(0, out="pod deleted")
        if "--rm" in argv:
            if isinstance(self.probe, BaseException):
                raise self.probe
            return self.probe or res(0, out=evidence(count=len(json.loads(input)) - 1))
        raise AssertionError(f"unexpected kubectl call {argv}")


def k8s_rows(run, targets=True, probe=True, image_ok=True, row=None, now=1.0, listening=lambda host, port: True):
    targets = egress.targets_from_args(TARGET_ARGS) if targets else None
    checks = list(readiness.kubernetes_checks("cluster-a", row or machine(), RUNNER, image_ok, probe, lambda: now,
                                              targets, run, listening=listening))
    return {c["check"]: c for c in checks}


class AccessRules(unittest.TestCase):
    def test_minimal_pod_rules_pass(self):
        self.assertEqual(k8s.access_problems(MINIMAL_RULES, False), [])

    def test_the_optional_metrics_components_are_accepted_and_grant_no_pod_access(self):
        figures = [{"apiGroups": ["metrics.k8s.io"], "resources": ["pods"], "verbs": ["get", "list"]},
                   {"apiGroups": ["metrics.k8s.io"], "resources": ["nodes"], "verbs": ["get"]},
                   {"apiGroups": [""], "resources": ["nodes"], "verbs": ["get"]}]
        self.assertEqual(k8s.access_problems(MINIMAL_RULES + figures, False), [])
        self.assertIn("nodes: get,list", k8s.access_problems(
            [*MINIMAL_RULES, {"apiGroups": [""], "resources": ["nodes"], "verbs": ["get", "list"]}], False))
        self.assertIn("missing pods: create,delete,get,list,watch", k8s.access_problems(figures, False))

    def test_name_restricted_rules_do_not_count_as_grants(self):
        named_delete = [{"apiGroups": [""], "resources": ["pods"], "verbs": ["create", "get", "list", "watch"]},
                        {"apiGroups": [""], "resources": ["pods"], "verbs": ["delete"], "resourceNames": ["old-pod"]},
                        *MINIMAL_RULES[1:]]
        self.assertIn("missing pods: create,delete,get,list,watch", k8s.access_problems(named_delete, False))

    def test_stale_probe_names_respect_the_grace_period(self):
        now = 2_000_000_000
        fresh = {"metadata": {"name": "cipool-readiness-a-probe", "creationTimestamp": "2033-05-18T03:33:00Z"}}
        old = {"metadata": {"name": "cipool-readiness-b-probe", "creationTimestamp": "2033-05-18T03:20:00Z"}}
        bad = {"metadata": {"name": "Bad_Name", "creationTimestamp": "2000-01-01T00:00:00Z"}}
        self.assertEqual(k8s.stale_probe_names([fresh, old, bad, None], now), ["cipool-readiness-b-probe"])

    def test_broader_missing_or_incomplete_rules_fail(self):
        cases = {
            "secrets": MINIMAL_RULES + [{"apiGroups": [""], "resources": ["secrets"], "verbs": ["get"]}],
            "wildcard verb": MINIMAL_RULES + [{"apiGroups": [""], "resources": ["pods"], "verbs": ["*"]}],
            "wildcard resource": MINIMAL_RULES + [{"apiGroups": ["*"], "resources": ["*"], "verbs": ["get"]}],
            "pod exec": MINIMAL_RULES + [{"apiGroups": [""], "resources": ["pods/exec"], "verbs": ["create"]}],
            "patch pods": MINIMAL_RULES + [{"apiGroups": [""], "resources": ["pods"], "verbs": ["patch"]}],
            "no attach": [r for r in MINIMAL_RULES if r["resources"] != ["pods/attach"]],
            "no delete": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["create"]}] + MINIMAL_RULES[1:],
            "no list": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["create", "delete", "get", "watch"]}]
            + MINIMAL_RULES[1:],
        }
        for name, rules in cases.items():
            with self.subTest(name):
                self.assertNotEqual(k8s.access_problems(rules, False), [])
        self.assertIn("the API marked the rules review incomplete", k8s.access_problems(MINIMAL_RULES, True))


class ProbeResources(unittest.TestCase):
    def test_readiness_probes_with_the_resources_dispatch_uses(self):
        cfg = {"runner": dict(RUNNER, memory="1g", cpus="1"), "discovery_interval_s": 300,
               "placement": {"enabled": True, "cpus_per_runner": 2.0, "memory_mib_per_runner": 4096,
                             "reserve_cpus": 0.25, "reserve_memory_mib": 512}}
        run = FakeKubectl()
        with patch.object(readiness, "github_checks", return_value=[]), \
                patch.object(egress, "endpoint_listening", return_value=True), \
                patch.object(readiness, "tailscale_check", return_value=readiness.result(
                    "tailscale_version", "controller", "not_applicable", "t", "t", required=False)):
            readiness.report(cfg, "alice/api", "cluster-a", {}, machine(), probe_worker=True,
                             egress_targets=egress.targets_from_args(TARGET_ARGS), run=run)
        argv = next(a for a, _ in run.calls if "--rm" in a)
        overrides = json.loads(next(a for a in argv if a.startswith("--overrides="))[len("--overrides="):])
        self.assertEqual(overrides["spec"]["containers"][0]["resources"]["limits"]["memory"], "4096Mi")
        from cipool import capacity
        self.assertEqual(capacity.dispatch_runner(cfg["runner"], capacity.limits(cfg["placement"]))["memory"], "4096m")


class ProbePods(unittest.TestCase):
    def test_probe_pod_is_the_runner_pod_with_a_probe_command_and_no_runner_identity(self):
        worker = {**k8s.validate_worker("cluster-a", dict(SPEC)), "machine": "cluster-a"}
        spec = k8s.readiness_overrides("cipool-readiness-x", worker, RUNNER, ["node", "-e", "1"])
        runner = k8s.pod_overrides("cipool-readiness-x", "", worker, RUNNER)
        labels = spec["metadata"]["labels"]
        self.assertEqual(labels[k8s.READINESS_LABEL], "1")
        self.assertEqual({k: v for k, v in labels.items() if k != k8s.READINESS_LABEL},
                         runner["metadata"]["labels"], "NetworkPolicies see the probe exactly as a runner")
        self.assertEqual(labels["cipool.worker"], "cluster-a")
        self.assertEqual(spec["spec"]["containers"][0]["command"], ["node", "-e", "1"])
        self.assertEqual(spec["spec"]["activeDeadlineSeconds"], k8s.PROBE_DEADLINE_S)
        for key in ("securityContext", "automountServiceAccountToken", "nodeSelector"):
            self.assertEqual(spec["spec"][key], runner["spec"][key])
        self.assertEqual(spec["spec"]["containers"][0]["securityContext"],
                         runner["spec"]["containers"][0]["securityContext"])
        self.assertIsNone(k8s.pod_identity_problem({"metadata": {"name": "cipool-readiness-x", "labels": labels}},
                                                   "cluster-a"), "the namespace audit accepts a probe pod")

    def test_privileged_spec_is_what_restricted_pod_security_refuses(self):
        worker = {**k8s.validate_worker("cluster-a", dict(SPEC)), "machine": "cluster-a"}
        spec = k8s.privileged_overrides("cipool-readiness-p", "alice/api", worker, RUNNER)["spec"]
        self.assertTrue(spec["containers"][0]["securityContext"]["privileged"])
        self.assertFalse(spec["automountServiceAccountToken"], "a token rule alone must not explain the refusal")
        self.assertEqual(spec["securityContext"]["runAsUser"], 0)


class KubernetesProfile(unittest.TestCase):
    def test_isolated_namespace_passes_every_required_check(self):
        run = FakeKubectl()
        rows = k8s_rows(run)
        for check in ("worker_connection", "k8s_access", "k8s_admission", "image_pull", "egress"):
            self.assertEqual(rows[check]["status"], "pass", check)
            self.assertTrue(rows[check]["required"])
        self.assertEqual(rows["egress_tailnet_ipv4"]["status"], "pass")
        probe_argv, probe_input = next((a, i) for a, i in run.calls if "--rm" in a)
        self.assertIn("--kubeconfig", probe_argv)
        self.assertIn(f"--image={IMAGE}", probe_argv)
        self.assertEqual(len(json.loads(probe_input)), 1 + len(TARGET_ARGS), "public control plus every fixture")
        overrides = json.loads(next(a for a in probe_argv if a.startswith("--overrides="))[len("--overrides="):])
        self.assertEqual(overrides["spec"]["initContainers"][0]["name"], k8s.GATE_CONTAINER,
                         "the probe pod waits at the gate like a runner")
        self.assertNotIn("100.", json.dumps(rows), "fixture addresses never appear in the report")

    def test_admitted_privileged_pod_fails(self):
        rows = k8s_rows(FakeKubectl(privileged=res(0, out="pod/x")))
        self.assertEqual(rows["k8s_admission"]["status"], "fail")

    def test_quota_or_unrelated_refusals_do_not_prove_policy(self):
        quota = res(1, err='pods "x" is forbidden: exceeded quota: cipool-runner-pods')
        for kwargs in ({"privileged": quota}, {"token": quota},
                       {"privileged": res(1, err='pods "x" is forbidden: User cannot create pods')}):
            with self.subTest(kwargs=kwargs):
                rows = k8s_rows(FakeKubectl(**kwargs))
                self.assertEqual(rows["k8s_admission"]["status"], "unknown")

    def test_missing_priority_class_fails_with_its_own_reason(self):
        # Kubernetes resolves the class before other admission, so all three dry runs are refused with this text.
        missing = res(1, err='Error from server (Forbidden): pods "x" is forbidden: no PriorityClass with name '
                             'cipool-runner was found')
        rows = k8s_rows(FakeKubectl(privileged=missing, token=missing, runner_pod=missing),
                        row=machine(priority_class="cipool-runner"))
        self.assertEqual(rows["k8s_admission"]["status"], "fail")
        self.assertIn("priority_class", rows["k8s_admission"]["reason"])

    def test_grants_outside_the_runner_namespace_fail_access(self):
        for setup in ({"cluster": {"get secrets": "yes"}}, {"cluster": {"* *": "yes"}},
                      {"namespace_rules": {"kube-system": MINIMAL_RULES[2:] + [
                          {"apiGroups": [""], "resources": ["secrets"], "verbs": ["get"]}]}},
                      {"namespace_rules": {"default": MINIMAL_RULES}}):
            with self.subTest(setup=setup):
                run = FakeKubectl()
                for key, value in setup.items():
                    setattr(run, key, value)
                rows = k8s_rows(run)
                self.assertEqual(rows["k8s_access"]["status"], "fail")

    def test_missing_runner_pod_policy_fails_even_with_pod_security(self):
        """Restricted Pod Security allows a service account token; only the CIPool runner pod policy refuses it."""
        rows = k8s_rows(FakeKubectl(token=res(0, out="pod/x")))
        self.assertEqual(rows["k8s_admission"]["status"], "fail")
        self.assertIn("runner pod policy", rows["k8s_admission"]["reason"])

    def test_probe_forces_a_registry_pull(self):
        run = FakeKubectl()
        k8s_rows(run)
        argv = next(a for a, _ in run.calls if "--rm" in a)
        overrides = json.loads(next(a for a in argv if a.startswith("--overrides="))[len("--overrides="):])
        self.assertEqual(overrides["spec"]["containers"][0]["imagePullPolicy"], "Always")

    def test_negative_specimens_differ_from_the_runner_spec_in_one_field(self):
        worker = {**k8s.validate_worker("cluster-a", dict(SPEC)), "machine": "cluster-a"}
        runner = k8s.pod_overrides("p", "alice/api", worker, RUNNER)
        token = k8s.token_overrides("p", "alice/api", worker, RUNNER)
        self.assertEqual({**token["spec"], "automountServiceAccountToken": False}, runner["spec"])
        self.assertEqual(token["metadata"], runner["metadata"])
        privileged = k8s.privileged_overrides("p", "alice/api", worker, RUNNER)
        self.assertEqual(privileged["metadata"], runner["metadata"])
        self.assertEqual(privileged["spec"]["containers"][0]["command"], runner["spec"]["containers"][0]["command"])

    def test_pod_subresources_in_other_namespaces_fail_access(self):
        run = FakeKubectl()
        run.namespace_rules = {"kube-system": MINIMAL_RULES[2:] + [
            {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]}]}
        rows = k8s_rows(run)
        self.assertEqual(rows["k8s_access"]["status"], "fail")
        self.assertIn("kube-system: pods/log", rows["k8s_access"]["reason"])

    def test_admission_accepts_the_unmodified_runner_spec(self):
        run = FakeKubectl()
        k8s_rows(run)
        specs = [json.loads(next(a for a in argv if a.startswith("--overrides="))[len("--overrides="):])
                 for argv, _ in run.calls if "--dry-run=server" in argv]
        runner_spec = next(s for s in specs if not s["spec"]["automountServiceAccountToken"]
                           and not s["spec"]["containers"][0]["securityContext"].get("privileged"))
        self.assertEqual(runner_spec["spec"]["activeDeadlineSeconds"], k8s.MAX_JOB_SECONDS)
        self.assertEqual(runner_spec["spec"]["containers"][0]["command"], [RUNNER["entrypoint"]])
        self.assertNotIn(k8s.READINESS_LABEL, runner_spec["metadata"]["labels"])

    def test_incomplete_review_of_another_namespace_fails_access(self):
        run = FakeKubectl()
        real = run.__call__

        def incomplete_elsewhere(argv, input=None, timeout=60):
            r = real(argv, input, timeout)
            body_in = json.loads(input) if input else None
            if isinstance(body_in, dict) and body_in.get("spec", {}).get("namespace") == "kube-system":
                body = json.loads(r.stdout)
                body["status"]["incomplete"] = True
                return res(0, out=json.dumps(body))
            return r
        rows = k8s_rows(incomplete_elsewhere)
        self.assertEqual(rows["k8s_access"]["status"], "fail")

    def test_stale_probe_pods_are_removed_before_probing(self):
        old = {"metadata": {"name": "cipool-readiness-old-probe", "creationTimestamp": "2000-01-01T00:00:00Z"}}
        run = FakeKubectl(probes_listed=[old])
        k8s_rows(run, now=2_000_000_000)
        deletes = [a for a, _ in run.calls if "delete" in a]
        self.assertEqual(len(deletes), 1)
        self.assertIn("cipool-readiness-old-probe", deletes[0])
        first_dry_run = next(i for i, c in enumerate(run.calls) if "--dry-run=server" in c[0])
        self.assertLess(run.calls.index(next(c for c in run.calls if "delete" in c[0])), first_dry_run,
                        "cleanup frees the quota before the admission dry runs")

    def test_refusal_for_a_non_policy_reason_or_quota_is_not_a_pass(self):
        rows = k8s_rows(FakeKubectl(privileged=res(1, err="Unable to connect to the server")))
        self.assertEqual(rows["k8s_admission"]["status"], "unknown")
        rows = k8s_rows(FakeKubectl(runner_pod=res(1, err='exceeded quota: cipool-runner-pods')))
        self.assertEqual(rows["k8s_admission"]["status"], "unknown")
        self.assertIn("quota", rows["k8s_admission"]["reason"])

    def test_broad_credential_fails_access(self):
        rows = k8s_rows(FakeKubectl(rules=MINIMAL_RULES + [{"apiGroups": [""], "resources": ["secrets"],
                                                            "verbs": ["list"]}]))
        self.assertEqual(rows["k8s_access"]["status"], "fail")
        self.assertIn("secrets", rows["k8s_access"]["reason"])

    def test_reachable_private_target_fails_egress(self):
        rows = k8s_rows(FakeKubectl(probe=res(0, out=evidence(outcome="connected"))))
        self.assertEqual(rows["image_pull"]["status"], "pass")
        self.assertEqual(rows["egress"]["status"], "fail")

    def test_denial_counts_only_while_the_controller_sees_the_fixture(self):
        """A stopped fixture also refuses: without the controller's listening check a denial proves nothing."""
        for outcome in ("refused", "blocked"):
            with self.subTest(outcome=outcome):
                rows = k8s_rows(FakeKubectl(probe=res(0, out=evidence(outcome=outcome))))
                self.assertEqual(rows["egress"]["status"], "pass")
                rows = k8s_rows(FakeKubectl(probe=res(0, out=evidence(outcome=outcome))),
                                listening=lambda host, port: host != "192.0.2.2")
                self.assertEqual(rows["egress_lan_ipv4"]["status"], "unknown")
                self.assertEqual(rows["egress"]["status"], "unknown")
                self.assertEqual(rows["egress_tailnet_ipv4"]["status"], "pass")

    def test_probe_that_never_ran_proves_neither_pull_nor_egress(self):
        for probe in (res(1, err="ErrImagePull"), res(0, out="not json"), TimeoutError("kubectl timed out")):
            with self.subTest(probe=probe):
                rows = k8s_rows(FakeKubectl(probe=probe))
                self.assertEqual(rows["image_pull"]["status"], "unknown")
                self.assertEqual(rows["egress"]["status"], "unknown")

    def test_refused_connection_stops_before_any_pod_is_created(self):
        run = FakeKubectl(can_i="no")
        rows = k8s_rows(run)
        self.assertEqual(rows["worker_connection"]["status"], "fail")
        for check in ("k8s_access", "k8s_admission", "image_pull", "egress"):
            self.assertEqual(rows[check]["status"], "unknown")
        self.assertFalse(any("run" in argv for argv, _ in run.calls))

    def test_without_probe_or_fixtures_nothing_passes(self):
        run = FakeKubectl()
        rows = k8s_rows(run, probe=False)
        self.assertTrue(all(row["status"] == "unknown" for row in rows.values()))
        self.assertEqual(run.calls, [])
        run = FakeKubectl()
        rows = k8s_rows(run, targets=False)
        self.assertEqual(rows["image_pull"]["status"], "unknown", "the probe needs the fixtures and the gate")
        self.assertEqual(rows["egress"]["status"], "unknown")
        self.assertFalse(any("--rm" in argv for argv, _ in run.calls))

    def test_report_selects_the_profile_by_worker_kind(self):
        cfg = {"runner": RUNNER, "discovery_interval_s": 300}
        with patch.object(readiness, "github_checks", return_value=[]), \
                patch.object(egress, "endpoint_listening", return_value=True), \
                patch.object(readiness, "tailscale_check",
                             return_value=readiness.result("tailscale_version", "controller", "not_applicable",
                                                           "t", "t", required=False)):
            value = readiness.report(cfg, "alice/api", "cluster-a", {}, machine(), probe_worker=True,
                                     egress_targets=egress.targets_from_args(TARGET_ARGS), run=FakeKubectl())
        self.assertEqual(value["profile"], readiness.KUBERNETES_PROFILE)
        self.assertTrue(value["ready"])


class EgressGate(unittest.TestCase):
    def worker(self, **overrides):
        return {**k8s.validate_worker("cluster-a", {**SPEC, **overrides}), "machine": "cluster-a"}

    def test_gate_init_container_matches_the_runner(self):
        spec = k8s.pod_overrides("cipool-x", "alice/api", self.worker(), dict(RUNNER, read_only_root=True))["spec"]
        (gate,) = spec["initContainers"]
        runner = spec["containers"][0]
        self.assertEqual(gate["name"], k8s.GATE_CONTAINER)
        self.assertEqual(gate["image"], IMAGE)
        self.assertEqual(gate["securityContext"], runner["securityContext"])
        self.assertNotIn("stdin", gate, "the JIT config goes to the runner container only")
        self.assertEqual(gate["command"][:2], [egress.NODE, "-e"])
        self.assertIn('[["192.0.2.1", 443], ["192.0.2.3", 443]]', gate["command"][2])

    def test_no_gate_without_the_setting(self):
        spec = k8s.pod_overrides("cipool-x", "alice/api", self.worker(egress_gate=None), RUNNER)["spec"]
        self.assertNotIn("initContainers", spec)

    def test_gate_setting_is_validated(self):
        self.assertEqual(self.worker(egress_gate="[2001:db8:0::1]:443")["egress_gate"], ["[2001:db8::1]:443"])
        for bad in ("127.0.0.1:80", "example.invalid:443", "192.0.2.1", "192.0.2.1:0", 443, [],
                    ["192.0.2.1:443", "192.0.2.1:443"], [f"192.0.2.{i}:443" for i in range(1, 10)]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.worker(egress_gate=bad)

    def test_gate_must_be_the_workers_api_server(self):
        run = FakeKubectl()
        run.server = "https://198.51.100.9:6443"
        rows = k8s_rows(run)
        self.assertEqual(rows["k8s_egress_gate"]["status"], "fail")
        self.assertIn("API server", rows["k8s_egress_gate"]["reason"])
        run = FakeKubectl()
        run.server = "not a url"
        self.assertEqual(k8s_rows(run)["k8s_egress_gate"]["status"], "unknown")

    def test_a_fixture_that_stops_during_the_probe_does_not_count(self):
        seen = {}

        def flaky(host, port):
            seen[host] = seen.get(host, 0) + 1
            return not (host == "192.0.2.2" and seen[host] > 1)  # the lan fixture stops after the first check
        rows = k8s_rows(FakeKubectl(), listening=flaky)
        self.assertEqual(rows["egress_lan_ipv4"]["status"], "unknown")
        self.assertEqual(rows["egress"]["status"], "unknown")
        self.assertEqual(seen["192.0.2.2"], 2, "checked before and after the probe")

    def test_readiness_requires_a_listening_gate(self):
        self.assertEqual(k8s_rows(FakeKubectl())["k8s_egress_gate"]["status"], "pass")
        rows = k8s_rows(FakeKubectl(), row=machine(egress_gate=None))
        self.assertEqual(rows["k8s_egress_gate"]["status"], "fail")
        rows = k8s_rows(FakeKubectl(), listening=lambda host, port: host != "192.0.2.3")
        self.assertEqual(rows["k8s_egress_gate"]["status"], "fail")
        self.assertTrue(rows["k8s_egress_gate"]["required"])
        rows = k8s_rows(FakeKubectl(), row=machine(egress_gate="192.0.2.1:443"))
        self.assertEqual(rows["k8s_egress_gate"]["status"], "fail", "the API server alone could carry its own ACL")

    def test_api_server_matching_normalises_addresses_and_names(self):
        run = FakeKubectl()
        run.server = "https://[2001:db8:0:0::1]:443"
        rows = k8s_rows(run, row=machine(egress_gate=["[2001:db8::1]:443", "192.0.2.3:443"]))
        self.assertEqual(rows["k8s_egress_gate"]["status"], "pass")
        run = FakeKubectl()
        run.server = "https://api.example.test:443"
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("192.0.2.1", 443))]):
            self.assertEqual(k8s_rows(run)["k8s_egress_gate"]["status"], "pass")

    def test_launch_is_refused_while_the_gate_endpoint_is_down(self):
        from cipool import machines
        run = FakeKubectl()
        backend = k8s.KubernetesBackend(machine(), RUNNER, run=run)
        with patch.object(egress, "endpoint_listening", return_value=False), \
                self.assertRaises(machines.LaunchRefused):
            backend.start("cipool-cluster-a-0123456789abcdef", "alice/api", "eyJh" + "Q" * 40)
        self.assertFalse(any("run" in argv for argv, _ in run.calls), "nothing is launched")

    def test_docker_keeps_a_refusal_inconclusive(self):
        count = len(TARGET_ARGS)
        launch = lambda _stdin: res(0, out=json.dumps({"ipv6": False, "outcomes": ["connected"] + ["refused"] * count}))
        status, _reason, _rows = egress.checks(None, RUNNER, egress.targets_from_args(TARGET_ARGS), launch=launch)
        self.assertEqual(status, "unknown", "nothing may be listening")

    def test_gate_script_releases_only_when_every_endpoint_is_denied(self):
        script = egress.gate_script([("192.0.2.1", 443), ("192.0.2.3", 80)])
        self.assertIn("if(!open.some(Boolean))process.exit(0)", script)
        self.assertIn("policy not in force", script)
        self.assertIn('[["192.0.2.1", 443], ["192.0.2.3", 80]]', script)

    def test_endpoint_listening_never_raises(self):
        self.assertFalse(egress.endpoint_listening("192.0.2.1", 443, timeout=0.01))
        self.assertFalse(egress.endpoint_listening("not-an-ip", "x"))

    def test_probe_ignores_link_local_ipv6(self):
        self.assertIn("!/^fe[89ab]/i.test(entry.address)", egress.PROBE)


class EngineCleanup(unittest.TestCase):
    def test_namespace_audit_removes_stale_probe_pods_and_survives_api_errors(self):
        from unittest.mock import Mock
        e, db, _, _ = make_engine(live=False)
        self.addCleanup(db._mem.close)
        ex = Mock()
        ex.unidentified_pods.return_value = []
        e._audit_pod_identity({"name": "cluster-a"}, ex)
        ex.remove_stale_probes.assert_called_once()
        ex.remove_stale_probes.side_effect = RuntimeError("Kubernetes list failed")
        e._audit_pod_identity({"name": "cluster-a"}, ex)
        self.assertEqual(ex.unidentified_pods.call_count, 2, "the identity audit still runs")


class MultiWorkerScope(unittest.TestCase):
    def setUp(self):
        self.e, self.db, _, _ = make_engine(live=False)
        self.addCleanup(self.db._mem.close)
        self.cfg = self.e.cfg
        self.cfg["readiness"] = {"repository": "alice/api", "workers": ["box", "box2"], "egress_targets": TARGET_ARGS}
        add_repo(self.db, "alice/api")
        add_machine(self.db, "box")
        add_machine(self.db, "box2")
        self.db.x("UPDATE machines SET kind=?", (k8s.KIND,))
        self.db.live_guard = lambda: live.active(self.cfg, self.db)

    def test_scope_parsing_and_phrase(self):
        self.assertEqual(live.scope(self.cfg), (("alice/api",), ("box", "box2")))
        self.assertEqual(live.confirmation(self.cfg), "GO LIVE alice/api box box2")
        single = {"repository": "alice/api", "worker": "box"}
        self.assertEqual(live.confirmation({"readiness": single}), "GO LIVE alice/api box", "unchanged for one worker")
        for invalid in ({"repository": "alice/api", "worker": "box", "workers": ["box"]},
                        {"repository": "alice/api", "workers": []},
                        {"repository": "alice/api", "workers": ["box", "box"]},
                        {"repository": "alice/api", "workers": "box"},
                        {"repository": "alice/api", "workers": ["box", "a/b"]},
                        {"repository": "alice/api", "workers": [f"w{i}" for i in range(live.MAX_WORKERS + 1)]}):
            with self.subTest(invalid=invalid):
                self.assertIsNone(live.confirmation({"readiness": invalid}))

    def test_every_worker_must_pass_and_reports_each(self):
        calls = []

        def per_worker(cfg, repo, worker, stored, machine, **kwargs):
            calls.append(worker)
            status = "fail" if worker == "box2" else "pass"
            return {"profile": "kubernetes-namespace",
                    "checks": [readiness.result("app_installation", repo, "pass", "s", "s"),
                               readiness.result("image_pull", worker, status, "s", "s")]}
        with patch.object(readiness, "report", side_effect=per_worker):
            decision = live.enable(self.e, "GO LIVE alice/api box box2")
        self.assertEqual(calls, ["box", "box2"])
        self.assertFalse(decision["ready"])
        self.assertFalse(self.db.is_live())
        pulls = [c for c in decision["checks"] if c["check"] == "image_pull"]
        self.assertEqual([(c["scope"], c["status"]) for c in pulls], [("box", "pass"), ("box2", "fail")])
        self.assertEqual(sum(c["check"] == "app_installation" for c in decision["checks"]), 1,
                         "repository-level checks appear once")
        self.assertEqual(decision["workers"], ["box", "box2"])
        self.assertEqual(decision["profile"], "kubernetes-namespace")

    def test_all_workers_passing_goes_live_and_an_unlisted_worker_breaks_exclusivity(self):
        passing = {"profile": "kubernetes-namespace",
                   "checks": [readiness.result("image_pull", "x", "pass", "s", "s")]}
        with patch.object(readiness, "report", return_value=passing):
            self.assertTrue(live.enable(self.e, "GO LIVE alice/api box box2")["ready"])
        self.assertTrue(self.db.is_live())
        self.assertTrue(live.active(self.cfg, self.db))
        add_machine(self.db, "box3")
        self.assertFalse(live.active(self.cfg, self.db), "a third enabled worker invalidates the approval")

    def test_live_drain_and_resume_leave_other_cluster_available(self):
        passing = {"profile": "kubernetes-namespace",
                   "checks": [readiness.result("image_pull", "x", "pass", "s", "s")]}
        with patch.object(readiness, "report", return_value=passing):
            self.assertTrue(live.enable(self.e, live.confirmation(self.cfg))["ready"])
        with self.db.operation("mode"):
            for enabled in (False, True):
                self.assertIsNone(apply_change(self.db, "machine", {"name": "box", "enabled": enabled}, cfg=self.cfg))
                self.assertTrue(self.db.is_live())
                self.assertEqual([m["name"] for m in self.e._free_machines()], ["box2"])
        self.db.x("UPDATE machines SET probe_checked_at=? WHERE name='box'", (self.e.now(),))
        self.assertEqual({m["name"] for m in self.e._free_machines()}, {"box", "box2"})

    def test_a_later_failure_of_a_shared_check_is_kept(self):
        """Repository access passes for the first worker's report and fails for the second: live must not open."""
        def per_worker(cfg, repo, worker, stored, machine, **kwargs):
            status = "pass" if worker == "box" else "fail"
            return {"profile": "kubernetes-namespace",
                    "checks": [readiness.result("repository_access", repo, status, "s", "s"),
                               readiness.result("image_pull", worker, "pass", "s", "s")]}
        with patch.object(readiness, "report", side_effect=per_worker):
            decision = live.enable(self.e, "GO LIVE alice/api box box2")
        access = [c for c in decision["checks"] if c["check"] == "repository_access"]
        self.assertEqual([c["status"] for c in access], ["fail"])
        self.assertFalse(decision["ready"])
        self.assertFalse(self.db.is_live())

    def test_disabled_listed_worker_is_skipped_not_failed(self):
        """Like a disabled listed repository: it starts no runner and does not block the others."""
        self.db.x("UPDATE machines SET enabled=0 WHERE name='box2'")
        state = live.inventory(self.db.q, ("alice/api",), ("box", "box2"))
        checks = live.scope_checks(self.cfg, ("alice/api",), ("box", "box2"), state)
        rows = {(c["check"], c["scope"]): (c["status"], c["required"]) for c in checks}
        self.assertEqual(rows[("worker_admission", "box")], ("pass", True))
        self.assertEqual(rows[("worker_admission", "box2")], ("not_applicable", False))
        self.assertEqual(rows[("enabled_workers", "controller")], ("pass", True))
        self.assertTrue(readiness.passed(checks))
        self.db.x("UPDATE machines SET enabled=0 WHERE name='box'")
        state = live.inventory(self.db.q, ("alice/api",), ("box", "box2"))
        checks = live.scope_checks(self.cfg, ("alice/api",), ("box", "box2"), state)
        self.assertFalse(readiness.passed(checks), "at least one listed worker must be enabled")

    def test_stamp_covers_each_workers_backend(self):
        before = live.stamp(self.cfg, self.db.q)
        self.db.x("UPDATE machines SET backend='{\"namespace\":\"other\"}' WHERE name='box2'")
        self.assertNotEqual(live.stamp(self.cfg, self.db.q), before)

    def test_backend_changed_during_readiness_is_not_approved(self):
        """The probes ran against one namespace; if a worker's backend changes before approval, live stays off."""
        def probe_then_change(cfg, repo, worker, stored, machine, **kwargs):
            if worker == "box2":
                self.db.x("UPDATE machines SET backend='{\"namespace\":\"other\"}' WHERE name='box2'")
            return {"profile": "kubernetes-namespace",
                    "checks": [readiness.result("image_pull", worker, "pass", "s", "s")]}
        with patch.object(readiness, "report", side_effect=probe_then_change):
            decision = live.enable(self.e, "GO LIVE alice/api box box2")
        self.assertFalse(self.db.is_live())
        self.assertEqual({c["check"]: c["status"] for c in decision["checks"]}.get("scope_changed"), "unknown")


class MultiRepositoryScope(unittest.TestCase):
    """Several repositories share the approved workers under one live approval."""
    REPOS = ["alice/api", "bob/web"]
    PHRASE = "GO LIVE alice/api bob/web box box2"

    def setUp(self):
        self.e, self.db, _, _ = make_engine(live=False)
        self.addCleanup(self.db._mem.close)
        self.cfg = self.e.cfg
        self.cfg["readiness"] = {"repositories": list(self.REPOS), "workers": ["box", "box2"],
                                 "egress_targets": TARGET_ARGS}
        for repo in self.REPOS:
            add_repo(self.db, repo)
        add_machine(self.db, "box")
        add_machine(self.db, "box2")
        self.db.x("UPDATE machines SET kind=?", (k8s.KIND,))
        self.db.live_guard = lambda: live.active(self.cfg, self.db)

    def go_live(self, repo_status="pass"):
        worker_calls, repo_calls = [], []

        def per_worker(cfg, repo, worker, stored, machine, **kwargs):
            worker_calls.append((repo, worker))
            return {"profile": "kubernetes-namespace",
                    "checks": [readiness.result("app_installation", repo, "pass", "s", "s"),
                               readiness.result("image_pull", worker, "pass", "s", "s")]}

        def per_repo(cfg, repo, stored, **kwargs):
            repo_calls.append(repo)
            return [readiness.result("app_installation", repo, repo_status, "s", "s")]
        with patch.object(readiness, "report", side_effect=per_worker), \
                patch.object(readiness, "repository_checks", side_effect=per_repo):
            decision = live.enable(self.e, self.PHRASE)
        return decision, worker_calls, repo_calls

    def test_scope_and_phrase_list_every_repository_then_every_worker(self):
        self.assertEqual(live.scope(self.cfg), (("alice/api", "bob/web"), ("box", "box2")))
        self.assertEqual(live.confirmation(self.cfg), self.PHRASE)
        for invalid in ({"repository": "alice/api", "repositories": ["bob/web"], "worker": "box"},
                        {"repositories": [], "worker": "box"},
                        {"repositories": ["alice/api", "Alice/API"], "worker": "box"},
                        {"repositories": "alice/api", "worker": "box"},
                        {"repositories": ["alice"], "worker": "box"},
                        {"repositories": [f"o/r{i}" for i in range(live.MAX_REPOSITORIES + 1)], "worker": "box"}):
            with self.subTest(invalid=invalid):
                self.assertIsNone(live.confirmation({"readiness": invalid}))

    def test_probes_each_worker_once_and_checks_each_other_repository(self):
        decision, worker_calls, repo_calls = self.go_live()
        self.assertTrue(decision["ready"], decision["checks"])
        self.assertEqual(worker_calls, [("alice/api", "box"), ("alice/api", "box2")])
        self.assertEqual(repo_calls, ["bob/web"])
        self.assertEqual(decision["repositories"], self.REPOS)
        self.assertEqual(decision["repository"], "alice/api bob/web")
        self.assertTrue(self.db.is_live())

    def test_generator_evidence_keeps_every_result(self):
        def per_repo(cfg, repo, stored, **kwargs):
            yield readiness.result("app_config", "controller", "configured", "s", "s", required=False)
            yield readiness.result("app_installation", repo, "pass", "s", "s")
            yield readiness.result("repository_access", repo, "fail", "s", "s")
        passing = {"profile": "kubernetes-namespace", "checks": [readiness.result("image_pull", "x", "pass", "s", "s")]}
        with patch.object(readiness, "report", return_value=passing), \
                patch.object(readiness, "repository_checks", side_effect=per_repo):
            decision = live.enable(self.e, self.PHRASE)
        rows = {(c["check"], c["scope"]): c["status"] for c in decision["checks"]}
        self.assertEqual(rows[("app_installation", "bob/web")], "pass")
        self.assertEqual(rows[("repository_access", "bob/web")], "fail")
        self.assertFalse(decision["ready"])

    def test_the_real_repository_checks_return_a_list(self):
        rows = [readiness.result("app_installation", "bob/web", "pass", "s", "s")]
        with patch.object(readiness, "github_checks", return_value=(row for row in rows)):
            checks = readiness.repository_checks(self.cfg, "bob/web", {}, app=object(), tokens=object())
        self.assertEqual(checks, rows)

    def test_a_listed_repository_enabled_during_readiness_is_not_approved(self):
        self.db.x("UPDATE repos SET enabled=0 WHERE full_name='bob/web'")

        def probe_then_enable(cfg, repo, worker, stored, machine, **kwargs):
            if worker == "box2":
                self.db.x("UPDATE repos SET enabled=1 WHERE full_name='bob/web'")
            return {"profile": "kubernetes-namespace", "checks": [readiness.result("image_pull", worker, "pass", "s", "s")]}
        with patch.object(readiness, "report", side_effect=probe_then_enable), \
                patch.object(readiness, "repository_checks", return_value=[]) as repo_checks:
            decision = live.enable(self.e, self.PHRASE)
        repo_checks.assert_not_called()
        self.assertFalse(self.db.is_live(), "bob/web got no GitHub checks")
        self.assertEqual({c["check"]: c["status"] for c in decision["checks"]}.get("scope_changed"), "unknown")

    def test_a_failing_second_repository_blocks_live(self):
        decision, _, _ = self.go_live(repo_status="fail")
        self.assertFalse(decision["ready"])
        self.assertFalse(self.db.is_live())

    def test_a_phrase_naming_fewer_repositories_is_refused(self):
        decision = live.enable(self.e, "GO LIVE alice/api box box2")
        self.assertFalse(decision["ready"])
        self.assertFalse(self.db.is_live())

    def test_disabling_a_listed_repository_keeps_live_and_enabling_an_unlisted_one_ends_it(self):
        self.assertTrue(self.go_live()[0]["ready"])
        self.db.x("UPDATE repos SET enabled=0 WHERE full_name='bob/web'")
        self.assertTrue(live.active(self.cfg, self.db), "a listed repository may be switched off at runtime")
        self.db.x("UPDATE repos SET enabled=1 WHERE full_name='bob/web'")
        self.assertTrue(live.active(self.cfg, self.db), "and back on")
        add_repo(self.db, "carol/other")
        self.assertFalse(live.active(self.cfg, self.db), "an unlisted enabled repository voids the approval")

    def test_a_repository_disabled_at_approval_needs_a_new_approval_once_enabled(self):
        self.db.x("UPDATE repos SET enabled=0 WHERE full_name='bob/web'")
        self.assertTrue(self.go_live()[0]["ready"])
        self.assertTrue(live.active(self.cfg, self.db))
        self.db.x("UPDATE repos SET enabled=1 WHERE full_name='bob/web'")
        self.assertFalse(live.active(self.cfg, self.db), "bob/web had no GitHub checks in this approval")
        decision, _, repo_calls = self.go_live()
        self.assertTrue(decision["ready"])
        self.assertEqual(repo_calls, ["bob/web"])
        self.assertTrue(live.active(self.cfg, self.db))

    def test_a_single_repository_approval_saved_before_the_checked_list_stays_active(self):
        cfg = dict(self.cfg, readiness={"repository": "alice/api", "workers": ["box", "box2"],
                                        "egress_targets": TARGET_ARGS})
        self.db.x("UPDATE repos SET enabled=0 WHERE full_name='bob/web'")
        self.db.put("apply", "1")
        self.db.put(live.INTENT, live.stamp(cfg, self.db.q))
        self.assertIsNone(self.db.get(live.CHECKED))
        self.assertTrue(live.active(cfg, self.db))

    def test_merged_shared_check_stays_required(self):
        def per_worker(cfg, repo, worker, stored, machine, **kwargs):
            first = worker == "box"
            return {"profile": "kubernetes-namespace",
                    "checks": [readiness.result("tailscale_version", "controller", "pass" if first else "unknown",
                                                "s", "s", required=first),
                               readiness.result("image_pull", worker, "pass", "s", "s")]}
        with patch.object(readiness, "report", side_effect=per_worker), \
                patch.object(readiness, "repository_checks", return_value=[]):
            decision = live.enable(self.e, self.PHRASE)
        row = next(c for c in decision["checks"] if c["check"] == "tailscale_version")
        self.assertEqual((row["status"], row["required"]), ("unknown", True))
        self.assertFalse(decision["ready"])

    def test_a_disabled_listed_repository_is_reported_and_skipped(self):
        self.db.x("UPDATE repos SET enabled=0 WHERE full_name='alice/api'")
        decision, worker_calls, repo_calls = self.go_live()
        rows = {(c["check"], c["scope"]): c["status"] for c in decision["checks"]}
        self.assertEqual(rows[("repository_admission", "alice/api")], "not_applicable")
        self.assertEqual(rows[("enabled_repositories", "controller")], "pass")
        self.assertEqual({repo for repo, _ in worker_calls}, {"bob/web"}, "workers are probed for an enabled one")
        self.assertEqual(repo_calls, [])
        self.assertTrue(decision["ready"])

    def test_no_enabled_listed_repository_is_not_ready(self):
        self.db.x("UPDATE repos SET enabled=0")
        decision, _, _ = self.go_live()
        rows = {(c["check"], c["scope"]): c["status"] for c in decision["checks"]}
        self.assertEqual(rows[("enabled_repositories", "controller")], "fail")
        self.assertFalse(decision["ready"])

    def test_a_worker_must_permit_every_enabled_listed_repository(self):
        self.db.x("UPDATE machines SET allowed=? WHERE name='box2'", ('["alice/api"]',))
        state = live.inventory(self.db.q, tuple(self.REPOS), ("box", "box2"))
        rows = {(c["check"], c["scope"]): c["status"]
                for c in live.scope_checks(self.cfg, tuple(self.REPOS), ("box", "box2"), state)}
        self.assertEqual(rows[("worker_admission", "box")], "pass")
        self.assertEqual(rows[("worker_admission", "box2")], "fail")

    def test_single_repository_stamp_is_unchanged_by_the_list_form(self):
        single = {"repository": "alice/api", "workers": ["box", "box2"], "egress_targets": TARGET_ARGS}
        self.db.x("UPDATE repos SET enabled=0 WHERE full_name='bob/web'")
        cfg = dict(self.cfg, readiness=single)
        identity = live.stamp(cfg, self.db.q)
        self.assertTrue(identity.startswith("approved:"))
        # The stamp hashes the [readiness] table itself, so changing its form re-asks for approval.
        listed = dict(self.cfg, readiness=dict(single, repository=None, repositories=["alice/api"]))
        del listed["readiness"]["repository"]
        self.assertNotEqual(live.stamp(listed, self.db.q), identity)


if __name__ == "__main__":
    unittest.main()
