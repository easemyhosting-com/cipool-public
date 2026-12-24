"""Report current evidence for one repository and one rootless Linux Docker worker."""
import json
import math
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager

from uuid import uuid4

from . import capacity, egress
from . import kubernetes
from .appauth import AppAuth, GITHUB_LOGIN, app_manifest
from .db import default_home
from .github import GHError, TokenProvider
from .machines import (BACKENDS, LocalExecutor, SSHExecutor, _run, _ssh_failure_detail, executor_for,
                       tailscale_cmd, tailscale_configured, validate_runner_config)

VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
REPO_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")
PROBE_ERRORS = (OSError, TimeoutError, ValueError)
GITHUB_ERRORS = (*PROBE_ERRORS, subprocess.SubprocessError, GHError, RuntimeError, KeyError, TypeError, AttributeError)
REPO_PERMISSIONS = ("metadata", "actions", "actions_variables", "administration")


def repository(value):
    owner, _, name = value.partition("/")
    if not GITHUB_LOGIN.fullmatch(owner) or not REPO_NAME.fullmatch(name) or name in (".", ".."):
        raise ValueError("Choose a repository as OWNER/REPO.")
    return value


@contextmanager
def read_db(path):
    """Read one snapshot without initializing or migrating controller state."""
    path = Path(path or Path(default_home()) / "cipool.db").resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        yield lambda sql, args=(): [dict(row) for row in conn.execute(sql, args)]


def read_scope(path, repo, worker):
    with read_db(path) as query:
        stored_repo = query("SELECT * FROM repos WHERE full_name=? COLLATE NOCASE", (repo,))
        machine = query("SELECT * FROM machines WHERE name=?", (worker,))
        return next(iter(stored_repo), {}), next(iter(machine), {})


def result(check, scope, status, source, reason, checked_at=None, *, required=True):
    return dict(check=check, scope=scope, status=status, source=source, reason=reason,
                checked_at=checked_at, required=required)


def passed(checks):
    required = [row for row in checks if row["required"]]
    return bool(required) and all(row["status"] == "pass" for row in required)


def command(run, argv, **kwargs):
    """Suppress raw command output in failure reports, which may contain private inventory."""
    try:
        return run(argv, **kwargs)
    except PROBE_ERRORS:
        return None


def stdout(response):
    return (response.stdout or "").strip() if response is not None and response.returncode == 0 else ""


def recorded_repo(repo, now, interval):
    checked = repo.get("last_seen")
    if type(checked) not in (int, float) or not math.isfinite(checked):
        return "No discovery timestamp. Confirm App access with --probe-github.", None
    if not 0 <= now - checked <= interval:
        return "The discovery record is stale or future-dated. Confirm App access with --probe-github.", checked
    if not repo.get("accessible"):
        return "Discovery previously saw this repository but now marks it inaccessible. Check App repository selection.", checked
    return "Recent discovery saw this repository. Use --probe-github to verify the current App can read it.", checked


