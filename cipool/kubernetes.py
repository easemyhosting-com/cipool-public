"""Kubernetes worker backend: one pod per job in a namespace the controller may create pods in.

Driven by `kubectl` through the same injectable `run` as the Docker path, so there is no new Python dependency.

How the JIT config reaches the pod: `kubectl run --stdin` creates the pod with `stdin: true, stdinOnce: true`,
waits for it to run, attaches, and copies kubectl's own stdin into the container. The controller writes the config
to kubectl's stdin, exactly as it does for `docker run -i`. The config is therefore never in the pod spec, its
environment, an annotation, kubectl's argv or a log; only the runner process inside the container reads it.
"""
import datetime, ipaddress, json, os, re, socket, urllib.parse

from . import egress, liveuse, machine_history
from .machines import (MAX_JOB_SECONDS, BACKENDS, LaunchRefused, NAME_RE, RUNNER_HOME_DIR, RUNNER_SCRATCH, StopUnconfirmed, WorkerBackend, _run,
                       attached_launch, tmpfs_size, validate_runner_config)

KIND = "kubernetes"
CLASSES = ("always_on", "opportunistic")
NAMESPACE_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
CONTEXT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@:/-]{0,252}")
PATH_RE = re.compile(r"/[A-Za-z0-9._/-]{1,4095}")
QUANTITY_RE = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,6})?(?:m|k|Ki|M|Mi|G|Gi|T|Ti)?")
LABEL_VALUE_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?")
PRIORITY_CLASS_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")
POD_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
RESERVED_NAMESPACES = ("default", "kube-system", "kube-public", "kube-node-lease")
RESOURCES = ("cpu", "memory", "ephemeral-storage")
ARCHES = {"x64": "amd64", "arm64": "arm64"}
KEYS = {"kubeconfig", "in_cluster", "context", "namespace", "slots", "class", "arch", "requests", "limits",
        "scratch_medium", "egress_gate", "priority_class"}
GATE_CONTAINER = "egress-gate"
# emptyDir medium for the writable paths under [runner] read_only_root: memory (tmpfs, like Docker) or node disk.
SCRATCH_MEDIUMS = {"memory": "Memory", "disk": ""}
STOP_WAIT_S = 60
# `kubectl delete` output once the API server has accepted a deletion, and errors after which it may have been.
DELETE_ACCEPTED = re.compile(r"\bdeleted\b")
REQUEST_TIMED_OUT = re.compile(r"timed out|timeout|deadline exceeded|unable to return a response in the time",
                               re.IGNORECASE)
QUANTITY_UNITS = {"k": "Ki", "m": "Mi", "g": "Gi"}
# Where a worker's pods live. Changing any of these while runners exist would point cleanup at the wrong pods.
TARGET_KEYS = ("kubeconfig", "in_cluster", "context", "namespace")
# Docker's --memory (bytes, or a b/k/m/g suffix) and --cpus (decimal CPUs), as [runner] and placement write them.
DOCKER_MEMORY_RE = re.compile(r"([1-9][0-9]{0,12})([bkmgBKMG]?)")
DOCKER_CPUS_RE = re.compile(r"[0-9]{1,4}(?:\.[0-9]{1,3})?")
DOCKER_MEMORY_UNITS = {"": "", "b": "", "k": "Ki", "m": "Mi", "g": "Gi"}
MANAGED_BY = "cipool"
# Readiness probe pods carry the worker's identity labels (so the namespace audit accepts them) plus this label,
# which keeps them out of list(): the reaper must never treat a probe as an orphaned runner.
READINESS_LABEL = "cipool.readiness"
PROBE_DEADLINE_S = 180
# Resources a least-privilege worker credential may hold in its runner namespace: pods (create, watch, delete,
# attach) and the self-review APIs every identity has. Anything else (secrets, other workloads, wildcards) fails.
WORKER_RESOURCES = {
    ("", "pods"): {"create", "get", "list", "watch", "delete"},
    ("", "pods/attach"): {"create", "get"},
    ("", "pods/log"): {"get", "list", "watch"},
    ("authorization.k8s.io", "selfsubjectaccessreviews"): {"create"},
    ("authorization.k8s.io", "selfsubjectrulesreviews"): {"create"},
    ("authentication.k8s.io", "selfsubjectreviews"): {"create"},
    # Optional, read-only: live pod figures from metrics-server ([kubernetes_usage] pods = "metrics-server").
    ("metrics.k8s.io", "pods"): {"get", "list"},
    # Optional, read-only and cluster-wide: node figures from metrics-server (node = "metrics-server").
    ("", "nodes"): {"get"},
    ("metrics.k8s.io", "nodes"): {"get"},
}
# How many pod names an identity finding lists. The rest are counted.
AUDIT_NAMES_SHOWN = 5
WAIT_REASON_MAX = 300
# Container waiting reasons every starting pod passes through.
NORMAL_WAITS = ("ContainerCreating", "PodInitializing")


