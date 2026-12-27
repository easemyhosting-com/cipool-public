"""Machine connectors: Tailscale discovery + executors that start/stop runner containers.

Executors never put secrets on a command line: the JIT config goes in through stdin
to the runner entrypoint, so it never shows up in `ps` locally or remotely.
"""
import json, os, re, selectors, shlex, shutil, signal, socket, subprocess, threading, time

from .capacity import PROBE, RUNNER_MEMORY, parse_runner_memory, parse_sample
from . import machine_history

SSH_USER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
SSH_HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}")
IMAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9./:_-]*@sha256:[a-f0-9]{64}")


def valid_ssh_user(value):
    return not value or SSH_USER_RE.fullmatch(value) is not None


RUNNER_KEYS = ("image", "entrypoint", "uid", "gid", "memory", "cpus", "pids_limit", "read_only_root", "tmpfs_size", "scratch_medium",
               "network", "max_job_seconds", "worker_lifetime_watchdog", "worker_lifetime_grace_seconds")
# A Docker network name the operator created on every Docker worker. No ':' (refuses container:<id>).
NETWORK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
TMPFS_SIZE_RE = re.compile(r"([1-9][0-9]{0,5})([kmg])")
TMPFS_UNITS = {"k": 2**10, "m": 2**20, "g": 2**30}
DEFAULT_TMPFS_SIZE = "1g"
# GitHub Actions allows a self-hosted job to run for at most five days.
MAX_JOB_SECONDS = 5 * 24 * 60 * 60
# Writable paths under read_only_root, all from runner/Dockerfile: the workspace (with _temp, _actions and the _tool
# cache), the listener's logs, HOME, and the directory the decoded JIT config is written to through symlinks.
RUNNER_SCRATCH = ("/home/runner/_work", "/home/runner/_diag", "/home/runner/_home", "/home/runner/.cipool")
RUNNER_HOME_DIR = "/home/runner/_home"
# The worker removes its own container this long after max_job_seconds, even if the controller never saw the job
# start or can no longer reach GitHub. The slack covers the wait for a job and the runner's startup.
DEFAULT_WORKER_LIFETIME_GRACE_SECONDS = 900
MAX_WORKER_LIFETIME_GRACE_SECONDS = 24 * 60 * 60


def tmpfs_size(cfg):
    """The size cap for each writable mount under read_only_root, as Docker and the kernel write it ('1g')."""
    return cfg.get("tmpfs_size") or DEFAULT_TMPFS_SIZE


def validate_hardening(cfg):
    """Check the hardening keys of [runner]."""
    unknown = set(cfg) - set(RUNNER_KEYS)
    if unknown:
        raise ValueError(f"[runner] may set only: {', '.join(RUNNER_KEYS)}")
    read_only = cfg.get("read_only_root", False)
    if type(read_only) is not bool:
        raise ValueError("[runner] read_only_root must be true or false")
    medium = cfg.get("scratch_medium", "memory")
    if medium not in ("memory", "disk"):
        raise ValueError("[runner] scratch_medium must be memory or disk")
    if medium == "disk" and not read_only:
        raise ValueError("[runner] disk scratch needs read_only_root = true")
    size = cfg.get("tmpfs_size")
    if size is not None:
        match = TMPFS_SIZE_RE.fullmatch(size) if isinstance(size, str) else None
        if not match or not 2**20 <= int(match[1]) * TMPFS_UNITS[match[2]] <= 64 * 2**30:
            raise ValueError("[runner] tmpfs_size must be a size from 1m to 64g, such as '512m' or '2g'")
        if not read_only:
            raise ValueError("[runner] tmpfs_size needs read_only_root = true")
    network = cfg.get("network", "")
    if not isinstance(network, str) or (network and not NETWORK_RE.fullmatch(network)):
        raise ValueError("[runner] network must be a Docker network name: letters, digits, '.', '_' or '-'")
    if network.casefold() == "host":
        raise ValueError("[runner] network must not be host: jobs would share the worker's network stack")
    deadline = cfg.get("max_job_seconds", MAX_JOB_SECONDS)
    if type(deadline) is not int or not 1 <= deadline <= MAX_JOB_SECONDS:
        raise ValueError(f"[runner] max_job_seconds must be a whole number from 1 to {MAX_JOB_SECONDS}")
    if type(cfg.get("worker_lifetime_watchdog", False)) is not bool:
        raise ValueError("[runner] worker_lifetime_watchdog must be true or false")
    grace = cfg.get("worker_lifetime_grace_seconds", DEFAULT_WORKER_LIFETIME_GRACE_SECONDS)
    if type(grace) is not int or not 0 <= grace <= MAX_WORKER_LIFETIME_GRACE_SECONDS:
        raise ValueError("[runner] worker_lifetime_grace_seconds must be a whole number from 0 to "
                         f"{MAX_WORKER_LIFETIME_GRACE_SECONDS}")


def worker_lifetime_seconds(cfg):
    """Seconds after launch at which the worker removes the container itself, or None when the watchdog is off."""
    if not cfg.get("worker_lifetime_watchdog", False):
        return None
    return (cfg.get("max_job_seconds", MAX_JOB_SECONDS)
            + cfg.get("worker_lifetime_grace_seconds", DEFAULT_WORKER_LIFETIME_GRACE_SECONDS))


# A shell function `b` that bounds one runtime call to 30 s: `timeout -k 5 30` where the worker's `timeout` accepts it,
# then perl's alarm (present on macOS and Linux). There is no unbounded fallback: a launch that needs `b` first checks
# NEED_BOUND and refuses to start when the worker has neither tool.
# Only `-k SECS` and a positional duration are used, never GNU-only long options such as --foreground, which BusyBox
# rejects. A BusyBox build without `-k` would reject the call, so `timeout` is used only after a probe run of it with
# the same flags succeeds; otherwise `b` falls back to perl. If perl cannot fork (the worker is at its process limit),
# `b` fails with 124 rather than running the call in perl itself without the alarm, so the caller retries with backoff.
TIMEOUT_WORKS = "timeout -k 5 30 true >/dev/null 2>&1"
BOUND = (f"b() {{ if {TIMEOUT_WORKS}; then timeout -k 5 30 \"$@\"; "
         "elif command -v perl >/dev/null 2>&1; then perl -e 'my $p = fork; defined $p or exit 124; if (!$p) { exec @ARGV; exit 127 } "
         "$SIG{ALRM} = sub { kill 9, $p }; alarm 30; waitpid $p, 0; exit($? & 127 ? 124 : $? >> 8)' \"$@\"; "
         "else return 124; fi; }")
# Exit status of a watchdog launch refused because the worker cannot bound its runtime calls. Nothing is started.
# Docker forwards the container's own exit status, so the watchdog wrapper maps a runtime exit of 86 to 1: only the
# preflight can end a watchdog launch with 86. A launch without the watchdog has no preflight, so 86 means nothing there.
NO_BOUND_EXIT = 86
NO_BOUND_MESSAGE = ("lifetime watchdog startup failed: check process group setup and date +%s. If the worker has "
                    "neither a timeout that accepts -k nor perl, install coreutils timeout or perl.")
NEED_BOUND = (f"if ! {TIMEOUT_WORKS} && ! command -v perl >/dev/null 2>&1; then "
              f"echo {shlex.quote('cipool: ' + NO_BOUND_MESSAGE)} >&2; exit {NO_BOUND_EXIT}; fi")
# The watchdog's deadline is an epoch second from `date +%s` (GNU, BSD and BusyBox date all print it). A worker whose
# date cannot is refused the same way, before anything starts: its watchdog could never reach the deadline.
NO_CLOCK_MESSAGE = "worker date cannot print epoch seconds (date +%s), so the lifetime watchdog cannot keep its deadline"
NEED_CLOCK = (f"case $(date +%s 2>/dev/null) in ''|*[!0-9]*) "
              f"echo {shlex.quote('cipool: ' + NO_CLOCK_MESSAGE)} >&2; exit {NO_BOUND_EXIT};; esac")