def github_checks(repo_name, stored, now, interval, app, tokens, probe):
    owner = repo_name.split("/")[0]
    try:
        configured = app.configured()
    except GITHUB_ERRORS:
        configured = False
    yield result("app_config", "controller", "configured" if configured else "fail", "local App files",
                 "App ID and private key are configured." if configured else
                 "Configure the App and check ownership and permissions on its credentials.", required=False)
    fallback = bool(tokens._gh(owner))
    yield result("gh_fallback", owner, "configured" if fallback else "unknown", "local gh credential store",
                 "A local gh credential exists. Check its identity and grants before using it for account operations."
                 if fallback else "No local gh credential was found. Sign in if an account operation requires gh.",
                 now, required=False)

    if not configured or not probe:
        reason = ("Use --probe-github to check the scoped App installation." if configured else
                  "Configure the App before checking its installation.")
        yield result("app_installation", repo_name, "unknown" if configured else "fail", "local App files", reason)
        reason, checked = recorded_repo(stored, now, interval)
        yield result("repository_access", repo_name, "unknown", "controller discovery history", reason, checked)
        yield result("required_permissions", repo_name, "unknown", "App installation grants",
                     "Use --probe-github to inspect the installation's current grants.")
        return

    try:
        status, installation = app.repository_installation(repo_name)
    except GITHUB_ERRORS:
        status, installation = 0, {}
    installation_id = installation.get("id") if isinstance(installation, dict) else None
    installed = status == 200 and type(installation_id) is int and installation_id > 0
    verified = installed and "suspended_at" in installation and installation["suspended_at"] is None
    denied = status == 404 or (installed and bool(installation.get("suspended_at")))
    installation_status = "pass" if verified else "fail" if denied else "unknown"
    yield result("app_installation", repo_name, installation_status, "GitHub App installation lookup",
                 "The configured App has an active installation for this repository." if verified else
                 "Check the App credentials, repository selection and installation suspension in GitHub.", now)

    repo_status = "unknown"
    repo_reason = "Verify the App installation before checking repository access."
    if verified:
        try:
            status, repo = app.read_installation_repository(installation_id, repo_name)
        except GITHUB_ERRORS:
            status, repo = 0, {}
        if status == 200 and isinstance(repo, dict) and str(repo.get("full_name")).casefold() == repo_name.casefold():
            stored_id = stored.get("github_id")
            if stored_id is not None and repo.get("id") != stored_id:
                repo_status = "fail"
                repo_reason = "The repository identity changed or could not be verified. Refresh discovery and review admission."
            elif repo.get("private") is True and repo.get("archived") is False:
                repo_status = "pass"
                repo_reason = "The App read the selected private, unarchived repository."
            else:
                repo_status = "fail"
                repo_reason = "Select a private, unarchived repository for the canary."
        else:
            repo_status = "fail" if status in (401, 403, 404) else "unknown"
            repo_reason = "Check that the App can read the selected repository, then rerun --probe-github."
    yield result("repository_access", repo_name, repo_status, "GitHub repository API with App installation token",
                 repo_reason, now)

    grants = installation.get("permissions") if verified else None
    account = installation.get("account") if verified else None
    account_type = account.get("type") if isinstance(account, dict) else None
    if not isinstance(grants, dict) or account_type not in ("Organization", "User"):
        yield result("required_permissions", repo_name, "unknown", "GitHub App installation grants",
                     "Check that GitHub reports the installation grants and account type.", now)
        return
    required = REPO_PERMISSIONS + (("organization_administration",) if account_type == "Organization" else ())
    manifest = app_manifest("cipool", "")["default_permissions"]
    missing = [f"{permission} ({manifest[permission]})" for permission in required
               if grants.get(permission) != manifest[permission]]
    yield result("required_permissions", repo_name, "fail" if missing else "pass", "GitHub App installation grants",
                 "Review missing or mismatched grants: " + ", ".join(missing) if missing else
                 "The installation grants match the required repository and applicable organization permissions.", now)


def worker_run(run, argv, **kwargs):
    if argv[0] == "ssh":
        # OpenSSH uses the first value for each option. Force a new, strictly checked session.
        argv = ["ssh", "-o", "ControlPath=none", "-o", "ControlMaster=no", "-o", "ControlPersist=no",
                "-o", "UpdateHostKeys=no", "-o", "VerifyHostKeyDNS=no", *argv[1:]]
    return run(argv, **kwargs)


def worker_executor(machine, cfg, run):
    kind = machine.get("kind")
    if BACKENDS.get(kind) not in (LocalExecutor, SSHExecutor):
        return None
    if kind == "static-ssh" and cfg.get("ssh_hosts", {}).get(machine["name"]) != machine["host"]:
        return None
    return executor_for(machine, cfg["runner"], lambda argv, **kw: worker_run(run, argv, **kw))


DOCKER_LOCAL_SOCKET = '''if [ -n "${DOCKER_CONTEXT:-}" ] || [ -z "${DOCKER_HOST:-}" ]; then
    endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}') || exit 1
else
    endpoint=$DOCKER_HOST
fi
case "$endpoint" in unix:///*) ;; *) exit 1 ;; esac'''

