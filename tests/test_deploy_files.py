"""Static checks on deployment files: the security properties a careless edit could drop. No Docker needed."""
import json
import os
import re
import shutil
import subprocess
import unittest

from cipool import engine

ROOT = os.path.join(os.path.dirname(__file__), "..")
DEPLOY = os.path.join(ROOT, "deploy")


def read(*parts):
    with open(os.path.join(DEPLOY, *parts), encoding="utf-8") as file:
        return file.read()


def service_block(compose, name):
    match = re.search(rf"^  {name}:\n(.*?)(?=^  [a-z][a-z-]*:\n|^[a-z]|\Z)", compose, re.M | re.S)
    assert match, f"service {name} not found"
    return match.group(1)


class RemoteAccess(unittest.TestCase):
    def setUp(self):
        self.compose = read("docker", "compose.yaml")

    def test_serve_is_off_by_default_and_only_reaches_the_sign_in_proxy(self):
        self.assertEqual(json.loads(read("docker", "serve", "off.json")), {})
        serve = json.loads(read("docker", "serve", "dashboard.json"))
        self.assertEqual(serve["TCP"], {"443": {"HTTPS": True}})
        handlers = [h for site in serve["Web"].values() for h in site["Handlers"].values()]
        self.assertEqual(handlers, [{"Proxy": "http://127.0.0.1:4180"}])
        self.assertNotIn("AllowFunnel", serve, "the dashboard is tailnet-only, never public")
        self.assertIn("TS_SERVE_CONFIG: /etc/cipool-serve/${CIPOOL_TS_SERVE:-off}.json", self.compose)

    def test_sign_in_proxy_is_opt_in_loopback_and_allow_list_only(self):
        auth = service_block(self.compose, "auth")
        self.assertIn("profiles: [remote]", auth)
        self.assertIn("network_mode: service:network", auth)
        self.assertIn("--http-address=127.0.0.1:4180", auth)
        self.assertIn("--authenticated-emails-file=", auth)
        self.assertIn("--request-logging=false", auth, "OAuth callback URLs carry one-use codes in the query string")
        self.assertIn("--pass-user-headers=true", auth, "dashboard changes record the forwarded sign-in address")
        self.assertNotRegex(auth, r"(?m)^\s*- --email-domain", "a whole domain must never be admitted")
        self.assertNotIn("ports:", auth)
        self.assertNotIn("--trusted-ip", auth)
        self.assertIn("--cookie-secure=true", auth)
        self.assertRegex(auth, r"image: quay\.io/oauth2-proxy/oauth2-proxy:[^@\s]+@sha256:[0-9a-f]{64}")

    def test_dashboard_url_defaults_to_loopback_only(self):
        self.assertIn("CIPOOL_DASHBOARD_URL: ${CIPOOL_DASHBOARD_URL:-}", service_block(self.compose, "cipool"))
        self.assertNotIn(":?", self.compose, "required-variable guards break the default deployment")

    def test_dashboard_oauth_proxy_does_not_log_one_use_callback_codes(self):
        self.assertIn("--request-logging=false", service_block(self.compose, "auth"))

    def test_controller_uses_buildkit_dependency_cache_mounts(self):
        with open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8") as file:
            dockerfile = file.read()
        self.assertIn("id=cipool-npm,target=/root/.npm", dockerfile)
        self.assertIn("id=cipool-pip,target=/root/.cache/pip", dockerfile)
        self.assertNotIn("--no-cache-dir", dockerfile)

    def test_controller_build_cache_isolated_per_platform_and_ref(self):
        with open(os.path.join(ROOT, ".github/workflows/controller-image.yml"), encoding="utf-8") as file:
            workflow = file.read()
        self.assertIn("controller-${{ matrix.platform == 'linux/arm64' && 'arm64' || 'amd64' }}-${{ github.ref_name }}", workflow)
        self.assertIn("scope=controller-amd64-main", workflow)
        self.assertIn("scope=controller-arm64-main", workflow)

    def test_seed_keeps_oauth_files_private_to_the_proxy_user(self):
        seed = service_block(self.compose, "seed")
        self.assertIn("chown -R 65532:65532 oauth", seed)
        self.assertIn("find config ssh tokens tailscale oauth -type f -exec chmod 0400", seed)