def pod_identity_problem(pod, worker_label, peer_labels=()):
    """Why a pod in a runner namespace lacks CIPool identity for this worker, or None if it carries it.

    Labels are a tag, not proof: anyone who can create pods here can copy them. The controller's runner records
    prove ownership, and reconcile_machines already turns a tagged pod it has no record of into an orphan and
    removes it. This check covers the pods that list() cannot see because they carry no tag or a wrong one.
    A pod tagged for another configured worker that shares this namespace (peer_labels) belongs to that worker.
    """
    meta = (pod or {}).get("metadata") if isinstance(pod, dict) else None
    labels = (meta or {}).get("labels") if isinstance(meta, dict) else None
    labels = labels if isinstance(labels, dict) else {}
    name = (meta or {}).get("name") if isinstance(meta, dict) else None
    if labels.get("cipool") != "1":
        return "no cipool label"
    owner = labels.get("cipool.worker")
    if not owner:
        return "no cipool.worker label"
    if owner != worker_label:
        return None if owner in peer_labels else "unknown cipool.worker label"
    # Pods created before cipool.runner existed lack it. A present label that names another pod was not set by us.
    if "cipool.runner" in labels and labels["cipool.runner"] != name:
        return "cipool.runner label does not match the pod name"
    return None


def wait_reason(pod):
    """Why a Pending pod is not running yet, from its own status, or None when nothing is wrong or known.

    Either the scheduler's message for a pod it cannot place, or the reason a container cannot start.
    """
    status = pod.get("status") if isinstance(pod, dict) else None
    if not isinstance(status, dict) or status.get("phase") != "Pending":
        return None

    def rows(key):
        value = status.get(key)
        return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []
    for condition in rows("conditions"):
        if (condition.get("type"), condition.get("status")) == ("PodScheduled", "False"):
            message = condition.get("message")
            message = message if isinstance(message, str) else ""
            # The scheduler appends what eviction could not solve, which repeats the reason.
            message = " ".join(message.split(" preemption:")[0].split())
            message = "".join(ch for ch in message if ch.isprintable()).rstrip(".")
            if len(message) > WAIT_REASON_MAX:
                message = message[:WAIT_REASON_MAX - 1] + "…"
            return f"no node can take the pod: {message}" if message else "no node can take the pod"
    for container in rows("initContainerStatuses") + rows("containerStatuses"):
        state = container.get("state")
        waiting = state.get("waiting") if isinstance(state, dict) else None
        reason = waiting.get("reason") if isinstance(waiting, dict) else None
        if isinstance(reason, str) and re.fullmatch(r"[A-Za-z]{1,60}", reason) and reason not in NORMAL_WAITS:
            return f"its container cannot start: {reason}"
    return None


def label_value(text):
    """A valid Kubernetes label value from free text (63 characters, alphanumeric at both ends). '' if none."""
    value = re.sub(r"[^A-Za-z0-9_.-]", "-", (text or "").replace("/", "."))[:63]
    return value.strip("_.-")


def _resources(value, field):
    if value is None:
        return {}
    if not isinstance(value, dict) or any(k not in RESOURCES for k in value):
        raise ValueError(f"{field} may set only {', '.join(RESOURCES)}")
    for v in value.values():
        if not isinstance(v, str) or not QUANTITY_RE.fullmatch(v):
            raise ValueError(f"{field} values must be Kubernetes quantities such as '500m' or '2Gi'")
    return dict(sorted(value.items()))


def runner_limits(cfg):
    """[runner] memory and cpus (Docker's --memory and --cpus) as Kubernetes limits, or {} when neither is set."""
    limits = {}
    memory, cpus = cfg.get("memory"), cfg.get("cpus")
    if memory not in (None, ""):
        match = DOCKER_MEMORY_RE.fullmatch(str(memory)) if type(memory) in (str, int) else None
        if not match:
            raise ValueError("[runner] memory must be a size such as '4096m' or '4g'")
        limits["memory"] = match[1] + DOCKER_MEMORY_UNITS[match[2].lower()]
    if cpus not in (None, ""):
        text = str(cpus) if type(cpus) in (str, int, float) else ""
        if not DOCKER_CPUS_RE.fullmatch(text) or float(text) <= 0:
            raise ValueError("[runner] cpus must be a positive number of CPUs such as '2' or '1.5'")
        limits["cpu"] = f"{round(float(text) * 1000)}m"
    return limits