DOCKER_ENDPOINT = re.compile(r"unix:///[A-Za-z0-9._/@+-]+")
# Print the resolved endpoint first, then read the daemon through that endpoint. Later probe launches
# reuse the same endpoint, so evidence from different daemons cannot be combined.
DOCKER_RUNTIME = DOCKER_LOCAL_SOCKET + """
printf '%s\\n' "$endpoint"
unset DOCKER_CONTEXT DOCKER_HOST
docker --host "$endpoint" info --format '{"id":{{json .ID}},"type":{{json .OSType}},"system":{{json .OperatingSystem}},"security":{{json .SecurityOptions}}}'"""
DOCKER_STORE = '''
store=$(docker info --format '{{.DockerRootDir}}') || exit 1
case "$store" in /*) ;; *) exit 1 ;; esac
LC_ALL=C df -Pk "$store"'''


def pinned_docker(endpoint, script):
    """Run Docker commands against the endpoint verified by probe_rootless, ignoring later context changes."""
    return ("unset DOCKER_CONTEXT DOCKER_HOST\nexport DOCKER_HOST=" + shlex.quote(endpoint) + "\n" + script)


def disk_check(executor, worker, now, min_free_gib, endpoint):
    try:
        response = executor._wrap(pinned_docker(endpoint, DOCKER_STORE), timeout=15)
        # POSIX df -P writes one row per filesystem. Read available KiB ahead of Use% and the mount path.
        line = stdout(response).splitlines()[-1]
        free_kib = int(re.search(r"\s([0-9]+)\s+[0-9]+%\s+", line)[1])
    except (*PROBE_ERRORS, IndexError, TypeError):
        return result("disk", worker, "unknown", "Docker data-root filesystem",
                      "Check that Docker uses a local Unix socket and that the worker login can read df for its data root.", now)
    sufficient = free_kib >= min_free_gib * 1024**2
    return result("disk", worker, "pass" if sufficient else "fail", "Docker data-root filesystem",
                  f"{free_kib / 1024**2:.2f} GiB free. Required: {min_free_gib} GiB." +
                  ("" if sufficient else " Free space on the Docker data filesystem and rerun the probe."), now)


def probe_rootless(executor):
    """Use the selected Docker CLI and its current daemon, independent of inventory history.

    Returns (status, reason, endpoint). The endpoint is the verified local socket, set only on a pass."""
    host_os = stdout(command(executor._wrap, "uname -s", timeout=12))
    if not host_os:
        return "unknown", "Check that the worker login can report its operating system with uname -s.", None
    if host_os != "Linux":
        return "fail", "This profile requires a Linux worker host.", None

    response = command(executor._wrap, DOCKER_RUNTIME, timeout=25)
    unknown = ("unknown", "Check that the Docker CLI uses a local Unix socket and reports daemon security options.",
               None)
    endpoint, _, body = stdout(response).partition("\n")
    if not DOCKER_ENDPOINT.fullmatch(endpoint):
        return unknown
    try:
        info = json.loads(body)
    except ValueError:
        return unknown
    if not isinstance(info, dict):
        return unknown
    daemon_type, daemon_system, security = (info.get(key) for key in ("type", "system", "security"))
    if not isinstance(daemon_type, str) or not daemon_type or not isinstance(daemon_system, str) or not daemon_system:
        return unknown
    if daemon_type != "linux" or daemon_system == "Docker Desktop":
        return "fail", "This profile requires a native Linux Docker daemon.", None
    if not isinstance(security, list) or not security or any(
            not isinstance(option, str) or not option.startswith("name=") or option == "name="
            for option in security):
        return unknown
    if "name=rootless" not in security:
        return "fail", "The Docker daemon reports rootful operation. Select its rootless context for the worker login.", None
    if not isinstance(info.get("id"), str) or not info["id"]:
        return unknown
    executor.docker_binding = [endpoint, info["id"]]
    return "pass", "The Docker daemon reports rootless mode on the Linux worker.", endpoint