# After the launch shell ends, the watchdog keeps reading the runtime this long before it stands down, so a container
# the runtime creates after the client has exited still gets its deadline. It matches the controller's default launch
# settle window (spawn_grace_s * 2); the engine passes its own value. The two windows run on different clocks: the
# watchdog's starts when the launch shell ends on the worker, the controller's when it sees its local client exit,
# which over SSH is later. The watchdog therefore stays one extra poll interval past its window.
DEFAULT_LATE_CREATE_SECONDS = 240
LATE_CREATE_POLL_SECONDS = 5


class LaunchRefused(RuntimeError):
    """The worker refused the launch before starting anything, for a reason the operator can fix."""


class StopUnconfirmed(RuntimeError):
    """A stop request may have been accepted, but its completion could not be confirmed (a bounded wait ran out, or the
    request timed out). The runner may still stop because of it, so an exit that follows can be the stop's own."""


def _remove_command(engine, name):
    # Remove anonymous volumes even when the controller restarted with different runner settings.
    flags = "-f -v" if engine == "docker" else "-f"
    return f"rm {flags} {shlex.quote(name)}"


def with_lifetime_watchdog(engine, name, run_cmd, seconds, late_create_s=DEFAULT_LATE_CREATE_SECONDS,
                           poll_s=LATE_CREATE_POLL_SECONDS):
    """Wrap `run_cmd` in POSIX sh so the worker removes container `name` after `seconds`, without GitHub.

    The wrapper first refuses (exit NO_BOUND_EXIT, nothing started) when the worker has neither `timeout` nor `perl`:
    without one, every runtime call the watchdog makes would be unbounded.

    The watchdog ignores SIGHUP so it outlives a dropped SSH session, and keeps off the launch's stdin (the JIT
    payload). The launch shell never cancels it. Once the launch shell has ended, the watchdog reads the runtime every
    `poll_s` seconds and stands down only after the container has been confirmed absent on consecutive reads for
    `late_create_s` + `poll_s` seconds (the extra poll covers the controller seeing the exit later than the worker
    does). A container seen in that time (a client that died while its container runs, or one
    created late after a failed or empty launch), a read that fails, or a removal restarts that count, so the deadline stays
    armed while the container may exist. At the deadline it
    removes the name, and keeps removing it while the launch shell is alive and once more when it ends; after that it
    removes again only when a read finds the container present or fails. Each removal is retried with backoff until the
    runtime confirms the container absent.
    """
    remove = _remove_command(engine, name)
    pattern = shlex.quote("name=^" + name + "$")
    late, poll = int(late_create_s), max(1, int(poll_s))
    # One bounded removal attempt plus a bounded absence read, retried with backoff (1 s doubling to 60 s) until the
    # runtime itself reports the container absent. A runtime that is down at the deadline is retried, never abandoned.
    confirm = (f"c() {{ d=1; while :; do b {engine} {remove} >/dev/null 2>&1; "
               f"o=$(b {engine} ps -aq --filter {pattern}) && [ -z \"$o\" ] && return 0; "
               f"sleep $d; q=0; [ $d -lt 60 ] && d=$((d*2)); done; }}")
    # The deadline (epoch second e) sets dl=1 and removes the name then; from that point it is removed again each second
    # for as long as the launch shell lives, and once more after it ends. After that, a removal runs only when a read
    # finds the container present or cannot be read (r=1): a name just confirmed absent is not removed again.
    # Stand-down happens only after the launch shell has ended and the name has been confirmed absent for `late`
    # consecutive seconds: a late create keeps being watched through the whole window. q counts that absence; a present
    # container, a failed read or a removal resets it, so absence read before a removal never counts toward stand-down.
    # The first empty read already counts one poll, so the threshold is two polls past `late`: at least late + poll
    # seconds elapse between the first empty read and stand-down. The deadline is checked again right after each read,
    # before stand-down is accepted, so a deadline that passes during a read always gets its removal, and a read in
    # flight delays that removal by at most one bounded call (35 s), well inside the grace.
    # The deadline is a clock reading, not a timer child: a timer's completion could only be seen by probing its PID,
    # which the shell may already have reaped and the OS given to another process, so the deadline would be missed. A
    # wall-clock step moves the deadline by the size of the step; the grace (15 minutes by default) absorbs small ones.
    # A clock that cannot be read counts as the deadline (t=e), so a broken `date` removes early rather than never.
    body = (f"m=$1; trap '' HUP; trap 'exit 0' TERM; {BOUND}; {confirm}; "
            f"e=$(( $(date +%s) + {int(seconds)} )); q=0; dl=0; r=1; echo armed; exec >/dev/null; "
            f"while :; do "
            f"t=$(date +%s) || t=$e; if [ $dl = 0 ] && [ \"$t\" -ge $e ]; then dl=1; r=1; fi; "
            f"if [ $dl = 1 ] && [ $r = 1 ]; then c; q=0; r=0; fi; "
            f"if kill -0 $m 2>/dev/null; then r=1; sleep 1; continue; fi; "
            f"if o=$(b {engine} ps -aq --filter {pattern}) && [ -z \"$o\" ]; then q=$((q+{poll})); "
            f"else q=0; r=1; fi; "
            f"t=$(date +%s) || t=$e; if [ $dl = 0 ] && [ \"$t\" -ge $e ]; then dl=1; r=1; continue; fi; "
            f"[ $q -ge {late + 2 * poll} ] && break; "
            f"sleep {poll}; done")
    # The watchdog runs in its own process group where perl can put it there, so a forced stop that signals the launch
    # client's group (terminate_launch) ends the launch but not the watchdog: a container created late still gets its
    # deadline, and the watchdog stands down only after its absence window. It stays in the launch's session. Without a
    # working perl it runs in the launch's group, as before, and a forced stop ends it with the launch.
    watchdog_cmd = f"sh -c {shlex.quote(body)} cipool-watchdog \"$m\""
    # Bound the readiness read just like a runtime call. The background producer has
    # no JIT input. A failed setup closes the pipe, and a stalled one cannot hold the
    # launch open. Only the foreground shell can proceed to the runtime.
    watchdog = (f"{BOUND}; {{ {{ if perl -e 1 >/dev/null 2>&1; then "
                f"exec perl -e 'setpgrp(0, 0) or exit 1; exec @ARGV' {watchdog_cmd}; "
                f"else exec {watchdog_cmd}; fi; }} </dev/null 2>/dev/null & }} | "
                f"""b sh -c 'IFS= read -r ready && [ "$ready" = armed ]' || exit {NO_BOUND_EXIT};""")
    return (f"{NEED_BOUND}; {NEED_CLOCK}; m=$$; {watchdog} {run_cmd}; s=$?; [ $s -eq {NO_BOUND_EXIT} ] && s=1; "
            f"exit $s")


def validate_runner_config(cfg):
    validate_hardening(cfg)
    if not isinstance(cfg.get("image"), str) or not IMAGE_RE.fullmatch(cfg["image"]):
        raise ValueError("live dispatch requires a runner image pinned by SHA-256 digest")
    uid, gid = cfg.get("uid"), cfg.get("gid")
    if type(uid) is not int or type(gid) is not int or not (0 < uid < 2**31 and 0 < gid < 2**31):
        raise ValueError("live dispatch requires a non-root runner UID and GID")
    if cfg.get("entrypoint") != "/usr/local/bin/cipool-runner":
        raise ValueError("live dispatch requires a verified stdin-capable cipool runner image")


NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


