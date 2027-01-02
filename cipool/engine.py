"""Engine: discovery, collection, the shared-pool priority dispatcher, and the service loops.

Model (differs from spec F7 on purpose, per owner request): machines form ONE shared pool.
Each machine has N slots. When a private repo has a queued job that asks for the fleet
labels, the dispatcher mints a just-in-time (JIT) ephemeral runner for THAT repo and starts
it as a container on a machine with a free slot. Priority decides whose job gets the next
free slot. Runners connect outbound to GitHub; there is no webhook and no public endpoint.
"""
import contextlib, json, os, queue, re, secrets, sqlite3, sys, threading, time, traceback, urllib.request
from collections import Counter, deque

from .observations import NoRedirect
from .github import GH, GHError, RateLimited, WriteRefused, ts
from .appauth import make_tokens
from .machines import (Executor, LaunchRefused, MAX_JOB_SECONDS, NAME_RE, StopUnconfirmed, NO_BOUND_MESSAGE, executor_for, launch_pending, pending_launch_names,
                       launch_client_pids, launch_client_alive, process_start, terminate_launch, TERMINATE_BOUND_S, while_client_running, machine_allows, machine_labels, measures_headroom, sync_machines, sync_ssh_hosts, validate_runner_config,
                       tailscale_configured, tailscale_connect, tailscale_ip, tailscale_state, validate_ssh_hosts, valid_ssh_user, _run,
                       machine_tags, supports_runner, tailnet_peer, validate_worker_tags, worker_tag_guard, worker_tagged)
from .router import Router, routing_settings, validate_routing_config, validate_routing_setting


REMOVE_WAIT_S = 10  # how long removing a worker waits for a running tick


class _AdmissionWithdrawn(Exception):
    """Admission (or the service itself) stopped while a launch client was being recorded, before its gate opened."""


class _LaunchFailureQueued(Exception):
    """The executor failed after it was called; the failure was queued for reconciliation instead of penalized here."""

from .preview import RoutingPreview
from .usage import settings as usage_settings, validate_settings as validate_usage_settings
from . import bootstrap, capacity, demo_lab, health, kubernetes, liveuse, machine_history, measure, sizes, outbound, queue_rules, recommend, selfstats, sizing, telemetry, usage

try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None

DEFAULTS = {
    "fleet_labels": ["self-hosted", "fleet"],
    "router_interval_s": 600, "loop_interval_s": 15, "discovery_interval_s": 300, "live_retry_s": 300,
    "stuck_minutes": 15, "idle_timeout_s": 300, "spawn_grace_s": 120,
    "alert_after_failures": 3, "main_account": "", "self_hosted_counts_against_quota": False,
    "apply_sku_multipliers": True, "ntfy_url": "", "auto_enable_private": False,
    # Hosted minutes a newly found organization starts with. Included minutes depend on the org's plan, which
    # CIPool cannot read reliably, so this is the smallest plan's figure; set the real one per owner.
    "organization_allowance_minutes": 2000,
    "placement": capacity.DEFAULTS,
    "health": {},
    "ssh_hosts": {},
    "kubernetes_workers": {},
    "outbound_workers": outbound.DEFAULTS,
    "stale_node_days": 7,
    # Tailscale tags that mark a discovered peer as a CIPool worker. Empty admits any Linux or macOS peer.
    "tailscale_worker_tags": [],
    # Seconds a stopping controller waits for running cycles; keep the supervisor's stop timeout above it.
    "stop_grace_s": 20,
    "runner": {"image": "", "entrypoint": "", "uid": 1000, "gid": 1000, "memory": "", "cpus": ""},
}
# Runs that may get a pool runner when their head is the repository itself. GitHub runs `schedule` only from the default
# branch's own workflow file. Pull request events stay out: their code may not be reviewed yet.
TRUSTED_EVENTS = ("push", "workflow_dispatch", "schedule")
ACTIVE = ("starting", "idle", "busy", "stopping", "orphan")
# runners.launch_outcome. FAILED is a definitive launch failure: the launch's own preflight refused before any client
# or container started anything. Cleanup may deregister such a runner inside its launch window. An empty runtime listing
# after an ordinary failure is not definitive: the runtime can still create the runner after that read, so it never
# sets FAILED and never lets cleanup bypass the launch window. FAILURE_PENDING is a client failure reported while the
# runtime still listed the runner; it is recorded once, when the runner is later confirmed absent.
DEREGISTERED = "removed at GitHub; its container goes as soon as its worker allows"
LAUNCH_FAILED = "failed"
LAUNCH_FAILURE_PENDING = "failure_pending"
# Seconds a forced unblock's termination fence allows between reading the clock for the fence and the first signal: the
# fence write and the drain checks after it. A termination that would start later is not begun.
TERMINATE_FENCE_MARGIN_S = 30
# Simultaneous GitHub reads of the repository polls, or worker probes, in one tick. GitHub asks clients to keep
# concurrency low.
PARALLEL_CALLS = 8
# Seconds between a runner finishing and the early tick it causes: GitHub records the job's end in that time, and a
# run of short jobs cannot make the controller poll GitHub faster than this.
RUNNER_EXIT_TICK_DELAY_S = 5
# The exit-code field of a client-exit event when attached_launch stopped and reaped the client itself after a launch
# error it raised to dispatch. The event only dates the exit (and clears the client record); the error, queued by
# dispatch with no exit code, is the launch's one failure report.
CLIENT_REAPED = "reaped"


def load_config(path=None):
    cfg = json.loads(json.dumps(DEFAULTS))
    path = path or os.environ.get("CIPOOL_CONFIG") or os.path.join(os.path.expanduser("~"), ".config", "cipool", "config.toml")
    if tomllib and os.path.isfile(path):
        with open(path, "rb") as f:
            user = tomllib.load(f)
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def validate_stale_node_days(value):
    """Days before a never-enabled node Tailscale no longer lists is dropped. 0 keeps them forever."""
    if type(value) is not int or not 0 <= value <= 365:
        raise ValueError("stale_node_days must be a whole number from 0 to 365")


def validate_allowance(value):
    if type(value) is not int or not 0 <= value <= 1_000_000:
        raise ValueError("organization_allowance_minutes must be a whole number from 0 to 1000000")


def validate_stop_grace(value):
    """Docker Compose, systemd and Kubernetes each send SIGKILL after their own stop timeout; see DOCKER.md."""
    if type(value) is not int or not 0 <= value <= 600:
        raise ValueError("stop_grace_s must be a whole number from 0 to 600")


def validate_live_retry(value):
    """Each retry runs a full readiness check with a probe pod per worker, so not more often than once a minute."""
    if type(value) is not int or not 60 <= value <= 86_400:
        raise ValueError("live_retry_s must be a whole number from 60 to 86400")


def validate_router_interval(value):
    """Writes stop at half the interval. Below 400 s that window can be shorter than one billing read plus one write."""
    if type(value) is not int or not 400 <= value <= 86_400:
        raise ValueError("router_interval_s must be a whole number from 400 to 86400")


def backend_summary(machine):
    """How a worker runs jobs, for the dashboard: type, Kubernetes namespace, and whether headroom is measured."""
    kind = machine.get("kind")
    namespace = None
    if kind == kubernetes.KIND:
        try:
            namespace = json.loads(machine.get("backend") or "{}").get("namespace")
        except (ValueError, AttributeError):
            namespace = None
        kind_type = "kubernetes"
    elif kind == "local":
        kind_type = "docker_local"
    elif kind in ("ssh", "static-ssh", "manual"):
        kind_type = "docker_ssh"
    elif kind == outbound.KIND:
        kind_type = "outbound"
    else:
        kind_type = "unknown"
    return {"type": kind_type, "namespace": namespace if isinstance(namespace, str) else None,
            "measures_headroom": kind_type != "unknown" and measures_headroom(machine)}


def fair_order(jobs, active_by_repo):
    """Queued jobs in dispatch order: the most specific boost (job, branch, repository, profile), then a higher
    repository priority, wins first. Within one tier,
    the next job comes from the repository with the fewest tracked runners at that moment, oldest job first, so a
    burst from one repository cannot hold every slot while another repository waits. active_by_repo is read as the
    caller updates it during the pass. jobs is in demand() order."""
    tiers = {}
    for position, job in enumerate(jobs):
        tiers.setdefault((job["boost"], job["priority"]), {}).setdefault(job["repo"], deque()).append(
            (position, job))
    for heads in tiers.values():
        # Each repository's queue is already oldest first, so only the repositories' heads compete.
        while heads:
            repo = min(heads, key=lambda r: (active_by_repo.get(r, 0), heads[r][0][0]))
            yield heads[repo].popleft()[1]
            if not heads[repo]:
                del heads[repo]


def run_parallel(fn, items, on_result=None, limit=PARALLEL_CALLS, on_cpu=None):
    """Call fn on every item, at most `limit` at once. Returns the results in item order.

    on_result(item, result) runs on the calling thread as soon as that item finishes. on_cpu(seconds) reports the CPU
    time the helper threads used, also when an item failed. Every item runs even if one
    raises; the first error is raised afterwards. Threads are daemons, so a call still waiting on the network cannot
    hold up a controller that is stopping (ThreadPoolExecutor joins its threads at exit)."""
    items = list(items)
    results, errors, cpu = [None] * len(items), [], []
    todo, done = queue.SimpleQueue(), queue.SimpleQueue()
    for index in range(len(items)):
        todo.put(index)

    def work():
        while True:
            try:
                index = todo.get_nowait()
            except queue.Empty:
                cpu.append(time.thread_time())
                return
            try:
                done.put((index, fn(items[index]), None))
            except BaseException as error:  # the caller waits for one completion per item, so always send one
                done.put((index, None, error))

    threads = []
    if len(items) > 1:
        threads = [threading.Thread(target=work, daemon=True, name="cipool-poll")
                   for _ in range(min(limit, len(items)))]
        for thread in threads:
            thread.start()
    for index, item in enumerate(items):
        if threads:
            index, result, error = done.get()
            item = items[index]
        else:
            result, error = fn(item), None
        if error is not None:
            errors.append(error)
            continue
        results[index] = result
        if on_result is not None:
            try:
                on_result(item, result)
            except Exception as failed:
                errors.append(failed)
    for thread in threads:
        thread.join()
    if on_cpu is not None:
        on_cpu(sum(cpu))
    if errors:
        raise errors[0]
    return results