def worker_checks(worker, machine, executor, runner, image_ok, probe, min_free_gib, clock, egress_targets=None):
    ssh = isinstance(executor, SSHExecutor)
    eligible = connected = False
    endpoint = None
    if executor is not None:
        yield result("worker_runtime_config", worker, "configured", "worker inventory and engine selection",
                     f"CIPool uses the {executor.engine} CLI for this worker. Use --probe-worker for current daemon evidence.",
                     required=False)
    if executor is None:
        reason = "Select a registered container worker in the current inventory. The profile requires rootless Linux Docker."
    elif not probe:
        reason = "Use --probe-worker to inspect the selected worker with its configured connection."
    else:
        response = command(executor._wrap, "true", timeout=12) if ssh else None
        if ssh:
            connected = response is not None and response.returncode == 0
            failure = _ssh_failure_detail(response.stderr) if response is not None else ""
            failed_key = "host key" in failure
            yield result("ssh_host_key", worker, "pass" if connected else "fail" if failed_key else "unknown",
                         "fresh OpenSSH connection with strict host-key checking",
                         "OpenSSH accepted the pinned host key and authenticated." if connected else
                         "Verify the fingerprint out of band, then check known_hosts, SSH connectivity and the login.", clock())
        else:
            connected = True
        if connected:
            if executor.engine == "docker":
                status, runtime_reason, endpoint = probe_rootless(executor)
                source = "worker OS and Docker daemon security options"
            else:
                status, runtime_reason, endpoint = "fail", "The selected runtime is Podman. Choose a Docker worker for this profile.", None
                source = "worker engine selection"
            eligible = status == "pass"
            yield result("worker_rootless", worker, status, source, runtime_reason, clock())
        reason = "Verify the worker connection and Linux Docker backend before checking its runtime."

    if not connected:
        yield result("worker_rootless", worker, "unknown", "worker inventory", reason)
    if not (ssh and probe):
        local = machine.get("kind") == "local"
        yield result("ssh_host_key", worker, "not_applicable" if local else "unknown", "worker inventory",
                     "This worker uses a local connection." if local else reason, required=not local)

    disk = (disk_check(executor, worker, clock(), min_free_gib, endpoint) if eligible else
            result("disk", worker, "unknown", "Docker data-root filesystem", reason))
    yield disk
    if egress_targets:
        yield image_pull_check(worker, executor, runner, endpoint, image_ok, disk["status"], clock)
        if endpoint is not None and image_ok and disk["status"] == "pass":
            # An uncached pull can consume enough of the Docker data root to invalidate the earlier check.
            yield disk_check(executor, worker, clock(), min_free_gib, endpoint)
    else:
        reason = ("Supply approved --egress-target fixtures with --probe-egress."
                  if egress_targets is not None else
                  "Use --probe-egress with approved listening fixtures to verify egress isolation.")
        yield result("image_pull", worker, "unknown", "Docker image pull for the configured digest",
                     reason)
    yield from image_checks(worker, executor if eligible else None, runner, image_ok, clock, endpoint)
    yield from egress_checks(worker, executor, runner, endpoint if image_ok else None, clock, egress_targets)


def egress_checks(worker, executor, runner, endpoint, clock, targets):
    """Launch the probe on the exact daemon endpoint that passed the rootless check."""
    if targets is None:
        network = "A runner network is configured." if runner.get("network") else "No runner network is configured."
        yield result("egress", worker, "unknown", egress.SOURCE,
                     f"{network} Use --probe-egress with approved listening fixtures to check isolation.")
        return
    if endpoint is None:
        yield result("egress", worker, "unknown", egress.SOURCE,
                     "Verify rootless Linux Docker and configure a pinned runner image before checking egress.")
        return

    def run(argv, **kwargs):
        return command(executor._wrap, pinned_docker(endpoint, "docker " + argv), **kwargs)

    status, reason, checks = egress.checks(run, runner, targets)
    checked_at = clock()
    yield result("egress", worker, status, egress.SOURCE, reason, checked_at)
    for category, family, outcome, detail in checks:
        yield result(f"egress_{category}_ipv{family}", worker, outcome, egress.SOURCE, detail, checked_at,
                     required=False)