def validate_worker(name, spec):
    """Normalise one [kubernetes_workers.<name>] table, or raise ValueError. Never guesses a missing field."""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name) or not LABEL_VALUE_RE.fullmatch(name):
        raise ValueError("kubernetes_workers names must be letters, digits, '.', '_' or '-', alphanumeric at both ends")
    if not isinstance(spec, dict) or set(spec) - KEYS:
        raise ValueError(f"kubernetes_workers.{name} may set only: {', '.join(sorted(KEYS))}")
    kubeconfig, in_cluster = spec.get("kubeconfig"), spec.get("in_cluster", False)
    if type(in_cluster) is not bool:
        raise ValueError(f"kubernetes_workers.{name}.in_cluster must be true or false")
    if in_cluster == (kubeconfig is not None):
        raise ValueError(f"kubernetes_workers.{name} needs exactly one of kubeconfig or in_cluster = true")
    if kubeconfig is not None and (not isinstance(kubeconfig, str) or not PATH_RE.fullmatch(kubeconfig)
                                   or ".." in kubeconfig.split("/")):
        raise ValueError(f"kubernetes_workers.{name}.kubeconfig must be an absolute path without '..'")
    context = spec.get("context")
    if context is not None and (in_cluster or not isinstance(context, str) or not CONTEXT_RE.fullmatch(context)):
        raise ValueError(f"kubernetes_workers.{name}.context must be a context name and needs a kubeconfig")
    namespace = spec.get("namespace")
    if not isinstance(namespace, str) or not NAMESPACE_RE.fullmatch(namespace):
        raise ValueError(f"kubernetes_workers.{name}.namespace must be a Kubernetes namespace name")
    if namespace in RESERVED_NAMESPACES:
        raise ValueError(f"kubernetes_workers.{name}.namespace must be a dedicated namespace, not {namespace}")
    slots = spec.get("slots")
    if type(slots) is not int or not 1 <= slots <= 32:
        raise ValueError(f"kubernetes_workers.{name}.slots must be 1-32")
    worker_class = spec.get("class", "always_on")
    if worker_class not in CLASSES:
        raise ValueError(f"kubernetes_workers.{name}.class must be always_on or opportunistic")
    arch = spec.get("arch", "")
    if arch not in ("", *ARCHES):
        raise ValueError(f"kubernetes_workers.{name}.arch must be x64 or arm64")
    scratch_medium = spec.get("scratch_medium", "memory")
    if scratch_medium not in SCRATCH_MEDIUMS:
        raise ValueError(f"kubernetes_workers.{name}.scratch_medium must be memory or disk")
    gate = spec.get("egress_gate")
    if gate is not None:
        try:
            gate = egress_gate(gate)
        except ValueError:
            raise ValueError(f"kubernetes_workers.{name}.egress_gate must be 1-{MAX_GATE} distinct prohibited "
                             "endpoints, as IPv4:PORT or [IPv6]:PORT; include the worker's API server") from None
    worker = {"kubeconfig": kubeconfig, "in_cluster": in_cluster, "context": context, "namespace": namespace,
              "slots": slots, "class": worker_class, "arch": arch, "scratch_medium": scratch_medium, "egress_gate": gate,
              "requests": _resources(spec.get("requests"), f"kubernetes_workers.{name}.requests"),
              "limits": _resources(spec.get("limits"), f"kubernetes_workers.{name}.limits")}
    priority_class = spec.get("priority_class")
    if priority_class is not None:
        if (not isinstance(priority_class, str) or len(priority_class) > 253
                or not PRIORITY_CLASS_RE.fullmatch(priority_class)):
            raise ValueError(f"kubernetes_workers.{name}.priority_class must be a PriorityClass name")
        if priority_class.startswith("system-"):
            raise ValueError(f"kubernetes_workers.{name}.priority_class must not be a system- class: runners would "
                             "evict other workloads")
        # Present only when set: the stored settings are part of a saved live approval's scope, so a key that
        # appeared on upgrade would void it.
        worker["priority_class"] = priority_class
    return worker


MAX_GATE = 8


def egress_gate(value):
    """Normalise egress_gate (one endpoint or a list) to a list of 'IP:PORT' / '[IPv6]:PORT' strings."""
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_GATE:
        raise ValueError("egress_gate must be an endpoint or a list of endpoints")
    out = []
    for item in values:
        if not isinstance(item, str):
            raise ValueError("egress_gate endpoints must be strings")
        (_, _, ip, port), = egress.targets_from_args([f"host={item}"]).values()
        out.append(f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}")
    if len(set(out)) != len(out):
        raise ValueError("egress_gate endpoints must be distinct")
    return out


def gate_endpoint(gate):
    host, _, port = gate.rpartition(":")
    return host.strip("[]"), int(port)


def gate_endpoints(worker):
    return [gate_endpoint(g) for g in worker.get("egress_gate") or []]