def _run(cmd, input=None, timeout=60):
    try:
        return subprocess.run(cmd, input=input, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        error = TimeoutError("machine command timed out")
        if cmd[-1:] == ["up"]:
            error.tailscale_login_url = _tailscale_login_url(exc.stdout, exc.stderr)
        raise error from None


# --- Tailscale ---------------------------------------------------------------
MACOS_TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
TAILSCALE_CLIS = ("/usr/bin/tailscale", "/usr/local/bin/tailscale", "/opt/homebrew/bin/tailscale", MACOS_TAILSCALE)
TAILSCALED_SOCKETS = ("/var/run/tailscale/tailscaled.sock", "/run/tailscale/tailscaled.sock",
                     "/opt/homebrew/var/run/tailscale/tailscaled.sock", "/usr/local/var/run/tailscale/tailscaled.sock")


def _windows_tailscale_paths(env):
    return tuple(os.path.join(env[key], "Tailscale", "tailscale.exe")
                 for key in ("ProgramFiles", "ProgramFiles(x86)") if env.get(key))


def _tailscale_cli(env, which, exists):
    return (env.get("CIPOOL_TAILSCALE") or which("tailscale")
            or next((path for path in (*TAILSCALE_CLIS, *_windows_tailscale_paths(env)) if exists(path)), None))


def _tailscale_socket(env, exists):
    return (env.get("CIPOOL_TAILSCALE_SOCKET") or env.get("TS_SOCKET")
            or next((path for path in TAILSCALED_SOCKETS if exists(path)), None))


def tailscale_cmd(*args, env=os.environ, which=shutil.which, isfile=os.path.isfile, exists=os.path.exists):
    """Use the same executable and socket selection as the setup status probe."""
    cli = _tailscale_cli(env, which, isfile)
    sock = _tailscale_socket(env, exists)
    return [cli or "tailscale", *(["--socket", sock] if sock else []), *args]


def tailscale_configured(env=os.environ, exists=os.path.exists):
    """True when this controller is set up to use Tailscale, whether or not it answers right now.

    Only an explicit setup counts: the sidecar's socket or CLI setting, a local tailscaled socket, or the macOS
    app. A CLI on PATH alone does not, because the controller image ships one even where no tailnet exists."""
    return bool(_tailscale_socket(env, exists) or env.get("CIPOOL_TAILSCALE") or exists(MACOS_TAILSCALE)
                or any(exists(path) for path in _windows_tailscale_paths(env)))


TAILSCALE_STATES = ("not_installed", "logged_out", "connected")


def tailscale_state(run=_run, env=os.environ, which=shutil.which, exists=os.path.exists):
    """Report 'not_installed', 'logged_out' or 'connected' for setup. One local `tailscale status --json`; no network.

    A CLI on PATH alone, with no daemon answering, counts as not installed (the controller image ships the CLI)."""
    sock = _tailscale_socket(env, exists)
    cli = _tailscale_cli(env, which, exists)
    explicit = bool(sock or env.get("CIPOOL_TAILSCALE") or cli == MACOS_TAILSCALE
                    or (cli and cli.lower().endswith(".exe")))
    if not cli:
        return {"state": "not_installed", "detail": "No Tailscale CLI found"}
    argv = [cli, *(["--socket", sock] if sock else []), "status", "--json"]
    try:
        r = run(argv, timeout=5)
        d = json.loads(r.stdout or "") if r.returncode == 0 or (r.stdout or "").lstrip().startswith("{") else None
    except Exception:
        d = None
    backend = d.get("BackendState") if isinstance(d, dict) else None
    if backend == "Running" and d.get("Self"):
        return {"state": "connected", "detail": "Connected to the tailnet"}
    if backend:
        return {"state": "logged_out", "detail": f"Installed, not connected ({backend})"}
    if explicit:
        return {"state": "logged_out", "detail": "Installed, daemon not answering"}
    return {"state": "not_installed", "detail": "Tailscale CLI present, no daemon running"}


def _tailscale_login_url(*outputs):
    for output in outputs:
        if isinstance(output, bytes):
            output = output.decode(errors="replace")
        match = re.search(r"https://login\.tailscale\.com/a/[A-Za-z0-9_-]+(?=\s|$)", output or "")
        if match:
            return match.group()
    return None


def tailscale_connect(run=_run, env=os.environ):
    """Start host login with the local daemon. Sidecars use deployment credentials."""
    result = {"login_url": None}
    if env.get("CIPOOL_TAILSCALE_SIDECAR") == "1":
        return {**result, "state": "sidecar", "detail": "Configure the sidecar's one-time auth key in the deployment."}
    state = tailscale_state(run, env=env)
    if state["state"] != "logged_out":
        return {**result, **state}
    try:
        command = run(tailscale_cmd("up", env=env), timeout=15)
        login_url = _tailscale_login_url(command.stdout, command.stderr)
    except TimeoutError as exc:
        login_url = getattr(exc, "tailscale_login_url", None)
    except OSError:
        login_url = None
    state = tailscale_state(run, env=env)
    if state["state"] == "connected":
        return {**result, **state}
    if "NeedsMachineAuth" in state.get("detail", ""):
        return {**result, "state": "logged_out", "detail": "Approve this device in the Tailscale admin console, then refresh inventory."}
    if login_url:
        return {"state": "logged_out", "detail": "Complete sign-in, then refresh inventory.", "login_url": login_url}
    return {**result, "state": "logged_out", "detail": "Could not start sign-in. Run tailscale up on the controller host with an authorized user."}


def tailscale_self_worker(env=os.environ):
    """A containerized controller is a tailnet node without Docker, so it sets this to 0."""
    return env.get("CIPOOL_TAILSCALE_SELF_WORKER", "1") != "0"


def tailscale_status(run=_run, env=os.environ):
    """Return (self_dict, [peer_dict]) or (None, []) if tailscale is unavailable."""
    try:
        r = run(tailscale_cmd("status", "--json", env=env), timeout=15)
        if r.returncode != 0:
            return None, []
        d = json.loads(r.stdout)
    except Exception:
        return None, []

    def norm(n, is_self=False):
        dns = (n.get("DNSName") or "").rstrip(".")
        host = n.get("HostName") or dns.split(".")[0]
        address = dns or host
        if env.get("CIPOOL_TAILSCALE_PREFER_IP") == "1":
            for candidate in n.get("TailscaleIPs") or ():
                try:
                    socket.inet_pton(socket.AF_INET, candidate)
                except (OSError, TypeError):
                    continue
                address = candidate
                break
        tags = sorted({t for t in (n.get("Tags") or ()) if isinstance(t, str) and TAILSCALE_TAG_RE.fullmatch(t)})
        return {"name": re.sub(r"[^A-Za-z0-9_.-]", "-", host), "host": address,
                "node_id": n.get("ID") or dns or host, "os": n.get("OS", ""),
                "online": True if is_self else bool(n.get("Online")), "self": is_self, "tags": tags}
    if not isinstance(d, dict) or not d.get("Self"):
        return None, []
    me = norm(d["Self"], True)
    peers = [norm(p) for p in (d.get("Peer") or {}).values()]
    return me, peers


def tailscale_ip(run=_run):
    try:
        r = run(tailscale_cmd("ip", "-4"), timeout=10)
        ip = (r.stdout or "").strip().splitlines()
        return ip[0] if r.returncode == 0 and ip else None
    except Exception:
        return None


def validate_ssh_hosts(hosts):
    if not isinstance(hosts, dict) or any(
        not isinstance(name, str) or not NAME_RE.fullmatch(name) or not isinstance(host, str) or not SSH_HOST_RE.fullmatch(host)
        for name, host in hosts.items()
    ):
        raise ValueError("ssh_hosts must map machine names to DNS names or IPv4 addresses")
    if len({host.casefold() for host in hosts.values()}) != len(hosts):
        raise ValueError("ssh_hosts must contain distinct destinations")


def sync_ssh_hosts(db, hosts):
    """Register configured SSH hosts. Probe results determine availability."""
    stored = {row["name"]: row for row in db.q("SELECT name,kind,host FROM machines")}
    for name, host in hosts.items():
        old = stored.get(name)
        if old and (old["kind"] != "static-ssh" or old["host"] != host):
            raise ValueError("SSH inventory conflicts with a stored machine. Use a new machine name.")
        if any(row["host"] and row["host"].casefold() == host.casefold() and other != name
               for other, row in stored.items()):
            raise ValueError("SSH destination already exists under another machine name.")
    for name, host in hosts.items():
        machine_history.mutate(
            db, name, "sync-ssh-hosts",
            lambda c, name=name, host=host: c.execute(
                "INSERT OR IGNORE INTO machines(name,kind,host) VALUES(?,'static-ssh',?)", (name, host)).rowcount,
            actor="controller", source="controller")
    for name, row in stored.items():
        if row["kind"] == "static-ssh" and name not in hosts:
            machine_history.mutate(
                db, name, "sync-ssh-hosts",
                lambda c, name=name: c.execute(
                    "UPDATE machines SET online=0,enabled=0 WHERE name=?", (name,)).rowcount,
                actor="controller", source="controller")


TAILSCALE_TAG_RE = re.compile(r"tag:[A-Za-z0-9-]{1,64}")


def validate_worker_tags(value):
    """[tailscale_worker_tags]: Tailscale tags that mark a discovered peer as a CIPool worker. Empty admits any peer."""
    if not isinstance(value, list) or len(value) > 16 or any(
            not isinstance(tag, str) or not TAILSCALE_TAG_RE.fullmatch(tag) for tag in value):
        raise ValueError('tailscale_worker_tags must be a list of up to 16 Tailscale tags such as "tag:cipool-worker"')
    return value


def tailnet_peer(machine):
    """A worker that Tailscale discovery created (rather than SSH registration, [ssh_hosts] or Kubernetes)."""
    return machine.get("kind") in ("ssh", "local") and bool(machine.get("node_id"))


def machine_tags(machine):
    tags = machine.get("tags") or "[]"
    try:
        tags = json.loads(tags) if isinstance(tags, str) else tags
    except ValueError:
        return []
    return [t for t in tags if isinstance(t, str)] if isinstance(tags, list) else []


def worker_tagged(machine, worker_tags):
    """Whether a discovered tailnet peer carries a configured worker tag. Other workers, and every worker when no tag is
    configured, are not restricted by tags."""
    if not worker_tags or not tailnet_peer(machine):
        return True
    # Tailscale tag names are case-insensitive. Configured tags are ASCII; fold only ASCII letters, as SQLite's lower()
    # does in the server's write guard, so both checks agree.
    return bool({t.lower() for t in machine_tags(machine) if t.isascii()} & {t.lower() for t in worker_tags})


def worker_tag_guard(worker_tags):
    """A WHERE clause fragment (and its arguments) matching worker_tagged() inside an UPDATE on `machines`, so the write
    itself refuses a device whose tag a refresh removed after the caller checked it. Empty when no tag is configured."""
    if not worker_tags:
        return "", ()
    sql = (" AND (kind NOT IN ('ssh','local') OR COALESCE(node_id,'')='' OR EXISTS ("
           "SELECT 1 FROM json_each(machines.tags) WHERE lower(value) IN (" + ",".join("?" * len(worker_tags)) + ")))")
    return sql, tuple(t.lower() for t in worker_tags)


def worker_os(os_name):
    """Tailnet OSes that can host the Docker executor. Empty means Tailscale did not report one."""
    return (os_name or "").casefold() in ("linux", "macos", "")


def sync_machines(db, run=_run, self_worker=None, stale_after_s=0):
    """Upsert tailnet nodes. New nodes arrive disabled with 0 slots: you opt them in."""
    me, peers = tailscale_status(run)
    if self_worker is None:
        self_worker = tailscale_self_worker()
    nodes = [n for n in ([me] if me and self_worker else []) + peers if worker_os(n["os"])]
    now = time.time()
    for row in db.q("SELECT name FROM machines WHERE enabled=1 AND ever_enabled=0"):
        machine_history.mutate(
            db, row["name"], "mark-ever-enabled",
            lambda c, name=row["name"]: c.execute(
                "UPDATE machines SET ever_enabled=1 WHERE name=? AND enabled=1 AND ever_enabled=0", (name,)).rowcount,
            actor="controller", source="controller")
    # Phones, tablets and Windows nodes cannot run the Docker executor; drop ones nobody opted in.
    # Rows that still have runners stay until reap has cleaned them up.
    for row in db.q("""SELECT name, os FROM machines m WHERE kind IN ('ssh','local') AND enabled=0
                       AND NOT EXISTS (SELECT 1 FROM runners r WHERE r.machine=m.name AND r.state!='gone')"""):
        if not worker_os(row["os"]):
            machine_history.mutate(
                db, row["name"], "prune-machines",
                lambda c, name=row["name"]: c.execute(
                    "DELETE FROM machines WHERE name=? AND enabled=0", (name,)).rowcount,
                actor="controller", source="controller")
    static_hosts = {row["host"].casefold() for row in db.q("SELECT host FROM machines WHERE kind IN ('static-ssh','manual')")}
    seen = set()
    for n in nodes:
        if not n["name"] or n["name"] in seen or n["host"].casefold() in static_hosts:
            continue
        old = db.one("SELECT node_id,host,kind FROM machines WHERE name=?", (n["name"],))
        if old and (old["kind"] in ("static-ssh", "manual", "kubernetes", "outbound") or (old["node_id"] or old["host"]) not in (n["node_id"], n["host"])):
            continue
        seen.add(n["name"])
        kind = "local" if n["self"] else "ssh"
        machine_history.mutate(
            db, n["name"], "sync-machines",
            lambda c, n=n, kind=kind: c.execute(
                """INSERT INTO machines(name,kind,host,os,online,last_seen,node_id,tags) VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET
                     host=CASE WHEN machines.kind='manual' THEN machines.host ELSE excluded.host END,
                     os=excluded.os, node_id=excluded.node_id, tags=excluded.tags,
                     kind=CASE WHEN machines.kind='manual' THEN 'manual' ELSE excluded.kind END,
                     online=excluded.online, last_seen=CASE WHEN excluded.online=1 THEN excluded.last_seen ELSE machines.last_seen END""",
                (n["name"], kind, n["host"], n["os"], 1 if n["online"] else 0, now, n["node_id"],
                 json.dumps(n.get("tags") or []))).rowcount,
            actor="controller", source="controller")
    for m in db.q("SELECT name FROM machines WHERE kind NOT IN ('manual','static-ssh','kubernetes','outbound') AND online=1"):
        if m["name"] not in seen:
            db.x("UPDATE machines SET online=0 WHERE name=? AND (last_seen IS NULL OR last_seen<=?)", (m["name"], now))
    if me is not None:  # Never prune when Tailscale could not be read: an outage is not a removal.
        prune_stale_nodes(db, {n["name"] for n in [me] + peers}, now, stale_after_s)
    return len(seen)


def prune_stale_nodes(db, listed, now, stale_after_s):
    """Drop discovered nodes Tailscale no longer lists and that were last seen before the grace period.

    Kept: any node that was ever enabled, has settings (login, slots, allow-list) or has runners. 0 disables pruning."""
    if not stale_after_s:
        return 0
    pruned = 0
    for row in db.q("""SELECT name FROM machines m WHERE kind IN ('ssh','local') AND enabled=0 AND ever_enabled=0
                       AND COALESCE(slots,0)=0 AND COALESCE(ssh_user,'')='' AND COALESCE(allowed,'')=''
                       AND COALESCE(last_seen,0) < ?
                       AND NOT EXISTS (SELECT 1 FROM runners r WHERE r.machine=m.name AND r.state!='gone')""",
                    (now - stale_after_s,)):
        if row["name"] not in listed:
            pruned += 1 if machine_history.mutate(
                db, row["name"], "prune-stale-nodes",
                lambda c, name=row["name"]: c.execute(
                    "DELETE FROM machines WHERE name=? AND enabled=0 AND ever_enabled=0", (name,)).rowcount,
                actor="controller", source="controller") else 0
    return pruned


_PENDING_LOCK = threading.Lock()
_PENDING_LAUNCHES = {}
# Attached launch clients still running in this process, by runner name, so an operator's forced cleanup can end them.
_LAUNCH_CLIENTS = {}


def _mark_pending(name, delta):
    with _PENDING_LOCK:
        count = _PENDING_LAUNCHES.get(name, 0) + delta
        if count > 0:
            _PENDING_LAUNCHES[name] = count
        else:
            _PENDING_LAUNCHES.pop(name, None)


def launch_pending(name):
    """True while an attached launch for runner `name` is still running in this process.

    The launch client may not have created the container yet, so an absent container does not prove that
    the launch has ended. Cleanup must not mark the runner gone while this is true.
    """
    with _PENDING_LOCK:
        return _PENDING_LAUNCHES.get(name, 0) > 0


def pending_launch_names():
    """Names of the runners whose attached launch is still running in this process (see launch_pending)."""
    with _PENDING_LOCK:
        return {name for name, count in _PENDING_LAUNCHES.items() if count > 0}


def _reap_lock(process):
    """The lock held while a launch client is signalled or reaped. A client's process-group ID stays its own only until
    the client is reaped; holding this lock around both keeps a signal from reaching a group whose ID the OS reused."""
    lock = getattr(process, "cipool_reap_lock", None)
    return lock if lock is not None else _UNTRACKED_REAP_LOCK


_UNTRACKED_REAP_LOCK = threading.Lock()


def _wait_unreaped(process):
    """Block until `process` exits. Where os.waitid exists it is left unreaped, so its PID (and group ID) stays reserved
    until it is reaped under its lock. Where it does not (macOS with Python 3.11 or 3.12), the client is polled, and reaped,
    under that lock, which is released between checks: a forced stop is never kept waiting behind a live client."""
    try:
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
        return
    except ChildProcessError:
        return  # already reaped
    except (AttributeError, OSError, TypeError):
        pass
    while True:
        with _reap_lock(process):
            if process.poll() is not None:
                return
        time.sleep(0.05)


def _leader_exited(process):
    """True once the launch client has exited (reaped or not), without reaping it."""
    if process.returncode is not None:
        return True
    try:
        return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True
    except (AttributeError, OSError, TypeError):
        return process.poll() is not None


def _leader_exited_unreaped(process, timeout=5):
    """True once the launch client has exited, and never reaps it. Without os.waitid an exited client is a zombie, read
    from ps (bounded by `timeout` seconds); a failed or late read counts as running. While it is unreaped the client
    keeps its group ID."""
    if process.returncode is not None:
        return True
    try:
        return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True
    except (AttributeError, OSError, TypeError):
        pass
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(process.pid)], capture_output=True, text=True,
                             timeout=max(0.01, timeout))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and out.stdout.strip().startswith("Z")