class ComposeHealth(unittest.TestCase):
    def test_controller_has_a_healthcheck_against_healthz(self):
        cipool = service_block(read("docker", "compose.yaml"), "cipool")
        check = re.search(r"^    healthcheck:\n(.*?)(?=^    [a-z_]+:|\Z)", cipool, re.M | re.S)
        self.assertTrue(check, "the cipool service needs a healthcheck")
        self.assertIn("/opt/cipool/bin/python", check.group(1))
        self.assertIn("http://127.0.0.1:${CIPOOL_DASHBOARD_PORT:-8787}/healthz", check.group(1))
        for setting in ("interval: 30s", "timeout: 5s", "retries: 3", "start_period: 60s"):
            self.assertIn(setting, check.group(1))
        self.assertIn("restart: unless-stopped", read("docker", "compose.yaml"), "the watchdog relies on a restart policy")

    def test_compose_has_a_stable_network_namespace_owner(self):
        compose = read("docker", "compose.yaml")
        network = service_block(compose, "network")
        self.assertIn('ports: ["127.0.0.1:', network)
        self.assertIn("networks: [cipool]", network)
        self.assertNotIn("NET_ADMIN", network)
        tailscale = service_block(compose, "tailscale")
        self.assertNotIn("\n    hostname:", tailscale)
        self.assertIn("TS_HOSTNAME: ${CIPOOL_TS_HOSTNAME:-cipool}", tailscale)
        for name in ("tailscale", "cipool", "dashboard", "auth"):
            service = service_block(compose, name)
            self.assertIn("network_mode: service:network", service)
            self.assertIn("network:\n        condition: service_started\n        restart: true", service)
            self.assertNotIn("ports:", service)

    def test_systemd_unit_restarts_after_watchdog_exit(self):
        self.assertIn("Restart=always", read("cipool.service"))

    def test_supervisors_wait_longer_than_the_drain(self):
        """SIGTERM drains for up to stop_grace_s (default 20 s); each supervisor must wait longer before SIGKILL."""
        self.assertEqual(engine.DEFAULTS["stop_grace_s"], 20)
        self.assertIn("stop_grace_period: 30s", service_block(read("docker", "compose.yaml"), "cipool"))
        self.assertIn("TimeoutStopSec=30", read("cipool.service"))
        self.assertRegex(read("kubernetes", "workload.yaml"), r"(?m)^      terminationGracePeriodSeconds: 30$")


class Hardening(unittest.TestCase):
    def test_container_ssh_config(self):
        config = read("container-ssh.conf")
        options = dict(line.split(None, 1) for line in config.splitlines()[1:] if line.strip())
        self.assertEqual(options["StrictHostKeyChecking"], "yes")
        self.assertEqual(options["UpdateHostKeys"], "no")
        self.assertEqual(options["ForwardAgent"], "no")
        self.assertEqual(options["IdentitiesOnly"], "yes")
        self.assertEqual(options["Include"], "/run/cipool/ssh/config")
        self.assertLess(config.index("PermitLocalCommand no"), config.index("Include /run/cipool/ssh/config"))

    def test_image_sets_ssh_config_mode_independent_of_build_host(self):
        # A group-writable copy (umask 002 on the build host) makes OpenSSH refuse every connection.
        with open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8") as file:
            self.assertIn("COPY --chmod=0644 deploy/container-ssh.conf /etc/ssh/ssh_config.d/90-cipool.conf", file.read())

    def test_systemd_units_are_sandboxed(self):
        for unit in ("cipool.service", "cipool-maintain.service"):
            text = read(unit)
            with self.subTest(unit=unit):
                self.assertIn("User=cipool", text)
                self.assertIn("NoNewPrivileges=true", text)
                self.assertIn("ProtectSystem=strict", text)