def endpoint_addresses(host, port):
    """Normalised (ip, port) pairs for a host, resolving a name; an IP literal maps to itself."""
    try:
        return {(str(ipaddress.ip_address(host)), int(port))}
    except ValueError:
        pass
    try:
        return {(str(ipaddress.ip_address(info[4][0])), int(port))
                for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    except (OSError, ValueError):
        return set()


def validate_workers(workers):
    if not isinstance(workers, dict):
        raise ValueError("kubernetes_workers must be a table of worker tables")
    return {name: validate_worker(name, spec) for name, spec in workers.items()}


def sync_workers(db, workers):
    """Register configured clusters. New rows arrive disabled; the config owns slots, class and arch.

    The target (kubeconfig, in_cluster, context, namespace) may not change while the worker has runners that are
    not gone: cleanup would delete pods by name on the new target and leave the old pods running.
    """
    rows = db.q("SELECT name,kind,backend FROM machines")
    stored = {row["name"]: row["kind"] for row in rows}
    backends = {row["name"]: row["backend"] for row in rows}
    for name, w in workers.items():
        if name in stored and stored[name] != KIND:
            raise ValueError("Kubernetes inventory conflicts with a stored machine. Use a new machine name.")
        if name not in stored:
            continue
        try:
            old = json.loads(backends[name] or "{}")
        except ValueError:
            old = {}
        old = old if isinstance(old, dict) else {}
        if (any(old.get(k) != w[k] for k in TARGET_KEYS)
                and db.one("SELECT 1 FROM runners WHERE machine=? AND state!='gone' LIMIT 1", (name,))):
            raise ValueError(f"kubernetes_workers.{name}: kubeconfig, in_cluster, context and namespace cannot "
                             "change while its runners are active. Restore the old values until they are gone, "
                             "or use a new worker name.")
    for name, w in workers.items():
        backend = json.dumps(w, sort_keys=True)
        machine_history.mutate(
            db, name, "sync-kubernetes",
            lambda c, name=name, w=w, backend=backend: c.execute(
                """INSERT INTO machines(name,kind,host,slots,class,arch,backend) VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET host=excluded.host, slots=excluded.slots, class=excluded.class,
                     arch=excluded.arch, backend=excluded.backend""",
                (name, KIND, f"{KIND}:{w['namespace']}", w["slots"], w["class"], w["arch"], backend)).rowcount,
            actor="controller", source="controller")
    for name, kind in stored.items():
        if kind == KIND and name not in workers:
            machine_history.mutate(
                db, name, "sync-kubernetes",
                lambda c, name=name: c.execute(
                    "UPDATE machines SET online=0,enabled=0 WHERE name=?", (name,)).rowcount,
                actor="controller", source="controller")


def pod_overrides(name, repo, worker, runner_cfg):
    """The pod spec for `kubectl run --overrides`. It holds no secret: the JIT config arrives on stdin."""
    container = {
        "name": name, "image": runner_cfg["image"], "command": [runner_cfg["entrypoint"]],
        "stdin": True, "stdinOnce": True, "tty": False,
        "securityContext": {"runAsNonRoot": True, "privileged": False, "allowPrivilegeEscalation": False,
                            "capabilities": {"drop": ["ALL"]}},
    }
    resources = {k: dict(worker[k]) for k in ("requests", "limits") if worker.get(k)}
    if not worker.get("limits"):
        # The same caps Docker runners get from --memory and --cpus. Worker-level requests and limits win.
        fallback = runner_limits(runner_cfg)
        if fallback:
            resources["limits"] = fallback
            resources.setdefault("requests", dict(fallback))
    if resources:
        container["resources"] = resources
    labels = {"cipool": "1", "cipool.worker": label_value(worker["machine"]), "cipool.runner": name,
              "app.kubernetes.io/managed-by": MANAGED_BY}
    if label_value(repo):
        labels["cipool.repo"] = label_value(repo)
    spec = {
        "restartPolicy": "Never", "automountServiceAccountToken": False, "enableServiceLinks": False,
        "activeDeadlineSeconds": runner_cfg.get("max_job_seconds", MAX_JOB_SECONDS),
        "hostNetwork": False, "hostPID": False, "hostIPC": False,
        "securityContext": {"runAsNonRoot": True, "runAsUser": runner_cfg["uid"], "runAsGroup": runner_cfg["gid"],
                            "seccompProfile": {"type": "RuntimeDefault"}},
        "containers": [container],
    }
    if worker.get("arch"):
        spec["nodeSelector"] = {"kubernetes.io/arch": ARCHES[worker["arch"]]}
    if worker.get("priority_class"):
        spec["priorityClassName"] = worker["priority_class"]
    if runner_cfg.get("read_only_root"):
        _read_only_root(spec, container, worker, runner_cfg)
    if worker.get("egress_gate"):
        # Hold the runner until the namespace's NetworkPolicy is enforced for this pod (it can attach seconds after
        # start). Same image, user and security context as the runner; no stdin and no JIT config.
        gate = {"name": GATE_CONTAINER, "image": runner_cfg["image"],
                "command": [egress.NODE, "-e", egress.gate_script(gate_endpoints(worker))],
                "securityContext": json.loads(json.dumps(container["securityContext"]))}
        if "resources" in container:
            gate["resources"] = json.loads(json.dumps(container["resources"]))
        spec["initContainers"] = [gate]
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"labels": labels}, "spec": spec}


def _read_only_root(spec, container, worker, runner_cfg):
    """readOnlyRootFilesystem plus a size-capped emptyDir at each path Docker gets a tmpfs at (machines.Executor)."""
    size = tmpfs_size(runner_cfg)
    empty_dir = {"sizeLimit": size[:-1] + QUANTITY_UNITS[size[-1]]}
    medium = SCRATCH_MEDIUMS[worker.get("scratch_medium") or "memory"]
    if medium:
        empty_dir["medium"] = medium
    paths = ("/tmp", *RUNNER_SCRATCH)
    names = [f"cipool-scratch-{i}" for i in range(len(paths))]
    spec["volumes"] = [{"name": n, "emptyDir": dict(empty_dir)} for n in names]
    container["volumeMounts"] = [{"name": n, "mountPath": p} for n, p in zip(names, paths)]
    container["securityContext"]["readOnlyRootFilesystem"] = True
    # Make the scratch volumes' group explicit (Docker sets uid/gid on each tmpfs); restricted Pod Security allows it.
    spec["securityContext"].update(fsGroup=runner_cfg["gid"], fsGroupChangePolicy="OnRootMismatch")
    container["env"] = [{"name": "HOME", "value": RUNNER_HOME_DIR}]