def while_client_running(name, action):
    """Call `action` under a launch client's reap lock if a client for `name` has not exited yet; return whether it ran.

    A client's monitor reports its exit only after reaping it under that lock, so an exit reported after `action` ran
    happened after it. A client that has already exited, even one whose pending mark is not yet released, is skipped."""
    with _PENDING_LOCK:
        clients = list(_LAUNCH_CLIENTS.get(name, ()))
    for process in clients:
        with _reap_lock(process):
            if process.returncode is None and not _leader_exited(process):
                action()
                return True
    return False


def launch_client_pids(name):
    """PIDs of the attached launch clients this process still runs for runner `name`."""
    with _PENDING_LOCK:
        return [process.pid for process in _LAUNCH_CLIENTS.get(name, ())]


def process_alive(pid):
    """True when process `pid` exists, including one this process may not signal. Used across processes, where the
    caller cannot reap the client; a reused PID errs toward keeping a slot reserved."""
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, OverflowError, ValueError, TypeError):
        return False


def process_start(pid):
    """An identity token for process `pid` that changes when the PID is reused (its start time), or None if unknown.

    Linux reads /proc; elsewhere (macOS) `ps -o lstart=`. The method is part of the token, so tokens from different
    methods are never compared as a mismatch."""
    try:
        with open(f"/proc/{int(pid)}/stat") as f:
            return "proc:" + f.read().rsplit(")", 1)[1].split()[19]
    except (OSError, ValueError, IndexError, TypeError):
        pass
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None
    start = " ".join(out.stdout.split())
    return "ps:" + start if out.returncode == 0 and start else None