KUBECTL = shutil.which("kubectl")
COMPONENT = ("kubernetes", "components", "tailscale")


def render(path):
    """Objects from `kubectl kustomize`, turned into JSON offline by `kubectl label --local` (no cluster, no PyYAML)."""
    env = {**os.environ, "KUBECONFIG": os.devnull}
    yaml_text = subprocess.run([KUBECTL, "kustomize", os.path.join(DEPLOY, path)], env=env, check=True,
                               capture_output=True, text=True, timeout=60).stdout
    out = subprocess.run([KUBECTL, "label", "--local", "-f", "-", "-o", "json", "cipool.test/rendered=1"],
                         input=yaml_text, env=env, check=True, capture_output=True, text=True, timeout=60).stdout
    decoder, objects, i = json.JSONDecoder(), [], 0
    while i < len(out):
        if out[i].isspace():
            i += 1
            continue
        obj, i = decoder.raw_decode(out, i)
        objects.extend(obj["items"] if obj.get("kind") == "List" else [obj])
    for obj in objects:
        obj["metadata"].get("labels", {}).pop("cipool.test/rendered", None)
    return objects


def by_kind(objects, kind):
    return [o for o in objects if o["kind"] == kind]


def compose_tailscale_image():
    return re.search(r"^    image: (tailscale/tailscale:\S+)$", service_block(read("docker", "compose.yaml"), "tailscale"),
                     re.M).group(1)


def docker_tailscale_cli_image():
    return re.search(r"^FROM (tailscale/tailscale:\S+) AS tailscale$", read("..", "Dockerfile"), re.M).group(1)


class KubernetesTailscaleSources(unittest.TestCase):
    """Checks on the component's files; they need no kubectl."""

    def test_serve_files_are_exact_copies_of_the_compose_ones(self):
        for name in ("off.json", "dashboard.json"):
            with self.subTest(name=name):
                self.assertEqual(read(*COMPONENT, "serve", name), read("docker", "serve", name))

    def test_sidecar_image_matches_compose_pin(self):
        image = compose_tailscale_image()
        self.assertRegex(image, r"@sha256:[0-9a-f]{64}$")
        self.assertEqual(image, docker_tailscale_cli_image())
        self.assertIn(f"image: {image}\n", read(*COMPONENT, "sidecar.yaml"))

    def test_base_does_not_include_the_component(self):
        self.assertNotIn("components", read("kubernetes", "kustomization.yaml"))