class KubernetesBackend(WorkerBackend):
    kind = KIND
    measures_headroom = False  # the cluster scheduler places pods; slots bound how many run at once

    def __init__(self, machine, runner_cfg, run=_run):
        super().__init__(machine, runner_cfg, run)
        try:
            stored = json.loads(machine.get("backend") or "")
        except ValueError:
            raise ValueError("Kubernetes worker settings are missing") from None
        if not isinstance(stored, dict):
            raise ValueError("Kubernetes worker settings are missing")
        known = {k: stored.get(k) for k in KEYS if stored.get(k) not in (None, {}, "")}
        self.worker = {**validate_worker(machine["name"], known), "machine": machine["name"]}
        self.wait_reasons = {}  # pod name -> wait_reason(), from the last list()
        self.pod_nodes = {}  # pod name -> the node it was scheduled on, from the last list()

    def _kubectl(self, *args):
        w = self.worker
        cmd = ["kubectl"]
        if w["kubeconfig"]:
            cmd += ["--kubeconfig", w["kubeconfig"]]
        if w["context"]:
            cmd += ["--context", w["context"]]
        return cmd + ["--namespace", w["namespace"], *args]

    def _selector(self):
        return f"cipool=1,cipool.worker={label_value(self.worker['machine'])}"

    def _can_i(self, resource, subresource=None):
        extra = [f"--subresource={subresource}"] if subresource else []
        return self.run(self._kubectl("auth", "can-i", "create", resource, *extra, "--request-timeout=10s"),
                        timeout=15)

    def check_connection(self):
        try:
            results = [self._can_i("pods"), self._can_i("pods", "attach")]
        except TimeoutError:
            return "timed_out"
        except (OSError, ValueError):
            return "worker_access"
        if all(r.returncode == 0 and (r.stdout or "").strip() == "yes" for r in results):
            return "ready"
        # can-i prints "no" (exit 1) when the API answered but RBAC refused; anything else is a connection error.
        if any((r.stdout or "").strip() == "no" for r in results):
            return "worker_access"
        return "unreachable"

    def ping(self):
        r = self._can_i("pods")
        if r.returncode != 0 or (r.stdout or "").strip() != "yes":
            return False, "Kubernetes unavailable"
        return True, "kubernetes"

    def capacity(self):
        return None

    def list(self):
        r = self.run(self._kubectl("get", "pods", "-l", f"{self._selector()},!{READINESS_LABEL}", "-o", "json",
                                   "--request-timeout=20s"),
                     timeout=30)
        if r.returncode != 0:
            raise RuntimeError("Kubernetes list failed")
        try:
            items = json.loads(r.stdout or "").get("items") or []
        except (ValueError, AttributeError):
            raise RuntimeError("Kubernetes list failed") from None
        names, waits, nodes = set(), {}, {}
        for pod in items:
            meta = (pod or {}).get("metadata") or {}
            name = meta.get("name")
            labels = meta.get("labels") or {}
            if "cipool.runner" in labels and labels["cipool.runner"] != name:
                continue  # The inventory audit reports it. Do not register it as an orphan.
            phase = ((pod or {}).get("status") or {}).get("phase")
            # A finished pod's runner is gone; leaving it out lets reap delete it and free the slot.
            if isinstance(name, str) and POD_NAME_RE.fullmatch(name) and phase not in ("Succeeded", "Failed"):
                names.add(name)
                reason = wait_reason(pod)
                if reason:
                    waits[name] = reason
                node = ((pod or {}).get("spec") or {}).get("nodeName")
                if isinstance(node, str) and liveuse.NODE_NAME_RE.fullmatch(node):
                    nodes[name] = node
        self.wait_reasons, self.pod_nodes = waits, nodes
        return names

    def _get_json(self, *args, budget=None):
        r = self.run(self._kubectl("get", *args, "-o", "json", "--request-timeout=10s"),
                     timeout=(budget or liveuse.Budget()).left(15))
        if r.returncode != 0:
            raise RuntimeError("Kubernetes metrics read failed")
        try:
            return json.loads(r.stdout or "")
        except ValueError:
            raise RuntimeError("Kubernetes metrics read failed") from None

    def pod_usage(self, names, budget=None):
        """{pod: {"memory_mib", "cpu"}} from metrics-server for this worker's pods, in its namespace only (Role: get,
        list pods.metrics.k8s.io). Raises RuntimeError when refused or unreadable."""
        return liveuse.pod_metrics(self._get_json("pods.metrics.k8s.io", "-l", self._selector(), budget=budget), set(names))

    def node_usage(self, node, budget=None):
        """One node's use and allocatable capacity from metrics-server and its Node object (ClusterRole: get nodes and
        nodes.metrics.k8s.io). Raises RuntimeError when refused or unreadable."""
        if not isinstance(node, str) or not liveuse.NODE_NAME_RE.fullmatch(node):
            raise RuntimeError("bad node name")
        return liveuse.node_figures(self._get_json("nodes.metrics.k8s.io", node, budget=budget),
                                    self._get_json("node", node, budget=budget))

    def unidentified_pods(self, peer_labels=()):
        """Every pod in the runner namespace that lacks this worker's CIPool identity, as (name, phase, reason).

        Lists the whole namespace, not just label cipool=1, using the list right the controller already has. It
        only reports: deleting a pod CIPool did not tag could remove something the operator placed there, so the
        recovery (recreate the namespace) stays with the operator. Raises RuntimeError if the list fails.
        """
        r = self.run(self._kubectl("get", "pods", "-o", "json", "--request-timeout=20s"), timeout=30)
        if r.returncode != 0:
            raise RuntimeError("Kubernetes list failed")
        try:
            items = json.loads(r.stdout or "").get("items")
        except (ValueError, AttributeError):
            raise RuntimeError("Kubernetes list failed") from None
        if not isinstance(items, list):
            raise RuntimeError("Kubernetes list failed")
        mine, peers = label_value(self.worker["machine"]), frozenset(peer_labels)
        found = []
        for pod in items:
            reason = pod_identity_problem(pod, mine, peers)
            if reason is None:
                continue
            meta = pod.get("metadata") if isinstance(pod, dict) else None
            name = (meta or {}).get("name") if isinstance(meta, dict) else None
            status = pod.get("status") if isinstance(pod, dict) else None
            phase = (status or {}).get("phase") if isinstance(status, dict) else None
            # Names and phases come from whoever created the pod; keep only well-formed ones for display.
            found.append((name if isinstance(name, str) and POD_NAME_RE.fullmatch(name) else "(invalid name)",
                          phase if isinstance(phase, str) and phase.isalpha() and len(phase) <= 20 else "Unknown",
                          reason))
        return sorted(found)

    def start(self, name, repo, jit, on_failure=None, on_spawn=None, on_exit=None, on_output=None):
        if not isinstance(name, str) or not POD_NAME_RE.fullmatch(name):
            raise ValueError("bad runner name")
        validate_runner_config(self.cfg)
        if not isinstance(jit, str) or not jit or any(ch.isspace() for ch in jit):
            raise ValueError("invalid runner bootstrap response")
        if self.worker.get("egress_gate"):
            # The gate container treats a denial as "policy in force"; that holds only while the endpoints are up.
            if not all(egress.endpoint_listening(host, port) for host, port in gate_endpoints(self.worker)):
                raise LaunchRefused("an egress gate endpoint is not listening, so the runner's network policy "
                                    "cannot be confirmed; restore it or change egress_gate")
        overrides = pod_overrides(name, repo, self.worker, self.cfg)
        args = self._kubectl("run", name, f"--image={self.cfg['image']}", "--restart=Never", "--stdin", "--quiet", "--pod-running-timeout=5m", "--override-type=merge",
                             f"--overrides={json.dumps(overrides, sort_keys=True, separators=(',', ':'))}")
        # No --rm: if kubectl's attach ended early, --rm would delete a pod mid-job. A finished pod drops out of
        # list(), and reap deletes it.
        attached_launch(self.run, args, jit + "\n", on_failure=on_failure, name=name, on_spawn=on_spawn,
                        on_exit=on_exit, on_output=on_output)

    def workspace(self):
        return "disk" if self.worker.get("scratch_medium") == "disk" else super().workspace()

    def stop(self, name):
        if not isinstance(name, str) or not POD_NAME_RE.fullmatch(name):
            return
        # Wait (bounded) until the pod is gone, so the caller frees the slot and deregisters only after the job
        # has stopped. A pod that is already gone is success. --request-timeout bounds each API call, not the wait.
        try:
            r = self.run(self._kubectl("delete", "pod", name, "--ignore-not-found", "--wait=true",
                                       f"--timeout={STOP_WAIT_S}s", "--request-timeout=20s"), timeout=STOP_WAIT_S + 30)
        except TimeoutError as error:
            raise StopUnconfirmed("Kubernetes pod deletion may have been accepted; its outcome is unknown") from error
        if r.returncode == 0:
            return
        # kubectl prints `pod "NAME" deleted` once the API server accepts the deletion, before its bounded wait. After
        # that line, or after a request that timed out, the pod may still be stopping because of this call.
        accepted = DELETE_ACCEPTED.search(r.stdout or "") is not None
        unknown = accepted or REQUEST_TIMED_OUT.search(r.stderr or "") is not None
        # Not list(): it hides finished pods, so a failed delete of one would look like success and leak the pod.
        check = self.run(self._kubectl("get", "pod", name, "--ignore-not-found", "-o", "name",
                                       "--request-timeout=20s"), timeout=30)
        if check.returncode != 0 or (check.stdout or "").strip():
            if unknown:
                raise StopUnconfirmed("Kubernetes pod deletion was sent but its completion is unconfirmed")
            raise RuntimeError("Kubernetes could not remove runner pod")


    # --- readiness evidence (read-only apart from one short probe pod) -----------------------------------------
    def access_rules(self, namespace=None):
        """The credential's resource rules in a namespace (default: the runner namespace), from a
        SelfSubjectRulesReview. Returns (rules, incomplete). Raises RuntimeError if the API did not answer.
        """
        review = {"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectRulesReview",
                  "spec": {"namespace": namespace or self.worker["namespace"]}}
        # --validate=false: client-side schema validation lists CRDs, which a pod-only credential may not do. The
        # API server still validates the review.
        r = self.run(self._kubectl("create", "-f", "-", "-o", "json", "--validate=false", "--request-timeout=10s"),
                     input=json.dumps(review), timeout=15)
        if r.returncode != 0:
            raise RuntimeError("Kubernetes rules review failed")
        try:
            status = json.loads(r.stdout or "").get("status") or {}
            rules = status.get("resourceRules")
        except (ValueError, AttributeError):
            raise RuntimeError("Kubernetes rules review failed") from None
        if not isinstance(rules, list):
            raise RuntimeError("Kubernetes rules review failed")
        return rules, bool(status.get("incomplete"))

    def cluster_grants(self):
        """Broad grants outside the runner namespace, as readable strings: cluster-wide and in system namespaces.

        A pod-only credential cannot list namespaces, so RoleBindings in arbitrary other namespaces stay invisible;
        this covers cluster-wide bindings and the namespaces where a stray grant matters most.
        """
        found = []
        for verb, resource in (("*", "*"), ("get", "secrets"), ("list", "secrets"), ("create", "pods")):
            r = self.run(self._kubectl("auth", "can-i", verb, resource, "--all-namespaces", "--request-timeout=10s"),
                         timeout=15)
            answer = (r.stdout or "").strip()
            if answer == "yes":
                found.append(f"{verb} {resource} in all namespaces")
            elif answer != "no":
                raise RuntimeError("Kubernetes access review failed")
        for namespace in ("default", "kube-system"):
            if namespace == self.worker["namespace"]:
                continue
            rules, incomplete = self.access_rules(namespace)
            extra = [p for p in access_problems(rules, incomplete) if not p.startswith("missing ")]
            found.extend(f"{namespace}: {p}" for p in extra)
            # Outside the runner namespace no pod access at all is expected, subresources (log, attach) included.
            found.extend(f"{namespace}: {resource}" for rule in rules if isinstance(rule, dict)
                         for resource in rule.get("resources") or [] if str(resource).split("/")[0] == "pods")
        return sorted(set(found))

    def dry_run(self, name, overrides):
        """Server-side dry run of a pod: admission (Pod Security, policies, quota) runs and nothing is created."""
        if not isinstance(name, str) or not POD_NAME_RE.fullmatch(name):
            raise ValueError("bad pod name")
        return self.run(self._kubectl("run", name, f"--image={self.cfg['image']}", "--restart=Never",
                                      "--dry-run=server", "-o", "name", "--override-type=merge",
                                      f"--overrides={json.dumps(overrides, sort_keys=True, separators=(',', ':'))}",
                                      "--request-timeout=20s"), timeout=30)

    def api_server(self):
        """(host, port) of the API server this worker's credential talks to, read locally (no API call).

        The egress gate should be this endpoint: kubectl run stays attached to it through scheduling, the gate init
        container and runner start, so a denial seen by the gate cannot come from a stopped endpoint.
        """
        if self.worker["in_cluster"]:
            host, port = os.environ.get("KUBERNETES_SERVICE_HOST", ""), os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        else:
            r = self.run(self._kubectl("config", "view", "--minify", "-o",
                                       "jsonpath={.clusters[0].cluster.server}"), timeout=15)
            if r.returncode != 0:
                raise RuntimeError("kubeconfig has no current cluster")
            parsed = urllib.parse.urlsplit((r.stdout or "").strip())
            if parsed.scheme != "https" or not parsed.hostname:
                raise RuntimeError("kubeconfig server is not an https URL")
            host, port = parsed.hostname, str(parsed.port or 443)
        if not host or not port.isdecimal():
            raise RuntimeError("API server address unavailable")
        return host, int(port)

    def remove_stale_probes(self, now):
        """Delete readiness probe pods that outlived their deadline (a controller stopped mid-probe).

        A Pending probe holds the namespace's pod quota and activeDeadlineSeconds does not delete it. Only pods with
        this worker's readiness label are considered. Returns the names deleted; raises RuntimeError if the list fails.
        """
        selector = f"{self._selector()},{READINESS_LABEL}=1"
        r = self.run(self._kubectl("get", "pods", "-l", selector, "-o", "json", "--request-timeout=20s"), timeout=30)
        if r.returncode != 0:
            raise RuntimeError("Kubernetes list failed")
        try:
            items = json.loads(r.stdout or "").get("items")
        except (ValueError, AttributeError):
            raise RuntimeError("Kubernetes list failed") from None
        names = stale_probe_names(items, now)
        if names:
            self.run(self._kubectl("delete", "pod", *names, "--ignore-not-found", "--wait=false",
                                   "--request-timeout=20s"), timeout=30)
        return names

    def probe(self, name, overrides, stdin, timeout=PROBE_DEADLINE_S + 60):
        """Run one short pod from the pinned image with stdin attached and return kubectl's result.

        --rm deletes the pod after it exits; activeDeadlineSeconds bounds it if kubectl is interrupted.
        """
        if not isinstance(name, str) or not POD_NAME_RE.fullmatch(name):
            raise ValueError("bad pod name")
        return self.run(self._kubectl("run", name, f"--image={self.cfg['image']}", "--restart=Never", "--stdin",
                                      "--quiet", "--rm", "--pod-running-timeout=3m", "--override-type=merge",
                                      f"--overrides={json.dumps(overrides, sort_keys=True, separators=(',', ':'))}"),
                        input=stdin, timeout=timeout)