def launch_client_alive(pid, start=None):
    """True when the launch client recorded as `pid` (started at `start`, a process_start token) may still run.

    False only when the PID is gone, or when it now belongs to a process with a different start time (a reused PID).
    An unknown start on either side errs toward alive, which keeps the slot reserved."""
    if not process_alive(pid):
        return False
    if not start:
        return True
    current = process_start(pid)
    if current is None or current.split(":", 1)[0] != start.split(":", 1)[0]:
        return True
    return current == start


TERMINATE_WAIT_S = 10
# The longest terminate_launch can run for one client at the default wait: the SIGTERM wait (its exit probe is bounded
# by the time left in it), the reap wait and the wait for the pending mark, plus a second for the polling interval and
# the probe's own teardown. A caller's fence written before the first signal covers an exit up to this long after it.
TERMINATE_BOUND_S = 3 * TERMINATE_WAIT_S + 1


def terminate_launch(name, wait_s=TERMINATE_WAIT_S, before_signal=None):
    """End every attached launch client this process runs for runner `name`, and wait for each to be reaped.

    SIGTERM first, then SIGKILL after `wait_s`. Returns True when no launch for `name` is still pending afterwards.
    Only an operator's forced cleanup uses it: automatic cleanup keeps waiting for the client to exit on its own.

    before_signal: called once, under the client's reap lock, just before the first signal. If it returns false nothing
    is signalled and the result is False. A client that has already exited is never signalled, so its exit (and the
    failure its monitor reports) is not caused by this call and before_signal is not called for it.
    """
    with _PENDING_LOCK:
        clients = list(_LAUNCH_CLIENTS.get(name, ()))
    signalled = False
    for process in clients:
        # Its monitor reaps it only under this lock, so while the lock is held an unreaped client keeps its group ID:
        # every signal below reaches this launch's group and no other. A client already reaped is not signalled.
        with _reap_lock(process):
            if process.returncode is not None or _leader_exited(process):
                continue
            if not signalled and before_signal is not None and not before_signal():
                return False
            signalled = True
            try:
                # The launch runs in its own session, so the group holds the launch command and its runtime client too.
                os.killpg(process.pid, signal.SIGTERM)
                deadline = time.monotonic() + wait_s
                # The exit check never reaps the leader, so a member that outlives SIGTERM (a runtime CLI that proxies
                # it, for one) is still in a group whose ID the leader holds, and the SIGKILL below reaches it.
                while (time.monotonic() < deadline
                       and not _leader_exited_unreaped(process, timeout=deadline - time.monotonic())):
                    time.sleep(0.05)
                # Ends any group member still running, but only while the leader is unreaped and so still holds the
                # group ID. A leader already reaped (by another path) may have had its ID reused: send nothing more.
                if process.returncode is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except OSError:
                        pass  # only the exited leader is left (macOS refuses the signal with EPERM): reap it below
                process.wait(timeout=wait_s)
            except (OSError, subprocess.TimeoutExpired):
                pass
    # The monitor thread releases the pending mark once it has seen the exit; give it a moment.
    deadline = time.monotonic() + wait_s
    while launch_pending(name) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not launch_pending(name)


# A real launch runs behind this gate: it starts the command only after reading GATE_OPEN on stdin. The caller records
# the client (on_spawn) before that line is written, so a controller that stops first closes the pipe and the client
# exits without starting anything. exec keeps the client's PID, group and start time. The gate line is written on its
# own, before the payload: `read` on a pipe takes one byte at a time up to the newline, so the payload reaches the
# command intact (checked with a payload larger than the pipe buffer on each shell the tests find).
LAUNCH_GATE = ("sh", "-c", 'IFS= read -r gate && [ "$gate" = go ] && exec "$@"; exit 1', "cipool-launch")
GATE_OPEN = b"go\n"


# What is kept of a runner's stdout: enough for the usage line (measure.py), whatever a job writes before it.
OUTPUT_TAIL_BYTES = 4096
# How long to keep reading after the client has exited, in case another process still holds its stdout open.
OUTPUT_DRAIN_S = 5