@unittest.skipUnless(KUBECTL, "kubectl is not installed")
class KubernetesRenders(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = render("kubernetes")
        cls.tailscale = render("kubernetes-tailscale")

    def pod(self, objects):
        (deployment,) = by_kind(objects, "Deployment")
        return deployment["spec"]["template"]["spec"]

    def container(self, pod, name, key="containers"):
        (found,) = [c for c in pod.get(key, []) if c["name"] == name]
        return found

    def test_base_render_has_no_sidecar_or_api_access(self):
        pod = self.pod(self.base)
        self.assertNotIn("initContainers", pod)
        self.assertNotIn("serviceAccountName", pod)
        self.assertIs(pod["automountServiceAccountToken"], False)
        for kind in ("ServiceAccount", "Role", "RoleBinding", "Secret"):
            self.assertEqual(by_kind(self.base, kind), [], kind)

    def test_controller_container_only_adds_tailscale_settings(self):
        base, ts = self.container(self.pod(self.base), "cipool"), self.container(self.pod(self.tailscale), "cipool")
        self.assertEqual(ts["securityContext"], {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                                 "capabilities": {"drop": ["ALL"]}})
        self.assertEqual(ts["securityContext"], base["securityContext"])
        added_env = {"CIPOOL_TAILSCALE_SOCKET", "CIPOOL_TAILSCALE_PREFER_IP", "CIPOOL_TAILSCALE_SIDECAR"}
        self.assertEqual([e for e in ts["env"] if e["name"] not in added_env], base["env"])
        self.assertIn({"name": "CIPOOL_TAILSCALE_PREFER_IP", "value": "1"}, ts["env"])
        self.assertIn({"name": "CIPOOL_TAILSCALE_SOCKET", "value": "/var/run/tailscale/tailscaled.sock"}, ts["env"])
        self.assertEqual([m for m in ts["volumeMounts"] if m["name"] != "tailscale-socket"], base["volumeMounts"])
        self.assertIn({"name": "tailscale-socket", "mountPath": "/var/run/tailscale", "readOnly": True}, ts["volumeMounts"])
        self.assertEqual({k: v for k, v in ts.items() if k not in ("env", "volumeMounts")},
                         {k: v for k, v in base.items() if k not in ("env", "volumeMounts")})

    def test_persistent_app_credentials_keep_owner_only_modes_on_restart(self):
        security = self.pod(self.base)["securityContext"]
        self.assertEqual(security["fsGroup"], 10001)
        self.assertEqual(security["fsGroupChangePolicy"], "OnRootMismatch")

    def test_pod_security_context_is_unchanged(self):
        self.assertEqual(self.pod(self.tailscale)["securityContext"], self.pod(self.base)["securityContext"])

    def test_only_the_sidecar_holds_capabilities(self):
        pod = self.pod(self.tailscale)
        for c in pod["containers"]:
            self.assertNotIn("add", c["securityContext"].get("capabilities", {}), c["name"])
            self.assertFalse(c["securityContext"].get("privileged", False), c["name"])
        sidecar = self.container(pod, "tailscale", "initContainers")
        self.assertEqual([c["name"] for c in pod["initContainers"]], ["tailscale"])
        self.assertIn({"name": "TS_ACCEPT_DNS", "value": "false"}, sidecar["env"])
        security = sidecar["securityContext"]
        self.assertEqual(security["capabilities"], {"drop": ["ALL"], "add": ["NET_ADMIN", "NET_RAW"]})
        self.assertFalse(security.get("privileged", False))
        self.assertIs(security["allowPrivilegeEscalation"], False)
        self.assertNotIn("hostNetwork", pod)
        host_paths = [v["hostPath"] for v in pod["volumes"] if "hostPath" in v]
        self.assertEqual(host_paths, [{"path": "/dev/net/tun", "type": "CharDevice"}])

    def test_sidecar_is_a_native_sidecar_with_the_compose_image_and_settings(self):
        sidecar = self.container(self.pod(self.tailscale), "tailscale", "initContainers")
        self.assertEqual(sidecar["restartPolicy"], "Always")
        self.assertEqual(sidecar["image"], compose_tailscale_image())
        env = {e["name"]: e["value"] for e in sidecar["env"]}
        self.assertEqual(env["TS_AUTHKEY"], "file:/run/cipool/tailscale/ts_authkey")
        self.assertEqual(env["TS_AUTH_ONCE"], "true")
        self.assertEqual(env["TS_SOCKET"], "/var/run/tailscale/tailscaled.sock")
        self.assertEqual(env["TS_USERSPACE"], "false")
        self.assertEqual(env["TS_SERVE_CONFIG"], "/etc/cipool-serve/off.json", "Serve is off by default")
        mounts = {m["mountPath"]: m for m in sidecar["volumeMounts"]}
        self.assertEqual(mounts["/run/cipool/tailscale"]["name"], "tailscale-auth")
        self.assertEqual(mounts["/var/run/tailscale"]["name"], "tailscale-socket")

    def test_api_token_reaches_the_sidecar_only(self):
        pod = self.pod(self.tailscale)
        self.assertIs(pod["automountServiceAccountToken"], False)
        token_volumes = {v["name"] for v in pod["volumes"]
                         if any("serviceAccountToken" in s for s in v.get("projected", {}).get("sources", []))}
        self.assertEqual(token_volumes, {"tailscale-api"})
        for c in pod["containers"]:
            self.assertNotIn("tailscale-api", {m["name"] for m in c["volumeMounts"]}, c["name"])
        (account,) = by_kind(self.tailscale, "ServiceAccount")
        self.assertEqual(pod["serviceAccountName"], account["metadata"]["name"])
        self.assertIs(account["automountServiceAccountToken"], False)

    def test_rbac_is_limited_to_the_state_secret(self):
        sidecar = self.container(self.pod(self.tailscale), "tailscale", "initContainers")
        state = {e["name"]: e["value"] for e in sidecar["env"]}["TS_KUBE_SECRET"]
        (role,) = by_kind(self.tailscale, "Role")
        self.assertEqual(role["rules"], [{"apiGroups": [""], "resources": ["secrets"], "resourceNames": [state],
                                          "verbs": ["get", "update", "patch"]}])
        self.assertEqual(by_kind(self.tailscale, "ClusterRole"), [])
        self.assertEqual(by_kind(self.tailscale, "ClusterRoleBinding"), [])
        (binding,) = by_kind(self.tailscale, "RoleBinding")
        self.assertEqual(binding["roleRef"]["name"], role["metadata"]["name"])
        self.assertEqual([(s["kind"], s["name"]) for s in binding["subjects"]],
                         [("ServiceAccount", self.pod(self.tailscale)["serviceAccountName"])])
        (secret,) = by_kind(self.tailscale, "Secret")
        self.assertEqual(secret["metadata"]["name"], state)
        self.assertNotIn("data", secret, "the state Secret ships empty; tailscaled fills it")
        self.assertNotIn("stringData", secret)

    def test_nothing_exposes_the_dashboard(self):
        for objects in (self.base, self.tailscale):
            for kind in ("Service", "Ingress", "IngressRoute", "Gateway", "HTTPRoute"):
                self.assertEqual(by_kind(objects, kind), [], kind)
            for c in self.pod(objects)["containers"] + self.pod(objects).get("initContainers", []):
                self.assertFalse(any("hostPort" in p for p in c.get("ports", [])), c["name"])

    def test_serve_configmap_holds_the_compose_files(self):
        (serve,) = [c for c in by_kind(self.tailscale, "ConfigMap") if c["metadata"]["name"].startswith("cipool-tailscale-serve")]
        self.assertEqual(serve["data"], {"off.json": read("docker", "serve", "off.json"),
                                         "dashboard.json": read("docker", "serve", "dashboard.json")})


class WorkerEgressSources(unittest.TestCase):
    """The egress NetworkPolicy is an opt-in component, never part of the worker example's default render."""

    def test_default_worker_kustomization_does_not_include_it(self):
        text = read("kubernetes-worker", "kustomization.yaml")
        self.assertNotIn("components", text)
        self.assertNotIn("egress", text)


@unittest.skipUnless(KUBECTL, "kubectl is not installed")
class WorkerEgressRenders(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = render("kubernetes-worker")
        cls.egress = render("kubernetes-worker-egress")

    def policies(self, objects):
        return {o["metadata"]["name"]: o for o in by_kind(objects, "NetworkPolicy")}

    def test_ingress_policy_selects_every_pod_in_the_namespace(self):
        spec = self.policies(self.base)["cipool-runners-no-ingress"]["spec"]
        self.assertEqual((spec["podSelector"], spec["policyTypes"]), ({}, ["Ingress"]))
        self.assertNotIn("ingress", spec, "no ingress rule: all inbound traffic is denied")

    def test_overlay_adds_only_the_egress_policy(self):
        strip = lambda objs: sorted((o["kind"], o["metadata"]["name"]) for o in objs)
        self.assertEqual(strip(self.egress), sorted(strip(self.base) + [("NetworkPolicy", "cipool-runners-egress")]))
        self.assertNotIn("cipool-runners-egress", self.policies(self.base))

    def test_egress_allows_only_dns_and_https_to_public_addresses(self):
        policy = self.policies(self.egress)["cipool-runners-egress"]
        self.assertEqual(policy["metadata"]["namespace"], "cipool-runners")
        spec = policy["spec"]
        self.assertEqual(spec["podSelector"], {}, "every pod, including one without CIPool's label")
        self.assertEqual(spec["policyTypes"], ["Egress"])
        dns, https = spec["egress"]
        self.assertEqual(sorted((p["protocol"], p["port"]) for p in dns["ports"]), [("TCP", 53), ("UDP", 53)])
        self.assertEqual(dns["to"][0]["podSelector"], {"matchLabels": {"k8s-app": "kube-dns"}})
        self.assertEqual(https["ports"], [{"protocol": "TCP", "port": 443}])
        v4, v6 = (peer["ipBlock"] for peer in https["to"])
        self.assertEqual(v4["cidr"], "0.0.0.0/0")
        for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16"):  # hygiene: allow (reserved ranges)
            self.assertIn(cidr, v4["except"])
        self.assertEqual(v6["cidr"], "::/0")
        self.assertIn("fc00::/7", v6["except"])


@unittest.skipUnless(KUBECTL, "kubectl is not installed")
class WorkerPriority(unittest.TestCase):
    def test_component_makes_runners_yield_and_is_opt_in(self):
        (priority,) = render("kubernetes-worker/components/priority")
        self.assertEqual((priority["kind"], priority["metadata"]["name"]), ("PriorityClass", "cipool-runner"))
        self.assertLess(priority["value"], 0, "below pods that set no class")
        self.assertEqual(priority["preemptionPolicy"], "Never")
        self.assertFalse(priority.get("globalDefault", False))
        self.assertEqual(by_kind(render("kubernetes-worker"), "PriorityClass"), [])


@unittest.skipUnless(KUBECTL, "kubectl is not installed")
class WorkerTokenPolicy(unittest.TestCase):
    """The admission policy that refuses token-mounting pods in labelled runner namespaces. Checks the rendered
    YAML only; CEL is not evaluated here."""
    LABEL = "cipool.example.io/runner-namespace"

    @classmethod
    def setUpClass(cls):
        cls.objects = render("kubernetes-worker")
        (cls.policy,) = by_kind(cls.objects, "ValidatingAdmissionPolicy")
        (cls.binding,) = by_kind(cls.objects, "ValidatingAdmissionPolicyBinding")

    def test_policy_matches_only_pod_create(self):
        spec = self.policy["spec"]
        self.assertEqual(self.policy["metadata"]["name"], "cipool-runner-pod-policy")
        self.assertEqual(spec["failurePolicy"], "Fail")
        (rule,) = spec["matchConstraints"]["resourceRules"]
        self.assertEqual(rule["apiGroups"], [""])
        self.assertEqual(rule["resources"], ["pods"])
        self.assertEqual(rule["operations"], ["CREATE"])
        # The checked fields are immutable after create; matching UPDATE would block clearing a finalizer on a
        # pod that predates the policy.
        self.assertNotIn("UPDATE", rule["operations"])
        self.assertNotIn("*", rule["operations"])
        self.assertNotIn("namespaceSelector", spec["matchConstraints"])

    def test_validations_refuse_token_mounts(self):
        expressions = [v["expression"] for v in self.policy["spec"]["validations"]]
        self.assertIn("has(object.spec.automountServiceAccountToken) && "
                      "object.spec.automountServiceAccountToken == false", expressions)
        self.assertIn("!has(object.spec.serviceAccountName) || object.spec.serviceAccountName == 'default'",
                      expressions)
        self.assertTrue(any("v.projected.sources.all(s, !has(s.serviceAccountToken))" in e for e in expressions))

    def validation(self, message):
        (match,) = [v for v in self.policy["spec"]["validations"] if v["message"] == message]
        return " ".join(match["expression"].split())

    def test_validations_refuse_secret_volumes(self):
        self.assertIn("object.spec.volumes.all(v, !has(v.secret))", self.validation("runner pods must not mount Secrets"))
        self.assertIn("v.projected.sources.all(s, !has(s.secret))", self.validation("runner pods must not project Secrets"))

    def test_validations_refuse_secret_env_in_all_containers(self):
        for message, check in (("runner pods must not read Secrets into env", "!has(e.valueFrom.secretKeyRef)"),
                               ("runner pods must not load Secrets with envFrom", "!has(e.secretRef)")):
            expression = self.validation(message)
            self.assertIn("object.spec.containers.all(", expression)
            self.assertIn("!has(object.spec.initContainers) || object.spec.initContainers.all(", expression)
            self.assertEqual(expression.count(check), 2, message)

    def test_policy_keeps_the_token_checks_first(self):
        messages = [v["message"] for v in self.policy["spec"]["validations"]]
        self.assertEqual(len(messages), 9)
        self.assertEqual(messages[:3], ["runner pods must set automountServiceAccountToken: false",
                                        "runner pods must use the default ServiceAccount",
                                        "runner pods must not mount a projected ServiceAccount token"])

    def test_policy_requires_bounded_active_deadline(self):
        expression = self.validation("runner pods must have an active deadline between 1 and 432000 seconds")
        self.assertIn("has(object.spec.activeDeadlineSeconds)", expression)
        self.assertIn("object.spec.activeDeadlineSeconds >= 1", expression)
        self.assertIn("object.spec.activeDeadlineSeconds <= 432000", expression)
        grace = self.validation("runner pods must terminate within 30 seconds after stopping")
        self.assertIn("object.spec.terminationGracePeriodSeconds <= 30", grace)

    def test_binding_denies_and_selects_only_the_label(self):
        spec = self.binding["spec"]
        self.assertEqual(spec["policyName"], "cipool-runner-pod-policy")
        self.assertEqual(spec["validationActions"], ["Deny"])
        self.assertEqual(spec["matchResources"]["namespaceSelector"], {"matchLabels": {self.LABEL: "true"}})

    def test_runner_namespace_carries_the_label(self):
        (namespace,) = by_kind(self.objects, "Namespace")
        self.assertEqual(namespace["metadata"]["labels"][self.LABEL], "true")

    def test_runner_pod_spec_satisfies_the_policy(self):
        from cipool.kubernetes import pod_overrides
        spec = pod_overrides("cipool-x", "example/repo", {"machine": "example-worker"},
                             {"image": "example.invalid/runner@sha256:" + "0" * 64, "entrypoint": "/run",
                              "uid": 1001, "gid": 1001, "read_only_root": True})["spec"]
        self.assertIs(spec["automountServiceAccountToken"], False)
        self.assertEqual(spec.get("serviceAccountName", "default"), "default")
        self.assertIn(spec["activeDeadlineSeconds"], range(1, 432001))
        self.assertLessEqual(spec.get("terminationGracePeriodSeconds", 30), 30)
        for volume in spec.get("volumes", []):
            sources = volume.get("projected", {}).get("sources", [])
            self.assertFalse(any("serviceAccountToken" in s or "secret" in s for s in sources), volume["name"])
            self.assertNotIn("secret", volume)
        for container in spec["containers"] + spec.get("initContainers", []):
            self.assertFalse(any("secretKeyRef" in e.get("valueFrom", {}) for e in container.get("env", [])))
            self.assertFalse(any("secretRef" in e for e in container.get("envFrom", [])))


if __name__ == "__main__":
    unittest.main()