def image_pull_check(worker, executor, runner, endpoint, image_ok, disk_status, clock):
    source = "Docker image pull for the configured digest"
    if endpoint is None or not image_ok or disk_status != "pass":
        return result("image_pull", worker, "unknown", source,
                      "Verify rootless Linux Docker, available disk space and the pinned runner image first.")
    argv = "docker image pull --quiet -- " + shlex.quote(runner["image"])
    response = command(executor._wrap, pinned_docker(endpoint, argv), timeout=60)
    pulled = response is not None and response.returncode == 0
    return result("image_pull", worker, "pass" if pulled else "unknown", source,
                  "The worker pulled the configured digest from its registry." if pulled else
                  "The pull did not complete. Check registry connectivity and pull authorization on this worker.",
                  clock())


def image_checks(worker, executor, runner, image_ok, clock, endpoint=None):
    if executor is None or not image_ok:
        yield result("image_cached", worker, "unknown", "worker image store",
                     "Configure a pinned runner image and verify the Linux Docker connection.")
        label, checked = "", None
    else:
        template = "{{index .Config.Labels \"io.cipool.runner-version\"}}"
        argv = f"image inspect --format {shlex.quote(template)} -- {shlex.quote(runner['image'])}"
        response = command(executor._wrap, pinned_docker(endpoint, "docker " + argv), timeout=15)
        checked = clock()
        present = response is not None and response.returncode == 0
        missing = response is not None and "no such image" in (response.stderr or "").lower()
        yield result("image_cached", worker, "pass" if present else "fail" if missing else "unknown",
                     "Docker image inspect for the configured digest",
                     "The configured digest is present in the worker cache." if present else
                     "Check the worker's image store and verify the exact digest on this worker.", checked)
        label = stdout(response)
    version = VERSION.fullmatch(label)
    yield result("image_version", worker, "pass" if version else "unknown", "cached image runner-version label",
                 f"The cached digest declares runner version {label}. Check the GitHub support window separately."
                 if version else "Inspect a verified runner build with the runner-version label.", checked)


def tailscale_check(required, run, now, worker):
    """Required only for a worker discovered through Tailscale. It is then that worker's own check, so it never counts
    against a worker that does not need Tailscale."""
    scope = worker if required else "controller"
    if not required and not tailscale_configured():
        return result("tailscale_version", "controller", "not_applicable", "Tailscale configuration",
                      "This worker does not use Tailscale inventory and Tailscale is unconfigured.", required=False)
    response = command(run, tailscale_cmd("status", "--json"), timeout=5)
    try:
        status = json.loads(stdout(response))
    except ValueError:
        status = None
    if not isinstance(status, dict):
        status = {}
    version = re.fullmatch(r"(\d+\.\d+\.\d+)(?:[-+][A-Za-z0-9.+-]+)?", str(status.get("Version")))
    connected = status.get("BackendState") == "Running"
    return result("tailscale_version", scope, "pass" if version and connected else "unknown",
                  "local Tailscale daemon status",
                  f"The connected Tailscale daemon reports version {version[1]}." if version and connected else
                  "Check the configured Tailscale socket and confirm the daemon is connected and reports a version.",
                  now, required=required)


DOCKER_PROFILE = "rootless-linux-docker"
KUBERNETES_PROFILE = "kubernetes-namespace"
K8S_UNPROBED = "Use --probe-worker to check the namespace with the worker's own kubeconfig."