def _read_tail(stream, exited, on_output):
    """Read `stream` to its end and pass its last OUTPUT_TAIL_BYTES to `on_output`.

    Reading never pauses while the client runs, so a runner cannot block on a full pipe. It stops OUTPUT_DRAIN_S after
    `exited` is set even if the stream is still open."""
    tail, deadline = b"", None
    with stream, selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        while deadline is None or time.monotonic() < deadline:
            if deadline is None and exited.is_set():
                deadline = time.monotonic() + OUTPUT_DRAIN_S
            if selector.select(OUTPUT_DRAIN_S if deadline is None else max(0, deadline - time.monotonic())):
                chunk = os.read(stream.fileno(), 65536)
                if not chunk:
                    break
                tail = (tail + chunk)[-OUTPUT_TAIL_BYTES:]
    on_output(tail)


def attached_launch(run, args, input, on_failure=None, name=None, refusal_exit=None, on_spawn=None, on_exit=None,
                    on_output=None):
    """Run a launch command with `input` on its stdin and leave it attached while the runner works.

    on_output: called once, on its own thread, with the last bytes the client wrote to stdout, after it has closed
    stdout or exited. A job can write there, so the bytes are untrusted. Without it stdout is discarded. It plays no
    part in the launch: nothing waits for it, and the pending mark and exit reports do not depend on it.

    on_exit: called when the client has exited after it was let through the gate, without a failure for on_failure, so
    the caller can record when it ended. With no arguments for a clean exit (status 0). With `reaped=True` (and
    `refused`, whether the launch's preflight refused) when this call stopped and reaped the client after an error
    that it raised to the caller: that error is the launch's only failure report, and this call only dates the exit.
    It is called before the pending mark is released, so whoever sees the mark gone finds the exit already reported.
    A client stopped before the gate opened started nothing and is not reported. A nonzero exit goes to on_failure.

    on_spawn: called with one argument, `open_gate`, once the client is running and tracked but before it may start
    anything (see LAUNCH_GATE). It may call open_gate() itself, under a lock of its own, so that a check it makes and
    the gate opening cannot be separated; otherwise the gate opens when it returns. If it raises before opening the
    gate, the client is never let through and the error propagates. The payload is written after on_spawn returns.

    refusal_exit: the exit status the launch's own preflight uses to say it refused before starting anything (the
    watchdog wrapper's NO_BOUND_EXIT), or None when the launch has no preflight. Only that status raises LaunchRefused
    or reaches on_failure as `refused=True`; any other exit, including the same number from a launch without a
    preflight, is an ordinary failure that normal reconciliation resolves."""
    def refused(code):
        return refusal_exit is not None and code == refusal_exit

    if run is not _run:
        result = run(args, input=input, timeout=30)
        if refused(result.returncode):
            raise LaunchRefused(NO_BOUND_MESSAGE)
        if result.returncode != 0:
            raise RuntimeError("runner launch failed")
        return

    # Keep the attached client (docker, kubectl, and any SSH connection) alive
    # while the job runs. Never place its input in argv, and keep no more of its output than on_output's bounded tail.
    if name is not None:
        _mark_pending(name, 1)
    released = False
    gate_opened = False
    exited = threading.Event()

    process = None

    def release():
        # The pending mark ends only when the client has exited. Releasing it exactly once is enough.
        nonlocal released
        exited.set()
        with _PENDING_LOCK:
            if name is not None and not released:
                released = True
                tracked = _LAUNCH_CLIENTS.get(name, [])
                if process in tracked:
                    tracked.remove(process)
                if not tracked:
                    _LAUNCH_CLIENTS.pop(name, None)
                count = _PENDING_LAUNCHES.get(name, 0) - 1
                if count > 0:
                    _PENDING_LAUNCHES[name] = count
                else:
                    _PENDING_LAUNCHES.pop(name, None)

    def open_gate():
        nonlocal gate_opened
        if gate_opened:
            return
        gate_opened = True  # set first: a write that fails part-way may still have let the command start
        process.stdin.write(GATE_OPEN)
        process.stdin.flush()

    try:
        # Its own session, so a forced stop can signal the launch command and every process it started.
        process = subprocess.Popen([*LAUNCH_GATE, *args], stdin=subprocess.PIPE, start_new_session=True,
                                   stdout=subprocess.DEVNULL if on_output is None else subprocess.PIPE,
                                   stderr=subprocess.DEVNULL)
    except BaseException:
        release()
        raise
    # Every reap of this client below takes this lock, as terminate_launch does around each signal.
    process.cipool_reap_lock = threading.Lock()
    if name is not None:
        with _PENDING_LOCK:
            if not released:
                _LAUNCH_CLIENTS.setdefault(name, []).append(process)
    try:
        if on_output is not None:
            # Before the gate opens: a launch whose output could not be read must not start.
            threading.Thread(target=_read_tail, args=(process.stdout, exited, on_output), daemon=True).start()
        try:
            with process.stdin:
                if on_spawn is not None:
                    on_spawn(open_gate)
                open_gate()
                process.stdin.write(input.encode())
        except BrokenPipeError:
            # The worker stopped reading before the payload was written. Its exit status says why: the bounding-tool
            # preflight refused (nothing started), which is a LaunchRefused; anything else keeps the original error.
            time.sleep(0.2)  # the worker exits right after its refusal; a short wait lets that status be read
            with process.cipool_reap_lock:
                status = process.poll()
            if refused(status):
                raise LaunchRefused(NO_BOUND_MESSAGE)
            raise
        try:
            with process.cipool_reap_lock:
                code = process.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            def watch_exit():
                try:
                    _wait_unreaped(process)
                    with process.cipool_reap_lock:
                        exit_code = process.wait()
                except Exception:
                    exit_code = None
                # Report the failure before releasing the pending mark: anyone who sees the mark gone can then find
                # the exit already queued, so cleanup never acts on a stale launch window between the two.
                try:
                    if exit_code == 0 and on_exit is not None:
                        on_exit()
                    elif isinstance(exit_code, int) and exit_code != 0 and on_failure is not None:
                        if refused(exit_code):
                            on_failure(exit_code, refused=True)
                        else:
                            on_failure(exit_code)
                finally:
                    release()

            threading.Thread(target=watch_exit, daemon=True).start()
            return
    except BaseException as error:
        # Stop the client, then keep the pending mark until it has actually exited. Once the gate has opened, the exit
        # is reported (on_exit with reaped=True) before the mark is released: the caller dates the launch window from
        # the exit, not from this error, which can be much earlier. The error itself is the only failure report.
        with process.cipool_reap_lock:
            process.terminate()
        # Read now: Python unbinds `error` when this block ends, before the reaping thread reports.
        was_refused = isinstance(error, LaunchRefused)

        def report_reaped():
            # Never replaces the error being raised: a report that fails leaves the window dated from the error.
            if gate_opened and on_exit is not None and process.returncode is not None:
                try:
                    on_exit(reaped=True, refused=was_refused)
                except Exception:
                    pass

        def wait_then_release():
            try:
                _wait_unreaped(process)
                with process.cipool_reap_lock:
                    process.wait()
                report_reaped()
            finally:
                release()

        try:
            threading.Thread(target=wait_then_release, daemon=True).start()
        except BaseException:
            # No thread to wait for the client: wait here, so the mark never ends while it may still run.
            try:
                with process.cipool_reap_lock:
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                report_reaped()
            finally:
                release()
        raise
    try:
        if code == 0 and on_exit is not None:
            on_exit()
    finally:
        release()
    if refused(code):
        raise LaunchRefused(NO_BOUND_MESSAGE)
    if code:
        raise RuntimeError("runner launch failed")


# --- Worker backends -----------------------------------------------------------
CONNECTION_STATUSES = ("ready", "unreachable", "timed_out", "worker_access", "docker_access")