class Engine:
    def __init__(self, db, gh=None, cfg=None, run=_run, now=None):
        self.db = db
        self.cfg = cfg or load_config()
        self.gh = gh or GH(make_tokens())
        self.ssh_hosts = self.cfg.get("ssh_hosts", {})
        validate_ssh_hosts(self.ssh_hosts)
        self.kubernetes_workers = kubernetes.validate_workers(self.cfg.get("kubernetes_workers", {}))
        liveuse.validate(self.cfg, self.kubernetes_workers)
        self.sizes = sizes.settings(self.cfg)
        self.prometheus_opener = None  # tests replace urllib's opener for the optional Prometheus source
        validate_usage_settings(self.cfg)
        recommend.settings(self.cfg)
        health.validate_config(self.cfg)
        validate_routing_config(self.cfg)
        validate_stale_node_days(self.cfg.get("stale_node_days", DEFAULTS["stale_node_days"]))
        self.worker_tags = validate_worker_tags(self.cfg.get("tailscale_worker_tags", DEFAULTS["tailscale_worker_tags"]))
        validate_allowance(self.cfg.get("organization_allowance_minutes", DEFAULTS["organization_allowance_minutes"]))
        validate_router_interval(self.cfg.get("router_interval_s", DEFAULTS["router_interval_s"]))
        validate_stop_grace(self.cfg.get("stop_grace_s", DEFAULTS["stop_grace_s"]))
        validate_live_retry(self.cfg.get("live_retry_s", DEFAULTS["live_retry_s"]))
        self.live_retry = None  # (saved approval, parked intent) when startup refused it only for unknown checks
        self.run = run
        self.now = now or time.time
        self.router = Router(db, self.gh, self.cfg, self.notify, self.now, in_inventory=self.machine_admissible)
        self.last_plan = []
        # That plan, whether it was carried out, and when it was made: one value, so a reader never mixes two plans.
        self.planned = ([], False, None)
        self.placement_budget = capacity.limits(self.cfg.get("placement", {}))
        self.last_live_readiness = None
        self.live_blocker = None
        self.waiting_runner = None  # [runner] settings from the configuration that wait for approval (live.py)
        try:  # a bad value is not fatal: a live controller goes on with the approved settings (hold_approved_runner)
            validate_runner_config(self.cfg["runner"])
            if self.kubernetes_workers:
                kubernetes.runner_limits(self.cfg["runner"])  # pods turn [runner] memory and cpus into limits
        except ValueError as error:
            self.live_blocker = str(error)
        self.connection_checks = {}
        self.away_since = {}  # always-on workers out of reach: (what restarts the time, when first seen away)
        self.pod_waits = {}  # Kubernetes worker -> {pod name: why it is not running}, from its last good probe
        self.errors = {}
        self.loop_health = {}
        self.loop_stats = selfstats.LoopStats()  # wall and CPU time per service loop cycle
        self.started_at = time.monotonic()  # for elapsed time only; a clock correction cannot move it
        self.started_cpu = time.process_time()
        # Set when the service starts stopping: no new GitHub, container or dashboard change starts after it.
        self.draining = threading.Event()
        # Set once this process has checked its workers (the first reconcile_machines pass). Before that, every
        # worker's health reading comes from a previous process, so routing on it would treat a restart as an outage.
        self.workers_checked = threading.Event()
        # Held while drain is checked and the launch gate is opened, and while drain begins (begin_drain), so a drain
        # that begins before a gate opens keeps it shut. Invitation sends enter this lock only for the final decision.
        self._gate_lock = threading.Lock()
        # Invitation transmissions have their own lock so Service.stop never waits for socket sends while holding the
        # launch-gate lock. The send lock is held only around headers and body, not connection setup or response reads.
        self._invitation_send_lock = threading.Lock()
        # Dashboard collaborator-invitation applies in progress. Registered under the gate lock, so once begin_drain
        # returns no new apply starts and stop() can wait for the ones that did (invitation_apply).
        self._invitation_applies = threading.Condition()
        self._active_invitation_applies = 0
        # Launch monitor threads report outcomes here; the controller tick owns all database changes.
        self.launch_failures = queue.SimpleQueue()
        # Set when a runner's client exits cleanly (its job is over), so the next tick frees and refills the slot early.
        self.runner_exited = threading.Event()
        # Figures finished runners reported (measure.parse), waiting for the tick to store them.
        self._measurements = deque()
        self.helper_cpu_s = 0.0  # CPU used by tick helper threads, which the tick thread's own clock does not see
        self._helper_cpu_lock = threading.Lock()
        # Repository polls run side by side and each reads its runs side by side; this bounds their GitHub calls together.
        self._poll_calls = threading.BoundedSemaphore(PARALLEL_CALLS)
        self._replaced_cursor = 0  # last job ID settle_replaced_jobs looked up
        # Events taken off launch_failures whose launch window is not yet persisted (a database error is retried on the
        # next drain), then those whose window is persisted, awaiting the rest of their handling.
        self._unpersisted_exits = []
        self._exit_events = []
        # (runner, machine) pairs whose container this controller stopped on purpose. The attached client then
        # exits nonzero, which is the expected result of the stop and not a failed launch.
        self.intentional_stops = set()
        # Runners whose launch failed before the gate opened (a database error) and whose never-launched mark could not
        # be written yet: the next dispatch retries the mark before it counts coverage.
        self._never_launched_retry = set()
        self.outbound = None
        if outbound.settings(self.cfg)["url"]:
            home = None if db.path == ":memory:" else os.path.dirname(db.path)
            key = outbound.load_key(os.path.join(home, "outbound-workers.key")) if home else outbound.wire.SigningKey()
            self.outbound = outbound.Link(db, self.cfg, key, now=lambda: self.now(), notify=self.notify)
        self.routing_preview = RoutingPreview(self)
        self._ensure_launch_columns()

    def begin_drain(self, deadline=None):
        """Atomically stop new launches and invitation sends, bounding a wait for an admitted invitation PUT."""
        with self._gate_lock:
            self.draining.set()
        # Admission is closed. Only the send already admitted can still hold this lock.
        if deadline is None:
            acquired = self._invitation_send_lock.acquire()
        else:
            acquired = self._invitation_send_lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
        if acquired:
            self._invitation_send_lock.release()
        return acquired

    @contextlib.contextmanager
    def invitation_send_gate(self):
        """Serialize invitation bytes and check drain atomically with begin_drain."""
        with self._gate_lock:
            admitted = not self.draining.is_set() and self._invitation_send_lock.acquire(blocking=False)
        if not admitted:
            yield False
            return
        try:
            yield admitted
        finally:
            self._invitation_send_lock.release()

    @contextlib.contextmanager
    def invitation_apply(self):
        """Register one collaborator-invitation apply for stop() to wait for.

        Yields the drain lock for its send decisions and transmissions (cipool.access.apply's `gate`), or None when
        draining has begun and the apply must not start. The caller keeps the context open until its HTTP response is
        written, so stop() also waits for the results to reach the browser."""
        with self._gate_lock:
            admitted = not self.draining.is_set()
            if admitted:
                with self._invitation_applies:
                    self._active_invitation_applies += 1
        try:
            yield self.invitation_send_gate if admitted else None
        finally:
            if admitted:
                with self._invitation_applies:
                    self._active_invitation_applies -= 1
                    self._invitation_applies.notify_all()

    def wait_invitation_applies(self, deadline):
        """Wait until no invitation apply is running or the monotonic deadline passes; True when none is running."""
        with self._invitation_applies:
            return self._invitation_applies.wait_for(lambda: self._active_invitation_applies == 0,
                                                     max(0.0, deadline - time.monotonic()))

    # --- durable launch markers ---------------------------------------------
    def _ensure_launch_columns(self):
        """Add the runner columns that make a launch visible to other processes (the CLI, a second controller).

        launch_until: the runtime may still create this runner until then, even after the local client exits.
        never_launched: the executor was never called, so the row cannot produce a runner.
        launch_outcome: '' (unknown), LAUNCH_FAILED or LAUNCH_FAILURE_PENDING; see their definitions.
        launch_client_pid, launch_owner_pid: the attached launch client's process and the process that started it,
        so another process (the CLI) can tell that a client it cannot signal may still be running.
        launch_client_start: the client's start time (machines.process_start), so a reused PID is not taken for it.
        The engine adds them itself because the shared schema is owned elsewhere; legacy rows get NULL, 0 and '',
        which keeps the earlier conservative behaviour for them."""
        present = {row["name"] for row in self.db.q("PRAGMA table_info(runners)")}
        for name, definition in (("launch_until", "REAL"), ("never_launched", "INTEGER NOT NULL DEFAULT 0"),
                                 ("launch_outcome", "TEXT NOT NULL DEFAULT ''"), ("launch_client_pid", "INTEGER"),
                                 ("launch_owner_pid", "INTEGER"), ("launch_client_start", "TEXT")):
            if name not in present:
                try:
                    self.db.x(f"ALTER TABLE runners ADD COLUMN {name} {definition}")
                except sqlite3.OperationalError as error:
                    if "duplicate column" not in str(error).lower():
                        raise  # another process added it first

    def _launch_settle_s(self):
        # Matches the never-seen cleanup threshold: a launch that has not shown up by then is treated as failed.
        return self.cfg["spawn_grace_s"] * 2

    def _extend_launch_window(self, name, since=None):
        """Open the launch window for `settle` seconds from `since` (default now).

        A failed client passes the time it exited, not the time the tick processed it: the worker watchdog measures
        its absence window from the same event, so both sides share one expiry."""
        start = self.now() if since is None else since
        self.db.x("UPDATE runners SET launch_until=? WHERE name=? AND never_launched=0",
                  (start + self._launch_settle_s(), name))

    def _record_launch_client(self, name):
        """Persist the attached client's pid so a process without it (the CLI) can see it may still run."""
        pids = launch_client_pids(name)
        if pids:
            self.db.x("UPDATE runners SET launch_client_pid=?, launch_owner_pid=?, launch_client_start=? WHERE name=?",
                      (pids[0], os.getpid(), process_start(pids[0]), name))

    def _client_elsewhere(self, name):
        """True when a launch client this process does not track may still be running for `name`.

        This process cannot signal or reap that client, so it cannot confirm the launch ended. Only a client this
        process still tracks is left to launch_pending(): a recorded owner PID equal to this process's PID is not proof
        of ownership, because a replacement controller can be given the PID of the one that started the client. A PID
        now held by a process with a different start time is a reused PID, not the client.

        Every exit this process has queued is persisted first, which clears its client record. A recorded client that
        has ended with no exit persisted (its controller still holds the exit in memory, or stopped without one) opens
        the launch window from now, which is never earlier than one from the exit itself. Callers read the window after
        this call."""
        self._absorb_launch_exits()
        row = self.db.one("SELECT machine, launch_client_pid, launch_client_start FROM runners WHERE name=?", (name,))
        if not row or not row["launch_client_pid"] or row["launch_client_pid"] in launch_client_pids(name):
            return False
        if launch_client_alive(row["launch_client_pid"], row["launch_client_start"]):
            return True
        self._persist_client_exit(name, row["machine"], self.now())
        return False

    def _persist_client_exit(self, runner, machine, exited_at, extend=True, clear_client=True):
        """Record that the launch client for `runner` has ended: open the launch window from `exited_at` (unless
        `extend` is false: a refusal or an exit this controller caused), then clear the client record (unless
        `clear_client` is false: the exit is not confirmed yet). The window is written first, so a failure between the
        two writes leaves the record and only ever repeats the extension."""
        if extend:
            self.db.x("""UPDATE runners SET launch_until=MAX(COALESCE(launch_until, 0), ?)
                         WHERE name=? AND machine=? AND never_launched=0 AND state NOT IN ('gone','busy')
                           AND job_started_at IS NULL AND launch_outcome!=?
                           AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.repo=runners.repo AND j.runner_name=runners.name)""",
                      (exited_at + self._launch_settle_s(), runner, machine, LAUNCH_FAILED))
        if clear_client:
            self.db.x("UPDATE runners SET launch_client_pid=NULL WHERE name=? AND machine=?", (runner, machine))

    def _job_completed(self, name):
        """True when GitHub reported a job that ran on runner `name` as completed.

        That ends the launch: the runner was created, and a one-job runner takes no second job. It does not prove
        that its container is gone or that its launch client has exited; callers still check both."""
        return self.db.one("""SELECT 1 FROM runners r JOIN jobs j ON j.repo=r.repo AND j.runner_name=r.name
                              WHERE r.name=? AND j.status='completed'""", (name,)) is not None

    def _launch_settling(self, name):
        """Seconds left in the durable launch window, or 0. Readable from any process.

        The window guards against a create still in flight. A runner whose job has completed was already created, so
        its window no longer holds the slot."""
        if self._job_completed(name):
            return 0
        row = self.db.one("SELECT launch_until FROM runners WHERE name=?", (name,))
        until = row["launch_until"] if row else None
        return max(0, until - self.now()) if until is not None else 0

    # --- notifications ------------------------------------------------------
    def notify(self, kind, key, detail):
        url = self.cfg.get("ntfy_url")
        if not url:
            return
        req = urllib.request.Request(url, data=f"{kind}: {detail}".encode(), method="POST",
                                     headers={"Title": "cipool", "Priority": "high"})
        if req.type not in ("http", "https") or not req.host:
            raise ValueError("ntfy_url requires an HTTP or HTTPS destination")
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=10):
            pass

    # --- discovery ----------------------------------------------------------
    def discover(self):
        """Pull accounts from gh/token dir, repos from GitHub, machines from Tailscale."""
        with self.db.operation("discovery", blocking=False) as acquired:
            if acquired:
                try:
                    self._discover()
                finally:
                    self._tailscale = None

    def _token_kind(self, login):
        try:
            return self.gh.tokens.kind(login, "repo") or ""
        except Exception:  # the token source is informational; never fail discovery over it
            return ""

    def _account_type(self, login):
        """'organization' or 'user' from the App installation list, or None when the App does not list it."""
        app = getattr(self.gh.tokens, "app", None)
        try:
            kind = app.account_type(login) if app is not None and hasattr(app, "account_type") else None
        except Exception:  # informational, like the token kind
            return None
        return kind if kind in ("user", "organization") else None

    def _sync_inventory(self):
        sync_ssh_hosts(self.db, self.ssh_hosts)
        kubernetes.sync_workers(self.db, self.kubernetes_workers)
        sync_machines(self.db, self.run,
                      stale_after_s=self.cfg.get("stale_node_days", DEFAULTS["stale_node_days"]) * 86400)

    def _record_account_type(self, login, account_type):
        allowance = self.cfg.get("organization_allowance_minutes", DEFAULTS["organization_allowance_minutes"])
        self.db.x("""UPDATE owners SET account_type=?, allowance_minutes=CASE
                     WHEN allowance_pending=1 AND ?='organization' THEN ? ELSE allowance_minutes END,
                     allowance_pending=0 WHERE login=?""", (account_type, account_type, allowance, login))

    def _discover(self):
        self._sync_inventory()
        for m in self.db.q("SELECT name, kind FROM machines WHERE kind='local' AND arch=''"):
            r = self.run(["uname", "-m"])
            arch = {"x86_64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get((r.stdout or "").strip(), "")
            machine_history.mutate(
                self.db, m["name"], "discover-arch",
                lambda c, name=m["name"], value=arch: c.execute(
                    "UPDATE machines SET arch=? WHERE name=?", (value, name)).rowcount,
                actor="controller", source="controller", ts=self.now())
        # Preserve stored settings and repo associations when GitHub sources disagree on casing.
        stored_logins = {row["login"].casefold(): row["login"] for row in self.db.q(
            "SELECT login FROM owners ORDER BY token_ok, login")}
        for account in self.gh.tokens.accounts():
            login = stored_logins.get(account.casefold(), account)
            self.db.x("INSERT OR IGNORE INTO owners(login,allowance_pending) VALUES(?,1)", (login,))
            account_type = self._account_type(login)
            if account_type:
                self._record_account_type(login, account_type)
            status, _ = self.gh.check_token(login)
            refused = getattr(self.gh.tokens, "refused", {}).get(login)
            app_reason = getattr(self.gh, "token_failures", {}).get(login)
            note = "" if status == 200 else (f"token file refused: {refused}" if refused
                                             else f"token check failed: {app_reason}" if app_reason
                                             else f"token check HTTP {status}")
            self.db.x("UPDATE owners SET token_ok=?, token_note=?, token_kind=? WHERE login=?",
                      (1 if status == 200 else 0, note, self._token_kind(login) if status == 200 else "", login))
            if status != 200:
                continue
            try:
                repos = self.gh.list_repos(login)
            except GHError as e:
                self.db.x("UPDATE owners SET token_note=? WHERE login=?", (f"repo list failed: {e}", login))
                continue
            if account_type is None:
                observed_types = set()
                for repo in repos:
                    owner = repo.get("owner") if isinstance(repo, dict) else None
                    if not isinstance(owner, dict) or str(owner.get("login", "")).casefold() != login.casefold():
                        continue
                    owner_type = owner.get("type")
                    observed = {"Organization": "organization", "User": "user"}.get(owner_type) \
                        if isinstance(owner_type, str) else None
                    if observed:
                        observed_types.add(observed)
                if len(observed_types) == 1:
                    self._record_account_type(login, observed_types.pop())
            # The API's repository owner type fills in this value when the App installation list is unavailable.
            # If both sources omit it, keep the owner's stored type.
            organization = self.db.one("SELECT account_type FROM owners WHERE login=?",
                                       (login,))["account_type"] == "organization"
            visible = set()
            for r in repos:
                if r["owner"]["login"].lower() != login.lower():
                    continue
                visible.add(r["full_name"])
                # Organization repositories are never enabled automatically: other members write their workflows.
                auto = 1 if (self.cfg.get("auto_enable_private") and not organization
                             and r["private"] and not r.get("archived")) else 0
                github_id = r.get("id") if type(r.get("id")) is int else None
                try:
                    created = ts(r.get("created_at"))
                except (AttributeError, TypeError, ValueError):
                    created = None
                # A different repository under a reused name loses admission until it is reviewed again. A row
                # stored before IDs were recorded keeps it only if GitHub created the repository before cipool
                # last saw that name.
                replaced = """(repos.github_id<>excluded.github_id OR (repos.github_id IS NULL
                               AND excluded.github_id IS NOT NULL
                               AND NOT (:created IS NOT NULL AND repos.last_seen IS NOT NULL
                                        AND :created<=repos.last_seen)))"""
                self.db.x(f"""INSERT INTO repos(full_name,owner,name,private,archived,enabled,last_seen,github_id)
                              VALUES(:full_name,:owner,:name,:private,:archived,:enabled,:now,:github_id)
                              ON CONFLICT(full_name) DO UPDATE SET private=excluded.private,
                                archived=excluded.archived, last_seen=excluded.last_seen, accessible=1,
                                enabled=CASE WHEN {replaced} THEN 0 ELSE repos.enabled END,
                                workflow_verified=CASE WHEN {replaced} THEN 0 ELSE repos.workflow_verified END,
                                ci_runner=CASE WHEN {replaced} THEN '' ELSE repos.ci_runner END,
                                github_id=COALESCE(excluded.github_id, repos.github_id)""",
                          {"full_name": r["full_name"], "owner": login, "name": r["name"],
                           "private": 1 if r["private"] else 0, "archived": 1 if r.get("archived") else 0,
                           "enabled": auto, "now": self.now(), "github_id": github_id, "created": created})
            for stored in self.db.q("SELECT full_name FROM repos WHERE owner=?", (login,)):
                if stored["full_name"] not in visible:
                    self.db.x("UPDATE repos SET enabled=0,workflow_verified=0,accessible=0 WHERE full_name=?",
                              (stored["full_name"],))
        self.db.x("UPDATE repos SET enabled=0,workflow_verified=0 WHERE private=0 OR archived=1")

    # --- collection ---------------------------------------------------------
    def _repos(self):
        return self.db.q("""SELECT r.* FROM repos r JOIN owners o ON o.login=r.owner
                            WHERE r.enabled=1 AND r.private=1 AND r.archived=0 AND r.accessible=1
                              AND o.enabled=1 AND o.token_ok=1""")

    def _collection_repos(self):
        """Admitted repos, plus repos with tracked runners that were disabled after placement. A job that GitHub
        started before disablement still needs its lifecycle recorded, or its runner never gets a deadline."""
        admitted = self._repos()
        names = {r["full_name"] for r in admitted}
        tracked = self.db.q("""SELECT r.* FROM repos r JOIN owners o ON o.login=r.owner
                               WHERE r.accessible=1 AND o.token_ok=1
                                 AND r.full_name IN (SELECT repo FROM runners
                                                     WHERE state IN ('starting','idle','busy','stopping'))""")
        return admitted + [r for r in tracked if r["full_name"] not in names]

    @staticmethod
    def _run_pr(repo, run):
        """The open PR in this repository that GitHub associates with the run, for display only.
        GitHub lists same-repository PRs whose head is the run's branch; fork PRs are not listed."""
        numbers = []
        for pr in run.get("pull_requests") or []:
            base = ((pr or {}).get("base") or {}).get("repo") or {}
            url = base.get("url")
            if isinstance(pr.get("number"), int) and isinstance(url, str) \
                    and url.lower().endswith(f"/repos/{repo.lower()}"):
                numbers.append(pr["number"])
        return min(numbers) if numbers else None

    def _upsert_job(self, repo, run, j):
        head = (run.get("head_repository") or {}).get("full_name")
        trusted = run.get("event") in TRUSTED_EVENTS and isinstance(head, str) and head.lower() == repo.lower()
        fork = int(not trusted)
        self.db.x("""INSERT INTO jobs(id,run_id,repo,workflow,job_name,labels,status,conclusion,runner_name,is_fork,
                       created_at,started_at,completed_at,html_url,seen_at,head_branch,pr_number)
                     VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(id) DO UPDATE SET status=excluded.status, conclusion=excluded.conclusion,
                       labels=excluded.labels,
                       head_branch=CASE WHEN ? THEN excluded.head_branch ELSE jobs.head_branch END,
                       pr_number=CASE WHEN ? THEN excluded.pr_number ELSE jobs.pr_number END,
                       priority_until=CASE WHEN excluded.status='queued' THEN jobs.priority_until ELSE NULL END,
                       is_fork=CASE WHEN ? THEN excluded.is_fork ELSE jobs.is_fork END,
                       runner_name=excluded.runner_name, started_at=excluded.started_at,
                       completed_at=excluded.completed_at, seen_at=excluded.seen_at""",
                 (j["id"], run["id"], repo, run.get("name", ""), j.get("name", ""),
                  json.dumps([x.lower() for x in j.get("labels", [])]), j.get("status"), j.get("conclusion"),
                  j.get("runner_name"), fork, ts(j.get("created_at")), ts(j.get("started_at")),
                  ts(j.get("completed_at")), j.get("html_url"), self.now(),
                  branch if isinstance(branch := run.get("head_branch"), str) else None,
                  self._run_pr(repo, run), "event" in run, "event" in run, "event" in run))
        if j.get("status") == "completed" and j.get("steps"):
            # Step times come with the job list: no extra call. Kept for sizing (cipool.sizing); NULL when absent.
            steps = sizing.step_seconds(j["steps"])
            self.db.x("""UPDATE jobs SET setup_seconds=?,containers_seconds=?,checkout_seconds=?,cache_seconds=?
                         WHERE id=? AND repo=?""",
                      (*(steps.get(k) for k in ("setup_seconds", "containers_seconds", "checkout_seconds",
                                                "cache_seconds")), j["id"], repo))
        if j.get("runner_name") and j.get("status") == "completed":
            self.db.x("UPDATE runners SET job_started_at=NULL,deadline_at=NULL WHERE name=? AND repo=?",
                      (j["runner_name"], repo))
        elif j.get("runner_name") and j.get("started_at"):
            started = ts(j["started_at"])
            if started is not None:
                # The limit it was started with: new [runner] settings may have been approved since.
                self.db.x("""UPDATE runners SET job_started_at=COALESCE(job_started_at,?),
                            deadline_at=COALESCE(deadline_at,?+COALESCE(max_job_seconds,?)) WHERE name=? AND repo=?""",
                          (started, started, self.cfg["runner"].get("max_job_seconds", MAX_JOB_SECONDS),
                           j["runner_name"], repo))

    def _parallel(self, fn, items, on_result=None):
        def add_cpu(seconds):
            with self._helper_cpu_lock:  # a repository poll adds its own helpers' time from a helper thread
                self.helper_cpu_s += seconds
        return run_parallel(fn, items, on_result, on_cpu=add_cpu)

    def _poll_call(self, read, *args):
        """One GitHub read of a poll. Holds a slot only for the call itself, so nested helpers cannot deadlock."""
        with self._poll_calls:
            return read(*args)

    def collect(self):
        """Poll every repository, several at a time. Each poll writes only its own repository's rows."""
        def poll(only, start_by):
            repos = [r for r in self._collection_repos() if only is None or r["full_name"] in only]
            read = {}

            def collect_repo(r):
                return None if start_by is not None and self.now() > start_by else self._collect_repo(r)

            def record(r, times):
                if times:
                    read[r["full_name"]] = times
            self._parallel(collect_repo, repos, record)
            return read
        self._keep_fresh(poll)

    def _keep_fresh(self, run):
        """Call run(None, None), which reads everything at once and returns {name: (seconds it took, when it was read)}.

        It ends with its slowest call, and by then the earlier readings can be too old for dispatch to use. Those past a
        third of that limit are read once more, so one slow repository or worker does not hold up the others. The second
        round must not age out the usable readings it leaves alone: it repeats only calls that took under half the time
        those have left, and starts none after the other half. A repeated call that is suddenly slow can still cost
        them this one tick."""
        limit = max(30, self.cfg["loop_interval_s"] * 3)
        read, now = run(None, None), self.now()
        ages = {name: (took, now - at) for name, (took, at) in read.items()}
        room, again = limit / 3, None
        while True:
            fits = {name for name, (took, age) in ages.items() if age > limit / 3 and took <= room / 2}
            if fits == again:
                break
            again = fits  # leaving a call out makes its reading one to protect, so check the time left again
            room = min([room] + [limit - age for name, (_, age) in ages.items() if name not in fits and age < limit])
        if again:
            run(again, now + room / 2)

    def _collect_repo(self, r):
        """Returns (seconds the poll took, when it finished), or None if it failed."""
        repo, owner = r["full_name"], r["owner"]
        poll_started = self.now()
        self.db.x("UPDATE repos SET jobs_checked_at=NULL WHERE full_name=?", (repo,))
        try:
            # In this order, one after the other: a run that starts in between is then in at least one list. A run in
            # both is read once, as the later list shows it.
            live = {}
            for st in ("queued", "in_progress"):
                live.update((run["id"], run) for run in self._poll_call(self.gh.runs, owner, repo, st))

            def save(run, jobs):
                for j in jobs:
                    self._upsert_job(repo, run, j)
            self._parallel(lambda run: self._poll_call(self.gh.run_jobs, owner, repo, run["id"]), live.values(), save)
            # runs that finished since last poll: refetch once to record final state
            stale = self.db.q("SELECT DISTINCT run_id FROM jobs WHERE repo=? AND status!='completed'", (repo,))

            def last_state(run_id):
                try:
                    return self._poll_call(self.gh.run_jobs, owner, repo, run_id)
                except GHError as e:
                    if e.status not in (404, 410):
                        raise
                    return None

            def save_last(run_id, jobs):
                if jobs is None:
                    # The run was deleted, or belonged to a repository since replaced under this name.
                    # Its jobs can never finish here, so stop asking instead of failing every poll.
                    self.db.x("DELETE FROM jobs WHERE repo=? AND run_id=? AND status!='completed'", (repo, run_id))
                    return
                for j in jobs:
                    if j.get("status") == "completed":
                        self._upsert_job(repo, {"id": run_id}, j)
            self._parallel(last_state, [s["run_id"] for s in stale if s["run_id"] not in live], save_last)
            self._sync_runners(r)
            finished = self.now()
            self.db.x("UPDATE repos SET jobs_checked_at=?, jobs_poll_started_at=? WHERE full_name=?",
                      (finished, poll_started, repo))
            self.db.resolve_alert("poll-failed", repo)
            return finished - poll_started, finished
        except (GHError, KeyError, TypeError, ValueError) as e:
            status = e.status if isinstance(e, GHError) else 0
            self.errors[repo] = status
            if status != 429:
                self.db.raise_alert("poll-failed", repo, f"{repo}: collection failed (status {status})",
                                    self.notify if self.db.is_live() else None)
            return None

    def settle_replaced_jobs(self):
        """Record how jobs ended that a re-run replaced: the re-run's jobs have new IDs, and a run read lists only those.

        Such a job is unfinished but missing from its repository's latest poll, so it is never dispatched. This runs
        last in the tick and looks up one round of jobs, so a slow or failed lookup cannot age or block a poll. Each
        round continues after the last job tried, so unreadable jobs cannot keep the others from being reached."""
        replaced = [(j, r) for r in self._collection_repos() if r["jobs_checked_at"] is not None
                    for j in self.db.q("SELECT id, run_id FROM jobs WHERE repo=? AND status!='completed' AND seen_at<?",
                                       (r["full_name"], r["jobs_poll_started_at"]))]
        batch = sorted(replaced, key=lambda x: (x[0]["id"] <= self._replaced_cursor, x[0]["id"]))[:PARALLEL_CALLS]
        if batch:
            self._replaced_cursor = batch[-1][0]["id"]

        def read(item):
            job, repo = item
            try:
                return self.gh.job(repo["owner"], repo["full_name"], job["id"])
            except GHError as e:
                return e

        def save(item, found):
            job, repo = item
            if isinstance(found, GHError):
                if found.status in (404, 410):
                    self.db.x("DELETE FROM jobs WHERE id=? AND repo=? AND status!='completed'",
                              (job["id"], repo["full_name"]))
            elif found.get("status") == "completed":
                self._upsert_job(repo["full_name"], {"id": job["run_id"]}, found)
        self._parallel(read, batch, save)

    def _sync_runners(self, r):
        mine = self.db.q("SELECT * FROM runners WHERE repo=? AND state IN ('starting','idle','busy')", (r["full_name"],))
        if not mine:
            return
        listed = {x["name"]: x for x in self._poll_call(self.gh.runners, r["owner"], r["full_name"])}
        # A runner may be withdrawn while GitHub answers (stop_reason set). Only a job it took meanwhile ends that.
        write = """UPDATE runners SET state=CASE WHEN stop_reason!='' AND ?!='busy' THEN 'stopping' ELSE ? END,
                     stop_reason=CASE WHEN ?='busy' THEN '' ELSE stop_reason END, runner_id=?,
                     ever_online=ever_online OR seen_at IS NOT NULL OR ? IS NOT NULL, seen_at=? WHERE name=?"""
        for m in mine:
            g = listed.get(m["name"])
            if g:
                if g.get("status") == "online":
                    st = "busy" if g.get("busy") else "idle"
                    seen = self.now()
                    self.db.x(write, (st, st, st, g["id"], seen, seen, m["name"]))
                else:
                    state = "busy" if g.get("busy") else "starting" if m["state"] == "starting" else "stopping"
                    self.db.x(write, (state, state, state, g["id"], None, None, m["name"]))

    # --- machines -----------------------------------------------------------
    def _worker_executor(self, machine, runner_cfg, *, launching=False):
        from . import live
        executor = executor_for(machine, runner_cfg, self.run)
        if isinstance(executor, Executor):
            executor.docker_binding = live.worker_binding(self.db, machine["name"], launching=launching)
        elif isinstance(executor, outbound.OutboundBackend):
            executor.link = self.outbound
        return executor

    def reconcile_machines(self):
        """Probe workers at the same time and record each as it answers, so a slow one does not delay the others."""
        self._keep_fresh(self._reconcile_pass)
        self._check_offline(health.stored(self.db))  # once per tick: a notification can take seconds

    def _reconcile_pass(self, only, start_by):
        """Probe and record the workers (those named in `only`, when given). Returns {name: (seconds the
        probe took, when it answered)} for the good ones."""
        # Health settings are read once per pass, so a change applies on the next pass without a restart.
        table = health.stored(self.db)
        due, answered = [], {}
        for m in self.db.q("""SELECT * FROM machines m WHERE enabled=1 OR EXISTS (
                SELECT 1 FROM runners r WHERE r.machine=m.name AND r.state!='gone')"""):
            if only is not None and m["name"] not in only:
                continue
            settings = health.values(self.cfg, table, health.parse_override(m["health_override"]))
            static = m["kind"] in ("static-ssh", "manual", kubernetes.KIND)
            reachable = self._machine_in_inventory(m) if static else m["online"]
            if not reachable or m["backoff_until"] > self.now():
                self._heartbeat(m["name"], settings, False, "offline" if not reachable else "backoff")
                continue
            due.append((m, settings, static, m["container_runtime"]))

        def probe_worker(item):
            started = self.now()
            if start_by is not None and started > start_by:
                return None
            probe = self._probe_worker(item[0])
            return self.now() - started, probe

        def record(item, result):
            if result is None:
                return
            took, probe = result
            self._record_probe(*item, probe)
            if not probe["failure"]:
                answered[item[0]["name"]] = (took, probe["checked_at"])
        self._parallel(probe_worker, due, record)
        return answered

    def _check_offline(self, table):
        """Keep one worker-offline alert per always-on worker that has been out of reach for stale_heartbeat_s.

        Only for workers whose connection is reported to CIPool (Tailscale peers and outbound ones): while they are away
        no probe runs, so none can fail and raise machine-down. An opportunistic worker may go away at any time. The time
        counts from when this process first saw the worker away, so a restart, a pause or a return starts it again,
        also when it began and ended between two passes."""
        away = {m["name"]: m for m in self.db.q("""SELECT * FROM machines WHERE enabled=1 AND class='always_on' AND online=0
                                                   AND kind NOT IN ('static-ssh','manual',?)""", (kubernetes.KIND,))
                if worker_tagged(m, self.worker_tags)}
        # last_seen moves only while the worker is connected.
        changed = {name: (m["last_seen"], self.db.one("""SELECT MAX(id) id FROM machine_changes WHERE machine=?
            AND (changes LIKE '%"enabled"%' OR changes LIKE '%"class"%')""", (name,))["id"]) for name, m in away.items()}
        paused = {name for name, (change, _) in self.away_since.items() if name in away and change != changed[name]}
        self.away_since = {name: (changed[name], self.now()) if name in paused
                           else self.away_since.get(name, (changed[name], self.now())) for name in away}
        for alert in self.db.q("SELECT key FROM alerts WHERE kind='worker-offline' AND resolved_at IS NULL"):
            if alert["key"] not in away or alert["key"] in paused:
                self.db.resolve_alert("worker-offline", alert["key"])
        for name, m in away.items():
            settings = health.values(self.cfg, table, health.parse_override(m["health_override"]))
            if self.now() - self.away_since[name][1] < settings["stale_heartbeat_s"]:
                continue
            why = "not connected" if m["kind"] == outbound.KIND else "not reachable through Tailscale"
            if self.db.raise_alert("worker-offline", name, f"{name}: {why}. It takes no jobs until it is back.", self.notify):
                return  # sending can take seconds, and the others may be back since: the next pass reads them again

    def _probe_worker(self, m):
        """Read one worker's runtime, runners and capacity. Returns the readings, or {"failure": reason}."""
        if m["kind"] != kubernetes.KIND and not m["container_runtime"] and self.db.one(
            "SELECT 1 FROM runners WHERE machine=? AND state!='gone'", (m["name"],)
        ):
            m["container_runtime"] = "docker"
        failure = "Worker runtime or SSH probe failed"
        try:
            ex = self._worker_executor(m, self.cfg["runner"])
            ok, detail = ex.ping()
            if not ok:
                if isinstance(ex, Executor) and detail != "Container engine unavailable":
                    failure = detail
                return {"failure": failure}
            present = ex.list()
        except (RuntimeError, ValueError, TimeoutError, OSError):
            return {"failure": failure}
        checked_at = self.now()
        runners_mib, working, tracked = 0, {}, set()

        def runner_memory(names):
            try:
                return ex.runner_memory(names) if names else {}
            except (RuntimeError, ValueError, TimeoutError, OSError):
                return {}  # unmeasured: placement then sets the runners' full limits aside on top of their use
        if isinstance(ex, Executor):
            # Only runners placement still counts: their limits are set aside, so their use may be added back.
            tracked = {r["name"] for r in self.db.q(
                "SELECT name FROM runners WHERE machine=? AND state!='gone'", (m["name"],))} & present
            working = runner_memory(tracked)
        try:
            sample = ex.capacity()
        except (RuntimeError, ValueError, TimeoutError, OSError):
            sample = None
        if sample and working and self.placement_budget:
            # Read on both sides of the host's sample, and the lower one counts: a runner that grew or shrank in between
            # then looks like other use, never like free memory. At most its limit, which is what placement sets aside.
            after = runner_memory(set(working))
            runners_mib = sum(min(mib, after.get(name, 0), self.placement_budget[1]) for name, mib in working.items())
            working = {name: max(mib, after.get(name, 0)) for name, mib in working.items()}
        if m["kind"] == kubernetes.KIND:
            self._audit_pod_identity(m, ex)
            live = self._kubernetes_use(m, ex, present)
            if live is not None:
                working = {name: v["memory_mib"] for name, v in live["runners"].items() if v["memory_mib"] is not None}
        else:
            live = {"runners": {name: {"memory_mib": mib, "cpu": None} for name, mib in working.items()},
                    "node": None, "source": {"pods": "cgroup", "node": ""}, "errors": [],
                    "at": checked_at} if isinstance(ex, Executor) else None
        return {"failure": None, "live": live, "executor": ex, "detail": detail, "present": present, "checked_at": checked_at,
                "sample": sample, "runners_mib": runners_mib, "working": working, "sampled_at": self.now()}

    def _kubernetes_use(self, m, ex, present):
        """Live use of this Kubernetes worker's runner pods and their nodes, from the sources [kubernetes_usage] names,
        or None when it names none. A source that fails adds an error and no figure: never zero."""
        try:
            opts = liveuse.settings(self.cfg, m["name"])
        except ValueError:
            return None
        if not opts["pods"] and not opts["node"]:
            return None
        tracked = {r["name"] for r in self.db.q("SELECT name FROM runners WHERE machine=? AND state!='gone'",
                                                (m["name"],))} & set(present)
        budget = liveuse.Budget()
        prometheus = (liveuse.Prometheus(opts["prometheus_url"], opts["prometheus_token_env"], self.prometheus_opener,
                                         budget) if opts["prometheus_url"] else None)
        out = {"runners": {}, "node": None, "source": {"pods": opts["pods"], "node": opts["node"]}, "errors": [],
               "at": self.now()}
        if opts["pods"] and tracked:
            try:
                read = (ex.pod_usage(tracked, budget) if opts["pods"] == "metrics-server"
                        else prometheus.pods(ex.worker["namespace"], tracked))
                out["runners"] = {name: liveuse.plausible(figures) for name, figures in read.items()}
            except Exception:  # shown only: whatever an outside source answers, it must not stop reaping and dispatch
                out["errors"].append("runner pods could not be read")
        nodes = sorted({ex.pod_nodes[name] for name in tracked if name in ex.pod_nodes})
        if opts["node"] and nodes:
            figures = []
            try:
                for node in nodes:
                    read = (ex.node_usage(node, budget) if opts["node"] == "metrics-server" else prometheus.node(node))
                    figures.append({"name": node, **liveuse.plausible(read)})
            except Exception:  # as above
                out["errors"].append("node could not be read")
            out["node"] = figures or None  # what was read before a failure still counts
        return out

    def _record_probe(self, m, settings, static, previous_runtime, probe):
        failure = probe["failure"]
        self.pod_waits[m["name"]] = {} if failure else getattr(probe["executor"], "wait_reasons", {})
        if failure:
            n = m["fail_count"] + 1
            self.db.x("UPDATE machines SET fail_count=?, detail=?, backoff_until=? WHERE name=?",
                      (n, failure, self.now() + min(300, 15 * 2 ** min(n, 5)), m["name"]))
            if static:
                self.db.x("UPDATE machines SET online=0 WHERE name=?", (m["name"],))
            if n >= int(self.cfg["alert_after_failures"]):
                self.db.raise_alert("machine-down", m["name"], f"{m['name']}: {failure}", self.notify)
            self._heartbeat(m["name"], settings, False, health.PROBE_FAILED)
            return
        ex, detail, present, sample = probe["executor"], probe["detail"], probe["present"], probe["sample"]
        if isinstance(ex, Executor):
            # Explicit engine changes take the same dispatch lock as reconciliation.
            updated = machine_history.mutate(
                self.db, m["name"], "probe-runtime",
                lambda c: c.execute(
                    "UPDATE machines SET container_runtime=? WHERE name=? AND container_runtime=?",
                    (ex.runtime, m["name"], previous_runtime)).rowcount,
                actor="controller", source="controller", ts=self.now())
            if not updated:
                return
        clean_detail = detail if re.fullmatch(r"[A-Za-z0-9_.+|-]{1,100}", detail) else "Docker ready"
        self.db.x("""UPDATE machines SET fail_count=0,backoff_until=0,detail=?,probe_checked_at=?
                     WHERE name=?""", (clean_detail, probe["checked_at"], m["name"]))
        if static:
            self.db.x("UPDATE machines SET online=1,last_seen=? WHERE name=?", (probe["checked_at"], m["name"]))
        self.db.resolve_alert("machine-down", m["name"])
        if sample:
            self.db.x("""UPDATE machines SET cpu_cores=?,cpu_load=?,ram_total_mib=?,ram_available_mib=?,
                         ram_runners_mib=?,capacity_checked_at=? WHERE name=?""",
                      (*sample, probe["runners_mib"], probe["sampled_at"], m["name"]))
        # None once no source is named: the last reading must not stay behind as an old one.
        self.db.x("UPDATE machines SET live_usage=? WHERE name=?",
                  (None if probe["live"] is None else json.dumps(probe["live"]), m["name"]))
        for runner, mib in probe["working"].items():
            # The highest working memory seen while it ran: sampled, so a short peak between samples is missed.
            self.db.x("UPDATE runners SET working_peak_mib=MAX(COALESCE(working_peak_mib,0),?) WHERE name=? AND machine=?",
                      (mib, runner, m["name"]))
        self._heartbeat(m["name"], settings, True, clean_detail, sample)
        fields = clean_detail.split("|")
        if len(fields) >= 3:  # Older probes report two fields; leave the mode unknown for them.
            mode = "rootless" if fields[2] == "rootless" else "rootful"
            self.db.x("UPDATE machines SET docker_mode=? WHERE name=?", (mode, m["name"]))
        if len(fields) >= 2:
            arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(fields[1])
            if arch and arch != m["arch"]:
                machine_history.mutate(
                    self.db, m["name"], "probe-arch",
                    lambda c: c.execute("UPDATE machines SET arch=? WHERE name=?", (arch, m["name"])).rowcount,
                    actor="controller", source="controller", ts=self.now())
        # Finished runners stay in the table as history: load the ones still tracked, and an old row only when the
        # worker lists its name again.
        known = {r["name"]: r for r in self.db.q("SELECT * FROM runners WHERE machine=? AND state!='gone'",
                                                 (m["name"],))}
        for name in present - known.keys():
            old = self.db.one("SELECT * FROM runners WHERE name=? AND machine=?", (name, m["name"]))
            if old:
                known[name] = old
        if isinstance(ex, Executor):
            present = self._audit_container_names(m["name"], present, known)
        for name in present:
            if name not in known:
                self.db.x("""INSERT OR IGNORE INTO runners(name,machine,state,spawned_at)
                             VALUES(?,?,'orphan',?)""", (name, m["name"], self.now()))
            elif known[name]["state"] == "gone":
                self.db.x("UPDATE runners SET state='orphan' WHERE name=?", (name,))
        for name, r in known.items():
            if name in present or r["state"] == "gone":
                continue
            # A short job can finish before any poll sees its runner online, which leaves the row 'starting'.
            grace = self.cfg["spawn_grace_s"] * 2 if r["state"] == "starting" else 20
            if self.now() - r["spawned_at"] <= grace and not self._job_completed(name):
                continue
            next_state = "gone" if r["state"] == "orphan" else "stopping"
            self.db.x("UPDATE runners SET state=? WHERE name=?", (next_state, name))

    def _audit_container_names(self, worker, present, known):
        """Report unexpected cipool-labelled names without adopting them into the runner table."""
        unexpected = {name for name in present - known.keys()
                      if not (name.startswith("cipool-") and NAME_RE.fullmatch(name))}
        if unexpected:
            self.db.raise_alert("unidentified-containers", worker,
                                f"{len(unexpected)} labelled containers have unexpected runner names",
                                self.notify if self.db.is_live() else None)
        else:
            self.db.resolve_alert("unidentified-containers", worker)
        return present - unexpected

    def _audit_pod_identity(self, machine, ex):
        """Alert on pods in a Kubernetes worker's namespace that lack CIPool identity. Reports only; never deletes.

        A failed list leaves any open alert as it is: an API error is not evidence that the pods went away.
        """
        name = machine["name"]
        try:
            if hasattr(ex, "remove_stale_probes"):
                ex.remove_stale_probes(self.now())
        except (RuntimeError, ValueError, TimeoutError, OSError):
            pass  # Best effort; the next audit retries. A held quota only delays a launch.
        try:
            found = ex.unidentified_pods(kubernetes.peer_labels(self.kubernetes_workers, name))
        except (RuntimeError, ValueError, TimeoutError, OSError):
            return
        if found:
            self.db.raise_alert("unidentified-pods", name, f"{name}: {kubernetes.identity_alert(found)}",
                                self.notify)
        else:
            self.db.resolve_alert("unidentified-pods", name)

    def _heartbeat(self, machine, settings, ok, detail, sample=None):
        """Append this pass's probe result for one machine and drop rows past its retention."""
        load, ram = (sample[1], sample[3]) if sample else (None, None)
        self.db.x("""INSERT INTO machine_heartbeats(machine,ts,ok,load1,ram_available_mib,detail)
                     VALUES(?,?,?,?,?,?)""", (machine, self.now(), int(ok), load, ram, detail))
        self.db.x("DELETE FROM machine_heartbeats WHERE machine=? AND ts<?",
                  (machine, self.now() - settings["heartbeat_retention_h"] * 3600))

    # --- dispatcher ---------------------------------------------------------
    def _free_machines(self):
        from . import live
        out = []
        live_now = self.db.is_live()
        for m in self.db.q("""SELECT * FROM machines WHERE enabled=1 AND slots>0 AND online=1
                      AND backoff_until<=? AND probe_checked_at>=?""",
                      (self.now(), self.now() - max(30, self.cfg["loop_interval_s"] * 3))):
            if not worker_tagged(m, self.worker_tags):
                continue  # a discovered peer without a worker tag is not a CIPool worker
            if not supports_runner(m, self.cfg["runner"]):
                continue  # Docker anonymous volumes require Docker. Do not request a JIT config for this worker.
            if live_now and not live.placeable(self.db, m["name"]):
                continue  # held back at a restart or enabled after the approval: waits for its own probe (recheck)
            if m["kind"] == outbound.KIND and not (self.outbound and self.outbound.ready(m["name"])):
                continue  # its runner container is still ending the last job
            m.update(self._commitments(m["name"]))
            m["free"] = m["slots"] - m["active"]
            m["by_size"] = {r["size"]: r["c"] for r in self.db.q(
                """SELECT COALESCE(size,'standard') size, COUNT(*) c FROM runners WHERE machine=? AND state!='gone'
                   GROUP BY COALESCE(size,'standard')""", (m["name"],))}
            m["labels"] = set(machine_labels(m))
            out.append(m)
        return out

    def _standard_size(self):
        """(CPUs, MiB) of a standard runner: placement's budget, else [runner] cpus and memory (0 when unset)."""
        if self.placement_budget:
            return self.placement_budget[0], self.placement_budget[1]
        runner = self.cfg.get("runner") or {}
        try:
            cpus = float(runner.get("cpus") or 0)
        except (TypeError, ValueError):
            cpus = 0.0
        memory = kubernetes.DOCKER_MEMORY_RE.fullmatch(str(runner.get("memory") or ""))
        mib = 0
        if memory:
            mib = int(memory[1]) * {"": 1, "b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[memory[2].lower()] // (1024 ** 2)
        return cpus, mib

    def _size_limits(self, size):
        """(CPUs, MiB) of a runner of this size."""
        if size == "small":
            return float(self.sizes["small_cpus"]), self.sizes["small_memory_mib"]
        return self._standard_size()

    def _job_size(self, job, shared=None):
        """The size a queued job runs at: small only with sizes on, the owner's approval for this job, and a label
        contract under which no other job can take its runner (_small_allowed). Anything else is standard."""
        if not self.sizes["enabled"]:
            return "standard", None
        row = self.db.one("""SELECT size, arch FROM job_sizes WHERE repo=? AND workflow=? AND job=?""",
                          (job["repo"], job.get("workflow") or "", job.get("job_name") or ""))
        if not row or row["size"] != "small" or not self._small_allowed(job, shared):
            return "standard", None
        return "small", row["arch"]

    def _still_small(self, size, for_job, exact):
        """Whether a runner of this size may still serve [repository, workflow, job, architecture] with the label `exact`:
        a small one only while sizes are on, that job is approved small on that architecture, no small-labels alert is
        open, and no other job of the run turned up with its label."""
        if size == "standard" or not for_job:
            return True
        return (self.sizes["enabled"] and not self._labels_alert(for_job[0]) and self.db.one(
            "SELECT 1 FROM job_sizes WHERE repo=? AND workflow=? AND job=? AND arch IS ? AND size='small'",
            tuple(for_job)) is not None
            and self.db.one("SELECT COUNT(*) c FROM jobs WHERE repo=? AND labels=?",
                            (for_job[0], json.dumps([exact])))["c"] < 2)

    def _labels_alert(self, repo):
        """Whether GitHub gave a small runner of this repository other labels than its own, and nobody has resolved it."""
        return self.db.one("SELECT 1 FROM alerts WHERE kind='small-labels' AND key=? AND resolved_at IS NULL",
                           (repo,)) is not None

    def _accepts(self, worker):
        """The worker's rule for sizes; with sizes off every worker takes any job, as before."""
        return worker.get("accepts") if self.sizes["enabled"] else ""

    def _small_allowed(self, job, shared=None):
        """Whether a runner started for this job alone can be taken by no other job (docs/SIZING.md#labels).

        Only a job that asks for nothing but its own label qualifies: its small runner gets only that label, and GitHub
        gives a runner only to a job whose labels it has. Not when another waiting job asks for the same label
        (`shared`), when the job looks like a call of a reusable workflow ("caller / job"), when two jobs of a recorded
        run of this repository ever shared one, or while a small-labels alert for the repository is open."""
        exact = job.get("exact")
        if not exact or job.get("label_set") != {exact} or " / " in (job.get("job_name") or ""):
            return False
        if shared is not None and shared.get((job["repo"], exact), 0) > 1:
            return False
        if self._labels_alert(job["repo"]):
            return False
        # A partial re-run can copy a completed job under a new ID. Ignore a pair only when both
        # records identify the same execution on one of this repository's single-use runners.
        return not self.db.one("""SELECT 1 FROM jobs a JOIN jobs b ON b.repo=a.repo AND b.run_id=a.run_id
                                    AND b.id!=a.id AND b.labels=a.labels
                                  WHERE a.repo=? AND a.workflow IS ? AND a.job_name IS ? AND a.labels LIKE '%cipool-job-%'
                                    AND NOT EXISTS (
                                      SELECT 1 FROM runners r WHERE r.repo=a.repo AND r.name=a.runner_name
                                        AND r.name=b.runner_name AND r.name!=''
                                        AND a.status='completed' AND b.status='completed'
                                        AND a.workflow=b.workflow AND a.job_name=b.job_name
                                        AND a.started_at=b.started_at AND a.completed_at=b.completed_at
                                        AND a.conclusion=b.conclusion)
                                  LIMIT 1""", (job["repo"], job.get("workflow"), job.get("job_name")))

    def _commitments(self, machine):
        """Runner counts on a worker and the CPU and memory they hold, each at its own stored size. A runner recorded
        before sizes were stored counts at today's standard size."""
        cpu, mib = self._standard_size()
        row = self.db.one("""SELECT COUNT(*) active,
                    COALESCE(SUM(CASE WHEN state IN ('starting','idle') THEN 1 ELSE 0 END), 0) pending,
                    COALESCE(SUM(COALESCE(memory_mib, ?)), 0) active_mib,
                    COALESCE(SUM(CASE WHEN state IN ('starting','idle') THEN COALESCE(memory_mib, ?) ELSE 0 END), 0)
                      pending_mib,
                    COALESCE(SUM(COALESCE(cpus, ?)), 0) active_cpu,
                    COALESCE(SUM(CASE WHEN state IN ('starting','idle') THEN COALESCE(cpus, ?) ELSE 0 END), 0)
                      pending_cpu
                    FROM runners WHERE machine=? AND state!='gone'""", (mib, mib, cpu, cpu, machine))
        return dict(row)

    def demand(self):
        need = set(x.lower() for x in self.cfg["fleet_labels"])
        rows = self.db.q("""SELECT j.*, r.priority, r.owner, r.max_slots, r.github_id,
                            COALESCE(j.priority_until>?,0) AS prioritized FROM jobs j JOIN repos r ON r.full_name=j.repo
                            JOIN owners o ON o.login=r.owner
                            WHERE j.status='queued' AND j.is_fork=0 AND r.enabled=1 AND r.private=1
                              AND r.archived=0 AND r.accessible=1 AND r.workflow_verified=1 AND o.enabled=1 AND o.token_ok=1
                              AND r.jobs_checked_at>=? AND j.seen_at>=r.jobs_poll_started_at
                            ORDER BY j.id""",
                         (self.now(), self.now() - max(30, self.cfg["loop_interval_s"] * 3)))
        rules = queue_rules.load(self.db)
        out = []
        for j in rows:
            labels = set(json.loads(j["labels"] or "[]"))
            exact = queue_rules.exact_label(labels, j["run_id"])
            # The own-label contract: the job asks only for its own label, so only a runner started for it fits.
            if need <= labels or (exact is not None and labels == {exact}):
                j["label_set"] = labels
                j["exact"] = exact
                out.append(queue_rules.resolve(j, rules))
        return sorted(out, key=queue_rules.order)

    def prioritize(self, job_id, enabled):
        if not any(job["id"] == job_id for job in self.demand()):
            return "Only fresh, eligible pool requests can be prioritized"
        changed = self.db.x("""UPDATE jobs SET priority_until=? WHERE id=? AND status='queued'""",
                            (self.now() + 3600 if enabled else None, job_id))
        return None if changed else "The job is no longer queued"

    def set_queue_rule(self, scope, target, branch="", *, prioritized=None, mode=None, machine=None):
        """Store one choice for a profile, repository, branch or job (see queue_rules). Raises ValueError with the reason.

        Pass prioritized (bool), or mode ("any", "prefer" or "only") with the machine for the last two. Undoing a
        choice is always allowed, also for a target that has left the inventory."""
        if scope not in queue_rules.SCOPES:
            raise ValueError("Choose a profile, repository, branch or job.")
        if (prioritized is None) == (mode is None):
            raise ValueError("Change either the priority or the worker.")
        if mode is not None and mode not in queue_rules.MODES:
            raise ValueError("Choose any, prefer or only.")
        if scope == "job":
            if type(target) is not int:
                raise ValueError("Expected a job ID.")
            if prioritized is not None:
                error = self.prioritize(target, prioritized)
                if error:
                    raise ValueError(error)
                return
        elif not isinstance(target, str) or not target:
            raise ValueError("Expected a profile or repository name.")
        if (scope == "branch") != bool(branch) or not isinstance(branch, str) or len(branch) > 255:
            raise ValueError("Expected a branch name for a branch only.")
        if prioritized or mode in ("prefer", "only"):
            known = {
                "job": lambda: any(j["id"] == target for j in self.demand()),
                "owner": lambda: self.db.one("SELECT 1 FROM owners WHERE login=?", (target,)),
                "repo": lambda: self.db.one("SELECT 1 FROM repos WHERE full_name=?", (target,)),
                "branch": lambda: self.db.one("SELECT 1 FROM jobs WHERE repo=? AND head_branch=?", (target, branch)),
            }[scope]()
            if not known:
                raise ValueError("Only fresh, eligible pool requests can be placed." if scope == "job"
                                 else f"CIPool does not know this {'profile' if scope == 'owner' else scope}.")
        if prioritized is not None:
            machine = ""
            columns, values = ("prioritized",), (int(prioritized),)
        else:
            if mode == "any":
                machine = ""
            elif not isinstance(machine, str) or not self.db.one("SELECT 1 FROM machines WHERE name=?", (machine,)):
                raise ValueError("Choose a registered worker.")
            else:
                self._refuse_untagged(machine)
            columns, values = ("machine", "machine_mode"), (machine, "" if mode == "any" else mode)
        # The worker is checked again in the write: one removed or untagged since then would leave its jobs waiting for it.
        chosen = machine or None
        guard, guard_args = worker_tag_guard(self.worker_tags)
        saved, *_ = self.db.atomic([
            (f"""INSERT INTO queue_rules(scope,target,branch,updated_at,{",".join(columns)})
                 SELECT ?,?,?,?,{",".join("?" * len(columns))}
                 WHERE ? IS NULL OR EXISTS(SELECT 1 FROM machines WHERE name=?{guard}) ON CONFLICT(scope,target,branch) DO UPDATE SET
                 updated_at=excluded.updated_at,{",".join(f"{c}=excluded.{c}" for c in columns)}""",
             (scope, str(target), branch, self.now(), *values, chosen, chosen, *guard_args)),
            ("DELETE FROM queue_rules WHERE prioritized=0 AND machine=''", ()),
            ("""DELETE FROM queue_rules WHERE scope='job'
                AND target NOT IN (SELECT CAST(id AS TEXT) FROM jobs WHERE status='queued')""", ()),
        ])
        if not saved:
            self._refuse_untagged(machine)
            raise ValueError("Choose a registered worker.")

    def _place(self, machines, job, size="standard", arch=None):
        """The worker for a queued job: the operator's choice first, then any compatible one unless it is the only one."""
        labels, repo, choice = job["label_set"] - {job["exact"]}, job["repo"], job["placement"]
        if size != "standard":
            # A small job's own label is all it asks for; the worker must match the architecture it was measured on.
            labels = set()
            machines = [m for m in machines if m["kind"] != outbound.KIND and arch and m.get("arch") == arch]
        if choice:
            name = choice["machine"]
            m, reason = self._choose_machine([m for m in machines if m["name"] == name], labels, repo, size)
            if m is not None:
                return m, ""
            if choice["mode"] == "only":
                return None, f"Waiting for {name} only. {reason}"
        return self._choose_machine(machines, labels, repo, size)

    @staticmethod
    def _cover(demand, runners_by_repo):
        """{job ID: the starting or idle runner that can take it}. Jobs left out still need a runner.

        Jobs that insist on a worker choose first and only among its runners, so no other job counts on those. A runner
        started for another waiting job's own label is left to that job. A job with its own label is covered by its
        runner wherever that is, because GitHub gives it to no other job. A label that several waiting jobs share (one
        reusable workflow called twice in a run) gives no such guarantee."""
        reserved = Counter((j["repo"], j["exact"]) for j in demand if j["exact"])
        covered = {}

        def insists(job):
            return bool(job["placement"]) and job["placement"]["mode"] == "only" and reserved[job["repo"], job["exact"]] != 1

        for job in sorted(demand, key=lambda j: not insists(j)):  # stable: dispatch order within each half
            runners, choice = runners_by_repo.get(job["repo"], []), job["placement"]
            usable = []
            for runner in runners:
                labels = set(json.loads(runner["labels"] or "[]"))
                if (job["label_set"] <= labels and (job["exact"] or not any((job["repo"], label) in reserved for label in labels))
                        and (not insists(job) or runner["machine"] == choice["machine"])):
                    usable.append(runner)
            if usable:
                covered[job["id"]] = min(usable, key=lambda r: bool(choice) and r["machine"] != choice["machine"])
                runners.remove(covered[job["id"]])
        return covered

    def _choose_machine(self, machines, labels, repo, size="standard"):
        compatible = [m for m in machines if labels <= m["labels"]]
        if not compatible:
            return None, "No compatible machine is ready"
        compatible = [m for m in compatible if machine_allows(m, repo)]
        if not compatible:
            return None, "No compatible machine allows this repository"
        available = [m for m in compatible if m["free"] > 0]
        if not available:
            return None, "No free slot on a compatible machine"
        available = [m for m in available if sizes.admits(self._accepts(m), m.get("by_size", {}), size)]
        if not available:
            return None, f"No compatible worker takes another {size} job now"
        budget = self.placement_budget
        if budget is None:
            return min(available, key=lambda m: (m["class"] != "always_on", -m["free"], m["name"])), ""

        # Backends that cannot measure headroom (Kubernetes: the cluster scheduler places the pod) rely on slots.
        eligible = [(m["class"] != "always_on", -1.0, m["name"], m) for m in available if not measures_headroom(m)]
        current = [m for m in available if measures_headroom(m) and m["capacity_checked_at"] is not None
                   and self.now() - m["capacity_checked_at"] <= max(30, self.cfg["loop_interval_s"] * 3)]
        if not current and not eligible:
            return None, "Waiting for fresh CPU and memory readings"
        for m in current:
            cpu_free, memory_free = capacity.headroom(m, budget)
            cpu, memory = self._size_limits(size)
            if cpu_free >= cpu and memory_free >= memory:
                fit = min(cpu_free / cpu, memory_free / memory)
                eligible.append((m["class"] != "always_on", -fit, m["name"], m))
        if not eligible:
            return None, "No compatible machine has enough CPU and memory"
        return min(eligible, key=lambda item: item[:3])[3], ""

    def dispatch(self, apply=False, can_apply=None):
        for name in sorted(self._never_launched_retry):
            self._mark_never_launched_or_retry(name)
        machines = self._free_machines()
        covered = {}
        for r in self.db.q("""SELECT r.*, m.allowed FROM runners r JOIN machines m ON m.name=r.machine
                WHERE (r.state='starting' OR (r.state='idle' AND r.seen_at IS NOT NULL))
                  AND m.enabled=1 AND m.online=1 AND m.backoff_until<=?
                  AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.runner_name=r.name AND j.repo=r.repo
                                  AND j.status='completed')""", (self.now(),)):
            if machine_allows(r, r["repo"]):
                covered.setdefault(r["repo"], []).append(r)
        # A failed or ambiguous launch remains reserved across workers until reap confirms its state. A runner that
        # GitHub already assigned a job to is not an unresolved launch: completion clears its timestamps, but it
        # cannot take another job. Its worker slot stays reserved for cleanup without covering new demand. A row that
        # never reached the executor cannot produce a runner, so it keeps its slot but covers nothing.
        # Only a launch whose window is still open, or whose client is still running, can still produce a runner. The
        # window ends at its durable launch_until, or one settle period after the spawn when none was recorded. After
        # it, an unreachable runner with no live client must not keep queued demand covered, or dispatch waits on a
        # worker that will never take the job.
        # Pending launches are sampled before queued exits are persisted and the windows read: a client that exits after
        # this sample opens its window from its exit, which this pass might not read, so the sample keeps it covered.
        # A row whose GitHub registration cleanup has deleted (runner_id cleared; every launch that reached the executor
        # recorded one first) can no longer take a job: it keeps its window and slot for a late container, but covers
        # nothing.
        pending = pending_launch_names()
        self._absorb_launch_exits()
        for r in self.db.q("""SELECT r.*, m.allowed, COALESCE(r.launch_until, r.spawned_at + ?) > ? AS window_open
                              FROM runners r JOIN machines m ON m.name=r.machine
                              WHERE r.state='stopping' AND r.stop_reason='' -- a withdrawn small runner covers nothing
                                AND r.job_started_at IS NULL AND r.deadline_at IS NULL
                                AND r.never_launched=0 AND r.launch_outcome != ? AND r.runner_id IS NOT NULL
                                AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.repo=r.repo AND j.runner_name=r.name)""",
                           (self._launch_settle_s(), self.now(), LAUNCH_FAILED)):
            # A recorded client that has ended with no exit persisted (another controller's) is reconciled as
            # _client_elsewhere does: its window opens from now, so the job stays covered until that window ends.
            if (r["window_open"] or r["name"] in pending or launch_pending(r["name"])
                    or (r["launch_client_pid"] and launch_client_alive(r["launch_client_pid"], r["launch_client_start"]))
                    or (r["launch_client_pid"] and (self._client_elsewhere(r["name"]) or self._launch_settling(r["name"])))):
                covered.setdefault(r["repo"], []).append(r)
        active_by_repo = {r["repo"]: r["c"] for r in self.db.q(
            # A runner whose registration is gone can take no job of its repository: only its worker still counts it.
            "SELECT repo, COUNT(*) c FROM runners WHERE state!='gone' AND stop_reason!=? GROUP BY repo", (DEREGISTERED,))}
        plan = []
        demand = self.demand()
        covering = self._cover(demand, covered)
        shared = Counter((j["repo"], j["exact"]) for j in demand if j["exact"])
        for j in fair_order(demand, active_by_repo):
            repo = j["repo"]
            item = {"job_id": j["id"], "repo": repo, "job": j["job_name"], "priority": j["priority"], "action": "", "machine": "", "reason": ""}
            if self._small_runner_stopping(j):
                item.update(action="wait", reason="the small runner started for it is being removed; it can start "
                                                  "standard once that is confirmed")
            elif j["id"] in covering:
                item.update(action="covered", machine=covering[j["id"]]["machine"], reason="a runner for this repo is already starting, stopping, or idle")
            elif j["max_slots"] and active_by_repo.get(repo, 0) >= j["max_slots"]:
                item.update(action="wait", reason=f"repo cap of {j['max_slots']} slots reached")
            else:
                size, arch = self._job_size(j, shared)
                m, reason = self._place(machines, j, size, arch)
                if size != "standard" and m is None:
                    # Small found no worker: standard may, and is always safe.
                    size, arch = "standard", None
                    m, reason = self._place(machines, j)
                if m is None:
                    item.update(action="wait", reason=reason)
                else:
                    item.update(action="spawn", machine=m["name"], reason="compatible capacity", size=size)
                    m["free"] -= 1
                    m["active"] += 1
                    m["pending"] += 1
                    limits = self._size_limits(size)
                    for key, value in (("active_cpu", limits[0]), ("pending_cpu", limits[0]),
                                       ("active_mib", limits[1]), ("pending_mib", limits[1])):
                        m[key] = m.get(key, 0) + value
                    m.setdefault("by_size", {})[size] = m.get("by_size", {}).get(size, 0) + 1
                    active_by_repo[repo] = active_by_repo.get(repo, 0) + 1
                    if apply and (can_apply is None or can_apply()):
                        try:
                            if self._spawn(m, j["owner"], repo, can_apply, j["github_id"], j["exact"], size,
                                           for_job=[repo, j.get("workflow") or "", j.get("job_name") or "", arch]):
                                self.db.resolve_alert("spawn-failed", m["name"])
                                self.db.resolve_alert("spawn-failed", repo)  # raised below for a GitHub error
                                item["launched"] = True  # GitHub lists the job as queued until this runner takes it
                            else:
                                item.update(action="wait", reason="admission changed before runner launch")
                        except RateLimited:
                            item.update(action="wait", reason="waiting for the GitHub rate limit to allow it")
                        except GHError as e:
                            item.update(action="failed", reason=f"repo or registration check failed (HTTP {e.status})")
                            self.db.raise_alert("spawn-failed", repo, item["reason"], self.notify)
                        except _LaunchFailureQueued as e:
                            # Recorded, with its penalty, from the launch-failure queue on the next pass.
                            item.update(action="failed", reason=str(e))
                            m["free"] = 0
                        except (RuntimeError, ValueError, TimeoutError, OSError) as e:
                            item.update(action="failed", reason="runner launch failed")
                            m["free"] = 0
                            # The penalty and the alert claim commit together.
                            self._penalize(m["name"], isinstance(e, LaunchRefused))
            plan.append(item)
        self.last_plan = plan
        self.planned = (plan, apply, self.now())
        return plan

    def _spawn(self, m, owner, repo, can_apply=None, github_id=None, exact=None, size="standard", for_job=None):
        validate_runner_config(self.cfg["runner"])
        self.gh.require_private_repo(owner, repo, github_id)

        def repo_admitted():
            return ((can_apply is None or can_apply())
                    and self.db.one("""SELECT 1 FROM repos r JOIN owners o ON o.login=r.owner
                        WHERE r.full_name=? AND r.owner=? AND r.github_id IS ? AND r.enabled=1
                          AND r.private=1 AND r.archived=0 AND r.accessible=1 AND r.workflow_verified=1
                          AND o.enabled=1 AND o.token_ok=1""", (repo, owner, github_id)) is not None)

        def worker_placeable():
            # An approval committed while this dispatch ran may have held the worker back: check again at each gate.
            from . import live
            return not self.db.is_live() or live.placeable(self.db, m["name"])

        def withdrawn():
            # The owner may move the job back to standard at any moment before the start, while GitHub answers included.
            return (not self._still_small(size, for_job, exact)
                    or self.db.one("SELECT 1 FROM runners WHERE name=? AND stop_reason!=''", (name,)) is not None)

        def can_start_reserved_runner():
            # The current row, not the dispatch snapshot: a refresh that removed the worker tag meanwhile also refuses.
            worker = self.db.one("""SELECT * FROM machines m WHERE name=? AND enabled=1 AND slots>=(
                SELECT COUNT(*) FROM runners WHERE machine=m.name AND state!='gone'
            )""", (m["name"],))
            return bool(worker and supports_runner(worker, self.cfg["runner"])
                        and worker_tagged(worker, self.worker_tags) and machine_allows(worker, repo)
                        and repo_admitted() and worker_placeable() and not withdrawn())

        if not repo_admitted() or not worker_placeable() or not self._still_small(size, for_job, exact):
            return False
        current = self.db.one("SELECT * FROM machines WHERE name=?", (m["name"],))
        if (not current or not supports_runner(current, self.cfg["runner"])
                or not worker_tagged(current, self.worker_tags) or not machine_allows(current, repo)):
            return False
        name = re.sub(r"[^a-z0-9-]", "", f"cipool-{m['name'].lower()}")[:40] + "-" + secrets.token_hex(8)
        # A small runner carries only its job's own label, so no other job can take it. A standard one keeps the shared
        # labels as before.
        labels = [exact] if size != "standard" else machine_labels(m) + ([exact] if exact else [])
        if size != "standard" and not exact:
            return False
        limits = self._size_limits(size)
        # The worker's rule for this size, checked in the same statement as the slot so that two placements cannot
        # both take its last place. None: any size.
        rule = sizes.caps(self._accepts(current))
        cap = (rule or {}).get(size)
        if rule is not None and cap is None:
            return False
        reserved = self.db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,labels,size,cpus,memory_mib,for_job)
            SELECT ?,name,?,'starting',?,?,?,?,?,? FROM machines
            WHERE name=? AND enabled=1 AND slots>(
                SELECT COUNT(*) FROM runners WHERE machine=machines.name AND state!='gone'
            ) AND (? IS NULL OR ?>(
                SELECT COUNT(*) FROM runners WHERE machine=machines.name AND state!='gone'
                  AND COALESCE(size,'standard')=?
            ))""",
                             (name, repo, self.now(), json.dumps(labels), size, limits[0] or None, limits[1] or None,
                              json.dumps(for_job) if size != "standard" and for_job else None,
                              m["name"], cap, cap, size))
        if reserved:
            # Durable launch marker, written before any GitHub or runtime call so another process sees it.
            self._extend_launch_window(name)
        if not reserved:
            return False
        attempted = False
        gate_closed = []  # set when a database error before the gate opened kept the client from starting anything
        try:
            if size == "standard":
                jit, rid = self.gh.jit_config(owner, repo, name, labels, allow=can_start_reserved_runner)
                registered = labels
            else:  # a small runner needs GitHub's own list of its labels
                jit, rid, registered = self.gh.jit_config_with_labels(owner, repo, name, labels,
                                                                      allow=can_start_reserved_runner)
            self.db.x("UPDATE runners SET runner_id=? WHERE name=?", (rid, name))
            if size != "standard" and registered != labels:
                # GitHub gave the runner other labels than its own (or did not say): another job could take it. Start
                # nothing; cleanup deletes the registration. The repository runs standard until the alert is resolved.
                self._mark_never_launched(name)
                self.db.raise_alert("small-labels", repo,
                                    f"GitHub registered a small runner with labels {sorted(registered or [])}, not only "
                                    "its job's own label. Its jobs run standard until you resolve this alert.",
                                    self.notify)
                return False
            runner_cfg = capacity.dispatch_runner(self.cfg["runner"], self.placement_budget if size == "standard"
                                                  else self._size_limits(size))
            self.db.x("UPDATE runners SET max_job_seconds=? WHERE name=?",
                      (runner_cfg.get("max_job_seconds", MAX_JOB_SECONDS), name))
            if not can_start_reserved_runner():
                # The executor is never called: keep the slot for cleanup, but this row cannot produce a runner.
                self._mark_never_launched(name)
                return False
            executor = self._worker_executor(m, runner_cfg, launching=True)
            if isinstance(executor, Executor):
                # The worker-side watchdog watches for a late container as long as the controller's launch window.
                executor.late_create_s = self._launch_settle_s()
            self._extend_launch_window(name)
            attempted = True
            def record_then_recheck(open_gate):
                # The client's identity is committed before it may start a create: a controller that stops before that
                # commit closes the client's stdin and the client exits without starting anything. Drain or a lost
                # admission during that write leaves the gate closed the same way.
                try:
                    self._record_launch_client(name)
                    admitted = not self.draining.is_set() and can_start_reserved_runner()
                except sqlite3.Error:
                    gate_closed.append(True)
                    raise
                # Drain is checked once more and the gate opened under the lock begin_drain takes. Passing this check
                # admits the launch; a drain that starts later lets the in-flight gate operation finish.
                with self._gate_lock:
                    if not admitted or self.draining.is_set():
                        raise _AdmissionWithdrawn()
                    open_gate()

            def client_exited(reaped=False, refused=False):
                # A clean exit (code 0), or a client attached_launch reaped after a launch error: either way only its
                # time is recorded here.
                self.launch_failures.put((name, m["name"], CLIENT_REAPED if reaped else 0, self.now(), refused))
                if not reaped:
                    self.runner_exited.set()

            def measured(output):
                figures = measure.parse(output)
                if figures:
                    self._measurements.append({"runner": name, "repo": repo, "machine": m["name"],
                                               "arch": m["arch"] or "", "workspace": executor.workspace(),
                                               "ended_at": self.now(), **figures})

            # Each exit event carries the client's exit time, which anchors the controller's launch window. A failure
            # also says whether the launch's own preflight refused before starting anything; a clean exit (code 0) is
            # reported only for its time and is not a failure.
            executor.start(name, repo, jit,
                           on_failure=lambda code, refused=False: self.launch_failures.put(
                               (name, m["name"], code, self.now(), refused)),
                           on_spawn=record_then_recheck, on_exit=client_exited, on_output=measured)
            # The local client exiting does not prove the remote launch finished: keep the reservation for
            # a bounded window and let cleanup confirm absence on a later runtime read. A client that has already
            # exited queued its exit first, and that exit opens the window from its own time; extending from now
            # would hold it open past the exit-based expiry the worker watchdog uses. The monitor queues the exit before
            # it releases the pending mark, so the queue is read after the mark: an exit already queued means the mark
            # was stale, and the exit sets the window. The renewal itself runs under the client's reap lock and only
            # while the client has not exited, so a client that exits after that check is reaped, and its exit dated,
            # after the renewal: the exit's own window is never earlier than this one.
            if launch_pending(name) and not self._exit_queued(name):
                while_client_running(name, lambda: self._extend_launch_window(name))
            return True
        except WriteRefused:
            # GitHub did not receive the registration request. Release the unused slot.
            self.db.x("DELETE FROM runners WHERE name=?", (name,))
            return False
        except _AdmissionWithdrawn:
            # The gate stayed closed, so the client started nothing: keep the slot for cleanup, penalize nobody. A
            # database error in the mark propagates, and the next dispatch retries the mark.
            self._mark_never_launched_or_retry(name)
            return False
        except sqlite3.Error:
            if gate_closed:
                # The same holds for a database error before the gate opened. If the database is still unavailable,
                # the mark is retried by the next dispatch, so the row does not cover a job it cannot run.
                try:
                    self._mark_never_launched_or_retry(name)
                except sqlite3.Error:
                    pass
            raise
        except (GHError, RuntimeError, ValueError, TimeoutError, OSError) as error:
            if attempted:
                # The executor was called, so a pod or container may exist even though its client failed at once. The
                # failure is queued like a later client exit: the tick records it on the next pass, before dispatch,
                # where a refusal (definitive: nothing started) commits LAUNCH_FAILED, the worker's penalty and its
                # alert claim in one retryable transaction, and any other failure is held while the runtime still lists
                # the runner. Dispatch does not penalize the worker for it. It is queued before the writes below, so a
                # database error in them cannot lose it: its handling opens the window from the failure and records the outcome.
                failed_at = self.now()
                self.launch_failures.put((name, m["name"], None, failed_at, isinstance(error, LaunchRefused)))
                self.db.x("UPDATE runners SET state='stopping' WHERE name=?", (name,))
                # Never earlier than a window the client's own exit (reported when it was reaped) may already have set.
                self.db.x("""UPDATE runners SET launch_until=MAX(COALESCE(launch_until, 0), ?)
                             WHERE name=? AND never_launched=0""", (failed_at + self._launch_settle_s(), name))
                raise _LaunchFailureQueued(NO_BOUND_MESSAGE if isinstance(error, LaunchRefused)
                                           else "runner launch failed") from error
            else:
                self._mark_never_launched(name)
            raise

    def _record_measurements(self):
        """Store what finished runners reported. An entry leaves the queue only once written, so a database error
        retries it on the next tick. A runner that reported nothing gets no row: missing, never zero."""
        while self._measurements:
            row = self._measurements[0]
            self.db.x(f"INSERT OR REPLACE INTO runner_measurements({','.join(row)}) VALUES({','.join('?' * len(row))})",
                      tuple(row.values()))
            self._measurements.popleft()

    def _set_launch_outcome(self, name, outcome):
        self.db.x(*self._launch_outcome_write(name, outcome))

    @staticmethod
    def _launch_outcome_write(name, outcome):
        if outcome == LAUNCH_FAILED:
            # Nothing was started, so nothing can still be created: close the launch window, and the next cleanup
            # pass deregisters the runner and releases its slot.
            return "UPDATE runners SET launch_outcome=?, launch_until=NULL WHERE name=?", (outcome, name)
        return "UPDATE runners SET launch_outcome=? WHERE name=?", (outcome, name)

    def _launch_outcome(self, name):
        row = self.db.one("SELECT launch_outcome FROM runners WHERE name=?", (name,))
        return row["launch_outcome"] if row else ""

    def _mark_never_launched(self, name):
        self.db.x("UPDATE runners SET state='stopping', never_launched=1, launch_until=NULL WHERE name=?", (name,))

    def _mark_never_launched_or_retry(self, name):
        """Mark a launch whose gate stayed closed never launched. The name is queued for the next dispatch first and
        leaves the queue only once the mark is written, so a database error here cannot leave the row covering a job."""
        self._never_launched_retry.add(name)
        self._mark_never_launched(name)
        self._never_launched_retry.discard(name)

    def reap(self, apply=False, can_apply=None):
        """Retry cleanup while keeping the slot reserved until both sides are confirmed."""
        if not apply:
            return
        waiting = {}
        for j in self.demand():
            waiting.setdefault(j["repo"], []).append(j["label_set"])
        rows = self.db.q("""SELECT r.*, m.allowed, m.enabled AS worker_enabled FROM runners r LEFT JOIN machines m ON m.name=r.machine
                            WHERE r.state IN ('starting','idle','busy','stopping')""")
        for r in rows:
            if can_apply is not None and not can_apply():
                return
            age = self.now() - r["spawned_at"]
            expired = r["deadline_at"] is not None and self.now() >= r["deadline_at"]
            never_seen = not r["seen_at"] and age > self.cfg["spawn_grace_s"] * 2
            # A runner started for one job's own label may outlive that job. Other queued jobs keep it only if it fits them.
            idle_out = (r["state"] == "idle" and age > self.cfg["idle_timeout_s"]
                        and not any(labels <= set(json.loads(r["labels"] or "[]")) for labels in waiting.get(r["repo"], [])))
            # Drain unassigned runners even with queued demand. Cleanup rechecks GitHub
            # and preserves a runner that picked up a job since reconciliation.
            revoked = (r["state"] in ("starting", "idle") and
                       (r["worker_enabled"] == 0 or (r["allowed"] is not None and not machine_allows(r, r["repo"]))))
            if r["state"] != "stopping" and not (expired or never_seen or idle_out or revoked):
                continue
            m = self.db.one("SELECT * FROM machines WHERE name=?", (r["machine"],))
            # An outbound worker's leases are kept here, so cleanup does not need it to be connected.
            if not m or not (m["online"] or m["kind"] == outbound.KIND and self.outbound):
                if expired:
                    self.db.x("UPDATE runners SET state='stopping' WHERE name=?", (r["name"],))
                    self.db.raise_alert("job-deadline", r["name"],
                                        "maximum job lifetime expired; worker is unreachable, so container cleanup is unconfirmed; restore worker access and retry cleanup",
                                        self.notify)
                self._deregister_withdrawn(r, can_apply)
                continue
            try:
                cleaned = self._cleanup_runner(r, m, force=expired, can_apply=can_apply,
                                               reconcile_runtime=r["state"] == "stopping")
                if cleaned:
                    # Confirmed removal clears the alert even when the job finished before access returned.
                    self.db.resolve_alert("job-deadline", r["name"])
                elif expired:
                    self.db.raise_alert("job-deadline", r["name"],
                                        "maximum job lifetime expired; cleanup was not confirmed; keep the slot reserved and retry when worker and GitHub access are available",
                                        self.notify)
            except (GHError, RuntimeError, ValueError, TimeoutError, OSError):
                if expired:
                    self.db.raise_alert("job-deadline", r["name"],
                                        "maximum job lifetime expired; cleanup could not be confirmed; restore worker and GitHub access, then retry cleanup",
                                        self.notify)
                else:
                    self.db.raise_alert("cleanup-failed", r["name"], "runner cleanup needs retry", self.notify)
                    # Tailscale may show a worker online whose SSH or Docker is down: that must not hold the job either.
                    current = self.db.one("SELECT * FROM runners WHERE name=?", (r["name"],))
                    if current:
                        self._deregister_withdrawn(current, can_apply)

    def _absorb_launch_exits(self):
        """Take client-exit events off the queue and persist each fresh exit's launch window at once.

        The window runs from the exit itself, whatever the runtime shows and even if it cannot be read, so cleanup never
        acts on a window that an exit has already extended. A refusal extends nothing. Intentional exits extend
        only a withdrawn runner's window if it was never seen online. _record_delayed_launch_failures handles the rest.

        An event moves on only after its write succeeds; after a database error it stays first in line and the next
        drain (every tick, and every cleanup check) retries it."""
        while True:
            try:
                self._unpersisted_exits.append(self.launch_failures.get_nowait())
            except queue.Empty:
                break
        while self._unpersisted_exits:
            event = self._unpersisted_exits[0]
            runner, machine = event[:2]
            failed_at = event[3] if len(event) > 3 and event[3] is not None else self.now()
            # A clean exit (code 0) opens the window from its own time too; only the failure handling below skips it.
            # Whether this controller caused the exit is read now, before reap can run: once cleanup confirms removal
            # it drops the intentional mark, and the exit must keep the classification it had when it was reported.
            # An exit is marked intentional only while its client is still running, so the mark cannot appear later.
            intentional = (runner, machine) in self.intentional_stops
            refused = len(event) > 4 and event[4]
            # A withdrawn runner never seen online may still have a create request in flight when its client is
            # stopped on purpose; its exit opens the window from the exit. Other intentional exits and refusals
            # extend nothing.
            withdrawn_never_seen = False
            if intentional and not refused:
                row = self.db.one("SELECT stop_reason, seen_at, ever_online FROM runners WHERE name=? AND machine=?",
                                  (runner, machine))
                withdrawn_never_seen = bool(row and row["stop_reason"] and row["seen_at"] is None
                                                and not row["ever_online"])
            extend = not refused and (not intentional or withdrawn_never_seen)
            # A synchronous launch error (no exit code) does not prove the client exited: after the gate opened it may
            # only have been sent SIGTERM, with its reap left to a thread. Its recorded PID stays until that client is
            # reaped. attached_launch then queues a CLIENT_REAPED event, dated from the exit, before it releases the
            # pending mark, and that event opens the window from the exit and clears the record.
            unconfirmed = len(event) > 2 and event[2] is None and launch_pending(runner)
            self._persist_client_exit(runner, machine, failed_at, extend, clear_client=not unconfirmed)
            self._exit_events.append((self._unpersisted_exits.pop(0), intentional))

    def _exit_queued(self, name):
        """True when a client exit for `name` has been queued and not yet handled. Drains the queue first."""
        self._absorb_launch_exits()
        return any(event[0] == name for event in (*self._unpersisted_exits, *(e for e, _ in self._exit_events)))

    def _record_delayed_launch_failures(self):
        """Record asynchronous client failures on the tick thread with fixed, sanitized diagnostics.

        A failure reported while the runtime still lists the runner is held as LAUNCH_FAILURE_PENDING and recorded
        once, on a later tick, when the runtime confirms the runner absent without it having taken a job. A second
        client failure is not needed to release the slot.

        Each worker's runtime is read at most once per pass and the result shared by every runner on it, so an
        unreachable worker costs one bounded read per tick, not one per runner. Every queued event is taken off the
        queue before the first read, so no listing used for a failure predates it."""
        self._absorb_launch_exits()
        reads = {}
        # Each event leaves the list only after its handler has finished. A database error leaves it, and every event
        # behind it, for the next pass; the handler's final writes commit together, so a retry never counts it twice.
        while self._exit_events:
            event, intentional = self._exit_events[0]
            runner, machine = event[:2]
            refused = len(event) > 4 and bool(event[4])
            if len(event) > 2 and event[2] == CLIENT_REAPED:
                # attached_launch reaped the client after a launch error: dispatch queued that error separately, and it
                # is classified once, there. This event only dated the exit, which _absorb_launch_exits persisted.
                pass
            elif len(event) > 2 and event[2] == 0:
                # A clean exit is not a failed launch. Its window and client record were persisted above.
                self.intentional_stops.discard((runner, machine))
            elif intentional or (runner, machine) in self.intentional_stops:
                # The runner was stopped on purpose and stays reserved for deregistration retries. The worker
                # launched and stopped it successfully, so it is not penalized for the client's exit.
                self.intentional_stops.discard((runner, machine))
            else:
                # Cleanup did not cause this exit: it was not marked intentional when it was reported. A synchronous
                # failure from executor.start (queued with no exit code) happened inside dispatch, before any cleanup.
                self._launch_failure(runner, machine, refused=refused, reads=reads)
            self._exit_events.pop(0)
        for row in self.db.q("SELECT name, machine FROM runners WHERE launch_outcome=?", (LAUNCH_FAILURE_PENDING,)):
            self._launch_failure(row["name"], row["machine"], pending=True, reads=reads)

    def _launch_failure(self, runner, machine, refused=False, pending=False, reads=None):
        """Handle one client failure (`pending`: a held one, re-checked on a later tick). A fresh failure reaches here
        only when this controller did not cause the exit (see _record_delayed_launch_failures).

        Its launch window was already persisted from the client's exit by _absorb_launch_exits.
        reads: per-pass cache of runtime listings, by worker."""
        row = self.db.one("""SELECT state, job_started_at, seen_at, launch_outcome, repo FROM runners
                             WHERE name=? AND machine=?""", (runner, machine))
        if row and row["launch_outcome"] == LAUNCH_FAILED:
            return  # already recorded once
        if not pending and row and row["launch_outcome"] == LAUNCH_FAILURE_PENDING:
            # A fresh client failure for this runner supersedes the held one. Clearing the held mark here stops the held
            # re-check later in the same tick from counting the same launch a second time.
            self._set_launch_outcome(runner, "")
        assigned = row is not None and self.db.one("SELECT 1 FROM jobs WHERE runner_name=? AND repo=?",
                                                   (runner, row["repo"])) is not None
        if pending and row and (row["job_started_at"] is not None or row["state"] == "busy" or assigned):
            # The runner took a job after all (including one that has already completed): not a failed launch.
            # Registration alone is not enough: a runner can come online idle and vanish without taking a job.
            self._set_launch_outcome(runner, "")
            return
        if pending and row and row["state"] == "gone":
            # Cleanup confirmed the runner absent before this tick re-checked it: record the held failure now, unless
            # the runner took a job after the failure was recorded (the jobs table keeps that assignment).
            if assigned:
                self._set_launch_outcome(runner, "")
                return
            # The outcome and the worker's penalty commit together, so a failed write leaves the held mark for a retry.
            self._penalize(machine, refused, writes=[self._launch_outcome_write(runner, LAUNCH_FAILED)])
            return
        if row and row["state"] == "gone":
            if refused or (row["job_started_at"] is None and not assigned):
                # The client failed on its own (an exit cleanup caused was classified intentional when it was reported)
                # and the runner never took a job: record it and back the worker off even though cleanup (a reap whose
                # window expired first) has already released the runner.
                self._penalize(machine, refused, writes=[self._launch_outcome_write(runner, LAUNCH_FAILED)])
                return
            # The runner took a job before it was removed; its client exiting afterwards is not a launch failure.
            self._set_launch_outcome(runner, "")
            return
        if row and (row["job_started_at"] is not None or row["state"] == "busy" or assigned):
            # The launch already produced a runner that took a job. A client that exits afterwards is not a launch
            # failure, and penalizing the worker would back off a healthy machine.
            self._set_launch_outcome(runner, "")
            return
        worker = self.db.one("SELECT * FROM machines WHERE name=?", (machine,))
        if row and worker and not refused and self._runtime_still_has(runner, worker, reads):
            # The client exited (a dropped attach or API error), but the pod or container may still register and
            # take a job. Leave the runner reserved; the failure is recorded once the runtime confirms it absent.
            self._set_launch_outcome(runner, LAUNCH_FAILURE_PENDING)
            return
        # The runner's transition and the worker's penalty commit together: a failed write changes neither, and the
        # retry counts the failure once.
        writes = []
        if row:
            writes.append(("UPDATE runners SET state='stopping' WHERE name=? AND machine=?", (runner, machine)))
            if refused:
                # Definitive only when the worker refused before starting anything. An empty runtime read is not proof:
                # a container can still be created after it.
                writes.append(self._launch_outcome_write(runner, LAUNCH_FAILED))
            elif pending:
                # The held failure is now counted. Clear its mark so later ticks do not count it again; the launch
                # window still holds the registration until it ends.
                writes.append(self._launch_outcome_write(runner, ""))
        if worker:
            self._penalize(machine, refused, writes=writes)
        elif writes:
            self.db.atomic(writes)

    def _penalize(self, machine, refused=False, writes=()):
        """Back the worker off for a failed launch. `writes` commit in the same transaction as the penalty."""
        worker = self.db.one("SELECT fail_count FROM machines WHERE name=?", (machine,))
        if not worker:
            if writes:
                self.db.atomic(writes)
            return
        detail = NO_BOUND_MESSAGE if refused else "runner launch failed"
        failures = worker["fail_count"] + 1
        until = self.now() + min(300, 15 * 2 ** min(failures, 5))
        self.db.raise_alert("spawn-failed", machine, f"{machine}: {detail}",
                            self.notify if self.db.is_live() else None,
                            writes=[*writes, ("UPDATE machines SET fail_count=?, detail=?, backoff_until=? WHERE name=?",
                                              (failures, detail, until, machine))])

    def _runtime_still_has(self, runner, machine, reads=None):
        """True unless the runtime read confirms `runner` is absent. A failed read counts as present.

        reads, when given, caches one listing per worker (None for a failed read) for the rest of the pass."""
        if reads is not None and machine["name"] in reads:
            listed = reads[machine["name"]]
        else:
            try:
                listed = self._worker_executor(machine, self.cfg["runner"]).list()
            except (RuntimeError, ValueError, TimeoutError, OSError):
                listed = None
            if reads is not None:
                reads[machine["name"]] = listed
        return listed is None or runner in listed

    def _stop_runner_container(self, executor, r, m):
        """Stop a runner's container and record the stop as intentional, apart from any launch failure.

        The mark goes up before the stop so a client exit it causes is never read as a failed launch. Only a client
        this process still runs can be ended by the stop. The mark goes up under the client's reap lock, and only while
        the client has not exited: an exit reported before the stop, even one whose pending mark is not yet released,
        keeps its own classification. If the stop itself fails, the mark comes down: an exit after a stop that did not
        happen is still unexpected. A stop whose outcome is unknown (StopUnconfirmed: a Kubernetes deletion accepted
        but not seen to finish, or a stop call that timed out) keeps the mark: the runner may still stop because of it,
        and the exit that follows must not back the worker off for the controller's own cleanup. Cleanup retries."""
        key = (r["name"], m["name"])
        created = []

        def mark():
            # Remember whether this attempt created the mark: an earlier unconfirmed stop keeps its own mark on a retry.
            created.append(key not in self.intentional_stops)
            self.intentional_stops.add(key)
        marked = while_client_running(r["name"], mark)
        try:
            executor.stop(r["name"])
        except (StopUnconfirmed, TimeoutError):
            raise
        except BaseException:
            if marked and created[0]:
                self.intentional_stops.discard(key)
            raise

    def _cleanup_registration(self, owner, runner):
        """Stopping runners no longer get polled. Remember online evidence before a recheck or deletion loses it."""
        name = runner["name"]
        item = next((entry for entry in self.gh.runners(owner, runner["repo"]) if entry["name"] == name), None)
        if item and item.get("status") == "online":
            self.db.x("UPDATE runners SET ever_online=1 WHERE name=? AND ever_online=0", (name,))
        return item

    def _cleanup_runner(self, r, m, force=False, can_apply=None, reconcile_runtime=False, end_client=False):
        """Deregister a runner and remove its container. Returns False when busy or cleanup is blocked.

        force (stuck runners): remove the container first, so the job on it ends before deregistration. If
        deregistration then fails, the row stays 'stopping' and a later pass retries.
        end_client (an operator's forced unblock only): terminate and reap an attached launch client this process
        still tracks, then read the runtime again before releasing the slot.
        """
        repo = r["repo"]
        owner = repo.split("/")[0] if repo else None
        executor = self._worker_executor(m, self.cfg["runner"])
        self.db.x("UPDATE runners SET state='stopping' WHERE name=?", (r["name"],))
        def allowed():
            return not self.draining.is_set() and (can_apply is None or can_apply())

        if end_client and launch_pending(r["name"]) and not self._launch_settling(r["name"]):
            # The operator forced it after the window ended: end and reap the hung client before any GitHub or runtime
            # call, so a failed GitHub call below cannot leave it running. Its exit is caused on purpose and does not
            # count as a failed launch. The forced stop below then removes the runner by name; it is not gated on
            # list(), because a pod that reached Failed is left out of the listing but still exists.
            # Shutdown may have begun before the client is signalled: then nothing is signalled.
            if not allowed():
                return False
            # A fence, committed before the first signal, that covers a window from the latest moment the termination
            # can end. Once the client is ended its exit is intentional and extends nothing, so without the fence a
            # failed write below would leave only the expired window. Termination begins only after this write and the
            # checks below, so the fence adds TERMINATE_FENCE_MARGIN_S for that time, and the last check before the
            # signal refuses to signal if more than that has passed.
            previous = self.db.one("SELECT launch_until FROM runners WHERE name=?", (r["name"],))["launch_until"]
            fence_from = self.now() + TERMINATE_FENCE_MARGIN_S
            self._extend_launch_window(r["name"], since=fence_from + TERMINATE_BOUND_S)

            def restore_window():
                self.db.x("UPDATE runners SET launch_until=? WHERE name=?", (previous, r["name"]))

            # Shutdown may have begun while the fence was being written.
            if not allowed():
                restore_window()
                return False

            signalled = []

            def before_signal():
                # Under the client's reap lock, just before the first signal: drain is checked once more, and only an
                # exit this call causes is marked intentional. A client that already exited on its own is not signalled,
                # so the failure its monitor reported keeps its classification. A termination starting after the fence's
                # margin could end after the fence's window: nothing is signalled then, and the window is restored.
                if not allowed() or self.now() > fence_from:
                    return False
                self.intentional_stops.add((r["name"], m["name"]))
                signalled.append(True)
                return True
            ended = terminate_launch(r["name"], before_signal=before_signal)
            if ended and not signalled:
                # The client exited on its own after the check above, so this call ended nothing. Treat it like an exit
                # seen before that check: drop the fence, persist the exit, and leave a window it opened, before any
                # runtime stop or GitHub deletion.
                restore_window()
                if self._client_elsewhere(r["name"]) or self._launch_settling(r["name"]):
                    return False
            elif not ended:
                # Drain stopped it before any signal, or the client outlived the attempt, so a later exit is not
                # confirmed to be this stop's: it gets the normal exit window and failure handling. It is still pending,
                # which keeps the slot, so drop the fence.
                self.intentional_stops.discard((r["name"], m["name"]))
                restore_window()
                return False
            else:
                # Ending the client does not cancel a create request it already sent: the daemon or API server can
                # still create the runner after both reads below. Open a fresh window from the termination so the final
                # check keeps the slot reserved, and a later reap pass removes a late runner before releasing it.
                self._extend_launch_window(r["name"])
            # Shutdown may have begun while the client was being reaped.
            if not allowed():
                return False
        elif end_client and (self._client_elsewhere(r["name"]) or self._launch_settling(r["name"])):
            # The client exited after the caller's check, and its exit (now persisted) opened a window: leave it.
            return False
        # An expired job must stop even when GitHub is unavailable. For unresolved launches, retain
        # the runtime read before GitHub cleanup so an ambiguous attach is not deregistered blindly.
        if force:
            if not allowed():
                return False
            self._stop_runner_container(executor, r, m)
        registered = None
        if owner:
            registered = self._cleanup_registration(owner, r)
            if registered and registered.get("busy") and m["kind"] == outbound.KIND and self.outbound and self.outbound.over(r["name"]):
                # The computer lost power or was cut off during the job, and its next start said the job is over. GitHub
                # shows such a runner as busy until it notices, and refuses to delete it meanwhile. It takes only one job,
                # so leave the registration to GitHub and give the slot back.
                self.db.x("UPDATE runners SET state='gone', ended_at=?, runner_id=NULL WHERE name=?", (self.now(), r["name"]))
                self.db.resolve_alert("cleanup-failed", r["name"])
                self.db.resolve_alert("job-deadline", r["name"])
                return True
            if registered and registered.get("busy") and not force:
                self.db.x("UPDATE runners SET state='busy', stop_reason='', seen_at=? WHERE name=?", (self.now(), r["name"]))
                return False
        # For ordinary cleanup, confirm the runner is no longer busy before asking the
        # worker runtime to reconcile an ambiguous launch. Shutdown may begin during lookup.
        if not force and reconcile_runtime:
            if not allowed():
                return False
            executor.list()
            # Runtime reconciliation can take time. Re-read GitHub afterward so a job
            # assigned during that read is kept instead of deregistered as idle.
            if owner:
                registered = self._cleanup_registration(owner, r)
                if registered and registered.get("busy"):
                    self.db.x("UPDATE runners SET state='busy', stop_reason='', seen_at=? WHERE name=?",
                              (self.now(), r["name"]))
                    return False
        # A launch may still start its pod or container, and deleting its JIT registration first would leave that
        # runner unable to take a job. Ordinary cleanup waits while an attached client in this process is running,
        # and also while the durable launch window is open with no client attached (another process's launch, or a
        # failed attempt whose runtime may still create it), unless the launch failed definitively (LAUNCH_FAILED).
        # Only a launch that has not started a job and has not registered can still be creating its runner.
        # A client another process started (seen through its recorded PID) is checked here too, before anything is
        # deleted: the final check below can keep the slot, but it cannot restore a deleted registration.
        # _client_elsewhere also persists every queued exit: a client that exited after the pending check queued its exit
        # before releasing its mark, so a failure arriving during this pass is not deregistered on the old window.
        # A withdrawn small runner needs no registration any more: it is deleted at once, and its container is stopped. The
        # final check below still keeps the slot until the launch has ended. Its launch window is not renewed here:
        # a never-seen launch opens one from its client's intentional exit, and an already-seen runner needs none.
        current = self.db.one("SELECT stop_reason FROM runners WHERE name=?", (r["name"],))
        withdrawn = bool(current and current["stop_reason"])
        if not force and not withdrawn and r["job_started_at"] is None and not r["seen_at"]:
            if launch_pending(r["name"]) or self._client_elsewhere(r["name"]):
                return False
            if self._launch_settling(r["name"]) and self._launch_outcome(r["name"]) != LAUNCH_FAILED:
                return False
        if owner and (registered or r["runner_id"]):
            if not allowed():
                return False
            self.gh.delete_runner(owner, repo, registered["id"] if registered else r["runner_id"])
            # Once GitHub has deregistered it, a retry must not send the same ID again (it would 404 forever).
            self.db.x("UPDATE runners SET runner_id=NULL WHERE name=?", (r["name"],))
        if withdrawn:  # it can take no job now, so its job no longer waits for it
            self.db.x("UPDATE runners SET stop_reason=? WHERE name=? AND state='stopping'", (DEREGISTERED, r["name"]))
        if not force:
            if not allowed():
                return False
            self._stop_runner_container(executor, r, m)
        # A launch still running can create this container after the stop saw it absent. Keep the slot reserved
        # until that launch has ended; the next reap pass confirms the removal again.
        # Check the runtime again after the launch settles: a client can exit after an earlier absence check.
        # The durable window covers a launch in another process or one whose client already exited.
        # A client started by another process (the controller, seen from the CLI) cannot be ended or reaped from here,
        # so the launch cannot be confirmed over: keep the slot reserved.
        # _client_elsewhere runs before the window is read, because it persists exits that extend the window.
        if (launch_pending(r["name"]) or self._client_elsewhere(r["name"]) or self._launch_settling(r["name"])
                or r["name"] in executor.list()):
            return False
        self.db.x("UPDATE runners SET state='gone', ended_at=? WHERE name=?", (self.now(), r["name"]))
        self.intentional_stops.discard((r["name"], m["name"]))
        self.db.resolve_alert("cleanup-failed", r["name"])
        # Confirmed removal closes the deadline alert on every path, including an operator's manual cleanup.
        self.db.resolve_alert("job-deadline", r["name"])
        return True

    # --- worker health ---------------------------------------------------------
    def health_report(self):
        """Latest heartbeat, failed probes in the last hour, and stuck runners with reasons, per machine."""
        now = self.now()
        table = health.stored(self.db)
        latest = {row["machine"]: row for row in self.db.q("""
            SELECT h.machine, h.ts, h.ok, h.load1, h.ram_available_mib, h.detail FROM machine_heartbeats h
            JOIN (SELECT machine, MAX(ts) ts FROM machine_heartbeats GROUP BY machine) last
              ON last.machine=h.machine AND last.ts=h.ts""")}
        last_ok = {row["machine"]: row["ts"] for row in self.db.q(
            "SELECT machine, MAX(ts) ts FROM machine_heartbeats WHERE ok=1 GROUP BY machine")}
        failed = {row["machine"]: row["n"] for row in self.db.q(
            "SELECT machine, COUNT(*) n FROM machine_heartbeats WHERE ok=0 AND detail=? AND ts>=? GROUP BY machine",
            (health.PROBE_FAILED, now - 3600))}
        completed = {row["runner_name"] for row in self.db.q(
            """SELECT DISTINCT j.runner_name FROM runners r JOIN jobs j ON j.runner_name=r.name
               WHERE r.state!='gone' AND j.status='completed'""")}
        machines, stuck = {}, []
        for m in self.db.q("SELECT * FROM machines ORDER BY name"):
            effective = health.effective(self.cfg, table, health.parse_override(m["health_override"]))
            settings = {key: value for key, (value, _) in effective.items()}
            ok_at = last_ok.get(m["name"])
            if ok_at is None:
                ok_at = m["probe_checked_at"]
            beat = latest.get(m["name"])
            machines[m["name"]] = {
                "heartbeat": {k: beat[k] for k in ("ts", "ok", "load1", "ram_available_mib", "detail")} if beat else None,
                "last_ok_at": ok_at, "failed_probes_1h": failed.get(m["name"], 0),
                "silent": ok_at is None or now - ok_at > settings["stale_heartbeat_s"],
                "settings": settings, "enabled": m["enabled"]}
            for r in self.db.q("SELECT * FROM runners WHERE machine=? AND state!='gone' ORDER BY name", (m["name"],)):
                reasons = health.classify(r, now, ok_at, settings["stuck_runner_s"], settings["stale_heartbeat_s"],
                                          r["name"] in completed)
                if reasons:
                    stuck.append({"name": r["name"], "machine": m["name"], "repo": r["repo"], "state": r["state"],
                                  "spawned_at": r["spawned_at"], "reasons": reasons, "reason": "; ".join(reasons),
                                  "auto_unblock": settings["auto_unblock"],
                                  "auto_unblock_source": effective["auto_unblock"][1]})
        return {"machines": machines, "stuck_runners": stuck}

    def health_pass(self):
        """Act on stuck runners according to each worker's auto_unblock. Draining a silent worker is a local
        admission change and runs in dry run too. Reaping a runner removes its container and deregisters it on
        GitHub, which dry run does not do: in dry run it only records the first sighting as a decision row."""
        report = self.health_report()
        open_keys = set()
        for item in report["stuck_runners"]:
            mode = item["auto_unblock"]
            if mode == "off":
                continue
            open_keys.add(item["name"])
            # Default reporting stays local. Explicit health settings retain their notification behavior.
            notifier = self.notify if item["auto_unblock_source"] != "default" and self.db.is_live() else None
            is_new = self.db.raise_alert("stuck-runner", item["name"],
                                         f"{item['name']} on {item['machine']} is stuck: {item['reason']}",
                                         notifier, defer_notification=True)
            if mode != "reap" or self.draining.is_set():
                continue
            if health.WORKER_SILENT in item["reasons"]:
                self._drain_silent(item["machine"], item["name"])
            elif not self.db.is_live():
                if is_new:
                    self._decision(item["repo"], "reap",
                                   f"would reap {item['name']} on {item['machine']} in dry run: {item['reason']}", False)
            else:
                self._unblock(item, auto=True)
        for alert in self.db.q("SELECT key FROM alerts WHERE kind='stuck-runner' AND resolved_at IS NULL"):
            if alert["key"] not in open_keys:
                self.db.resolve_alert("stuck-runner", alert["key"])
        return report

    def _decision(self, repo, target, reason, applied):
        self.db.x("INSERT INTO decisions(ts,owner,repo,target,reason,applied) VALUES(?,?,?,?,?,?)",
                  (self.now(), repo.split("/")[0] if repo else "", repo or "", target, reason, int(applied)))

    def _drain_silent(self, machine, runner):
        """Stop new placements on a silent worker (the dashboard's Drain) and alert. Never touches the host."""
        drained = machine_history.mutate(
            self.db, machine, "auto-drain",
            lambda c: c.execute("UPDATE machines SET enabled=0 WHERE name=? AND enabled=1", (machine,)).rowcount,
            actor="controller", source="controller", ts=self.now())
        self.db.raise_alert("worker-silent", machine, f"{machine}: no successful heartbeat; drained by auto_unblock",
                            self.notify if self.db.is_live() else None)
        if drained:
            self._decision("", "drain", f"auto_unblock drained {machine}: worker silent with runner {runner}", True)

    def _unblock(self, item, auto=False):
        """Remove a stuck runner's container and deregister it. Returns None on success, or an error message."""
        r = self.db.one("SELECT * FROM runners WHERE name=? AND state!='gone'", (item["name"],))
        m = self.db.one("SELECT * FROM machines WHERE name=?", (item["machine"],))
        if not r or not m:
            return "runner is no longer tracked"
        who = "auto_unblock" if auto else "operator"
        # A launch may still create the container or pod. While its durable window is open, refuse and let the operator
        # retry. After the window, an operator's forced cleanup ends a hung attached client this process started: that
        # client is not evidence that a runner is running. A client another process started cannot be ended here, so
        # the CLI refuses while it runs. Automatic unblock stays conservative and still waits for the client.
        # Order matters: a client reports its exit before releasing its pending mark, so once the mark is read, every
        # exit that could clear it is queued. _client_elsewhere persists those exits (and one the CLI can only observe
        # through the recorded PID) before the window is read.
        pending = launch_pending(r["name"])
        elsewhere = self._client_elsewhere(r["name"])
        settling = self._launch_settling(r["name"])
        if settling or (auto and pending):
            return f"launch in progress in the controller; retry in about {int(settling) + 1} s"
        if elsewhere:
            # Only the process that started the client can end it. Touch nothing and keep the reservation.
            return ("the launch client for this runner belongs to another process (the controller) and cannot be "
                    "confirmed ended from here; the slot stays reserved. Retry once that client has exited. If the "
                    "controller that started it is no longer running and the client is hung, check on the controller "
                    f"host that process group {r['launch_client_pid']} is still this runner's launch, and end it "
                    "only then, following the identity checks in docs/DOCKER.md (the group number may have been "
                    "reused); then retry")
        try:
            if not self._cleanup_runner(r, m, force=True, can_apply=self.db.is_live if auto else None,
                                        end_client=not auto):
                settling = self._launch_settling(r["name"])
                if settling and not auto:
                    return (f"launch client ended; the runtime may still create the runner, so the slot stays reserved "
                            f"for about {int(settling) + 1} s and cleanup finishes on a later pass")
                return "Cleanup paused and will be retried"
        except (GHError, RuntimeError, ValueError, TimeoutError, OSError) as error:
            detail = f"HTTP {error.status}" if isinstance(error, GHError) else "container removal failed"
            # One row per failure episode, not one per pass while the retry keeps failing.
            if self.db.raise_alert("cleanup-failed", r["name"], "runner cleanup needs retry", self.notify) or not auto:
                self._decision(r["repo"], "reap", f"{who} could not reap {r['name']} on {m['name']} ({detail})", False)
            return f"cleanup failed ({detail}); it will be retried"
        self._decision(r["repo"], "reap", f"{who} reaped {r['name']} on {m['name']}: {item['reason']}", True)
        self.db.resolve_alert("stuck-runner", r["name"])
        return None

    def retire_runner(self, name, worker, confirmation):
        """Release one local reservation after permanent Docker daemon loss. Never contact a replacement."""
        from . import live

        if confirmation != f"DAEMON DESTROYED {worker} RETIRE {name}":
            return "confirm permanent daemon destruction and the exact worker and runner names"

        def parked():
            return (self.db.get("apply") == "0" and self.db.get(live.INTENT) == intent
                    and not live.pending_approval(self.db)
                    and self.db.one("SELECT 1 FROM machines WHERE name=? AND enabled=0 AND kind!=?"
                                    " AND container_runtime IN ('','docker')", (worker, kubernetes.KIND)))

        with self.db.operation("dispatch"):
            intent = self.db.get(live.INTENT, "")
            if not intent.startswith("dry:") or not parked():
                return "select mode dry and drain the Docker worker first"
            row = self.db.one("SELECT * FROM runners WHERE name=? AND machine=? AND state!='gone'", (name, worker))
            if not row:
                return "no matching tracked runner on this worker"
            if launch_pending(name) or self._client_elsewhere(name) or self._launch_settling(name):
                return "launch is still pending or settling, keep the reservation and retry later"
            repo = row["repo"]
            if repo:
                stored = self.db.one("SELECT github_id,owner FROM repos WHERE full_name=?", (repo,))
                if not stored or not stored["github_id"]:
                    return "cannot verify the original repository identity"
                owner = stored["owner"]
                try:
                    self.gh.require_private_repo(owner, repo, stored["github_id"])
                    for runner in self.gh.runners(owner, repo):
                        if not runner.get("name") or type(runner.get("id")) is not int:
                            return "incomplete GitHub runner inventory"
                        if runner["name"] == name or runner["id"] == row["runner_id"]:
                            return "remove the matching GitHub registration first"
                    for job in self.db.q("SELECT id FROM jobs WHERE repo=? AND runner_name=? AND status!='completed'",
                                         (repo, name)):
                        _, data = self.gh.request(owner, "GET", f"/repos/{repo}/actions/jobs/{job['id']}")
                        if not isinstance(data, dict) or data.get("id") != job["id"] or data.get("status") != "completed":
                            return "wait for the assigned GitHub job to finish"
                except (GHError, TimeoutError, OSError):
                    return "cannot verify GitHub cleanup, reservation retained"
            elif row["state"] != "orphan" or row["runner_id"] is not None:
                return "cannot identify the runner's repository"
            # Do not hold the mode lock across GitHub reads. An intervening mode change voids the check.
            with self.db.operation("mode", blocking=False) as locked:
                if not locked or not parked():
                    return "mode or worker changed during verification, retry"
                self.db.atomic([
                    ("UPDATE runners SET state='gone', ended_at=?, runner_id=NULL WHERE name=? AND machine=?",
                     (self.now(), name, worker)),
                    ("INSERT INTO decisions(ts,owner,repo,target,reason,applied) VALUES(?,?,?,?,?,1)",
                     (self.now(), repo.split("/")[0] if repo else "", repo or "", "retire",
                      f"operator confirmed daemon destruction on {worker} and retired {name}")),
                ])
            for kind in ("cleanup-failed", "job-deadline", "stuck-runner"):
                self.db.resolve_alert(kind, name)
            return None

    def unblock(self, name, force=False):
        """Operator unblock of one runner. Refuses a runner that is not classified stuck unless forced, and refuses
        in dry run: removing a container and deregistering a runner are writes that dry run does not make."""
        with self.db.operation("dispatch"):
            item = next((x for x in self.health_report()["stuck_runners"] if x["name"] == name), None)
            if item is None:
                r = self.db.one("SELECT * FROM runners WHERE name=? AND state!='gone'", (name,))
                if not r:
                    return f"unknown runner {name}"
                if not force:
                    return f"{name} is not classified stuck; use --force to reap it anyway"
                item = {"name": name, "machine": r["machine"], "reason": "forced by operator"}
            if not self.db.is_live():
                return "dry run: unblock removes a container and deregisters a runner; switch to live mode first"
            return self._unblock(item)

    # --- stuck detection & alerts --------------------------------------------
    def check_stuck(self):
        limit = self.cfg["stuck_minutes"] * 60
        open_ids = set()
        for j in self.demand():
            if self.now() - (j["created_at"] or self.now()) > limit:
                open_ids.add(str(j["id"]))
                self.db.raise_alert("stuck-job", str(j["id"]),
                                    f"{j['repo']} / {j['job_name']} queued {int((self.now()-j['created_at'])/60)} min", self.notify if self.db.is_live() else None)
        for a in self.db.q("SELECT key FROM alerts WHERE kind='stuck-job' AND resolved_at IS NULL"):
            if a["key"] not in open_ids:
                self.db.resolve_alert("stuck-job", a["key"])
        enabled = self.db.q("SELECT * FROM machines WHERE enabled=1 AND slots>0")
        up = [m for m in enabled if m["online"] and m["backoff_until"] < self.now()]
        if not up and self.demand():
            self.db.raise_alert("all-machines-down", "pool", "Jobs are queued but no pool machine is online",
                                self.notify if self.db.is_live() else None)
        else:
            self.db.resolve_alert("all-machines-down", "pool")

    # --- one cycle & loops ----------------------------------------------------
    def tick(self):
        with self.db.operation("dispatch", blocking=False) as acquired:
            if not acquired:
                return
            apply = self.db.is_live()

            def may_write():
                return self.db.is_live() and not self.draining.is_set()
            # Inventory writes share the discovery lock with worker registration, so a tick cannot overwrite
            # a worker the dashboard is registering. If discovery is busy, the next tick catches up.
            with self.db.operation("discovery", blocking=False) as inventory:
                if inventory:
                    self._sync_inventory()
            self.collect()
            if self.outbound:
                self.outbound.refresh()
                # No probe runs for a disconnected worker, so its finished runners are handed to cleanup here.
                for name in self.outbound.ended():
                    self.db.x("UPDATE runners SET state='stopping' WHERE name=?", (name,))
            self.reconcile_machines()
            self.workers_checked.set()  # later steps of this tick may fail; worker health is current regardless
            # Persist the window of every client exit seen so far before unblock or reap can act on an expired one.
            self._absorb_launch_exits()
            self.health_pass()
            # Before cleanup: a small runner waiting for a job that runs standard now is marked, and reap removes it.
            self._review_sizes()
            if apply:
                self.reap(apply, may_write)
                # A run that reported nothing is judged once its runner is gone, which reap has just recorded.
                self._review_sizes()
            # Record after reaping: the next tick must reconcile GitHub and runtime state before cleanup.
            self._record_delayed_launch_failures()
            self.dispatch(apply, may_write)
            self.check_stuck()
            self.settle_replaced_jobs()
            self._record_measurements()  # last: placement never waits for it or depends on it

    def stats(self, days=7):
        """Queue and run time per repo and runner type (hosted vs pool) over the last `days`."""
        since = self.now() - days * 86400
        # Only jobs a runner ran: a cancelled or skipped job's timestamps measure the wait, not a run.
        rows = self.db.q("""SELECT repo, job_name, labels, runner_name, conclusion, created_at, started_at, completed_at
                            FROM jobs WHERE status='completed' AND started_at IS NOT NULL AND completed_at>=?
                              AND COALESCE(conclusion,'') NOT IN ('cancelled','skipped')
                              AND COALESCE(runner_name,'')!=''""", (since,))
        groups = {}
        fleet = set(self.cfg["fleet_labels"])
        for r in rows:
            if r["created_at"] is None:
                continue
            pool = r["runner_name"].startswith("cipool-") or usage.classify(
                json.loads(r["labels"] or "[]"), None, list(fleet)) == "pool"
            kind = "pool" if pool else "hosted"
            g = groups.setdefault((r["repo"], kind), {"q": [], "r": [], "fail": 0})
            g["q"].append(max(0, r["started_at"] - r["created_at"]))
            g["r"].append(max(0, r["completed_at"] - r["started_at"]))
            g["fail"] += 1 if r["conclusion"] in ("failure", "timed_out") else 0
        out = []
        for (repo, kind), g in sorted(groups.items()):
            out.append({"repo": repo, "runner": kind, "jobs": len(g["q"]),
                        "queue_p50": percentile(g["q"], 50), "queue_p90": percentile(g["q"], 90),
                        "run_p50": percentile(g["r"], 50), "run_p90": percentile(g["r"], 90), "failed": g["fail"]})
        return out

    def recommendations(self, owner=None, days=None):
        """Read-only advice on which jobs suit the pool (see cipool.recommend). Changes nothing."""
        opts = recommend.settings(self.cfg)
        if days is not None:
            if type(days) is not int or not 0 <= days <= 365:
                raise ValueError("days must be a whole number from 0 to 365")
            opts["lookback_days"] = days
        now = self.now()
        start = recommend.window_start(now, opts["lookback_days"], usage.month_start)
        args = (start, now)
        where = ""
        if owner is not None:
            where, args = " AND u.owner=?", args + (owner,)
        # Only private repositories the controller tracks; the ledger never stores public ones, but check again.
        rows = self.db.q(f"""SELECT u.owner, u.repo, u.workflow, u.job_name, u.kind, u.minutes,
                                    u.timing_runner, u.run_seconds, u.queue_seconds, u.completed_at, runner.machine
                             FROM usage_jobs u
                             JOIN repos r ON r.full_name=u.repo AND r.owner=u.owner AND r.private=1 AND r.accessible=1
                             LEFT JOIN jobs j ON j.id=u.job_id AND j.repo=u.repo AND u.kind='pool'
                             LEFT JOIN runners runner ON runner.name=j.runner_name AND runner.repo=u.repo
                             WHERE u.completed_at>=? AND u.completed_at<=?{where}""", args)
        owners = self.db.q("SELECT login, allowance_minutes, remaining, ledger_synced_at FROM owners"
                           + (" WHERE login=?" if owner is not None else "") + " ORDER BY login",
                           (owner,) if owner is not None else ())
        rates_usd = usage.rates(usage_settings(self.cfg))
        return recommend.recommend(rows, opts, rates_usd, owners=owners, window={
            "start": start, "end": now, "days": opts["lookback_days"],
            "label": "month to date" if not opts["lookback_days"] else f"last {opts['lookback_days']} days"})

    def sizing(self, owner=None, days=30):
        """Read-only: what finished pool jobs used, per job (cipool.sizing.summarize). Changes nothing."""
        if type(days) is not int or not 1 <= days <= 365:
            raise ValueError("days must be a whole number from 1 to 365")
        now = self.now()
        start = now - days * 86400
        jobs = sizing.summarize(sizing.figures(self.db, start, now, owner))
        if self.sizes["enabled"]:
            approved = {(r["repo"], r["workflow"], r["job"]): r for r in self.db.q("SELECT * FROM job_sizes")}
            for group in jobs:
                group["suggestion"] = self._suggest_size(group["repo"], group["workflow"], group["job"], group["arch"])
                row = approved.get((group["repo"], group["workflow"], group["job"]))
                small_on = row["arch"] if row and row["size"] == "small" else None
                group["approved"] = "small" if small_on == group["arch"] else "standard"
                group["approved_arch"] = small_on  # small runs on this architecture only
                group["reverted"] = ({"at": row["reverted_at"], "reason": row["reason"]}
                                     if row and row["reverted_at"] else None)
        return {"window": {"start": start, "end": now, "days": days}, "jobs": jobs,
                "sizes": {"enabled": self.sizes["enabled"], "small_cpus": self.sizes["small_cpus"],
                          "small_memory_mib": self.sizes["small_memory_mib"],
                          "standard_cpus": self._standard_size()[0], "standard_memory_mib": self._standard_size()[1]}}

    def _job_runs(self, repo, workflow, job, since):
        rows = [r for r in sizing.figures(self.db, since, self.now(), killed=True)
                if (r["repo"], r["workflow"], r["job"]) == (repo, workflow, job)
                # Its runner may still be about to report: GitHub ends the job first. Judge the run once the runner is gone.
                and (r["measured"] or r["runner_state"] == "gone")]
        return sorted(rows, key=lambda r: r["completed_at"] or 0, reverse=True)

    def _suggest_size(self, repo, workflow, job, arch):
        """What cipool.sizes.suggest says for this job on this architecture, from its latest runs."""
        opts = self.sizes
        runs = [r for r in self._job_runs(repo, workflow, job, self.now() - opts["max_age_days"] * 86400)
                if r["arch"] == arch][:opts["window_runs"]]
        return sizes.suggest(runs, opts, opts["small_memory_mib"], float(opts["small_cpus"]), self._standard_size()[0])

    def set_job_size(self, repo, workflow, job, size, arch=None):
        """The owner's size for one job. Small needs sizes on and a current small suggestion on `arch`, or without one on
        some architecture; it then applies on that architecture only. Standard is always allowed. Raises ValueError with the reason."""
        if size not in sizes.SIZES:
            raise ValueError("Choose standard or small.")
        if not all(isinstance(v, str) and 0 < len(v) <= 300 for v in (repo, workflow, job)):
            raise ValueError("Name the repository, workflow and job.")
        if arch is not None and (not isinstance(arch, str) or not 0 < len(arch) <= 40):
            raise ValueError("Name the architecture as the measured runs show it.")
        now = self.now()
        if size == "standard":
            self.db.x("""INSERT INTO job_sizes(repo,workflow,job,size,approved_at,reason) VALUES(?,?,?,'standard',?,
                         'set by the owner') ON CONFLICT(repo,workflow,job) DO UPDATE SET size='standard',
                         approved_at=excluded.approved_at, reverted_at=NULL, reason=excluded.reason""",
                      (repo, workflow, job, now))
            self._withdraw_small_runners()
            return
        if not self.sizes["enabled"]:
            raise ValueError("Turn [sizes] enabled on first.")
        recent = self._job_runs(repo, workflow, job, now - self.sizes["max_age_days"] * 86400)
        arches = [a for a in dict.fromkeys(r["arch"] for r in recent) if a not in ("", "unknown") and arch in (None, a)]
        suggestions = {arch: self._suggest_size(repo, workflow, job, arch) for arch in arches}
        small = [arch for arch, s in suggestions.items() if s["size"] == "small"]
        if not small:
            reason = next(iter(suggestions.values()))["reason"] if suggestions else "no measured runs"
            raise ValueError(f"The rule does not suggest small for this job: {reason}.")
        arch = small[0]  # the architecture of its latest runs among those that qualify
        self.db.x("""INSERT INTO job_sizes(repo,workflow,job,size,arch,approved_at,evidence,reverted_at,reason)
                     VALUES(?,?,?,'small',?,?,?,NULL,'approved by the owner')
                     ON CONFLICT(repo,workflow,job) DO UPDATE SET size='small', arch=excluded.arch,
                       approved_at=excluded.approved_at, evidence=excluded.evidence, reverted_at=NULL,
                       reason=excluded.reason""",
                  (repo, workflow, job, arch, now, json.dumps(suggestions[arch])))

    def _withdraw_small_runners(self):
        """Stop each small runner still waiting for a job that no longer runs small (moved back, the approval withdrawn,
        or another job turned up with the same label), so no job can take it. Only runners not yet busy, one already
        stopping for another reason included; the existing cleanup (reap) then checks with GitHub, keeps one that took its job meanwhile, and retries until removal is confirmed. Idempotent: it reads
        only the database, so a restart in between marks the same runners."""
        for r in self.db.q("""SELECT name, for_job, labels FROM runners
                              WHERE size='small' AND for_job IS NOT NULL AND (stop_reason='' OR state!='stopping')
                                AND state IN ('starting','idle','stopping')"""):
            try:
                repo, workflow, job, arch = json.loads(r["for_job"])
                [exact] = json.loads(r["labels"])
            except (TypeError, ValueError):
                continue
            if not self._still_small("small", (repo, workflow, job, arch), exact):
                self.db.x("""UPDATE runners SET state='stopping', stop_reason='its job runs standard now'
                             WHERE name=? AND state IN ('starting','idle','stopping')""", (r["name"],))

    def _deregister_withdrawn(self, r, can_apply=None):
        """Remove a withdrawn small runner's GitHub registration while its worker cannot be reached. Without it the
        runner can take no job, so its job may start standard elsewhere at once. The slot stays reserved: the container
        is removed when the worker returns. GitHub refuses to delete a busy runner, which then keeps its job."""
        if r["state"] != "stopping" or not r["stop_reason"] or r["stop_reason"] == DEREGISTERED:
            return
        def closed():
            return self.draining.is_set() or (can_apply is not None and not can_apply())

        if closed():
            return
        owner = r["repo"].split("/")[0]
        try:
            registered = self._cleanup_registration(owner, r)
            if registered and registered.get("busy") or closed():  # a shutdown may have begun while GitHub answered
                return
            if registered:
                self.gh.delete_runner(owner, r["repo"], registered["id"])
            elif r["runner_id"] is not None:
                self.gh.delete_runner(owner, r["repo"], r["runner_id"])  # not listed; a 404 confirms it
        except (GHError, RuntimeError, ValueError, TimeoutError, OSError):
            self.db.raise_alert("cleanup-failed", r["name"], "runner cleanup needs retry", self.notify)
            return
        self.db.x("UPDATE runners SET stop_reason=? WHERE name=? AND state='stopping'", (DEREGISTERED, r["name"]))

    def _small_runner_stopping(self, job):
        """Whether a small runner started for this job's own label is still being removed. Until it is gone, a new
        runner with the same label would let GitHub give the job to either."""
        exact = job.get("exact")
        return bool(exact) and self.db.one(
            """SELECT 1 FROM runners WHERE repo=? AND size='small' AND stop_reason NOT IN ('', ?) AND state!='gone'
                 AND labels=?""", (job["repo"], DEREGISTERED, json.dumps([exact]))) is not None

    def _review_sizes(self):
        """Move a small job back to standard at the first sign that it ran out of memory in a small runner."""
        if self.sizes["enabled"]:
            with contextlib.suppress(sqlite3.Error):  # retried at the end of the tick; placement never depends on it
                self._record_measurements()  # a kill reported since the last tick counts before the next placement
        # Off: no approval changes and no alert. Small runners still waiting are withdrawn below, as every job is standard.
        for row in self.db.q("SELECT * FROM job_sizes WHERE size='small'") if self.sizes["enabled"] else ():
            runs = [r for r in self._job_runs(row["repo"], row["workflow"], row["job"], row["approved_at"] or 0)
                    if r.get("runner_size") == "small"]
            reason = sizes.downgrade_reason(runs, self.sizes["small_memory_mib"])
            if reason:
                self.db.raise_alert("size-reverted", f"{row['repo']} {row['workflow']} / {row['job']}",
                                    f"Runs standard again: {reason}. Approve small again after new runs.", self.notify,
                                    writes=[("""UPDATE job_sizes SET size='standard', reverted_at=?, reason=?
                                                 WHERE repo=? AND workflow=? AND job=? AND size='small'""",
                                             (self.now(), reason, row["repo"], row["workflow"], row["job"]))])
        self._withdraw_small_runners()

    def comparison(self, owner=None, days=None, *, through=None):
        """Read-only: per job, hosted versus pool run time and the hosted cost the pool saved (cipool.recommend)."""
        opts = recommend.settings(self.cfg)
        if days is not None:
            if type(days) is not int or not 0 <= days <= 365:
                raise ValueError("days must be a whole number from 0 to 365")
            opts["lookback_days"] = days
        now = self.now() if through is None else through
        start = recommend.window_start(now, opts["lookback_days"], usage.month_start)
        args, where = (start, now), ""
        if owner is not None:
            where, args = " AND u.owner=?", args + (owner,)
        rows = self.db.q(f"""SELECT u.repo, u.workflow, u.job_name, u.kind, u.minutes, u.run_seconds, u.queue_seconds,
                                    runner.machine
                             FROM usage_jobs u JOIN repos r ON r.full_name=u.repo AND r.owner=u.owner
                                  AND r.private=1 AND r.accessible=1
                             LEFT JOIN jobs j ON j.id=u.job_id AND j.repo=u.repo AND u.kind='pool'
                             LEFT JOIN runners runner ON runner.name=j.runner_name AND runner.repo=u.repo
                             WHERE u.completed_at>=? AND u.completed_at<=?{where}""", args)
        return recommend.compare(rows, usage.rates(usage_settings(self.cfg)), window={
            "start": start, "end": now, "days": opts["lookback_days"],
            "label": "month to date" if not opts["lookback_days"] else f"last {opts['lookback_days']} days"})

    def _refuse_untagged(self, name):
        """A discovered tailnet device without a configured worker tag is listed but not configurable."""
        row = self.db.one("SELECT * FROM machines WHERE name=?", (name,))
        if row and not worker_tagged(row, self.worker_tags):
            raise ValueError(f"Tag {name} with {' or '.join(self.worker_tags)} in Tailscale, then refresh inventory before "
                             "configuring it. Only tagged peers are CIPool workers.")

    def set_container_engine(self, name, engine, *, actor="controller", source="controller"):
        if engine not in ("docker", "podman"):
            raise ValueError("Choose Docker or Podman.")
        self._refuse_untagged(name)
        guard, guard_args = worker_tag_guard(self.worker_tags)
        with self.db.operation("dispatch"):
            updated = machine_history.mutate(
                self.db, name, "container-engine",
                lambda c: c.execute("""UPDATE machines SET container_runtime=?, docker_mode='', detail='',
                            probe_checked_at=NULL, capacity_checked_at=NULL, fail_count=0, backoff_until=0
                        WHERE name=? AND enabled=0 AND kind IN ('local','ssh','static-ssh','manual')
                          AND NOT EXISTS (SELECT 1 FROM runners WHERE machine=? AND state!='gone')""" + guard,
                                    (engine, name, name, *guard_args)).rowcount,
                actor=actor, source=source, ts=self.now())
        if not updated:
            self._refuse_untagged(name)  # a refresh removed the tag after the check above
            raise ValueError("Choose a disabled container worker with no active runners.")
        self.connection_checks.pop(name, None)

    def check_machine(self, name, *, actor="controller", source="controller"):
        machine = self.db.one("SELECT * FROM machines WHERE name=?", (name,))
        if not machine or not self.machine_admissible(machine):
            return None
        runtime = machine["container_runtime"]
        try:
            probe_machine = machine
            if not runtime and self.db.one("SELECT 1 FROM runners WHERE machine=? AND state!='gone'", (name,)):
                probe_machine = machine | {"container_runtime": "docker"}
            executor = executor_for(probe_machine, self.cfg["runner"], self.run)
            if isinstance(executor, outbound.OutboundBackend):
                executor.link = self.outbound
            status = executor.check_connection()
            if status == "ready" and isinstance(executor, Executor):
                updated = machine_history.mutate(
                    self.db, name, "check-runtime",
                    lambda c: c.execute("""UPDATE machines SET container_runtime=?
                        WHERE name=? AND container_runtime=? AND host IS ? AND ssh_user IS ?""",
                                       (executor.runtime, name, runtime, machine["host"], machine["ssh_user"])).rowcount,
                    actor=actor, source=source, ts=self.now())
                if not updated:
                    return None
                runtime = executor.runtime
        except ValueError:  # a stored kind this version has no backend for
            status = "unreachable"
        result = {"status": status, "checked_at": self.now(), "container_runtime": runtime}
        self.connection_checks[name] = (machine["host"], machine["ssh_user"], result)
        return result

    def machine_connection(self, machine):
        if machine["kind"] == outbound.KIND:  # its open session is the check
            connected = self.outbound is not None and self.outbound.session(machine["name"]) is not None
            return {"status": "ready" if connected else "unreachable", "checked_at": self.now(), "container_runtime": ""}
        stored = self.connection_checks.get(machine["name"])
        if stored and stored[:2] == (machine["host"], machine["ssh_user"]) and self.machine_admissible(machine):
            result = stored[2]
            if result.get("container_runtime", "") == machine.get("container_runtime", ""):
                return result
        return None

    def machine_admissible(self, machine):
        """In inventory and, for a discovered tailnet peer, carrying a configured worker tag."""
        return self._machine_in_inventory(machine) and worker_tagged(machine, self.worker_tags)

    def _machine_in_inventory(self, machine):
        if machine["kind"] == kubernetes.KIND:
            return machine["name"] in self.kubernetes_workers
        return machine["kind"] != "static-ssh" or machine["name"] in self.ssh_hosts

    def remove_worker(self, name, *, actor="controller", source="controller"):
        """Forget a disabled worker with no runners. Raises ValueError with the reason when it must stay."""
        # The dispatch lock keeps out a tick that has probed this worker and may still record a runner found on it.
        deadline = time.monotonic() + REMOVE_WAIT_S
        while True:
            with self.db.operation("dispatch", blocking=False) as acquired:
                if acquired:
                    with self.db.operation("mode"):
                        return self._remove_worker(name, actor=actor, source=source)
            if time.monotonic() >= deadline:
                raise ValueError("A worker check is still running. Try again in a moment.")
            time.sleep(0.1)

    def _remove_worker(self, name, *, actor="controller", source="controller"):
        machine = self.db.one("SELECT * FROM machines WHERE name=?", (name,))
        if not machine:
            raise ValueError("unknown machine")
        section = {"static-ssh": "ssh_hosts", kubernetes.KIND: "kubernetes_workers"}.get(machine["kind"])
        if section and self._machine_in_inventory(machine):
            raise ValueError(f"Remove {name} from [{section}] in config.toml first, or it is registered again.")
        listed = self.cfg.get("readiness")
        listed = listed if isinstance(listed, dict) else {}
        workers = listed.get("workers")
        if name in [listed.get("worker"), *(workers if isinstance(workers, list) else [])]:
            raise ValueError(f"Remove {name} from [readiness] in config.toml first; it is part of the live scope.")
        # Checked in the delete itself, so a concurrent enable or launch cannot land in between. The cleanup commits with
        # it and does nothing when the worker stays.
        gone = "NOT EXISTS (SELECT 1 FROM machines WHERE name=?)"
        kinds = ("machine-down", "worker-offline", "spawn-failed", "worker-silent", "outbound-second-start", "outbound-code",
                 "unidentified-containers", "unidentified-pods")
        # An outbound worker's key goes with it, also while the feature is off, or the key would work again later.
        forget = [(f"DELETE FROM {table} WHERE name=? AND {gone}", (name, name)) for table in (
            "outbound_workers", "outbound_requests", "outbound_sessions", "outbound_leases")] if machine["kind"] == outbound.KIND else []
        with self.db.transaction() as c:
            before = machine_history.read(c, name)
            removed = c.execute("""DELETE FROM machines WHERE name=? AND enabled=0
                AND NOT EXISTS (SELECT 1 FROM runners WHERE machine=? AND state!='gone')""", (name, name)).rowcount
            if not removed:
                raise ValueError("Disable the worker and wait for its runners to finish before removing it.")
            c.execute(f"DELETE FROM machine_heartbeats WHERE machine=? AND {gone}", (name, name))
            c.execute(f"""UPDATE alerts SET resolved_at=? WHERE key=? AND resolved_at IS NULL
                 AND kind IN ({",".join("?" * len(kinds))}) AND {gone}""", (self.now(), name, *kinds, name))
            for sql, args in forget:
                c.execute(sql, args)
            machine_history.record(c, name, "remove-worker", before, None, actor=actor, source=source, ts=self.now())
        self.connection_checks.pop(name, None)
        self.pod_waits.pop(name, None)
        self.away_since.pop(name, None)
        return tailnet_peer(machine)

    def worker_bootstrap(self, system, source=None):
        """The script that prepares a worker's dedicated login. source=None picks the default key restriction."""
        if system not in bootstrap.SYSTEMS:
            raise ValueError("Choose linux or macos.")
        public_key = bootstrap.controller_public_key()
        if source is None:
            # Fail closed: a configured Tailscale that doesn't answer right now (sidecar restarting) still means
            # workers are reached over the tailnet, so keep the key tailnet-only. Only a controller with no
            # Tailscale at all defaults to no restriction; the operator can override either way with from=.
            source = bootstrap.default_source(tailscale_ip(self.run) or tailscale_configured())
        source = bootstrap.allow_from(source)
        return {"system": system, "login": "cipool", "allow_from": source, "has_key": public_key is not None,
                "script": bootstrap.render(system, public_key, source) if public_key else None}

    def add_ssh_worker(self, name, host, user, slots, worker_class, *, actor="controller", source="controller"):
        if not isinstance(name, str) or not isinstance(user, str) or not user or not valid_ssh_user(user):
            raise ValueError("Enter a worker name and SSH login.")
        validate_ssh_hosts({name: host})
        if type(slots) is not int or not 1 <= slots <= 32:
            raise ValueError("Total slots must be 1–32.")
        if any(name.casefold() == label.casefold() for label in self.kubernetes_workers):
            raise ValueError("This worker is managed by the deployment inventory.")
        if worker_class not in ("always_on", "opportunistic"):
            raise ValueError("Choose a worker class.")
        with self.db.operation("discovery"):
            if any(name.casefold() == label.casefold() or host.casefold() == address.casefold()
                   for label, address in self.ssh_hosts.items()):
                raise ValueError("This worker is managed by the deployment inventory.")
            created = machine_history.mutate(
                self.db, name, "add-worker",
                lambda c: c.execute("""INSERT INTO machines(name,kind,host,ssh_user,slots,class)
                    SELECT ?, 'manual', ?, ?, ?, ? WHERE NOT EXISTS (
                        SELECT 1 FROM machines WHERE lower(name)=lower(?) OR lower(host)=lower(?))""",
                                    (name, host, user, slots, worker_class, name, host)).rowcount,
                actor=actor, source=source, ts=self.now())
        if not created:
            raise ValueError("A worker with this name or address already exists.")

    def _live_usage(self, m, now):
        """The worker's last live reading, marked stale past three loop intervals, or None when nothing reads it."""
        try:
            live = json.loads(m.pop("live_usage", None) or "null")
        except ValueError:
            return None
        if not isinstance(live, dict):
            return None
        live["stale"] = now - (live.get("at") or 0) > max(30, self.cfg["loop_interval_s"] * 3)
        return live

    def snapshot(self):
        now = self.now()
        machines = self.db.q("SELECT * FROM machines ORDER BY enabled DESC, name")
        report = self.health_report()
        for m in machines:
            m["in_inventory"] = self._machine_in_inventory(m)
            m["tagged"] = worker_tagged(m, self.worker_tags)
            # What placement sees on a sampled worker: free CPU and memory after its reserve against one runner.
            fresh = (m["capacity_checked_at"] is not None
                     and now - m["capacity_checked_at"] <= max(30, self.cfg["loop_interval_s"] * 3))
            counts = self._commitments(m["name"])
            m["live_usage"] = self._live_usage(m, now)
            m["fit"] = (capacity.fit(m | counts, self.placement_budget)
                        if self.placement_budget and measures_headroom(m) and fresh else None)
            m["tags"] = machine_tags(m)
            m["backend"] = backend_summary(m)  # replaces the stored config, which names kubeconfig paths
            m["connection"] = self.machine_connection(m)
            m["busy"] = self.db.one("SELECT COUNT(*) c FROM runners WHERE machine=? AND state='busy'", (m["name"],))["c"]
            m["waiting"] = self.db.one("SELECT COUNT(*) c FROM runners WHERE machine=? AND state IN ('starting','idle')", (m["name"],))["c"]
            m["runners"] = self.db.q("SELECT name, repo, state, size, stop_reason FROM runners WHERE machine=? AND state!='gone'",
                                     (m["name"],))
            probed = m["probe_checked_at"]
            waits = (self.pod_waits.get(m["name"], {}) if probed is not None
                     and now - probed <= max(30, self.cfg["loop_interval_s"] * 3) else {})
            for r in m["runners"]:
                if r["state"] == "starting" and r["name"] in waits:
                    r["wait_reason"] = waits[r["name"]]
            status = report["machines"].get(m["name"], {})
            m["heartbeat"] = status.get("heartbeat")
            m["failed_probes_1h"] = status.get("failed_probes_1h", 0)
            m["silent"] = status.get("silent", False)
            m["stuck_runners"] = [x for x in report["stuck_runners"] if x["machine"] == m["name"]]
        jobs = self.db.q("""SELECT j.id, j.repo, j.job_name, j.workflow, j.status, j.labels, j.created_at, j.started_at, j.html_url,
                                   j.runner_name, j.is_fork, j.head_branch, j.pr_number, r.priority, j.priority_until,
                                   j.run_id, r.owner,
                                   COALESCE(j.priority_until>?,0) AS prioritized
                            FROM jobs j LEFT JOIN repos r ON r.full_name=j.repo
                            WHERE j.status IN ('queued','in_progress')
                            ORDER BY j.id""", (now,))
        rules = queue_rules.load(self.db)
        jobs = sorted((queue_rules.resolve(j, rules) for j in jobs), key=queue_rules.order)
        demand = {job["id"] for job in self.demand()}
        fleet = set(self.cfg["fleet_labels"])
        # Collection continues during drain while a runner is tracked. Keep records outside
        # that scope for reconciliation without presenting their last status as current.
        monitored = {repo["full_name"] for repo in self._collection_repos()}
        # Two calls of one reusable workflow in a run ask for the same label, so GitHub can swap their runners.
        own_labels = Counter()
        for job in jobs:
            job["exact"] = queue_rules.exact_label(json.loads(job["labels"] or "[]"), job.pop("run_id"))
            own_labels[job["repo"], job["exact"]] += job["status"] == "queued"
        queue, unmonitored = [], []
        for job in jobs:
            in_scope = job["repo"] in monitored
            (queue if in_scope else unmonitored).append(job)
            job["pool"] = (fleet <= set(json.loads(job["labels"] or "[]"))
                           or queue_rules.own_label_only(json.loads(job["labels"] or "[]")))
            job["exact"] = job["exact"] is not None and own_labels[job["repo"], job["exact"]] <= 1
            job["can_prioritize"] = in_scope and job["id"] in demand
        plan, plan_live, planned_at = self.planned
        # Preserve the dispatcher's fair-share ordering within each priority tier.
        # A boost or undo takes effect in the display even before the next dispatch.
        if planned_at is not None and now - planned_at <= max(30, self.cfg["loop_interval_s"] * 3):
            rank = {item["job_id"]: i for i, item in enumerate(plan)}
            eligible = sorted((j for j in queue if j["can_prioritize"]),
                              key=lambda j: (-j["boost"], -j["priority"], rank.get(j["id"], len(rank))))
            ordered = iter(eligible)
            queue = [next(ordered) if j["can_prioritize"] else j for j in queue]
        done = self.db.q("""SELECT repo, job_name, conclusion, created_at, started_at, completed_at, runner_name, html_url
                            FROM jobs WHERE status='completed' ORDER BY completed_at DESC LIMIT 15""")
        owners = self.db.q("""SELECT login,enabled,allowance_minutes,reserve_minutes,hysteresis_minutes,token_ok,token_note,
                              last_target,used,remaining,reserve,checked_at,fail_count,usage_mode,usage_source,
                              estimate_used,coverage,ledger_synced_at,token_kind,account_type,billing_note
                         FROM owners ORDER BY login""")
        # Sum whole minutes before rounding to cents, as in the all-account comparison.
        fleet_saved_minutes = 0
        fleet_rate = 0.0
        for owner in owners:
            try:
                repos = tuple(repo for repo, _ in self.router.ledger.scope(owner["login"]))
                summary = self.router.ledger.summary(owner["login"], repos=repos, through=now)
                comparison = self.comparison(owner["login"], days=0, through=now)
                fleet_rate = comparison["rate_usd_per_minute"]
                fleet_saved_minutes += comparison["totals"]["saved_minutes"]
                summary["pool_saved_usd"] = comparison["totals"]["saved_usd"]
            except ValueError:
                fleet_rate = None
                summary = {}  # Invalid configured rates: show the totals as unavailable, keep the dashboard up.
            # These totals come from completed jobs in accessible private repositories. They are
            # distinct from `used`, which can come from account-level billing data.
            for field in ("hosted_minutes", "hosted_jobs", "unknown_minutes", "hosted_usd",
                          "pool_minutes", "pool_jobs", "pool_saved_usd"):
                owner[field] = summary.get(field)
        live_now = self.db.is_live()  # read once: the plan below must belong to the mode shown
        return {
            "now": now, "live": live_now, "version": "0.0.1", "health": self.health(),
            "controller": selfstats.read(self.db, now),
            "live_blocker": self.live_blocker,
            "owners": owners,
            "pool_saved_usd": round(fleet_saved_minutes * fleet_rate, 2) if fleet_rate is not None else None,
            "repos": self.db.q("""SELECT r.full_name,r.owner,r.private,r.archived,r.enabled,r.priority,r.max_slots,
                               r.expected_job_minutes,r.concurrent_jobs,r.ci_runner,r.workflow_verified,r.accessible,
                               r.github_id,
                               CASE WHEN (v.recovery_pending=1 AND v.github_id IS r.github_id)
                                   OR EXISTS(SELECT 1 FROM manual_recoveries m
                                   WHERE m.repo=r.full_name AND m.github_id IS r.github_id)
                                   OR EXISTS(SELECT 1 FROM routing_write_intents i
                                   WHERE i.repo=r.full_name AND i.github_id IS r.github_id) THEN 1 ELSE 0 END
                                   AS recovery_pending,
                               COALESCE(v.recovery_status,'') AS recovery_status
                               FROM repos r LEFT JOIN managed_variables v ON v.repo=r.full_name
                               ORDER BY r.enabled DESC, r.priority DESC, r.full_name"""),
            "machines": machines, "queue": queue, "unmonitored_queue": unmonitored,
            "queue_rules": sorted((r for r in rules.values() if r["scope"] != "job"),
                                  key=lambda r: (r["target"], r["branch"])),
            "recent": done,
            # A plan made before a mode change says nothing about what happens now: report that there is none yet.
            "plan": plan if plan_live == live_now else [],
            "plan_checked_at": planned_at if plan_live == live_now else None,
            "plan_made": planned_at is not None,  # in either mode: setup stays done across a switch
            "freshness_s": max(30, self.cfg["loop_interval_s"] * 3),
            "placement_enabled": self.placement_budget is not None,
            "placement": None if self.placement_budget is None else dict(zip(
                ("cpus_per_runner", "memory_mib_per_runner", "reserve_cpus", "reserve_memory_mib"),
                self.placement_budget)), "fleet_labels": list(fleet),
            "usage_ledger_enabled": bool(usage_settings(self.cfg)["enabled"]),
            "decisions": self.db.q("SELECT * FROM decisions ORDER BY id DESC LIMIT 30"),
            "machine_changes": machine_history.recent(self.db, limit=50),
            "alerts": self.db.q("SELECT * FROM alerts ORDER BY resolved_at IS NOT NULL, id DESC LIMIT 30"),
            "rate": self.gh.rate, "stats": self.stats(),
            "main_account": self.cfg.get("main_account", ""),
            "auth": self.auth_status(),
            "stuck_runners": report["stuck_runners"],
            "health_settings": self.health_settings(),
            "routing_settings": self.routing_settings(),
            "tailscale": self.tailscale(),
            "worker_tags": list(self.worker_tags),
        }


    def health_settings(self, machine=None):
        """{key: {"value", "source"}} for the global settings, or for one worker including its override."""
        override = {}
        if machine is not None:
            row = self.db.one("SELECT health_override FROM machines WHERE name=?", (machine,))
            if not row:
                raise ValueError(f"unknown worker {machine}")
            override = health.parse_override(row["health_override"])
        return {key: {"value": value, "source": source}
                for key, (value, source) in health.effective(self.cfg, health.stored(self.db), override).items()}

    def set_health_setting(self, key, value, machine=None, *, actor="controller", source="controller"):
        """Validate and store one setting globally, or as a worker override. value=None removes it."""
        if key not in health.DEFAULTS:
            health.validate(key, value)  # raises the unknown-key error
        stored = None if value is None else health.validate(key, value)
        if machine is None:
            if stored is None:
                self.db.x("DELETE FROM settings WHERE key=?", (key,))
            else:
                self.db.put(key, stored)
            return
        row = self.db.one("SELECT health_override FROM machines WHERE name=?", (machine,))
        if not row:
            raise ValueError(f"unknown worker {machine}")
        if stored is not None:
            self._refuse_untagged(machine)  # removing an override stays allowed, as disabling does
        override = health.parse_override(row["health_override"])
        if stored is None:
            override.pop(key, None)
        else:
            override[key] = stored
        # Setting an override re-checks the tag in the write itself; removing one stays allowed.
        guard, guard_args = worker_tag_guard(self.worker_tags) if stored is not None else ("", ())
        if not machine_history.mutate(
                self.db, machine, "health-override",
                lambda c: c.execute("UPDATE machines SET health_override=? WHERE name=?" + guard,
                                    (json.dumps(override, sort_keys=True) if override else "", machine, *guard_args)).rowcount,
                actor=actor, source=source, ts=self.now()):
            self._refuse_untagged(machine)
            raise ValueError(f"unknown worker {machine}")

    def routing_settings(self):
        """{key: {"value", "source"}} for the router's settings (global only, no worker overrides)."""
        return {key: {"value": value, "source": source}
                for key, (value, source) in routing_settings(self.cfg, self.db).items()}

    def set_routing_setting(self, key, value):
        """Validate and save one routing setting. value=None removes the saved value. Applies on the next cycle."""
        if value is None:
            validate_routing_setting(key, "always")  # raises the unknown-key error
            self.db.x("DELETE FROM settings WHERE key=?", (key,))
        else:
            self.db.put(key, validate_routing_setting(key, value))

    def tailscale(self):
        """Tailscale state for setup (not_installed, logged_out, connected), refreshed once per discovery interval."""
        cached = getattr(self, "_tailscale", None)
        if cached is None or self.now() - cached[0] > self.cfg["discovery_interval_s"]:
            self._tailscale = cached = (self.now(), tailscale_state(self.run))
        return cached[1]

    def connect_tailscale(self):
        """Keep simultaneous dashboard sign-in requests from starting separate CLI processes."""
        with self.db.operation("tailscale-login", blocking=False) as acquired:
            if not acquired:
                return {"state": "logged_out", "detail": "Tailscale sign-in is already starting.", "login_url": None}
            result = tailscale_connect(self.run)
            self._tailscale = None
            return result

    def health(self):
        intervals = {"discover": "discovery_interval_s", "tick": "loop_interval_s", "router": "router_interval_s"}
        statuses = {name: {**self.loop_health.get(name, {}), "stale": True} for name in intervals}
        for name, status in statuses.items():
            checked = status.get("checked_at")
            if checked is not None:
                status["stale"] = self.now() - checked > self.cfg[intervals[name]] * 3
        return {"ok": all(s.get("ok") and not s["stale"] for s in statuses.values()), "loops": statuses}

    def auth_status(self):
        app = getattr(self.gh.tokens, "app", None)
        owners = [o["login"] for o in self.db.q("SELECT login FROM owners")]
        if app is None:
            return {"configured": False, "slug": "", "owners": {}}
        return app.status(owners)


def percentile(vals, p):
    if not vals:
        return None
    v = sorted(vals)
    k = (len(v) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 1)


def _log_failure(message):
    """Write a loop failure and its traceback to stderr; the only record when the alert write also fails."""
    try:
        print(message, traceback.format_exc().rstrip(), sep="\n", file=sys.stderr, flush=True)
    except Exception:
        pass


class Service:
    """Runs the engine loops in background threads until stop() is called.

    A watchdog thread exits the process when a cycle runs longer than hang_limit_s, so the restart policy
    (Compose restart: unless-stopped, systemd Restart=always) replaces a controller whose loop hung.
    Cycles that raise are not hangs: they raise an alert and the loop carries on.

    stop() drains: no new cycle starts, running cycles start no new GitHub write, runner launch or reap, and
    stop() waits up to stop_grace_s for those cycles, and for dashboard invitation applies already running, to finish
    before the process exits.
    """

    def __init__(self, engine, hang_limit_s=900, watch_every_s=30, exit=os._exit, stop_grace_s=None):
        self.e, self.stop_ev, self.threads = engine, threading.Event(), []
        self.hang_limit_s, self.watch_every_s, self.exit = hang_limit_s, watch_every_s, exit
        self.stop_grace_s = (engine.cfg.get("stop_grace_s", DEFAULTS["stop_grace_s"])
                             if stop_grace_s is None else stop_grace_s)
        self.cycle_started = {}  # loop name -> start time of the cycle in progress
        self.route_held = False  # routing was held once at startup while workers were being checked
        # Controller stats publish when the service starts; the first hourly log line follows an hour later.
        self._stats_published = float("-inf")
        self._stats_logged = time.monotonic()

    def _loop(self, name, fn, every, early=None):
        """Run fn every `every` seconds until stop(). `early`, an event, starts the next cycle sooner when set."""
        while not self.stop_ev.is_set():
            self.cycle_started[name] = self.e.now()
            wall, cpu = time.perf_counter(), time.thread_time()  # each loop runs in its own thread
            helpers = self.e.helper_cpu_s
            try:
                fn()
                self.e.db.resolve_alert("service-error", name)
                self.e.loop_health[name] = {"ok": True, "checked_at": self.e.now()}
            except Exception:
                self.e.loop_health[name] = {"ok": False, "checked_at": self.e.now()}
                _log_failure(f"cipool: {name} cycle failed")
                try:
                    self.e.db.raise_alert("service-error", name, f"{name} cycle failed",
                                          self.e.notify if self.e.db.is_live() else None)
                except Exception:
                    # A failed alert write must not kill the loop that reports the service health.
                    _log_failure(f"cipool: could not record the {name} cycle failure")
            finally:
                self.cycle_started.pop(name, None)
                self._record_cycle(name, time.perf_counter() - wall, time.thread_time() - cpu
                                   + (self.e.helper_cpu_s - helpers if name == "tick" else 0.0))
            if early is None:
                self.stop_ev.wait(every)
                continue
            due = time.monotonic() + every
            if early.wait(every):  # an exit late in the wait must not push back the regular cycle
                self.stop_ev.wait(max(0, min(due - time.monotonic(), RUNNER_EXIT_TICK_DELAY_S)))
            early.clear()  # before the cycle reads anything: a runner that exits during it causes another one

    def _record_cycle(self, name, wall_s, cpu_s):
        try:
            self.e.loop_stats.record(name, wall_s, cpu_s)
            telemetry.LOOP_DURATION.labels(loop=name).observe(wall_s)
            telemetry.LOOP_CPU.labels(loop=name).observe(cpu_s)
        except Exception:  # measurement must never end a loop
            _log_failure(f"cipool: could not record the {name} cycle time")

    def _publish_stats(self, now_mono):
        """About once a minute, publish the controller's own figures; log them once an hour."""
        if now_mono - self._stats_published < selfstats.PUBLISH_EVERY_S:
            return
        self._stats_published = now_mono
        try:
            data = selfstats.publish(self.e)
            if now_mono - self._stats_logged >= selfstats.LOG_EVERY_S:
                self._stats_logged = now_mono
                print(selfstats.summary_line(data), file=sys.stderr, flush=True)
        except Exception:
            _log_failure("cipool: could not publish controller stats")

    def hung_loops(self, now):
        """Names and running times of cycles that have run longer than hang_limit_s."""
        snapshot = dict(self.cycle_started)  # loop threads add and remove entries while this runs
        return [(name, now - started) for name, started in sorted(snapshot.items())
                if now - started > self.hang_limit_s]

    def _may_write(self):
        """Once stop() is called, no CI_RUNNER write that has not been sent yet is sent."""
        return not self.stop_ev.is_set() and self.e.db.is_live()

    def _route(self):
        # Route only on current worker health. After a restart, wait for this process to check its workers, within
        # the watchdog limit. If that has not happened, hold existing routing for this one cycle; the next cycle routes
        # on whatever health is recorded, so a worker check that keeps failing cannot hold routing indefinitely.
        wait = min(max(30, self.e.cfg["loop_interval_s"] * 2), self.hang_limit_s / 2)
        checked = self._await_workers_checked(wait)
        if self.stop_ev.is_set():
            return
        if not checked and not self.route_held:
            self.route_held = True
            print("cipool: router waiting for the first worker check; existing routing held for this cycle",
                  file=sys.stderr, flush=True)
            return
        self.e.router.run(apply=self.e.db.is_live(), can_apply=self._may_write)

    def _await_workers_checked(self, timeout):
        """Wait for this process's first worker check, returning early (False) once stop() is called."""
        deadline = time.monotonic() + timeout
        while not self.e.workers_checked.wait(min(0.05, max(0.0, deadline - time.monotonic()))):
            if self.stop_ev.is_set() or time.monotonic() >= deadline:
                return False
        return True

    def _stats(self):
        """Publish the controller's own figures on a thread of their own: the write can wait on the database, and must
        never delay the watchdog, which restarts the service when a cycle hangs."""
        self._publish_stats(time.monotonic())
        while not self.stop_ev.wait(self.watch_every_s):
            self._publish_stats(time.monotonic())

    def _watch(self):
        while not self.stop_ev.wait(self.watch_every_s):
            hung = self.hung_loops(self.e.now())
            if hung:
                detail = ", ".join(f"{name} cycle running {int(age)}s" for name, age in hung)
                print(f"cipool watchdog: {detail} (limit {self.hang_limit_s}s); exiting so the service restarts",
                      file=sys.stderr, flush=True)
                self.exit(3)
                return

    def start(self):
        sync_ssh_hosts(self.e.db, self.e.ssh_hosts)
        kubernetes.sync_workers(self.e.db, self.e.kubernetes_workers)
        c = self.e.cfg
        for name, fn, every in (("discover", self.e.discover, c["discovery_interval_s"]),
                                ("tick", self.e.tick, c["loop_interval_s"]),
                                ("router", self._route, c["router_interval_s"])):
            early = self.e.runner_exited if name == "tick" else None
            t = threading.Thread(target=self._loop, args=(name, fn, every, early), daemon=True, name=name)
            t.start(); self.threads.append(t)
        if "demo_lab" in c:
            t = threading.Thread(target=demo_lab.serve, args=(self.e, self.stop_ev), daemon=True, name="demo-lab")
            t.start()
            self.threads.append(t)
        t = threading.Thread(target=self._watch, daemon=True, name="watchdog")
        t.start(); self.threads.append(t)
        t = threading.Thread(target=self._stats, daemon=True, name="controller-stats")
        t.start(); self.threads.append(t)
        if getattr(self.e, "live_retry", None):
            t = threading.Thread(target=self._live_retry, args=self.e.live_retry, daemon=True, name="live-retry")
            t.start(); self.threads.append(t)
        t = threading.Thread(target=self._live_recheck, daemon=True, name="live-recheck")
        t.start(); self.threads.append(t)

    def _live_retry(self, saved, parked):
        """Retry a saved live approval that startup refused only because checks could not be evaluated."""
        from . import live
        while not self.stop_ev.wait(self.e.cfg.get("live_retry_s", DEFAULTS["live_retry_s"])):
            try:
                done = live.retry(self.e, saved, parked)
            except Exception as error:  # a retry must never end the service; the next one tries again
                print(f"cipool: live retry failed: {type(error).__name__}", file=sys.stderr, flush=True)
                continue
            if done:
                state = "restored" if self.e.db.is_live() else "not restored; see the live-refused alert"
                print(f"cipool: saved live mode {state}", file=sys.stderr, flush=True)
                return

    def _live_recheck(self):
        """While live, add back workers held out of placement once a fresh probe of their approved identity passes."""
        from . import live
        while not self.stop_ev.wait(self.e.cfg.get("live_retry_s", DEFAULTS["live_retry_s"])):
            try:
                live.waiting_alert(self.e)  # the mode may have been changed from the CLI
                joined = live.recheck(self.e)
            except Exception as error:  # a recheck must never end the service; the next one tries again
                print(f"cipool: live recheck failed: {type(error).__name__}", file=sys.stderr, flush=True)
                continue
            if joined:
                print(f"cipool: workers rejoined live placement: {', '.join(joined)}", file=sys.stderr, flush=True)

    def stop(self):
        """Drain, then return the names of loops whose cycle was still running when the grace period ended.

        A request already sent to GitHub or Docker when stop() is called can still complete. A cycle still running
        after stop_grace_s is cut off when the process exits; an unfinished launch can leave a reservation in 'starting'. On restart,
        reconciliation and reap can wait for the normal spawn grace before retrying cleanup.
        """
        deadline = time.monotonic() + max(0, self.stop_grace_s)
        self.stop_ev.set()
        self.e.runner_exited.set()  # end the tick loop's wait
        self.e.begin_drain(deadline=deadline)
        preview = self.e.routing_preview.worker()
        threads = [*self.threads, preview] if preview and preview.ident is not None else self.threads
        for t in threads:
            if t is not threading.current_thread():
                t.join(max(0.0, deadline - time.monotonic()))
        unfinished = [t.name for t in threads if t.is_alive() and t.name != "watchdog"]
        # Dashboard invitation applies share the same grace period: a sent invitation can still be confirmed.
        if not self.e.wait_invitation_applies(deadline):
            unfinished.append("collaborator invitations")
        return unfinished