def kubernetes_checks(worker, machine, runner, image_ok, probe, clock, egress_targets=None, run=_run, repo="",
                      listening=None):
    """Evidence that a Kubernetes namespace worker isolates runner pods like the rootless Docker profile does.

    Every check uses the worker's own credential. Apart from one short probe pod (pinned image, runner security
    context, deleted on exit) nothing is created: admission is checked with server-side dry runs.
    """
    names = ("worker_connection", "k8s_access", "k8s_admission", "k8s_egress_gate", "image_pull", "egress")
    listening = listening or egress.endpoint_listening  # resolved per call so tests can patch it
    try:
        backend = kubernetes.KubernetesBackend(machine, runner, run=lambda argv, **kw: worker_run(run, argv, **kw))
    except (ValueError, KeyError):
        backend = None
    if backend is None or not probe:
        reason = K8S_UNPROBED if backend is not None else "Select a configured Kubernetes worker in the current inventory."
        for name in names:
            yield result(name, worker, "unknown", "worker kubeconfig", reason)
        return
    try:
        connection = backend.check_connection()
    except PROBE_ERRORS:
        connection = "unreachable"
    connected = connection == "ready"
    yield result("worker_connection", worker, "pass" if connected else "fail" if connection == "worker_access"
                 else "unknown", "kubectl auth can-i with the worker kubeconfig",
                 "The worker credential can create and attach pods in its namespace." if connected else
                 "Check the kubeconfig, the API server's reachability and the pod create/attach grants.", clock())
    if not connected:
        for name in names[1:]:
            yield result(name, worker, "unknown", "worker kubeconfig",
                         "Verify the worker connection before checking the namespace.")
        return

    try:
        problems = kubernetes.access_problems(*backend.access_rules()) + backend.cluster_grants()
        status = "fail" if problems else "pass"
        reason = ("The credential is limited to runner pods in this namespace, with no cluster-wide grants and none "
                  "in default or kube-system." if not problems else
                  "Grant only pod create/get/list/watch/delete and pods/attach in the runner namespace; found: "
                  + "; ".join(problems[:6]))
    except (*PROBE_ERRORS, RuntimeError):
        status, reason = "unknown", "The SelfSubjectRulesReview did not answer. Retry when the API is reachable."
    yield result("k8s_access", worker, status, "SelfSubjectRulesReview in the runner namespace", reason, clock())

    try:
        backend.remove_stale_probes(clock())  # a leftover probe would hold the quota the dry runs and probe need
    except (*PROBE_ERRORS, RuntimeError):
        pass  # The checks below still run; a held quota shows up as unknown.
    stem = f"cipool-readiness-{uuid4().hex[:10]}"
    try:
        refused = backend.dry_run(stem + "-priv", kubernetes.privileged_overrides(stem + "-priv", repo,
                                                                                  backend.worker, runner))
        # The unmodified runner pod spec (its deadline, command and labels), as dispatch would launch it.
        accepted = backend.dry_run(stem + "-ok", kubernetes.pod_overrides(stem + "-ok", repo, backend.worker, runner))
        token = backend.dry_run(stem + "-sa", kubernetes.token_overrides(stem + "-sa", repo, backend.worker, runner))

        def text(response):
            return f"{response.stderr or ''} {response.stdout or ''}".lower()

        def denied(response, marker):
            # Each specimen must be refused by its own control; a quota or other 403 proves nothing about policy.
            return response.returncode != 0 and marker in text(response) and "exceeded quota" not in text(response)
        quota = any("exceeded quota" in text(r) for r in (refused, token, accepted))
        if accepted.returncode != 0 and "no priorityclass with name" in text(accepted):
            status, reason = "fail", ("The worker's priority_class does not exist in the cluster, so every runner pod "
                                      "is refused. Create the PriorityClass or remove the setting.")
        elif denied(refused, "podsecurity") and denied(token, "validatingadmissionpolicy") and accepted.returncode == 0:
            status, reason = "pass", ("Admission refused a privileged root pod and a pod with a service account "
                                      "token, and accepted the runner pod spec (server-side dry runs).")
        elif refused.returncode == 0:
            status, reason = "fail", ("The namespace admitted a privileged root pod. Enforce restricted Pod Security "
                                      "and the runner pod policy on it.")
        elif token.returncode == 0:
            status, reason = "fail", ("The namespace admitted a pod with a service account token. Bind the CIPool "
                                      "runner pod policy to this namespace.")
        elif quota:
            status, reason = "unknown", "The pod quota is in use. Retry when no runner pod is running."
        else:
            status, reason = "unknown", "Admission did not refuse the privileged pod for a policy reason, or refused the runner pod."
    except (*PROBE_ERRORS, RuntimeError):
        status, reason = "unknown", "The server-side dry runs did not complete."
    yield result("k8s_admission", worker, status, "server-side dry runs with the worker kubeconfig", reason, clock())

    # NetworkPolicy can attach to a pod seconds after it starts. The gate init container holds the runner until a
    # prohibited endpoint is denied from inside the pod; the controller checks that endpoint listens before each
    # launch, so the denial comes from the policy, not from a stopped service.
    # The gate must be the worker's own API server: the launch's kubectl session stays attached to it while the gate
    # runs, so a denial seen by the gate cannot be a stopped endpoint.
    gate = kubernetes.gate_endpoints(backend.worker)
    try:
        api = kubernetes.endpoint_addresses(*backend.api_server())
    except (*PROBE_ERRORS, RuntimeError):
        api = set()
    gate_addresses = {address for endpoint in gate for address in kubernetes.endpoint_addresses(*endpoint)}
    if len(gate) < 2:
        gate_row = ("fail", "Set egress_gate to the worker's API server address plus at least one other prohibited "
                            "endpoint (metadata, node, kubelet), so runners wait until the NetworkPolicy is enforced.")
    elif not api:
        gate_row = ("unknown", "Could not read the worker's API server address to compare with egress_gate.")
    elif not api & gate_addresses:
        gate_row = ("fail", "egress_gate must include the worker's API server address, which the launch stays "
                            "attached to.")
    elif all(listening(host, port) for host, port in gate):
        gate_row = ("pass", "Runner pods wait until every gate endpoint, the worker's API server among them, is denied "
                            "from inside the pod; each accepts connections from the controller.")
    else:
        gate_row = ("fail", "A gate endpoint does not accept connections from the controller; launches are refused "
                            "until it does.")
    yield result("k8s_egress_gate", worker, gate_row[0], egress.LISTENING_SOURCE, gate_row[1], clock())

    if not image_ok or egress_targets is None:
        reason = ("Configure a pinned runner image first." if not image_ok else
                  "Use --probe-egress with approved listening fixtures.")
        for name in names[4:]:
            yield result(name, worker, "unknown", "runner configuration", reason)
        return

    # The probe pod is a runner pod with a probe command, gate included: it measures what a job would see.
    name = stem + "-probe"
    overrides = kubernetes.readiness_overrides(name, backend.worker, runner, [egress.NODE, "-e", egress.PROBE], repo)
    fixtures_up = {key: listening(ip, port) for key, (_c, _f, ip, port) in egress_targets.items()}

    def launch(stdin):
        try:
            return backend.probe(name, overrides, stdin)
        except PROBE_ERRORS:
            return None

    def still_up():
        # Evaluated after the probe: a fixture counts only if it listened before and after the pod's attempts.
        return {key: fixtures_up[key] and listening(ip, port) for key, (_c, _f, ip, port) in egress_targets.items()}

    status, reason, rows = egress.checks(None, runner, egress_targets, launch=launch, listening=still_up)
    checked_at = clock()
    pulled = bool(rows)
    yield result("image_pull", worker, "pass" if pulled else "unknown", "readiness pod from the pinned digest",
                 "A pod pulled (imagePullPolicy Always) and ran the configured digest on this worker's cluster."
                 if pulled else
                 "The probe pod did not run. Check image pull access, the pod quota, the egress gate and the node "
                 "architecture.", checked_at)
    yield result("egress", worker, status, egress.SOURCE, reason, checked_at)
    for category, family, outcome, detail in rows:
        yield result(f"egress_{category}_ipv{family}", worker, outcome, egress.SOURCE, detail, checked_at,
                     required=False)