class WorkerBackend:
    """What the engine needs from a worker, whatever runs the one-job runners on it.

    Every method talks to the worker through `run` (argv, input=, timeout=), so tests swap in a fake.
    A backend never puts the JIT config in argv, a manifest, the environment or a log: `start` hands
    it to the runner on stdin.
    """
    kind = ""
    measures_headroom = True  # False: capacity() returns None and placement trusts slots alone

    def __init__(self, machine, runner_cfg, run=_run):
        self.m = machine
        self.cfg = runner_cfg
        self.run = run

    def check_connection(self):
        """One of CONNECTION_STATUSES, for the dashboard's connection check."""
        raise NotImplementedError

    def ping(self):
        """(ok, detail). detail is short text such as 'version|arch|mode'; the engine sanitises it."""
        raise NotImplementedError

    def capacity(self):
        """A capacity.parse_sample tuple, or None when the backend cannot measure headroom."""
        raise NotImplementedError

    def list(self):
        """Names of the CIPool runners present on the worker. Raises RuntimeError if it cannot tell."""
        raise NotImplementedError

    def start(self, name, repo, jit, on_failure=None, on_spawn=None, on_exit=None, on_output=None):
        """Start one ephemeral runner called `name` for `repo`, passing `jit` over stdin only.

        on_spawn, on_exit, on_output: see attached_launch."""
        raise NotImplementedError

    def workspace(self):
        """Where a runner's workspace lives: "memory" (counted in its memory use) or "disk"."""
        return "memory" if self.cfg.get("read_only_root") else "disk"

    def stop(self, name):
        """Remove runner `name`. Raises RuntimeError if it is still present afterwards."""
        raise NotImplementedError


SSH_UNREACHABLE_DETAIL = "SSH connection to worker failed"


def _ssh_failure_detail(stderr):
    """Return a fixed diagnosis without exposing SSH command output."""
    stderr = (stderr or "").lower()
    if "tailnet policy does not permit" in stderr:
        return "Tailscale SSH policy denied access (check tailnet ACL and tags)"
    if "host key verification failed" in stderr or "remote host identification has changed" in stderr:
        return "SSH host key is missing or changed (check known_hosts)"
    if "permission denied" in stderr:
        return "SSH authentication failed (check worker login and key)"
    if any(message in stderr for message in ("could not resolve hostname", "timed out", "connection refused",
                                             "no route to host", "network is unreachable")):
        return SSH_UNREACHABLE_DETAIL
    return ""


class Executor(WorkerBackend):
    """Docker-compatible workers reached locally or over SSH."""
    # How long the lifetime watchdog keeps watching for a late container after the launch shell ends. The engine sets
    # it to its own launch settle window.
    late_create_s = DEFAULT_LATE_CREATE_SECONDS

    def __init__(self, machine, runner_cfg, run=_run):
        super().__init__(machine, runner_cfg, run)
        self.runtime = machine.get("container_runtime") or ""
        self.docker_binding = None

    def workspace(self):
        return "disk" if self.cfg.get("scratch_medium") == "disk" else super().workspace()

    def _bound_command(self, command):
        if self.docker_binding is None:
            return command
        endpoint, daemon_id = self.docker_binding
        if self.engine != "docker":
            raise ValueError("Approved Docker worker changed runtime")
        # Keep the watchdog on the same socket. The identity probe must never consume JIT stdin.
        template = '{{.ID}}|{{.OSType}}|{{range .SecurityOptions}}{{if eq . "name=rootless"}}rootless{{end}}{{end}}'
        return ("unset DOCKER_CONTEXT DOCKER_HOST\nexport DOCKER_HOST=" + shlex.quote(endpoint)
                + "\nidentity=$(docker info --format " + shlex.quote(template) + " </dev/null) || exit 1\n"
                + '[ "$identity" = ' + shlex.quote(daemon_id + "|linux|rootless") + " ] || exit 1\n" + command)

    @property
    def engine(self):
        return "podman" if self.runtime == "podman" else "docker"

    def container_command(self, command, input=None, timeout=60):
        return self._wrap(self._bound_command(f"{self.engine} {command}"), input=input, timeout=timeout)

    def _probe(self, timeout):
        docker_info = ("info --format '{{.ServerVersion}}|{{.Architecture}}|"
                       "{{range .SecurityOptions}}{{if eq . \"name=rootless\"}}rootless{{end}}{{end}}|"
                       "{{.Name}}|{{.OperatingSystem}}'")
        podman_info = ("info --format '{{.Version.Version}}|{{.Host.Arch}}|"
                       "{{if .Host.Security.Rootless}}rootless{{end}}'")
        result = self.container_command(podman_info if self.engine == "podman" else docker_info, timeout=timeout)
        # An absent Docker client can identify a new Podman worker. A failed daemon, an SSH failure,
        # or an existing Docker worker must never cause reconciliation against a different container store.
        if result.returncode == 127 and not self.runtime and not (self.m.get("ever_enabled") or self.m.get("probe_checked_at")):
            result = self._wrap(f"podman {podman_info}", timeout=timeout)
            if result.returncode == 0:
                self.runtime = "podman"
        if result.returncode != 0:
            detail = _ssh_failure_detail(result.stderr) if result.returncode == 255 and self.m["kind"] != "local" else ""
            return result.returncode, detail
        fields = result.stdout.strip().split("|", 4)
        if self.engine == "docker" and len(fields) == 5:
            daemon_name, daemon_os = fields[3:]
            if daemon_os == "Docker Desktop":
                self.runtime = "docker_desktop"
            elif daemon_name == "colima" or daemon_name.startswith("colima-"):
                self.runtime = "colima"
            else:
                self.runtime = "docker"
        self.runtime = self.runtime or self.engine
        return 0, "|".join(fields[:3])

    def _command(self, remote_cmd):
        raise NotImplementedError

    def _wrap(self, remote_cmd, input=None, timeout=60):
        return self.run(self._command(remote_cmd), input=input, timeout=timeout)

    def check_connection(self):
        if self.m["kind"] != "local":
            host = self.m["host"]
            if not isinstance(host, str) or not SSH_HOST_RE.fullmatch(host):
                return "unreachable"
        try:
            code, detail = self._probe(timeout=5)
        except TimeoutError:
            return "timed_out"
        except (OSError, ValueError):
            return "worker_access" if self.m["kind"] != "local" else "docker_access"
        if code == 255 and self.m["kind"] != "local":
            if detail == SSH_UNREACHABLE_DETAIL:
                return "unreachable"
            return "worker_access"
        return "ready" if code == 0 else "docker_access"

    def ping(self):
        code, detail = self._probe(timeout=25)
        return (True, detail) if code == 0 else (False, detail or "Container engine unavailable")

    def capacity(self):
        response = self._wrap(PROBE, timeout=15)
        return parse_sample(response.stdout) if response.returncode == 0 else None

    def runner_memory(self, names):
        """{name: MiB in use now} for the named runners. A runner that cannot be measured (macOS, a VM, cgroup v1) is
        absent."""
        names = [name for name in sorted(names) if name.startswith("cipool-") and NAME_RE.fullmatch(name)]
        if not names:
            return {}
        response = self.container_command("container inspect --format '{{.Name}} {{.Id}} {{.State.Pid}}' "
                                          f"{' '.join(names)} 2>/dev/null | {RUNNER_MEMORY}", timeout=15)
        return parse_runner_memory(response.stdout, set(names)) if response.returncode == 0 else {}

    def list(self):
        r = self.container_command("ps -a --filter label=cipool=1 --format '{{.Names}}'")
        if r.returncode != 0:
            raise RuntimeError("Container list failed")
        return {x for x in r.stdout.split() if x}

    def start(self, name, repo, jit, on_failure=None, on_spawn=None, on_exit=None, on_output=None):
        if not NAME_RE.match(name):
            raise ValueError("bad runner name")
        c = self.cfg
        validate_runner_config(c)
        if not isinstance(jit, str) or not jit or any(ch.isspace() for ch in jit):
            raise ValueError("invalid runner bootstrap response")
        parts = [self.engine, "run", "-i", "--rm", "--name", name,
                 "--label", "cipool=1", "--label", f"cipool.repo={repo}",
                 "--user", f"{c['uid']}:{c['gid']}", "--pids-limit", str(c.get("pids_limit", 1024)),
                 "--security-opt", "no-new-privileges", "--cap-drop", "ALL", "--log-driver", "none"]
        if c.get("memory"):
            parts += ["--memory", str(c["memory"])]
        if c.get("cpus"):
            parts += ["--cpus", str(c["cpus"])]
        if c.get("read_only_root"):
            parts += ["--read-only", "--env", f"HOME={RUNNER_HOME_DIR}"]
            if c.get("scratch_medium") == "disk":
                if self.engine != "docker":
                    raise ValueError("disk scratch requires Docker")
                # No source names: Docker creates fresh volumes and copies the image directory metadata.
                for path in ("/tmp", *RUNNER_SCRATCH):
                    parts += ["--volume", path]
            else:
                # Executable, like the paths they replace: jobs run tools from _work/_tool and /tmp.
                scratch = f"rw,exec,nosuid,nodev,size={tmpfs_size(c)}"
                parts += ["--tmpfs", f"/tmp:{scratch},mode=1777"]
                ownership = f"uid={c['uid']},gid={c['gid']}"
                if self.engine == "podman":
                    # Podman sets tmpfs ownership to the container's --user with U.
                    parts += ["--read-only-tmpfs=false"]
                    ownership = "U"
                for path in RUNNER_SCRATCH:
                    parts += ["--tmpfs", f"{path}:{scratch},{ownership},mode=0700"]
        if c.get("network"):
            # Docker workers only. "none" is accepted but leaves the runner unable to reach GitHub (docs/DOCKER.md).
            parts += ["--network", c["network"]]
        parts += ["--entrypoint", c["entrypoint"], c["image"]]
        cmd = " ".join(shlex.quote(p) for p in parts)
        lifetime = worker_lifetime_seconds(c)
        refusal = None
        if lifetime is not None:
            cmd = with_lifetime_watchdog(self.engine, name, cmd, lifetime, late_create_s=self.late_create_s)
            refusal = NO_BOUND_EXIT
        self._launch(self._bound_command(cmd), input=jit + "\n", on_failure=on_failure, name=name, refusal_exit=refusal, on_spawn=on_spawn,
                     on_exit=on_exit, on_output=on_output)

    def _launch(self, cmd, input, on_failure=None, name=None, refusal_exit=None, on_spawn=None, on_exit=None,
                on_output=None):
        attached_launch(self.run, self._command(cmd), input, on_failure=on_failure, name=name,
                        refusal_exit=refusal_exit, on_spawn=on_spawn, on_exit=on_exit, on_output=on_output)

    def stop(self, name):
        if NAME_RE.match(name):
            r = self.container_command(_remove_command(self.engine, name), timeout=30)
            if r.returncode != 0 and name in self.list():
                raise RuntimeError(f"{self.engine} could not remove runner container")