def readiness_overrides(name, worker, runner_cfg, command, repo=""):
    """The runner pod spec with a probe command: same image, user, security context, scratch, resources and labels.

    It keeps the runner's labels (NetworkPolicies select on them) and adds READINESS_LABEL, which list() excludes.
    """
    spec = pod_overrides(name, repo, worker, runner_cfg)
    labels = spec["metadata"]["labels"]
    labels[READINESS_LABEL] = "1"
    container = spec["spec"]["containers"][0]
    container["command"] = list(command)
    # Always: the kubelet resolves the digest against the registry even when the node has it cached, so a running
    # probe is evidence of registry pull access, not only of a cached copy.
    container["imagePullPolicy"] = "Always"
    spec["spec"]["activeDeadlineSeconds"] = PROBE_DEADLINE_S
    return spec


def privileged_overrides(name, repo, worker, runner_cfg):
    """A pod that restricted Pod Security must refuse: privileged, root and privilege escalation allowed.

    It is the unmodified runner pod with only the security context changed, so a refusal comes from that context.
    """
    spec = pod_overrides(name, repo, worker, runner_cfg)
    spec["spec"]["securityContext"] = {"runAsNonRoot": False, "runAsUser": 0}
    spec["spec"]["containers"][0]["securityContext"] = {"privileged": True, "allowPrivilegeEscalation": True,
                                                        "runAsNonRoot": False, "runAsUser": 0}
    return spec