def repository_checks(cfg, repo_name, stored_repo, *, clock=time.time, app=None, tokens=None):
    """GitHub App, access and permission checks for one more repository in a multi-repository live scope."""
    return list(github_checks(repo_name, stored_repo, clock(), cfg["discovery_interval_s"] * 3,
                              AppAuth() if app is None else app, TokenProvider() if tokens is None else tokens, True))


def report(cfg, repo_name, worker, stored_repo, machine, *, probe_worker=False, probe_github=False,
           min_free_gib=5, egress_targets=None, run=_run, clock=time.time, app=None, tokens=None, capture_binding=False):
    now = clock()
    app = AppAuth() if app is None else app
    tokens = TokenProvider() if tokens is None else tokens
    try:
        # The resources a launched runner gets, not the raw [runner] table.
        runner = capacity.dispatch_runner(cfg["runner"], capacity.limits(cfg.get("placement", {})))
    except (ValueError, KeyError, TypeError):
        runner = cfg["runner"]
    try:
        validate_runner_config(runner)
    except ValueError as error:
        image = result("runner_config", "controller", "fail", "runner configuration", str(error))
    else:
        image = result("runner_config", "controller", "configured", "runner configuration",
                       "The runner has a digest pin, non-root user and the CIPool entrypoint.", required=False)
    checks = [image, *github_checks(repo_name, stored_repo, now, cfg["discovery_interval_s"] * 3, app, tokens, probe_github)]
    if machine.get("kind") == kubernetes.KIND:
        profile = KUBERNETES_PROFILE
        usable = image["status"] == "configured"
        try:
            kubernetes.runner_limits(runner)
        except ValueError as error:  # only pods need this format, so it is this worker's own check
            usable = False
            checks.append(result("runner_config", worker, "fail", "runner configuration", str(error)))
        checks.extend(kubernetes_checks(worker, machine, runner, usable, probe_worker,
                                        clock, egress_targets, run, repo_name))
    else:
        profile = DOCKER_PROFILE
        executor = worker_executor(machine, cfg, run)
        checks.extend(worker_checks(worker, machine, executor, runner, image["status"] == "configured", probe_worker,
                                    min_free_gib, clock, egress_targets))
    checks.append(tailscale_check(machine.get("kind") == "ssh", run, clock(), worker))
    report_data = {"profile": profile, "repository": repo_name, "worker": worker, "checked_at": now,
                   "ready": passed(checks), "checks": checks}
    if capture_binding and profile == DOCKER_PROFILE and executor is not None:
        report_data["docker_binding"] = executor.docker_binding
    return report_data