class LocalExecutor(Executor):
    def _command(self, remote_cmd):
        return ["sh", "-c", remote_cmd]


class SSHExecutor(Executor):
    def _command(self, remote_cmd):
        user = self.m.get("ssh_user") or ""
        host = self.m["host"]
        if not valid_ssh_user(user) or not isinstance(host, str) or not SSH_HOST_RE.fullmatch(host):
            raise ValueError("invalid SSH destination")
        target = f"{user}@{host}" if user else host
        cmd = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
               "-o", "StrictHostKeyChecking=yes",
               "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
               "-o", "ClearAllForwardings=yes", "-o", "PermitLocalCommand=no",
               "-o", "ControlMaster=auto", "-o", "ControlPersist=60",
               "-o", "ControlPath=~/.ssh/cipool-%C"]
        key = os.environ.get("CIPOOL_SSH_IDENTITY")
        if key:
            cmd += ["-o", "IdentitiesOnly=yes", "-i", key]
        cmd += ["--", target, remote_cmd]
        return cmd


# Machine kind -> backend. 'ssh' nodes come from Tailscale, 'static-ssh' from [ssh_hosts], 'manual' from the dashboard.
BACKENDS = {"local": LocalExecutor, "ssh": SSHExecutor, "static-ssh": SSHExecutor, "manual": SSHExecutor}


def executor_for(machine, runner_cfg, run=_run):
    """The backend for this machine's kind. An unknown kind is refused rather than guessed at."""
    cls = BACKENDS.get(machine.get("kind"))
    if cls is None:
        raise ValueError("unknown worker kind")
    return cls(machine, runner_cfg, run)


def measures_headroom(machine):
    cls = BACKENDS.get(machine.get("kind"))
    return cls is None or cls.measures_headroom


ALLOW_ENTRY = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38})(?:/[a-z0-9._-]{1,100})?")
MAX_ALLOW_ENTRIES = 64


def parse_allow_list(text):
    """Normalize a worker allow-list: comma-separated accounts (`owner`) or repositories (`owner/repo`).

    Returns a sorted tuple of lower-case entries, or raises ValueError. An empty list allows every
    enabled repository, which is the default for a new worker.
    """
    if not isinstance(text, str) or len(text) > 4000:
        raise ValueError("allow-list is too long")
    entries = sorted({item.strip().lower() for item in text.split(",") if item.strip()})
    if len(entries) > MAX_ALLOW_ENTRIES:
        raise ValueError(f"allow-list has more than {MAX_ALLOW_ENTRIES} entries")
    for entry in entries:
        if not ALLOW_ENTRY.fullmatch(entry) or entry.split("/")[-1] in (".", ".."):
            raise ValueError("allow-list entries must be OWNER or OWNER/REPO")
    return tuple(entries)


def supports_runner(machine, runner):
    """Keep routing and dispatch aligned when Docker scratch volumes are required."""
    return machine.get("container_runtime") != "podman" or runner.get("scratch_medium") != "disk"


def machine_allows(m, repo):
    """Whether worker `m` may run jobs for `repo` (OWNER/REPO). A stored list that no longer parses allows nothing."""
    try:
        entries = parse_allow_list(m.get("allowed") or "")
    except ValueError:
        return False
    if not entries:
        return True
    repo = repo.lower()
    return repo in entries or repo.split("/", 1)[0] in entries


LABEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,49}")
MAX_EXTRA_LABELS = 10
RESERVED_LABEL = re.compile(r"self-hosted|fleet|linux|windows|macos|x64|arm64|arm|m-.*|"
                            r"(ubuntu|windows|macos|xcode)-.*")


def parse_extra_labels(text):
    """Normalize a worker's extra runner labels, or raise ValueError.

    They become GitHub runner labels, so they are limited to a safe character set and length, and may
    not claim labels cipool sets itself (`self-hosted`, the pool label, architecture, `m-<worker>`)
    or GitHub-hosted runner names, which could draw hosted-targeted jobs onto the pool.
    """
    if not isinstance(text, str) or len(text) > 600:
        raise ValueError("labels are too long")
    labels = []
    for item in text.split(","):
        label = item.strip().lower()
        if not label or label in labels:
            continue
        if not LABEL.fullmatch(label):
            raise ValueError("labels may use a-z, 0-9, '.', '_' and '-', up to 50 characters")
        if RESERVED_LABEL.fullmatch(label):
            raise ValueError(f"'{label}' is reserved")
        labels.append(label)
    if len(labels) > MAX_EXTRA_LABELS:
        raise ValueError(f"at most {MAX_EXTRA_LABELS} labels")
    return tuple(labels)


def machine_labels(m):
    arch = (m.get("arch") or "").lower()
    labels = ["self-hosted", "fleet"]
    if arch:
        labels.append(arch)
    labels.append("linux")  # every runner is a Linux container, on Linux and macOS workers alike
    labels.append("m-" + m["name"].lower())
    for item in (m.get("extra_labels") or "").split(","):
        try:
            label = parse_extra_labels(item)
        except ValueError:
            continue  # an entry stored before validation existed is dropped; jobs that need it wait
        if label and label[0] not in labels:
            labels.append(label[0])
    return labels


# Imported last: the Kubernetes backend builds on the definitions above and adds itself to BACKENDS.
from . import kubernetes  # noqa: E402,F401