def token_overrides(name, repo, worker, runner_cfg):
    """A pod restricted Pod Security allows but the CIPool runner pod policy refuses: it mounts a service account token.

    It is the unmodified runner pod with only automountServiceAccountToken changed, so a refusal comes from that rule.
    """
    spec = pod_overrides(name, repo, worker, runner_cfg)
    spec["spec"]["automountServiceAccountToken"] = True
    return spec


def stale_probe_names(items, now, grace=PROBE_DEADLINE_S + 120):
    """Readiness probe pods older than their deadline plus a grace period, from a `kubectl get pods -o json` list."""
    stale = []
    for pod in items if isinstance(items, list) else []:
        meta = (pod or {}).get("metadata") if isinstance(pod, dict) else None
        name = (meta or {}).get("name") if isinstance(meta, dict) else None
        created = (meta or {}).get("creationTimestamp") if isinstance(meta, dict) else None
        if not (isinstance(name, str) and POD_NAME_RE.fullmatch(name) and isinstance(created, str)):
            continue
        try:
            age = now - datetime.datetime.strptime(created, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc).timestamp()
        except ValueError:
            continue
        if age > grace:
            stale.append(name)
    return sorted(stale)


def access_problems(rules, incomplete):
    """Rules that exceed WORKER_RESOURCES, as readable strings. Missing pod create/delete/attach is a problem too."""
    problems, granted = [], {}
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, dict):
            problems.append("unreadable rule")
            continue
        groups, resources, verbs = (rule.get(k) or [] for k in ("apiGroups", "resources", "verbs"))
        # A rule limited to resourceNames cannot act on generated runner names, so it grants nothing needed here;
        # its verbs still must not exceed the allowed set.
        named = bool(rule.get("resourceNames"))
        for group in groups:
            for resource in resources:
                allowed = WORKER_RESOURCES.get((group, resource))
                extra = sorted(set(verbs) - (allowed or set()))
                if allowed is None or "*" in verbs or "*" in (group, resource) or extra:
                    shown = f"{group}/{resource}" if group else resource
                    problems.append(f"{shown}: {','.join(sorted(verbs))}")
                elif not named and not group:  # pods in metrics.k8s.io are figures, not the pods themselves
                    granted.setdefault(resource, set()).update(verbs)
    # The controller lists pods to reconcile, and kubectl run gets and watches the pod until it runs.
    for resource, verbs in (("pods", {"create", "delete", "get", "list", "watch"}), ("pods/attach", {"create"})):
        if not verbs <= granted.get(resource, set()):
            problems.append(f"missing {resource}: {','.join(sorted(verbs))}")
    if incomplete:
        problems.append("the API marked the rules review incomplete")
    return sorted(set(problems))


def peer_labels(workers, name):
    """cipool.worker labels of the other configured workers whose pods share this worker's namespace."""
    me = workers.get(name)
    if not me:
        return frozenset()
    return frozenset(label_value(other) for other, w in workers.items()
                     if other != name and all(w.get(k) == me.get(k) for k in TARGET_KEYS))


def identity_alert(findings):
    """The alert text for unidentified pods: a count and the first few names, never pod contents."""
    names = [name for name, _phase, _reason in findings[:AUDIT_NAMES_SHOWN]]
    more = len(findings) - len(names)
    listed = ", ".join(names) + (f" and {more} more" if more else "")
    return f"{len(findings)} pod(s) without CIPool identity in the runner namespace: {listed}"


BACKENDS[KIND] = KubernetesBackend