def cli(a, load_config):
    try:
        repo = repository(a.repo)
        if a.min_free_gib <= 0:
            raise ValueError("--min-free-gib must be positive.")
        if a.egress_target and not a.probe_egress:
            raise ValueError("--egress-target requires --probe-egress.")
        targets = egress.targets_from_args(a.egress_target) if a.probe_egress else None
        stored_repo, machine = read_scope(a.db, repo, a.worker)
        outcome = report(load_config(a.config), repo, a.worker, stored_repo, machine,
                                  probe_worker=a.probe_worker or a.probe_egress, probe_github=a.probe_github,
                                  min_free_gib=a.min_free_gib, egress_targets=targets)
    except sqlite3.Error:
        sys.exit("Readiness requires a readable controller database with the current schema.")
    except ValueError as error:
        sys.exit(str(error))
    print_report(outcome, as_json=a.json)
    if not outcome["ready"]:
        sys.exit(1)


def print_report(outcome, *, as_json=False, file=None):
    if as_json:
        print(json.dumps(outcome, indent=2), file=file)
        return
    status = "ready" if outcome["ready"] else "not ready"
    scope = (f" for {outcome['repository']} on {outcome['worker']}"
             if outcome["repository"] and outcome["worker"] else "")
    print(f"{outcome['profile']} report{scope}: {status}", file=file)
    for row in outcome["checks"]:
        checked = row["checked_at"]
        when = "" if checked is None else time.strftime(" · %Y-%m-%d %H:%M:%S UTC", time.gmtime(checked))
        print(f"{row['check']} [{row['scope']}] {row['status']} ({row['source']}{when})", file=file)
        print(f"  {row['reason']}", file=file)
